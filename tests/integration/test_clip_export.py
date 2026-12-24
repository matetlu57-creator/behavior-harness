"""Exercise real FFmpeg encode/decode and source-to-bundle frame mapping."""

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from mouse_harness.clip_export import BUNDLE_NAMES, build_bundle
from mouse_harness.domain import DomainError, inspect_inputs
from mouse_harness.media_tools import media_tool_status, resolve_media_tools

FPS, WIDTH, HEIGHT, FRAME_COUNT = 6, 64, 48, 12
KEYPOINT_NAMES = ["nose", "left_ear", "right_ear", "neck", "left_hip", "right_hip", "tail"]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def media_tools():
    status = media_tool_status()
    if not status["available"]:
        pytest.skip("Optional local FFmpeg/ffprobe binaries are not installed")
    return resolve_media_tools()


@pytest.fixture
def material(tmp_path, media_tools):
    source = tmp_path / "source"
    source.mkdir()
    video = source / "original.mp4"
    raw = source / "frames.rgb"
    raw.write_bytes(b"".join(bytes([index * 20] * (WIDTH * HEIGHT * 3)) for index in range(FRAME_COUNT)))
    subprocess.run(
        [
            media_tools["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            f"{WIDTH}x{HEIGHT}",
            "-framerate",
            str(FPS),
            "-i",
            str(raw),
            "-c:v",
            "libx264",
            "-crf",
            "0",
            "-pix_fmt",
            "yuv444p",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    frames = []
    for index in range(FRAME_COUNT):
        detections = [
            {
                "track_id": track_id,
                "box": [1, 2, 30, 40],
                "keypoints": [[index + point, 10 + point, 0.7 + point / 100] for point in range(7)],
                "detection_confidence": 0.9,
                "class_id": 0,
            }
            for track_id in (1, 2, 3)
        ]
        frames.append({"frame": index, "time": index / FPS, "detections": detections})
    metadata = {
        "schema_version": "1.0",
        "clip": {"fps": FPS, "width": WIDTH, "height": HEIGHT, "frame_count": FRAME_COUNT},
        "tracks": {"coordinate_system": "clip_pixels"},
        "pose": {"keypoint_names": KEYPOINT_NAMES, "skeleton_edges": [[0, 1], [0, 2]]},
        "source": {"video_filename": "upstream.mp4", "start_frame": 100, "end_frame": 111},
        "binding": {"source_video_sha256": digest(video)},
    }
    tracks_path, metadata_path = source / "tracks.json", source / "metadata.json"
    tracks_path.write_text(json.dumps(frames), encoding="utf-8")
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return {
        "video": video,
        "tracks": tracks_path,
        "metadata": metadata_path,
        "frames": frames,
        "metadata_value": metadata,
        "output_root": tmp_path / "exports",
    }


def input_report(material):
    return inspect_inputs([material[key] for key in ("video", "tracks", "metadata")])


def read_bundle(bundle):
    root = Path(bundle["path"])
    return {
        name: json.loads((root / name).read_text(encoding="utf-8"))
        for name in BUNDLE_NAMES
        if name.endswith(".json")
    }


def gray_frame_values(video, tools):
    result = subprocess.run(
        [
            tools["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(video),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    stride = WIDTH * HEIGHT
    assert len(result.stdout) % stride == 0
    return [round(sum(result.stdout[i : i + stride]) / stride) for i in range(0, len(result.stdout), stride)]


@pytest.mark.parametrize("start,end", [(0, FRAME_COUNT), (3, 9), (0, 1), (11, 12)])
def test_legacy_four_files_exact_frames_and_unreviewed_provenance(material, media_tools, start, end):
    report = input_report(material)
    before = {key: digest(material[key]) for key in ("video", "tracks", "metadata")}
    participants = [{"role_key": "actor", "role_name": "Approaching", "track_ids": [2]}]
    bundle = build_bundle(report, start, end, "Approach", participants, material["output_root"])
    root, count = Path(bundle["path"]), end - start
    assert {path.name for path in root.iterdir()} == set(BUNDLE_NAMES)
    assert root.name == bundle["bundle_id"]
    assert bundle["status"] == "manual_unreviewed"
    assert bundle["frame_count"] == count
    data = read_bundle(bundle)
    annotation, metadata, tracks = (
        data[name] for name in ("annotation.json", "metadata.json", "tracks.json")
    )
    assert annotation["frame_range"] == {"start": 0, "end": count - 1}
    assert annotation["time_range"] == {"start": 0, "end": count / FPS}
    assert annotation["confidence"] == annotation["review_status"] == "unreviewed"
    assert annotation["behavior_result_status"] == "not_analyzed"
    assert annotation["participants"] == participants
    assert annotation["mouse_ids"] == [2]
    assert annotation["observed_visual_track_ids"] == [1, 2, 3]
    assert annotation["identity_semantics"] == "unverified_visual_track_id"
    assert metadata["source"]["start_frame"] == 100 + start
    assert metadata["source"]["end_frame"] == 100 + end - 1
    assert metadata["pose"]["keypoint_names"] == KEYPOINT_NAMES
    assert metadata["settings"]["audio_policy"] == "omitted_video_only"
    assert metadata["provenance"]["source_video_binding_verified"]
    assert not metadata["provenance"]["upstream_reviews_inherited"]
    assert metadata["provenance"]["output_video"]["cfr_verified"]
    assert metadata["provenance"]["output_video"]["first_pts"] == 0
    assert [frame["frame"] for frame in tracks] == list(range(count))
    assert [frame["time"] for frame in tracks] == [index / FPS for index in range(count)]
    assert [frame["detections"] for frame in tracks] == [
        frame["detections"] for frame in material["frames"][start:end]
    ]
    expected_pixels = gray_frame_values(material["video"], media_tools)[start:end]
    output_pixels = gray_frame_values(root / "clip.mp4", media_tools)
    assert len(output_pixels) == count
    assert all(
        abs(actual - expected) <= 3 for actual, expected in zip(output_pixels, expected_pixels, strict=True)
    )
    assert before == {key: digest(material[key]) for key in before}
    for entry in bundle["files"]:
        assert digest(entry["path"]) == entry["sha256"]
        assert Path(entry["path"]).stat().st_size == entry["bytes"]
    assert metadata["provenance"]["companion_sha256"] == {
        entry["name"]: entry["sha256"] for entry in bundle["files"] if entry["name"] != "metadata.json"
    }


def test_yolo_conversion_preserves_declared_point_order_and_unresolved_roles(material):
    frames = [
        {
            "frame": frame["frame"],
            "timestamp_seconds": frame["time"],
            "pose_detections": [
                {
                    "visual_track_id": detection["track_id"],
                    "bbox_xyxy": detection["box"],
                    "keypoints_px": [point[:2] for point in detection["keypoints"]],
                    "keypoint_conf": [point[2] for point in detection["keypoints"]],
                    "box_conf": 0.9,
                    "pose_quality": 0.8,
                }
                for detection in frame["detections"]
            ],
        }
        for frame in material["frames"]
    ]
    frames[5]["pose_detections"][2]["visual_track_id"] = None
    flat_metadata = {
        "source": "original.mp4",
        "fps": FPS,
        "width": WIDTH,
        "height": HEIGHT,
        "frame_count": FRAME_COUNT,
        "keypoint_names": KEYPOINT_NAMES,
        "binding": material["metadata_value"]["binding"],
    }
    material["tracks"].write_text(json.dumps(frames), encoding="utf-8")
    material["metadata"].write_text(json.dumps(flat_metadata), encoding="utf-8")
    report = input_report(material)
    bundle = build_bundle(report, 4, 7, "unreviewed_material", [], material["output_root"])
    data = read_bundle(bundle)
    assert data["annotation.json"]["participants"] == []
    assert data["annotation.json"]["participants_status"] == "unresolved"
    assert data["annotation.json"]["mouse_ids"] == []
    assert data["annotation.json"]["observed_visual_track_ids"] == [1, 2, 3]
    assert data["metadata.json"]["pose"]["keypoint_names"] == KEYPOINT_NAMES
    assert data["metadata.json"]["tracks"]["unassigned_observations"] == 1
    output = data["tracks.json"][0]["detections"][0]
    assert output["keypoints"] == material["frames"][4]["detections"][0]["keypoints"]
    assert output["keypoints"][1] != output["keypoints"][2]
    assert output["track_id"] == 1
    assert len(data["tracks.json"][1]["detections"]) == 3
    assert data["tracks.json"][1]["detections"][2]["track_id"] is None


@pytest.mark.parametrize("key", ["video", "tracks", "metadata"])
def test_source_hash_mutation_refuses_export_without_publishing(material, key):
    report = input_report(material)
    with material[key].open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(DomainError) as error:
        build_bundle(report, 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_SOURCE_CHANGED"
    assert not material["output_root"].exists()


def test_sparse_tracks_cannot_fill_missing_video_frames(material):
    frames = copy.deepcopy(material["frames"])
    frames[5]["frame"] = 12
    material["tracks"].write_text(json.dumps(frames), encoding="utf-8")
    report = input_report(material)
    assert report["valid"]  # Registration reports the gap; export must refuse it.
    with pytest.raises(DomainError) as error:
        build_bundle(report, 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_SPARSE_TRACKS"
    assert not material["output_root"].exists()


@pytest.mark.parametrize("changed", [{"fps": 5}, {"width": WIDTH + 2}, {"height": HEIGHT + 2}])
def test_metadata_mismatch_refuses_media_mapping(material, changed):
    metadata = copy.deepcopy(material["metadata_value"])
    metadata["clip"].update(changed)
    material["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DomainError) as error:
        build_bundle(input_report(material), 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_MEDIA_MAPPING"


def test_exports_create_distinct_immutable_folders(material):
    report = input_report(material)
    first = build_bundle(report, 0, 2, "Approach", [], material["output_root"])
    first_hashes = {path.name: digest(path) for path in Path(first["path"]).iterdir()}
    second = build_bundle(report, 1, 3, "Approach", [], material["output_root"])
    assert first["path"] != second["path"]
    assert first_hashes == {path.name: digest(path) for path in Path(first["path"]).iterdir()}
    assert not list(material["output_root"].glob(".building-*"))


def test_participant_must_be_observed_in_selected_segment(material):
    with pytest.raises(DomainError) as error:
        build_bundle(
            input_report(material),
            0,
            3,
            "Approach",
            [{"role_key": "actor", "role_name": "Actor", "track_ids": [999]}],
            material["output_root"],
        )
    assert error.value.code == "EXPORT_PARTICIPANT_MISSING"


def test_decode_failure_removes_partial_package(material, monkeypatch):
    from mouse_harness import clip_export

    def fail_encode(source, destination, *args):
        destination.write_bytes(b"partial video")
        raise DomainError("decode failed", "EXPORT_MEDIA_DECODE_ERROR")

    monkeypatch.setattr(clip_export, "encode_clip", fail_encode)
    with pytest.raises(DomainError) as error:
        build_bundle(input_report(material), 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_MEDIA_DECODE_ERROR"
    assert list(material["output_root"].iterdir()) == []


def test_track_timestamp_mismatch_is_not_silently_reindexed(material):
    frames = copy.deepcopy(material["frames"])
    frames[2]["time"] += 0.2
    material["tracks"].write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(DomainError) as error:
        build_bundle(input_report(material), 1, 4, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_MEDIA_MAPPING"


def test_unsupported_vfr_video_is_refused_before_export(material, media_tools):
    original = material["video"]
    vfr = original.parent / "vfr.mp4"
    subprocess.run(
        [
            media_tools["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(original),
            "-vf",
            "setpts='if(lt(N,6),N/(6*TB),(N+2)/(6*TB))'",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            "-an",
            str(vfr),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    metadata = copy.deepcopy(material["metadata_value"])
    metadata["binding"]["source_video_sha256"] = digest(vfr)
    material["video"] = vfr
    material["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DomainError) as error:
        build_bundle(input_report(material), 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_UNSUPPORTED_VFR"


def test_source_changed_during_export_is_not_published(material, monkeypatch):
    from mouse_harness import clip_export

    original_encode = clip_export.encode_clip
    report = input_report(material)

    def encode_then_change(*args):
        original_encode(*args)
        with material["tracks"].open("ab") as stream:
            stream.write(b" ")

    monkeypatch.setattr(clip_export, "encode_clip", encode_then_change)
    with pytest.raises(DomainError) as error:
        build_bundle(report, 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_SOURCE_CHANGED"
    assert list(material["output_root"].iterdir()) == []


def test_run_local_source_decode_cache_reuses_only_verified_matching_input(material, monkeypatch):
    from mouse_harness import clip_export

    original = clip_export.inspect_video
    inspections = []

    def inspect(path, *args, **kwargs):
        if Path(path) == material["video"]:
            inspections.append(kwargs["timeout_seconds"])
        return original(path, *args, **kwargs)

    monkeypatch.setattr(clip_export, "inspect_video", inspect)
    report, cache = input_report(material), {}
    first = build_bundle(report, 0, 3, "Approach", [], material["output_root"], source_media_cache=cache)
    second = build_bundle(report, 3, 6, "Approach", [], material["output_root"], source_media_cache=cache)
    assert first["frame_count"] == second["frame_count"] == 3
    assert inspections == [600] and len(cache) == 1
    assert gray_frame_values(
        Path(second["path"]) / "clip.mp4", material["tools"] if "tools" in material else resolve_media_tools()
    ) == pytest.approx([60, 80, 100], abs=3)
    with material["tracks"].open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(DomainError) as error:
        build_bundle(report, 6, 9, "Approach", [], material["output_root"], source_media_cache=cache)
    assert error.value.code == "EXPORT_SOURCE_CHANGED"


def test_cached_source_decode_still_checks_updated_metadata(material):
    cache = {}
    build_bundle(
        input_report(material), 0, 3, "Approach", [], material["output_root"], source_media_cache=cache
    )
    metadata = copy.deepcopy(material["metadata_value"])
    metadata["clip"]["fps"] = 5
    material["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DomainError) as error:
        build_bundle(
            input_report(material), 3, 6, "Approach", [], material["output_root"], source_media_cache=cache
        )
    assert error.value.code == "EXPORT_MEDIA_MAPPING"


def test_invalid_media_cannot_become_a_bundle(material):
    material["video"].write_bytes(b"not a video")
    metadata = copy.deepcopy(material["metadata_value"])
    metadata["binding"]["source_video_sha256"] = digest(material["video"])
    material["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DomainError) as error:
        build_bundle(input_report(material), 0, 3, "Approach", [], material["output_root"])
    assert error.value.code == "EXPORT_MEDIA_DECODE_ERROR"
    assert not material["output_root"].exists()
