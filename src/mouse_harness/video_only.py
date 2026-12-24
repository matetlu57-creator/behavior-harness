"""Local video-only host. The analysis callback owns all event decisions."""

from __future__ import annotations

import math
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from .media_tools import (
    SOURCE_VALIDATION_TIMEOUT_SECONDS,
    encode_clip,
    inspect_video,
    resolve_media_tools,
)
from .video_only_state import (
    RULES,
    TARGET_CLIP_COUNT,
    VIDEO_MODEL,
    DuplicateCallError,
    VideoOnlyState,
    compute_range_partition,
    sha256_file,
)

PREFLIGHT_ENV = "VIDEO_ONLY_IN_PREFLIGHT"

__all__ = [
    "PREFLIGHT_ENV",
    "RULES",
    "TARGET_CLIP_COUNT",
    "VIDEO_MODEL",
    "preflight",
    "run_video",
    "run_video_with_report",
    "validate",
    "validate_no_same_behavior_overlap",
]


def preflight():
    """Run versioned offline regressions before invoking any analyzer."""
    if os.environ.get(PREFLIGHT_ENV) == "1":
        return
    env = {**os.environ, PREFLIGHT_ENV: "1"}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/video_only_regressions"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        timeout=120,
        check=True,
    )


def validate(event, media):
    if not isinstance(event, (list, tuple)) or len(event) != 5:
        raise ValueError("事件必须包含五个字段")
    behavior, start, end, left, right = event
    if behavior not in RULES:
        raise ValueError(f"未知行为类别: {behavior}")
    name, tenths, inclusive = RULES[behavior]
    if not all(type(i) is int for i in (left, start, end, right)):
        raise ValueError("必须使用整数帧")
    if not 0 <= left <= start < end <= right <= media["frame_count"]:
        raise ValueError("片段边界无效")
    fps = Fraction(str(media["fps_fraction"])) if "fps_fraction" in media else Fraction(str(media["fps"]))
    if fps <= 0:
        raise ValueError("视频帧率无效")
    length = Fraction(end - start) * 10
    limit = fps * tenths
    if length < limit or (not inclusive and length == limit):
        raise ValueError("行为核心时长不足")
    return name


def validate_no_same_behavior_overlap(events):
    """Reject overlapping half-open [left, right) export crops within the same behavior."""
    by_behavior: dict[str, list[tuple[int, int, int, int]]] = {}
    for event in events:
        behavior, start, end, left, right = event
        by_behavior.setdefault(behavior, []).append((left, right, start, end))
    for behavior, spans in by_behavior.items():
        spans.sort()
        prev_left, prev_right = spans[0][0], spans[0][1]
        for cur_left, cur_right, _cur_start, _cur_end in spans[1:]:
            if prev_right > cur_left:
                raise ValueError(
                    f"同行为裁剪片段重叠: {behavior} [{prev_left}, {prev_right}) 与 [{cur_left}, {cur_right})"
                )
            if cur_right > prev_right:
                prev_left, prev_right = cur_left, cur_right


def _verify_exported_clip(path, left, right, media, ffprobe):
    actual = inspect_video(path, ffprobe)
    if (
        actual["frame_count"] != right - left
        or not math.isclose(actual["fps"], media["fps"], rel_tol=1e-6)
        or any(actual[k] != media[k] for k in ("width", "height"))
    ):
        raise ValueError("导出视频校验失败")
    return actual


def _load_events_from_store(store):
    rows = store.list_events()
    events = [
        (r["behavior"], r["start_frame"], r["end_frame"], r["left_frame"], r["right_frame"]) for r in rows
    ]
    event_ids = [r["event_id"] for r in rows]
    names = [r["chinese_name"] for r in rows]
    return event_ids, names, events


def run_video_with_report(
    video,
    destination,
    analyze,
    *,
    model=VIDEO_MODEL,
    state_db=None,
    resume=False,
    require_no_duplicate_calls=True,
    target_clips=TARGET_CLIP_COUNT,
):
    if model != VIDEO_MODEL:
        raise ValueError("Unsupported video model")
    if resume and state_db is None:
        raise ValueError("resume=True 需要提供 state_db")

    video, destination = Path(video), Path(destination)
    if destination.exists() and not resume:
        raise FileExistsError(destination)

    preflight()
    tools = resolve_media_tools(None, None)
    media = inspect_video(video, tools["ffprobe"], timeout_seconds=SOURCE_VALIDATION_TIMEOUT_SECONDS)

    owns_store = False
    store = None
    video_sha256 = None
    resumed = False
    exported_count = 0
    skipped_export_count = 0

    try:
        if state_db is not None:
            if isinstance(state_db, VideoOnlyState):
                store = state_db
            else:
                store = VideoOnlyState(state_db)
                owns_store = True
            video_sha256 = sha256_file(video)
            store.initialize_or_verify(
                video_sha256=video_sha256,
                video_name=video.name,
                media=media,
                model_version=model,
                rules=RULES,
                target_clip_count=target_clips,
                resume=resume,
            )
            store.assert_no_outcome_unknown()
            resumed = bool(resume and store.has_analysis_completed())
        elif video.is_file():
            video_sha256 = sha256_file(video)

        checked_ranges: list[tuple[int, int]] = []
        unchecked_ranges: list[tuple[int, int]] = []
        coverage_source = "legacy_callback_assumed_full"
        diagnostics: dict[str, object] = {}
        if store is not None and resumed:
            event_ids, names, events = _load_events_from_store(store)
            checked_ranges = store.get_checked_ranges()
            unchecked_ranges = store.get_unchecked_ranges()
            sources = store.get_range_sources()
            coverage_source = sources[0] if len(sources) == 1 else (",".join(sources) or "persisted")
            diagnostics = store.get_diagnostics() or {}
        else:
            if store is not None and require_no_duplicate_calls and store.has_analysis_completed():
                raise DuplicateCallError("当前运行已完成分析，禁止重复调用 analyze")
            events = list(analyze(video, dict(media), model=model))
            names = [validate(event, media) for event in events]
            validate_no_same_behavior_overlap(events)
            event_ids = [f"ev_{i:04d}" for i in range(1, len(events) + 1)]
            diagnostics = dict(getattr(analyze, "last_diagnostics", None) or {})
            frame_count = media.get("frame_count")
            reported_ranges = getattr(analyze, "last_checked_ranges", None)
            if type(frame_count) is int and frame_count >= 0:
                if reported_ranges is not None:
                    checked_ranges, unchecked_ranges = compute_range_partition(frame_count, reported_ranges)
                    coverage_source = "analyzer_reported"
                elif frame_count > 0:
                    checked_ranges, unchecked_ranges = [(0, frame_count)], []
                    coverage_source = "legacy_callback_assumed_full"
                else:
                    checked_ranges, unchecked_ranges = [], []
                    coverage_source = "empty_video"
            if store is not None:
                store.assert_no_outcome_unknown()
                store.record_events(
                    zip(event_ids, names, events, strict=True),
                    mark_completed=True,
                    checked_ranges=checked_ranges,
                    unchecked_ranges=unchecked_ranges,
                    coverage_source=coverage_source,
                )
                if diagnostics:
                    store.save_diagnostics(diagnostics)
                store.save_checkpoint(
                    {
                        "stage": "analyzed",
                        "event_count": len(events),
                        "video_sha256": video_sha256,
                        "model": model,
                        "checked_ranges": [list(r) for r in checked_ranges],
                        "unchecked_ranges": [list(r) for r in unchecked_ranges],
                        "coverage_source": coverage_source,
                        "diagnostics": diagnostics,
                        "compaction": dict(getattr(analyze, "stats", {})),
                    },
                    checkpoint_key="post_analyze",
                )

        destination.parent.mkdir(parents=True, exist_ok=True)
        if store is not None:
            destination.mkdir(parents=True, exist_ok=True)
            for i, (event_id, name, event) in enumerate(zip(event_ids, names, events, strict=True), 1):
                left, right = event[3:]
                path = destination / name / f"{name}_{i:04d}.mp4"
                path.parent.mkdir(exist_ok=True)
                if resumed and store.is_event_exported_and_valid(event_id):
                    skipped_export_count += 1
                    continue
                tmp_path = path.with_name(f".{path.stem}.tmp.mp4")
                if tmp_path.exists():
                    tmp_path.unlink()
                try:
                    encode_clip(video, tmp_path, left, right, media, tools["ffmpeg"])
                    actual = _verify_exported_clip(tmp_path, left, right, media, tools["ffprobe"])
                    os.replace(tmp_path, path)
                except Exception as exc:
                    if tmp_path.exists():
                        tmp_path.unlink()
                    store.mark_export_failed(event_id, reason=f"{type(exc).__name__}: {exc}")
                    raise
                store.mark_exported(
                    event_id,
                    export_path=path,
                    export_sha256=sha256_file(path),
                    export_meta=actual,
                )
                exported_count += 1
            store.save_checkpoint(
                {
                    "stage": "completed",
                    "event_count": len(events),
                    "exported_count": exported_count,
                    "skipped_export_count": skipped_export_count,
                    "video_sha256": video_sha256,
                    "model": model,
                },
                checkpoint_key="post_export",
            )
        else:
            with TemporaryDirectory(dir=destination.parent) as tmp:
                root = Path(tmp) / "clips"
                root.mkdir()
                for i, (name, event) in enumerate(zip(names, events, strict=True), 1):
                    left, right = event[3:]
                    path = root / name / f"{name}_{i:04d}.mp4"
                    path.parent.mkdir(exist_ok=True)
                    encode_clip(video, path, left, right, media, tools["ffmpeg"])
                    _verify_exported_clip(path, left, right, media, tools["ffprobe"])
                    exported_count += 1
                root.rename(destination)

        event_count = len(events)
        receipts = store.list_call_receipts() if store is not None else []
        compaction = dict(getattr(analyze, "stats", {}))
        return {
            "model": model,
            "video": str(video),
            "video_sha256": video_sha256,
            "output_dir": str(destination),
            "state_db": str(store.path) if store is not None else None,
            "event_count": event_count,
            "exported_count": exported_count,
            "skipped_export_count": skipped_export_count,
            "target_clips": target_clips,
            "target_50_met": event_count >= target_clips,
            "shortfall": max(0, target_clips - event_count),
            "checked_ranges": [list(r) for r in checked_ranges],
            "unchecked_ranges": [list(r) for r in unchecked_ranges],
            "coverage_source": coverage_source,
            "coverage_complete": len(unchecked_ranges) == 0,
            "diagnostics": diagnostics,
            "resumed": resumed,
            "receipts": receipts,
            "compaction": compaction,
            "events": [
                {
                    "behavior": event[0],
                    "chinese_name": name,
                    "start": event[1],
                    "end": event[2],
                    "left": event[3],
                    "right": event[4],
                }
                for name, event in zip(names, events, strict=True)
            ],
        }
    finally:
        if owns_store and store is not None:
            store.close()


def run_video(
    video,
    destination,
    analyze,
    *,
    model=VIDEO_MODEL,
    state_db=None,
    resume=False,
    require_no_duplicate_calls=True,
):
    report = run_video_with_report(
        video,
        destination,
        analyze,
        model=model,
        state_db=state_db,
        resume=resume,
        require_no_duplicate_calls=require_no_duplicate_calls,
    )
    return report["event_count"]
