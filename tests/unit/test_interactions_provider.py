"""Official SDK wire tests for the graph bridge, without credentials or network."""

import copy
import json

import httpx
import pytest

from mouse_harness.gcs_transport import TransportError, prepare_config
from mouse_harness.domain import DomainError
from mouse_harness.interactions_provider import SdkInteractionProvider, interaction_request, response_body
from mouse_harness.provider_profile import current_profile
from mouse_harness.video_context import needs_compression
from mouse_harness.workflow_prompts import digest


def payload():
    return {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "fileData": {"fileUri": "gs://fixture-private/video.mp4", "mimeType": "video/mp4"},
                        "mediaProcessing": "AGENTIC",
                    },
                    {"text": "USER_FROZEN_PROMPT"},
                ],
            }
        ],
        "systemInstruction": {"parts": [{"text": "USER_SYSTEM_ALL_EIGHT"}]},
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "read_source_metadata",
                        "description": "metadata",
                        "parameters": {"type": "OBJECT", "properties": {}},
                    }
                ]
            }
        ],
        "generationConfig": {
            "maxOutputTokens": 65536,
            "responseSchema": {"type": "OBJECT"},
            "thinkingConfig": {"thinkingLevel": "LOW"},
        },
    }


def raw(identifier="interaction-a", status="completed", *, tool=False):
    return {
        "id": identifier,
        "status": status,
        "model": "gemini-3.8-flash",
        "steps": (
            [{"type": "function_call", "id": "call-a", "name": "read_source_metadata", "arguments": {}}]
            if tool
            else [{"type": "model_output", "content": [{"type": "text", "text": '{"ok":true}'}]}]
        ),
        "usage": {
            "total_input_tokens": 100,
            "total_output_tokens": 10,
            "total_thought_tokens": 2,
            "total_tool_use_tokens": 3,
            "total_cached_tokens": 90,
            "total_tokens": 115,
            "future_usage_field": {"opaque": 123},
        },
    }


def test_polled_history_does_not_reexecute_answered_tools_or_join_old_outputs():
    response = raw()
    response["steps"] = [
        {"type": "function_result", "call_id": "old", "result": []},
        {"type": "user_input", "content": []},
        {"type": "model_output", "content": [{"type": "text", "text": '{"old":true}'}]},
        {"type": "function_call", "id": "old", "name": "read_source_metadata", "arguments": {}},
        {"type": "function_result", "call_id": "old", "result": []},
        {"type": "model_output", "content": [{"type": "text", "text": '{"ok":'}]},
        {"type": "model_output", "content": [{"type": "text", "text": "true}"}]},
    ]
    original = copy.deepcopy(response)
    normalized = response_body(response, "binding", "hash")
    parts = normalized["candidates"][0]["content"]["parts"]
    assert parts == [{"text": '{"ok":'}, {"text": "true}"}]
    assert normalized["sdk_interaction"]["raw_response"] == original == response


@pytest.mark.parametrize("status", ["requires_action", "completed"])
def test_polled_history_retains_only_unanswered_function_calls(status):
    response = raw(status=status)
    response["steps"] = [
        {"type": "function_call", "id": "old", "name": "read_source_metadata", "arguments": {}},
        {"type": "function_result", "call_id": "old", "result": []},
        {"type": "function_call", "id": "new", "name": "read_tracks", "arguments": {"start": 5}},
    ]
    parts = response_body(response, "binding", "hash")["candidates"][0]["content"]["parts"]
    assert parts == [{"functionCall": {"id": "new", "name": "read_tracks", "args": {"start": 5}}}]


def test_completed_processing_preserves_pending_client_tool_before_latest_input():
    response = raw(status="completed")
    response["steps"] = [
        {"type": "user_input", "content": []},
        {"type": "function_call", "id": "metadata", "name": "read_source_metadata", "arguments": {}},
        {"type": "user_input", "content": []},
        {"type": "processing_call", "id": "video", "signature": "opaque-call"},
        {"type": "processing_result", "call_id": "video", "signature": "opaque-result"},
    ]
    original = copy.deepcopy(response)
    normalized = response_body(response, "binding", "hash")
    assert normalized["candidates"][0]["content"]["parts"] == [
        {"functionCall": {"id": "metadata", "name": "read_source_metadata", "args": {}}}
    ]
    assert normalized["sdk_interaction"]["raw_response"] == original == response


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_failed_or_cancelled_response_never_executes_pending_tools(status):
    response = raw(status=status, tool=True)
    normalized = response_body(response, "binding", "hash")
    assert normalized["candidates"][0]["content"]["parts"] == []
    assert "sdkInteraction" not in normalized["candidates"][0]["content"]
    assert normalized["sdk_interaction"]["id"] == "interaction-a"
    assert normalized["sdk_interaction"]["status"] == status


def test_interaction_request_defaults_thinking_level_to_medium():
    p = payload()
    p["generationConfig"].pop("thinkingConfig", None)
    req = interaction_request(p, current_profile(), "bind")
    assert req["generation_config"]["thinking_level"] == "medium"


def test_interaction_request_skips_unresumable_model_turn_in_history():
    p = payload()
    resumable_content = response_body(raw(identifier="valid-int", status="requires_action"), "bind", "h")[
        "candidates"
    ][0]["content"]
    unresumable_failed_content = response_body(raw(identifier="failed-int", status="failed"), "bind", "h")[
        "candidates"
    ][0]["content"]
    p["contents"] = [
        {"role": "user", "parts": [{"text": "INITIAL"}]},
        resumable_content,
        unresumable_failed_content,
        {"role": "user", "parts": [{"text": "FOLLOW_UP"}]},
    ]
    req = interaction_request(p, current_profile(), "bind")
    assert req["previous_interaction_id"] == "valid-int"
    assert len(req["input"]) == 1
    assert req["input"][0]["content"][0]["text"] == "FOLLOW_UP"


@pytest.mark.parametrize("runtime_repair", [False, True])
def test_tool_envelope_preserves_empty_values_without_changing_original(runtime_repair):
    original = {"facts": {"events": [], "absent": None, "empty": {}, "nested": [[], {}, None]}, "ok": False}
    data = payload()
    data["contents"] = [
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": "c1",
                        "name": "read_task_memory",
                        "response": copy.deepcopy(original),
                    }
                }
            ],
        }
    ]
    if runtime_repair:
        data["sdk_runtime_options"] = {"tool_result_encoding": "json_envelope"}
    before = copy.deepcopy(data)
    request = interaction_request(
        data,
        current_profile(),
        "bind",
        protocol=("typed_tool_content_v1" if runtime_repair else "json_tool_envelope_v2"),
    )
    result = request["input"][0]
    outer = json.loads(result["result"][0]["text"])
    assert isinstance(outer["tool_result_json"], str) and outer["tool_result_json"]
    assert json.loads(outer["tool_result_json"]) == original
    assert data == before and result["call_id"] == "c1" and result["is_error"] is False


def open_provider(tmp_path, handler, protocol=None):
    settings = prepare_config("fixture-project", tmp_path / "cloud.json")
    provider = SdkInteractionProvider(
        settings,
        profile=current_profile(),
        token_getter=lambda _: "offline-token",
        http_transport=httpx.MockTransport(handler),
        poll_interval=0,
    )
    provider.__enter__()
    provider.set_read_timeout(600)
    provider.configure_session(
        {
            "run_id": "a" * 32,
            "authorization_sha256": "b" * 64,
            "plan": {"input_hashes": [], **({"sdk_protocol": protocol} if protocol else {})},
        }
    )
    return provider


@pytest.mark.parametrize("protocol", [None, "typed_tool_content_v1"])
def test_real_sdk_initial_video_count_tool_result_delta_and_raw_usage(tmp_path, protocol):
    wires = []

    def handler(request):
        wire = json.loads(request.content)
        wires.append((request, wire))
        if request.url.path.endswith(":countTokens"):
            assert "sdkInteraction" not in request.content.decode()
            assert wire["contents"][0]["parts"][0]["mediaProcessing"] == "STATIC"
            return httpx.Response(200, json={"totalTokens": 123})
        assert request.url.path == "/v1beta1/projects/fixture-project/locations/global/interactions"
        if "previous_interaction_id" not in wire:
            assert wire["input"][0]["content"][0] == {
                "type": "video",
                "uri": "gs://fixture-private/video.mp4",
                "mime_type": "video/mp4",
                "processing": "agentic",
            }
            assert wire["system_instruction"] == "USER_SYSTEM_ALL_EIGHT"
            assert wire["tools"][0]["parameters"]["type"] == "object"
            return httpx.Response(200, json=raw(status="requires_action", tool=True))
        assert wire["previous_interaction_id"] == "interaction-a"
        result = wire["input"][0]
        assert len(wire["input"]) == 1
        assert {k: v for k, v in result.items() if k != "result"} == {
            "type": "function_result",
            "call_id": "call-a",
            "name": "read_source_metadata",
            "is_error": False,
        }
        if protocol:
            assert len(result["result"]) == 1 and result["result"][0]["type"] == "text"
            text = result["result"][0]["text"]
        else:
            text = result["result"]
        assert json.loads(text) == {"source": "untouched"}
        return httpx.Response(200, json=raw("interaction-b"))

    provider = open_provider(tmp_path, handler, protocol)
    try:
        first = payload()
        folder = tmp_path / "first"
        folder.mkdir()
        provider.prepare_call(first, folder)
        assert provider.count(first, baseline_fps=1) == 123
        result = provider.generate(first)
        assert result["usageMetadata"]["cachedContentTokenCount"] == 90
        assert result["sdk_interaction"]["raw_response"]["usage"]["future_usage_field"] == {"opaque": 123}
        second = copy.deepcopy(first)
        second["contents"] += [
            result["candidates"][0]["content"],
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call-a",
                            "name": "read_source_metadata",
                            "response": {"source": "untouched"},
                        }
                    }
                ],
            },
        ]
        folder2 = tmp_path / "second"
        folder2.mkdir()
        provider.prepare_call(second, folder2)
        provider.generate(second)
        assert len(wires) == 3  # One unbilled count + exactly two generation creates.
        assert all(
            r.extensions["timeout"] == {"connect": 30, "read": 600, "write": 120, "pool": 10}
            for r, _ in wires
        )
    finally:
        provider.__exit__()


def test_background_id_reconnect_only_polls_same_interaction(tmp_path):
    first_requests, recovery_requests = [], []

    def handler(request):
        first_requests.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "known-id", "status": "in_progress"})
        raise httpx.ReadTimeout("offline poll timeout", request=request)

    folder = tmp_path / "call"
    folder.mkdir()
    p = open_provider(tmp_path, handler)
    p.prepare_call(payload(), folder)
    with pytest.raises(TransportError, match="sdk_poll_pending"):
        p.generate(payload())
    p.__exit__()

    def recovered(request):
        recovery_requests.append(request.method)
        assert request.method == "GET" and request.url.path.endswith("/interactions/known-id")
        return httpx.Response(200, json=raw("known-id"))

    p = open_provider(tmp_path, recovered)
    try:
        p.prepare_call(payload(), folder)
        assert p.poll_existing(payload())["sdk_interaction"]["id"] == "known-id"
        assert first_requests == ["POST", "GET"] and recovery_requests == ["GET"]
    finally:
        p.__exit__()


def test_unknown_create_cannot_be_replaced_by_poll_or_automatic_generation(tmp_path):
    requests = []

    def handler(request):
        requests.append(request.method)
        raise httpx.ReadTimeout("unknown create", request=request)

    p = open_provider(tmp_path, handler)
    folder = tmp_path / "call"
    folder.mkdir()
    try:
        p.prepare_call(payload(), folder)
        with pytest.raises(TransportError):
            p.generate(payload())
        with pytest.raises(DomainError, match="只读恢复禁止生成"):
            p.poll_existing(payload())
        assert requests == ["POST"]
    finally:
        p.__exit__()


def test_server_context_binding_compression_and_summary_rebase():
    p = payload()
    content = response_body(raw(), "scoped-binding", digest(p))["candidates"][0]["content"]
    p["contents"] += [content, {"role": "user", "parts": [{"text": "NEXT_STAGE"}]}]
    request = interaction_request(p, current_profile(), "scoped-binding")
    assert request["previous_interaction_id"] == "interaction-a"
    assert "gs://" not in json.dumps(request["input"])  # URI already belongs to server state.
    with pytest.raises(DomainError, match="不属于"):
        interaction_request(p, current_profile(), "other-run")
    p["contents"][1]["sdkInteraction"]["context_input_tokens"] = 700_000
    assert needs_compression(p, {"workflow": {"limits": {"context_bytes": 1_000_000}}})
    fresh = interaction_request(payload(), current_profile(), "scoped-binding")
    assert "previous_interaction_id" not in fresh  # A verified summary opens a fresh native context.


def test_completed_stateless_text_without_id_is_usable_and_cached_without_network(tmp_path):
    requests = []
    reply = raw()
    reply.pop("id")

    def handler(request):
        requests.append(request.method)
        wire = json.loads(request.content)
        assert wire["store"] is False and wire["background"] is False
        assert not wire["tools"] and "previous_interaction_id" not in wire
        return httpx.Response(200, json=reply)

    p = open_provider(tmp_path, handler)
    request = payload()
    request["contents"] = [{"role": "user", "parts": [{"text": "DIAGNOSE_ONLY"}]}]
    request["tools"] = []
    request["sdk_runtime_options"] = {"background": False, "store": False}
    folder = tmp_path / "diagnosis"
    folder.mkdir()
    try:
        p.prepare_call(request, folder)
        body = p.generate(request)
        assert body["candidates"][0]["content"] == {"role": "model", "parts": [{"text": '{"ok":true}'}]}
        assert body["sdk_interaction"]["id"] is None
        assert body["sdk_interaction"]["raw_response"]["usage"] == reply["usage"]
        assert body["usageMetadata"]["promptTokenCount"] == 100
        assert p.poll_existing(request) == body
        assert requests == ["POST"]
    finally:
        p.__exit__()


@pytest.mark.parametrize(
    "case", ["stored", "background", "pending", "tool_result", "empty", "tools", "previous"]
)
def test_missing_id_is_not_accepted_for_stateful_or_unfinished_reply(tmp_path, case):
    reply = raw(status="in_progress" if case == "pending" else "completed", tool=case == "tool_result")
    reply.pop("id")
    if case == "empty":
        reply["steps"] = []
    request = payload()
    request["tools"] = []
    request["sdk_runtime_options"] = {"background": case == "background", "store": case == "stored"}
    p = open_provider(tmp_path, lambda _: httpx.Response(200, json=reply))
    if case == "tools":
        request["tools"] = payload()["tools"]
    if case == "previous":
        content = response_body(raw(), p.binding, digest(request))["candidates"][0]["content"]
        request["contents"] += [content, {"role": "user", "parts": [{"text": "CONTINUE"}]}]
    folder = tmp_path / "invalid"
    folder.mkdir()
    try:
        p.prepare_call(request, folder)
        with pytest.raises(TransportError, match="sdk_create_missing_id_no_retry"):
            p.generate(request)
    finally:
        p.__exit__()
