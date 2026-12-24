"""Immutable whole-run delivery artifacts; LangGraph owns execution and authorization."""

import hashlib
import json
import re
import zipfile
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from fastapi.responses import FileResponse

from .clip_export import BUNDLE_NAMES, _sha256
from .clip_overlap import inspect_selections, require_nonoverlap, selection_from_values
from .config import data_root
from .conversation_recovery import write_receipt
from .dataset_outputs import LABELS, LAYOUT, role_observations, verify_bundle
from .domain import DomainError
from .store import audit, connect, encode, now, uid
from .workflow_prompts import digest

POLICY = "gemini_tools_archive_v1"


@lru_cache(maxsize=128)
def _verify_immutable(path, expected_sha256, signature):
    if _sha256(path) != expected_sha256:
        raise DomainError("下载文件已改变，拒绝传输。", "EXPORT_CHANGED", 409)


def verify_immutable_file(path, expected_sha256):
    """Reuse SHA verification only while the same file's identity and timestamps match."""
    path = Path(path).resolve()
    if not path.is_file():
        raise DomainError("下载文件缺失。", "EXPORT_MISSING", 409)
    stat = path.stat()
    signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    _verify_immutable(str(path), expected_sha256, signature)
    return stat


def verified_file_response(path, expected_sha256, *, filename=None, media_type="application/zip"):
    stat = verify_immutable_file(path, expected_sha256)
    return FileResponse(
        path,
        filename=filename,
        media_type=media_type,
        stat_result=stat,
        headers={"ETag": f'"{expected_sha256}"', "Cache-Control": "private, no-cache"},
    )


def _run(run_id, version):
    if (
        version not in {"draft", "reviewed"}
        or not isinstance(run_id, str)
        or not re.fullmatch(r"[a-f0-9]{32}", run_id)
    ):
        raise DomainError("交付运行或版本无效。", "DELIVERY_SCOPE_INVALID")
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise DomainError("运行不存在。", "NOT_FOUND", 404)
    snapshot = json.loads(row["snapshot"])
    if snapshot["plan"].get("delivery_policy") != POLICY:
        raise DomainError("当前冻结计划未启用整包交付工具。", "DELIVERY_NOT_ALLOWED", 409)
    return dict(row), snapshot


def _analysis_evidence(snapshot, record, steps):
    audit_nodes = {n["id"] for n in snapshot["graph_config"]["nodes"] if n["type"] == "output_audit"}
    latest = {r["scope"]: r for r in steps if r["node"] in audit_nodes}
    result = []
    for index, step in sorted(latest.items()):
        ref = json.loads(step["result"]).get("scope_ref")
        if not ref:
            continue
        path = Path(ref["path"]).resolve()
        if not path.is_relative_to((data_root() / "graph_runs" / snapshot["run_id"]).resolve()):
            raise DomainError("输出审核的上下文引用越界。", "DELIVERY_SCOPE_INVALID", 409)
        data = json.loads(path.read_text(encoding="utf-8"))
        if digest(data) != ref["sha256"]:
            raise DomainError("输出审核的上下文检查点已改变。", "DELIVERY_CHANGED", 409)
        initial = data.get("initial_video_context", record.get("initial_video_context"))
        summaries = data.get("context_summaries", [])
        result.append(
            {
                "chunk_no": index,
                "audited_scope_sha256": ref["sha256"],
                "initial_video_context": {
                    "sha256": initial.get("sha256"),
                    "source": initial.get("source"),
                    "evidence_revision": initial.get("evidence_revision"),
                    "status": initial.get("status"),
                    "understanding_sha256": digest(initial.get("understanding")),
                }
                if initial
                else None,
                "analysis_progress": data.get("analysis_progress", record.get("analysis_progress")),
                "coverage": data.get("coverage", record.get("coverage", [])),
                "discovery_complete": data.get("discovery_complete"),
                "context_compressions": len(summaries),
                "native_context_recovery": {
                    key: data["provider_context_recovery"].get(key)
                    for key in (
                        "policy",
                        "native_state_preserved",
                        "recovery_count",
                        "history_sources",
                    )
                }
                if data.get("provider_context_recovery")
                else None,
                "context_summary_references": [
                    {
                        "source": s.get("source"),
                        "summary_sha256": digest(s.get("summary")),
                        "initial_context_sha256": s.get("initial_context_sha256"),
                        "context_checkpoint_sha256": s.get("context_checkpoint_sha256"),
                        "native_history_sha256": s.get("native_history_archive", {}).get("sha256"),
                    }
                    for s in summaries
                ],
                "coverage_claim": "model_reported_review_progress_not_exhaustive_framewise_validation",
            }
        )
    if not result:
        initial = record.get("initial_video_context")
        result.append(
            {
                "initial_video_context": {
                    k: initial.get(k) for k in ("sha256", "source", "evidence_revision", "status")
                }
                if initial
                else None,
                "analysis_progress": record.get("analysis_progress"),
                "context_compressions": record.get("context_compressions"),
                "native_context_recovery": record.get("native_context_recovery"),
                "coverage": record.get("coverage", []),
                "coverage_claim": "model_reported_review_progress_not_exhaustive_framewise_validation",
            }
        )
    return result


def _manifest_data(run_id, version):
    row, snapshot = _run(run_id, version)
    plan = snapshot["plan"]
    grouped = plan.get("output_layout") == LAYOUT
    with connect() as db:
        checkpoints = db.execute(
            "SELECT chunk_no,record FROM harness_checkpoints WHERE run_id=? AND stage='output_audit' AND state='validated' ORDER BY rowid",
            (run_id,),
        ).fetchall()
        outputs = [
            dict(r) for r in db.execute("SELECT * FROM dataset_outputs WHERE run_id=? ORDER BY id", (run_id,))
        ]
        artifacts = {
            r["id"]: dict(r)
            for r in db.execute("SELECT * FROM conversation_artifacts WHERE run_id=?", (run_id,))
        }
        steps = [
            dict(r)
            for r in db.execute(
                "SELECT node,scope,result FROM graph_steps WHERE run_id=? AND status='completed' ORDER BY rowid",
                (run_id,),
            )
        ]
    scopes = {c["index"] for c in plan["chunks"]}
    completed = {r["chunk_no"]: json.loads(r["record"]) for r in checkpoints}
    if set(completed) != scopes:
        raise DomainError("尚未完成全部授权范围的输出审核，不能交付部分结果。", "DELIVERY_INCOMPLETE", 409)
    expected = {identifier for c in completed.values() for identifier in c["outputs"]}
    if expected != {r["id"] for r in outputs}:
        raise DomainError("已审核样本集合不完整或存在额外样本。", "DELIVERY_INCOMPLETE", 409)
    samples, sources, reports, selections, rejected = [], {}, {}, [], []
    behavior_counts = {}
    for output in outputs:
        if output["artifact_id"] not in artifacts:
            raise DomainError("样本不属于当前运行。", "DELIVERY_SCOPE_INVALID", 409)
        if version == "reviewed":
            publication = json.loads(output["publication"]) if output["publication"] else None
            if not publication:
                raise DomainError("尚有样本未经逐片审核。", "OUTPUT_REVIEW_REQUIRED", 409)
            if publication["decision"] == "rejected":
                rejected.append(output["id"])
                continue
            bundle, report = publication["bundle"], publication["audit"]
            allowed_root = data_root() / "dataset_publications"
        else:
            bundle, report = json.loads(output["draft"]), json.loads(output["audit"])
            allowed_root = data_root() / "dataset_drafts"
        root = Path(bundle["path"]).resolve()
        if not root.is_relative_to(allowed_root.resolve()):
            raise DomainError("样本文件不属于本地交付目录。", "DELIVERY_SCOPE_INVALID", 409)
        verify_bundle(bundle)
        if (
            not report.get("passed")
            or report.get("sha256") != digest({k: v for k, v in report.items() if k != "sha256"})
            or report.get("bundle_hashes") != bundle["hashes"]
        ):
            raise DomainError("样本审核回执与文件不一致。", "OUTPUT_CHANGED", 409)
        annotation = json.loads((root / "annotation.json").read_text(encoding="utf-8"))
        metadata = json.loads((root / "metadata.json").read_text(encoding="utf-8"))
        selection = selection_from_values(annotation, metadata, output["id"])
        if plan.get("participant_grounding_policy") == "grounded_participants_v1":
            if not selection.participants_complete or not selection.mouse_ids:
                raise DomainError(
                    "存在未决参与者的样本，不能作为合格交付样本进入片段目录。",
                    "DELIVERY_PARTICIPANT_UNRESOLVED",
                    409,
                )
            from .participant_grounding import expected_participant_bounds

            b_def = next(
                (
                    item["content"]
                    for item in plan.get("behaviors", [])
                    if LABELS.get(item["content"].get("behavior_id")) == selection.behavior
                    or item["content"].get("behavior_id") == selection.behavior
                ),
                {},
            )
            min_c, max_c = expected_participant_bounds(selection.behavior, b_def)
            if len(selection.mouse_ids) < min_c or (max_c is not None and len(selection.mouse_ids) > max_c):
                raise DomainError("样本参与者数量不符合规范。", "DELIVERY_PARTICIPANT_UNRESOLVED", 409)
            if annotation["behavior"] in {"Attack", "Chasing"}:
                role_observations(
                    annotation["behavior"],
                    selection.mouse_ids,
                    annotation.get("participants", []),
                    required=True,
                )
        if (
            selection.source_sha256 != plan["source_video_sha256"]
            or not plan["start_frame"] <= selection.start_frame < selection.end_frame <= plan["end_frame"]
        ):
            raise DomainError("样本来源或裁剪区间不属于冻结计划。", "DELIVERY_SCOPE_INVALID", 409)
        selections.append(selection)
        directory = f"{annotation['behavior']}/{output['id']}/" if grouped else f"clips/{output['id']}/"
        behavior_counts[annotation["behavior"]] = behavior_counts.get(annotation["behavior"], 0) + 1
        members = []
        for name in BUNDLE_NAMES:
            member = directory + name
            sources[member] = root / name
            members.append(
                {"path": member, "bytes": sources[member].stat().st_size, "sha256": bundle["hashes"][name]}
            )
        reports[f"audits/{output['id']}.json"] = report
        samples.append(
            {
                "output_id": output["id"],
                "artifact_id": output["artifact_id"],
                "candidate_id": json.loads(artifacts[output["artifact_id"]]["summary"])["candidate_id"],
                "crop": {**asdict(selection), "mouse_ids": list(selection.mouse_ids)},
                "audit_sha256": report["sha256"],
                "requires_review": annotation.get("requires_review", True),
                "human_confirmed": bool(report.get("human_confirmed")),
                "files": members,
                **({"behavior": annotation["behavior"], "directory": directory} if grouped else {}),
            }
        )
    overlap = require_nonoverlap(inspect_selections(selections))
    reports["audits/clip-overlap.json"] = overlap
    pending_candidates = json.loads(row["record"]).get("pending_candidates", [])
    target_event_count = plan.get("target_event_count")
    quantity_status = None
    quantity_msg = None
    if target_event_count is not None:
        extra_pending = f"；另有 {len(pending_candidates)} 个待决候选已排除" if pending_candidates else ""
        if len(samples) >= target_event_count:
            quantity_status = "target_met"
            quantity_msg = f"数量目标已达标（合格 {len(samples)} / 目标 {target_event_count}{extra_pending}）"
        else:
            quantity_status = "target_not_met"
            quantity_msg = f"数量目标未达标（合格 {len(samples)} / 目标 {target_event_count}{extra_pending}）"
    manifest = {
        "schema_version": "run_delivery_v1",
        "run_id": run_id,
        "conversation_id": row["conversation_id"],
        "version": version,
        "snapshot_sha256": digest(snapshot),
        "graph_digest": snapshot["graph_digest"],
        "prompt_pack_sha256": plan["system_prompts"]["sha256"],
        "source_video_sha256": plan["source_video_sha256"],
        "input_files": [
            {k: f[k] for k in ("name", "sha256", "bytes") if k in f}
            for f in snapshot["input_report"]["files"]
        ],
        "authorized_frame_range_half_open": [plan["start_frame"], plan["end_frame"]],
        "completed_chunks": sorted(scopes),
        "analysis_evidence": _analysis_evidence(
            {**snapshot, "run_id": run_id}, json.loads(row["record"]), steps
        ),
        "samples": samples,
        "rejected_output_ids": rejected,
        "sample_count": len(samples),
        "qualified_count": len(samples),
        "pending_count": len(pending_candidates),
        "pending_candidates": pending_candidates,
        "archive_status": "partial" if pending_candidates else "complete",
        **(
            {
                "quantity_target_status": quantity_status,
                "quantity_target": target_event_count,
                "actual_event_count": len(samples),
                "quantity_target_message": quantity_msg,
            }
            if quantity_status is not None
            else {}
        ),
        **({"output_layout": LAYOUT, "behavior_counts": behavior_counts} if grouped else {}),
        "requires_review": version == "draft" or any(s["requires_review"] for s in samples),
        "training_ready": bool(samples) and all(s["human_confirmed"] for s in samples),
        "overlap_audit": overlap,
        "cost_report_policy": "snapshot_at_archive_finalization_excludes_future_calls",
    }
    return manifest, sources, reports


def run_archive_manifest(run_id, *, version="draft"):
    manifest, _, _ = _manifest_data(run_id, version)
    return {"manifest": manifest, "manifest_sha256": digest(manifest)}


def _receipt(run_id, version):
    row, _ = _run(run_id, version)
    root = data_root() / "run_archives" / run_id
    path = root / f"{version}.receipt.json"
    if not path.exists():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    if (
        record.get("receipt_sha256") != digest({k: v for k, v in record.items() if k != "receipt_sha256"})
        or record.get("run_id") != run_id
        or record.get("conversation_id") != row["conversation_id"]
        or record.get("version") != version
        or Path(record["archive_path"]).resolve()
        != (root / f"{version}-{record['manifest_sha256']}.zip").resolve()
    ):
        raise DomainError("整包交付回执无效。", "DELIVERY_CHANGED", 409)
    return record


def _public(record):
    return {k: v for k, v in record.items() if k not in {"archive_path", "member_sha256"}}


def ready_run_archive(run_id, *, version="draft"):
    record = _receipt(run_id, version)
    return _public(record) if record else None


def _cost_snapshot(run_id):
    with connect() as db:
        calls = []
        for table in ("harness_calls", "analysis_attempts"):
            for r in db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,)):
                record = json.loads(r["record"])
                calls.append(
                    {
                        "ledger": table,
                        **{k: r[k] for k in ("id", "state", "reserved_usd", "cost_usd")},
                        "stage": record.get("stage"),
                        "usageMetadata": record.get("usageMetadata", record.get("usage")),
                    }
                )
    return {
        "captured_at": now(),
        "future_calls_included": False,
        "cost_basis": "recorded_standard_price_estimate_not_cloud_bill",
        "calls": calls,
    }


def finalize_run_archive(run_id, *, expected_manifest_sha256, version="draft"):
    if not isinstance(expected_manifest_sha256, str) or not re.fullmatch(
        r"[a-f0-9]{64}", expected_manifest_sha256
    ):
        raise DomainError("缺少有效的交付清单SHA-256。", "DELIVERY_MANIFEST_INVALID")
    ready = _receipt(run_id, version)
    if ready:
        if ready["manifest_sha256"] != expected_manifest_sha256:
            raise DomainError("交付清单已过期，原整包保持。", "DELIVERY_MANIFEST_STALE", 409)
        verified_file_response(ready["archive_path"], ready["archive_sha256"])
        return _public(ready)
    manifest, sources, reports = _manifest_data(run_id, version)
    if len(manifest["samples"]) == 0:
        raise DomainError(
            "没有合格的已核验行为样本，不生成空的交付压缩包。", "DELIVERY_NO_QUALIFIED_SAMPLES", 409
        )
    sha = digest(manifest)
    if sha != expected_manifest_sha256:
        raise DomainError("交付清单已改变，请重新审核后再封包。", "DELIVERY_MANIFEST_STALE", 409)
    root = data_root() / "run_archives" / run_id
    root.mkdir(parents=True, exist_ok=True)
    destination = root / f"{version}-{sha}.zip"
    temporary = root / f".building-{version}-{uid()}.zip"
    texts = {"manifest.json": manifest, **reports, "costs.json": _cost_snapshot(run_id)}
    expected = {m["path"]: m["sha256"] for sample in manifest["samples"] for m in sample["files"]}
    expected.update(
        {name: hashlib.sha256(encode(value).encode()).hexdigest() for name, value in texts.items()}
    )
    try:
        if destination.exists():
            raise DomainError("发现没有回执的整包文件，请检查本地交付目录。", "DELIVERY_UNPUBLISHED", 409)
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for name, value in texts.items():
                archive.writestr(name, encode(value).encode())
            for name, path in sources.items():
                archive.write(path, arcname=name)
        with zipfile.ZipFile(temporary) as archive:
            if (
                len(archive.namelist()) != len(expected)
                or set(archive.namelist()) != set(expected)
                or archive.testzip()
            ):
                raise DomainError("整包成员或CRC审核失败。", "DELIVERY_VERIFY_FAILED", 409)
            for name, expected_sha in expected.items():
                with archive.open(name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha:
                        raise DomainError("整包成员哈希审核失败。", "DELIVERY_VERIFY_FAILED", 409)
        archive_sha = _sha256(temporary)
        temporary.rename(destination)
        record = {
            "state": "ready",
            "id": sha[:32],
            "run_id": run_id,
            "conversation_id": manifest["conversation_id"],
            "version": version,
            "manifest_sha256": sha,
            "archive_sha256": archive_sha,
            "archive_path": str(destination),
            "bytes": destination.stat().st_size,
            "sample_count": manifest["sample_count"],
            "qualified_count": manifest["sample_count"],
            "archive_status": manifest["archive_status"],
            "pending_count": manifest["pending_count"],
            "pending_candidates": manifest["pending_candidates"],
            **(
                {
                    "quantity_target_status": manifest.get("quantity_target_status"),
                    "quantity_target": manifest.get("quantity_target"),
                    "actual_event_count": manifest.get("actual_event_count"),
                    "quantity_target_message": manifest.get("quantity_target_message"),
                }
                if manifest.get("quantity_target_status")
                else {}
            ),
            **(
                {k: manifest[k] for k in ("output_layout", "behavior_counts")}
                if manifest.get("output_layout")
                else {}
            ),
            "requires_review": manifest["requires_review"],
            "member_sha256": expected,
            "download_url": f"/conversations/{manifest['conversation_id']}/runs/{run_id}/delivery/download?version={version}",
        }
        record["receipt_sha256"] = digest(record)
        write_receipt(root / f"{version}.receipt.json", record)
        with connect() as db:
            audit(
                db,
                "finalize_run_archive",
                run_id,
                {k: record[k] for k in ("manifest_sha256", "archive_sha256", "sample_count", "version")},
            )
        return _public(record)
    finally:
        temporary.unlink(missing_ok=True)


def archive_response(run_id, *, version="draft"):
    record = _receipt(run_id, version)
    if not record:
        raise DomainError("整包交付尚未就绪。", "DELIVERY_NOT_READY", 409)
    return verified_file_response(
        record["archive_path"], record["archive_sha256"], filename=f"behavior-{run_id[:12]}-{version}.zip"
    )
