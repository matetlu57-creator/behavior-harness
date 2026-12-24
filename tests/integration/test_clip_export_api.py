import io
import json
import sqlite3
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from test_clip_export import material as material, media_tools as media_tools

from mouse_harness import api as api_module
from mouse_harness.config import data_root
from mouse_harness.store import connect


def registered(client, material):
    project = client.post("/api/v1/projects", json={"name": "手动材料导出测试", "mode": "offline"}).json()
    response = client.post(
        f"/api/v1/projects/{project['id']}/inputs",
        json={"paths": [str(material[key]) for key in ("video", "tracks", "metadata")]},
    )
    assert response.status_code == 200
    return project["id"], response.json()["id"]


def payload(input_id):
    return {
        "input_id": input_id,
        "start_frame": 2,
        "end_frame": 7,
        "behavior_id": "Approach",
        "participants": [{"role_key": "actor", "role_name": "Approaching", "track_ids": [1]}],
        "material_only": True,
    }


def test_material_export_index_and_four_file_download(client, material):
    project_id, input_id = registered(client, material)
    response = client.post(f"/api/v1/projects/{project_id}/clip-exports", json=payload(input_id))
    assert response.status_code == 200
    bundle = response.json()
    assert bundle["status"] == "manual_unreviewed" and bundle["frame_count"] == 5
    assert bundle["behavior_snapshot"] is None  # Legacy free label is not a published definition.
    assert bundle["participant_count"]["rule_checked"] is False
    assert bundle["selection"]["mode"] == "frames"
    assert len(client.get(f"/api/v1/projects/{project_id}/clip-exports").json()) == 1
    downloaded = client.get("/api/v1" + bundle["download_url"])
    assert downloaded.status_code == 200
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as archive:
        assert set(archive.namelist()) == {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}
        annotation = json.loads(archive.read("annotation.json"))
        assert annotation["confidence"] == "unreviewed"
        assert annotation["frame_range"] == {"start": 0, "end": 4}
        tracks = json.loads(archive.read("tracks.json"))
        assert [frame["frame"] for frame in tracks] == list(range(5))
        assert {d["track_id"] for d in tracks[0]["detections"]} == {1, 2, 3}
    archive_path = data_root() / "exports" / project_id / (bundle["id"] + ".zip")
    with archive_path.open("ab") as stream:
        stream.write(b"external mutation")
    assert client.get("/api/v1" + bundle["download_url"]).status_code == 409


def test_export_input_project_and_status_boundaries(client, material, project):
    project_id, input_id = registered(client, material)
    assert (
        client.post(f"/api/v1/projects/{project['id']}/clip-exports", json=payload(input_id)).status_code
        == 409
    )
    other = client.post("/api/v1/projects", json={"name": "另一个素材项目", "mode": "offline"}).json()
    assert (
        client.post(f"/api/v1/projects/{other['id']}/clip-exports", json=payload(input_id)).status_code == 404
    )
    assert (
        client.post(
            f"/api/v1/projects/{project_id}/clip-exports", json={**payload(input_id), "human_confirmed": True}
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/projects/{project_id}/clip-exports", json={**payload(input_id), "material_only": False}
        ).status_code
        == 422
    )


def test_index_failure_is_explicit_and_completed_files_remain_recoverable(client, material, monkeypatch):
    project_id, input_id = registered(client, material)
    original_audit = api_module.audit

    def fail_audit(*args, **kwargs):
        raise sqlite3.OperationalError("simulated index transaction failure")

    monkeypatch.setattr(api_module, "audit", fail_audit)
    response = client.post(f"/api/v1/projects/{project_id}/clip-exports", json=payload(input_id))
    assert response.status_code == 409
    assert response.json()["error_code"] == "EXPORT_INDEX_FAILED"
    assert response.json()["retryable"] is False
    recoverable = client.get(f"/api/v1/projects/{project_id}/clip-exports").json()
    assert len(recoverable) == 1 and recoverable[0]["status"] == "index_failed"
    preserved = list((data_root() / "exports" / project_id).glob("*.zip"))
    assert len(preserved) == 1
    with zipfile.ZipFile(preserved[0]) as archive:
        assert len(archive.namelist()) == 4
    monkeypatch.setattr(api_module, "audit", original_audit)
    original_digest = api_module.hashlib.file_digest
    both_verified = Barrier(2)

    def synchronized_digest(*args, **kwargs):
        result = original_digest(*args, **kwargs)
        both_verified.wait(timeout=10)
        return result

    monkeypatch.setattr(api_module.hashlib, "file_digest", synchronized_digest)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.post("/api/v1" + recoverable[0]["recovery_url"]), range(2))
        )
    monkeypatch.setattr(api_module.hashlib, "file_digest", original_digest)
    assert responses[0].status_code == responses[1].status_code == 200
    assert responses[0].json() == responses[1].json()
    with connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit WHERE action='recover_export_index' AND entity_id=?",
                (project_id,),
            ).fetchone()[0]
            == 1
        )
    restored = responses[0]
    assert restored.status_code == 200
    assert client.get("/api/v1" + restored.json()["download_url"]).status_code == 200
    assert client.post("/api/v1" + recoverable[0]["recovery_url"]).json() == restored.json()


def test_file_transport_status_stays_local_and_offline_in_isolated_workspace(client):
    status = client.get("/api/v1/provider/file-transport").json()
    assert status["configured"] is False
    assert status["application_live_enabled"] is False
    assert status["last_file_uri_test_passed"] is False
