"""Persistent output audit and human decisions; LangGraph owns all routing."""

import copy
import json
import uuid
from dataclasses import asdict, replace
from pathlib import Path

from .config import data_root
from .dataset_outputs import (
    LAYOUT,
    audit_bundle,
    normalize,
    read_parent,
    reviewed_values,
    verify_bundle,
    write_bundle,
)
from .domain import DomainError
from .store import audit, connect, encode, now, uid
from .workflow_prompts import digest


def audit_quantity(selected_count: int, target_clips: int) -> dict:
    """Audit total valid clips against user collection target."""
    passed = selected_count >= target_clips
    return {
        "target_clips": target_clips,
        "actual_clips": selected_count,
        "passed": passed,
        "status": "数量目标已达标" if passed else "数量目标未达标",
        "gap_summary": (
            f"有效片段总数 {selected_count} 已达到采集目标 {target_clips} 段。"
            if passed
            else f"有效片段总数 {selected_count} 未达到采集目标 {target_clips} 段；需查漏复核。"
        ),
    }


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS dataset_outputs(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      artifact_id TEXT NOT NULL UNIQUE REFERENCES conversation_artifacts(id),draft TEXT NOT NULL,
      audit TEXT NOT NULL,publication TEXT,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS dataset_review_sets(
      id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES analysis_runs(id),chunk_no INTEGER NOT NULL,
      interrupt_id TEXT NOT NULL UNIQUE,record TEXT NOT NULL,created_at TEXT NOT NULL);
    """)


def audit_scope(snapshot, data):
    from .clip_overlap import (
        POLICY,
        inspect_selections,
        require_nonoverlap,
        selection_from_values,
        stored_selections,
    )
    from . import analysis_worker as ledger

    overlap_policy = snapshot["plan"].get("clip_overlap_policy") == POLICY
    wanted = {e["candidate_id"] for e in data["events"]}
    with connect() as db:
        artifacts = [
            dict(r)
            for r in db.execute("SELECT * FROM conversation_artifacts WHERE run_id=?", (snapshot["run_id"],))
        ]
    selected = [r for r in artifacts if json.loads(r["summary"])["candidate_id"] in wanted]
    if wanted != {json.loads(r["summary"])["candidate_id"] for r in selected}:
        raise DomainError("应审核的候选导出缺失。", "OUTPUT_AUDIT_FAILED")
    if overlap_policy:
        cross_report = inspect_selections(stored_selections(snapshot, actual=True))
        ledger.update_run(snapshot["run_id"], clip_overlap_audit=cross_report)
        require_nonoverlap(cross_report)

    for artifact in selected:
        with connect() as db:
            existing = db.execute(
                "SELECT * FROM dataset_outputs WHERE artifact_id=?", (artifact["id"],)
            ).fetchone()
        if existing:
            bundle = json.loads(existing["draft"])
            verify_bundle(bundle)
            read_parent(artifact)
            report = json.loads(existing["audit"])
            if not report["passed"] or report["sha256"] != digest(
                {k: v for k, v in report.items() if k != "sha256"}
            ):
                raise DomainError("已审核的草案回执已改变。", "OUTPUT_CHANGED")
            continue
        identifier = uid()
        try:
            parent = read_parent(artifact)
            values = normalize(parent, export_profile=snapshot["plan"]["export_profile"])
            values["metadata"]["provenance"]["output_contract"] = snapshot["plan"]["output_contract"]
            root = data_root() / "dataset_drafts"
            if snapshot["plan"].get("output_layout") == LAYOUT:
                root = root / snapshot["run_id"] / values["annotation"]["behavior"]
            bundle = write_bundle(root, identifier, values, parent["video"])
            report = audit_bundle(bundle, parent, export_profile=snapshot["plan"]["export_profile"])
            if overlap_policy:
                selected_clip = selection_from_values(
                    values["annotation"], values["metadata"], artifact["id"]
                )
                report["clip_overlap"] = {
                    "policy": POLICY,
                    "selection": asdict(selected_clip),
                    "participants_complete": selected_clip.participants_complete,
                    "status": "known_ids_checked"
                    if selected_clip.mouse_ids and selected_clip.participants_complete
                    else "participants_unresolved",
                }
                report["checks"].append("same_behavior_shared_id_actual_crop")
            report["sha256"] = digest({k: v for k, v in report.items() if k != "sha256"})
        except DomainError as exc:
            with connect() as db:
                audit(
                    db,
                    "audit_dataset_output_failed",
                    artifact["id"],
                    {"run_id": snapshot["run_id"], "code": exc.code, "message": exc.message},
                )
            raise
        with connect() as db:
            db.execute(
                "INSERT INTO dataset_outputs VALUES(?,?,?,?,?,?,NULL,?)",
                (
                    identifier,
                    snapshot["run_id"],
                    data["chunk"]["index"],
                    artifact["id"],
                    encode(bundle),
                    encode(report),
                    now(),
                ),
            )
            audit(
                db,
                "audit_dataset_output",
                identifier,
                {"run_id": snapshot["run_id"], "audit_sha256": report["sha256"], "human_confirmed": False},
            )

    # Quantity audit against user collection target only after full bundle audit and deduplication
    target_event_count = snapshot.get("plan", {}).get("target_event_count")
    if target_event_count is not None:
        with connect() as db:
            valid_count = db.execute(
                "SELECT COUNT(*) FROM dataset_outputs WHERE run_id=?",
                (snapshot["run_id"],),
            ).fetchone()[0]
        quantity_report = audit_quantity(valid_count, target_event_count)
        ledger.update_run(snapshot["run_id"], quantity_audit=quantity_report)
    else:
        ledger.update_run(snapshot["run_id"], quantity_audit=None)

    return targets(snapshot["run_id"], data["chunk"]["index"])


def targets(run_id, chunk_no=None):
    with connect() as db:
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT o.*,a.summary FROM dataset_outputs o JOIN conversation_artifacts a ON a.id=o.artifact_id WHERE o.run_id=? ORDER BY o.created_at,o.id",
                (run_id,),
            )
        ]
    result = []
    for row in rows:
        if chunk_no is not None and row["chunk_no"] != chunk_no:
            continue
        bundle = json.loads(row["draft"])
        a = json.loads((Path(bundle["path"]) / "annotation.json").read_text(encoding="utf-8"))
        summary = json.loads(row["summary"])
        result.append(
            {
                "output_id": row["id"],
                "artifact_id": row["artifact_id"],
                "behavior": a["behavior"],
                "mouse_ids": a["mouse_ids"],
                "participants": [
                    {"role_name": p["role_name"], "track_ids": p["track_ids"]}
                    for p in a.get("participants") or []
                ],
                "audit": json.loads(row["audit"]),
                "preview_url": summary["preview_url"],
                "chunk_no": row["chunk_no"],
                "publication": json.loads(row["publication"]) if row["publication"] else None,
            }
        )
    return result


def review_set(identifier, run_id, chunk_no):
    with connect() as db:
        row = db.execute(
            "SELECT record FROM dataset_review_sets WHERE id=? AND run_id=? AND chunk_no=?",
            (identifier, run_id, chunk_no),
        ).fetchone()
    if row is None:
        raise DomainError("缺少当前样本的人工决定回执。", "OUTPUT_REVIEW_REQUIRED")
    result = json.loads(row[0])
    if result["sha256"] != digest({k: v for k, v in result.items() if k != "sha256"}):
        raise DomainError("保存的审核决定已改变。", "OUTPUT_REVIEW_CONFLICT")
    return result


def reviewed_overlap(snapshot, choices, review_kind):
    from .clip_overlap import inspect_selections, require_nonoverlap, stored_selections

    decisions = {d["output_id"]: d for d in choices}
    with connect() as db:
        identities = {
            r["artifact_id"]: r["id"]
            for r in db.execute(
                "SELECT id,artifact_id FROM dataset_outputs WHERE run_id=?", (snapshot["run_id"],)
            )
        }
    final_selections = []
    for selected in stored_selections(snapshot, actual=True):
        decision = decisions.get(identities.get(selected.selection_id))
        if decision and decision["decision"] == "reject":
            continue
        if decision:
            if review_kind == "human_behavior" and not decision["mouse_ids"]:
                raise DomainError("参与ID尚未明确，请补全ID或拒绝该样本。", "OUTPUT_PARTICIPANTS_UNRESOLVED")
            selected = replace(
                selected,
                mouse_ids=tuple(sorted(decision["mouse_ids"])),
                participants_complete=review_kind == "human_behavior" or selected.participants_complete,
            )
        final_selections.append(selected)
    return require_nonoverlap(inspect_selections(final_selections))


def publish_scope(snapshot, data):
    if not data.get("dataset_targets"):
        return []
    record = review_set(data["dataset_review_set_id"], snapshot["run_id"], data["chunk"]["index"])
    if snapshot["plan"].get("clip_overlap_policy"):
        from .analysis_worker import update_run

        checked = reviewed_overlap(snapshot, record["decisions"], record["review_kind"])
        update_run(snapshot["run_id"], clip_overlap_audit=checked)
    published = []
    for decision in record["decisions"]:
        with connect() as db:
            row = dict(
                db.execute(
                    "SELECT * FROM dataset_outputs WHERE id=? AND run_id=?",
                    (decision["output_id"], snapshot["run_id"]),
                ).fetchone()
            )
            artifact = dict(
                db.execute(
                    "SELECT * FROM conversation_artifacts WHERE id=? ", (row["artifact_id"],)
                ).fetchone()
            )
        if row["publication"]:
            published.append(json.loads(row["publication"]))
            continue
        if decision["decision"] == "reject":
            publication = {
                "output_id": row["id"],
                "decision": "rejected",
                "review_set_id": record["id"],
                "training_ready": False,
            }
        else:
            parent = read_parent(artifact)
            draft = json.loads(row["draft"])
            verify_bundle(draft)
            if json.loads(row["audit"])["sha256"] != decision["audit_sha256"]:
                raise DomainError("人工确认后的输出草案已改变，未发布。", "OUTPUT_CHANGED")
            values = {
                key: json.loads((Path(draft["path"]) / name).read_text(encoding="utf-8"))
                for key, name in (
                    ("annotation", "annotation.json"),
                    ("metadata", "metadata.json"),
                    ("tracks", "tracks.json"),
                )
            }
            values = reviewed_values(
                values,
                decision,
                review_kind=record["review_kind"],
                reviewer=record["reviewer_label"],
                note=record["note"],
            )
            root = data_root() / "dataset_publications" / record["id"]
            if snapshot["plan"].get("output_layout") == LAYOUT:
                root = root / values["annotation"]["behavior"]
            bundle = write_bundle(root, row["id"], values, parent["video"])
            report = audit_bundle(
                bundle,
                parent,
                export_profile=snapshot["plan"]["export_profile"],
                human_review={
                    "review_kind": record["review_kind"],
                    "manual_review_id": decision["sample_review_id"],
                    "decision": decision,
                },
            )
            publication = {
                "output_id": row["id"],
                "decision": "accepted",
                "review_set_id": record["id"],
                "review_kind": record["review_kind"],
                "training_ready": record["review_kind"] == "human_behavior",
                "bundle": bundle,
                "audit": report,
            }
        with connect() as db:
            db.execute(
                "UPDATE dataset_outputs SET publication=? WHERE id=? AND publication IS NULL",
                (encode(publication), row["id"]),
            )
            audit(
                db,
                "publish_dataset_review_successor",
                row["id"],
                {k: publication[k] for k in ("review_set_id", "decision", "training_ready")},
            )
        published.append(publication)
    return published


def persist_review(db, *, run_id, chunk_no, interrupt_id, choices, reviewer, note, review_kind, signature):
    identifier = uid()
    decisions = copy.deepcopy(choices)
    for d in decisions:
        d["sample_review_id"] = uuid.uuid4().hex[:24]
    record = {
        "id": identifier,
        "run_id": run_id,
        "chunk_no": chunk_no,
        "interrupt_id": interrupt_id,
        "review_kind": review_kind,
        "reviewer_label": reviewer,
        "note": note,
        "decisions": decisions,
        "created_at": now(),
        "request_sha256": signature,
        "reviewer_identity_assurance": "local_self_attestation_no_authentication",
    }
    record["sha256"] = digest(record)
    db.execute(
        "INSERT INTO dataset_review_sets VALUES(?,?,?,?,?,?)",
        (identifier, run_id, chunk_no, interrupt_id, encode(record), now()),
    )
    audit(
        db,
        "record_dataset_review",
        identifier,
        {"run_id": run_id, "review_kind": review_kind, "sha256": record["sha256"]},
    )
    return record
