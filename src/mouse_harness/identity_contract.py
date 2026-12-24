"""Observation-bound local identity proposals, independent review and export gates."""

import copy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .domain import DomainError
from .workflow_prompts import digest


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Segment(Strict):
    unit_id: str
    start_frame: StrictInt
    end_frame: StrictInt
    local_mouse_id: StrictInt | None
    status: Literal["assigned", "unknown", "merged", "duplicate"]
    duplicate_of: str | None
    reason: str = Field(min_length=1, max_length=800)


class IdentityProposal(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    decision: Literal["resolved", "needs_evidence", "unresolved"]
    segments: list[Segment] = Field(max_length=1024)
    notes: str = Field(max_length=1600)


class IdentityReview(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    proposal_sha256: str
    decision: Literal["accepted", "needs_evidence", "unresolved"]
    notes: str = Field(min_length=1, max_length=1600)


def observation_id(source_frame, index):
    return f"f{source_frame}:d{index}"


def observation_units(tracks, source_start):
    """Contiguous visual fragments are only grouping units, never identity facts."""
    units, active = [], {}
    for frame in tracks:
        local = frame["frame"]
        next_active = {}
        for index, detection in enumerate(frame["detections"]):
            raw = detection.get("track_id")
            unit = active.get(raw) if raw is not None else None
            if unit is None:
                unit = {
                    "unit_id": f"u{len(units):04}",
                    "visual_track_id": raw,
                    "start_frame": local,
                    "end_frame": local,
                    "observation_ids": [],
                }
                units.append(unit)
            unit["end_frame"] = local + 1
            unit["observation_ids"].append(observation_id(source_start + local, index))
            if raw is not None:
                next_active[raw] = unit
        active = next_active
    if len(units) > 512:
        raise DomainError("身份单元超过512个，请缩小范围；尚未上传。", "IDENTITY_UNIT_LIMIT")
    for unit in units:
        unit["membership_sha256"] = digest(unit["observation_ids"])
    return units


def _binding(value, request):
    for key in ("request_id", "evidence_revision", "evidence_ids"):
        if value[key] != request[key]:
            raise DomainError("阶段响应与请求/证据版本不一致。", "WORKFLOW_BINDING_INVALID")


def validate_proposal(value, request, units):
    proposal = IdentityProposal.model_validate(value).model_dump()
    _binding(proposal, request)
    by_unit = {u["unit_id"]: u for u in units}
    assignments = {}
    for segment in proposal["segments"]:
        unit = by_unit.get(segment["unit_id"])
        a, b = segment["start_frame"], segment["end_frame"]
        if unit is None or not unit["start_frame"] <= a < b <= unit["end_frame"]:
            raise DomainError("身份分段超出真实观测单元。", "IDENTITY_ASSIGNMENT_INVALID")
        local = segment["local_mouse_id"]
        if (segment["status"] == "assigned" and (local is None or local < 1)) or (
            segment["status"] != "assigned" and local is not None
        ):
            raise DomainError("身份状态与局部编号冲突。", "IDENTITY_ASSIGNMENT_INVALID")
        if (segment["status"] == "duplicate") != (segment["duplicate_of"] is not None):
            raise DomainError("重复观测需要有效同帧主观测引用。", "IDENTITY_ASSIGNMENT_INVALID")
        for i in range(a - unit["start_frame"], b - unit["start_frame"]):
            member = unit["observation_ids"][i]
            if member in assignments:
                raise DomainError("同一观测被重复或冲突赋值。", "IDENTITY_ASSIGNMENT_INVALID")
            assignments[member] = {
                "local_mouse_id": local,
                "status": segment["status"],
                "duplicate_of": segment["duplicate_of"],
                "visual_track_id": unit["visual_track_id"],
            }
    expected = {m for u in units for m in u["observation_ids"]}
    if set(assignments) != expected:
        raise DomainError("身份提案没有完整覆盖所有保留观测。", "IDENTITY_COVERAGE_INVALID")
    occupied = set()
    for member, assignment in assignments.items():
        frame = member.split(":", 1)[0]
        if assignment["status"] == "assigned":
            key = (frame, assignment["local_mouse_id"])
            if key in occupied:
                raise DomainError("同帧局部ID对应多个主观测。", "IDENTITY_COLLISION")
            occupied.add(key)
        if assignment["status"] == "duplicate":
            primary = assignments.get(assignment["duplicate_of"])
            if (
                primary is None
                or primary["status"] != "assigned"
                or assignment["duplicate_of"].split(":", 1)[0] != frame
            ):
                raise DomainError("重复观测引用不存在、不同帧或非主观测。", "IDENTITY_ASSIGNMENT_INVALID")
    resolved = all(v["status"] in {"assigned", "duplicate"} for v in assignments.values())
    if proposal["decision"] == "resolved" and not resolved:
        raise DomainError("含未知/合并身份的提案不能标resolved。", "IDENTITY_COVERAGE_INVALID")
    return proposal, assignments


def review_binding(value, request, proposal_hash):
    review = IdentityReview.model_validate(value).model_dump()
    _binding(review, request)
    if review["proposal_sha256"] != proposal_hash:
        raise DomainError("身份复核对应的提案已过期。", "IDENTITY_REVIEW_STALE")
    return review


def export_identity(tracks, source_start, binding):
    """Derived consumer profile: local IDs in track_id, raw IDs retained separately."""
    expected_status = (
        "offline_fixture_program_validated"
        if binding.get("execution_mode") == "offline_fixture"
        else "ai_reviewed_program_validated"
    )
    if binding.get("status") != expected_status or binding.get("sha256") != digest(
        {k: v for k, v in binding.items() if k != "sha256"}
    ):
        raise DomainError("身份提交凭证缺失或已改变。", "EXPORT_IDENTITY_INVALID")
    assignments = binding["assignments"]
    result, local_ids = copy.deepcopy(tracks), set()
    for frame in result:
        for index, detection in enumerate(frame["detections"]):
            member = observation_id(source_start + frame["frame"], index)
            item = assignments.get(member)
            if item is None or item["visual_track_id"] != detection.get("track_id"):
                raise DomainError("裁剪观测没有当前身份映射。", "EXPORT_IDENTITY_INVALID")
            detection.update(
                visual_track_id=detection.get("track_id"),
                observation_id=member,
                source_frame=source_start + frame["frame"],
                **{k: item[k] for k in ("local_mouse_id", "duplicate_of")},
                identity_status=item["status"],
            )
            detection["track_id"] = item["local_mouse_id"]
            if item["local_mouse_id"] is not None:
                local_ids.add(item["local_mouse_id"])
    return result, sorted(local_ids)


def corrected_context_tracks(tracks, source_start, binding):
    result, _ = export_identity(tracks, source_start, binding)
    return result
