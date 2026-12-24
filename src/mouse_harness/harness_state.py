"""Additive immutable stage checkpoints, scoped facts and local identity revisions."""

import json
from contextlib import contextmanager

from .domain import DomainError
from .store import connect, encode, now, uid
from .workflow_prompts import digest


def initialize_workflow_schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS harness_calls(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      ordinal INTEGER NOT NULL,stage TEXT NOT NULL,state TEXT NOT NULL,record TEXT NOT NULL,
      reserved_usd REAL NOT NULL DEFAULT 0,cost_usd REAL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
      UNIQUE(run_id,ordinal));
    CREATE TABLE IF NOT EXISTS harness_checkpoints(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      stage TEXT NOT NULL,state TEXT NOT NULL,record TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS harness_memory(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      revision INTEGER NOT NULL,content TEXT NOT NULL,sha256 TEXT NOT NULL,created_at TEXT NOT NULL,
      UNIQUE(run_id,chunk_no,revision));
    CREATE TABLE IF NOT EXISTS harness_identities(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      revision INTEGER NOT NULL,content TEXT NOT NULL,sha256 TEXT NOT NULL,created_at TEXT NOT NULL,
      UNIQUE(run_id,chunk_no,revision));
    CREATE TABLE IF NOT EXISTS harness_tools(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),attempt_id TEXT,
      name TEXT NOT NULL,arguments TEXT NOT NULL,state TEXT NOT NULL,result TEXT NOT NULL,
      created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
    """)


def checkpoint(run_id, chunk_no, stage, state, detail):
    with connect() as db:
        db.execute(
            "INSERT INTO harness_checkpoints VALUES(?,?,?,?,?,?,?)",
            (uid(), run_id, chunk_no, stage, state, encode(detail), now()),
        )


def memory_write(run_id, chunk_no, content):
    # The orchestrator alone writes facts. A model has only a bounded read tool.
    raw = encode(content)
    if len(raw.encode()) > 250000:
        raise DomainError("任务记忆达到上限，已停止后续阶段。", "CONTEXT_LIMIT")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        revision = db.execute(
            "SELECT COALESCE(MAX(revision),0)+1 FROM harness_memory WHERE run_id=? AND chunk_no=?",
            (run_id, chunk_no),
        ).fetchone()[0]
        db.execute(
            "INSERT INTO harness_memory VALUES(?,?,?,?,?,?,?)",
            (uid(), run_id, chunk_no, revision, raw, digest(content), now()),
        )
    return {"revision": revision, "sha256": digest(content)}


def memory_read(run_id, chunk_no):
    with connect() as db:
        row = db.execute(
            "SELECT content,revision,sha256 FROM harness_memory WHERE run_id=? AND chunk_no=? ORDER BY revision DESC LIMIT 1",
            (run_id, chunk_no),
        ).fetchone()
    return (
        {"revision": row["revision"], "sha256": row["sha256"], "facts": json.loads(row["content"])}
        if row
        else {"revision": 0, "facts": {}}
    )


def identity_commit(snapshot, chunk, context, proposal, assignments, review, source_hashes):
    if proposal["decision"] != "resolved" or review["decision"] != "accepted":
        raise DomainError("身份未通过独立复核，不能进入行为阶段。", "IDENTITY_UNRESOLVED")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT COALESCE(MAX(revision),0) FROM harness_identities WHERE run_id=? AND chunk_no=?",
            (snapshot["run_id"], chunk["index"]),
        ).fetchone()[0]
        binding = {
            "id": uid(),
            "run_id": snapshot["run_id"],
            "scope_id": context["scope_id"],
            "revision": previous + 1,
            "input_revision": context["input_revision"],
            "source_video_sha256": snapshot["plan"]["source_video_sha256"],
            "evidence_revision": context["evidence_revision"],
            "evidence_ids": context["evidence_ids"],
            "source_start_frame": chunk["start_frame"],
            "source_end_frame": chunk["end_frame"],
            "status": "offline_fixture_program_validated"
            if snapshot.get("execution_mode") == "offline_fixture"
            else "ai_reviewed_program_validated",
            "human_reviewed": False,
            "proposal_sha256": digest(proposal),
            "review_sha256": digest(review),
            "source_requests": source_hashes,
            "assignments": assignments,
        }
        if snapshot.get("execution_mode") == "offline_fixture":
            binding["execution_mode"] = "offline_fixture"
        binding["sha256"] = digest(binding)
        db.execute(
            "INSERT INTO harness_identities VALUES(?,?,?,?,?,?,?)",
            (
                binding["id"],
                snapshot["run_id"],
                chunk["index"],
                previous + 1,
                encode(binding),
                binding["sha256"],
                now(),
            ),
        )
    return binding


def verify_current_identity(binding):
    with connect() as db:
        row = db.execute(
            "SELECT content FROM harness_identities WHERE run_id=? AND json_extract(content,'$.scope_id')=? ORDER BY revision DESC LIMIT 1",
            (binding["run_id"], binding["scope_id"]),
        ).fetchone()
    if row is None or json.loads(row[0]) != binding:
        raise DomainError("导出使用的身份版本已过期或不存在。", "EXPORT_IDENTITY_STALE")
    with connect() as db:
        guard = db.execute(
            "SELECT stage,record FROM harness_checkpoints WHERE run_id=? AND chunk_no=(SELECT chunk_no FROM harness_identities WHERE id=?) AND stage IN ('identity_guard','identity_commit') ORDER BY rowid DESC LIMIT 1",
            (binding["run_id"], binding["id"]),
        ).fetchone()
    if (
        guard is None
        or guard["stage"] != "identity_commit"
        or json.loads(guard["record"]).get("identity_revision") != binding["id"]
    ):
        raise DomainError("身份门控已经失效，不能导出旧映射。", "EXPORT_IDENTITY_STALE")


def tool_begin(run_id, attempt_id, name, arguments):
    identifier, stamp = uid(), now()
    with connect() as db:
        db.execute(
            "INSERT INTO harness_tools VALUES(?,?,?,?,?,?,?,?,?)",
            (identifier, run_id, attempt_id, name, encode(arguments), "started", "{}", stamp, stamp),
        )
    return identifier


def tool_finish(identifier, state, result):
    with connect() as db:
        db.execute(
            "UPDATE harness_tools SET state=?,result=?,updated_at=? WHERE id=? AND state='started'",
            (state, encode(result), now(), identifier),
        )


@contextmanager
def controlled_tool(run_id, attempt_id, name, arguments):
    identifier = tool_begin(run_id, attempt_id, name, arguments)
    result = {}
    try:
        yield result
    except Exception as exc:
        tool_finish(identifier, "failed", {"error_type": type(exc).__name__})
        raise
    else:
        tool_finish(identifier, "completed", result)


def trace(db, run_id):
    def items(table, columns):
        return [
            dict(r)
            for r in db.execute(f"SELECT {columns} FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,))
        ]

    return {
        "checkpoints": [
            {**r, "record": json.loads(r["record"])}
            for r in items("harness_checkpoints", "id,chunk_no,stage,state,record,created_at")
        ],
        "calls": [
            {**r, "record": json.loads(r["record"])}
            for r in items(
                "harness_calls", "id,chunk_no,ordinal,stage,state,record,reserved_usd,cost_usd,created_at"
            )
        ],
        "memories": [
            {**r, "content": json.loads(r["content"])}
            for r in items("harness_memory", "chunk_no,revision,content,sha256")
        ],
        "identities": [
            {**r, "content": {k: v for k, v in json.loads(r["content"]).items() if k != "assignments"}}
            for r in items("harness_identities", "id,chunk_no,revision,content,sha256")
        ],
        "tools": [
            {**r, "arguments": json.loads(r["arguments"]), "result": json.loads(r["result"])}
            for r in items("harness_tools", "id,attempt_id,name,arguments,state,result,created_at")
        ],
    }
