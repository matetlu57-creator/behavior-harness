"""Training-layout role variants, source anatomy permutation and honest review flags."""

import copy
import re

import pytest

from mouse_harness.dataset_outputs import KEYPOINTS, LABELS, normalize, reviewed_values, role_observations
from mouse_harness.domain import DomainError


@pytest.mark.parametrize(
    "behavior",
    [
        "Grooming",
        "Locomotion",
        "Rearing",
        "Static",
        "Isolation",
        "Dispersal",
        "Group locomotion",
        "Social clustering",
        "Huddling",
    ],
)
def test_non_directional_behaviors_reject_fabricated_roles(behavior):
    assert role_observations(behavior, [1], [], required=True) == []
    with pytest.raises(DomainError, match="不接受方向角色"):
        role_observations(behavior, [1], [{"role_name": "Attacker", "track_ids": [1]}], required=True)


@pytest.mark.parametrize(
    "behavior,names",
    [
        ("Approach", ["Approaching", "Approached"]),
        ("Attack", ["Attacker", "Attacked"]),
        ("Chasing", ["Chasing", "Chased"]),
        ("Snout-head_contact", ["Snout_contacting", "Head_contacted"]),
        ("Snout-rear_contact", ["Snout_contacting", "Rear_contacted"]),
    ],
)
def test_asymmetric_roles_bind_each_participant_once(behavior, names):
    roles = [{"role_name": names[0], "track_ids": [9]}, {"role_name": names[1], "track_ids": [2]}]
    assert role_observations(behavior, [2, 9], roles, required=True) == roles
    with pytest.raises(DomainError, match="角色、方向"):
        role_observations(behavior, [2, 9], roles[:1], required=True)


def test_symmetric_pairs_and_unresolved_head_contact_are_distinct():
    together = [{"role_name": "TogetherPairParticipant", "track_ids": [2, 9]}]
    unresolved = [{"role_name": "ContactPairParticipant_DirectionUnresolved", "track_ids": [2, 9]}]
    assert role_observations("Together", [2, 9], together, required=True) == together
    assert role_observations("Snout-head_contact", [2, 9], unresolved, required=True) == unresolved
    with pytest.raises(DomainError):
        role_observations("Snout-rear_contact", [2, 9], unresolved, required=True)
    assert set(LABELS.values()) == {
        "Static",
        "Locomotion",
        "Grooming",
        "Rearing",
        "Isolation",
        "Approach",
        "Together",
        "Chasing",
        "Attack",
        "Snout-head_contact",
        "Snout-rear_contact",
        "Huddling",
        "Social clustering",
        "Group locomotion",
        "Dispersal",
    }


def parent_case(behavior="Grooming"):
    return {
        "annotation": {"behavior": behavior, "mouse_ids": [1]},
        "metadata": {
            "clip": {"filename": "clip.mp4", "frame_count": 2, "fps": 30.0, "width": 100, "height": 80},
            "pose": {
                "keypoint_names": ["nose", "left_ear", "right_ear", "neck", "left_hip", "right_hip", "tail"]
            },
            "source": {
                "video_filename": "source.mp4",
                "start_frame": 105,
                "end_frame": 106,
                "start_time": 105 / 30,
                "end_time": 107 / 30,
                "crop_region": {"x": 0, "y": 0, "w": 100, "h": 80},
            },
            "provenance": {
                "input_frame_range": {"start": 5, "end": 7},
                "source_video": {"fps": 30.0},
                "input_files": [],
            },
        },
        "tracks": [
            {
                "frame": i,
                "time": i / 30,
                "detections": [
                    {
                        "track_id": 1,
                        "box": [1, 2, 20, 30],
                        "keypoints": [[j, j + 10, (j + 1) / 10] for j in range(7)],
                        "detection_confidence": 0.8,
                        "class_id": 0,
                    }
                ],
            }
            for i in range(2)
        ],
        "parent_archive_sha256": "a" * 64,
    }


def test_canonical_order_reorders_real_points_and_preserves_source_object():
    parent = parent_case()
    before = copy.deepcopy(parent)
    output = normalize(parent)
    assert parent == before
    assert output["metadata"]["pose"]["keypoint_names"] == KEYPOINTS
    d = output["tracks"][0]["detections"][0]
    assert d["keypoints"][1] == parent["tracks"][0]["detections"][0]["keypoints"][2]
    assert d["keypoints"][2] == parent["tracks"][0]["detections"][0]["keypoints"][1]
    assert output["tracks"][0]["original_clip_frame"] == 5
    assert output["tracks"][1]["original_clip_time"] == 6 / 30
    assert output["annotation"]["time_range"]["end"] == 1 / 30
    assert output["metadata"]["source"]["end_time"] == 106 / 30
    assert "participants" not in output["annotation"]


def test_unknown_or_ambiguous_anatomy_does_not_guess_left_and_right():
    parent = parent_case()
    parent["metadata"]["pose"]["keypoint_names"][2] = "left_ear"
    with pytest.raises(DomainError) as error:
        normalize(parent)
    assert error.value.code == "OUTPUT_POSE_ORDER"


def test_review_flag_serialization_is_distinct_from_recording_a_real_review():
    # This pure serialization fixture neither records a human nor publishes files.
    draft = normalize(parent_case())
    decision = {"mouse_ids": [1], "participants": [], "sample_review_id": "a" * 24}
    software = reviewed_values(
        draft, decision, review_kind="offline_software", reviewer="TEST_ONLY", note="serialization fixture"
    )
    assert software["annotation"]["requires_review"] is True
    assert "manual_review_id" not in software["annotation"]
    serialized = reviewed_values(
        draft,
        decision,
        review_kind="human_behavior",
        reviewer="TEST_ONLY",
        note="serialization fixture only, no real review",
    )
    assert serialized["annotation"]["requires_review"] is False
    assert serialized["annotation"]["confidence"] == "human_confirmed"
    assert re.fullmatch(r"[a-f0-9]{24}", serialized["annotation"]["manual_review_id"])
    assert draft["annotation"]["requires_review"] is True
