"""Strict stage envelopes and semantic binding for the executable workflow."""

import copy
import json
import math
from typing import Literal

from pydantic import Field, StrictBool, StrictInt, ValidationError
from .execution_policy import COMPLETION_DRIVEN

from .candidate_contract import Candidate, Coverage, _no_duplicates, validate_response
from .domain import DomainError, reject_constant
from .identity_contract import IdentityProposal, IdentityReview, Strict, _binding


class LocalCandidate(Strict):
    behavior_id: str = Field(min_length=1, max_length=80)
    start_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    end_seconds: float = Field(strict=True, gt=0, allow_inf_nan=False)
    onset_uncertainty: list[float] = Field(min_length=2, max_length=2)
    offset_uncertainty: list[float] = Field(min_length=2, max_length=2)
    local_mouse_ids: list[StrictInt] = Field(min_length=1, max_length=100)
    confidence: Literal["low", "medium", "high"]
    evidence_id: str
    visible_evidence_summary: str = Field(min_length=1, max_length=1600)


class BehaviorResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    identity_revision: str
    decision: Literal["resolved", "identity_issue", "needs_evidence", "unresolved"]
    candidates: list[LocalCandidate] = Field(max_length=20)
    coverage: list[Coverage] = Field(min_length=1, max_length=64)


class Refinement(Strict):
    candidate_id: str
    decision: Literal["kept", "rejected", "unresolved"]
    event: LocalCandidate | None
    crop_start_seconds: float | None = Field(allow_inf_nan=False)
    crop_end_seconds: float | None = Field(allow_inf_nan=False)
    notes: str = Field(min_length=1, max_length=1600)


class RefineResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    identity_revision: str
    decision: Literal["resolved", "identity_issue", "needs_evidence", "unresolved"]
    refinements: list[Refinement] = Field(max_length=20)


class VisualBehaviorResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    decision: Literal["resolved", "needs_evidence", "unresolved"]
    candidates: list[Candidate] = Field(max_length=20)
    coverage: list[Coverage] = Field(min_length=1, max_length=64)


class VisualRefinement(Refinement):
    event: Candidate | None


class VisualRefineResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    decision: Literal["resolved", "needs_evidence", "unresolved"]
    refinements: list[VisualRefinement] = Field(max_length=20)


class ParticipantRole(Strict):
    role_name: str = Field(min_length=1, max_length=80)
    track_ids: list[StrictInt] = Field(min_length=1, max_length=2)


class DatasetRefinement(VisualRefinement):
    participant_roles: list[ParticipantRole] = Field(max_length=2)


class DatasetRefineResult(VisualRefineResult):
    refinements: list[DatasetRefinement] = Field(max_length=20)


class TemporalObservation(Strict):
    start_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    end_seconds: float = Field(strict=True, gt=0, allow_inf_nan=False)
    description: str = Field(min_length=1, max_length=800)


class VideoUnderstanding(Strict):
    scene_summary: str = Field(min_length=1, max_length=1600)
    visible_subjects_summary: str = Field(min_length=1, max_length=1600)
    visibility_limitations: list[str] = Field(max_length=16)
    temporal_observations: list[TemporalObservation] = Field(max_length=32)


class CategoryCounts(Strict):
    Rearing: StrictInt = Field(ge=0)
    Grooming: StrictInt = Field(ge=0)
    Attack: StrictInt = Field(ge=0)
    Chasing: StrictInt = Field(ge=0)
    Huddling: StrictInt = Field(ge=0)
    SocialAggregation: StrictInt = Field(ge=0)
    GroupSynchronousMovement: StrictInt = Field(ge=0)
    GroupDispersal: StrictInt = Field(ge=0)


class WholeBehaviorResult(VisualBehaviorResult):
    video_understanding: VideoUnderstanding
    candidates: list[Candidate] = Field(max_length=100)
    total_detected_count_per_category: CategoryCounts | None = None


class AnalysisProgress(Strict):
    start_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    end_seconds: float = Field(strict=True, gt=0, allow_inf_nan=False)
    has_more: StrictBool
    notes: str = Field(min_length=1, max_length=1600)


class PagedBehaviorResult(WholeBehaviorResult):
    analysis_progress: AnalysisProgress


class WholeRefineResult(DatasetRefineResult):
    refinements: list[DatasetRefinement] = Field(max_length=100)


class VideoUnderstandingResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    video_understanding: VideoUnderstanding
    target_behaviors: list[str] = Field(min_length=8, max_length=8)


class AnchoredBehaviorResult(PagedBehaviorResult):
    initial_context_sha256: str


class CountFirstWholeBehaviorResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    decision: Literal["resolved", "needs_evidence", "unresolved"]
    video_understanding: VideoUnderstanding
    total_detected_count_per_category: CategoryCounts
    candidates: list[Candidate] = Field(max_length=100)
    coverage: list[Coverage] = Field(min_length=1, max_length=64)


class CountFirstPagedBehaviorResult(CountFirstWholeBehaviorResult):
    analysis_progress: AnalysisProgress


class CountFirstAnchoredBehaviorResult(CountFirstPagedBehaviorResult):
    initial_context_sha256: str


class AnchoredRefineResult(WholeRefineResult):
    initial_context_sha256: str


class ContextSummaryResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    initial_context_sha256: str
    context_checkpoint_sha256: str
    summary: str = Field(min_length=1, max_length=10000)
    open_questions: list[str] = Field(max_length=32)


class DeliveryResult(Strict):
    request_id: str
    evidence_revision: str
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    initial_context_sha256: str
    status: Literal["staged", "ready"]
    archive_id: str | None
    notes: str = Field(min_length=1, max_length=1600)


CONTEXT_MODELS = {
    "video_understand": VideoUnderstandingResult,
    "context_compress": ContextSummaryResult,
    "behavior_detect": AnchoredBehaviorResult,
    "event_refine": AnchoredRefineResult,
    "export_files": DeliveryResult,
    "deliver_archive": DeliveryResult,
}


MODELS = {
    "identity_repair": IdentityProposal,
    "identity_review": IdentityReview,
    "behavior_detect": BehaviorResult,
    "event_refine": RefineResult,
}
VISUAL_MODELS = {"behavior_detect": VisualBehaviorResult, "event_refine": VisualRefineResult}


def stage_schema(
    stage,
    *,
    identity_policy="repair",
    export_profile=None,
    evidence_mode=None,
    execution_policy=None,
    video_context_policy=None,
    category_count_policy=None,
):
    model = _stage_model(
        stage,
        identity_policy,
        export_profile,
        evidence_mode,
        execution_policy,
        video_context_policy,
        category_count_policy=category_count_policy,
    )
    raw = model.model_json_schema()
    definitions = raw.get("$defs", {})

    def convert(value):
        if "$ref" in value:
            return convert(definitions[value["$ref"].rsplit("/", 1)[-1]])
        if "anyOf" in value:
            variants = [v for v in value["anyOf"] if v.get("type") != "null"]
            return {**convert(variants[0]), "nullable": True}
        result = {}
        # Large array/numeric decoding bounds can make Vertex reject the schema.
        # Pydantic still validates every original bound on the returned envelope.
        for key in ("type", "enum", "required"):
            if key in value:
                result[key] = value[key].upper() if key == "type" else value[key]
        if "properties" in value:
            keys = list(value["properties"].keys())
            if "total_detected_count_per_category" in keys and "candidates" in keys:
                cat_idx = keys.index("total_detected_count_per_category")
                cand_idx = keys.index("candidates")
                if cat_idx > cand_idx:
                    keys.remove("total_detected_count_per_category")
                    cand_idx = keys.index("candidates")
                    keys.insert(cand_idx, "total_detected_count_per_category")
            result["properties"] = {k: convert(value["properties"][k]) for k in keys}
        if "items" in value:
            result["items"] = convert(value["items"])
        return result

    return convert(raw)


def model_content(body):
    try:
        choices = body["candidates"]
        if not isinstance(choices, list) or len(choices) != 1 or choices[0].get("finishReason") != "STOP":
            raise ValueError("incomplete generation")
        content = choices[0]["content"]
        if not isinstance(content.get("parts"), list) or any(
            not isinstance(p, dict) for p in content["parts"]
        ):
            raise ValueError("invalid content")
        return copy.deepcopy({**content, "role": "model"})
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DomainError("模型响应不完整；保留本次调用，不自动重试。", "MODEL_RESULT_INVALID") from exc


def model_history(body):
    """Replay native stream Content boundaries, independently of the parsed envelope."""
    if "stream_chunks" in body:
        return [
            copy.deepcopy(candidate["content"])
            for chunk in body["stream_chunks"]
            for candidate in chunk.get("candidates", [])
            if candidate.get("content", {}).get("parts")
        ]
    return [model_content(body)]


def parse_stage(
    body,
    stage,
    *,
    identity_policy="repair",
    export_profile=None,
    evidence_mode=None,
    execution_policy=None,
    video_context_policy=None,
    category_count_policy=None,
):
    content = model_content(body)
    try:
        text = "".join(p.get("text", "") for p in content["parts"] if not p.get("thought"))
        value = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=reject_constant)
        model = _stage_model(
            stage,
            identity_policy,
            export_profile,
            evidence_mode,
            execution_policy,
            video_context_policy,
            category_count_policy=category_count_policy,
        )
        return model.model_validate(value).model_dump()
    except (ValueError, TypeError, ValidationError) as exc:
        raise DomainError("阶段JSON不符合契约；不重发同一模型请求。", "MODEL_RESULT_INVALID") from exc


def _stage_model(
    stage,
    identity_policy,
    export_profile,
    evidence_mode,
    execution_policy,
    video_context_policy,
    category_count_policy=None,
):
    if category_count_policy == "count_before_list_v1" and stage == "behavior_detect":
        if video_context_policy == "shared_video_summary_v1":
            return CountFirstAnchoredBehaviorResult
        if execution_policy == COMPLETION_DRIVEN:
            return CountFirstPagedBehaviorResult
        if evidence_mode == "whole_video_v1":
            return CountFirstWholeBehaviorResult
    if video_context_policy == "shared_video_summary_v1":
        return CONTEXT_MODELS[stage]
    models = VISUAL_MODELS if identity_policy == "preserve_visual_ids" else MODELS
    if stage == "behavior_detect" and execution_policy == COMPLETION_DRIVEN:
        return PagedBehaviorResult
    if evidence_mode == "whole_video_v1":
        return WholeBehaviorResult if stage == "behavior_detect" else WholeRefineResult
    return DatasetRefineResult if stage == "event_refine" and export_profile else models[stage]


def _legacy_event(value):
    c = copy.deepcopy(value)
    c["visual_track_ids"] = c.pop("local_mouse_ids")
    c["participants_complete"] = True
    Candidate.model_validate(c)
    return c


def validate_behavior(value, request, binding, plan, chunk, tracks):
    _binding(value, request)
    raw = plan.get("identity_policy") == "preserve_visual_ids"
    if not raw and value["identity_revision"] != binding["id"]:
        raise DomainError("行为响应使用了过期身份。", "IDENTITY_REVIEW_STALE")
    if value["decision"] != "resolved":
        if value["candidates"]:
            raise DomainError("未决行为不能同时发布已确认候选。", "MODEL_RESULT_INVALID")
        return [], value["coverage"]
    wrapped = {
        "candidates": value["candidates"] if raw else [_legacy_event(c) for c in value["candidates"]],
        "coverage": value["coverage"],
    }
    body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(wrapped)}]}}]}
    events, coverage = validate_response(body, plan, chunk, request["evidence_ids"][0], tracks)
    if not raw:
        for event in events:
            event["local_mouse_ids"] = list(event["visual_track_ids"])
            event["identity_revision"] = binding["id"]
            event["identity_scope_id"] = binding["scope_id"]
    return events, coverage


def validate_refine(
    value,
    request,
    binding,
    candidates,
    coverage,
    plan,
    chunk,
    tracks,
    *,
    fallback_invalid_to_pending=False,
):
    from .behavior_rules import duration_satisfies
    from . import participant_grounding

    _binding(value, request)
    raw = plan.get("identity_policy") == "preserve_visual_ids"
    participant_key = "visual_track_ids" if raw else "local_mouse_ids"
    if not raw and value["identity_revision"] != binding["id"]:
        raise DomainError("精查响应使用了过期身份。", "IDENTITY_REVIEW_STALE")
    by_id = {c["candidate_id"]: c for c in candidates}
    refinements = value["refinements"]
    if len(refinements) != len(by_id) or {r["candidate_id"] for r in refinements} != set(by_id):
        raise DomainError("精查没有逐项报告全部候选，或创造了新候选。", "MODEL_RESULT_INVALID")
    is_grounded = participant_grounding.enabled(plan)
    if value["decision"] != "resolved":
        final_cov = [{**c, "decision": "unresolved"} for c in coverage]
        if is_grounded:
            return [], final_cov, []
        return [], final_cov
    kept, pending_unresolved, duration_filtered = [], [], {}
    duration = len(tracks) / plan["fps"]
    for item in refinements:
        if item["decision"] != "kept":
            if item["event"] is not None:
                raise DomainError("未保留的候选不能带有效事件。", "MODEL_RESULT_INVALID")
            if item["decision"] == "unresolved":
                p_c = by_id[item["candidate_id"]]
                pending_unresolved.append(
                    {
                        "candidate_id": p_c["candidate_id"],
                        "behavior_id": p_c["behavior_id"],
                        "start_seconds": p_c["start_seconds"],
                        "end_seconds": p_c["end_seconds"],
                        "visual_track_ids": p_c.get(participant_key, []),
                        "participants_complete": False,
                        "reason": item.get("notes") or "unresolved",
                        "decision": "unresolved",
                    }
                )
            continue
        event = item["event"]
        prior = by_id[item["candidate_id"]]
        if event is None or event["behavior_id"] != prior["behavior_id"]:
            raise DomainError("精查不能静默改变行为类型。", "MODEL_GROUNDING_INVALID")
        if is_grounded:
            prior_ids = prior.get(participant_key) or []
            prior_complete = prior.get("participants_complete", True)
            event_ids = event.get(participant_key) or []
            if prior_complete and prior_ids:
                if set(event_ids) != set(prior_ids):
                    if fallback_invalid_to_pending:
                        pending_unresolved.append(
                            {
                                "candidate_id": prior["candidate_id"],
                                "behavior_id": prior["behavior_id"],
                                "start_seconds": event.get("start_seconds", prior["start_seconds"]),
                                "end_seconds": event.get("end_seconds", prior["end_seconds"]),
                                "visual_track_ids": prior_ids,
                                "participants_complete": False,
                                "reason": "精查不能静默改变已固定的参与者集合。",
                                "decision": "unresolved",
                            }
                        )
                        continue
                    raise DomainError("精查不能静默改变已固定的参与者集合。", "MODEL_GROUNDING_INVALID")
            else:
                if not event.get("participants_complete", True) or not event_ids:
                    if fallback_invalid_to_pending:
                        pending_unresolved.append(
                            {
                                "candidate_id": prior["candidate_id"],
                                "behavior_id": prior["behavior_id"],
                                "start_seconds": event.get("start_seconds", prior["start_seconds"]),
                                "end_seconds": event.get("end_seconds", prior["end_seconds"]),
                                "visual_track_ids": prior.get(participant_key, []),
                                "participants_complete": False,
                                "reason": "精查保留的事件参与者仍未决。",
                                "decision": "unresolved",
                            }
                        )
                        continue
                    raise DomainError(
                        "精查保留的事件参与者仍未决，必须补齐查证ID或标记为unresolved。",
                        "MODEL_GROUNDING_INVALID",
                    )
            b_def = next(
                b["content"] for b in plan["behaviors"] if b["content"]["behavior_id"] == event["behavior_id"]
            )
            try:
                participant_grounding.verify_participant_grounding(
                    event,
                    b_def,
                    tracks,
                    plan["fps"],
                    run_id=request.get("run_id") or plan.get("run_id"),
                    require_tool_query=plan.get("json_access") == "gemini_tools_v1",
                )
            except DomainError as err:
                if fallback_invalid_to_pending:
                    pending_unresolved.append(
                        {
                            "candidate_id": prior["candidate_id"],
                            "behavior_id": prior["behavior_id"],
                            "start_seconds": event.get("start_seconds", prior["start_seconds"]),
                            "end_seconds": event.get("end_seconds", prior["end_seconds"]),
                            "visual_track_ids": prior.get(participant_key, []),
                            "participants_complete": False,
                            "reason": err.message,
                            "decision": "unresolved",
                        }
                    )
                    continue
                raise
        else:
            if set(event.get(participant_key) or ()) != set(prior.get(participant_key) or ()):
                raise DomainError("精查不能静默改变行为或参与者。", "MODEL_GROUNDING_INVALID")

        origin = chunk["start_frame"] / plan["fps"]
        if (
            event["start_seconds"] >= prior["offset_uncertainty"][1] - origin
            or event["end_seconds"] <= prior["onset_uncertainty"][0] - origin
        ):
            raise DomainError("精查不能将候选替换为不相交的新事件。", "MODEL_GROUNDING_INVALID")
        a, b = item["crop_start_seconds"], item["crop_end_seconds"]
        if (
            a is None
            or b is None
            or not 0 <= a <= event["start_seconds"] < event["end_seconds"] <= b <= duration + 1e-6
        ):
            raise DomainError("裁剪范围不包含事件或越过已确认证据。", "MODEL_GROUNDING_INVALID")
        definition = next(
            b["content"] for b in plan["behaviors"] if b["content"]["behavior_id"] == event["behavior_id"]
        )
        requested = definition.get("clip_duration_s")
        if not raw and requested and b - a + 1 / plan["fps"] < min(requested, duration):
            raise DomainError("裁剪没有满足可用范围内的用户展示时长。", "MODEL_GROUNDING_INVALID")
        one_coverage = [
            {
                "behavior_id": c["behavior_id"],
                "decision": "candidates" if c["behavior_id"] == event["behavior_id"] else "no_event_observed",
                "notes": "精查单个候选的程序校验",
            }
            for c in coverage
        ]
        validated, _ = validate_behavior(
            {
                **{k: value[k] for k in ("request_id", "evidence_revision", "evidence_ids")},
                **({"identity_revision": value["identity_revision"]} if not raw else {}),
                "decision": "resolved",
                "candidates": [event],
                "coverage": one_coverage,
            },
            request,
            binding,
            plan,
            chunk,
            tracks,
        )
        current = validated[0]
        if "min_duration_operator" in definition and definition.get("min_duration_s") is not None:
            event_seconds = event["end_seconds"] - event["start_seconds"]
            if not duration_satisfies(event_seconds, definition) or not duration_satisfies(b - a, definition):
                duration_filtered.setdefault(event["behavior_id"], []).append(
                    f"{prior['candidate_id']}：实际行为{event_seconds:.6g}秒、裁剪{b - a:.6g}秒，"
                    f"不满足时长{definition['min_duration_operator']} {definition['min_duration_s']}秒，未导出。"
                )
                continue
            current["duration_requirement"] = {
                "min_duration_s": definition["min_duration_s"],
                "min_duration_operator": definition["min_duration_operator"],
                "basis": "declared_visual_event_and_exported_clip_separately",
            }
        current.update(
            candidate_id=prior["candidate_id"],
            crop_start_frame=chunk["start_frame"] + math.floor(a * plan["fps"] + 1e-7),
            crop_end_frame=chunk["start_frame"] + min(len(tracks), math.ceil(b * plan["fps"] - 1e-7)),
            refine_notes=item["notes"],
        )
        if not raw:
            current["identity_binding"] = binding
        if plan.get("export_profile"):
            from .dataset_outputs import role_observations

            roles = item.get("participant_roles") or []
            req_roles = is_grounded and event["behavior_id"] in {"Attack", "Chasing"}
            try:
                current["dataset_participants"] = role_observations(
                    event["behavior_id"], event["visual_track_ids"], roles, required=req_roles
                )
            except DomainError as err:
                if is_grounded and fallback_invalid_to_pending:
                    pending_unresolved.append(
                        {
                            "candidate_id": prior["candidate_id"],
                            "behavior_id": prior["behavior_id"],
                            "start_seconds": event.get("start_seconds", prior["start_seconds"]),
                            "end_seconds": event.get("end_seconds", prior["end_seconds"]),
                            "visual_track_ids": prior.get(participant_key, []),
                            "participants_complete": False,
                            "reason": err.message,
                            "decision": "unresolved",
                        }
                    )
                    continue
                raise
        kept.append(current)
    final_coverage = []
    for item in coverage:
        behavior = item["behavior_id"]
        related = [r for r in refinements if by_id[r["candidate_id"]]["behavior_id"] == behavior]
        decision = (
            "candidates"
            if any(c["behavior_id"] == behavior for c in kept)
            else "unresolved"
            if any(r["decision"] == "unresolved" for r in related)
            or any(p["behavior_id"] == behavior for p in pending_unresolved)
            else "no_event_observed"
            if related
            else item["decision"]
        )
        final_coverage.append(
            {
                **item,
                "decision": decision,
                "notes": item["notes"]
                + (
                    "\n程序时长筛选：" + "；".join(duration_filtered[behavior])
                    if behavior in duration_filtered
                    else ""
                ),
            }
        )
    if is_grounded:
        return kept, final_coverage, pending_unresolved
    return kept, final_coverage
