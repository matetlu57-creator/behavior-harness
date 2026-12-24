"""Bulk manifests, representative sample review and explicit offline Batch rehearsal."""

import copy
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import Field

from .batch_store import add_item, batch_view, require_batch, save_plan
from .clip_export import _verify_inputs
from .conversation_api import _saved
from .conversation_intent import definitions, make_plan, parse_intent
from .domain import DomainError
from .execution_policy import completion_driven
from .graph_api import Confirm, confirm_run
from .graph_definition import Strict, prompt_pack
from .graph_planning import apply_prompt_profile, persist_offline_run
from .graph_runtime import compiled_run, drive, trace
from .graph_store import config_view
from .offline_fixture import create_material
from .store import audit, connect, encode, now, uid
from .vertex_batch import PROFILE, capabilities
from .workflow_prompts import digest

router = APIRouter(prefix="/api/v1")


class Create(Strict):
    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=100)


class Clone(Strict):
    name: str = Field(min_length=1, max_length=100)


class Item(Strict):
    input_id: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=200)


class Fixture(Strict):
    count: int = Field(strict=True, ge=1, le=5)


class Freeze(Strict):
    expected_revision: int = Field(strict=True, ge=0)
    expected_graph_revision: int = Field(strict=True, ge=0)
    text: str = Field(min_length=1, max_length=8000)
    sample_item_ids: list[str] = Field(min_length=1, max_length=10)
    budget_usd: float = Field(ge=0, le=1000, allow_inf_nan=False)


class Start(Strict):
    plan_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    phase: Literal["sample", "scale"]
    mode: Literal["offline_fixture", "vertex_batch"]
    confirm: Literal[True]
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    budget_usd: float = Field(ge=0, le=1000, allow_inf_nan=False)


class Review(Strict):
    plan_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    results_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["passed", "rejected"]
    review_kind: Literal["offline_software", "human_behavior"]
    note: str = Field(min_length=5, max_length=4000)


def frozen(db, batch_id, sha):
    row = require_batch(db, batch_id)
    plan = json.loads(row["plan"]) if row["plan"] else None
    if not plan or plan["sha256"] != sha or digest({k: v for k, v in plan.items() if k != "sha256"}) != sha:
        raise DomainError("批量计划已变化或尚未冻结，请重新核对。", "BATCH_PLAN_CONFLICT", 409)
    return row, plan


@router.get("/batch/capabilities")
def batch_capabilities():
    return capabilities()


@router.get("/projects/{project_id}/batches")
def batches(project_id: str):
    with connect() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT id,name,revision,created_at FROM analysis_batches WHERE project_id=? ORDER BY created_at DESC,id",
                (project_id,),
            )
        ]


@router.post("/batches")
def create_batch(payload: Create):
    if not payload.name.strip():
        raise DomainError("请输入批次名称。", "BATCH_NAME_INVALID")
    with connect() as db:
        project = db.execute("SELECT mode FROM projects WHERE id=?", (payload.project_id,)).fetchone()
        if not project or project[0] != "offline":
            raise DomainError(
                "请在真实素材登记项目内创建批次，不能使用旧演示项目。", "BATCH_PROJECT_INVALID", 409
            )
        identifier, stamp = uid(), now()
        db.execute(
            "INSERT INTO analysis_batches(id,project_id,name,revision,plan,created_at,updated_at) VALUES(?,?,?,0,NULL,?,?)",
            (identifier, payload.project_id, payload.name.strip(), stamp, stamp),
        )
        audit(db, "create_batch", identifier, {"project_id": payload.project_id})
        return batch_view(db, identifier)


@router.post("/batches/{batch_id}/clone")
def clone_batch(batch_id: str, payload: Clone):
    if not payload.name.strip():
        raise DomainError("请输入新批次名称。", "BATCH_NAME_INVALID")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = require_batch(db, batch_id)
        identifier, stamp = uid(), now()
        db.execute(
            "INSERT INTO analysis_batches(id,project_id,name,revision,plan,created_at,updated_at) VALUES(?,?,?,0,NULL,?,?)",
            (identifier, old["project_id"], payload.name.strip(), stamp, stamp),
        )
        items = list(
            db.execute("SELECT * FROM batch_items WHERE batch_id=? ORDER BY created_at,id", (batch_id,))
        )
        for item in items:
            add_item(
                db, identifier, item["input_id"], item["label"], fixture=item["kind"] == "offline_fixture"
            )
        audit(
            db,
            "clone_batch_sources",
            identifier,
            {"source_batch_id": batch_id, "copied_plan_or_approval": False},
        )
        return batch_view(db, identifier)


@router.get("/batches/{batch_id}")
def get_batch(batch_id: str):
    with connect() as db:
        return batch_view(db, batch_id)


@router.post("/batches/{batch_id}/items")
def attach_item(batch_id: str, payload: Item):
    if not payload.label.strip():
        raise DomainError("请输入素材组名称。", "BATCH_NAME_INVALID")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        item = add_item(db, batch_id, payload.input_id, payload.label.strip())
        audit(db, "add_batch_input", batch_id, {"item_id": item["id"], "input_id": payload.input_id})
        return batch_view(db, batch_id)


@router.post("/batches/{batch_id}/fixtures")
def fixtures(batch_id: str, payload: Fixture):
    with connect() as db:
        batch = require_batch(db, batch_id)
        if batch["cancel_requested"]:
            raise DomainError("批次已停止，未生成新的合成素材。", "BATCH_CANCELLED", 409)
        if (
            batch["plan"]
            or db.execute(
                "SELECT 1 FROM batch_items WHERE batch_id=? AND kind!='offline_fixture'", (batch_id,)
            ).fetchone()
        ):
            raise DomainError("合成夹具只能加入未冻结的单独验收批次。", "BATCH_MATERIAL_CONFLICT", 409)
        start = db.execute("SELECT count(*) FROM batch_items WHERE batch_id=?", (batch_id,)).fetchone()[0]
    for index in range(payload.count):
        report = create_material()
        identifier = uid()
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_batch(db, batch_id)
            db.execute(
                "INSERT INTO inputs VALUES(?,?,?,?)", (identifier, batch["project_id"], encode(report), now())
            )
            db.execute(
                "INSERT INTO graph_fixtures VALUES(?,?,?,?)",
                (identifier, batch["project_id"], encode(report["files"]), now()),
            )
            add_item(
                db, batch_id, identifier, f"合成素材 {start + index + 1} · {identifier[:6]}", fixture=True
            )
    return get_batch(batch_id)


@router.post("/batches/{batch_id}/plan")
def freeze_plan(batch_id: str, payload: Freeze):
    with connect() as db:
        batch = require_batch(db, batch_id)
        if batch["plan"] or batch["revision"] != payload.expected_revision or batch["cancel_requested"]:
            raise DomainError("批次已变化或已冻结，未覆盖已有计划。", "BATCH_PLAN_CONFLICT", 409)
        config = config_view(db)
        if config["revision"] != payload.expected_graph_revision:
            raise DomainError("工作流已有新版本，请刷新后冻结。", "VERSION_CONFLICT", 409)
        items = [
            dict(r)
            for r in db.execute(
                "SELECT b.*,i.report FROM batch_items b JOIN inputs i ON i.id=b.input_id WHERE b.batch_id=? ORDER BY b.created_at,b.id",
                (batch_id,),
            )
        ]
        available = definitions(_saved(db))
    item_ids = {i["id"] for i in items}
    if (
        not items
        or len(set(payload.sample_item_ids)) != len(payload.sample_item_ids)
        or not set(payload.sample_item_ids) <= item_ids
    ):
        raise DomainError("请从本批次选择1–10组不同素材用于先行样本测试。", "BATCH_SAMPLE_INVALID")
    is_fixture = all(i["kind"] == "offline_fixture" for i in items)
    if is_fixture and payload.budget_usd != 0 or not is_fixture and payload.budget_usd <= 0:
        raise DomainError("合成测试预算必须为0；真实 Batch 计划须填写估算总预算。", "BATCH_BUDGET_INVALID")
    item_plans, reports, scope = {}, {}, []
    intent = parse_intent(payload.text, available)
    for item in items:
        report = json.loads(item["report"])
        _verify_inputs(report)
        report["id"] = item["input_id"]
        plan, reply = make_plan(
            copy.deepcopy(intent),
            report,
            available,
            "Vertex Batch + 私有 Cloud Storage；尚未授权上传",
            evidence_mode=config["content"].get("evidence_mode"),
        )
        if not plan:
            raise DomainError(f"{item['label']}：{reply}", "PLAN_CLARIFICATION")
        apply_prompt_profile(plan, config["content"], config["revision"])
        plan["identity_policy"] = config["content"].get("identity_policy", "repair")
        if not completion_driven(plan):
            plan["max_generation_calls"] = (
                len(plan["chunks"]) * config["content"]["limits"]["calls_per_chunk"]
            )
        item_plans[item["id"]], reports[item["id"]] = plan, report
        scope.append(
            {
                "item_id": item["id"],
                "label": item["label"],
                "input_id": item["input_id"],
                "start_seconds": plan["source_start_seconds"],
                "end_seconds": plan["source_end_seconds"],
                "chunk_count": len(plan["chunks"]),
                "max_generation_calls": plan["max_generation_calls"],
                "input_hashes": plan["input_hashes"],
            }
        )
    calls = (
        None
        if completion_driven(config["content"])
        else sum(p["max_generation_calls"] for p in item_plans.values())
    )
    selected_model = next(iter(item_plans.values()))["provider_profile"]["model"]
    if not is_fixture and selected_model != PROFILE["model"]:
        raise DomainError(
            "该模型的真实批处理路由和计价尚未启用；可先编辑提示词和离线验收。", "MODEL_CLOUD_NOT_ENABLED"
        )
    plan = {
        "version": "vertex_batch_plan_v1",
        "text": payload.text,
        "mode": "offline_fixture" if is_fixture else "vertex_batch",
        "route": "vertex_batch_gcs",
        "provider_profile": {**PROFILE, "model": selected_model},
        "graph_digest": config["sha256"],
        "identity_policy": config["content"].get("identity_policy", "repair"),
        "graph_revision": config["revision"],
        "prompt_sha256": prompt_pack(config["content"], config["revision"])["sha256"],
        "sample_item_ids": payload.sample_item_ids,
        "scope": scope,
        "budget_usd": payload.budget_usd,
        "max_generation_calls": calls,
        "sample_max_generation_calls": None
        if calls is None
        else sum(item_plans[k]["max_generation_calls"] for k in payload.sample_item_ids),
        "behavior_names": next(iter(item_plans.values()))["behavior_names"],
        "acceptance_policy": "user_manual_review_before_scale",
        "batch_rows_per_job": 100,
        "pricing": {"applicable": False, "reason": "offline_fixture"}
        if is_fixture and selected_model != PROFILE["model"]
        else capabilities()["pricing"],
        "created_at": now(),
        "item_plans": item_plans,
        "input_reports": reports,
        "graph_configuration": config,
    }
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = require_batch(db, batch_id)
        if (
            current["revision"] != payload.expected_revision
            or current["plan"]
            or current["cancel_requested"]
            or config_view(db)["revision"] != config["revision"]
        ):
            raise DomainError("校验期间素材或流程已改变，请重新读取后准备。", "BATCH_PLAN_CONFLICT", 409)
        save_plan(db, batch_id, plan)
        audit(
            db,
            "freeze_batch_plan",
            batch_id,
            {"plan_sha256": plan["sha256"], "mode": plan["mode"], "cloud_authorized": False},
        )
        return batch_view(db, batch_id)


def _initialize_round(round_id):
    with connect() as db:
        runs = [
            dict(r)
            for r in db.execute(
                "SELECT r.* FROM batch_run_items i JOIN analysis_runs r ON r.id=i.run_id WHERE i.round_id=?",
                (round_id,),
            )
        ]
    for row in runs:
        if row["state"] != "awaiting_confirmation":
            continue
        with compiled_run(row["id"]) as (graph, _, cfg):
            exists = bool(graph.get_state(cfg).values)
        if not exists:
            drive(row["id"], initial=True)
        current = trace(row["id"])
        initial = [i for i in current["interrupts"] if i["value"].get("kind") == "offline_run"]
        if initial:
            confirm_run(
                row["conversation_id"],
                row["id"],
                Confirm(
                    graph_digest=current["graph_digest"], confirm_offline=True, interrupt_id=initial[0]["id"]
                ),
            )


@router.post("/batches/{batch_id}/start")
def start_round(batch_id: str, payload: Start):
    with connect() as db:
        batch, plan = frozen(db, batch_id, payload.plan_sha256)
        if batch["cancel_requested"]:
            raise DomainError("批次已停止；新测试请复制素材为新批次并重新确认。", "BATCH_CANCELLED", 409)
        current = batch_view(db, batch_id)
        prior = db.execute(
            "SELECT * FROM batch_rounds WHERE batch_id=? AND phase=?", (batch_id, payload.phase)
        ).fetchone()
        if prior and (
            prior["request_id"] != payload.request_id
            or json.loads(prior["record"])["confirmation_sha256"] != digest(payload.model_dump())
        ):
            raise DomainError("此阶段已有独立运行，不会自动重复整批。", "BATCH_ROUND_EXISTS", 409)
        if payload.mode != plan["mode"] or payload.budget_usd != plan["budget_usd"]:
            raise DomainError("确认的模式或预算与冻结计划不同。", "BATCH_CONFIRM_INVALID", 409)
        if payload.phase == "scale":
            sample = next((r for r in current["rounds"] if r["phase"] == "sample"), None)
            approved = (
                sample
                and sample["status"] == "completed"
                and any(
                    a["plan_sha256"] == plan["sha256"]
                    and a["results_sha256"] == sample["results_sha256"]
                    and a["decision"] == "passed"
                    and a["execution_mode"] == plan["mode"]
                    for a in current["acceptances"]
                )
            )
            if not approved:
                raise DomainError(
                    "先查看样本结果并明确通过验收，才能确认整批运行。", "BATCH_ACCEPTANCE_REQUIRED", 409
                )
        if payload.mode == "vertex_batch":
            raise DomainError(
                capabilities()["blocking_reason"] + " 当前没有上传、创建云作业或调用实时接口。",
                "BATCH_CAPABILITY_PENDING",
                409,
            )
        selected = (
            plan["sample_item_ids"]
            if payload.phase == "sample"
            else [s["item_id"] for s in plan["scope"] if s["item_id"] not in plan["sample_item_ids"]]
        )
        if not selected:
            raise DomainError("样本已覆盖全部素材，没有待处理的剩余组。", "BATCH_EMPTY_REMAINDER")
    # Scale-up also binds the accepted sample's original sources and outputs.
    to_verify = list(plan["input_reports"]) if payload.phase == "scale" else selected
    for item_id in to_verify:
        _verify_inputs(plan["input_reports"][item_id])
    if payload.phase == "scale":
        with connect() as db:
            _verify_sample_artifacts(db, current)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        batch, plan = frozen(db, batch_id, payload.plan_sha256)
        if batch["cancel_requested"]:
            raise DomainError("校验期间批次已停止，未创建运行。", "BATCH_CANCELLED", 409)
        existing = db.execute(
            "SELECT * FROM batch_rounds WHERE batch_id=? AND phase=?", (batch_id, payload.phase)
        ).fetchone()
        if existing:
            if existing["request_id"] != payload.request_id:
                raise DomainError("此阶段已经确认，不重复创建。", "BATCH_ROUND_EXISTS", 409)
            round_id = existing["id"]
        else:
            round_id, stamp = uid(), now()
            record = {
                "execution_mode": "offline_fixture",
                "confirmation_sha256": digest(payload.model_dump()),
                "budget_usd": 0,
                "cloud_authorized": False,
            }
            db.execute(
                "INSERT INTO batch_rounds VALUES(?,?,?,?,?,?,?)",
                (
                    round_id,
                    batch_id,
                    payload.phase,
                    payload.request_id,
                    plan["sha256"],
                    encode(record),
                    stamp,
                ),
            )
            for item_id in selected:
                conv_id = uid()
                label = next(s["label"] for s in plan["scope"] if s["item_id"] == item_id)
                db.execute(
                    "INSERT INTO conversations VALUES(?,?,?,?,?,?)",
                    (
                        conv_id,
                        batch["project_id"],
                        f"批量离线 · {label}"[:80],
                        plan["item_plans"][item_id]["input_id"],
                        stamp,
                        stamp,
                    ),
                )
                conversation = {"id": conv_id, "project_id": batch["project_id"]}
                run_id = persist_offline_run(
                    db,
                    conversation,
                    plan["item_plans"][item_id],
                    plan["input_reports"][item_id],
                    plan["graph_configuration"],
                    "batch-" + round_id,
                    digest({"plan": plan["sha256"], "item": item_id}),
                    text=plan["text"],
                    round_id=round_id,
                )
                db.execute("INSERT INTO batch_run_items VALUES(?,?,?)", (round_id, item_id, run_id))
            audit(
                db,
                "confirm_offline_batch_round",
                round_id,
                {"phase": payload.phase, "plan_sha256": plan["sha256"], "cloud_authorized": False},
            )
    _initialize_round(round_id)
    return get_batch(batch_id)


@router.post("/batches/{batch_id}/review")
def review_sample(batch_id: str, payload: Review):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _, plan = frozen(db, batch_id, payload.plan_sha256)
        current = batch_view(db, batch_id)
        sample = next((r for r in current["rounds"] if r["phase"] == "sample"), None)
        if (
            not sample
            or sample["status"] != "completed"
            or sample["results_sha256"] != payload.results_sha256
        ):
            raise DomainError("样本尚未全部完成或结果已改变，不能通过验收。", "BATCH_REVIEW_INVALID", 409)
        expected_kind = "offline_software" if plan["mode"] == "offline_fixture" else "human_behavior"
        if payload.review_kind != expected_kind:
            raise DomainError("离线软件验收不能记为真实行为效果验收。", "BATCH_REVIEW_INVALID", 409)
        _verify_sample_artifacts(db, current)
        old = db.execute(
            "SELECT * FROM batch_acceptances WHERE batch_id=? AND plan_sha256=? AND results_sha256=?",
            (batch_id, plan["sha256"], payload.results_sha256),
        ).fetchone()
        if old:
            if old["decision"] != payload.decision or old["note"] != payload.note:
                raise DomainError("此样本验收记录已冻结；重新测试请新建批次。", "BATCH_REVIEW_CONFLICT", 409)
        else:
            db.execute(
                "INSERT INTO batch_acceptances VALUES(?,?,?,?,?,?,?,?)",
                (
                    uid(),
                    batch_id,
                    plan["sha256"],
                    payload.results_sha256,
                    payload.decision,
                    plan["mode"],
                    payload.note,
                    now(),
                ),
            )
            audit(
                db,
                "manual_batch_sample_review",
                batch_id,
                {
                    "plan_sha256": plan["sha256"],
                    "results_sha256": payload.results_sha256,
                    "decision": payload.decision,
                    "kind": payload.review_kind,
                },
            )
        return batch_view(db, batch_id)


def _verify_sample_artifacts(db, current):
    from .analysis_worker import sha

    sample = next((r for r in current["rounds"] if r["phase"] == "sample"), None)
    if not sample:
        raise DomainError("缺少样本结果。", "BATCH_REVIEW_INVALID", 409)
    for run in sample["runs"]:
        for artifact in db.execute(
            "SELECT archive_path,archive_sha256,video_path,video_sha256 FROM conversation_artifacts WHERE run_id=?",
            (run["id"],),
        ):
            try:
                changed = any(
                    sha(Path(artifact[f"{kind}_path"])) != artifact[f"{kind}_sha256"]
                    for kind in ("archive", "video")
                )
            except OSError:
                changed = True
            if changed:
                raise DomainError("样本导出文件已经变化或缺失，请先核对结果。", "BATCH_REVIEW_INVALID", 409)


@router.post("/batches/{batch_id}/cancel")
def cancel_batch(batch_id: str):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_batch(db, batch_id)
        db.execute(
            "UPDATE analysis_batches SET cancel_requested=1,updated_at=? WHERE id=?", (now(), batch_id)
        )
        runs = db.execute(
            "SELECT r.id,r.state FROM batch_run_items i JOIN analysis_runs r ON r.id=i.run_id JOIN batch_rounds b ON b.id=i.round_id WHERE b.batch_id=?",
            (batch_id,),
        ).fetchall()
        for row in runs:
            if row["state"] not in {"completed", "failed", "cancelled", "outcome_unknown"}:
                db.execute(
                    "UPDATE analysis_runs SET cancel_requested=1,state=CASE WHEN state IN ('queued','awaiting_confirmation','awaiting_batch','interrupted') THEN 'cancelled' ELSE state END,updated_at=? WHERE id=?",
                    (now(), row["id"]),
                )
                db.execute(
                    "UPDATE vertex_batch_requests SET state='cancelled' WHERE run_id=? AND state IN ('queued','pending')",
                    (row["id"],),
                )
        db.execute(
            "UPDATE vertex_batch_jobs SET state='cancelled',updated_at=? WHERE state IN ('prepared','running') AND round_id IN (SELECT id FROM batch_rounds WHERE batch_id=?) AND NOT EXISTS (SELECT 1 FROM vertex_batch_requests q WHERE q.job_id=vertex_batch_jobs.id AND q.state!='cancelled')",
            (now(), batch_id),
        )
        audit(db, "cancel_local_batch", batch_id, {"cloud_jobs_created": 0})
        return batch_view(db, batch_id)


@router.get("/batches/{batch_id}/manifest")
def manifest(batch_id: str):
    result = get_batch(batch_id)
    return Response(
        encode(result),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="batch_{batch_id}_manifest.json"'},
    )
