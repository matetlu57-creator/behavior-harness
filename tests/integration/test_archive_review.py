"""Archive review is local, frame-indexed, and separate from original candidates."""

import asyncio
import hashlib
import http.client
import io
import json
import os
import socket
import subprocess
import threading
import time
import zipfile
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from mouse_harness.archive_review import (
    DEFAULT_UVICORN_KEEP_ALIVE_S,
    PASS_RATE_UNAVAILABLE,
    build_review_uvicorn_kwargs,
    compute_pass_rate_stats,
    create_archive_review_app,
    review_server_loop_factory,
)
from mouse_harness.media_tools import resolve_media_tools


@pytest.fixture
def review_archive(tmp_path):
    archive = tmp_path / "archive"
    clip = archive / "clips" / "sample-a"
    clip.mkdir(parents=True)
    values = {
        "annotation.json": {"behavior": "Grooming", "mouse_ids": [7]},
        "metadata.json": {
            "clip": {"fps": 30, "width": 1920, "height": 1080, "frame_count": 2},
            "source": {"start_frame": 300, "end_frame": 301, "start_time": 10, "end_time": 10.0667},
            "provenance": {"analysis_provenance": {"model": "gemini-4-argon"}},
        },
        "tracks.json": [
            {"frame": 0, "detections": [{"track_id": 7, "box": [10, 20, 30, 40]}]},
            {"frame": 1, "detections": [{"track_id": 9, "box": [50, 60, 70, 80]}]},
        ],
    }
    for name, value in values.items():
        (clip / name).write_text(json.dumps(value), encoding="utf-8")
    (clip / "clip.mp4").write_bytes(b"0123456789abcdef")
    (archive / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "test-run",
                "samples": [
                    {
                        "output_id": "sample-a",
                        "files": [{"path": f"clips/sample-a/{name}"} for name in (*values, "clip.mp4")],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return archive


def test_frames_do_not_fill_missing_target_and_video_supports_ranges(review_archive, tmp_path):
    with TestClient(create_archive_review_app(review_archive, tmp_path / "reviews")) as client:
        index = client.get("/api/review").json()
        assert index["samples"][0]["mouse_ids"] == [7]
        assert index["samples"][0]["source"]["start_frame"] == 300
        frames = client.get("/api/clips/sample-a/overlay").json()["frames"]
        assert frames[0] == [{"track_id": 7, "box": [10, 20, 30, 40]}]
        assert frames[1] == [{"track_id": 9, "box": [50, 60, 70, 80]}]
        response = client.get("/api/clips/sample-a/clip.mp4", headers={"Range": "bytes=4-7"})
        assert response.status_code == 206
        assert response.content == b"4567"
        assert client.get("/api/clips/sample-a/manifest.json").status_code == 404
        assert client.get("/api/clips/not-a-sample/clip.mp4").status_code == 404
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "no-store" in root_resp.headers.get("cache-control", "")
        assert "no-store" in client.get("/review.css").headers.get("cache-control", "")
        assert "no-store" in client.get("/review.js").headers.get("cache-control", "")


def test_saved_history_survives_restart_without_changing_archive(review_archive, tmp_path):
    before = {
        str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in review_archive.rglob("*") if f.is_file()
    }
    reviews = tmp_path / "reviews"
    payload = {"decision": "accepted", "corrected_behavior": "Rearing", "note": "核对后的说明"}
    with TestClient(create_archive_review_app(review_archive, reviews)) as client:
        response = client.put("/api/reviews/sample-a", json=payload)
        assert response.status_code == 200
        assert response.json()["revision"] == 1
        assert response.json()["reviewer_identity_assurance"] == "local_self_attestation_no_authentication"
        assert (
            client.put("/api/reviews/sample-a", json={**payload, "decision": "human_confirmed"}).status_code
            == 422
        )
        assert (
            client.put(
                "/api/reviews/sample-a", json={**payload, "corrected_behavior": "invented"}
            ).status_code
            == 422
        )
        assert client.put("/api/reviews/missing", json=payload).status_code == 404
        assert (
            client.put(
                "/api/reviews/sample-a", json={**payload, "decision": "pending", "note": "=1+1"}
            ).status_code
            == 200
        )
    with TestClient(create_archive_review_app(review_archive, reviews)) as client:
        saved = client.get("/api/review").json()["reviews"]["sample-a"]
        assert saved["decision"] == "pending"
        assert saved["revision"] == 2
        assert client.get("/api/review").json()["samples"][0]["behavior"] == "Grooming"
        exported = client.get("/api/export/json").json()
        assert [r["decision"] for r in exported["history"]] == ["accepted", "pending"]
        assert "'=1+1" in client.get("/api/export/csv").text
    assert before == {
        str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in review_archive.rglob("*") if f.is_file()
    }


def test_reject_wrong_frame_origin_and_writes_inside_archive(review_archive, tmp_path):
    with pytest.raises(ValueError, match="原始归档"):
        create_archive_review_app(review_archive, review_archive / "reviews")
    tracks = review_archive / "clips/sample-a/tracks.json"
    values = json.loads(tracks.read_text(encoding="utf-8"))
    values[0]["frame"] = 300
    tracks.write_text(json.dumps(values), encoding="utf-8")
    with TestClient(create_archive_review_app(review_archive, tmp_path / "reviews")) as client:
        assert client.get("/api/clips/sample-a/overlay").status_code == 422


def test_archive_path_escape_is_rejected(review_archive, tmp_path):
    manifest = review_archive / "manifest.json"
    values = json.loads(manifest.read_text(encoding="utf-8"))
    values["samples"][0]["files"][0]["path"] = "../outside/annotation.json"
    manifest.write_text(json.dumps(values), encoding="utf-8")
    with pytest.raises(ValueError, match="超出归档目录"):
        create_archive_review_app(review_archive, tmp_path / "reviews")


def test_crop_clip_with_selected_mouse_ids_keeps_archive_immutable(tmp_path):
    tools = resolve_media_tools()
    ffmpeg = tools["ffmpeg"]
    ffprobe = tools["ffprobe"]

    archive = tmp_path / "archive"
    clip_dir = archive / "clips" / "sample-a"
    clip_dir.mkdir(parents=True)

    src_mp4 = clip_dir / "clip.mp4"
    subprocess.run(
        [
            str(ffmpeg),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=64x64:d=0.4",
            "-r",
            "30",
            "-frames:v",
            "12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(src_mp4),
        ],
        check=True,
    )

    tracks = [
        {
            "frame": i,
            "time": round(i / 30.0, 6),
            "detections": [
                {"track_id": 1, "box": [5 + i, 5, 20 + i, 20], "keypoints": [[10.0, 10.0, 0.9]] * 7},
                {"track_id": 2, "box": [22, 10, 38, 28], "keypoints": [[25.0, 15.0, 0.95]] * 7},
                {"track_id": 4, "box": [40, 20, 56, 42], "keypoints": [[45.0, 28.0, 0.88]] * 7},
            ],
        }
        for i in range(12)
    ]
    (clip_dir / "annotation.json").write_text(
        json.dumps({"behavior": "Social clustering", "mouse_ids": [1, 2]}), encoding="utf-8"
    )
    (clip_dir / "metadata.json").write_text(
        json.dumps(
            {
                "clip": {"fps": 30.0, "width": 64, "height": 64, "frame_count": 12},
                "source": {
                    "video_filename": "demo.mp4",
                    "start_frame": 100,
                    "end_frame": 111,
                    "start_time": 10.0,
                    "end_time": 10.4,
                },
                "provenance": {"analysis_provenance": {"model": "group_v3_fn_audit"}},
            }
        ),
        encoding="utf-8",
    )
    (clip_dir / "tracks.json").write_text(json.dumps(tracks), encoding="utf-8")
    (archive / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "crop-test-run",
                "samples": [
                    {
                        "output_id": "sample-a",
                        "files": [
                            {"path": f"clips/sample-a/{fn}"}
                            for fn in ("annotation.json", "metadata.json", "tracks.json", "clip.mp4")
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    before = {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in archive.rglob("*") if f.is_file()}
    reviews_dir = tmp_path / "reviews"

    with TestClient(create_archive_review_app(archive, reviews_dir)) as client:
        # Invalid requests must return 422
        assert (
            client.post(
                "/api/clips/sample-a/crop",
                json={"start_frame": 5, "end_frame": 5, "mouse_ids": [1], "behavior": "Social clustering"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/clips/sample-a/crop",
                json={"start_frame": 2, "end_frame": 8, "mouse_ids": [], "behavior": "Social clustering"},
            ).status_code
            == 422
        )

        res = client.post(
            "/api/clips/sample-a/crop",
            json={
                "start_frame": 2,
                "end_frame": 8,
                "mouse_ids": [4, 1, 2],
                "behavior": "Social clustering",
                "note": "自定义裁剪",
            },
        )
        assert res.status_code == 200, res.text
        crop = res.json()
        crop_id = crop["crop_id"]
        assert crop["frame_count"] == 7
        assert crop["mouse_ids"] == [1, 2, 4]
        assert crop["behavior"] == "Social clustering"

        # Verify output files strictly inside reviews_dir / "cropped_clips"
        crop_path = reviews_dir / "cropped_clips" / crop_id
        assert crop_path.is_dir()
        ann_out = json.loads((crop_path / "annotation.json").read_text(encoding="utf-8"))
        assert ann_out["mouse_ids"] == [1, 2, 4]
        assert ann_out["frame_range"] == {"start": 0, "end": 6}

        tracks_out = json.loads((crop_path / "tracks.json").read_text(encoding="utf-8"))
        assert len(tracks_out) == 7
        assert [f["frame"] for f in tracks_out] == list(range(7))
        assert len(tracks_out[0]["detections"][0]["keypoints"]) == 7

        probe = subprocess.run(
            [
                str(ffprobe),
                "-v",
                "error",
                "-count_frames",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=nb_read_frames",
                "-of",
                "json",
                str(crop_path / "clip.mp4"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        nb_frames = int(json.loads(probe.stdout)["streams"][0]["nb_read_frames"])
        assert nb_frames == 7

        # Verify GET /api/crops, bundle.zip, media, and review persistence with selected_mouse_ids
        assert len(client.get("/api/crops").json()["crops"]) == 1
        assert client.head(f"/api/crops/{crop_id}/clip.mp4").status_code == 200
        assert client.get(f"/api/crops/{crop_id}/not_allowed.txt").status_code == 404

        zip_resp = client.get(f"/api/crops/{crop_id}/bundle.zip")
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = set(zf.namelist())
            assert names == {
                f"{crop_id}/annotation.json",
                f"{crop_id}/metadata.json",
                f"{crop_id}/tracks.json",
                f"{crop_id}/clip.mp4",
            }

        save_resp = client.put(
            "/api/reviews/sample-a",
            json={
                "decision": "accepted",
                "corrected_behavior": "Social clustering",
                "note": "含自定义ID",
                "selected_mouse_ids": [4, 2, 1],
                "crop_start_frame": 2,
                "crop_end_frame": 8,
            },
        )
        assert save_resp.status_code == 200
        assert save_resp.json()["selected_mouse_ids"] == [1, 2, 4]

        del_resp = client.delete(f"/api/crops/{crop_id}")
        assert del_resp.status_code == 200
        assert client.get("/api/crops").json()["crops"] == []
        assert not crop_path.exists()

    assert before == {
        str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in archive.rglob("*") if f.is_file()
    }


def _make_multi_sample_archive(tmp_path: Path) -> Path:
    archive = tmp_path / "multi_archive"
    specs = [
        ("sample-a", "Grooming", [1], 100),
        ("sample-b", "Grooming", [2], 200),
        ("sample-c", "Rearing", [3], 300),
        ("sample-d", "Attack", [4, 5], 400),
    ]
    manifest_samples = []
    for sample_id, behavior, mouse_ids, start_frame in specs:
        clip = archive / "clips" / sample_id
        clip.mkdir(parents=True)
        values = {
            "annotation.json": {"behavior": behavior, "mouse_ids": mouse_ids},
            "metadata.json": {
                "clip": {"fps": 30, "width": 640, "height": 480, "frame_count": 2},
                "source": {
                    "video_filename": "demo.mp4",
                    "start_frame": start_frame,
                    "end_frame": start_frame + 1,
                    "start_time": round(start_frame / 30.0, 4),
                    "end_time": round((start_frame + 2) / 30.0, 4),
                },
                "provenance": {"analysis_provenance": {"model": "gemini-4-argon"}},
            },
            "tracks.json": [
                {"frame": 0, "detections": [{"track_id": mouse_ids[0], "box": [1, 2, 30, 40]}]},
                {"frame": 1, "detections": [{"track_id": mouse_ids[0], "box": [5, 6, 35, 45]}]},
            ],
        }
        for name, value in values.items():
            (clip / name).write_text(json.dumps(value), encoding="utf-8")
        (clip / "clip.mp4").write_bytes(b"0123456789abcdef")
        manifest_samples.append(
            {
                "output_id": sample_id,
                "files": [{"path": f"clips/{sample_id}/{name}"} for name in (*values, "clip.mp4")],
            }
        )
    (archive / "manifest.json").write_text(
        json.dumps({"run_id": "multi-run", "samples": manifest_samples}),
        encoding="utf-8",
    )
    return archive


def test_overlay_cache_hits_invalidates_on_change_and_bounds_lru(tmp_path):
    archive = _make_multi_sample_archive(tmp_path)
    app = create_archive_review_app(archive, tmp_path / "reviews", overlay_cache_size=2)
    cache = app.state.overlay_cache

    with TestClient(app) as client:
        r1 = client.get("/api/clips/sample-a/overlay")
        assert r1.status_code == 200
        assert cache.misses == 1
        assert cache.hits == 0
        assert len(cache) == 1

        # Second fetch of sample-a should be a cache hit.
        r2 = client.get("/api/clips/sample-a/overlay")
        assert r2.status_code == 200
        assert r2.json() == r1.json()
        assert cache.hits == 1
        assert cache.misses == 1

        # Fill cache to capacity (2) and then insert a 3rd entry to evict LRU (sample-a).
        assert client.get("/api/clips/sample-b/overlay").status_code == 200
        assert len(cache) == 2
        assert client.get("/api/clips/sample-c/overlay").status_code == 200
        assert len(cache) == 2
        assert cache.misses == 3

        # sample-b is still cached (hit), while sample-a was evicted (miss).
        assert client.get("/api/clips/sample-b/overlay").status_code == 200
        assert cache.hits == 2
        assert client.get("/api/clips/sample-a/overlay").status_code == 200
        assert cache.misses == 4
        assert len(cache) == 2

        # Modifying tracks.json must invalidate the cache via (path, mtime_ns, size).
        tracks_path = archive / "clips" / "sample-a" / "tracks.json"
        updated_tracks = [
            {"frame": 0, "detections": [{"track_id": 1, "box": [11, 22, 33, 44]}]},
            {"frame": 1, "detections": [{"track_id": 1, "box": [55, 66, 77, 88]}]},
        ]
        tracks_path.write_text(json.dumps(updated_tracks, indent=2), encoding="utf-8")
        stat = tracks_path.stat()
        os.utime(tracks_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        r_updated = client.get("/api/clips/sample-a/overlay")
        assert r_updated.status_code == 200
        assert r_updated.json()["frames"][0] == [{"track_id": 1, "box": [11, 22, 33, 44]}]
        assert cache.misses == 5

        # Invalid tracks.json must return 422 rather than stale cached bytes.
        bad_tracks = [
            {"frame": 99, "detections": [{"track_id": 1, "box": [11, 22, 33, 44]}]},
            {"frame": 100, "detections": [{"track_id": 1, "box": [55, 66, 77, 88]}]},
        ]
        tracks_path.write_text(json.dumps(bad_tracks), encoding="utf-8")
        stat = tracks_path.stat()
        os.utime(tracks_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000))
        assert client.get("/api/clips/sample-a/overlay").status_code == 422


def test_pass_rate_summary_handles_zero_denominator_and_per_behavior_rates(tmp_path):
    archive = _make_multi_sample_archive(tmp_path)

    # Pure helper check with zero samples -> 无法计算.
    empty_stats = compute_pass_rate_stats([], {})
    assert empty_stats["overall"]["decided"] == 0
    assert empty_stats["overall"]["pass_rate"] is None
    assert empty_stats["overall"]["pass_rate_display"] == PASS_RATE_UNAVAILABLE

    with TestClient(create_archive_review_app(archive, tmp_path / "reviews")) as client:
        initial = client.get("/api/review").json()["pass_rate_summary"]
        assert initial["overall"]["decided"] == 0
        assert initial["overall"]["pass_rate"] is None
        assert initial["overall"]["pass_rate_display"] == "无法计算"
        assert initial["by_behavior"]["Grooming"]["pass_rate_display"] == "无法计算"

        # Uncertain does not count toward denominator (accepted + rejected).
        assert (
            client.put(
                "/api/reviews/sample-a",
                json={"decision": "uncertain", "corrected_behavior": "Grooming", "note": ""},
            ).status_code
            == 200
        )
        after_uncertain = client.get("/api/review").json()["pass_rate_summary"]
        assert after_uncertain["overall"]["uncertain"] == 1
        assert after_uncertain["overall"]["decided"] == 0
        assert after_uncertain["overall"]["pass_rate"] is None
        assert after_uncertain["overall"]["pass_rate_display"] == "无法计算"
        assert after_uncertain["by_behavior"]["Grooming"]["pass_rate_display"] == "无法计算"

        # Record accepted/rejected decisions across behaviors.
        assert (
            client.put(
                "/api/reviews/sample-b",
                json={"decision": "accepted", "corrected_behavior": "Grooming", "note": ""},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/reviews/sample-c",
                json={"decision": "rejected", "corrected_behavior": "Rearing", "note": ""},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/reviews/sample-d",
                json={"decision": "accepted", "corrected_behavior": "Attack", "note": ""},
            ).status_code
            == 200
        )

        summary = client.get("/api/review").json()["pass_rate_summary"]
        assert summary["overall"]["accepted"] == 2
        assert summary["overall"]["rejected"] == 1
        assert summary["overall"]["uncertain"] == 1
        assert summary["overall"]["decided"] == 3
        assert summary["overall"]["pass_rate"] == pytest.approx(2 / 3, abs=1e-5)
        assert summary["overall"]["pass_rate_display"] == "66.7%"

        assert summary["by_behavior"]["Grooming"]["decided"] == 1
        assert summary["by_behavior"]["Grooming"]["pass_rate"] == 1.0
        assert summary["by_behavior"]["Grooming"]["pass_rate_display"] == "100.0%"

        assert summary["by_behavior"]["Rearing"]["decided"] == 1
        assert summary["by_behavior"]["Rearing"]["pass_rate"] == 0.0
        assert summary["by_behavior"]["Rearing"]["pass_rate_display"] == "0.0%"

        assert summary["by_behavior"]["Attack"]["decided"] == 1
        assert summary["by_behavior"]["Attack"]["pass_rate_display"] == "100.0%"

        assert summary["by_behavior"]["Chasing"]["decided"] == 0
        assert summary["by_behavior"]["Chasing"]["pass_rate"] is None
        assert summary["by_behavior"]["Chasing"]["pass_rate_display"] == "无法计算"

        exported = client.get("/api/export/json").json()
        assert exported["pass_rate_summary"] == summary


def test_uvicorn_config_helper_and_live_http_range_server(review_archive, tmp_path):
    app = create_archive_review_app(review_archive, tmp_path / "reviews")
    # StaticFiles root mount must remain the last route for downstream wrappers.
    assert getattr(app.routes[-1], "path", None) == ""

    kwargs = build_review_uvicorn_kwargs(app, port=8772)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8772
    assert kwargs["timeout_keep_alive"] == DEFAULT_UVICORN_KEEP_ALIVE_S
    assert kwargs["timeout_keep_alive"] >= 60
    assert kwargs["timeout_graceful_shutdown"] == 5
    assert kwargs["access_log"] is False
    assert kwargs["loop"] == "mouse_harness.archive_review:review_server_loop_factory"

    loop = review_server_loop_factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()

    # Boot a real Uvicorn server on an ephemeral local port and verify keep-alive + Range requests.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(**build_review_uvicorn_kwargs(app, port=port))
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/review")
            resp1 = conn.getresponse()
            body1 = json.loads(resp1.read().decode("utf-8"))
            assert resp1.status == 200
            assert body1["pass_rate_summary"]["overall"]["pass_rate_display"] == "无法计算"

            # Reuse the same HTTP/1.1 keep-alive connection for overlay + 206 Range media.
            conn.request("GET", "/api/clips/sample-a/overlay")
            resp2 = conn.getresponse()
            body2 = json.loads(resp2.read().decode("utf-8"))
            assert resp2.status == 200
            assert len(body2["frames"]) == 2

            conn.request("GET", "/api/clips/sample-a/clip.mp4", headers={"Range": "bytes=2-5"})
            resp3 = conn.getresponse()
            chunk = resp3.read()
            assert resp3.status == 206
            assert chunk == b"2345"
        finally:
            conn.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        assert not thread.is_alive()


def test_archive_review_frontend_assets_idle_and_pass_rate_invariants():
    root = Path(__file__).resolve().parents[2]
    assets_dir = root / "assets" / "archive_review"
    html_text = (assets_dir / "index.html").read_text(encoding="utf-8")
    css_text = (assets_dir / "review.css").read_text(encoding="utf-8")
    js_text = (assets_dir / "review.js").read_text(encoding="utf-8")

    # Pass-rate UI hooks and idle notice must exist in HTML.
    for token in (
        'id="overall-pass-rate"',
        'id="pass-rate-overall-detail"',
        'id="pass-rate-by-behavior"',
        'id="playback-idle-notice"',
    ):
        assert token in html_text

    # Containment / content-visibility performance rules must exist in CSS.
    assert "content-visibility: auto;" in css_text
    assert "contain-intrinsic-size:" in css_text

    # JS must enforce on-demand single-chain pump, visibility/idle pause, request timeouts, and pass-rate.
    for token in (
        "function startPump()",
        "function stopPump()",
        "cancelVideoFrameCallback",
        "cancelAnimationFrame",
        'addEventListener("visibilitychange"',
        'addEventListener("pagehide"',
        "IDLE_PAUSE_MS",
        "AbortSignal.timeout",
        "AbortSignal.any",
        "DEFAULT_REQUEST_TIMEOUT_MS",
        "function formatPassRate(",
        "无法计算",
        "releaseVideo(",
    ):
        assert token in js_text
    # Must NOT unconditionally kick off an infinite pump() loop at module startup.
    assert "\n    pump();\n" not in js_text
