"""Real SDK + StateGraph + FFmpeg, synthetic observations and mocked Google wire."""

import copy
import json
from pathlib import Path

import httpx
import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network, publish
from mouse_harness import analysis_worker, autonomous_agent, autonomous_agent_api
from mouse_harness.behavior_test import token_receipt
from mouse_harness.config import data_root
from mouse_harness.delivery import ready_run_archive
from mouse_harness.gcs_transport import prepare_config
from mouse_harness.graph_definition import defaults, four_stage_draft
from mouse_harness.interactions_provider import SdkInteractionProvider
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect, encode
from mouse_harness.video_context import draft


@pytest.fixture
def sdk_case(client, offline, monkeypatch, tmp_path, request):
    conv, fixture = offline
    report = client.post(
        f"/api/v1/projects/{conv['project_id']}/inputs",
        json={"paths": [f["path"] for f in fixture["input"]["files"]]},
    ).json()
    attached = client.post(f"/api/v1/conversations/{conv['id']}/attachments", json={"input_id": report["id"]})
    assert attached.status_code == 200, attached.text
    config = draft(four_stage_draft(defaults()))
    options = getattr(request, "param", None)
    if isinstance(options, dict) and options.get("metadata"):
        from mouse_harness.agent_faults import draft as fault_draft

        config = fault_draft(config)
    config["model_prompting"]["base_model"] = "gemini-3.8-flash"
    config["clip_overlap_policy"] = "same_behavior_shared_id_v1"
    config["participant_grounding_policy"] = None
    if getattr(request, "param", None) == "gate":
        after = next(n["id"] for n in config["nodes"] if n["type"] == "video_understand")
        edge = next(e for e in config["edges"] if e["source"] == after)
        target = edge["target"]
        edge["target"] = "user_gate"
        config["nodes"].append({"id": "user_gate", "type": "human_review", "label": "用户确认视频理解"})
        config["edges"].append({"source": "user_gate", "target": target, "condition": "always"})
    published = publish(client, config)
    options = getattr(request, "param", None)
    supervisor = options == "supervisor" or isinstance(options, dict) and options.get("supervisor")
    settings = prepare_config("fixture-project", tmp_path / "cloud.json")
    monkeypatch.setattr(autonomous_agent_api, "cloud_settings", lambda: copy.deepcopy(settings))
    if isinstance(options, dict) and options.get("legacy_tool_wire"):
        monkeypatch.setattr(autonomous_agent_api, "JSON_TOOL_PROTOCOL", "typed_tool_content_v1")
    preview = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/preview",
        json={
            "input_id": report["id"],
            "expected_config_revision": published["revision"],
            "budget_usd": options.get("budget_usd") if isinstance(options, dict) else None,
            **({"enable_gemini_supervisor": True} if supervisor else {}),
            **(
                {"enable_protocol_repair": True}
                if isinstance(options, dict) and options.get("protocol_repair")
                else {}
            ),
            **(
                {"thinking_level": options["thinking_level"]}
                if isinstance(options, dict) and "thinking_level" in options
                else {}
            ),
        },
    )
    assert preview.status_code == 200, preview.text
    preview = preview.json()
    if "participant_grounding_policy" in preview:
        assert preview["participant_grounding_policy"] == "grounded_participants_v1"
    confirm = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/confirm",
        json={
            "plan_id": preview["plan_id"],
            "preview_sha256": preview["preview_sha256"],
            "authorize_cloud": True,
            "request_id": "sdk-offline-confirm-123",
        },
    )
    assert confirm.status_code == 200, confirm.text
    run = confirm.json()["run"]
    assert run["state"] == "queued"
    with connect() as db:
        snap = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
    assert snap["plan"]["participant_grounding_policy"] == "grounded_participants_v1"
    return conv, run


def simulated_google(fault=None, metadata_action=None):
    wires, responses = [], {}
    used = set()

    def handler(request):
        wire = json.loads(request.content) if request.content else None
        wires.append((request.method, request.url.path, wire))
        if request.url.path.endswith(":countTokens"):
            if fault in {"preflight", "restart_preflight"} and "preflight" not in used:
                used.add("preflight")
                raise httpx.ReadTimeout("synthetic count failure", request=request)
            return httpx.Response(200, json={"totalTokens": 1000})
        if request.method == "GET":
            if fault == "poll" and "poll" not in used:
                used.add("poll")
                raise httpx.ReadTimeout("synthetic GET failure", request=request)
            return httpx.Response(200, json=responses[request.url.path.rsplit("/", 1)[-1]])
        assert wire["model"] == "gemini-3.8-flash"
        with connect() as db:
            graph = db.execute("SELECT * FROM graph_calls ORDER BY rowid DESC LIMIT 1").fetchone()
            record = json.loads(graph["record"])
            paid = db.execute("SELECT * FROM harness_calls WHERE id=?", (record["paid_call_id"],)).fetchone()
            has_track_tool = bool(
                db.execute(
                    "SELECT id FROM harness_tools WHERE run_id=? AND state='completed' AND name IN ('read_tracks', 'read_tracks_at_times')",
                    (paid["run_id"],),
                ).fetchone()
            )
        assert json.loads(paid["record"])["dispatch_started"] is True and paid["reserved_usd"] > 0
        if record["stage"] == "fault_diagnose" and metadata_action:
            assert not wire["tools"] and "previous_interaction_id" not in wire
            assert all(c["type"] == "text" for step in wire["input"] for c in step["content"])
            return httpx.Response(
                200,
                json={
                    "id": "diagnosis-" + paid["id"],
                    "status": "completed",
                    "model": "gemini-3.8-flash",
                    "usage": {
                        "total_input_tokens": 100,
                        "total_output_tokens": 30,
                        "total_tool_use_tokens": 0,
                        "total_tokens": 130,
                    },
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "action": metadata_action,
                                            "diagnosis": "Gemini合成诊断：只读核验失败，按允许动作处理。",
                                        }
                                    ),
                                }
                            ],
                        }
                    ],
                },
            )
        if fault in {"unknown", "429", "400"} and fault not in used:
            used.add(fault)
            if fault == "unknown":
                raise httpx.ReadTimeout("synthetic unknown create", request=request)
            return httpx.Response(
                int(fault),
                json={"error": {"message": "synthetic known rejection"}},
                headers={"Retry-After": "120"},
            )
        has_track_reply = any(
            p.get("functionResponse", {}).get("name") in ("read_tracks", "read_tracks_at_times")
            or "frames" in p.get("functionResponse", {}).get("response", {})
            for c in record["payload"]["contents"]
            for p in c.get("parts", [])
            if "functionResponse" in p
        )
        if record["stage"] == "event_refine" and not (has_track_tool or has_track_reply):
            events = [
                item["event"]
                for item in record.get("context", {}).get("event_review_context_json", [])
                if isinstance(item, dict) and "event" in item
            ]
            query_times = sorted(
                {
                    round((ev.get("start_seconds", 0.0) + ev.get("end_seconds", 0.0)) / 2.0, 2)
                    for ev in events
                    if isinstance(ev, dict) and "start_seconds" in ev and "end_seconds" in ev
                }
            ) or [1.0, 2.0]
            parts = [
                {
                    "functionCall": {
                        "id": "gemini-proof-query",
                        "name": "read_tracks_at_times",
                        "args": {"times_seconds": query_times},
                    }
                }
            ]
        else:
            body = OfflineProvider().generate(record["payload"])
            parts = body["candidates"][0]["content"]["parts"]
            if fault == "partial" and record["stage"] == "event_refine":
                from mouse_harness.workflow_prompts import digest

                val = json.loads(parts[0]["text"])
                if val.get("refinements"):
                    val["refinements"][0]["decision"] = "unresolved"
                    val["refinements"][0]["event"] = None
                    if "crop_start_seconds" in val["refinements"][0]:
                        val["refinements"][0]["crop_start_seconds"] = None
                    if "crop_end_seconds" in val["refinements"][0]:
                        val["refinements"][0]["crop_end_seconds"] = None
                    val["refinements"][0]["notes"] = "unidentifiable"
                    parts[0]["text"] = encode(val)
                    parts[0]["thoughtSignature"] = "offline-fixture-" + digest(val)[:16]
        replies = [
            p["functionResponse"]["response"]
            for c in record["payload"]["contents"]
            for p in c["parts"]
            if "functionResponse" in p
        ]
        if fault in {"file_retry", "model_stop"} and replies and replies[-1].get("error"):
            function = "report_run_failure" if fault == "model_stop" else "stage_behavior_exports"
            args = (
                {"message": "Gemini诊断：服务器权限错误，受限工具无法修复，需要用户处理。"}
                if fault == "model_stop"
                else {}
            )
            parts = [{"functionCall": {"id": "gemini-file-repair", "name": function, "args": args}}]
        if fault == "audit_retry" and record["context"].get("output_audit_failure") and fault not in used:
            used.add(fault)
            parts = [
                {"functionCall": {"id": "gemini-audit-repair", "name": "stage_behavior_exports", "args": {}}}
            ]
        steps = []
        for part in parts:
            if "functionCall" in part:
                fc = part["functionCall"]
                steps.append(
                    {"type": "function_call", "id": fc["id"], "name": fc["name"], "arguments": fc["args"]}
                )
            elif "text" in part and not part.get("thought"):
                text = part["text"]
                if fault == "json" and "json" not in used:
                    used.add("json")
                    text = "{invalid JSON"
                steps.append({"type": "model_output", "content": [{"type": "text", "text": text}]})
        identifier = "interaction-" + paid["id"]
        if fault in {"full_history", "completed_tool_history"}:
            for i, step in enumerate(steps):
                if step["type"] == "function_call":
                    step["id"] = identifier + "-call-" + str(i)
        result = {
            "id": identifier,
            "status": "requires_action" if any(s["type"] == "function_call" for s in steps) else "completed",
            "model": "gemini-3.8-flash",
            "steps": steps,
            "usage": {
                "total_input_tokens": 1000,
                "total_output_tokens": 100,
                "total_thought_tokens": 5,
                "total_tool_use_tokens": 20,
                "total_cached_tokens": 800,
                "total_tokens": 1125,
                "initial_input_tokens": 1000,
                "future_usage_field": {"preserve": True},
            },
        }
        if fault == "continuation":
            result.update(status="requires_continuation", continuation_token="opaque-server-token")
        if fault == "model_mismatch":
            result["model"] = "gemini-4-argon"
        if fault in {"full_history", "completed_tool_history"}:
            previous = responses.get(wire.get("previous_interaction_id"), {})
            result["steps"] = copy.deepcopy(previous.get("steps", [])) + copy.deepcopy(wire["input"]) + steps
            if fault == "completed_tool_history" and any(s["type"] == "function_call" for s in steps):
                result["steps"] += [
                    {"type": "user_input", "content": []},
                    {"type": "processing_call", "id": identifier + "-video", "signature": "opaque"},
                    {"type": "processing_result", "call_id": identifier + "-video", "signature": "opaque"},
                ]
            responses[identifier] = result
            return httpx.Response(200, json={"id": identifier, "status": "in_progress"})
        if fault == "poll" and "poll" not in used:
            responses[identifier] = result
            return httpx.Response(200, json={"id": identifier, "status": "in_progress"})
        return httpx.Response(200, json=result)

    class Provider(SdkInteractionProvider):
        def __init__(self, settings, *, profile):
            super().__init__(
                settings,
                profile=profile,
                token_getter=lambda _: "offline-token",
                http_transport=httpx.MockTransport(handler),
                poll_interval=0,
            )

        def upload_whole(self, path, run_id, attempt_id, before_dispatch):
            assert Path(path).is_file()
            uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
            before_dispatch(uri)
            return uri

    return Provider, wires


def latest(run_id):
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        calls = db.execute(
            "SELECT * FROM harness_calls WHERE run_id=? ORDER BY ordinal", (run_id,)
        ).fetchall()
    return row, calls


@pytest.mark.parametrize("history_mode", ["full_history", "completed_tool_history"])
def test_sdk_polled_full_history_exports_once_without_replaying_answered_tools(
    client, sdk_case, history_mode
):
    _, run = sdk_case
    provider, wires = simulated_google(history_mode)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert len(paid) == 9
    returns = [
        s["call_id"]
        for method, path, wire in wires
        if method == "POST" and path.endswith("/interactions")
        for s in wire["input"]
        if s["type"] == "function_result"
    ]
    assert returns and len(returns) == len(set(returns))
    assert ready_run_archive(run["id"])["sample_count"] == 8


def test_sdk_reuses_verified_cloud_input_without_upload_or_new_evidence_copy(client, sdk_case):
    conv, original = sdk_case
    provider, _ = simulated_google()
    assert analysis_worker.process_one(provider_factory=provider)
    old, calls = latest(original["id"])
    assert old["state"] == "awaiting_confirmation"
    uploaded = next(c for c in calls if c["stage"] == "evidence_upload")
    uri = json.loads(uploaded["record"])["file_uri"]
    with connect() as db:
        snap = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (original["id"],)).fetchone()[0]
        )
    shown = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/preview",
        json={
            "input_id": snap["plan"]["input_id"],
            "expected_config_revision": snap["graph_config_revision"],
            "reuse_upload_call_id": uploaded["id"],
        },
    )
    assert shown.status_code == 200, shown.text
    shown = shown.json()
    assert shown["reused_cloud_video"]["uri"] == uri and shown["provider_called"] is False
    result = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/confirm",
        json={
            "plan_id": shown["plan_id"],
            "preview_sha256": shown["preview_sha256"],
            "authorize_cloud": True,
            "request_id": "sdk-confirm-reuse-existing-123",
        },
    )
    assert result.status_code == 200, result.text
    run_id = result.json()["run"]["id"]
    new_provider, wires = simulated_google()
    verified = []

    class ReusingProvider(new_provider):
        def upload_whole(self, *args):
            raise AssertionError("Reused cloud evidence must not upload")

        def verify_existing_upload(self, path, source_uri):
            assert Path(path).is_file() and source_uri == uri
            verified.append(source_uri)
            return {"uri": source_uri, "generation": "1"}

    assert analysis_worker.process_one(provider_factory=ReusingProvider)
    row, new_calls = latest(run_id)
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    reuse = next(c for c in new_calls if c["stage"] == "evidence_reuse")
    record = json.loads(reuse["record"])
    assert record["file_uri"] == uri and record["new_upload_dispatched"] is False
    assert verified == [uri]
    assert not any(c["stage"] == "evidence_upload" for c in new_calls)
    assert uri in json.dumps(wires) and ready_run_archive(run_id)["sample_count"] == 8
    new_snap = json.loads(row["snapshot"])
    assert new_snap["prepared_evidence"]["tracks_format"] == "evidence_receipt_v1"
    assert new_snap["prepared_evidence"]["tracks_file"].endswith("evidence-receipt.json")
    assert latest(original["id"])[0]["snapshot"] == old["snapshot"]


def test_sdk_reuse_rejects_mismatched_upload_source_before_queue(client, sdk_case):
    conv, original = sdk_case
    provider, _ = simulated_google()
    assert analysis_worker.process_one(provider_factory=provider)
    old, calls = latest(original["id"])
    uploaded = next(c for c in calls if c["stage"] == "evidence_upload")
    snap = json.loads(old["snapshot"])
    snap["plan"]["input_hashes"] = [{"sha256": "0" * 64}]
    with connect() as db:
        db.execute("UPDATE analysis_runs SET snapshot=? WHERE id=?", (encode(snap), original["id"]))
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/preview",
        json={
            "input_id": snap["plan"]["input_id"],
            "expected_config_revision": snap["graph_config_revision"],
            "reuse_upload_call_id": uploaded["id"],
        },
    )
    assert response.status_code == 409 and response.json()["error_code"] == "EVIDENCE_REUSE_INVALID"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM analysis_runs").fetchone()[0] == 1


@pytest.mark.parametrize("sdk_case", [{"thinking_level": "HIGH"}], indirect=True)
def test_highest_thinking_reaches_every_real_sdk_create(client, sdk_case):
    _, run = sdk_case
    provider, wires = simulated_google()
    assert analysis_worker.process_one(provider_factory=provider)
    row, _ = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    assert json.loads(row["snapshot"])["plan"]["thinking_level"] == "HIGH"
    posts = [w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]
    assert len(posts) == 9
    assert all(w[2]["generation_config"]["thinking_level"] == "high" for w in posts)
    assert ready_run_archive(run["id"])["output_layout"] == "behavior_clip_folders_v1"


@pytest.mark.parametrize("fault", [None, "json", "preflight", "restart_preflight", "poll"])
def test_page_confirm_worker_sdk_tools_archive_and_human_stop(client, sdk_case, fault):
    _, run = sdk_case
    provider, wires = simulated_google(fault)
    assert analysis_worker.process_one(provider_factory=provider)
    row, _ = latest(run["id"])
    if fault == "restart_preflight":
        with connect() as db:
            db.execute("UPDATE analysis_runs SET state='running' WHERE id=?", (run["id"],))
            db.execute("UPDATE graph_calls SET state='started' WHERE run_id=?", (run["id"],))
        analysis_worker.recover_interrupted()
        row, _ = latest(run["id"])
        assert row["state"] == "interrupted"
    if fault in {"preflight", "restart_preflight", "poll"}:
        if fault != "restart_preflight":
            assert row["state"] == ("failed" if fault == "preflight" else "outcome_unknown")
        assert autonomous_agent.process_recoverable(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    ready = ready_run_archive(run["id"])
    assert ready["sample_count"] == 8 and ready["requires_review"] is True
    assert ready["output_layout"] == "behavior_clip_folders_v1"
    assert len(ready["behavior_counts"]) == 8 and sum(ready["behavior_counts"].values()) == 8
    with connect() as db:
        outputs = db.execute("SELECT id,draft FROM dataset_outputs WHERE run_id=?", (run["id"],)).fetchall()
    for output in outputs:
        folder = Path(json.loads(output["draft"])["path"])
        annotation = json.loads((folder / "annotation.json").read_text(encoding="utf-8"))
        assert folder == data_root() / "dataset_drafts" / run["id"] / annotation["behavior"] / output["id"]
        assert {p.name for p in folder.iterdir()} == {
            "annotation.json",
            "metadata.json",
            "tracks.json",
            "clip.mp4",
        }
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    posts = [w for w in wires if w[0] == "POST" and w[1].endswith("/interactions")]
    assert len(posts) == len(paid) == (10 if fault == "json" else 9)
    assert all(c["reserved_usd"] == 0 and c["cost_usd"] is not None for c in paid)
    assert sum(c["cost_usd"] for c in paid) == pytest.approx(row["cost_usd"])
    if fault == "poll":
        assert sum(w[0] == "GET" for w in wires) == 2
        assert json.loads(paid[0]["record"])["sdk_recovered_by_get"] is True
    if fault == "json":
        assert "validation_feedback" in json.dumps(posts[1][2]["input"])
        assert posts[1][2]["previous_interaction_id"]
    receipt = token_receipt(run["id"])
    assert receipt["calls"]
    assert all(c["raw_usage"]["future_usage_field"] == {"preserve": True} for c in receipt["calls"])
    with connect() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM dataset_outputs WHERE run_id=? AND publication IS NOT NULL",
                (run["id"],),
            ).fetchone()[0]
            == 0
        )
    assert not autonomous_agent.process_recoverable(provider_factory=provider)
    assert not analysis_worker.process_one(provider_factory=provider)


@pytest.mark.parametrize("fault", ["unknown", "400", "429", "continuation", "model_mismatch"])
def test_unknown_or_bad_request_stops_and_429_obeys_cooldown(client, sdk_case, fault):
    _, run = sdk_case
    provider, wires = simulated_google(fault)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == ("outcome_unknown" if fault in {"unknown", "model_mismatch"} else "failed")
    before = len(wires)
    assert not autonomous_agent.process_recoverable(provider_factory=provider)
    assert len(wires) == before
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert len(paid) == 1
    assert (paid[0]["cost_usd"] is None) == (fault in {"unknown", "model_mismatch"})
    if fault == "model_mismatch":
        assert json.loads(row["record"])["error_type"] == "PROVIDER_MODEL_MISMATCH"
    if fault == "continuation":
        assert json.loads(row["record"])["error_type"] == "SDK_INTERACTION_FAILED"
    if fault == "429":
        # Simulate elapsed cooldown in the isolated ledger; no sleep or cloud call.
        with connect() as db:
            detail = json.loads(paid[0]["record"])
            detail["generation_finished_at"] = "2020-01-01T00:00:00+00:00"
            db.execute("UPDATE harness_calls SET record=? WHERE id=?", (encode(detail), paid[0]["id"]))
        assert autonomous_agent.process_recoverable(provider_factory=provider)
        row, calls = latest(run["id"])
        assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
        assert len([c for c in calls if json.loads(c["record"]).get("dispatch_started")]) == 10
    else:
        assert not list((data_root() / "run_archives" / run["id"]).glob("*.zip"))


@pytest.mark.parametrize("sdk_case", ["gate"], indirect=True)
def test_user_workflow_gate_confirms_on_page_then_sdk_continues_to_event_review(client, sdk_case):
    conv, run = sdk_case
    provider, wires = simulated_google()
    assert analysis_worker.process_one(provider_factory=provider)
    row, _ = latest(run["id"])
    assert row["state"] == "awaiting_confirmation"
    assert json.loads(row["record"])["result_status"] == "awaiting_workflow_gate"
    trace = client.get(f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/graph").json()
    assert trace["interrupts"][0]["value"]["kind"] == "human_review"
    endpoint = f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/autonomous-agent/continue-gate"
    confirmation = {
        "graph_digest": trace["graph_digest"],
        "interrupt_id": trace["interrupts"][0]["id"],
        "confirm_gate": True,
    }
    prior = len(wires)
    response = client.post(endpoint, json=confirmation)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "queued" and len(wires) == prior
    assert client.post(endpoint, json=confirmation).json()["id"] == run["id"]
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    assert json.loads(row["record"])["result_status"] == "awaiting_human_review"
    assert ready_run_archive(run["id"])["sample_count"] == 8
    assert len([c for c in calls if json.loads(c["record"]).get("dispatch_started")]) == 9
    response = client.post(endpoint, json=confirmation)
    assert response.status_code == 409 and response.json()["error_code"] == "OUTPUT_REVIEW_REQUIRED"


@pytest.mark.parametrize("fault", ["file_retry", "audit_retry", "model_stop"])
def test_gemini_controls_file_retry_audit_feedback_or_explicit_stop(client, sdk_case, monkeypatch, fault):
    from mouse_harness import graph_runtime, output_review

    _, run = sdk_case
    provider, wires = simulated_google(fault)
    if fault == "audit_retry":
        original, failures = output_review.audit_scope, []

        def audit(*args, **kwargs):
            if not failures:
                failures.append(True)
                raise OSError("synthetic transient audit read failure")
            return original(*args, **kwargs)

        monkeypatch.setattr(output_review, "audit_scope", audit)
    else:
        original, failures = graph_runtime.Runtime.stage_exports, []

        def stage(self, state):
            if not failures or fault == "model_stop":
                failures.append(True)
                raise PermissionError("synthetic write failure; no external action")
            return original(self, state)

        monkeypatch.setattr(graph_runtime.Runtime, "stage_exports", stage)
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    record = json.loads(row["record"])
    with connect() as db:
        tools = [
            dict(r)
            for r in db.execute(
                "SELECT name,state,result FROM harness_tools WHERE run_id=? ORDER BY rowid", (run["id"],)
            )
        ]
    if fault == "model_stop":
        assert row["state"] == "failed" and record["result_status"] == "stopped_by_gemini"
        assert "Gemini诊断" in record["model_failure_report"]["diagnosis"]
        assert tools[-1]["name"] == "report_run_failure" and tools[-1]["state"] == "completed"
        assert not list((data_root() / "run_archives" / run["id"]).glob("*.zip"))
    else:
        assert row["state"] == "awaiting_confirmation", record
        assert ready_run_archive(run["id"])["sample_count"] == 8
        assert len([t for t in tools if t["name"] == "stage_behavior_exports"]) == 2
        if fault == "file_retry":
            assert tools[0]["state"] == "blocked"
            assert json.loads(tools[0]["result"])["error"] == "TOOL_FILE_OPERATION_FAILED"
        else:
            assert any("output_audit_failure" in json.dumps(w[2]) for w in wires if w[0] == "POST")
    assert all(c["cost_usd"] is not None for c in calls if json.loads(c["record"]).get("dispatch_started"))
    assert not autonomous_agent.process_recoverable(provider_factory=provider)


def test_sdk_live_run_partial_with_pending_exports_seven_and_records_pending(client, sdk_case):
    _, run = sdk_case
    provider, wires = simulated_google("partial")
    assert analysis_worker.process_one(provider_factory=provider)
    row, calls = latest(run["id"])
    assert row["state"] == "awaiting_confirmation", json.loads(row["record"])
    record = json.loads(row["record"])
    assert record["result_status"] == "partial_with_pending"
    ready = ready_run_archive(run["id"])
    assert ready["sample_count"] == 7
    assert ready["pending_count"] == 1
    assert ready["archive_status"] == "partial"
    paid = [c for c in calls if json.loads(c["record"]).get("dispatch_started")]
    assert len(paid) == 9
