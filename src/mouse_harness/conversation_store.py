"""Durable conversations and a separate real-analysis ledger; legacy mock rows are untouched."""

import json
from pathlib import Path

from .domain import DomainError
from .store import encode, now, uid

TERMINAL = {
    "completed",
    "budget_paused",
    "outcome_unknown",
    "failed",
    "cancelled",
    "interrupted",
    "blocked_unknown_scope",
}


def source_video_hash(plan):
    return plan.get("source_video_sha256") or next(
        (item["sha256"] for item in plan["input_hashes"] if not item["name"].lower().endswith(".json")), None
    )


def overlapping_unknown_calls(db, plan, *, chunk=None):
    """Return every dispatched unresolved lock, including this run and both ledgers."""
    start, end = (
        (chunk["start_frame"], chunk["end_frame"]) if chunk else (plan["start_frame"], plan["end_frame"])
    )
    query = "SELECT a.id,a.run_id,a.state,a.record,a.reserved_usd,a.cost_usd,r.snapshot FROM {table} a JOIN analysis_runs r ON r.id=a.run_id WHERE a.state='generation_dispatched' OR a.reserved_usd>0"
    locks = []
    for table in ("analysis_attempts", "harness_calls"):
        for row in db.execute(query.format(table=table)):
            detail = json.loads(row["record"])
            if row["state"] != "generation_dispatched" and not detail.get("dispatch_started"):
                continue
            prior = json.loads(row["snapshot"])["plan"]
            span = detail["chunk"]
            if (
                source_video_hash(prior) == source_video_hash(plan)
                and span["start_frame"] < end
                and start < span["end_frame"]
            ):
                locks.append(
                    {
                        "table": table,
                        "call_id": row["id"],
                        "run_id": row["run_id"],
                        "request_sha256": detail.get("request_sha256"),
                        "source_video_sha256": source_video_hash(prior),
                        "start_frame": span["start_frame"],
                        "end_frame": span["end_frame"],
                        "state": row["state"],
                        "reserved_usd": row["reserved_usd"],
                        "cost_usd": row["cost_usd"],
                    }
                )
    return sorted(locks, key=lambda lock: (lock["table"], lock["call_id"]))


def acknowledged_unknown(plan, lock, *, chunk=None):
    acknowledgements = plan.get("acknowledged_unknown_calls", [])
    if plan.get("acknowledged_unknown_call"):
        acknowledgements = [plan["acknowledged_unknown_call"], *acknowledgements]
    start, end = (
        (chunk["start_frame"], chunk["end_frame"]) if chunk else (plan["start_frame"], plan["end_frame"])
    )
    return any(
        (
            acknowledged["new_plan_id"] == plan["id"]
            and acknowledged.get("table", lock["table"]) == lock["table"]
            and acknowledged["call_id"] == lock["call_id"]
            and acknowledged["run_id"] == lock["run_id"]
            and acknowledged["request_sha256"] == lock["request_sha256"]
            and acknowledged["source_video_sha256"] == lock["source_video_sha256"] == source_video_hash(plan)
            and acknowledged["allowed_start_frame"] <= start < end <= acknowledged["allowed_end_frame"]
        )
        for acknowledged in acknowledgements
    )


def unresolved_scope(db, plan, *, chunk=None, exclude_run=None, approved_calls=()):
    for lock in overlapping_unknown_calls(db, plan, chunk=chunk):
        if lock["run_id"] == exclude_run or acknowledged_unknown(plan, lock, chunk=chunk):
            continue
        # Recovery exceptions are exact call fingerprints, never a run-wide unlock.
        if lock in approved_calls:
            continue
        return lock["run_id"]
    return None


def initialize_schema(db):
    from .harness_state import initialize_workflow_schema

    db.executescript("""
    CREATE TABLE IF NOT EXISTS conversations(
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
      input_id TEXT REFERENCES inputs(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS conversation_messages(
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), role TEXT NOT NULL,
      content TEXT NOT NULL, metadata TEXT NOT NULL, request_id TEXT, created_at TEXT NOT NULL,
      UNIQUE(conversation_id,request_id));
    CREATE TABLE IF NOT EXISTS conversation_plans(
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
      input_id TEXT, content TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS analysis_runs(
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
      plan_id TEXT NOT NULL REFERENCES conversation_plans(id), request_id TEXT NOT NULL,
      state TEXT NOT NULL, record TEXT NOT NULL, snapshot TEXT NOT NULL,
      reserved_usd REAL NOT NULL DEFAULT 0, cost_usd REAL, cancel_requested INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      UNIQUE(conversation_id,request_id), UNIQUE(plan_id));
    CREATE TABLE IF NOT EXISTS analysis_attempts(
      id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES analysis_runs(id), chunk_no INTEGER NOT NULL,
      state TEXT NOT NULL, record TEXT NOT NULL, reserved_usd REAL NOT NULL DEFAULT 0,
      cost_usd REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(run_id,chunk_no));
    CREATE TABLE IF NOT EXISTS conversation_artifacts(
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
      run_id TEXT NOT NULL REFERENCES analysis_runs(id), archive_path TEXT NOT NULL,
      archive_sha256 TEXT NOT NULL, video_path TEXT NOT NULL, video_sha256 TEXT NOT NULL,
      summary TEXT NOT NULL, created_at TEXT NOT NULL);
    """)
    initialize_workflow_schema(db)
    from .output_review import initialize as initialize_output_review

    initialize_output_review(db)
    from .graph_store import initialize as initialize_graph

    initialize_graph(db)
    from .batch_store import initialize as initialize_batch

    initialize_batch(db)


def require_conversation(db, conversation_id):
    row = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
    if row is None:
        raise DomainError("对话不存在。", "NOT_FOUND", 404)
    return dict(row)


def add_message(db, conversation_id, role, content, *, metadata=None, request_id=None):
    identifier = uid()
    detail = dict(metadata or {})
    if request_id:
        detail["request_id"] = request_id
    db.execute(
        "INSERT INTO conversation_messages VALUES(?,?,?,?,?,?,?)",
        (
            identifier,
            conversation_id,
            role,
            content,
            encode(detail),
            request_id,
            now(),
        ),
    )
    db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now(), conversation_id))
    return identifier


def recorded_provider_failure(db, run_id):
    """Read old SDK receipts for display; never rewrite historical runs or bills."""
    row = db.execute(
        "SELECT id,record,cost_usd FROM harness_calls WHERE run_id=? AND stage!='fault_diagnose' "
        "AND json_extract(record,'$.sdk_transport.transport')='google_sdk_interactions_v1' "
        "AND json_extract(record,'$.response_file') IS NOT NULL ORDER BY ordinal DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row["record"])
    try:
        body = json.loads(Path(detail["response_file"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from .workflow_prompts import digest
    from .agent_faults import failure_receipt

    if digest(body) != detail.get("response_sha256") or body.get("sdk_interaction", {}).get("status") not in {
        "failed",
        "cancelled",
    }:
        return None
    return failure_receipt(
        body,
        {
            "call_id": row["id"],
            "request_sha256": detail["request_sha256"],
            "response_sha256": detail["response_sha256"],
        },
        row["cost_usd"],
    )


def run_dict(db, row):
    result = json.loads(row["record"])
    result.update(
        {
            key: row[key]
            for key in ("id", "plan_id", "request_id", "state", "reserved_usd", "created_at", "updated_at")
        }
    )
    result["estimated_cost_usd"] = row["cost_usd"]
    result["cancel_requested"] = bool(row["cancel_requested"])
    snapshot = json.loads(row["snapshot"])
    result["provider_profile"] = snapshot.get("provider_profile") or result.get("executed_provider_profile")
    result["provider_profile_recorded"] = result["provider_profile"] is not None
    if not result.get("provider_failure") and result.get("agent_runtime") == "google_sdk_interactions_v1":
        failure = recorded_provider_failure(db, row["id"])
        if failure:
            result["provider_failure"] = failure
    plan = snapshot["plan"]
    result["execution_policy"] = plan.get("execution_policy")
    outcomes = {
        item["content"]["behavior_id"]: {
            "behavior_id": item["content"]["behavior_id"],
            "behavior_name": item["content"]["display_name"],
            "decisions": [],
            "notes": [],
        }
        for item in plan["behaviors"]
    }
    attempts = list(
        db.execute("SELECT record FROM analysis_attempts WHERE run_id=? ORDER BY chunk_no", (row["id"],))
    ) + list(db.execute("SELECT record FROM harness_calls WHERE run_id=? ORDER BY ordinal", (row["id"],)))
    for attempt in attempts:
        for coverage in json.loads(attempt[0]).get("coverage", []):
            item = outcomes.get(coverage["behavior_id"])
            if item is not None:
                if coverage["decision"] not in item["decisions"]:
                    item["decisions"].append(coverage["decision"])
                if (
                    coverage.get("notes")
                    and len(item["notes"]) < 3
                    and coverage["notes"] not in item["notes"]
                ):
                    item["notes"].append(coverage["notes"])
    result["behavior_coverage"] = [item for item in outcomes.values() if item["decisions"]]
    result["artifacts"] = [
        json.loads(item[0])
        for item in db.execute(
            "SELECT summary FROM conversation_artifacts WHERE run_id=? ORDER BY created_at,id", (row["id"],)
        )
    ]
    result["workflow_version"] = plan.get("workflow", {}).get("version")
    if result["workflow_version"]:
        result["workflow_trace_url"] = f"/conversations/{row['conversation_id']}/runs/{row['id']}/trace"
        result["stage_checkpoints"] = [
            dict(r)
            for r in db.execute(
                "SELECT chunk_no,stage,state,created_at FROM harness_checkpoints WHERE run_id=? ORDER BY rowid",
                (row["id"],),
            )
        ]
        result["identity_revisions"] = db.execute(
            "SELECT COUNT(*) FROM harness_identities WHERE run_id=?", (row["id"],)
        ).fetchone()[0]
        result["tool_invocations"] = db.execute(
            "SELECT COUNT(*) FROM harness_tools WHERE run_id=?", (row["id"],)
        ).fetchone()[0]
    return result


def view(db, conversation_id):
    result = require_conversation(db, conversation_id)
    result["input"] = None
    if result["input_id"]:
        row = db.execute(
            "SELECT report FROM inputs WHERE id=? AND project_id=?",
            (result["input_id"], result["project_id"]),
        ).fetchone()
        result["input"] = {"id": result["input_id"], **json.loads(row[0])} if row else None
    result["messages"] = [
        {**dict(row), "metadata": json.loads(row["metadata"])}
        for row in db.execute(
            "SELECT * FROM conversation_messages WHERE conversation_id=? ORDER BY created_at,rowid",
            (conversation_id,),
        )
    ]
    result["plans"] = [
        json.loads(row[0])
        for row in db.execute(
            "SELECT content FROM conversation_plans WHERE conversation_id=? ORDER BY created_at,rowid",
            (conversation_id,),
        )
    ]
    result["runs"] = [
        run_dict(db, row)
        for row in db.execute(
            "SELECT * FROM analysis_runs WHERE conversation_id=? ORDER BY created_at,rowid",
            (conversation_id,),
        )
    ]
    return result
