"""Batch management through real LangGraph interruptions, synthetic media only."""

import copy
import io
import json
import socket
import zipfile
from pathlib import Path

import pytest

from mouse_harness import analysis_worker, batch_queue
from mouse_harness.batch_api import Start, start_round
from mouse_harness.config import data_root
from mouse_harness.domain import DomainError
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.graph_definition import defaults
from mouse_harness.store import connect, encode


@pytest.fixture(autouse=True)
def no_cloud(monkeypatch):
    original = socket.socket.connect

    def blocked(sock, address):
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1", "localhost"}:
            return original(sock, address)
        raise AssertionError("Batch offline tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.delenv("MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED", raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "offline-dummy-not-a-key")


def made(client, count=3):
    project = client.post("/api/v1/projects", json={"name": "批量验收", "mode": "offline"}).json()
    response = client.post("/api/v1/batches", json={"project_id": project["id"], "name": "离线批量测试"})
    assert response.status_code == 200, response.text
    result = client.post(f"/api/v1/batches/{response.json()['id']}/fixtures", json={"count": count})
    assert result.status_code == 200, result.text
    return result.json()


def get(client, batch):
    return client.get(f"/api/v1/batches/{batch['id']}").json()


def freeze(client, batch, sample_count=2, **changes):
    config = client.get("/api/v1/graph/config").json()
    if config["revision"] == 0:
        assert (
            client.put(
                "/api/v1/graph/config",
                json={"expected_revision": 0, "content": defaults(identity_policy="repair")},
            ).status_code
            == 200
        )
    body = {
        "expected_revision": batch["revision"],
        "expected_graph_revision": client.get("/api/v1/graph/config").json()["revision"],
        "text": "找理毛和追逐，前2秒，每段1秒",
        "sample_item_ids": [r["id"] for r in batch["items"][:sample_count]],
        "budget_usd": 0,
    }
    body.update(changes)
    result = client.post(f"/api/v1/batches/{batch['id']}/plan", json=body)
    assert result.status_code == 200, result.text
    return result.json()


def start_body(batch, phase="sample"):
    return {
        "plan_sha256": batch["plan"]["sha256"],
        "phase": phase,
        "mode": batch["plan"]["mode"],
        "confirm": True,
        "request_id": "confirm-batch-" + phase,
        "budget_usd": batch["plan"]["budget_usd"],
    }


def start(client, batch, phase="sample"):
    result = client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch, phase))
    assert result.status_code == 200, result.text
    return result.json()


def drain():
    for _ in range(150):
        if analysis_worker.process_one():
            continue
        if batch_queue.process_one():
            continue
        return
    pytest.fail("Batch queue failed to reach a stable pause/end")


def review_body(batch, **changes):
    sample = next(r for r in batch["rounds"] if r["phase"] == "sample")
    body = {
        "plan_sha256": batch["plan"]["sha256"],
        "results_sha256": sample["results_sha256"],
        "decision": "passed",
        "review_kind": "offline_software",
        "note": "合成素材仅用于软件验收，不作为真实行为效果证据。",
    }
    body.update(changes)
    return body


def test_batch_async_samples_review_then_scale_exact_exports(client):
    batch = freeze(client, made(client))
    assert batch["plan"]["acceptance_policy"] == "user_manual_review_before_scale"
    assert batch["plan"]["max_generation_calls"] == 24
    assert batch["plan"]["route"] == "vertex_batch_gcs"
    assert not batch["rounds"] and batch["actual_cloud_calls"] == 0
    assert (
        client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch, "scale")).status_code
        == 409
    )
    batch = start(client, batch)
    assert len(batch["rounds"][0]["runs"]) == 2
    assert analysis_worker.process_one() and analysis_worker.process_one()
    paused = get(client, batch)
    assert {r["state"] for r in paused["rounds"][0]["runs"]} == {"awaiting_batch"}
    analysis_worker.recover_interrupted()
    assert {r["state"] for r in get(client, batch)["rounds"][0]["runs"]} == {"awaiting_batch"}
    assert batch_queue.process_one()  # prepare one job for two requests
    prepared = get(client, batch)
    assert prepared["jobs"][0]["row_count"] == 2 and prepared["jobs"][0]["state"] == "prepared"
    drain()
    batch = get(client, batch)
    assert batch["rounds"][0]["status"] == "completed", batch
    assert [j["stage"] for j in batch["jobs"]] == [
        "identity_repair",
        "identity_review",
        "behavior_detect",
        "event_refine",
    ]
    assert all(j["row_count"] == 2 for j in batch["jobs"])
    assert sum(r["graph_model_calls"] for r in batch["rounds"][0]["runs"]) == 8
    assert all(len(r["artifacts"]) == 2 for r in batch["rounds"][0]["runs"])
    assert (
        client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch, "scale")).status_code
        == 409
    )
    approved = client.post(f"/api/v1/batches/{batch['id']}/review", json=review_body(batch))
    assert approved.status_code == 200, approved.text
    batch = start(client, approved.json(), "scale")
    drain()
    final = get(client, batch)
    assert [r["status"] for r in final["rounds"]] == ["completed", "completed"]
    assert len(final["rounds"][1]["runs"]) == 1
    assert final["actual_cloud_calls"] == final["actual_model_usd"] == 0
    artifacts = [a for rd in final["rounds"] for r in rd["runs"] for a in r["artifacts"]]
    assert len(artifacts) == 6
    for artifact in artifacts:
        download = client.get("/api/v1" + artifact["download_url"])
        assert download.status_code == 200
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            assert set(archive.namelist()) == {"annotation.json", "tracks.json", "metadata.json", "clip.mp4"}
            assert archive.testzip() is None
            annotation = json.loads(archive.read("annotation.json"))
            assert annotation["annotation_origin"] == "integration_test_fixture"
    with connect() as db:
        assert db.execute("SELECT count(*) FROM graph_calls").fetchone()[0] == 12
        assert db.execute("SELECT count(*) FROM harness_calls").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM analysis_attempts").fetchone()[0] == 0
    manifest = client.get(f"/api/v1/batches/{batch['id']}/manifest")
    assert manifest.status_code == 200 and manifest.json()["id"] == batch["id"]


def test_batch_freezes_prompts_and_initial_confirmation_is_idempotent(client):
    batch = freeze(client, made(client, 1), 1)
    body = start_body(batch)
    first = start(client, batch)
    again = client.post(f"/api/v1/batches/{batch['id']}/start", json=body)
    assert again.status_code == 200
    assert again.json()["rounds"][0]["id"] == first["rounds"][0]["id"]
    config = client.get("/api/v1/graph/config").json()
    config["content"]["prompts"]["system"] += "\nLater version must not enter this frozen batch."
    assert (
        client.put(
            "/api/v1/graph/config",
            json={"expected_revision": config["revision"], "content": config["content"]},
        ).status_code
        == 200
    )
    drain()
    with connect() as db:
        snapshots = [json.loads(r[0]) for r in db.execute("SELECT snapshot FROM analysis_runs")]
        assert all(s["graph_digest"] == batch["plan"]["graph_digest"] for s in snapshots)
        assert all("Later version" not in s["plan"]["system_prompts"]["system"] for s in snapshots)
    changed = copy.deepcopy(body)
    changed["request_id"] += "-other"
    assert client.post(f"/api/v1/batches/{batch['id']}/start", json=changed).status_code == 409
    assert client.post(f"/api/v1/batches/{batch['id']}/fixtures", json={"count": 1}).status_code == 409


def test_batch_review_refuses_premature_stale_and_biological_fixture_claim(client):
    batch = start(client, freeze(client, made(client, 1), 1))
    assert client.post(f"/api/v1/batches/{batch['id']}/review", json=review_body(batch)).status_code == 409
    drain()
    batch = get(client, batch)
    for changes in (
        {"review_kind": "human_behavior"},
        {"results_sha256": "0" * 64},
        {"plan_sha256": "0" * 64},
    ):
        assert (
            client.post(
                f"/api/v1/batches/{batch['id']}/review", json=review_body(batch, **changes)
            ).status_code
            == 409
        )
    assert (
        client.post(
            f"/api/v1/batches/{batch['id']}/review", json=review_body(batch, decision="rejected")
        ).status_code
        == 200
    )
    assert client.post(f"/api/v1/batches/{batch['id']}/review", json=review_body(batch)).status_code == 409
    assert (
        client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch, "scale")).status_code
        == 409
    )


def test_batch_unknown_receipt_no_repeat_and_other_item_failure_visible(client):
    batch = start(client, freeze(client, made(client, 2)))
    assert analysis_worker.process_one() and analysis_worker.process_one()
    assert batch_queue.process_one() and batch_queue.process_one()
    with connect() as db:
        job = db.execute("SELECT * FROM vertex_batch_jobs").fetchone()
        record = json.loads(job["record"])
        wire = json.loads(db.execute("SELECT wire_request FROM vertex_batch_requests LIMIT 1").fetchone()[0])
        # An unknown echoed request fails the whole import atomically.
        wire["generationConfig"]["temperature"] = 0.125
        Path(record["output_file"]).write_text(
            encode({"request": wire, "response": {}, "status": ""}) + "\n", encoding="utf-8"
        )
    assert batch_queue.process_one()
    drain()
    final = get(client, batch)
    assert final["rounds"][0]["status"] == "needs_attention"
    assert {r["state"] for r in final["rounds"][0]["runs"]} == {"outcome_unknown"}
    assert len(final["jobs"]) == 1
    assert not batch_queue.process_one()
    assert all(not r["artifacts"] for r in final["rounds"][0]["runs"])


def test_batch_saved_output_survives_worker_restart_without_regeneration(client):
    batch = start(client, freeze(client, made(client, 1), 1))
    assert analysis_worker.process_one()
    assert batch_queue.process_one() and batch_queue.process_one()
    with connect() as db:
        job = db.execute("SELECT * FROM vertex_batch_jobs").fetchone()
        record = json.loads(job["record"])
        row = db.execute("SELECT * FROM vertex_batch_requests").fetchone()
        call = json.loads(db.execute("SELECT record FROM graph_calls").fetchone()[0])
    response = OfflineProvider().generate(call["payload"])
    Path(record["output_file"]).write_text(
        encode({"request": json.loads(row["wire_request"]), "response": response, "status": ""}) + "\n",
        encoding="utf-8",
    )

    class MustNotGenerate:
        def generate(self, payload):
            raise AssertionError("A saved complete output must be reused")

    analysis_worker.recover_interrupted()
    assert batch_queue.process_one(MustNotGenerate())
    drain()
    final = get(client, batch)
    assert final["rounds"][0]["status"] == "completed", final
    assert len(final["jobs"]) == 4


def test_batch_real_input_plan_cannot_enter_offline_or_unverified_cloud(client):
    source = made(client, 1)
    with connect() as db:
        report = json.loads(
            db.execute("SELECT report FROM inputs WHERE id=?", (source["items"][0]["input_id"],)).fetchone()[
                0
            ]
        )
    project_id = source["project_id"]
    registered = client.post(
        f"/api/v1/projects/{project_id}/inputs", json={"paths": [f["path"] for f in report["files"]]}
    ).json()
    target = client.post(
        "/api/v1/batches", json={"project_id": project_id, "name": "真实路径准备，不发送"}
    ).json()
    attached = client.post(
        f"/api/v1/batches/{target['id']}/items", json={"input_id": registered["id"], "label": "素材A"}
    )
    assert attached.status_code == 200, attached.text
    target = freeze(client, attached.json(), 1, budget_usd=1)
    assert target["plan"]["mode"] == "vertex_batch"
    response = client.post(f"/api/v1/batches/{target['id']}/start", json=start_body(target))
    assert response.status_code == 409 and response.json()["error_code"] == "BATCH_CAPABILITY_PENDING"
    wrong = start_body(target)
    wrong.update(mode="offline_fixture", budget_usd=0)
    assert client.post(f"/api/v1/batches/{target['id']}/start", json=wrong).status_code == 409
    assert get(client, target)["rounds"] == []
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM vertex_batch_jobs").fetchone()[0] == 0


def test_batch_cancel_pending_does_not_process_remaining_items(client):
    batch = start(client, freeze(client, made(client, 2)))
    assert analysis_worker.process_one()
    result = client.post(f"/api/v1/batches/{batch['id']}/cancel", json={})
    assert result.status_code == 200
    drain()
    assert {r["state"] for r in get(client, batch)["rounds"][0]["runs"]} == {"cancelled"}
    assert get(client, batch)["jobs"] == []


@pytest.mark.parametrize("running", [False, True])
def test_batch_cancel_after_grouping_stops_all_new_generations(client, running):
    batch = start(client, freeze(client, made(client, 2)))
    assert analysis_worker.process_one() and analysis_worker.process_one()
    assert batch_queue.process_one()
    if running:
        assert batch_queue.process_one()
    response = client.post(f"/api/v1/batches/{batch['id']}/cancel", json={})
    assert response.status_code == 200

    class MustNotGenerate:
        def generate(self, payload):
            pytest.fail("Cancelled local batch must not start any row")

    assert not batch_queue.process_one(MustNotGenerate())
    final = get(client, batch)
    assert final["cancel_requested"]
    assert final["jobs"][0]["state"] == "cancelled"
    assert {r["state"] for r in final["rounds"][0]["runs"]} == {"cancelled"}
    assert client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch)).status_code == 409


def test_batch_clone_reuses_registered_sources_without_old_approval(client):
    original = freeze(client, made(client, 2))
    clone = client.post(f"/api/v1/batches/{original['id']}/clone", json={"name": "重测流程的新批次"})
    assert clone.status_code == 200, clone.text
    value = clone.json()
    assert value["id"] != original["id"] and value["plan"] is None
    assert value["rounds"] == value["acceptances"] == []
    assert {r["input_id"] for r in value["items"]} == {r["input_id"] for r in original["items"]}
    assert {r["id"] for r in value["items"]}.isdisjoint(r["id"] for r in original["items"])
    with connect() as db:
        assert db.execute("SELECT count(*) FROM inputs").fetchone()[0] == 2


def test_batch_reviewed_result_changed_blocks_scale(client):
    batch = start(client, freeze(client, made(client, 2), 1))
    drain()
    batch = get(client, batch)
    assert client.post(f"/api/v1/batches/{batch['id']}/review", json=review_body(batch)).status_code == 200
    with connect() as db:
        path = db.execute("SELECT archive_path FROM conversation_artifacts LIMIT 1").fetchone()[0]
    Path(path).write_bytes(b"changed-after-review")
    response = client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch, "scale"))
    assert response.status_code == 409 and response.json()["error_code"] == "BATCH_REVIEW_INVALID"
    assert len(get(client, batch)["rounds"]) == 1


def test_batch_round_confirmation_never_approves_later_user_graph_gate(client):
    config = client.get("/api/v1/graph/config").json()
    graph = defaults(identity_policy="repair")
    graph["nodes"].append({"id": "manual_batch_gate", "type": "human_review", "label": "身份提交后人工确认"})
    graph["edges"] = [
        e
        for e in graph["edges"]
        if not (e["source"] == "commit_identity" and e["target"] == "behavior_detect")
    ]
    graph["edges"] += [
        {"source": "commit_identity", "target": "manual_batch_gate", "condition": "always"},
        {"source": "manual_batch_gate", "target": "behavior_detect", "condition": "always"},
    ]
    assert (
        client.put(
            "/api/v1/graph/config", json={"expected_revision": config["revision"], "content": graph}
        ).status_code
        == 200
    )
    batch = start(client, freeze(client, made(client, 1), 1))
    drain()
    paused = get(client, batch)
    run = paused["rounds"][0]["runs"][0]
    assert run["state"] == "awaiting_confirmation" and run["graph_model_calls"] == 2
    # Retrying the batch's initial authorization may recover initial setup only.
    response = client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch))
    assert response.status_code == 200
    assert not analysis_worker.process_one()
    url = f"/api/v1/conversations/{run['conversation_id']}/runs/{run['id']}/graph"
    state = client.get(url).json()
    assert state["interrupts"][0]["value"]["kind"] == "human_review"
    confirmation = {
        "graph_digest": state["graph_digest"],
        "confirm_offline": True,
        "interrupt_id": state["interrupts"][0]["id"],
    }
    assert client.post(url + "/confirm", json=confirmation).status_code == 200
    drain()
    assert get(client, batch)["rounds"][0]["status"] == "completed"


def test_batch_partial_row_failure_preserves_other_item_results(client):
    batch = start(client, freeze(client, made(client, 2)))
    assert analysis_worker.process_one() and analysis_worker.process_one()
    assert batch_queue.process_one() and batch_queue.process_one()
    with connect() as db:
        job = db.execute("SELECT * FROM vertex_batch_jobs").fetchone()
        record = json.loads(job["record"])
        rows = list(db.execute("SELECT * FROM vertex_batch_requests ORDER BY id"))
        calls = {
            r["id"]: json.loads(
                db.execute("SELECT record FROM graph_calls WHERE id=?", (r["id"],)).fetchone()[0]
            )
            for r in rows
        }
    output = [
        encode(
            {
                "request": json.loads(rows[0]["wire_request"]),
                "status": {"code": 7, "message": "fixture row rejection"},
            }
        ),
        encode(
            {
                "request": json.loads(rows[1]["wire_request"]),
                "response": OfflineProvider().generate(calls[rows[1]["id"]]["payload"]),
                "status": "",
            }
        ),
    ]
    Path(record["output_file"]).write_text("\n".join(output) + "\n", encoding="utf-8")
    drain()
    result = get(client, batch)
    assert {r["state"] for r in result["rounds"][0]["runs"]} == {"failed", "completed"}
    assert result["rounds"][0]["status"] == "needs_attention"
    assert len(next(r for r in result["rounds"][0]["runs"] if r["state"] == "completed")["artifacts"]) == 2
    assert not next(r for r in result["rounds"][0]["runs"] if r["state"] == "failed")["artifacts"]
    assert client.post(f"/api/v1/batches/{batch['id']}/review", json=review_body(result)).status_code == 409


def test_batch_changed_source_stops_before_any_request(client):
    batch = freeze(client, made(client, 1), 1)
    with connect() as db:
        report = json.loads(db.execute("SELECT report FROM inputs").fetchone()[0])
    Path(next(f["path"] for f in report["files"] if f["name"] == "metadata.json")).write_text(
        "{}", encoding="utf-8"
    )
    response = client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch))
    assert response.status_code == 422 and response.json()["error_code"] == "EXPORT_SOURCE_CHANGED"
    assert get(client, batch)["rounds"] == []


def test_batch_wrong_input_project_and_duplicate_or_missing_samples(client):
    one, other = made(client, 1), made(client, 1)
    assert (
        client.post(
            f"/api/v1/batches/{one['id']}/items",
            json={"input_id": other["items"][0]["input_id"], "label": "跨项目"},
        ).status_code
        == 409
    )
    cfg = client.get("/api/v1/graph/config").json()
    payload = {
        "expected_revision": one["revision"],
        "expected_graph_revision": cfg["revision"],
        "text": "找理毛，前2秒，每段1秒",
        "sample_item_ids": ["not-in-batch"],
        "budget_usd": 0,
    }
    assert client.post(f"/api/v1/batches/{one['id']}/plan", json=payload).status_code == 422
    payload["sample_item_ids"] = [one["items"][0]["id"]] * 2
    assert client.post(f"/api/v1/batches/{one['id']}/plan", json=payload).status_code == 422


def test_batch_start_requires_explicit_confirmation_schema(client):
    batch = freeze(client, made(client, 1), 1)
    payload = start_body(batch)
    payload["confirm"] = False
    assert client.post(f"/api/v1/batches/{batch['id']}/start", json=payload).status_code == 422
    with pytest.raises(DomainError):
        bad = start_body(batch)
        bad["budget_usd"] = 3
        start_round(batch["id"], Start(**bad))
    assert get(client, batch)["rounds"] == []


def test_batch_gate_uses_immutable_hash_not_reformatted_prompt(client):
    batch = freeze(client, made(client, 1), 1)
    with connect() as db:
        plan = json.loads(
            db.execute("SELECT plan FROM analysis_batches WHERE id=?", (batch["id"],)).fetchone()[0]
        )
        plan["text"] += " changed"
        db.execute("UPDATE analysis_batches SET plan=? WHERE id=?", (encode(plan), batch["id"]))
    response = client.post(f"/api/v1/batches/{batch['id']}/start", json=start_body(batch))
    assert response.status_code == 409 and response.json()["error_code"] == "BATCH_PLAN_CONFLICT"
    assert not any((data_root() / "batch_jobs").glob("*"))
