import json

import pytest

from mouse_harness.domain import DomainError, inspect_inputs


def inputs(tmp_path, track_ids):
    detections = [
        {"track_id": identifier, "box": [0, 0, 10, 10], "keypoints": [[1, 2, 0.9]] * 7}
        for identifier in track_ids
    ]
    tracks, metadata = tmp_path / "tracks.json", tmp_path / "metadata.json"
    tracks.write_text(json.dumps([{"frame": 0, "detections": detections}]), encoding="utf-8")
    metadata.write_text(json.dumps({"clip": {"frame_count": 1}}), encoding="utf-8")
    return [str(tracks), str(metadata)]


def test_legacy_track_ids_are_observed_without_becoming_biological_identity(tmp_path):
    report = inspect_inputs(inputs(tmp_path, [5982, 6057]))
    assert report["visual_track_ids"] == [5982, 6057]
    assert report["unassigned_observations"] == 0
    assert report["media_verified"] is False


@pytest.mark.parametrize("bad", [True, 0, -1, "12"])
def test_legacy_declared_id_is_validated(tmp_path, bad):
    with pytest.raises(DomainError, match="track_id"):
        inspect_inputs(inputs(tmp_path, [bad]))
