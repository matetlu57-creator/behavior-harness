"""Per-run SQLite (WAL) persistence and review metrics for video-only runs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

VIDEO_MODEL = "gemini-helium"
TARGET_CLIP_COUNT = 50

RULES: dict[str, tuple[str, int, bool]] = {
    "Attack": ("攻击", 5, False),
    "Rearing": ("站立", 7, False),
    "Grooming": ("理毛", 7, False),
    "Chasing": ("追逐", 7, False),
    "SocialAggregation": ("社会聚集", 30, True),
    "GroupSynchronousMovement": ("群体同步运动", 30, True),
    "Huddling": ("扎堆", 50, True),
    "GroupDispersal": ("群体分散", 50, True),
}

CALL_STATUSES = frozenset({"preparing", "completed", "failed", "outcome_unknown"})
_DECISION_ALIASES = {
    "approved": "approved",
    "pass": "approved",
    "通过": "approved",
    "rejected": "rejected",
    "reject": "rejected",
    "fail": "rejected",
    "拒绝": "rejected",
    "unresolved": "unresolved",
    "pending": "unresolved",
    "待定": "unresolved",
    "未解决": "unresolved",
}
_CANNOT_COMPUTE = "无法计算"


class OutcomeUnknownError(RuntimeError):
    """Raised when a paid call receipt has status=outcome_unknown and must pause."""

    def __init__(self, call_ids: list[str], message: str | None = None):
        self.call_ids = list(call_ids)
        detail = ", ".join(self.call_ids)
        super().__init__(message or f"存在结果未知的付费请求 ({detail})，已暂停且禁止自动重试。")


class DuplicateCallError(RuntimeError):
    """Raised when attempting to re-dispatch a completed or active call."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def compute_range_partition(
    frame_count: int,
    checked_ranges: Iterable[tuple[int, int] | list[int]],
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Merge checked [start, end) intervals and return (checked, unchecked) covering [0, frame_count)."""
    if type(frame_count) is not int or frame_count < 0:
        raise ValueError(f"无效总帧数: {frame_count!r}")
    validated: list[tuple[int, int]] = []
    for rng in checked_ranges:
        if (
            not isinstance(rng, (list, tuple))
            or len(rng) != 2
            or type(rng[0]) is not int
            or type(rng[1]) is not int
            or not (0 <= rng[0] < rng[1] <= frame_count)
        ):
            raise ValueError(f"无效已检查帧区间: {rng!r}")
        validated.append((rng[0], rng[1]))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(validated):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    unchecked: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if cursor < start:
            unchecked.append((cursor, start))
        cursor = end
    if cursor < frame_count:
        unchecked.append((cursor, frame_count))
    return merged, unchecked


def sha256_file(path: str | Path, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _guard_state_db_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.name.lower() == "harness.sqlite3" and resolved.parent.name.lower() == "data":
        raise ValueError("video_only_state 禁止使用主应用账本 data/harness.sqlite3")
    return resolved


def review_summary(
    decisions: Iterable[Mapping[str, Any] | tuple[str, str]],
    *,
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
) -> dict[str, Any]:
    """Summarize human review decisions per behavior without claiming recall."""
    per_behavior: dict[str, dict[str, Any]] = {
        behavior: {
            "chinese_name": chinese_name,
            "approved": 0,
            "rejected": 0,
            "unresolved": 0,
            "pass_rate": _CANNOT_COMPUTE,
        }
        for behavior, (chinese_name, _, _) in rules.items()
    }
    total_approved = 0
    total_rejected = 0
    total_unresolved = 0

    for item in decisions:
        if isinstance(item, Mapping):
            behavior = item.get("behavior")
            raw_decision = item.get("decision", item.get("status"))
        elif isinstance(item, tuple) and len(item) == 2:
            behavior, raw_decision = item
        else:
            raise ValueError("审核记录必须是包含 behavior/decision 的映射或二元组")
        if behavior not in rules:
            raise ValueError(f"未知行为类别: {behavior}")
        normalized = _DECISION_ALIASES.get(str(raw_decision).strip().lower())
        if normalized is None:
            normalized = _DECISION_ALIASES.get(str(raw_decision).strip())
        if normalized is None:
            raise ValueError(f"未知审核结论: {raw_decision}")
        per_behavior[behavior][normalized] += 1
        if normalized == "approved":
            total_approved += 1
        elif normalized == "rejected":
            total_rejected += 1
        else:
            total_unresolved += 1

    for stats in per_behavior.values():
        denom = stats["approved"] + stats["rejected"]
        stats["pass_rate"] = stats["approved"] / denom if denom > 0 else _CANNOT_COMPUTE

    overall_denom = total_approved + total_rejected
    return {
        "behaviors": per_behavior,
        "overall": {
            "approved": total_approved,
            "rejected": total_rejected,
            "unresolved": total_unresolved,
            "pass_rate": total_approved / overall_denom if overall_denom > 0 else _CANNOT_COMPUTE,
        },
        "recall": f"{_CANNOT_COMPUTE}（缺少独立全量人工标注真值）",
    }


class VideoOnlyState:
    """Isolated per-run SQLite (WAL) store for headers, ranges, events, receipts, checkpoints."""

    def __init__(self, db_path: str | Path):
        self.path = _guard_state_db_path(Path(db_path))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS run_header (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    video_sha256 TEXT NOT NULL,
                    video_name TEXT NOT NULL,
                    fps REAL NOT NULL,
                    fps_fraction TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    frame_count INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    target_clip_count INTEGER NOT NULL,
                    analysis_status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (analysis_status IN ('pending', 'completed')),
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS frame_ranges (
                    start_frame INTEGER NOT NULL,
                    end_frame INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('unchecked', 'checked')),
                    source TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (start_frame, end_frame)
                );

                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    behavior TEXT NOT NULL,
                    chinese_name TEXT NOT NULL,
                    start_frame INTEGER NOT NULL,
                    end_frame INTEGER NOT NULL,
                    left_frame INTEGER NOT NULL,
                    right_frame INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'validated',
                    export_path TEXT,
                    export_verified INTEGER NOT NULL DEFAULT 0,
                    export_sha256 TEXT,
                    export_meta_json TEXT,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS call_receipts (
                    call_id TEXT PRIMARY KEY,
                    request_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('preparing', 'completed', 'failed', 'outcome_unknown')),
                    model_version TEXT NOT NULL,
                    usage_json TEXT,
                    error_summary TEXT,
                    response_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS checkpoints (
                    checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    checkpoint_key TEXT,
                    snapshot_hash TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    compaction_stage TEXT,
                    compaction_meta_json TEXT,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS offloaded_records (
                    record_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS run_diagnostics (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    diagnostics_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> VideoOnlyState:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def get_header(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM run_header WHERE id = 1").fetchone()
        if row is None:
            return None
        return dict(row)

    def initialize_or_verify(
        self,
        *,
        video_sha256: str,
        video_name: str,
        media: Mapping[str, Any],
        model_version: str = VIDEO_MODEL,
        rules: Mapping[str, tuple[str, int, bool]] = RULES,
        target_clip_count: int = TARGET_CLIP_COUNT,
        resume: bool = False,
    ) -> dict[str, Any]:
        if model_version != VIDEO_MODEL:
            raise ValueError(f"Unsupported video model: {model_version}")
        rules_json = canonical_json({k: list(v) for k, v in rules.items()})
        fps_value = float(media["fps"])
        fps_fraction = str(media.get("fps_fraction", media["fps"]))
        width = int(media["width"])
        height = int(media["height"])
        frame_count = int(media["frame_count"])

        existing = self.get_header()
        expected = {
            "video_sha256": video_sha256,
            "fps_fraction": fps_fraction,
            "width": width,
            "height": height,
            "frame_count": frame_count,
            "model_version": model_version,
            "rules_json": rules_json,
            "target_clip_count": int(target_clip_count),
        }
        if existing is not None:
            mismatches = [
                f"{key}: expected {expected[key]!r}, got {existing[key]!r}"
                for key in expected
                if existing[key] != expected[key]
            ]
            if mismatches:
                raise ValueError("断点续跑校验失败，输入或冻结配置不一致: " + "; ".join(mismatches))
            return existing
        if resume:
            raise ValueError("请求 resume=True，但状态库中不存在可恢复的运行记录")

        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO run_header (
                    id, video_sha256, video_name, fps, fps_fraction, width, height,
                    frame_count, model_version, rules_json, target_clip_count,
                    analysis_status, created_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    video_sha256,
                    video_name,
                    fps_value,
                    fps_fraction,
                    width,
                    height,
                    frame_count,
                    model_version,
                    rules_json,
                    int(target_clip_count),
                    now,
                ),
            )
            self.conn.execute(
                """
                INSERT INTO frame_ranges (start_frame, end_frame, status, source, updated_at)
                VALUES (0, ?, 'unchecked', 'init', ?)
                """,
                (frame_count, now),
            )
        header = self.get_header()
        assert header is not None
        return header

    def set_ranges(
        self,
        *,
        checked: Iterable[tuple[int, int]] = (),
        unchecked: Iterable[tuple[int, int]] = (),
        source: str = "",
    ) -> None:
        now = time.time()
        with self.conn:
            self.conn.execute("DELETE FROM frame_ranges")
            for status, items in (("checked", checked), ("unchecked", unchecked)):
                for start, end in items:
                    if type(start) is not int or type(end) is not int or not (0 <= start < end):
                        raise ValueError(f"无效帧区间: ({start!r}, {end!r})")
                    self.conn.execute(
                        """
                        INSERT INTO frame_ranges (start_frame, end_frame, status, source, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (start, end, status, source, now),
                    )

    def mark_range_checked(self, start: int, end: int, *, source: str = "analyzer") -> None:
        if type(start) is not int or type(end) is not int or not (0 <= start < end):
            raise ValueError(f"无效帧区间: ({start!r}, {end!r})")
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO frame_ranges (start_frame, end_frame, status, source, updated_at)
                VALUES (?, ?, 'checked', ?, ?)
                ON CONFLICT(start_frame, end_frame) DO UPDATE SET
                    status='checked', source=excluded.source, updated_at=excluded.updated_at
                """,
                (start, end, source, now),
            )

    def get_checked_ranges(self) -> list[tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT start_frame, end_frame FROM frame_ranges WHERE status='checked' ORDER BY start_frame"
        ).fetchall()
        return [(int(r["start_frame"]), int(r["end_frame"])) for r in rows]

    def get_unchecked_ranges(self) -> list[tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT start_frame, end_frame FROM frame_ranges WHERE status='unchecked' ORDER BY start_frame"
        ).fetchall()
        return [(int(r["start_frame"]), int(r["end_frame"])) for r in rows]

    def get_range_sources(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT source FROM frame_ranges ORDER BY source").fetchall()
        return [str(r["source"]) for r in rows if r["source"]]

    def has_analysis_completed(self) -> bool:
        header = self.get_header()
        return bool(header and header["analysis_status"] == "completed")

    def record_events(
        self,
        events: Iterable[tuple[str, str, tuple[str, int, int, int, int]]],
        *,
        mark_completed: bool = True,
        checked_range: tuple[int, int] | None = None,
        checked_ranges: Iterable[tuple[int, int]] | None = None,
        unchecked_ranges: Iterable[tuple[int, int]] | None = None,
        coverage_source: str = "analysis",
    ) -> None:
        """Persist validated events as (event_id, chinese_name, (behavior, start, end, left, right))."""
        now = time.time()
        with self.conn:
            for event_id, chinese_name, event in events:
                behavior, start, end, left, right = event
                self.conn.execute(
                    """
                    INSERT INTO events (
                        event_id, behavior, chinese_name, start_frame, end_frame,
                        left_frame, right_frame, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'validated', ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        behavior=excluded.behavior,
                        chinese_name=excluded.chinese_name,
                        start_frame=excluded.start_frame,
                        end_frame=excluded.end_frame,
                        left_frame=excluded.left_frame,
                        right_frame=excluded.right_frame,
                        updated_at=excluded.updated_at
                    """,
                    (event_id, behavior, chinese_name, start, end, left, right, now),
                )
            if checked_ranges is not None or unchecked_ranges is not None:
                self.conn.execute("DELETE FROM frame_ranges")
                for status, items in (
                    ("checked", checked_ranges or ()),
                    ("unchecked", unchecked_ranges or ()),
                ):
                    for start, end in items:
                        if type(start) is not int or type(end) is not int or not (0 <= start < end):
                            raise ValueError(f"无效帧区间: ({start!r}, {end!r})")
                        self.conn.execute(
                            """
                            INSERT INTO frame_ranges (start_frame, end_frame, status, source, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (start, end, status, coverage_source, now),
                        )
            elif checked_range is not None:
                c_start, c_end = checked_range
                self.conn.execute(
                    "DELETE FROM frame_ranges WHERE start_frame = ? AND end_frame = ?", (c_start, c_end)
                )
                self.conn.execute(
                    """
                    INSERT INTO frame_ranges (start_frame, end_frame, status, source, updated_at)
                    VALUES (?, ?, 'checked', ?, ?)
                    """,
                    (c_start, c_end, coverage_source, now),
                )
            if mark_completed:
                self.conn.execute("UPDATE run_header SET analysis_status='completed' WHERE id = 1")

    def list_events(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["export_verified"] = bool(item["export_verified"])
            if item["export_meta_json"]:
                item["export_meta"] = json.loads(item["export_meta_json"])
            else:
                item["export_meta"] = None
            result.append(item)
        return result

    def mark_exported(
        self,
        event_id: str,
        *,
        export_path: str | Path,
        export_sha256: str,
        export_meta: Mapping[str, Any],
    ) -> None:
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                UPDATE events
                SET status='exported',
                    export_path=?,
                    export_verified=1,
                    export_sha256=?,
                    export_meta_json=?,
                    updated_at=?
                WHERE event_id=?
                """,
                (str(export_path), export_sha256, canonical_json(dict(export_meta)), now, event_id),
            )

    def mark_export_failed(self, event_id: str, *, reason: str) -> None:
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                UPDATE events
                SET status='export_failed',
                    export_verified=0,
                    export_meta_json=?,
                    updated_at=?
                WHERE event_id=?
                """,
                (canonical_json({"error": reason}), now, event_id),
            )

    def is_event_exported_and_valid(self, event_id: str) -> bool:
        row = self.conn.execute(
            "SELECT export_path, export_verified, export_sha256 FROM events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if row is None or not row["export_verified"] or not row["export_path"]:
            return False
        path = Path(row["export_path"])
        if not path.is_file():
            return False
        expected_sha = row["export_sha256"]
        return bool(expected_sha and sha256_file(path) == expected_sha)

    def outcome_unknown_calls(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM call_receipts WHERE status='outcome_unknown' ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]

    def has_outcome_unknown(self) -> bool:
        return bool(self.outcome_unknown_calls())

    def assert_no_outcome_unknown(self) -> None:
        unknown = self.outcome_unknown_calls()
        if unknown:
            raise OutcomeUnknownError([str(row["call_id"]) for row in unknown])

    def reserve_call(
        self,
        call_id: str,
        request_sha256: str,
        *,
        model_version: str = VIDEO_MODEL,
        require_no_duplicate: bool = True,
    ) -> dict[str, Any]:
        if model_version != VIDEO_MODEL:
            raise ValueError(f"Unsupported video model: {model_version}")
        self.assert_no_outcome_unknown()
        existing = self.conn.execute(
            "SELECT * FROM call_receipts WHERE call_id=? OR request_sha256=?",
            (call_id, request_sha256),
        ).fetchall()
        for row in existing:
            if row["status"] == "outcome_unknown":
                raise OutcomeUnknownError([str(row["call_id"])])
            if require_no_duplicate and row["status"] in {"preparing", "completed"}:
                raise DuplicateCallError(
                    f"禁止重复派发请求: call_id={row['call_id']}, status={row['status']}"
                )
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO call_receipts (
                    call_id, request_sha256, status, model_version, created_at, updated_at
                ) VALUES (?, ?, 'preparing', ?, ?, ?)
                """,
                (call_id, request_sha256, model_version, now, now),
            )
        row = self.conn.execute("SELECT * FROM call_receipts WHERE call_id=?", (call_id,)).fetchone()
        assert row is not None
        return dict(row)

    def settle_call(
        self,
        call_id: str,
        *,
        status: str,
        usage: Mapping[str, Any] | None = None,
        error_summary: str | None = None,
        response: Any = None,
    ) -> dict[str, Any]:
        if status not in CALL_STATUSES or status == "preparing":
            raise ValueError(f"无效回执终态: {status}")
        existing = self.conn.execute(
            "SELECT status FROM call_receipts WHERE call_id=?", (call_id,)
        ).fetchone()
        if existing is None:
            raise KeyError(f"未知 call_id: {call_id}")
        if existing["status"] == "outcome_unknown" and status != "outcome_unknown":
            raise OutcomeUnknownError(
                [call_id],
                f"请求 {call_id} 已标记为 outcome_unknown，禁止自动改写或重试。",
            )
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                UPDATE call_receipts
                SET status=?, usage_json=?, error_summary=?, response_json=?, updated_at=?
                WHERE call_id=?
                """,
                (
                    status,
                    canonical_json(dict(usage)) if usage is not None else None,
                    error_summary,
                    canonical_json(response) if response is not None else None,
                    now,
                    call_id,
                ),
            )
        row = self.conn.execute("SELECT * FROM call_receipts WHERE call_id=?", (call_id,)).fetchone()
        assert row is not None
        return dict(row)

    def list_call_receipts(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM call_receipts ORDER BY created_at, call_id").fetchall()
        receipts: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["usage"] = json.loads(item["usage_json"]) if item["usage_json"] else None
            receipts.append(item)
        return receipts

    def offload_record(self, record_key: str, payload: Any) -> dict[str, str]:
        encoded = canonical_json(payload)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO offloaded_records (record_key, payload_json, payload_sha256, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(record_key) DO UPDATE SET
                    payload_json=excluded.payload_json,
                    payload_sha256=excluded.payload_sha256,
                    created_at=excluded.created_at
                """,
                (record_key, encoded, digest, now),
            )
        return {"record_key": record_key, "payload_sha256": digest}

    def load_offloaded_record(self, record_key: str) -> Any | None:
        row = self.conn.execute(
            "SELECT payload_json FROM offloaded_records WHERE record_key=?",
            (record_key,),
        ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    def save_diagnostics(self, diagnostics: Mapping[str, Any]) -> None:
        encoded = canonical_json(dict(diagnostics))
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO run_diagnostics (id, diagnostics_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    diagnostics_json=excluded.diagnostics_json,
                    updated_at=excluded.updated_at
                """,
                (encoded, now),
            )

    def get_diagnostics(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT diagnostics_json FROM run_diagnostics WHERE id = 1").fetchone()
        return json.loads(row["diagnostics_json"]) if row is not None else None

    def save_checkpoint(
        self,
        snapshot: Mapping[str, Any],
        *,
        checkpoint_key: str | None = None,
        compaction_stage: str | None = None,
        compaction_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        encoded = canonical_json(dict(snapshot))
        snap_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        now = time.time()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO checkpoints (
                    checkpoint_key, snapshot_hash, snapshot_json,
                    compaction_stage, compaction_meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint_key,
                    snap_hash,
                    encoded,
                    compaction_stage,
                    canonical_json(dict(compaction_meta)) if compaction_meta is not None else None,
                    now,
                ),
            )
        return {
            "checkpoint_id": int(cur.lastrowid),
            "checkpoint_key": checkpoint_key,
            "snapshot_hash": snap_hash,
            "compaction_stage": compaction_stage,
            "compaction_meta": dict(compaction_meta) if compaction_meta is not None else None,
        }

    def latest_checkpoint(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM checkpoints ORDER BY checkpoint_id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return {
            "checkpoint_id": int(row["checkpoint_id"]),
            "checkpoint_key": row["checkpoint_key"],
            "snapshot_hash": row["snapshot_hash"],
            "snapshot": json.loads(row["snapshot_json"]),
            "compaction_stage": row["compaction_stage"],
            "compaction_meta": json.loads(row["compaction_meta_json"])
            if row["compaction_meta_json"]
            else None,
            "created_at": row["created_at"],
        }

    def list_checkpoints(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM checkpoints ORDER BY checkpoint_id ASC").fetchall()
        return [
            {
                "checkpoint_id": int(row["checkpoint_id"]),
                "checkpoint_key": row["checkpoint_key"],
                "snapshot_hash": row["snapshot_hash"],
                "compaction_stage": row["compaction_stage"],
                "compaction_meta": (
                    json.loads(row["compaction_meta_json"]) if row["compaction_meta_json"] else None
                ),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
