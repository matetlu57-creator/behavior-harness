"""Bounded real-material ID test: LangGraph owns repair, fresh review and commit.

This opt-in probe does not enable either the legacy runner or the batch dispatcher.
Local evidence is prepared first; the exact frozen plan must be confirmed separately.
"""

import json
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from . import analysis_worker as ledger
from .candidate_provider import VertexCandidateProvider, pricing_snapshot
from .config import data_root
from .conversation_store import add_message, unresolved_scope
from .domain import DomainError
from .harness_session import StageSession
from .harness_state import checkpoint, identity_commit
from .identity_contract import export_identity, observation_units, review_binding, validate_proposal
from .provider_profile import validate_profile
from .store import connect, encode, now, uid
from .workflow_context import build_stage_payload
from .workflow_contract import parse_stage, stage_schema
from .workflow_prompts import digest

VERSION = "langgraph_identity_probe_v1"


class State(TypedDict, total=False):
    authorization_sha256: str
    proposal: dict
    assignments: dict
    context: dict
    sources: list[dict]
    review: dict
    identity: dict


def register_prepared(directory):
    """Register already locally verified evidence without contacting Google."""
    root = Path(directory).resolve(strict=True)
    snapshot = json.loads((root / "snapshot.json").read_text(encoding="utf-8"))
    evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
    tracks = json.loads((root / "tracks.json").read_text(encoding="utf-8"))
    units = json.loads((root / "units.json").read_text(encoding="utf-8"))
    plan = snapshot["plan"]
    profile = validate_profile(plan["provider_profile"])
    plan.setdefault("context_encoding", "compact_facts_v1")
    plan.setdefault("max_output_tokens", 16384)
    plan.setdefault(
        "reservation_policy", "agentic_two_pass_v1" if profile["media_processing"] == "AGENTIC" else None
    )
    budget = snapshot["budget_usd"]
    unbounded = snapshot.get("budget_policy") == "unbounded_user_authorized"
    chunk = plan["chunks"][0]
    if (
        len(plan["chunks"]) != 1
        or len(tracks) != chunk["end_frame"] - chunk["start_frame"]
        or units != observation_units(tracks, chunk["start_frame"])
        or ledger.sha(evidence["video"]) != evidence["sha256"]
        or plan["max_generation_calls"] != 2
        or plan["behaviors"]
        or not (budget is None if unbounded else type(budget) in (int, float) and 0 < budget <= 2)
        or plan.get("max_output_tokens", 8192) not in (8192, 16384, 32768)
        or plan.get("context_encoding") not in (None, "compact_facts_v1")
        or plan.get("reservation_policy") not in (None, "agentic_two_pass_v1")
        or profile["media_processing"] == "STATIC"
        and not (type(plan.get("sampling_fps")) in (int, float) and 0 < plan["sampling_fps"] <= 24)
    ):
        raise DomainError("ID测试的素材、范围或两次调用计划不一致。", "IDENTITY_PROBE_INVALID")
    plan.update(
        behavior_names=[],
        intent={
            "operation": "identity_only",
            "range": [plan["source_start_seconds"], plan["source_end_seconds"]],
        },
        summary="真实素材ID测试：修正提案→独立复核→局部身份版本；到此停止。",
    )
    plan["workflow"].update(version=VERSION, tool_names=[])
    plan["response_schemas"] = {
        stage: stage_schema(stage) for stage in ("identity_repair", "identity_review")
    }
    plan["workflow"]["limits"].update(calls_per_chunk=2, tool_calls_per_stage=0, evidence_rounds=0)
    snapshot.update(
        analysis_contract=VERSION,
        workflow_version=VERSION,
        execution_mode="real_identity_only",
        execution_engine="langgraph",
        authorization="pending_exact_plan_confirmation",
        cloud_settings=plan["cloud_settings"],
        pricing=pricing_snapshot(),
        provider_profile=plan["provider_profile"],
        identity_semantics="ai_reviewed_local_identity",
        prepared_directory=str(root),
        prepared_evidence=evidence,
        prepared_tracks_sha256=ledger.sha(root / "tracks.json"),
        prepared_units_sha256=ledger.sha(root / "units.json"),
    )
    authorization_hash = digest(snapshot)
    snapshot["authorization_sha256"] = authorization_hash
    record = {
        "execution_engine": "langgraph",
        "execution_mode": "real_identity_only",
        "workflow_version": VERSION,
        "phase_label": "ID测试已准备，等待本次范围和费用策略确认",
        "budget_usd": snapshot["budget_usd"],
        "budget_policy": "unbounded_user_authorized" if unbounded else "capped",
        "provider_calls": 0,
        "requested_seconds": plan["source_end_seconds"] - plan["source_start_seconds"],
        "coverage_seconds": 0,
        "identity_only": True,
        "authorization_sha256": authorization_hash,
        "result_status": "not_dispatched",
    }
    with connect() as db:
        if unresolved_scope(db, plan):
            raise DomainError("该素材范围有未知调用；未创建新测试。", "RUN_UNKNOWN_SCOPE")
        db.execute(
            "INSERT INTO conversation_plans VALUES(?,?,?,?,?)",
            (plan["id"], plan["conversation_id"], plan["input_id"], encode(plan), now()),
        )
        db.execute(
            "INSERT INTO analysis_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot["run_id"],
                plan["conversation_id"],
                plan["id"],
                uid(),
                "awaiting_confirmation",
                encode(record),
                encode(snapshot),
                0,
                0,
                0,
                now(),
                now(),
            ),
        )
        add_message(
            db, plan["conversation_id"], "assistant", plan["summary"], metadata={"run_id": snapshot["run_id"]}
        )
    (root / "frozen-test.json").write_text(encode(snapshot), encoding="utf-8")
    return {"run_id": snapshot["run_id"], "authorization_sha256": authorization_hash, **record}


class IdentityProbe:
    def __init__(self, snapshot, provider, *, resume_pre_dispatch=False, diagnose_rejection=False):
        self.snapshot, self.plan = snapshot, snapshot["plan"]
        self.chunk = self.plan["chunks"][0]
        self.root = Path(snapshot["prepared_directory"])
        self.evidence = snapshot["prepared_evidence"]
        self.tracks = json.loads((self.root / "tracks.json").read_text(encoding="utf-8"))
        self.units = json.loads((self.root / "units.json").read_text(encoding="utf-8"))
        self.session = StageSession(snapshot, provider)
        self.resume_pre_dispatch = resume_pre_dispatch
        self.diagnose_rejection = diagnose_rejection
        with connect() as db:
            self.session.calls = db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (snapshot["run_id"],),
            ).fetchone()[0]
        if isinstance(provider, VertexCandidateProvider):
            provider.client.event_hooks["response"].append(self.capture_error)

    def capture_error(self, response):
        if response.status_code >= 400 and response.request.url.path.endswith(":generateContent"):
            text = response.read().decode("utf-8", errors="replace")[:16384]
            authorization = response.request.headers["Authorization"]
            text = text.replace(authorization, "[redacted]").replace(
                authorization.split(" ", 1)[-1], "[redacted]"
            )
            target = self.session.root / self.session.current_attempt / "provider-error.json"
            target.write_text(
                encode({"http_status": response.status_code, "response_text_redacted": text}),
                encoding="utf-8",
            )
            self.session.update(
                self.session.current_attempt, "generation_dispatched", provider_error_file=str(target)
            )

    def confirm(self, state):
        answer = interrupt(
            {
                "operation": "identity_only",
                "authorization_sha256": self.snapshot["authorization_sha256"],
                "max_generation_calls": 2,
                "budget_usd": self.snapshot["budget_usd"],
            }
        )
        if answer != self.snapshot["authorization_sha256"]:
            raise DomainError("确认未匹配本次冻结ID测试。", "IDENTITY_PROBE_CONFIRM_INVALID")
        return {"authorization_sha256": answer}

    def upload(self, state):
        call_id = self.session.create_call(self.chunk, "identity_repair")
        uri = self.session.upload(Path(self.evidence["video"]), call_id)
        return {"context": {"file_uri": uri, "repair_call_id": call_id}}

    def model(self, state, stage):
        repair = stage == "identity_repair"
        call_id = (
            state["context"]["repair_call_id"]
            if repair and not self.diagnose_rejection
            else self.session.create_call(self.chunk, stage)
        )
        first = state["context"] if repair else state["context"]["probe_media"]
        evidences = [
            {
                "id": "evidence-" + first["repair_call_id"],
                "uri": first["file_uri"],
                "sha256": self.evidence["sha256"],
                "source_frame_start": self.chunk["start_frame"],
                "source_frame_end": self.chunk["end_frame"],
                "source_video_sha256": self.plan["source_video_sha256"],
                "source_to_video_frame_offset": self.chunk["start_frame"],
                "view": "full_frame_visual_ids_unverified_overlay",
            }
        ]
        proposal_input = (
            None
            if repair
            else {
                "proposal_sha256": digest(state["proposal"]),
                "mapping": [
                    {k: v for k, v in s.items() if k != "reason"} for s in state["proposal"]["segments"]
                ],
                "program_validation": {
                    "complete_observation_coverage": True,
                    "same_frame_unique_local_ids": True,
                    "duplicate_references_valid": True,
                },
            }
        )
        payload, context = build_stage_payload(
            self.plan,
            self.chunk,
            evidences,
            self.units,
            stage,
            call_id,
            tracks=self.tracks,
            pose_metadata=self.evidence["pose"],
            memory={"revision": 0, "facts": {}},
            proposal=proposal_input,
        )
        # This two-generation test has no function continuations or evidence expansion.
        # The frozen profile selects native STATIC sampling or AGENTIC browsing.
        payload.pop("tools")
        payload.pop("toolConfig")
        body, source = self.session._dispatch(
            payload, call_id, stage, context, resume_pre_dispatch=repair and self.resume_pre_dispatch
        )
        value = parse_stage(body, stage)
        if repair:
            proposal, assignments = validate_proposal(value, context, self.units)
            self.session.update(call_id, "validated", proposal_sha256=digest(proposal))
            checkpoint(
                self.snapshot["run_id"],
                self.chunk["index"],
                stage,
                "validated",
                {"decision": proposal["decision"], "proposal_sha256": digest(proposal)},
            )
            if proposal["decision"] != "resolved":
                raise DomainError("本范围ID提案未决，停止且不识别行为。", "IDENTITY_UNRESOLVED")
            context["probe_media"] = first
            return {"proposal": proposal, "assignments": assignments, "context": context, "sources": [source]}
        review = review_binding(value, context, digest(state["proposal"]))
        self.session.update(call_id, "validated", review_sha256=digest(review))
        checkpoint(
            self.snapshot["run_id"],
            self.chunk["index"],
            stage,
            "validated",
            {"decision": review["decision"], "review_sha256": digest(review)},
        )
        if review["decision"] != "accepted":
            raise DomainError("独立ID复核未接受提案，保留未决结果。", "IDENTITY_UNRESOLVED")
        return {"review": review, "sources": [*state["sources"], source]}

    def commit(self, state):
        binding = identity_commit(
            self.snapshot,
            self.chunk,
            state["context"],
            state["proposal"],
            state["assignments"],
            state["review"],
            state["sources"],
        )
        checkpoint(
            self.snapshot["run_id"],
            self.chunk["index"],
            "identity_commit",
            "committed",
            {
                "identity_revision": binding["id"],
                "sha256": binding["sha256"],
                "evidence_revision": binding["evidence_revision"],
                "status": binding["status"],
            },
        )
        corrected, local_ids = export_identity(self.tracks, self.chunk["start_frame"], binding)
        for name, value in (
            ("identity.json", binding),
            ("tracks.corrected.json", corrected),
            ("proposal.json", state["proposal"]),
            ("review.json", state["review"]),
        ):
            (self.root / name).write_text(encode(value), encoding="utf-8")
        ledger.update_run(
            self.snapshot["run_id"],
            state="completed",
            phase_label="ID修正及独立复核完成，等待人工查看",
            result_status="identity_only_ai_reviewed_not_human",
            identity_revision=binding["id"],
            local_mouse_ids=local_ids,
            result_directory=str(self.root),
            coverage_seconds=self.plan["source_end_seconds"] - self.plan["source_start_seconds"],
        )
        with connect() as db:
            add_message(
                db,
                self.plan["conversation_id"],
                "assistant",
                f"ID专项测试完成：局部ID {local_ids}；修正版及复核收据位于 {self.root}。尚未经人工确认。",
                metadata={"run_id": self.snapshot["run_id"]},
            )
        return {"identity": binding}

    def graph(self, saver):
        graph = StateGraph(State)
        graph.add_node("confirm", self.confirm)
        graph.add_node("upload", self.upload)
        graph.add_node("identity_repair", lambda state: self.model(state, "identity_repair"))
        graph.add_node("identity_review", lambda state: self.model(state, "identity_review"))
        graph.add_node("commit_identity", self.commit)
        order = [START, "confirm", "upload", "identity_repair", "identity_review", "commit_identity", END]
        for source, target in zip(order, order[1:], strict=False):
            graph.add_edge(source, target)
        return graph.compile(checkpointer=saver)


def run_probe(
    run_id,
    authorization_sha256,
    *,
    provider_factory=VertexCandidateProvider,
    resume_pre_dispatch=False,
    diagnose_rejection=False,
):
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise DomainError("ID测试不存在。", "NOT_FOUND", 404)
        snapshot = json.loads(row["snapshot"])
        resumable = (
            resume_pre_dispatch
            and row["state"] == "failed"
            and json.loads(row["record"]).get("error_code") == "TOKEN_LIMIT"
            and not db.execute(
                "SELECT 1 FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (run_id,),
            ).fetchone()
        )
        rejected = (
            diagnose_rejection
            and row["state"] == "failed"
            and db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND state='failed_http_response' AND json_extract(record,'$.generation_http_status')=400 AND cost_usd=0 AND stage='identity_repair'",
                (run_id,),
            ).fetchone()[0]
            == 1
            and db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
                (run_id,),
            ).fetchone()[0]
            < snapshot["plan"]["max_generation_calls"]
        )
        if snapshot.get("analysis_contract") != VERSION or not (
            row["state"] == "awaiting_confirmation"
            and not resume_pre_dispatch
            and not diagnose_rejection
            or resumable
            or rejected
        ):
            raise DomainError(
                "只允许首次确认已准备的ID测试；已派发任务不能自动重跑。", "IDENTITY_PROBE_STATE"
            )
        if (
            authorization_sha256 != snapshot["authorization_sha256"]
            or digest({k: v for k, v in snapshot.items() if k != "authorization_sha256"})
            != authorization_sha256
        ):
            raise DomainError("范围、提示词或预算已改变，确认无效。", "IDENTITY_PROBE_CONFIRM_INVALID")
    root = Path(snapshot["prepared_directory"])
    for path, expected in (
        (root / "tracks.json", snapshot["prepared_tracks_sha256"]),
        (root / "units.json", snapshot["prepared_units_sha256"]),
        (Path(snapshot["prepared_evidence"]["video"]), snapshot["prepared_evidence"]["sha256"]),
    ):
        if ledger.sha(path) != expected:
            raise DomainError("准备后的ID证据已改变，未上传。", "IDENTITY_PROBE_INVALID")
    ledger.update_run(
        run_id,
        state="preparing",
        phase_label="已确认，仅执行ID专项LangGraph",
        authorization_at=now(),
        authorized_plan_sha256=authorization_sha256,
        resumed_known_pre_dispatch=resumable,
        diagnosing_known_http_rejection=bool(rejected),
        error_code=None,
    )
    runtime = None
    config = {"configurable": {"thread_id": run_id}}
    try:
        with (
            tracing_context(enabled=False),
            SqliteSaver.from_conn_string(str(data_root() / "identity-probe-checkpoints.sqlite")) as saver,
            provider_factory(snapshot["cloud_settings"], profile=snapshot["provider_profile"]) as provider,
        ):
            runtime = IdentityProbe(
                snapshot,
                provider,
                resume_pre_dispatch=resume_pre_dispatch,
                diagnose_rejection=diagnose_rejection,
            )
            graph = runtime.graph(saver)
            if resume_pre_dispatch or diagnose_rejection:
                if graph.get_state(config).next != ("identity_repair",):
                    raise DomainError("检查点不是已预检的身份提案节点，未继续。", "IDENTITY_PROBE_STATE")
                return graph.invoke(None, config)
            graph.invoke({}, config)
            return graph.invoke(Command(resume=authorization_sha256), config)
    except Exception as exc:
        unknown = runtime is not None and runtime.session.dispatched
        state = "outcome_unknown" if unknown else "failed"
        code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
        if code == "IDENTITY_UNRESOLVED":
            state = "interrupted"
        if code == "RUN_BUDGET_PAUSED":
            state = "budget_paused"
        ledger.update_run(
            run_id, state=state, phase_label="ID专项测试停止", result_status=code, error_code=code
        )
        raise
