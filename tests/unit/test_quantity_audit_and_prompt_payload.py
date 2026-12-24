"""Unit tests for clip quantity audit and full-video event retrieval prompt."""

from mouse_harness.flash_review_prompts import DETECT, VERSION as FLASH_PROMPT_VERSION
from mouse_harness.output_review import audit_quantity


def test_quantity_audit_under_target_fails_with_clear_status():
    # User requirement: 5 clips (1 per detected class) must fail quantity target >= 50
    audit_res = audit_quantity(selected_count=5, target_clips=50)
    assert not audit_res["passed"]
    assert "数量目标未达标" in audit_res["status"]
    assert "未达到采集目标 50 段" in audit_res["gap_summary"]
    assert audit_res["actual_clips"] == 5
    assert audit_res["target_clips"] == 50


def test_quantity_audit_meeting_or_exceeding_target_passes():
    audit_res_50 = audit_quantity(selected_count=50, target_clips=50)
    assert audit_res_50["passed"]
    assert "数量目标已达标" in audit_res_50["status"]
    assert "达到采集目标 50 段" in audit_res_50["gap_summary"]

    audit_res_65 = audit_quantity(selected_count=65, target_clips=50)
    assert audit_res_65["passed"]
    assert "数量目标已达标" in audit_res_65["status"]


def test_flash_prompt_version_and_universal_blind_guardrails():
    assert FLASH_PROMPT_VERSION == "flash-human-feedback-2026-11-01.2"
    assert "查找全片所有符合条件的独立行为事件为目标" in DETECT
    assert "全片有效片段采集目标至少50个起步" in DETECT
    assert "绝对不能每类只取代表样本/最多1个" in DETECT
    assert "不能达到50个就停止" in DETECT
    assert "数量目标未达标" in DETECT

    # Must NOT leak user claims about specific attack presence
    assert "用户称这个特定视频存在攻击" not in DETECT
    assert "通用视觉盲判与独立证据原则" in DETECT
