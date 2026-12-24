"""Unit contract tests for participant grounding, tool receipts, and refinement validation."""

import pytest
from mouse_harness.domain import DomainError
from mouse_harness.participant_grounding import verify_participant_grounding
from mouse_harness.store import connect, encode
from mouse_harness.workflow_contract import validate_refine


@pytest.fixture
def grounded_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    with connect() as db:
        db.executescript("""
        CREATE TABLE harness_tools(
          id TEXT PRIMARY KEY,run_id TEXT NOT NULL,attempt_id TEXT,name TEXT NOT NULL,
          arguments TEXT NOT NULL,state TEXT NOT NULL,result TEXT NOT NULL,
          created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        """)
    tracks = [
        {"frame": f, "time": f / 10.0, "detections": [{"track_id": 1}, {"track_id": 2}]} for f in range(30)
    ]
    return {"root": tmp_path, "tracks": tracks, "fps": 10.0}


def test_participant_grounding_rejects_missing_or_invalid_id(grounded_env):
    b_def = {"behavior_id": "Grooming", "participant_count": {"min": 1, "max": 1}}
    # Not complete
    with pytest.raises(DomainError, match="参与者未完整关联"):
        verify_participant_grounding(
            {"behavior_id": "Grooming", "visual_track_ids": [1], "participants_complete": False},
            b_def,
            grounded_env["tracks"],
            10.0,
        )
    # Empty IDs
    with pytest.raises(DomainError, match="必须指定正整数视觉跟踪 ID"):
        verify_participant_grounding(
            {"behavior_id": "Grooming", "visual_track_ids": [], "participants_complete": True},
            b_def,
            grounded_env["tracks"],
            10.0,
        )
    # Negative ID
    with pytest.raises(DomainError, match="必须指定正整数视觉跟踪 ID"):
        verify_participant_grounding(
            {"behavior_id": "Grooming", "visual_track_ids": [-1], "participants_complete": True},
            b_def,
            grounded_env["tracks"],
            10.0,
        )
    # Duplicate ID
    with pytest.raises(DomainError, match="存在重复"):
        verify_participant_grounding(
            {"behavior_id": "Attack", "visual_track_ids": [1, 1], "participants_complete": True},
            {"behavior_id": "Attack", "participant_count": {"min": 2, "max": 2}},
            grounded_env["tracks"],
            10.0,
        )


def test_participant_grounding_rejects_wrong_participant_counts(grounded_env):
    # Solo with 2 mice
    with pytest.raises(DomainError, match="参与者数量") as exc_info:
        verify_participant_grounding(
            {"behavior_id": "Grooming", "visual_track_ids": [1, 2], "participants_complete": True},
            {"behavior_id": "Grooming", "participant_count": {"min": 1, "max": 1}},
            grounded_env["tracks"],
            10.0,
        )
    assert exc_info.value.code == "MODEL_GROUNDING_INVALID"
    # Pair with 1 mouse
    with pytest.raises(DomainError, match="参与者数量") as exc_info:
        verify_participant_grounding(
            {"behavior_id": "Attack", "visual_track_ids": [1], "participants_complete": True},
            {"behavior_id": "Attack", "participant_count": {"min": 2, "max": 2}},
            grounded_env["tracks"],
            10.0,
        )
    assert exc_info.value.code == "MODEL_GROUNDING_INVALID"


def test_participant_grounding_rejects_id_not_in_tracks(grounded_env):
    b_def = {"behavior_id": "Grooming", "participant_count": {"min": 1, "max": 1}}
    # Track ID 99 does not exist in frames
    with pytest.raises(DomainError, match="在事件时间段内的原轨迹中不存在"):
        verify_participant_grounding(
            {
                "behavior_id": "Grooming",
                "visual_track_ids": [99],
                "participants_complete": True,
                "start_seconds": 0.5,
                "end_seconds": 1.5,
            },
            b_def,
            grounded_env["tracks"],
            10.0,
        )


def test_participant_grounding_requires_tool_query_when_enabled(grounded_env):
    run_id = "grounded-unit-run-1"
    event = {
        "behavior_id": "Grooming",
        "visual_track_ids": [1],
        "participants_complete": True,
        "start_seconds": 0.5,
        "end_seconds": 1.5,
    }
    b_def = {"behavior_id": "Grooming", "participant_count": {"min": 1, "max": 1}}
    # No tool receipt in database
    with pytest.raises(DomainError, match="未发现任何有效的 read_tracks / read_tracks_at_times 工具查询回执"):
        verify_participant_grounding(
            event, b_def, grounded_env["tracks"], 10.0, run_id=run_id, require_tool_query=True
        )

    # Tool queried wrong time outside event (frame 25 is 2.5s, event is 0.5-1.5s)
    with connect() as db:
        db.execute(
            "INSERT INTO harness_tools VALUES ('t1', ?, 'att1', 'read_tracks_at_times', '{}', 'completed', ?, '2026-01-01', '2026-01-01')",
            (run_id, encode({"frames": [{"frame": 25, "detections": [{"track_id": 1}]}]})),
        )
    with pytest.raises(DomainError, match="未在当前运行的 read_tracks / read_tracks_at_times 工具查询中查证"):
        verify_participant_grounding(
            event, b_def, grounded_env["tracks"], 10.0, run_id=run_id, require_tool_query=True
        )

    # Tool queried correct time within event (frame 10 is 1.0s)
    with connect() as db:
        db.execute(
            "INSERT INTO harness_tools VALUES ('t2', ?, 'att1', 'read_tracks_at_times', '{}', 'completed', ?, '2026-01-01', '2026-01-01')",
            (run_id, encode({"frames": [{"frame": 10, "detections": [{"track_id": 1}]}]})),
        )
    # Now verification succeeds
    verify_participant_grounding(
        event, b_def, grounded_env["tracks"], 10.0, run_id=run_id, require_tool_query=True
    )


def test_validate_refine_returns_tuple3_on_grounded_and_tuple2_on_legacy(grounded_env):
    chunk = {"index": 0, "start_frame": 0}
    binding = {"id": "b1"}
    coverage = [{"behavior_id": "Grooming", "decision": "candidates", "notes": ""}]
    tracks = grounded_env["tracks"]
    request = {"run_id": "r1", "request_id": "req1", "evidence_revision": "ev1", "evidence_ids": ["e1"]}
    value = {
        "decision": "resolved",
        "request_id": "req1",
        "evidence_revision": "ev1",
        "evidence_ids": ["e1"],
        "refinements": [
            {
                "candidate_id": "c1",
                "decision": "unresolved",
                "event": None,
                "crop_start_seconds": 0.0,
                "crop_end_seconds": 2.0,
                "notes": "遮挡未决",
            }
        ],
    }
    candidates = [
        {
            "candidate_id": "c1",
            "behavior_id": "Grooming",
            "start_seconds": 0.5,
            "end_seconds": 1.5,
            "onset_uncertainty": [0.5, 0.5],
            "offset_uncertainty": [1.5, 1.5],
            "visual_track_ids": [1],
            "participants_complete": True,
            "evidence_id": "e1",
        }
    ]

    # Legacy plan: returns 2-tuple
    plan_legacy = {
        "fps": 10.0,
        "identity_policy": "preserve_visual_ids",
        "behaviors": [{"content": {"behavior_id": "Grooming", "participant_count": {"min": 1, "max": 1}}}],
    }
    out_legacy = validate_refine(value, request, binding, candidates, coverage, plan_legacy, chunk, tracks)
    assert len(out_legacy) == 2

    # Grounded plan: returns 3-tuple (kept, coverage, pending)
    plan_grounded = {
        **plan_legacy,
        "participant_grounding_policy": "grounded_participants_v1",
    }
    out_grounded = validate_refine(
        value, request, binding, candidates, coverage, plan_grounded, chunk, tracks
    )
    assert len(out_grounded) == 3
    kept, cov, pending = out_grounded
    assert kept == []
    assert len(pending) == 1
    assert pending[0]["decision"] == "unresolved"
