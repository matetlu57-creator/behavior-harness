"""Identity-first staged execution for explicitly frozen new plans only."""

from . import analysis_worker as ledger
from .candidate_provider import MAX_OUTPUT_TOKENS, VertexCandidateProvider
from .domain import DomainError
from .gcs_transport import TransportError
from .harness_session import EvidenceChange, StageSession
from .harness_state import checkpoint, identity_commit, memory_write, controlled_tool
from .identity_contract import corrected_context_tracks, observation_units, review_binding, validate_proposal
from .provider_profile import profile_for_plan
from .conversation_store import add_message
from .store import connect, uid, encode
from .workflow_context import compact_identity
from .workflow_contract import validate_behavior, validate_refine
from .workflow_prompts import digest


def _evidence(snapshot, chunk, session, cache):
    identifier = session.create_call(chunk, "identity_repair")
    ledger.update_run(
        snapshot["run_id"],
        state="preparing",
        phase_label=f"核验身份范围 {chunk['index'] + 1}/{snapshot['plan']['chunk_count']}",
    )
    with controlled_tool(
        snapshot["run_id"],
        identifier,
        "prepare_evidence",
        {"source_frame_range": [chunk["start_frame"], chunk["end_frame"]]},
    ) as receipt:
        video, tracks, pose = ledger.prepare_evidence(snapshot, chunk, identifier, source_media_cache=cache)
        receipt.update(video_sha256=ledger.sha(video), frames=len(tracks))
    units = observation_units(tracks, chunk["start_frame"])
    (video.parent / "observation-units.json").write_text(encode(units), encoding="utf-8")
    uri = session.upload(video, identifier)
    evidence = {
        "id": "evidence-" + identifier,
        "uri": uri,
        "sha256": ledger.sha(video),
        "source_frame_start": chunk["start_frame"],
        "source_frame_end": chunk["end_frame"],
        "source_video_sha256": snapshot["plan"]["source_video_sha256"],
        "source_to_video_frame_offset": chunk["start_frame"],
        "view": "full_frame_visual_ids_unverified_overlay",
    }
    return identifier, evidence, tracks, pose, units


def _facts(snapshot, chunk):
    return {
        "run_id": snapshot["run_id"],
        "input_revision": digest(snapshot["plan"]["input_hashes"]),
        "scope_id": f"{snapshot['plan']['id']}:{chunk['index']}",
        "authorized_source_frame_range": [chunk["start_frame"], chunk["end_frame"]],
        "behavior_versions": [
            {"id": b["content"]["behavior_id"], "version": b.get("version"), "sha256": digest(b["content"])}
            for b in snapshot["plan"]["behaviors"]
        ],
        "identity": None,
        "events": [],
        "unresolved": [],
        "stage": "identity_repair",
    }


def _run_scope(snapshot, chunk, session, cache):
    first, evidence, tracks, pose, units = _evidence(snapshot, chunk, session, cache)
    evidences, facts, evidence_round = [evidence], _facts(snapshot, chunk), 0
    while True:
        facts.update(stage="identity_repair", evidence_revision=digest(evidences), identity=None, events=[])
        memory_write(snapshot["run_id"], chunk["index"], facts)
        try:
            proposal_value, context, repair_source, _ = session.stage(
                "identity_repair",
                chunk,
                evidences,
                units,
                tracks,
                pose,
                first_attempt=first,
                evidence_round=evidence_round,
            )
            first = None
            proposal, assignments = validate_proposal(proposal_value, context, units)
            session.update(repair_source["call_id"], "validated", proposal_sha256=digest(proposal))
            checkpoint(
                snapshot["run_id"],
                chunk["index"],
                "identity_repair",
                "validated",
                {"proposal_sha256": digest(proposal), "decision": proposal["decision"]},
            )
            if proposal["decision"] != "resolved":
                raise DomainError("本证据块身份未决，未执行行为识别与导出。", "IDENTITY_UNRESOLVED")
            # Independent reviewer receives a fresh media context and the mapping,
            # not repair chat history, opaque steps or persuasive free-text notes.
            review_input = {
                "proposal_sha256": digest(proposal),
                "mapping": [{k: v for k, v in s.items() if k != "reason"} for s in proposal["segments"]],
                "program_validation": {
                    "complete_observation_coverage": True,
                    "same_frame_unique_local_ids": True,
                    "duplicate_references_valid": True,
                },
            }
            review, review_context, review_source, _ = session.stage(
                "identity_review",
                chunk,
                evidences,
                units,
                tracks,
                pose,
                proposal=review_input,
                evidence_round=evidence_round,
            )
            review = review_binding(review, review_context, digest(proposal))
            if review["decision"] != "accepted":
                raise DomainError("独立身份复核未接受当前映射，后续行为保持未决。", "IDENTITY_UNRESOLVED")
            with controlled_tool(
                snapshot["run_id"],
                review_source["call_id"],
                "commit_identity",
                {"proposal_sha256": digest(proposal), "evidence_revision": context["evidence_revision"]},
            ) as receipt:
                binding = identity_commit(
                    snapshot, chunk, context, proposal, assignments, review, [repair_source, review_source]
                )
                receipt.update(identity_revision=binding["id"], sha256=binding["sha256"])
            session.update(review_source["call_id"], "validated", identity_revision=binding["id"])
            checkpoint(
                snapshot["run_id"],
                chunk["index"],
                "identity_commit",
                "committed",
                {
                    "identity_revision": binding["id"],
                    "sha256": binding["sha256"],
                    "evidence_revision": binding["evidence_revision"],
                    "status": binding["status"],
                },
            )
            facts.update(
                stage="behavior_detect",
                identity={**compact_identity(binding), "segments": proposal["segments"]},
            )
            memory_write(snapshot["run_id"], chunk["index"], facts)
            corrected = corrected_context_tracks(tracks, chunk["start_frame"], binding)
            detected, detect_context, detect_source, detect_history = session.stage(
                "behavior_detect",
                chunk,
                evidences,
                units,
                tracks,
                pose,
                binding=binding,
                evidence_round=evidence_round,
            )
            events, coverage = validate_behavior(
                detected, detect_context, binding, snapshot["plan"], chunk, corrected
            )
            if detected["decision"] == "identity_issue":
                raise EvidenceChange(
                    {"identity_issue": True, "reason": "行为阶段报告身份疑点，重新修复并独立复核。"}
                )
            if detected["decision"] != "resolved":
                raise DomainError("行为证据仍未决，没有发布片段。", "BEHAVIOR_UNRESOLVED")
            session.update(detect_source["call_id"], "validated", identity_revision=binding["id"])
            checkpoint(
                snapshot["run_id"],
                chunk["index"],
                "behavior_detect",
                "validated",
                {"candidates": len(events), "identity_revision": binding["id"]},
            )
            for event in events:
                event["candidate_id"] = uid()
            if events:
                local_candidates = []
                for event in events:
                    local = dict(event["local_observation"])
                    local["local_mouse_ids"] = local.pop("visual_track_ids")
                    local.pop("participants_complete")
                    local.pop("duration_rule_status", None)
                    local_candidates.append({"candidate_id": event["candidate_id"], "event": local})
                facts.update(stage="event_refine", events=local_candidates)
                memory_write(snapshot["run_id"], chunk["index"], facts)
                refined, refine_context, refine_source, _ = session.stage(
                    "event_refine",
                    chunk,
                    evidences,
                    units,
                    tracks,
                    pose,
                    binding=binding,
                    candidates=local_candidates,
                    history=detect_history,
                    evidence_round=evidence_round,
                )
                if refined["decision"] == "identity_issue":
                    raise EvidenceChange(
                        {"identity_issue": True, "reason": "精查发现身份疑点，相关行为结果作废并重新核验。"}
                    )
                events, coverage = validate_refine(
                    refined, refine_context, binding, events, coverage, snapshot["plan"], chunk, corrected
                )
                if refined["decision"] != "resolved":
                    raise DomainError("边界精查仍未决，没有发布片段。", "BEHAVIOR_UNRESOLVED")
                session.update(refine_source["call_id"], "validated", coverage=coverage)
                checkpoint(
                    snapshot["run_id"],
                    chunk["index"],
                    "event_refine",
                    "validated",
                    {"kept": len(events), "identity_revision": binding["id"]},
                )
            else:
                refine_source = detect_source
                session.update(detect_source["call_id"], "validated", coverage=coverage)
                checkpoint(
                    snapshot["run_id"],
                    chunk["index"],
                    "event_refine",
                    "skipped_no_candidates",
                    {"coverage": coverage},
                )
            for event in events:
                event["sources"] = [
                    {
                        **refine_source,
                        "chunk": chunk,
                        "local_candidate": event.pop("local_observation"),
                        "detect_request": detect_source,
                        "identity_revision": binding["id"],
                        "workflow_version": snapshot["plan"]["workflow"]["version"],
                    }
                ]
            facts.update(
                stage="ready_to_export",
                events=[
                    {
                        "candidate_id": c["candidate_id"],
                        "behavior_id": c["behavior_id"],
                        "source_event_range": [c["start_frame"], c["end_frame"]],
                        "source_crop_range": [c["crop_start_frame"], c["crop_end_frame"]],
                    }
                    for c in events
                ],
                coverage=coverage,
            )
            memory_write(snapshot["run_id"], chunk["index"], facts)
            return events, facts
        except EvidenceChange as change:
            if evidence_round >= snapshot["plan"]["workflow"]["limits"]["evidence_rounds"]:
                raise DomainError("补证/身份回退次数达到上限，保留未决。", "BEHAVIOR_UNRESOLVED") from change
            evidence_round += 1
            facts["unresolved"].append(change.request)
            facts.update(identity=None, events=[], stage="identity_guard", pending_evidence=change.request)
            memory_write(snapshot["run_id"], chunk["index"], facts)
            checkpoint(
                snapshot["run_id"],
                chunk["index"],
                "identity_guard",
                "invalidated",
                {"old_evidence_revision": digest(evidences), "reason": change.request},
            )
            if not change.request.get("identity_issue"):
                request = change.request
                extra_chunk = {
                    **chunk,
                    "start_frame": chunk["start_frame"] + request["start_frame"],
                    "end_frame": chunk["start_frame"] + request["end_frame"],
                }
                first, extra, _, _, _ = _evidence(snapshot, extra_chunk, session, cache)
                extra["view"] = "full_frame_temporal_detail"
                # Explicit source offsets let the model map this extra clip back to
                # primary-video time. All identity units still cover the primary.
                extra["primary_video_frame_offset"] = request["start_frame"]
                evidences.append(extra)


def process_identity(snapshot, provider_factory=None):
    run_id, plan = snapshot["run_id"], snapshot["plan"]
    session, events, cache, covered = None, [], {}, 0.0
    final_state, error, unresolved = "completed", None, False
    try:
        minimum = MAX_OUTPUT_TOKENS * snapshot["pricing"]["output_per_million_usd"] / 1000000 * 1.2
        if snapshot["budget_usd"] < minimum:
            raise DomainError("预算不足以预留一次输出，未上传。", "RUN_BUDGET_PAUSED")
        with (provider_factory or VertexCandidateProvider)(
            snapshot["cloud_settings"], profile=profile_for_plan(plan)
        ) as provider:
            snapshot["execution_mode"] = provider.mode
            ledger.update_run(
                run_id,
                execution_mode=provider.mode,
                executed_provider_profile=profile_for_plan(plan),
                workflow_version=plan["workflow"]["version"],
            )
            session = StageSession(snapshot, provider)
            for chunk in plan["chunks"]:
                scope_events, facts = _run_scope(snapshot, chunk, session, cache)
                events.extend(scope_events)
                covered += (chunk["core_end"] - chunk["core_start"]) / plan["fps"]
                ledger.update_run(
                    run_id,
                    coverage_seconds=covered,
                    candidate_count=len(events),
                    phase_label=f"身份、行为及精查完成 {covered:.2f} 秒",
                    last_memory_revision=memory_write(run_id, chunk["index"], facts),
                )
    except DomainError as exc:
        error = exc.message
        unresolved = exc.code in {"IDENTITY_UNRESOLVED", "BEHAVIOR_UNRESOLVED"}
        final_state = {
            "RUN_CANCELLED": "cancelled",
            "RUN_BUDGET_PAUSED": "budget_paused",
            "RUN_CALL_LIMIT": "budget_paused",
            "USAGE_UNKNOWN": "outcome_unknown",
            "RUN_UNKNOWN_SCOPE": "blocked_unknown_scope",
        }.get(exc.code, "completed" if unresolved else "failed")
    except TransportError as exc:
        final_state = (
            "outcome_unknown"
            if (session and session.dispatched) or "unknown" in exc.state or "unverified" in exc.state
            else "failed"
        )
        error = (
            "云请求结果未知，保留预留，不自动重试。"
            if final_state == "outcome_unknown"
            else f"云端请求失败（{exc.http_status or exc.state}），没有自动重试。"
        )
    except Exception as exc:
        final_state = "outcome_unknown" if session and session.dispatched else "failed"
        error = "阶段异常，已保存账本和上下文；没有自动重新调用模型。"
        ledger.update_run(run_id, error_type=type(exc).__name__)
    try:
        if events and not ledger.cancelled(run_id):
            ledger.update_run(run_id, state="exporting", phase_label="校验身份/事件/裁剪范围并导出四文件")
            with controlled_tool(
                run_id,
                None,
                "export_files",
                {
                    "candidate_ids": [e["candidate_id"] for e in events],
                    "identity_revisions": sorted({e["identity_revision"] for e in events}),
                },
            ) as receipt:
                ledger.publish_candidates(snapshot, events, source_media_cache=cache)
                with connect() as db:
                    receipt["artifacts"] = [
                        {"id": r["id"], "archive_sha256": r["archive_sha256"]}
                        for r in db.execute(
                            "SELECT id,archive_sha256 FROM conversation_artifacts WHERE run_id=?", (run_id,)
                        )
                    ]
            for index in sorted({c["sources"][0]["chunk"]["index"] for c in events}):
                checkpoint(
                    run_id,
                    index,
                    "export_files",
                    "published",
                    {
                        "events": sum(c["sources"][0]["chunk"]["index"] == index for c in events),
                        "review_status": "unreviewed",
                    },
                )
    except Exception as exc:
        final_state, error = "failed", "阶段结果已保存，但四文件导出失败；不重新调用模型。"
        ledger.update_run(run_id, export_error_type=type(exc).__name__)
        if ledger.has_receipts(run_id):
            ledger.update_run(
                run_id,
                recovery_url=f"/conversations/{snapshot['conversation_id']}/runs/{run_id}/recover-artifacts",
            )
    with connect() as db:
        unknown = db.execute(
            "SELECT 1 FROM harness_calls WHERE run_id=? AND reserved_usd>0 AND json_extract(record,'$.dispatch_started')=1",
            (run_id,),
        ).fetchone()
    if unknown:
        final_state, error = (
            "outcome_unknown",
            (error or "") + " 已派发调用的费用仍未知，保留预留且阻止同范围重发。",
        )
    if ledger.cancelled(run_id) and final_state != "outcome_unknown":
        final_state = "cancelled"
    phase = (
        "本范围存在未决，已停止后续阶段"
        if unresolved
        else {
            "completed": "身份复核、行为识别及精查流程结束",
            "failed": "工作流未完整完成",
            "budget_paused": "预算或调用上限已停止后续阶段",
            "outcome_unknown": "云请求或费用未知，未重试",
            "cancelled": "已停止后续阶段",
            "blocked_unknown_scope": "同范围原请求未知，未新增派发",
        }[final_state]
    )
    ledger.update_run(
        run_id,
        state=final_state,
        phase_label=phase,
        error_message=error,
        result_status="unresolved"
        if unresolved
        else "ai_reviewed_identity_candidates_unreviewed"
        if events
        else "no_candidate_conclusion_pending",
        workflow_version=plan["workflow"]["version"],
    )
    checkpoint(
        run_id,
        -1,
        "workflow",
        final_state,
        {"error": error, "covered_seconds": covered, "has_unresolved": unresolved},
    )
    with connect() as db:
        count = db.execute(
            "SELECT COUNT(*) FROM conversation_artifacts WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        text = (
            f"身份优先工作流已覆盖 {covered:.2f} 秒，派发 {session.calls if session else 0} 次生成，导出 {count} 个四文件包。\n"
            + (error or "局部身份已通过AI独立复核和程序校验；行为候选仍待人工复核，不代表科学验证。")
        )
        if snapshot.get("execution_mode") == "test_transport":
            text = "【软件验收：模拟供应商，不是模型或小鼠行为结论】" + text
        add_message(db, snapshot["conversation_id"], "assistant", text, metadata={"run_id": run_id})
    return True
