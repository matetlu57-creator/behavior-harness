from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from mouse_harness.candidate_provider import pricing_snapshot, usage_cost  # noqa: E402
from mouse_harness.domain import DomainError  # noqa: E402
from mouse_harness.interactions_provider import MODEL, response_body  # noqa: E402
from mouse_harness.store import encode  # noqa: E402
from mouse_harness.workflow_prompts import digest  # noqa: E402
from supplement_participant_ids import (  # noqa: E402
    ArchiveBundle,
    check_selections_overlap,
    export_supplemented_archive,
    load_run_archive_context,
    normalize_evidence_frames_coordinates,
    sha256_file,
    validate_bindings_syntax_and_rules,
)


def export_saved_participant_ids(
    run_id: str,
    repair_dir: Path,
    response_path: Path,
    output_dir: Path,
) -> Dict[str, Any]:
    repair_path = repair_dir.resolve()
    resp_path = response_path.resolve()
    out_dir = output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load run archive context and verify old ZIP receipt SHA
    ctx = load_run_archive_context(run_id)
    archive_path = Path(ctx["archive_path"])
    expected_zip_sha = ctx["receipt"].get("archive_sha256")
    if expected_zip_sha:
        actual_zip_sha = sha256_file(archive_path)
        if actual_zip_sha != expected_zip_sha:
            raise DomainError(
                f"归档ZIP哈希与收据不匹配: 期望 {expected_zip_sha}, 实际 {actual_zip_sha}",
                "ARCHIVE_SHA_MISMATCH",
            )
    bundle = ArchiveBundle(archive_path)

    # Load saved native response and validate status/model
    if not resp_path.exists():
        raise DomainError(f"响应恢复文件不存在: {resp_path}", "RESPONSE_PATH_NOT_FOUND")
    raw = json.loads(resp_path.read_text(encoding="utf-8"))
    if raw.get("status") != "completed":
        raise DomainError(f"原生响应状态未完成: {raw.get('status')}", "NATIVE_STATUS_INVALID")
    if raw.get("model") != MODEL:
        raise DomainError(f"原生响应模型与期望不匹配: {raw.get('model')}", "NATIVE_MODEL_INVALID")

    call_008_dir = repair_path / "call_008"
    c8_ledger_file = call_008_dir / "ledger.json"
    c8_ledger = json.loads(c8_ledger_file.read_text(encoding="utf-8")) if c8_ledger_file.exists() else {}
    req_sha = c8_ledger.get("request_sha256", "offline_recovered_request")
    call_8_id = raw.get("id") or c8_ledger.get("call_id") or "call_008"

    resp = response_body(raw, binding=f"offline_export_{run_id}", request_sha256=req_sha)
    candidate = resp["candidates"][0]
    parts = candidate["content"].get("parts", [])
    full_text = "".join(p["text"] for p in parts if "text" in p)
    parsed = json.loads(full_text)
    bindings = parsed.get("bindings", [])
    if len(bindings) != len(bundle.samples):
        raise DomainError(
            f"解析 bindings 数量与样本清单不一致: 期望 {len(bundle.samples)}, 实际 {len(bindings)}",
            "BINDINGS_COUNT_MISMATCH",
        )

    # 2. Rebuild queried_evidence by replaying only read_clip_tracks tool reads from stored native steps
    queried_evidence: Dict[str, List[Dict[str, Any]]] = {}
    evidence_cache: Dict[str, Any] = {}
    for step in raw.get("steps", []):
        if step.get("type") == "function_call" and step.get("name") == "read_clip_tracks":
            args = step.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
            output_ids = args.get("output_ids", [])
            positions = args.get("positions", [0.0, 0.5, 1.0])
            for oid in output_ids:
                cache_key = f"{oid}:{','.join(str(p) for p in positions)}"
                if cache_key in evidence_cache:
                    res = evidence_cache[cache_key]
                else:
                    res = bundle.read_tracks_for_clip(oid, positions)
                    evidence_cache[cache_key] = res
                if "samples" in res:
                    if oid not in queried_evidence:
                        queried_evidence[oid] = []
                    queried_evidence[oid].extend(res["samples"])

    # Normalize coordinates, validate and inspect overlap
    normalized_bindings, norm_errors = normalize_evidence_frames_coordinates(bindings, queried_evidence)
    if norm_errors:
        raise DomainError(f"坐标转换归一化失败: {norm_errors[:5]}", "COORDINATE_NORMALIZATION_FAILED")

    is_valid, validation_errors = validate_bindings_syntax_and_rules(
        normalized_bindings, bundle, queried_evidence
    )
    if not is_valid:
        raise DomainError(f"补充绑定验证失败: {validation_errors[:5]}", "BINDING_VALIDATION_FAILED")

    overlap_audit = check_selections_overlap(normalized_bindings, bundle)

    # 3. Usage and cost accounting across prior calls
    pricing = pricing_snapshot(MODEL)
    c8_cost = usage_cost(resp, pricing)

    total_usage: Dict[str, int] = {}
    raw_native_usage: Dict[str, int] = {}
    call_costs: List[float] = []
    has_unknown_cost = False
    dispatched_times: List[float] = []

    for call_dir in sorted(repair_path.glob("call_*")):
        if not call_dir.is_dir():
            continue
        if call_dir.name == "call_008":
            disp = c8_ledger.get("dispatched_at")
            if disp:
                dispatched_times.append(float(disp))
            continue
        ledger_f = call_dir / "ledger.json"
        if not ledger_f.exists():
            continue
        l_data = json.loads(ledger_f.read_text(encoding="utf-8"))
        if l_data.get("dispatched_at"):
            dispatched_times.append(float(l_data["dispatched_at"]))
        for k, v in l_data.get("normalized_usage", {}).items():
            if isinstance(v, int):
                total_usage[k] = total_usage.get(k, 0) + v
        for k, v in l_data.get("raw_native_usage", {}).items():
            if isinstance(v, int):
                raw_native_usage[k] = raw_native_usage.get(k, 0) + v
        cost = l_data.get("usage_cost_usd")
        if cost is not None:
            call_costs.append(float(cost))
        else:
            has_unknown_cost = True

    # Include call_008 usage and cost
    for k, v in resp.get("usageMetadata", {}).items():
        if isinstance(v, int):
            total_usage[k] = total_usage.get(k, 0) + v
    for k, v in raw.get("usage", {}).items():
        if isinstance(v, int):
            raw_native_usage[k] = raw_native_usage.get(k, 0) + v
    if c8_cost is not None:
        call_costs.append(float(c8_cost))
    else:
        has_unknown_cost = True

    raw_resp_sha = sha256_file(resp_path)

    # Write immutable recovery receipt without overwriting dispatched ledger.json
    recovery_receipt = {
        "recovery_type": "get_only_offline_recovery",
        "call_index": 8,
        "call_id": call_8_id,
        "raw_response_path": str(resp_path),
        "raw_response_sha256": raw_resp_sha,
        "request_sha256": req_sha,
        "normalized_usage": resp.get("usageMetadata", {}),
        "raw_native_usage": raw.get("usage", {}),
        "usage_cost_usd": c8_cost,
        "recovered_at": time.time(),
    }
    (call_008_dir / "recovery-receipt.json").write_text(encode(recovery_receipt), encoding="utf-8")

    first_disp = min(dispatched_times) if dispatched_times else None
    end_time = resp_path.stat().st_mtime if resp_path.exists() else time.time()
    total_wallclock = round(end_time - first_disp, 4) if first_disp else None
    total_estimated_usd = None if has_unknown_cost else round(sum(call_costs), 9)

    cost_summary = {
        "model": MODEL,
        "usage": total_usage,
        "raw_native_usage": raw_native_usage,
        "estimated_usd": total_estimated_usd,
        "basis": "estimated_not_a_bill",
        "total_wallclock_seconds": total_wallclock,
    }

    # 4. Check status and export
    resolved_count = sum(1 for b in normalized_bindings if b.get("status") == "resolved")
    unresolved_count = len(normalized_bindings) - resolved_count
    repair_uuid = repair_path.name

    if unresolved_count > 0 or not overlap_audit.get("fully_verifiable"):
        status_code = "blocked_unresolved" if unresolved_count > 0 else "blocked_overlap_conflict"
        blocked_result = {
            "repair_uuid": repair_uuid,
            "archive_path": None,
            "total_candidates": len(bundle.samples),
            "resolved": resolved_count,
            "unresolved": unresolved_count,
            "elapsed_seconds": total_wallclock,
            "cost_estimates": cost_summary,
            "overlap_status": overlap_audit.get("status"),
            "status": "blocked",
            "blocked_reason": status_code,
            "bindings": normalized_bindings,
            "overlap_audit": overlap_audit,
        }
        (out_dir / "result.json").write_text(encode(blocked_result), encoding="utf-8")
        return blocked_result

    provenance_extra = {
        "offline_recovery": True,
        "raw_response_path": str(resp_path),
        "raw_response_sha256": raw_resp_sha,
        "call_id": call_8_id,
        "coordinate_transformation": "source_global_to_clip_local",
    }

    target_zip = export_supplemented_archive(
        archive_path,
        out_dir,
        normalized_bindings,
        bundle,
        run_id,
        repair_uuid,
        overlap_audit,
        cost_summary,
        digest(resp),
        queried_evidence,
        provenance_extra=provenance_extra,
    )

    result = {
        "repair_uuid": repair_uuid,
        "archive_path": str(target_zip.resolve()),
        "total_candidates": len(bundle.samples),
        "resolved": resolved_count,
        "unresolved": unresolved_count,
        "elapsed_seconds": total_wallclock,
        "cost_estimates": cost_summary,
        "overlap_status": overlap_audit["status"],
        "status": "complete",
    }
    (out_dir / "result.json").write_text(encode(result), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Export saved participant ID supplementations without cloud calls"
    )
    parser.add_argument("--run-id", required=True, help="Original analysis run ID")
    parser.add_argument("--repair-dir", required=True, help="Path to run repair directory")
    parser.add_argument("--response-path", required=True, help="Path to saved native recovery response JSON")
    parser.add_argument(
        "--output-dir", required=True, help="Directory to export supplemented archive and result"
    )
    args = parser.parse_args()

    res = export_saved_participant_ids(
        run_id=args.run_id,
        repair_dir=Path(args.repair_dir),
        response_path=Path(args.response_path),
        output_dir=Path(args.output_dir),
    )
    print(encode(res))


if __name__ == "__main__":
    main()
