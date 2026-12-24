"""Independent SDK proposals bind every old unknown without rewriting its ledger."""

import json

import pytest

from test_autonomous_agent_api import registered as registered, preview, confirmation
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import autonomous_agent_api as agent_api, behavior_test
from mouse_harness.autonomous_agent import enqueue
from mouse_harness.config import data_root
from mouse_harness.conversation_store import acknowledged_unknown
from mouse_harness.store import connect, encode, now
from mouse_harness.workflow_prompts import digest


def prepared(shown):
    return json.loads(
        (data_root() / "autonomous_previews" / f"{shown['plan_id']}.json").read_text(encoding="utf-8")
    )


@pytest.fixture
def unknowns(client, registered, monkeypatch):
    monkeypatch.setattr(behavior_test, "enqueue_autonomous", enqueue)
    conv = registered[0]
    old = []
    for index in range(2):
        shown = preview(client, registered).json()
        packet = prepared(shown)
        old.append(
            enqueue(
                conv["id"],
                packet,
                {
                    "preview_sha256": packet["sha256"],
                    "authorize_cloud": True,
                    "request_id": f"old-unknown-fixture-{index}",
                },
            )
        )
    with connect() as db:
        for index, (table, run) in enumerate(zip(("analysis_attempts", "harness_calls"), old, strict=True)):
            snap = json.loads(
                db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
            )
            db.execute(
                "UPDATE analysis_runs SET state='outcome_unknown',cost_usd=NULL,reserved_usd=? WHERE id=?",
                (0.2 + index * 0.2, run["id"]),
            )
            values = {
                "id": f"old-unknown-{index}",
                "run_id": run["id"],
                "chunk_no": 0,
                "state": "generation_dispatched",
                "record": encode(
                    {
                        "dispatch_started": True,
                        "request_sha256": str(index + 1) * 64,
                        "chunk": snap["plan"]["chunks"][0],
                    }
                ),
                "reserved_usd": 0.2 + index * 0.2,
                "cost_usd": None,
                "created_at": now(),
                "updated_at": now(),
            }
            if table == "harness_calls":
                values.update(ordinal=1, stage="event_refine")
            db.execute(
                f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' for _ in values)})",
                tuple(values.values()),
            )
    return registered, old


def ledger_hashes(old):
    with connect() as db:
        rows = {}
        for run in old:
            for table in ("analysis_runs", "analysis_attempts", "harness_calls"):
                key = "id" if table == "analysis_runs" else "run_id"
                for row in db.execute(f"SELECT * FROM {table} WHERE {key}=?", (run["id"],)):
                    rows[f"{table}:{row['id']}"] = digest(dict(row))
        return rows


def test_default_stays_blocked_independent_preview_only_proposes_exact_new_permission(client, unknowns):
    case, old = unknowns
    before = ledger_hashes(old)
    normal = preview(client, case).json()
    assert len(normal["unknown_calls"]) == 2 and normal["can_confirm"] is False
    rejected = client.post(
        f"/api/v1/conversations/{case[0]['id']}/autonomous-agent/confirm",
        json=confirmation(normal, accept_duplicate_charge_risk=True),
    )
    assert rejected.status_code == 409 and rejected.json()["error_code"] == "RUN_UNKNOWN_SCOPE"
    response = preview(client, case, independent_retest=True)
    assert response.status_code == 200, response.text
    shown = response.json()
    packet = prepared(shown)
    plan = packet["plan"]
    assert shown["independent_retest"] is True and shown["can_confirm"] is True
    assert plan["independent_retest_unknown_calls"] == shown["unknown_calls"] == normal["unknown_calls"]
    acks = plan["acknowledged_unknown_calls"]
    assert len(acks) == 2
    assert shown["acknowledged_unknown_calls"] == acks
    assert (
        plan["acknowledged_unknown_calls_sha256"]
        == shown["acknowledged_unknown_calls_sha256"]
        == digest(acks)
    )
    for lock, ack in zip(shown["unknown_calls"], acks, strict=True):
        assert all(ack[key] == value for key, value in lock.items())
        assert ack["authorization_kind"] == "independent_sdk_retest_v1"
        assert ack["new_plan_id"] == plan["id"] and plan["id"] not in {r["plan_id"] for r in old}
        assert ack["allowed_model"] == plan["provider_profile"]["model"] == "gemini-3.8-flash"
        assert ack["provider_profile"] == plan["provider_profile"]
        assert [ack["allowed_start_frame"], ack["allowed_end_frame"]] == [
            plan["start_frame"],
            plan["end_frame"],
        ]
        assert ack["graph_sha256"] == packet["graph_config"]["sha256"]
        assert ack["old_request_not_resent"] is True
        assert "user_authorization" not in ack and "duplicate_charge_risk_accepted" not in ack
        assert acknowledged_unknown(plan, lock)
    assert plan["agent_repair_policy"] == "gemini_tools_v1"
    assert "report_run_failure" in plan["workflow"]["tool_names"]
    assert ledger_hashes(old) == before
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 2


@pytest.mark.parametrize("risk", [None, False])
def test_independent_confirmation_requires_the_separate_duplicate_charge_risk(client, unknowns, risk):
    case, old = unknowns
    shown = preview(client, case, independent_retest=True).json()
    body = confirmation(shown)
    if risk is not None:
        body["accept_duplicate_charge_risk"] = risk
    before = ledger_hashes(old)
    response = client.post(f"/api/v1/conversations/{case[0]['id']}/autonomous-agent/confirm", json=body)
    assert (
        response.status_code == 409 and response.json()["error_code"] == "INDEPENDENT_RETEST_CONFIRM_REQUIRED"
    )
    assert ledger_hashes(old) == before
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 2


def test_accepted_independent_confirmation_queues_once_and_keeps_old_rows_bytewise(client, unknowns):
    case, old = unknowns
    shown = preview(client, case, independent_retest=True).json()
    before = ledger_hashes(old)
    body = confirmation(shown, accept_duplicate_charge_risk=True)
    path = f"/api/v1/conversations/{case[0]['id']}/autonomous-agent/confirm"
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    new_run = response.json()["run"]
    assert new_run["state"] == "queued"
    repeated = client.post(path, json=body)
    assert repeated.status_code == 200 and repeated.json()["run"]["id"] == new_run["id"]
    assert ledger_hashes(old) == before
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 3
        assert (
            db.execute("SELECT count(*) FROM harness_calls WHERE run_id=?", (new_run["id"],)).fetchone()[0]
            == 0
        )
        snap = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (new_run["id"],)).fetchone()[0]
        )
        assert snap["plan"]["acknowledged_unknown_calls"] == shown["acknowledged_unknown_calls"]
        assert snap["plan"]["agent_repair_policy"] == "gemini_tools_v1"


@pytest.mark.parametrize("change", ["third_lock", "request_sha", "reservation", "settled"])
def test_any_change_to_the_complete_unknown_set_requires_a_new_preview(client, unknowns, change):
    case, old = unknowns
    shown = preview(client, case, independent_retest=True).json()
    with connect() as db:
        row = dict(db.execute("SELECT * FROM harness_calls WHERE id='old-unknown-1'").fetchone())
        if change == "third_lock":
            row.update(id="new-unknown-third", ordinal=2)
            values = list(row.values())
            db.execute(
                f"INSERT INTO harness_calls({','.join(row)}) VALUES({','.join('?' for _ in row)})", values
            )
        elif change == "request_sha":
            record = json.loads(row["record"])
            record["request_sha256"] = "f" * 64
            db.execute("UPDATE harness_calls SET record=? WHERE id=?", (encode(record), row["id"]))
        elif change == "reservation":
            db.execute("UPDATE harness_calls SET reserved_usd=reserved_usd+0.1 WHERE id=?", (row["id"],))
        else:
            db.execute(
                "UPDATE harness_calls SET state='responded',reserved_usd=0,cost_usd=0 WHERE id=?",
                (row["id"],),
            )
    before = ledger_hashes(old)
    response = client.post(
        f"/api/v1/conversations/{case[0]['id']}/autonomous-agent/confirm",
        json=confirmation(shown, accept_duplicate_charge_risk=True),
    )
    assert response.status_code == 409 and response.json()["error_code"] == "INDEPENDENT_RETEST_LOCKS_CHANGED"
    assert ledger_hashes(old) == before
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 2


def test_independent_human_gate_accepts_only_the_original_unknown_permissions(client, unknowns, monkeypatch):
    case, old = unknowns
    shown = preview(client, case, independent_retest=True).json()
    accepted = client.post(
        f"/api/v1/conversations/{case[0]['id']}/autonomous-agent/confirm",
        json=confirmation(shown, accept_duplicate_charge_risk=True),
    )
    assert accepted.status_code == 200, accepted.text
    run = accepted.json()["run"]
    packet = prepared(shown)
    actual = {"interrupts": [{"id": "retest-human-gate", "value": {"kind": "human_review"}}]}
    monkeypatch.setattr(agent_api, "trace", lambda run_id: actual)
    gate_path = f"/api/v1/conversations/{case[0]['id']}/runs/{run['id']}/autonomous-agent/continue-gate"
    body = {
        "graph_digest": packet["graph_config"]["sha256"],
        "interrupt_id": "retest-human-gate",
        "confirm_gate": True,
    }
    before = ledger_hashes(old)
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='awaiting_confirmation' WHERE id=?", (run["id"],))
    assert client.post(gate_path, json=body).status_code == 200
    assert ledger_hashes(old) == before
    with connect() as db:
        row = dict(db.execute("SELECT * FROM harness_calls WHERE id='old-unknown-1'").fetchone())
        row.update(id="later-unapproved-unknown", ordinal=2)
        db.execute(
            f"INSERT INTO harness_calls({','.join(row)}) VALUES({','.join('?' for _ in row)})",
            tuple(row.values()),
        )
        db.execute("UPDATE analysis_runs SET state='awaiting_confirmation' WHERE id=?", (run["id"],))
    actual["interrupts"][0]["id"] = "next-retest-gate"
    response = client.post(gate_path, json={**body, "interrupt_id": "next-retest-gate"})
    assert response.status_code == 409 and response.json()["error_code"] == "RUN_UNKNOWN_SCOPE"
