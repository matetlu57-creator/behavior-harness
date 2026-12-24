import copy

import pytest

from mouse_harness.domain import DomainError
from mouse_harness.identity_contract import (
    observation_units,
    validate_proposal,
    review_binding,
    export_identity,
)
from mouse_harness.analysis_worker import _merge_candidates
from mouse_harness.workflow_prompts import digest


def identity_fixture():
    tracks = [
        {"frame": i, "time": i / 10, "detections": [{"track_id": 5}, {"track_id": 9}, {"track_id": None}]}
        for i in range(2)
    ]
    units = observation_units(tracks, 100)
    request = {"request_id": "r", "evidence_revision": "e", "evidence_ids": ["a"]}
    segments = [
        {
            "unit_id": u["unit_id"],
            "start_frame": u["start_frame"],
            "end_frame": u["end_frame"],
            "status": "assigned",
            "local_mouse_id": 1 if u["visual_track_id"] == 5 else 2 if u["visual_track_id"] == 9 else 3,
            "duplicate_of": None,
            "reason": "test",
        }
        for u in units
    ]
    return tracks, units, request, {**request, "decision": "resolved", "segments": segments, "notes": "test"}


def test_units_include_null_ids_and_explicit_hashed_members():
    _, units, request, proposal = identity_fixture()
    assert len(units) == 4 and sum(len(u["observation_ids"]) for u in units) == 6
    assert all(u["membership_sha256"] == digest(u["observation_ids"]) for u in units)
    _, assignments = validate_proposal(proposal, request, units)
    assert set(assignments) == {f"f{frame}:d{d}" for frame in (100, 101) for d in range(3)}


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "collision",
        "out_of_range",
        "unknown_resolved",
        "foreign_evidence",
        "bad_duplicate",
        "bool_id",
    ],
)
def test_invalid_proposal_cannot_commit(fault):
    _, units, request, proposal = identity_fixture()
    segment = proposal["segments"][0]
    if fault == "missing":
        proposal["segments"].pop()
    elif fault == "duplicate":
        proposal["segments"].append(copy.deepcopy(segment))
    elif fault == "collision":
        proposal["segments"][1]["local_mouse_id"] = 1
    elif fault == "out_of_range":
        segment["end_frame"] = 3
    elif fault == "unknown_resolved":
        segment.update(status="unknown", local_mouse_id=None)
    elif fault == "foreign_evidence":
        proposal["evidence_ids"] = ["other"]
    elif fault == "bad_duplicate":
        segment.update(status="duplicate", local_mouse_id=None, duplicate_of="f101:d1")
    elif fault == "bool_id":
        segment["local_mouse_id"] = True
    with pytest.raises((DomainError, ValueError)):
        validate_proposal(proposal, request, units)


def test_review_must_bind_exact_proposal_and_evidence():
    _, _, request, _ = identity_fixture()
    review = {**request, "proposal_sha256": "old", "decision": "accepted", "notes": "test"}
    with pytest.raises(DomainError, match="过期"):
        review_binding(review, request, "new")


def test_derived_export_retains_unknown_and_duplicate_observations():
    tracks, units, request, proposal = identity_fixture()
    proposal["decision"] = "unresolved"
    proposal["segments"][2].update(status="unknown", local_mouse_id=None)
    proposal["segments"][3].update(status="duplicate", local_mouse_id=None, duplicate_of="f101:d0")
    _, assignments = validate_proposal(proposal, request, units)
    binding = {"status": "ai_reviewed_program_validated", "assignments": assignments}
    binding["sha256"] = digest(binding)
    output, ids = export_identity(tracks, 100, binding)
    assert ids == [1, 2] and sum(len(f["detections"]) for f in output) == 6
    assert output[0]["detections"][2]["track_id"] is None
    assert output[1]["detections"][2]["duplicate_of"] == "f101:d0"
    assert tracks[0]["detections"][0] == {"track_id": 5}


def test_separately_refined_candidates_keep_their_checked_crops():
    first = {
        "behavior_id": "Grooming",
        "start_frame": 10,
        "end_frame": 30,
        "crop_start_frame": 0,
        "crop_end_frame": 35,
        "identity_revision": "rev",
    }
    second = {**first, "start_frame": 20, "end_frame": 50, "crop_start_frame": 15, "crop_end_frame": 55}
    assert _merge_candidates([first, second]) == [first, second]
