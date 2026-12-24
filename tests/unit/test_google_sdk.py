"""Real official SDK wire tests; every HTTP request stays in MockTransport."""

import copy
import json

import google.auth
import httpx
import pytest

from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError


@pytest.fixture
def sdk_factory(monkeypatch):
    def no_adc(*args, **kwargs):
        raise AssertionError("SDK transport must reuse the supplied token, never ADC")

    monkeypatch.setattr(google.auth, "default", no_adc)
    created = []

    def make(handler, *, request_hooks=(), response_hooks=()):
        from mouse_harness.google_sdk import GoogleSdkTransport

        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            headers={"Authorization": "Bearer synthetic-token"},
            timeout=httpx.Timeout(connect=30, read=600, write=120, pool=10),
            event_hooks={"request": list(request_hooks), "response": list(response_hooks)},
        )
        transport = GoogleSdkTransport(
            {"project_id": "sdk-test-project", "vertex_location": "global"},
            {"model": "gemini-3.8-flash", "api_version": "v1beta1"},
            client,
            "synthetic-token",
        )
        created.append(transport)
        return transport, client

    yield make
    for transport in created:
        transport.close()


def interaction_request():
    return {
        "model": "gemini-3.8-flash",
        "input": [
            {
                "type": "user_input",
                "content": [
                    {"type": "text", "text": "SYNTHETIC SDK TEST"},
                    {
                        "type": "video",
                        "uri": "gs://synthetic-bucket/synthetic.mp4",
                        "mime_type": "video/mp4",
                        "processing": "agentic",
                    },
                ],
            },
            {
                "type": "function_result",
                "call_id": "original-tool-call-id",
                "name": "read_source_metadata",
                "result": '{"duration_seconds":2}',
                "is_error": False,
            },
        ],
        "tools": [
            {
                "type": "function",
                "name": "read_source_metadata",
                "description": "Synthetic metadata lookup",
                "parameters": {"type": "object", "properties": {"source_id": {"type": "string"}}},
            }
        ],
        "previous_interaction_id": "previous-id",
        "background": True,
        "store": True,
    }


def test_create_and_get_preserve_wire_ids_agentic_and_all_usage(sdk_factory):
    requests = []
    usage = {
        "total_input_tokens": 120,
        "total_output_tokens": 30,
        "total_thought_tokens": 15,
        "total_tool_use_tokens": 8,
        "total_cached_tokens": 20,
        "total_tokens": 173,
        "input_tokens_by_modality": [{"modality": "video", "tokens": 90}],
        "future_accounting_field": {"preserve": True},
    }
    raw = {
        "id": "same-id",
        "status": "completed",
        "steps": [
            {
                "type": "function_call",
                "id": "next-tool-id",
                "name": "read_source_metadata",
                "arguments": {"source_id": "synthetic-source"},
            }
        ],
        "usage": usage,
        "future_response_field": [1, 2],
    }

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=raw)

    transport, _ = sdk_factory(handler)
    submitted = interaction_request()
    before = copy.deepcopy(submitted)
    assert transport.create(submitted) == raw
    assert transport.get("same-id") == raw
    assert submitted == before
    assert len(requests) == 2
    assert str(requests[0].url) == (
        "https://aiplatform.googleapis.com/v1beta1/projects/sdk-test-project/locations/global/interactions"
    )
    assert requests[0].method == "POST"
    assert requests[1].method == "GET"
    assert requests[1].url.path == requests[0].url.path + "/same-id"
    assert dict(requests[1].url.params) == {"stream": "false"}
    wire = json.loads(requests[0].content)
    assert wire == submitted
    assert requests[0].headers["authorization"] == "Bearer synthetic-token"


@pytest.mark.parametrize(
    "background,status", [(True, "queued"), (True, "requires_continuation"), (False, "requires_continuation")]
)
def test_create_returns_once_without_polling_or_automatic_continuation(sdk_factory, background, status):
    requests = []
    raw = {"id": "one-id", "status": status, "continuation_token": "do-not-continue", "steps": []}

    def handler(request):
        requests.append(request)
        assert len(requests) == 1, "SDK issued another model request"
        return httpx.Response(200, json=raw)

    transport, _ = sdk_factory(handler)
    request = interaction_request()
    request["background"] = background
    assert transport.create(request) == raw
    assert len(requests) == 1


@pytest.mark.parametrize("operation", ["create", "get", "count"])
@pytest.mark.parametrize("status", [400, 429, 503])
def test_http_error_is_redacted_and_never_retried(sdk_factory, operation, status):
    requests, hook_receipts = [], []

    def response_hook(response):
        hook_receipts.append((response.status_code, response.headers.get("retry-after")))

    def handler(request):
        requests.append(request)
        assert len(requests) == 1, "A paid request must never be retried inside the SDK"
        return httpx.Response(
            status,
            headers={"Retry-After": "0"},
            json={"error": {"code": status, "message": "synthetic-secret-response", "status": "ERROR"}},
        )

    transport, _ = sdk_factory(handler, response_hooks=[response_hook])
    with pytest.raises(TransportError) as caught:
        invoke(transport, operation)
    assert len(requests) == 1
    assert hook_receipts == [(status, "0")]
    assert caught.value.state == "http_error_no_retry"
    assert caught.value.http_status == status
    assert "synthetic-secret" not in str(caught.value)


@pytest.mark.parametrize("operation", ["create", "get", "count"])
@pytest.mark.parametrize("error_type", [httpx.ConnectTimeout, httpx.ReadTimeout])
def test_network_timeout_is_one_attempt_and_keeps_safe_cause(sdk_factory, operation, error_type):
    requests = []

    def handler(request):
        requests.append(request)
        assert len(requests) == 1, "SDK retried a transport failure"
        raise error_type("synthetic-secret-request", request=request)

    transport, _ = sdk_factory(handler)
    with pytest.raises(TransportError) as caught:
        invoke(transport, operation)
    assert len(requests) == 1
    assert caught.value.state == "request_outcome_unknown_no_retry"
    assert caught.value.http_status is None
    assert caught.value.cause_type == error_type.__name__
    assert "synthetic-secret" not in str(caught.value)


def invoke(transport, operation):
    if operation == "create":
        return transport.create(interaction_request())
    if operation == "get":
        return transport.get("same-id")
    return transport.count(count_payload(), baseline_fps=2.0)


def count_payload():
    return {
        "systemInstruction": {"parts": [{"text": "Synthetic system instruction"}]},
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": "SYNTHETIC COUNT"},
                    {
                        "fileData": {"mimeType": "video/mp4", "fileUri": "gs://synthetic-bucket/test.mp4"},
                        "mediaProcessing": "AGENTIC",
                    },
                ],
            }
        ],
        "tools": [
            {"functionDeclarations": [{"name": "read_source_metadata", "parameters": {"type": "OBJECT"}}]}
        ],
        "generationConfig": {"maxOutputTokens": 8192},
    }


def test_count_is_static_baseline_only_without_mutating_generation_payload(sdk_factory):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"totalTokens": 123})

    transport, _ = sdk_factory(handler)
    payload = count_payload()
    original = copy.deepcopy(payload)
    assert transport.count(payload, baseline_fps=2.0) == {"totalTokens": 123}
    assert payload == original
    assert len(requests) == 1
    assert str(requests[0].url) == (
        "https://aiplatform.googleapis.com/v1beta1/projects/sdk-test-project/locations/global/"
        "publishers/google/models/gemini-3.8-flash:countTokens"
    )
    wire = json.loads(requests[0].content)
    video = wire["contents"][0]["parts"][1]
    assert video["mediaProcessing"] == "STATIC"
    assert video["videoMetadata"] == {"fps": 2.0}
    assert (
        video["fileData"].get("fileUri", video["fileData"].get("file_uri"))
        == "gs://synthetic-bucket/test.mp4"
    )
    assert wire["systemInstruction"]["parts"] == payload["systemInstruction"]["parts"]
    assert wire["tools"][0]["functionDeclarations"][0]["name"] == "read_source_metadata"
    assert wire["generationConfig"]["maxOutputTokens"] == 8192
    assert transport.preflight_receipt == {
        "api_version": "v1beta1",
        "mode": "STATIC",
        "baseline_fps": 2.0,
        "agentic_usage_predicted": False,
    }


def test_dynamic_timeout_existing_refresh_hook_and_response_hook_survive(sdk_factory):
    requests, receipts = [], []
    state = {"refresh": True}

    def refresh_hook(request):
        if state["refresh"]:
            client.headers["Authorization"] = "Bearer refreshed-synthetic-token"
            request.headers["Authorization"] = client.headers["Authorization"]
            state["refresh"] = False

    def handler(request):
        requests.append(request)
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 5})
        return httpx.Response(200, json={"id": "same-id", "status": "queued", "steps": []})

    transport, client = sdk_factory(
        handler,
        request_hooks=[refresh_hook],
        response_hooks=[lambda response: receipts.append(response.status_code)],
    )
    transport.count(count_payload())
    client.timeout = httpx.Timeout(connect=30, read=1234, write=120, pool=10)
    transport.create(interaction_request())
    transport.get("same-id")
    assert len(requests) == 3
    assert requests[0].extensions["timeout"] == {"connect": 30, "read": 600, "write": 120, "pool": 10}
    assert all(request.extensions["timeout"] == client.timeout.as_dict() for request in requests[1:])
    assert all(request.headers["authorization"] == "Bearer refreshed-synthetic-token" for request in requests)
    assert receipts == [200, 200, 200]


def test_local_sdk_validation_is_not_an_unknown_sent_request(sdk_factory):
    requests = []

    def handler(request):
        requests.append(request)
        raise AssertionError("Invalid SDK request reached HTTP transport")

    transport, _ = sdk_factory(handler)
    with pytest.raises(DomainError) as caught:
        transport.create({"model": "gemini-3.8-flash", "input": object()})
    assert caught.value.code == "SDK_REQUEST_INVALID"
    assert requests == []


def test_close_releases_shared_client_and_is_idempotent(sdk_factory):
    transport, client = sdk_factory(lambda request: httpx.Response(200, json={}))
    transport.close()
    transport.close()
    client.close()
    assert client.is_closed
