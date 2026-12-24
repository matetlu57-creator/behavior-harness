import copy
import json

import pytest

from mouse_harness.analysis_worker import _ass_time, _merge_candidates
from mouse_harness.candidate_contract import build_payload, validate_response
from mouse_harness.conversation_intent import definitions
from mouse_harness.domain import DomainError


def case():
    plan = {"fps": 10, "sampling_fps": 8, "behaviors": [copy.deepcopy(definitions([])["Grooming"])]}
    chunk = {"start_frame": 100, "end_frame": 120}
    tracks = [
        {
            "frame": i,
            "time": i / 10,
            "detections": [
                {
                    "track_id": 1,
                    "box": [1, 2, 3, 4],
                    "keypoints": [[1, 2, 0.8]] * 7,
                    "detection_confidence": 0.9,
                }
            ],
        }
        for i in range(20)
    ]
    candidate = {
        "behavior_id": "Grooming",
        "start_seconds": 0.5,
        "end_seconds": 1.0,
        "onset_uncertainty": [0.4, 0.6],
        "offset_uncertainty": [0.9, 1.1],
        "visual_track_ids": [1],
        "participants_complete": True,
        "confidence": "low",
        "evidence_id": "evidence-test",
        "visible_evidence_summary": "候选协议测试",
    }
    return (
        plan,
        chunk,
        tracks,
        {
            "candidates": [candidate],
            "coverage": [{"behavior_id": "Grooming", "decision": "candidates", "notes": "test"}],
        },
    )


def response(value):
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(value)}]}}]}


def test_candidate_global_seconds_uncertainty_and_merge_remain_consistent():
    plan, chunk, tracks, value = case()
    events, _ = validate_response(response(value), plan, chunk, "evidence-test", tracks)
    first = events[0]
    assert first["start_seconds"] == 10.5 and first["end_seconds"] == 11
    assert first["start_frame"] == 105 and first["end_frame"] == 110
    assert first["onset_uncertainty"] == [10.4, 10.6]
    assert first["local_observation"]["start_seconds"] == 0.5
    first["sources"] = [{"evidence_id": "a"}]
    second = copy.deepcopy(first)
    second.update(
        start_frame=108,
        end_frame=118,
        start_seconds=10.8,
        end_seconds=11.8,
        offset_uncertainty=[11.7, 11.9],
        sources=[{"evidence_id": "b"}],
    )
    merged = _merge_candidates([first, second])[0]
    assert merged["start_frame"] == 105 and merged["end_frame"] == 118
    assert merged["start_seconds"] == 10.5 and merged["end_seconds"] == 11.8
    assert merged["offset_uncertainty"] == [11.7, 11.9] and len(merged["sources"]) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"visual_track_ids": [999]},
        {"visual_track_ids": [True]},
        {"visual_track_ids": [1, 1]},
        {"end_seconds": 3},
        {"participants_complete": "true"},
        {"start_seconds": True},
        {"evidence_id": "wrong"},
        {"onset_uncertainty": [0.6, 0.7]},
    ],
)
def test_unbound_invalid_candidates_rejected(changes):
    plan, chunk, tracks, value = case()
    value["candidates"][0].update(changes)
    with pytest.raises(DomainError):
        validate_response(response(value), plan, chunk, "evidence-test", tracks)


def test_min_duration_contradiction_rejected_and_uncertainty_kept_explicit():
    plan, chunk, tracks, value = case()
    plan["behaviors"][0]["content"]["min_duration_s"] = 0.8
    with pytest.raises(DomainError, match="最短持续"):
        validate_response(response(value), plan, chunk, "evidence-test", tracks)
    plan["behaviors"][0]["content"]["min_duration_s"] = 0.6
    events, _ = validate_response(response(value), plan, chunk, "evidence-test", tracks)
    assert events[0]["duration_rule_status"] == "unresolved_within_uncertainty"


def test_real_request_uses_both_selected_behavior_guidances_and_sampling():
    plan, chunk, tracks, _ = case()
    plan["behaviors"][0]["content"]["behavior_prompts"] = {
        "detect": "CUSTOM_DETECT",
        "refine": "CUSTOM_REFINE",
    }
    payload = build_payload(plan, chunk, "gs://test/video.mp4", "evidence-test", tracks)
    context = json.loads(payload["contents"][0]["parts"][1]["text"].rsplit("\n", 1)[1])
    assert len(context["behaviors"]) == 1
    assert context["behaviors"][0]["specific_instructions"] == "CUSTOM_DETECT"
    assert context["behaviors"][0]["boundary_check_instructions"] == "CUSTOM_REFINE"
    assert payload["contents"][0]["parts"][0]["videoMetadata"]["fps"] == 8


def test_compact_model_context_preserves_ids_all_seven_points_and_original_values():
    plan, chunk, tracks, _ = case()
    tracks[0]["detections"][0]["keypoints"][0] = [635.8434448242188, 887.2767333984375, 0.9753940105438232]
    original = copy.deepcopy(tracks)
    pose = {"keypoint_names": ["nose", "left_ear", "right_ear", "neck", "left_hip", "right_hip", "tail"]}
    payload = build_payload(plan, chunk, "gs://test/video.mp4", "evidence-test", tracks, pose_metadata=pose)
    context = json.loads(payload["contents"][0]["parts"][1]["text"].rsplit("\n", 1)[1])
    detection = context["tracking_frames"][0]["detections"][0]
    assert detection[0] == 1 and len(detection[2]) == 7
    assert detection[2][0] == [635.843, 887.277, 0.975]
    assert detection[3] == 0.9 and context["pose_metadata"] == pose
    assert "rounded_3dp" in context["tracking_numeric_policy"]
    assert tracks == original


def test_tracking_sampling_bound_is_declared_without_changing_video_fps():
    plan, chunk, tracks, _ = case()
    tracks = [copy.deepcopy(tracks[0]) for _ in range(600)]
    for i, frame in enumerate(tracks):
        frame.update(frame=i, time=i / plan["fps"])
    payload = build_payload(plan, {**chunk, "end_frame": 700}, "gs://test/video.mp4", "evidence-test", tracks)
    context = json.loads(payload["contents"][0]["parts"][1]["text"].rsplit("\n", 1)[1])
    assert context["tracking_sample_step_frames"] == 10 and len(context["tracking_frames"]) == 60
    assert context["tracking_max_frames"] == 64 and context["tracking_sample_count"] == 60
    assert "not a complete motion trace" in context["tracking_sampling_policy"]
    assert payload["contents"][0]["parts"][0]["videoMetadata"]["fps"] == 8
    assert len(tracks) == 600


def test_unresolved_participants_are_not_merged_or_mislabelled_complete():
    plan, chunk, tracks, value = case()
    value["candidates"][0].update(visual_track_ids=[], participants_complete=False)
    events, _ = validate_response(response(value), plan, chunk, "evidence-test", tracks)
    events[0]["sources"] = []
    assert len(_merge_candidates([events[0], copy.deepcopy(events[0])])) == 2


@pytest.mark.parametrize("fps", [6, 29.97, 30, 60, 100])
def test_ass_label_interval_contains_only_its_own_source_frame_pts(fps):
    def seconds(value):
        hours, minutes, rest = value.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(rest)

    for index in range(3000):
        start = seconds(_ass_time(index / fps))
        end = seconds(_ass_time((index + 1) / fps))
        assert start <= index / fps + 1e-9 < end + 1e-9
        if index:
            assert start > (index - 1) / fps + 1e-9
