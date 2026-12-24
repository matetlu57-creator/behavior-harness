import base64
import hashlib
import json

import httpx
import pytest

from mouse_harness.candidate_provider import (
    VertexCandidateProvider,
    pricing_snapshot,
    reserve_estimate,
    usage_cost,
)
from mouse_harness.gcs_transport import TransportError, bucket_body, prepare_config
from mouse_harness.domain import DomainError
from mouse_harness.provider_profile import current_profile


def test_staged_timeout_is_configurable_without_changing_probe_default(tmp_path):
    settings = prepare_config("project-12345", tmp_path / "config.json")
    with VertexCandidateProvider(
        settings,
        token_getter=lambda _: "fixture-token",
        http_transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    ) as provider:
        assert provider.client.timeout.read == 120
        assert provider.client.timeout.connect == 10
        provider.set_read_timeout(300)
        assert provider.client.timeout.read == 300
        assert provider.client.timeout.connect == 30
        assert provider.client.timeout.write == 120
        assert provider.client.timeout.pool == 10
        with pytest.raises(DomainError, match="等待时间"):
            provider.set_read_timeout(0)


def test_verified_existing_evidence_is_read_without_uploading_again(tmp_path, monkeypatch):
    settings = prepare_config("project-12345", tmp_path / "config.json")
    path = tmp_path / "evidence.mp4"
    path.write_bytes(b"TEST_ONLY immutable video bytes")
    uploaded_size = str(path.stat().st_size)
    uploaded_md5 = base64.b64encode(hashlib.md5(path.read_bytes(), usedforsecurity=False).digest()).decode()
    name = f"conversation-analysis/{'a' * 32}/{'b' * 32}.mp4"
    uri = f"gs://{settings['bucket_name']}/{name}"
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        if request.url.host == "cloudresourcemanager.googleapis.com":
            return httpx.Response(
                200, json={"name": "projects/123", "projectId": settings["project_id"], "state": "ACTIVE"}
            )
        if "/o/" not in request.url.path:
            return httpx.Response(200, json={**bucket_body(settings), "projectNumber": "123"})
        return httpx.Response(
            200,
            json={
                "bucket": settings["bucket_name"],
                "name": name,
                "generation": "1",
                "size": uploaded_size,
                "md5Hash": uploaded_md5,
            },
        )

    with VertexCandidateProvider(
        settings, token_getter=lambda _: "TEST_ONLY", http_transport=httpx.MockTransport(handler)
    ) as provider:
        with monkeypatch.context() as streaming:
            streaming.setattr(type(path), "read_bytes", lambda _: pytest.fail("video MD5 must be streamed"))
            assert provider.verify_existing_upload(path, uri)["generation"] == "1"
        path.write_bytes(b"Changed bytes")
        with pytest.raises(DomainError, match="不一致"):
            provider.verify_existing_upload(path, uri)
        count = len(seen)
        with pytest.raises(DomainError, match="私有桶"):
            provider.verify_existing_upload(path, "gs://other-private-bucket/anything.mp4")
        assert len(seen) == count


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-4-argon"])
def test_production_adapter_private_create_only_media_and_vertex_json(tmp_path, model):
    settings = prepare_config("project-12345", tmp_path / "config.json")
    video = tmp_path / "evidence.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"synthetic-test" * 100)
    requests, callbacks = [], []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.url.host == "cloudresourcemanager.googleapis.com":
            return httpx.Response(
                200, json={"name": "projects/123", "projectId": settings["project_id"], "state": "ACTIVE"}
            )
        if request.method == "GET":
            return httpx.Response(200, json={**bucket_body(settings), "projectNumber": "123"})
        if request.url.host == "storage.googleapis.com":
            data = request.read()
            assert callbacks == [
                f"gs://{settings['bucket_name']}/conversation-analysis/{'a' * 32}/{'b' * 32}.mp4"
            ]
            assert request.url.params["ifGenerationMatch"] == "0"
            return httpx.Response(
                200,
                json={
                    "bucket": settings["bucket_name"],
                    "name": request.url.params["name"],
                    "generation": "1",
                    "size": str(len(data)),
                    "md5Hash": base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
                },
            )
        assert request.url.host == "aiplatform.googleapis.com"
        assert f"/locations/global/publishers/google/models/{model}:" in request.url.path
        if request.url.path.endswith(":countTokens"):
            assert "generationConfig" not in json.loads(request.content)
            return httpx.Response(200, json={"totalTokens": 1000})
        return httpx.Response(
            200,
            json={"candidates": [], "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 20}},
        )

    payload = {
        "contents": [{"role": "user", "parts": []}],
        "systemInstruction": {"parts": [{"text": "test"}]},
        "generationConfig": {"maxOutputTokens": 8192},
    }
    with VertexCandidateProvider(
        settings,
        profile={**current_profile(), "model": model},
        token_getter=lambda _: "fixture-token",
        http_transport=httpx.MockTransport(handler),
    ) as provider:
        uri = provider.upload(video, "a" * 32, "b" * 32, callbacks.append)
        assert uri == callbacks[0]
        assert provider.count(payload) == 1000
        assert provider.generate(payload)["usageMetadata"]["candidatesTokenCount"] == 20
    assert sum(item.url.path.endswith(":generateContent") for item in requests) == 1
    assert provider.client.is_closed


def test_timeout_is_redacted_and_never_retried(tmp_path):
    settings = prepare_config("project-12345", tmp_path / "config.json")
    calls = []

    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("fixture-token must never escape", request=request)

    with VertexCandidateProvider(
        settings, token_getter=lambda _: "fixture-token", http_transport=httpx.MockTransport(timeout)
    ) as provider:
        with pytest.raises(TransportError) as error:
            provider.generate({"contents": []})
    assert error.value.state == "request_outcome_unknown_no_retry"
    assert "fixture-token" not in str(error.value) and len(calls) == 1


def test_budget_does_not_assume_credit_or_double_count_total():
    pricing = pricing_snapshot()
    assert pricing["input_per_million_usd"] == 1.5 and pricing["output_per_million_usd"] == 7.5
    assert pricing["credit_application_verified"] is False
    body = {
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 50,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 999999,
        }
    }
    assert usage_cost(body, pricing) == pytest.approx(0.002025)
    assert usage_cost({}, pricing) is None
    assert reserve_estimate(1000, pricing) > usage_cost(body, pricing)


def test_flash_long_context_reservation_retains_same_rate():
    # The actual ID-test preflight exceeds the old 200K app-only cutoff.
    assert reserve_estimate(297716, pricing_snapshot()) == pytest.approx(0.6096168)
    with pytest.raises(DomainError, match="上限"):
        reserve_estimate(1048576, pricing_snapshot())


def test_argon_price_snapshot_keeps_cached_rate_as_reference_without_guessing_usage_subset():
    pricing = pricing_snapshot("gemini-4-argon")
    assert pricing["input_per_million_usd"] == 4.0 and pricing["output_per_million_usd"] == 20.0
    assert pricing["cached_input_per_million_usd"] == 0.20
    assert pricing["credit_application_verified"] is False
    assert pricing["pricing_basis"] == "undiscounted_list_rate_no_credits_assumed"
    assert pricing["usage_cost_basis"] == "conservative_standard_input_rate_cached_tokens_not_discounted"
    body = {
        "usageMetadata": {
            "promptTokenCount": 1000,
            "toolUsePromptTokenCount": 400,
            "cachedContentTokenCount": 1200,
            "candidatesTokenCount": 50,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 999999,
        }
    }
    assert usage_cost(body, pricing) == pytest.approx(0.007)
    assert reserve_estimate(1000, pricing, output_tokens=65536, input_passes=2) == pytest.approx(3.155328)
    with pytest.raises(DomainError) as error:
        pricing_snapshot("unpriced-model")
    assert error.value.code == "MODEL_PRICING_UNAVAILABLE"


def test_native_video_reservation_covers_observed_v2_replay_and_larger_output():
    actual = {
        "usageMetadata": {
            "promptTokenCount": 285715,
            "candidatesTokenCount": 16370,
            "toolUsePromptTokenCount": 287099,
        }
    }
    reserved = reserve_estimate(297692, pricing_snapshot(), output_tokens=16384, input_passes=2)
    assert reserved == pytest.approx(1.3666032)
    assert reserved > usage_cost(actual, pricing_snapshot())
