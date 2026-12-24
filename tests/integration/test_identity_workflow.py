"""Actual media export and staged protocol fixtures; never a real provider call."""

import copy
import json
import zipfile
from pathlib import Path

import pytest

from test_clip_export import material as material, media_tools as media_tools

from mouse_harness import analysis_worker
from mouse_harness.config import data_root
from mouse_harness.gcs_transport import TransportError, prepare_config
from mouse_harness.store import connect
from mouse_harness.store import encode


@pytest.fixture
def staged(client, material):
    prepare_config("project-12345", data_root() / "cloud_storage.json")
    conv = client.post("/api/v1/conversations", json={}).json()
    report = client.post(
        f"/api/v1/projects/{conv['project_id']}/inputs",
        json={"paths": [str(material[k]) for k in ("video", "tracks", "metadata")]},
    ).json()
    client.post(f"/api/v1/conversations/{conv['id']}/attachments", json={"input_id": report["id"]})
    result = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": "找理毛，前2秒，每段1秒", "request_id": "staged-message-123"},
    )
    assert result.status_code == 200, result.text
    return conv, result.json()["plans"][-1]


def start_staged(client, staged, budget=0.5):
    conv, plan = staged
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/runs",
        json={
            "plan_id": plan["id"],
            "request_id": "staged-analysis-123",
            "budget_usd": budget,
            "authorize_cloud": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


class StageProvider:
    mode = "test_transport"
    scenario = "normal"
    requests = []
    uploaded = 0

    def __init__(self, settings, *, profile=None):
        self.settings, self.profile = settings, profile
        self.tool_sent = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def upload(self, path, run_id, attempt_id, before):
        uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
        assert path.is_file()
        before(uri)
        type(self).uploaded += 1
        return uri

    def count(self, payload, **kwargs):
        return 1000

    @staticmethod
    def context(payload):
        for content in reversed(payload["contents"]):
            for part in reversed(content["parts"]):
                if "text" in part:
                    value = json.loads(part["text"])
                    if "application_context" in value:
                        return value["application_context"]
        raise AssertionError("no application context")

    def generate(self, payload):
        type(self).requests.append(copy.deepcopy(payload))
        ctx = self.context(payload)
        stage = ctx["current_stage"]
        if self.scenario == "unknown" and stage == "identity_review":
            raise TransportError("request_outcome_unknown_no_retry")
        if self.scenario == "evidence_unknown" and self.tool_sent and stage == "identity_repair":
            raise TransportError("request_outcome_unknown_no_retry")
        if (
            self.scenario in {"evidence", "evidence_unknown", "bad_tool"}
            and stage == "behavior_detect"
            and not self.tool_sent
        ):
            self.tool_sent = True
            name, args = (
                ("delete_file", {"path": "C:/forbidden"})
                if self.scenario == "bad_tool"
                else ("request_evidence", {"start_frame": 0, "end_frame": 6, "reason": "补充短片的时间细节"})
            )
            return self.body(
                parts=[
                    {
                        "functionCall": {"name": name, "args": args},
                        "thoughtSignature": "preserve-evidence-call",
                    }
                ]
            )
        if self.scenario == "tool" and stage == "behavior_detect" and not self.tool_sent:
            self.tool_sent = True
            return self.body(
                parts=[
                    {
                        "functionCall": {
                            "name": "read_task_memory",
                            "id": "fc-memory",
                            "args": {"section": "identity"},
                        },
                        "thoughtSignature": "opaque-signature",
                    },
                    {"nativeVideoContext": {"step_list": [{"opaque": 42}]}},
                ]
            )
        base = {k: ctx[k] for k in ("request_id", "evidence_revision", "evidence_ids")}
        if stage == "identity_repair":
            segments = []
            for unit in ctx["observation_units_json"]:
                a, b, raw = unit["start_frame"], unit["end_frame"], unit["visual_track_id"]
                split = (a + b) // 2
                for first, last, local in [
                    (a, split, raw + 10),
                    (split, b, {1: 12, 2: 11}.get(raw, raw + 10)),
                ]:
                    if first < last:
                        segments.append(
                            {
                                "unit_id": unit["unit_id"],
                                "start_frame": first,
                                "end_frame": last,
                                "local_mouse_id": local,
                                "status": "assigned",
                                "duplicate_of": None,
                                "reason": "软件测试中的片段内ID交换。",
                            }
                        )
            value = {**base, "decision": "resolved", "segments": segments, "notes": "合成协议夹具"}
        elif stage == "identity_review":
            value = {
                **base,
                "proposal_sha256": ctx["identity_review_context_json"]["proposal_sha256"],
                "decision": "unresolved" if self.scenario == "reject" else "accepted",
                "notes": "独立软件复核协议夹具",
            }
        elif stage == "behavior_detect":
            event = {
                "behavior_id": "Grooming",
                "start_seconds": 0.5,
                "end_seconds": 1.5,
                "onset_uncertainty": [0.4, 0.6],
                "offset_uncertainty": [1.4, 1.6],
                "local_mouse_ids": [11],
                "confidence": "low",
                "evidence_id": ctx["evidence_ids"][0],
                "visible_evidence_summary": "软件协议候选，不是动物行为结论。",
            }
            value = {
                **base,
                "identity_revision": ctx["identity_revision"],
                "decision": "resolved",
                "candidates": [event],
                "coverage": [{"behavior_id": "Grooming", "decision": "candidates", "notes": "软件协议夹具"}],
            }
        else:
            item = ctx["event_review_context_json"][0]
            value = {
                **base,
                "identity_revision": ctx["identity_revision"],
                "decision": "resolved",
                "refinements": [
                    {
                        "candidate_id": item["candidate_id"],
                        "decision": "kept",
                        "event": item["event"],
                        "crop_start_seconds": 1 / 3,
                        "crop_end_seconds": 5 / 3,
                        "notes": "保留原画面与前后文的软件夹具。",
                    }
                ],
            }
        body = self.body(value)
        if self.scenario == "two_events" and stage == "behavior_detect":
            second = {
                **value["candidates"][0],
                "start_seconds": 1.0,
                "end_seconds": 1.6,
                "onset_uncertainty": [0.9, 1.1],
                "offset_uncertainty": [1.5, 1.7],
            }
            value["candidates"].append(second)
            body = self.body(value)
        if self.scenario == "two_events" and stage == "event_refine":
            value["refinements"] = [
                {**value["refinements"][0], "candidate_id": item["candidate_id"], "event": item["event"]}
                for item in ctx["event_review_context_json"]
            ]
            body = self.body(value)
        if self.scenario == "overrun":
            body["usageMetadata"]["toolUsePromptTokenCount"] = 100000
        if self.scenario == "missing_usage" and stage == "identity_review":
            body.pop("usageMetadata")
        return body

    @staticmethod
    def body(value=None, *, parts=None):
        return {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": parts
                        or [
                            {
                                "text": json.dumps(value, ensure_ascii=False),
                                "thoughtSignature": "opaque-text-signature",
                            }
                        ],
                    },
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "toolUsePromptTokenCount": 20,
            },
        }


@pytest.fixture(autouse=True)
def reset_stage_provider():
    StageProvider.scenario, StageProvider.requests, StageProvider.uploaded = "normal", [], 0


def latest(client, staged):
    return client.get(f"/api/v1/conversations/{staged[0]['id']}").json()["runs"][-1]


def test_full_pipeline_real_media_remaps_within_track_and_separates_review(client, staged, material):
    before = {k: material[k].read_bytes() for k in ("video", "tracks", "metadata")}
    run = start_staged(client, staged)
    assert analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "completed", result
    assert result["provider_calls"] == 4 and len(result["artifacts"]) == 1
    assert result["identity_revisions"] == 1
    requests = StageProvider.requests
    assert [StageProvider.context(p)["current_stage"] for p in requests] == [
        "identity_repair",
        "identity_review",
        "behavior_detect",
        "event_refine",
    ]
    assert len(requests[1]["contents"]) == 1 and len(requests[2]["contents"]) == 1
    trace = client.get(f"/api/v1/conversations/{staged[0]['id']}/runs/{run['id']}/trace").json()
    assert len(trace["calls"]) == 4 and all(
        c["cost_usd"] > 0 and c["reserved_usd"] == 0 for c in trace["calls"]
    )
    assert trace["memories"][-1]["content"]["identity"]["status"] == "ai_reviewed_program_validated"
    response = json.loads(Path(trace["calls"][2]["record"]["response_file"]).read_text(encoding="utf-8"))
    assert requests[3]["contents"][1] == response["candidates"][0]["content"]
    guidance = staged[1]["behaviors"][0]["content"]["behavior_prompts"]
    system = requests[2]["systemInstruction"]["parts"][0]["text"]
    assert json.dumps(guidance["detect"], ensure_ascii=False)[1:-1] in system
    assert trace["calls"][2]["record"]["result"]["identity_revision"] == trace["identities"][0]["id"]
    with connect() as db:
        artifact = db.execute(
            "SELECT archive_path FROM conversation_artifacts WHERE run_id=?", (run["id"],)
        ).fetchone()[0]
    with zipfile.ZipFile(artifact) as z:
        assert set(z.namelist()) == {"clip.mp4", "tracks.json", "metadata.json", "annotation.json"}
        tracks, annotation, metadata = [
            json.loads(z.read(n)) for n in ("tracks.json", "annotation.json", "metadata.json")
        ]
    assert (
        annotation["mouse_ids"] == [11] and annotation["identity_semantics"] == "ai_reviewed_local_identity"
    )
    observed = [d for f in tracks for d in f["detections"] if d["track_id"] == 11]
    assert {d["visual_track_id"] for d in observed} == {1, 2}
    assert all(len(f["detections"]) == 3 for f in tracks)
    for frame in tracks:
        for detection in frame["detections"]:
            raw, source = detection["visual_track_id"], detection["source_frame"]
            assert detection["track_id"] == (raw + 10 if source < 6 else {1: 12, 2: 11, 3: 13}[raw])
    assert metadata["provenance"]["input_frame_range"] == {"start": 2, "end": 10, "convention": "half_open"}
    assert annotation["analysis_provenance"]["input_event_frame_range"] == {"start": 3, "end": 9}
    assert (
        metadata["consumer_profile"] == "harness_local_identity_v1"
        and metadata["review_status"] == "unreviewed"
    )
    assert all(material[k].read_bytes() == v for k, v in before.items())


@pytest.mark.parametrize(
    "scenario,state",
    [("reject", "completed"), ("unknown", "outcome_unknown"), ("missing_usage", "outcome_unknown")],
)
def test_review_failure_or_unknown_blocks_behavior_without_retry(client, staged, scenario, state):
    StageProvider.scenario = scenario
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == state, result
    assert result["provider_calls"] == 2 and not result["artifacts"] and result["identity_revisions"] == 0
    assert result["coverage_seconds"] == 0
    if state == "outcome_unknown":
        assert result["reserved_usd"] > 0
        conv = staged[0]
        new = client.post(
            f"/api/v1/conversations/{conv['id']}/messages",
            json={"text": "找理毛，前2秒", "request_id": "second-message-123"},
        ).json()["plans"][-1]
        blocked = client.post(
            f"/api/v1/conversations/{conv['id']}/runs",
            json={
                "plan_id": new["id"],
                "request_id": "second-request-123",
                "budget_usd": 0.5,
                "authorize_cloud": True,
            },
        )
        assert blocked.status_code == 409 and blocked.json()["error_code"] == "OUTCOME_UNKNOWN_SCOPE"


def test_function_tool_round_preserves_parts_and_scoped_memory(client, staged):
    StageProvider.scenario = "tool"
    run = start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "completed" and result["provider_calls"] == 5, result
    request = StageProvider.requests[3]
    assert request["contents"][-2]["parts"][0]["thoughtSignature"] == "opaque-signature"
    assert request["contents"][-2]["parts"][1]["nativeVideoContext"]["step_list"] == [{"opaque": 42}]
    response = request["contents"][-1]["parts"][0]["functionResponse"]
    assert (
        response["id"] == "fc-memory"
        and response["response"]["facts"]["status"] == "ai_reviewed_program_validated"
    )
    trace = client.get(f"/api/v1/conversations/{staged[0]['id']}/runs/{run['id']}/trace").json()
    assert (
        next(t for t in trace["tools"] if t["name"] == "read_task_memory")["state"] == "completed"
        and len(trace["calls"]) == 5
    )


def test_extra_evidence_invalidates_identity_and_restarts_before_detection(client, staged):
    StageProvider.scenario = "evidence"
    run = start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "completed" and result["provider_calls"] == 7, result
    assert result["identity_revisions"] == 2 and len(result["artifacts"]) == 1 and StageProvider.uploaded == 2
    contexts = [StageProvider.context(p) for p in StageProvider.requests]
    assert [c["current_stage"] for c in contexts] == [
        "identity_repair",
        "identity_review",
        "behavior_detect",
        "identity_repair",
        "identity_review",
        "behavior_detect",
        "event_refine",
    ]
    assert contexts[0]["evidence_revision"] != contexts[3]["evidence_revision"]
    assert contexts[5]["identity_revision"] != contexts[2]["identity_revision"]
    assert len(contexts[3]["evidence_ids"]) == 2
    trace = client.get(f"/api/v1/conversations/{staged[0]['id']}/runs/{run['id']}/trace").json()
    assert any(c["state"] == "invalidated" for c in trace["checkpoints"])
    assert trace["calls"][3]["record"]["chunk"]["end_frame"] == 12
    assert trace["calls"][3]["record"]["media_source_frame_range"] == [0, 6]


def test_unknown_after_extra_evidence_locks_primary_only_overlap(client, staged):
    StageProvider.scenario = "evidence_unknown"
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "outcome_unknown" and result["provider_calls"] == 4
    conv = staged[0]
    plan = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": "找理毛，1.2-1.8秒", "request_id": "primary-overlap-msg"},
    ).json()["plans"][-1]
    assert plan["start_frame"] == 7 and plan["start_frame"] >= 6
    blocked = client.post(
        f"/api/v1/conversations/{conv['id']}/runs",
        json={
            "plan_id": plan["id"],
            "request_id": "primary-overlap-run",
            "budget_usd": 0.5,
            "authorize_cloud": True,
        },
    )
    assert blocked.status_code == 409 and blocked.json()["error_code"] == "OUTCOME_UNKNOWN_SCOPE"


@pytest.mark.parametrize(
    "scenario,expected_calls,expected_state", [("bad_tool", 5, "completed"), ("overrun", 1, "budget_paused")]
)
def test_tool_safety_and_cost_are_enforced(client, staged, scenario, expected_calls, expected_state):
    StageProvider.scenario = scenario
    run = start_staged(client, staged, budget=0.1 if scenario == "overrun" else 0.5)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["provider_calls"] == expected_calls and result["state"] == expected_state
    assert result["reserved_usd"] == 0
    trace = client.get(f"/api/v1/conversations/{staged[0]['id']}/runs/{run['id']}/trace").json()
    if scenario == "bad_tool":
        blocked = next(t for t in trace["tools"] if t["name"] == "delete_file")
        assert blocked["state"] == "blocked" and blocked["result"]["error"] == "TOOL_NOT_ALLOWED"
    else:
        assert result["estimated_cost_usd"] > 0.1 and not result["artifacts"]


def test_call_cap_and_idempotent_settlement(client, staged):
    conv, plan = staged
    limited = {**plan, "max_generation_calls": 1}
    with connect() as db:
        db.execute("UPDATE conversation_plans SET content=? WHERE id=?", (encode(limited), plan["id"]))
    run = start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert (
        result["state"] == "budget_paused" and result["provider_calls"] == 1 and result["reserved_usd"] == 0
    )
    with connect() as db:
        call = dict(db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["id"],)).fetchone())
    analysis_worker._settle(run["id"], call["id"], call["cost_usd"], table="harness_calls")
    assert latest(client, staged)["estimated_cost_usd"] == result["estimated_cost_usd"]
    assert client.get(f"/api/v1/conversations/foreign/runs/{run['id']}/trace").status_code == 404


def test_cancel_after_new_reservation_prevents_generation(client, staged, monkeypatch):
    run = start_staged(client, staged)
    original = analysis_worker._reserve

    def stop(*args, **kwargs):
        original(*args, **kwargs)
        client.post(f"/api/v1/conversations/{staged[0]['id']}/runs/{run['id']}/cancel", json={})

    monkeypatch.setattr(analysis_worker, "_reserve", stop)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "cancelled" and result["provider_calls"] == 0
    assert result["reserved_usd"] == 0 and not StageProvider.requests


def test_context_size_stop_occurs_before_generation(client, staged):
    _, plan = staged
    # The full media is prepared first; context construction must still fail before
    # a paid generation, retaining a valid upload receipt and zero generation cost.
    tiny = copy.deepcopy(plan)
    tiny["workflow"]["limits"]["context_bytes"] = 100
    with connect() as db:
        db.execute("UPDATE conversation_plans SET content=? WHERE id=?", (encode(tiny), plan["id"]))
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "failed" and result["provider_calls"] == 0 and not StageProvider.requests
    assert StageProvider.uploaded == 1 and result["estimated_cost_usd"] == 0


@pytest.mark.parametrize(
    "name,args",
    [
        ("read_tracks", {"start_frame": -1, "end_frame": 2}),
        ("read_tracks", {"start_frame": True, "end_frame": 2}),
        ("read_tracks", {"start_frame": 1, "end_frame": 60}),
        ("read_task_memory", {"section": "status", "run_id": "foreign"}),
        ("request_evidence", {"start_frame": 0, "end_frame": 12, "reason": "duplicate"}),
    ],
)
def test_tool_arguments_cannot_escape_scope_or_read_foreign_memory(client, staged, material, name, args):
    from mouse_harness.harness_tools import invoke

    run = start_staged(client, staged)
    snapshot = {"run_id": run["id"], "plan": staged[1]}
    result, pending = invoke(
        name,
        args,
        snapshot=snapshot,
        chunk=staged[1]["chunks"][0],
        tracks=material["frames"],
        attempt_id=None,
        evidence_round=0,
    )
    assert "error" in result and pending is None
    assert not StageProvider.requests and StageProvider.uploaded == 0


def test_prompt_snapshot_is_not_changed_by_later_template_publish(client, staged):
    conv, plan = staged
    original = plan["system_prompts"]
    with connect() as db:
        row = db.execute(
            "SELECT MAX(version) FROM versions WHERE kind='prompt' AND entity_id='00_system'"
        ).fetchone()
        db.execute(
            "INSERT INTO versions VALUES(?,?,?,?,?)",
            ("prompt", "00_system", row[0] + 1, json.dumps("CHANGED_LATER_TEMPLATE"), "later"),
        )
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    assert latest(client, staged)["state"] == "completed"
    assert "CHANGED_LATER_TEMPLATE" not in StageProvider.requests[0]["systemInstruction"]["parts"][0]["text"]
    with connect() as db:
        snapshot = json.loads(
            db.execute(
                "SELECT snapshot FROM analysis_runs WHERE conversation_id=?", (conv["id"],)
            ).fetchone()[0]
        )
    assert snapshot["plan"]["system_prompts"] == original


def test_two_overlapping_refined_candidates_export_separately(client, staged):
    StageProvider.scenario = "two_events"
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "completed" and len(result["artifacts"]) == 2, result
    assert len({a["id"] for a in result["artifacts"]}) == 2


def test_new_overlap_policy_blocks_before_any_behavior_clip_is_encoded(client, staged, monkeypatch):
    from mouse_harness.clip_overlap import POLICY

    staged[1]["clip_overlap_policy"] = POLICY
    with connect() as db:
        db.execute("UPDATE conversation_plans SET content=? WHERE id=?", (encode(staged[1]), staged[1]["id"]))
    encoded = []
    original = analysis_worker.build_bundle

    def observed(*args, **kwargs):
        if args[3] != "Evidence":
            encoded.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(analysis_worker, "build_bundle", observed)
    StageProvider.scenario = "two_events"
    start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    result = latest(client, staged)
    assert result["state"] == "failed", result
    assert result["clip_overlap_audit"]["status"] == "conflict"
    assert not result["artifacts"] and not encoded


def test_invalidated_identity_gate_rejects_previous_commit(client, staged):
    from mouse_harness.harness_state import checkpoint, verify_current_identity
    from mouse_harness.domain import DomainError

    run = start_staged(client, staged)
    analysis_worker.process_one(StageProvider)
    with connect() as db:
        binding = json.loads(
            db.execute("SELECT content FROM harness_identities WHERE run_id=?", (run["id"],)).fetchone()[0]
        )
    verify_current_identity(binding)
    checkpoint(run["id"], 0, "identity_guard", "invalidated", {"new_evidence": "test"})
    with pytest.raises(DomainError, match="失效"):
        verify_current_identity(binding)


@pytest.mark.parametrize("status,state", [(400, "failed"), (500, "outcome_unknown")])
def test_new_stage_http_outcomes_release_only_explicit_rejections(client, staged, status, state):
    class HttpProvider(StageProvider):
        def generate(self, payload):
            if self.context(payload)["current_stage"] == "identity_review":
                raise TransportError("http_error_no_retry", http_status=status)
            return super().generate(payload)

    start_staged(client, staged)
    analysis_worker.process_one(HttpProvider)
    result = latest(client, staged)
    assert result["state"] == state and result["provider_calls"] == 2
    assert (result["reserved_usd"] > 0) == (status == 500)
    assert not result["artifacts"]


def test_interrupted_new_dispatch_is_not_reissued_on_recovery(client, staged):
    class CrashProvider(StageProvider):
        def generate(self, payload):
            raise SystemExit("synthetic process interruption")

    start_staged(client, staged)
    with pytest.raises(SystemExit):
        analysis_worker.process_one(CrashProvider)
    analysis_worker.recover_interrupted()
    result = latest(client, staged)
    assert result["state"] == "outcome_unknown" and result["reserved_usd"] > 0
    assert result["provider_calls"] == 1 and analysis_worker.process_one(CrashProvider) is False
