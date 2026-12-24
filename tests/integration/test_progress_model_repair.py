"""A Gemini continuation, not local rounding, corrects rejected discovery progress."""

import copy
import json
from pathlib import Path
from contextlib import contextmanager

import pytest

from test_autonomous_sdk_runtime import sdk_case as sdk_case, simulated_google, latest
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker, autonomous_agent, behavior_test
from mouse_harness.graph_runtime import Runtime
from mouse_harness.gcs_transport import TransportError
from mouse_harness.delivery import ready_run_archive
from mouse_harness.store import connect


@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "protocol_repair": True}], indirect=True)
@pytest.mark.parametrize(
    "mode",
    [
        "correct",
        "saved_response",
        "saved_response_cancel",
        "saved_response_corrupt",
        "saved_response_unknown",
        "repeat_invalid",
        "unknown",
    ],
)
def test_progress_failure_is_returned_to_same_model_context_and_bounded(client, sdk_case, mode, monkeypatch):
    _, run = sdk_case
    Base, wires = simulated_google()
    rejected, corrections = [], []

    class Provider(Base):
        def __enter__(self):
            super().__enter__()
            create = self.sdk.create

            def generate(request):
                with connect() as db:
                    call = json.loads(
                        db.execute("SELECT record FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                    )
                feedbacks = [
                    json.loads(p["text"])["validation_feedback"]
                    for s in request["input"]
                    if s.get("type") == "user_input"
                    for p in s.get("content", [])
                    if p.get("type") == "text" and "validation_feedback" in p.get("text", "")
                ]
                if call["stage"] == "behavior_detect" and feedbacks:
                    feedback = feedbacks[-1]
                    assert feedback["error_code"] == "ANALYSIS_PROGRESS_INVALID"
                    details = feedback["progress_constraints"]
                    assert details["target_end_seconds"] == call["context"]["clip_duration_seconds"]
                    assert details["expected_start_seconds"] == 0
                    assert "completion_matches_endpoint" in details["failed_checks"]
                    assert request["previous_interaction_id"] == rejected[-1]["id"]
                    corrections.append(copy.deepcopy(request))
                    if mode == "unknown":
                        raise TransportError("request_outcome_unknown_no_retry", cause_type="ReadTimeout")
                raw = create(request)
                if (
                    call["stage"] == "behavior_detect"
                    and raw["status"] == "completed"
                    and (not rejected or mode == "repeat_invalid")
                ):
                    part = next(
                        p
                        for s in raw["steps"]
                        if s["type"] == "model_output"
                        for p in s["content"]
                        if p["type"] == "text"
                    )
                    value = json.loads(part["text"])
                    value["analysis_progress"]["end_seconds"] = (
                        call["context"]["clip_duration_seconds"] - 0.0066666667
                    )
                    value["analysis_progress"]["has_more"] = False
                    part["text"] = json.dumps(value)
                    rejected.append(copy.deepcopy(raw))
                return raw

            self.sdk.create = generate
            return self

    model = behavior_test.RealBehaviorRuntime.model
    if mode.startswith("saved_response"):
        compile_graph = behavior_test.compiled_test

        @contextmanager
        def short_segments(*args, **kwargs):
            with compile_graph(*args, **kwargs) as (graph, runtime, config):
                yield graph, runtime, {**config, "recursion_limit": 6}

        monkeypatch.setattr(behavior_test, "compiled_test", short_segments)
        monkeypatch.setattr(behavior_test.RealBehaviorRuntime, "model", Runtime.model)
    assert analysis_worker.process_one(provider_factory=Provider)
    if mode.startswith("saved_response"):
        row, calls = latest(run["id"])
        assert row["state"] == "failed" and not corrections
        previous = next(c for c in calls if c["stage"] == "behavior_detect")
        receipt_before = (previous["record"], previous["cost_usd"])
        monkeypatch.setattr(behavior_test.RealBehaviorRuntime, "model", model)
        if mode != "saved_response":
            with connect() as db:
                if mode.endswith("cancel"):
                    db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["id"],))
                elif mode.endswith("unknown"):
                    db.execute("UPDATE harness_calls SET cost_usd=NULL WHERE id=?", (previous["id"],))
                else:
                    record = json.loads(
                        db.execute(
                            "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                            (run["id"],),
                        ).fetchone()[0]
                    )
                    Path(record["response_file"]).write_text("{", encoding="utf-8")
            before = len(wires)
            assert not autonomous_agent.process_recoverable(provider_factory=Provider)
            assert not corrections and len(wires) == before
            return
        assert autonomous_agent.process_recoverable(provider_factory=Provider)
        _, after = latest(run["id"])
        previous_after = next(c for c in after if c["id"] == previous["id"])
        assert (previous_after["record"], previous_after["cost_usd"]) == receipt_before
    row, calls = latest(run["id"])
    detail = json.loads(row["record"])
    assert corrections
    if mode in {"correct", "saved_response"}:
        assert row["state"] == "awaiting_confirmation", detail
        assert len(corrections) == 1
        assert detail["analysis_progress"]["discovery_pages"] == 1
        assert detail["analysis_progress"]["candidate_count"] == 8
        assert ready_run_archive(run["id"])["sample_count"] == 8
    elif mode == "repeat_invalid":
        assert row["state"] == "failed" and detail["error_type"] == "ANALYSIS_PROGRESS_INVALID"
        assert len(corrections) == 2 and len(rejected) == 3
        before = len(wires)
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
        assert len(wires) == before
    else:
        assert row["state"] == "outcome_unknown" and len(corrections) == 1
        before = len(wires)
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
        assert len(wires) == before
    assert rejected[0]["status"] == "completed"
    first = next(c for c in calls if c["stage"] == "behavior_detect")
    assert first["cost_usd"] is not None
