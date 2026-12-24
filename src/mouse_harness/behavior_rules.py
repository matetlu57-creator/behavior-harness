"""Validate user-authored definitions and manual selection constraints, not behavior accuracy."""

import math

from .domain import DomainError


def participant_count_rule(content):
    rule = content.get("participant_count")
    if rule is None:
        return {"min": None, "max": None}
    if not isinstance(rule, dict) or set(rule) != {"min", "max"}:
        raise DomainError("参与数量须包含 min 和 max，未设定时用 null。")
    minimum, maximum = rule["min"], rule["max"]
    for value in (minimum, maximum):
        if value is not None and (type(value) is not int or not 1 <= value <= 100):
            raise DomainError("参与数量须为 1–100 的整数，不能使用小数或零。")
    if minimum is None and maximum is not None:
        raise DomainError("请先填写最少参与数量。")
    if maximum is not None and maximum < minimum:
        raise DomainError("最多参与数量不能小于最少参与数量。")
    return dict(rule)


def validate_behavior_definition(content):
    if not isinstance(content, dict):
        raise DomainError("行为定义必须是 JSON 对象。")
    for key, label, limit in (
        ("behavior_id", "行为类别 ID", 80),
        ("display_name", "行为名称", 80),
        ("definition", "行为判定定义", 12000),
    ):
        value = content.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise DomainError(f"{label}不能为空，且最多 {limit} 字符。")
    if content["behavior_id"] != content["behavior_id"].strip() or any(
        ord(char) < 32 for char in content["behavior_id"]
    ):
        raise DomainError("行为类别 ID 不能包含首尾空格或控制字符。")
    if content.get("scope") != "all_relevant_participants":
        raise DomainError("分析范围须包含全部相关参与者。")
    participant_count_rule(content)
    if content.get("min_duration_operator", "gte") not in {"gt", "gte"}:
        raise DomainError("时长比较须为 gt（大于）或 gte（大于等于）。")
    prompts = content.get("behavior_prompts")
    if prompts is not None and (
        not isinstance(prompts, dict)
        or set(prompts) != {"detect", "refine"}
        or any(
            not isinstance(value, str) or not value.strip() or len(value) > 12000
            for value in prompts.values()
        )
    ):
        raise DomainError("行为专用提示词须分别填写 detect 和 refine，每份 1–12,000 字符。")
    for key in ("clip_duration_s", "min_duration_s", "merge_gap_s", "context_before_s", "context_after_s"):
        value = content.get(key)
        if value is None:
            continue
        positive = key in {"clip_duration_s", "min_duration_s"}
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or value < 0
            or (positive and value == 0)
        ):
            raise DomainError(f"{key} 须为{'大于零' if positive else '非负'}的有限秒数；未设定请留空。")
    roles = content.get("roles")
    if roles is not None:
        if not isinstance(roles, list) or not 1 <= len(roles) <= 64:
            raise DomainError("请填写 1–64 个角色。")
        seen = set()
        for role in roles:
            if not isinstance(role, dict) or any(
                not isinstance(role.get(key), str)
                or not role[key].strip()
                or len(role[key]) > 80
                or any(ord(char) < 32 for char in role[key])
                for key in ("role_key", "role_name")
            ):
                raise DomainError("角色编号与名称不能为空，且最多 80 字符。")
            if role["role_key"] != role["role_key"].strip() or role["role_key"] in seen:
                raise DomainError("角色编号不能重复或包含首尾空格。")
            seen.add(role["role_key"])


def duration_satisfies(seconds, definition):
    """Compare declared event/clip time, treating sub-nanosecond float noise as equality."""
    minimum = definition.get("min_duration_s")
    if minimum is None:
        return True
    equal = math.isclose(seconds, minimum, rel_tol=0, abs_tol=1e-9)
    return (
        seconds > minimum and not equal
        if definition.get("min_duration_operator") == "gt"
        else seconds >= minimum or equal
    )


def validate_participant_selection(content, participants, *, roles_assigned=True):
    """Count unique, manually selected visual IDs; this does not establish animal identity."""
    validate_behavior_definition(content)
    rule = participant_count_rule(content)
    count = len({track_id for role in participants for track_id in role["track_ids"]})
    if (rule["min"] is not None and count < rule["min"]) or (rule["max"] is not None and count > rule["max"]):
        maximum = rule["max"] if rule["max"] is not None else "不限"
        raise DomainError(
            f"所选参与者去重后为 {count} 个视觉 ID，定义要求 {rule['min']}–{maximum} 个。请核对角色与编号。",
            "EXPORT_PARTICIPANT_COUNT",
        )
    declared = {
        role["role_key"]: role["role_name"]
        for role in (content.get("roles") or [{"role_key": "participant", "role_name": "Participant"}])
    }
    allowed = declared if roles_assigned else {"participant": "Participant"}
    if any(allowed.get(role["role_key"]) != role["role_name"] for role in participants):
        raise DomainError("所填角色与所选行为版本不一致，请刷新行为定义。", "EXPORT_PARTICIPANT_ROLE")
    return {
        "selected_count": count,
        "rule": rule,
        "rule_checked": rule["min"] is not None,
        "count_basis": "unique_selected_visual_track_ids_unreviewed",
    }
