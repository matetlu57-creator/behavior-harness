import copy
import hashlib
import json
from pathlib import Path

import pytest

from mouse_harness.domain import DomainError, inspect_inputs


def yolo_frame():
    return {
        "frame": 0,
        "timestamp_seconds": 0.0,
        "pose_detections": [
            {
                "keypoints_px": [[10.0, 20.0] for _ in range(7)],
                "keypoint_conf": [0.8] * 7,
                "bbox_xyxy": [1, 2, 30, 40],
                "box_conf": 0.9,
                "pose_quality": 0.8,
                "visual_track_id": 1,
            }
        ],
    }


def write_inputs(tmp_path, frames=None, metadata=None):
    tracks = tmp_path / "tracks.json"
    tracks.write_text(json.dumps(frames if frames is not None else [yolo_frame()]), encoding="utf-8")
    meta = tmp_path / "metadata.json"
    meta.write_text(
        json.dumps(
            metadata
            or {
                "source": "original.mp4",
                "fps": 30.0,
                "frame_count": 1,
                "width": 1920,
                "height": 1080,
                "keypoint_names": [f"point{i}" for i in range(7)],
                "identity_semantics": "provisional_visual_track_id",
            }
        ),
        encoding="utf-8",
    )
    return [tracks, meta]


def test_yolo_flat_metadata_counts_and_missing_video(tmp_path):
    paths = write_inputs(tmp_path)
    originals = [p.read_bytes() for p in paths]
    report = inspect_inputs(paths)
    assert report["valid"] and report["frame_count"] == report["observations"] == 1
    assert report["track_format"] == "yolo_pose"
    assert report["coordinate_system"] == "pixel"
    assert report["visual_track_ids"] == [1]
    assert report["declared_clip"]["fps"] == 30
    assert report["identity_semantics"] == "provisional_visual_track_id"
    assert report["missing_required_files"] == ["original_video"]
    assert not report["input_complete"] and not report["video_binding_verified"]
    assert not report["media_verified"] and not report["inherited_reviews"]
    assert any("生物身份" in warning for warning in report["warnings"])
    assert [p.read_bytes() for p in paths] == originals


@pytest.mark.parametrize("match", [True, False])
def test_source_video_hash_binding_is_distinct_from_media_validation(tmp_path, match):
    video = tmp_path / "original.mp4"
    video.write_bytes(b"synthetic bytes, deliberately not decoded")
    declared_hash = hashlib.sha256(video.read_bytes()).hexdigest() if match else "0" * 64
    paths = write_inputs(
        tmp_path,
        metadata={
            "fps": 30,
            "frame_count": 1,
            "binding": {"source_video_sha256": declared_hash},
        },
    )
    report = inspect_inputs([video, *paths])
    assert report["input_complete"]
    assert report["valid"] is match
    assert report["video_binding_verified"] is match
    assert not report["media_verified"]
    if not match:
        assert any("绑定不符" in warning for warning in report["warnings"])


def test_flat_metadata_frame_count_mismatch_invalidates_report(tmp_path):
    report = inspect_inputs(write_inputs(tmp_path, metadata={"frame_count": 2}))
    assert report["frame_count"] == 1 and not report["valid"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("keypoints_px", [[1, 2]] * 6),
        ("keypoint_conf", [0.8] * 6),
        ("keypoint_conf", [1.1] * 7),
        ("keypoint_conf", [True] * 7),
        ("box_conf", -0.1),
        ("pose_quality", 1.1),
        ("visual_track_id", True),
        ("visual_track_id", 0),
        ("visual_track_id", -1),
        ("visual_track_id", 1.5),
        ("visual_track_id", "mouse1"),
    ],
)
def test_yolo_invalid_points_confidence_and_ids_rejected(tmp_path, field, value):
    frame = yolo_frame()
    frame["pose_detections"][0][field] = value
    with pytest.raises(DomainError):
        inspect_inputs(write_inputs(tmp_path, [frame]))


def test_explicit_unassigned_id_is_counted_and_duplicate_ids_rejected(tmp_path):
    frame = yolo_frame()
    frame["pose_detections"][0]["visual_track_id"] = None
    report = inspect_inputs(write_inputs(tmp_path, [frame]))
    assert report["unassigned_observations"] == 1 and report["visual_track_ids"] == []
    frame = yolo_frame()
    frame["pose_detections"].append(copy.deepcopy(frame["pose_detections"][0]))
    with pytest.raises(DomainError, match="重复"):
        inspect_inputs(write_inputs(tmp_path, [frame]))


@pytest.mark.parametrize(
    "frames",
    [
        [{"frame": 0, "objects": []}],
        [{"frame": 0, "detections": [], "pose_detections": []}],
        [{"frame": 0, "pose_detections": {}}],
        [],
        {"frames": [yolo_frame()]},
    ],
)
def test_unknown_detection_containers_and_nonarray_roots_rejected(tmp_path, frames):
    with pytest.raises(DomainError):
        inspect_inputs(write_inputs(tmp_path, frames))


def test_legacy_confidence_is_checked_too(tmp_path):
    frame = {"frame": 0, "detections": [{"box": [0, 0, 1, 1], "keypoints": [[1, 2, 2]] * 7}]}
    with pytest.raises(DomainError, match="置信度"):
        inspect_inputs(write_inputs(tmp_path, [frame]))


@pytest.mark.parametrize("tail", [" trailing", ",", " []"])
def test_streamed_parser_rejects_trailing_garbage(tmp_path, tail):
    paths = write_inputs(tmp_path)
    paths[0].write_text(paths[0].read_text() + tail, encoding="utf-8")
    with pytest.raises(DomainError, match="有效"):
        inspect_inputs(paths)


def test_tracks_above_old_32mib_limit_stream_without_read_text(tmp_path, monkeypatch):
    tracks = tmp_path / "tracks.json"
    with tracks.open("wb") as stream:
        stream.write(b"\xef\xbb\xbf[\n")
        for index in range(34):
            stream.write(json.dumps({"frame": index, "pose_detections": []}).encode())
            stream.write(b" " * (1024 * 1024))
            stream.write(b",\n" if index < 33 else b"\n]")
    assert tracks.stat().st_size > 32 * 1024 * 1024
    original_read_text = Path.read_text

    def no_tracks_full_read(path, *args, **kwargs):
        assert path.name != "tracks.json", "Tracks must stream without materializing the file"
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", no_tracks_full_read)
    report = inspect_inputs([tracks])
    assert report["frame_count"] == 34 and report["observations"] == 0
