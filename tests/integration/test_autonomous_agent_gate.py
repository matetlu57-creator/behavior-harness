"""Only the current generic human gate of an authorized SDK run may be queued."""

import copy
import json

import pytest

from test_autonomous_agent_api import registered as registered, preview, confirmation
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import autonomous_agent_api as agent_api, behavior_test
from mouse_harness.autonomous_agent import enqueue
from mouse_harness.store import connect, encode, now
from mouse_harness.workflow_prompts import digest


@pytest.fixture
def gate(client, registered, monkeypatch):
    monkeypatch.setattr(behavior_test, "enqueue_autonomous", enqueue)
    shown = preview(client, registered).json()
    conv = registered[0]
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/confirm", json=confirmation(shown)
    )
    assert response.status_code == 200, response.text
    run = response.json()["run"]
    with connect() as db:
        row = db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
        snapshot = json.loads(row["snapshot"])
        db.execute("UPDATE analysis_runs SET state='awaiting_confirmation' WHERE id=?", (run["id"],))
    actual = {
        "graph_digest": snapshot["graph_digest"],
        "interrupts": [{"id": "current-human-gate", "value": {"kind": "human_review"}}],
    }
    monkeypatch.setattr(agent_api, "trace", lambda run_id: copy.deepcopy(actual))
    body = {
        "graph_digest": snapshot["graph_digest"],
        "interrupt_id": "current-human-gate",
        "confirm_gate": True,
    }
    path = f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/autonomous-agent/continue-gate"
    return run, snapshot, actual, body, path


def stored(run_id):
    with connect() as db:
        return {
            "run": dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()),
            "calls": [dict(r) for r in db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run_id,))],
            "audit": [
                dict(r) for r in db.execute("SELECT * FROM audit WHERE entity_id=? ORDER BY rowid", (run_id,))
            ],
        }


def test_exact_sdk_human_gate_only_queues_and_repeated_queued_token_is_idempotent(client, gate):
    run, _, _, body, path = gate
    before = stored(run["id"])
    response = client.post(path, json=body)
    assert response.status_code == 200 and response.json()["state"] == "queued", response.text
    after = stored(run["id"])
    record = json.loads(after["run"]["record"])
    assert (
        record["confirmed_interrupt_id"]
        == record["confirmed_agent_gate_interrupt_id"]
        == body["interrupt_id"]
    )
    assert record["confirmed_agent_gate_kind"] == "human_review"
    assert after["run"]["snapshot"] == before["run"]["snapshot"]
    assert after["calls"] == before["calls"] == []
    assert after["audit"][-1]["action"] == "confirm_autonomous_agent_human_gate"
    assert client.post(path, json=body).status_code == 200
    assert stored(run["id"]) == after


def test_old_token_cannot_confirm_the_next_human_gate(client, gate):
    run, _, actual, body, path = gate
    assert client.post(path, json=body).status_code == 200
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='awaiting_confirmation' WHERE id=?", (run["id"],))
    actual["interrupts"][0]["id"] = "next-human-gate"
    before = stored(run["id"])
    response = client.post(path, json=body)
    assert response.status_code == 409 and response.json()["error_code"] == "GRAPH_INTERRUPT_STALE"
    assert stored(run["id"]) == before
    response = client.post(path, json={**body, "interrupt_id": "next-human-gate"})
    assert response.status_code == 200 and response.json()["state"] == "queued"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("old_rest", "AGENT_GATE_INVALID"),
        ("event_review", "OUTPUT_REVIEW_REQUIRED"),
        ("local_resume", "GRAPH_INTERRUPT_STALE"),
        ("stale_token", "GRAPH_INTERRUPT_STALE"),
        ("graph_hash", "AGENT_GATE_INVALID"),
        ("authorization", "AGENT_GATE_INVALID"),
        ("changed_input", "INPUT_CHANGED"),
        ("cancelled", "RUN_CANCELLED"),
        ("outcome_unknown", "AGENT_GATE_BLOCKED"),
        ("unknown_lock", "RUN_UNKNOWN_SCOPE"),
    ],
)
def test_gate_rejections_preserve_existing_run_and_ledger(client, gate, change, expected):
    run, snapshot, actual, body, path = gate
    if change == "event_review":
        actual["interrupts"][0]["value"]["kind"] = "human_event_review"
    elif change == "local_resume":
        actual["interrupts"][0]["value"]["kind"] = "local_resume"
    elif change == "stale_token":
        body["interrupt_id"] = "old-human-gate"
    elif change == "graph_hash":
        body["graph_digest"] = "0" * 64
    else:
        with connect() as db:
            row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
            record = json.loads(row["record"])
            if change == "old_rest":
                snapshot["plan"].pop("agent_runtime")
                snapshot.pop("authorization_sha256")
                snapshot["authorization_sha256"] = digest(snapshot)
                record["authorization_sha256"] = record["authorized_plan_sha256"] = snapshot[
                    "authorization_sha256"
                ]
                db.execute(
                    "UPDATE analysis_runs SET snapshot=?,record=? WHERE id=?",
                    (encode(snapshot), encode(record), run["id"]),
                )
            elif change == "authorization":
                record["authorized_plan_sha256"] = "0" * 64
                db.execute("UPDATE analysis_runs SET record=? WHERE id=?", (encode(record), run["id"]))
            elif change == "changed_input":
                db.execute(
                    "UPDATE conversations SET input_id=NULL WHERE id=?", (snapshot["conversation_id"],)
                )
            elif change == "cancelled":
                db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["id"],))
            elif change == "outcome_unknown":
                db.execute("UPDATE analysis_runs SET state='outcome_unknown' WHERE id=?", (run["id"],))
            elif change == "unknown_lock":
                db.execute(
                    "INSERT INTO harness_calls VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "synthetic-unknown-call",
                        run["id"],
                        0,
                        1,
                        "event_refine",
                        "generation_dispatched",
                        encode(
                            {
                                "dispatch_started": True,
                                "request_sha256": "f" * 64,
                                "chunk": snapshot["plan"]["chunks"][0],
                            }
                        ),
                        0.2,
                        None,
                        now(),
                        now(),
                    ),
                )
    before = stored(run["id"])
    response = client.post(path, json=body)
    assert response.status_code == 409 and response.json()["error_code"] == expected, response.text
    assert stored(run["id"]) == before
