"""Exercise Gemini-selected inspections and actual SDK recovery wire, offline."""

import json

import pytest

from test_autonomous_sdk_runtime import sdk_case as sdk_case, simulated_google, latest
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker
from mouse_harness.store import connect


@pytest.mark.parametrize(
    "sdk_case", [{"supervisor": True, "protocol_repair": True, "legacy_tool_wire": True}], indirect=True
)
@pytest.mark.parametrize("action", ["retry_foreground", "retry_without_schema", "retry_tool_json_envelope"])
def test_model_inspects_failed_continuation_and_repairs_without_erasing_unknown_bill(
    client, sdk_case, action
):
    _, run = sdk_case
    Base, wires = simulated_google()
    diagnostic_rounds = []
    failed = []
    recovery_wires = []

    class Provider(Base):
        def __enter__(self):
            super().__enter__()
            original = self.sdk.create

            def create(request):
                with connect() as db:
                    record = json.loads(
                        db.execute("SELECT record FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                    )
                if record["stage"] == "fault_diagnose":
                    facts = json.loads(record["payload"]["contents"][0]["parts"][0]["text"])
                    diagnostic_rounds.append(facts)
                    assert request["store"] and not request["background"]
                    assert "previous_interaction_id" not in request
                    if not facts["inspection_results"]:
                        names = ["inspect_failed_request", "check_failed_protocol"]
                        assert set(names).issubset({t["name"] for t in request["tools"]})
                        steps = [
                            {"type": "function_call", "id": "inspect-" + name, "name": name, "arguments": {}}
                            for name in names
                        ]
                    else:
                        reports = {r["tool"]: r["result"] for r in facts["inspection_results"]}
                        assert reports["inspect_failed_request"]["has_previous_interaction"]
                        checks = reports["check_failed_protocol"]["checks"]
                        assert checks and all(
                            c["matched_prior_call"] and c["matched_name"] and c["json_text_valid"]
                            for c in checks
                        )
                        steps = [
                            {
                                "type": "model_output",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(
                                            {
                                                "action": action,
                                                "diagnosis": "合成Gemini根据完整协议检查选择恢复并验证原操作。",
                                            }
                                        ),
                                    }
                                ],
                            }
                        ]
                    return {
                        "id": "diagnostic-" + str(len(diagnostic_rounds)),
                        "status": "requires_action" if len(diagnostic_rounds) == 1 else "completed",
                        "model": "gemini-3.8-flash",
                        "steps": steps,
                        "usage": {"total_input_tokens": 100, "total_output_tokens": 20, "total_tokens": 120},
                    }
                if any(s.get("type") == "function_result" for s in request["input"]) and not failed:
                    failed.append(record)
                    return {
                        "id": "failed-known-terminal",
                        "status": "failed",
                        "model": "gemini-3.8-flash",
                        "steps": [],
                        "errors": [{"code": "unimplemented", "message": "Synthetic terminal failure"}],
                    }
                if failed:
                    recovery_wires.append(request)
                    assert request["background"] is (action == "retry_tool_json_envelope")
                    assert ("response_format" not in request) == (action == "retry_without_schema")
                    if action == "retry_tool_json_envelope":
                        for step in request["input"]:
                            if step["type"] == "function_result":
                                value = json.loads(step["result"][0]["text"])
                                decoded = json.loads(value["tool_result_json"])
                                assert isinstance(decoded, dict)
                return original(request)

            self.sdk.create = create
            return self

    assert analysis_worker.process_one(provider_factory=Provider)
    row, calls = latest(run["id"])
    detail = json.loads(row["record"])
    assert row["state"] == "awaiting_confirmation", {
        k: detail.get(k) for k in ("error_type", "error_message", "agent_diagnosis")
    }
    assert len(diagnostic_rounds) == 2 and recovery_wires
    assert recovery_wires[0]["previous_interaction_id"]
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    unknown = [c for c in paid if c["cost_usd"] is None]
    assert len(unknown) == 1 and unknown[0]["state"] == "provider_failed"
    assert unknown[0]["reserved_usd"] > 0 and row["cost_usd"] is None
    assert json.loads(row["record"])["agent_diagnosis"]["recovery_status"] == "resumed"
    assert len([c for c in paid if c["stage"] == "fault_diagnose"]) == 2
    assert wires  # Remaining workflow used the real SDK serializer over MockTransport.


@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "protocol_repair": True}], indirect=True)
def test_unknown_transport_outcome_is_not_replayed_by_protocol_policy(client, sdk_case):
    _, run = sdk_case
    Base, _ = simulated_google()
    dispatched = []

    class Provider(Base):
        def __enter__(self):
            super().__enter__()

            def create(request):
                from mouse_harness.gcs_transport import TransportError

                dispatched.append(request)
                raise TransportError("request_outcome_unknown_no_retry", cause_type="ReadTimeout")

            self.sdk.create = create
            return self

    assert analysis_worker.process_one(provider_factory=Provider)
    row, _ = latest(run["id"])
    assert row["state"] == "outcome_unknown"
    assert len(dispatched) == 1
