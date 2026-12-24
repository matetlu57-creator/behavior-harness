"""Immutable per-plan routing; changing defaults never changes an authorized old job."""

from .domain import DomainError

MODEL = "gemini-3.8-flash"
SUPPORTED_MODELS = (MODEL, "gemini-4-argon")
LEGACY_PROFILE = {
    "api_version": "v1",
    "media_processing": "STATIC",
    "model": MODEL,
    "context_policy": "isolated_evidence_block",
    "preflight_policy": "static_baseline_estimate",
}
CURRENT_PROFILE = {**LEGACY_PROFILE, "api_version": "v1beta1", "media_processing": "AGENTIC"}


def validate_profile(value):
    if (
        not isinstance(value, dict)
        or set(value) != set(CURRENT_PROFILE)
        or value.get("api_version") not in {"v1", "v1beta1"}
        or value.get("media_processing") not in {"STATIC", "AGENTIC"}
        or value.get("model") not in SUPPORTED_MODELS
        or value.get("context_policy") != "isolated_evidence_block"
        or value.get("preflight_policy") != "static_baseline_estimate"
        or value["media_processing"] == "AGENTIC"
        and value["api_version"] != "v1beta1"
    ):
        raise DomainError("视频API版本或处理模式无效；动态浏览必须使用v1beta1。", "PROVIDER_PROFILE_INVALID")
    return dict(value)


def current_profile():
    return dict(CURRENT_PROFILE)


def profile_for_plan(plan):
    return validate_profile(plan["provider_profile"] if "provider_profile" in plan else LEGACY_PROFILE)


def model_base(settings, profile):
    profile = validate_profile(profile)
    return f"https://aiplatform.googleapis.com/{profile['api_version']}/projects/{settings['project_id']}/locations/global/publishers/google/models/{profile['model']}"
