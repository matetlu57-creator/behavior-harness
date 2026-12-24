"""An authorized source-sized crop is one real encoded sample; manual limits stay bounded."""

import json
import subprocess
from pathlib import Path

import pytest

from test_clip_export import media_tools as media_tools, KEYPOINT_NAMES
from test_langgraph_workflow import offline as offline, no_network as no_network, prepare
from mouse_harness import analysis_worker
from mouse_harness.clip_export import build_bundle, _sha256
from mouse_harness.domain import DomainError, inspect_inputs
from mouse_harness.store import connect, uid


def test_source_scoped_refinement_longer_than_3000_frames_is_not_split(
    client, offline, media_tools, tmp_path
):
    root = tmp_path / "long-source"
    root.mkdir()
    video = root / "original.mp4"
    count, fps = 3001, 100
    subprocess.run(
        [
            media_tools["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=gray:s=64x48:r=100",
            "-frames:v",
            str(count),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    detections = [{"track_id": 1, "box": [1, 2, 30, 40], "keypoints": [[5, 6, 0.9]] * 7}]
    tracks = root / "tracks.json"
    tracks.write_text(
        json.dumps([{"frame": i, "time": i / fps, "detections": detections} for i in range(count)]),
        encoding="utf-8",
    )
    metadata = root / "metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "clip": {"fps": fps, "width": 64, "height": 48, "frame_count": count},
                "pose": {"keypoint_names": KEYPOINT_NAMES},
                "binding": {"source_video_sha256": _sha256(video)},
            }
        ),
        encoding="utf-8",
    )
    report = inspect_inputs([video, tracks, metadata])
    assert report["valid"] and report["input_complete"]
    with pytest.raises(DomainError) as error:
        build_bundle(report, 0, count, "Grooming", [], tmp_path / "manual")
    assert error.value.code == "EXPORT_LIMIT"
    frozen = prepare(client, offline, text="找理毛，前2秒，每段2秒")
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (frozen["id"],)).fetchone()[0]
        )
    snapshot["input_report"] = report
    snapshot.update(run_id=frozen["id"], conversation_id=offline[0]["id"])
    snapshot["plan"].update(
        start_frame=0,
        end_frame=count,
        fps=fps,
        source_video_sha256=_sha256(video),
        delivery_policy="gemini_tools_archive_v1",
    )
    candidate = {
        "candidate_id": uid(),
        "behavior_id": "Grooming",
        "start_frame": 0,
        "end_frame": count,
        "crop_start_frame": 0,
        "crop_end_frame": count,
        "visual_track_ids": [1],
        "participants_complete": True,
        "visible_evidence_summary": "SYNTHETIC SOFTWARE TEST ONLY",
        "sources": [{"request_sha256": "a" * 64, "response_sha256": "b" * 64, "evidence_id": "synthetic"}],
    }
    analysis_worker.publish_candidates(snapshot, [candidate])
    with connect() as db:
        artifacts = db.execute(
            "SELECT * FROM conversation_artifacts WHERE run_id=?", (frozen["id"],)
        ).fetchall()
    assert len(artifacts) == 1
    folder = Path(artifacts[0]["video_path"]).parent
    exported_metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    assert exported_metadata["clip"]["frame_count"] == count
    assert exported_metadata["provenance"]["input_frame_range"] == {
        "start": 0,
        "end": count,
        "convention": "half_open",
    }
    assert exported_metadata["settings"]["max_export_frames"] == count
    summary = json.loads(artifacts[0]["summary"])
    assert summary["start_seconds"] == 0 and summary["end_seconds"] == count / fps
    assert json.loads((folder / "tracks.json").read_text(encoding="utf-8"))[-1]["frame"] == count - 1
