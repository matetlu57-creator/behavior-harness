"""Engineering fault tickets for transferring unhandled framework errors to Gemini."""

import hashlib
import json
import re
import sqlite3
import traceback
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import ROOT, data_root

EXCLUDED_ERROR_CODES = {
    "RUN_CANCELLED",
    "RUN_UNKNOWN_SCOPE",
    "USAGE_UNKNOWN",
    "RUN_BUDGET_PAUSED",
    "REQUIRES_REVIEW",
    "AGENT_CONFIRM_REQUIRED",
    "INDEPENDENT_RETEST_CONFIRM_REQUIRED",
}

DEFAULT_MAX_ATTEMPTS = 2

REPAIR_MEMORY_DB_NAME = "repair_memory.sqlite3"

FORBIDDEN_VIDEO_ANSWER_KEYS = frozenset(
    {
        "video_answer",
        "video_answers",
        "behavior_label",
        "behavior_labels",
        "behaviour_label",
        "behaviour_labels",
        "events",
        "predicted_events",
        "ground_truth",
        "tracks",
        "track_id",
        "track_ids",
        "mouse_id",
        "mouse_ids",
        "predictions",
        "annotations",
        "clip_labels",
        "frame_labels",
        "scientific_conclusion",
        "scientific_conclusions",
        "biological_trajectory",
        "biological_trajectories",
        "raw_video",
        "video_bytes",
        "gcs_uri",
        "video_uri",
    }
)


def tickets_dir() -> Path:
    directory = data_root() / "maintenance_tickets"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def baseline_file() -> Path:
    return tickets_dir() / "baseline.json"


def get_baseline_fingerprints() -> set[str]:
    path = baseline_file()
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data.get("fingerprints", []))
    except Exception:
        return set()


def add_to_baseline(fingerprint: str) -> None:
    path = baseline_file()
    fingerprints = get_baseline_fingerprints()
    fingerprints.add(fingerprint)
    path.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "fingerprints": sorted(fingerprints),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def normalize_error_type(raw_type: str | None) -> str:
    """Consistently normalize framework error type across baseline establishment and sync."""
    if not raw_type or not str(raw_type).strip():
        return "UnhandledFrameworkError"
    return str(raw_type).strip()


def sanitize_traceback(tb_str: str) -> str:
    """Normalize traceback to project relative paths and strip variable values or credentials."""
    root_str = str(ROOT.resolve()).replace("\\", "/")
    lines = []
    for line in tb_str.splitlines():
        normalized = line.replace("\\", "/")
        # Strip absolute path prefixes to project relative
        normalized = normalized.replace(root_str + "/", "")
        # Strip potential token / bearer strings
        normalized = re.sub(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", r"\1[REDACTED]", normalized)
        normalized = re.sub(r"(key=|token=)[A-Za-z0-9_\-\.]+", r"\1[REDACTED]", normalized)
        # Strip gs:// object paths if any
        normalized = re.sub(r"gs://[^\s\"']+", "[GCS_OBJECT_URI]", normalized)
        lines.append(normalized)
    return "\n".join(lines).strip()


def compute_fingerprint(error_type: str, sanitized_tb: str) -> str:
    """Stable fingerprint for a recurring fault to prevent infinite paid loops."""
    norm_err = normalize_error_type(error_type)
    # Extract file and line occurrences from traceback, filtering out synthetic DB fallback frames
    frames = re.findall(r'File "([^"]+)", line (\d+)', sanitized_tb)
    real_frames = [f for f in frames if f[0] != "analysis_runs"]
    key_frames = real_frames[-3:] if len(real_frames) >= 3 else real_frames
    fingerprint_raw = f"{norm_err}:" + ";".join(f"{f[0]}:{f[1]}" for f in key_frames)
    if not key_frames:
        fingerprint_raw = f"{norm_err}:{sanitized_tb[:200]}"
    return hashlib.sha256(fingerprint_raw.encode("utf-8")).hexdigest()


def is_baselined_historical_fault(
    error_type: str,
    fingerprint: str | None = None,
    run_id: str | None = None,
    error_message: str = "",
) -> bool:
    """Check if a fault is part of the established historical baseline."""
    baseline = get_baseline_fingerprints()
    if fingerprint and fingerprint in baseline:
        return True
    if run_id:
        norm_type = normalize_error_type(error_type)
        cur_run_fp = compute_fingerprint(norm_type, f"run:{run_id}:{error_message[:100]}")
        legacy_run_fp = compute_fingerprint("HistoricalFailure", f"run:{run_id}:{error_message[:100]}")
        if cur_run_fp in baseline or legacy_run_fp in baseline:
            return True
    return False


def is_eligible_framework_fault(error_type: str, error_message: str, error_code: str | None = None) -> bool:
    """Check if the failure is an unhandled framework/engineering fault instead of user action or unknown cloud outcome."""
    if error_code in EXCLUDED_ERROR_CODES:
        return False
    lower_msg = (error_message or "").lower()
    if "cancel" in lower_msg or "人审" in lower_msg or "未知" in lower_msg and "费用" in lower_msg:
        return False
    return True


def create_ticket(
    error_type: str,
    error_message: str,
    raw_traceback: str | None = None,
    error_code: str | None = None,
    source_context: dict | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> dict | None:
    """Create a sanitized maintenance ticket. Returns None if excluded or duplicate failed loop."""
    norm_error_type = normalize_error_type(error_type)
    if not is_eligible_framework_fault(norm_error_type, error_message, error_code):
        return None

    tb_text = raw_traceback or traceback.format_exc()
    sanitized_tb = sanitize_traceback(tb_text)
    fingerprint = compute_fingerprint(norm_error_type, sanitized_tb)

    run_id = source_context.get("run_id") if source_context else None
    if is_baselined_historical_fault(
        norm_error_type,
        fingerprint=fingerprint,
        run_id=run_id,
        error_message=error_message,
    ):
        return None

    # Check existing tickets for the same fingerprint
    for existing_file in tickets_dir().glob("ticket-*.json"):
        try:
            data = json.loads(existing_file.read_text(encoding="utf-8"))
            if data.get("fingerprint") == fingerprint:
                # If existing ticket was for an already baselined run, do not collide with it
                existing_run_id = (data.get("source_context") or {}).get("run_id")
                if existing_run_id and is_baselined_historical_fault(
                    data.get("error_type", norm_error_type),
                    fingerprint=data.get("fingerprint"),
                    run_id=existing_run_id,
                    error_message=data.get("error_message", ""),
                ):
                    continue
                # If existing is already resolved, don't reopen unless new context
                if data.get("status") in {"resolved", "ignored"}:
                    return None
                # If existing has exhausted attempts, do not create endless tickets
                if data.get("attempts_count", 0) >= data.get("max_attempts", DEFAULT_MAX_ATTEMPTS):
                    return None
                # Return the existing ticket so it can be resumed
                return {**data, "created": False}
        except Exception:
            continue

    now_iso = datetime.now(timezone.utc).isoformat()
    ticket_id = f"ticket-{uuid4().hex[:12]}"
    clean_context = {}
    if source_context:
        for k, v in source_context.items():
            if k in {"component", "node", "stage", "run_id"}:
                clean_context[k] = str(v)

    ticket_data = {
        "ticket_id": ticket_id,
        "fingerprint": fingerprint,
        "error_type": str(norm_error_type),
        "error_message": str(error_message)[:2000],
        "sanitized_traceback": sanitized_tb[:10000],
        "source_context": clean_context,
        "created_at": now_iso,
        "updated_at": now_iso,
        "status": "open",
        "attempts_count": 0,
        "max_attempts": max_attempts,
        "resolution_summary": "",
        "test_results": [],
    }

    path = tickets_dir() / f"{ticket_id}.json"
    path.write_text(json.dumps(ticket_data, indent=2, ensure_ascii=False), encoding="utf-8")
    return {**ticket_data, "created": True}


def load_ticket(ticket_id: str) -> dict | None:
    path = tickets_dir() / f"{ticket_id}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def update_ticket(ticket_id: str, **updates) -> dict:
    path = tickets_dir() / f"{ticket_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Ticket {ticket_id} not found")
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(updates)
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def list_open_tickets() -> list[dict]:
    """Return open tickets that have not exceeded max attempts."""
    tickets = []
    for file in sorted(tickets_dir().glob("ticket-*.json")):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            if data.get("status") == "open":
                run_id = (data.get("source_context") or {}).get("run_id")
                if is_baselined_historical_fault(
                    data.get("error_type", ""),
                    fingerprint=data.get("fingerprint"),
                    run_id=run_id,
                    error_message=data.get("error_message", ""),
                ):
                    data["status"] = "ignored"
                    data["resolution_summary"] = (
                        "Historical fault already registered in baseline; false dispatch prevented."
                    )
                    data["updated_at"] = datetime.now(timezone.utc).isoformat()
                    file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                    continue
                if data.get("attempts_count", 0) < data.get("max_attempts", DEFAULT_MAX_ATTEMPTS):
                    tickets.append(data)
                else:
                    # Mark as failed / pending human review
                    data["status"] = "pending_human_review"
                    data["updated_at"] = datetime.now(timezone.utc).isoformat()
                    file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            continue
    return tickets


def initialize_history_baseline(known_failure_fingerprints: list[str] | None = None) -> int:
    """Record initial historical baseline so old failures are not dispatched to Gemini."""
    fingerprints = get_baseline_fingerprints()
    added = 0
    if known_failure_fingerprints:
        for fp in known_failure_fingerprints:
            if fp not in fingerprints:
                fingerprints.add(fp)
                added += 1

    path = baseline_file()
    path.write_text(
        json.dumps(
            {
                "initialized_at": datetime.now(timezone.utc).isoformat(),
                "fingerprints": sorted(fingerprints),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return added


def repair_memory_db_path(db_path: Path | str | None = None) -> Path:
    """Return the SQLite path for engineering repair experience, honoring monkeypatched tickets_dir()."""
    if db_path is not None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return tickets_dir() / REPAIR_MEMORY_DB_NAME


def _normalize_key_name(key: str) -> str:
    return re.sub(r"[\s\-]+", "_", key.strip().lower())


def _find_forbidden_video_answer_keys(payload: Any) -> list[str]:
    found: list[str] = []
    if isinstance(payload, dict):
        for k, v in payload.items():
            if isinstance(k, str) and _normalize_key_name(k) in FORBIDDEN_VIDEO_ANSWER_KEYS:
                found.append(k)
            found.extend(_find_forbidden_video_answer_keys(v))
    elif isinstance(payload, (list, tuple, set)):
        for item in payload:
            found.extend(_find_forbidden_video_answer_keys(item))
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        found.append("<binary_media_payload>")
    return found


def _connect_repair_memory(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS repair_experiences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            error_type TEXT NOT NULL,
            module TEXT NOT NULL,
            root_cause TEXT NOT NULL,
            patch_summary TEXT NOT NULL,
            tests_run TEXT NOT NULL,
            revision TEXT NOT NULL,
            status TEXT NOT NULL,
            verified_clue_only INTEGER NOT NULL DEFAULT 1 CHECK (verified_clue_only = 1),
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_repair_exp_fingerprint ON repair_experiences(fingerprint)")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS repair_experiences_fts USING fts5(
            error_type,
            module,
            fingerprint,
            root_cause,
            patch_summary,
            tests_run,
            revision,
            content='repair_experiences',
            content_rowid='id',
            tokenize='unicode61'
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS repair_experiences_ai
        AFTER INSERT ON repair_experiences BEGIN
            INSERT INTO repair_experiences_fts(
                rowid, error_type, module, fingerprint, root_cause, patch_summary, tests_run, revision
            ) VALUES (
                new.id, new.error_type, new.module, new.fingerprint,
                new.root_cause, new.patch_summary, new.tests_run, new.revision
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS repair_experiences_ad
        AFTER DELETE ON repair_experiences BEGIN
            INSERT INTO repair_experiences_fts(
                repair_experiences_fts, rowid, error_type, module, fingerprint,
                root_cause, patch_summary, tests_run, revision
            ) VALUES (
                'delete', old.id, old.error_type, old.module, old.fingerprint,
                old.root_cause, old.patch_summary, old.tests_run, old.revision
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS repair_experiences_au
        AFTER UPDATE ON repair_experiences BEGIN
            INSERT INTO repair_experiences_fts(
                repair_experiences_fts, rowid, error_type, module, fingerprint,
                root_cause, patch_summary, tests_run, revision
            ) VALUES (
                'delete', old.id, old.error_type, old.module, old.fingerprint,
                old.root_cause, old.patch_summary, old.tests_run, old.revision
            );
            INSERT INTO repair_experiences_fts(
                rowid, error_type, module, fingerprint, root_cause, patch_summary, tests_run, revision
            ) VALUES (
                new.id, new.error_type, new.module, new.fingerprint,
                new.root_cause, new.patch_summary, new.tests_run, new.revision
            );
        END
        """
    )
    return conn


def sanitize_fts5_query(query: str) -> str:
    """Extract safe literal tokens and quote each token for FTS5 MATCH queries."""
    tokens = re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]+", query or "")
    if not tokens:
        return ""
    return " ".join(f'"{tok}"' for tok in tokens[:32])


def record_repair_experience(
    ticket_id: str,
    fingerprint: str,
    error_type: str,
    module: str,
    root_cause: str,
    patch_summary: str,
    tests_run: str | Sequence[str],
    revision: str,
    status: str = "recorded",
    verified_clue_only: bool = True,
    *,
    db_path: Path | str | None = None,
    metadata: dict[str, Any] | None = None,
    **extra_fields: Any,
) -> dict[str, Any]:
    """Store an engineering-only repair lesson in SQLite + FTS5.

    Entries are strictly clue-only (never proof that the current revision is fixed),
    and video-answer / biological-output fields are rejected.
    """
    forbidden_keys: list[str] = []
    if extra_fields:
        forbidden_extra = [k for k in extra_fields if _normalize_key_name(k) in FORBIDDEN_VIDEO_ANSWER_KEYS]
        if forbidden_extra:
            forbidden_keys.extend(forbidden_extra)
        else:
            unexpected = ", ".join(sorted(extra_fields))
            raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise TypeError("metadata must be a dict if provided")
        forbidden_keys.extend(_find_forbidden_video_answer_keys(metadata))
    if not isinstance(tests_run, str):
        forbidden_keys.extend(_find_forbidden_video_answer_keys(tests_run))
    if forbidden_keys:
        joined = ", ".join(sorted(set(forbidden_keys)))
        raise ValueError(f"Forbidden video-answer field(s) rejected from repair memory: {joined}")

    if verified_clue_only is not True:
        raise ValueError("Repair memory entries are clue-only; verified_clue_only must be True")

    clean_ticket_id = str(ticket_id or "").strip()
    clean_fingerprint = str(fingerprint or "").strip()
    clean_error_type = normalize_error_type(error_type)
    clean_module = sanitize_traceback(str(module or ""))
    clean_root_cause = sanitize_traceback(str(root_cause or ""))
    clean_patch_summary = sanitize_traceback(str(patch_summary or ""))
    clean_revision = str(revision or "").strip()
    clean_status = str(status or "recorded").strip() or "recorded"

    if isinstance(tests_run, str):
        clean_tests_run = sanitize_traceback(tests_run)
    elif isinstance(tests_run, Sequence):
        clean_tests_run = ", ".join(sanitize_traceback(str(item)) for item in tests_run if str(item).strip())
    else:
        raise TypeError("tests_run must be a string or sequence of strings")

    missing = [
        name
        for name, value in (
            ("ticket_id", clean_ticket_id),
            ("fingerprint", clean_fingerprint),
            ("module", clean_module),
            ("root_cause", clean_root_cause),
            ("revision", clean_revision),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"Missing required repair experience field(s): {', '.join(missing)}")

    created_at = datetime.now(timezone.utc).isoformat()
    path = repair_memory_db_path(db_path)
    with closing(_connect_repair_memory(path)) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO repair_experiences (
                    ticket_id, fingerprint, error_type, module, root_cause,
                    patch_summary, tests_run, revision, status, verified_clue_only, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    clean_ticket_id,
                    clean_fingerprint,
                    clean_error_type,
                    clean_module,
                    clean_root_cause,
                    clean_patch_summary,
                    clean_tests_run,
                    clean_revision,
                    clean_status,
                    created_at,
                ),
            )
            row_id = int(cursor.lastrowid)

    return {
        "id": row_id,
        "ticket_id": clean_ticket_id,
        "fingerprint": clean_fingerprint,
        "error_type": clean_error_type,
        "module": clean_module,
        "root_cause": clean_root_cause,
        "patch_summary": clean_patch_summary,
        "tests_run": clean_tests_run,
        "revision": clean_revision,
        "status": clean_status,
        "verified_clue_only": True,
        "clue_only": True,
        "proof_of_current_fix": False,
        "created_at": created_at,
    }


def search_repair_experience(
    query: str,
    *,
    error_type: str | None = None,
    module: str | None = None,
    fingerprint: str | None = None,
    limit: int = 10,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Search FTS5 repair lessons with safe token sanitization.

    Returned records are explicitly marked clue_only=True and never prove the current revision is fixed.
    """
    safe_limit = int(limit)
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 100)

    path = repair_memory_db_path(db_path)
    if not path.is_file():
        return []

    fts_query = sanitize_fts5_query(query)
    filters: list[str] = []
    params: list[Any] = []

    if error_type is not None and str(error_type).strip():
        filters.append("r.error_type = ?")
        params.append(normalize_error_type(error_type))
    if module is not None and str(module).strip():
        filters.append("r.module = ?")
        params.append(sanitize_traceback(str(module)))
    if fingerprint is not None and str(fingerprint).strip():
        filters.append("r.fingerprint = ?")
        params.append(str(fingerprint).strip())

    if not fts_query and not filters:
        return []

    with closing(_connect_repair_memory(path)) as conn:
        if fts_query:
            where_clauses = ["repair_experiences_fts MATCH ?", *filters]
            sql = (
                "SELECT r.id, r.ticket_id, r.fingerprint, r.error_type, r.module, "
                "r.root_cause, r.patch_summary, r.tests_run, r.revision, r.status, "
                "r.verified_clue_only, r.created_at, bm25(repair_experiences_fts) AS rank "
                "FROM repair_experiences_fts "
                "JOIN repair_experiences r ON r.id = repair_experiences_fts.rowid "
                f"WHERE {' AND '.join(where_clauses)} "
                "ORDER BY rank ASC, r.id DESC "
                "LIMIT ?"
            )
            rows = conn.execute(sql, [fts_query, *params, safe_limit]).fetchall()
        else:
            sql = (
                "SELECT r.id, r.ticket_id, r.fingerprint, r.error_type, r.module, "
                "r.root_cause, r.patch_summary, r.tests_run, r.revision, r.status, "
                "r.verified_clue_only, r.created_at, NULL AS rank "
                "FROM repair_experiences r "
                f"WHERE {' AND '.join(filters)} "
                "ORDER BY r.id DESC "
                "LIMIT ?"
            )
            rows = conn.execute(sql, [*params, safe_limit]).fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        results.append(
            {
                "id": int(row["id"]),
                "ticket_id": row["ticket_id"],
                "fingerprint": row["fingerprint"],
                "error_type": row["error_type"],
                "module": row["module"],
                "root_cause": row["root_cause"],
                "patch_summary": row["patch_summary"],
                "tests_run": row["tests_run"],
                "revision": row["revision"],
                "status": row["status"],
                "verified_clue_only": True,
                "clue_only": True,
                "proof_of_current_fix": False,
                "created_at": row["created_at"],
                "rank": row["rank"],
            }
        )
    return results
