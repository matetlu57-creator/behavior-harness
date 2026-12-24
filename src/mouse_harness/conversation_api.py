"""Conversation planning, explicit cloud dispatch authorization and durable result downloads."""

import hashlib
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from .candidate_provider import cloud_settings, pricing_snapshot
from .conversation_recovery import recover
from .config import data_root, legacy_cloud_allowed
from .conversation_intent import definitions, make_plan, parse_intent
from .conversation_store import TERMINAL, add_message, require_conversation, run_dict, view, unresolved_scope
from .domain import DomainError
from .delivery import archive_response, ready_run_archive, verified_file_response
from .store import audit, connect, encode, now, uid, version_dict
from .provider_profile import current_profile
from .workflow_status import workflow_status
from .workflow_prompts import freeze_prompts

router = APIRouter(prefix="/api/v1")


@router.get("/harness/workflow")
def get_workflow_status(conversation_id: str | None = None):
    return workflow_status(conversation_id)


@router.get("/harness/system-prompts")
def system_prompts():
    with connect() as db:
        from .graph_definition import prompt_pack
        from .graph_store import config_view

        config = config_view(db)
        if config["content"].get("identity_policy") == "preserve_visual_ids":
            return prompt_pack(config["content"], config["revision"])
        published = [
            version_dict(r)
            for r in db.execute(
                "SELECT v.* FROM versions v WHERE kind='prompt' AND version=(SELECT MAX(version) FROM versions w WHERE w.kind=v.kind AND w.entity_id=v.entity_id)"
            )
        ]
    return freeze_prompts(published)


@router.get("/conversations/{conversation_id}/runs/{run_id}/trace")
def workflow_trace(conversation_id: str, run_id: str):
    from .harness_state import trace

    with connect() as db:
        require_conversation(db, conversation_id)
        if not db.execute(
            "SELECT id FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
        ).fetchone():
            raise DomainError("运行不存在。", "NOT_FOUND", 404)
        return trace(db, run_id)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateConversation(Strict):
    title: str = Field(default="新对话", min_length=1, max_length=80)


class MessageInput(Strict):
    text: str = Field(min_length=1, max_length=8000)
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")


class AttachmentInput(Strict):
    input_id: str = Field(min_length=1, max_length=80)


class StartRun(Strict):
    plan_id: str = Field(min_length=1, max_length=80)
    budget_usd: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False)
    authorize_cloud: Literal[True]
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")


def _saved(db):
    seen = {}
    for row in db.execute(
        "SELECT * FROM versions WHERE kind='behavior' AND entity_id='default' ORDER BY version DESC"
    ):
        value = version_dict(row)
        seen.setdefault(value["content"]["behavior_id"], value)
    return list(seen.values())


def _previous_intent(db, conversation_id):
    for row in db.execute(
        "SELECT metadata FROM conversation_messages WHERE conversation_id=? AND role='user' ORDER BY rowid DESC",
        (conversation_id,),
    ):
        metadata = json.loads(row[0])
        if metadata.get("intent"):
            return metadata["intent"]
    return None


def _prepare_reply(db, conversation, intent):
    report = None
    if conversation["input_id"]:
        row = db.execute(
            "SELECT report FROM inputs WHERE id=? AND project_id=?",
            (conversation["input_id"], conversation["project_id"]),
        ).fetchone()
        if row:
            report = {"id": conversation["input_id"], **json.loads(row[0])}
    try:
        settings = cloud_settings()
        destination = f"Vertex AI · 项目 {settings['project_id']} · 私有 gs://{settings['bucket_name']}/conversation-analysis/；生命周期删除资格为 1 天，异步执行"
    except DomainError:
        settings, destination = None, "尚未配置私有 Cloud Storage，请先检查高级设置中的云端配置"
    plan, reply = make_plan(intent, report, definitions(_saved(db)), destination)
    if plan:
        plan["system_prompts"] = freeze_prompts(
            [
                version_dict(r)
                for r in db.execute(
                    "SELECT v.* FROM versions v WHERE kind='prompt' AND version=(SELECT MAX(version) FROM versions w WHERE w.kind=v.kind AND w.entity_id=v.entity_id)"
                )
            ]
        )
        plan["cloud_settings"] = settings
        plan["conversation_id"] = conversation["id"]
        if not legacy_cloud_allowed():
            from .graph_definition import BEHAVIOR_VERSION, DATASET_VERSION, prompt_pack
            from .graph_store import config_view

            config = config_view(db)
            if config["content"].get("identity_policy") == "preserve_visual_ids":
                plan.update(
                    identity_policy="preserve_visual_ids",
                    system_prompts=prompt_pack(config["content"], config["revision"]),
                    workflow={
                        "version": DATASET_VERSION
                        if config["content"].get("export_profile")
                        else BEHAVIOR_VERSION,
                        "limits": config["content"]["limits"],
                        "tool_names": ["read_tracks", "read_task_memory", "request_evidence"],
                    },
                )
                if config["content"].get("model_prompting"):
                    from .graph_planning import apply_prompt_profile

                    apply_prompt_profile(plan, config["content"], config["revision"])
                plan["summary"] = (
                    f"分析 {', '.join(plan['behavior_names'])}；范围 {plan['source_start_seconds']:.3f}–{plan['source_end_seconds']:.3f} 秒。准备视频与原始轨迹→按提示词识别→精查裁剪边界→工具裁剪和四文件导出。保留原始跟踪ID，不进行身份修正。"
                )
                if config["content"].get("export_profile"):
                    plan["summary"] += (
                        " 输出另经程序审核→逐片人工审核→生成新的审核版本；未审核候选不作为正式训练数据。"
                    )
                reply = (
                    plan["summary"]
                    + "\n本次只准备计划，尚未上传或调用模型；可在LangGraph面板编辑提示词、流程并进行离线验收。"
                )
        db.execute(
            "INSERT INTO conversation_plans VALUES(?,?,?,?,?)",
            (plan["id"], conversation["id"], plan["input_id"], encode(plan), plan["created_at"]),
        )
    add_message(db, conversation["id"], "assistant", reply, metadata={"plan_id": plan["id"]} if plan else {})


@router.get("/conversations")
def list_conversations():
    with connect() as db:
        return [
            dict(row)
            for row in db.execute(
                "SELECT id,title,project_id,created_at,updated_at FROM conversations ORDER BY updated_at DESC,rowid DESC"
            )
        ]


@router.post("/conversations")
def create_conversation(payload: CreateConversation):
    if not payload.title.strip():
        raise DomainError("对话名称不能为空。")
    identifier, project = uid(), uid()
    stamp = now()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?)",
            (project, "对话素材 · " + payload.title.strip(), "offline", stamp),
        )
        db.execute(
            "INSERT INTO conversations VALUES(?,?,?,?,?,?)",
            (identifier, project, payload.title.strip(), None, stamp, stamp),
        )
        audit(db, "create_conversation", identifier, {"project_id": project})
        return require_conversation(db, identifier)


@router.get("/conversations/{conversation_id}")
def conversation(conversation_id: str):
    with connect() as db:
        return view(db, conversation_id)


@router.post("/conversations/{conversation_id}/messages")
def message(conversation_id: str, payload: MessageInput):
    if not payload.text.strip():
        raise DomainError("请输入要分析的行为或问题。")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = require_conversation(db, conversation_id)
        old = db.execute(
            "SELECT content FROM conversation_messages WHERE conversation_id=? AND request_id=?",
            (conversation_id, payload.request_id),
        ).fetchone()
        if old:
            if old[0] != payload.text:
                raise DomainError("此消息编号已用于其他内容，原消息没有覆盖。", "IDEMPOTENCY_CONFLICT", 409)
            return view(db, conversation_id)
        if payload.text.strip().rstrip("？?。") in {
            "进度",
            "进度怎么样",
            "分析进度",
            "结果呢",
            "分析完了吗",
            "现在怎么样了",
        }:
            add_message(db, conversation_id, "user", payload.text, request_id=payload.request_id)
            last_run = db.execute(
                "SELECT * FROM analysis_runs WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if last_run:
                record = run_dict(db, last_run)
                reply = (
                    f"当前进度：{record['phase_label']}。已处理 {record.get('coverage_seconds', 0):.3f} 秒，模型已派发 {record.get('provider_calls', 0)} 次，已登记 {len(record['artifacts'])} 个片段。"
                    + (record.get("error_message") or "结果会在本对话中显示，候选需要复核。")
                )
            else:
                reply = "还没有开始分析。请上传同一视频的三个输入文件，告诉我目标行为和范围，再确认本轮上传与预算。"
            add_message(db, conversation_id, "assistant", reply)
            return view(db, conversation_id)
        available = definitions(_saved(db))
        intent = parse_intent(payload.text, available, _previous_intent(db, conversation_id))
        if payload.text.strip() in {"继续", "继续分析", "接着分析"}:
            previous_run = db.execute(
                "SELECT * FROM analysis_runs WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if previous_run:
                prior = json.loads(previous_run["snapshot"])["plan"]
                completed = json.loads(previous_run["record"]).get("coverage_seconds", 0)
                if previous_run["state"] == "budget_paused" and prior["input_id"] == current["input_id"]:
                    intent = dict(prior["intent"])
                    intent["range"] = [prior["source_start_seconds"] + completed, prior["source_end_seconds"]]
        add_message(
            db,
            conversation_id,
            "user",
            payload.text,
            metadata={"intent": intent},
            request_id=payload.request_id,
        )
        if current["title"] == "新对话":
            db.execute(
                "UPDATE conversations SET title=? WHERE id=?", (payload.text.strip()[:36], conversation_id)
            )
        _prepare_reply(db, current, intent)
        return view(db, conversation_id)


@router.post("/conversations/{conversation_id}/attachments")
def attach(conversation_id: str, payload: AttachmentInput):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = require_conversation(db, conversation_id)
        row = db.execute(
            "SELECT report FROM inputs WHERE id=? AND project_id=?", (payload.input_id, current["project_id"])
        ).fetchone()
        if row is None:
            raise DomainError("上传素材不属于当前对话。", "NOT_FOUND", 404)
        report = json.loads(row[0])
        if not report.get("valid") or not report.get("input_complete") or report.get("is_reference_sample"):
            raise DomainError("请上传有效、完整的原视频、tracks.json 和 metadata.json。")
        if current["input_id"] == payload.input_id:
            return view(db, conversation_id)
        db.execute(
            "UPDATE conversations SET input_id=?,updated_at=? WHERE id=?",
            (payload.input_id, now(), conversation_id),
        )
        add_message(
            db,
            conversation_id,
            "user",
            "已添加本机素材：" + "、".join(item["name"] for item in report["files"]),
            metadata={"attachment_input_id": payload.input_id},
        )
        previous = _previous_intent(db, conversation_id)
        if previous:
            _prepare_reply(db, {**current, "input_id": payload.input_id}, previous)
        else:
            add_message(
                db,
                conversation_id,
                "assistant",
                "三文件已在本机登记。我会核验视频与轨迹的时间对应。你希望找哪些行为？例如“找出理毛和站立片段”或“先分析前 30 秒的追逐”。",
            )
        return view(db, conversation_id)


@router.post("/conversations/{conversation_id}/runs")
def start_run(conversation_id: str, payload: StartRun):
    signature = hashlib.sha256(encode(payload.model_dump(exclude={"request_id"})).encode()).hexdigest()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = require_conversation(db, conversation_id)
        old = db.execute(
            "SELECT * FROM analysis_runs WHERE conversation_id=? AND request_id=?",
            (conversation_id, payload.request_id),
        ).fetchone()
        if old:
            if json.loads(old["record"])["request_sha256"] != signature:
                raise DomainError("此分析编号已用于不同计划或预算。", "IDEMPOTENCY_CONFLICT", 409)
            return run_dict(db, old)
        if not legacy_cloud_allowed():
            raise DomainError(
                "当前为LangGraph离线迁移验收，云端运行暂停；请使用合成素材离线工作流。", "CLOUD_PAUSED", 409
            )
        row = db.execute(
            "SELECT content FROM conversation_plans WHERE id=? AND conversation_id=?",
            (payload.plan_id, conversation_id),
        ).fetchone()
        last = db.execute(
            "SELECT id FROM conversation_plans WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if row is None:
            raise DomainError("分析计划不存在。", "NOT_FOUND", 404)
        plan = json.loads(row[0])
        if not last or last[0] != payload.plan_id or current["input_id"] != plan["input_id"]:
            raise DomainError("素材或分析要求已有更新，请确认最新计划。", "PLAN_CONFLICT", 409)
        if db.execute("SELECT id FROM analysis_runs WHERE plan_id=?", (payload.plan_id,)).fetchone():
            raise DomainError(
                "此计划已提交；请刷新查看原运行，不会重复调用模型。", "IDEMPOTENCY_CONFLICT", 409
            )
        if plan.get("provider_profile") != current_profile():
            raise DomainError(
                "视频API配置已更新，请重新发送分析要求，核对v1beta1动态浏览计划后再确认。",
                "PLAN_CONFLICT",
                409,
            )
        settings = cloud_settings()
        if plan.get("cloud_settings") != settings:
            raise DomainError("私有云配置已改变，请重新发送分析要求并确认目的地。", "PLAN_CONFLICT", 409)
        # A new request/plan/conversation must not erase a previous unknown paid dispatch.
        if unresolved_scope(db, plan):
            raise DomainError(
                "相同素材范围存在结果或费用未知的原请求，不能以新计划重发。请先核对原运行。",
                "OUTCOME_UNKNOWN_SCOPE",
                409,
            )
        input_row = db.execute(
            "SELECT report FROM inputs WHERE id=? AND project_id=?", (plan["input_id"], current["project_id"])
        ).fetchone()
        prompts = [
            version_dict(row)
            for row in db.execute(
                "SELECT v.* FROM versions v WHERE kind='prompt' AND version=(SELECT MAX(version) FROM versions w WHERE w.kind=v.kind AND w.entity_id=v.entity_id)"
            )
        ]
        snapshot = {
            "plan": plan,
            "input_report": json.loads(input_row[0]),
            "budget_usd": payload.budget_usd,
            "cloud_settings": settings,
            "pricing": pricing_snapshot(),
            "legacy_stage_prompts_reference": prompts,
            "authorization": "client_confirmed_exact_scope_and_budget",
            "authorization_at": now(),
            "analysis_contract": plan.get("workflow", {}).get("version", "visual_track_candidate_v1"),
            "identity_semantics": "ai_reviewed_local_identity"
            if plan.get("workflow")
            else "unverified_visual_track_id",
            "provider_profile": plan["provider_profile"],
            "workflow_version": plan.get("workflow", {}).get("version"),
        }
        identifier, stamp = uid(), now()
        record = {
            "phase_label": "已排队，等待本地证据校验",
            "request_sha256": signature,
            "budget_usd": payload.budget_usd,
            "provider_calls": 0,
            "coverage_seconds": 0,
            "requested_seconds": plan["source_end_seconds"] - plan["source_start_seconds"],
            "execution_mode": "vertex_ai",
            "result_status": "pending",
            "provider_profile": plan["provider_profile"],
        }
        db.execute(
            "INSERT INTO analysis_runs(id,conversation_id,plan_id,request_id,state,record,snapshot,reserved_usd,cost_usd,cancel_requested,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifier,
                conversation_id,
                payload.plan_id,
                payload.request_id,
                "queued",
                encode(record),
                encode(snapshot),
                0.0,
                0.0,
                0,
                stamp,
                stamp,
            ),
        )
        # Explicit columns keep schema changes from altering the consent boundary.
        add_message(
            db,
            conversation_id,
            "assistant",
            f"已收到本计划的云端上传授权，模型估算预算上限 ${payload.budget_usd:.2f}。现在开始核验素材，随后按范围上传派生证据；可以停止后续步骤。",
            metadata={"run_id": identifier},
        )
        audit(
            db,
            "authorize_conversation_analysis",
            identifier,
            {"plan_id": payload.plan_id, "budget_usd": payload.budget_usd, "input_id": plan["input_id"]},
        )
        return run_dict(db, db.execute("SELECT * FROM analysis_runs WHERE id=?", (identifier,)).fetchone())


@router.post("/conversations/{conversation_id}/runs/{run_id}/cancel")
def cancel_run(conversation_id: str, run_id: str):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_conversation(db, conversation_id)
        row = db.execute(
            "SELECT * FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
        ).fetchone()
        if row is None:
            raise DomainError("运行不存在。", "NOT_FOUND", 404)
        from .graph_definition import SUPPORTED_VERSIONS

        offline_graph = json.loads(row["snapshot"]).get("analysis_contract") in SUPPORTED_VERSIONS
        if row["state"] not in TERMINAL or offline_graph and row["state"] == "interrupted":
            state = (
                "cancelled"
                if row["state"] in {"queued", "awaiting_confirmation", "interrupted"}
                else row["state"]
            )
            db.execute(
                "UPDATE analysis_runs SET cancel_requested=1,state=?,updated_at=? WHERE id=?",
                (state, now(), run_id),
            )
            add_message(
                db,
                conversation_id,
                "assistant",
                "已请求停止本地后续节点；离线结果不会调用云端。"
                if offline_graph
                else "已请求停止后续步骤；已经发送的云请求可能继续完成或计费，不会自动重发。",
                metadata={"run_id": run_id},
            )
        return run_dict(db, db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone())


@router.post("/conversations/{conversation_id}/runs/{run_id}/recover-artifacts")
def recover_artifacts(conversation_id: str, run_id: str):
    recover(conversation_id, run_id)
    with connect() as db:
        return run_dict(
            db,
            db.execute(
                "SELECT * FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
            ).fetchone(),
        )


def _artifact(conversation_id, artifact_id, kind):
    with connect() as db:
        require_conversation(db, conversation_id)
        row = db.execute(
            "SELECT * FROM conversation_artifacts WHERE id=? AND conversation_id=?",
            (artifact_id, conversation_id),
        ).fetchone()
    if row is None:
        raise DomainError("结果文件不存在。", "NOT_FOUND", 404)
    path = Path(row["video_path" if kind == "video" else "archive_path"]).resolve()
    root = (data_root() / "conversation_exports").resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise DomainError("结果文件缺失或路径不合法，原记录保留。", "EXPORT_MISSING", 409)
    expected = row["video_sha256" if kind == "video" else "archive_sha256"]
    return verified_file_response(
        path,
        expected,
        media_type="video/mp4" if kind == "video" else "application/zip",
        filename=None if kind == "video" else f"behavior-{artifact_id[:12]}.zip",
    )


@router.api_route("/conversations/{conversation_id}/artifacts/{artifact_id}/video", methods=["GET", "HEAD"])
def preview(conversation_id: str, artifact_id: str):
    return _artifact(conversation_id, artifact_id, "video")


@router.api_route(
    "/conversations/{conversation_id}/artifacts/{artifact_id}/download", methods=["GET", "HEAD"]
)
def download(conversation_id: str, artifact_id: str):
    return _artifact(conversation_id, artifact_id, "zip")


@router.get("/conversations/{conversation_id}/runs/{run_id}/delivery")
def delivery_status(conversation_id: str, run_id: str, version: Literal["draft", "reviewed"] = "draft"):
    from .graph_api import require_run

    with connect() as db:
        require_run(db, conversation_id, run_id)
    try:
        return {"archive": ready_run_archive(run_id, version=version)}
    except DomainError as exc:
        if exc.code == "DELIVERY_NOT_ALLOWED":
            return {"archive": None}
        raise


@router.api_route("/conversations/{conversation_id}/runs/{run_id}/delivery/download", methods=["GET", "HEAD"])
def delivery_download(conversation_id: str, run_id: str, version: Literal["draft", "reviewed"] = "draft"):
    from .graph_api import require_run

    with connect() as db:
        require_run(db, conversation_id, run_id)
    return archive_response(run_id, version=version)
