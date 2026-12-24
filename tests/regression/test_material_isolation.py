import json

from conftest import job_payload

from mouse_harness.config import SPEC
from mouse_harness.store import connect


def source_paths():
    return [str(SPEC / "fixtures/legacy_samples" / name) for name in ("tracks.json", "metadata.json")]


def test_generic_material_cannot_enter_mock_project(client, project):
    result = client.post(f"/api/v1/projects/{project['id']}/inputs", json={"paths": source_paths()})
    assert result.status_code == 409
    assert result.json()["error_code"] == "MATERIAL_MODE_CONFLICT"
    result = client.post(
        f"/api/v1/projects/{project['id']}/upload",
        files={"files": ("tracks.json", b"[]", "application/json")},
    )
    assert result.status_code == 409


def test_real_registration_remains_readonly_and_cannot_dispatch(client):
    project = client.post("/api/v1/projects", json={"name": "真实素材登记", "mode": "offline"}).json()
    result = client.post(f"/api/v1/projects/{project['id']}/inputs", json={"paths": source_paths()})
    assert result.status_code == 200
    assert result.json()["material_class"] == "user_material"
    assert not result.json()["is_reference_sample"]
    assert client.post("/api/v1/jobs", json=job_payload(client, project["id"])).status_code == 409


def test_job_guard_rejects_preexisting_unclassified_mock_input(client, ready):
    with connect() as db:
        row = db.execute("SELECT id,report FROM inputs WHERE project_id=?", (ready["id"],)).fetchone()
        report = json.loads(row["report"])
        report["is_reference_sample"] = False
        db.execute("UPDATE inputs SET report=? WHERE id=?", (json.dumps(report), row["id"]))
    result = client.post("/api/v1/jobs", json=job_payload(client, ready["id"]))
    assert result.status_code == 409
    assert result.json()["error_code"] == "MATERIAL_MODE_CONFLICT"
