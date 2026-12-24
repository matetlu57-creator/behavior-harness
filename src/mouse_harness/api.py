"""Loopback workspace for offline jobs, manual media exports and scoped provider evidence."""

import asyncio
import io
import hashlib
import json
import re
import shutil
import sqlite3
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .provider_profile import current_profile
from .behavior_catalog import behavior_presets
from .behavior_rules import validate_behavior_definition
from .behavior_prompts import all_prompt_defaults
from .prompting import freeze_prompt_composition, render_prompt_preview
from .clip_export import build_bundle
from .config import ROOT, SPEC, data_root, legacy_cloud_allowed
from .domain import (
    PROMPT_VARIABLES,
    REGISTRY,
    DomainError,
    JSON_NAMES,
    VIDEO_SUFFIXES,
    diff_text,
    inspect_inputs,
    input_size_limit,
    validate_prompt,
    validate_workflow,
)
from .store import audit, connect, encode, initialize, job_dict, latest, now, uid, version_dict
from .media_tools import media_tool_status
from .conversation_api import router as conversation_router
from .graph_api import router as graph_router
from .batch_api import router as batch_router
from .autonomous_agent_api import router as autonomous_agent_router


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectCreate(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    mode: Literal["mock", "offline"] = "mock"


class PathsInput(StrictModel):
    paths: list[str] = Field(min_length=1, max_length=4)


class VersionInput(StrictModel):
    expected_version: int = Field(ge=1)
    content: str | dict


class JobCreate(StrictModel):
    project_id: str
    budget_usd: float = Field(gt=0, le=100, allow_inf_nan=False)
    expected_workflow_version: int = Field(ge=1)
    expected_behavior_version: int = Field(ge=1)
    expected_prompt_versions: dict[str, int]
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")


class DraftInput(StrictModel):
    expected_revision: int = Field(ge=0)
    content: str | dict


class PromptPreviewInput(StrictModel):
    stage_id: str = Field(min_length=1, max_length=80)
    source: Literal["editor", "published"] = "editor"
    template: str | None = Field(default=None, max_length=60000)
    behavior: dict | None = None


class ExportParticipant(StrictModel):
    role_key: str = Field(min_length=1, max_length=80)
    role_name: str = Field(min_length=1, max_length=80)
    track_ids: list[Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=1, max_length=100)


class ClipExportInput(StrictModel):
    input_id: str = Field(min_length=1, max_length=80)
    start_frame: int | None = Field(default=None, strict=True, ge=0)
    end_frame: int | None = Field(default=None, strict=True, gt=0)
    start_seconds: float | None = Field(default=None, strict=True, ge=0, allow_inf_nan=False)
    end_seconds: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    behavior_id: str = Field(min_length=1, max_length=80)
    expected_behavior_version: int | None = Field(default=None, strict=True, ge=1)
    participants: list[ExportParticipant] = Field(default_factory=list, max_length=100)
    participant_track_ids: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(
        default=None, max_length=100
    )
    material_only: Literal[True]

    @model_validator(mode="after")
    def one_selection(self):
        if self.participant_track_ids is not None and self.participants:
            raise ValueError("参与者编号与旧版角色参数不能同时填写。")
        if self.behavior_id != self.behavior_id.strip() or any(ord(char) < 32 for char in self.behavior_id):
            raise ValueError("行为类别 ID 不能包含首尾空格或控制字符。")
        frames = self.start_frame is not None or self.end_frame is not None
        seconds = self.start_seconds is not None or self.end_seconds is not None
        if frames == seconds:
            raise ValueError("请只选择按帧或按秒裁剪，不能同时填写或全部留空。")
        start, end = (self.start_frame, self.end_frame) if frames else (self.start_seconds, self.end_seconds)
        if start is None or end is None or end <= start:
            raise ValueError("裁剪起止必须完整，结束位置须大于开始位置。")
        return self


def require_project(db, project_id):
    row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        raise DomainError("项目不存在，请刷新项目列表。", "NOT_FOUND", 404)
    return dict(row)


def require_job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise DomainError("任务不存在。", "NOT_FOUND", 404)
    return job_dict(row)


def save_version(kind, entity_id, payload):
    if kind == "prompt":
        validate_prompt(entity_id, payload.content)
    elif kind == "workflow":
        validate_workflow(payload.content)
    elif kind == "behavior":
        validate_behavior_definition(payload.content)
    else:
        raise DomainError("未知配置类型。", "NOT_FOUND", 404)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = latest(db, kind, entity_id)
        if old is None:
            raise DomainError("配置不存在。", "NOT_FOUND", 404)
        if old["version"] != payload.expected_version:
            raise DomainError(
                "其他页面已更新此配置。请刷新后重新编辑，原内容未覆盖。", "VERSION_CONFLICT", 409
            )
        version = old["version"] + 1
        db.execute(
            "INSERT INTO versions VALUES(?,?,?,?,?)",
            (kind, entity_id, version, encode(payload.content), now()),
        )
        db.execute(
            "UPDATE drafts SET content=?,revision=revision+1,updated_at=? WHERE kind=? AND entity_id=?",
            (encode(payload.content), now(), kind, entity_id),
        )
        audit(db, "publish_version", entity_id, {"kind": kind, "version": version})
        return latest(db, kind, entity_id)


@asynccontextmanager
async def lifespan(app):
    initialize()
    yield


def create_app():
    from .output_review_api import router as output_review_router

    app = FastAPI(title="小鼠行为 Harness · 离线外壳", version=__version__, lifespan=lifespan)
    app.include_router(conversation_router)
    app.include_router(graph_router)
    app.include_router(batch_router)
    app.include_router(autonomous_agent_router)
    app.include_router(output_review_router)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            parsed = urlparse(origin)
            if (
                parsed.scheme != "http"
                or parsed.hostname not in {"127.0.0.1", "localhost"}
                or (parsed.port not in {8765, 5173})
            ):
                return JSONResponse({"error_code": "ORIGIN_DENIED", "message": "只接受本地工作台操作。"}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return JSONResponse(
            {
                "error_code": exc.code,
                "message": exc.message,
                "affected_scope": request.url.path,
                "retryable": exc.status == 409
                and exc.code
                not in {
                    "EXPORT_INDEX_FAILED",
                    "EXPORT_CHANGED",
                    "EXPORT_MISSING",
                    "GRAPH_OUTCOME_UNKNOWN",
                    "BATCH_OUTCOME_UNKNOWN",
                },
                "suggested_action": "按页面提示检查输入或刷新版本。",
                "trace_id": uid(),
            },
            exc.status,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(
            {
                "error_code": "INVALID_INPUT",
                "message": "输入字段不合法，请检查必填项与数值范围。",
                "affected_scope": request.url.path,
                "retryable": False,
                "trace_id": uid(),
            },
            422,
        )

    @app.get("/api/v1/health")
    def health():
        with connect() as db:
            from .graph_store import config_view
            from .graph_definition import BEHAVIOR_VERSION, DATASET_VERSION, VERSION

            graph_config = config_view(db)["content"]
            graph_policy = graph_config.get("identity_policy", "repair")
            graph_version = (
                DATASET_VERSION
                if graph_config.get("export_profile")
                else BEHAVIOR_VERSION
                if graph_policy == "preserve_visual_ids"
                else VERSION
            )
            row = db.execute("SELECT value FROM runtime WHERE key='worker_heartbeat'").fetchone()
            analysis_row = db.execute(
                "SELECT value FROM runtime WHERE key='analysis_worker_heartbeat'"
            ).fetchone()
        heartbeat = row[0] if row else None
        alive = bool(
            heartbeat and (datetime.now(timezone.utc) - datetime.fromisoformat(heartbeat)).total_seconds() < 8
        )
        media = media_tool_status()
        analysis_alive = bool(
            analysis_row
            and (datetime.now(timezone.utc) - datetime.fromisoformat(analysis_row[0])).total_seconds() < 8
        )
        return {
            "status": "ok",
            "version": __version__,
            "database": "ready",
            "worker_alive": analysis_alive,
            "worker_heartbeat": analysis_row[0] if analysis_row else None,
            "legacy_worker_alive": alive,
            "legacy_worker_heartbeat": heartbeat,
            "conversation_analysis_ready": True,
            "conversation_provider_profile": current_profile(),
            "conversation_workflow_version": graph_version
            if graph_policy == "preserve_visual_ids"
            else "identity_first_v1",
            "graph_workflow_version": graph_version,
            "graph_execution_engine": "langgraph",
            "graph_offline_only": True,
            "batch_workflow_version": "vertex_batch_plan_v1",
            "batch_transport": "vertex_batch_fixture_v1",
            "batch_cloud_execution_enabled": False,
            "legacy_cloud_paused": not legacy_cloud_allowed(),
            "analysis_worker_alive": bool(
                analysis_row
                and (datetime.now(timezone.utc) - datetime.fromisoformat(analysis_row[0])).total_seconds() < 8
            ),
            "ffmpeg": bool(media.get("ffmpeg")),
            "ffprobe": bool(media.get("ffprobe")),
            "live_enabled": False,
            "provider": "vertex_candidate_adapter_requires_per_run_authorization",
        }

    @app.get("/api/v1/bootstrap")
    def bootstrap():
        with connect() as db:
            prompts = [
                version_dict(r)
                for r in db.execute("""SELECT v.* FROM versions v WHERE kind='prompt'
                AND version=(SELECT MAX(version) FROM versions w WHERE w.kind=v.kind AND w.entity_id=v.entity_id)
                ORDER BY entity_id""")
            ]
            saved_behaviors = {}
            for row in db.execute(
                "SELECT * FROM versions WHERE kind='behavior' AND entity_id='default' ORDER BY version DESC"
            ):
                item = version_dict(row)
                saved_behaviors.setdefault(item["content"]["behavior_id"], item)
            return {
                "prompts": prompts,
                "workflow": latest(db, "workflow", "default"),
                "behavior": latest(db, "behavior", "default"),
                "behavior_presets": behavior_presets(),
                "saved_behaviors": list(saved_behaviors.values()),
                "behavior_prompt_defaults": all_prompt_defaults(),
                "registry": list(REGISTRY.values()),
                "variables": PROMPT_VARIABLES,
                "live_enabled": False,
            }

    @app.get("/api/v1/projects")
    def projects():
        with connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM projects ORDER BY created_at DESC")]

    @app.post("/api/v1/projects")
    def create_project(payload: ProjectCreate):
        if not payload.name.strip():
            raise DomainError("请填写项目名称。")
        project_id = uid()
        with connect() as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?)",
                (project_id, payload.name.strip(), payload.mode, now()),
            )
            audit(db, "create_project", project_id, {"mode": payload.mode})
            return require_project(db, project_id)

    def register(project_id, paths, sample=False):
        with connect() as db:
            project = require_project(db, project_id)
            if not sample and project["mode"] != "offline":
                raise DomainError(
                    "用户素材请导入独立的真实素材登记项目；演示项目仅接受方案样例。",
                    "MATERIAL_MODE_CONFLICT",
                    409,
                )
        report = inspect_inputs(paths)
        report["is_reference_sample"] = sample
        report["material_class"] = "reference_fixture" if sample else "user_material"
        input_id = uid()
        with connect() as db:
            db.execute("INSERT INTO inputs VALUES(?,?,?,?)", (input_id, project_id, encode(report), now()))
            audit(db, "register_input", project_id, {"input_id": input_id, "files": len(paths)})
        return {"id": input_id, **report}

    @app.post("/api/v1/projects/{project_id}/inputs")
    def inputs(project_id: str, payload: PathsInput):
        return register(project_id, payload.paths)

    @app.post("/api/v1/projects/{project_id}/sample")
    def sample(project_id: str):
        with connect() as db:
            if require_project(db, project_id)["mode"] != "mock":
                raise DomainError("方案样例仅可载入演示项目。")
        return register(
            project_id,
            [
                str(SPEC / "fixtures/legacy_samples" / n)
                for n in ("tracks.json", "metadata.json", "annotation.json")
            ],
            True,
        )

    @app.post("/api/v1/projects/{project_id}/upload")
    async def upload(project_id: str, files: Annotated[list[UploadFile], File()]):
        folder, succeeded = None, False
        registration_started, completion_unknown = False, False
        try:
            with connect() as db:
                if require_project(db, project_id)["mode"] != "offline":
                    raise DomainError(
                        "用户素材请导入独立的真实素材登记项目；演示项目仅接受方案样例。",
                        "MATERIAL_MODE_CONFLICT",
                        409,
                    )
            names = [f.filename for f in files]
            reserved = {"CON", "PRN", "AUX", "NUL"} | {
                f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
            }
            if (
                not names
                or len(names) > 4
                or any(
                    not name
                    or name in {".", ".."}
                    or any(c in name for c in '/\\:<>"|?*')
                    or name.endswith((" ", "."))
                    or any(ord(c) < 32 for c in name)
                    or name.split(".", 1)[0].upper() in reserved
                    for name in names
                )
            ):
                raise DomainError("文件名不合法；请直接选择原视频、tracks.json 和 metadata.json。")
            if len({n.casefold() for n in names}) != len(names):
                raise DomainError("上传文件名不得重复。")
            video_names = [n for n in names if Path(n).suffix.lower() in VIDEO_SUFFIXES]
            if len(video_names) > 1 or any(n not in JSON_NAMES and n not in video_names for n in names):
                raise DomainError("仅接受一个原视频、tracks.json、metadata.json 和可选 annotation.json。")
            imports_root = (data_root() / "imports").resolve()
            created = imports_root / uid()
            created.mkdir(parents=True)
            # Mark ownership only after exclusive creation succeeded.
            folder = created
            paths = []
            for file in files:
                target = folder / file.filename
                size = 0
                with target.open("xb") as stream:
                    while chunk := await file.read(1024 * 1024):
                        size += len(chunk)
                        if size > input_size_limit(file.filename):
                            raise DomainError(f"{file.filename} 超过单文件大小限制。")
                        stream.write(chunk)
                paths.append(str(target))
            registration_started = True
            result = await run_in_threadpool(register, project_id, paths)
            succeeded = True
            return result
        except asyncio.CancelledError:
            # A worker thread can finish registration after its awaiting request is
            # cancelled. Keep its complete copies so a late DB commit stays usable.
            completion_unknown = registration_started
            raise
        finally:
            # Close every spool on validation errors, interrupted reads and success.
            # Synchronous close also runs when the request task is cancelled.
            try:
                close_error = None
                for file in files:
                    try:
                        file.file.close()
                    except OSError as exc:
                        close_error = close_error or exc
                if close_error is not None:
                    raise close_error
            finally:
                if folder is not None and not succeeded and not completion_unknown:
                    if folder.resolve().parent != imports_root:
                        raise RuntimeError("Import cleanup escaped its owned directory")
                    shutil.rmtree(folder)

    @app.get("/api/v1/projects/{project_id}/inputs/report")
    def input_report(project_id: str):
        with connect() as db:
            require_project(db, project_id)
            row = db.execute(
                "SELECT * FROM inputs WHERE project_id=? ORDER BY created_at DESC LIMIT 1", (project_id,)
            ).fetchone()
            return {"id": row["id"], **json.loads(row["report"])} if row else None

    @app.post("/api/v1/prompts/{entity_id}/versions")
    def publish_prompt(entity_id: str, payload: VersionInput):
        return save_version("prompt", entity_id, payload)

    @app.post("/api/v1/prompts/preview")
    def preview_prompt(payload: PromptPreviewInput):
        with connect() as db:
            system = latest(db, "prompt", "00_system")
            if payload.source == "published":
                if payload.template is not None or payload.behavior is not None:
                    raise DomainError("已发布预览只读取已发布版本，请勿混入编辑内容。")
                behavior = latest(db, "behavior", "default")
                prompt = latest(db, "prompt", payload.stage_id)
                if prompt is None:
                    raise DomainError("未知提示词阶段。", "NOT_FOUND", 404)
                template, definition, version = prompt["content"], behavior["content"], behavior["version"]
            else:
                if payload.template is None or payload.behavior is None:
                    raise DomainError("请先填写行为定义和阶段提示词，再预览当前编辑。")
                template, definition, version = payload.template, payload.behavior, None
        result = render_prompt_preview(
            payload.stage_id,
            template,
            definition,
            system_template=template if payload.stage_id == "00_system" else system["content"],
            behavior_version=version,
        )
        return {
            **result,
            "source": payload.source,
            "template_version": prompt["version"] if payload.source == "published" else None,
        }

    @app.post("/api/v1/behavior/versions")
    def publish_behavior(payload: VersionInput):
        return save_version("behavior", "default", payload)

    @app.post("/api/v1/workflows/validate")
    def workflow_validate(payload: dict):
        return validate_workflow(payload)

    @app.post("/api/v1/workflows/default/versions")
    def publish_workflow(payload: VersionInput):
        return save_version("workflow", "default", payload)

    @app.get("/api/v1/versions/{kind}/{entity_id}")
    def history(kind: str, entity_id: str):
        with connect() as db:
            rows = db.execute(
                "SELECT * FROM versions WHERE kind=? AND entity_id=? ORDER BY version DESC", (kind, entity_id)
            ).fetchall()
            return [version_dict(r) for r in rows]

    @app.get("/api/v1/drafts/{kind}/{entity_id}")
    def get_draft(kind: str, entity_id: str):
        with connect() as db:
            row = db.execute(
                "SELECT * FROM drafts WHERE kind=? AND entity_id=?", (kind, entity_id)
            ).fetchone()
            return {**dict(row), "content": json.loads(row["content"])} if row else None

    @app.post("/api/v1/drafts/{kind}/{entity_id}")
    def save_draft(kind: str, entity_id: str, payload: DraftInput):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if latest(db, kind, entity_id) is None:
                raise DomainError("配置不存在。", "NOT_FOUND", 404)
            row = db.execute(
                "SELECT revision FROM drafts WHERE kind=? AND entity_id=?", (kind, entity_id)
            ).fetchone()
            current = row[0] if row else 0
            if current != payload.expected_revision:
                raise DomainError("草稿已在其他页面更新，请重新载入。", "VERSION_CONFLICT", 409)
            if len(encode(payload.content)) > 100000:
                raise DomainError("草稿内容过长。")
            db.execute(
                "INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)",
                (kind, entity_id, current + 1, encode(payload.content), now()),
            )
            return {"revision": current + 1, "content": payload.content}

    @app.get("/api/v1/versions/{kind}/{entity_id}/diff")
    def version_diff(kind: str, entity_id: str, before: int, after: int):
        with connect() as db:
            rows = [
                db.execute(
                    "SELECT * FROM versions WHERE kind=? AND entity_id=? AND version=?", (kind, entity_id, v)
                ).fetchone()
                for v in (before, after)
            ]
            if any(r is None for r in rows):
                raise DomainError("版本不存在。", "NOT_FOUND", 404)
            return {"diff": diff_text(json.loads(rows[0]["content"]), json.loads(rows[1]["content"]))}

    @app.get("/api/v1/jobs")
    def jobs(project_id: str):
        with connect() as db:
            require_project(db, project_id)
            return [
                job_dict(r)
                for r in db.execute(
                    "SELECT * FROM jobs WHERE project_id=? ORDER BY created_at DESC", (project_id,)
                )
            ]

    @app.post("/api/v1/jobs")
    def create_job(payload: JobCreate):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            project = require_project(db, payload.project_id)
            existing = db.execute("SELECT * FROM jobs WHERE id=?", (payload.request_id,)).fetchone()
            if existing:
                job = job_dict(existing)
                if (
                    job["project_id"] != payload.project_id
                    or job["snapshot"]["request"] != payload.model_dump()
                ):
                    raise DomainError("请求 ID 已用于不同任务。", "IDEMPOTENCY_CONFLICT", 409)
                return job
            if not legacy_cloud_allowed():
                raise DomainError(
                    "旧固定演练已归档；请在对话页使用LangGraph离线工作流。", "LEGACY_WORKFLOW_PAUSED", 409
                )
            if project["mode"] != "mock":
                raise DomainError(
                    "真实项目暂不运行：API 模型尚未接入。请用独立演示项目试跑。", "LIVE_DISABLED", 409
                )
            input_row = db.execute(
                "SELECT * FROM inputs WHERE project_id=? ORDER BY created_at DESC LIMIT 1",
                (payload.project_id,),
            ).fetchone()
            if not input_row or not json.loads(input_row["report"])["valid"]:
                raise DomainError(
                    "请先导入有效 tracks.json 和 metadata.json，或载入方案样例。", "INPUT_NOT_READY", 409
                )
            if not json.loads(input_row["report"]).get("is_reference_sample"):
                raise DomainError(
                    "演练仅接受方案样例；用户素材登记不得进入 mock 队列。", "MATERIAL_MODE_CONFLICT", 409
                )
            workflow, behavior = latest(db, "workflow", "default"), latest(db, "behavior", "default")
            prompts = [
                version_dict(r)
                for r in db.execute("""SELECT v.* FROM versions v WHERE kind='prompt'
                AND version=(SELECT MAX(version) FROM versions w WHERE w.kind=v.kind AND w.entity_id=v.entity_id)""")
            ]
            if (
                workflow["version"] != payload.expected_workflow_version
                or behavior["version"] != payload.expected_behavior_version
                or {p["entity_id"]: p["version"] for p in prompts} != payload.expected_prompt_versions
            ):
                raise DomainError("配置有新版本，请刷新后再次创建任务。", "VERSION_CONFLICT", 409)
            validate_workflow(workflow["content"])
            snapshot = {
                "workflow": workflow,
                "behavior": behavior,
                "prompts": prompts,
                "input_id": input_row["id"],
                "input_report": json.loads(input_row["report"]),
                "budget_usd": payload.budget_usd,
                "request": payload.model_dump(),
                "target_behavior_id": behavior["content"]["behavior_id"],
                "provider": "mock",
                "snapshot_kind": "offline_rehearsal_not_inference",
                "prompt_composition": freeze_prompt_composition(behavior, prompts),
            }
            db.execute(
                "INSERT INTO jobs(id,project_id,state,snapshot,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (payload.request_id, payload.project_id, "queued", encode(snapshot), now(), now()),
            )
            audit(db, "create_mock_job", payload.request_id, {"input_id": input_row["id"]})
            return require_job(db, payload.request_id)

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str):
        with connect() as db:
            return require_job(db, job_id)

    @app.post("/api/v1/jobs/{job_id}/{action}")
    def control(job_id: str, action: Literal["pause", "resume", "cancel"]):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = require_job(db, job_id)
            state = job["state"]
            if action == "pause" and state in {"queued", "running"}:
                state = "paused"
            elif action == "resume" and state == "paused":
                state = "queued"
            elif action == "resume" and state == "budget_paused":
                raise DomainError(
                    "冻结的模拟预算或调用上限不足。请调整设置后创建新任务，旧账本保留。", "BUDGET_LIMIT", 409
                )
            elif action == "cancel" and state not in {"completed_mock", "cancelled"}:
                state = "cancelled"
            else:
                raise DomainError("当前状态不允许此操作。", "STATE_CONFLICT", 409)
            db.execute("UPDATE jobs SET state=?,updated_at=? WHERE id=?", (state, now(), job_id))
            audit(db, action, job_id, {"state": state})
            return require_job(db, job_id)

    @app.get("/api/v1/jobs/{job_id}/events")
    def logs(job_id: str, after: int = 0, limit: int = 100):
        with connect() as db:
            require_job(db, job_id)
            rows = db.execute(
                "SELECT * FROM job_logs WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?",
                (job_id, after, min(max(limit, 1), 200)),
            ).fetchall()
            return [dict(r) for r in rows]

    @app.get("/api/v1/projects/{project_id}/export/preflight")
    def preflight(project_id: str):
        with connect() as db:
            require_project(db, project_id)
        return {
            "allowed": False,
            "status": "pending",
            "blockers": [
                "API 模型尚未接入",
                "真实身份与行为结果未生成",
                "原视频解码及连续原帧映射未验证",
                "旧消费者字段与角色契约未绑定",
            ],
            "available": ["内部配置快照", "离线任务账本", "不含原视频的诊断包"],
        }

    @app.get("/api/v1/clip-export/capabilities")
    def clip_export_capabilities():
        media = media_tool_status()
        return {
            "available": media["available"],
            "files": ["annotation.json", "metadata.json", "tracks.json", "clip.mp4"],
            "max_export_frames": 3000,
            "frame_range_convention": "start_inclusive_end_exclusive",
            "selection_modes": ["frames", "seconds"],
            "seconds_rounding": "floor_start_ceil_end_at_verified_cfr_fps",
            "review_status": "manual_unreviewed",
            "audio_policy": "video_only_no_audio",
            "automatic_analysis_enabled": False,
        }

    @app.post("/api/v1/projects/{project_id}/clip-exports")
    def create_clip_export(project_id: str, payload: ClipExportInput):
        with connect() as db:
            project = require_project(db, project_id)
            if project["mode"] != "offline":
                raise DomainError(
                    "请在真实素材登记项目中导出，演示项目不生成科研片段。", "MATERIAL_MODE_CONFLICT", 409
                )
            row = db.execute(
                "SELECT * FROM inputs WHERE id=? AND project_id=?", (payload.input_id, project_id)
            ).fetchone()
            if not row:
                raise DomainError("输入版本不存在或不属于当前项目。", "NOT_FOUND", 404)
            report = json.loads(row["report"])
            current_behavior = latest(db, "behavior", "default")
            behavior_snapshot = None
            if payload.expected_behavior_version is not None:
                if (
                    current_behavior["version"] != payload.expected_behavior_version
                    or current_behavior["content"]["behavior_id"] != payload.behavior_id
                ):
                    raise DomainError(
                        "行为定义已更新，请刷新后核对数量与角色再导出。", "VERSION_CONFLICT", 409
                    )
                behavior_snapshot = current_behavior
            elif current_behavior["content"]["behavior_id"] == payload.behavior_id:
                # Legacy frame callers still receive current rules when their label matches.
                behavior_snapshot = current_behavior
        output = (data_root() / "exports" / project_id).resolve()
        if not output.is_relative_to((data_root() / "exports").resolve()):
            raise DomainError("导出目标不合法。")
        bundle = build_bundle(
            report,
            payload.start_frame,
            payload.end_frame,
            payload.behavior_id,
            [p.model_dump() for p in payload.participants],
            output,
            behavior_snapshot=behavior_snapshot,
            time_range=(
                {"start": payload.start_seconds, "end": payload.end_seconds}
                if payload.start_seconds is not None
                else None
            ),
            participant_track_ids=payload.participant_track_ids,
        )
        archive_path = output / (bundle["bundle_id"] + ".zip")
        with zipfile.ZipFile(archive_path, "x", compression=zipfile.ZIP_STORED) as archive:
            for item in bundle["files"]:
                archive.write(item["path"], arcname=item["name"])
        with archive_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        summary = {
            "id": bundle["bundle_id"],
            "project_id": project_id,
            "input_id": payload.input_id,
            "behavior_id": payload.behavior_id,
            "status": bundle["status"],
            "frame_count": bundle["frame_count"],
            "fps": bundle["fps"],
            "start_frame": bundle["start_frame"],
            "end_frame": bundle["end_frame"],
            "selection": bundle["selection"],
            "participant_count": bundle["participant_count"],
            "behavior_snapshot": bundle["behavior_snapshot"],
            "role_assignment_status": bundle["role_assignment_status"],
            "files": [{k: item[k] for k in ("name", "bytes", "sha256")} for item in bundle["files"]],
            "notes": bundle["notes"],
            "created_at": now(),
            "download_url": f"/projects/{project_id}/clip-exports/{bundle['bundle_id']}/download",
        }
        try:
            with connect() as db:
                db.execute(
                    "INSERT INTO clip_exports VALUES(?,?,?,?,?,?,?)",
                    (
                        bundle["bundle_id"],
                        project_id,
                        payload.input_id,
                        str(archive_path),
                        digest,
                        encode(summary),
                        summary["created_at"],
                    ),
                )
                audit(
                    db,
                    "export_unreviewed_material",
                    project_id,
                    {"bundle_id": bundle["bundle_id"], "input_id": payload.input_id},
                )
        except sqlite3.Error as exc:
            recovery = data_root() / "export_recovery" / project_id
            recovery.mkdir(parents=True, exist_ok=True)
            with (recovery / (bundle["bundle_id"] + ".json")).open("x", encoding="utf-8") as file:
                file.write(
                    encode(
                        {
                            "project_id": project_id,
                            "archive_path": str(archive_path),
                            "archive_sha256": digest,
                            "summary": summary,
                        }
                    )
                )
            raise DomainError(
                "输出已生成但登记失败，文件已保留。刷新导出记录后点击“恢复登记”，无需重新裁剪。",
                "EXPORT_INDEX_FAILED",
                409,
            ) from exc
        return summary

    @app.get("/api/v1/projects/{project_id}/clip-exports")
    def clip_exports(project_id: str):
        with connect() as db:
            require_project(db, project_id)
            completed = [
                json.loads(row["summary"])
                for row in db.execute(
                    "SELECT summary FROM clip_exports WHERE project_id=? ORDER BY created_at DESC",
                    (project_id,),
                )
            ]
        known = {row["id"] for row in completed}
        folder = data_root() / "export_recovery" / project_id
        for path in folder.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                item = record["summary"]
                if record["project_id"] == project_id and item["id"] not in known:
                    completed.append(
                        {
                            **item,
                            "status": "index_failed",
                            "download_url": "",
                            "recovery_url": f"/projects/{project_id}/clip-exports/{item['id']}/recover",
                        }
                    )
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return completed

    @app.post("/api/v1/projects/{project_id}/clip-exports/{export_id}/recover")
    def recover_clip_export(project_id: str, export_id: str):
        if not re.fullmatch(r"[a-f0-9]{32}", export_id):
            raise DomainError("导出编号不合法。", "NOT_FOUND", 404)
        with connect() as db:
            require_project(db, project_id)
            old = db.execute(
                "SELECT summary FROM clip_exports WHERE id=? AND project_id=?", (export_id, project_id)
            ).fetchone()
            if old:
                return json.loads(old["summary"])
        marker = data_root() / "export_recovery" / project_id / (export_id + ".json")
        try:
            if marker.stat().st_size > 1024 * 1024:
                raise DomainError("恢复记录大小异常。", "EXPORT_CHANGED", 409)
            record = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            # A competing recovery may commit and remove the marker between reads.
            with connect() as db:
                old = db.execute(
                    "SELECT summary FROM clip_exports WHERE id=? AND project_id=?", (export_id, project_id)
                ).fetchone()
            if old:
                return json.loads(old["summary"])
            raise DomainError("没有可恢复的导出记录。", "NOT_FOUND", 404) from exc
        archive = Path(record["archive_path"]).resolve()
        expected = (data_root() / "exports" / project_id / (export_id + ".zip")).resolve()
        summary = record["summary"]
        if (
            archive != expected
            or record.get("project_id") != project_id
            or summary.get("id") != export_id
            or summary.get("project_id") != project_id
            or not archive.is_file()
        ):
            raise DomainError("恢复记录与导出文件不匹配。", "EXPORT_CHANGED", 409)
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        if digest != record["archive_sha256"]:
            raise DomainError("导出包已被外部修改，不能恢复登记。", "EXPORT_CHANGED", 409)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT summary FROM clip_exports WHERE id=? AND project_id=?", (export_id, project_id)
            ).fetchone()
            if old:
                return json.loads(old["summary"])
            if not db.execute(
                "SELECT 1 FROM inputs WHERE id=? AND project_id=?", (summary["input_id"], project_id)
            ).fetchone():
                raise DomainError("原输入版本不存在。", "NOT_FOUND", 404)
            db.execute(
                "INSERT INTO clip_exports VALUES(?,?,?,?,?,?,?)",
                (
                    export_id,
                    project_id,
                    summary["input_id"],
                    str(archive),
                    digest,
                    encode(summary),
                    summary["created_at"],
                ),
            )
            audit(db, "recover_export_index", project_id, {"bundle_id": export_id})
        marker.unlink(missing_ok=True)
        return summary

    @app.get("/api/v1/projects/{project_id}/clip-exports/{export_id}/download")
    def download_clip_export(project_id: str, export_id: str):
        with connect() as db:
            require_project(db, project_id)
            row = db.execute(
                "SELECT * FROM clip_exports WHERE id=? AND project_id=?", (export_id, project_id)
            ).fetchone()
        if not row:
            raise DomainError("导出包不存在。", "NOT_FOUND", 404)
        path = Path(row["archive_path"]).resolve()
        if not path.is_relative_to((data_root() / "exports" / project_id).resolve()) or not path.is_file():
            raise DomainError("导出文件缺失或路径不合法。", "EXPORT_MISSING", 409)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != row["archive_sha256"]:
            raise DomainError("导出文件发生外部修改，请保留记录并重新生成新版本。", "EXPORT_CHANGED", 409)
        return FileResponse(path, media_type="application/zip", filename=f"clip-{export_id[:12]}.zip")

    @app.get("/api/v1/provider/file-transport")
    def file_transport():
        from .gcs_transport import read_status

        status = read_status(data_root() / "cloud_storage.json")
        status["last_file_uri_test_passed"] = False
        directory = ROOT / "artifacts/gcs_video_probe_20261026"
        continued = directory / "synthetic_video_gcs_v1_continuation.json"
        evidence = continued if continued.is_file() else directory / "synthetic_video_gcs_v1.json"
        if status.get("configured") and evidence.is_file() and evidence.stat().st_size < 1024 * 1024:
            try:
                probe = json.loads(evidence.read_text(encoding="utf-8"))
                status["last_file_uri_test_passed"] = bool(
                    probe.get("passed") is True
                    and probe.get("research_material_uploaded") is False
                    and probe.get("project_id") == status["project_id"]
                    and probe.get("bucket_name") == status["bucket_name"]
                    and probe.get("model") == status["model"]
                )
                if status["last_file_uri_test_passed"]:
                    status["last_file_uri_test_date"] = "2026-10-26"
            except (OSError, ValueError):
                pass
        return status

    @app.get("/api/v1/provider/capabilities")
    def capabilities():
        return {
            "connected": False,
            "live_enabled": False,
            "key_storage": "not_implemented",
            "model": None,
            "pricing_verified": False,
            "paid_requests": 0,
            "message": "按当前范围暂不收集 API Key。接入时再核验模型、价格与能力。",
        }

    @app.get("/api/v1/projects/{project_id}/snapshot")
    def snapshot(project_id: str):
        with connect() as db:
            project = require_project(db, project_id)
            payload = {
                "artifact_type": "offline_configuration_not_research_result",
                "project": project,
                "workflow": latest(db, "workflow", "default"),
                "behavior": latest(db, "behavior", "default"),
                "prompts": [
                    version_dict(r) for r in db.execute("SELECT * FROM versions WHERE kind='prompt'")
                ],
                "live_enabled": False,
            }
        return Response(
            encode(payload),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="harness-config.json"'},
        )

    @app.post("/api/v1/projects/{project_id}/diagnostics")
    def diagnostics(project_id: str):
        with connect() as db:
            project = require_project(db, project_id)
            # Whitelist metadata; exclude source paths, prompt bodies, raw requests and raw media.
            job_rows = db.execute(
                "SELECT id,state,step,simulated_usd,created_at,updated_at FROM jobs WHERE project_id=?",
                (project_id,),
            ).fetchall()
        payload = {
            "version": __version__,
            "project_id": project["id"],
            "mode": project["mode"],
            "health": health(),
            "jobs": [dict(r) for r in job_rows],
            "live_enabled": False,
            "excludes": ["credentials", "source_paths", "raw_media", "prompt_content", "raw_responses"],
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("diagnostics.json", encode(payload))
            archive.writestr("README.txt", "离线外壳诊断包；不包含原始视频、提示词正文或凭据。")
        return Response(
            buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="harness-diagnostics.zip"'},
        )

    @app.get("/api/{rest:path}")
    def unknown_api(rest: str):
        raise DomainError("接口不存在。", "NOT_FOUND", 404)

    frontend = ROOT / "frontend/dist"
    if frontend.is_dir():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
    return app


app = create_app()
