"""Base-model prompt freezing and an actual visual-only request boundary, offline."""

import io
import json
import zipfile

import pytest

from test_langgraph_workflow import (
    offline as offline,
    no_network as no_network,
    publish,
    prepare,
    confirm,
    latest,
)
from mouse_harness import analysis_worker
from mouse_harness.candidate_provider import pricing_snapshot
from mouse_harness.domain import DomainError
from mouse_harness.conversation_intent import definitions, parse_intent
from mouse_harness.graph_definition import defaults, validate
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.provider_profile import current_profile, model_base, validate_profile
from mouse_harness.store import connect
from mouse_harness.visual_prompt_profiles import BEHAVIORS, MODELS, presets
from mouse_harness.flash_review_prompts import ROLE as FLASH_ROLE, BEHAVIORS as FLASH_REVIEW
from test_batch_workflow import made, freeze, start, drain, get


@pytest.mark.parametrize("model", MODELS)
def test_model_specific_visual_prompts_are_frozen_and_only_selected_stage_is_sent(client, offline, model):
    response = client.get("/api/v1/graph/model-prompt-presets")
    assert response.status_code == 200 and response.json()["provider_called"] is False
    content = defaults()
    content["model_prompting"] = response.json()["model_prompting"]
    content["model_prompting"]["base_model"] = model
    profile = content["model_prompting"]["profiles"][model]
    profile["system"] += "\nUSER_INITIAL_ROLE_PURPOSE\n"
    profile["behaviors"]["Grooming"]["behavior_prompts"]["detect"] += "\nSELECTED_DETECT_ONLY\n"
    profile["behaviors"]["Grooming"]["behavior_prompts"]["refine"] += "\nSELECTED_REFINE_ONLY\n"
    other = next(m for m in MODELS if m != model)
    content["model_prompting"]["profiles"][other]["system"] += "\nOTHER_MODEL_NEVER_SENT\n"
    publish(client, content)
    run = prepare(client, offline, text="找理毛，前2秒，每段2秒")
    # Later editor publication cannot alter an already frozen run/profile.
    profile["system"] += "\nLATER_EDIT_NEVER_SENT\n"
    publish(client, content)
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert result["graph_model_calls"] == 2 and result["provider_calls"] == 0
    assert result["identity_revisions"] == 0
    with connect() as db:
        snap = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
        records = [
            json.loads(r[0])
            for r in db.execute("SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["id"],))
        ]
    plan = snap["plan"]
    assert plan["analysis_basis"] == "video_pixels_only"
    assert plan["provider_profile"]["model"] == plan["system_prompts"]["base_model"] == model
    assert plan["workflow"]["tool_names"] == ["read_task_memory", "request_evidence"]
    assert plan["behaviors"][0]["content"]["participant_count"] == {"min": 1, "max": 1}
    for index, record in enumerate(records):
        payload = record["payload"]
        system = payload["systemInstruction"]["parts"][0]["text"]
        assert "USER_INITIAL_ROLE_PURPOSE" in system
        assert (FLASH_ROLE in system) is (model == "gemini-3.8-flash")
        if model == "gemini-3.8-flash":
            field = "detect" if index == 0 else "refine"
            assert FLASH_REVIEW["Grooming"][field] in system
        assert "OTHER_MODEL_NEVER_SENT" not in system and "LATER_EDIT_NEVER_SENT" not in system
        assert ("SELECTED_DETECT_ONLY" in system) is (index == 0)
        assert ("SELECTED_REFINE_ONLY" in system) is (index == 1)
        facts = json.dumps(payload["contents"], ensure_ascii=False)
        for forbidden in (
            "tracking_frames",
            "kinematic_context_json",
            "keypoints",
            "detection_confidence",
            "pose_metadata",
            "confirmed_identity_json",
        ):
            assert forbidden not in facts
        functions = payload["tools"][0]["functionDeclarations"]
        assert {f["name"] for f in functions} == {"read_task_memory", "request_evidence"}
        assert functions[0]["parameters"]["properties"]["section"]["enum"] == ["status", "events"]
    artifact = result["artifacts"][0]
    downloaded = client.get("/api/v1" + artifact["download_url"])
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as archive:
        assert sorted(archive.namelist()) == ["annotation.json", "clip.mp4", "metadata.json", "tracks.json"]
        tracks = json.loads(archive.read("tracks.json"))
        assert {d["track_id"] for f in tracks for d in f["detections"]} == {1, 2, 3}
        assert all(len(d["keypoints"]) == 7 for f in tracks for d in f["detections"])


def test_unadvertised_read_tracks_is_also_blocked_at_tool_execution(client, offline):
    content = defaults()
    content["model_prompting"] = presets()
    publish(client, content)
    run = prepare(client, offline)
    confirm(client, offline, run)

    class RequestsNumericTracks(OfflineProvider):
        def __init__(self):
            self.asked = False

        def generate(self, payload):
            if not self.asked:
                self.asked = True
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "read_tracks",
                                            "args": {"start_frame": 0, "end_frame": 2},
                                        }
                                    }
                                ],
                            },
                        }
                    ]
                }
            for message in payload["contents"]:
                for part in message["parts"]:
                    if response := part.get("functionResponse"):
                        assert response["response"]["error"] == "TOOL_NOT_ALLOWED"
                        assert "frames" not in response["response"]
            return super().generate(payload)

    assert analysis_worker.process_one(provider_factory=RequestsNumericTracks)
    result = latest(client, offline)
    assert result["state"] == "completed" and result["provider_calls"] == 0
    with connect() as db:
        row = db.execute(
            "SELECT state,result FROM harness_tools WHERE run_id=? AND name='read_tracks'", (run["id"],)
        ).fetchone()
    assert row[0] == "blocked" and json.loads(row[1])["error"] == "TOOL_NOT_ALLOWED"


def test_visual_profile_boundary_and_confirmed_counts():
    content = defaults()
    content["model_prompting"] = presets()
    checked = validate(content)
    for model in MODELS:
        behaviors = checked["model_prompting"]["profiles"][model]["behaviors"]
        assert set(behaviors) == set(BEHAVIORS)
        for key, (_, minimum, maximum, _, _) in BEHAVIORS.items():
            assert behaviors[key]["participant_count"] == {"min": minimum, "max": maximum}
            assert behaviors[key]["min_duration_s"] is None
    content["model_prompting"]["base_model"] = "unknown-model"
    with pytest.raises(DomainError, match="流程字段"):
        validate(content)
    legacy = defaults(identity_policy="repair")
    legacy["model_prompting"] = presets()
    with pytest.raises(DomainError, match="无ID修正"):
        validate(legacy)


def test_argon_route_and_pricing_are_explicit_without_changing_flash_defaults():
    profile = {**current_profile(), "model": "gemini-4-argon"}
    assert validate_profile(profile)["model"] == "gemini-4-argon"
    assert model_base({"project_id": "not-contacted"}, profile) == (
        "https://aiplatform.googleapis.com/v1beta1/projects/not-contacted/locations/global/"
        "publishers/google/models/gemini-4-argon"
    )
    pricing = pricing_snapshot(profile["model"])
    assert pricing["model"] == profile["model"]
    assert pricing["input_per_million_usd"] == 4 and pricing["output_per_million_usd"] == 20
    assert pricing["cached_input_per_million_usd"] == 0.20
    assert current_profile()["model"] == "gemini-3.8-flash"
    assert pricing_snapshot()["input_per_million_usd"] == 1.5


def test_group_motion_alias_resolves_the_user_facing_output_label():
    intent = parse_intent("找群体运动，前20秒", definitions([]))
    assert intent["behavior_ids"] == ["GroupSynchronousMovement"]


def test_batch_item_plans_use_the_same_selected_visual_model_profile(client):
    content = defaults()
    content["model_prompting"] = presets()
    content["model_prompting"]["base_model"] = "gemini-4-argon"
    publish(client, content)
    batch = freeze(client, made(client, count=1), sample_count=1)
    assert batch["plan"]["provider_profile"]["model"] == "gemini-4-argon"
    assert batch["plan"]["pricing"]["applicable"] is False
    start(client, batch)
    drain()
    result = get(client, batch)
    assert result["actual_cloud_calls"] == 0
    with connect() as db:
        snapshots = [json.loads(row[0]) for row in db.execute("SELECT snapshot FROM analysis_runs")]
    assert snapshots and all(s["plan"]["analysis_basis"] == "video_pixels_only" for s in snapshots)
    assert all(s["plan"]["provider_profile"]["model"] == "gemini-4-argon" for s in snapshots)
