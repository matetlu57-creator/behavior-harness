"""Deterministic local prompt composition with explicit pending evidence; no provider calls."""

import hashlib
import json
import re

from .behavior_prompts import GUIDANCE_VERSION, resolved_behavior_prompts
from .behavior_rules import participant_count_rule, validate_behavior_definition
from .domain import PROMPT_VARIABLES, DomainError, read_spec, validate_prompt

COMPOSITION_VERSION = "2026-10-26.1"
BEHAVIOR_STAGES = {"30_behavior_detect": "detect", "40_event_refine": "refine"}


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise DomainError("提示词配置必须是有限数值组成的有效 JSON。", "PROMPT_COMPOSITION_INVALID") from exc


def _conditions(behavior):
    count = participant_count_rule(behavior)
    if count["min"] is None:
        number = "参与数量未设定；不得自行补人数阈值。若数量条件决定结论，应保留待确认候选或 unresolved。"
    elif count["min"] == count["max"]:
        number = f"每个事件要求 {count['min']} 只参与者。"
    elif count["max"] is None:
        number = f"每个事件至少 {count['min']} 只参与者。"
    else:
        number = f"每个事件要求 {count['min']}–{count['max']} 只参与者。"
    return "\n".join(
        [
            f"【当前目标：{behavior['display_name']} / {behavior['behavior_id']}】",
            "用户发布的定义、必要证据、排除条件与起止规则是本目标的判据；以下检查步骤不能扩大或覆盖它们。",
            number + "模型判断须依据已确认局部身份，不能把视觉 track_id 碎片数当作真实小鼠数。",
            "角色不由用户手工设置。方向明确的互动才依据可见证据推断发起方和受体；不能按 ID 大小或输入顺序分配。",
            f"min_duration_s={_json(behavior.get('min_duration_s'))}；merge_gap_s={_json(behavior.get('merge_gap_s'))}。null 表示未设定，不是零。",
            f"默认裁剪时长 clip_duration_s={_json(behavior.get('clip_duration_s'))}；它只控制初始展示范围，不是事件持续时间或最短行为条件。",
            "如定义与专用检查说明冲突，保留未决并指出冲突，不私自改定义、调阈值或用其他行为的标准替代。",
        ]
    )


def _output_contract():
    schema = read_spec("contracts/behavior_result.schema.json")
    return "\n".join(
        [
            "【结构化结果与证据边界】",
            "结果顶层必需字段：" + "、".join(schema["required"]) + "。",
            "decision 只允许：" + " | ".join(schema["properties"]["decision"]["enum"]) + "。",
            "coverage_status 只允许：" + " | ".join(schema["properties"]["coverage_status"]["enum"]) + "。",
            "事件包含目标 behavior_id、源帧半开区间、起止不确定范围、参与者、真实 evidence_ids、置信标签、可见证据摘要与混淆说明。",
            "参与者使用已确认 local_mouse_id 和定义允许的内部角色字段；这些输出字段不要求用户预先指定事件角色。",
            "身份可疑返回 identity_issue；时空细节不足且有可执行补证时返回 needs_evidence；仍不能判定返回 unresolved。",
            "no_event_observed 只描述有实际证据覆盖的范围。没有媒体、没有身份确认或采样不足时，不得当作无行为。",
            "证据请求只允许 increase_temporal_density、extend_context、increase_spatial_detail、inspect_identity、add_global_view；需要真实源帧范围、原因与预期增益。",
            "不得伪造证据 ID、局部身份、坐标、未观察到的精确边界或 human_confirmed。定义与提示词配置通过不代表科学验证。",
        ]
    )


def render_prompt_preview(stage_id, template, behavior, *, system_template, behavior_version=None):
    """Bind the actual definition, leaving evidence/identity explicitly not supplied."""
    validate_behavior_definition(behavior)
    validate_prompt(stage_id, template)
    validate_prompt("00_system", system_template)
    if len(_json(behavior)) > 100000:
        raise DomainError("行为配置过大，提示词预览最多接受 100,000 字符。")
    definition = {key: value for key, value in behavior.items() if key != "behavior_prompts"}
    values = {
        key: _json({"availability": "not_provided", "preview_only": True, "variable": key})
        for key in PROMPT_VARIABLES
    }
    values["behavior_definition_json"] = _json(definition)
    values["request_context_json"] = _json(
        {
            "preview_only": True,
            "target_behavior_id": behavior["behavior_id"],
            "behavior_definition_version": behavior_version,
            "input_revision": None,
            "identity_revision": None,
            "evidence_revision": None,
            "provider_request_created": False,
        }
    )
    used = list(dict.fromkeys(re.findall(r"\{\{\s*(\w+)\s*\}\}", system_template + template)))
    stage_text = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: values[match[1]], template)
    system_text = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: values[match[1]], system_template)
    guidance = resolved_behavior_prompts(behavior)
    if stage_id in BEHAVIOR_STAGES:
        stage_text += "\n\n" + _conditions(behavior)
        stage_text += "\n\n" + guidance[BEHAVIOR_STAGES[stage_id]]
        stage_text += "\n\n" + _output_contract()
    text = stage_text if stage_id == "00_system" else system_text + "\n\n" + stage_text
    return {
        "stage_id": stage_id,
        "behavior_id": behavior["behavior_id"],
        "behavior_version": behavior_version,
        "composition_version": COMPOSITION_VERSION,
        "guidance_version": GUIDANCE_VERSION,
        "guidance_source": "behavior_content" if behavior.get("behavior_prompts") else "builtin_default",
        "behavior_guidance_applied": stage_id in BEHAVIOR_STAGES,
        "text": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "variables": [
            {
                "key": key,
                "state": "definition_bound" if key == "behavior_definition_json" else "context_pending",
            }
            for key in used
        ],
        "context_ready": False,
        "provider_called": False,
        "render_kind": "local_configuration_preview_not_model_request",
    }


def freeze_prompt_composition(behavior, prompts):
    """Freeze resolved guidance and local preview hashes, preserving old jobs unchanged."""
    by_id = {item["entity_id"]: item for item in prompts}
    stages = []
    for stage_id in BEHAVIOR_STAGES:
        result = render_prompt_preview(
            stage_id,
            by_id[stage_id]["content"],
            behavior["content"],
            system_template=by_id["00_system"]["content"],
            behavior_version=behavior["version"],
        )
        stages.append(
            {"stage_id": stage_id, "template_version": by_id[stage_id]["version"], "sha256": result["sha256"]}
        )
    return {
        "composition_version": COMPOSITION_VERSION,
        "guidance_version": GUIDANCE_VERSION,
        "behavior_id": behavior["content"]["behavior_id"],
        "behavior_version": behavior["version"],
        "behavior_prompts": resolved_behavior_prompts(behavior["content"]),
        "system_template_version": by_id["00_system"]["version"],
        "stages": stages,
        "render_kind": "local_configuration_preview_not_model_request",
        "provider_called": False,
        "context_ready": False,
    }
