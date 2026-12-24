"""One explicit same-run recovery for a legacy active-stream wall-clock cutoff."""

import copy
import hashlib
import json
from pathlib import Path

from .conversation_store import acknowledged_unknown, overlapping_unknown_calls
from .domain import DomainError
from .execution_policy import completion_driven
from .workflow_prompts import digest

POLICY = "explicit_stream_cutoff_recovery_v1"
ACTION = "authorize_stream_cutoff_recovery"


def transport_binding():
    return {
        "policy": "active_stream_inactivity_only_v1",
        "max_stream_response_seconds": None,
        "sources_sha256": {
            name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in ("candidate_provider.py", "gcs_transport.py", "vertex_protocol.py")
        },
    }


def active_authorization(db, run):
    key = json.loads(run["record"]).get("stream_recovery_authorization_sha256")
    if key is None:
        return None
    row = db.execute(
        "SELECT detail FROM audit WHERE action=? AND entity_id=? AND json_extract(detail,'$.recovery_sha256')=? ORDER BY seq DESC LIMIT 1",
        (ACTION, run["id"], key),
    ).fetchone()
    detail = json.loads(row[0]) if row else {}
    packet = detail.get("packet")
    if (
        not packet
        or digest(packet) != key
        or packet["run_id"] != run["id"]
        or packet["authorization_sha256"] != json.loads(run["snapshot"])["authorization_sha256"]
    ):
        raise DomainError("流式恢复授权回执不一致。", "STREAM_RECOVERY_INVALID")
    return packet


def authorization_for_call(db, run, attempt):
    packet = active_authorization(db, run)
    if packet and json.loads(attempt["record"]).get("stream_recovery_authorization_sha256") == digest(packet):
        return packet
    return None


def preview(snapshot, saved, db):
    from .graph_runtime import read_scope

    plan, run_id = snapshot["plan"], snapshot["run_id"]
    run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
    record = json.loads(run["record"])
    paid = db.execute(
        "SELECT * FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1 ORDER BY ordinal DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    detail = json.loads(paid["record"]) if paid else {}
    limits = plan["workflow"]["limits"]
    if not (
        run["state"] == "outcome_unknown"
        and not run["cancel_requested"]
        and record.get("authorized_plan_sha256") == snapshot["authorization_sha256"]
        and not record.get("stream_recovery_authorization_sha256")
        and snapshot["budget_usd"] is None
        and plan["max_generation_calls"] is None
        and completion_driven(plan)
        and plan.get("evidence_mode") == "whole_video_v1"
        and plan.get("model_transport") == "stream_generate_content_v1"
        and snapshot["provider_profile"]["model"] == "gemini-3.8-flash"
        and snapshot["provider_profile"]["api_version"] == "v1beta1"
        and snapshot["provider_profile"]["media_processing"] == "AGENTIC"
        and paid
        and paid["state"] == "generation_dispatched"
        and paid["cost_usd"] is None
        and paid["reserved_usd"] > 0
        and not detail.get("usage_settled")
        and detail.get("transport_state") == "response_limit_no_retry"
        and detail.get("generation_http_status") == 200
        and detail.get("generation_elapsed_seconds", 0) >= limits["model_read_timeout_seconds"]
        and len(saved.next) == 1
        and saved.values.get("scope_ref")
    ):
        raise DomainError(
            "仅可另行授权未恢复过的整片活跃流墙钟截断；未知调用不自动重发。", "STREAM_RECOVERY_BLOCKED"
        )
    node = saved.next[0]
    if next((n["type"] for n in snapshot["graph_config"]["nodes"] if n["id"] == node), None) not in {
        "behavior_detect",
        "event_refine",
    }:
        raise DomainError("检查点没有停在相同模型节点。", "STREAM_RECOVERY_BLOCKED")
    graph_call = db.execute(
        "SELECT * FROM graph_calls WHERE run_id=? AND state='outcome_unknown' AND json_extract(record,'$.paid_call_id')=?",
        (run_id, paid["id"]),
    ).fetchone()
    prior = json.loads(graph_call["record"]) if graph_call else {}
    base_operation = f"{saved.values['scope_index']}:{saved.values.get('evidence_round', 0)}:{node}:{saved.values.get('turn', 0)}"
    if not (
        graph_call
        and graph_call["operation_key"] in {base_operation, base_operation + ":known-http400-recovery-v1"}
        and digest(prior["payload"]) == prior["request_sha256"] == detail.get("request_sha256")
        and not Path(prior["response_file"]).exists()
        and json.loads(Path(detail["request_file"]).read_text(encoding="utf-8")) == prior["payload"]
    ):
        raise DomainError("原未知请求或检查点回执改变，不能另行派发。", "STREAM_RECOVERY_INVALID")
    scope = read_scope(saved.values)
    locks = overlapping_unknown_calls(db, plan)
    target = next(
        (lock for lock in locks if lock["table"] == "harness_calls" and lock["call_id"] == paid["id"]), None
    )
    if target is None or any(lock != target and not acknowledged_unknown(plan, lock) for lock in locks):
        raise DomainError("还有未单独授权的重叠未知请求。", "RUN_UNKNOWN_SCOPE")
    packet = {
        "policy": POLICY,
        "run_id": run_id,
        "authorization_sha256": snapshot["authorization_sha256"],
        "checkpoint_id": saved.config["configurable"]["checkpoint_id"],
        "scope_ref": copy.deepcopy(saved.values["scope_ref"]),
        "next_node": node,
        "base_operation_key": base_operation,
        "operation_key": graph_call["operation_key"],
        "target_graph_call_id": graph_call["id"],
        "target_graph_call_sha256": digest(dict(graph_call)),
        "target_unknown": target,
        "target_unknown_sha256": digest(dict(paid)),
        "unknown_locks": locks,
        "request_sha256": prior["request_sha256"],
        "context_sha256": digest(prior["context"]),
        "provider_profile": copy.deepcopy(snapshot["provider_profile"]),
        "evidence": [{k: e[k] for k in ("id", "uri", "sha256")} for e in scope["evidences"]],
        "progress": {
            "reviewed_until_seconds": scope.get("discovery_cursor_seconds", 0),
            "candidate_count": len(scope.get("events", [])),
            "candidates_sha256": digest(scope.get("events", [])),
            "discovery_pages_sha256": digest(scope.get("discovery_pages", [])),
        },
        "transport": {**transport_binding(), "read_inactivity_seconds": limits["model_read_timeout_seconds"]},
        "budget_usd": None,
        "generation_cap": None,
        "duplicate_charge_risk_requires_new_explicit_approval": True,
        "preserve_original_unknown_and_reservation": True,
        "reupload": False,
        "replay_completed_operations": False,
    }
    return {"packet": packet, "recovery_sha256": digest(packet)}
