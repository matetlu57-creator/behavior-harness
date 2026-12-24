"""Page previews are immutable; only explicit exact consent may queue a cloud run."""

import copy
import json

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network, publish
from mouse_harness import autonomous_agent_api as agent_api, behavior_test
from mouse_harness.config import data_root
from mouse_harness.graph_definition import defaults, four_stage_draft, prompt_pack
from mouse_harness.store import connect
from mouse_harness.video_context import draft
from mouse_harness.visual_prompt_profiles import BEHAVIORS
from mouse_harness.workflow_prompts import digest


@pytest.fixture
def registered(client, offline, monkeypatch):
    conv, fixture = offline
    response = client.post(
        f"/api/v1/projects/{conv['project_id']}/inputs",
        json={"paths": [item["path"] for item in fixture["input"]["files"]]},
    )
    assert response.status_code == 200, response.text
    report = response.json()
    attached = client.post(f"/api/v1/conversations/{conv['id']}/attachments", json={"input_id": report["id"]})
    assert attached.status_code == 200, attached.text
    content = draft(four_stage_draft(defaults()))
    content["model_prompting"]["base_model"] = "gemini-3.8-flash"
    content["model_prompting"]["profiles"]["gemini-3.8-flash"]["system"] += "\nUSER_FLASH_TEXT_UNCHANGED\n"
    config = publish(client, content)
    settings = {"project_id": "fixture-project", "bucket_name": "fixture-private", "test_extra": "frozen"}
    monkeypatch.setattr(agent_api, "cloud_settings", lambda: copy.deepcopy(settings))
    queued = []

    def enqueue(conversation_id, prepared, authorization):
        queued.append((conversation_id, copy.deepcopy(prepared), copy.deepcopy(authorization)))
        return {"id": "fixture-queued-run", "state": "queued"}

    monkeypatch.setattr(behavior_test, "enqueue_autonomous", enqueue, raising=False)
    return conv, report, config, queued, settings


def preview(client, case, **changes):
    conv, report, config, *_ = case
    return client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/preview",
        json={
            "input_id": report["id"],
            "expected_config_revision": config["revision"],
            "budget_usd": None,
            **changes,
        },
    )


def confirmation(value, **changes):
    return {
        "plan_id": value["plan_id"],
        "preview_sha256": value["preview_sha256"],
        "authorize_cloud": True,
        "request_id": "user-click-confirm-123",
        **changes,
    }


def test_highest_thinking_is_frozen_in_plan_without_dispatch(client, registered):
    response = preview(client, registered, thinking_level="HIGH")
    assert response.status_code == 200, response.text
    shown = response.json()
    saved = json.loads(
        (data_root() / "autonomous_previews" / f"{shown['plan_id']}.json").read_text(encoding="utf-8")
    )
    assert shown["thinking_level"] == saved["plan"]["thinking_level"] == "HIGH"
    assert shown["provider_called"] is False and not registered[3]


def test_protocol_diagnosis_is_isolated_from_stable_main_video_system(client, registered):
    from mouse_harness.workflow_context import render_system

    response = preview(client, registered, enable_gemini_supervisor=True, enable_protocol_repair=True)
    assert response.status_code == 200, response.text
    saved = json.loads(
        (data_root() / "autonomous_previews" / f"{response.json()['plan_id']}.json").read_text(
            encoding="utf-8"
        )
    )
    plan = saved["plan"]
    assert plan["diagnostic_prompt_isolation"] == "separate_system_v1"
    context = {"behaviors": []}
    systems = [
        render_system(plan, stage, context)
        for stage in ("video_understand", "behavior_detect", "event_refine", "export_files")
    ]
    assert len(set(systems)) == 1
    assert plan["system_prompts"]["stages"]["fault_diagnose"] not in systems[0]
    assert plan["protocol_repair_prompt"] not in systems[0]
    assert plan["system_prompts"]["stages"]["behavior_detect"] in systems[0]


def test_unsupported_flash_minimal_thinking_is_rejected_before_dispatch(client, registered):
    response = preview(client, registered, thinking_level="MINIMAL")
    assert response.status_code == 422 and not registered[3]


def test_preview_freezes_published_flash_full_scope_without_queue_or_provider(client, registered):
    response = preview(client, registered)
    assert response.status_code == 200, response.text
    shown = response.json()
    conv, report, config, queued, settings = registered
    saved = json.loads(
        (data_root() / "autonomous_previews" / f"{shown['plan_id']}.json").read_text(encoding="utf-8")
    )
    plan = saved["plan"]
    assert saved["sha256"] == digest({key: value for key, value in saved.items() if key != "sha256"})
    assert shown["preview_sha256"] == saved["sha256"]
    assert plan["agent_runtime"] == "google_sdk_interactions_v1"
    assert shown["output_layout"] == plan["output_layout"] == "behavior_clip_folders_v1"
    assert shown["thinking_level"] == plan["thinking_level"] == "LOW"
    assert plan["output_contract"]["directory_layout"] == "{behavior}/{clip_id}/"
    assert plan["agent_recovery_policy"] == "known_safe_v1"
    assert plan["agent_repair_policy"] == "gemini_tools_v1"
    assert "report_run_failure" in plan["workflow"]["tool_names"]
    assert plan["budget_usd"] is None and plan["max_generation_calls"] is None
    assert plan["model_transport"] == "stream_generate_content_v1"
    assert plan["workflow"]["version"] == behavior_test.VERSION
    assert plan["workflow"]["limits"] == config["content"]["limits"]
    assert plan["cloud_settings"] == settings
    assert plan["pricing"] == shown["pricing"]
    assert plan["system_prompts"] == prompt_pack(config["content"], config["revision"])
    assert plan["provider_profile"]["model"] == shown["model"] == "gemini-3.8-flash"
    assert {item["content"]["behavior_id"] for item in plan["behaviors"]} == set(BEHAVIORS)
    assert plan["start_frame"] == 0 and plan["end_frame"] == report["frame_count"]
    assert shown["range_seconds"] == [0, report["frame_count"] / report["declared_clip"]["fps"]]
    assert shown["provider_called"] is False and shown["queued"] is False and not queued
    assert "test_extra" not in shown["cloud_destination"]
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM conversation_plans").fetchone()[0] == 0
        assert (
            json.loads(
                db.execute("SELECT content FROM graph_configs ORDER BY revision DESC LIMIT 1").fetchone()[0]
            )
            == config["content"]
        )
    assert saved["input_report"]["id"] == report["id"] and plan["conversation_id"] == conv["id"]


def test_exact_user_confirmation_only_delegates_enqueue_with_server_frozen_fields(client, registered):
    shown = preview(client, registered, budget_usd=1.0).json()
    conv, _, _, queued, _ = registered
    path = data_root() / "autonomous_previews" / f"{shown['plan_id']}.json"
    frozen = path.read_bytes()
    response = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/confirm", json=confirmation(shown)
    )
    assert response.status_code == 200, response.text
    assert response.json()["run"] == {"id": "fixture-queued-run", "state": "queued"}
    assert len(queued) == 1 and queued[0][0] == conv["id"]
    assert queued[0][1]["plan"]["budget_usd"] == 1.0
    assert queued[0][2] == {key: value for key, value in confirmation(shown).items() if key != "plan_id"}
    assert path.read_bytes() == frozen


def test_real_enqueue_creates_one_queued_snapshot_without_running_provider(client, registered, monkeypatch):
    from mouse_harness.autonomous_agent import enqueue

    monkeypatch.setattr(behavior_test, "enqueue_autonomous", enqueue)
    shown = preview(client, registered).json()
    path = f"/api/v1/conversations/{registered[0]['id']}/autonomous-agent/confirm"
    response = client.post(path, json=confirmation(shown))
    assert response.status_code == 200, response.text
    run = response.json()["run"]
    assert run["state"] == "queued" and run["provider_calls"] == 0
    duplicate = client.post(path, json=confirmation(shown))
    assert duplicate.status_code == 200 and duplicate.json()["run"]["id"] == run["id"]
    with connect() as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM harness_calls").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM graph_calls").fetchone()[0] == 0
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
    assert snapshot["prepared_evidence"] is None
    assert snapshot["plan"]["agent_runtime"] == "google_sdk_interactions_v1"
    assert snapshot["plan"]["pricing"] == shown["pricing"]
    assert snapshot["plan"]["system_prompts"]["sha256"] == shown["prompt_sha256"]


@pytest.mark.parametrize(
    "change",
    ["wrong_hash", "no_consent", "scope_injection", "other_conversation", "changed_input", "changed_file"],
)
def test_changed_or_unconfirmed_preview_cannot_queue(client, registered, change):
    shown = preview(client, registered).json()
    conv, _, _, queued, _ = registered
    body = confirmation(shown)
    conversation_id = conv["id"]
    if change == "wrong_hash":
        body["preview_sha256"] = "0" * 64
    elif change == "no_consent":
        body["authorize_cloud"] = False
    elif change == "scope_injection":
        body["budget_usd"] = None
    elif change == "other_conversation":
        conversation_id = client.post("/api/v1/conversations", json={"title": "Other"}).json()["id"]
    elif change == "changed_input":
        with connect() as db:
            db.execute("UPDATE conversations SET input_id=NULL WHERE id=?", (conv["id"],))
    else:
        path = data_root() / "autonomous_previews" / f"{shown['plan_id']}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["plan"]["budget_usd"] = 1.0
        path.write_text(json.dumps(saved), encoding="utf-8")
    response = client.post(f"/api/v1/conversations/{conversation_id}/autonomous-agent/confirm", json=body)
    assert response.status_code in {409, 422}, response.text
    assert not queued


def test_unknown_locks_are_visible_and_rechecked_before_confirmation(client, registered, monkeypatch):
    lock = {
        "table": "harness_calls",
        "call_id": "old-unknown",
        "run_id": "old-run",
        "cost_usd": None,
        "reserved_usd": 0.2,
    }
    monkeypatch.setattr(agent_api, "overlapping_unknown_calls", lambda db, plan: [lock])
    shown = preview(client, registered).json()
    assert shown["unknown_calls"] == [lock] and shown["can_confirm"] is False
    monkeypatch.setattr(agent_api, "overlapping_unknown_calls", lambda db, plan: [])
    fresh = preview(client, registered).json()
    assert fresh["can_confirm"] is True
    monkeypatch.setattr(agent_api, "overlapping_unknown_calls", lambda db, plan: [lock])
    response = client.post(
        f"/api/v1/conversations/{registered[0]['id']}/autonomous-agent/confirm", json=confirmation(fresh)
    )
    assert response.status_code == 409 and response.json()["error_code"] == "RUN_UNKNOWN_SCOPE"
    assert not registered[3]


@pytest.mark.parametrize(
    "change", ["argon", "flat_output", "legacy_workflow", "stale_revision", "fixture_input"]
)
def test_preview_requires_published_flash_agent_configuration_and_registered_source(
    client, registered, change
):
    conv, report, config, queued, _ = registered
    changes = {}
    if change in {"argon", "flat_output"}:
        content = copy.deepcopy(config["content"])
        if change == "argon":
            content["model_prompting"]["base_model"] = "gemini-4-argon"
        else:
            content.pop("output_layout")
        current = publish(client, content)
        changes["expected_config_revision"] = current["revision"]
    elif change == "legacy_workflow":
        current = publish(client, four_stage_draft(defaults()))
        changes["expected_config_revision"] = current["revision"]
    elif change == "stale_revision":
        changes["expected_config_revision"] = config["revision"] + 1
    else:
        current = client.post(f"/api/v1/conversations/{conv['id']}/graph-fixture", json={}).json()
        changes["input_id"] = current["input"]["id"]
    response = preview(client, registered, **changes)
    assert response.status_code == 409, response.text
    assert not queued
    assert not (data_root() / "autonomous_previews").exists()


def test_old_flat_preview_requires_new_categorized_plan_before_confirmation(client, registered):
    shown = preview(client, registered).json()
    path = data_root() / "autonomous_previews" / f"{shown['plan_id']}.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["plan"].pop("output_layout")
    saved["sha256"] = digest({k: v for k, v in saved.items() if k != "sha256"})
    path.write_text(json.dumps(saved), encoding="utf-8")
    response = client.post(
        f"/api/v1/conversations/{registered[0]['id']}/autonomous-agent/confirm",
        json=confirmation({**shown, "preview_sha256": saved["sha256"]}),
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "AUTONOMOUS_CONFIG_REQUIRED"
    assert not registered[3]
