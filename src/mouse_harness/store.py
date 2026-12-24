"""SQLite is the source of truth for versions, jobs and audit records."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from .config import SPEC, data_root


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid() -> str:
    return uuid4().hex


@contextmanager
def connect():
    db = sqlite3.connect(data_root() / "harness.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def audit(db, action, entity_id, detail):
    db.execute(
        "INSERT INTO audit(action,entity_id,detail,created_at) VALUES(?,?,?,?)",
        (action, entity_id, encode(detail), now()),
    )


def initialize():
    from .conversation_store import initialize_schema

    with connect() as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS projects(
          id TEXT PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS inputs(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
          report TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS versions(
          kind TEXT NOT NULL, entity_id TEXT NOT NULL, version INTEGER NOT NULL,
          content TEXT NOT NULL, created_at TEXT NOT NULL,
          PRIMARY KEY(kind,entity_id,version));
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
          state TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
          snapshot TEXT NOT NULL, simulated_usd REAL NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS job_logs(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
          node TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
          entity_id TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runtime(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drafts(
          kind TEXT NOT NULL, entity_id TEXT NOT NULL, revision INTEGER NOT NULL,
          content TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(kind,entity_id));
        CREATE TABLE IF NOT EXISTS clip_exports(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
          input_id TEXT NOT NULL REFERENCES inputs(id), archive_path TEXT NOT NULL,
          archive_sha256 TEXT NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL);
        PRAGMA user_version=3;
        """)
        initialize_schema(db)
        for path in sorted((SPEC / "prompts").glob("*.txt")):
            db.execute(
                "INSERT OR IGNORE INTO versions VALUES(?,?,?,?,?)",
                ("prompt", path.stem, 1, encode(path.read_text(encoding="utf-8")), now()),
            )
        for kind, name, path in [
            ("workflow", "default", SPEC / "workflows/default.workflow.json"),
            ("behavior", "default", SPEC / "configs/behavior.template.json"),
        ]:
            db.execute(
                "INSERT OR IGNORE INTO versions VALUES(?,?,?,?,?)",
                (kind, name, 1, encode(json.loads(path.read_text(encoding="utf-8"))), now()),
            )


def latest(db, kind, entity_id):
    row = db.execute(
        "SELECT * FROM versions WHERE kind=? AND entity_id=? ORDER BY version DESC LIMIT 1", (kind, entity_id)
    ).fetchone()
    return version_dict(row) if row else None


def version_dict(row):
    return {**dict(row), "content": json.loads(row["content"])}


def job_dict(row):
    return {
        **dict(row),
        "snapshot": json.loads(row["snapshot"]),
        "mode": "mock",
        "actual_usd": 0,
        "coverage_seconds": 0,
        "events": [],
        "human_confirmed": False,
    }
