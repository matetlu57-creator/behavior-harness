import pytest

from mouse_harness.behavior_rules import validate_behavior_definition, validate_participant_selection
from mouse_harness.clip_export import frame_interval_for_seconds
from mouse_harness.domain import DomainError


def definition():
    return {
        "behavior_id": "Custom",
        "display_name": "自定义",
        "definition": "人工定义的行为草案。",
        "scope": "all_relevant_participants",
        "participant_count": {"min": 2, "max": 2},
        "roles": [
            {"role_key": "actor", "role_name": "发起者"},
            {"role_key": "target", "role_name": "受体"},
        ],
    }


def test_count_deduplicates_visual_ids_across_roles_without_claiming_identity():
    participants = [
        {"role_key": "actor", "role_name": "发起者", "track_ids": [1, 2]},
        {"role_key": "target", "role_name": "受体", "track_ids": [2]},
    ]
    result = validate_participant_selection(definition(), participants)
    assert result["selected_count"] == 2
    assert result["rule_checked"] is True
    assert result["count_basis"] == "unique_selected_visual_track_ids_unreviewed"
    participants[0]["track_ids"] = [2]
    with pytest.raises(DomainError, match="去重后为 1") as error:
        validate_participant_selection(definition(), participants)
    assert error.value.code == "EXPORT_PARTICIPANT_COUNT"


@pytest.mark.parametrize(
    "start,end,fps,expected", [(0.21, 1.17, 6, (1, 8)), (2 / 6, 7 / 6, 6, (2, 7)), (1, 2, 29.97, (29, 60))]
)
def test_seconds_cover_full_frames_and_do_not_drift_on_exact_boundaries(start, end, fps, expected):
    assert frame_interval_for_seconds({"start": start, "end": end}, fps) == expected


@pytest.mark.parametrize(
    "start,end", [(True, 2), (0, False), (-0.01, 2), (1, 1), (0, float("nan")), (0, float("inf")), ("0", 1)]
)
def test_seconds_reject_nonfinite_boolean_string_or_reversed_ranges(start, end):
    with pytest.raises(DomainError):
        frame_interval_for_seconds({"start": start, "end": end}, 6)


@pytest.mark.parametrize("field", ["clip_duration_s", "context_before_s", "context_after_s"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), True])
def test_definition_time_fields_are_finite_numbers_not_booleans(field, value):
    with pytest.raises(DomainError):
        validate_behavior_definition({**definition(), field: value})


def test_legacy_definition_with_null_roles_does_not_crash_selection():
    content = {**definition(), "roles": None, "participant_count": None}
    assert (
        validate_participant_selection(
            content,
            [
                {"role_key": "participant", "role_name": "Participant", "track_ids": [1]},
            ],
        )["rule_checked"]
        is False
    )
