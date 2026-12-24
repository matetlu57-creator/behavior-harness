import pytest

from mouse_harness.clip_export import MAX_EXPORT_FRAMES, build_bundle
from mouse_harness.domain import DomainError
from mouse_harness.media_tools import media_tool_status


@pytest.mark.parametrize(
    "start,end", [(True, 2), (0, False), (-1, 2), (2, 2), (3, 2), (0, MAX_EXPORT_FRAMES + 1)]
)
def test_reject_invalid_or_unbounded_selection_before_reading_files(tmp_path, start, end):
    with pytest.raises(DomainError):
        build_bundle({}, start, end, "Approach", [], tmp_path / "exports")
    assert not (tmp_path / "exports").exists()


@pytest.mark.parametrize(
    "participants",
    [
        None,
        {},
        [{"role_key": "actor", "role_name": "Actor", "track_ids": [True]}],
        [{"role_key": "actor", "role_name": "Actor", "track_ids": [1], "human_confirmed": True}],
    ],
)
def test_participant_schema_does_not_accept_review_or_biological_claims(tmp_path, participants):
    with pytest.raises(DomainError):
        build_bundle({}, 0, 2, "Approach", participants, tmp_path / "exports")


def test_missing_explicit_tool_path_has_actionable_unavailable_status(tmp_path):
    status = media_tool_status(
        ffmpeg_path=tmp_path / "missing-ffmpeg", ffprobe_path=tmp_path / "missing-ffprobe"
    )
    assert status["available"] is False
    assert "ffmpeg" in status["reason"]
