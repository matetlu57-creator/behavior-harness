import copy

import httpx
import pytest

from mouse_harness.candidate_contract import build_payload
from mouse_harness.candidate_provider import VertexCandidateProvider, pricing_snapshot, usage_cost
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import prepare_config
from mouse_harness.provider_profile import LEGACY_PROFILE, current_profile, profile_for_plan, validate_profile
from test_candidate_contract import case


@pytest.mark.parametrize(
    "change",
    [
        {"api_version": "v2"},
        {"api_version": "v1"},
        {"model": "unknown-model"},
        {"context_policy": "all_previous_videos"},
        {"credential": "never-log-this-value"},
    ],
)
def test_reject_unsafe_or_incompatible_profile(change):
    with pytest.raises(DomainError) as error:
        validate_profile({**current_profile(), **change})
    assert "never-log" not in str(error.value)


def test_current_beta_and_old_job_defaults_are_separate_copies():
    profile = current_profile()
    assert profile["api_version"] == "v1beta1" and profile["media_processing"] == "AGENTIC"
    assert profile_for_plan({}) == LEGACY_PROFILE
    profile["api_version"] = "bad"
    assert current_profile()["api_version"] == "v1beta1"


def test_beta_wire_request_and_static_preflight_are_distinct_without_mutation(tmp_path):
    plan, chunk, tracks, _ = case()
    plan["provider_profile"] = current_profile()
    payload = build_payload(plan, chunk, "gs://test/video.mp4", "evidence-test", tracks)
    original = copy.deepcopy(payload)
    requests = []

    def handler(request):
        import json

        requests.append(request)
        assert request.url.path.startswith("/v1beta1/")
        body = json.loads(request.content)
        video = body["contents"][0]["parts"][0]
        if request.url.path.endswith(":countTokens"):
            assert video["mediaProcessing"] == "STATIC" and video["videoMetadata"]["fps"] == 6
            assert "generationConfig" not in body
            return httpx.Response(200, json={"totalTokens": 1000})
        assert video["mediaProcessing"] == "AGENTIC" and "videoMetadata" not in video
        return httpx.Response(200, json={"candidates": []})

    settings = prepare_config("project-12345", tmp_path / "config.json")
    with VertexCandidateProvider(
        settings, token_getter=lambda _: "fixture-token", http_transport=httpx.MockTransport(handler)
    ) as provider:
        assert provider.count(payload, baseline_fps=6) == 1000
        assert provider.preflight_receipt["agentic_usage_predicted"] is False
        provider.generate(payload)
    assert payload == original and len(requests) == 2


def test_profile_payload_mismatch_is_blocked_before_network(tmp_path):
    plan, chunk, tracks, _ = case()
    payload = build_payload(plan, chunk, "gs://test/video.mp4", "evidence-test", tracks)
    settings = prepare_config("project-12345", tmp_path / "config.json")
    provider = VertexCandidateProvider(settings)
    with pytest.raises(DomainError, match="模式"):
        provider.generate(payload)


def test_agentic_tool_input_tokens_priced_once_and_unknown_values_not_zero():
    body = {
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 50,
            "thoughtsTokenCount": 20,
            "toolUsePromptTokenCount": 400,
            "totalTokenCount": 999999,
        }
    }
    assert usage_cost(body, pricing_snapshot()) == pytest.approx(0.002625)
    body["usageMetadata"]["toolUsePromptTokenCount"] = True
    assert usage_cost(body, pricing_snapshot()) is None
