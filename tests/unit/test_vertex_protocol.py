import copy

import pytest

from mouse_harness.vertex_protocol import prepare_vertex_replay
from mouse_harness.workflow_prompts import digest


PROFILE = {"model": "gemini-3.8-flash", "api_version": "v1beta1", "media_processing": "AGENTIC"}


def captured_shape():
    call = {"name": "read_tracks_at_times", "id": "call_257436", "args": {"times_seconds": [1.0]}}
    return {
        "contents": [
            {"role": "user", "parts": [{"fileData": {"fileUri": "gs://private/full.mp4"}}]},
            *[{"role": "model", "parts": [{"thoughtSignature": f"opaque-navigation-{i}"}]} for i in range(4)],
            {
                "role": "model",
                "parts": [
                    {"functionCall": call, "thoughtSignature": "opaque-fc"},
                    {"text": ""},
                    {"text": "", "thoughtSignature": "opaque-valid-empty-text"},
                    {"unknownNativePayload": {}, "thoughtSignature": "opaque-future-payload"},
                ],
            },
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": call["name"], "id": call["id"], "response": {"frames": []}}}
                ],
            },
        ],
        "systemInstruction": {"parts": [{"text": "same-system"}]},
        "tools": [{"functionDeclarations": [{"name": call["name"]}]}],
        "generationConfig": {"temperature": 0},
    }


def test_only_exact_bare_vertex_navigation_parts_projected_and_original_preserved():
    payload = captured_shape()
    original = copy.deepcopy(payload)
    sent, receipt = prepare_vertex_replay(
        payload,
        {
            **PROFILE,
            "context_policy": "isolated_evidence_block",
            "preflight_policy": "static_baseline_estimate",
        },
    )
    assert payload == original
    assert sent == {**original, "contents": [original["contents"][0], *original["contents"][5:]]}
    assert len(receipt["omitted_parts"]) == 4
    assert receipt["original_contents_sha256"] == digest(original["contents"])
    assert receipt["sent_contents_sha256"] == digest(sent["contents"])
    assert [p["part_sha256"] for p in receipt["omitted_parts"]] == [
        digest(c["parts"][0]) for c in original["contents"][1:5]
    ]
    assert all(c["parts"] for c in sent["contents"])
    assert sent["contents"][-2]["parts"][0]["thoughtSignature"] == "opaque-fc"
    assert sent["contents"][-1]["parts"][0]["functionResponse"]["id"] == "call_257436"
    assert prepare_vertex_replay(sent, PROFILE) == (sent, None)


@pytest.mark.parametrize(
    "change", [{"media_processing": "STATIC"}, {"api_version": "v1"}, {"model": "gemini-4-other"}]
)
def test_other_profiles_retain_native_history_unchanged(change):
    payload = captured_shape()
    assert prepare_vertex_replay(payload, {**PROFILE, **change}) == (payload, None)
