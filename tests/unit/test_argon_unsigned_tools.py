"""Unsigned Argon tool replay uses explicit derived facts, never guessed signatures."""

import copy
import json

import pytest

from mouse_harness.domain import DomainError
from mouse_harness.vertex_protocol import prepare_vertex_replay
from mouse_harness.workflow_prompts import digest

PROFILE = {"model": "gemini-4-argon", "api_version": "v1beta1", "media_processing": "AGENTIC"}
POLICY = "vertex_argon_unsigned_tool_fresh_session_v1"


def unsigned_payload(*, initial=None):
    context = {
        "request_id": "fixture-request",
        "current_stage": "video_understand" if initial is None else "event_refine",
        "initial_video_context": initial,
        "initial_context_sha256": initial["sha256"] if initial else None,
        "source_fps_for_time_mapping_only": 6,
        "event_review_context_json": [
            {"candidate_id": "saved-candidate", "event": {"behavior_id": "Chasing"}}
        ],
        "discovery_progress": {"next_start_seconds": 2.0, "accepted_candidates": 1},
        "context_checkpoint": {"candidate_count": 1, "candidates_sha256": "fixture-candidates-sha"},
    }
    return {
        "systemInstruction": {"parts": [{"text": "Frozen system"}]},
        "tools": [{"functionDeclarations": [{"name": "read_source_metadata"}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 65536},
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "fileData": {"fileUri": "gs://fixture/video.mp4", "mimeType": "video/mp4"},
                        "mediaProcessing": "AGENTIC",
                    },
                    {"text": json.dumps({"application_context": context})},
                ],
            },
            {"role": "model", "parts": [{"text": "Prior model observation; not a verified finding."}]},
            {
                "role": "model",
                "parts": [
                    {"thoughtSignature": "fictional-navigation-signature-one"},
                    {"thoughtSignature": "fictional-navigation-signature-two"},
                    {
                        "functionCall": {
                            "name": "read_source_metadata",
                            "args": {"filename": "metadata.json"},
                            "id": "fixture-metadata-call",
                        }
                    },
                ],
            },
            {"role": "model", "parts": [{"thoughtSignature": "fictional-navigation-signature-three"}]},
            {"role": "model", "parts": [{"thoughtSignature": "fictional-navigation-signature-four"}]},
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "read_source_metadata",
                            "id": "fixture-metadata-call",
                            "response": {"filename": "metadata.json", "data": {"fps": 6}},
                        }
                    }
                ],
            },
        ],
    }


def application_context(payload):
    return json.loads(payload["contents"][0]["parts"][-1]["text"])["application_context"]


@pytest.mark.parametrize("initial", [None, {"sha256": "existing-root", "source": {"call_id": "root-call"}}])
def test_three_native_chunks_restart_with_unchanged_task_facts_and_no_invented_signature(initial):
    payload = unsigned_payload(initial=initial)
    original = copy.deepcopy(payload)
    projected, receipt = prepare_vertex_replay(payload, PROFILE)
    assert payload == original
    assert receipt["policy"] == POLICY and receipt["native_state_preserved"] is False
    assert receipt["original_contents_sha256"] == digest(original["contents"])
    assert receipt["sent_contents_sha256"] == digest(projected["contents"])
    assert receipt["raw_response_and_existing_checkpoints_preserved"] is True
    assert len(projected["contents"]) == 1 and projected["contents"][0]["role"] == "user"
    assert projected["contents"][0]["parts"][0] == original["contents"][0]["parts"][0]
    assert {k: v for k, v in projected.items() if k != "contents"} == {
        k: v for k, v in original.items() if k != "contents"
    }
    context = application_context(projected)
    recovery = context.pop("provider_context_recovery")
    assert context == application_context(original)
    assert context["initial_video_context"] == initial
    assert recovery["policy"] == POLICY and recovery["native_state_preserved"] is False
    assert recovery["recovery_count"] == 1
    observation = recovery["completed_tool_observations"][0]
    assert observation["call_id"] == "fixture-metadata-call"
    assert observation["name"] == "read_source_metadata"
    assert observation["arguments"] == {"filename": "metadata.json"}
    assert observation["result"] == {"filename": "metadata.json", "data": {"fps": 6}}
    assert observation["arguments_sha256"] == digest(observation["arguments"])
    assert observation["result_sha256"] == digest(observation["result"])
    assert observation["raw_content_sha256"] == digest(original["contents"][2])
    assert receipt["closed_call_refs"][0]["call_id"] == observation["call_id"]
    model = recovery["model_observations"][0]
    assert model["status"] == "model_proposed_unreviewed"
    assert model["text_sha256"] == digest(model["text"])
    assert model["raw_content_sha256"] == digest(original["contents"][1])
    rendered = json.dumps(projected["contents"])
    for forbidden in (
        "fictional-navigation-signature",
        "thoughtSignature",
        "functionCall",
        "functionResponse",
    ):
        assert forbidden not in rendered


def test_repeated_rollovers_accumulate_tool_and_model_observations_and_history_hashes():
    first, _ = prepare_vertex_replay(unsigned_payload(initial={"sha256": "root"}), PROFILE)
    untouched = copy.deepcopy(first)
    second = copy.deepcopy(first)
    second["contents"] += [
        {
            "role": "model",
            "parts": [
                {"text": "Second model observation"},
                {"text": "Private thought must not become an application fact", "thought": True},
                {"nativeVideoContext": {"opaque": "fictional-opaque-context"}},
                {
                    "functionCall": {
                        "name": "read_tracks_at_times",
                        "id": "fixture-next",
                        "args": {"times_seconds": [1]},
                    }
                },
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "read_tracks_at_times",
                        "id": "fixture-next",
                        "response": {"frames": []},
                    }
                }
            ],
        },
    ]
    projected, receipt = prepare_vertex_replay(second, PROFILE)
    assert first == untouched
    recovery = application_context(projected)["provider_context_recovery"]
    assert recovery["recovery_count"] == 2
    assert [o["call_id"] for o in recovery["completed_tool_observations"]] == [
        "fixture-metadata-call",
        "fixture-next",
    ]
    assert len(recovery["model_observations"]) == 2
    assert len(recovery["history_sources"]) == 2
    assert recovery["history_sources"][-1]["original_contents_sha256"] == digest(second["contents"])
    assert application_context(projected)["initial_context_sha256"] == "root"
    assert receipt["recovery_count"] == 2
    assert "Private thought" not in json.dumps(projected)
    assert "fictional-opaque-context" not in json.dumps(projected)


def test_an_already_projected_payload_is_not_recovered_again_at_the_dispatch_boundary():
    projected, _ = prepare_vertex_replay(unsigned_payload(), PROFILE)
    original = copy.deepcopy(projected)
    sent, receipt = prepare_vertex_replay(projected, PROFILE)
    assert sent is projected and projected == original and receipt is None
    assert application_context(sent)["provider_context_recovery"]["recovery_count"] == 1


@pytest.mark.parametrize("missing", ["video", "context"])
def test_recovery_requires_the_original_video_and_current_application_context(missing):
    payload = unsigned_payload()
    if missing == "video":
        payload["contents"][0]["parts"].pop(0)
    else:
        payload["contents"][0]["parts"].pop()
    with pytest.raises(DomainError) as exc:
        prepare_vertex_replay(payload, PROFILE)
    assert exc.value.code == "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"


def test_signed_first_parallel_function_call_keeps_native_parts_while_only_bare_parts_are_removed():
    payload = unsigned_payload()
    payload["contents"][2]["parts"][2]["thoughtSignature"] = "fictional-function-signature"
    payload["contents"][2]["parts"].append({"text": "", "thoughtSignature": "fictional-signed-empty-text"})
    payload["contents"][2]["parts"].append(
        {"functionCall": {"name": "read_task_memory", "id": "parallel-second", "args": {"section": "status"}}}
    )
    payload["contents"][-1]["parts"].append(
        {"functionResponse": {"name": "read_task_memory", "id": "parallel-second", "response": {"facts": {}}}}
    )
    original = copy.deepcopy(payload)
    projected, receipt = prepare_vertex_replay(payload, PROFILE)
    assert payload == original
    assert receipt["policy"] == "vertex_agentic_bare_signature_projection_v1"
    assert len(receipt["omitted_parts"]) == 4
    assert projected["contents"] == [
        original["contents"][0],
        original["contents"][1],
        {**original["contents"][2], "parts": original["contents"][2]["parts"][2:]},
        original["contents"][-1],
    ]
    assert "provider_context_recovery" not in application_context(projected)


def test_only_the_current_user_turn_controls_recovery_and_latest_context_is_kept():
    payload = unsigned_payload(initial={"sha256": "root"})
    latest = copy.deepcopy(application_context(payload))
    latest["current_stage"] = "behavior_detect"
    latest["discovery_progress"]["next_start_seconds"] = 3.0
    payload["contents"].append(
        {"role": "user", "parts": [{"text": json.dumps({"application_context": latest})}]}
    )
    original = copy.deepcopy(payload)
    projected, receipt = prepare_vertex_replay(payload, PROFILE)
    assert payload == original
    assert receipt["policy"] == "vertex_agentic_bare_signature_projection_v1"
    assert projected["contents"][-1] == original["contents"][-1]
    assert projected["contents"][2]["parts"] == original["contents"][2]["parts"][2:]
    # Earlier signed or unsigned turns do not supply a signature for a new call.
    payload["contents"][2]["parts"][2]["thoughtSignature"] = "fictional-prior-call-signature"
    payload["contents"] += [
        {
            "role": "model",
            "parts": [
                {"functionCall": {"name": "read_task_memory", "id": "current", "args": {"section": "status"}}}
            ],
        },
        {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_task_memory", "id": "current", "response": {"facts": {}}}}
            ],
        },
    ]
    projected, receipt = prepare_vertex_replay(payload, PROFILE)
    current = application_context(projected)
    recovery = current.pop("provider_context_recovery")
    assert current == latest
    assert [o["call_id"] for o in recovery["completed_tool_observations"]] == [
        "fixture-metadata-call",
        "current",
    ]
    assert receipt["native_state_preserved"] is False


@pytest.mark.parametrize("mutation", ["unclosed", "wrong_id", "wrong_name", "wrong_order", "orphan_response"])
def test_incomplete_or_ambiguous_tool_results_block_before_dispatch(mutation):
    payload = unsigned_payload()
    if mutation == "unclosed":
        payload["contents"].pop()
    elif mutation == "wrong_id":
        payload["contents"][-1]["parts"][0]["functionResponse"]["id"] = "different-id"
    elif mutation == "wrong_name":
        payload["contents"][-1]["parts"][0]["functionResponse"]["name"] = "different-name"
    elif mutation == "orphan_response":
        payload["contents"][-1]["parts"].append(copy.deepcopy(payload["contents"][-1]["parts"][0]))
    else:
        payload["contents"][2]["parts"].append(
            {"functionCall": {"name": "read_task_memory", "id": "second", "args": {"section": "status"}}}
        )
        payload["contents"][-1]["parts"].insert(
            0, {"functionResponse": {"name": "read_task_memory", "id": "second", "response": {"facts": {}}}}
        )
    original = copy.deepcopy(payload)
    with pytest.raises(DomainError) as exc:
        prepare_vertex_replay(payload, PROFILE)
    assert exc.value.code == "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"
    assert payload == original


def test_flash_bare_navigation_projection_remains_separate():
    payload = unsigned_payload()
    projected, receipt = prepare_vertex_replay(payload, {**PROFILE, "model": "gemini-3.8-flash"})
    assert receipt["policy"] == "vertex_agentic_bare_signature_projection_v1"
    assert len(receipt["omitted_parts"]) == 4
    assert any("functionCall" in p for c in projected["contents"] for p in c["parts"])
    assert "provider_context_recovery" not in application_context(projected)


@pytest.mark.parametrize(
    "change", [{"api_version": "v1"}, {"media_processing": "STATIC"}, {"model": "gemini-4-other"}]
)
def test_argon_fresh_session_is_limited_to_the_exact_profile(change):
    payload = unsigned_payload()
    projected, receipt = prepare_vertex_replay(payload, {**PROFILE, **change})
    assert projected is payload and receipt is None


def test_completed_root_stream_projects_only_six_bare_parts_without_restarting_native_history():
    payload = unsigned_payload(initial={"sha256": "fixture-root-sha", "source": {"call_id": "fixture-root"}})
    context = application_context(payload)
    context["current_stage"] = "behavior_detect"
    context["discovery_progress"]["next_start_seconds"] = 12.5
    context["provider_context_recovery"] = {
        "policy": POLICY,
        "native_state_preserved": False,
        "recovery_count": 2,
        "completed_tool_observations": [{"call_id": "fixture-previous", "result": {"fps": 6}}],
        "model_observations": [{"text": "Previous model observation", "status": "model_proposed_unreviewed"}],
        "history_sources": [{"original_contents_sha256": "fixture-earlier-history-sha"}],
    }
    native_contents = [
        *[
            {"role": "model", "parts": [{"thoughtSignature": f"fictional-root-navigation-{index}"}]}
            for index in range(6)
        ],
        *[
            {"role": "model", "parts": [{"text": f"Synthetic root stream fragment {index}"}]}
            for index in range(56)
        ],
        {"role": "model", "parts": [{"text": "}", "thoughtSignature": "fictional-final-root-signature"}]},
    ]
    payload["contents"] = [
        payload["contents"][0],
        *native_contents,
        {"role": "user", "parts": [{"text": json.dumps({"application_context": context})}]},
    ]
    payload["generationConfig"]["responseSchema"] = {
        "type": "OBJECT",
        "properties": {"events": {"type": "ARRAY"}},
    }
    original = copy.deepcopy(payload)

    projected, receipt = prepare_vertex_replay(payload, PROFILE)

    assert len(native_contents) == 63
    assert payload == original
    assert projected["contents"] == [original["contents"][0], *original["contents"][7:]]
    assert len(projected["contents"]) == 59
    assert {key: value for key, value in projected.items() if key != "contents"} == {
        key: value for key, value in original.items() if key != "contents"
    }
    assert receipt["policy"] == "vertex_agentic_bare_signature_projection_v1"
    assert receipt["original_contents_sha256"] == digest(original["contents"])
    assert receipt["sent_contents_sha256"] == digest(projected["contents"])
    assert receipt["omitted_parts"] == [
        {
            "content_index": index,
            "part_index": 0,
            "part_sha256": digest(original["contents"][index]["parts"][0]),
            "reason": "vertex_agentic_signature_without_payload",
        }
        for index in range(1, 7)
    ]
    assert receipt["raw_response_and_existing_checkpoints_preserved"] is True
    sent_context = json.loads(projected["contents"][-1]["parts"][0]["text"])["application_context"]
    assert sent_context == context
    assert sent_context["provider_context_recovery"]["native_state_preserved"] is False
    assert projected["contents"][-2] == native_contents[-1]
    sent, second_receipt = prepare_vertex_replay(projected, PROFILE)
    assert sent is projected and second_receipt is None


def test_no_function_calls_or_bare_signatures_leave_the_native_payload_unchanged():
    payload = unsigned_payload()
    payload["contents"] = [payload["contents"][0], payload["contents"][1]]
    original = copy.deepcopy(payload)
    projected, receipt = prepare_vertex_replay(payload, PROFILE)
    assert projected is payload and payload == original and receipt is None
