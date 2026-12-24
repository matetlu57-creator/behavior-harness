"""Executable participant grounding policy and verification against original tracks and tool receipts."""

import json
from typing import Any
from .domain import DomainError
from .store import connect

import math

POLICY = "grounded_participants_v1"
SOLO_BEHAVIORS = {"Grooming", "Rearing", "Static", "Locomotion", "Isolation"}
PAIR_BEHAVIORS = {"Attack", "Chasing", "Approach", "Together", "Snout-head_contact", "Snout-rear_contact"}


def expected_participant_bounds(
    behavior_id: str, behavior_def: dict[str, Any] | None = None
) -> tuple[int, int | None]:
    rule = (behavior_def or {}).get("participant_count") or {}
    min_c = rule.get("min")
    max_c = rule.get("max")
    if min_c is None:
        if behavior_id in SOLO_BEHAVIORS:
            min_c = 1
        elif behavior_id in {"Attack", "Chasing"}:
            min_c = 2
        elif behavior_id in {
            "Huddling",
            "SocialAggregation",
            "GroupSynchronousMovement",
            "GroupDispersal",
            "Social clustering",
            "Group locomotion",
            "Dispersal",
        }:
            min_c = 3
    if max_c is None:
        if behavior_id in SOLO_BEHAVIORS:
            max_c = 1
        elif behavior_id in {"Attack", "Chasing"}:
            max_c = 2
    return (min_c if min_c is not None else 1, max_c)


def enabled(plan: dict[str, Any] | None) -> bool:
    if not plan or not isinstance(plan, dict):
        return False
    return plan.get("participant_grounding_policy") == POLICY


def queried_track_observations(run_id: str) -> set[tuple[int, int]]:
    """Return set of (frame_index, track_id) that were observed via read_tracks or read_tracks_at_times."""
    observed: set[tuple[int, int]] = set()
    if not run_id:
        return observed
    with connect() as db:
        rows = db.execute(
            "SELECT name, arguments, result FROM harness_tools WHERE run_id=? AND state='completed' AND name IN ('read_tracks', 'read_tracks_at_times')",
            (run_id,),
        ).fetchall()
        for r in rows:
            try:
                res = json.loads(r["result"])
                frames = res.get("frames", [])
                for f in frames:
                    f_idx = f.get("frame")
                    if f_idx is None or isinstance(f_idx, bool):
                        continue
                    for d in f.get("detections", []):
                        tid = d.get("track_id")
                        if tid is not None and not isinstance(tid, bool):
                            observed.add((int(f_idx), int(tid)))
            except Exception:
                continue
    return observed


def verify_participant_grounding(
    event: dict[str, Any],
    behavior_def: dict[str, Any],
    tracks: list[dict[str, Any]],
    fps: float,
    *,
    run_id: str | None = None,
    require_tool_query: bool = False,
) -> None:
    behavior_id = event.get("behavior_id", "")
    ids = event.get("visual_track_ids")
    if not event.get("participants_complete"):
        raise DomainError(
            f"行为 {behavior_id} 参与者未完整关联，无法作为合格事件导出。", "MODEL_GROUNDING_INVALID"
        )
    if (
        not ids
        or not isinstance(ids, list)
        or any(not isinstance(i, int) or isinstance(i, bool) or i < 1 for i in ids)
    ):
        raise DomainError(f"行为 {behavior_id} 必须指定正整数视觉跟踪 ID。", "MODEL_GROUNDING_INVALID")
    if len(ids) != len(set(ids)):
        raise DomainError(f"行为 {behavior_id} 视觉跟踪 ID 存在重复。", "MODEL_GROUNDING_INVALID")

    # Frozen participant counts
    min_c, max_c = expected_participant_bounds(behavior_id, behavior_def)
    if len(ids) < min_c:
        raise DomainError(
            f"行为 {behavior_id} 参与者数量 {len(ids)} 小于最少要求 {min_c}。", "MODEL_GROUNDING_INVALID"
        )
    if max_c is not None and len(ids) > max_c:
        raise DomainError(
            f"行为 {behavior_id} 参与者数量 {len(ids)} 超过最多要求 {max_c}。", "MODEL_GROUNDING_INVALID"
        )
    if behavior_id in SOLO_BEHAVIORS and len(ids) != 1:
        raise DomainError(f"单体行为 {behavior_id} 必须且只能关联 1 只小鼠。", "MODEL_GROUNDING_INVALID")
    if behavior_id in {"Attack", "Chasing"} and len(ids) != 2:
        raise DomainError(f"互动行为 {behavior_id} 必须关联 2 只小鼠。", "MODEL_GROUNDING_INVALID")

    # Verify existence in original track frames
    first_f = max(0, math.floor(event.get("start_seconds", 0) * fps + 1e-7))
    last_f = min(len(tracks), math.ceil(event.get("end_seconds", 0) * fps - 1e-7))
    if last_f <= first_f:
        last_f = min(len(tracks), first_f + 1)
    observed_track_ids: set[int] = set()
    for f_idx in range(first_f, last_f):
        if f_idx < len(tracks):
            for d in tracks[f_idx].get("detections", []):
                tid = d.get("track_id")
                if tid is not None and not isinstance(tid, bool):
                    observed_track_ids.add(int(tid))
    missing = set(ids) - observed_track_ids
    if missing:
        raise DomainError(
            f"行为 {behavior_id} 引用的 ID {sorted(missing)} 在事件时间段内的原轨迹中不存在。",
            "MODEL_GROUNDING_INVALID",
        )

    # Verify tool receipts if policy requires it
    if require_tool_query:
        if not run_id:
            raise DomainError("缺少运行 ID，无法查证工具回执。", "MODEL_GROUNDING_INVALID")
        queried = queried_track_observations(run_id)
        if not queried:
            raise DomainError(
                "当前运行未发现任何有效的 read_tracks / read_tracks_at_times 工具查询回执；必须先查询轨迹再填写。",
                "MODEL_GROUNDING_INVALID",
            )
        unqueried = set()
        for tid in ids:
            if not any(first_f <= q_frame < last_f and q_id == tid for q_frame, q_id in queried):
                unqueried.add(tid)
        if unqueried:
            raise DomainError(
                f"参与者 ID {sorted(unqueried)} 未在当前运行的 read_tracks / read_tracks_at_times 工具查询中查证；必须先查询轨迹再填写。",
                "MODEL_GROUNDING_INVALID",
            )
