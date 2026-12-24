import json
import zipfile
from pathlib import Path
import httpx
import pytest
from deploy.gce_upgrade import upgrade
from deploy.gce_deploy import VM_NAME, TAG_NAME, SA_EMAIL


import hashlib
from deploy.gce_deploy import PROJECT_ID, ZONE


def _make_test_zip(path: Path, release_id: str) -> str:
    install_sh = b"#!/bin/bash\necho ok\n"
    install_sha = hashlib.sha256(install_sh).hexdigest()
    manifest = {
        "release_id": release_id,
        "files": [{"path": "deploy/install.sh", "sha256": install_sha, "bytes": len(install_sh)}],
    }
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("release-manifest.json", manifest_bytes)
        zf.writestr("deploy/install.sh", install_sh)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_upgrade_preserves_metadata_and_restarts(tmp_path):
    zip_path = tmp_path / "test.zip"
    expected_sha = _make_test_zip(zip_path, "rel-v2")
    req_urls, posts = [], []
    op_url = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/zones/{ZONE}/operations/op-1"

    def handle(request):
        req_urls.append(str(request.url))
        if request.method == "GET" and "instances/" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "tags": {"items": [TAG_NAME]},
                    "serviceAccounts": [{"email": SA_EMAIL}],
                    "metadata": {
                        "fingerprint": "fp123",
                        "items": [{"key": "other-key", "value": "other-val"}],
                    },
                },
            )
        if request.method == "POST":
            if "upload/storage/v1/b/" in str(request.url):
                posts.append((str(request.url), None))
                return httpx.Response(200, json={"name": "releases/rel-v2.zip", "size": "123"})
            posts.append((str(request.url), json.loads(request.read()) if request.read() else None))
            return httpx.Response(200, json={"selfLink": op_url, "status": "DONE"})
        if request.method == "GET" and "operations/op-1" in str(request.url):
            return httpx.Response(200, json={"status": "DONE"})
        return httpx.Response(200, json={"status": "DONE"})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    res = upgrade(client, zip_path, expected_sha, "rel-v2")
    assert res == {"status": "RUNNING", "release_id": "rel-v2", "vm_name": VM_NAME}
    assert any("instances/" in url and url.endswith(VM_NAME) for url in req_urls)
    set_meta = next(p for p in posts if "setMetadata" in p[0])[1]
    assert set_meta["fingerprint"] == "fp123"
    assert any(i["key"] == "other-key" and i["value"] == "other-val" for i in set_meta["items"])
    assert any(i["key"] == "startup-script" and "rel-v2" in i["value"] for i in set_meta["items"])
    assert any("/stop" in p[0] for p in posts)
    assert any("/start" in p[0] for p in posts)
    assert not any("/reset" in p[0] or "/delete" in p[0] for p in posts)


def test_upgrade_fails_on_bad_manifest_zero_http(tmp_path):
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("deploy/install.sh", "#!/bin/bash\n")
    actual_sha = hashlib.sha256(bad_zip.read_bytes()).hexdigest()
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req)))
    with pytest.raises(RuntimeError, match="release-manifest.json"):
        upgrade(client, bad_zip, actual_sha, "rel-v2")
    assert len(calls) == 0


def test_upgrade_fails_on_bad_sha_zero_http(tmp_path):
    zip_path = tmp_path / "bad_sha.zip"
    _make_test_zip(zip_path, "rel-v2")
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req)))
    with pytest.raises(RuntimeError, match="SHA mismatch"):
        upgrade(client, zip_path, "wrong-sha", "rel-v2")
    assert len(calls) == 0
