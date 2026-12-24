import io
import json
import zipfile

from conftest import job_payload

from mouse_harness.api import create_app
from mouse_harness.config import SPEC
from mouse_harness.store import connect
from mouse_harness.worker import tick


def test_health_never_enables_live(client):
    data = client.get("/api/v1/health").json()
    assert data["database"] == "ready"
    assert data["live_enabled"] is False
    assert client.get("/api/v1/provider/capabilities").json()["paid_requests"] == 0
    assert client.post("/api/v1/provider/settings", json={"key": "secret"}).status_code in {404, 405}


def test_prompt_versions_conflict_diff_and_restore(client):
    original = client.get("/api/v1/bootstrap").json()["prompts"][0]
    entity = original["entity_id"]
    modified = original["content"] + "\n本次测试只在本机编辑。\n"
    payload = {"expected_version": 1, "content": modified}
    path = f"/api/v1/prompts/{entity}/versions"
    assert client.post(path, json=payload).json()["version"] == 2
    assert client.post(path, json=payload).status_code == 409
    diff = client.get(f"/api/v1/versions/prompt/{entity}/diff?before=1&after=2").json()["diff"]
    assert "本次测试只在本机编辑" in diff
    restored = client.post(path, json={"expected_version": 2, "content": original["content"]}).json()
    assert restored["version"] == 3
    history = client.get(f"/api/v1/versions/prompt/{entity}").json()
    assert history[-1]["content"] == original["content"]
    assert history[1]["content"] == modified


def test_draft_can_be_incomplete_but_publish_rejects_and_conflicts(client):
    path = "/api/v1/drafts/prompt/30_behavior_detect"
    body = {"expected_revision": 0, "content": "暂存未完成草稿"}
    assert client.post(path, json=body).json()["revision"] == 1
    assert client.post(path, json=body).status_code == 409
    assert client.get(path).json()["content"] == body["content"]
    assert (
        client.post(
            "/api/v1/prompts/30_behavior_detect/versions",
            json={"expected_version": 1, "content": body["content"]},
        ).status_code
        == 422
    )


def test_full_offline_job_snapshot_and_idempotency(client, ready):
    payload = job_payload(client, ready["id"])
    first = client.post("/api/v1/jobs", json=payload)
    assert first.status_code == 200, first.text
    job = first.json()
    assert client.post("/api/v1/jobs", json=payload).json()["id"] == job["id"]
    changed = {**payload, "budget_usd": 0.02}
    assert client.post("/api/v1/jobs", json=changed).status_code == 409
    behavior = client.get("/api/v1/bootstrap").json()["behavior"]
    client.post(
        "/api/v1/behavior/versions",
        json={"expected_version": 1, "content": {**behavior["content"], "definition": "新的判据"}},
    )
    for _ in range(6):
        assert tick()
    result = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert result["state"] == "completed_mock"
    assert result["actual_usd"] == 0
    assert result["simulated_usd"] == 0.002
    assert result["coverage_seconds"] == 0
    assert result["events"] == []
    assert result["human_confirmed"] is False
    assert result["snapshot"]["behavior"]["version"] == 1
    logs = client.get(f"/api/v1/jobs/{job['id']}/events?after=0&limit=2").json()
    assert len(logs) == 2
    remaining = client.get(f"/api/v1/jobs/{job['id']}/events?after={logs[-1]['seq']}").json()
    assert len(remaining) == 4
    assert client.get(f"/api/v1/projects/{ready['id']}/export/preflight").json()["allowed"] is False


def test_pause_resume_cancel_persists(client, ready):
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    path = f"/api/v1/jobs/{job['id']}"
    assert client.post(path + "/pause").json()["state"] == "paused"
    assert tick() is False
    assert client.get(path).json()["step"] == 0
    assert client.post(path + "/resume").json()["state"] == "queued"
    tick()
    assert client.post(path + "/cancel").json()["state"] == "cancelled"
    assert tick() is False
    assert client.post(path + "/resume").status_code == 409


def test_budget_pause_cannot_turn_into_negative_or_raise_budget(client, ready):
    payload = {**job_payload(client, ready["id"]), "budget_usd": 0.0001}
    job = client.post("/api/v1/jobs", json=payload).json()
    for _ in range(3):
        tick()
    result = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert result["state"] == "budget_paused"
    assert result["step"] == 2
    assert result["simulated_usd"] == result["actual_usd"] == 0
    assert result["events"] == []
    assert client.post(f"/api/v1/jobs/{job['id']}/resume").status_code == 409


def test_live_direct_http_denied(client):
    p = client.post("/api/v1/projects", json={"name": "真实素材", "mode": "offline"}).json()
    assert client.post("/api/v1/jobs", json=job_payload(client, p["id"])).status_code == 409
    assert client.post(f"/api/v1/projects/{p['id']}/sample").status_code == 422


def test_diagnostics_whitelist_no_paths_or_credentials(client, ready):
    response = client.post(f"/api/v1/projects/{ready['id']}/diagnostics")
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert archive.testzip() is None
    data = json.loads(archive.read("diagnostics.json"))
    assert data["live_enabled"] is False
    text = json.dumps(data)
    assert "fixtures/legacy_samples" not in text
    assert "source_sha256" not in text
    assert "excludes" in data


def test_local_origin_and_schema_errors(client):
    assert (
        client.post(
            "/api/v1/projects", json={"name": "test"}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/projects", json={"name": "test"}, headers={"Origin": "http://localhost:9999"}
        ).status_code
        == 403
    )
    assert client.post("/api/v1/projects", json={"name": ""}).status_code == 422
    response = client.post("/api/v1/jobs", json={})
    assert response.status_code == 422
    assert response.json()["error_code"] == "INVALID_INPUT"


def test_upload_traversal_denied_and_import_is_project_scoped(client):
    project = client.post("/api/v1/projects", json={"name": "真实登记", "mode": "offline"}).json()
    r = client.post(
        f"/api/v1/projects/{project['id']}/upload",
        files={"files": ("../tracks.json", b"[]", "application/json")},
    )
    assert r.status_code == 422
    assert client.get("/api/v1/projects/missing/inputs/report").status_code == 404


def test_application_restart_keeps_data(client, ready):
    from fastapi.testclient import TestClient

    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    tick()
    with TestClient(create_app()) as restarted:
        result = restarted.get(f"/api/v1/jobs/{job['id']}").json()
        assert result["step"] == 1
        assert restarted.get(f"/api/v1/projects/{ready['id']}/inputs/report").json()["frame_count"] == 40
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM audit WHERE entity_id=?", (job["id"],)).fetchone()[0] >= 2


def test_real_json_upload_copies_into_independent_import_revision(client):
    project = client.post("/api/v1/projects", json={"name": "真实文件上传", "mode": "offline"}).json()
    files = [
        ("files", (name, (SPEC / "fixtures/legacy_samples" / name).read_bytes(), "application/json"))
        for name in ("tracks.json", "metadata.json")
    ]
    response = client.post(f"/api/v1/projects/{project['id']}/upload", files=files)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["frame_count"] == 40
    assert data["material_class"] == "user_material"
    assert all("imports" in file["path"] and "legacy_samples" not in file["path"] for file in data["files"])


def test_worker_respects_frozen_transition_limit(client, ready):
    workflow = client.get("/api/v1/bootstrap").json()["workflow"]
    workflow["content"]["limits"]["max_graph_transitions_per_scope"] = 1
    assert (
        client.post(
            "/api/v1/workflows/default/versions", json={"expected_version": 1, "content": workflow["content"]}
        ).status_code
        == 200
    )
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    tick()
    tick()
    result = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert result["state"] == "budget_paused"
    assert result["step"] == 1
    assert result["simulated_usd"] == 0


def test_concurrent_ticks_do_not_duplicate_steps_or_mock_cost(client, ready):
    from concurrent.futures import ThreadPoolExecutor

    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: tick(), range(10)))
    result = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert result["state"] == "completed_mock"
    assert result["step"] == 6
    assert result["simulated_usd"] == 0.002
    assert len(client.get(f"/api/v1/jobs/{job['id']}/events").json()) == 6
