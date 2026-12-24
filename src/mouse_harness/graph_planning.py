"""Shared immutable offline-run creation for conversations and bulk rehearsals."""

import copy

from .conversation_store import add_message
from .domain import DomainError
from .graph_definition import BEHAVIOR_VERSION, DATASET_VERSION, VERSION, prompt_pack
from .offline_fixture import NOTICE
from .store import audit, encode, now, uid
from .execution_policy import completion_driven


def apply_prompt_profile(plan, config, revision):
    pack = prompt_pack(config, revision)
    plan["system_prompts"] = pack
    for key in (
        "clip_overlap_policy",
        "evidence_mode",
        "evidence_style",
        "json_access",
        "execution_policy",
        "video_context_policy",
        "delivery_policy",
        "output_layout",
        "target_event_count",
        "category_count_policy",
        "participant_grounding_policy",
    ):
        if config.get(key) is not None:
            plan[key] = config[key]
    if (
        plan.get("intent", {}).get("target_event_count") is not None
        and plan.get("target_event_count") is None
    ):
        plan["target_event_count"] = plan["intent"]["target_event_count"]
    if config.get("clip_overlap_policy"):
        plan.setdefault("export_set_id", plan["id"])
    if config.get("evidence_mode") == "whole_video_v1":
        if plan["start_frame"] != 0:
            raise DomainError("整视频模式不能扩大局部范围。", "WHOLE_VIDEO_SCOPE_INVALID")
        plan.update(
            chunks=[
                {
                    "index": 0,
                    "core_start": 0,
                    "core_end": plan["end_frame"],
                    "start_frame": 0,
                    "end_frame": plan["end_frame"],
                }
            ],
            chunk_count=1,
            model_transport="stream_generate_content_v1",
            max_output_tokens=65536,
            preflight_sampling_fps=min(1.0, plan["fps"]),
            max_generation_calls=config["limits"]["calls_per_chunk"],
        )
        plan["provider_profile"] = {
            **plan["provider_profile"],
            "api_version": "v1beta1",
            "media_processing": "AGENTIC",
        }
        plan["sampling_fps"] = None
    if completion_driven(plan):
        plan["max_generation_calls"] = None
    if config.get("video_context_policy"):
        from .visual_prompt_profiles import BEHAVIORS

        if {b["content"]["behavior_id"] for b in plan["behaviors"]} != set(BEHAVIORS):
            raise DomainError("本版整片流程须明确选择全部八类行为。", "ALL_BEHAVIORS_REQUIRED")
    if config.get("export_profile"):
        plan["export_profile"] = config["export_profile"]
        from .dataset_outputs import DURATION_PROFILE, KEYPOINTS, LABELS, ROLES, SKELETON
        from .workflow_prompts import digest

        contract = {
            "version": config["export_profile"],
            "labels": LABELS,
            "roles": ROLES,
            "keypoint_names": KEYPOINTS,
            "skeleton_edges": SKELETON,
            "internal_frame_range": "half_open",
            "external_frame_range": "inclusive",
            "time_range_end": "exclusive_end_boundary"
            if config["export_profile"] == DURATION_PROFILE
            else "last_frame_timestamp",
        }
        if config.get("output_layout"):
            contract.update(output_layout=config["output_layout"], directory_layout="{behavior}/{clip_id}/")
        plan["output_contract"] = {**copy.deepcopy(contract), "sha256": digest(contract)}
    if pack.get("analysis_basis") == "video_pixels_only":
        plan["analysis_basis"] = "video_pixels_only"
        plan["provider_profile"] = {**plan["provider_profile"], "model": pack["base_model"]}
        for behavior in plan["behaviors"]:
            key = behavior["content"]["behavior_id"]
            if key not in pack["behaviors"]:
                raise DomainError(
                    "当前模型草案仅覆盖所列八类；请先补齐该行为提示词。", "MODEL_PROMPT_MISSING"
                )
            original = behavior["content"]
            behavior["source_behavior_version"] = behavior.get("version")
            behavior["content"] = copy.deepcopy(pack["behaviors"][key])
            # Explicit conversation overrides remain part of this plan, not a new library version.
            behavior["content"].update(copy.deepcopy(plan.get("intent", {}).get("overrides", {})))
            behavior["content"]["clip_duration_s"] = original.get("clip_duration_s")
        plan["workflow"]["tool_names"] = ["read_task_memory", "request_evidence"]
        if plan.get("evidence_mode") == "whole_video_v1":
            plan["workflow"]["tool_names"] = ["read_task_memory"]
        if plan.get("json_access") == "gemini_tools_v1":
            plan["workflow"]["tool_names"] = [
                "read_tracks",
                "read_tracks_at_times",
                "read_source_metadata",
                "read_task_memory",
            ]
        if plan.get("delivery_policy"):
            plan["workflow"]["tool_names"] += [
                "stage_behavior_exports",
                "audit_run_exports",
                "finalize_run_archive",
            ]


def persist_offline_run(
    db, conversation, base_plan, report, config, request_id, signature, *, text, round_id=None
):
    plan = copy.deepcopy(base_plan)
    policy = config["content"].get("identity_policy", "repair")
    version = (
        DATASET_VERSION
        if config["content"].get("export_profile")
        else BEHAVIOR_VERSION
        if policy == "preserve_visual_ids"
        else VERSION
    )
    plan.update(
        identity_policy=policy,
        conversation_id=conversation["id"],
        execution_mode="offline_fixture",
        graph_digest=config["sha256"],
        graph_config_revision=config["revision"],
        workflow={
            "version": version,
            "limits": config["content"]["limits"],
            "tool_names": ["read_tracks", "read_task_memory", "request_evidence"],
        },
        default_budget_usd=0,
        max_generation_calls=len(plan["chunks"]) * config["content"]["limits"]["calls_per_chunk"],
        upload_destination="本地合成夹具，不上传",
        summary=f"LangGraph离线验收：{text}。冻结流程 v{config['revision']}；等待页面确认。{NOTICE}",
    )
    apply_prompt_profile(plan, config["content"], config["revision"])
    snapshot = {
        "plan": plan,
        "input_report": copy.deepcopy(report),
        "execution_mode": "offline_fixture",
        "analysis_contract": version,
        "workflow_version": version,
        "graph_config": config["content"],
        "graph_config_revision": config["revision"],
        "graph_digest": config["sha256"],
        "authorization": "offline_confirmation_pending",
        "budget_usd": 0,
        "pricing": {},
        "identity_semantics": "synthetic_protocol_only",
    }
    if round_id:
        snapshot.update(batch_round_id=round_id, batch_transport="vertex_batch_fixture_v1")
    identifier, stamp = uid(), now()
    record = {
        "phase_label": "准备离线确认点",
        "request_sha256": signature,
        "budget_usd": 0,
        "provider_calls": 0,
        "actual_cloud_calls": 0,
        "graph_model_calls": 0,
        "coverage_seconds": 0,
        "requested_seconds": plan["source_end_seconds"] - plan["source_start_seconds"],
        "execution_mode": "offline_fixture",
        "execution_engine": "langgraph",
        "graph_digest": config["sha256"],
        "graph_config_revision": config["revision"],
        "workflow_version": version,
        "identity_policy": policy,
        "result_status": "offline_fixture_only",
        "no_cloud_dispatch": True,
    }
    db.execute(
        "INSERT INTO conversation_plans VALUES(?,?,?,?,?)",
        (plan["id"], conversation["id"], plan["input_id"], encode(plan), stamp),
    )
    db.execute(
        "INSERT INTO analysis_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            conversation["id"],
            plan["id"],
            request_id,
            "awaiting_confirmation",
            encode(record),
            encode(snapshot),
            0.0,
            0.0,
            0,
            stamp,
            stamp,
        ),
    )
    add_message(
        db,
        conversation["id"],
        "user",
        text,
        metadata={"plan_id": plan["id"], "execution_mode": "offline_fixture"},
        request_id=request_id,
    )
    add_message(db, conversation["id"], "assistant", plan["summary"], metadata={"run_id": identifier})
    audit(
        db,
        "prepare_offline_graph_plan",
        identifier,
        {
            "graph_digest": config["sha256"],
            "prompt_sha256": plan["system_prompts"]["sha256"],
            "batch_round_id": round_id,
        },
    )
    return identifier
