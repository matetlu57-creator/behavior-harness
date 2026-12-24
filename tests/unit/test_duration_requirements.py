"""User duration gates distinguish an event from its padded display clip."""

import copy

import pytest

from mouse_harness.behavior_rules import validate_behavior_definition
from mouse_harness.domain import DomainError
from mouse_harness.visual_prompt_profiles import presets
from mouse_harness.workflow_contract import validate_refine


def duration_case(behavior, minimum, operator, event_duration, crop_duration=12):
    event = {
        "behavior_id": behavior,
        "start_seconds": 1.0,
        "end_seconds": 1.0 + event_duration,
        "onset_uncertainty": [0.5, 1.0],
        "offset_uncertainty": [1.0 + event_duration, min(12.0, 2.0 + event_duration)],
        "visual_track_ids": [1],
        "participants_complete": False,
        "confidence": "low",
        "evidence_id": "v",
        "visible_evidence_summary": "synthetic contract case, not animal evidence",
    }
    request = {"request_id": "r", "evidence_revision": "e", "evidence_ids": ["v"]}
    candidate = {**copy.deepcopy(event), "candidate_id": "c"}
    result = {
        **request,
        "decision": "resolved",
        "refinements": [
            {
                "candidate_id": "c",
                "decision": "kept",
                "event": event,
                "crop_start_seconds": 0.0,
                "crop_end_seconds": crop_duration,
                "participant_roles": [],
                "notes": "test only",
            }
        ],
    }
    plan = {
        "identity_policy": "preserve_visual_ids",
        "fps": 30,
        "behaviors": [
            {
                "content": {
                    "behavior_id": behavior,
                    "min_duration_s": minimum,
                    "min_duration_operator": operator,
                }
            }
        ],
    }
    tracks = [{"frame": i, "detections": [{"track_id": 1}]} for i in range(360)]
    coverage = [{"behavior_id": behavior, "decision": "candidates", "notes": "test"}]
    return result, request, None, [candidate], coverage, plan, {"start_frame": 0, "end_frame": 360}, tracks


@pytest.mark.parametrize("behavior", ["Rearing", "Grooming", "Attack", "Chasing"])
def test_strict_point_seven_rejects_equality_and_padding_but_accepts_next_frame(behavior):
    events, coverage = validate_refine(*duration_case(behavior, 0.7, "gt", 0.7))
    assert events == []
    assert "时长" in coverage[0]["notes"]
    assert len(validate_refine(*duration_case(behavior, 0.7, "gt", 22 / 30))[0]) == 1


@pytest.mark.parametrize(
    "behavior,minimum",
    [
        ("SocialAggregation", 3),
        ("Huddling", 5),
        ("GroupDispersal", 5),
        ("GroupSynchronousMovement", 3),
    ],
)
def test_group_inclusive_duration_accepts_equality_and_filters_short_event(behavior, minimum):
    assert len(validate_refine(*duration_case(behavior, minimum, "gte", minimum))[0]) == 1
    events, _ = validate_refine(*duration_case(behavior, minimum, "gte", minimum - 1 / 30))
    assert events == []


def test_invalid_duration_operator_is_rejected_at_configuration_boundary():
    behavior = presets()["profiles"]["gemini-3.8-flash"]["behaviors"]["Grooming"]
    behavior.update(min_duration_s=0.7, min_duration_operator="greater-ish")
    with pytest.raises(DomainError, match="时长比较"):
        validate_behavior_definition(behavior)
