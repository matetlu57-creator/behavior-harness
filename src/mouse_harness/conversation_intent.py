"""Bounded Chinese intent parsing. Ambiguity is a question, never an invented analysis."""

import copy
import math
import re
import hashlib

from .behavior_catalog import behavior_presets
from .domain import DomainError
from .behavior_rules import validate_behavior_definition
from .behavior_prompts import resolved_behavior_prompts
from .store import now, uid
from .provider_profile import current_profile
from .workflow_prompts import workflow_profile, freeze_prompts

ALIASES = {
    "Attack": ("攻击", "打斗", "咬斗", "attack"),
    "Grooming": ("理毛", "梳毛", "自我清理", "grooming"),
    "Rearing": ("站立", "直立", "rearing"),
    "Chasing": ("追逐", "追赶", "谁追谁", "chasing"),
    "Huddling": ("扎堆", "抱团", "huddling"),
    "SocialAggregation": ("社会聚集", "社会聚合", "聚集", "aggregation"),
    "GroupDispersal": ("群体分散", "散开", "dispersal"),
    "GroupSynchronousMovement": ("群体同步运动", "群体运动", "同步运动", "一起移动", "synchronous"),
}
MAX_CHUNKS = 64


def _conversation_definitions(text, previous):
    """Keep explicit user definitions in this conversation's immutable plan only."""
    custom = copy.deepcopy((previous or {}).get("custom_definitions", {}))
    declared = re.search(
        r"(?:自定义行为\s*[：:]?\s*)?[\"“「]?([^\s，,。；;：:\"”「」]{1,24})[\"”」]?\s*(?:定义为|定义是|指的是|是指|[：:])\s*([^\n；;]+)",
        text,
    )
    if not declared:
        return custom, None
    name, description = declared[1], declared[2].strip()
    # Do not turn a general question or a timing field into a new behavior.
    if name in {"分析范围", "裁剪时长", "参与数量", "最短持续", "问题", "注意"} or len(description) < 4:
        return custom, None
    identifier = "Custom_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    custom[identifier] = {
        "version": None,
        "content": {
            "schema_version": "2.0",
            "behavior_id": identifier,
            "display_name": name,
            "definition": description,
            "definition_status": "conversation_user_definition",
            "scope": "all_relevant_participants",
            "participant_count": {"min": None, "max": None},
            "context_before_s": 2,
            "context_after_s": 2,
            "clip_duration_s": None,
            "min_duration_s": None,
            "merge_gap_s": None,
            "uncertain_policy": "request_evidence_or_unresolved",
            "notes": "来自本次对话的用户判据；保存在计划快照中，未修改已发布行为库。",
        },
    }
    return custom, identifier


def definitions(saved):
    result = {item["id"]: {"version": None, "content": item["content"]} for item in behavior_presets()}
    for item in reversed(saved):
        result[item["content"]["behavior_id"]] = copy.deepcopy(item)
    return result


def parse_intent(text, available, previous=None):
    custom, declared = _conversation_definitions(text, previous)
    available = {**available, **custom}
    lower = text.lower()
    selected = []
    negation = r"(?:不要(?:分析|识别|找|看)?|不找|排除|不分析|不看|不识别|不需要(?:分析|识别)?|不是)\s*"
    if re.search(r"(?:所有|全部|各类|八类)行为", lower):
        selected = list(available)
    else:
        for behavior_id, item in available.items():
            names = (
                *ALIASES.get(behavior_id, ()),
                behavior_id.lower(),
                item["content"]["display_name"].lower(),
            )
            if any(name and name in lower for name in names):
                # Explicit negation is not a request to analyze that behavior.
                if not any(re.search(negation + re.escape(name), lower) for name in names):
                    selected.append(behavior_id)
    referenced = any(
        any(
            name and name in lower
            for name in (*ALIASES.get(key, ()), key.lower(), item["content"]["display_name"].lower())
        )
        for key, item in available.items()
    )
    exclusions = [
        re.split(r"(?:改找|改为|而是|只找)", match[1])[0]
        for match in re.finditer(negation + r"([^，,。；;\n]+)", lower)
    ]
    selected = [
        key
        for key in selected
        if not any(
            name in group
            for group in exclusions
            for name in (
                *ALIASES.get(key, ()),
                key.lower(),
                available[key]["content"]["display_name"].lower(),
            )
            if name
        )
    ]
    intent = {"behavior_ids": selected, "range": None, "clip_duration_s": None}
    if custom:
        intent["custom_definitions"] = custom
    if declared and declared not in selected:
        intent["behavior_ids"].append(declared)
    span = re.search(
        r"(?:第|从)?\s*(\d+(?:\.\d+)?)\s*(?:秒)?\s*(?:到|至|[-–~～])\s*(\d+(?:\.\d+)?)\s*秒", text
    )
    first = re.search(r"(?:前|开始的?)\s*(\d+(?:\.\d+)?)\s*(秒|分钟|分)", text)
    if span:
        intent["range"] = [float(span[1]), float(span[2])]
    elif first:
        intent["range"] = [0.0, float(first[1]) * (60 if first[2] in {"分钟", "分"} else 1)]
    elif previous:
        intent["range"] = previous.get("range")
    duration = re.search(
        r"(?:每(?:个|段)?片段|裁剪时长|每段)\s*(?:为|是|保留|取)?\s*(\d+(?:\.\d+)?)\s*秒", text
    )
    count = re.search(r"(?:参与数量|参与个体|参与小鼠)\s*(?:为|是|[：:])?\s*(至少|最多)?\s*(\d+)\s*只?", text)
    minimum = re.search(r"(?:最短持续(?:时间)?|至少持续)\s*(?:为|是|[：:])?\s*(\d+(?:\.\d+)?)\s*秒", text)
    target_count = re.search(
        r"(?:至少|起步|目标|不少于)?\s*(\d+)\s*(?:段|个|条)?(?:有效)?(?:独立)?片段", text
    ) or re.search(r"(?:有效)?(?:独立)?片段(?:至少|起步|目标|不少于)?\s*(\d+)\s*(?:段|个|条|起步)?", text)
    if duration:
        intent["clip_duration_s"] = float(duration[1])
    elif previous:
        intent["clip_duration_s"] = previous.get("clip_duration_s")
    if target_count and int(target_count[1]) >= 1:
        intent["target_event_count"] = int(target_count[1])
    elif previous and previous.get("target_event_count"):
        intent["target_event_count"] = previous.get("target_event_count")
    remaining = text
    for match in (span, first, duration, count, minimum, target_count):
        if match:
            remaining = remaining.replace(match[0], "")
    for word in (
        "其他不变",
        "继续分析",
        "接着分析",
        "继续",
        "请",
        "帮我",
        "只",
        "先",
        "改为",
        "改成",
        "分析",
        "视频",
        "范围",
        "看",
        "的",
        "同上",
    ):
        remaining = remaining.replace(word, "")
    remaining = re.sub(r"[\s,，。;；:：]", "", remaining)
    if (
        not referenced
        and not selected
        and not remaining
        and previous
        and (
            span or first or duration or count or minimum or text.strip() in {"继续", "继续分析", "接着分析"}
        )
    ):
        intent["behavior_ids"] = list(previous.get("behavior_ids", []))
    # An unknown requested label is a clarification, never silently dropped.
    if not declared:
        requested = re.search(r"(?:找出?|分析|识别|筛选|检测|提取|想要)\s*([^，,。；;\n]+)", text)
        if not requested and selected and re.search(r"[和与、]|以及", text):
            requested = re.search(r"()([^，,。；;\n]+)", text)
        if requested:
            remainder = requested[2] if requested.lastindex == 2 else requested[1]
            for match in (span, first, duration):
                if match:
                    remainder = remainder.replace(match[0], "")
            names = sorted(
                {
                    name
                    for key, item in available.items()
                    for name in (*ALIASES.get(key, ()), key.lower(), item["content"]["display_name"].lower())
                    if name
                },
                key=len,
                reverse=True,
            )
            for name in names:
                remainder = remainder.lower().replace(name, "")
            remainder = re.sub(
                r"(?:所有|全部|各类|八类|行为|片段|视频中|视频里|视频|这段|这个|里面|中的|小鼠|出现|一下|分析下|相关|只要|先|不要|排除|不需要|和|以及|还有|或|与|的|、|\s|[0-9.]+秒)",
                "",
                remainder,
            )
            if remainder and re.search(r"[\u4e00-\u9fffA-Za-z]", remainder):
                intent["clarification"] = (
                    f"我还不能确定“{remainder[:40]}”的判据。请直接补充，例如“跳跃定义为四肢同时离地后落地；参与数量 1 只；每段 3 秒”。确认前不会只分析部分目标。"
                )
    overrides = (
        copy.deepcopy((previous or {}).get("overrides", {}))
        if intent["behavior_ids"] == (previous or {}).get("behavior_ids")
        else {}
    )
    if count:
        number = int(count[2])
        overrides["participant_count"] = {
            "min": number if count[1] != "最多" else 1,
            "max": None if count[1] == "至少" else number,
        }
    if minimum:
        overrides["min_duration_s"] = float(minimum[1])
    if overrides:
        intent["overrides"] = overrides
    if (count or minimum) and len(intent["behavior_ids"]) > 1:
        intent["clarification"] = (
            "这条消息包含多个行为，请说明参与数量或最短持续条件适用于哪个行为，或分开发送各行为要求。裁剪展示时长可以统一设置。"
        )
    return intent


def make_plan(intent, report, available, cloud_destination, *, evidence_mode=None):
    if intent.get("clarification"):
        return None, intent["clarification"]
    available = {**available, **intent.get("custom_definitions", {})}
    if not intent["behavior_ids"]:
        return None, "你想找哪些行为？可以直接说“找出理毛和站立片段”，也可以描述已保存的自定义行为。"
    if not report or not report.get("input_complete") or not report.get("valid"):
        return (
            None,
            "请在这里附上同一视频的原始视频、tracks.json 和 metadata.json。收到完整素材后，我会按你说的行为准备分析。",
        )
    clip = report.get("declared_clip", {})
    fps = clip.get("fps")
    total = report.get("frame_count")
    if (
        type(fps) not in (int, float)
        or not math.isfinite(fps)
        or fps <= 0
        or type(total) is not int
        or total <= 0
    ):
        return None, "metadata 缺少可用的帧率或帧数，请先检查对应的视频信息；不会猜测时间映射。"
    if fps > 100:
        return (
            None,
            "当前逐帧视觉 ID 证据支持帧率不超过 100 FPS。这份素材不会上传或调用模型；需要先增加高帧率证据支持。",
        )
    start, end = intent.get("range") or [0.0, total / fps]
    if not 0 <= start < end <= total / fps + 1e-7:
        return None, f"请给出视频内的有效分析范围，当前声明时长为 {total / fps:.3f} 秒。"
    before = min(round(2 * fps), 500)
    core_size = max(1, min(round(20 * fps), 3000 - 2 * before))
    first, last = math.floor(start * fps + 1e-7), math.ceil(end * fps - 1e-7)
    count = math.ceil((last - first) / core_size)
    whole = evidence_mode == "whole_video_v1"
    if whole:
        if first != 0 or last != total:
            return None, "整视频模式需要明确选择全部源视频；局部范围请切换分窗模式。"
        count = 1
    if count > MAX_CHUNKS:
        return (
            None,
            f"这段范围需要 {count} 个分析块，超过本轮 {MAX_CHUNKS} 块限制。请先指定较小范围，例如“先分析前 60 秒”。",
        )
    chosen = [copy.deepcopy(available[key]) for key in intent["behavior_ids"] if key in available]
    if len(chosen) != len(intent["behavior_ids"]):
        return None, "上次选择的行为已不可用，请重新说明目标行为。"
    for item in chosen:
        item["content"].update(copy.deepcopy(intent.get("overrides", {})))
        try:
            validate_behavior_definition(item["content"])
        except DomainError as exc:
            return None, f"目标行为定义需要先补齐：{exc.message}"
        item["content"]["behavior_prompts"] = resolved_behavior_prompts(item["content"])
    if intent.get("clip_duration_s") is not None:
        if not 0 < intent["clip_duration_s"] <= 120:
            return None, "片段展示时长须大于 0 且不超过 120 秒；它不作为行为最短持续条件。"
        for item in chosen:
            item["content"]["clip_duration_s"] = intent["clip_duration_s"]
    chunks = [
        {
            "index": index,
            "core_start": offset,
            "core_end": min(offset + core_size, last),
            "start_frame": max(first, offset - before),
            "end_frame": min(last, offset + core_size + before),
        }
        for index, offset in enumerate(range(first, last, core_size))
    ]
    if whole:
        chunks = [
            {"index": 0, "core_start": first, "core_end": last, "start_frame": first, "end_frame": last}
        ]
    names = [item["content"]["display_name"] for item in chosen]
    plan = {
        "id": uid(),
        "input_id": report["id"],
        "status": "ready",
        "created_at": now(),
        "behavior_names": names,
        "behaviors": chosen,
        "intent": intent,
        **(
            {"target_event_count": intent["target_event_count"]}
            if intent.get("target_event_count") is not None
            else {}
        ),
        "source_start_seconds": first / fps,
        "source_end_seconds": last / fps,
        "start_frame": first,
        "end_frame": last,
        "fps": fps,
        "chunks": chunks,
        "chunk_count": count,
        "sampling_fps": None,
        "preflight_sampling_fps": min(8.0, fps),
        "provider_profile": current_profile(),
        "tracking_max_frames": 64,
        "workflow": workflow_profile(),
        "system_prompts": freeze_prompts(),
        "max_generation_calls": count * workflow_profile()["limits"]["calls_per_chunk"],
        "default_budget_usd": min(5.0, max(0.5, round(count * 0.5, 2))),
        "upload_destination": cloud_destination,
        "input_hashes": [{"name": item["name"], "sha256": item["sha256"]} for item in report["files"]],
        "source_video_sha256": next(
            item["sha256"] for item in report["files"] if not item["name"].lower().endswith(".json")
        ),
        "summary": f"分析 {', '.join(names)}；范围 {first / fps:.3f}–{last / fps:.3f} 秒，分 {count} 个证据块。按动态身份修正→独立AI复核→局部身份提交→行为识别→裁剪精查→四文件导出执行。使用Vertex AI v1beta1原生动态浏览，派生视频与轨迹发送至私有云端；每块通常3–4次生成，含工具续接及补证最多8次，全轮最多{count * 8}次，仍受确认预算限制。局部身份和行为均不等于人审或永久生物学身份。",
    }
    return (
        plan,
        plan["summary"]
        + "\n请核对范围和模型预算后，点击“同意上传并开始分析”。预算为应用侧估算限制，存储 / 网络费用另计；不会自动重试未知请求。",
    )
