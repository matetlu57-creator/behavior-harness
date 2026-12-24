"""Real StateGraph/checkpoints, synthetic media, no external transport."""

import copy
import hashlib
import json
import socket
import zipfile
from pathlib import Path

import pytest

from mouse_harness import analysis_worker
from mouse_harness.config import data_root
from mouse_harness.graph_definition import defaults as graph_defaults
from mouse_harness.graph_runtime import drive
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect
from mouse_harness.workflow_prompts import digest


def defaults():
    """Keep coverage of frozen identity-first runs after the new default changes."""
    return graph_defaults(identity_policy="repair")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    original = socket.socket.connect

    def blocked(sock, address):
        # Windows' asyncio socketpair uses loopback even for an in-process ASGI client.
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1", "localhost"}:
            return original(sock, address)
        raise AssertionError("Offline workflow attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "offline-test-must-never-be-used")


@pytest.fixture
def offline(client):
    conv = client.post("/api/v1/conversations", json={"title": "LangGraph离线验收"}).json()
    reply = client.post(f"/api/v1/conversations/{conv['id']}/graph-fixture", json={})
    assert reply.status_code == 200, reply.text
    return conv, reply.json()


def prepare(client, offline, request="graph-plan-request-123", text="找理毛，前2秒，每段1秒"):
    conv = offline[0]
    config = client.get("/api/v1/graph/config").json()
    if config["revision"] == 0:
        config = publish(client, defaults())
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/graph-plan",
        json={"text": text, "expected_config_revision": config["revision"], "request_id": request},
    )
    assert response.status_code == 200, response.text
    return response.json()["run"]


def graph(client, offline, run):
    response = client.get(f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph")
    assert response.status_code == 200, response.text
    return response.json()


def latest(client, offline):
    return client.get(f"/api/v1/conversations/{offline[0]['id']}").json()["runs"][-1]


def confirm(client, offline, run):
    current = graph(client, offline, run)
    token = (
        current["interrupts"][0]["id"]
        if current["interrupts"]
        else latest(client, offline)["confirmed_interrupt_id"]
    )
    response = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph/confirm",
        json={"graph_digest": run["graph_digest"], "confirm_offline": True, "interrupt_id": token},
    )
    assert response.status_code == 200, response.text
    return response.json()


def publish(client, content):
    revision = client.get("/api/v1/graph/config").json()["revision"]
    response = client.put("/api/v1/graph/config", json={"expected_revision": revision, "content": content})
    assert response.status_code == 200, response.text
    return response.json()


def insert_gate(content, after, target, kind="local_check"):
    content = copy.deepcopy(content)
    content["nodes"].append({"id": "user_gate", "type": kind, "label": "用户指定检查"})
    content["edges"] = [e for e in content["edges"] if not (e["source"] == after and e["target"] == target)]
    content["edges"] += [
        {"source": after, "target": "user_gate", "condition": "always"},
        {"source": "user_gate", "target": target, "condition": "always"},
    ]
    return content


def test_exact_edited_prompts_real_graph_confirmation_and_four_files(client, offline):
    content = defaults()
    content["prompts"]["system"] += "\nUSER_EDITED_SYSTEM_20261027\n"
    content["prompts"]["stages"]["identity_repair"] += "\nUSER_EDITED_REPAIR_20261027\n"
    published = publish(client, content)
    run = prepare(client, offline)
    assert run["state"] == "awaiting_confirmation"
    assert run["graph_config_revision"] == published["revision"]
    initial = graph(client, offline, run)
    assert initial["interrupts"][0]["value"]["graph_digest"] == run["graph_digest"]
    assert initial["model_calls"] == [] and initial["nodes"] == []
    assert {"identity_repair", "identity_review", "behavior_detect", "event_refine"} <= set(
        initial["compiled"]["nodes"]
    )
    assert (data_root() / "langgraph.sqlite3").is_file()
    assert not analysis_worker.process_one(), "unconfirmed graph must not dispatch"
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert result["provider_calls"] == 0 and result["graph_model_calls"] == 4
    assert result["estimated_cost_usd"] == 0 and result["reserved_usd"] == 0
    assert len(result["artifacts"]) == 1
    trace = graph(client, offline, run)
    assert trace["cloud_calls"] == trace["billed_usd"] == 0
    assert [n["node"] for n in trace["nodes"]] == [n["id"] for n in content["nodes"]]
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM harness_calls").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM analysis_attempts").fetchone()[0] == 0
        rows = db.execute("SELECT record FROM graph_calls ORDER BY rowid").fetchall()
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
    records = [json.loads(row[0]) for row in rows]
    for record in records:
        system = record["payload"]["systemInstruction"]
        assert system["parts"][0]["text"].count("USER_EDITED_SYSTEM_20261027") == 1
        assert record["rendered_system_sha256"] == digest(system)
        assert not record["cloud_dispatched"]
    assert "USER_EDITED_REPAIR_20261027" in records[0]["payload"]["systemInstruction"]["parts"][0]["text"]
    assert "USER_EDITED_REPAIR_20261027" not in records[1]["payload"]["systemInstruction"]["parts"][0]["text"]
    assert all(x["role"] == "user" for x in records[1]["payload"]["contents"]), (
        "review must have fresh context"
    )
    content["prompts"]["system"] += "POST_RUN_EDIT"
    publish(client, content)
    assert "POST_RUN_EDIT" not in snapshot["plan"]["system_prompts"]["system"]
    artifact = result["artifacts"][0]
    response = client.get("/api/v1" + artifact["download_url"])
    assert response.status_code == 200
    import io

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert sorted(archive.namelist()) == ["annotation.json", "clip.mp4", "metadata.json", "tracks.json"]
        annotation = json.loads(archive.read("annotation.json"))
        metadata = json.loads(archive.read("metadata.json"))
        tracks = json.loads(archive.read("tracks.json"))
        assert annotation["annotation_origin"] == "integration_test_fixture"
        assert annotation["identity_status"] == "offline_fixture_program_validated"
        assert metadata["clip"]["frame_count"] == len(tracks) == 12
        assert {d["track_id"] for f in tracks for d in f["detections"]} == {11, 12, 13}
        assert all(len(d["keypoints"]) == 7 for f in tracks for d in f["detections"])
    confirm(client, offline, run)
    assert not analysis_worker.process_one()
    assert len(latest(client, offline)["artifacts"]) == 1


@pytest.mark.parametrize(
    "after,target", [("identity_repair", "identity_review"), ("commit_identity", "behavior_detect")]
)
def test_user_edge_changes_actual_execution_order(client, offline, after, target):
    content = insert_gate(defaults(), after, target)
    publish(client, content)
    run = prepare(client, offline)
    confirm(client, offline, run)
    analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "completed", result
    nodes = [x["node"] for x in graph(client, offline, run)["nodes"]]
    assert nodes.index("user_gate") == nodes.index(after) + 1
    assert nodes.index(target) == nodes.index("user_gate") + 1


def test_human_gate_and_initial_interrupt_survive_fresh_compilation(client, offline):
    publish(client, insert_gate(defaults(), "commit_identity", "behavior_detect", "human_review"))
    run = prepare(client, offline)
    # Every API read/worker execution reopens a new SQLite saver and compiled graph.
    analysis_worker.recover_interrupted()
    assert latest(client, offline)["state"] == "awaiting_confirmation"
    first_interrupt = graph(client, offline, run)["interrupts"][0]["id"]
    confirm(client, offline, run)
    analysis_worker.process_one()
    pending = latest(client, offline)
    assert pending["state"] == "awaiting_confirmation" and pending["graph_model_calls"] == 2
    assert graph(client, offline, run)["interrupts"][0]["value"]["kind"] == "human_review"
    stale = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph/confirm",
        json={"graph_digest": run["graph_digest"], "confirm_offline": True, "interrupt_id": first_interrupt},
    )
    assert stale.status_code == 200 and stale.json()["state"] == "awaiting_confirmation"
    assert not analysis_worker.process_one(), "replayed first consent must not approve the later human gate"
    wrong = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph/confirm",
        json={
            "graph_digest": run["graph_digest"],
            "confirm_offline": True,
            "interrupt_id": "unseen-interrupt",
        },
    )
    assert wrong.status_code == 409 and wrong.json()["error_code"] == "GRAPH_INTERRUPT_STALE"
    analysis_worker.recover_interrupted()
    confirm(client, offline, run)
    analysis_worker.process_one()
    final = latest(client, offline)
    assert final["state"] == "completed" and final["graph_model_calls"] == 4
    assert final["identity_revisions"] == 1


def test_invalid_bypass_cycle_and_unknown_node_are_rejected(client):
    bad = defaults()
    bad["edges"][0]["target"] = "export_files"
    assert client.post("/api/v1/graph/config/validate", json={"content": bad}).status_code == 422
    bad = defaults()
    bad["nodes"][0]["type"] = "arbitrary_python"
    assert (
        client.put("/api/v1/graph/config", json={"expected_revision": 0, "content": bad}).status_code == 422
    )
    bad = defaults()
    bad["edges"][-1]["target"] = "identity_repair"
    assert client.post("/api/v1/graph/config/validate", json={"content": bad}).status_code == 422
    assert client.get("/api/v1/graph/config").json()["revision"] == 0


def test_confirmed_current_interrupt_can_resume_after_worker_handoff_crash(client, offline):
    run = prepare(client, offline)
    token = graph(client, offline, run)["interrupts"][0]["id"]
    confirm(client, offline, run)
    # Worker claimed the queue row but exited before resuming LangGraph's gate.
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='validating' WHERE id=?", (run["id"],))
    analysis_worker.recover_interrupted()
    assert latest(client, offline)["state"] == "interrupted"
    assert graph(client, offline, run)["interrupts"][0]["id"] == token
    assert graph(client, offline, run)["model_calls"] == []
    resumed = confirm(client, offline, run)
    assert resumed["state"] == "queued"
    assert analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "completed" and result["graph_model_calls"] == 4


def test_confirmation_digest_cancel_and_config_conflict(client, offline):
    config = publish(client, defaults())
    assert (
        client.put("/api/v1/graph/config", json={"expected_revision": 0, "content": defaults()}).status_code
        == 409
    )
    run = prepare(client, offline)
    path = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}"
    assert (
        client.post(
            path + "/graph/confirm",
            json={"graph_digest": "0" * 64, "confirm_offline": True, "interrupt_id": "stale-test-token"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            path + "/graph/confirm",
            json={
                "graph_digest": config["sha256"],
                "confirm_offline": False,
                "interrupt_id": "stale-test-token",
            },
        ).status_code
        == 422
    )
    assert client.post(path + "/cancel").json()["state"] == "cancelled"
    assert (
        client.post(
            path + "/graph/confirm",
            json={
                "graph_digest": config["sha256"],
                "confirm_offline": True,
                "interrupt_id": "stale-test-token",
            },
        ).status_code
        == 409
    )
    assert not analysis_worker.process_one()


def test_unregistered_input_and_cloud_consent_are_rejected(client):
    conv = client.post("/api/v1/conversations", json={}).json()
    payload = {"text": "找理毛", "expected_config_revision": 0, "request_id": "offline-input-reject-123"}
    assert client.post(f"/api/v1/conversations/{conv['id']}/graph-plan", json=payload).status_code == 422
    payload["authorize_cloud"] = True
    assert client.post(f"/api/v1/conversations/{conv['id']}/graph-plan", json=payload).status_code == 422


def test_response_replay_after_node_checkpoint_loss_does_not_generate_again(client, offline, monkeypatch):
    from mouse_harness.graph_runtime import Runtime

    run = prepare(client, offline)
    confirm(client, offline, run)
    original_generate, original_model = OfflineProvider.generate, Runtime.model
    generated, crash = [], [True]

    def recorded(self, payload):
        generated.append(payload)
        return original_generate(self, payload)

    def crash_after_response(self, *args):
        result = original_model(self, *args)
        if crash[0]:
            crash[0] = False
            raise SystemExit("simulate worker exit after saved response but before node checkpoint")
        return result

    monkeypatch.setattr(OfflineProvider, "generate", recorded)
    monkeypatch.setattr(Runtime, "model", crash_after_response)
    with pytest.raises(SystemExit):
        analysis_worker.process_one()
    assert len(generated) == 1
    analysis_worker.recover_interrupted()
    assert latest(client, offline)["state"] == "interrupted"
    confirm(client, offline, run)
    analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert len(generated) == 4, "saved response must be reused when the interrupted node restarts"
    assert len(result["artifacts"]) == 1 and result["identity_revisions"] == 1


def test_unknown_simulated_operation_is_not_retried(client, offline):
    class Unknown(OfflineProvider):
        def generate(self, payload):
            raise RuntimeError("fixture response deliberately lost")

    run = prepare(client, offline)
    confirm(client, offline, run)
    drive(run["id"], provider=Unknown())
    with connect() as db:
        before = db.execute("SELECT COUNT(*) FROM graph_calls").fetchone()[0]
    drive(run["id"], provider=Unknown())
    assert latest(client, offline)["state"] == "outcome_unknown"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM graph_calls").fetchone()[0] == before == 1


def test_source_files_unchanged_and_hashes_bound(client, offline):
    report = offline[1]["input"]
    before = {
        item["path"]: hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() for item in report["files"]
    }
    run = prepare(client, offline)
    confirm(client, offline, run)
    analysis_worker.process_one()
    assert latest(client, offline)["state"] == "completed"
    assert before == {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in before}


@pytest.mark.parametrize("scenario,expected_calls,identities", [("tool", 5, 1), ("evidence", 7, 2)])
def test_native_tool_continuation_and_bounded_evidence_use_graph_edges(
    client, offline, scenario, expected_calls, identities
):
    from test_identity_workflow import StageProvider

    class Fixture(StageProvider):
        requests = []

    Fixture.scenario = scenario
    run = prepare(client, offline)
    confirm(client, offline, run)
    drive(run["id"], provider=Fixture({}))
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert result["graph_model_calls"] == expected_calls and result["identity_revisions"] == identities
    nodes = [n["node"] for n in graph(client, offline, run)["nodes"]]
    assert "__tool_dispatch" in nodes
    if scenario == "tool":
        continued = [p for r in Fixture.requests for c in r["contents"] for p in c["parts"]]
        assert any(p.get("thoughtSignature") == "opaque-signature" for p in continued)
        assert any(p.get("nativeVideoContext") == {"step_list": [{"opaque": 42}]} for p in continued)
        assert any(p.get("functionResponse", {}).get("id") == "fc-memory" for p in continued)
    else:
        assert "__evidence_refresh" in nodes
        assert nodes.count("identity_repair") == 2
        with connect() as db:
            assert (
                db.execute(
                    "SELECT COUNT(*) FROM harness_checkpoints WHERE run_id=? AND stage='identity_guard' AND state='invalidated'",
                    (run["id"],),
                ).fetchone()[0]
                == 1
            )


def test_no_candidate_branch_skips_refine_and_all_local_exports(client, offline):
    class Empty(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            value = json.loads(body["candidates"][0]["content"]["parts"][0]["text"])
            if "candidates" in value:
                value["candidates"] = []
                value["coverage"] = [{**c, "decision": "no_event_observed"} for c in value["coverage"]]
                body["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(value)
            return body

    run = prepare(client, offline)
    confirm(client, offline, run)
    drive(run["id"], provider=Empty())
    result = latest(client, offline)
    assert result["state"] == "completed" and result["graph_model_calls"] == 3
    assert result["artifacts"] == []
    assert "event_refine" not in [n["node"] for n in graph(client, offline, run)["nodes"]]


def test_per_scope_limit_stops_without_hidden_continuation(client, offline):
    config = defaults()
    config["limits"]["calls_per_chunk"] = 1
    publish(client, config)
    run = prepare(client, offline)
    confirm(client, offline, run)
    analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "budget_paused" and result["graph_model_calls"] == 1
    assert result["provider_calls"] == 0 and result["artifacts"] == []


def test_worker_crash_without_response_is_immediately_unknown_on_restart(client, offline):
    class Exit(OfflineProvider):
        def generate(self, payload):
            raise SystemExit("fixture worker exit before response")

    run = prepare(client, offline)
    confirm(client, offline, run)
    with pytest.raises(SystemExit):
        drive(run["id"], provider=Exit())
    analysis_worker.recover_interrupted()
    result = latest(client, offline)
    assert result["state"] == "outcome_unknown"
    response = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph/confirm",
        json={
            "graph_digest": run["graph_digest"],
            "confirm_offline": True,
            "interrupt_id": "stale-test-token",
        },
    )
    assert response.status_code == 409
    assert not analysis_worker.process_one()
    assert len(graph(client, offline, run)["model_calls"]) == 1


def test_default_cloud_pause_blocks_legacy_api_and_queued_dispatch(client, offline, monkeypatch):
    monkeypatch.delenv("MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED", raising=False)
    run = prepare(client, offline)
    response = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs",
        json={
            "plan_id": run["plan_id"],
            "budget_usd": 0.5,
            "authorize_cloud": True,
            "request_id": "legacy-pause-123",
        },
    )
    assert response.status_code == 409 and response.json()["error_code"] == "CLOUD_PAUSED"
    legacy_job = client.post(
        "/api/v1/jobs",
        json={
            "project_id": offline[0]["project_id"],
            "budget_usd": 0.01,
            "expected_workflow_version": 1,
            "expected_behavior_version": 1,
            "expected_prompt_versions": {},
            "request_id": "legacy-mock-pause-123",
        },
    )
    assert legacy_job.status_code == 409 and legacy_job.json()["error_code"] == "LEGACY_WORKFLOW_PAUSED"
    with connect() as db:
        row = db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
        snapshot = json.loads(row[0])
        snapshot["analysis_contract"] = "identity_first_v1"
        db.execute(
            "UPDATE analysis_runs SET snapshot=?,state='queued' WHERE id=?", (json.dumps(snapshot), run["id"])
        )
    assert analysis_worker.process_one()
    assert latest(client, offline)["state"] == "interrupted"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM graph_calls").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM harness_calls").fetchone()[0] == 0


def test_changed_fixture_is_rejected_before_any_model_step(client, offline):
    run = prepare(client, offline)
    item = next(i for i in offline[1]["input"]["files"] if i["name"] == "tracks.json")
    path = Path(item["path"])
    path.write_bytes(path.read_bytes() + b"\n")
    confirm(client, offline, run)
    analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "failed" and result["graph_model_calls"] == 0
    assert graph(client, offline, run)["model_calls"] == []
    assert result["artifacts"] == []


def test_complete_export_receipt_recovers_missing_index_without_regeneration(client, offline, monkeypatch):
    from contextlib import contextmanager
    import sqlite3

    original = analysis_worker.connect
    fail_once = [True]

    class Connection:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, key):
            return getattr(self.db, key)

        def execute(self, sql, *args):
            if "INSERT INTO conversation_artifacts" in sql and fail_once[0]:
                fail_once[0] = False
                raise sqlite3.OperationalError("fixture index write failure after immutable receipt")
            return self.db.execute(sql, *args)

    @contextmanager
    def flaky():
        with original() as db:
            yield Connection(db)

    monkeypatch.setattr(analysis_worker, "connect", flaky)
    run = prepare(client, offline)
    confirm(client, offline, run)
    analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "failed" and result["artifacts"] == []
    assert result["graph_model_calls"] == 4 and result["recovery_url"]
    recovered = client.post("/api/v1" + result["recovery_url"], json={})
    assert recovered.status_code == 200, recovered.text
    assert len(recovered.json()["artifacts"]) == 1
    assert recovered.json()["graph_model_calls"] == 4
    assert len(list((data_root() / "conversation_exports" / run["id"]).glob("*.zip"))) == 1
    assert not analysis_worker.process_one()
