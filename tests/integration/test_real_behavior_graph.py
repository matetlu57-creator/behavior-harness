"""Paid transport mechanics on real StateGraph, entirely local fake provider."""

import json
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network, publish
from mouse_harness import analysis_worker
from mouse_harness.behavior_test import (
    recover_known_rejection,
    register_prepared,
    run_authorized,
    token_receipt,
    resume_local_output_audit,
)
from mouse_harness.conversation_intent import make_plan
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.graph_definition import defaults, four_stage_draft
from mouse_harness.graph_planning import apply_prompt_profile
from mouse_harness.graph_runtime import _snapshot, trace
from mouse_harness.harness_session import StageSession
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect, encode, now, uid


class PaidFake(OfflineProvider):
    entered = 0
    generated = 0
    fail = False
    missing_usage = False
    refine_http400_once = False
    change_participant_once = False
    invalid_detection_id_once = False
    upload_preflight_fail_once = False

    def __init__(self, settings, *, profile):
        self.settings = settings

    def __enter__(self):
        type(self).entered += 1
        return self

    def __exit__(self, *args):
        return False

    def upload(self, path, run_id, attempt_id, before_dispatch):
        if type(self).upload_preflight_fail_once:
            type(self).upload_preflight_fail_once = False
            raise TransportError("request_outcome_unknown_no_retry", cause_type="ConnectTimeout")
        uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
        before_dispatch(uri)
        return uri

    def enable_streaming(self):
        self.streaming = True

    def upload_whole(self, *args):
        return self.upload(*args)

    def count(self, payload, *, baseline_fps):
        return 1000

    def generate(self, payload):
        with connect() as db:
            call = db.execute(
                "SELECT * FROM harness_calls WHERE stage!='evidence_upload' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            assert json.loads(call["record"])["dispatch_started"] is True
            assert call["reserved_usd"] > 0 and call["cost_usd"] is None
        type(self).generated += 1
        stage = json.loads(payload["contents"][-1]["parts"][-1]["text"])["application_context"][
            "current_stage"
        ]
        if stage == "event_refine" and type(self).refine_http400_once:
            type(self).refine_http400_once = False
            raise TransportError("http_error_no_retry", 400)
        if stage == "event_refine" and any(
            p.get("thoughtSignature") == "CROSS_STAGE_SENTINEL"
            for item in payload["contents"]
            for p in item["parts"]
        ):
            raise TransportError("http_error_no_retry", 400)
        if type(self).fail:
            raise TransportError("transport_error_no_retry")
        serialized = json.dumps(payload["contents"])
        assert "keypoints" not in serialized and "detection_confidence" not in serialized
        body = super().generate(payload)
        if stage == "behavior_detect" and type(self).invalid_detection_id_once:
            type(self).invalid_detection_id_once = False
            for part in body["candidates"][0]["content"]["parts"]:
                if "text" in part:
                    value = json.loads(part["text"])
                    value["candidates"][0]["visual_track_ids"].append(999999)
                    part["text"] = json.dumps(value)
        if stage == "event_refine" and type(self).change_participant_once:
            type(self).change_participant_once = False
            for part in body["candidates"][0]["content"]["parts"]:
                if "text" in part:
                    value = json.loads(part["text"])
                    value["refinements"][-1]["event"]["visual_track_ids"].append(3)
                    part["text"] = json.dumps(value)
        if stage == "behavior_detect":
            body["candidates"][0]["content"]["parts"].insert(0, {"thoughtSignature": "CROSS_STAGE_SENTINEL"})
        body["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "thoughtsTokenCount": 50,
            "totalTokenCount": 1150,
        }
        if type(self).missing_usage:
            body.pop("usageMetadata")
        return body


def prepared(
    client,
    offline,
    tmp_path,
    monkeypatch,
    *,
    max_generation_calls=6,
    overlap_policy=False,
    whole=False,
    json_tools=False,
    completion=False,
    shared=False,
    model="gemini-3.8-flash",
):
    monkeypatch.setattr(PaidFake, "entered", 0)
    monkeypatch.setattr(PaidFake, "generated", 0)
    monkeypatch.setattr(PaidFake, "fail", False)
    monkeypatch.setattr(PaidFake, "missing_usage", False)
    monkeypatch.setattr(PaidFake, "refine_http400_once", False)
    monkeypatch.setattr(PaidFake, "change_participant_once", False)
    monkeypatch.setattr(PaidFake, "invalid_detection_id_once", False)
    monkeypatch.setattr(PaidFake, "upload_preflight_fail_once", False)
    content = four_stage_draft(defaults())
    if shared:
        from mouse_harness.video_context import draft

        content = draft(content)
        completion = True
    if json_tools or completion:
        whole = True
        content.update(evidence_style="original_pixels", json_access="gemini_tools_v1")
    if completion:
        content["execution_policy"] = "completion_driven_v1"
    if whole:
        content["evidence_mode"] = "whole_video_v1"
        content["limits"].update(calls_per_chunk=4, model_read_timeout_seconds=600)
        max_generation_calls = 4
        overlap_policy = True
    if overlap_policy:
        content["clip_overlap_policy"] = "same_behavior_shared_id_v1"
    content["model_prompting"]["base_model"] = model
    config = publish(client, content)
    with connect() as db:
        row = db.execute("SELECT report FROM inputs WHERE id=?", (offline[1]["input_id"],)).fetchone()
    report = json.loads(row[0])
    report.update(id=offline[1]["input_id"], is_synthetic_fixture=True)
    # Explicit synthetic marker ensures a fake paid transport never creates real human truth.
    profile = content["model_prompting"]["profiles"][model]
    selected = {
        k: {"content": profile["behaviors"][k], "version": None}
        for k in (profile["behaviors"] if shared else ("Grooming", "Chasing"))
    }
    settings = {"bucket_name": "fixture-private-bucket", "project_id": "fixture-project"}
    interval = [0, report["frame_count"] / report["declared_clip"]["fps"]] if whole else [0, 2]
    plan, reason = make_plan({"behavior_ids": list(selected), "range": interval}, report, selected, "fixture")
    assert plan, reason
    plan.update(
        conversation_id=offline[0]["id"],
        identity_policy="preserve_visual_ids",
        workflow={"version": "langgraph_behavior_test_v1", "limits": content["limits"], "tool_names": []},
        max_generation_calls=max_generation_calls,
        max_output_tokens=16384,
        cloud_settings=settings,
        reservation_policy="agentic_two_pass_v1",
    )
    apply_prompt_profile(plan, content, config["revision"])
    max_generation_calls = plan["max_generation_calls"]
    video = next(f["path"] for f in report["files"] if f["name"].endswith(".mp4"))
    track_path = next(f["path"] for f in report["files"] if f["name"] == "tracks.json")
    meta_path = next(f["path"] for f in report["files"] if f["name"] == "metadata.json")
    metadata = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    evidence = {
        "video": video,
        "sha256": analysis_worker.sha(video),
        "tracks_file": track_path,
        "tracks_sha256": analysis_worker.sha(track_path),
        "pose": metadata["pose"],
        "frames": report["frame_count"] if whole else 12,
    }
    (tmp_path / "plan.preview.json").write_text(
        json.dumps({"plan": plan, "graph_config": config, "prepared_evidence": evidence}), encoding="utf-8"
    )
    (tmp_path / "input_report.json").write_text(json.dumps(report), encoding="utf-8")
    scope = {
        "input_id": plan["input_id"],
        "input_hashes": plan["input_hashes"],
        "range_seconds": interval,
        "behavior_ids": sorted(selected),
        "participant_counts": {k: v["content"]["participant_count"] for k, v in selected.items()},
        "max_generation_calls": max_generation_calls,
        "graph_sha256": config["sha256"],
        "provider_profile": plan["provider_profile"],
        "cloud_destination": settings,
        "budget_usd": None,
        "identity_policy": "preserve_visual_ids",
        "analysis_basis": "video_pixels_only",
        "export_profile": "dataset_review_v2",
        "evidence_sha256": evidence["sha256"],
        "prepared_tracks_sha256": evidence["tracks_sha256"],
    }
    for key in (
        "clip_overlap_policy",
        "export_set_id",
        "evidence_mode",
        "evidence_style",
        "json_access",
        "execution_policy",
        "video_context_policy",
        "delivery_policy",
    ):
        if plan.get(key):
            scope[key] = plan[key]
    if whole:
        scope.update(model_transport=plan["model_transport"], max_output_tokens=plan["max_output_tokens"])
    (tmp_path / "authorization_scope.json").write_text(json.dumps(scope), encoding="utf-8")
    return register_prepared(tmp_path, offline[0]["id"], authorization_scope=scope)


def test_authorized_real_adapter_reserves_settles_exports_and_waits_for_human(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch)
    with pytest.raises(DomainError, match="离线夹具"):
        _snapshot(run["run_id"])
    with pytest.raises(DomainError, match="授权摘要"):
        run_authorized(run["run_id"], "0" * 64, provider_factory=PaidFake)
    assert PaidFake.entered == PaidFake.generated == 0
    scope = json.loads((tmp_path / "authorization_scope.json").read_text(encoding="utf-8"))
    for field, value in [
        ("range_seconds", [0, 1]),
        ("behavior_ids", ["Grooming"]),
        ("max_generation_calls", 5),
        ("budget_usd", 3.0),
        ("input_id", "different_input"),
        ("participant_counts", {}),
        ("graph_sha256", "0" * 64),
        ("provider_profile", {}),
        ("cloud_destination", {}),
        ("identity_policy", "repair"),
        ("analysis_basis", "numeric_tracks"),
        ("export_profile", "dataset_review_v1"),
        ("evidence_sha256", "0" * 64),
        ("prepared_tracks_sha256", "0" * 64),
    ]:
        wrong = {**scope, field: value}
        with pytest.raises(DomainError, match="明确授权"):
            register_prepared(tmp_path, offline[0]["id"], authorization_scope=wrong)
    assert PaidFake.entered == PaidFake.generated == 0
    run_authorized(**run, provider_factory=PaidFake)
    current = trace(run["run_id"])
    assert current["state"] == "awaiting_confirmation", current
    assert current["interrupts"][0]["value"]["kind"] == "human_event_review"
    receipt = token_receipt(run["run_id"])
    assert len(receipt["calls"]) == PaidFake.generated == 2
    assert receipt["totals"]["prompt_tokens"] == 2000
    assert receipt["totals"]["thought_tokens"] == 100
    assert receipt["estimated_cost_usd"] == pytest.approx(0.00525)
    assert receipt["outstanding_reserved_usd"] == 0
    assert receipt["budget_policy"] == "unbounded_user_authorized"
    base = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['run_id']}/output-review"
    response = client.get(base)
    assert response.status_code == 200, response.text
    outputs = response.json()["outputs"]
    assert len(outputs) == 2 and all(o["audit"]["passed"] for o in outputs)
    payload = {
        "graph_digest": current["graph_digest"],
        "interrupt_id": current["interrupts"][0]["id"],
        "review_kind": "offline_software",
        "reviewer_label": "TEST_ONLY",
        "note": "Fake paid transport, software only",
        "confirm_review": True,
        "decisions": [
            {
                "output_id": o["output_id"],
                "audit_sha256": o["audit"]["sha256"],
                "decision": "accept",
                "mouse_ids": o["mouse_ids"],
                "participants": o["participants"],
            }
            for o in outputs
        ],
    }
    assert client.post(base, json=payload).status_code == 200
    assert analysis_worker.process_one()
    assert trace(run["run_id"])["state"] == "completed"
    assert PaidFake.generated == 2  # Local review continuation never constructs/dispatches a provider.
    with pytest.raises(DomainError, match="已授权"):
        run_authorized(**run, provider_factory=PaidFake)
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
        assert snapshot["budget_usd"] is None
        for ordinal in range(4, 8):
            db.execute(
                "INSERT INTO harness_calls VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid(),
                    run["run_id"],
                    0,
                    ordinal,
                    "behavior_detect",
                    "validated",
                    encode({"dispatch_started": True}),
                    0,
                    0,
                    now(),
                    now(),
                ),
            )
    with pytest.raises(DomainError, match="调用上限"):
        StageSession(snapshot, None).create_call(snapshot["plan"]["chunks"][0], "behavior_detect")
    assert PaidFake.generated == 2


def test_unknown_paid_response_keeps_reservation_and_blocks_overlap(client, offline, tmp_path, monkeypatch):
    run = prepared(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(PaidFake, "fail", True)
    run_authorized(**run, provider_factory=PaidFake)
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
    assert row["state"] == "outcome_unknown"
    assert row["reserved_usd"] > 0 and PaidFake.generated == 1
    assert token_receipt(run["run_id"])["estimated_cost_usd"] is None
    assert token_receipt(run["run_id"])["known_estimated_cost_subtotal_usd"] == 0
    with pytest.raises(DomainError, match="未知请求"):
        recover_known_rejection(**run, provider_factory=PaidFake)
    with pytest.raises(DomainError, match="未知请求"):
        recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    with pytest.raises(DomainError, match="未知"):
        register_prepared(
            tmp_path,
            offline[0]["id"],
            authorization_scope=json.loads(
                (tmp_path / "authorization_scope.json").read_text(encoding="utf-8")
            ),
        )
    assert PaidFake.generated == 1


def test_local_output_audit_resume_never_opens_or_calls_a_provider(client, offline, tmp_path, monkeypatch):
    from mouse_harness import output_review

    run = prepared(client, offline, tmp_path, monkeypatch)
    original = output_review.audit_scope

    def blocked(*args):
        raise DomainError("TEST_ONLY audit boundary", "OUTPUT_AUDIT_FAILED")

    monkeypatch.setattr(output_review, "audit_scope", blocked)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed"
    assert PaidFake.entered == 1 and PaidFake.generated == 2
    monkeypatch.setattr(output_review, "audit_scope", original)
    resume_local_output_audit(run["run_id"])
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    assert PaidFake.entered == 1 and PaidFake.generated == 2


def test_source_decode_cache_is_shared_across_candidates_and_authorized_windows(
    client, offline, tmp_path, monkeypatch
):
    from mouse_harness import clip_export

    original = clip_export.inspect_video
    source_decodes = []
    source_cache = {}
    first = tmp_path / "first"
    first.mkdir()
    run = prepared(client, offline, first, monkeypatch)
    source_video = json.loads((first / "plan.preview.json").read_text())["prepared_evidence"]["video"]

    def inspect(path, *args, **kwargs):
        if Path(path).resolve() == Path(source_video).resolve():
            source_decodes.append(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(clip_export, "inspect_video", inspect)
    run_authorized(**run, provider_factory=PaidFake, source_media_cache=source_cache)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    assert len(source_decodes) == 1
    second = tmp_path / "second"
    second.mkdir()
    another = prepared(client, offline, second, monkeypatch)
    run_authorized(**another, provider_factory=PaidFake, source_media_cache=source_cache)
    assert trace(another["run_id"])["state"] == "awaiting_confirmation"
    assert len(source_decodes) == 1


def test_missing_usage_is_unknown_and_is_not_zero_cost(client, offline, tmp_path, monkeypatch):
    run = prepared(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(PaidFake, "missing_usage", True)
    run_authorized(**run, provider_factory=PaidFake)
    receipt = token_receipt(run["run_id"])
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    assert receipt["estimated_cost_usd"] is None
    assert receipt["outstanding_reserved_usd"] > 0
    assert receipt["token_totals_complete"] is False
    assert PaidFake.generated == 1


def test_explicit_known_http400_recovery_preserves_detection_and_original_six_call_cap(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(PaidFake, "refine_http400_once", True)
    monkeypatch.setattr(PaidFake, "change_participant_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed"
    assert PaidFake.generated == 2
    recover_known_rejection(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed"
    assert PaidFake.generated == 3
    recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_refinement=True)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    receipt = token_receipt(run["run_id"])
    assert len(receipt["calls"]) == PaidFake.generated == 4
    assert [c["stage"] for c in receipt["calls"]] == [
        "behavior_detect",
        "event_refine",
        "event_refine",
        "event_refine",
    ]
    assert receipt["calls"][1]["estimated_cost_usd"] == 0
    with connect() as db:
        records = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["run_id"],)
            )
        ]
    for r in records[1:]:
        assert r["native_context_policy"] == "fresh_stage_v1"
        assert [m["role"] for m in r["payload"]["contents"]] == ["user"]
        assert "fileData" in r["payload"]["contents"][0]["parts"][0]


def test_known_detection_id_recovery_uses_remaining_two_calls_and_preserves_bad_receipt(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, max_generation_calls=3)
    monkeypatch.setattr(PaidFake, "invalid_detection_id_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed" and PaidFake.generated == 1
    with connect() as db:
        old = db.execute("SELECT record FROM graph_calls WHERE run_id=?", (run["run_id"],)).fetchone()[0]
    bad = json.loads(old)
    bad_sha = analysis_worker.sha(bad["response_file"])
    recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    receipt = token_receipt(run["run_id"])
    assert PaidFake.generated == len(receipt["calls"]) == 3
    assert [c["stage"] for c in receipt["calls"]] == ["behavior_detect", "behavior_detect", "event_refine"]
    assert all(c["estimated_cost_usd"] > 0 for c in receipt["calls"])
    assert analysis_worker.sha(bad["response_file"]) == bad_sha
    with connect() as db:
        records = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["run_id"],)
            )
        ]
        assert (
            db.execute(
                "SELECT COUNT(*) FROM dataset_review_sets WHERE run_id=?", (run["run_id"],)
            ).fetchone()[0]
            == 0
        )
    payload = records[1]["payload"]
    feedback = json.loads(payload["contents"][-1]["parts"][-1]["text"])["application_context"][
        "candidate_validation_feedback"
    ]
    assert feedback["prior_output_is_rejected"] and feedback["remaining_generation_calls"] == 2
    assert [m["role"] for m in payload["contents"]] == ["user"]
    assert "keypoints" not in json.dumps(payload["contents"])
    assert "detection_confidence" not in json.dumps(payload["contents"])
    with pytest.raises(DomainError):
        recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    assert PaidFake.generated == 3


def test_detection_recovery_refuses_to_spend_without_two_remaining_calls(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, max_generation_calls=2)
    monkeypatch.setattr(PaidFake, "invalid_detection_id_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    with pytest.raises(DomainError):
        recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    assert PaidFake.generated == 1


def test_new_unknown_during_detection_recovery_keeps_reserve_and_never_refines(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, max_generation_calls=3)
    monkeypatch.setattr(PaidFake, "invalid_detection_id_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed"
    monkeypatch.setattr(PaidFake, "fail", True)
    recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    receipt = token_receipt(run["run_id"])
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    assert PaidFake.generated == len(receipt["calls"]) == 2
    assert [c["stage"] for c in receipt["calls"]] == ["behavior_detect", "behavior_detect"]
    assert receipt["calls"][0]["estimated_cost_usd"] > 0
    assert receipt["calls"][1]["estimated_cost_usd"] is None
    assert receipt["estimated_cost_usd"] is None and receipt["outstanding_reserved_usd"] > 0
    with pytest.raises(DomainError):
        recover_known_rejection(**run, provider_factory=PaidFake, repair_invalid_detection=True)
    assert PaidFake.generated == 2


def test_unstarted_upload_preflight_resume_preserves_call_and_authorization(
    client, offline, tmp_path, monkeypatch
):
    from mouse_harness.behavior_test import resume_unstarted_evidence

    run = prepared(client, offline, tmp_path, monkeypatch, max_generation_calls=3)
    monkeypatch.setattr(PaidFake, "upload_preflight_fail_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed" and PaidFake.generated == 0
    with connect() as db:
        old = dict(db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],)).fetchone())
    assert old["state"] == "preparing"
    resume_unstarted_evidence(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation" and PaidFake.generated == 2
    with connect() as db:
        assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (old["id"],)).fetchone()) == old
        record = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
    assert record["authorized_plan_sha256"] == run["authorization_sha256"]
    assert (
        record["unstarted_evidence_resume_at"]
        and record["preparation_failure_before_resume"]["error_type"] == "TransportError"
    )
    with pytest.raises(DomainError):
        resume_unstarted_evidence(**run, provider_factory=PaidFake)
    assert PaidFake.generated == 2


@pytest.mark.parametrize("flag", ["upload_dispatch_started", "dispatch_started"])
def test_unstarted_resume_rejects_any_dispatch_without_changing_unknown_state(
    client, offline, tmp_path, monkeypatch, flag
):
    from mouse_harness.behavior_test import resume_unstarted_evidence

    run = prepared(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(PaidFake, "upload_preflight_fail_once", True)
    run_authorized(**run, provider_factory=PaidFake)
    with connect() as db:
        call = db.execute("SELECT * FROM harness_calls WHERE run_id=?", (run["run_id"],)).fetchone()
        detail = json.loads(call["record"])
        detail[flag] = True
        db.execute("UPDATE harness_calls SET record=? WHERE id=?", (encode(detail), call["id"]))
    with pytest.raises(DomainError):
        resume_unstarted_evidence(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "failed" and PaidFake.entered == 1
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='outcome_unknown' WHERE id=?", (run["run_id"],))
    with pytest.raises(DomainError):
        resume_unstarted_evidence(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "outcome_unknown" and PaidFake.entered == 1
