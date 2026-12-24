"""Recover complete immutable files into the index; never uploads, cuts, or calls a model."""

import hashlib
import json
import os
import re
import zipfile
from pathlib import Path

from .config import data_root
from .conversation_store import TERMINAL
from .domain import DomainError
from .store import audit, connect, encode, now, uid


def write_receipt(path, record):
    temporary = path.with_name("." + path.name + "." + uid() + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(encode(record))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)  # Atomic and exclusive; never replaces an existing receipt.
    finally:
        temporary.unlink(missing_ok=True)


def has_receipts(run_id):
    return any((data_root() / "conversation_exports" / run_id).glob("*.receipt.json"))


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def recover(conversation_id, run_id):
    with connect() as db:
        row = db.execute(
            "SELECT state FROM analysis_runs WHERE id=? AND conversation_id=?", (run_id, conversation_id)
        ).fetchone()
        if row is None:
            raise DomainError("运行不存在。", "NOT_FOUND", 404)
        if row[0] not in TERMINAL:
            raise DomainError("运行仍在生成文件，请等待当前步骤结束再恢复。", "RUN_ACTIVE", 409)
    root = (data_root() / "conversation_exports" / run_id).resolve()
    base = (data_root() / "conversation_exports").resolve()
    if not re.fullmatch(r"[a-f0-9]{32}", run_id) or root.parent != base:
        raise DomainError("恢复路径不合法。")
    verified = []
    for receipt in root.glob("*.receipt.json"):
        if receipt.stat().st_size > 1024 * 1024:
            raise DomainError("恢复收据过大。")
        record = json.loads(receipt.read_text(encoding="utf-8"))
        identifier = record.get("id", "")
        if (
            not re.fullmatch(r"[a-f0-9]{32}", identifier)
            or receipt.name != identifier + ".receipt.json"
            or record.get("conversation_id") != conversation_id
            or record.get("run_id") != run_id
            or record.get("summary", {}).get("id") != identifier
        ):
            raise DomainError("恢复收据不属于当前对话与运行。", "RECOVERY_BINDING_INVALID")
        for field in ("archive", "video"):
            path = Path(record[field + "_path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file() or _sha(path) != record[field + "_sha256"]:
                raise DomainError("恢复文件缺失或哈希改变。", "EXPORT_CHANGED", 409)
        expected = {item["name"]: item for item in record["summary"]["files"]}
        if set(expected) != {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}:
            raise DomainError("恢复文件集合不符。")
        with zipfile.ZipFile(record["archive_path"]) as archive:
            if set(archive.namelist()) != set(expected) or len(archive.namelist()) != 4:
                raise DomainError("恢复 ZIP 文件集合不符。")
            for name, detail in expected.items():
                with archive.open(name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != detail["sha256"]:
                        raise DomainError("恢复 ZIP 内容哈希不符。", "EXPORT_CHANGED", 409)
        record["summary"]["preview_url"] = f"/conversations/{conversation_id}/artifacts/{identifier}/video"
        record["summary"]["download_url"] = (
            f"/conversations/{conversation_id}/artifacts/{identifier}/download"
        )
        verified.append(record)
    if not verified:
        raise DomainError(
            "没有可恢复的完整文件；已保存的模型候选仍保留，请检查导出错误。", "RECOVERY_NOT_READY", 409
        )
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT record,state FROM analysis_runs WHERE id=? AND conversation_id=?",
            (run_id, conversation_id),
        ).fetchone()
        if row is None:
            raise DomainError("运行不存在。", "NOT_FOUND", 404)
        if row[1] not in TERMINAL:
            raise DomainError("运行仍在生成文件，请稍后恢复。", "RUN_ACTIVE", 409)
        for item in verified:
            existing = db.execute(
                "SELECT archive_sha256 FROM conversation_artifacts WHERE id=?", (item["id"],)
            ).fetchone()
            if existing:
                if existing[0] != item["archive_sha256"]:
                    raise DomainError("恢复索引与原内容冲突。", "VERSION_CONFLICT", 409)
                continue
            db.execute(
                "INSERT INTO conversation_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    item["id"],
                    conversation_id,
                    run_id,
                    item["archive_path"],
                    item["archive_sha256"],
                    item["video_path"],
                    item["video_sha256"],
                    encode(item["summary"]),
                    item["created_at"],
                ),
            )
            audit(db, "recover_conversation_artifact", item["id"], {"run_id": run_id})
        record = json.loads(row[0])
        record.update(
            recovery_url=None,
            phase_label="已恢复完整文件，原分析与费用状态保留",
            error_message="完整文件已恢复登记，无需重新调用模型；原状态与费用预留保持。",
        )
        db.execute(
            "UPDATE analysis_runs SET record=?,updated_at=? WHERE id=?", (encode(record), now(), run_id)
        )
