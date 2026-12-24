"""Unit tests for publishing revision 30 and preparing Video22 experiment entry point."""

from mouse_harness.graph_definition import validate
from scripts.generate_revision_29_payload import build_revision_29_payload
from scripts.publish_and_prepare_experiment import (
    build_merged_config,
    build_confirm_payload,
)


def test_build_merged_config_preserves_user_settings_and_enforces_contract():
    payload_29 = build_revision_29_payload(write_paths=False)
    content_29 = payload_29["content"]

    merged = build_merged_config(content_29)
    validated = validate(merged)
    assert validated["target_event_count"] == 50
    assert validated["category_count_policy"] == "count_before_list_v1"

    flash_profile = merged["model_prompting"]["profiles"]["gemini-3.8-flash"]
    sys_text = flash_profile["system"]
    detect_text = flash_profile["stages"]["behavior_detect"]

    # Blind evaluation standard
    assert "通用客观盲判规范" in sys_text
    assert "严守纯视觉客观盲判" in sys_text
    assert "用户称这个特定视频存在攻击" not in sys_text
    assert "特定视频存在攻击" not in sys_text

    # Exhaustive collection target >= 50
    assert "全片独立事件穷尽采集目标" in sys_text
    assert "有效独立合格片段至少50起步" in sys_text
    assert "Attack>0.5s" in sys_text
    assert "Rearing/Grooming/Chasing>0.7s" in sys_text
    assert "SocialAggregation/GroupSynchronousMovement>=3s" in sys_text
    assert "Huddling/GroupDispersal>=5s" in sys_text

    # Count-then-list contract in behavior_detect
    assert "两阶段先计数再列表与全片高密度穷尽采集指引" in detect_text
    assert "total_detected_count_per_category" in detect_text
    for b in [
        "Attack",
        "Chasing",
        "Grooming",
        "GroupDispersal",
        "GroupSynchronousMovement",
        "Huddling",
        "Rearing",
        "SocialAggregation",
    ]:
        assert b in detect_text

    # Mechanical verification instruction
    assert "明确完成边界机械核对" in detect_text
    assert "不允许本页count伪装全片total" in detect_text

    # Other model profiles (gemini-4-argon) remain completely unchanged
    argon_profile = merged["model_prompting"]["profiles"]["gemini-4-argon"]
    orig_argon = content_29["model_prompting"]["profiles"]["gemini-4-argon"]
    assert argon_profile == orig_argon


def test_build_confirm_payload_binds_duplicate_charge_risk_and_does_not_call_cloud():
    payload = build_confirm_payload(
        plan_id="a" * 32,
        preview_sha256="b" * 64,
        request_id="req-video22-01",
    )
    assert payload["plan_id"] == "a" * 32
    assert payload["preview_sha256"] == "b" * 64
    assert payload["authorize_cloud"] is True
    assert payload["accept_duplicate_charge_risk"] is True
    assert payload["request_id"] == "req-video22-01"
