"""Real LangGraph and media I/O, with only the Google boundary replaced."""

import copy
import json
import base64
import hashlib

import httpx
import pytest

from test_identity_workflow import (
    StageProvider,
    staged as staged,
    material as material,
    media_tools as media_tools,
)

from mouse_harness import analysis_worker as ledger
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError, bucket_body
from mouse_harness.candidate_provider import VertexCandidateProvider
from mouse_harness.graph_definition import defaults, prompt_pack
from mouse_harness.graph_store import config_view
from mouse_harness.identity_contract import observation_units
from mouse_harness.identity_probe import register_prepared, run_probe
from mouse_harness.store import connect, encode, uid


@pytest.fixture
def prepared(staged, tmp_path):
    conv, plan = staged
    with connect() as db:
        report = json.loads(
            db.execute("SELECT report FROM inputs WHERE id=?", (plan["input_id"],)).fetchone()[0]
        )
        config = config_view(db)
    plan = copy.deepcopy(plan)
    plan.update(
        id=uid(),
        conversation_id=conv["id"],
        behaviors=[],
        max_generation_calls=2,
        context_encoding=None,
        max_output_tokens=8192,
        reservation_policy=None,
        system_prompts=prompt_pack(defaults(identity_policy="repair"), config["revision"]),
    )
    snapshot = {"run_id": uid(), "plan": plan, "input_report": report, "budget_usd": 1.0}
    attempt = uid()
    video, tracks, pose = ledger.prepare_evidence(snapshot, plan["chunks"][0], attempt)
    root = tmp_path / "prepared"
    root.mkdir()
    for name, value in (
        ("snapshot.json", snapshot),
        (
            "evidence.json",
            {"video": str(video), "sha256": ledger.sha(video), "attempt_id": attempt, "pose": pose},
        ),
        ("tracks.json", tracks),
        ("units.json", observation_units(tracks, plan["chunks"][0]["start_frame"])),
    ):
        (root / name).write_text(encode(value), encoding="utf-8")
    StageProvider.requests, StageProvider.uploaded, StageProvider.scenario = [], 0, "normal"
    return root


def row(run_id):
    with connect() as db:
        return dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone())


def test_two_calls_fresh_review_and_local_id_export(prepared):
    raw_hash = ledger.sha(prepared / "tracks.json")
    run = register_prepared(prepared)
    assert not StageProvider.requests and StageProvider.uploaded == 0
    result = run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert result["identity"]["status"] == "ai_reviewed_program_validated"
    assert result["identity"]["human_reviewed"] is False
    assert len(StageProvider.requests) == 2 and StageProvider.uploaded == 1
    repair, review = StageProvider.requests
    assert [StageProvider.context(p)["current_stage"] for p in (repair, review)] == [
        "identity_repair",
        "identity_review",
    ]
    assert all(len(p["contents"]) == 1 and p["contents"][0]["role"] == "user" for p in (repair, review))
    assert all("tools" not in p for p in (repair, review))
    assert repair["contents"][0]["parts"][0] == review["contents"][0]["parts"][0]
    assert repair["contents"][0]["parts"][0]["mediaProcessing"] == "AGENTIC"
    assert (
        StageProvider.context(review)["identity_review_context_json"]["proposal_sha256"]
        == result["identity"]["proposal_sha256"]
    )
    assert ledger.sha(prepared / "tracks.json") == raw_hash
    corrected = json.loads((prepared / "tracks.corrected.json").read_text(encoding="utf-8"))
    assert {d["track_id"] for f in corrected for d in f["detections"]} == {11, 12, 13}
    assert {d["visual_track_id"] for f in corrected for d in f["detections"]} == {1, 2, 3}
    first = corrected[0]["detections"]
    last = corrected[-1]["detections"]
    assert next(d["track_id"] for d in first if d["visual_track_id"] == 1) == 11
    assert next(d["track_id"] for d in last if d["visual_track_id"] == 1) == 12
    stored = row(run["run_id"])
    assert stored["state"] == "completed" and stored["reserved_usd"] == 0
    assert json.loads(stored["record"])["identity_only"] is True
    with connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM harness_calls WHERE run_id=?", (run["run_id"],)).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM conversation_artifacts WHERE run_id=?", (run["run_id"],)
            ).fetchone()[0]
            == 0
        )


def test_compact_context_keeps_exact_observations_and_raises_output_cap(prepared):
    from mouse_harness.workflow_context import build_stage_payload

    path = prepared / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    for key in ("context_encoding", "max_output_tokens", "reservation_policy"):
        snapshot["plan"].pop(key)
    path.write_text(encode(snapshot), encoding="utf-8")
    run = register_prepared(prepared)
    frozen = json.loads((prepared / "frozen-test.json").read_text(encoding="utf-8"))
    plan = frozen["plan"]
    tracks = json.loads((prepared / "tracks.json").read_text(encoding="utf-8"))
    units = json.loads((prepared / "units.json").read_text(encoding="utf-8"))
    evidence = [{"id": "e", "uri": "gs://fixture/clip.mp4"}]
    payload, context = build_stage_payload(
        plan,
        plan["chunks"][0],
        evidence,
        units,
        "identity_repair",
        "r",
        tracks=tracks,
        pose_metadata={},
        memory={"revision": 0, "facts": {}},
    )
    public = StageProvider.context(payload)
    assert payload["generationConfig"]["maxOutputTokens"] == 16384
    assert public["kinematic_context_json"] == {"bound_data_reference": "application_context.tracking_frames"}
    assert public["tracking_frames"] == context["kinematic_context_json"]
    assert public["observation_units_json"] == units
    run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert len(StageProvider.requests) == 2


@pytest.mark.parametrize("http_rejection", [False, True])
@pytest.mark.parametrize("media_mode", ["AGENTIC", "STATIC"])
def test_actual_vertex_adapter_opens_before_timeout_configuration(prepared, http_rejection, media_mode):
    if media_mode == "STATIC":
        path = prepared / "snapshot.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot["plan"]["provider_profile"]["media_processing"] = "STATIC"
        snapshot["plan"].update(sampling_fps=24, preflight_sampling_fps=24)
        path.write_text(encode(snapshot), encoding="utf-8")
    run = register_prepared(prepared)
    providers = []

    def factory(settings, *, profile):
        stages = StageProvider(settings, profile=profile)

        def handler(request):
            if request.url.host == "cloudresourcemanager.googleapis.com":
                return httpx.Response(
                    200, json={"name": "projects/123", "projectId": settings["project_id"], "state": "ACTIVE"}
                )
            if request.method == "GET":
                return httpx.Response(200, json={**bucket_body(settings), "projectNumber": "123"})
            if request.url.host == "storage.googleapis.com":
                data = request.read()
                return httpx.Response(
                    200,
                    json={
                        "bucket": settings["bucket_name"],
                        "name": request.url.params["name"],
                        "generation": "1",
                        "size": str(len(data)),
                        "md5Hash": base64.b64encode(
                            hashlib.md5(data, usedforsecurity=False).digest()
                        ).decode(),
                    },
                )
            if request.url.path.endswith(":countTokens"):
                part = json.loads(request.content)["contents"][0]["parts"][0]
                assert part["mediaProcessing"] == "STATIC"
                assert part["videoMetadata"]["fps"] == (24 if media_mode == "STATIC" else 6)
                return httpx.Response(200, json={"totalTokens": 297716})
            assert request.url.path.endswith(":generateContent")
            part = json.loads(request.content)["contents"][0]["parts"][0]
            assert part["mediaProcessing"] == media_mode
            if media_mode == "STATIC":
                assert part["videoMetadata"]["fps"] == 24
            if http_rejection:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": 400,
                            "message": "unsupported schema fixture-token",
                            "status": "INVALID_ARGUMENT",
                        }
                    },
                )
            return httpx.Response(200, json=stages.generate(json.loads(request.content)))

        provider = VertexCandidateProvider(
            settings,
            profile=profile,
            token_getter=lambda _: "fixture-token",
            http_transport=httpx.MockTransport(handler),
        )
        providers.append(provider)
        return provider

    if http_rejection:
        with pytest.raises(TransportError):
            run_probe(run["run_id"], run["authorization_sha256"], provider_factory=factory)
        with connect() as db:
            record = json.loads(
                db.execute("SELECT record FROM harness_calls WHERE run_id=?", (run["run_id"],)).fetchone()[0]
            )
        from pathlib import Path

        detail = Path(record["provider_error_file"]).read_text(encoding="utf-8")
        assert "unsupported schema" in detail and "fixture-token" not in detail and "[redacted]" in detail
        return
    result = run_probe(run["run_id"], run["authorization_sha256"], provider_factory=factory)
    assert result["identity"]["human_reviewed"] is False
    assert len(StageProvider.requests) == 2
    assert providers[0].client.is_closed
    assert providers[0].client.timeout.read == 300


def test_confirmation_mismatch_never_contacts_provider(prepared):
    run = register_prepared(prepared)
    with pytest.raises(DomainError, match="确认无效"):
        run_probe(
            run["run_id"], "incorrect", provider_factory=lambda *a, **k: pytest.fail("provider constructed")
        )
    assert row(run["run_id"])["state"] == "awaiting_confirmation"


def test_changed_evidence_stops_before_upload(prepared):
    run = register_prepared(prepared)
    with (prepared / "tracks.json").open("a", encoding="utf-8") as stream:
        stream.write(" ")
    with pytest.raises(DomainError, match="证据已改变"):
        run_probe(
            run["run_id"],
            run["authorization_sha256"],
            provider_factory=lambda *a, **k: pytest.fail("provider constructed"),
        )


def test_original_confirmation_cannot_authorize_changed_range(prepared):
    run = register_prepared(prepared)
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
        snapshot["plan"]["source_end_seconds"] += 20
        snapshot["plan"]["chunks"][0]["end_frame"] += 600
        db.execute("UPDATE analysis_runs SET snapshot=? WHERE id=?", (encode(snapshot), run["run_id"]))
    with pytest.raises(DomainError, match="确认无效"):
        run_probe(
            run["run_id"],
            run["authorization_sha256"],
            provider_factory=lambda *a, **k: pytest.fail("provider constructed"),
        )


def test_known_pre_dispatch_failure_resumes_same_request_without_reupload(prepared, monkeypatch):
    import mouse_harness.harness_session as session_module

    run = register_prepared(prepared)
    original = session_module.reserve_estimate

    def old_cutoff(*args, **kwargs):
        raise DomainError("observed old token cutoff", "TOKEN_LIMIT")

    monkeypatch.setattr(session_module, "reserve_estimate", old_cutoff)
    with pytest.raises(DomainError, match="old token cutoff"):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert StageProvider.uploaded == 1 and StageProvider.requests == []
    monkeypatch.setattr(session_module, "reserve_estimate", original)
    result = run_probe(
        run["run_id"], run["authorization_sha256"], provider_factory=StageProvider, resume_pre_dispatch=True
    )
    assert result["identity"]["human_reviewed"] is False
    assert StageProvider.uploaded == 1 and len(StageProvider.requests) == 2
    with pytest.raises(DomainError, match="不能自动重跑"):
        run_probe(
            run["run_id"],
            run["authorization_sha256"],
            provider_factory=StageProvider,
            resume_pre_dispatch=True,
        )


def test_explicit_known_rejection_diagnostic_consumes_remaining_allowance(prepared, monkeypatch):
    run = register_prepared(prepared)
    original = StageProvider.generate

    def reject(self, payload):
        original(self, payload)
        raise TransportError("http_error_no_retry", 400)

    monkeypatch.setattr(StageProvider, "generate", reject)
    with pytest.raises(TransportError):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    monkeypatch.setattr(StageProvider, "generate", original)
    with pytest.raises(DomainError, match="调用上限"):
        run_probe(
            run["run_id"],
            run["authorization_sha256"],
            provider_factory=StageProvider,
            diagnose_rejection=True,
        )
    assert len(StageProvider.requests) == 2 and StageProvider.uploaded == 1
    assert not (prepared / "tracks.corrected.json").exists()
    with pytest.raises(DomainError, match="不能自动重跑"):
        run_probe(
            run["run_id"],
            run["authorization_sha256"],
            provider_factory=StageProvider,
            diagnose_rejection=True,
        )
    assert len(StageProvider.requests) == 2


@pytest.mark.parametrize("scenario, expected", [("reject", "interrupted"), ("unknown", "outcome_unknown")])
def test_review_rejection_or_unknown_never_commits_or_retries(prepared, scenario, expected):
    run = register_prepared(prepared)
    StageProvider.scenario = scenario
    with pytest.raises(DomainError if scenario == "reject" else TransportError):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert len(StageProvider.requests) == 2
    assert row(run["run_id"])["state"] == expected
    assert not (prepared / "tracks.corrected.json").exists()
    with connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM harness_identities WHERE run_id=?", (run["run_id"],)).fetchone()[
                0
            ]
            == 0
        )
    with pytest.raises(DomainError, match="不能自动重跑"):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert len(StageProvider.requests) == 2


def test_insufficient_budget_stops_before_generation(prepared):
    path = prepared / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot["budget_usd"] = 0.01
    path.write_text(encode(snapshot), encoding="utf-8")
    run = register_prepared(prepared)
    with pytest.raises(DomainError, match="预算不足"):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert StageProvider.requests == []
    assert row(run["run_id"])["reserved_usd"] == 0


def test_observed_dynamic_overrun_is_budget_pause_without_continuation(prepared):
    run = register_prepared(prepared)
    StageProvider.scenario = "overrun"
    with pytest.raises(DomainError, match="超过本次预留"):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    result = row(run["run_id"])
    assert result["state"] == "budget_paused" and result["cost_usd"] > 0
    assert result["reserved_usd"] == 0 and len(StageProvider.requests) == 1
    assert not (prepared / "tracks.corrected.json").exists()


def test_static_id_probe_unbounded_budget_keeps_accounting_and_two_call_limit(prepared):
    path = prepared / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot.update(budget_usd=None, budget_policy="unbounded_user_authorized")
    snapshot["plan"].update(sampling_fps=24, preflight_sampling_fps=24, max_output_tokens=32768)
    snapshot["plan"]["provider_profile"]["media_processing"] = "STATIC"
    path.write_text(encode(snapshot), encoding="utf-8")
    run = register_prepared(prepared)
    StageProvider.scenario = "overrun"
    result = run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert result["identity"]["human_reviewed"] is False
    stored = row(run["run_id"])
    assert stored["state"] == "completed" and stored["cost_usd"] > 0.3
    assert stored["reserved_usd"] == 0 and len(StageProvider.requests) == 2
    for payload in StageProvider.requests:
        media = payload["contents"][0]["parts"][0]
        assert media["mediaProcessing"] == "STATIC" and media["videoMetadata"]["fps"] == 24
        assert payload["generationConfig"]["maxOutputTokens"] == 32768
        assert StageProvider.context(payload)["video_sampling_policy"] == "fixed_declared_fps"
    with pytest.raises(DomainError, match="不能自动重跑"):
        run_probe(run["run_id"], run["authorization_sha256"], provider_factory=StageProvider)
    assert len(StageProvider.requests) == 2


def test_null_budget_requires_explicit_unbounded_policy(prepared):
    path = prepared / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot["budget_usd"] = None
    path.write_text(encode(snapshot), encoding="utf-8")
    with pytest.raises(DomainError, match="计划不一致"):
        register_prepared(prepared)
    assert not StageProvider.requests and StageProvider.uploaded == 0
