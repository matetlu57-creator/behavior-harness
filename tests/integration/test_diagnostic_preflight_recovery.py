"""A diagnostic count outage must not complete its checkpoint or replay the main call."""

import json

import pytest

from test_autonomous_sdk_runtime import sdk_case as sdk_case, simulated_google, latest
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker, autonomous_agent
from mouse_harness.gcs_transport import TransportError
from mouse_harness.store import connect


@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "protocol_repair": True}], indirect=True)
@pytest.mark.parametrize(
    "outages,block", [(1, None), (3, None), (1, "cancel"), (1, "changed"), (0, "unknown")]
)
def test_diagnostic_preflight_resumes_same_call_and_stops_after_existing_limit(
    client, sdk_case, outages, block
):
    _, run = sdk_case
    Base, _ = simulated_google()
    main_creates, diagnostic_creates, diagnostic_counts = [], [], []

    class Provider(Base):
        def count(self, payload, **kwargs):
            with connect() as db:
                call = json.loads(
                    db.execute("SELECT record FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                )
            if call["stage"] == "fault_diagnose":
                diagnostic_counts.append(call["paid_call_id"])
                if len(diagnostic_counts) <= outages:
                    raise TransportError("request_outcome_unknown_no_retry", cause_type="ConnectTimeout")
            return super().count(payload, **kwargs)

        def __enter__(self):
            super().__enter__()

            def create(request):
                with connect() as db:
                    call = json.loads(
                        db.execute("SELECT record FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                    )
                if call["stage"] != "fault_diagnose":
                    main_creates.append(call["paid_call_id"])
                    return {
                        "id": "known-failed-main",
                        "status": "failed",
                        "model": "gemini-3.8-flash",
                        "steps": [],
                        "errors": [{"code": "unimplemented", "message": "synthetic terminal failure"}],
                    }
                diagnostic_creates.append(call["paid_call_id"])
                if block == "unknown":
                    raise TransportError("request_outcome_unknown_no_retry", cause_type="ReadTimeout")
                return {
                    "id": "diagnostic-stop",
                    "status": "completed",
                    "model": "gemini-3.8-flash",
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 20, "total_tokens": 120},
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "action": "stop",
                                            "diagnosis": "Synthetic diagnosis stops; preserve the failed main call.",
                                        }
                                    ),
                                }
                            ],
                        }
                    ],
                }

            self.sdk.create = create
            return self

    assert analysis_worker.process_one(provider_factory=Provider)
    row, calls = latest(run["id"])
    failed = next(c for c in calls if c["stage"] == "video_understand")
    pending = next(c for c in calls if c["stage"] == "fault_diagnose")
    failed_receipt = (failed["record"], failed["reserved_usd"], failed["cost_usd"])
    if block == "unknown":
        assert diagnostic_creates == [pending["id"]] and pending["state"] == "generation_dispatched"
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
        assert len(main_creates) == 1 and len(diagnostic_creates) == 1
        return
    assert not diagnostic_creates and len(main_creates) == 1
    assert pending["state"] == "preparing" and pending["reserved_usd"] == 0
    assert not json.loads(pending["record"]).get("dispatch_started")

    if block:
        with connect() as db:
            if block == "cancel":
                db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["id"],))
            else:
                graph = db.execute(
                    "SELECT id,record FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                    (run["id"],),
                ).fetchone()
                record = json.loads(graph["record"])
                record["payload"]["contents"][0]["parts"][0]["text"] += " changed"
                db.execute("UPDATE graph_calls SET record=? WHERE id=?", (json.dumps(record), graph["id"]))
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
        assert not diagnostic_creates and len(diagnostic_counts) == 1 and len(main_creates) == 1
        _, calls = latest(run["id"])
        after = next(c for c in calls if c["id"] == failed["id"])
        assert (after["record"], after["reserved_usd"], after["cost_usd"]) == failed_receipt
        return

    assert autonomous_agent.process_recoverable(provider_factory=Provider)
    if outages == 3:
        assert autonomous_agent.process_recoverable(provider_factory=Provider)
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
        assert len(diagnostic_counts) == 3 and not diagnostic_creates
    else:
        assert diagnostic_creates == [pending["id"]]
        assert len(diagnostic_counts) == 2
        assert not autonomous_agent.process_recoverable(provider_factory=Provider)
    assert len(main_creates) == 1  # Never replay the failed or billing-unknown main generation.
    row, calls = latest(run["id"])
    failed_after = next(c for c in calls if c["id"] == failed["id"])
    assert (failed_after["record"], failed_after["reserved_usd"], failed_after["cost_usd"]) == failed_receipt
    assert row["cost_usd"] is None
    assert [c["id"] for c in calls if c["stage"] == "fault_diagnose"] == [pending["id"]]
    with connect() as db:
        graph = json.loads(
            db.execute(
                "SELECT record FROM graph_calls WHERE run_id=? AND json_extract(record,'$.paid_call_id')=?",
                (run["id"], pending["id"]),
            ).fetchone()[0]
        )
    assert len(graph["preflight_resumptions"]) == (2 if outages == 3 else 1)
    assert all(
        r["paid_call_id"] == pending["id"] and r["prior_model_dispatched"] is False
        for r in graph["preflight_resumptions"]
    )
