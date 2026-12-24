import pytest

from mouse_harness.domain import DomainError
from mouse_harness.workflow_contract import validate_refine, stage_schema
from mouse_harness.identity_contract import IdentityProposal
from pydantic import ValidationError


def test_provider_schema_avoids_large_array_grammar_but_local_limit_stays():
    schema = stage_schema("identity_repair")
    assert "maxItems" not in schema["properties"]["segments"]
    assert schema["properties"]["segments"]["items"]["properties"]["local_mouse_id"]["nullable"] is True
    segment = {
        "unit_id": "u0000",
        "start_frame": 0,
        "end_frame": 1,
        "local_mouse_id": 1,
        "status": "assigned",
        "duplicate_of": None,
        "reason": "test",
    }
    value = {
        "request_id": "r",
        "evidence_revision": "e",
        "evidence_ids": ["v"],
        "decision": "resolved",
        "segments": [segment] * 1025,
        "notes": "",
    }
    with pytest.raises(ValidationError, match="1024"):
        IdentityProposal.model_validate(value)


def refine_fixture():
    request = {"request_id": "r", "evidence_revision": "e", "evidence_ids": ["v"]}
    binding = {"id": "identity", "scope_id": "scope"}
    event = {
        "behavior_id": "Grooming",
        "start_seconds": 0.1,
        "end_seconds": 0.3,
        "onset_uncertainty": [0.05, 0.15],
        "offset_uncertainty": [0.25, 0.35],
        "local_mouse_ids": [1],
        "confidence": "low",
        "evidence_id": "v",
        "visible_evidence_summary": "test",
    }
    candidates = [{**event, "candidate_id": "c"}]
    coverage = [{"behavior_id": "Grooming", "decision": "candidates", "notes": "test"}]
    plan = {"fps": 10, "behaviors": [{"content": {"behavior_id": "Grooming"}}]}
    chunk = {"start_frame": 0, "end_frame": 10}
    tracks = [{"frame": i, "detections": [{"track_id": 1}]} for i in range(10)]
    result = {
        **request,
        "identity_revision": "identity",
        "decision": "resolved",
        "refinements": [
            {
                "candidate_id": "c",
                "decision": "kept",
                "event": event,
                "crop_start_seconds": 0.0,
                "crop_end_seconds": 1.0000005,
                "notes": "test",
            }
        ],
    }
    return result, request, binding, candidates, coverage, plan, chunk, tracks


def test_crop_tolerance_never_quantizes_outside_identity_scope():
    events, _ = validate_refine(*refine_fixture())
    assert events[0]["crop_start_frame"] == 0 and events[0]["crop_end_frame"] == 10


def test_refine_cannot_replace_candidate_with_disjoint_occurrence():
    args = refine_fixture()
    event = args[0]["refinements"][0]["event"]
    event.update(
        start_seconds=0.7, end_seconds=0.9, onset_uncertainty=[0.65, 0.75], offset_uncertainty=[0.85, 0.95]
    )
    with pytest.raises(DomainError, match="不相交"):
        validate_refine(*args)


def test_refine_must_satisfy_requested_clip_duration_when_scope_allows():
    args = refine_fixture()
    args[5]["behaviors"][0]["content"]["clip_duration_s"] = 1.0
    args[0]["refinements"][0]["crop_end_seconds"] = 0.4
    with pytest.raises(DomainError, match="展示时长"):
        validate_refine(*args)


def test_explicit_refined_raw_crops_are_not_merged_or_padded():
    from mouse_harness.analysis_worker import _merge_candidates

    common = {
        "behavior_id": "Grooming",
        "participants_complete": True,
        "visual_track_ids": [1],
        "confidence": "low",
        "sources": [],
        "onset_uncertainty": [0.1, 0.2],
        "offset_uncertainty": [0.8, 0.9],
        "start_seconds": 0.2,
        "end_seconds": 0.8,
    }
    events = [
        {**common, "start_frame": 2, "end_frame": 8, "crop_start_frame": 0, "crop_end_frame": 10},
        {**common, "start_frame": 4, "end_frame": 9, "crop_start_frame": 3, "crop_end_frame": 12},
    ]
    result = _merge_candidates(events)
    assert len(result) == 2
    assert [(x["crop_start_frame"], x["crop_end_frame"]) for x in result] == [(0, 10), (3, 12)]
