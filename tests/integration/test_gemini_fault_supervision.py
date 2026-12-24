"""Provider failures stay distinct from billing, with no live Google traffic."""

import copy
import json
from pathlib import Path

import httpx
import pytest

from test_autonomous_sdk_runtime import sdk_case as sdk_case, latest
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker
from mouse_harness.interactions_provider import SdkInteractionProvider
from mouse_harness.store import connect
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness import autonomous_agent


def failed_provider(*, via_get=False, usage=None):
    wires = []

    def handle(request):
        wire = json.loads(request.content) if request.content else None
        wires.append((request.method, request.url.path, wire))
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 100})
        result = {
            "id": "synthetic-failed-interaction",
            "status": "failed",
            "model": "gemini-3.8-flash",
            "errors": [{"code": "unimplemented", "message": "Internal error encountered."}],
            "usage": copy.deepcopy(usage or {}),
            "steps": [],
        }
        if request.method == "POST" and via_get:
            result = {**result, "status": "in_progress"}
        return httpx.Response(200, json=result)

    class Provider(SdkInteractionProvider):
        def __init__(self, settings, *, profile):
            super().__init__(
                settings,
                profile=profile,
                token_getter=lambda _: "offline-token",
                http_transport=httpx.MockTransport(handle),
                poll_interval=0,
            )

        def upload_whole(self, path, run_id, attempt_id, before_dispatch):
            assert Path(path).is_file()
            uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
            before_dispatch(uri)
            return uri

    return Provider, wires


@pytest.mark.parametrize("via_get", [False, True])
def test_sdk_terminal_failure_is_not_hidden_by_empty_usage(client, sdk_case, via_get):
    _, run = sdk_case
    provider, wires = failed_provider(via_get=via_get)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    record = json.loads(row["record"])
    assert row["state"] == "outcome_unknown"
    assert record["error_type"] == "SDK_INTERACTION_FAILED"
    failure = record["provider_failure"]
    assert failure["status"] == "failed"
    assert failure["errors"] == [{"code": "unimplemented", "message": "Internal error encountered."}]
    assert failure["billing_state"] == "unknown"
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert len(paid) == 1 and paid[0]["cost_usd"] is None and paid[0]["reserved_usd"] > 0
    assert len([w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]) == 1
    with connect() as db:
        graph = db.execute("SELECT * FROM graph_calls WHERE run_id=?", (run["id"],)).fetchone()
    assert graph["state"] == "provider_failed"
    saved = json.loads(graph["record"])
    assert Path(saved["response_file"]).is_file()
    assert saved["provider_failure"] == failure


def supervised_provider(scenario="stop"):
    wires, originals, states = [], {}, {}
    usage = {
        "total_input_tokens": 1000,
        "total_output_tokens": 100,
        "total_tool_use_tokens": 0,
        "total_tokens": 1100,
    }

    def normal(record, identifier):
        body = OfflineProvider().generate(record["payload"])
        steps = []
        for part in body["candidates"][0]["content"]["parts"]:
            if "functionCall" in part:
                fc = part["functionCall"]
                steps.append(
                    {"type": "function_call", "id": fc["id"], "name": fc["name"], "arguments": fc["args"]}
                )
            elif "text" in part and not part.get("thought"):
                steps.append({"type": "model_output", "content": [{"type": "text", "text": part["text"]}]})
        return {
            "id": identifier,
            "status": "requires_action" if any(s["type"] == "function_call" for s in steps) else "completed",
            "model": "gemini-3.8-flash",
            "steps": steps,
            "usage": dict(usage),
        }

    def handle(request):
        wire = json.loads(request.content) if request.content else None
        wires.append((request.method, request.url.path, wire))
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 100})
        if request.method == "GET":
            identifier = request.url.path.rsplit("/", 1)[-1]
            if scenario in {"poll_recovered", "poll_conflict"}:
                return httpx.Response(200, json=normal(originals[identifier], identifier))
            return httpx.Response(200, json=states[identifier])
        with connect() as db:
            row = db.execute("SELECT record FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()
            record = json.loads(row[0])
            paid = db.execute("SELECT * FROM harness_calls WHERE id=?", (record["paid_call_id"],)).fetchone()
        assert json.loads(paid["record"])["dispatch_started"] and paid["reserved_usd"] > 0
        identifier = "remote-" + paid["id"]
        if record["stage"] == "fault_diagnose":
            assert wire["background"] is False and wire["store"] is False
            assert "previous_interaction_id" not in wire and not wire["tools"]
            assert all(c["type"] == "text" for s in wire["input"] for c in s["content"])
            if scenario == "diagnostic_unavailable":
                return httpx.Response(503, json={"error": {"message": "synthetic unavailable"}})
            action = (
                "retry_foreground"
                if scenario.startswith("retry") or scenario == "blocked_retry"
                else "poll_known_interaction"
                if scenario.startswith("poll")
                else "stop"
            )
            result = {
                "id": identifier,
                "status": "completed",
                "model": "gemini-3.8-flash",
                "usage": dict(usage),
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "action": action,
                                        "diagnosis": "Gemini合成诊断：依据故障和费用状态选择受限动作。",
                                    }
                                ),
                            }
                        ],
                    }
                ],
            }
            if scenario == "stateless_stop":
                result.pop("id")
            return httpx.Response(200, json=result)
        if not originals:
            result = {
                "id": identifier,
                "status": "failed",
                "model": "gemini-3.8-flash",
                "errors": [{"code": "unimplemented", "message": "Internal error encountered."}],
                "usage": (
                    {
                        "total_input_tokens": 10,
                        "total_output_tokens": 0,
                        "total_tool_use_tokens": 0,
                        "total_tokens": 10,
                    }
                    if scenario == "poll_conflict"
                    else dict(usage)
                    if scenario.startswith("retry")
                    else {}
                ),
                "steps": [],
            }
            originals[identifier], states[identifier] = record, result
            return httpx.Response(200, json=result)
        if record["stage"] == "video_understand":
            attempts = states.get("understand_attempts", 0) + 1
            states["understand_attempts"] = attempts
            assert scenario.startswith("retry") and wire["background"] is (attempts != 1)
            if scenario == "retry_json" and attempts == 1:
                result = normal(record, identifier)
                result["steps"] = [
                    {"type": "model_output", "content": [{"type": "text", "text": "{bad-json"}]}
                ]
                return httpx.Response(200, json=result)
        return httpx.Response(200, json=normal(record, identifier))

    class Provider(SdkInteractionProvider):
        def __init__(self, settings, *, profile):
            super().__init__(
                settings,
                profile=profile,
                token_getter=lambda _: "offline-token",
                http_transport=httpx.MockTransport(handle),
                poll_interval=0,
            )

        def upload_whole(self, path, run_id, attempt_id, before_dispatch):
            uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
            before_dispatch(uri)
            return uri

    return Provider, wires


@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "thinking_level": "HIGH"}], indirect=True)
def test_highest_thinking_also_reaches_independent_diagnostic(client, sdk_case):
    _, run = sdk_case
    provider, wires = supervised_provider("stateless_stop")
    assert analysis_worker.process_one(provider_factory=provider)
    row, _ = latest(run["id"])
    assert json.loads(row["record"])["agent_diagnosis"]["state"] == "completed"
    posts = [w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]
    assert len(posts) == 2
    assert all(w[2]["generation_config"]["thinking_level"] == "high" for w in posts)


@pytest.mark.parametrize("sdk_case", ["supervisor"], indirect=True)
@pytest.mark.parametrize(
    "scenario", ["stop", "stateless_stop", "blocked_retry", "diagnostic_unavailable", "poll_failed"]
)
def test_unknown_fee_allows_only_one_text_diagnosis_not_video_replay(client, sdk_case, scenario):
    conv, run = sdk_case
    provider, wires = supervised_provider(scenario)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    record = json.loads(row["record"])
    assert row["state"] == "outcome_unknown", record
    assert record["provider_failure"]["errors"][0]["code"] == "unimplemented"
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert len(paid) == 2 and paid[0]["cost_usd"] is None and paid[0]["reserved_usd"] > 0
    assert paid[1]["stage"] == "fault_diagnose"
    assert json.loads(paid[1]["record"])["media_source_frame_range"] is None
    posts = [w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]
    assert len(posts) == 2
    assert record["agent_diagnosis"]["state"] == (
        "failed" if scenario in {"blocked_retry", "diagnostic_unavailable"} else "completed"
    )
    before = len(wires)
    assert not autonomous_agent.process_recoverable(provider_factory=provider)
    assert not analysis_worker.process_one(provider_factory=provider)
    assert len(wires) == before
    trace = client.get(f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/graph").json()
    assert trace["provider_failure"]["errors"][0]["code"] == "unimplemented"
    assert "__failure_diagnose" in trace["compiled"]["nodes"]


@pytest.mark.parametrize("sdk_case", ["supervisor"], indirect=True)
def test_saved_stateless_diagnosis_restores_model_stop_without_new_requests(client, sdk_case, monkeypatch):
    from mouse_harness.gcs_transport import TransportError
    from mouse_harness.config import data_root
    from mouse_harness.workflow_prompts import digest

    _, run = sdk_case
    provider, wires = supervised_provider("stateless_stop")
    generate = SdkInteractionProvider.generate

    def old_missing_id_bug(self, payload):
        result = generate(self, payload)
        if payload.get("sdk_runtime_options", {}).get("store") is False:
            raise TransportError("sdk_create_missing_id_no_retry")
        return result

    with monkeypatch.context() as m:
        m.setattr(SdkInteractionProvider, "generate", old_missing_id_bug)
        assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert json.loads(row["record"])["agent_diagnosis"]["state"] == "failed"
    original = next(c for c in calls if c["stage"] == "video_understand")
    diagnostic = next(c for c in calls if c["stage"] == "fault_diagnose")
    raw_path = data_root() / "harness_context" / run["id"] / diagnostic["id"] / "sdk-create-response.json"
    raw_before = raw_path.read_bytes()
    before = len(wires)
    assert autonomous_agent.process_recoverable(provider_factory=provider)
    assert len(wires) == before
    assert raw_path.read_bytes() == raw_before
    row, calls = latest(run["id"])
    record = json.loads(row["record"])
    assert row["state"] == "outcome_unknown" and row["cost_usd"] is None
    assert record["agent_diagnosis"]["state"] == "completed"
    assert record["agent_diagnosis"]["action"] == "stop"
    assert record["result_status"] == "stopped_by_gemini"
    assert record["model_failure_report"]["diagnosis"].startswith("Gemini合成诊断")
    restored = next(c for c in calls if c["id"] == diagnostic["id"])
    assert restored["state"] == "responded" and restored["cost_usd"] > 0 and restored["reserved_usd"] == 0
    assert json.loads(restored["record"])["saved_response_recovery"] == {
        "raw_response_sha256": digest(json.loads(raw_before)),
        "new_generation_requests": 0,
        "recovered_at": json.loads(restored["record"])["saved_response_recovery"]["recovered_at"],
    }
    assert dict(next(c for c in calls if c["id"] == original["id"])) == dict(original)
    assert not autonomous_agent.process_recoverable(provider_factory=provider)
    assert len(wires) == before


@pytest.mark.parametrize("sdk_case", ["supervisor"], indirect=True)
@pytest.mark.parametrize("scenario", ["retry", "retry_json", "poll_recovered"])
def test_gemini_recovery_resumes_same_graph_and_preserves_failed_response(client, sdk_case, scenario):
    _, run = sdk_case
    provider, wires = supervised_provider(scenario)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    assert row["reserved_usd"] == 0 and row["cost_usd"] is not None
    with connect() as db:
        first = db.execute(
            "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid LIMIT 1", (run["id"],)
        ).fetchone()
        count = db.execute(
            "SELECT count(*) FROM conversation_artifacts WHERE run_id=?", (run["id"],)
        ).fetchone()[0]
    original = json.loads(first[0])
    body = json.loads(Path(original["response_file"]).read_text(encoding="utf-8"))
    assert body["sdk_interaction"]["status"] == "failed"
    assert count == 8
    assert len([c for c in calls if c["stage"] == "fault_diagnose"]) == 1
    assert not autonomous_agent.process_recoverable(provider_factory=provider)


@pytest.mark.parametrize("sdk_case", ["supervisor"], indirect=True)
def test_poll_changed_settled_usage_stops_without_repricing_original(client, sdk_case):
    _, run = sdk_case
    provider, wires = supervised_provider("poll_conflict")
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    record = json.loads(row["record"])
    assert row["state"] == "outcome_unknown", record
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert paid[0]["cost_usd"] == pytest.approx(0.000015)
    assert row["cost_usd"] is None
    assert json.loads(paid[0]["record"])["billing_conflict"]["observed_estimate_usd"] > paid[0]["cost_usd"]
    assert record["agent_diagnosis"]["recovery_error"] == "USAGE_SETTLEMENT_CONFLICT"
    assert len([w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]) == 2


# This covers the original reservation, but not that reservation plus a diagnosis.
@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "budget_usd": 1.20}], indirect=True)
def test_diagnostic_cannot_spend_unknown_reservation_twice(client, sdk_case):
    _, run = sdk_case
    provider, wires = supervised_provider("stop")
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "outcome_unknown"
    assert json.loads(row["record"])["agent_diagnosis"]["error"] == "RUN_BUDGET_PAUSED"
    assert len([w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]) == 1
