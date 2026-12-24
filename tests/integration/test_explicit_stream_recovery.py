"""Explicit same-checkpoint cutoff recovery; all providers and data are local fixtures."""

import copy
import json
from types import SimpleNamespace

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from test_completion_driven import context_of
from mouse_harness import behavior_test, harness_session
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.graph_runtime import read_scope, trace
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect, uid
from mouse_harness.workflow_prompts import digest


class CutoffFixture(PaidFake):
    calls = []
    uploads = 0
    cutoff = True
    clock = None
    reservations = []

    def upload(self, *args):
        type(self).uploads += 1
        return super().upload(*args)

    def generate(self, payload):
        cls = type(self)
        cls.calls.append(copy.deepcopy(payload))
        with connect() as db:
            row = db.execute(
                "SELECT reserved_usd,cost_usd FROM analysis_runs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            cls.reservations.append(tuple(row))
        ctx = context_of(payload)
        start = ctx.get("discovery_progress", {}).get("next_start_seconds", 0)
        if ctx["current_stage"] == "behavior_detect" and start == 2 and cls.cutoff:
            cls.clock.value += 601
            raise TransportError("response_limit_no_retry", 200)
        result = OfflineProvider.generate(self, payload)
        value = json.loads(result["candidates"][0]["content"]["parts"][0]["text"])
        if ctx["current_stage"] == "behavior_detect":
            end = min(float(start + 2), ctx["clip_duration_seconds"])
            value["analysis_progress"].update(end_seconds=end, has_more=end < ctx["clip_duration_seconds"])
            for event in value["candidates"]:
                event.update(
                    start_seconds=float(start + 0.25),
                    end_seconds=end - 0.25,
                    onset_uncertainty=[float(start + 0.25)] * 2,
                    offset_uncertainty=[end - 0.25] * 2,
                )
        else:
            for item in value["refinements"]:
                item.update(
                    crop_start_seconds=item["event"]["start_seconds"],
                    crop_end_seconds=item["event"]["end_seconds"],
                )
        result["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(value)
        result["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "totalTokenCount": 1100,
        }
        return result


@pytest.fixture
def stopped(client, offline, tmp_path, monkeypatch):
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(harness_session, "time", SimpleNamespace(monotonic=lambda: clock.value))
    for name, value in {
        "calls": [],
        "entered": 0,
        "uploads": 0,
        "cutoff": True,
        "clock": clock,
        "reservations": [],
    }.items():
        monkeypatch.setattr(CutoffFixture, name, value)
    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    behavior_test.run_authorized(**run, provider_factory=CutoffFixture)
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    with connect() as db:
        prior = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal", (run["run_id"],)
            )
        ]
        snapshot = db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
    with behavior_test.compiled_test(run["run_id"]) as (graph, _, config):
        saved = graph.get_state(config)
        scope = read_scope(saved.values)
    assert scope["discovery_cursor_seconds"] == 2 and len(scope["events"]) == 2
    return run, prior, snapshot, scope


def test_preview_and_missing_or_wrong_approval_never_open_provider(stopped):
    run, prior, snapshot, scope = stopped
    calls, uploads, entered = len(CutoffFixture.calls), CutoffFixture.uploads, CutoffFixture.entered
    preview = behavior_test.preview_stream_recovery(run["run_id"])
    assert preview["recovery_sha256"] == digest(preview["packet"])
    assert preview["packet"]["progress"]["candidate_count"] == 2
    for approval, text in [("0" * 64, "explicit fixture approval"), (preview["recovery_sha256"], "")]:
        with pytest.raises(DomainError):
            behavior_test.resume_stream_recovery(
                run["run_id"], approval, user_authorization=text, provider_factory=CutoffFixture
            )
    assert (len(CutoffFixture.calls), CutoffFixture.uploads, CutoffFixture.entered) == (
        calls,
        uploads,
        entered,
    )


def test_approved_recovery_keeps_original_unknown_and_known_pages(stopped):
    run, prior, snapshot, scope = stopped
    preview = behavior_test.preview_stream_recovery(run["run_id"])
    old = prior[-1]
    reserve = old["reserved_usd"]
    before = behavior_test.token_receipt(run["run_id"])
    CutoffFixture.cutoff = False
    uploads = CutoffFixture.uploads
    behavior_test.resume_stream_recovery(
        run["run_id"],
        preview["recovery_sha256"],
        user_authorization="TEST_ONLY new cutoff duplicate-charge approval",
        provider_factory=CutoffFixture,
    )
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    assert CutoffFixture.uploads == uploads
    assert CutoffFixture.calls[2] == CutoffFixture.calls[1]
    assert (
        sum(
            context_of(p).get("discovery_progress", {}).get("next_start_seconds") == 0
            for p in CutoffFixture.calls
        )
        == 1
    )
    assert CutoffFixture.reservations[2][0] > reserve and CutoffFixture.reservations[2][1] is None
    with connect() as db:
        for item in prior:
            assert (
                dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (item["id"],)).fetchone()) == item
            )
        row = db.execute(
            "SELECT snapshot,cost_usd,reserved_usd FROM analysis_runs WHERE id=?", (run["run_id"],)
        ).fetchone()
        assert (
            row["snapshot"] == snapshot
            and row["cost_usd"] is None
            and row["reserved_usd"] == pytest.approx(reserve)
        )
        calls = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal", (run["run_id"],)
            )
        ]
        original_graph = dict(
            db.execute(
                "SELECT * FROM graph_calls WHERE id=?", (preview["packet"]["target_graph_call_id"],)
            ).fetchone()
        )
        assert digest(original_graph) == preview["packet"]["target_graph_call_sha256"]
        replacement = db.execute(
            "SELECT operation_key FROM graph_calls WHERE run_id=? AND json_extract(record,'$.replaces_unknown_graph_call_id')=?",
            (run["run_id"], original_graph["id"]),
        ).fetchone()
        assert replacement[0].endswith(":stream-recovery:" + preview["recovery_sha256"])
    assert read_scope({"run_id": run["run_id"], "scope_ref": preview["packet"]["scope_ref"]}) == scope
    assert (
        json.loads(calls[len(prior)]["record"])["stream_recovery_authorization_sha256"]
        == preview["recovery_sha256"]
    )
    receipt = behavior_test.token_receipt(run["run_id"])
    assert receipt["estimated_cost_usd"] is None
    assert receipt["known_estimated_cost_subtotal_usd"] > before["known_estimated_cost_subtotal_usd"]
    assert receipt["known_estimated_cost_subtotal_usd"] == pytest.approx(
        sum(c["cost_usd"] or 0 for c in calls)
    )


def test_another_unknown_stops_and_same_approval_cannot_dispatch_again(stopped):
    run, *_ = stopped
    preview = behavior_test.preview_stream_recovery(run["run_id"])
    behavior_test.resume_stream_recovery(
        run["run_id"],
        preview["recovery_sha256"],
        user_authorization="TEST_ONLY explicit duplicate risk",
        provider_factory=CutoffFixture,
    )
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    count = len(CutoffFixture.calls)
    with pytest.raises(DomainError):
        behavior_test.resume_stream_recovery(
            run["run_id"],
            preview["recovery_sha256"],
            user_authorization="TEST_ONLY repeated old approval",
            provider_factory=CutoffFixture,
        )
    assert len(CutoffFixture.calls) == count


@pytest.mark.parametrize(
    "change", ["packet", "transport", "checkpoint", "request", "cancel", "source", "not_cutoff"]
)
def test_changed_approval_inputs_block_before_provider(stopped, monkeypatch, change):
    run, prior, snapshot, scope = stopped
    from mouse_harness import stream_recovery
    from pathlib import Path

    proposal = behavior_test.preview_stream_recovery(run["run_id"])
    if change == "packet":
        proposal["packet"]["progress"]["candidate_count"] += 1
        proposal["recovery_sha256"] = digest(proposal["packet"])
    elif change == "transport":
        monkeypatch.setattr(stream_recovery, "transport_binding", lambda: {"policy": "changed_after_preview"})
    elif change == "checkpoint":
        with behavior_test.compiled_test(run["run_id"]) as (graph, _, config):
            saved = graph.get_state(config)
            graph.update_state(config, {"turn": saved.values.get("turn", 0) + 1})
    elif change == "request":
        Path(json.loads(prior[-1]["record"])["request_file"]).write_text("{}", encoding="utf-8")
    elif change == "source":
        path = Path(json.loads(snapshot)["input_report"]["files"][0]["path"])
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        with connect() as db:
            if change == "cancel":
                db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["run_id"],))
            else:
                detail = json.loads(prior[-1]["record"])
                detail["transport_state"] = "request_outcome_unknown_no_retry"
                db.execute(
                    "UPDATE harness_calls SET record=? WHERE id=?", (json.dumps(detail), prior[-1]["id"])
                )
    before = len(CutoffFixture.calls), CutoffFixture.entered, CutoffFixture.uploads
    with pytest.raises(DomainError):
        behavior_test.resume_stream_recovery(
            run["run_id"],
            proposal["recovery_sha256"],
            user_authorization="TEST_ONLY approval for original packet",
            provider_factory=CutoffFixture,
        )
    assert (len(CutoffFixture.calls), CutoffFixture.entered, CutoffFixture.uploads) == before


def extra_lock(run_id, *, table="harness_calls", external=False):
    """Insert another unresolved call only inside this test's isolated database."""
    with connect() as db:
        run = dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone())
        call = dict(
            db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND state='generation_dispatched' ORDER BY ordinal DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        )
        if external:
            plan_row = dict(
                db.execute("SELECT * FROM conversation_plans WHERE id=?", (run["plan_id"],)).fetchone()
            )
            plan_row["id"] = uid()
            plan = json.loads(plan_row["content"])
            plan["id"] = plan_row["id"]
            plan_row["content"] = json.dumps(plan)
            db.execute("INSERT INTO conversation_plans VALUES(?,?,?,?,?)", tuple(plan_row.values()))
            run.update(id=uid(), plan_id=plan_row["id"], request_id=uid())
            snap = json.loads(run["snapshot"])
            snap.update(run_id=run["id"], plan=plan)
            run["snapshot"] = json.dumps(snap)
            db.execute("INSERT INTO analysis_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", tuple(run.values()))
        call.update(id=uid(), run_id=run["id"], ordinal=0)
        if table == "analysis_attempts":
            call = {k: v for k, v in call.items() if k not in {"ordinal", "stage"}}
        columns = ",".join(call)
        db.execute(
            f"INSERT INTO {table}({columns}) VALUES({','.join('?' for _ in call)})", tuple(call.values())
        )
        if not external:
            db.execute(
                "UPDATE analysis_runs SET reserved_usd=reserved_usd+? WHERE id=?",
                (call["reserved_usd"], run_id),
            )
        return call


@pytest.mark.parametrize(
    "table,external", [("harness_calls", False), ("harness_calls", True), ("analysis_attempts", False)]
)
def test_every_overlapping_unknown_is_checked_before_approval(stopped, table, external):
    run, *_ = stopped
    packet = behavior_test.preview_stream_recovery(run["run_id"])
    extra_lock(run["run_id"], table=table, external=external)
    before = len(CutoffFixture.calls), CutoffFixture.entered
    with pytest.raises(DomainError, match="重叠未知"):
        behavior_test.resume_stream_recovery(
            run["run_id"],
            packet["recovery_sha256"],
            user_authorization="TEST_ONLY original single-call approval",
            provider_factory=CutoffFixture,
        )
    assert (len(CutoffFixture.calls), CutoffFixture.entered) == before


def test_new_same_run_unknown_during_preflight_blocks_dispatch(stopped, monkeypatch):
    run, prior, *_ = stopped
    packet = behavior_test.preview_stream_recovery(run["run_id"])
    CutoffFixture.cutoff = False

    def count(self, payload, *, baseline_fps):
        extra_lock(run["run_id"], table="analysis_attempts")
        return 1000

    monkeypatch.setattr(CutoffFixture, "count", count)
    before = len(CutoffFixture.calls)
    behavior_test.resume_stream_recovery(
        run["run_id"],
        packet["recovery_sha256"],
        user_authorization="TEST_ONLY new single-call approval",
        provider_factory=CutoffFixture,
    )
    assert len(CutoffFixture.calls) == before
    with connect() as db:
        record = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
        assert record["error_type"] == "RUN_UNKNOWN_SCOPE"
        current = db.execute(
            "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal DESC LIMIT 1", (run["run_id"],)
        ).fetchone()
        assert current["reserved_usd"] == 0 and not json.loads(current["record"]).get("dispatch_started")
        assert (
            dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (prior[-1]["id"],)).fetchone())
            == prior[-1]
        )


def test_new_lock_after_reservation_releases_only_the_new_reservation(stopped, monkeypatch):
    run, prior, *_ = stopped
    from mouse_harness import analysis_worker

    packet = behavior_test.preview_stream_recovery(run["run_id"])
    reserve = analysis_worker._reserve

    def reserve_then_new_lock(*args, **kwargs):
        reserve(*args, **kwargs)
        extra_lock(run["run_id"], table="analysis_attempts")

    monkeypatch.setattr(analysis_worker, "_reserve", reserve_then_new_lock)
    before = len(CutoffFixture.calls)
    behavior_test.resume_stream_recovery(
        run["run_id"],
        packet["recovery_sha256"],
        user_authorization="TEST_ONLY exact approved target",
        provider_factory=CutoffFixture,
    )
    assert len(CutoffFixture.calls) == before
    with connect() as db:
        current = db.execute(
            "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal DESC LIMIT 1", (run["run_id"],)
        ).fetchone()
        total = db.execute(
            "SELECT cost_usd,reserved_usd FROM analysis_runs WHERE id=?", (run["run_id"],)
        ).fetchone()
        assert current["state"] == "cancelled_before_dispatch" and current["reserved_usd"] == 0
        assert total["cost_usd"] is None and total["reserved_usd"] == pytest.approx(
            2 * prior[-1]["reserved_usd"]
        )
        assert (
            dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (prior[-1]["id"],)).fetchone())
            == prior[-1]
        )


def test_frozen_older_exact_acknowledgement_still_applies_only_to_its_call(stopped):
    run, *_ = stopped
    older = extra_lock(run["run_id"], external=True)
    # Model an already-frozen independent-test permission in this isolated fixture.
    # Production recovery never rewrites the plan or its earlier permission.
    with connect() as db:
        row = db.execute("SELECT snapshot,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        snap, record = json.loads(row["snapshot"]), json.loads(row["record"])
        old_request = json.loads(older["record"])["request_sha256"]
        ack = {
            "new_plan_id": snap["plan"]["id"],
            "call_id": older["id"],
            "run_id": older["run_id"],
            "request_sha256": old_request,
            "source_video_sha256": snap["plan"]["source_video_sha256"],
            "allowed_start_frame": snap["plan"]["start_frame"],
            "allowed_end_frame": snap["plan"]["end_frame"],
        }
        snap["plan"]["acknowledged_unknown_call"] = ack
        snap["authorization_sha256"] = digest({k: v for k, v in snap.items() if k != "authorization_sha256"})
        record["authorized_plan_sha256"] = snap["authorization_sha256"]
        frozen = json.dumps(snap)
        db.execute(
            "UPDATE analysis_runs SET snapshot=?,record=? WHERE id=?",
            (frozen, json.dumps(record), run["run_id"]),
        )
    preview = behavior_test.preview_stream_recovery(run["run_id"])
    assert len(preview["packet"]["unknown_locks"]) == 2
    CutoffFixture.cutoff = False
    behavior_test.resume_stream_recovery(
        run["run_id"],
        preview["recovery_sha256"],
        user_authorization="TEST_ONLY new target; old exact ack retained",
        provider_factory=CutoffFixture,
    )
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    with connect() as db:
        assert (
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
            == frozen
        )
        assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (older["id"],)).fetchone()) == older


def test_unsent_reservation_does_not_make_settled_total_unknown(client, offline, tmp_path, monkeypatch):
    from mouse_harness import analysis_worker

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    snapshot = behavior_test.snapshot_for_test(run["run_id"])
    session = harness_session.StageSession(snapshot, None)
    chunk = snapshot["plan"]["chunks"][0]
    unsent = session.create_call(chunk, "behavior_detect")
    analysis_worker._reserve(run["run_id"], unsent, 1.0, table="harness_calls")
    sent = session.create_call(chunk, "behavior_detect")
    analysis_worker._reserve(run["run_id"], sent, 0.5, table="harness_calls")
    session.update(sent, "generation_dispatched", dispatch_started=True)
    analysis_worker._settle(run["run_id"], sent, 0.1, table="harness_calls")
    with connect() as db:
        current = db.execute(
            "SELECT cost_usd,reserved_usd FROM analysis_runs WHERE id=?", (run["run_id"],)
        ).fetchone()
        assert current["cost_usd"] == pytest.approx(0.1) and current["reserved_usd"] == pytest.approx(1.0)


def test_provider_setup_failure_does_not_consume_approved_permission(stopped):
    run, *_ = stopped
    preview = behavior_test.preview_stream_recovery(run["run_id"])
    with connect() as db:
        original = dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone())
        audit_count = db.execute("SELECT count(*) FROM audit").fetchone()[0]
        call_count = db.execute("SELECT count(*) FROM harness_calls").fetchone()[0]

    class Unavailable(CutoffFixture):
        def __enter__(self):
            raise RuntimeError("TEST_ONLY authentication unavailable before dispatch")

    with pytest.raises(RuntimeError, match="authentication unavailable"):
        behavior_test.resume_stream_recovery(
            run["run_id"],
            preview["recovery_sha256"],
            user_authorization="TEST_ONLY valid new explicit permission",
            provider_factory=Unavailable,
        )
    with connect() as db:
        assert (
            dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone())
            == original
        )
        assert db.execute("SELECT count(*) FROM audit").fetchone()[0] == audit_count
        assert db.execute("SELECT count(*) FROM harness_calls").fetchone()[0] == call_count
    assert behavior_test.preview_stream_recovery(run["run_id"]) == preview
    CutoffFixture.cutoff = False
    behavior_test.resume_stream_recovery(
        run["run_id"],
        preview["recovery_sha256"],
        user_authorization="TEST_ONLY same approval after setup repaired",
        provider_factory=CutoffFixture,
    )
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
