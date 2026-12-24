from pathlib import Path
import httpx
from deploy.gce_deploy import (
    PROJECT_ID,
    ZONE,
    VM_NAME,
    SA_EMAIL,
    TAG_NAME,
    BUCKET_NAME,
    STARTUP_SCRIPT_TEMPLATE,
    _validate_zip_manifest,
    _upload_release_zip,
    _poll_op,
)


def upgrade(client: httpx.Client, zip_path: Path, expected_sha: str, release_id: str) -> dict:
    import hashlib
    actual_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        raise RuntimeError(f"SHA mismatch: expected {expected_sha}, got {actual_sha}")
    _validate_zip_manifest(zip_path, release_id)
    vm_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/zones/{ZONE}/instances/{VM_NAME}"
    resp = client.get(vm_url)
    resp.raise_for_status()
    vm = resp.json()

    tags = vm.get("tags", {}).get("items", [])
    if TAG_NAME not in tags:
        raise RuntimeError(f"VM {VM_NAME} missing required tag {TAG_NAME}")
    sas = [sa.get("email") for sa in vm.get("serviceAccounts", [])]
    if SA_EMAIL not in sas:
        raise RuntimeError(f"VM {VM_NAME} runtime service account mismatch")

    _upload_release_zip(client, zip_path, release_id, expected_sha)

    startup = (
        STARTUP_SCRIPT_TEMPLATE
        .replace("__RELEASE_ID__", release_id)
        .replace("__EXPECTED_SHA__", expected_sha)
        .replace("__BUCKET_NAME__", BUCKET_NAME)
    )
    metadata = vm.get("metadata", {})
    items = [item for item in metadata.get("items", []) if item.get("key") != "startup-script"]
    items.append({"key": "startup-script", "value": startup})
    fingerprint = metadata.get("fingerprint", "")

    meta_op = client.post(
        f"{vm_url}/setMetadata",
        json={"fingerprint": fingerprint, "items": items},
    )
    meta_op.raise_for_status()
    _poll_op(client, meta_op.json().get("selfLink"))

    stop_op = client.post(f"{vm_url}/stop")
    stop_op.raise_for_status()
    _poll_op(client, stop_op.json().get("selfLink"))

    start_op = client.post(f"{vm_url}/start")
    start_op.raise_for_status()
    _poll_op(client, start_op.json().get("selfLink"))

    return {"status": "RUNNING", "release_id": release_id, "vm_name": VM_NAME}
