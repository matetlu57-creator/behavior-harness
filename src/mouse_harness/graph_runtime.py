"""Real LangGraph execution; this release permits synthetic offline transport only."""

import copy
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from . import analysis_worker as ledger
from .clip_export import build_bundle
from .config import data_root
from .domain import DomainError
from .execution_policy import call_limit_reached, completion_driven, invoke_checkpointed
from .behavior_progress import accept_discovery_page, accept_refinement_page, refinement_page
from .graph_definition import REQUIRED, SUPPORTED_VERSIONS, validate
from .harness_state import checkpoint, identity_commit, memory_read, memory_write, verify_current_identity
from .harness_tools import function_response, invoke
from .identity_contract import corrected_context_tracks, observation_units, review_binding, validate_proposal
from .offline_fixture import NOTICE, OfflineProvider
from .store import connect, encode, now, uid
from .workflow_context import build_stage_payload, check_context_size, compact_identity
from .workflow_contract import model_content, model_history, parse_stage, validate_behavior, validate_refine
from .workflow_prompts import digest
from . import video_context


class State(TypedDict, total=False):
    run_id: str
    scope_index: int
    evidence_round: int
    scope_ref: dict | None
    caller: str | None
    turn: int
    tool_count: int
    tool_pending: bool
    evidence_pending: bool
    model_pending: bool
    compression_pending: bool
    compression_caller: str
    output_audit_repair_pending: bool
    agent_stopped: bool
    repair_round: int
    fault_caller: str
    fault_call_id: str
    provider_retry_for: str | None
    provider_recovered: bool
    preparation_retry_for: str | None
    fault_round: int
    fault_tool_pending: bool


def _build(
    config, operation, confirm, *, agent_repair=False, failure_handler=None, preparation_failure=False
):
    config = validate(config)
    nodes = {n["id"]: n for n in config["nodes"]}
    lookup = {n["type"]: n["id"] for n in nodes.values() if n["type"] in REQUIRED}
    shared = video_context.enabled(config)
    model_stages = {"identity_repair", "identity_review", "behavior_detect", "event_refine"}
    if shared:
        model_stages |= {"video_understand", "export_files", "deliver_archive"}
    failure_stages = model_stages | ({"prepare_evidence"} if preparation_failure else set())
    graph = StateGraph(State)
    graph.add_node("__confirm_run", confirm)
    for key, node in nodes.items():
        graph.add_node(
            key,
            lambda state, key=key, kind=node["type"]: operation(state, key, kind),
            **(
                {"error_handler": failure_handler, "destinations": ("__failure_diagnose",)}
                if failure_handler and node["type"] in failure_stages
                else {}
            ),
        )
    graph.add_node("__tool_dispatch", lambda state: operation(state, "__tool_dispatch", "tools"))
    graph.add_node("__evidence_refresh", lambda state: operation(state, "__evidence_refresh", "refresh"))
    graph.add_edge(START, "__confirm_run")
    graph.add_edge("__confirm_run", lookup["prepare_evidence"])
    outgoing = {k: [e for e in config["edges"] if e["source"] == k] for k in nodes}
    if failure_handler:
        graph.add_node(
            "__failure_diagnose", lambda state: operation(state, "__failure_diagnose", "fault_diagnose")
        )
        graph.add_node(
            "__failure_recover", lambda state: operation(state, "__failure_recover", "fault_recover")
        )
        graph.add_conditional_edges(
            "__failure_diagnose",
            lambda state: (
                "stop"
                if state.get("agent_stopped")
                else "inspect"
                if state.get("fault_tool_pending")
                else "apply"
            ),
            {"stop": END, "inspect": "__failure_diagnose", "apply": "__failure_recover"},
        )
        graph.add_conditional_edges(
            "__failure_recover",
            lambda state: "stop" if state.get("agent_stopped") else state["fault_caller"],
            {"stop": END, **{k: k for k, n in nodes.items() if n["type"] in failure_stages}},
        )
    if shared:
        model_stages |= {"video_understand", "export_files", "deliver_archive"}
        graph.add_node(
            "__context_compress", lambda state: operation(state, "__context_compress", "context_compress")
        )
        graph.add_conditional_edges(
            "__context_compress",
            lambda state: state["compression_caller"],
            {k: k for k, n in nodes.items() if n["type"] in model_stages},
        )

    def route(state, key):
        if state.get("agent_stopped"):
            return "__agent_stop"
        if state.get("compression_pending"):
            return "__context_compress"
        if state.get("tool_pending"):
            return "__tool_dispatch"
        if state.get("evidence_pending"):
            return "__evidence_refresh"
        if state.get("model_pending"):
            return key
        if nodes[key]["type"] == "finish_scope":
            return "__next_scope"
        if nodes[key]["type"] == "behavior_detect":
            data = read_scope(state)
            condition = "candidates" if data.get("events") else "no_candidates"
            return next(e["target"] for e in outgoing[key] if e["condition"] == condition)
        return outgoing[key][0]["target"]

    for key, node in nodes.items():
        if node["type"] in model_stages:
            targets = {e["target"]: e["target"] for e in outgoing[key]}
            targets.update({"__tool_dispatch": "__tool_dispatch", "__evidence_refresh": "__evidence_refresh"})
            if completion_driven(config):
                targets[key] = key
            if shared:
                targets["__context_compress"] = "__context_compress"
            if agent_repair:
                targets["__agent_stop"] = END
            graph.add_conditional_edges(key, lambda state, key=key: route(state, key), targets)
        elif node["type"] == "output_audit" and agent_repair:
            graph.add_conditional_edges(
                key,
                lambda state: "repair" if state.get("output_audit_repair_pending") else "next",
                {"repair": lookup["export_files"], "next": outgoing[key][0]["target"]},
            )
        elif node["type"] == "finish_scope":
            graph.add_conditional_edges(
                key,
                lambda state: "more" if state.get("scope_ref") else "end",
                {"more": lookup["prepare_evidence"], "end": END},
            )
        else:
            graph.add_edge(key, outgoing[key][0]["target"])
    graph.add_conditional_edges(
        "__tool_dispatch",
        lambda state: (
            "__agent_stop"
            if state.get("agent_stopped")
            else "__evidence_refresh"
            if state.get("evidence_pending")
            else state["caller"]
        ),
        {
            "__evidence_refresh": "__evidence_refresh",
            **({"__agent_stop": END} if agent_repair else {}),
            **{k: k for k, n in nodes.items() if n["type"] in model_stages},
        },
    )
    graph.add_edge(
        "__evidence_refresh",
        lookup["behavior_detect"]
        if config["identity_policy"] == "preserve_visual_ids"
        else lookup["identity_repair"],
    )
    return graph


def preview(config, *, agent_repair=False, failure_handler=None):
    compiled = _build(
        config,
        lambda state, *_: state,
        lambda state: state,
        agent_repair=agent_repair,
        failure_handler=failure_handler,
    ).compile()
    graph = compiled.get_graph()
    return {
        "nodes": list(graph.nodes),
        "edges": [
            {
                "source": e.source,
                "target": e.target,
                "condition": str(e.data) if e.data is not None else "always",
            }
            for e in graph.edges
        ],
    }


def _root(run_id):
    path = data_root() / "graph_runs" / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_scope(state):
    ref = state.get("scope_ref")
    if not ref:
        return {}
    path = Path(ref["path"]).resolve()
    if not path.is_relative_to(_root(state["run_id"]).resolve()):
        raise DomainError("图状态引用越界。", "GRAPH_STATE_INVALID")
    value = json.loads(path.read_text(encoding="utf-8"))
    if digest(value) != ref["sha256"]:
        raise DomainError("图状态文件已改变。", "GRAPH_STATE_INVALID")
    return value


def save_scope(state, data):
    sha = digest(data)
    path = _root(state["run_id"]) / (sha + ".json")
    if not path.exists():
        temporary = path.with_suffix(".tmp")
        temporary.write_text(encode(data), encoding="utf-8")
        temporary.replace(path)
    return {"path": str(path), "sha256": sha}


def _snapshot(run_id):
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise DomainError("运行不存在。", "NOT_FOUND", 404)
        snapshot = json.loads(row["snapshot"])
        if (
            snapshot.get("analysis_contract") not in SUPPORTED_VERSIONS
            or snapshot.get("execution_mode") != "offline_fixture"
        ):
            raise DomainError("此执行器只支持明确的LangGraph离线夹具计划。", "OFFLINE_ONLY")
        snapshot.update(run_id=run_id, conversation_id=row["conversation_id"])
        return snapshot


@contextmanager
def compiled_run(run_id, provider=None):
    snapshot = _snapshot(run_id)
    runtime = Runtime(snapshot, provider or OfflineProvider())
    # Never inherit host LangSmith environment/tracers for research material.
    with tracing_context(enabled=False):
        with sqlite3.connect(data_root() / "langgraph.sqlite3", check_same_thread=False) as db:
            saver = SqliteSaver(db)
            graph = _build(snapshot["graph_config"], runtime.step, runtime.confirm).compile(
                checkpointer=saver
            )
            yield (
                graph,
                runtime,
                {"configurable": {"thread_id": run_id}, "recursion_limit": 400, "callbacks": []},
            )


class Runtime:
    def __init__(self, snapshot, provider, *, source_media_cache=None):
        self.snapshot, self.provider = snapshot, provider
        self.run_id, self.plan = snapshot["run_id"], snapshot["plan"]
        self.raw_ids = self.plan.get("identity_policy") == "preserve_visual_ids"
        # build_bundle keys this technical decode cache by verified source hash and ffprobe identity.
        self.source_media_cache = {} if source_media_cache is None else source_media_cache

    def confirm(self, state):
        answer = interrupt(
            {
                "kind": "offline_run",
                "message": "确认本次合成素材、冻结提示词与流程后运行离线验收。",
                "graph_digest": self.snapshot["graph_digest"],
                "prompt_sha256": self.plan["system_prompts"]["sha256"],
                "cloud_calls": 0,
                "billed_usd": 0,
            }
        )
        self.check_answer(answer)
        return state

    def check_answer(self, answer):
        if (
            not isinstance(answer, dict)
            or answer.get("confirm_offline") is not True
            or answer.get("graph_digest") != self.snapshot["graph_digest"]
        ):
            raise DomainError("离线确认与冻结流程不匹配。", "GRAPH_CONFIRM_INVALID")
        if ledger.cancelled(self.run_id):
            raise DomainError("已取消此任务。", "RUN_CANCELLED")

    def step(self, state, node, kind):
        if ledger.cancelled(self.run_id):
            raise DomainError("已取消后续节点。", "RUN_CANCELLED")
        operation_node = node + ":" + state["caller"] if kind == "tools" else node
        if kind == "context_compress":
            operation_node += ":" + state["compression_caller"]
        if kind in {"fault_diagnose", "fault_recover"}:
            operation_node += ":" + state["fault_call_id"]
            if state.get("fault_round"):
                operation_node += ":inspection:" + str(state["fault_round"])
        if state.get("provider_retry_for") and node == state.get("fault_caller"):
            operation_node += ":foreground:" + state["provider_retry_for"]
        if kind == "prepare_evidence" and state.get("preparation_retry_for"):
            operation_node += ":metadata-retry:" + state["preparation_retry_for"]
        modeled = (
            kind in {"tools", "identity_repair", "identity_review", "behavior_detect", "event_refine"}
            or video_context.enabled(self.plan)
            and kind in {"video_understand", "context_compress", "export_files", "deliver_archive"}
        )
        key_turn = modeled or (
            kind == "output_audit" and self.plan.get("agent_repair_policy") == "gemini_tools_v1"
        )
        if key_turn and state.get("repair_round", 0):
            operation_node += f":file-repair-{state['repair_round']}"
        key = f"{state['scope_index']}:{state.get('evidence_round', 0)}:{operation_node}:{state.get('turn', 0) if key_turn else 0}"
        with connect() as db:
            prior = db.execute(
                "SELECT status,result FROM graph_steps WHERE run_id=? AND operation_key=?", (self.run_id, key)
            ).fetchone()
            if prior and prior["status"] == "completed":
                return json.loads(prior["result"])
            db.execute(
                "INSERT OR IGNORE INTO graph_steps VALUES(?,?,?,?,?,'started',NULL,?)",
                (self.run_id, key, node, state["scope_index"], state.get("evidence_round", 0), now()),
            )
        ledger.update_run(
            self.run_id,
            state="running",
            phase_label="LangGraph · " + node,
            execution_engine="langgraph",
            execution_mode=self.snapshot["execution_mode"],
        )
        if kind == "human_review":
            answer = interrupt(
                {
                    "kind": "human_review",
                    "message": "流程指定的人工确认点：" + node,
                    "graph_digest": self.snapshot["graph_digest"],
                    "prompt_sha256": self.plan["system_prompts"]["sha256"],
                    "cloud_calls": 0,
                }
            )
            self.check_answer(answer)
            result = dict(state)
        elif modeled and kind != "tools":
            result = self.model(state, node, kind, key)
        else:
            result = getattr(
                self,
                {
                    "prepare_evidence": "prepare",
                    "commit_identity": "commit",
                    "export_files": "export",
                    "finish_scope": "finish",
                    "local_check": "local_check",
                    "tools": "tools",
                    "refresh": "refresh",
                    "output_audit": "audit_outputs",
                    "human_event_review": "review_outputs",
                    "publish_training_dataset": "publish_dataset",
                    "fault_diagnose": "diagnose_failure",
                    "fault_recover": "recover_failure",
                }[kind],
            )(state)
        with connect() as db:
            db.execute(
                "UPDATE graph_steps SET status='completed',result=? WHERE run_id=? AND operation_key=?",
                (encode(result), self.run_id, key),
            )
        return result

    def local_check(self, state):
        if digest(self.snapshot["graph_config"]) != self.snapshot["graph_digest"]:
            raise DomainError("冻结流程已改变。", "GRAPH_STATE_INVALID")
        data = read_scope(state)
        if data.get("binding"):
            verify_current_identity(data["binding"])
        return dict(state)

    def evidence(self, chunk, suffix):
        root = _root(self.run_id) / "media" / suffix
        # Immutable media reuse is by scope and source; never by a model assertion.
        receipt = root / "evidence-receipt.json"
        if receipt.exists():
            result = json.loads(receipt.read_text(encoding="utf-8"))
            if ledger.sha(Path(result["video"])) != result["evidence"]["sha256"]:
                raise DomainError("本地证据文件已改变。", "GRAPH_STATE_INVALID")
            return result
        bundle = build_bundle(
            self.snapshot["input_report"],
            chunk["start_frame"],
            chunk["end_frame"],
            "Evidence",
            [],
            root / "source",
            source_media_cache=self.source_media_cache,
        )
        folder = Path(bundle["path"])
        tracks = json.loads((folder / "tracks.json").read_text(encoding="utf-8"))
        pose = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))["pose"]
        video = folder / "clip.mp4"
        evidence = {
            "id": "offline-evidence-" + uid(),
            "uri": "offline://synthetic/" + video.name,
            "sha256": ledger.sha(video),
            "source_frame_start": chunk["start_frame"],
            "source_frame_end": chunk["end_frame"],
            "source_video_sha256": self.plan["source_video_sha256"],
            "source_to_video_frame_offset": chunk["start_frame"],
            "view": "synthetic_full_frame_unverified_visual_ids",
        }
        result = {"video": str(video), "tracks": tracks, "pose": pose, "evidence": evidence}
        root.mkdir(parents=True, exist_ok=True)
        receipt.write_text(encode(result), encoding="utf-8")
        return result

    def prepare(self, state):
        chunk = self.plan["chunks"][state["scope_index"]]
        item = self.evidence(chunk, f"scope-{chunk['index']}")
        data = {
            "chunk": chunk,
            "tracks": item["tracks"],
            "pose": item["pose"],
            "evidences": [item["evidence"]],
            "units": [] if self.raw_ids else observation_units(item["tracks"], chunk["start_frame"]),
            "events": [],
            "coverage": [],
            "continuations": {},
            "category_count_policy": self.plan.get("category_count_policy"),
        }
        memory_write(
            self.run_id,
            chunk["index"],
            {
                "run_id": self.run_id,
                "stage": "behavior_detect" if self.raw_ids else "identity_repair",
                "identity": None,
                "events": [],
                "notice": self.snapshot.get("notice", NOTICE),
            },
        )
        return {
            **state,
            "scope_ref": save_scope(state, data),
            "evidence_round": 0,
            "turn": 0,
            "caller": None,
            "tool_count": 0,
            "tool_pending": False,
            "evidence_pending": False,
        }

    def one_call(self, data, state, node, stage, operation):
        with connect() as db:
            row = db.execute(
                "SELECT * FROM graph_calls WHERE run_id=? AND operation_key=?", (self.run_id, operation)
            ).fetchone()
        if row:
            record, identifier = json.loads(row["record"]), row["id"]
            payload, context = record["payload"], record["context"]
            if digest(payload) != record["request_sha256"]:
                raise DomainError("已保存的请求内容已改变。", "GRAPH_STATE_INVALID")
            response_path = Path(record["response_file"])
            if not response_path.is_file():
                if self.snapshot.get("batch_transport") and row["state"] == "queued":
                    from .batch_queue import exchange

                    body = exchange(self.snapshot, identifier, stage, payload)
                else:
                    raise DomainError("上次模拟操作已开始但无完整回执，未自动重发。", "GRAPH_OUTCOME_UNKNOWN")
            else:
                body = json.loads(response_path.read_text(encoding="utf-8"))
            if record.get("response_sha256") and digest(body) != record["response_sha256"]:
                raise DomainError("已保存的响应内容已改变。", "GRAPH_STATE_INVALID")
        else:
            payload, context = self.stage_payload(data, node, stage)
            identifier = uid()
            folder = _root(self.run_id) / "calls" / identifier
            folder.mkdir(parents=True)
            response_path = folder / "response.json"
            record = {
                "stage": stage,
                "payload": payload,
                "context": context,
                "request_sha256": digest(payload),
                "rendered_system_sha256": digest(payload["systemInstruction"]),
                "response_file": str(response_path),
                "execution_mode": "offline_fixture",
                "cloud_dispatched": False,
            }
            (folder / "request.json").write_text(encode(payload), encoding="utf-8")
            with connect() as db:
                db.execute("BEGIN IMMEDIATE")
                total = db.execute(
                    "SELECT COUNT(*) FROM graph_calls WHERE run_id=?", (self.run_id,)
                ).fetchone()[0]
                scope = db.execute(
                    "SELECT COUNT(*) FROM graph_calls WHERE run_id=? AND operation_key LIKE ?",
                    (self.run_id, f"{state['scope_index']}:%"),
                ).fetchone()[0]
                if call_limit_reached(self.plan, total, scope):
                    raise DomainError("离线模拟调用达到冻结上限。", "RUN_CALL_LIMIT")
                db.execute(
                    "INSERT INTO graph_calls VALUES(?,?,?,?,?,?)",
                    (
                        identifier,
                        self.run_id,
                        operation,
                        "queued" if self.snapshot.get("batch_transport") else "started",
                        encode(record),
                        now(),
                    ),
                )
            if self.snapshot.get("batch_transport"):
                from .batch_queue import exchange

                body = exchange(self.snapshot, identifier, stage, payload)
            else:
                try:
                    body = self.provider.generate(copy.deepcopy(payload))
                except Exception as exc:
                    with connect() as db:
                        db.execute("UPDATE graph_calls SET state='outcome_unknown' WHERE id=?", (identifier,))
                    raise DomainError(
                        "模拟操作响应缺失，保留回执且不自动重发。", "GRAPH_OUTCOME_UNKNOWN"
                    ) from exc
        if not response_path.exists():
            temp = response_path.with_suffix(".tmp")
            temp.write_text(encode(body), encoding="utf-8")
            temp.replace(response_path)
        record["response_sha256"] = digest(body)
        with connect() as db:
            db.execute(
                "UPDATE graph_calls SET state='response_saved',record=? WHERE id=?",
                (encode(record), identifier),
            )
            count = db.execute("SELECT COUNT(*) FROM graph_calls WHERE run_id=?", (self.run_id,)).fetchone()[
                0
            ]
        ledger.update_run(self.run_id, graph_model_calls=count, provider_calls=0, actual_cloud_calls=0)
        source = {
            "call_id": identifier,
            "request_sha256": record["request_sha256"],
            "response_sha256": digest(body),
            "evidence_id": context["evidence_ids"][0],
            "evidence_revision": context["evidence_revision"],
            "provider_profile": self.plan["provider_profile"],
            "prompt_pack_sha256": self.plan["system_prompts"]["sha256"],
        }
        return body, context, source, payload

    def stage_payload(self, data, node, stage, *, check_size=True):
        continuation = data["continuations"].get(node)
        if continuation:
            if check_size:
                check_context_size(continuation["payload"], self.plan)
            return continuation["payload"], continuation["context"]
        shared = video_context.enabled(self.plan)
        history = (
            data.get("shared_history", ())
            if shared
            else (
                data.get("detect_history", ())
                if self.snapshot["execution_mode"] == "offline_fixture"
                and stage == "event_refine"
                and not completion_driven(self.plan)
                else ()
            )
        )
        if stage == "context_compress":
            waiting = data["continuations"].get(data["compression_caller"])
            if waiting:
                history = waiting["payload"]["contents"]
        return build_stage_payload(
            self.plan,
            data["chunk"],
            data["evidences"],
            data["units"],
            stage,
            uid(),
            tracks=data["tracks"],
            pose_metadata=data["pose"],
            memory=memory_read(self.run_id, data["chunk"]["index"]),
            binding=data.get("binding"),
            proposal=data.get("review_input"),
            candidates=refinement_page(data)
            if stage == "event_refine" and completion_driven(self.plan)
            else data.get("local_candidates")
            if stage == "event_refine"
            else None,
            history=history,
            context_state=video_context.context_facts(data) if shared else None,
            check_size=check_size,
            run_id=self.run_id,
        )

    def model(self, state, node, stage, operation):
        data = read_scope(state)
        shared = video_context.enabled(self.plan)
        if shared and stage not in {"video_understand", "context_compress"}:
            projected, _ = self.stage_payload(data, node, stage, check_size=False)
            with connect() as db:
                already_started = db.execute(
                    "SELECT 1 FROM graph_calls WHERE run_id=? AND operation_key=?", (self.run_id, operation)
                ).fetchone()
            if (
                not already_started
                and (data.get("shared_history") or data["continuations"].get(node))
                and video_context.needs_compression(projected, self.plan)
            ):
                data["compression_caller"] = node
                return {
                    **state,
                    "compression_pending": True,
                    "compression_caller": node,
                    "scope_ref": save_scope(state, data),
                }
        body, context, source, payload = self.one_call(data, state, node, stage, operation)
        if shared and context.get("provider_context_recovery"):
            data["provider_context_recovery"] = copy.deepcopy(context["provider_context_recovery"])
            ledger.update_run(self.run_id, native_context_recovery=source.get("native_context_recovery"))
        content = model_content(body)
        calls = [p["functionCall"] for p in content["parts"] if "functionCall" in p]
        result = {
            **state,
            "caller": node,
            "tool_pending": bool(calls),
            "evidence_pending": False,
            "model_pending": False,
        }
        if calls:
            if stage == "context_compress":
                raise DomainError("摘要阶段不得调用工具。", "TOOL_NOT_ALLOWED")
            if not completion_driven(self.plan) and (
                len(calls) + state.get("tool_count", 0)
                > self.plan["workflow"]["limits"]["tool_calls_per_stage"]
            ):
                raise DomainError("阶段工具次数达到上限。", "RUN_CALL_LIMIT")
            data["pending_tools"] = {
                "calls": calls,
                "payload": payload,
                "context": context,
                "content": content,
                "native_contents": model_history(body),
                "source": source,
            }
        else:
            value = parse_stage(
                body,
                stage,
                identity_policy=self.plan.get("identity_policy", "repair"),
                export_profile=self.plan.get("export_profile"),
                evidence_mode=self.plan.get("evidence_mode"),
                execution_policy=self.plan.get("execution_policy"),
                video_context_policy=self.plan.get("video_context_policy"),
                category_count_policy=self.plan.get("category_count_policy"),
            )
            if shared and stage != "video_understand":
                video_context.validate_anchor(value, context)
            corrected = (
                corrected_context_tracks(data["tracks"], data["chunk"]["start_frame"], data["binding"])
                if data.get("binding")
                else data["tracks"]
                if self.raw_ids
                else None
            )
            if stage == "video_understand":
                from .identity_contract import _binding

                _binding(value, context)
                expected = {b["content"]["behavior_id"] for b in self.plan["behaviors"]}
                if len(set(value["target_behaviors"])) != 8 or set(value["target_behaviors"]) != expected:
                    raise DomainError("初始理解没有逐项覆盖全部八类检索目标。", "MODEL_GROUNDING_INVALID")
                duration = len(data["tracks"]) / self.plan["fps"]
                if any(
                    not 0 <= t["start_seconds"] < t["end_seconds"] <= duration + 1e-6
                    for t in value["video_understanding"]["temporal_observations"]
                ):
                    raise DomainError("初始视频理解的时间索引越界。", "MODEL_GROUNDING_INVALID")
                initial = {
                    "understanding": value["video_understanding"],
                    "source": source,
                    "evidence_revision": context["evidence_revision"],
                    "status": "model_proposed_unreviewed",
                }
                data["initial_video_context"] = {**initial, "sha256": digest(initial)}
                ledger.update_run(
                    self.run_id,
                    initial_video_context=data["initial_video_context"],
                    video_understanding={**value["video_understanding"], "source": source},
                )
            elif stage == "context_compress":
                from .identity_contract import _binding

                _binding(value, context)
                if value["context_checkpoint_sha256"] != context["context_checkpoint_sha256"]:
                    raise DomainError("模型摘要对应的进度检查点已变化。", "VIDEO_CONTEXT_STALE")
                archive = save_scope(state, {"native_history": [*payload["contents"], *model_history(body)]})
                summary = {
                    **value,
                    "source": source,
                    "native_history_archive": archive,
                    "kind": "model_derived_summary_not_native_state",
                }
                data.setdefault("context_summaries", []).append(summary)
                data["context_summary"] = summary
                data["shared_history"] = []
                if data.get("provider_context_recovery"):
                    data["provider_context_recovery"].update(
                        completed_tool_observations=[],
                        model_observations=[],
                        compacted_into_summary_source=source,
                    )
                data["continuations"].pop(data["compression_caller"], None)
                ledger.update_run(
                    self.run_id, context_compressions=len(data["context_summaries"]), context_summary=summary
                )
                result["compression_pending"] = False
            elif stage in {"export_files", "deliver_archive"}:
                from .identity_contract import _binding

                _binding(value, context)
                if stage == "export_files":
                    if (
                        value["status"] != "staged"
                        or value["archive_id"] is not None
                        or not data.get("delivery_receipts", {}).get("stage_behavior_exports")
                    ):
                        raise DomainError("模型尚未取得服务器四文件暂存回执。", "DELIVERY_INCOMPLETE")
                else:
                    from .delivery import ready_run_archive

                    ready = ready_run_archive(self.run_id)
                    if not ready or value["status"] != "ready" or value["archive_id"] != ready["id"]:
                        raise DomainError("模型所报整包未与服务器实际回执对应。", "DELIVERY_INCOMPLETE")
                    data["delivery_archive"] = ready
                    ledger.update_run(self.run_id, delivery_archive=ready)
            elif stage == "identity_repair":
                proposal, assignments = validate_proposal(value, context, data["units"])
                if proposal["decision"] != "resolved":
                    raise DomainError("模拟身份未决，未进入行为阶段。", "IDENTITY_UNRESOLVED")
                data.update(
                    proposal=proposal,
                    assignments=assignments,
                    identity_context=context,
                    repair_source=source,
                    review_input={
                        "proposal_sha256": digest(proposal),
                        "mapping": [
                            {k: v for k, v in s.items() if k != "reason"} for s in proposal["segments"]
                        ],
                        "program_validation": {
                            "complete_observation_coverage": True,
                            "same_frame_unique_local_ids": True,
                            "duplicate_references_valid": True,
                        },
                    },
                )
            elif stage == "identity_review":
                review = review_binding(value, context, digest(data["proposal"]))
                if review["decision"] != "accepted":
                    raise DomainError("独立复核未接受提案，行为阶段未执行。", "IDENTITY_UNRESOLVED")
                data.update(review=review, review_source=source)
            elif stage == "behavior_detect":
                if self.plan.get("evidence_mode") == "whole_video_v1":
                    understanding = value["video_understanding"]
                    duration = len(corrected) / self.plan["fps"]
                    if any(
                        not 0 <= r["start_seconds"] < r["end_seconds"] <= duration + 1e-6
                        for r in understanding["temporal_observations"]
                    ):
                        raise DomainError("视频理解摘要的时间范围越界。", "MODEL_GROUNDING_INVALID")
                    ledger.update_run(
                        self.run_id,
                        **(
                            {}
                            if shared
                            else {
                                "video_understanding": {
                                    **understanding,
                                    "source": source,
                                    "status": "model_proposed_unreviewed",
                                    "coverage_claim": "adaptive_sampling_not_framewise_exhaustive",
                                }
                            }
                        ),
                    )
                events, coverage = validate_behavior(
                    value, context, data.get("binding"), self.plan, data["chunk"], corrected
                )
                if value["decision"] == "identity_issue":
                    data["pending_evidence"] = {"identity_issue": True}
                    result["evidence_pending"] = True
                elif value["decision"] != "resolved":
                    raise DomainError("行为证据未决。", "BEHAVIOR_UNRESOLVED")
                for event in events:
                    if not event.get("candidate_id"):
                        event["candidate_id"] = uid()
                if completion_driven(self.plan):
                    result["model_pending"] = accept_discovery_page(
                        data,
                        value,
                        events,
                        coverage,
                        source,
                        duration=len(corrected) / self.plan["fps"],
                        fps=self.plan["fps"],
                        category_count_policy=self.plan.get("category_count_policy"),
                    )
                    events, coverage = data["events"], data["coverage"]
                local = []
                for event in events:
                    item = dict(event["local_observation"])
                    if not self.raw_ids:
                        item["local_mouse_ids"] = item.pop("visual_track_ids")
                        item.pop("participants_complete")
                    item.pop("duration_rule_status", None)
                    local.append({"candidate_id": event["candidate_id"], "event": item})
                data.update(
                    events=events,
                    coverage=coverage,
                    local_candidates=local,
                    detect_source=source,
                    detect_history=[*copy.deepcopy(payload["contents"]), *model_history(body)],
                )
            else:
                if value["decision"] == "identity_issue":
                    data["pending_evidence"] = {"identity_issue": True}
                    result["evidence_pending"] = True
                elif value["decision"] != "resolved":
                    raise DomainError("精查证据未决。", "BEHAVIOR_UNRESOLVED")
                else:
                    from . import participant_grounding

                    current_candidates = (
                        [
                            e
                            for e in data["events"]
                            if e["candidate_id"] in {c["candidate_id"] for c in refinement_page(data)}
                        ]
                        if completion_driven(self.plan)
                        else data["events"]
                    )
                    attempt_key = f"refine_repair_attempts_{node}"
                    attempts = data.get(attempt_key, 0)
                    fallback_pending = attempts >= 2 if participant_grounding.enabled(self.plan) else False
                    try:
                        refine_output = validate_refine(
                            value,
                            context,
                            data.get("binding"),
                            current_candidates,
                            data["coverage"],
                            self.plan,
                            data["chunk"],
                            corrected,
                            fallback_invalid_to_pending=fallback_pending,
                        )
                        data.pop(attempt_key, None)
                    except DomainError as err:
                        if (
                            participant_grounding.enabled(self.plan)
                            and err.code == "MODEL_GROUNDING_INVALID"
                            and attempts < 2
                        ):
                            data[attempt_key] = attempts + 1
                            feedback_content = {
                                "role": "user",
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "validation_feedback": {
                                                    "stage": "event_refine",
                                                    "error": err.message,
                                                    "error_code": err.code,
                                                    "instruction": "请根据错误提示，调用 read_tracks 或 read_tracks_at_times 真实查证轨迹后如实修正候选参与者ID或标记为 unresolved。保留已有上下文与原候选结构，禁止猜测。",
                                                }
                                            },
                                            ensure_ascii=False,
                                        )
                                    }
                                ],
                            }
                            continuation_payload = copy.deepcopy(payload)
                            continuation_payload["contents"] = [
                                *copy.deepcopy(payload["contents"]),
                                *model_history(body),
                                feedback_content,
                            ]
                            data.setdefault("continuations", {})[node] = {
                                "payload": continuation_payload,
                                "context": context,
                            }
                            result["model_pending"] = True
                            result["turn"] = state.get("turn", 0) + 1
                            result["scope_ref"] = save_scope(state, data)
                            return result
                        raise

                    events, coverage = refine_output[0], refine_output[1]
                    pending = refine_output[2] if len(refine_output) > 2 else []
                    if completion_driven(self.plan):
                        result["model_pending"] = accept_refinement_page(
                            data, value, events, source, pending=pending
                        )
                        data["refine_source"] = source
                    else:
                        if pending:
                            data.setdefault("pending_candidates", []).extend(pending)
                        data.update(events=events, coverage=coverage, refine_source=source)
            if completion_driven(self.plan):
                data["continuations"].pop(node, None)
                all_pending = data.get("pending_candidates", [])
                progress = {
                    "phase": stage,
                    "reviewed_until_seconds": data.get("discovery_cursor_seconds", 0),
                    "requested_seconds": len(data["tracks"]) / self.plan["fps"],
                    "discovery_pages": len(data.get("discovery_pages", [])),
                    "discovery_complete": data.get("discovery_complete", False),
                    "candidate_count": len(data.get("local_candidates", [])),
                    "refined_count": data.get("refine_offset", 0),
                    "qualified_count": len(data.get("refine_kept", data.get("events", []))),
                    "pending_count": len(all_pending),
                    "unresolved_ranges": [
                        {
                            "start_seconds": p["progress"]["start_seconds"],
                            "end_seconds": p["progress"]["end_seconds"],
                            "behaviors": [
                                c["behavior_id"]
                                for c in p["coverage"]
                                if c["decision"] in {"unresolved", "needs_evidence"}
                            ],
                        }
                        for p in data.get("discovery_pages", [])
                        if any(c["decision"] in {"unresolved", "needs_evidence"} for c in p["coverage"])
                    ],
                    "coverage_claim": "model_reported_review_progress_not_exhaustive_framewise_validation",
                }
                if data.get("total_detected_count_per_category") is not None:
                    progress["total_detected_count_per_category"] = data["total_detected_count_per_category"]
                data["analysis_progress"] = progress
                facts = memory_read(self.run_id, data["chunk"]["index"])["facts"]
                facts.update(
                    stage=stage,
                    analysis_progress=progress,
                    events=[
                        {
                            k: e[k]
                            for k in (
                                "candidate_id",
                                "behavior_id",
                                "start_seconds",
                                "end_seconds",
                                "visual_track_ids",
                            )
                        }
                        for e in data["events"][-20:]
                    ],
                )
                memory_write(self.run_id, data["chunk"]["index"], facts)
                ledger.update_run(
                    self.run_id,
                    analysis_progress=progress,
                    pending_candidates=all_pending,
                    pending_count=len(all_pending),
                    qualified_count=len(data.get("refine_kept", data.get("events", []))),
                )
            result.update(turn=state.get("turn", 0) + 1 if result["model_pending"] else 0, tool_count=0)
            if shared:
                if stage == "context_compress":
                    result["turn"] = state.get("turn", 0) + 1
                else:
                    data["shared_history"] = [*copy.deepcopy(payload["contents"]), *model_history(body)]
            with connect() as db:
                row = db.execute("SELECT record FROM graph_calls WHERE id=?", (source["call_id"],)).fetchone()
                record = json.loads(row[0])
                record["coverage"] = data.get("coverage", [])
                db.execute(
                    "UPDATE graph_calls SET state='validated',record=? WHERE id=?",
                    (encode(record), source["call_id"]),
                )
        result["scope_ref"] = save_scope(state, data)
        return result

    def tools(self, state):
        data = read_scope(state)
        pending = data["pending_tools"]
        responses, change = [], None
        for call in pending["calls"]:
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("name"), str)
                or not isinstance(call.get("args"), dict)
            ):
                raise DomainError("工具调用格式无效。", "TOOL_ARGUMENT_INVALID")
            value, request = invoke(
                call["name"],
                call["args"],
                snapshot=self.snapshot,
                chunk=data["chunk"],
                tracks=data["tracks"],
                attempt_id=pending["source"]["call_id"],
                evidence_round=state.get("evidence_round", 0),
                stage=pending["context"]["current_stage"],
                export_action=lambda: self.stage_exports(state),
            )
            if request and change:
                raise DomainError("同一响应只允许一个补证申请。", "TOOL_EVIDENCE_LIMIT")
            change = request or change
            responses.append(function_response(call, value))
            if call["name"] == "report_run_failure" and value.get("status") == "model_stopped":
                data["model_failure_report"] = {"diagnosis": value["diagnosis"], "source": pending["source"]}
                ledger.update_run(self.run_id, model_failure_report=data["model_failure_report"])
            if not value.get("error") and call["name"] in {
                "stage_behavior_exports",
                "audit_run_exports",
                "finalize_run_archive",
            }:
                data.setdefault("delivery_receipts", {})[call["name"]] = value
        payload = copy.deepcopy(pending["payload"])
        payload["contents"] += [
            *pending.get("native_contents", [pending["content"]]),
            {"role": "user", "parts": responses},
        ]
        if not video_context.enabled(self.plan):
            check_context_size(payload, self.plan)
        data["continuations"][state["caller"]] = {"payload": payload, "context": pending["context"]}
        if change:
            data["pending_evidence"] = change
        return {
            **state,
            "scope_ref": save_scope(state, data),
            "turn": state.get("turn", 0) + 1,
            "tool_count": state.get("tool_count", 0) + len(responses),
            "tool_pending": False,
            "evidence_pending": bool(change),
            "agent_stopped": bool(data.get("model_failure_report")),
        }

    def refresh(self, state):
        data = read_scope(state)
        request = data["pending_evidence"]
        round_no = state.get("evidence_round", 0) + 1
        if round_no > self.plan["workflow"]["limits"]["evidence_rounds"]:
            raise DomainError("补证及身份回退达到上限。", "BEHAVIOR_UNRESOLVED")
        checkpoint(
            self.run_id,
            data["chunk"]["index"],
            "behavior_guard" if self.raw_ids else "identity_guard",
            "invalidated",
            {"reason": request},
        )
        if not request.get("identity_issue"):
            chunk = {
                **data["chunk"],
                "start_frame": data["chunk"]["start_frame"] + request["start_frame"],
                "end_frame": data["chunk"]["start_frame"] + request["end_frame"],
            }
            extra = self.evidence(chunk, f"scope-{state['scope_index']}-round-{round_no}")["evidence"]
            extra.update(
                primary_video_frame_offset=request["start_frame"],
                view="synthetic_full_frame_temporal_detail"
                if self.snapshot["execution_mode"] == "offline_fixture"
                else "full_frame_visual_ids_temporal_detail",
            )
            data["evidences"].append(extra)
        for key in [
            "binding",
            "proposal",
            "review",
            "assignments",
            "review_input",
            "detect_history",
            "local_candidates",
            "pending_tools",
            "pending_evidence",
        ]:
            data.pop(key, None)
        data.update(events=[], coverage=[], continuations={})
        memory_write(
            self.run_id,
            data["chunk"]["index"],
            {
                "run_id": self.run_id,
                "stage": "behavior_detect" if self.raw_ids else "identity_repair",
                "identity": None,
                "events": [],
                "notice": NOTICE,
            },
        )
        return {
            **state,
            "scope_ref": save_scope(state, data),
            "evidence_round": round_no,
            "turn": 0,
            "tool_count": 0,
            "tool_pending": False,
            "evidence_pending": False,
        }

    def commit(self, state):
        data = read_scope(state)
        with connect() as db:
            previous = db.execute(
                "SELECT content FROM harness_identities WHERE run_id=? AND chunk_no=? AND json_extract(content,'$.proposal_sha256')=? AND json_extract(content,'$.evidence_revision')=? ORDER BY revision DESC LIMIT 1",
                (
                    self.run_id,
                    data["chunk"]["index"],
                    digest(data["proposal"]),
                    data["identity_context"]["evidence_revision"],
                ),
            ).fetchone()
        binding = (
            json.loads(previous[0])
            if previous
            else identity_commit(
                self.snapshot,
                data["chunk"],
                data["identity_context"],
                data["proposal"],
                data["assignments"],
                data["review"],
                [data["repair_source"], data["review_source"]],
            )
        )
        data["binding"] = binding
        checkpoint(
            self.run_id,
            data["chunk"]["index"],
            "identity_commit",
            "committed",
            {"identity_revision": binding["id"], "evidence_revision": binding["evidence_revision"]},
        )
        memory_write(
            self.run_id,
            data["chunk"]["index"],
            {
                "run_id": self.run_id,
                "stage": "behavior_detect",
                "identity": {**compact_identity(binding), "segments": data["proposal"]["segments"]},
                "events": [],
                "notice": NOTICE,
            },
        )
        return {**state, "scope_ref": save_scope(state, data)}

    def export(self, state):
        data = read_scope(state)
        if completion_driven(self.plan) and (
            not data.get("discovery_complete")
            or data.get("refine_offset", 0) != len(data.get("local_candidates", []))
        ):
            raise DomainError("检索或候选精查尚未完成，未将部分结果发布为完整输出。", "ANALYSIS_INCOMPLETE")
        pending = data.get("pending_candidates", [])
        ledger.update_run(
            self.run_id,
            pending_candidates=pending,
            pending_count=len(pending),
            qualified_count=len(data.get("events", [])),
            **({"result_status": "partial_with_pending"} if pending else {}),
        )
        if data["events"]:
            if not self.raw_ids:
                verify_current_identity(data["binding"])
            for event in data["events"]:
                event["sources"] = [
                    {
                        **event.get("refine_source", data.get("refine_source", {})),
                        "chunk": data["chunk"],
                        "local_candidate": event.get("local_observation", {}),
                        "detect_request": event.get("discovery_source", data.get("detect_source", {})),
                        **({"identity_revision": data["binding"]["id"]} if not self.raw_ids else {}),
                        "workflow_version": self.snapshot["workflow_version"],
                        **(
                            {
                                "initial_video_context": data.get("initial_video_context"),
                                "context_summary_sources": [
                                    s["source"] for s in data.get("context_summaries", [])
                                ],
                            }
                            if video_context.enabled(self.plan)
                            else {}
                        ),
                    }
                ]
            # An interrupted export is reconciled from its immutable receipts first.
            if ledger.has_receipts(self.run_id):
                from .conversation_recovery import recover

                ledger.update_run(self.run_id, state="interrupted")
                recover(self.snapshot["conversation_id"], self.run_id)
                ledger.update_run(self.run_id, state="running")
            ledger.publish_candidates(
                self.snapshot, data["events"], source_media_cache=self.source_media_cache
            )
        return dict(state)

    def stage_exports(self, state):
        self.export(state)
        data = read_scope(state)
        return {
            "status": "staged",
            "candidate_count": len(data["events"]),
            "pending_count": len(data.get("pending_candidates", [])),
            "requires_review": True,
            "files_per_clip": 4,
            "storage": "server",
        }

    def audit_outputs(self, state):
        from .output_review import audit_scope

        data = read_scope(state)
        data["dataset_targets"] = audit_scope(self.snapshot, data)
        checkpoint(
            self.run_id,
            data["chunk"]["index"],
            "output_audit",
            "validated",
            {
                "outputs": [t["output_id"] for t in data["dataset_targets"]],
                "no_candidates": not data["events"],
            },
        )
        return {**state, "scope_ref": save_scope(state, data)}

    def review_outputs(self, state):
        from .output_review import review_set

        data = read_scope(state)
        if not data["dataset_targets"]:
            return dict(state)
        answer = interrupt(
            {
                "kind": "human_event_review",
                "message": "逐片核对视频、行为边界和角色；合成素材只能确认软件流程。",
                "graph_digest": self.snapshot["graph_digest"],
                "prompt_sha256": self.plan["system_prompts"]["sha256"],
                "chunk_no": data["chunk"]["index"],
                "events": data["dataset_targets"],
            }
        )
        self.check_answer(answer)
        record = review_set(answer.get("review_set_id"), self.run_id, data["chunk"]["index"])
        if {d["output_id"] for d in record["decisions"]} != {t["output_id"] for t in data["dataset_targets"]}:
            raise DomainError("人工决定没有完整对应本次输出。", "OUTPUT_REVIEW_REQUIRED")
        data["dataset_review_set_id"] = record["id"]
        return {**state, "scope_ref": save_scope(state, data)}

    def publish_dataset(self, state):
        from .output_review import publish_scope

        data = read_scope(state)
        results = publish_scope(self.snapshot, data)
        checkpoint(
            self.run_id,
            data["chunk"]["index"],
            "publish_training_dataset",
            "published",
            {"outputs": results, "training_ready": sum(r["training_ready"] for r in results)},
        )
        return dict(state)

    def finish(self, state):
        index = state["scope_index"] + 1
        covered = sum(
            (c["core_end"] - c["core_start"]) / self.plan["fps"] for c in self.plan["chunks"][:index]
        )
        ledger.update_run(self.run_id, coverage_seconds=covered)
        return {
            **state,
            "scope_index": index,
            "scope_ref": state["scope_ref"] if index < len(self.plan["chunks"]) else None,
            "evidence_round": 0,
            "turn": 0,
            "tool_count": 0,
        }


def drive(run_id, *, initial=False, provider=None):
    try:
        with compiled_run(run_id, provider) as (graph, runtime, config):
            current = graph.get_state(config)
            if initial:
                value = {
                    "run_id": run_id,
                    "scope_index": 0,
                    "evidence_round": 0,
                    "scope_ref": None,
                    "turn": 0,
                    "tool_count": 0,
                }
            elif any(task.interrupts for task in current.tasks):
                pending = [item for task in current.tasks for item in task.interrupts]
                if all(item.value.get("kind") == "batch_result" for item in pending):
                    from .batch_queue import resume_value

                    answer = resume_value(run_id, pending[0])
                    if answer is None:
                        ledger.update_run(run_id, state="awaiting_batch", phase_label="等待离线 Batch 回执")
                        return True
                    value = Command(resume=answer)
                else:
                    with connect() as db:
                        row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
                    confirmed = json.loads(row[0]).get("confirmed_interrupt_id")
                    if confirmed not in {item.id for item in pending}:
                        raise DomainError("尚未确认当前人工断点，未继续执行。", "GRAPH_CONFIRM_INVALID")
                    answer = {"confirm_offline": True, "graph_digest": runtime.snapshot["graph_digest"]}
                    if any(item.value.get("kind") == "human_event_review" for item in pending):
                        answer["review_set_id"] = json.loads(row[0]).get("dataset_review_set_id")
                    value = Command(resume=answer)
            else:
                value = None
            invoke_checkpointed(graph, value, config, runtime.plan)
            saved = graph.get_state(config)
            interruptions = [item for task in saved.tasks for item in task.interrupts]
            waiting = bool(interruptions)
            batch_waiting = waiting and all(
                item.value.get("kind") == "batch_result" for item in interruptions
            )
        with connect() as db:
            row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            run_rec = json.loads(row[0]) if row else {}
        has_pending = bool(run_rec.get("pending_candidates"))
        pending_count = (
            len(run_rec.get("pending_candidates", []))
            if isinstance(run_rec.get("pending_candidates"), list)
            else (1 if has_pending else 0)
        )
        ledger.update_run(
            run_id,
            state="awaiting_batch" if batch_waiting else "awaiting_confirmation" if waiting else "completed",
            phase_label="等待离线 Batch 回执"
            if batch_waiting
            else (
                f"等待页面确认（含 {pending_count} 个未决候选，仅离线）"
                if has_pending
                else "等待页面确认（仅离线）"
            )
            if waiting
            else (
                f"LangGraph离线流程完成，存在 {pending_count} 个未决候选需补充证据"
                if has_pending
                else "LangGraph离线流程完成，结果仅为合成夹具"
            ),
            result_status="partial_with_pending" if has_pending else "offline_fixture_only",
            actual_cloud_calls=0,
            provider_calls=0,
            execution_engine="langgraph",
            execution_mode="offline_fixture",
        )
    except Exception as exc:
        code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
        state = (
            "cancelled"
            if code == "RUN_CANCELLED"
            else "outcome_unknown"
            if code == "GRAPH_OUTCOME_UNKNOWN"
            else "budget_paused"
            if code == "RUN_CALL_LIMIT"
            else "failed"
        )
        ledger.update_run(
            run_id,
            state=state,
            phase_label="离线图已停止，没有调用云端",
            error_message=exc.message
            if isinstance(exc, DomainError)
            else "离线执行异常，保留检查点与本地回执。",
            error_type=code,
            provider_calls=0,
            actual_cloud_calls=0,
        )
        if ledger.has_receipts(run_id):
            snapshot = _snapshot(run_id)
            ledger.update_run(
                run_id,
                recovery_url=f"/conversations/{snapshot['conversation_id']}/runs/{run_id}/recover-artifacts",
            )
    return True


def trace(run_id):
    from .behavior_test import VERSION as TEST_VERSION, compiled_test, token_receipt

    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
        )
    real = snapshot.get("analysis_contract") == TEST_VERSION
    with compiled_test(run_id) if real else compiled_run(run_id) as (graph, runtime, config):
        state = graph.get_state(config)
        interrupts = [
            {"id": item.id, "value": item.value} for task in state.tasks for item in task.interrupts
        ]
        compiled = preview(
            runtime.snapshot["graph_config"],
            agent_repair=runtime.plan.get("agent_repair_policy") == "gemini_tools_v1",
            failure_handler=runtime.handle_failure
            if runtime.plan.get("agent_fault_policy") == "gemini_supervisor_v1"
            else None,
        )
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        from .conversation_store import recorded_provider_failure

        visible_failure = json.loads(row["record"]).get("provider_failure") or recorded_provider_failure(
            db, run_id
        )
        nodes = [
            dict(r)
            for r in db.execute(
                "SELECT node,scope,round,status,created_at FROM graph_steps WHERE run_id=? ORDER BY created_at,rowid",
                (run_id,),
            )
        ]
        calls = []
        for item in db.execute(
            "SELECT id,state,record FROM graph_calls WHERE run_id=? ORDER BY created_at,rowid", (run_id,)
        ):
            record = json.loads(item["record"])
            calls.append(
                {
                    "id": item["id"],
                    "state": item["state"],
                    **{k: record[k] for k in ["stage", "request_sha256", "rendered_system_sha256"]},
                    "response_sha256": record.get("response_sha256"),
                }
            )
    if row["state"] == "interrupted" and state.next and not interrupts:
        interrupts = [
            {
                "id": "resume_" + digest({"checkpoint": state.config, "next": list(state.next)})[:32],
                "value": {
                    "kind": "local_resume",
                    "message": "恢复已有检查点和回执，不重复完成的模拟操作。",
                    "graph_digest": runtime.snapshot["graph_digest"],
                    "prompt_sha256": runtime.plan["system_prompts"]["sha256"],
                },
            }
        ]
    return {
        "run_id": run_id,
        "state": row["state"],
        "graph_digest": runtime.snapshot["graph_digest"],
        "config_revision": runtime.snapshot["graph_config_revision"],
        "next": list(state.next),
        "interrupts": interrupts,
        "nodes": nodes,
        "node_labels": {
            **{n["id"]: n["label"] for n in runtime.snapshot["graph_config"]["nodes"]},
            **(
                {"__failure_diagnose": "Gemini故障诊断", "__failure_recover": "受限恢复或停止"}
                if runtime.plan.get("agent_fault_policy") == "gemini_supervisor_v1"
                else {}
            ),
        },
        **({"provider_failure": visible_failure} if visible_failure else {}),
        "model_calls": calls,
        "cloud_calls": json.loads(row["record"]).get("provider_calls", 0) if real else 0,
        "billed_usd": token_receipt(run_id)["estimated_cost_usd"] if real else 0,
        **({"token_usage": token_receipt(run_id)} if real else {}),
        **{
            k: v
            for k, v in json.loads(row["record"]).items()
            if k
            in {
                "video_understanding",
                "clip_overlap_audit",
                "initial_video_context",
                "context_compressions",
                "context_summary",
                "analysis_progress",
                "delivery_archive",
                "native_context_recovery",
                "provider_failure",
                "agent_diagnosis",
                "model_failure_report",
            }
        },
        "compiled": compiled,
    }
