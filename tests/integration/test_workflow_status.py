import json

from test_conversation_api import prepared as prepared, reset_fake as reset_fake, start, FakeProvider
from test_clip_export import material as material, media_tools as media_tools

from mouse_harness import analysis_worker
from mouse_harness.store import connect, encode


def test_workflow_target_not_presented_as_executed(client):
    response = client.get("/api/v1/harness/workflow")
    assert response.status_code == 200
    data = response.json()
    assert data["configured_profile"]["api_version"] == "v1beta1"
    assert data["configured_profile"]["media_processing"] == "AGENTIC"
    assert data["full_identity_workflow_ready"] is True
    assert data["multi_turn_video_continuation_ready"] is True
    assert data["last_run"] is None and data["native_agentic_live_runs_completed"] == 0
    stages = {stage["id"]: stage for stage in data["target_stages"]}
    assert data["identity_policy"] == "preserve_visual_ids"
    assert "identity_commit" not in stages and "identity_repair" not in stages
    assert stages["refine"]["status"] == "implemented"
    assert client.get("/api/v1/harness/workflow?conversation_id=missing").status_code == 404


def test_ledger_workflow_reports_candidate_success_without_identity_or_cloud_claim(client, prepared):
    conv, plan = prepared
    assert plan["provider_profile"]["api_version"] == "v1beta1" and plan["sampling_fps"] is None
    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(FakeProvider)
    data = client.get("/api/v1/harness/workflow", params={"conversation_id": conv["id"]}).json()
    assert data["native_agentic_live_runs_completed"] == 0
    run = data["last_run"]
    assert run["execution_mode"] == "test_transport" and run["artifacts"] == 1
    assert run["provider_profile"]["api_version"] == "v1beta1"
    assert run["identity_repaired"] is False and run["application_refine_loop_executed"] is False
    assert all(stage["status"] == "passed" for stage in run["stages"])


def test_obsolete_plan_requires_new_confirmation_without_changing_old_snapshot(client, prepared):
    _, plan = prepared
    with connect() as db:
        legacy = dict(plan)
        legacy.pop("provider_profile")
        db.execute("UPDATE conversation_plans SET content=? WHERE id=?", (encode(legacy), plan["id"]))
    response = start(client, prepared)
    assert response.status_code == 409 and response.json()["error_code"] == "PLAN_CONFLICT"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM analysis_runs").fetchone()[0] == 0


def test_old_history_is_not_relabelled_with_current_beta_settings(client, prepared):
    conv, _ = prepared
    run = start(client, prepared).json()
    with connect() as db:
        row = db.execute("SELECT snapshot,record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
        snapshot, record = json.loads(row[0]), json.loads(row[1])
        snapshot.pop("provider_profile")
        snapshot["plan"].pop("provider_profile")
        record.pop("provider_profile")
        db.execute(
            "UPDATE analysis_runs SET snapshot=?,record=?,state='failed' WHERE id=?",
            (encode(snapshot), encode(record), run["id"]),
        )
    history = client.get("/api/v1/harness/workflow", params={"conversation_id": conv["id"]}).json()[
        "last_run"
    ]
    assert history["provider_profile"] is None and history["profile_recorded"] is False
    assert history["provider_calls"] == 0


def test_already_queued_legacy_job_keeps_its_original_static_route(client, prepared):
    conv, _ = prepared
    run = start(client, prepared).json()
    with connect() as db:
        row = db.execute("SELECT snapshot,record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
        snapshot, record = json.loads(row[0]), json.loads(row[1])
        snapshot.pop("provider_profile")
        snapshot["plan"].pop("provider_profile")
        snapshot["plan"]["sampling_fps"] = 6
        snapshot["plan"].pop("preflight_sampling_fps")
        record.pop("provider_profile")
        db.execute(
            "UPDATE analysis_runs SET snapshot=?,record=? WHERE id=?",
            (encode(snapshot), encode(record), run["id"]),
        )

    class LegacyProvider(FakeProvider):
        def __init__(self, settings, *, profile):
            assert profile["api_version"] == "v1" and profile["media_processing"] == "STATIC"
            super().__init__(settings, profile=profile)

        def generate(self, payload):
            part = payload["contents"][0]["parts"][0]
            assert "mediaProcessing" not in part and part["videoMetadata"]["fps"] == 6
            return super().generate(payload)

    assert analysis_worker.process_one(LegacyProvider)
    data = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert data["state"] == "completed"
    assert data["provider_profile"]["api_version"] == "v1"
    with connect() as db:
        original = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
    assert "provider_profile" not in original


def test_agentic_tool_usage_exceeds_budget_stops_before_next_block(client, prepared):
    conv, plan = prepared
    two_chunks = {
        **plan,
        "chunk_count": 2,
        "max_generation_calls": 2,
        "chunks": [
            {"index": 0, "core_start": 0, "core_end": 6, "start_frame": 0, "end_frame": 12},
            {"index": 1, "core_start": 6, "core_end": 12, "start_frame": 0, "end_frame": 12},
        ],
    }
    with connect() as db:
        db.execute("UPDATE conversation_plans SET content=? WHERE id=?", (encode(two_chunks), plan["id"]))

    class ToolUsageProvider(FakeProvider):
        generated = 0
        uploaded = 0

        def generate(self, payload):
            body = super().generate(payload)
            body["usageMetadata"]["toolUsePromptTokenCount"] = 80000
            return body

    assert start(client, prepared).status_code == 200
    assert analysis_worker.process_one(ToolUsageProvider)
    run = client.get(f"/api/v1/conversations/{conv['id']}").json()["runs"][0]
    assert run["state"] == "budget_paused" and run["coverage_seconds"] == 1
    assert run["estimated_cost_usd"] > 0.1 and run["reserved_usd"] == 0
    assert ToolUsageProvider.generated == ToolUsageProvider.uploaded == 1
    assert analysis_worker.process_one(ToolUsageProvider) is False
