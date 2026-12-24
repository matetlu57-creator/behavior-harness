"""One scoped provider session: each stage/continuation has its own cost receipt."""

import copy
import json
import time

from . import analysis_worker as ledger
from .candidate_provider import reserve_estimate, usage_cost
from .config import data_root
from .domain import DomainError
from .execution_policy import call_limit_reached, completion_driven
from .gcs_transport import TransportError
from .harness_state import checkpoint, memory_read, memory_write
from .harness_tools import function_response, invoke
from .store import connect, encode, now, uid
from .workflow_context import build_stage_payload, check_context_size
from .workflow_contract import model_content, model_history, parse_stage
from .workflow_prompts import digest
from .vertex_protocol import prepare_vertex_replay
from .provider_profile import LEGACY_PROFILE
from .agent_faults import POLICY as FAULT_POLICY, InteractionFailure, diagnostic_grant, failure_receipt


class EvidenceChange(Exception):
    def __init__(self, request):
        self.request = request


class StageSession:
    def __init__(self, snapshot, provider):
        self.snapshot, self.provider = snapshot, provider
        self.plan, self.run_id = snapshot["plan"], snapshot["run_id"]
        self.calls, self.current_attempt, self.dispatched = 0, None, False
        self.root = data_root() / "harness_context" / self.run_id
        self.root.mkdir(parents=True, exist_ok=True)
        configure_session = getattr(provider, "configure_session", None)
        if callable(configure_session):
            configure_session(snapshot)
        if provider is not None and self.plan.get("model_transport") == "stream_generate_content_v1":
            provider.enable_streaming()
        configure_timeout = getattr(provider, "set_read_timeout", None)
        if callable(configure_timeout):
            configure_timeout(self.plan["workflow"]["limits"].get("model_read_timeout_seconds", 120))

    def create_call(self, chunk, stage, *, stream_recovery_sha256=None, diagnostic_for_call_id=None):
        if ledger.cancelled(self.run_id):
            raise DomainError("已停止后续步骤。", "RUN_CANCELLED")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (self.run_id,),
            ).fetchone()[0]
            scope_count = db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND chunk_no=? AND json_extract(record,'$.dispatch_started')=1",
                (self.run_id, chunk["index"]),
            ).fetchone()[0]
            if call_limit_reached(self.plan, count, scope_count):
                raise DomainError("已达到冻结调用上限，未继续请求。", "RUN_CALL_LIMIT")
            ordinal = db.execute(
                "SELECT COALESCE(MAX(ordinal),0)+1 FROM harness_calls WHERE run_id=?", (self.run_id,)
            ).fetchone()[0]
            identifier, stamp = uid(), now()
            db.execute(
                "INSERT INTO harness_calls VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    self.run_id,
                    chunk["index"],
                    ordinal,
                    stage,
                    "preparing",
                    encode(
                        {
                            "chunk": chunk,
                            "media_source_frame_range": None
                            if diagnostic_for_call_id
                            else [chunk["start_frame"], chunk["end_frame"]],
                            **(
                                {"input_scope_kind": "sanitized_failure_text_only"}
                                if diagnostic_for_call_id
                                else {}
                            ),
                            "stage": stage,
                            **(
                                {"diagnostic_for_call_id": diagnostic_for_call_id}
                                if diagnostic_for_call_id
                                else {}
                            ),
                            **(
                                {"stream_recovery_authorization_sha256": stream_recovery_sha256}
                                if stream_recovery_sha256
                                else {}
                            ),
                        }
                    ),
                    0,
                    None,
                    stamp,
                    stamp,
                ),
            )
        self.current_attempt, self.dispatched = identifier, False
        return identifier

    def update(self, identifier, state, **changes):
        ledger.update_attempt(identifier, state, table="harness_calls", **changes)

    def upload(self, path, identifier):
        if ledger.cancelled(self.run_id):
            raise DomainError("已停止，未上传证据。", "RUN_CANCELLED")
        uri = f"gs://{self.snapshot['cloud_settings']['bucket_name']}/conversation-analysis/{self.run_id}/{identifier}.mp4"
        ledger.update_run(self.run_id, state="uploading", phase_label="上传授权范围内的派生证据")
        started = time.monotonic()
        with connect() as db:
            prior = json.loads(
                db.execute("SELECT record FROM harness_calls WHERE id=?", (identifier,)).fetchone()[0]
            )
        elapsed_before_resume = prior.get("upload_elapsed_seconds", 0)
        self.update(identifier, "preparing", upload_started_at=prior.get("upload_started_at", now()))

        def report(sent, total):
            self.update(
                identifier,
                "upload_dispatched",
                upload_confirmed_bytes=sent,
                upload_total_bytes=total,
                upload_elapsed_seconds=elapsed_before_resume + time.monotonic() - started,
            )
            if ledger.cancelled(self.run_id):
                raise DomainError("上传已暂停；保留已确认字节与私有续传会话。", "RUN_CANCELLED")
            ledger.update_run(
                self.run_id,
                phase_label=f"上传原画面视频 {sent / total:.1%}（{sent / 1024**2:.1f}/{total / 1024**2:.1f} MiB）",
            )

        configure_progress = getattr(self.provider, "set_upload_progress", None)
        if callable(configure_progress):
            configure_progress(report)
        upload = (
            self.provider.upload_whole
            if self.plan.get("evidence_mode") == "whole_video_v1"
            else self.provider.upload
        )
        result = upload(
            path,
            self.run_id,
            identifier,
            lambda actual: ledger.mark_upload(
                self.run_id, identifier, actual, ledger.sha(path), table="harness_calls"
            ),
        )
        if result != uri:
            raise DomainError("证据上传URI与冻结对象不一致。", "UPLOAD_BINDING_INVALID")
        self.update(
            identifier,
            "uploaded",
            file_uri=result,
            upload_verified=True,
            evidence_sha256=ledger.sha(path),
            upload_completed_at=now(),
            upload_elapsed_seconds=elapsed_before_resume + time.monotonic() - started,
        )
        return result

    def _dispatch(self, payload, identifier, stage, context, *, resume_pre_dispatch=False):
        self.current_attempt, self.dispatched = identifier, False
        folder = self.root / identifier
        request_hash = digest(payload)
        needs_preflight = not resume_pre_dispatch
        if resume_pre_dispatch:
            with connect() as db:
                prior = db.execute(
                    "SELECT state,record,reserved_usd FROM harness_calls WHERE id=? AND run_id=?",
                    (identifier, self.run_id),
                ).fetchone()
            detail = json.loads(prior["record"]) if prior else {}
            if (
                prior is None
                or prior["state"] not in {"preparing", "token_counted"}
                or detail.get("dispatch_started")
                or prior["reserved_usd"] != 0
                or detail.get("request_sha256") not in (None, request_hash)
            ):
                raise DomainError("只可继续完全相同且尚未派发的预检请求。", "CALL_RESUME_INVALID")
            try:
                saved_request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DomainError("已保存的预检请求缺失或无效。", "CALL_RESUME_INVALID") from exc
            if digest(saved_request) != request_hash:
                raise DomainError("已保存的预检请求已改变。", "CALL_RESUME_INVALID")
            needs_preflight = prior["state"] == "preparing"
            if not needs_preflight:
                count = detail.get("counted_input_tokens")
        else:
            folder.mkdir(exist_ok=False)
            (folder / "request.json").write_text(encode(payload), encoding="utf-8")
        if stage == "fault_diagnose":
            self.update(
                identifier,
                "preparing",
                request_sha256=request_hash,
                diagnostic_grant=diagnostic_grant(self.plan, payload, context),
            )
        prepare_call = getattr(self.provider, "prepare_call", None)
        if callable(prepare_call):
            receipt = prepare_call(payload, folder, call_id=identifier, context=context)
            self.update(
                identifier, "preparing" if needs_preflight else "token_counted", sdk_transport=receipt
            )
        if ledger.cancelled(self.run_id):
            raise DomainError("已停止，未执行当前预检或生成。", "RUN_CANCELLED")
        if needs_preflight:
            count_started = time.monotonic()
            try:
                count = self.provider.count(payload, baseline_fps=self.plan["preflight_sampling_fps"])
            except TransportError as exc:
                self.update(
                    identifier,
                    "preparing",
                    request_sha256=request_hash,
                    request_file=str(folder / "request.json"),
                    token_preflight_transport_state=exc.state,
                    token_preflight_transport_cause_type=exc.cause_type,
                    token_preflight_seconds=time.monotonic() - count_started,
                )
                raise
            self.update(
                identifier,
                "token_counted",
                request_sha256=request_hash,
                counted_input_tokens=count,
                token_preflight=getattr(self.provider, "preflight_receipt", None),
                token_preflight_seconds=time.monotonic() - count_started,
                context_binding={
                    k: context[k]
                    for k in (
                        "request_id",
                        "scope_id",
                        "input_revision",
                        "evidence_revision",
                        "identity_revision",
                    )
                },
                request_file=str(folder / "request.json"),
            )
        output_tokens = payload["generationConfig"]["maxOutputTokens"]
        input_passes = 2 if self.plan.get("reservation_policy") == "agentic_two_pass_v1" else 1
        reserved = reserve_estimate(
            count, self.snapshot["pricing"], output_tokens=output_tokens, input_passes=input_passes
        )
        ledger._reserve(self.run_id, identifier, reserved, table="harness_calls")
        next_call = self.calls + 1
        ledger.mark_generation(
            self.run_id,
            identifier,
            request_hash,
            count,
            next_call,
            f"{stage}：第{next_call}次生成，等待响应",
            table="harness_calls",
        )
        self.calls = next_call
        self.dispatched = True
        generation_started = time.monotonic()
        self.update(identifier, "generation_dispatched", generation_started_at=now())
        try:
            body = self.provider.generate(payload)
        except TransportError as exc:
            self.update(
                identifier,
                "generation_dispatched",
                transport_state=exc.state,
                transport_cause_type=exc.cause_type,
                generation_http_status=exc.http_status,
                transport_request_context=exc.request_context,
                generation_finished_at=now(),
                generation_elapsed_seconds=time.monotonic() - generation_started,
                configured_read_timeout_seconds=self.plan["workflow"]["limits"].get(
                    "model_read_timeout_seconds", 120
                ),
            )
            if exc.request_context:
                (folder / "provider-error.json").write_text(encode(exc.request_context), encoding="utf-8")
            if exc.state == "http_error_no_retry" and exc.http_status in {
                400,
                401,
                403,
                404,
                405,
                413,
                415,
                422,
                429,
            }:
                ledger._settle(self.run_id, identifier, 0.0, table="harness_calls")
                self.update(
                    identifier,
                    "failed_http_response",
                    generation_http_status=exc.http_status,
                    billing_basis="known_http_rejection_estimate_zero_cloud_bill_unverified",
                )
                self.dispatched = False
            if exc.state == "http_error_no_retry" and self.plan.get("agent_fault_policy") == FAULT_POLICY:
                ctx = exc.request_context or {}
                err_code = f"HTTP_{exc.http_status}" if exc.http_status else "HTTP_ERROR"
                err_msg = str(
                    ctx.get("error_message")
                    or ctx.get("error_details")
                    or f"HTTP {exc.http_status} rejection"
                )[:2000]
                status_str = (
                    "http_501_rejection"
                    if exc.http_status == 501
                    else f"http_{exc.http_status}_rejection"
                    if exc.http_status
                    else "http_error"
                )
                billing_state = (
                    "known" if exc.http_status in {400, 401, 403, 404, 405, 413, 415, 422, 429} else "unknown"
                )
                errors = [{"code": err_code, "message": err_msg}]
                if payload.get("sdk_runtime_options", {}).get("background") is False:
                    errors.append(
                        {
                            "code": "foreground_continuation_failure",
                            "message": f"Foreground mode continuation call failed with HTTP {exc.http_status}",
                        }
                    )
                failure = {
                    "origin": "google_interactions",
                    "interaction_id": str(ctx.get("request_id") or "")[:128],
                    "status": status_str,
                    "errors": errors,
                    "call_id": identifier,
                    "request_sha256": request_hash,
                    "response_sha256": digest(ctx) if ctx else request_hash,
                    "billing_state": billing_state,
                }
                self.update(identifier, "provider_failed", provider_failure=failure)
                body = {
                    "sdk_interaction": {
                        "id": failure["interaction_id"],
                        "status": failure["status"],
                        "raw_response": {"errors": failure["errors"]},
                    }
                }
                source = {
                    "call_id": identifier,
                    "request_sha256": request_hash,
                    "response_sha256": failure["response_sha256"],
                    "evidence_id": context["evidence_ids"][0],
                    "evidence_revision": context["evidence_revision"],
                    "provider_profile": self.plan["provider_profile"],
                    "prompt_pack_sha256": self.plan["system_prompts"]["sha256"],
                }
                raise InteractionFailure(failure, body, source) from exc
            raise
        # Full response is durable before parsing or committing any derived fact.
        (folder / "response.json").write_text(encode(body), encoding="utf-8")
        response_hash = digest(body)
        self.update(
            identifier,
            "response_saved",
            response_sha256=response_hash,
            response_file=str(folder / "response.json"),
            usage=body.get("usageMetadata"),
            provider_raw_usage=body.get("sdk_interaction", {}).get("raw_response", {}).get("usage"),
            generation_finished_at=now(),
            generation_elapsed_seconds=time.monotonic() - generation_started,
            context_storage="complete_opaque_model_parts_exact",
        )
        wrong_model = body.get("sdk_interaction") and body.get("modelVersion") not in {
            None,
            self.plan["provider_profile"]["model"],
        }
        amount = None if wrong_model else usage_cost(body, self.snapshot["pricing"])
        ledger._settle(self.run_id, identifier, amount, table="harness_calls")
        self.dispatched = False
        self.update(identifier, "response_model_mismatch" if wrong_model else "responded")
        if wrong_model:
            raise DomainError(
                "服务端返回模型与冻结模型不一致，保留用量但费用未知，未套用其他模型价格。",
                "PROVIDER_MODEL_MISMATCH",
            )
        source = {
            "call_id": identifier,
            "request_sha256": request_hash,
            "response_sha256": response_hash,
            "evidence_id": context["evidence_ids"][0],
            "evidence_revision": context["evidence_revision"],
            "provider_profile": self.plan["provider_profile"],
            "prompt_pack_sha256": self.plan["system_prompts"]["sha256"],
        }
        sdk_status = body.get("sdk_interaction", {}).get("status")
        if sdk_status in {"failed", "cancelled"} or (
            sdk_status and amount is None and self.plan.get("agent_fault_policy") == FAULT_POLICY
        ):
            failure = failure_receipt(body, source, amount)
            self.update(identifier, "provider_failed", provider_failure=failure)
            raise InteractionFailure(failure, body, source)
        if amount is None:
            raise DomainError("usage不完整，保留预留并停止阶段续接。", "USAGE_UNKNOWN")
        if self.snapshot["budget_usd"] is not None and amount > reserved + 1e-9:
            raise DomainError("动态费用超过本次预留，停止后续派发。", "RUN_BUDGET_PAUSED")
        return body, source

    def stage(
        self,
        stage,
        chunk,
        evidences,
        units,
        tracks,
        pose_metadata,
        *,
        binding=None,
        proposal=None,
        candidates=None,
        history=(),
        first_attempt=None,
        evidence_round=0,
    ):
        logical_id = uid()
        current_memory = memory_read(self.run_id, chunk["index"])
        facts = current_memory["facts"]
        facts["stage"] = stage
        memory_write(self.run_id, chunk["index"], facts)
        payload, context = build_stage_payload(
            self.plan,
            chunk,
            evidences,
            units,
            stage,
            logical_id,
            tracks=tracks,
            pose_metadata=pose_metadata,
            memory=memory_read(self.run_id, chunk["index"]),
            binding=binding,
            proposal=proposal,
            candidates=candidates,
            history=history,
        )
        checkpoint(
            self.run_id,
            chunk["index"],
            stage,
            "started",
            {
                "request_id": logical_id,
                "evidence_revision": context["evidence_revision"],
                "identity_revision": context["identity_revision"],
                "context_start": "continuation" if history else "fresh",
            },
        )
        tool_count, parent_call = 0, None
        while True:
            identifier = first_attempt or self.create_call(chunk, stage)
            first_attempt = None
            self.update(
                identifier,
                "preparing",
                parent_call_id=parent_call,
                logical_request_id=logical_id,
                chunk=chunk,
            )
            payload, projection = prepare_vertex_replay(
                payload, self.plan.get("provider_profile", LEGACY_PROFILE)
            )
            if projection:
                self.update(identifier, "preparing", native_history_projection=projection)
            body, source = self._dispatch(payload, identifier, stage, context)
            content = model_content(body)
            calls = [p["functionCall"] for p in content["parts"] if "functionCall" in p]
            if not calls:
                parsed = parse_stage(
                    body,
                    stage,
                    identity_policy=self.plan.get("identity_policy", "repair"),
                    export_profile=self.plan.get("export_profile"),
                    evidence_mode=self.plan.get("evidence_mode"),
                    execution_policy=self.plan.get("execution_policy"),
                    video_context_policy=self.plan.get("video_context_policy"),
                    category_count_policy=self.plan.get("category_count_policy"),
                )
                self.update(identifier, "schema_validated", result=parsed)
                return parsed, context, source, [*copy.deepcopy(payload["contents"]), *model_history(body)]
            if (
                not completion_driven(self.plan)
                and len(calls) + tool_count > self.plan["workflow"]["limits"]["tool_calls_per_stage"]
            ):
                raise DomainError("阶段工具调用达到上限。", "RUN_CALL_LIMIT")
            responses, pending = [], None
            for call in calls:
                if (
                    not isinstance(call, dict)
                    or not isinstance(call.get("name"), str)
                    or not isinstance(call.get("args"), dict)
                ):
                    raise DomainError("函数调用格式无效，未执行。", "TOOL_ARGUMENT_INVALID")
                result, change = invoke(
                    call["name"],
                    call["args"],
                    snapshot=self.snapshot,
                    chunk=chunk,
                    tracks=tracks,
                    attempt_id=identifier,
                    evidence_round=evidence_round,
                )
                if change and pending:
                    raise DomainError("一次响应只允许一个补证请求。", "TOOL_EVIDENCE_LIMIT")
                pending = change or pending
                responses.append(function_response(call, result))
            tool_count += len(calls)
            continued = [
                *copy.deepcopy(payload["contents"]),
                *model_history(body),
                {"role": "user", "parts": responses},
            ]
            (self.root / identifier / "continuation.json").write_text(encode(continued), encoding="utf-8")
            self.update(
                identifier, "tools_completed", tool_count=len(calls), continuation_sha256=digest(continued)
            )
            if pending:
                checkpoint(self.run_id, chunk["index"], stage, "invalidated_new_evidence", pending)
                raise EvidenceChange(pending)
            payload["contents"] = continued
            check_context_size(payload, self.plan)
            parent_call = identifier
