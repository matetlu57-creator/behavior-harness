"""Batch manifests and review receipts; LangGraph remains the sole workflow router."""

import json

from .conversation_store import run_dict
from .domain import DomainError
from .store import encode, now, uid
from .vertex_batch import capabilities
from .workflow_prompts import digest

MAX_ITEMS = 1000


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS analysis_batches(
      id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),name TEXT NOT NULL,
      revision INTEGER NOT NULL DEFAULT 0,plan TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
      cancel_requested INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS batch_items(
      id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES analysis_batches(id),
      input_id TEXT NOT NULL REFERENCES inputs(id),label TEXT NOT NULL,kind TEXT NOT NULL,created_at TEXT NOT NULL,
      UNIQUE(batch_id,input_id),UNIQUE(batch_id,label));
    CREATE TABLE IF NOT EXISTS batch_rounds(
      id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES analysis_batches(id),phase TEXT NOT NULL,
      request_id TEXT NOT NULL,plan_sha256 TEXT NOT NULL,record TEXT NOT NULL,created_at TEXT NOT NULL,
      UNIQUE(batch_id,phase),UNIQUE(batch_id,request_id));
    CREATE TABLE IF NOT EXISTS batch_run_items(
      round_id TEXT NOT NULL REFERENCES batch_rounds(id),item_id TEXT NOT NULL REFERENCES batch_items(id),
      run_id TEXT NOT NULL UNIQUE REFERENCES analysis_runs(id),PRIMARY KEY(round_id,item_id));
    CREATE TABLE IF NOT EXISTS batch_acceptances(
      id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES analysis_batches(id),
      plan_sha256 TEXT NOT NULL,results_sha256 TEXT NOT NULL,decision TEXT NOT NULL,
      execution_mode TEXT NOT NULL,note TEXT NOT NULL,created_at TEXT NOT NULL,
      UNIQUE(batch_id,plan_sha256,results_sha256));
    CREATE TABLE IF NOT EXISTS vertex_batch_jobs(
      id TEXT PRIMARY KEY,round_id TEXT NOT NULL REFERENCES batch_rounds(id),stage TEXT NOT NULL,
      state TEXT NOT NULL,record TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS vertex_batch_requests(
      id TEXT PRIMARY KEY REFERENCES graph_calls(id),run_id TEXT NOT NULL REFERENCES analysis_runs(id),
      round_id TEXT NOT NULL REFERENCES batch_rounds(id),stage TEXT NOT NULL,
      state TEXT NOT NULL,wire_request TEXT NOT NULL,request_sha256 TEXT NOT NULL,
      job_id TEXT REFERENCES vertex_batch_jobs(id),response TEXT,response_sha256 TEXT,error TEXT,created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS batch_requests_queue ON vertex_batch_requests(state,round_id,stage);
    """)
    if "cancel_requested" not in {r[1] for r in db.execute("PRAGMA table_info(analysis_batches)")}:
        db.execute("ALTER TABLE analysis_batches ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")


def require_batch(db, identifier):
    row = db.execute("SELECT * FROM analysis_batches WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise DomainError("批次不存在。", "NOT_FOUND", 404)
    return dict(row)


def add_item(db, batch_id, input_id, label, *, fixture=False):
    batch = require_batch(db, batch_id)
    if batch["cancel_requested"]:
        raise DomainError("批次已停止；继续测试请复制为新批次。", "BATCH_CANCELLED", 409)
    if batch["plan"]:
        raise DomainError("批次已冻结；变更素材请新建批次。", "BATCH_FROZEN", 409)
    source = db.execute(
        "SELECT * FROM inputs WHERE id=? AND project_id=?", (input_id, batch["project_id"])
    ).fetchone()
    if source is None:
        raise DomainError("输入不属于此批次项目。", "BATCH_INPUT_INVALID", 409)
    report = json.loads(source["report"])
    is_fixture = (
        db.execute("SELECT 1 FROM graph_fixtures WHERE input_id=?", (input_id,)).fetchone() is not None
    )
    if (
        is_fixture != fixture
        or not report.get("valid")
        or not report.get("input_complete")
        or report.get("is_reference_sample")
    ):
        raise DomainError("只可加入完整的用户三文件包，或单独创建的离线合成素材。", "BATCH_INPUT_INVALID")
    kind = "offline_fixture" if is_fixture else "user_material"
    rows = db.execute("SELECT * FROM batch_items WHERE batch_id=?", (batch_id,)).fetchall()
    prior = next((r for r in rows if r["input_id"] == input_id), None)
    if prior:
        if prior["label"] != label:
            raise DomainError("该输入已经使用其他名称加入批次。", "BATCH_DUPLICATE_ITEM", 409)
        return dict(prior)
    if len(rows) >= MAX_ITEMS:
        raise DomainError("本地首版每批最多1000组素材。", "BATCH_LIMIT")
    if any(r["kind"] != kind for r in rows):
        raise DomainError("合成验收素材和真实素材必须使用不同批次。", "BATCH_MATERIAL_CONFLICT")
    if any(r["label"] == label for r in rows):
        raise DomainError("批次内的素材名称不能重复。", "BATCH_DUPLICATE_ITEM", 409)
    # Re-registering identical copies must not double the experiment or its bill.
    signature = digest(sorted((f["name"], f["sha256"]) for f in report["files"]))
    for row in rows:
        old = json.loads(db.execute("SELECT report FROM inputs WHERE id=?", (row["input_id"],)).fetchone()[0])
        old_signature = digest(sorted((f["name"], f["sha256"]) for f in old["files"]))
        if signature == old_signature and not fixture:
            raise DomainError("相同内容已在批次中，未重复加入。", "BATCH_DUPLICATE_CONTENT", 409)
    identifier = uid()
    db.execute(
        "INSERT INTO batch_items VALUES(?,?,?,?,?,?)", (identifier, batch_id, input_id, label, kind, now())
    )
    db.execute("UPDATE analysis_batches SET revision=revision+1,updated_at=? WHERE id=?", (now(), batch_id))
    return {"id": identifier, "input_id": input_id, "label": label, "kind": kind}


def round_view(db, row):
    runs = []
    for item in db.execute(
        "SELECT r.*,b.item_id FROM batch_run_items b JOIN analysis_runs r ON r.id=b.run_id WHERE b.round_id=? ORDER BY r.created_at,r.id",
        (row["id"],),
    ):
        result = run_dict(db, item)
        result["item_id"] = item["item_id"]
        result["conversation_id"] = item["conversation_id"]
        runs.append(result)
    states = {r["state"] for r in runs}
    status = (
        "completed"
        if runs and states == {"completed"}
        else "needs_attention"
        if states & {"failed", "outcome_unknown", "budget_paused", "cancelled", "interrupted"}
        else "awaiting_confirmation"
        if "awaiting_confirmation" in states
        else "running"
    )
    return {
        "id": row["id"],
        "phase": row["phase"],
        "created_at": row["created_at"],
        "plan_sha256": row["plan_sha256"],
        "status": status,
        "runs": runs,
        **json.loads(row["record"]),
    }


def result_hash(round_data):
    return digest(
        [
            {
                "run_id": r["id"],
                "state": r["state"],
                "item_id": r["item_id"],
                "artifacts": [
                    {k: a[k] for k in ("id", "archive_sha256", "video_sha256") if k in a}
                    for a in r["artifacts"]
                ],
                "coverage_seconds": r.get("coverage_seconds"),
            }
            for r in round_data["runs"]
        ]
    )


def batch_view(db, identifier):
    batch = require_batch(db, identifier)
    plan = json.loads(batch["plan"]) if batch["plan"] else None
    items = []
    for row in db.execute(
        "SELECT b.*,i.report FROM batch_items b JOIN inputs i ON i.id=b.input_id WHERE b.batch_id=? ORDER BY b.created_at,b.id",
        (identifier,),
    ):
        report = json.loads(row["report"])
        items.append(
            {k: row[k] for k in ("id", "input_id", "label", "kind")}
            | {
                "files": [{k: f.get(k) for k in ("name", "sha256", "bytes")} for f in report["files"]],
                "warnings": report.get("warnings", []),
            }
        )
    rounds = [
        round_view(db, row)
        for row in db.execute(
            "SELECT * FROM batch_rounds WHERE batch_id=? ORDER BY created_at,id", (identifier,)
        )
    ]
    for round_data in rounds:
        round_data["results_sha256"] = result_hash(round_data)
    acceptance = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM batch_acceptances WHERE batch_id=? ORDER BY created_at", (identifier,)
        )
    ]
    jobs = []
    for row in db.execute(
        "SELECT j.* FROM vertex_batch_jobs j JOIN batch_rounds r ON r.id=j.round_id WHERE r.batch_id=? ORDER BY j.created_at,j.id",
        (identifier,),
    ):
        record = json.loads(row["record"])
        jobs.append(
            {k: row[k] for k in ("id", "stage", "state", "created_at")}
            | {
                k: record.get(k)
                for k in ("row_count", "input_sha256", "output_sha256", "execution_mode", "error")
            }
        )
    if plan:
        plan = {
            k: v for k, v in plan.items() if k not in {"item_plans", "input_reports", "graph_configuration"}
        }
    return {
        **{k: batch[k] for k in ("id", "project_id", "name", "revision", "created_at", "updated_at")},
        "items": items,
        "plan": plan,
        "rounds": rounds,
        "acceptances": acceptance,
        "jobs": jobs,
        "capabilities": capabilities(),
        "actual_cloud_calls": 0,
        "actual_model_usd": 0,
        "cancel_requested": bool(batch["cancel_requested"]),
    }


def save_plan(db, identifier, plan):
    plan["sha256"] = digest(plan)
    db.execute(
        "UPDATE analysis_batches SET plan=?,revision=revision+1,updated_at=? WHERE id=?",
        (encode(plan), now(), identifier),
    )
    return plan
