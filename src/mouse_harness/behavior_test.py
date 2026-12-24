"""One explicitly authorized real-material run of the published behavior-only graph.

The graph and local operations are shared with the offline runtime. Only this entry
opens Vertex; the ordinary offline executor remains unable to run real snapshots.
"""

import copy
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from pydantic import ValidationError

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.errors import NodeError
from langgraph.types import Command
from langsmith import tracing_context

from . import analysis_worker as ledger
from .candidate_provider import VertexCandidateProvider, pricing_snapshot
from .config import data_root
from .conversation_store import (
    add_message,
    require_conversation,
    unresolved_scope,
    source_video_hash,
    overlapping_unknown_calls,
)
from .domain import DomainError
from .gcs_transport import TransportError
from .execution_policy import completion_driven, invoke_checkpointed
from .graph_runtime import Runtime, _build, _root, read_scope, save_scope
from .harness_session import StageSession
from .store import audit, connect, encode, now, uid
from .workflow_prompts import digest
from .vertex_protocol import prepare_vertex_replay
from . import stream_recovery
from .agent_faults import InteractionFailure, POLICY as FAULT_POLICY, FaultDecision, diagnostic_payload
from .agent_faults import EvidenceReadFailure, MetadataFaultDecision, PREPARATION_POLICY
from . import agent_repair
from .behavior_progress import ProgressConflict

VERSION = "langgraph_behavior_test_v1"
NOTICE = "真实素材受限测试：纯视频视觉识别，原始visual track_id未修复，结果待逐片人工审核。"


def register_prepared(directory, conversation_id, *, authorization_scope, budget_usd=None):
    root = Path(directory).resolve(strict=True)
    preview = json.loads((root / "plan.preview.json").read_text(encoding="utf-8"))
    plan, config = copy.deepcopy(preview["plan"]), preview["graph_config"]
    if plan.get("video_context_policy") == "shared_video_summary_v1":
        from .visual_prompt_profiles import BEHAVIORS

        if {b["content"]["behavior_id"] for b in plan["behaviors"]} != set(BEHAVIORS):
            raise DomainError("新版整片测试必须冻结全部八类行为，尚未派发。", "ALL_BEHAVIORS_REQUIRED")
    report = json.loads((root / "input_report.json").read_text(encoding="utf-8"))
    prepared = preview["prepared_evidence"]
    from .source_taxonomy import single_mouse_taxonomy

    prepared_tracks = json.loads(Path(prepared["tracks_file"]).read_text(encoding="utf-8"))
    class_preflight = (
        single_mouse_taxonomy(report["files"])
        if any("class_id" not in d for f in prepared_tracks for d in f["detections"])
        else None
    )
    actual_scope = {
        "input_id": plan["input_id"],
        "input_hashes": plan["input_hashes"],
        "range_seconds": [plan["source_start_seconds"], plan["source_end_seconds"]],
        "behavior_ids": sorted(b["content"]["behavior_id"] for b in plan["behaviors"]),
        "participant_counts": {
            b["content"]["behavior_id"]: b["content"]["participant_count"] for b in plan["behaviors"]
        },
        "max_generation_calls": plan["max_generation_calls"],
        "graph_sha256": config["sha256"],
        "provider_profile": plan["provider_profile"],
        "cloud_destination": {k: plan["cloud_settings"][k] for k in ("project_id", "bucket_name")},
        "budget_usd": budget_usd,
        "identity_policy": plan["identity_policy"],
        "analysis_basis": plan["analysis_basis"],
        "export_profile": plan["export_profile"],
        "evidence_sha256": prepared["sha256"],
        "prepared_tracks_sha256": prepared["tracks_sha256"],
    }
    duration_rules = {
        b["content"]["behavior_id"]: {
            "min_duration_s": b["content"]["min_duration_s"],
            "min_duration_operator": b["content"]["min_duration_operator"],
        }
        for b in plan["behaviors"]
        if b["content"].get("min_duration_s") is not None and "min_duration_operator" in b["content"]
    }
    if duration_rules:
        actual_scope["duration_rules"] = duration_rules
    for key in (
        "evidence_mode",
        "clip_overlap_policy",
        "export_set_id",
        "evidence_style",
        "json_access",
        "execution_policy",
        "video_context_policy",
        "delivery_policy",
        "category_count_policy",
        "participant_grounding_policy",
    ):
        if plan.get(key) is not None:
            actual_scope[key] = plan[key]
    if plan.get("evidence_mode") == "whole_video_v1":
        actual_scope.update(
            model_transport=plan["model_transport"], max_output_tokens=plan["max_output_tokens"]
        )
    acknowledged = plan.get("acknowledged_unknown_call")
    model_switch_acks = plan.get("acknowledged_unknown_calls", [])
    if acknowledged is not None and not isinstance(acknowledged, dict):
        raise DomainError("未知调用复测许可必须是范围绑定对象。", "UNKNOWN_RETEST_AUTHORIZATION_INVALID")
    if acknowledged:
        actual_scope["acknowledged_unknown_call"] = acknowledged
    if model_switch_acks:
        actual_scope["acknowledged_unknown_calls"] = model_switch_acks
    if (
        not isinstance(model_switch_acks, list)
        or any(not isinstance(item, dict) for item in model_switch_acks)
        or any(
            not isinstance(item.get("table"), str) or not isinstance(item.get("call_id"), str)
            for item in model_switch_acks
        )
        or acknowledged
        and model_switch_acks
    ):
        raise DomainError(
            "模型切换测试的未知请求说明须逐项绑定，不与旧单项许可混用。",
            "UNKNOWN_RETEST_AUTHORIZATION_INVALID",
        )
    cloud_reuse = prepared.get("cloud_reuse")
    if cloud_reuse:
        actual_scope["cloud_reuse"] = cloud_reuse
    if actual_scope != authorization_scope:
        raise DomainError(
            "准备计划与本次明确授权的范围、目标、调用数或费用策略不一致。", "BEHAVIOR_TEST_SCOPE_MISMATCH"
        )
    if (
        config["sha256"] != digest(config["content"])
        or plan["identity_policy"] != "preserve_visual_ids"
        or plan["analysis_basis"] != "video_pixels_only"
        or plan.get("execution_policy") != config["content"].get("execution_policy")
        or plan.get("video_context_policy") != config["content"].get("video_context_policy")
        or plan.get("delivery_policy") != config["content"].get("delivery_policy")
        or plan["provider_profile"]["model"] not in {"gemini-3.8-flash", "gemini-4-argon"}
        or len(plan["chunks"]) != 1
        or plan["end_frame"] - plan["start_frame"] != prepared["frames"]
        or [plan["chunks"][0]["start_frame"], plan["chunks"][0]["end_frame"]]
        != [plan["start_frame"], plan["end_frame"]]
        or [plan["chunks"][0]["core_start"], plan["chunks"][0]["core_end"]]
        != [plan["start_frame"], plan["end_frame"]]
        or plan["source_start_seconds"] != plan["start_frame"] / plan["fps"]
        or plan["source_end_seconds"] != plan["end_frame"] / plan["fps"]
        or (
            plan["max_generation_calls"] is not None
            if completion_driven(plan)
            else not 1 <= plan["max_generation_calls"] <= 6
        )
        or budget_usd is not None
        and not 0 < budget_usd <= 5
    ):
        raise DomainError("真实测试的冻结素材、图或调用范围不一致。", "BEHAVIOR_TEST_INVALID")
    if plan["provider_profile"]["model"] == "gemini-4-argon":
        from .graph_definition import prompt_pack

        if config["content"].get("model_prompting", {}).get("base_model") != "gemini-4-argon" or plan[
            "system_prompts"
        ] != prompt_pack(config["content"], config["revision"]):
            raise DomainError(
                "Argon路由与冻结的Argon完整提示词配置不一致，未登记或派发。", "MODEL_PROMPT_BINDING_INVALID"
            )
    if plan.get("evidence_mode") == "whole_video_v1" and (
        plan["start_frame"] != 0
        or plan["end_frame"] != report["frame_count"]
        or plan["provider_profile"]["media_processing"] != "AGENTIC"
        or plan.get("model_transport") != "stream_generate_content_v1"
        or plan.get("max_output_tokens") != 65536
        or plan.get("clip_overlap_policy") != "same_behavior_shared_id_v1"
    ):
        raise DomainError("整视频范围、动态浏览、流式传输或裁剪核验未完整绑定。", "WHOLE_VIDEO_SCOPE_INVALID")
    identifier = uid()
    plan.update(
        conversation_id=conversation_id,
        id=plan["id"] if acknowledged or model_switch_acks else uid(),
        summary=NOTICE,
    )
    snapshot = {
        "run_id": identifier,
        "conversation_id": conversation_id,
        "plan": plan,
        "input_report": report,
        "execution_mode": "vertex_ai",
        "execution_engine": "langgraph",
        "analysis_contract": VERSION,
        "workflow_version": VERSION,
        "graph_config": config["content"],
        "graph_config_revision": config["revision"],
        "graph_digest": config["sha256"],
        "budget_usd": budget_usd,
        "budget_policy": "unbounded_user_authorized" if budget_usd is None else "capped",
        "pricing": pricing_snapshot(plan["provider_profile"]["model"]),
        "cloud_settings": plan["cloud_settings"],
        "provider_profile": plan["provider_profile"],
        "prepared_evidence": prepared,
        "prepared_directory": str(root),
        "notice": NOTICE,
        "class_taxonomy_preflight": class_preflight,
        "authorized_scope": copy.deepcopy(authorization_scope),
    }
    snapshot["authorization_sha256"] = digest(snapshot)
    record = {
        "phase_label": "真实测试计划已冻结，等待本次范围与费用策略授权",
        "execution_mode": "vertex_ai",
        "execution_engine": "langgraph",
        "workflow_version": VERSION,
        "graph_config_revision": config["revision"],
        "graph_digest": config["sha256"],
        "budget_usd": budget_usd,
        "budget_policy": snapshot["budget_policy"],
        "provider_calls": 0,
        "actual_cloud_calls": 0,
        "graph_model_calls": 0,
        "coverage_seconds": 0,
        "requested_seconds": plan["source_end_seconds"] - plan["source_start_seconds"],
        "authorization_sha256": snapshot["authorization_sha256"],
        "result_status": "not_dispatched",
    }
    with connect() as db:
        conversation = require_conversation(db, conversation_id)
        if model_switch_acks:
            locks = overlapping_unknown_calls(db, plan)
            indexed = {(a.get("table"), a.get("call_id")): a for a in model_switch_acks}
            if (
                len(indexed) != len(model_switch_acks)
                or set(indexed) != {(lock["table"], lock["call_id"]) for lock in locks}
                or plan["provider_profile"]["model"] != "gemini-4-argon"
                or plan.get("video_context_policy") != "shared_video_summary_v1"
                or not completion_driven(plan)
                or budget_usd is not None
                or not re.fullmatch(r"[a-f0-9]{32}", plan["id"])
            ):
                raise DomainError(
                    "模型切换说明没有精确覆盖当前重叠未知请求。", "UNKNOWN_RETEST_AUTHORIZATION_INVALID"
                )
            for lock in locks:
                acknowledgement = indexed[(lock["table"], lock["call_id"])]
                prior = db.execute(
                    "SELECT state,snapshot FROM analysis_runs WHERE id=?", (lock["run_id"],)
                ).fetchone()
                prior_plan = json.loads(prior["snapshot"])["plan"]
                if not (
                    all(acknowledgement.get(key) == value for key, value in lock.items())
                    and prior["state"] == "outcome_unknown"
                    and prior_plan["provider_profile"]["model"] == "gemini-3.8-flash"
                    and acknowledgement.get("authorization_kind") == "independent_model_switch_v1"
                    and acknowledgement.get("new_plan_id") == plan["id"]
                    and acknowledgement.get("allowed_model") == plan["provider_profile"]["model"]
                    and acknowledgement.get("allowed_start_frame") == plan["start_frame"]
                    and acknowledgement.get("allowed_end_frame") == plan["end_frame"]
                    and acknowledgement.get("graph_sha256") == config["sha256"]
                    and acknowledgement.get("evidence_sha256") == prepared["sha256"]
                    and acknowledgement.get("old_request_not_resent") is True
                    and isinstance(acknowledgement.get("user_authorization"), str)
                    and acknowledgement["user_authorization"].strip()
                ):
                    raise DomainError(
                        "模型切换说明与原未知请求、来源或新计划不一致。",
                        "UNKNOWN_RETEST_AUTHORIZATION_INVALID",
                    )
            if db.execute("SELECT 1 FROM analysis_runs WHERE plan_id=?", (plan["id"],)).fetchone():
                raise DomainError("这份模型切换测试说明已使用，未重复创建。", "UNKNOWN_RETEST_APPROVAL_USED")
            audit(
                db,
                "authorize_independent_model_switch",
                identifier,
                {"acknowledgements": model_switch_acks, "old_calls_not_resent_or_settled": True},
            )
        if acknowledged:
            prior = db.execute(
                "SELECT a.*,r.state AS run_state,r.snapshot FROM harness_calls a JOIN analysis_runs r ON r.id=a.run_id WHERE a.id=?",
                (acknowledged.get("call_id"),),
            ).fetchone()
            detail = json.loads(prior["record"]) if prior else {}
            prior_plan = json.loads(prior["snapshot"])["plan"] if prior else {}
            if not (
                prior
                and prior["run_id"] == acknowledged.get("run_id")
                and prior["run_state"] == "outcome_unknown"
                and prior["state"] == "generation_dispatched"
                and prior["cost_usd"] is None
                and detail.get("dispatch_started") is True
                and not detail.get("usage_settled")
                and detail.get("request_sha256") == acknowledged.get("request_sha256")
                and source_video_hash(prior_plan)
                == source_video_hash(plan)
                == acknowledged.get("source_video_sha256")
                and re.fullmatch(r"[a-f0-9]{32}", plan["id"])
                and acknowledged.get("new_plan_id") == plan["id"]
                and all(
                    type(acknowledged.get(k)) is int for k in ("allowed_start_frame", "allowed_end_frame")
                )
                and acknowledged.get("allowed_start_frame", -1)
                <= plan["start_frame"]
                < plan["end_frame"]
                <= acknowledged.get("allowed_end_frame", -1)
                and acknowledged.get("provider_profile") == plan["provider_profile"]
                and (
                    (
                        plan.get("evidence_mode") == "whole_video_v1"
                        and acknowledged.get("authorization_kind") == "whole_video_agentic_v1"
                        and plan["provider_profile"]["media_processing"] == "AGENTIC"
                        and acknowledged.get("evidence_sha256") == prepared["sha256"]
                        and acknowledged.get("graph_sha256") == config["sha256"]
                        and acknowledged.get("model_transport")
                        == plan.get("model_transport")
                        == "stream_generate_content_v1"
                        and acknowledged.get("clip_overlap_policy")
                        == plan.get("clip_overlap_policy")
                        == "same_behavior_shared_id_v1"
                        and acknowledged.get("max_output_tokens") == plan.get("max_output_tokens") == 65536
                        and acknowledged.get("execution_policy") == plan.get("execution_policy")
                        and (
                            completion_driven(plan)
                            and acknowledged.get("per_plan_generation_cap")
                            is plan["max_generation_calls"]
                            is None
                            or not completion_driven(plan)
                            and acknowledged.get("per_plan_generation_cap")
                            == plan["max_generation_calls"]
                            == plan["workflow"]["limits"]["calls_per_chunk"]
                            == 4
                        )
                        and acknowledged.get("read_timeout_seconds")
                        == plan["workflow"]["limits"]["model_read_timeout_seconds"]
                        == 600
                        and acknowledged.get("allowed_start_frame") == plan["start_frame"] == 0
                        and acknowledged.get("allowed_end_frame")
                        == plan["end_frame"]
                        == report["frame_count"]
                    )
                    or (
                        plan.get("evidence_mode") is None
                        and plan["provider_profile"]["media_processing"] == "STATIC"
                        and acknowledged.get("sampling_fps")
                        == plan.get("sampling_fps")
                        == plan["preflight_sampling_fps"]
                        == 8
                        and acknowledged.get("per_plan_generation_cap")
                        == plan["max_generation_calls"]
                        == plan["workflow"]["limits"]["calls_per_chunk"]
                        == 3
                        and acknowledged.get("read_timeout_seconds")
                        == plan["workflow"]["limits"]["model_read_timeout_seconds"]
                        == 600
                    )
                )
                and acknowledged.get("budget_usd") is budget_usd is None
                and acknowledged.get("duplicate_charge_risk_accepted") is True
                and isinstance(acknowledged.get("user_authorization"), str)
                and acknowledged["user_authorization"].strip()
            ):
                raise DomainError(
                    "未知调用的独立复测许可与实际计划不一致。", "UNKNOWN_RETEST_AUTHORIZATION_INVALID"
                )
            if db.execute("SELECT 1 FROM analysis_runs WHERE plan_id=?", (plan["id"],)).fetchone():
                raise DomainError("这份独立复测许可已使用，未再创建运行。", "UNKNOWN_RETEST_APPROVAL_USED")
            audit(
                db,
                "acknowledge_independent_unknown_retest",
                identifier,
                {"acknowledgement": acknowledged, "old_call_not_settled_or_released": True},
            )
        if cloud_reuse:
            old_upload = db.execute(
                "SELECT a.record,r.snapshot FROM harness_calls a JOIN analysis_runs r ON r.id=a.run_id WHERE a.id=? AND a.run_id=? AND a.stage='evidence_upload'",
                (cloud_reuse["call_id"], cloud_reuse["run_id"]),
            ).fetchone()
            upload_record = json.loads(old_upload["record"]) if old_upload else {}
            upload_plan = json.loads(old_upload["snapshot"])["plan"] if old_upload else {}
            if not (
                old_upload
                and upload_record.get("upload_verified") is True
                and upload_record.get("file_uri") == cloud_reuse["uri"]
                and upload_record.get("evidence_sha256") == prepared["sha256"]
                and source_video_hash(upload_plan) == source_video_hash(plan)
                and upload_record["chunk"]["start_frame"] == plan["start_frame"]
                and upload_record["chunk"]["end_frame"] == plan["end_frame"]
            ):
                raise DomainError("复用证据未绑定同一来源、帧段和已核验上传。", "EVIDENCE_REUSE_INVALID")
        if conversation["input_id"] != plan["input_id"]:
            raise DomainError("会话素材与冻结计划不一致。", "BEHAVIOR_TEST_INVALID")
        if unresolved_scope(db, plan):
            raise DomainError("同素材范围仍有未知请求，未创建测试。", "RUN_UNKNOWN_SCOPE")
        db.execute(
            "INSERT INTO conversation_plans VALUES(?,?,?,?,?)",
            (plan["id"], conversation_id, plan["input_id"], encode(plan), now()),
        )
        db.execute(
            "INSERT INTO analysis_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifier,
                conversation_id,
                plan["id"],
                uid(),
                "awaiting_confirmation",
                encode(record),
                encode(snapshot),
                0,
                0,
                0,
                now(),
                now(),
            ),
        )
        add_message(
            db,
            conversation_id,
            "assistant",
            f"{plan['source_start_seconds']:.3f}–{plan['source_end_seconds']:.3f}秒行为计划已冻结；"
            + (
                "不修ID、按检索与精查完成条件续接，不设固定生成次数，输出后等待人工审核。"
                if completion_driven(plan)
                else f"不修ID、最多{plan['max_generation_calls']}次生成，输出后等待人工审核。"
            ),
            metadata={"run_id": identifier},
        )
    (root / "frozen-test.json").write_text(encode(snapshot), encoding="utf-8")
    return {"run_id": identifier, "authorization_sha256": snapshot["authorization_sha256"]}


def enqueue_autonomous(conversation_id, prepared, authorization):
    from .autonomous_agent import enqueue

    return enqueue(conversation_id, prepared, authorization)


def snapshot_for_test(run_id):
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise DomainError("真实测试不存在。", "NOT_FOUND", 404)
    snapshot = json.loads(row["snapshot"])
    if (
        snapshot.get("analysis_contract") != VERSION
        or snapshot.get("execution_mode") != "vertex_ai"
        or snapshot.get("run_id") != run_id
        or digest({k: v for k, v in snapshot.items() if k != "authorization_sha256"})
        != snapshot.get("authorization_sha256")
        or digest(snapshot["graph_config"]) != snapshot["graph_digest"]
    ):
        raise DomainError("真实测试快照或授权摘要不一致。", "BEHAVIOR_TEST_INVALID")
    return snapshot


class RealBehaviorRuntime(Runtime):
    def __init__(
        self,
        snapshot,
        provider,
        *,
        recover_known_http=False,
        repair_invalid_refinement=False,
        repair_invalid_detection=False,
        resumed_upload_id=None,
        source_media_cache=None,
    ):
        super().__init__(snapshot, provider, source_media_cache=source_media_cache)
        self.session = StageSession(snapshot, provider)
        self.recover_known_http = recover_known_http
        self.repair_invalid_refinement = repair_invalid_refinement
        self.repair_invalid_detection = repair_invalid_detection
        self.resumed_upload_id = resumed_upload_id
        with connect() as db:
            self.session.calls = db.execute(
                "SELECT count(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (self.run_id,),
            ).fetchone()[0]
            run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (self.run_id,)).fetchone()
            self.stream_recovery = stream_recovery.active_authorization(db, run)
            self.known_http_recovery = (
                json.loads(run["record"]).get("active_known_http_recovery")
                if recover_known_http and completion_driven(self.plan)
                else None
            )
            self.preflight_recovery = json.loads(run["record"]).get("active_model_preflight_recovery")
        if isinstance(provider, VertexCandidateProvider):
            provider.client.event_hooks["response"].append(self.capture_error)

    def capture_error(self, response):
        if response.status_code < 400 or response.request.url.host != "aiplatform.googleapis.com":
            return
        text = response.read().decode("utf-8", errors="replace")[:16384]
        authorization = response.request.headers.get("Authorization", "")
        if authorization:
            text = text.replace(authorization, "[redacted]").replace(
                authorization.split(" ", 1)[-1], "[redacted]"
            )
        path = self.session.root / (self.session.current_attempt or "preflight") / "provider-error.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            encode(
                {
                    "http_status": response.status_code,
                    "endpoint": response.request.url.path.rsplit(":", 1)[-1],
                    "response_text_redacted": text,
                    **(
                        {"retry_after": response.headers["Retry-After"][:128]}
                        if "Retry-After" in response.headers
                        else {}
                    ),
                }
            ),
            encoding="utf-8",
        )

    def confirm(self, state):
        with connect() as db:
            record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (self.run_id,)).fetchone()[0]
            )
        if record.get("authorized_plan_sha256") != self.snapshot["authorization_sha256"]:
            raise DomainError("尚未授权此冻结真实计划。", "BEHAVIOR_TEST_CONFIRM_REQUIRED")
        return state

    def check_answer(self, answer):
        if (
            not isinstance(answer, dict)
            or answer.get("confirm_real_review") is not True
            or answer.get("graph_digest") != self.snapshot["graph_digest"]
        ):
            raise DomainError("人工复核与冻结真实流程不匹配。", "GRAPH_CONFIRM_INVALID")
        if ledger.cancelled(self.run_id):
            raise DomainError("任务已停止。", "RUN_CANCELLED")

    def evidence(self, chunk, suffix):
        receipt = _root(self.run_id) / "media" / suffix / "evidence-receipt.json"
        if receipt.exists():
            result = json.loads(receipt.read_text(encoding="utf-8"))
            if ledger.sha(result["video"]) != result["evidence"]["sha256"]:
                raise DomainError("真实证据文件已改变。", "GRAPH_STATE_INVALID")
            return result
        if self.provider is None:
            raise DomainError("本地续接不允许新上传或付费调用。", "BEHAVIOR_TEST_DISPATCH_REQUIRED")
        prepared = self.snapshot.get("prepared_evidence")
        if prepared and chunk == self.plan["chunks"][0]:
            video = Path(prepared["video"])
            if (
                ledger.sha(video) != prepared["sha256"]
                or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
            ):
                raise DomainError("准备证据已改变，未复用云端视频。", "INPUT_CHANGED")
            cached_tracks = json.loads(Path(prepared["tracks_file"]).read_text(encoding="utf-8"))
            tracks = (
                cached_tracks["tracks"]
                if prepared.get("tracks_format") == "evidence_receipt_v1"
                else cached_tracks
            )
            pose = prepared["pose"]
        else:
            video, tracks, pose = ledger.prepare_evidence(
                self.snapshot, chunk, uid(), source_media_cache=self.source_media_cache
            )
        reuse = prepared.get("cloud_reuse") if prepared and chunk == self.plan["chunks"][0] else None
        upload_id = self.resumed_upload_id or self.session.create_call(
            chunk, "evidence_reuse" if reuse else "evidence_upload"
        )
        if reuse:
            self.session.current_attempt, self.session.dispatched = upload_id, False
            try:
                verified = self.provider.verify_existing_upload(video, reuse["uri"])
            except TransportError as exc:
                if self.plan.get("preparation_fault_policy") != PREPARATION_POLICY:
                    raise
                context = exc.request_context or {}
                if context.get("method") != "GET" or context.get("host") not in {
                    "storage.googleapis.com",
                    "cloudresourcemanager.googleapis.com",
                }:
                    raise
                failure = {
                    "origin": "gcs_metadata",
                    "interaction_id": None,
                    "status": "metadata_read_failed",
                    "call_id": upload_id,
                    "request_sha256": None,
                    "response_sha256": None,
                    "billing_state": "not_dispatched",
                    "errors": [
                        {
                            "code": exc.state,
                            "message": f"接口{context.get('operation')}；异常{exc.cause_type or exc.state}；HTTP {exc.http_status or '未收到'}",
                        }
                    ],
                }
                self.session.update(
                    upload_id,
                    "metadata_read_failed",
                    metadata_failure=failure,
                    transport_failure={
                        "state": exc.state,
                        "http_status": exc.http_status,
                        "cause_type": exc.cause_type,
                        "request_context": exc.request_context,
                    },
                )
                with connect() as db:
                    saved = json.loads(
                        db.execute("SELECT record FROM harness_calls WHERE id=?", (upload_id,)).fetchone()[0]
                    )
                if not saved.get("provider_failure"):
                    self.session.update(upload_id, "metadata_read_failed", provider_failure=failure)
                raise EvidenceReadFailure(failure, chunk) from None
            uri = reuse["uri"]
            self.session.update(
                upload_id,
                "evidence_ready",
                file_uri=uri,
                upload_verified=True,
                evidence_sha256=prepared["sha256"],
                reused_from=reuse,
                object_verification=verified,
                new_upload_dispatched=False,
            )
        else:
            uri = self.session.upload(video, upload_id)
            self.session.update(upload_id, "evidence_ready")
        result = {
            "video": str(video),
            "tracks": tracks,
            "pose": pose,
            "evidence": {
                "id": "evidence-" + upload_id,
                "uri": uri,
                "sha256": prepared["sha256"]
                if prepared and chunk == self.plan["chunks"][0]
                else ledger.sha(video),
                "source_frame_start": chunk["start_frame"],
                "source_frame_end": chunk["end_frame"],
                "source_video_sha256": self.plan["source_video_sha256"],
                "source_to_video_frame_offset": chunk["start_frame"],
                "view": "full_frame_original_pixels_no_overlay"
                if self.plan.get("evidence_style") == "original_pixels"
                else "full_frame_original_visual_ids_overlay_unverified",
            },
        }
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(encode(result), encoding="utf-8")
        return result

    def prepare(self, state):
        retry = state.get("preparation_retry_for")
        diagnosis = read_scope(state).get("agent_diagnosis") if retry else None
        if retry:
            self.resumed_upload_id = retry
        result = super().prepare(state)
        self.resumed_upload_id = None
        if retry:
            diagnosis = {**diagnosis, "recovery_status": "succeeded", "requires_user_action": False}
            ledger.update_run(self.run_id, agent_diagnosis=diagnosis, error_type=None, error_message=None)
        return {**result, "preparation_retry_for": None}

    def one_call(self, data, state, node, stage, operation):
        replacement = None
        known_replay = False
        if self.repair_invalid_refinement and stage == "event_refine":
            operation += ":refinement-contract-recovery-v1"
        if self.repair_invalid_detection and stage == "behavior_detect":
            operation += ":detection-grounding-recovery-v1"
        with connect() as db:
            if self.stream_recovery and operation == self.stream_recovery["base_operation_key"]:
                original = db.execute(
                    "SELECT * FROM graph_calls WHERE id=? AND run_id=?",
                    (self.stream_recovery["target_graph_call_id"], self.run_id),
                ).fetchone()
                if (
                    original is None
                    or digest(dict(original)) != self.stream_recovery["target_graph_call_sha256"]
                ):
                    raise DomainError("原未知图回执改变，未重发。", "STREAM_RECOVERY_INVALID")
                replacement = json.loads(original["record"])
                operation = (
                    self.stream_recovery["operation_key"] + ":stream-recovery:" + digest(self.stream_recovery)
                )
            if self.known_http_recovery and operation == self.known_http_recovery["base_operation_key"]:
                operation = self.known_http_recovery["operation_key"]
                if self.known_http_recovery.get("http_status", 400) == 429:
                    original = db.execute(
                        "SELECT record FROM graph_calls WHERE id=? AND run_id=?",
                        (self.known_http_recovery["graph_call_id"], self.run_id),
                    ).fetchone()
                    if original is None:
                        raise DomainError("已知429缺少原图请求，不派发。", "GRAPH_STATE_INVALID")
                    replacement, known_replay = json.loads(original["record"]), True
            row = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? AND operation_key=?", (self.run_id, operation)
            ).fetchone()
            if row and self.recover_known_http and not self.known_http_recovery:
                prior = json.loads(row["record"])
                paid = db.execute(
                    "SELECT state,record,cost_usd FROM harness_calls WHERE id=?", (prior["paid_call_id"],)
                ).fetchone()
                if (
                    paid["state"] == "failed_http_response"
                    and json.loads(paid["record"]).get("generation_http_status") == 400
                    and paid["cost_usd"] == 0
                ):
                    operation += ":known-http400-recovery-v1"
                    row = db.execute(
                        "SELECT * FROM graph_calls WHERE run_id=? AND operation_key=?",
                        (self.run_id, operation),
                    ).fetchone()
        resume_pre_dispatch = False
        if row:
            record, identifier = json.loads(row["record"]), row["id"]
            response = Path(record["response_file"])
            if digest(record["payload"]) != record["request_sha256"]:
                raise DomainError("已保存真实调用内容改变。", "GRAPH_STATE_INVALID")
            if response.exists():
                body = json.loads(response.read_text(encoding="utf-8"))
                if digest(body) != record["response_sha256"]:
                    raise DomainError("已保存真实调用内容改变。", "GRAPH_STATE_INVALID")
                if record.get("reconciled_response_file"):
                    body = json.loads(Path(record["reconciled_response_file"]).read_text(encoding="utf-8"))
                    if digest(body) != record["reconciled_response_sha256"]:
                        raise DomainError("核回的原任务响应改变。", "GRAPH_STATE_INVALID")
                    return (
                        body,
                        record["context"],
                        record["reconciled_source"],
                        {k: v for k, v in record["payload"].items() if k != "sdk_runtime_options"},
                    )
                if record.get("provider_failure"):
                    raise InteractionFailure(record["provider_failure"], body, record["source"])
                return (
                    body,
                    record["context"],
                    record["source"],
                    {k: v for k, v in record["payload"].items() if k != "sdk_runtime_options"},
                )
            with connect() as db:
                paid = db.execute(
                    "SELECT * FROM harness_calls WHERE id=?", (record["paid_call_id"],)
                ).fetchone()
            if not (
                self.preflight_recovery
                and self.preflight_recovery["graph_call_id"] == identifier
                and self.preflight_recovery["request_sha256"] == record["request_sha256"]
                and row["state"] == "failed_before_or_known_dispatch"
                and paid["state"] in {"preparing", "token_counted"}
                and not json.loads(paid["record"]).get("dispatch_started")
                and paid["reserved_usd"] == 0
            ):
                raise DomainError("已开始的真实请求缺少完整图回执，不重发。", "GRAPH_OUTCOME_UNKNOWN")
            resume_pre_dispatch = True
            payload, context = copy.deepcopy(record["payload"]), copy.deepcopy(record["context"])
            paid_id, projection = record["paid_call_id"], record.get("native_history_projection")
            record.setdefault("preflight_resumptions", []).append(self.preflight_recovery)
            with connect() as db:
                db.execute(
                    "UPDATE graph_calls SET state='started',record=? WHERE id=?", (encode(record), identifier)
                )
        if self.provider is None:
            raise DomainError("本地审核续接不派发新生成。", "BEHAVIOR_TEST_DISPATCH_REQUIRED")
        if not resume_pre_dispatch:
            continuation = data["continuations"].get(node)
            if replacement:
                payload, context = (
                    copy.deepcopy(replacement["payload"]),
                    copy.deepcopy(replacement["context"]),
                )
            elif continuation:
                payload, context = continuation["payload"], continuation["context"]
            else:
                payload, context = self.stage_payload(data, node, stage)
                if self.repair_invalid_refinement and stage == "event_refine":
                    facts = json.loads(payload["contents"][-1]["parts"][-1]["text"])
                    facts["application_context"]["refinement_validation_feedback"] = {
                        "error_code": "MODEL_GROUNDING_INVALID",
                        "field": "event.visual_track_ids",
                        "reason": "上一份精查更改了原候选参与者集合，已拒绝；候选不是已确认真值。",
                        "immutable_candidate_participants": [
                            {
                                "candidate_id": c["candidate_id"],
                                "behavior_id": c["event"]["behavior_id"],
                                "visual_track_ids": c["event"]["visual_track_ids"],
                            }
                            for c in data["local_candidates"]
                        ],
                    }
                    payload["contents"][-1]["parts"][-1]["text"] = encode(facts)
                    payload["systemInstruction"]["parts"][0]["text"] += (
                        "\n【精查契约纠正】逐项核对本次refinement_validation_feedback中的原候选集合；kept事件只能保持该集合，不能加删或替换ID。若视觉无法支持原集合，返回unresolved或rejected并说明，不强行保留。无需重写原始轨迹，不修ID。"
                    )
                if self.repair_invalid_detection and stage == "behavior_detect":
                    facts = json.loads(payload["contents"][-1]["parts"][-1]["text"])
                    facts["application_context"]["candidate_validation_feedback"] = {
                        "error_code": "MODEL_GROUNDING_INVALID",
                        "field": "candidates.visual_track_ids",
                        "reason": "上一份候选引用了对应时间段不存在或重复的视觉ID，已被整体拒绝。",
                        "prior_output_is_rejected": True,
                        "remaining_generation_calls": None
                        if completion_driven(self.plan)
                        else self.plan["max_generation_calls"] - self.session.calls,
                    }
                    payload["contents"][-1]["parts"][-1]["text"] = encode(facts)
                    if self.plan.get("participant_grounding_policy") == "grounded_participants_v1":
                        payload["systemInstruction"]["parts"][0]["text"] += (
                            "\n【发现输出纠正】本次视频为原像素画面，无ID叠字；请调用read_tracks_at_times或read_source_metadata查询真实轨迹并进行视觉关联。"
                            "严禁使用数值分类器替代视觉行为判断。未确认或无法查证对应ID时如实标记unresolved并保留未决，不编造ID也不强行填满所有检出小鼠。"
                        )
                    else:
                        payload["systemInstruction"]["parts"][0]["text"] += (
                            "\n【发现输出纠正】仅重新观察本次原视频证据并报告行为，不修复或猜测身份。"
                            "只填写在该行为时段叠字中清楚读出的visual_track_ids；读不清或无法持续对应时必须返回空数组并设participants_complete=false。"
                            "原始轨迹数值仍未提供，不能以此推断行为。可见参与数量仍须满足行为定义。"
                            "本窗还须保留一次精查生成，请直接依据已有视频返回resolved或unresolved，不另索取素材来凑结果。"
                        )
            if known_replay:
                projection = replacement.get("native_history_projection")
                if (
                    digest(payload) != self.known_http_recovery["request_sha256"]
                    or digest(context) != self.known_http_recovery["context_sha256"]
                ):
                    raise DomainError("已知429的原请求或上下文已改变，未派发。", "GRAPH_STATE_INVALID")
            else:
                if self.plan.get("agent_runtime") == "google_sdk_interactions_v1":
                    projection = None
                else:
                    payload, projection = prepare_vertex_replay(payload, self.snapshot["provider_profile"])
            if (
                not known_replay
                and projection
                and projection["policy"] == "vertex_argon_unsigned_tool_fresh_session_v1"
            ):
                context = copy.deepcopy(context)
                context["provider_context_recovery"] = json.loads(
                    payload["contents"][-1]["parts"][-1]["text"]
                )["application_context"]["provider_context_recovery"]
            if (
                replacement
                and not known_replay
                and (
                    digest(payload) != self.stream_recovery["request_sha256"]
                    or digest(context) != self.stream_recovery["context_sha256"]
                )
            ):
                raise DomainError("另行授权的请求内容改变，未派发。", "STREAM_RECOVERY_INVALID")
            if stage != "fault_diagnose" and data.get("sdk_recovery_options"):
                payload = copy.deepcopy(payload)
                payload["sdk_runtime_options"] = data["sdk_recovery_options"]
            elif state.get("provider_retry_for") and node == state.get("fault_caller"):
                payload = copy.deepcopy(payload)
                payload["sdk_runtime_options"] = {"background": False}
            recovery_sha = digest(self.stream_recovery) if self.stream_recovery else None
            paid_id = self.session.create_call(
                data["chunk"],
                stage,
                stream_recovery_sha256=recovery_sha,
                diagnostic_for_call_id=data["provider_failure"]["call_id"]
                if stage == "fault_diagnose"
                else None,
            )
            identifier = uid()
            response = _root(self.run_id) / "calls" / identifier / "response.json"
            response.parent.mkdir(parents=True)
            record = {
                "stage": stage,
                "input_scope_ref": state["scope_ref"],
                "payload": payload,
                "context": context,
                "request_sha256": digest(payload),
                "rendered_system_sha256": digest(payload["systemInstruction"]),
                "response_file": str(response),
                "paid_call_id": paid_id,
                "execution_mode": "vertex_ai",
                **(
                    {
                        f"recovered_known_http{self.known_http_recovery.get('http_status', 400)}_paid_call_id": self.known_http_recovery[
                            "paid_call_id"
                        ]
                    }
                    if self.known_http_recovery and operation == self.known_http_recovery["operation_key"]
                    else {}
                ),
                "native_context_policy": self.plan.get("video_context_policy")
                or ("same_stage_native_continuation" if continuation else "fresh_stage_v1"),
                **({"native_history_projection": projection} if projection else {}),
                **(
                    {"native_history_source_scope_ref": state["scope_ref"], "native_state_preserved": False}
                    if context.get("provider_context_recovery")
                    else {}
                ),
                **({"stream_recovery_authorization_sha256": recovery_sha} if recovery_sha else {}),
                **(
                    {"replaces_unknown_graph_call_id": self.stream_recovery["target_graph_call_id"]}
                    if replacement and not known_replay
                    else {}
                ),
            }
            with connect() as db:
                db.execute(
                    "INSERT INTO graph_calls VALUES(?,?,?,'started',?,?)",
                    (identifier, self.run_id, operation, encode(record), now()),
                )
        try:
            body, source = self.session._dispatch(
                copy.deepcopy(payload), paid_id, stage, context, resume_pre_dispatch=resume_pre_dispatch
            )
        except InteractionFailure as exc:
            body, source = exc.body, {**exc.source, "paid_call_id": paid_id, "call_id": identifier}
            response.write_text(encode(body), encoding="utf-8")
            record.update(
                response_sha256=digest(body),
                source=source,
                cloud_dispatched=True,
                provider_failure=exc.failure,
            )
            with connect() as db:
                db.execute(
                    "UPDATE graph_calls SET state='provider_failed',record=? WHERE id=?",
                    (encode(record), identifier),
                )
            if stage != "fault_diagnose":
                ledger.update_run(
                    self.run_id, provider_failure=exc.failure, error_type=exc.code, error_message=exc.message
                )
            raise
        except Exception:
            with connect() as db:
                db.execute(
                    "UPDATE graph_calls SET state=? WHERE id=?",
                    (
                        "outcome_unknown" if self.session.dispatched else "failed_before_or_known_dispatch",
                        identifier,
                    ),
                )
            raise
        source.update(paid_call_id=paid_id, call_id=identifier)
        if recovery := context.get("provider_context_recovery"):
            source["native_context_recovery"] = {
                "policy": recovery["policy"],
                "native_state_preserved": False,
                "recovery_count": recovery["recovery_count"],
                "recovery_facts_sha256": digest(recovery),
                "raw_history_scope_ref": state["scope_ref"],
                **({"projection_receipt_sha256": digest(projection)} if projection else {}),
            }
        response.write_text(encode(body), encoding="utf-8")
        record.update(response_sha256=digest(body), source=source, cloud_dispatched=True)
        with connect() as db:
            db.execute(
                "UPDATE graph_calls SET state='response_saved',record=? WHERE id=?",
                (encode(record), identifier),
            )
            calls = db.execute(
                "SELECT count(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (self.run_id,),
            ).fetchone()[0]
            cost = db.execute("SELECT cost_usd FROM analysis_runs WHERE id=?", (self.run_id,)).fetchone()[0]
        ledger.update_run(
            self.run_id,
            graph_model_calls=calls,
            provider_calls=calls,
            actual_cloud_calls=calls,
            estimated_cost_usd=cost,
        )
        # Transport overrides describe this paid attempt, not the next tool/page turn.
        return body, context, source, {k: v for k, v in payload.items() if k != "sdk_runtime_options"}

    def stage_payload(self, data, node, stage, *, check_size=True):
        if stage == "fault_diagnose":
            return diagnostic_payload(self.plan, data)
        payload, context = super().stage_payload(data, node, stage, check_size=check_size)
        if stage == "export_files" and data.get("output_audit_failure"):
            payload = copy.deepcopy(payload)
            feedback = data["output_audit_failure"]
            context = {**context, "output_audit_failure": feedback}
            payload["contents"][-1]["parts"].append({"text": encode({"output_audit_failure": feedback})})
        return payload, context

    def handle_failure(self, state, error: NodeError):
        """LangGraph's declarative error branch; no outside recovery loop."""
        exc = error.error
        if isinstance(exc, EvidenceReadFailure):
            with connect() as db:
                db.execute(
                    "UPDATE graph_steps SET status='failed_handled' WHERE run_id=? AND node=? AND status='started'",
                    (self.run_id, error.node),
                )
            if state.get("preparation_retry_for"):
                data = read_scope(state)
                diagnosis = {
                    **data["agent_diagnosis"],
                    "recovery_status": "failed",
                    "recovery_error": exc.failure["errors"][0]["message"],
                    "requires_user_action": True,
                }
                report = {"diagnosis": diagnosis["diagnosis"], "source": diagnosis["source"]}
                data.update(agent_diagnosis=diagnosis, model_failure_report=report)
                ledger.update_run(self.run_id, agent_diagnosis=diagnosis, model_failure_report=report)
                return Command(
                    update={"scope_ref": save_scope(state, data), "agent_stopped": True}, goto="__end__"
                )
            data = {
                "chunk": exc.chunk,
                "tracks": [],
                "pose": {},
                "evidences": [],
                "units": [],
                "events": [],
                "coverage": [],
                "continuations": {},
                "provider_failure": exc.failure,
                "fault_context": {
                    "input_revision": digest(self.plan["input_hashes"]),
                    "evidence_revision": 0,
                },
                "fault_allowed_actions": ["stop"],
                "fault_graph_call_id": None,
            }
            # Only transient reads can be retried; permission/configuration failures stay stopped.
            with connect() as db:
                detail = json.loads(
                    db.execute(
                        "SELECT record FROM harness_calls WHERE id=?", (exc.failure["call_id"],)
                    ).fetchone()[0]
                )
            transport = detail.get("transport_failure", {})
            if transport.get("http_status") in {None, 408, 500, 502, 503, 504}:
                data["fault_allowed_actions"].append("retry_evidence_verification")
            data["agent_diagnosis"] = {"state": "pending", "model": self.plan["provider_profile"]["model"]}
            ledger.update_run(
                self.run_id,
                provider_failure=exc.failure,
                agent_diagnosis=data["agent_diagnosis"],
                error_type=exc.code,
                error_message=exc.message,
            )
            return Command(
                update={
                    "scope_ref": save_scope(state, data),
                    "fault_call_id": exc.failure["call_id"],
                    "fault_caller": error.node,
                    "provider_retry_for": None,
                },
                goto="__failure_diagnose",
            )
        if not isinstance(exc, InteractionFailure):
            raise exc
        data = read_scope(state)
        with connect() as db:
            row = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? AND json_extract(record,'$.paid_call_id')=?",
                (self.run_id, exc.failure["call_id"]),
            ).fetchone()
        call = json.loads(row["record"])
        with connect() as db:
            db.execute(
                "UPDATE graph_steps SET status='failed_handled' WHERE run_id=? AND operation_key=?",
                (self.run_id, row["operation_key"]),
            )
        data.update(
            provider_failure=exc.failure,
            fault_context=call["context"],
            fault_graph_call_id=row["id"],
            fault_allowed_actions=["stop"],
            fault_round=0,
            fault_inspections=[],
        )
        if exc.failure["interaction_id"]:
            data["fault_allowed_actions"].append("poll_known_interaction")
        if (
            exc.failure["status"] == "failed"
            and exc.failure["billing_state"] == "known"
            and call["payload"].get("sdk_runtime_options", {}).get("background", True)
        ):
            data["fault_allowed_actions"].append("retry_foreground")
        if agent_repair.recovery_allowed(self.plan, exc.failure):
            attempted = data.get("protocol_repairs", {}).get(error.node, [])
            options = data.get("sdk_recovery_options", {})
            if "retry_foreground" not in attempted and options.get("background", True):
                data["fault_allowed_actions"].append("retry_foreground")
            if "retry_without_schema" not in attempted and options.get("output_mode") != "json_text":
                data["fault_allowed_actions"].append("retry_without_schema")
            from .agent_faults import JSON_TOOL_PROTOCOL

            if (
                "retry_tool_json_envelope" not in attempted
                and options.get("tool_result_encoding") != "json_envelope"
                and self.plan.get("sdk_protocol") != JSON_TOOL_PROTOCOL
            ):
                data["fault_allowed_actions"].append("retry_tool_json_envelope")
            data["fault_allowed_actions"] = list(dict.fromkeys(data["fault_allowed_actions"]))
        data["agent_diagnosis"] = {"state": "pending", "model": self.plan["provider_profile"]["model"]}
        ledger.update_run(self.run_id, agent_diagnosis=data["agent_diagnosis"])
        return Command(
            update={
                "scope_ref": save_scope(state, data),
                "fault_call_id": exc.failure["call_id"],
                "fault_caller": error.node,
                "provider_retry_for": None,
                "fault_round": 0,
                "fault_tool_pending": False,
            },
            goto="__failure_diagnose",
        )

    def diagnose_failure(self, state):
        data = read_scope(state)
        pending = {"state": "running", "model": self.plan["provider_profile"]["model"]}
        ledger.update_run(self.run_id, agent_diagnosis=pending)
        try:
            body, _, source, _ = self.one_call(
                data,
                state,
                "__failure_diagnose",
                "fault_diagnose",
                "fault:"
                + state["fault_call_id"]
                + ":diagnose"
                + (":" + str(data["fault_round"]) if data.get("fault_round") else ""),
            )
            parts = body["candidates"][0]["content"]["parts"]
            if agent_repair.enabled(self.plan, data["provider_failure"]):
                calls = [p["functionCall"] for p in parts if "functionCall" in p]
                if calls:
                    if data["fault_round"] >= 3:
                        raise DomainError(
                            "本故障的检查已完成，模型未返回恢复决定。", "DIAGNOSTIC_INSPECTIONS_EXHAUSTED"
                        )
                    for call in calls:
                        previous = {r["tool"] for r in data["fault_inspections"]}
                        if call["name"] in previous:
                            raise DomainError("Gemini重复请求已完成的故障检查。", "DIAGNOSTIC_TOOL_REPEATED")
                        result_path = (
                            _root(self.run_id)
                            / "fault-actions"
                            / state["fault_call_id"]
                            / (call["name"] + ".json")
                        )
                        if call["name"] not in agent_repair.TOOL_DESCRIPTIONS or call["args"]:
                            raise DomainError("未声明的故障检查工具。", "DIAGNOSTIC_TOOL_INVALID")
                        if result_path.is_file():
                            result = json.loads(result_path.read_text(encoding="utf-8"))
                        else:
                            try:
                                result = agent_repair.inspect_tool(
                                    call["name"],
                                    call["args"],
                                    run_id=self.run_id,
                                    failure=data["provider_failure"],
                                    provider=self.provider,
                                )
                            except (OSError, TransportError) as exc:
                                result = {"inspection_error": getattr(exc, "state", type(exc).__name__)}
                            result_path.parent.mkdir(parents=True, exist_ok=True)
                            result_path.write_text(encode(result), encoding="utf-8")
                        data["fault_inspections"].append(
                            {"tool": call["name"], "result": result, "source": source}
                        )
                    data["fault_round"] += 1
                    ledger.update_run(
                        self.run_id,
                        agent_diagnosis={
                            **pending,
                            "inspection_tools": [r["tool"] for r in data["fault_inspections"]],
                        },
                    )
                    return {
                        **state,
                        "scope_ref": save_scope(state, data),
                        "fault_round": data["fault_round"],
                        "fault_tool_pending": True,
                    }
            text = "".join(p.get("text", "") for p in parts)
            decision = (
                MetadataFaultDecision
                if data["provider_failure"]["origin"] == "gcs_metadata"
                else agent_repair.RepairDecision
                if agent_repair.enabled(self.plan)
                else FaultDecision
            ).model_validate_json(text)
            if decision.action not in data["fault_allowed_actions"]:
                raise DomainError("Gemini选择了本故障未获准的动作，未执行。", "DIAGNOSTIC_ACTION_BLOCKED")
            data["agent_diagnosis"] = {
                **pending,
                "state": "completed",
                **decision.model_dump(),
                "source": source,
                "requires_user_action": decision.action == "stop",
            }
        except (DomainError, TransportError, ValidationError) as exc:
            if isinstance(exc, TransportError) and not self.session.dispatched:
                # A count failure has not run the diagnostic model. Keep this
                # LangGraph node pending so the existing preflight path can resume it.
                ledger.update_run(
                    self.run_id,
                    agent_diagnosis={
                        **pending,
                        "state": "preflight_pending",
                        "error": exc.state,
                        "cause_type": exc.cause_type,
                    },
                )
                raise
            data["agent_diagnosis"] = {
                **pending,
                "state": "failed",
                "requires_user_action": True,
                "error": getattr(exc, "code", type(exc).__name__),
            }
            ledger.update_run(self.run_id, agent_diagnosis=data["agent_diagnosis"])
            return {**state, "scope_ref": save_scope(state, data), "agent_stopped": True}
        ledger.update_run(self.run_id, agent_diagnosis=data["agent_diagnosis"])
        return {**state, "scope_ref": save_scope(state, data), "fault_tool_pending": False}

    def recover_failure(self, state):
        data = read_scope(state)
        diagnosis, failure = data["agent_diagnosis"], data["provider_failure"]
        if agent_repair.enabled(self.plan, failure) and diagnosis["action"] in {
            "retry_foreground",
            "retry_without_schema",
            "retry_tool_json_envelope",
        }:
            if not agent_repair.recovery_allowed(self.plan, failure):
                raise DomainError("本失败未授权新的协议恢复。", "DIAGNOSTIC_ACTION_BLOCKED")
            attempted = data.setdefault("protocol_repairs", {}).setdefault(state["fault_caller"], [])
            if diagnosis["action"] in attempted:
                raise DomainError("相同协议恢复已经执行，不重复生成。", "DIAGNOSTIC_ACTION_BLOCKED")
            attempted.append(diagnosis["action"])
            data["sdk_recovery_options"] = {
                **data.get("sdk_recovery_options", {}),
                **(
                    {"tool_result_encoding": "json_envelope"}
                    if diagnosis["action"] == "retry_tool_json_envelope"
                    else {"background": False}
                ),
                **({"output_mode": "json_text"} if diagnosis["action"] == "retry_without_schema" else {}),
            }
            with connect() as db:
                run_record = json.loads(
                    db.execute("SELECT record FROM analysis_runs WHERE id=?", (self.run_id,)).fetchone()[0]
                )
            accepted = run_record.get("model_accepted_terminal_failures", {})
            accepted[failure["call_id"]] = {
                "failure_sha256": digest(failure),
                "source": diagnosis["source"],
                "action": diagnosis["action"],
            }
            ledger.update_run(self.run_id, model_accepted_terminal_failures=accepted)
            return {**state, "provider_retry_for": failure["call_id"], "scope_ref": save_scope(state, data)}
        if diagnosis["action"] == "retry_evidence_verification":
            if (
                self.plan.get("preparation_fault_policy") != PREPARATION_POLICY
                or failure["origin"] != "gcs_metadata"
            ):
                raise DomainError("此故障不能重读素材。", "DIAGNOSTIC_ACTION_BLOCKED")
            return {**state, "preparation_retry_for": failure["call_id"]}
        if diagnosis["action"] == "retry_foreground":
            with connect() as db:
                paid = db.execute(
                    "SELECT cost_usd FROM harness_calls WHERE id=? AND run_id=?",
                    (failure["call_id"], self.run_id),
                ).fetchone()
            if paid[0] is None or failure["billing_state"] != "known":
                raise DomainError("原调用费用未知，未重发视频操作。", "RUN_UNKNOWN_SCOPE")
            return {**state, "provider_retry_for": failure["call_id"], "scope_ref": save_scope(state, data)}
        if diagnosis["action"] == "poll_known_interaction":
            return self.poll_failed_interaction(state, data)

        ticket = None
        is_known_http_or_unrecoverable = (
            "501" in str(failure.get("status", ""))
            or any("501" in str(e) for e in failure.get("errors", []))
            or failure.get("status") in {"http_501_rejection", "http_error"}
        )
        if is_known_http_or_unrecoverable:
            from .engineering_tickets import create_ticket

            try:
                ticket = create_ticket(
                    error_type="KnownHttp501Rejection"
                    if "501" in str(failure.get("status", ""))
                    or any("501" in str(e) for e in failure.get("errors", []))
                    else "UnrecoverableInteractionFault",
                    error_message=f"{state['fault_caller']}: Google SDK HTTP rejection; {diagnosis['diagnosis']}"[
                        :2000
                    ],
                    source_context={
                        "component": "behavior_test",
                        "node": state["fault_caller"],
                        "stage": state["fault_caller"],
                        "run_id": self.run_id,
                    },
                )
            except Exception:
                pass

        data["model_failure_report"] = {
            "diagnosis": diagnosis["diagnosis"],
            "source": diagnosis["source"],
            **(
                {
                    "ticket_id": ticket.get("ticket_id") if isinstance(ticket, dict) else None,
                    "retest_confirmation_required": True,
                    "retest_confirmation_notice": (
                        "视频检查点已安全保留。Google SDK接口返回HTTP 501且已尝试恢复失败；"
                        "已创建工程工单交接维护，未自动重发视频生成。需工程修复后由网站进行明确复测确认。"
                    ),
                }
                if is_known_http_or_unrecoverable
                else {}
            ),
        }
        ledger.update_run(
            self.run_id,
            model_failure_report=data["model_failure_report"],
            **({"retest_confirmation_required": True} if is_known_http_or_unrecoverable else {}),
        )
        return {**state, "scope_ref": save_scope(state, data), "agent_stopped": True}

    def poll_failed_interaction(self, state, data):
        from .candidate_provider import usage_cost
        from .interactions_provider import response_body

        failure = data["provider_failure"]
        receipt = _root(self.run_id) / "fault-actions" / failure["call_id"] / "poll.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        try:
            if receipt.exists():
                raw = json.loads(receipt.read_text(encoding="utf-8"))
            else:
                raw = self.provider.inspect_interaction(failure["interaction_id"])
                receipt.write_text(encode(raw), encoding="utf-8")
            with connect() as db:
                row = db.execute(
                    "SELECT * FROM graph_calls WHERE id=? AND run_id=?",
                    (data["fault_graph_call_id"], self.run_id),
                ).fetchone()
                paid = db.execute(
                    "SELECT * FROM harness_calls WHERE id=? AND run_id=?", (failure["call_id"], self.run_id)
                ).fetchone()
            call, detail = json.loads(row["record"]), json.loads(paid["record"])
            body = response_body(raw, self.provider.binding, detail["sdk_transport"]["request_sha256"])
            amount = (
                usage_cost(body, self.snapshot["pricing"])
                if raw.get("model") == self.plan["provider_profile"]["model"]
                else None
            )
            if amount is not None and paid["cost_usd"] is not None and amount != paid["cost_usd"]:
                conflict = {
                    "previous_estimate_usd": paid["cost_usd"],
                    "observed_estimate_usd": amount,
                    "receipt_file": str(receipt),
                    "receipt_sha256": digest(raw),
                }
                ledger.update_attempt(
                    failure["call_id"], "billing_conflict", table="harness_calls", billing_conflict=conflict
                )
                with connect() as db:
                    db.execute("UPDATE analysis_runs SET cost_usd=NULL WHERE id=?", (self.run_id,))
                data["provider_failure"] = {**failure, "billing_state": "unknown"}
                ledger.update_run(
                    self.run_id,
                    provider_failure=data["provider_failure"],
                    error_type="USAGE_SETTLEMENT_CONFLICT",
                    error_message="同一任务核回用量与已结算回执冲突，旧费用保留，停止后续分析。",
                )
                raise DomainError("核回用量与已结算回执冲突。", "USAGE_SETTLEMENT_CONFLICT")
            if amount is not None and paid["cost_usd"] is None:
                ledger._settle(self.run_id, failure["call_id"], amount, table="harness_calls")
                ledger.update_attempt(
                    failure["call_id"],
                    "provider_reconciled",
                    table="harness_calls",
                    reconciled_response_file=str(receipt),
                    reconciled_raw_usage=raw.get("usage"),
                    reconciled_usage=body.get("usageMetadata"),
                    reconciled_response_sha256=digest(raw),
                )
                data["provider_failure"] = {**failure, "billing_state": "known"}
                ledger.update_run(self.run_id, provider_failure=data["provider_failure"])
            if amount is not None and raw["status"] in {"completed", "requires_action"}:
                path = receipt.with_name("normalized-response.json")
                path.write_text(encode(body), encoding="utf-8")
                source = {**call["source"], "response_sha256": digest(body)}
                call.update(
                    reconciled_response_file=str(path),
                    reconciled_response_sha256=digest(body),
                    reconciled_source=source,
                )
                with connect() as db:
                    db.execute(
                        "UPDATE graph_calls SET state='provider_reconciled',record=? WHERE id=?",
                        (encode(call), row["id"]),
                    )
                return {**state, "scope_ref": save_scope(state, data), "provider_recovered": True}
            data["agent_diagnosis"]["recovery_status"] = raw["status"]
        except (DomainError, TransportError) as exc:
            data["agent_diagnosis"]["recovery_error"] = getattr(exc, "code", type(exc).__name__)
        data["agent_diagnosis"]["requires_user_action"] = True
        data["model_failure_report"] = {
            "diagnosis": data["agent_diagnosis"]["diagnosis"],
            "source": data["agent_diagnosis"]["source"],
        }
        ledger.update_run(
            self.run_id,
            agent_diagnosis=data["agent_diagnosis"],
            model_failure_report=data["model_failure_report"],
        )
        return {**state, "scope_ref": save_scope(state, data), "agent_stopped": True}

    def audit_outputs(self, state):
        try:
            result = super().audit_outputs(state)
            return {**result, "output_audit_repair_pending": False}
        except (DomainError, OSError) as exc:
            if self.plan.get("agent_repair_policy") != "gemini_tools_v1":
                raise
            from .graph_runtime import read_scope, save_scope

            data = read_scope(state)
            attempt = data.get("output_audit_repair_attempts", 0) + 1
            if attempt > 2:
                raise
            data["output_audit_repair_attempts"] = attempt
            data["output_audit_failure"] = {
                "error_code": exc.code if isinstance(exc, DomainError) else "OUTPUT_FILE_OPERATION_FAILED",
                "message": exc.message if isinstance(exc, DomainError) else "本地输出文件读取或写入失败。",
                "exception_type": type(exc).__name__,
                "repair_attempt": attempt,
                "instruction": "审核未通过，不能声称已成功交付。由你核对错误并调用stage_behavior_exports重试现有幂等工具；"
                "禁止改写原始数据、扩大行为边界、删除旧结果或假造人工审核。"
                "若已登记产物损坏、权限/磁盘问题无法由这些工具解决，调用report_run_failure说明后停止。",
            }
            export_node = next(
                n["id"] for n in self.snapshot["graph_config"]["nodes"] if n["type"] == "export_files"
            )
            data["continuations"].pop(export_node, None)
            return {
                **state,
                "output_audit_repair_pending": True,
                "turn": 0,
                "repair_round": state.get("repair_round", 0) + 1,
                "scope_ref": save_scope(state, data),
            }

    def model(self, state, node, stage, operation):
        try:
            result = super().model(state, node, stage, operation)
            if state.get("provider_retry_for"):
                result["provider_retry_for"] = None
            if state.get("provider_retry_for") or state.get("provider_recovered"):
                result["provider_recovered"] = False
                recovered = read_scope(result)
                recovered["agent_diagnosis"]["recovery_status"] = "resumed"
                result["scope_ref"] = save_scope(result, recovered)
                ledger.update_run(
                    self.run_id,
                    error_type=None,
                    error_message=None,
                    agent_diagnosis=recovered["agent_diagnosis"],
                )
            return result
        except DomainError as exc:
            if (
                self.plan.get("agent_runtime") != "google_sdk_interactions_v1"
                or self.plan.get("agent_recovery_policy") != "known_safe_v1"
                or exc.code
                not in {"MODEL_RESULT_INVALID", "MODEL_GROUNDING_INVALID", "ANALYSIS_PROGRESS_INVALID"}
            ):
                raise

            with connect() as db:
                row = db.execute(
                    "SELECT record FROM graph_calls WHERE run_id=? AND operation_key=?",
                    (self.run_id, operation),
                ).fetchone()
            call = json.loads(row[0]) if row else {}
            response_file = Path(call.get("response_file", ""))
            if not response_file.is_file() or "source" not in call:
                raise
            body = json.loads(response_file.read_text(encoding="utf-8"))
            if body.get("sdk_interaction", {}).get("status") not in {
                None,
                "completed",
                "requires_action",
                "incomplete",
            }:
                raise DomainError(
                    "服务端交互已失败或取消，需检查原始错误。", "SDK_INTERACTION_FAILED"
                ) from exc
            data = read_scope(state)
            repair_key = node + ":" + call["context"]["request_id"]
            counts = data.setdefault("validation_repairs", {})
            if counts.get(repair_key, 0) >= 2:
                raise
            counts[repair_key] = counts.get(repair_key, 0) + 1
            feedback = {
                "error_code": exc.code,
                "message": exc.message,
                "prior_output_is_rejected": True,
                "repair_number": counts[repair_key],
                "instruction": "依据同一视频和原始提示词修正输出；保持请求/证据绑定，不修改候选参与者或行为。"
                "无法证实则返回契约允许的unresolved/rejected，不伪造行为、ID或人工确认。",
            }
            if isinstance(exc, ProgressConflict):
                feedback["progress_constraints"] = exc.feedback
            payload = copy.deepcopy(call["payload"])
            payload.pop("sdk_runtime_options", None)
            content = body["candidates"][0]["content"]
            payload["contents"] += [
                content,
                {"role": "user", "parts": [{"text": encode({"validation_feedback": feedback})}]},
            ]
            data["continuations"][node] = {"payload": payload, "context": call["context"]}
            ledger.update_run(self.run_id, model_validation_feedback=feedback)
            return {
                **state,
                "caller": node,
                "tool_pending": False,
                "evidence_pending": False,
                "model_pending": True,
                "provider_retry_for": None,
                "turn": state.get("turn", 0) + 1,
                "scope_ref": save_scope(state, data),
            }

    def step(self, state, node, kind):
        result = super().step(state, node, kind)
        if kind in {"behavior_detect", "event_refine"} and not result.get("model_pending"):
            with connect() as db:
                row = db.execute(
                    "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                    (self.run_id,),
                ).fetchone()
            record = json.loads(row[0])
            self.session.update(record["paid_call_id"], "validated", coverage=record.get("coverage", []))
        return result


@contextmanager
def compiled_test(
    run_id,
    provider=None,
    *,
    recover_known_http=False,
    repair_invalid_refinement=False,
    repair_invalid_detection=False,
    resumed_upload_id=None,
    source_media_cache=None,
):
    snapshot = snapshot_for_test(run_id)
    runtime = RealBehaviorRuntime(
        snapshot,
        provider,
        recover_known_http=recover_known_http,
        repair_invalid_refinement=repair_invalid_refinement,
        repair_invalid_detection=repair_invalid_detection,
        resumed_upload_id=resumed_upload_id,
        source_media_cache=source_media_cache,
    )
    with tracing_context(enabled=False):
        with sqlite3.connect(data_root() / "langgraph.sqlite3", check_same_thread=False) as db:
            graph = _build(
                snapshot["graph_config"],
                runtime.step,
                runtime.confirm,
                agent_repair=snapshot["plan"].get("agent_repair_policy") == "gemini_tools_v1",
                failure_handler=runtime.handle_failure
                if snapshot["plan"].get("agent_fault_policy") == FAULT_POLICY
                else None,
                preparation_failure=snapshot["plan"].get("preparation_fault_policy") == PREPARATION_POLICY,
            ).compile(checkpointer=SqliteSaver(db))
            yield (
                graph,
                runtime,
                {"configurable": {"thread_id": run_id}, "recursion_limit": 400, "callbacks": []},
            )


def drive_test(
    run_id,
    *,
    provider=None,
    initial=False,
    recover_known_http=False,
    repair_invalid_refinement=False,
    repair_invalid_detection=False,
    local_outputs_only=False,
    resume_unstarted=False,
    resume_progress=False,
    resumed_upload_id=None,
    stream_recovery_sha256=None,
    source_media_cache=None,
):
    runtime = None
    try:
        with compiled_test(
            run_id,
            provider,
            recover_known_http=recover_known_http,
            repair_invalid_refinement=repair_invalid_refinement,
            repair_invalid_detection=repair_invalid_detection,
            resumed_upload_id=resumed_upload_id,
            source_media_cache=source_media_cache,
        ) as (
            graph,
            runtime,
            config,
        ):
            if resume_progress:
                with connect() as db:
                    record = json.loads(
                        db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
                    )
                recovery = record.get("progress_validation_recovery", {})
                config = {
                    **config,
                    "configurable": {
                        **config["configurable"],
                        "checkpoint_id": recovery.get("checkpoint_id"),
                    },
                }
                current = graph.get_state(config)
                expected_node = next(
                    n["id"]
                    for n in runtime.snapshot["graph_config"]["nodes"]
                    if n["type"] == "behavior_detect"
                )
                if (
                    not recovery
                    or current.next != (expected_node,)
                    or current.values.get("scope_ref") != recovery.get("scope_ref")
                ):
                    raise DomainError("进度纠正的原检查点不匹配。", "PROGRESS_RECOVERY_BLOCKED")
                value = None
            elif initial:
                value = {
                    "run_id": run_id,
                    "scope_index": 0,
                    "evidence_round": 0,
                    "scope_ref": None,
                    "turn": 0,
                    "tool_count": 0,
                }
            elif local_outputs_only:
                current = graph.get_state(config)
                audit_node = next(
                    n["id"] for n in runtime.snapshot["graph_config"]["nodes"] if n["type"] == "output_audit"
                )
                if provider is not None or tuple(current.next) != (audit_node,):
                    raise DomainError("只可本地恢复输出审核，不派发任何模型请求。", "OUTPUT_REVIEW_REQUIRED")
                value = None
            elif stream_recovery_sha256:
                current = graph.get_state(config)
                packet = runtime.stream_recovery
                if (
                    not packet
                    or digest(packet) != stream_recovery_sha256
                    or current.config["configurable"]["checkpoint_id"] != packet["checkpoint_id"]
                    or current.values.get("scope_ref") != packet["scope_ref"]
                    or tuple(current.next) != (packet["next_node"],)
                ):
                    raise DomainError("另行授权的原检查点改变。", "STREAM_RECOVERY_INVALID")
                value = None
            elif (
                recover_known_http
                or repair_invalid_refinement
                or repair_invalid_detection
                or resume_unstarted
                or resumed_upload_id
            ):
                value = None
            else:
                current = graph.get_state(config)
                pending = [i for task in current.tasks for i in task.interrupts]
                with connect() as db:
                    record = json.loads(
                        db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
                    )
                if (
                    not pending
                    or record.get("confirmed_interrupt_id") not in {i.id for i in pending}
                    or any(
                        i.value.get("kind")
                        not in (
                            {"human_event_review", "human_review"}
                            if runtime.plan.get("agent_runtime") == "google_sdk_interactions_v1"
                            else {"human_event_review"}
                        )
                        for i in pending
                    )
                ):
                    raise DomainError("真实测试只可续接已提交的逐片审核。", "OUTPUT_REVIEW_REQUIRED")
                value = Command(
                    resume={
                        "confirm_real_review": True,
                        "graph_digest": runtime.snapshot["graph_digest"],
                        "review_set_id": record.get("dataset_review_set_id"),
                    }
                )
            invoked = invoke_checkpointed(graph, value, config, runtime.plan)
            if resume_progress:
                config = {
                    **config,
                    "configurable": {k: v for k, v in config["configurable"].items() if k != "checkpoint_id"},
                }
            saved = graph.get_state(config)
            returned_interrupts = invoked.get("__interrupt__", ()) if isinstance(invoked, dict) else ()
            pending_interrupts = [i for task in saved.tasks for i in task.interrupts]
            waiting = bool(returned_interrupts or pending_interrupts)
            checkpoint_pending = bool(saved.next) and not waiting
            model_stopped = saved.values.get("agent_stopped", False)
            event_review = any(
                i.value.get("kind") == "human_event_review"
                for i in [*returned_interrupts, *pending_interrupts]
            )
        with connect() as db:
            current_run = db.execute(
                "SELECT cost_usd,record FROM analysis_runs WHERE id=?", (run_id,)
            ).fetchone()
        run_rec = json.loads(current_run["record"])
        has_pending = bool(run_rec.get("pending_candidates"))
        pending_count = (
            len(run_rec.get("pending_candidates", []))
            if isinstance(run_rec.get("pending_candidates"), list)
            else (1 if has_pending else 0)
        )
        diagnosis_unavailable = run_rec.get("agent_diagnosis", {}).get("state") == "failed"
        ledger.update_run(
            run_id,
            state=("outcome_unknown" if current_run["cost_usd"] is None else "failed")
            if model_stopped
            else "awaiting_confirmation"
            if waiting
            else "interrupted"
            if checkpoint_pending
            else "completed",
            phase_label="故障诊断未完成，保留现场与费用回执"
            if model_stopped and diagnosis_unavailable
            else "Gemini诊断后主动停止，保留结果与费用回执"
            if model_stopped
            else "检查点仍有未完成节点，保留现场，未认定完成"
            if checkpoint_pending
            else f"部分真实候选已导出（含 {pending_count} 个未决候选），等待逐片人工审核"
            if event_review and has_pending
            else "真实候选已导出，等待逐片人工审核"
            if event_review
            else f"流程已到人工确认节点（含 {pending_count} 个未决候选），等待用户继续"
            if waiting and has_pending
            else "流程已到人工确认节点，等待用户继续"
            if waiting
            else (
                f"真实行为测试完成，存在 {pending_count} 个未决候选需补充证据"
                if has_pending
                else "真实行为测试范围处理完成"
            ),
            result_status="diagnostic_unavailable"
            if model_stopped and diagnosis_unavailable
            else "stopped_by_gemini"
            if model_stopped
            else "checkpoint_pending"
            if checkpoint_pending
            else "partial_with_pending"
            if has_pending
            else "awaiting_human_review"
            if event_review
            else "awaiting_workflow_gate"
            if waiting
            else "real_scope_completed",
            execution_mode="vertex_ai",
        )
    except Exception as exc:
        code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
        message = exc.message if isinstance(exc, DomainError) else "真实测试异常，详见本地回执。"
        if isinstance(exc, TransportError):
            ledger.update_run(
                run_id,
                transport_failure={
                    "state": exc.state,
                    "http_status": exc.http_status,
                    "cause_type": exc.cause_type,
                    "request_context": exc.request_context,
                },
            )
            message = f"Google请求停止：{exc.state}，HTTP {exc.http_status or '未返回'}；未自动重试。"
            if runtime and runtime.session.current_attempt:
                path = runtime.session.root / runtime.session.current_attempt / "provider-error.json"
                if path.is_file() and "thought signature" in path.read_text(encoding="utf-8").lower().replace(
                    "_", " "
                ):
                    code = "PROVIDER_THOUGHT_SIGNATURE_INVALID"
                    message = "Google拒绝原生上下文或工具签名（HTTP400）；任务已停止，详情保留在原始回执。"
        unknown = (
            bool(runtime and runtime.session.dispatched)
            or (isinstance(exc, InteractionFailure) and exc.failure["billing_state"] == "unknown")
            or code
            in {
                "GRAPH_OUTCOME_UNKNOWN",
                "USAGE_UNKNOWN",
                "PROVIDER_MODEL_MISMATCH",
            }
        )
        with connect() as db:
            upload_unknown = (
                db.execute(
                    "SELECT 1 FROM harness_calls WHERE run_id=? AND json_extract(record,'$.upload_dispatch_started')=1 AND COALESCE(json_extract(record,'$.upload_verified'),0)=0",
                    (run_id,),
                ).fetchone()
                is not None
            )
        ledger.update_run(
            run_id,
            state="outcome_unknown"
            if unknown or upload_unknown
            else "cancelled"
            if code == "RUN_CANCELLED"
            else "budget_paused"
            if code in {"RUN_CALL_LIMIT", "RUN_BUDGET_PAUSED"}
            else "failed",
            phase_label="真实测试停止；保留回执，不自动重试",
            error_type=code,
            error_message=message,
            result_status="incomplete",
            **({"cost": None} if unknown else {}),
        )
    if runtime and runtime.plan.get("agent_runtime") == "google_sdk_interactions_v1":
        with connect() as db:
            run_record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
            )
        if run_record.get("execution_started_at"):
            finished_at = now()
            ledger.update_run(
                run_id,
                execution_finished_at=finished_at,
                wall_elapsed_seconds=(
                    datetime.fromisoformat(finished_at)
                    - datetime.fromisoformat(run_record["execution_started_at"])
                ).total_seconds(),
            )
    return True


def preview_stream_recovery(run_id):
    """Read-only proposal; no approval, provider construction, upload or dispatch."""
    snapshot = snapshot_for_test(run_id)
    with compiled_test(run_id) as (graph, _, config):
        saved = graph.get_state(config)
    with connect() as db:
        return stream_recovery.preview(snapshot, saved, db)


def resume_stream_recovery(
    run_id,
    recovery_sha256,
    *,
    user_authorization,
    provider_factory=VertexCandidateProvider,
    source_media_cache=None,
):
    """Start one separately approved continuation, preserving the unknown call and cost."""
    if not isinstance(user_authorization, str) or not user_authorization.strip():
        raise DomainError(
            "需要用户针对本次恢复摘要明确授权并接受重复计费风险。", "STREAM_RECOVERY_APPROVAL_REQUIRED"
        )
    snapshot = snapshot_for_test(run_id)
    proposal = preview_stream_recovery(run_id)
    if proposal["recovery_sha256"] != recovery_sha256:
        raise DomainError("流式恢复授权摘要改变，未请求模型。", "STREAM_RECOVERY_APPROVAL_REQUIRED")
    for item in snapshot["input_report"]["files"]:
        if ledger.sha(item["path"]) != item["sha256"]:
            raise DomainError("原始输入已改变，未续接。", "INPUT_CHANGED")
    prepared = snapshot["prepared_evidence"]
    if prepared and (
        ledger.sha(prepared["video"]) != prepared["sha256"]
        or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
    ):
        raise DomainError("整片证据已改变，未续接。", "INPUT_CHANGED")
    # Authentication setup may fail without dispatching anything. Do not consume
    # the explicit permission until the provider is ready and the packet rechecks.
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        with compiled_test(run_id) as (graph, _, config):
            saved = graph.get_state(config)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = stream_recovery.preview(snapshot, saved, db)
            if current != proposal:
                raise DomainError("恢复预览后的检查点或未知锁改变，未续接。", "STREAM_RECOVERY_INVALID")
            row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            record = json.loads(row[0])
            failure = {k: record.get(k) for k in ("error_type", "error_message")}
            record.update(
                stream_recovery_authorization_sha256=recovery_sha256,
                phase_label="另行授权后从原检查点续接；原未知调用与预留保留",
                error_type=None,
                error_message=None,
            )
            audit(
                db,
                stream_recovery.ACTION,
                run_id,
                {
                    **proposal,
                    "user_authorization": user_authorization.strip(),
                    "failure_before_resume": failure,
                },
            )
            db.execute(
                "UPDATE analysis_runs SET record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
        return drive_test(
            run_id,
            provider=provider,
            stream_recovery_sha256=recovery_sha256,
            source_media_cache=source_media_cache,
        )


def run_authorized(
    run_id, authorization_sha256, *, provider_factory=VertexCandidateProvider, source_media_cache=None
):
    snapshot = snapshot_for_test(run_id)
    if authorization_sha256 != snapshot["authorization_sha256"]:
        raise DomainError("授权摘要不匹配，未上传或调用模型。", "BEHAVIOR_TEST_CONFIRM_REQUIRED")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT state,record,cancel_requested FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        if (
            row["state"] != "awaiting_confirmation"
            or row["cancel_requested"]
            or json.loads(row["record"]).get("authorized_plan_sha256")
        ):
            raise DomainError("此真实计划已授权或状态变化，未再次派发。", "BEHAVIOR_TEST_CONFIRM_REQUIRED")
        if unresolved_scope(db, snapshot["plan"], exclude_run=run_id):
            raise DomainError("同范围有未知请求。", "RUN_UNKNOWN_SCOPE")
        record = json.loads(row["record"])
        record.update(
            authorized_plan_sha256=authorization_sha256,
            authorization_at=now(),
            phase_label="核验已授权的原始文件与整片证据；尚未请求模型",
        )
        db.execute(
            "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        audit(
            db,
            "authorize_real_behavior_test",
            run_id,
            {"authorization_sha256": authorization_sha256, "budget_policy": snapshot["budget_policy"]},
        )
    try:
        for f in snapshot["input_report"]["files"]:
            if ledger.sha(f["path"]) != f["sha256"]:
                raise DomainError("原始输入已改变。", "INPUT_CHANGED")
        prepared = snapshot["prepared_evidence"]
        if (
            ledger.sha(prepared["video"]) != prepared["sha256"]
            or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
        ):
            raise DomainError("准备证据已改变。", "INPUT_CHANGED")
        with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
            return drive_test(run_id, provider=provider, initial=True, source_media_cache=source_media_cache)
    except Exception as exc:
        ledger.update_run(
            run_id,
            state="failed",
            phase_label="运行前素材核验或云端连接失败，未派发生成",
            error_type=exc.code if isinstance(exc, DomainError) else type(exc).__name__,
            error_message=exc.message if isinstance(exc, DomainError) else "本机云端连接不可用；未自动重试。",
        )
        return True


def _retry_after_deadline(rejected_at, retry_after):
    rejected = datetime.fromisoformat(rejected_at)
    earliest = rejected + timedelta(seconds=60)
    if not isinstance(retry_after, str) or not retry_after.strip():
        return earliest
    try:
        if retry_after.strip().isdigit():
            requested = rejected + timedelta(seconds=int(retry_after))
        else:
            requested = parsedate_to_datetime(retry_after)
            if requested.tzinfo is None:
                requested = requested.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return earliest
    return max(earliest, requested)


def recover_known_rejection(
    run_id,
    authorization_sha256,
    *,
    provider_factory=VertexCandidateProvider,
    repair_invalid_refinement=False,
    repair_invalid_detection=False,
    source_media_cache=None,
):
    """Explicit recovery of a settled known rejection; never retries unknown requests."""
    if repair_invalid_detection and repair_invalid_refinement:
        raise DomainError("一次只可纠正一个已知失败阶段。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
    snapshot = snapshot_for_test(run_id)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT state,record,cancel_requested FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        record = json.loads(row["record"])
        paid = db.execute(
            "SELECT * FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1 ORDER BY ordinal DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        count = db.execute(
            "SELECT count(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
            (run_id,),
        ).fetchone()[0]
        http_status = json.loads(paid["record"]).get("generation_http_status") if paid else None
        completion_http = completion_driven(snapshot["plan"]) and not (
            repair_invalid_refinement or repair_invalid_detection
        )
        marker = "invalid_refinement_recovery_at" if repair_invalid_refinement else "known_http_recovery_at"
        paid_known = paid is not None and (
            paid["stage"] == "event_refine"
            and paid["state"] == "responded"
            and record.get("error_type") == "MODEL_GROUNDING_INVALID"
            and record.get("error_message") == "精查不能静默改变行为或参与者。"
            and json.loads(paid["record"]).get("usage_settled") is True
            if repair_invalid_refinement
            else (
                paid["state"] == "failed_http_response"
                and (http_status == 400 or completion_http and http_status == 429)
                and paid["cost_usd"] == 0
            )
            or (
                paid["state"] == "provider_failed"
                and completion_http
                and paid["cost_usd"] is not None
                and json.loads(paid["record"]).get("usage_settled") is True
            )
        )
        if repair_invalid_detection:
            marker = "invalid_detection_recovery_at"
            paid_known = (
                paid is not None
                and paid["stage"] == "behavior_detect"
                and paid["state"] == "responded"
                and record.get("error_type") == "MODEL_GROUNDING_INVALID"
                and record.get("error_message") == "模型候选引用了该时间段不存在或重复的视觉 ID。"
                and json.loads(paid["record"]).get("usage_settled") is True
                and paid["cost_usd"] is not None
            )
        repeated_recovery = bool(record.get(marker))
        history = record.get("known_http_recoveries", [])
        if completion_http and paid is not None:
            repeated_recovery = any(item["paid_call_id"] == paid["id"] for item in history) or bool(
                record.get(marker) and not history and paid["created_at"] <= record[marker]
            )
        if (
            authorization_sha256 != snapshot["authorization_sha256"]
            or record.get("authorized_plan_sha256") != authorization_sha256
            or row["state"] != "failed"
            or row["cancel_requested"]
            or repeated_recovery
            or not paid_known
            or not completion_driven(snapshot["plan"])
            and count + (2 if repair_invalid_detection else 1) > snapshot["plan"]["max_generation_calls"]
        ):
            raise DomainError(
                "只允许在原授权剩余调用数内显式修复已知拒绝或参与者契约错误，未知请求不重发。",
                "BEHAVIOR_TEST_RECOVERY_BLOCKED",
            )
        recovered_at = now()
        retry_deadline = None
        if http_status == 429:
            detail = json.loads(paid["record"])
            error_path = data_root() / "harness_context" / run_id / paid["id"] / "provider-error.json"
            error = json.loads(error_path.read_text(encoding="utf-8")) if error_path.is_file() else {}
            retry_deadline = _retry_after_deadline(
                detail.get("generation_finished_at", paid["updated_at"]), error.get("retry_after")
            )
            if datetime.fromisoformat(recovered_at) < retry_deadline:
                raise DomainError(
                    f"已知HTTP429仍在冷却期；最早可于{retry_deadline.isoformat()}显式续接，尚未派发。",
                    "KNOWN_HTTP_RETRY_TOO_EARLY",
                )
        if completion_http:
            failed_graph = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? AND json_extract(record,'$.paid_call_id')=?",
                (run_id, paid["id"]),
            ).fetchone()
            if failed_graph is None:
                raise DomainError("已知拒绝缺少原图请求，不派发。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
            failed_request = json.loads(failed_graph["record"])
            if digest(failed_request["payload"]) != failed_request["request_sha256"]:
                raise DomainError("已知拒绝的原请求已改变。", "GRAPH_STATE_INVALID")
            base_operation = failed_graph["operation_key"].split(":known-http", 1)[0]
            recovery = {
                "paid_call_id": paid["id"],
                "graph_call_id": failed_graph["id"],
                "request_sha256": failed_request["request_sha256"],
                "context_sha256": digest(failed_request["context"]),
                "http_status": http_status,
                "base_operation_key": base_operation,
                "operation_key": base_operation + f":known-http{http_status}-recovery:" + paid["id"],
                "authorized_at": recovered_at,
                **({"retry_not_before": retry_deadline.isoformat()} if retry_deadline else {}),
            }
            record["active_known_http_recovery"] = recovery
            record["known_http_recoveries"] = [*history, recovery]
            record.setdefault(marker, recovered_at)
        else:
            record[marker] = recovered_at
        record.update(
            phase_label="精查参与者契约修正后继续"
            if repair_invalid_refinement
            else "HTTP429容量拒绝冷却后显式续接；重放原请求"
            if http_status == 429
            else "HTTP400协议修复后继续；保留原请求，不重新识别",
            error_type=None,
            error_message=None,
        )
        if repair_invalid_detection:
            record["phase_label"] = "在原调用额度内纠正已知候选ID引用；原响应保留"
    # Initialization must succeed before consuming this target's explicit recovery.
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
            audit(
                db,
                "recover_refinement_contract"
                if repair_invalid_refinement
                else "recover_detection_grounding"
                if repair_invalid_detection
                else f"recover_known_http{http_status}_behavior_test",
                run_id,
                {
                    "authorization_sha256": authorization_sha256,
                    "prior_dispatched_calls": count,
                    "recovered_paid_call_id": paid["id"],
                    "http_status": http_status,
                    "max_generation_calls": snapshot["plan"]["max_generation_calls"],
                    "native_context_policy": "fresh_stage_v1"
                    if repair_invalid_refinement or repair_invalid_detection
                    else "checkpoint_same_stage_native_continuation",
                },
            )
        return drive_test(
            run_id,
            provider=provider,
            recover_known_http=not (repair_invalid_refinement or repair_invalid_detection),
            repair_invalid_refinement=repair_invalid_refinement,
            repair_invalid_detection=repair_invalid_detection,
            source_media_cache=source_media_cache,
        )


def resume_whole_upload(run_id, authorization_sha256, *, provider_factory=VertexCandidateProvider):
    """Explicitly resume the same private upload; never resend a model request."""
    snapshot = snapshot_for_test(run_id)
    if (
        authorization_sha256 != snapshot["authorization_sha256"]
        or snapshot["plan"].get("evidence_mode") != "whole_video_v1"
    ):
        raise DomainError("续传授权与整片计划不一致。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
    for f in snapshot["input_report"]["files"]:
        if ledger.sha(f["path"]) != f["sha256"]:
            raise DomainError("原始输入已改变。", "INPUT_CHANGED")
    prepared = snapshot["prepared_evidence"]
    if (
        ledger.sha(prepared["video"]) != prepared["sha256"]
        or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
    ):
        raise DomainError("整片证据已改变。", "INPUT_CHANGED")
    with compiled_test(run_id) as (graph, _, config):
        following = tuple(graph.get_state(config).next)
    prepare_node = next(n["id"] for n in snapshot["graph_config"]["nodes"] if n["type"] == "prepare_evidence")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        record = json.loads(row["record"])
        calls = db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run_id,)).fetchall()
        detail = json.loads(calls[0]["record"]) if len(calls) == 1 else {}
        if not (
            row["state"] in {"interrupted", "outcome_unknown"}
            and not row["cancel_requested"]
            and row["reserved_usd"] == 0
            and following == (prepare_node,)
            and record.get("authorized_plan_sha256") == authorization_sha256
            and len(calls) == 1
            and calls[0]["stage"] == "evidence_upload"
            and calls[0]["state"] in {"upload_paused", "upload_dispatched"}
            and not detail.get("dispatch_started")
            and detail.get("upload_dispatch_started")
            and not detail.get("upload_verified")
            and detail.get("evidence_sha256") == prepared["sha256"]
            and (data_root() / "private/resumable" / run_id / f"{calls[0]['id']}.json").is_file()
            and not db.execute("SELECT 1 FROM analysis_attempts WHERE run_id=?", (run_id,)).fetchone()
            and not unresolved_scope(db, snapshot["plan"], exclude_run=run_id)
        ):
            raise DomainError(
                "仅可续传同一会话且从未派发模型的整片上传；已取消或未知模型调用不放行。",
                "BEHAVIOR_TEST_RECOVERY_BLOCKED",
            )
        call_id = calls[0]["id"]
        record.update(
            phase_label="继续同一整片上传会话", upload_resume_at=now(), error_type=None, error_message=None
        )
        db.execute(
            "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        audit(
            db,
            "resume_same_whole_upload",
            run_id,
            {
                "call_id": call_id,
                "authorization_sha256": authorization_sha256,
                "no_model_request_resent": True,
            },
        )
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        return drive_test(run_id, provider=provider, resumed_upload_id=call_id)


def resume_progress_validation(run_id, authorization_sha256, *, provider_factory=VertexCandidateProvider):
    """Return a settled, saved progress conflict to Gemini at its pending node."""
    snapshot = snapshot_for_test(run_id)
    if authorization_sha256 != snapshot["authorization_sha256"]:
        raise DomainError("原授权摘要不匹配，未续接。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
    for item in snapshot["input_report"]["files"]:
        if ledger.sha(item["path"]) != item["sha256"]:
            raise DomainError("原始输入已改变，未续接。", "INPUT_CHANGED")
    prepared = snapshot["prepared_evidence"]
    if prepared and (
        ledger.sha(prepared["video"]) != prepared["sha256"]
        or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
    ):
        raise DomainError("准备证据已改变，未续接。", "INPUT_CHANGED")
    with compiled_test(run_id) as (graph, _, config):
        checkpoints = [graph.get_state(config), *graph.get_state_history(config, limit=3)]
    node = next(n["id"] for n in snapshot["graph_config"]["nodes"] if n["type"] == "behavior_detect")
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            record = json.loads(run["record"])
            target = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (run_id,)
            ).fetchone()
            call = json.loads(target["record"]) if target else {}
            saved = next(
                (
                    s
                    for s in checkpoints
                    if s.next == (node,) and s.values.get("scope_ref") == call.get("input_scope_ref")
                ),
                None,
            )
            paid = db.execute(
                "SELECT * FROM harness_calls WHERE id=? AND run_id=?", (call.get("paid_call_id"), run_id)
            ).fetchone()
            detail = json.loads(paid["record"]) if paid else {}
            response = Path(call.get("response_file", ""))
            try:
                saved_response = (
                    json.loads(response.read_text(encoding="utf-8")) if response.is_file() else None
                )
            except (OSError, ValueError) as exc:
                raise DomainError("原模型响应不可读取，未派发纠正。", "PROGRESS_RECOVERY_BLOCKED") from exc
            scope = read_scope(saved.values) if saved is not None else {}
            repair_key = node + ":" + call.get("context", {}).get("request_id", "")
            if not (
                snapshot["plan"].get("agent_runtime") == "google_sdk_interactions_v1"
                and snapshot["plan"].get("agent_recovery_policy") == "known_safe_v1"
                and completion_driven(snapshot["plan"])
                and run["state"] == "failed"
                and not run["cancel_requested"]
                and run["cost_usd"] is not None
                and run["reserved_usd"] == 0
                and record.get("authorized_plan_sha256") == authorization_sha256
                and record.get("error_type") == "ANALYSIS_PROGRESS_INVALID"
                and not record.get("progress_validation_recovery")
                and target is not None
                and target["state"] == "response_saved"
                and call.get("stage") == "behavior_detect"
                and paid is not None
                and paid["state"] == "responded"
                and paid["stage"] == "behavior_detect"
                and paid["cost_usd"] is not None
                and paid["reserved_usd"] == 0
                and detail.get("usage_settled") is True
                and detail.get("dispatch_started") is True
                and saved is not None
                and saved.next == (node,)
                and saved.values.get("scope_ref") == call.get("input_scope_ref")
                and scope.get("validation_repairs", {}).get(repair_key, 0) < 2
                and digest(call["payload"]) == call["request_sha256"]
                and saved_response is not None
                and digest(saved_response) == call["response_sha256"]
                and not unresolved_scope(db, snapshot["plan"], exclude_run=run_id)
            ):
                raise DomainError(
                    "只可将已结算、原回执完整的进度冲突交回同一Gemini节点。", "PROGRESS_RECOVERY_BLOCKED"
                )
            recovery = {
                "graph_call_id": target["id"],
                "paid_call_id": paid["id"],
                "response_sha256": call["response_sha256"],
                "request_sha256": call["request_sha256"],
                "checkpoint_id": saved.config["configurable"]["checkpoint_id"],
                "scope_ref": saved.values["scope_ref"],
                "original_request_replayed": False,
                "authorized_at": now(),
            }
            record.update(
                progress_validation_recovery=recovery,
                phase_label="将已保存的进度冲突交回Gemini修正",
                error_type=None,
                error_message=None,
            )
            db.execute(
                "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
            audit(db, "resume_progress_validation", run_id, recovery)
        return drive_test(run_id, provider=provider, resume_progress=True)


def resume_model_preflight(
    run_id, authorization_sha256, *, provider_factory=VertexCandidateProvider, source_media_cache=None
):
    """Continue an identical saved request only when model dispatch never began."""
    snapshot = snapshot_for_test(run_id)
    if authorization_sha256 != snapshot["authorization_sha256"]:
        raise DomainError("原授权摘要不匹配，未续接。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
    for item in snapshot["input_report"]["files"]:
        if ledger.sha(item["path"]) != item["sha256"]:
            raise DomainError("原始输入已改变，未续接。", "INPUT_CHANGED")
    prepared = snapshot["prepared_evidence"]
    if prepared and (
        ledger.sha(prepared["video"]) != prepared["sha256"]
        or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
    ):
        raise DomainError("准备证据已改变，未续接。", "INPUT_CHANGED")
    # Authentication can fail before any paid dispatch; consume no recovery state until it succeeds.
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        with compiled_test(run_id) as (graph, _, config):
            saved = graph.get_state(config)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            record = json.loads(run["record"])
            target = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (run_id,)
            ).fetchone()
            call = json.loads(target["record"]) if target else {}
            paid = db.execute(
                "SELECT * FROM harness_calls WHERE id=? AND run_id=?", (call.get("paid_call_id"), run_id)
            ).fetchone()
            detail = json.loads(paid["record"]) if paid else {}
            scope_ref = call.get("input_scope_ref", call.get("native_history_source_scope_ref"))
            from .agent_faults import authorized_diagnostic

            diagnostic_resume = (
                paid is not None
                and paid["stage"] == "fault_diagnose"
                and record.get("agent_diagnosis", {}).get("state") == "preflight_pending"
                and authorized_diagnostic(db, run, paid)
            )
            if not (
                (
                    run["state"] == "failed"
                    or run["state"] == "outcome_unknown"
                    and diagnostic_resume
                    or run["state"] == "interrupted"
                    and snapshot["plan"].get("agent_runtime") == "google_sdk_interactions_v1"
                    and snapshot["plan"].get("agent_recovery_policy") == "known_safe_v1"
                )
                and not run["cancel_requested"]
                and (run["reserved_usd"] == 0 or diagnostic_resume)
                and record.get("authorized_plan_sha256") == authorization_sha256
                and target is not None
                and target["state"] == "failed_before_or_known_dispatch"
                and paid is not None
                and paid["state"] in {"preparing", "token_counted"}
                and paid["reserved_usd"] == 0
                and not detail.get("dispatch_started")
                and scope_ref is not None
                and saved.values.get("scope_ref") == scope_ref
                and saved.next
                and not Path(call["response_file"]).exists()
                and digest(call["payload"]) == call["request_sha256"]
            ):
                raise DomainError(
                    "只可续接请求内容未变、从未派发模型的token预检；未知生成不重发。",
                    "MODEL_PREFLIGHT_RESUME_BLOCKED",
                )
            recovery = {
                "graph_call_id": target["id"],
                "paid_call_id": paid["id"],
                "request_sha256": call["request_sha256"],
                "scope_ref": scope_ref,
                "checkpoint_id": saved.config["configurable"]["checkpoint_id"],
                "authorized_at": now(),
                "prior_model_dispatched": False,
            }
            record.update(
                active_model_preflight_recovery=recovery,
                phase_label="续接未派发模型的token预检",
                error_type=None,
                error_message=None,
            )
            record["model_preflight_recoveries"] = [*record.get("model_preflight_recoveries", []), recovery]
            db.execute(
                "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
            audit(db, "resume_model_preflight", run_id, recovery)
        return drive_test(
            run_id,
            provider=provider,
            resume_unstarted=True,
            recover_known_http=":known-http" in target["operation_key"],
            source_media_cache=source_media_cache,
        )


def resume_unstarted_evidence(
    run_id, authorization_sha256, *, provider_factory=VertexCandidateProvider, source_media_cache=None
):
    """Resume one failed pre-upload check only when neither ledger records any dispatch."""
    snapshot = snapshot_for_test(run_id)
    if authorization_sha256 != snapshot["authorization_sha256"]:
        raise DomainError("原授权摘要不匹配，未续接。", "BEHAVIOR_TEST_RECOVERY_BLOCKED")
    for f in snapshot["input_report"]["files"]:
        if ledger.sha(f["path"]) != f["sha256"]:
            raise DomainError("原始输入已改变，未续接。", "INPUT_CHANGED")
    prepared = snapshot["prepared_evidence"]
    if (
        ledger.sha(prepared["video"]) != prepared["sha256"]
        or ledger.sha(prepared["tracks_file"]) != prepared["tracks_sha256"]
    ):
        raise DomainError("准备证据已改变，未续接。", "INPUT_CHANGED")
    with compiled_test(run_id) as (graph, _, config):
        following = tuple(graph.get_state(config).next)
    prepare_node = next(n["id"] for n in snapshot["graph_config"]["nodes"] if n["type"] == "prepare_evidence")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT state,record,cancel_requested,reserved_usd FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        record = json.loads(row["record"])
        calls = db.execute(
            "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal", (run_id,)
        ).fetchall()
        detail = json.loads(calls[0]["record"]) if len(calls) == 1 else {}
        if not (
            row["state"] == "failed"
            and not row["cancel_requested"]
            and row["reserved_usd"] == 0
            and record.get("authorized_plan_sha256") == authorization_sha256
            and record.get("error_type") == "TransportError"
            and not record.get("unstarted_evidence_resume_at")
            and following == (prepare_node,)
            and len(calls) == 1
            and calls[0]["stage"] == "evidence_upload"
            and calls[0]["state"] == "preparing"
            and calls[0]["reserved_usd"] == 0
            and not detail.get("upload_dispatch_started")
            and not detail.get("dispatch_started")
            and not db.execute("SELECT 1 FROM analysis_attempts WHERE run_id=?", (run_id,)).fetchone()
            and not unresolved_scope(db, snapshot["plan"], exclude_run=run_id)
        ):
            raise DomainError(
                "只可显式续接从未派发上传或生成的前置核验失败；原状态保留。", "BEHAVIOR_TEST_RECOVERY_BLOCKED"
            )
        record["preparation_failure_before_resume"] = {
            "call_id": calls[0]["id"],
            "error_type": record.get("error_type"),
            "error_message": record.get("error_message"),
        }
        record.update(
            unstarted_evidence_resume_at=now(),
            phase_label="前置核验续接，原授权和未派发回执保留",
            error_type=None,
            error_message=None,
        )
        db.execute(
            "UPDATE analysis_runs SET state='validating',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        audit(
            db,
            "resume_unstarted_evidence",
            run_id,
            {
                "authorization_sha256": authorization_sha256,
                "original_call_id": calls[0]["id"],
                "prior_upload_or_generation_dispatched": False,
            },
        )
    with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
        return drive_test(
            run_id, provider=provider, resume_unstarted=True, source_media_cache=source_media_cache
        )


def resume_local_output_audit(run_id):
    snapshot = snapshot_for_test(run_id)
    with connect() as db:
        row = db.execute(
            "SELECT state,record,cancel_requested FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        record = json.loads(row["record"])
        if (
            row["state"] != "failed"
            or row["cancel_requested"]
            or record.get("error_type") != "OUTPUT_AUDIT_FAILED"
            or record.get("authorized_plan_sha256") != snapshot["authorization_sha256"]
        ):
            raise DomainError("当前不能进行本地输出审核恢复。", "OUTPUT_REVIEW_REQUIRED")
        audit(
            db,
            "resume_local_output_audit",
            run_id,
            {"cloud_dispatch": False, "source_normalization": "hash_bound_single_class_taxonomy"},
        )
    ledger.update_run(
        run_id,
        state="validating",
        phase_label="本地输出格式核验，不调用模型",
        error_type=None,
        error_message=None,
    )
    return drive_test(run_id, local_outputs_only=True)


def token_receipt(run_id):
    snapshot = snapshot_for_test(run_id)
    with connect() as db:
        run = db.execute("SELECT cost_usd,reserved_usd FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        rows = db.execute("SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal", (run_id,)).fetchall()
    calls = []
    for row in rows:
        record = json.loads(row["record"])
        if not record.get("dispatch_started"):
            continue
        usage = record.get("reconciled_usage", record.get("usage")) or {}
        calls.append(
            {
                "call_id": row["id"],
                "ordinal": row["ordinal"],
                "stage": row["stage"],
                "state": row["state"],
                "prompt_tokens": usage.get("promptTokenCount"),
                "output_tokens": usage.get("candidatesTokenCount"),
                "thought_tokens": usage.get("thoughtsTokenCount"),
                "tool_prompt_tokens": usage.get("toolUsePromptTokenCount", 0) if usage else None,
                "cached_tokens": usage.get(
                    "cachedContentTokenCount", None if record.get("sdk_transport") else 0
                )
                if usage
                else None,
                "total_tokens": usage.get("totalTokenCount"),
                "estimated_cost_usd": row["cost_usd"],
                "raw_usage": record.get("provider_raw_usage")
                if record.get("provider_raw_usage") is not None
                else record.get("usage", {}),
                "reconciled_raw_usage": record.get("reconciled_raw_usage"),
                "usage_source": "known_interaction_get_reconciliation"
                if record.get("reconciled_usage")
                else "original_response",
                "usage_source_response_sha256": record.get(
                    "reconciled_response_sha256", record.get("response_sha256")
                ),
                "billing_conflict": record.get("billing_conflict"),
                "normalized_usage": usage,
                "request_sha256": record.get("request_sha256"),
                "response_sha256": record.get("response_sha256"),
                "generation_http_status": record.get("generation_http_status"),
                "token_preflight_seconds": record.get("token_preflight_seconds"),
                "generation_started_at": record.get("generation_started_at"),
                "generation_finished_at": record.get("generation_finished_at"),
                "generation_elapsed_seconds": record.get("generation_elapsed_seconds"),
            }
        )
    totals = {
        key: sum(c[key] for c in calls) if calls and all(type(c[key]) is int for c in calls) else None
        for key in (
            "prompt_tokens",
            "output_tokens",
            "thought_tokens",
            "tool_prompt_tokens",
            "cached_tokens",
            "total_tokens",
        )
    }
    return {
        "run_id": run_id,
        "budget_policy": snapshot["budget_policy"],
        "generation_limit": snapshot["plan"]["max_generation_calls"],
        "calls": calls,
        "totals": totals,
        "estimated_cost_usd": sum(c["estimated_cost_usd"] for c in calls)
        if run["cost_usd"] is not None and all(c["estimated_cost_usd"] is not None for c in calls)
        else None,
        "known_estimated_cost_subtotal_usd": sum(
            c["estimated_cost_usd"] for c in calls if c["estimated_cost_usd"] is not None
        ),
        "outstanding_reserved_usd": run["reserved_usd"],
        "pricing": snapshot["pricing"],
        "billing_verified": False,
        "credit_application_verified": False,
        "storage_network_included": False,
        "usage_source": "complete_provider_usageMetadata_not_local_tokenization",
        "known_token_subtotals": {
            key: sum(values) if (values := [c[key] for c in calls if type(c[key]) is int]) else None
            for key in totals
        },
        "token_totals_complete": bool(calls)
        and all(value is not None for value in totals.values())
        and not any(c["billing_conflict"] for c in calls),
    }
