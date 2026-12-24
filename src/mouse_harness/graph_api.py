"""Offline-only graph editing, synthetic fixtures and durable human confirmation."""

import json

from fastapi import APIRouter
from pydantic import Field

from .conversation_api import _saved
from .conversation_intent import definitions, make_plan, parse_intent
from .conversation_store import add_message, require_conversation, run_dict, view
from .domain import DomainError
from .graph_definition import Strict, SUPPORTED_VERSIONS, four_stage_draft, output_review_draft, validate
from .graph_planning import persist_offline_run
from .graph_runtime import drive, preview, trace
from .graph_store import config_view, save_config
from .offline_fixture import NOTICE, create_material
from .store import audit, connect, encode, now, uid
from .workflow_prompts import digest
from .visual_prompt_profiles import SOURCE_SHA256, VERSION as VISUAL_PROMPT_VERSION, presets

router = APIRouter(prefix="/api/v1")


class Content(Strict):
    content: dict


class Publish(Content):
    expected_revision: int = Field(strict=True, ge=0)


class Plan(Strict):
    text: str = Field(min_length=1, max_length=8000)
    expected_config_revision: int = Field(strict=True, ge=0)
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")


class Confirm(Strict):
    graph_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm_offline: bool = Field(strict=True)
    interrupt_id: str = Field(min_length=1, max_length=160)


def require_run(db, conversation_id, run_id):
    from .behavior_test import VERSION as REAL_TEST_VERSION

    require_conversation(db, conversation_id)
    row = db.execute(
        "SELECT * FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
    ).fetchone()
    if row is None or json.loads(row["snapshot"]).get("analysis_contract") not in SUPPORTED_VERSIONS | {
        REAL_TEST_VERSION
    }:
        raise DomainError("离线图运行不存在。", "NOT_FOUND", 404)
    return row


@router.get("/graph/config")
def get_config():
    with connect() as db:
        return config_view(db)


@router.get("/graph/model-prompt-presets")
def model_prompt_presets():
    return {
        "version": VISUAL_PROMPT_VERSION,
        "source_sha256": SOURCE_SHA256,
        "model_prompting": presets(),
        "draft_only": True,
        "provider_called": False,
    }


@router.post("/graph/config/validate")
def validate_config(payload: Content):
    config = validate(payload.content)
    compiled = preview(config)
    return {
        "valid": True,
        "sha256": digest(config),
        "nodes": len(config["nodes"]),
        "edges": len(config["edges"]),
        "compiled_nodes": compiled["nodes"],
        "compiled": compiled,
    }


@router.post("/graph/output-review-draft")
def prepare_output_review_draft(payload: Content):
    return {"content": output_review_draft(payload.content), "provider_called": False}


@router.post("/graph/four-stage-draft")
def prepare_four_stage_draft(payload: Content):
    return {"content": four_stage_draft(payload.content), "provider_called": False}


@router.post("/graph/fault-supervisor-draft")
def prepare_fault_supervisor_draft(payload: Content):
    from .agent_faults import draft

    return {"content": draft(payload.content), "provider_called": False}


@router.post("/graph/shared-video-draft")
def prepare_shared_video_draft(payload: Content):
    from .video_context import draft

    return {"content": draft(payload.content), "provider_called": False}


@router.put("/graph/config")
def publish(payload: Publish):
    # Validate actual StateGraph compilation before immutable publication.
    preview(validate(payload.content))
    return save_config(payload.expected_revision, payload.content)


@router.post("/conversations/{conversation_id}/graph-fixture")
def add_fixture(conversation_id: str):
    with connect() as db:
        conversation = require_conversation(db, conversation_id)
    report = create_material()
    identifier = uid()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_conversation(db, conversation_id)
        db.execute(
            "INSERT INTO inputs VALUES(?,?,?,?)",
            (identifier, conversation["project_id"], encode(report), now()),
        )
        db.execute(
            "INSERT INTO graph_fixtures VALUES(?,?,?,?)",
            (identifier, conversation["project_id"], encode(report["files"]), now()),
        )
        db.execute(
            "UPDATE conversations SET input_id=?,updated_at=? WHERE id=?",
            (identifier, now(), conversation_id),
        )
        add_message(
            db,
            conversation_id,
            "assistant",
            "已添加本地生成的彩色形状和轨迹测试素材。" + NOTICE,
            metadata={"attachment_input_id": identifier, "execution_mode": "offline_fixture"},
        )
        audit(db, "create_offline_graph_fixture", identifier, {"conversation_id": conversation_id})
        return view(db, conversation_id)


@router.post("/conversations/{conversation_id}/graph-plan")
def prepare_plan(conversation_id: str, payload: Plan):
    signature = digest(payload.model_dump(exclude={"request_id"}))
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        conversation = require_conversation(db, conversation_id)
        old = db.execute(
            "SELECT * FROM analysis_runs WHERE conversation_id=? AND request_id=?",
            (conversation_id, payload.request_id),
        ).fetchone()
        if old:
            if json.loads(old["record"]).get("request_sha256") != signature:
                raise DomainError("此请求编号已经用于其他要求。", "IDEMPOTENCY_CONFLICT", 409)
            return {"run": run_dict(db, old), "conversation": view(db, conversation_id)}
        config = config_view(db)
        if config["revision"] != payload.expected_config_revision:
            raise DomainError("配置已有新版本，请刷新后准备计划。", "VERSION_CONFLICT", 409)
        source = db.execute(
            "SELECT i.report,f.manifest FROM inputs i JOIN graph_fixtures f ON f.input_id=i.id AND f.project_id=i.project_id WHERE i.id=? AND i.project_id=?",
            (conversation["input_id"], conversation["project_id"]),
        ).fetchone()
        if not source:
            raise DomainError(
                "离线验收只允许本页生成的合成素材；请先添加合成测试素材。真实素材不会送入模拟分析。",
                "OFFLINE_FIXTURE_REQUIRED",
            )
        report = json.loads(source["report"])
        if report["files"] != json.loads(source["manifest"]):
            raise DomainError("合成素材登记已经改变。", "FIXTURE_INVALID")
        report["id"] = conversation["input_id"]
        available = definitions(_saved(db))
        intent = parse_intent(payload.text, available)
        plan, reply = make_plan(
            intent,
            report,
            available,
            "本地合成夹具，无云端上传",
            evidence_mode=config["content"].get("evidence_mode"),
        )
        if not plan:
            raise DomainError(reply, "PLAN_CLARIFICATION")
        identifier = persist_offline_run(
            db, conversation, plan, report, config, payload.request_id, signature, text=payload.text
        )
    drive(identifier, initial=True)
    with connect() as db:
        return {
            "run": run_dict(db, require_run(db, conversation_id, identifier)),
            "conversation": view(db, conversation_id),
        }


@router.get("/conversations/{conversation_id}/runs/{run_id}/graph")
def get_trace(conversation_id: str, run_id: str):
    with connect() as db:
        require_run(db, conversation_id, run_id)
    return trace(run_id)


@router.post("/conversations/{conversation_id}/runs/{run_id}/graph/confirm")
def confirm_run(conversation_id: str, run_id: str, payload: Confirm):
    if not payload.confirm_offline:
        raise DomainError("请明确确认离线验收。", "GRAPH_CONFIRM_REQUIRED")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = require_run(db, conversation_id, run_id)
        snapshot = json.loads(row["snapshot"])
        if payload.graph_digest != snapshot["graph_digest"]:
            raise DomainError("确认的流程哈希与冻结计划不符。", "GRAPH_CONFIRM_INVALID", 409)
        if row["cancel_requested"]:
            raise DomainError("任务已取消，不再恢复。", "RUN_CANCELLED", 409)
        current = require_conversation(db, conversation_id)
        if current["input_id"] != snapshot["plan"]["input_id"]:
            raise DomainError("当前素材已改变，请重新准备计划。", "PLAN_CONFLICT", 409)
        record = json.loads(row["record"])
        if record.get("confirmed_interrupt_id") == payload.interrupt_id and row["state"] != "interrupted":
            # Retrying an earlier confirmation must never approve a later gate.
            return run_dict(db, row)
        if row["state"] not in {"awaiting_confirmation", "interrupted"}:
            raise DomainError("此运行不能通过确认自动重试。", "GRAPH_RESUME_BLOCKED", 409)
        actual = trace(run_id)
        if any(item["value"].get("kind") == "human_event_review" for item in actual["interrupts"]):
            raise DomainError("此断点需要逐片审核决定，通用继续确认不能替代。", "OUTPUT_REVIEW_REQUIRED")
        if snapshot["execution_mode"] != "offline_fixture":
            raise DomainError("真实测试不能用离线确认授权或重新派发。", "GRAPH_CONFIRM_INVALID")
        if payload.interrupt_id not in {item["id"] for item in actual["interrupts"]}:
            raise DomainError("人工确认点已变化，请重新核对当前断点。", "GRAPH_INTERRUPT_STALE", 409)
        record.update(
            phase_label="离线确认已记录，等待LangGraph继续",
            offline_confirmed_at=now(),
            confirmed_interrupt_id=payload.interrupt_id,
        )
        db.execute(
            "UPDATE analysis_runs SET state='queued',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        audit(
            db,
            "confirm_offline_graph",
            run_id,
            {
                "graph_digest": payload.graph_digest,
                "interrupt_id": payload.interrupt_id,
                "cloud_authorized": False,
            },
        )
        return run_dict(db, require_run(db, conversation_id, run_id))
