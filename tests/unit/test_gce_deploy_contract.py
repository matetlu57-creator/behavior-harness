import hashlib
import json
import zipfile
import pytest
import httpx
from deploy import gce_deploy


def _create_valid_release_zip(path, release_id="rel-001"):
    install_sh = b"#!/usr/bin/env bash\necho ok\n"
    sh_hash = hashlib.sha256(install_sh).hexdigest()
    manifest = json.dumps(
        {
            "release_id": release_id,
            "files_count": 1,
            "files": [{"path": "deploy/install.sh", "sha256": sh_hash, "bytes": len(install_sh)}],
        }
    ).encode("utf-8")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("deploy/install.sh", install_sh)
        zf.writestr("release-manifest.json", manifest)


def test_deploy_rest_contract(tmp_path):
    pkg = tmp_path / "package.zip"
    _create_valid_release_zip(pkg, release_id="rel-001")
    expected_sha = hashlib.sha256(pkg.read_bytes()).hexdigest()

    calls = []
    created = False
    captured_script = {}

    def handle_request(request: httpx.Request) -> httpx.Response:
        nonlocal created
        url = str(request.url)
        method = request.method
        calls.append((method, url))

        if "serviceAccounts/" in url and method == "GET":
            return httpx.Response(
                200, json={"email": gce_deploy.SA_EMAIL, "projectId": gce_deploy.PROJECT_ID}
            )
        if ":getIamPolicy" in url and method == "POST":
            return httpx.Response(200, json={"etag": "BwW1", "bindings": []})
        if ":setIamPolicy" in url and method == "POST":
            return httpx.Response(200, json={"etag": "BwW2", "bindings": []})
        if "/b/" in url and "/iam" in url and method == "GET":
            return httpx.Response(200, json={"etag": "etag1", "bindings": []})
        if "/b/" in url and "/iam" in url and method == "PUT":
            return httpx.Response(200, json={"etag": "etag2", "bindings": []})
        if "/firewalls/" in url and method == "GET":
            return httpx.Response(404, json={"error": {"code": 404}})
        if "/firewalls" in url and method == "POST":
            body = json.loads(request.content.decode())
            expected_net = f"https://www.googleapis.com/compute/v1/projects/{gce_deploy.PROJECT_ID}/global/networks/default"
            assert body.get("network") == expected_net
            if body.get("name") == "mh-runtime-allow-iap":
                assert body["priority"] == 800
                assert body["targetTags"] == ["mouse-harness-runtime"]
                assert body["sourceRanges"] == ["35.235.240.0/20"]
            elif body.get("name") == "mh-runtime-deny-world":
                assert body["priority"] == 900
                assert body["targetTags"] == ["mouse-harness-runtime"]
                assert body["sourceRanges"] == ["0.0.0.0/0"]
            return httpx.Response(
                200,
                json={
                    "status": "DONE",
                    "selfLink": f"https://compute.googleapis.com/compute/v1/projects/{gce_deploy.PROJECT_ID}/global/operations/op1",
                },
            )
        if "/upload/storage/v1/" in url and method == "POST":
            assert "ifGenerationMatch=0" in url
            return httpx.Response(200, json={"name": "package.zip"})
        if "/instances/mouse-harness-latest" in url and method == "GET":
            if not created:
                return httpx.Response(404, json={"error": {"code": 404}})
            return httpx.Response(200, json={"name": "mouse-harness-latest", "status": "RUNNING"})
        if "/instances" in url and method == "POST":
            created = True
            body = json.loads(request.content.decode())
            assert body["name"] == "mouse-harness-latest"
            assert body["machineType"] == "zones/us-central1-a/machineTypes/e2-standard-2"
            assert body["tags"]["items"] == ["mouse-harness-runtime"]
            boot_disk = body["disks"][0]
            assert boot_disk["autoDelete"] is False
            assert boot_disk["initializeParams"]["diskSizeGb"] == "50"
            assert boot_disk["initializeParams"]["diskType"] == "zones/us-central1-a/diskTypes/pd-balanced"
            sa = body["serviceAccounts"][0]
            assert sa["email"] == gce_deploy.SA_EMAIL
            meta = body["metadata"]["items"][0]
            assert meta["key"] == "startup-script"
            captured_script["val"] = meta["value"]
            return httpx.Response(
                200,
                json={
                    "status": "DONE",
                    "selfLink": f"https://compute.googleapis.com/compute/v1/projects/{gce_deploy.PROJECT_ID}/zones/us-central1-a/operations/op2",
                },
            )
        if "/operations/" in url and method == "GET":
            return httpx.Response(200, json={"status": "DONE"})

        return httpx.Response(200, json={"status": "RUNNING"})

    transport = httpx.MockTransport(handle_request)
    client = httpx.Client(transport=transport)
    result = gce_deploy.deploy(client, str(pkg), expected_sha, "rel-001")

    assert result["vm_name"] == "mouse-harness-latest"
    assert result["zone"] == "us-central1-a"
    assert "connect_command" in result
    assert "35.235.240.0/20" not in result["connect_command"]
    script = captured_script.get("val", "")
    assert "rel-001" in script
    assert expected_sha in script
    assert gce_deploy.BUCKET_NAME in script
    assert "{release_id}" not in script
    assert "{expected_sha}" not in script
    assert "{bucket_name}" not in script


def test_deploy_sha_mismatch(tmp_path):
    pkg = tmp_path / "package.zip"
    pkg.write_bytes(b"samplecontent")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(RuntimeError, match="SHA mismatch"):
        gce_deploy.deploy(
            client, str(pkg), "0000000000000000000000000000000000000000000000000000000000000000", "rel-001"
        )


def test_deploy_manifest_tamper_prevents_http_calls(tmp_path):
    pkg = tmp_path / "package.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("deploy/install.sh", b"echo ok\n")
        zf.writestr("release-manifest.json", b"{}")
    sha = hashlib.sha256(pkg.read_bytes()).hexdigest()
    http_called = False

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(mock_handler))
    with pytest.raises(RuntimeError, match="Invalid release package manifest"):
        gce_deploy.deploy(client, str(pkg), sha, "rel-001")
    assert not http_called
