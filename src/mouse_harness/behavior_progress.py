"""Validated discovery progress and refinement pages; LangGraph owns all routing."""

from .domain import DomainError

PAGE_SIZE = 100


class ProgressConflict(DomainError):
    """Rejected model progress, with the exact facts needed by its continuation."""

    def __init__(self, feedback):
        super().__init__(
            "检索页没有推进连续视频范围，或候选/完成声明与本页边界不一致。", "ANALYSIS_PROGRESS_INVALID"
        )
        self.feedback = feedback


EXPECTED_CATEGORIES = (
    "Attack",
    "Chasing",
    "Grooming",
    "GroupDispersal",
    "GroupSynchronousMovement",
    "Huddling",
    "Rearing",
    "SocialAggregation",
)


def refinement_page(data):
    start = data.get("refine_offset", 0)
    return data.get("local_candidates", [])[start : start + PAGE_SIZE]


def accept_discovery_page(
    data,
    value,
    events,
    coverage,
    source,
    *,
    duration,
    fps,
    category_count_policy=None,
    require_category_counts=False,
):
    progress = value["analysis_progress"]
    start, end = progress["start_seconds"], progress["end_seconds"]
    cursor = data.get("discovery_cursor_seconds", 0.0)
    category_counts = value.get("total_detected_count_per_category")
    accumulated = data.get("events", []) + events
    requires_counts = bool(
        require_category_counts
        or category_count_policy == "count_before_list_v1"
        or data.get("category_count_policy") == "count_before_list_v1"
    )
    counts_valid = True
    counts_mismatches = None
    raw_counts = None
    observed_counts = None
    if requires_counts and category_counts is None:
        counts_valid = False
    elif category_counts is not None:
        if hasattr(category_counts, "model_dump"):
            raw_counts = category_counts.model_dump()
        elif isinstance(category_counts, dict):
            raw_counts = dict(category_counts)
        else:
            raw_counts = None

        if raw_counts is None or not isinstance(raw_counts, dict):
            counts_valid = False
        elif requires_counts and (
            set(raw_counts.keys()) != set(EXPECTED_CATEGORIES)
            or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in raw_counts.values())
        ):
            counts_valid = False
        else:
            observed_counts = {
                cat: sum(1 for e in accumulated if e["behavior_id"] == cat) for cat in raw_counts
            }
            if not progress["has_more"]:
                counts_mismatches = {
                    cat: {"reported": raw_counts[cat], "observed": observed_counts[cat]}
                    for cat in raw_counts
                    if raw_counts[cat] != observed_counts[cat]
                }
                if counts_mismatches:
                    counts_valid = False
            else:
                if any(raw_counts[cat] < observed_counts[cat] for cat in raw_counts):
                    counts_valid = False
                    counts_mismatches = {
                        cat: {"reported": raw_counts[cat], "observed": observed_counts[cat]}
                        for cat in raw_counts
                        if raw_counts[cat] < observed_counts[cat]
                    }
    checks = {
        "start_matches_cursor": abs(start - cursor) <= 1e-6,
        "range_within_scope": start < end <= duration + 1e-6,
        "advances_at_least_one_frame": round(end * fps) > round(start * fps),
        "completion_matches_endpoint": progress["has_more"] == (end < duration - 1e-6),
        "remaining_frames_for_next_page": not progress["has_more"]
        or round(end * fps) < round(duration * fps),
        "candidates_within_page": not any(
            c["start_seconds"] < start - 1e-6 or c["end_seconds"] > end + 1e-6 for c in value["candidates"]
        ),
        "total_detected_counts_match_accumulated_events": counts_valid,
    }
    if not all(checks.values()):
        failed = [key for key, passed in checks.items() if not passed]
        feedback = {
            "expected_start_seconds": cursor,
            "target_end_seconds": duration,
            "source_fps": fps,
            "source_frame_count": round(duration * fps),
            "reported_progress": dict(progress),
            "failed_checks": failed,
            "reported_end_frame": round(end * fps),
            "can_advance_more_frames": round(end * fps) < round(duration * fps),
            "repair_scope": "category_counts_and_events_alignment"
            if "total_detected_counts_match_accumulated_events" in failed
            else "analysis_progress_only_preserve_candidates_and_coverage",
            "instruction": (
                "完成边界处各类别计数total_detected_count_per_category必须提供全部八类的非负整数计数，"
                "并与全片累计独立事件列表中各类的实际事件数量完全一致。"
                "发现输出被截断、计数缺失或不符时，请补齐事件列表（如需更多输出空间则设has_more=true分页输出）或如实核对计数，"
                "保留已知结果，绝不静默丢弃事件。"
                if "total_detected_counts_match_accumulated_events" in failed
                else "start_seconds复制expected_start_seconds，不四舍五入。若确已完成本范围，"
                "end_seconds复制精确target_end_seconds并设has_more=false；若尚有未处理范围，"
                "如实报告已处理终点并设has_more=true。若已到末帧但秒数被舍入，不能只改has_more来创建"
                "无法推进一帧的尾页，须复核末帧后使用精确终点。候选及coverage保持原样，不扩大视频范围或伪称已浏览。"
            ),
        }
        if counts_mismatches:
            feedback["mismatched_categories"] = counts_mismatches
            feedback["total_detected_count_per_category"] = raw_counts
            feedback["observed_accumulated_counts"] = observed_counts
        elif requires_counts and (category_counts is None or not counts_valid):
            feedback["missing_or_invalid_category_counts"] = True
            feedback["expected_categories"] = list(EXPECTED_CATEGORIES)
            if raw_counts is not None and isinstance(raw_counts, dict):
                feedback["reported_categories"] = list(sorted(raw_counts.keys()))
        raise ProgressConflict(feedback)
    if not progress["has_more"] and category_counts is not None:
        data["total_detected_count_per_category"] = raw_counts
    for event in events:
        event["discovery_source"] = source
    data.setdefault("discovery_pages", []).append(
        {
            "progress": progress,
            "coverage": coverage,
            "candidate_ids": [e["candidate_id"] for e in events],
            "source": source,
        }
    )
    data["events"].extend(events)
    data["discovery_cursor_seconds"] = min(end, duration)
    data["discovery_complete"] = not progress["has_more"]
    data["coverage"] = []
    for item in coverage:
        key = item["behavior_id"]
        statuses = [
            c["decision"] for p in data["discovery_pages"] for c in p["coverage"] if c["behavior_id"] == key
        ]
        decision = (
            "candidates"
            if any(e["behavior_id"] == key for e in data["events"])
            else "unresolved"
            if any(s in {"needs_evidence", "unresolved"} for s in statuses)
            else "no_event_observed"
        )
        data["coverage"].append({**item, "decision": decision})
    return progress["has_more"]


def accept_refinement_page(data, value, kept, source, pending=None):
    prior = {e["candidate_id"]: e for e in data["events"]}
    for event in kept:
        event["discovery_source"] = prior[event["candidate_id"]]["discovery_source"]
        event["refine_source"] = source
    data.setdefault("refine_kept", []).extend(kept)
    if pending:
        data.setdefault("pending_candidates", []).extend(pending)
    data.setdefault("refinement_decisions", {}).update(
        {r["candidate_id"]: r["decision"] for r in value["refinements"]}
    )
    data["refine_offset"] = data.get("refine_offset", 0) + len(value["refinements"])
    if data["refine_offset"] < len(data["local_candidates"]):
        return True
    for item in data["coverage"]:
        key = item["behavior_id"]
        related = [e for e in data["events"] if e["behavior_id"] == key]
        item["decision"] = (
            "candidates"
            if any(e["behavior_id"] == key for e in data["refine_kept"])
            else "unresolved"
            if any(data["refinement_decisions"][e["candidate_id"]] == "unresolved" for e in related)
            else "no_event_observed"
            if related
            else item["decision"]
        )
    data["events"] = data["refine_kept"]
    return False
