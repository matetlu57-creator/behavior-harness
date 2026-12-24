import io
import json
import zipfile
import shutil

import pytest

from test_clip_export import material as material, media_tools as media_tools

from mouse_harness import analysis_worker
from mouse_harness.config import data_root
from mouse_harness.gcs_transport import TransportError, prepare_config
from mouse_harness.store import connect


@pytest.fixture
def prepared(client, material, monkeypatch):
    # These regressions deliberately exercise frozen pre-identity candidate jobs.
    # New identity-first plans have a separate staged provider/acceptance suite.
    from mouse_harness import conversation_api

    original = conversation_api.make_plan

    def legacy_plan(*args, **kwargs):
        plan, reply = original(*args, **kwargs)
        if plan:
            plan.pop("workflow", None)
            plan.pop("system_prompts", None)
            plan["max_generation_calls"] = plan["chunk_count"]
            plan["default_budget_usd"] = 0.1
        return plan, reply

    monkeypatch.setattr(conversation_api, "make_plan", legacy_plan)
    prepare_config("project-12345", data_root() / "cloud_storage.json")
    conv = client.post("/api/v1/conversations", json={}).json()
    registered = client.post(
        f"/api/v1/projects/{conv['project_id']}/inputs",
        json={"paths": [str(material[key]) for key in ("video", "tracks", "metadata")]},
    ).json()
    attached = client.post(
        f"/api/v1/conversations/{conv['id']}/attachments", json={"input_id": registered["id"]}
    )
    assert attached.status_code == 200, attached.text
    planned = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": "找出理毛和站立，前2秒，每段1秒", "request_id": "message-test-123"},
    )
    assert planned.status_code == 200, planned.text
    return conv, planned.json()["plans"][-1]


def start(client, prepared, **changes):
    conv, plan = prepared
    body = {
        "plan_id": plan["id"],
        "budget_usd": 0.1,
        "authorize_cloud": True,
        "request_id": "analysis-request-123",
    }
    return client.post(f"/api/v1/conversations/{conv['id']}/runs", json={**body, **changes})


class FakeProvider:
    mode = "test_transport"
    generated = 0
    uploaded = 0
    failure = None

    def __init__(self, settings, *, profile=None):
        self.settings = settings
        self.profile = profile

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def upload(self, path, run_id, attempt_id, before):
        assert path.is_file()
        uri = f"gs://{self.settings['bucket_name']}/conversation-analysis/{run_id}/{attempt_id}.mp4"
        before(uri)
        type(self).uploaded += 1
        return uri

    def count(self, payload, **kwargs):
        assert payload["contents"][0]["parts"][0]["fileData"]["fileUri"].startswith("gs://")
        return 1000

    def generate(self, payload):
        type(self).generated += 1
        if self.failure:
            raise self.failure
        context = json.loads(payload["contents"][0]["parts"][1]["text"].rsplit("\n", 1)[1])
        body = {
            "candidates": [
                {
                    "behavior_id": "Grooming",
                    "start_seconds": 0.5,
                    "end_seconds": 1.0,
                    "onset_uncertainty": [0.4, 0.6],
                    "offset_uncertainty": [0.9, 1.1],
                    "visual_track_ids": [1],
                    "participants_complete": True,
                    "confidence": "low",
                    "evidence_id": context["evidence_id"],
                    "visible_evidence_summary": "软件协议测试候选，不是模型或动物行为结论。",
                }
            ],
            "coverage": [
                {
                    "behavior_id": item["definition"]["behavior_id"],
                    "decision": "candidates"
                    if item["definition"]["behavior_id"] == "Grooming"
                    else "no_event_observed",
                    "notes": "模拟供应商协议测试",
                }
                for item in context["behaviors"]
            ],
        }
        return {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": json.dumps(body, ensure_ascii=False)}]},
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 50,
                "thoughtsTokenCount": 20,
                "totalTokenCount": 999999,
            },
        }


@pytest.fixture(autouse=True)
def reset_fake():
    FakeProvider.uploaded = FakeProvider.generated = 0
    FakeProvider.failure = None


def test_conversation_planning_confirmation_is_durable_idempotent_scoped(client, prepared):
    conv, plan = prepared
    assert plan["behavior_names"] == ["理毛", "站立"]
    assert plan["source_start_seconds"] == 0 and plan["source_end_seconds"] == 2
    assert plan["chunk_count"] == 1
    assert start(client, prepared, authorize_cloud=False).status_code == 422
    run = start(client, prepared)
    assert run.status_code == 200, run.text
    assert start(client, prepared).json()["id"] == run.json()["id"]
    assert start(client, prepared, budget_usd=0.2).status_code == 409
    assert start(client, prepared, request_id="another-request-123").status_code == 409
    current = client.get(f"/api/v1/conversations/{conv['id']}").json()
    assert current["messages"][2]["request_id"] == "message-test-123"
    assert current["runs"][0]["provider_calls"] == 0
    assert FakeProvider.generated == FakeProvider.uploaded == 0


def test_injected_protocol_to_real_four_file_crop_is_not_real_model_proof(client, prepared):
    conv, _ = prepared
    response = start(client, prepared)
    assert response.status_code == 200, response.text
    assert analysis_worker.process_one(FakeProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "completed", run
    assert run["execution_mode"] == "test_transport"
    coverage = {item["behavior_id"]: item["decisions"] for item in run["behavior_coverage"]}
    assert coverage == {"Grooming": ["candidates"], "Rearing": ["no_event_observed"]}
    assert run["coverage_seconds"] == 2 and run["provider_calls"] == 1
    assert run["estimated_cost_usd"] == pytest.approx(0.002025)
    assert FakeProvider.generated == FakeProvider.uploaded == 1
    artifact = run["artifacts"][0]
    assert artifact["duration_seconds"] == 1
    with zipfile.ZipFile(io.BytesIO(client.get("/api/v1" + artifact["download_url"]).content)) as archive:
        assert set(archive.namelist()) == {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}
        assert archive.testzip() is None
        annotation = json.loads(archive.read("annotation.json"))
        metadata = json.loads(archive.read("metadata.json"))
        tracks = json.loads(archive.read("tracks.json"))
    assert annotation["annotation_origin"] == "integration_test_fixture"
    assert annotation["behavior_result_status"] == "test_fixture_candidate"
    assert annotation["analysis_provenance"]["run_id"] == run["id"]
    assert annotation["role_assignment_status"] == "unassigned"
    assert len(tracks) == metadata["clip"]["frame_count"] == 6
    assert client.get("/api/v1" + artifact["preview_url"]).headers["content-type"].startswith("video/mp4")


def test_unknown_generation_keeps_reservation_and_new_plan_cannot_reset_scope(client, prepared):
    conv, _ = prepared
    FakeProvider.failure = TransportError("request_outcome_unknown_no_retry")
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "outcome_unknown" and run["reserved_usd"] > 0
    assert run["coverage_seconds"] == 0 and FakeProvider.generated == 1
    assert analysis_worker.process_one(FakeProvider) is False
    next_plan = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": "再找理毛", "request_id": "second-message-123"},
    ).json()["plans"][-1]
    denied = client.post(
        f"/api/v1/conversations/{conv['id']}/runs",
        json={
            "plan_id": next_plan["id"],
            "budget_usd": 0.2,
            "authorize_cloud": True,
            "request_id": "second-analysis-123",
        },
    )
    assert denied.status_code == 409 and denied.json()["error_code"] == "OUTCOME_UNKNOWN_SCOPE"


def test_insufficient_budget_is_not_negative_and_dispatches_nothing(client, prepared):
    conv, _ = prepared
    assert start(client, prepared, budget_usd=0.01).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "budget_paused" and run["coverage_seconds"] == 0
    assert FakeProvider.generated == FakeProvider.uploaded == 0
    assert "未上传" in run["error_message"]


def test_cancel_after_reservation_releases_only_known_undispatched_reservation(client, prepared, monkeypatch):
    conv, _ = prepared
    run = start(client, prepared).json()
    original = analysis_worker._reserve

    def stop_after_reserve(*args):
        original(*args)
        assert (
            client.post(f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/cancel", json={}).status_code
            == 200
        )

    monkeypatch.setattr(analysis_worker, "_reserve", stop_after_reserve)
    assert analysis_worker.process_one(FakeProvider)
    result = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert result["state"] == "cancelled" and result["reserved_usd"] == 0
    assert FakeProvider.generated == 0
    workflow = client.get("/api/v1/harness/workflow", params={"conversation_id": conv["id"]}).json()
    stages = {item["id"]: item["status"] for item in workflow["last_run"]["stages"]}
    assert stages["budget"] == "passed" and stages["candidate"] == "pending"


def test_interrupted_dispatch_is_never_requeued(client, prepared):
    conv, _ = prepared
    run = start(client, prepared).json()
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='analyzing',reserved_usd=0.05 WHERE id=?", (run["id"],))
        db.execute(
            "INSERT INTO analysis_attempts VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "a" * 32,
                run["id"],
                0,
                "generation_dispatched",
                json.dumps({"chunk": {"start_frame": 0, "end_frame": 12}}),
                0.05,
                None,
                "stamp",
                "stamp",
            ),
        )
    analysis_worker.recover_interrupted()
    result = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert result["state"] == "outcome_unknown" and result["reserved_usd"] == 0.05
    assert analysis_worker.process_one(FakeProvider) is False


def next_plan(client, conv, text="找理毛，前2秒"):
    result = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": text, "request_id": "another-message-123"},
    )
    assert result.status_code == 200, result.text
    return result.json()["plans"][-1]


def test_queued_overlap_is_blocked_after_first_request_becomes_unknown(client, prepared):
    conv, _ = prepared
    assert start(client, prepared).status_code == 200
    plan = next_plan(client, conv)
    assert start(client, (conv, plan), request_id="second-run-123").status_code == 200
    FakeProvider.failure = TransportError("request_outcome_unknown_no_retry")
    assert analysis_worker.process_one(FakeProvider)
    assert analysis_worker.process_one(FakeProvider)
    runs = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"]
    assert [item["state"] for item in runs] == ["outcome_unknown", "blocked_unknown_scope"]
    assert FakeProvider.uploaded == FakeProvider.generated == 1


def test_renamed_video_and_reordered_input_cannot_reset_unknown_scope(client, prepared, material):
    FakeProvider.failure = TransportError("request_outcome_unknown_no_retry")
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    renamed = material["video"].with_name("renamed.mp4")
    shutil.copyfile(material["video"], renamed)
    conv = client.post("/api/v1/conversations", json={}).json()
    registration = client.post(
        f"/api/v1/projects/{conv['project_id']}/inputs",
        json={"paths": [str(material["metadata"]), str(renamed), str(material["tracks"])]},
    )
    assert registration.status_code == 200, registration.text
    attached = client.post(
        f"/api/v1/conversations/{conv['id']}/attachments", json={"input_id": registration.json()["id"]}
    )
    assert attached.status_code == 200, attached.text
    plan = next_plan(client, conv)
    denied = start(client, (conv, plan))
    assert denied.status_code == 409 and denied.json()["error_code"] == "OUTCOME_UNKNOWN_SCOPE"


def test_cancel_at_upload_callback_prevents_media_post(client, prepared):
    conv, _ = prepared
    run = start(client, prepared).json()

    class CancelAtUpload(FakeProvider):
        def upload(self, *args):
            assert (
                client.post(
                    f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/cancel", json={}
                ).status_code
                == 200
            )
            return super().upload(*args)

    assert analysis_worker.process_one(CancelAtUpload)
    result = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert result["state"] == "cancelled" and result["reserved_usd"] == 0
    assert CancelAtUpload.uploaded == CancelAtUpload.generated == 0


@pytest.mark.parametrize("invalid_result", [True, False])
def test_missing_usage_stays_unknown_despite_validation_or_export_failure(
    client, prepared, monkeypatch, invalid_result
):
    conv, _ = prepared

    class MissingUsage(FakeProvider):
        def generate(self, payload):
            body = super().generate(payload)
            body.pop("usageMetadata")
            if invalid_result:
                body["candidates"][0]["content"]["parts"][0]["text"] = "invalid-json"
            return body

    def fail_export(*args, **kwargs):
        raise OSError("test export failure")

    monkeypatch.setattr(analysis_worker, "publish_candidates", fail_export)
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(MissingUsage)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "outcome_unknown" and run["reserved_usd"] > 0
    assert run["estimated_cost_usd"] is None
    assert start(client, (conv, next_plan(client, conv)), request_id="second-run-123").status_code == 409
    assert MissingUsage.generated == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
def test_explicit_http_rejection_is_recorded_without_permanent_unknown_lock(client, prepared, status):
    conv, _ = prepared
    FakeProvider.failure = TransportError("http_error_no_retry", status)
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "failed" and run["reserved_usd"] == 0
    with connect() as db:
        attempt = db.execute(
            "SELECT state,record FROM analysis_attempts WHERE run_id=?", (run["id"],)
        ).fetchone()
    assert attempt[0] == "failed_http_response"
    assert json.loads(attempt[1])["generation_http_status"] == status
    assert FakeProvider.generated == 1 and analysis_worker.process_one(FakeProvider) is False
    # Retrying requires a new visible plan and a separate confirmation; it is never automatic.
    assert start(client, (conv, next_plan(client, conv)), request_id="next-confirmed-123").status_code == 200


def test_index_failure_recovers_complete_files_without_model_or_crop_retry(client, prepared, monkeypatch):
    conv, _ = prepared
    original = analysis_worker.audit

    def fail_index(db, action, *args):
        if action == "publish_conversation_candidate":
            raise OSError("test index transaction failure")
        return original(db, action, *args)

    monkeypatch.setattr(analysis_worker, "audit", fail_index)
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "failed" and run["artifacts"] == [] and run["recovery_url"]
    response = client.post("/api/v1" + run["recovery_url"], json={})
    assert response.status_code == 200, response.text
    recovered = response.json()
    assert recovered["state"] == "failed" and len(recovered["artifacts"]) == 1
    assert client.post("/api/v1" + run["recovery_url"], json={}).json()["artifacts"] == recovered["artifacts"]
    assert FakeProvider.generated == 1
    archive = client.get("/api/v1" + recovered["artifacts"][0]["download_url"])
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        assert len(bundle.namelist()) == 4 and bundle.testzip() is None


def test_recovery_cannot_race_active_publication(client, prepared, monkeypatch):
    conv, _ = prepared
    run = start(client, prepared).json()
    original = analysis_worker.write_receipt

    def recover_while_active(path, record):
        original(path, record)
        result = client.post(
            f"/api/v1/conversations/{conv['id']}/runs/{run['id']}/recover-artifacts", json={}
        )
        assert result.status_code == 409 and result.json()["error_code"] == "RUN_ACTIVE"

    monkeypatch.setattr(analysis_worker, "write_receipt", recover_while_active)
    assert analysis_worker.process_one(FakeProvider)
    result = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert result["state"] == "completed" and len(result["artifacts"]) == 1


def test_progress_question_does_not_create_new_plan_or_paid_dispatch(client, prepared):
    conv, plan = prepared
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"text": "进度怎么样？", "request_id": "status-message-123"},
    )
    assert response.status_code == 200
    assert response.json()["plans"][-1]["id"] == plan["id"]
    assert "还没有开始分析" in response.json()["messages"][-1]["content"]
    assert FakeProvider.generated == FakeProvider.uploaded == 0


def test_opaque_video_context_is_preserved_and_profile_is_bound_to_export(client, prepared):
    conv, _ = prepared

    class OpaqueProvider(FakeProvider):
        def generate(self, payload):
            body = super().generate(payload)
            body["candidates"][0]["content"]["parts"].insert(
                0, {"step_list": {"opaque_context": "preserve-exactly-not-a-tool-command"}}
            )
            body["opaque_vendor_context"] = {"future_field": ["unchanged"]}
            return body

    result = start(client, prepared).json()
    assert analysis_worker.process_one(OpaqueProvider)
    with connect() as db:
        attempt = db.execute(
            "SELECT id,record FROM analysis_attempts WHERE run_id=?", (result["id"],)
        ).fetchone()
    root = data_root() / "analysis_evidence" / result["id"] / attempt[0]
    response = json.loads((root / "provider-response.json").read_text(encoding="utf-8"))
    context = json.loads((root / "video-context.json").read_text(encoding="utf-8"))
    assert response["candidates"][0]["content"]["parts"][0]["step_list"]["opaque_context"].startswith(
        "preserve-exactly"
    )
    assert response["opaque_vendor_context"] == {"future_field": ["unchanged"]}
    assert context["api_profile"]["api_version"] == "v1beta1"
    assert context["automatic_replay_to_other_scopes"] is False
    assert context["multi_turn_continuation_implemented"] is False
    record = json.loads(attempt[1])
    assert record["video_context_receipt_sha256"]
    view = client.get(f"/api/v1/conversations/{conv['id']}").json()
    assert view["runs"][0]["state"] == "completed"
    artifact = view["runs"][0]["artifacts"][0]
    with zipfile.ZipFile(io.BytesIO(client.get("/api/v1" + artifact["download_url"]).content)) as archive:
        annotation = json.loads(archive.read("annotation.json"))
    assert (
        annotation["analysis_provenance"]["candidate"]["sources"][0]["provider_profile"]["api_version"]
        == "v1beta1"
    )
