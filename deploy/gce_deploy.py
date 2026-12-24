import hashlib
import json
import os
import time
import urllib.parse
import zipfile
from typing import Any, Dict
import httpx

PROJECT_ID = "example-harness-project"
ZONE = "us-central1-a"
BUCKET_NAME = f"{PROJECT_ID}-mh-video-000000000000"
SA_NAME = "mouse-harness-runtime"
SA_EMAIL = f"{SA_NAME}@{PROJECT_ID}.iam.gserviceaccount.com"
VM_NAME = "mouse-harness-latest"
TAG_NAME = "mouse-harness-runtime"
IAP_USER = "user:owner@example.invalid"

STARTUP_SCRIPT_TEMPLATE = """#!/usr/bin/env bash
set -eu

echo "[CLOUD_BOOTSTRAP] Phase 1: dependencies"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq python3 curl unzip coreutils > /dev/null

RELEASE_ID="__RELEASE_ID__"
EXPECTED_SHA="__EXPECTED_SHA__"
BUCKET="__BUCKET_NAME__"
STATE_DIR="/opt/mouse-harness-state"
mkdir -p "$STATE_DIR"

if [ -f "$STATE_DIR/installed_release" ] && [ "$(cat "$STATE_DIR/installed_release")" = "$RELEASE_ID" ]; then
  echo "[CLOUD_BOOTSTRAP] Release $RELEASE_ID already installed. Skipping download."
  echo "[CLOUD_READY] status=BOOT_RESUME release=$RELEASE_ID"
  exit 0
fi

echo "[CLOUD_BOOTSTRAP] Phase 2: fetch token and release package"
PKG_PATH="/tmp/package.zip"
python3 - << 'PYEOF'
import json, urllib.request, urllib.parse, sys
try:
    req = urllib.request.Request(
        'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token',
        headers={'Metadata-Flavor': 'Google'}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        tok = json.loads(resp.read().decode('utf-8'))['access_token']
    url = 'https://storage.googleapis.com/storage/v1/b/__BUCKET_NAME__/o/' + urllib.parse.quote('cloud-releases/__RELEASE_ID__/package.zip', safe='') + '?alt=media'
    dl_req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + tok})
    with urllib.request.urlopen(dl_req, timeout=120) as r, open('/tmp/package.zip', 'wb') as f:
        f.write(r.read())
except Exception as e:
    sys.exit(f'FAILED_FETCH: {e}')
PYEOF

echo "[CLOUD_BOOTSTRAP] Phase 3: verify SHA256"
ACTUAL_SHA=$(sha256sum "$PKG_PATH" | awk '{print $1}')
if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
  echo "[CLOUD_ERROR] SHA mismatch: expected $EXPECTED_SHA got $ACTUAL_SHA"
  exit 1
fi

echo "[CLOUD_BOOTSTRAP] Phase 4: unpack installer"
UNPACK_DIR=$(mktemp -d /tmp/mh_install_XXXXXX)
trap 'rm -rf "$UNPACK_DIR"' EXIT
unzip -q "$PKG_PATH" deploy/install.sh -d "$UNPACK_DIR"

echo "[CLOUD_BOOTSTRAP] Phase 5: run installer"
chmod +x "$UNPACK_DIR/deploy/install.sh"
bash "$UNPACK_DIR/deploy/install.sh" "$PKG_PATH"

echo "$RELEASE_ID" > "$STATE_DIR/installed_release"
echo "[CLOUD_READY] status=INSTALLED release=$RELEASE_ID"
"""


def _poll_op(client: httpx.Client, op_url: str, timeout: int = 180) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(op_url)
    if parsed.netloc not in ("compute.googleapis.com", "www.googleapis.com") or not parsed.path.startswith(f"/compute/v1/projects/{PROJECT_ID}/"):
        raise RuntimeError(f"Untrusted operation URL: {op_url}")
    start = time.time()
    while time.time() - start < timeout:
        resp = client.get(op_url)
        if resp.status_code != 200:
            raise RuntimeError(f"Operation query failed: HTTP {resp.status_code}")
        data = resp.json()
        if data.get("status") == "DONE":
            if "error" in data:
                raise RuntimeError(f"GCE Operation error: {data['error']}")
            return data
        time.sleep(2.5)
    raise RuntimeError(f"Operation timed out after {timeout}s: {op_url}")


def _ensure_service_account(client: httpx.Client) -> None:
    get_url = f"https://iam.googleapis.com/v1/projects/{PROJECT_ID}/serviceAccounts/{SA_EMAIL}"
    r = client.get(get_url)
    if r.status_code == 200:
        sa_data = r.json()
        if sa_data.get("email") != SA_EMAIL or sa_data.get("projectId", PROJECT_ID) != PROJECT_ID:
            raise RuntimeError(f"Service account mismatch: {sa_data}")
        return
    if r.status_code == 404:
        create_url = f"https://iam.googleapis.com/v1/projects/{PROJECT_ID}/serviceAccounts"
        payload = {
            "accountId": SA_NAME,
            "serviceAccount": {"displayName": "Mouse Harness Runtime SA"},
        }
        res = client.post(create_url, json=payload)
        if res.status_code not in (200, 201):
            raise RuntimeError(f"Failed to create SA: HTTP {res.status_code}")
    else:
        raise RuntimeError(f"Failed to query SA: HTTP {r.status_code}")


def _grant_project_iam(client: httpx.Client, role: str, member: str) -> None:
    p_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{PROJECT_ID}:getIamPolicy"
    res = client.post(p_url, json={"options": {"requestedPolicyVersion": 3}})
    if res.status_code != 200:
        raise RuntimeError(f"Failed to get project IAM policy: HTTP {res.status_code}")
    policy = res.json()
    bindings = policy.setdefault("bindings", [])
    for b in bindings:
        if b.get("role") == role and "condition" not in b:
            if member in b.get("members", []):
                return
            b.setdefault("members", []).append(member)
            break
    else:
        bindings.append({"role": role, "members": [member]})
    set_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{PROJECT_ID}:setIamPolicy"
    s_res = client.post(set_url, json={"policy": policy})
    if s_res.status_code != 200:
        raise RuntimeError(f"Failed to set project IAM policy: HTTP {s_res.status_code}")


def _grant_bucket_iam(client: httpx.Client) -> None:
    g_url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET_NAME}/iam?requestedPolicyVersion=3"
    res = client.get(g_url)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to get bucket IAM policy: HTTP {res.status_code}")
    policy = res.json()
    role = "roles/storage.objectUser"
    member = f"serviceAccount:{SA_EMAIL}"
    bindings = policy.setdefault("bindings", [])
    for b in bindings:
        if b.get("role") == role and "condition" not in b:
            if member in b.get("members", []):
                return
            b.setdefault("members", []).append(member)
            break
    else:
        bindings.append({"role": role, "members": [member]})
    p_res = client.put(g_url, json=policy)
    if p_res.status_code != 200:
        raise RuntimeError(f"Failed to set bucket IAM policy: HTTP {p_res.status_code}")


def _ensure_firewall_rule(client: httpx.Client, name: str, rule: Dict[str, Any]) -> None:
    expected_net = f"https://www.googleapis.com/compute/v1/projects/{PROJECT_ID}/global/networks/default"
    full_rule = dict(rule, network=expected_net)
    f_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/global/firewalls/{name}"
    r = client.get(f_url)
    if r.status_code == 200:
        curr = r.json()
        if (
            curr.get("priority") != full_rule.get("priority")
            or curr.get("targetTags") != full_rule.get("targetTags")
            or curr.get("sourceRanges") != full_rule.get("sourceRanges")
            or curr.get("allowed") != full_rule.get("allowed")
            or curr.get("denied") != full_rule.get("denied")
            or curr.get("network", "").rstrip("/").split("/")[-1] != "default"
        ):
            raise RuntimeError(f"Firewall rule collision for {name}: config mismatch")
        return
    if r.status_code == 404:
        post_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/global/firewalls"
        body = dict(full_rule, name=name)
        c_res = client.post(post_url, json=body)
        if c_res.status_code not in (200, 201):
            raise RuntimeError(f"Failed creating firewall rule {name}: HTTP {c_res.status_code}")
        _poll_op(client, c_res.json()["selfLink"])
    else:
        raise RuntimeError(f"Firewall check failed: HTTP {r.status_code}")


def _upload_release_zip(client: httpx.Client, zip_path: str, release_id: str, expected_sha: str) -> None:
    object_name = f"cloud-releases/{release_id}/package.zip"
    with open(zip_path, "rb") as f:
        data = f.read()
    enc_name = urllib.parse.quote(object_name, safe="")
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET_NAME}/o?uploadType=media&name={enc_name}&ifGenerationMatch=0"
    headers = {"Content-Type": "application/zip"}
    res = client.post(url, content=data, headers=headers)
    if res.status_code == 412:
        media_url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET_NAME}/o/{enc_name}?alt=media"
        get_res = client.get(media_url)
        if get_res.status_code != 200:
            raise RuntimeError(f"Precondition 412 on upload and failed to read existing object: HTTP {get_res.status_code}")
        existing_sha = hashlib.sha256(get_res.content).hexdigest()
        if existing_sha.lower() != expected_sha.lower():
            raise RuntimeError(f"Remote release package collision with different SHA: {existing_sha} != {expected_sha}")
        return
    if res.status_code not in (200, 201):
        raise RuntimeError(f"Failed uploading release package: HTTP {res.status_code}")


def _create_vm(client: httpx.Client, startup_script: str) -> Dict[str, Any]:
    vm_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/zones/{ZONE}/instances/{VM_NAME}"
    r = client.get(vm_url)
    if r.status_code == 200:
        vm_obj = r.json()
        meta_items = vm_obj.get("metadata", {}).get("items", [])
        existing_script = next((item["value"] for item in meta_items if item.get("key") == "startup-script"), None)
        if existing_script != startup_script:
            raise RuntimeError("Existing VM startup script does not match expected release config")
        return vm_obj
    if r.status_code != 404:
        raise RuntimeError(f"Failed checking VM: HTTP {r.status_code}")

    insert_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/zones/{ZONE}/instances"
    body = {
        "name": VM_NAME,
        "machineType": f"zones/{ZONE}/machineTypes/e2-standard-2",
        "tags": {"items": [TAG_NAME]},
        "disks": [
            {
                "boot": True,
                "autoDelete": False,
                "initializeParams": {
                    "diskSizeGb": "50",
                    "diskType": f"zones/{ZONE}/diskTypes/pd-balanced",
                    "sourceImage": "projects/debian-cloud/global/images/family/debian-12",
                },
            }
        ],
        "networkInterfaces": [
            {
                "network": f"projects/{PROJECT_ID}/global/networks/default",
                "subnetwork": f"projects/{PROJECT_ID}/regions/us-central1/subnetworks/default",
                "accessConfigs": [{"type": "ONE_TO_ONE_NAT", "name": "External NAT"}],
            }
        ],
        "serviceAccounts": [
            {
                "email": SA_EMAIL,
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
            }
        ],
        "metadata": {"items": [{"key": "startup-script", "value": startup_script}]},
    }
    res = client.post(insert_url, json=body)
    if res.status_code not in (200, 201):
        raise RuntimeError(f"Failed creating VM: HTTP {res.status_code}")
    _poll_op(client, res.json()["selfLink"])

    get_res = client.get(vm_url)
    if get_res.status_code != 200:
        raise RuntimeError(f"Failed reading VM status after create: HTTP {get_res.status_code}")
    return get_res.json()


def _validate_zip_manifest(zip_path: str, expected_release_id: str) -> None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            namelist = zf.namelist()
            if "deploy/install.sh" not in namelist:
                raise RuntimeError("Missing deploy/install.sh in release zip")
            if "release-manifest.json" not in namelist:
                raise RuntimeError("Missing release-manifest.json in release zip")
            manifest = json.loads(zf.read("release-manifest.json").decode("utf-8"))
            if manifest.get("release_id") != expected_release_id:
                raise RuntimeError(f"Manifest release_id mismatch: {manifest.get('release_id')} != {expected_release_id}")
            files = manifest.get("files", [])
            for item in files:
                fname = item.get("path")
                expected_file_sha = item.get("sha256")
                if not fname or fname not in namelist:
                    raise RuntimeError(f"Manifest file missing from zip: {fname}")
                file_sha = hashlib.sha256(zf.read(fname)).hexdigest()
                if not expected_file_sha or file_sha.lower() != expected_file_sha.lower():
                    raise RuntimeError(f"Manifest file SHA mismatch for {fname}: {file_sha} != {expected_file_sha}")
    except Exception as e:
        raise RuntimeError(f"Invalid release package manifest: {e}") from e


def deploy(client: httpx.Client, zip_path: str, expected_sha: str, release_id: str) -> Dict[str, Any]:
    if not os.path.isfile(zip_path):
        raise RuntimeError(f"Release zip not found: {zip_path}")
    with open(zip_path, "rb") as f:
        calc_sha = hashlib.sha256(f.read()).hexdigest()
    if calc_sha.lower() != expected_sha.lower():
        raise RuntimeError(f"SHA mismatch on upload package: expected {expected_sha}, got {calc_sha}")

    _validate_zip_manifest(zip_path, release_id)

    _ensure_service_account(client)
    _grant_project_iam(client, "roles/aiplatform.user", f"serviceAccount:{SA_EMAIL}")
    _grant_project_iam(client, "roles/iap.tunnelResourceAccessor", IAP_USER)
    _grant_bucket_iam(client)

    allow_iap_rule = {
        "priority": 800,
        "direction": "INGRESS",
        "targetTags": [TAG_NAME],
        "sourceRanges": ["35.235.240.0/20"],
        "allowed": [{"IPProtocol": "tcp", "ports": ["22", "8080"]}],
        "description": "Allow IAP ingress 22 and 8080 to mouse-harness-runtime",
    }
    deny_world_rule = {
        "priority": 900,
        "direction": "INGRESS",
        "targetTags": [TAG_NAME],
        "sourceRanges": ["0.0.0.0/0"],
        "denied": [{"IPProtocol": "tcp", "ports": ["22", "8080"]}],
        "description": "Deny world ingress 22 and 8080 to mouse-harness-runtime",
    }
    _ensure_firewall_rule(client, "mh-runtime-allow-iap", allow_iap_rule)
    _ensure_firewall_rule(client, "mh-runtime-deny-world", deny_world_rule)

    _upload_release_zip(client, zip_path, release_id, calc_sha)

    startup_script = (
        STARTUP_SCRIPT_TEMPLATE
        .replace("__RELEASE_ID__", release_id)
        .replace("__EXPECTED_SHA__", calc_sha)
        .replace("__BUCKET_NAME__", BUCKET_NAME)
    )
    vm_data = _create_vm(client, startup_script)
    connect_cmd = (
        f"gcloud compute start-iap-tunnel {VM_NAME} 8080 "
        f"--local-host-port=localhost:8080 --zone={ZONE} --project={PROJECT_ID}"
    )
    return {
        "zone": ZONE,
        "vm_name": VM_NAME,
        "status": vm_data.get("status", "UNKNOWN"),
        "release_sha": calc_sha,
        "connect_command": connect_cmd,
    }
