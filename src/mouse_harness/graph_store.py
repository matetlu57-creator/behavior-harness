"""Small business receipts; LangGraph's SQLite saver owns actual execution state."""

import json

from .domain import DomainError
from .graph_definition import IDENTITY_NODES, REGISTRY, defaults, validate
from .store import connect, encode, now
from .workflow_prompts import digest


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS graph_configs(
      revision INTEGER PRIMARY KEY,content TEXT NOT NULL,sha256 TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS graph_fixtures(
      input_id TEXT PRIMARY KEY,project_id TEXT NOT NULL,manifest TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS graph_calls(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),operation_key TEXT NOT NULL,
      state TEXT NOT NULL,record TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(run_id,operation_key));
    CREATE TABLE IF NOT EXISTS graph_steps(
      run_id TEXT NOT NULL REFERENCES analysis_runs(id),operation_key TEXT NOT NULL,
      node TEXT NOT NULL,scope INTEGER NOT NULL,round INTEGER NOT NULL,status TEXT NOT NULL,
      result TEXT,created_at TEXT NOT NULL,PRIMARY KEY(run_id,operation_key));
    """)


def config_view(db):
    row = db.execute("SELECT * FROM graph_configs ORDER BY revision DESC LIMIT 1").fetchone()
    content = json.loads(row["content"]) if row else defaults()
    return {
        "revision": row["revision"] if row else 0,
        "content": content,
        "sha256": digest(content),
        "offline_only": True,
        "registry": [
            {"type": k, "label": v[0], "description": v[1]}
            for k, v in REGISTRY.items()
            if content.get("identity_policy") != "preserve_visual_ids" or k not in IDENTITY_NODES
        ],
    }


def save_config(expected, content):
    content = validate(content)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = config_view(db)
        if current["revision"] != expected:
            raise DomainError("配置已有新版本，请先刷新；没有覆盖他人修改。", "VERSION_CONFLICT", 409)
        db.execute(
            "INSERT INTO graph_configs VALUES(?,?,?,?)",
            (expected + 1, encode(content), digest(content), now()),
        )
        return config_view(db)
