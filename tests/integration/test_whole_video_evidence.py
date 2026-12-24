import copy
import json
import subprocess
from pathlib import Path

import pytest

from test_clip_export import material as material, media_tools as media_tools, digest
from mouse_harness.analysis_worker import prepare_evidence
from mouse_harness.domain import DomainError, inspect_inputs
from mouse_harness.media_tools import inspect_video


def test_whole_evidence_exceeds_old_3000_frame_limit_without_temporal_split(
    material, media_tools, monkeypatch, tmp_path
):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    count, fps = 3001, 30
    source = material["video"].with_name("long.mp4")
    subprocess.run(
        [
            media_tools["ffmpeg"],
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=gray:s=64x48:r=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=8000",
            "-t",
            str(count / fps),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-y",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    frames = [
        {"frame": i, "time": i / fps, "detections": copy.deepcopy(material["frames"][0]["detections"])}
        for i in range(count)
    ]
    material["tracks"].write_text(json.dumps(frames), encoding="utf-8")
    meta = material["metadata_value"]
    meta["clip"].update(fps=fps, frame_count=count)
    meta["source"]["end_frame"] = meta["source"]["start_frame"] + count - 1
    meta["binding"]["source_video_sha256"] = digest(source)
    material["metadata"].write_text(json.dumps(meta), encoding="utf-8")
    report = inspect_inputs([source, material["tracks"], material["metadata"]])
    assert report["valid"], report
    original = digest(source)
    snapshot = {"run_id": "a" * 32, "plan": {"evidence_mode": "whole_video_v1"}, "input_report": report}
    chunk = {"start_frame": 0, "end_frame": count}
    video, tracks, _ = prepare_evidence(snapshot, chunk, "b" * 32)
    assert inspect_video(video, media_tools["ffprobe"])["frame_count"] == len(tracks) == count
    probe = subprocess.run(
        [media_tools["ffprobe"], "-v", "error", "-show_streams", "-of", "json", str(video)],
        check=True,
        capture_output=True,
        timeout=15,
    )
    assert {s["codec_type"] for s in json.loads(probe.stdout)["streams"]} == {"video"}
    assert not (video.parent / "source").exists()
    overlay = (video.parent / "overlay.ass").read_text(encoding="utf-8")
    assert "frame=3000" in overlay and overlay.count("ID 1") == count
    assert digest(source) == original
    with pytest.raises(DomainError) as error:
        prepare_evidence(snapshot, {"start_frame": 0, "end_frame": count - 1}, "c" * 32)
    assert error.value.code == "WHOLE_VIDEO_SCOPE_INVALID"
    assert len(list(Path(video.parent).glob("*.mp4"))) == 1
