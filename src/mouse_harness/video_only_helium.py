"""Official Vertex AI (google-genai) pure-video adapter and context compaction controller."""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .video_only_prompts import (
    DEFAULT_MEDIA_PROCESSING,
    PROMPT_VERSION,
    PURE_VIDEO_BEHAVIOR_GUIDE,
    build_pure_video_prompt,
    build_zero_candidate_recheck_prompt,
)
from .video_only_state import (
    RULES,
    VIDEO_MODEL,
    VideoOnlyState,
    canonical_json,
    canonical_sha256,
    compute_range_partition,
)

__all__ = [
    "CompactionVerificationError",
    "ContextBudgetController",
    "ContextBudgetPolicy",
    "DEFAULT_MEDIA_PROCESSING",
    "FORBIDDEN_PAYLOAD_KEYS",
    "HeliumFaultError",
    "PROMPT_VERSION",
    "PURE_VIDEO_BEHAVIOR_GUIDE",
    "assert_pure_video_payload",
    "build_pure_video_prompt",
    "build_pure_video_request",
    "build_zero_candidate_recheck_prompt",
    "classify_helium_fault",
    "estimate_tokens",
    "make_helium_analyzer",
    "parse_analyzer_response",
    "parse_analyzer_response_with_diagnostics",
    "verify_compaction",
]

FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "tracks",
        "tracks_json",
        "metadata",
        "metadata_json",
        "yolo",
        "yolo_results",
        "track_id",
        "track_ids",
        "mouse_id",
        "mouse_ids",
        "identity",
        "identities",
        "id_overlay",
        "bboxes",
        "keypoints",
    }
)


class CompactionVerificationError(ValueError):
    """Raised when compaction drops or mutates required state invariants."""


class HeliumFaultError(RuntimeError):
    """Raised for classified Helium transport/schema faults."""

    def __init__(self, message: str, *, fault: Mapping[str, Any], field_errors: Sequence[str] = ()):
        super().__init__(message)
        self.fault = dict(fault)
        self.field_errors = list(field_errors)


def assert_pure_video_payload(payload: Any, *, path: str = "payload") -> None:
    """Reject any tracking, metadata, YOLO, or mouse-ID overlay fields in video-only requests."""
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            normalized = str(key).strip().lower()
            if normalized in FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(f"纯视频输入禁止包含字段: {path}.{key}")
            assert_pure_video_payload(value, path=f"{path}.{key}")
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            assert_pure_video_payload(item, path=f"{path}[{idx}]")


def _validate_agentic_options(
    media_processing: Any,
    video_metadata: Any,
) -> str:
    if media_processing != DEFAULT_MEDIA_PROCESSING:
        raise ValueError(f"纯视频模式仅支持 AGENTIC 动态视频浏览，拒绝 media_processing={media_processing!r}")
    if video_metadata is not None:
        if not isinstance(video_metadata, Mapping):
            raise ValueError("video_metadata 必须是映射或 None")
        if "fps" in video_metadata or video_metadata:
            raise ValueError("纯视频 AGENTIC 模式禁止设置 video_metadata.fps 静态采样覆盖")
    return DEFAULT_MEDIA_PROCESSING


def build_pure_video_request(
    video_source: str | Path | Mapping[str, Any],
    *,
    model: str = VIDEO_MODEL,
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
    prompt: str | None = None,
    mime_type: str = "video/mp4",
    media_processing: str = DEFAULT_MEDIA_PROCESSING,
    video_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if model != VIDEO_MODEL:
        raise ValueError(f"Unsupported video model: {model}")
    resolved_processing = _validate_agentic_options(media_processing, video_metadata)

    if isinstance(video_source, Mapping):
        assert_pure_video_payload(video_source, path="video_source")
        if "media_processing" in video_source or "video_metadata" in video_source:
            resolved_processing = _validate_agentic_options(
                video_source.get("media_processing", resolved_processing),
                video_source.get("video_metadata"),
            )
        if "uri" in video_source:
            video_part: dict[str, Any] = {
                "uri": str(video_source["uri"]),
                "mime_type": str(video_source.get("mime_type", mime_type)),
            }
        elif "bytes" in video_source:
            raw = video_source["bytes"]
            if not isinstance(raw, (bytes, bytearray)):
                raise ValueError("video_source.bytes 必须是 bytes")
            video_part = {
                "bytes": bytes(raw),
                "mime_type": str(video_source.get("mime_type", mime_type)),
            }
        else:
            raise ValueError("video_source 映射必须包含 uri 或 bytes")
    else:
        source_str = str(video_source)
        if source_str.startswith("gs://"):
            video_part = {"uri": source_str, "mime_type": mime_type}
        else:
            video_part = {"path": source_str, "mime_type": mime_type}

    rules_payload = {
        behavior: {"chinese_name": cn_name, "min_tenths": tenths, "inclusive": inclusive}
        for behavior, (cn_name, tenths, inclusive) in rules.items()
    }
    request = {
        "model": VIDEO_MODEL,
        "video": video_part,
        "media_processing": resolved_processing,
        "prompt": prompt if prompt is not None else build_pure_video_prompt(rules),
        "rules": rules_payload,
        "response_mime_type": "application/json",
    }
    assert_pure_video_payload(request)
    return request


def _request_fingerprint(request: Mapping[str, Any]) -> str:
    video = request["video"]
    if "bytes" in video:
        import hashlib

        video_summary: dict[str, Any] = {
            "bytes_sha256": hashlib.sha256(video["bytes"]).hexdigest(),
            "mime_type": video["mime_type"],
        }
    else:
        video_summary = dict(video)
    return canonical_sha256(
        {
            "model": request["model"],
            "video": video_summary,
            "media_processing": request.get("media_processing", DEFAULT_MEDIA_PROCESSING),
            "prompt": request["prompt"],
            "rules": request["rules"],
            "response_mime_type": request["response_mime_type"],
        }
    )


def _validate_event_fields(
    raw_event: Any,
    index: int,
    media: Mapping[str, Any],
    rules: Mapping[str, tuple[str, int, bool]],
) -> tuple[tuple[str, int, int, int, int] | None, list[str]]:
    errors: list[str] = []
    if isinstance(raw_event, Mapping):
        behavior = raw_event.get("behavior")
        start = raw_event.get("start")
        end = raw_event.get("end")
        left = raw_event.get("left")
        right = raw_event.get("right")
    elif isinstance(raw_event, (list, tuple)) and len(raw_event) == 5:
        behavior, start, end, left, right = raw_event
    else:
        return None, [f"events[{index}]: 必须是包含 behavior/start/end/left/right 的对象或五元组"]

    if behavior not in rules:
        errors.append(f"events[{index}].behavior: 未知行为 {behavior!r}")
    for field_name, val in (("left", left), ("start", start), ("end", end), ("right", right)):
        if type(val) is not int:
            errors.append(f"events[{index}].{field_name}: 必须是整数帧，收到 {val!r}")
    if errors:
        return None, errors

    frame_count = media["frame_count"]
    if not (0 <= left <= start < end <= right <= frame_count):
        return None, [
            f"events[{index}]: 片段边界无效 (left={left}, start={start}, end={end}, "
            f"right={right}, frame_count={frame_count})"
        ]

    _, tenths, inclusive = rules[behavior]
    fps_val = Fraction(str(media["fps_fraction"])) if "fps_fraction" in media else Fraction(str(media["fps"]))
    length = Fraction(end - start) * 10
    limit = fps_val * tenths
    if length < limit or (not inclusive and length == limit):
        return None, [f"events[{index}]: {behavior} 行为核心时长不足"]
    return (behavior, start, end, left, right), []


def _empty_diagnostics() -> dict[str, Any]:
    return {"coverage": [], "excluded_clues": [], "unresolved": [], "warnings": []}


def _parse_diagnostics(
    payload: Mapping[str, Any],
    media: Mapping[str, Any],
    rules: Mapping[str, tuple[str, int, bool]],
) -> dict[str, Any]:
    """Validate optional diagnostic sections cleanly without discarding valid events."""
    diag = _empty_diagnostics()
    frame_count = media.get("frame_count")

    raw_coverage = payload.get("coverage")
    if raw_coverage is not None:
        if not isinstance(raw_coverage, list):
            diag["warnings"].append("coverage: 必须是数组")
        else:
            for idx, item in enumerate(raw_coverage):
                if not isinstance(item, Mapping):
                    diag["warnings"].append(f"coverage[{idx}]: 必须是对象")
                    continue
                behavior = item.get("behavior")
                if behavior not in rules:
                    diag["warnings"].append(f"coverage[{idx}].behavior: 未知行为 {behavior!r}")
                    continue
                raw_count = item.get("candidate_count", 0)
                if type(raw_count) is not int or raw_count < 0:
                    diag["warnings"].append(f"coverage[{idx}].candidate_count: 应为非负整数")
                    raw_count = 0
                diag["coverage"].append(
                    {
                        "behavior": str(behavior),
                        "status": str(item.get("status", "unknown")),
                        "candidate_count": raw_count,
                        "notes": str(item.get("notes", "")),
                    }
                )

    for key in ("excluded_clues", "unresolved"):
        raw_items = payload.get(key)
        if raw_items is None:
            continue
        if not isinstance(raw_items, list):
            diag["warnings"].append(f"{key}: 必须是数组")
            continue
        for idx, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                diag["warnings"].append(f"{key}[{idx}]: 必须是对象")
                continue
            behavior = item.get("behavior")
            start = item.get("start")
            end = item.get("end")
            if behavior is not None and behavior not in rules:
                diag["warnings"].append(f"{key}[{idx}].behavior: 未知行为 {behavior!r}")
            if (
                type(start) is int
                and type(end) is int
                and type(frame_count) is int
                and not (0 <= start <= end <= frame_count)
            ):
                diag["warnings"].append(f"{key}[{idx}]: 时间范围越界 ({start}, {end})")
            diag[key].append(
                {
                    "behavior": str(behavior) if behavior is not None else "",
                    "start": start if type(start) is int else None,
                    "end": end if type(end) is int else None,
                    "reason": str(item.get("reason", "")),
                }
            )
    return diag


def _find_overlap_errors(
    indexed_by_behavior: Mapping[str, list[tuple[int, int, int, int, int]]],
) -> list[str]:
    """Return all overlap conflicts per behavior while keeping the max right endpoint."""
    errors: list[str] = []
    for behavior, raw_spans in indexed_by_behavior.items():
        spans = sorted(raw_spans)
        prev_left, prev_right, _ps, _pe, prev_idx = spans[0]
        for cur_left, cur_right, _cs, _ce, cur_idx in spans[1:]:
            if prev_right > cur_left:
                errors.append(
                    f"events[{prev_idx}],events[{cur_idx}]: 同行为裁剪片段重叠: "
                    f"{behavior} [{prev_left}, {prev_right}) 与 [{cur_left}, {cur_right})"
                )
            if cur_right > prev_right:
                prev_left, prev_right, prev_idx = cur_left, cur_right, cur_idx
    return errors


def _merge_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    return sorted(set(ranges))


def _merge_diagnostics(
    base: Mapping[str, Any],
    recheck: Mapping[str, Any],
    *,
    recheck_meta: Mapping[str, Any],
) -> dict[str, Any]:
    coverage_by_behavior: dict[str, dict[str, Any]] = {}
    for item in base.get("coverage", []):
        coverage_by_behavior[item["behavior"]] = dict(item)
    for item in recheck.get("coverage", []):
        coverage_by_behavior[item["behavior"]] = dict(item)
    return {
        "coverage": list(coverage_by_behavior.values()),
        "excluded_clues": list(base.get("excluded_clues", [])) + list(recheck.get("excluded_clues", [])),
        "unresolved": list(base.get("unresolved", [])) + list(recheck.get("unresolved", [])),
        "warnings": list(base.get("warnings", [])) + list(recheck.get("warnings", [])),
        "zero_candidate_recheck": dict(recheck_meta),
    }


def parse_analyzer_response_with_diagnostics(
    raw_response: Any,
    media: Mapping[str, Any],
    *,
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
    allowed_behaviors: set[str] | frozenset[str] | None = None,
) -> tuple[
    list[tuple[str, int, int, int, int]],
    list[tuple[int, int]],
    list[str],
    dict[str, Any],
]:
    """Parse model JSON/dict output, collect concrete field errors, and extract diagnostics."""
    empty_diag = _empty_diagnostics()
    payload = raw_response
    if isinstance(raw_response, str):
        try:
            payload = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            return [], [], [f"response: 非法 JSON ({exc.msg} at pos {exc.pos})"], empty_diag
    elif hasattr(raw_response, "text") and isinstance(raw_response.text, str):
        try:
            payload = json.loads(raw_response.text)
        except json.JSONDecodeError as exc:
            return [], [], [f"response.text: 非法 JSON ({exc.msg} at pos {exc.pos})"], empty_diag

    if isinstance(payload, Mapping):
        if "events" not in payload or not isinstance(payload["events"], list):
            return [], [], ["events: 缺少事件数组字段"], empty_diag
        raw_events = payload["events"]
        raw_ranges = payload.get("checked_ranges", [])
        diagnostics = _parse_diagnostics(payload, media, rules)
    elif isinstance(payload, list):
        raw_events = payload
        raw_ranges = []
        diagnostics = empty_diag
    else:
        return [], [], ["response: 必须为包含 events 数组的 JSON 对象或事件列表"], empty_diag

    events: list[tuple[str, int, int, int, int]] = []
    indexed_by_behavior: dict[str, list[tuple[int, int, int, int, int]]] = {}
    errors: list[str] = []
    for idx, item in enumerate(raw_events):
        parsed, item_errors = _validate_event_fields(item, idx, media, rules)
        if item_errors:
            errors.extend(item_errors)
        elif parsed is not None:
            behavior, start, end, left, right = parsed
            if allowed_behaviors is not None and behavior not in allowed_behaviors:
                errors.append(
                    f"events[{idx}].behavior: 复查仅允许零候选类别 {sorted(allowed_behaviors)}，收到 {behavior!r}"
                )
                continue
            events.append(parsed)
            indexed_by_behavior.setdefault(behavior, []).append((left, right, start, end, idx))

    errors.extend(_find_overlap_errors(indexed_by_behavior))

    checked_ranges: list[tuple[int, int]] = []
    if not isinstance(raw_ranges, list):
        errors.append("checked_ranges: 必须是区间列表")
    else:
        for idx, rng in enumerate(raw_ranges):
            if (
                isinstance(rng, (list, tuple))
                and len(rng) == 2
                and type(rng[0]) is int
                and type(rng[1]) is int
                and 0 <= rng[0] < rng[1] <= media["frame_count"]
            ):
                checked_ranges.append((rng[0], rng[1]))
            else:
                errors.append(f"checked_ranges[{idx}]: 无效帧区间 {rng!r}")
    return events, checked_ranges, errors, diagnostics


def parse_analyzer_response(
    raw_response: Any,
    media: Mapping[str, Any],
    *,
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
) -> tuple[list[tuple[str, int, int, int, int]], list[tuple[int, int]], list[str]]:
    """Parse model JSON/dict output and collect concrete field errors for bounded self-repair."""
    events, checked_ranges, errors, _diagnostics = parse_analyzer_response_with_diagnostics(
        raw_response, media, rules=rules
    )
    return events, checked_ranges, errors


def classify_helium_fault(
    exc_or_none: BaseException | None,
    *,
    field_errors: Sequence[str] = (),
    request_dispatched: bool = True,
) -> dict[str, Any]:
    """Classify runtime faults without auto-retrying unknown paid outcomes."""
    if field_errors:
        return {
            "fault_class": "schema_invalid",
            "outcome_unknown": False,
            "auto_retry_allowed": False,
            "pause_immediately": False,
            "repair_feedback": "; ".join(field_errors),
        }
    status = getattr(exc_or_none, "status_code", getattr(exc_or_none, "code", None))
    is_rate_or_net = isinstance(exc_or_none, (TimeoutError, ConnectionError, OSError)) or (
        isinstance(status, int) and (status == 429 or 500 <= status <= 599)
    )
    if is_rate_or_net or request_dispatched:
        return {
            "fault_class": "rate_limit_or_network",
            "outcome_unknown": bool(request_dispatched),
            "auto_retry_allowed": False,
            "pause_immediately": True,
            "repair_feedback": None,
        }
    return {
        "fault_class": "rate_limit_or_network",
        "outcome_unknown": False,
        "auto_retry_allowed": False,
        "pause_immediately": True,
        "repair_feedback": None,
    }


def estimate_tokens(value: Any) -> int:
    encoded = canonical_json(value).encode("utf-8")
    return max(1, (len(encoded) + 3) // 4) if encoded else 0


def _canonical_events(
    snapshot: Mapping[str, Any],
) -> tuple[dict[str, tuple[str, int, int, int, int]], set[tuple[str, int, int, int, int]]]:
    id_events: dict[str, tuple[str, int, int, int, int]] = {}
    anonymous_events: set[tuple[str, int, int, int, int]] = set()
    for item in snapshot.get("events", []):
        if isinstance(item, Mapping):
            key = (
                str(item["behavior"]),
                int(item["start"]),
                int(item["end"]),
                int(item["left"]),
                int(item["right"]),
            )
            raw_id = item.get("event_id")
            if raw_id is not None and str(raw_id) != "":
                id_events[str(raw_id)] = key
            else:
                anonymous_events.add(key)
        elif isinstance(item, (list, tuple)) and len(item) == 5:
            anonymous_events.add((str(item[0]), int(item[1]), int(item[2]), int(item[3]), int(item[4])))
    return id_events, anonymous_events


def _canonical_ranges(snapshot: Mapping[str, Any]) -> set[tuple[int, int]]:
    return {(int(r[0]), int(r[1])) for r in snapshot.get("covered_ranges", [])}


def _canonical_pending(snapshot: Mapping[str, Any]) -> set[str]:
    return {canonical_json(item) for item in snapshot.get("pending_work", [])}


def _canonical_receipts(snapshot: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    for item in snapshot.get("call_receipts", []):
        call_id = str(item["call_id"])
        result[call_id] = (str(item.get("request_sha256", "")), str(item.get("status", "")))
    return result


def verify_compaction(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    """Ensure compaction lost zero event IDs, frame ranges, pending work, covered ranges, or receipts."""
    issues: list[str] = []

    before_events, before_anon = _canonical_events(before)
    after_events, after_anon = _canonical_events(after)
    for event_id, before_tuple in before_events.items():
        if event_id not in after_events:
            issues.append(f"丢失事件 ID: {event_id}")
        elif after_events[event_id] != before_tuple:
            issues.append(f"事件帧范围变化 ({event_id}): {before_tuple} -> {after_events[event_id]}")

    missing_anon = sorted(before_anon - after_anon)
    if missing_anon:
        issues.append(f"丢失匿名事件: {missing_anon}")

    missing_ranges = sorted(_canonical_ranges(before) - _canonical_ranges(after))
    if missing_ranges:
        issues.append(f"丢失已覆盖帧区间: {missing_ranges}")

    missing_pending = sorted(_canonical_pending(before) - _canonical_pending(after))
    if missing_pending:
        issues.append(f"丢失待处理任务: {missing_pending}")

    before_receipts = _canonical_receipts(before)
    after_receipts = _canonical_receipts(after)
    for call_id, before_rec in before_receipts.items():
        if call_id not in after_receipts:
            issues.append(f"丢失调用回执: {call_id}")
        elif after_receipts[call_id] != before_rec:
            issues.append(f"调用回执被篡改 ({call_id}): {before_rec} -> {after_receipts[call_id]}")

    if issues:
        raise CompactionVerificationError("上下文压缩校验失败，已回滚: " + "; ".join(issues))


@dataclass(frozen=True)
class ContextBudgetPolicy:
    max_tokens: int = 100_000
    fixed_input_tokens: int = 0
    dedup_threshold: float = 0.50
    offload_threshold: float = 0.65
    summarize_threshold: float = 0.80
    rebuild_threshold: float = 0.90

    def __post_init__(self) -> None:
        if self.max_tokens <= 0:
            raise ValueError("max_tokens 必须为正整数")
        if self.fixed_input_tokens < 0:
            raise ValueError("fixed_input_tokens 不能为负数")
        thresholds = (
            self.dedup_threshold,
            self.offload_threshold,
            self.summarize_threshold,
            self.rebuild_threshold,
        )
        if not (0.0 < thresholds[0] < thresholds[1] < thresholds[2] < thresholds[3] <= 1.0):
            raise ValueError("压缩阈值必须严格递增且位于 (0, 1]")


class ContextBudgetController:
    """Budget tracker and verified 50/65/80/90% compaction pipeline."""

    def __init__(self, policy: ContextBudgetPolicy):
        self.policy = policy
        self.compaction_count = 0
        self.rollback_count = 0
        self.rebuilt_session_count = 0

    def utilization(self, working_tokens: int) -> float:
        total = self.policy.fixed_input_tokens + max(0, working_tokens)
        return total / self.policy.max_tokens

    def recommended_actions(self, working_tokens: int) -> list[str]:
        ratio = self.utilization(working_tokens)
        actions: list[str] = []
        if ratio >= self.policy.dedup_threshold:
            actions.append("dedup")
        if ratio >= self.policy.offload_threshold:
            actions.append("offload")
        if ratio >= self.policy.summarize_threshold:
            actions.append("summarize")
        if ratio >= self.policy.rebuild_threshold:
            actions.append("checkpoint_and_rebuild")
        return actions

    def compact(
        self,
        snapshot: Mapping[str, Any],
        *,
        state_store: VideoOnlyState | None = None,
        working_tokens: int | None = None,
        summarize_fn: Callable[[Mapping[str, Any]], str] | None = None,
        transform_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        before = copy.deepcopy(dict(snapshot))
        previous_checkpoint = state_store.latest_checkpoint() if state_store is not None else None
        tokens_before = estimate_tokens(before) if working_tokens is None else int(working_tokens)
        util_before = self.utilization(tokens_before)
        actions = self.recommended_actions(tokens_before)
        after = copy.deepcopy(before)
        offloaded = False
        rebuilt_session = False

        if "dedup" in actions:
            seen_events: set[tuple[str, str, int, int, int, int]] = set()
            deduped_events: list[Any] = []
            for item in after.get("events", []):
                if isinstance(item, Mapping):
                    key = (
                        str(item.get("event_id", "")),
                        str(item["behavior"]),
                        int(item["start"]),
                        int(item["end"]),
                        int(item["left"]),
                        int(item["right"]),
                    )
                else:
                    key = ("", str(item[0]), int(item[1]), int(item[2]), int(item[3]), int(item[4]))
                if key not in seen_events:
                    seen_events.add(key)
                    deduped_events.append(item)
            after["events"] = deduped_events
            after["covered_ranges"] = sorted(
                {tuple(int(v) for v in r) for r in after.get("covered_ranges", [])}
            )
            after["covered_ranges"] = [list(r) for r in after["covered_ranges"]]

        if "offload" in actions:
            detail_records = after.pop("detailed_records", None)
            if detail_records is not None and state_store is not None:
                key = f"offload_{self.compaction_count + 1}_{canonical_sha256(detail_records)[:12]}"
                ref = state_store.offload_record(key, detail_records)
                refs = list(after.get("offload_refs", []))
                refs.append(ref)
                after["offload_refs"] = refs
                offloaded = True
            for item in after.get("events", []):
                if isinstance(item, dict) and "detail" in item:
                    detail = item.pop("detail")
                    if state_store is not None:
                        ev_key = f"event_detail_{item.get('event_id', 'unknown')}"
                        item["detail_ref"] = state_store.offload_record(ev_key, detail)
                        offloaded = True

        if "summarize" in actions:
            summary_text = (
                summarize_fn(after)
                if summarize_fn is not None
                else (
                    f"events={len(after.get('events', []))}, "
                    f"covered={len(after.get('covered_ranges', []))}, "
                    f"pending={len(after.get('pending_work', []))}, "
                    f"receipts={len(after.get('call_receipts', []))}"
                )
            )
            after["working_memory_summary"] = summary_text
            after.pop("scratch_notes", None)

        if transform_fn is not None:
            after = transform_fn(after)

        try:
            verify_compaction(before, after)
        except CompactionVerificationError:
            self.rollback_count += 1
            if previous_checkpoint is not None:
                self.last_rollback_snapshot = copy.deepcopy(previous_checkpoint["snapshot"])
            else:
                self.last_rollback_snapshot = before
            raise

        if "checkpoint_and_rebuild" in actions:
            rebuilt_session = True
            self.rebuilt_session_count += 1
            after["session_rebuilt"] = True
            if state_store is not None:
                state_store.save_checkpoint(
                    after,
                    checkpoint_key=f"rebuild_{self.rebuilt_session_count}",
                    compaction_stage="checkpoint_and_rebuild",
                    compaction_meta={
                        "actions": actions,
                        "utilization_before": util_before,
                        "fixed_input_tokens": self.policy.fixed_input_tokens,
                    },
                )
        elif actions and state_store is not None:
            state_store.save_checkpoint(
                after,
                checkpoint_key=f"compact_{self.compaction_count + 1}",
                compaction_stage=actions[-1],
                compaction_meta={
                    "actions": actions,
                    "utilization_before": util_before,
                    "fixed_input_tokens": self.policy.fixed_input_tokens,
                },
            )

        if actions:
            self.compaction_count += 1
        tokens_after = estimate_tokens(after)
        return {
            "snapshot": after,
            "actions": actions,
            "utilization_before": util_before,
            "utilization_after": self.utilization(tokens_after),
            "offloaded": offloaded,
            "rebuilt_session": rebuilt_session,
            "compaction_count": self.compaction_count,
            "rollback_count": self.rollback_count,
            "rebuilt_session_count": self.rebuilt_session_count,
        }


def _build_default_vertex_client(*, project: str | None, location: str, api_version: str) -> Any:
    """Lazily construct the official Google GenAI SDK Vertex AI v1beta1 client."""
    from google import genai
    from google.genai import types

    return genai.Client(
        enterprise=True,
        project=project,
        location=location,
        http_options=types.HttpOptions(
            api_version=api_version,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _invoke_sdk_client(
    client: Any,
    request: Mapping[str, Any],
    *,
    max_output_tokens: int = 65536,
) -> Any:
    from google.genai import types

    _validate_agentic_options(
        request.get("media_processing", DEFAULT_MEDIA_PROCESSING),
        request.get("video_metadata"),
    )
    video = request["video"]
    if "uri" in video:
        video_part = types.Part(
            file_data=types.FileData(file_uri=video["uri"], mime_type=video["mime_type"]),
            media_processing=types.MediaProcessing.AGENTIC,
        )
    elif "bytes" in video:
        video_part = types.Part(
            inline_data=types.Blob(data=video["bytes"], mime_type=video["mime_type"]),
            media_processing=types.MediaProcessing.AGENTIC,
        )
    else:
        data = Path(video["path"]).read_bytes()
        video_part = types.Part(
            inline_data=types.Blob(data=data, mime_type=video["mime_type"]),
            media_processing=types.MediaProcessing.AGENTIC,
        )
    return client.models.generate_content(
        model=VIDEO_MODEL,
        contents=[video_part, request["prompt"]],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            max_output_tokens=max_output_tokens,
        ),
    )


def _extract_usage(response: Any) -> dict[str, Any] | None:
    if isinstance(response, Mapping):
        usage = response.get("usage")
        return dict(usage) if isinstance(usage, Mapping) else None
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return None
    if isinstance(meta, Mapping):
        return dict(meta)
    return {
        k: getattr(meta, k)
        for k in ("prompt_token_count", "candidates_token_count", "total_token_count")
        if getattr(meta, k, None) is not None
    }


def make_helium_analyzer(
    *,
    model: str = VIDEO_MODEL,
    client: Any = None,
    transport: Callable[[dict[str, Any]], Any] | None = None,
    project: str | None = None,
    location: str = "global",
    api_version: str = "v1beta1",
    state_store: VideoOnlyState | None = None,
    budget_controller: ContextBudgetController | None = None,
    max_repair_attempts: int = 2,
    video_uri: str | None = None,
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
    prompt: str | None = None,
    enable_zero_candidate_recheck: bool = False,
    max_output_tokens: int = 65536,
    on_raw_response: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[..., list[tuple[str, int, int, int, int]]]:
    """Create a pure-video analyzer callable locked strictly to gemini-helium."""
    if model != VIDEO_MODEL:
        raise ValueError(f"Unsupported video model: {model}")
    if max_repair_attempts < 0:
        raise ValueError("max_repair_attempts 不能为负数")
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        raise ValueError("max_output_tokens 必须为正整数")

    stats: dict[str, Any] = {
        "compaction_count": 0,
        "rollback_count": 0,
        "rebuilt_session_count": 0,
        "repair_attempts": 0,
        "zero_candidate_recheck_triggered": False,
        "zero_candidate_recheck_events": 0,
    }

    def _run_phase(
        *,
        phase: str,
        call_prefix: str,
        source: str | Path | Mapping[str, Any],
        media: Mapping[str, Any],
        base_prompt: str,
        active_client: Any,
        allowed_behaviors: set[str] | frozenset[str] | None = None,
    ) -> tuple[
        Any,
        str,
        str,
        list[tuple[str, int, int, int, int]],
        list[tuple[int, int]],
        dict[str, Any],
    ]:
        current_prompt = base_prompt
        for attempt in range(max_repair_attempts + 1):
            request = build_pure_video_request(
                source,
                model=model,
                rules=rules,
                prompt=current_prompt,
            )
            analyze.last_request = copy.deepcopy(request)
            request_sha = _request_fingerprint(request)
            call_id = f"{call_prefix}_{attempt}_{uuid.uuid4().hex[:12]}"

            if state_store is not None:
                state_store.reserve_call(call_id, request_sha, model_version=VIDEO_MODEL)

            try:
                if transport is not None:
                    response = transport(request)
                else:
                    if active_client is None:
                        active_client = _build_default_vertex_client(
                            project=project, location=location, api_version=api_version
                        )
                    response = _invoke_sdk_client(
                        active_client,
                        request,
                        max_output_tokens=max_output_tokens,
                    )
            except Exception as exc:
                fault = classify_helium_fault(exc, request_dispatched=True)
                if state_store is not None:
                    state_store.settle_call(
                        call_id,
                        status="outcome_unknown" if fault["outcome_unknown"] else "failed",
                        error_summary=f"{type(exc).__name__}: {exc}",
                    )
                raise HeliumFaultError(
                    f"Helium 调用中断 ({fault['fault_class']}): {exc}",
                    fault=fault,
                ) from exc

            usage = _extract_usage(response)
            if on_raw_response is not None:
                on_raw_response(
                    {
                        "phase": phase,
                        "attempt": attempt,
                        "call_id": call_id,
                        "request_sha256": request_sha,
                        "usage": usage,
                        "response": response,
                    }
                )

            events, checked_ranges, field_errors, diagnostics = parse_analyzer_response_with_diagnostics(
                response,
                media,
                rules=rules,
                allowed_behaviors=allowed_behaviors,
            )
            if field_errors:
                fault = classify_helium_fault(None, field_errors=field_errors, request_dispatched=False)
                if state_store is not None:
                    state_store.settle_call(
                        call_id,
                        status="failed",
                        usage=usage,
                        error_summary=fault["repair_feedback"],
                    )
                if attempt < max_repair_attempts:
                    stats["repair_attempts"] += 1
                    current_prompt = (
                        f"{base_prompt}\n上一次输出存在字段校验错误，请修复后重新输出合法 JSON：\n"
                        + "\n".join(f"- {err}" for err in field_errors)
                    )
                    continue
                raise HeliumFaultError(
                    f"Helium 输出持续不符合契约: {fault['repair_feedback']}",
                    fault=fault,
                    field_errors=field_errors,
                )

            if state_store is not None:
                state_store.settle_call(
                    call_id,
                    status="completed",
                    usage=usage,
                    response={
                        "phase": phase,
                        "event_count": len(events),
                        "checked_ranges": checked_ranges,
                    },
                )
            return active_client, call_id, request_sha, events, checked_ranges, diagnostics

        raise RuntimeError("unreachable")

    def analyze(video: str | Path, media: Mapping[str, Any], *, model: str = VIDEO_MODEL):
        if model != VIDEO_MODEL:
            raise ValueError(f"Unsupported video model: {model}")
        if state_store is not None:
            state_store.assert_no_outcome_unknown()
        analyze.last_checked_ranges = None
        analyze.last_diagnostics = None

        base_prompt = prompt if prompt is not None else build_pure_video_prompt(rules, media=media)
        source: str | Path | Mapping[str, Any] = (
            {"uri": video_uri, "mime_type": "video/mp4"} if video_uri else video
        )

        (
            active_client,
            call_id,
            request_sha,
            events,
            checked_ranges,
            diagnostics,
        ) = _run_phase(
            phase="pass1",
            call_prefix="helium",
            source=source,
            media=media,
            base_prompt=base_prompt,
            active_client=client,
        )

        present = {ev[0] for ev in events}
        missing = [b for b in rules if b not in present]
        recheck_meta: dict[str, Any] = {
            "enabled": bool(enable_zero_candidate_recheck),
            "triggered": False,
            "missing_before": missing,
            "found_by_recheck": [],
            "still_zero": list(missing),
            "recheck_checked_ranges": [],
            "recheck_call_id": None,
        }
        all_receipts = [{"call_id": call_id, "request_sha256": request_sha, "status": "completed"}]

        merged_events = list(events)
        merged_ranges = list(checked_ranges)
        merged_diagnostics = {
            **diagnostics,
            "zero_candidate_recheck": dict(recheck_meta),
        }

        if enable_zero_candidate_recheck and missing:
            recheck_prompt = build_zero_candidate_recheck_prompt(
                missing,
                rules=rules,
                media=media,
                pass1_summary={
                    "checked_ranges": [list(r) for r in checked_ranges],
                    "unresolved": diagnostics.get("unresolved", []),
                },
            )
            (
                _active_client,
                recheck_call_id,
                recheck_sha,
                recheck_events,
                recheck_ranges,
                recheck_diagnostics,
            ) = _run_phase(
                phase="zero_candidate_recheck",
                call_prefix="helium_recheck",
                source=source,
                media=media,
                base_prompt=recheck_prompt,
                active_client=active_client,
                allowed_behaviors=set(missing),
            )
            merged_events = list(events) + list(recheck_events)
            merged_indexed: dict[str, list[tuple[int, int, int, int, int]]] = {}
            for idx, (beh, start, end, left, right) in enumerate(merged_events):
                merged_indexed.setdefault(beh, []).append((left, right, start, end, idx))
            merge_overlaps = _find_overlap_errors(merged_indexed)
            if merge_overlaps:
                raise ValueError("; ".join(merge_overlaps))
            merged_ranges = _merge_ranges(list(checked_ranges) + list(recheck_ranges))
            found_by_recheck = sorted({ev[0] for ev in recheck_events})
            still_zero = [b for b in missing if b not in set(found_by_recheck)]
            recheck_meta = {
                "enabled": True,
                "triggered": True,
                "missing_before": missing,
                "found_by_recheck": found_by_recheck,
                "still_zero": still_zero,
                "recheck_checked_ranges": [list(r) for r in recheck_ranges],
                "recheck_call_id": recheck_call_id,
            }
            stats["zero_candidate_recheck_triggered"] = True
            stats["zero_candidate_recheck_events"] = len(recheck_events)
            all_receipts.append(
                {
                    "call_id": recheck_call_id,
                    "request_sha256": recheck_sha,
                    "status": "completed",
                }
            )
            merged_diagnostics = _merge_diagnostics(
                diagnostics, recheck_diagnostics, recheck_meta=recheck_meta
            )

        analyze.last_checked_ranges = list(merged_ranges)
        analyze.last_diagnostics = copy.deepcopy(merged_diagnostics)
        if state_store is not None:
            if type(media.get("frame_count")) is int and media["frame_count"] >= 0:
                merged_checked, remaining_unchecked = compute_range_partition(
                    media["frame_count"], merged_ranges
                )
                state_store.set_ranges(
                    checked=merged_checked,
                    unchecked=remaining_unchecked,
                    source="analyzer_reported",
                )
            state_store.save_diagnostics(merged_diagnostics)
        if budget_controller is not None:
            snapshot = {
                "events": [
                    {
                        "event_id": f"ev_{idx:04d}",
                        "behavior": ev[0],
                        "start": ev[1],
                        "end": ev[2],
                        "left": ev[3],
                        "right": ev[4],
                    }
                    for idx, ev in enumerate(merged_events, 1)
                ],
                "covered_ranges": [list(r) for r in merged_ranges],
                "pending_work": [],
                "call_receipts": all_receipts,
            }
            compacted = budget_controller.compact(snapshot, state_store=state_store)
            stats["compaction_count"] = compacted["compaction_count"]
            stats["rollback_count"] = compacted["rollback_count"]
            stats["rebuilt_session_count"] = compacted["rebuilt_session_count"]
        return merged_events

    analyze.last_request = None
    analyze.last_checked_ranges = None
    analyze.last_diagnostics = None
    analyze.last_prompt_version = PROMPT_VERSION
    analyze.stats = stats
    return analyze
