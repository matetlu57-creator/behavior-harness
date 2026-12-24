"""A token-count outage preserves the same unstarted graph call and server files."""

import copy
import json
from pathlib import Path

import pytest

from test_argon_context_recovery import UnsignedTools
from test_completion_driven import context_of
from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import prepared
from mouse_harness import behavior_test
from mouse_harness.delivery import ready_run_archive
from mouse_harness.config import data_root
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.store import connect, encode


class PreflightOnExport(UnsignedTools):
    failed_once = False

    def count(self, payload, *, baseline_fps):
        ctx = context_of(payload)
        observations = ctx.get("provider_context_recovery", {}).get("completed_tool_observations", [])
        if (
            not type(self).failed_once
            and ctx["current_stage"] == "export_files"
            and any(o["name"] == "stage_behavior_exports" for o in observations)
        ):
            type(self).failed_once = True
            raise TransportError("request_outcome_unknown_no_retry", cause_type="ConnectTimeout")
        return 1000


class ProviderInitializationFailure(PreflightOnExport):
    def __enter__(self):
        raise DomainError("fixture authentication unavailable", "AUTH_UNAVAILABLE")


def failed_after_export(client, offline, tmp_path, monkeypatch):
    monkeypatch.setattr(PreflightOnExport, "contexts", [])
    monkeypatch.setattr(PreflightOnExport, "failed_once", False)
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=PreflightOnExport)
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        assert row["state"] == "failed", json.loads(row["record"])
        staged = db.execute(
            "SELECT archive_path,video_path FROM conversation_artifacts WHERE run_id=?", (run["run_id"],)
        ).fetchall()
        assert len(staged) == 8
        assert all(Path(item[key]).is_file() for item in staged for key in ("archive_path", "video_path"))
        graph = dict(
            db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (run["run_id"],)
            ).fetchone()
        )
        call = json.loads(graph["record"])
        paid = dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (call["paid_call_id"],)).fetchone())
        assert paid["state"] == "preparing" and paid["reserved_usd"] == 0
        assert not json.loads(paid["record"]).get("dispatch_started")
        old = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND id!=? ORDER BY ordinal",
                (run["run_id"], paid["id"]),
            )
        ]
    return run, graph, paid, old


def test_preflight_outage_resumes_same_paid_and_graph_with_staged_files(
    client, offline, tmp_path, monkeypatch
):
    run, graph, paid, old = failed_after_export(client, offline, tmp_path, monkeypatch)
    request = copy.deepcopy(json.loads(graph["record"])["payload"])
    behavior_test.resume_model_preflight(**run, provider_factory=PreflightOnExport)
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        record = json.loads(row["record"])
        assert row["state"] == "awaiting_confirmation", record
        resumed = json.loads(
            db.execute("SELECT record FROM graph_calls WHERE id=?", (graph["id"],)).fetchone()[0]
        )
        assert resumed["payload"] == request and resumed["paid_call_id"] == paid["id"]
        assert resumed["preflight_resumptions"][0]["prior_model_dispatched"] is False
        assert record["model_preflight_recoveries"][0]["paid_call_id"] == paid["id"]
        for item in old:
            assert (
                dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (item["id"],)).fetchone()) == item
            )
        tools = [r[0] for r in db.execute("SELECT name FROM harness_tools WHERE run_id=?", (run["run_id"],))]
        assert tools.count("stage_behavior_exports") == 1 and tools.count("read_source_metadata") == 1
    assert ready_run_archive(run["run_id"])["sample_count"] == 8
    assert behavior_test.token_receipt(run["run_id"])["outstanding_reserved_usd"] == 0


def test_provider_initialization_failure_does_not_consume_preflight_recovery(
    client, offline, tmp_path, monkeypatch
):
    run, graph, paid, _ = failed_after_export(client, offline, tmp_path, monkeypatch)
    with connect() as db:
        before = dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone())
    with pytest.raises(DomainError, match="authentication unavailable"):
        behavior_test.resume_model_preflight(**run, provider_factory=ProviderInitializationFailure)
    with connect() as db:
        assert (
            dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()) == before
        )
        assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (paid["id"],)).fetchone()) == paid
        assert dict(db.execute("SELECT * FROM graph_calls WHERE id=?", (graph["id"],)).fetchone()) == graph


@pytest.mark.parametrize("change", ["unknown", "cancelled", "changed_request"])
def test_preflight_resume_blocks_unknown_cancelled_or_changed_request(
    client, offline, tmp_path, monkeypatch, change
):
    run, graph, paid, _ = failed_after_export(client, offline, tmp_path, monkeypatch)
    sent_before = len(PreflightOnExport.contexts)
    with connect() as db:
        if change == "unknown":
            record = json.loads(paid["record"])
            record["dispatch_started"] = True
            db.execute(
                "UPDATE harness_calls SET state='generation_dispatched',record=? WHERE id=?",
                (encode(record), paid["id"]),
            )
            db.execute("UPDATE analysis_runs SET state='outcome_unknown' WHERE id=?", (run["run_id"],))
        elif change == "cancelled":
            db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["run_id"],))
    if change == "changed_request":
        path = data_root() / "harness_context" / run["run_id"] / paid["id"] / "request.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["generationConfig"]["maxOutputTokens"] -= 1
        path.write_text(encode(payload), encoding="utf-8")
        behavior_test.resume_model_preflight(**run, provider_factory=PreflightOnExport)
        with connect() as db:
            assert (
                json.loads(
                    db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
                )["error_type"]
                == "CALL_RESUME_INVALID"
            )
    else:
        with pytest.raises(DomainError, match="未知生成不重发"):
            behavior_test.resume_model_preflight(**run, provider_factory=PreflightOnExport)
    assert len(PreflightOnExport.contexts) == sent_before
