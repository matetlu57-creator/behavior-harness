"""Each explicit completion-driven recovery binds one settled known HTTP rejection."""

import copy
import json
from datetime import datetime, timedelta
from email.utils import format_datetime

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from mouse_harness import behavior_test
from mouse_harness.config import data_root
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect, encode
from mouse_harness.workflow_prompts import digest


class TwoKnownRejections(PaidFake):
    rejected = 0
    http_status = 400

    def generate(self, payload):
        if type(self).rejected < 2:
            type(self).rejected += 1
            raise TransportError("http_error_no_retry", type(self).http_status)
        # The generic legacy PaidFake expects a final text Part; this path also
        # continues closed native functionResponse turns during model-led delivery.
        body = OfflineProvider.generate(self, payload)
        body["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "thoughtsTokenCount": 50,
            "totalTokenCount": 1150,
        }
        return body


@pytest.mark.parametrize("legacy_marker", [False, True])
def test_successive_known_400s_have_distinct_targets_without_rewriting_rows(
    client, offline, tmp_path, monkeypatch, legacy_marker
):
    monkeypatch.setattr(TwoKnownRejections, "rejected", 0)
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoKnownRejections)
    prior = []
    for index in range(2):
        with connect() as db:
            old = dict(
                db.execute(
                    "SELECT * FROM harness_calls WHERE run_id=? AND state='failed_http_response' ORDER BY ordinal DESC LIMIT 1",
                    (run["run_id"],),
                ).fetchone()
            )
            prior.append(old)
        behavior_test.recover_known_rejection(**run, provider_factory=TwoKnownRejections)
        if index == 0 and legacy_marker:
            # Existing snapshots have only the first timestamp, with no per-target list.
            with connect() as db:
                record = json.loads(
                    db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
                )
                record.pop("known_http_recoveries")
                record.pop("active_known_http_recovery")
                db.execute("UPDATE analysis_runs SET record=? WHERE id=?", (encode(record), run["run_id"]))
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        record = json.loads(row["record"])
        assert row["state"] == "awaiting_confirmation", record
        expected = prior[-1:] if legacy_marker else prior
        assert [x["paid_call_id"] for x in record["known_http_recoveries"]] == [r["id"] for r in expected]
        operations = [
            x[0] for x in db.execute("SELECT operation_key FROM graph_calls WHERE run_id=?", (run["run_id"],))
        ]
        for old in prior:
            assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (old["id"],)).fetchone()) == old
            assert any(x.endswith(":known-http400-recovery:" + old["id"]) for x in operations)
    with pytest.raises(DomainError, match="未知请求不重发"):
        behavior_test.recover_known_rejection(**run, provider_factory=TwoKnownRejections)


class PreflightFailure(PaidFake):
    def count(self, payload, *, baseline_fps):
        raise DomainError("fixture before dispatch", "FIXTURE_PREFLIGHT_FAILURE")


@pytest.mark.parametrize("legacy_marker", [False, True])
@pytest.mark.parametrize("http_status", [400, 429])
def test_no_second_recovery_of_same_target_after_preflight_failure(
    client, offline, tmp_path, monkeypatch, legacy_marker, http_status
):
    monkeypatch.setattr(TwoKnownRejections, "rejected", 0)
    monkeypatch.setattr(TwoKnownRejections, "http_status", http_status)
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoKnownRejections)
    if http_status == 429:
        with connect() as db:
            detail = json.loads(
                db.execute(
                    "SELECT record FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1 ORDER BY ordinal DESC LIMIT 1",
                    (run["run_id"],),
                ).fetchone()[0]
            )
        later = datetime.fromisoformat(detail["generation_finished_at"]) + timedelta(seconds=60)
        monkeypatch.setattr(behavior_test, "now", lambda: later.isoformat())
    behavior_test.recover_known_rejection(**run, provider_factory=PreflightFailure)
    with connect() as db:
        if legacy_marker:
            record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
            )
            record.pop("known_http_recoveries")
            record.pop("active_known_http_recovery")
            db.execute("UPDATE analysis_runs SET record=? WHERE id=?", (encode(record), run["run_id"]))
        before = [dict(x) for x in db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],))]
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        assert row["state"] == "failed"
        assert json.loads(row["record"])["error_type"] == "FIXTURE_PREFLIGHT_FAILURE"
    with pytest.raises(DomainError, match="未知请求不重发"):
        behavior_test.recover_known_rejection(**run, provider_factory=PaidFake)
    with connect() as db:
        assert [
            dict(x) for x in db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],))
        ] == before


class UnknownResponse(PaidFake):
    def generate(self, payload):
        raise TransportError("connection_outcome_unknown")


@pytest.mark.parametrize("http_status", [400, 429])
def test_new_unknown_request_after_known_rejection_cannot_use_known_recovery(
    client, offline, tmp_path, monkeypatch, http_status
):
    monkeypatch.setattr(TwoKnownRejections, "rejected", 0)
    monkeypatch.setattr(TwoKnownRejections, "http_status", http_status)
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoKnownRejections)
    if http_status == 429:
        with connect() as db:
            detail = json.loads(
                db.execute(
                    "SELECT record FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1 ORDER BY ordinal DESC LIMIT 1",
                    (run["run_id"],),
                ).fetchone()[0]
            )
        later = datetime.fromisoformat(detail["generation_finished_at"]) + timedelta(seconds=60)
        monkeypatch.setattr(behavior_test, "now", lambda: later.isoformat())
    behavior_test.recover_known_rejection(**run, provider_factory=UnknownResponse)
    with connect() as db:
        before = [dict(x) for x in db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],))]
        assert (
            db.execute("SELECT state FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
            == "outcome_unknown"
        )
    with pytest.raises(DomainError, match="未知请求不重发"):
        behavior_test.recover_known_rejection(**run, provider_factory=PaidFake)
    with connect() as db:
        assert [
            dict(x) for x in db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],))
        ] == before


class TwoRateLimits(TwoKnownRejections):
    http_status = 429
    requests = []

    def generate(self, payload):
        type(self).requests.append(copy.deepcopy(payload))
        return super().generate(payload)


def recovery_rows(run_id):
    with connect() as db:
        return {
            table: [
                dict(row)
                for row in db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,))
            ]
            for table in ("harness_calls", "graph_calls")
        } | {
            "run": dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()),
            "audit": [dict(row) for row in db.execute("SELECT * FROM audit WHERE entity_id=?", (run_id,))],
        }


def no_provider(*args, **kwargs):
    pytest.fail("blocked recovery must not construct a provider")


@pytest.mark.parametrize("retry_after", [None, "120", "http-date"])
def test_429_cooldown_has_no_side_effects_and_then_replays_exact_request(
    client, offline, tmp_path, monkeypatch, retry_after
):
    monkeypatch.setattr(TwoRateLimits, "rejected", 0)
    monkeypatch.setattr(TwoRateLimits, "requests", [])
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoRateLimits)
    before = recovery_rows(run["run_id"])
    original_paid = before["harness_calls"][-1]
    original_graph = before["graph_calls"][-1]
    original = json.loads(original_graph["record"])
    finished = datetime.fromisoformat(json.loads(original_paid["record"])["generation_finished_at"])
    deadline = finished + timedelta(seconds=60 if retry_after is None else 120)
    if retry_after is not None:
        folder = data_root() / "harness_context" / run["run_id"] / original_paid["id"]
        header = (
            "120" if retry_after == "120" else format_datetime(deadline.replace(microsecond=0), usegmt=True)
        )
        (folder / "provider-error.json").write_text(
            encode({"http_status": 429, "retry_after": header}), encoding="utf-8"
        )
        if retry_after == "http-date":
            deadline = deadline.replace(microsecond=0)
    monkeypatch.setattr(behavior_test, "now", lambda: (deadline - timedelta(seconds=1)).isoformat())

    with pytest.raises(DomainError) as exc:
        behavior_test.recover_known_rejection(**run, provider_factory=no_provider)
    assert exc.value.code == "KNOWN_HTTP_RETRY_TOO_EARLY"
    assert recovery_rows(run["run_id"]) == before
    assert len(TwoRateLimits.requests) == 1

    original_stage_payload = behavior_test.RealBehaviorRuntime.stage_payload

    def no_root_rebuild(self, data, node, stage):
        assert stage != "video_understand", "429 recovery must use the original saved request"
        return original_stage_payload(self, data, node, stage)

    monkeypatch.setattr(behavior_test.RealBehaviorRuntime, "stage_payload", no_root_rebuild)
    monkeypatch.setattr(behavior_test, "now", lambda: deadline.isoformat())
    behavior_test.recover_known_rejection(**run, provider_factory=TwoRateLimits)
    after = recovery_rows(run["run_id"])
    assert after["harness_calls"][: len(before["harness_calls"])] == before["harness_calls"]
    assert after["graph_calls"][: len(before["graph_calls"])] == before["graph_calls"]
    assert len(after["harness_calls"]) == len(before["harness_calls"]) + 1
    assert len(after["graph_calls"]) == len(before["graph_calls"]) + 1
    assert after["harness_calls"][-1]["id"] != original_paid["id"]
    replay = json.loads(after["graph_calls"][-1]["record"])
    assert replay["payload"] == original["payload"]
    assert replay["context"] == original["context"]
    assert replay["request_sha256"] == original["request_sha256"] == digest(TwoRateLimits.requests[-1])
    assert TwoRateLimits.requests[0] == TwoRateLimits.requests[1]
    assert after["graph_calls"][-1]["operation_key"].endswith(
        ":known-http429-recovery:" + original_paid["id"]
    )
    recovery = json.loads(after["run"]["record"])["active_known_http_recovery"]
    assert recovery["http_status"] == 429
    assert recovery["context_sha256"] == digest(original["context"])


def test_two_429_targets_have_new_operations_and_keep_both_rejected_rows(
    client, offline, tmp_path, monkeypatch
):
    monkeypatch.setattr(TwoRateLimits, "rejected", 0)
    monkeypatch.setattr(TwoRateLimits, "requests", [])
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoRateLimits)
    old = []
    for _ in range(2):
        before = recovery_rows(run["run_id"])
        paid = before["harness_calls"][-1]
        graph = before["graph_calls"][-1]
        old.append((paid, graph))
        finished = datetime.fromisoformat(json.loads(paid["record"])["generation_finished_at"])
        monkeypatch.setattr(
            behavior_test, "now", lambda finished=finished: (finished + timedelta(seconds=60)).isoformat()
        )
        behavior_test.recover_known_rejection(**run, provider_factory=TwoRateLimits)
    after = recovery_rows(run["run_id"])
    assert after["run"]["state"] == "awaiting_confirmation"
    history = json.loads(after["run"]["record"])["known_http_recoveries"]
    assert [item["paid_call_id"] for item in history] == [paid["id"] for paid, _ in old]
    assert all(item["http_status"] == 429 for item in history)
    for paid, graph in old:
        assert next(row for row in after["harness_calls"] if row["id"] == paid["id"]) == paid
        assert next(row for row in after["graph_calls"] if row["id"] == graph["id"]) == graph
        assert any(
            row["operation_key"].endswith(":known-http429-recovery:" + paid["id"])
            for row in after["graph_calls"]
        )
    assert TwoRateLimits.requests[0] == TwoRateLimits.requests[1] == TwoRateLimits.requests[2]


@pytest.mark.parametrize("guard", ["bounded", "cancelled"])
def test_429_recovery_does_not_expand_bounded_or_cancelled_runs(
    client, offline, tmp_path, monkeypatch, guard
):
    monkeypatch.setattr(TwoRateLimits, "rejected", 0)
    monkeypatch.setattr(TwoRateLimits, "requests", [])
    run = prepared(client, offline, tmp_path, monkeypatch, shared=guard != "bounded")
    behavior_test.run_authorized(**run, provider_factory=TwoRateLimits)
    if guard == "cancelled":
        with connect() as db:
            db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["run_id"],))
    before = recovery_rows(run["run_id"])
    finished = datetime.fromisoformat(
        json.loads(before["harness_calls"][-1]["record"])["generation_finished_at"]
    )
    monkeypatch.setattr(behavior_test, "now", lambda: (finished + timedelta(seconds=60)).isoformat())
    with pytest.raises(DomainError) as exc:
        behavior_test.recover_known_rejection(**run, provider_factory=no_provider)
    assert exc.value.code == "BEHAVIOR_TEST_RECOVERY_BLOCKED"
    assert recovery_rows(run["run_id"]) == before


@pytest.mark.parametrize("http_status", [400, 429])
def test_provider_initialization_failure_preserves_known_recovery_state(
    client, offline, tmp_path, monkeypatch, http_status
):
    monkeypatch.setattr(TwoKnownRejections, "rejected", 0)
    monkeypatch.setattr(TwoKnownRejections, "http_status", http_status)
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    behavior_test.run_authorized(**run, provider_factory=TwoKnownRejections)
    before = recovery_rows(run["run_id"])
    finished = datetime.fromisoformat(
        json.loads(before["harness_calls"][-1]["record"])["generation_finished_at"]
    )
    monkeypatch.setattr(behavior_test, "now", lambda: (finished + timedelta(seconds=60)).isoformat())

    class Unavailable(PaidFake):
        def __enter__(self):
            raise DomainError("fixture auth unavailable", "AUTH_UNAVAILABLE")

    with pytest.raises(DomainError) as exc:
        behavior_test.recover_known_rejection(**run, provider_factory=Unavailable)
    assert exc.value.code == "AUTH_UNAVAILABLE"
    assert recovery_rows(run["run_id"]) == before
