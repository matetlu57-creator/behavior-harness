"""Product entry for the existing LangGraph agent, without a GPT supervisor."""

import copy
import json
from datetime import datetime

from . import analysis_worker as ledger
from .candidate_provider import pricing_snapshot
from .conversation_store import (
    add_message,
    require_conversation,
    run_dict,
    unresolved_scope,
    overlapping_unknown_calls,
)
from .domain import DomainError
from .graph_definition import prompt_pack
from .interactions_provider import MODEL, RUNTIME, SdkInteractionProvider
from .store import audit, connect, encode, now, uid
from .workflow_prompts import digest

RECOVERY_POLICY = "known_safe_v1"


def enqueue(conversation_id, prepared, authorization):
    from .behavior_test import VERSION

    frozen = {k: copy.deepcopy(v) for k, v in prepared.items() if k != "sha256"}
    if (
        authorization.get("authorize_cloud") is not True
        or authorization.get("preview_sha256") != prepared.get("sha256")
        or digest(frozen) != prepared.get("sha256")
    ):
        raise DomainError("确认与冻结预览不一致，未派发。", "AGENT_CONFIRM_REQUIRED")
    plan, config, report = frozen["plan"], frozen["graph_config"], frozen["input_report"]
    if (
        plan.get("agent_runtime") != RUNTIME
        or plan.get("agent_recovery_policy") != RECOVERY_POLICY
        or plan["provider_profile"]["model"] != MODEL
        or config["sha256"] != digest(config["content"])
        or plan["system_prompts"] != prompt_pack(config["content"], config["revision"])
        or plan["pricing"] != pricing_snapshot(MODEL)
    ):
        raise DomainError("模型、完整提示词与智能体运行配置不一致。", "MODEL_PROMPT_BINDING_INVALID")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        require_conversation(db, conversation_id)
        prior = db.execute(
            "SELECT * FROM analysis_runs WHERE conversation_id=? AND request_id=?",
            (conversation_id, authorization["request_id"]),
        ).fetchone()
        if prior:
            if json.loads(prior["record"]).get("agent_preview_sha256") != prepared["sha256"]:
                raise DomainError("该确认编号已用于另一预览。", "IDEMPOTENCY_CONFLICT", 409)
            return run_dict(db, prior)
        retest_locks = plan.get("independent_retest_unknown_calls")
        acknowledgements = plan.get("acknowledged_unknown_calls", [])
        if (acknowledgements or retest_locks) and (
            not acknowledgements
            or not retest_locks
            or digest(acknowledgements) != plan.get("acknowledged_unknown_calls_sha256")
            or authorization.get("accept_duplicate_charge_risk") is not True
            or overlapping_unknown_calls(db, plan) != retest_locks
        ):
            raise DomainError(
                "本次独立复测必须逐项确认原未知请求和重复费用风险。", "INDEPENDENT_RETEST_CONFIRM_REQUIRED"
            )
        if unresolved_scope(db, plan):
            raise DomainError("同源范围有旧未知请求；本预览未授权复测，未上传。", "RUN_UNKNOWN_SCOPE")
        if db.execute("SELECT 1 FROM analysis_runs WHERE plan_id=?", (plan["id"],)).fetchone():
            raise DomainError("此预览已经确认，未再次派发。", "AGENT_CONFIRM_REQUIRED")
        identifier, stamp = uid(), now()
        plan["conversation_id"] = conversation_id
        budget = plan["budget_usd"]
        snapshot = {
            "run_id": identifier,
            "conversation_id": conversation_id,
            "plan": plan,
            "input_report": report,
            "execution_mode": "vertex_ai",
            "execution_engine": "langgraph",
            "analysis_contract": VERSION,
            "workflow_version": VERSION,
            "graph_config": config["content"],
            "graph_config_revision": config["revision"],
            "graph_digest": config["sha256"],
            "budget_usd": budget,
            "budget_policy": "unbounded_user_authorized" if budget is None else "capped",
            "pricing": plan["pricing"],
            "cloud_settings": plan["cloud_settings"],
            "provider_profile": plan["provider_profile"],
            "prepared_evidence": copy.deepcopy(frozen.get("prepared_evidence")),
            "authorized_scope": {"preview_sha256": prepared["sha256"], "runtime": RUNTIME},
            "notice": "Gemini-only应用智能体；模型结果待人审，批量未启用。",
        }
        snapshot["authorization_sha256"] = digest(snapshot)
        record = {
            "phase_label": "已确认，等待后台Gemini智能体",
            "execution_mode": "vertex_ai",
            "execution_engine": "langgraph",
            "workflow_version": VERSION,
            "agent_runtime": RUNTIME,
            "agent_preview_sha256": prepared["sha256"],
            "authorization_sha256": snapshot["authorization_sha256"],
            "authorized_plan_sha256": snapshot["authorization_sha256"],
            "authorization_at": stamp,
            "budget_usd": budget,
            "budget_policy": snapshot["budget_policy"],
            "requested_seconds": plan["source_end_seconds"] - plan["source_start_seconds"],
            "provider_calls": 0,
            "actual_cloud_calls": 0,
            "graph_model_calls": 0,
            "coverage_seconds": 0,
        }
        db.execute(
            "INSERT INTO conversation_plans VALUES(?,?,?,?,?)",
            (plan["id"], conversation_id, plan["input_id"], encode(plan), stamp),
        )
        db.execute(
            "INSERT INTO analysis_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifier,
                conversation_id,
                plan["id"],
                authorization["request_id"],
                "queued",
                encode(record),
                encode(snapshot),
                0,
                0,
                0,
                stamp,
                stamp,
            ),
        )
        add_message(
            db,
            conversation_id,
            "assistant",
            "已确认本轮范围和费用策略，后台Gemini智能体将自动执行并停在人审。",
            metadata={"run_id": identifier, "agent_runtime": RUNTIME},
        )
        audit(
            db,
            "authorize_autonomous_gemini_agent",
            identifier,
            {
                "preview_sha256": prepared["sha256"],
                "authorization_sha256": snapshot["authorization_sha256"],
                "duplicate_charge_risk_accepted": bool(retest_locks),
                "old_unknown_calls_not_resent": [item["call_id"] for item in retest_locks]
                if retest_locks
                else [],
            },
        )
        return run_dict(db, db.execute("SELECT * FROM analysis_runs WHERE id=?", (identifier,)).fetchone())


def execute(run_id, *, provider_factory=None):
    from .behavior_test import drive_test, snapshot_for_test

    snapshot = snapshot_for_test(run_id)
    with connect() as db:
        row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        record = json.loads(row[0])
        started = db.execute("SELECT 1 FROM graph_steps WHERE run_id=? LIMIT 1", (run_id,)).fetchone()
    if record.get("authorized_plan_sha256") != snapshot["authorization_sha256"]:
        raise DomainError("本轮范围尚未确认。", "AGENT_CONFIRM_REQUIRED")
    if not record.get("execution_started_at"):
        ledger.update_run(run_id, execution_started_at=now())
    cloud_gate = record.get("confirmed_agent_gate_kind") == "human_review" and record.get(
        "confirmed_agent_gate_interrupt_id"
    ) == record.get("confirmed_interrupt_id")
    if started and not cloud_gate:
        # User-submitted output review is a local continuation, with no provider.
        return drive_test(run_id)
    factory = provider_factory or SdkInteractionProvider
    try:
        with factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
            return drive_test(run_id, provider=provider, initial=not started)
    except Exception as exc:
        ledger.update_run(
            run_id,
            state="failed",
            phase_label="智能体初始化停止，未派发模型生成",
            error_type=exc.code if isinstance(exc, DomainError) else type(exc).__name__,
            error_message="检查本机授权或配置；结果与既有账本保留。",
        )
        return True


def process_recoverable(*, provider_factory=None):
    """Scheduled known-safe recovery, using existing checkpoint/ledger guards."""
    from .behavior_test import (
        recover_known_rejection,
        resume_model_preflight,
        resume_progress_validation,
        snapshot_for_test,
    )

    with connect() as db:
        rows = db.execute(
            "SELECT * FROM analysis_runs WHERE state IN ('failed','interrupted','outcome_unknown') AND cancel_requested=0 "
            "AND json_extract(snapshot,'$.plan.agent_runtime')=? ORDER BY updated_at",
            (RUNTIME,),
        ).fetchall()
    for row in rows:
        snapshot = snapshot_for_test(row["id"])
        if snapshot["plan"].get("agent_recovery_policy") != RECOVERY_POLICY:
            continue
        with connect() as db:
            graph = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (row["id"],)
            ).fetchone()
            paid = (
                db.execute(
                    "SELECT * FROM harness_calls WHERE id=?", (json.loads(graph["record"])["paid_call_id"],)
                ).fetchone()
                if graph
                else None
            )
        if not paid:
            continue
        detail, record = json.loads(paid["record"]), json.loads(row["record"])
        if paid["stage"] == "fault_diagnose":
            # Restore saved replies locally. Only a still-pending, never-dispatched
            # diagnostic preflight may use the existing same-call recovery below.
            if restore_saved_diagnosis(row["id"], graph, paid, snapshot):
                return True
            if record.get("agent_diagnosis", {}).get("state") != "preflight_pending":
                continue
        if record.get("agent_recovery_blocked") or (
            record.get("agent_recovery_not_before") and now() < record["agent_recovery_not_before"]
        ):
            continue
        factory = provider_factory or SdkInteractionProvider
        if paid["state"] == "generation_dispatched" and detail.get("dispatch_started"):
            from .config import data_root

            create_file = (
                data_root() / "harness_context" / row["id"] / paid["id"] / "sdk-create-response.json"
            )
            if (
                create_file.is_file()
                and record.get("authorized_plan_sha256") == snapshot["authorization_sha256"]
            ):
                return resume_pending_poll(row["id"], graph, paid, snapshot, provider_factory=factory)
            continue
        if (
            row["state"] == "failed"
            and record.get("error_type") == "ANALYSIS_PROGRESS_INVALID"
            and not record.get("progress_validation_recovery")
            and paid["stage"] == "behavior_detect"
            and paid["state"] == "responded"
            and detail.get("usage_settled") is True
            and paid["cost_usd"] is not None
        ):
            action = resume_progress_validation
        elif (
            paid["state"] in {"preparing", "token_counted"}
            and paid["reserved_usd"] == 0
            and not detail.get("dispatch_started")
            and len(json.loads(graph["record"]).get("preflight_resumptions", [])) < 2
        ):
            action = resume_model_preflight
        elif (
            paid["state"] == "failed_http_response"
            and detail.get("generation_http_status") == 429
            and ":known-http" not in graph["operation_key"]
        ):
            from .behavior_test import _retry_after_deadline
            from .config import data_root

            error_file = data_root() / "harness_context" / row["id"] / paid["id"] / "provider-error.json"
            error = json.loads(error_file.read_text(encoding="utf-8")) if error_file.is_file() else {}
            if datetime.fromisoformat(now()) < _retry_after_deadline(
                detail.get("generation_finished_at", paid["updated_at"]), error.get("retry_after")
            ):
                continue
            action = recover_known_rejection
        else:
            continue
        if record.get("authorized_plan_sha256") != snapshot["authorization_sha256"]:
            continue
        try:
            return action(row["id"], snapshot["authorization_sha256"], provider_factory=factory)
        except DomainError as exc:
            # A failed guard is actionable; do not turn it into a busy retry loop.
            ledger.update_run(
                row["id"],
                state="failed",
                error_type=exc.code,
                error_message=exc.message,
                agent_recovery_blocked=True,
            )
            return False
    return False


def restore_saved_diagnosis(run_id, graph_call, paid, snapshot):
    """Repair the old missing-ID rejection from its durable reply, without a provider."""
    from pathlib import Path

    from .agent_faults import FaultDecision, diagnostic_grant
    from .behavior_test import compiled_test, drive_test
    from .candidate_provider import usage_cost
    from .config import data_root
    from .interactions_provider import interaction_request, response_body

    detail, call = json.loads(paid["record"]), json.loads(graph_call["record"])
    folder = data_root() / "harness_context" / run_id / paid["id"]
    raw_file, request_file = folder / "sdk-create-response.json", folder / "sdk-request.json"
    if (
        paid["stage"] != "fault_diagnose"
        or paid["state"] != "generation_dispatched"
        or detail.get("transport_state") != "sdk_create_missing_id_no_retry"
        or not raw_file.is_file()
        or not request_file.is_file()
        or Path(call["response_file"]).exists()
        or ledger.cancelled(run_id)
    ):
        return False
    binding = digest(
        {
            "run_id": run_id,
            "authorization": snapshot["authorization_sha256"],
            "input_hashes": snapshot["plan"]["input_hashes"],
        }
    )
    request = json.loads(request_file.read_text(encoding="utf-8"))
    raw = json.loads(raw_file.read_text(encoding="utf-8"))
    expected = interaction_request(
        call["payload"], snapshot["provider_profile"], binding, protocol=snapshot["plan"].get("sdk_protocol")
    )
    if (
        digest(call["payload"]) != call["request_sha256"]
        or call["request_sha256"] != detail.get("request_sha256")
        or digest(request) != detail.get("sdk_transport", {}).get("request_sha256")
        or request != expected
        or diagnostic_grant(snapshot["plan"], call["payload"], call["context"])
        != detail.get("diagnostic_grant")
        or raw.get("model") != snapshot["provider_profile"]["model"]
        or raw.get("status") != "completed"
        or raw.get("id")
    ):
        raise DomainError("已保存诊断与原冻结请求不一致，未恢复。", "SDK_CONTEXT_BINDING_INVALID")
    body = response_body(raw, binding, digest(request), request=request)
    text = "".join(p.get("text", "") for p in body["candidates"][0]["content"]["parts"])
    # This local migration applies an existing STOP only; it cannot authorize paid recovery.
    if FaultDecision.model_validate_json(text).action != "stop":
        return False
    amount = usage_cost(body, snapshot["pricing"])
    if amount is None:
        return False
    with compiled_test(run_id) as (graph, runtime, config):
        saved = graph.get_state(config)
        with connect() as db:
            run_record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
            )
        if (
            saved.next
            or not saved.values.get("agent_stopped")
            or saved.values.get("fault_call_id") != detail["diagnostic_for_call_id"]
            or run_record.get("authorized_plan_sha256") != snapshot["authorization_sha256"]
        ):
            raise DomainError("原诊断检查点已改变，未恢复。", "GRAPH_STATE_INVALID")
        source = {
            "call_id": graph_call["id"],
            "paid_call_id": paid["id"],
            "request_sha256": call["request_sha256"],
            "response_sha256": digest(body),
            "evidence_id": call["context"]["evidence_ids"][0],
            "evidence_revision": call["context"]["evidence_revision"],
            "provider_profile": snapshot["provider_profile"],
            "prompt_pack_sha256": snapshot["plan"]["system_prompts"]["sha256"],
        }
        recovery = {"raw_response_sha256": digest(raw), "new_generation_requests": 0, "recovered_at": now()}
        for path in (folder / "response.json", Path(call["response_file"])):
            with path.open("x", encoding="utf-8") as stream:
                stream.write(encode(body))
        ledger.update_attempt(
            paid["id"],
            "response_saved",
            table="harness_calls",
            response_file=str(folder / "response.json"),
            response_sha256=digest(body),
            usage=body["usageMetadata"],
            provider_raw_usage=raw["usage"],
            saved_response_recovery=recovery,
        )
        ledger._settle(run_id, paid["id"], amount, table="harness_calls")
        ledger.update_attempt(paid["id"], "responded", table="harness_calls")
        call.update(response_sha256=digest(body), source=source, saved_response_recovery=recovery)
        with connect() as db:
            db.execute(
                "UPDATE graph_calls SET state='response_saved',record=? WHERE id=?",
                (encode(call), graph_call["id"]),
            )
            audit(db, "restore_saved_stateless_diagnosis", run_id, {"paid_call_id": paid["id"], **recovery})
        state = runtime.diagnose_failure({**saved.values, "agent_stopped": False})
        graph.update_state(config, state, as_node="__failure_diagnose")
    result = drive_test(run_id, resume_unstarted=True)
    ledger.update_run(
        run_id,
        saved_diagnosis_recovery=recovery,
        **{k: run_record[k] for k in ("execution_finished_at", "wall_elapsed_seconds") if k in run_record},
    )
    return result


def resume_pending_poll(run_id, graph, paid, snapshot, *, provider_factory):
    """Recover only by GET of a durable interaction ID; never replace its POST."""
    from pathlib import Path

    from .behavior_test import drive_test
    from .candidate_provider import usage_cost
    from .config import data_root
    from .gcs_transport import TransportError
    from .agent_faults import POLICY as FAULT_POLICY, failure_receipt

    call = json.loads(graph["record"])
    if (
        paid["cost_usd"] is not None
        or digest(call["payload"]) != call["request_sha256"]
        or Path(call["response_file"]).exists()
    ):
        return False
    folder = data_root() / "harness_context" / run_id / paid["id"]
    try:
        with provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider:
            provider.configure_session(snapshot)
            provider.set_read_timeout(
                snapshot["plan"]["workflow"]["limits"].get("model_read_timeout_seconds", 600)
            )
            provider.prepare_call(call["payload"], folder)
            body = provider.poll_existing(call["payload"])
            response_hash = digest(body)
            (folder / "response.json").write_text(encode(body), encoding="utf-8")
            finished_at = now()
            detail = json.loads(paid["record"])
            elapsed = (
                datetime.fromisoformat(finished_at) - datetime.fromisoformat(detail["generation_started_at"])
            ).total_seconds()
            ledger.update_attempt(
                paid["id"],
                "response_saved",
                table="harness_calls",
                response_file=str(folder / "response.json"),
                response_sha256=response_hash,
                usage=body.get("usageMetadata"),
                sdk_recovered_by_get=True,
                provider_raw_usage=body.get("sdk_interaction", {}).get("raw_response", {}).get("usage"),
                generation_finished_at=finished_at,
                generation_elapsed_seconds=elapsed,
            )
            wrong_model = body.get("modelVersion") not in {None, snapshot["provider_profile"]["model"]}
            amount = None if wrong_model else usage_cost(body, snapshot["pricing"])
            ledger._settle(run_id, paid["id"], amount, table="harness_calls")
            sdk_status = body.get("sdk_interaction", {}).get("status")
            if not wrong_model and (
                sdk_status in {"failed", "cancelled"}
                or amount is None
                and snapshot["plan"].get("agent_fault_policy") == FAULT_POLICY
            ):
                source = {
                    "call_id": graph["id"],
                    "paid_call_id": paid["id"],
                    "request_sha256": call["request_sha256"],
                    "response_sha256": response_hash,
                    "evidence_id": call["context"]["evidence_ids"][0],
                    "evidence_revision": call["context"]["evidence_revision"],
                    "provider_profile": snapshot["provider_profile"],
                    "prompt_pack_sha256": snapshot["plan"]["system_prompts"]["sha256"],
                }
                failure = failure_receipt(body, {**source, "call_id": paid["id"]}, amount)
                ledger.update_attempt(
                    paid["id"], "provider_failed", table="harness_calls", provider_failure=failure
                )
                Path(call["response_file"]).write_text(encode(body), encoding="utf-8")
                call.update(
                    source=source,
                    response_sha256=response_hash,
                    sdk_recovered_by_get=True,
                    provider_failure=failure,
                )
                with connect() as db:
                    db.execute(
                        "UPDATE graph_calls SET state='provider_failed',record=? WHERE id=?",
                        (encode(call), graph["id"]),
                    )
                ledger.update_run(run_id, state="running", provider_failure=failure)
                return drive_test(run_id, provider=provider, resume_unstarted=True)
            if amount is None:
                ledger.update_run(
                    run_id,
                    state="outcome_unknown",
                    error_type="PROVIDER_MODEL_MISMATCH" if wrong_model else "USAGE_UNKNOWN",
                    error_message="服务端模型不匹配或usage不完整，保留用量及费用预留，不套用其他模型价格。",
                )
                return True
            ledger.update_attempt(paid["id"], "responded", table="harness_calls")
            source = {
                "call_id": graph["id"],
                "paid_call_id": paid["id"],
                "request_sha256": call["request_sha256"],
                "response_sha256": response_hash,
                "evidence_id": call["context"]["evidence_ids"][0],
                "evidence_revision": call["context"]["evidence_revision"],
                "provider_profile": snapshot["provider_profile"],
                "prompt_pack_sha256": snapshot["plan"]["system_prompts"]["sha256"],
            }
            Path(call["response_file"]).write_text(encode(body), encoding="utf-8")
            call.update(source=source, response_sha256=response_hash, sdk_recovered_by_get=True)
            with connect() as db:
                db.execute(
                    "UPDATE graph_calls SET state='response_saved',record=? WHERE id=?",
                    (encode(call), graph["id"]),
                )
                audit(
                    db,
                    "resume_known_sdk_interaction_by_get",
                    run_id,
                    {
                        "paid_call_id": paid["id"],
                        "interaction_id": body["sdk_interaction"]["id"],
                        "new_generation_requests": 0,
                    },
                )
            ledger.update_run(run_id, state="running", error_type=None, error_message=None)
            if snapshot["budget_usd"] is not None and amount > paid["reserved_usd"] + 1e-9:
                ledger.update_run(run_id, state="budget_paused", error_type="RUN_BUDGET_PAUSED")
                return True
            return drive_test(run_id, provider=provider, resume_unstarted=True)
    except DomainError as exc:
        ledger.update_run(run_id, agent_recovery_blocked=True, error_type=exc.code, error_message=exc.message)
        return False
    except TransportError as exc:
        # The known server ID remains recoverable. Do not issue another create.
        from datetime import timedelta

        ledger.update_run(
            run_id,
            agent_recovery_blocked=exc.http_status in {400, 401, 403, 404},
            agent_recovery_not_before=(datetime.fromisoformat(now()) + timedelta(seconds=60)).isoformat(),
        )
        return False
