"""Explicit previews and queue-only consent for the Gemini cloud agent."""

import copy
import json
from pathlib import Path

from fastapi import APIRouter
from pydantic import Field
from typing import Literal

from . import behavior_test
from .candidate_provider import cloud_settings, pricing_snapshot
from .config import data_root
from .conversation_intent import make_plan
from .conversation_store import overlapping_unknown_calls, require_conversation, run_dict, unresolved_scope
from .domain import DomainError
from .dataset_outputs import LAYOUT
from .graph_planning import apply_prompt_profile
from .graph_runtime import trace
from .graph_store import config_view
from .identity_contract import Strict
from .store import audit, connect, encode, now
from .visual_prompt_profiles import BEHAVIORS
from .workflow_prompts import digest
from .agent_faults import POLICY as FAULT_POLICY, PROTOCOL, DIAGNOSTIC_SCOPE, RECOVERY_RULES as FAULT_RULES
from .agent_faults import JSON_TOOL_PROTOCOL
from .agent_faults import PREPARATION_POLICY, METADATA_MARKER
from . import agent_repair

router = APIRouter(prefix="/api/v1")
RUNTIME = "google_sdk_interactions_v1"
RECOVERY_POLICY = "known_safe_v1"
RECOVERY_RULES = [
    "尚未派发模型的预检失败：每个目标最多自动续接2次。",
    "明确HTTP429拒绝：每个目标最多自动续接1次，至少冷却60秒并遵守Retry-After。",
    "HTTP400、权限或配置错误停止，不盲目重试。",
    "已结算响应的JSON或grounding错误：交给Gemini的结构化反馈每个节点操作最多2次。",
    "工具文件/ZIP读写错误交回Gemini；输出审核失败至多两次返回导出阶段，由Gemini调用原工具核验/重试或报告停止。",
    "不覆盖已登记损坏包、不执行任意命令或修改源码；运行后Codex只读监控，不手工修复续跑。",
    "文件或受限工具错误交由Gemini处理；无法完成时由模型报告停止，原素材与历史产物不静默改写。",
    "付费结果或费用未知立即停止，不自动重发；不扩大本轮素材范围。",
    "没有固定的总生成次数上限；输出完成后停在人工审核。",
]


class Preview(Strict):
    input_id: str = Field(min_length=1, max_length=80)
    expected_config_revision: int = Field(strict=True, ge=1)
    budget_usd: float | None = Field(default=None, strict=True, gt=0, le=5, allow_inf_nan=False)
    independent_retest: bool = Field(default=False, strict=True)
    enable_gemini_supervisor: bool = Field(default=False, strict=True)
    reuse_upload_call_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    thinking_level: Literal["LOW", "MEDIUM", "HIGH"] = "LOW"
    enable_protocol_repair: bool = Field(default=False, strict=True)


class Confirm(Strict):
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    preview_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    authorize_cloud: Literal[True]
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    accept_duplicate_charge_risk: bool = Field(default=False, strict=True)


class ContinueGate(Strict):
    graph_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    interrupt_id: str = Field(min_length=1, max_length=160)
    confirm_gate: Literal[True]


def reused_evidence(plan, call_id):
    """Bind a previously verified whole-video upload and its existing local receipt."""
    from .analysis_worker import sha

    with connect() as db:
        row = db.execute(
            "SELECT a.run_id,a.record,r.snapshot FROM harness_calls a JOIN analysis_runs r ON r.id=a.run_id WHERE a.id=? AND a.stage='evidence_upload'",
            (call_id,),
        ).fetchone()
    if row is None:
        raise DomainError("未找到已核验的视频上传回执。", "EVIDENCE_REUSE_INVALID", 409)
    uploaded, old = json.loads(row["record"]), json.loads(row["snapshot"])
    old_plan = old["plan"]
    if not (
        uploaded.get("upload_verified") is True
        and old_plan["input_hashes"] == plan["input_hashes"]
        and old_plan.get("evidence_mode") == plan["evidence_mode"] == "whole_video_v1"
        and old_plan.get("evidence_style") == plan["evidence_style"] == "original_pixels"
        and all(old_plan[k] == plan[k] for k in ("start_frame", "end_frame", "fps"))
        and all(old["cloud_settings"][k] == plan["cloud_settings"][k] for k in ("project_id", "bucket_name"))
    ):
        raise DomainError("旧上传与本轮素材、画面、云项目或帧段不一致。", "EVIDENCE_REUSE_INVALID", 409)
    receipt = data_root() / "graph_runs" / row["run_id"] / "media" / "scope-0" / "evidence-receipt.json"
    try:
        cached = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise DomainError("旧上传的本机证据回执不可用。", "EVIDENCE_REUSE_INVALID", 409) from None
    evidence = cached["evidence"]
    if not (
        evidence["id"] == "evidence-" + call_id
        and evidence["uri"] == uploaded["file_uri"]
        and evidence["sha256"] == uploaded["evidence_sha256"]
        and evidence["source_video_sha256"] == plan["source_video_sha256"]
        and [evidence["source_frame_start"], evidence["source_frame_end"]]
        == [plan["start_frame"], plan["end_frame"]]
        and Path(cached["video"]).is_file()
    ):
        raise DomainError("旧证据回执没有绑定同一上传、来源和帧段。", "EVIDENCE_REUSE_INVALID", 409)
    return {
        "video": cached["video"],
        "sha256": evidence["sha256"],
        "tracks_file": str(receipt),
        "tracks_sha256": sha(receipt),
        "tracks_format": "evidence_receipt_v1",
        "pose": cached["pose"],
        "frames": plan["end_frame"] - plan["start_frame"],
        "cloud_reuse": {"run_id": row["run_id"], "call_id": call_id, "uri": evidence["uri"]},
    }


@router.post("/conversations/{conversation_id}/autonomous-agent/preview")
def preview(conversation_id: str, payload: Preview):
    with connect() as db:
        conversation = require_conversation(db, conversation_id)
        if conversation["input_id"] != payload.input_id:
            raise DomainError("会话素材已改变，请重新核对已登记的三文件。", "INPUT_CHANGED", 409)
        row = db.execute(
            "SELECT report FROM inputs WHERE id=? AND project_id=?",
            (payload.input_id, conversation["project_id"]),
        ).fetchone()
        if row is None:
            raise DomainError("请先登记并附加同一视频的三个输入文件。", "INPUT_REQUIRED", 409)
        if db.execute("SELECT 1 FROM graph_fixtures WHERE input_id=?", (payload.input_id,)).fetchone():
            raise DomainError("合成图演练素材不能进入真实云端智能体入口。", "REAL_INPUT_REQUIRED", 409)
        report = {**json.loads(row["report"]), "id": payload.input_id}
        if report.get("is_reference_sample"):
            raise DomainError("参考样例不能作为真实素材派发。", "REAL_INPUT_REQUIRED", 409)
        config = config_view(db)
        if config["revision"] != payload.expected_config_revision:
            raise DomainError("已发布工作流版本已改变，请刷新后重新预览。", "VERSION_CONFLICT", 409)
    content = config["content"]
    required = {
        "identity_policy": "preserve_visual_ids",
        "evidence_mode": "whole_video_v1",
        "video_context_policy": "shared_video_summary_v1",
        "delivery_policy": "gemini_tools_archive_v1",
        "execution_policy": "completion_driven_v1",
        "evidence_style": "original_pixels",
        "json_access": "gemini_tools_v1",
        "output_layout": LAYOUT,
    }
    selected = content.get("model_prompting", {})
    profile = selected.get("profiles", {}).get("gemini-3.8-flash", {})
    if (
        any(content.get(key) != value for key, value in required.items())
        or selected.get("base_model") != "gemini-3.8-flash"
        or set(profile.get("behaviors", {})) != set(BEHAVIORS)
    ):
        raise DomainError(
            "请先发布Flash八类、整片共享上下文、原画面JSON工具及按行为分类输出的服务器整包工作流；本入口不会覆盖现有配置。",
            "AUTONOMOUS_CONFIG_REQUIRED",
            409,
        )
    settings = cloud_settings()
    available = {key: {"content": value, "version": None} for key, value in profile["behaviors"].items()}
    plan, reason = make_plan(
        {"behavior_ids": list(profile["behaviors"]), "range": None},
        report,
        available,
        f"Gemini · {settings['project_id']} · gs://{settings['bucket_name']}/",
        evidence_mode="whole_video_v1",
    )
    if plan is None:
        raise DomainError(reason, "AUTONOMOUS_INPUT_INVALID", 409)
    plan.update(
        conversation_id=conversation_id,
        identity_policy="preserve_visual_ids",
        cloud_settings=copy.deepcopy(settings),
        workflow={
            "version": behavior_test.VERSION,
            "limits": copy.deepcopy(content["limits"]),
            "tool_names": [],
        },
        reservation_policy="agentic_two_pass_v1",
        budget_usd=payload.budget_usd,
        agent_runtime=RUNTIME,
        sdk_protocol=PROTOCOL,
        agent_recovery_policy=RECOVERY_POLICY,
        agent_repair_policy="gemini_tools_v1",
        independent_retest=payload.independent_retest,
        thinking_level=payload.thinking_level,
        participant_grounding_policy="grounded_participants_v1",
    )
    apply_prompt_profile(plan, content, config["revision"])
    if payload.enable_gemini_supervisor:
        if not plan["system_prompts"]["stages"].get("fault_diagnose", "").strip():
            raise DomainError(
                "请先在当前模型阶段提示词中补入并发布“故障诊断与恢复”正文。",
                "DIAGNOSTIC_PROMPT_REQUIRED",
                409,
            )
        plan.update(
            agent_fault_policy=FAULT_POLICY,
            sdk_protocol=PROTOCOL,
            diagnostic_scope=copy.deepcopy(DIAGNOSTIC_SCOPE),
        )
        if METADATA_MARKER in plan["system_prompts"]["stages"]["fault_diagnose"]:
            plan["preparation_fault_policy"] = PREPARATION_POLICY
    if payload.enable_protocol_repair:
        if not payload.enable_gemini_supervisor or payload.budget_usd is not None:
            raise DomainError(
                "协议修复须启用Gemini诊断且使用无总额上限策略；旧未知费用不会被清零。",
                "PROTOCOL_REPAIR_SCOPE_INVALID",
            )
        plan.update(
            agent_protocol_repair=agent_repair.POLICY,
            sdk_protocol=JSON_TOOL_PROTOCOL,
            diagnostic_prompt_isolation="separate_system_v1",
            protocol_repair_prompt=plan["system_prompts"]["stages"].get(
                "protocol_repair", agent_repair.PROMPT
            ),
            diagnostic_scope=copy.deepcopy(agent_repair.SCOPE),
        )
    if "report_run_failure" not in plan["workflow"]["tool_names"]:
        plan["workflow"]["tool_names"].append("report_run_failure")
    plan["pricing"] = pricing_snapshot(plan["provider_profile"]["model"])
    plan["summary"] = (
        f"Gemini Flash整片八类分析：0–{plan['source_end_seconds']:.3f}秒；"
        "共享本轮视频上下文，按候选精查并由工具导出，完成后等待人工审核。"
    )
    with connect() as db:
        unknown = overlapping_unknown_calls(db, plan)
    if payload.independent_retest:
        plan["independent_retest_unknown_calls"] = copy.deepcopy(unknown)
        plan["acknowledged_unknown_calls"] = [
            {
                **lock,
                "authorization_kind": "independent_sdk_retest_v1",
                "new_plan_id": plan["id"],
                "allowed_model": plan["provider_profile"]["model"],
                "provider_profile": copy.deepcopy(plan["provider_profile"]),
                "allowed_start_frame": plan["start_frame"],
                "allowed_end_frame": plan["end_frame"],
                "graph_sha256": config["sha256"],
                "old_request_not_resent": True,
            }
            for lock in unknown
        ]
        plan["acknowledged_unknown_calls_sha256"] = digest(plan["acknowledged_unknown_calls"])
    prepared = {"plan": plan, "graph_config": config, "input_report": report}
    if payload.reuse_upload_call_id:
        prepared["prepared_evidence"] = reused_evidence(plan, payload.reuse_upload_call_id)
    prepared["sha256"] = digest(prepared)
    folder = data_root() / "autonomous_previews"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{plan['id']}.json").open("x", encoding="utf-8") as stream:
        stream.write(encode(prepared))
    return {
        "plan_id": plan["id"],
        "preview_sha256": prepared["sha256"],
        "input_id": plan["input_id"],
        "input_files": plan["input_hashes"],
        "configuration_revision": config["revision"],
        "graph_sha256": config["sha256"],
        "prompt_sha256": plan["system_prompts"]["sha256"],
        "model": plan["provider_profile"]["model"],
        "thinking_level": plan["thinking_level"],
        "agent_runtime": RUNTIME,
        "sdk_protocol": plan["sdk_protocol"],
        "range_seconds": [plan["source_start_seconds"], plan["source_end_seconds"]],
        "frame_count": plan["end_frame"],
        "output_layout": plan["output_layout"],
        "behaviors": [
            {"id": b["content"]["behavior_id"], "name": b["content"]["display_name"]}
            for b in plan["behaviors"]
        ],
        "cloud_destination": {key: settings[key] for key in ("project_id", "bucket_name")},
        "budget_usd": payload.budget_usd,
        "pricing": plan["pricing"],
        "agent_recovery_policy": RECOVERY_POLICY,
        "agent_repair_policy": plan["agent_repair_policy"],
        "agent_protocol_repair": plan.get("agent_protocol_repair"),
        **(
            {k: plan[k] for k in ("agent_fault_policy", "sdk_protocol", "diagnostic_scope")}
            if payload.enable_gemini_supervisor
            else {}
        ),
        "recovery_rules": [
            r
            for r in RECOVERY_RULES
            if not payload.enable_protocol_repair or not r.startswith("付费结果或费用未知")
        ]
        + (
            agent_repair.RULES
            if payload.enable_protocol_repair
            else FAULT_RULES
            if payload.enable_gemini_supervisor
            else []
        )
        + (
            ["素材元数据GET失败交给Gemini；模型可决定重读同一对象一次，仍失败停止，不上传或重发生成。"]
            if plan.get("preparation_fault_policy")
            else []
        ),
        "preparation_fault_policy": plan.get("preparation_fault_policy"),
        "unknown_calls": unknown,
        "independent_retest": payload.independent_retest,
        "acknowledged_unknown_calls": plan.get("acknowledged_unknown_calls", []),
        "acknowledged_unknown_calls_sha256": plan.get("acknowledged_unknown_calls_sha256"),
        "can_confirm": not unknown or payload.independent_retest,
        "provider_called": False,
        "queued": False,
        "reused_cloud_video": prepared.get("prepared_evidence", {}).get("cloud_reuse"),
    }


@router.post("/conversations/{conversation_id}/autonomous-agent/confirm")
def confirm(conversation_id: str, payload: Confirm):
    path = data_root() / "autonomous_previews" / f"{payload.plan_id}.json"
    if not path.is_file():
        raise DomainError("冻结预览不存在，请重新准备本轮计划。", "NOT_FOUND", 404)
    prepared = json.loads(path.read_text(encoding="utf-8"))
    if prepared.get("plan", {}).get("output_layout") != LAYOUT:
        raise DomainError(
            "旧预览未包含按行为分类的输出规则，请重新生成计划。", "AUTONOMOUS_CONFIG_REQUIRED", 409
        )
    if (
        prepared.get("sha256") != payload.preview_sha256
        or digest({key: value for key, value in prepared.items() if key != "sha256"})
        != payload.preview_sha256
        or prepared["plan"]["id"] != payload.plan_id
        or prepared["plan"]["conversation_id"] != conversation_id
    ):
        raise DomainError("确认内容与冻结的本轮计划不一致，未排队。", "AUTONOMOUS_PREVIEW_CHANGED", 409)
    with connect() as db:
        current = require_conversation(db, conversation_id)
        if current["input_id"] != prepared["plan"]["input_id"]:
            raise DomainError("会话素材已改变，未排队；请重新预览。", "INPUT_CHANGED", 409)
        unknown = overlapping_unknown_calls(db, prepared["plan"])
        acknowledgements = prepared["plan"].get("acknowledged_unknown_calls", [])
        if acknowledgements:
            if not payload.accept_duplicate_charge_risk:
                raise DomainError(
                    "本轮是新的独立复测；必须另行明确接受旧未知请求造成的重复计费风险。",
                    "INDEPENDENT_RETEST_CONFIRM_REQUIRED",
                    409,
                )
            if unknown != prepared["plan"].get("independent_retest_unknown_calls"):
                raise DomainError(
                    "未知请求清单或其指纹已变化，请重新生成独立复测预览。",
                    "INDEPENDENT_RETEST_LOCKS_CHANGED",
                    409,
                )
        elif unknown:
            raise DomainError(
                "同一素材范围仍有未知付费请求；本入口不会复用旧许可或自动重发。", "RUN_UNKNOWN_SCOPE", 409
            )
    run = behavior_test.enqueue_autonomous(
        conversation_id,
        prepared,
        {
            "preview_sha256": payload.preview_sha256,
            "authorize_cloud": payload.authorize_cloud,
            "request_id": payload.request_id,
            **({"accept_duplicate_charge_risk": True} if acknowledgements else {}),
        },
    )
    return {"run": run, "preview_sha256": payload.preview_sha256}


@router.post("/conversations/{conversation_id}/runs/{run_id}/autonomous-agent/continue-gate")
def continue_gate(conversation_id: str, run_id: str, payload: ContinueGate):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = require_conversation(db, conversation_id)
        row = db.execute(
            "SELECT * FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
        ).fetchone()
        if row is None:
            raise DomainError("本对话中的运行不存在。", "NOT_FOUND", 404)
        snapshot = behavior_test.snapshot_for_test(run_id)
        record = json.loads(row["record"])
        if (
            snapshot["plan"].get("agent_runtime") != RUNTIME
            or record.get("authorized_plan_sha256") != snapshot["authorization_sha256"]
            or record.get("authorization_sha256") != snapshot["authorization_sha256"]
            or payload.graph_digest != snapshot["graph_digest"]
        ):
            raise DomainError("本确认仅适用于本轮已授权的SDK智能体流程。", "AGENT_GATE_INVALID", 409)
        if row["cancel_requested"]:
            raise DomainError("任务已停止，不能继续人工节点。", "RUN_CANCELLED", 409)
        if current["input_id"] != snapshot["plan"]["input_id"]:
            raise DomainError("当前素材已改变，未继续本轮流程。", "INPUT_CHANGED", 409)
        if unresolved_scope(db, snapshot["plan"]):
            raise DomainError("同源范围有未知付费请求，人工节点确认不会重发。", "RUN_UNKNOWN_SCOPE", 409)
        if (
            record.get("confirmed_agent_gate_kind") == "human_review"
            and record.get("confirmed_interrupt_id") == payload.interrupt_id
            and record.get("confirmed_agent_gate_interrupt_id") == payload.interrupt_id
            and row["state"] in {"queued", "running", "analyzing", "preparing", "exporting"}
        ):
            return run_dict(db, row)
        if row["state"] not in {"awaiting_confirmation", "awaiting_human_review", "interrupted"}:
            raise DomainError("本运行没有可继续的人工确认点。", "AGENT_GATE_BLOCKED", 409)
        actual = trace(run_id)
        interrupts = actual["interrupts"]
        if any(item["value"].get("kind") == "human_event_review" for item in interrupts):
            raise DomainError("逐片人工审核须提交审核决定，通用继续不能代替。", "OUTPUT_REVIEW_REQUIRED", 409)
        if (
            len(interrupts) != 1
            or interrupts[0]["id"] != payload.interrupt_id
            or interrupts[0]["value"].get("kind") != "human_review"
        ):
            raise DomainError("当前人工确认点已改变，请刷新后重新核对。", "GRAPH_INTERRUPT_STALE", 409)
        record.update(
            confirmed_interrupt_id=payload.interrupt_id,
            confirmed_agent_gate_interrupt_id=payload.interrupt_id,
            confirmed_agent_gate_kind="human_review",
            agent_gate_confirmed_at=now(),
            phase_label="已确认当前流程人工节点，等待后台Gemini继续",
        )
        db.execute(
            "UPDATE analysis_runs SET state='queued',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        audit(
            db,
            "confirm_autonomous_agent_human_gate",
            run_id,
            {
                "graph_digest": payload.graph_digest,
                "interrupt_id": payload.interrupt_id,
                "kind": "human_review",
                "authorization_sha256": snapshot["authorization_sha256"],
                "provider_called": False,
            },
        )
        return run_dict(db, db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone())
