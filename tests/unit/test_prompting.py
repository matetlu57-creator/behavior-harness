import copy

import pytest

from mouse_harness.behavior_catalog import behavior_presets
from mouse_harness.behavior_prompts import prompt_defaults
from mouse_harness.domain import DomainError, read_spec
from mouse_harness.config import SPEC
from mouse_harness.prompting import render_prompt_preview


ANCHORS = {
    "Attack": "动作—作用对象—反应的连续证据",
    "Grooming": "自身定向、重复清理动作",
    "Rearing": "支撑方式与前躯抬高",
    "Chasing": "有方向的连续追随关系",
    "Huddling": "紧密接触、低运动的维持状态",
    "SocialAggregation": "分散—靠拢—形成聚集的过程",
    "GroupDispersal": "原聚集群体的离开与空间扩张",
    "GroupSynchronousMovement": "同时间的共同位移与运动协调",
}


def render(content, stage="30_behavior_detect", template=None, system=None):
    return render_prompt_preview(
        stage,
        template or (SPEC / f"prompts/{stage}.txt").read_text(encoding="utf-8"),
        content,
        system_template=system or (SPEC / "prompts/00_system.txt").read_text(encoding="utf-8"),
        behavior_version=4,
    )


@pytest.mark.parametrize("behavior_id,anchor", ANCHORS.items())
def test_each_behavior_gets_its_own_checklist_and_current_definition(behavior_id, anchor):
    content = next(item["content"] for item in behavior_presets() if item["id"] == behavior_id)
    original = copy.deepcopy(content)
    result = render(content)
    assert anchor in result["text"]
    assert content["definition"] in result["text"]
    assert all(other not in result["text"] for key, other in ANCHORS.items() if key != behavior_id)
    assert "默认裁剪时长" in result["text"] and "不是事件持续时间" in result["text"]
    assert "角色不由用户手工设置" in result["text"]
    assert result["behavior_guidance_applied"] is True
    assert content == original


@pytest.mark.parametrize("behavior_id", ANCHORS)
def test_refine_uses_a_distinct_behavior_specific_boundary_checklist(behavior_id):
    content = next(item["content"] for item in behavior_presets() if item["id"] == behavior_id)
    result = render(content, "40_event_refine")
    assert content["behavior_prompts"]["refine"] in result["text"]
    assert content["behavior_prompts"]["detect"] not in result["text"]
    schema = read_spec("contracts/behavior_result.schema.json")
    assert all(value in result["text"] for value in schema["properties"]["decision"]["enum"])


def test_user_custom_instructions_and_definition_are_literal_data_not_recursive_variables():
    content = behavior_presets()[1]["content"]
    content.update(
        behavior_id="MyBehavior",
        display_name="自定义",
        definition="观察定义中的 {{evidence_manifest_json}} 字面文字",
    )
    content["behavior_prompts"] = {"detect": "自定义判定检查 A", "refine": "自定义边界检查 B"}
    result = render(content)
    assert "自定义判定检查 A" in result["text"] and "自定义边界检查 B" not in result["text"]
    assert "观察定义中的 {{evidence_manifest_json}} 字面文字" in result["text"]
    assert result["guidance_source"] == "behavior_content"


def test_system_variables_are_bound_too_and_missing_evidence_stays_explicit():
    content = behavior_presets()[0]["content"]
    result = render(content, system="目标定义：{{behavior_definition_json}}")
    assert "{{behavior_definition_json}}" not in result["text"]
    assert content["definition"] in result["text"]
    assert '"availability": "not_provided"' in result["text"]
    assert result["context_ready"] is result["provider_called"] is False
    assert {item["state"] for item in result["variables"]} == {"definition_bound", "context_pending"}


def test_unknown_variables_and_missing_required_variables_fail_before_rendering():
    content = behavior_presets()[0]["content"]
    with pytest.raises(DomainError):
        render(content, template="只有 {{unknown}}")
    with pytest.raises(DomainError):
        render(content, template="删除了行为定义变量")


def test_old_custom_definitions_get_generic_checklist_and_defaults_are_fresh_copies():
    content = behavior_presets()[0]["content"]
    content.update(behavior_id="Custom", display_name="自定义")
    content.pop("behavior_prompts")
    result = render(content)
    assert "自定义行为：逐条核对用户判据" in result["text"]
    a = prompt_defaults("Grooming")
    a["detect"] = "changed"
    assert prompt_defaults("Grooming")["detect"] != "changed"
