"""A model's authorized wait must not be shortened by the storage response guard."""

from types import SimpleNamespace
import json

import httpx
import pytest

from mouse_harness import gcs_transport
from mouse_harness.candidate_provider import VertexCandidateProvider
from mouse_harness.graph_definition import defaults, validate


def test_model_response_after_storage_deadline_is_kept_with_its_usage(tmp_path, monkeypatch):
    settings = gcs_transport.prepare_config("project-12345", tmp_path / "config.json")
    body = {
        "candidates": [],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12},
    }
    clock = iter([0.0, 200.0])
    monkeypatch.setattr(gcs_transport, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with VertexCandidateProvider(
        settings,
        token_getter=lambda _: "TEST_ONLY",
        http_transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)),
    ) as provider:
        provider.set_read_timeout(600)
        assert provider.generate({"contents": []}) == body


def test_six_hundred_second_wait_is_editable_but_the_default_is_unchanged():
    content = defaults()
    assert content["limits"]["model_read_timeout_seconds"] == 300
    content["limits"]["model_read_timeout_seconds"] = 600
    assert validate(content)["limits"]["model_read_timeout_seconds"] == 600


def test_storage_keeps_its_existing_short_response_deadline(tmp_path, monkeypatch):
    clock = iter([0.0, 200.0])
    monkeypatch.setattr(gcs_transport, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with gcs_transport.create_client(
        "TEST_ONLY", httpx.MockTransport(lambda _: httpx.Response(200, json={}))
    ) as client:
        with pytest.raises(gcs_transport.TransportError, match="response_limit_no_retry"):
            gcs_transport.request_json(client, "GET", "https://storage.googleapis.com/storage/v1/b/test")


def test_active_model_stream_beyond_ten_minutes_preserves_result_and_usage(tmp_path, monkeypatch):
    settings = gcs_transport.prepare_config("project-12345", tmp_path / "config.json")
    body = [
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP"}
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12},
        }
    ]
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(gcs_transport, "time", SimpleNamespace(monotonic=lambda: clock.value))
    wire = json.dumps(body).encode()
    stride = (len(wire) + 3) // 4

    class ActiveStream(httpx.SyncByteStream):
        def __iter__(self):
            # No gap exceeds the configured 600-second inactivity allowance.
            for index, at in enumerate([0.0, 400.0, 800.0, 901.0]):
                clock.value = at
                yield wire[index * stride : (index + 1) * stride]

    with VertexCandidateProvider(
        settings,
        token_getter=lambda _: "TEST_ONLY",
        http_transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=ActiveStream())),
    ) as provider:
        provider.enable_streaming()
        provider.set_read_timeout(600)
        result = provider.generate({"contents": []})
        assert result["usageMetadata"] == body[0]["usageMetadata"]
        assert result["candidates"][0]["content"] == body[0]["candidates"][0]["content"]
        assert provider.client.timeout.read == 600
        assert clock.value == 901.0


def test_stream_read_inactivity_remains_unknown_without_retry(tmp_path):
    settings = gcs_transport.prepare_config("project-12345", tmp_path / "config.json")
    seen = []

    def fail(request):
        seen.append(request.url.path)
        raise httpx.ReadTimeout("TEST_ONLY_INACTIVE_STREAM", request=request)

    with VertexCandidateProvider(
        settings, token_getter=lambda _: "TEST_ONLY", http_transport=httpx.MockTransport(fail)
    ) as provider:
        provider.enable_streaming()
        provider.set_read_timeout(600)
        with pytest.raises(gcs_transport.TransportError, match="request_outcome_unknown_no_retry"):
            provider.generate({"contents": []})
        assert provider.client.timeout.read == 600
    assert len(seen) == 1


def test_network_error_keeps_only_safe_exception_type_not_secret_message():
    def fail(request):
        raise httpx.ReadTimeout("PRIVATE_TOKEN_MUST_NOT_ESCAPE", request=request)

    with gcs_transport.create_client("TEST_ONLY", httpx.MockTransport(fail)) as client:
        with pytest.raises(gcs_transport.TransportError) as error:
            gcs_transport.request_json(client, "GET", "https://storage.googleapis.com/storage/v1/b/test")
    assert error.value.cause_type == "ReadTimeout"
    assert "PRIVATE_TOKEN" not in str(error.value)
