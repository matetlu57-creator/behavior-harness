"""Harness I/O only: Gemini owns interpretation; no local identity association."""

import json
from pathlib import Path

from test_clip_export import material as material, media_tools as media_tools, input_report
from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import prepared, PaidFake
from mouse_harness import analysis_worker as ledger
from mouse_harness.behavior_test import run_authorized, token_receipt
from mouse_harness.graph_runtime import trace
from mouse_harness.harness_tools import declarations
from mouse_harness.media_tools import run_media_command
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect


def test_original_picture_evidence_only_removes_audio_without_id_overlay(
    material, media_tools, monkeypatch, tmp_path
):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    report = input_report(material)
    snapshot = {
        "run_id": "a" * 32,
        "input_report": report,
        "plan": {"evidence_mode": "whole_video_v1", "evidence_style": "original_pixels"},
    }
    video, frames, _ = ledger.prepare_evidence(snapshot, {"start_frame": 0, "end_frame": 12}, "b" * 32)
    assert len(frames) == 12
    assert not (video.parent / "overlay.ass").exists()
    hashes = []
    for path in (material["video"], video):
        hashes.append(
            json.loads(
                run_media_command(
                    [
                        media_tools["ffprobe"],
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_packets",
                        "-show_data_hash",
                        "sha256",
                        "-show_entries",
                        "packet=pts,dts,duration,data_hash",
                        "-of",
                        "json",
                        path,
                    ]
                )
            )["packets"]
        )
    assert hashes[0] == hashes[1]


def test_explicit_json_tools_preserve_legacy_visual_only_permissions():
    def names(value):
        return {f["name"] for f in value[0]["functionDeclarations"]}

    assert "read_tracks" not in names(declarations(visual_only=True, whole_video=True))
    assert names(declarations(visual_only=True, whole_video=True, json_access=True)) == {
        "read_tracks",
        "read_tracks_at_times",
        "read_source_metadata",
        "read_task_memory",
    }


class GeminiToolFixture(PaidFake):
    def generate(self, payload):
        context = None
        for message in reversed(payload["contents"]):
            for part in reversed(message["parts"]):
                if "text" in part:
                    context = json.loads(part["text"]).get("application_context")
                    if context:
                        break
            if context:
                break
        if context["current_stage"] == "behavior_detect" and not any(
            "functionResponse" in part for message in payload["contents"] for part in message["parts"]
        ):
            body = {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "read_source_metadata",
                                        "args": {"filename": "metadata.json"},
                                    }
                                },
                                {
                                    "functionCall": {
                                        "name": "read_tracks",
                                        "args": {"start_frame": 0, "end_frame": 2},
                                    }
                                },
                            ],
                        },
                    }
                ]
            }
        else:
            if context["current_stage"] == "behavior_detect":
                responses = [
                    p["functionResponse"]
                    for c in payload["contents"]
                    for p in c["parts"]
                    if "functionResponse" in p
                ]
                assert {r["name"] for r in responses} == {"read_source_metadata", "read_tracks"}
                metadata = next(r["response"] for r in responses if r["name"] == "read_source_metadata")
                assert metadata["data"]["clip"]["frame_count"] == 24
                tracking = next(r["response"] for r in responses if r["name"] == "read_tracks")
                assert len(tracking["frames"]) == 2
                assert tracking["frames"][0]["detections"][0]["track_id"] == 1
            body = OfflineProvider.generate(self, payload)
        body["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "totalTokenCount": 1100,
        }
        return body


def test_gemini_can_read_registered_json_via_tools_and_return_candidates(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, whole=True, json_tools=True)
    run_authorized(**run, provider_factory=GeminiToolFixture)
    current = trace(run["run_id"])
    assert current["state"] == "awaiting_confirmation", current
    assert current["cloud_calls"] == 3
    from mouse_harness.config import data_root

    receipt = json.loads(
        (data_root() / "graph_runs" / run["run_id"] / "media/scope-0/evidence-receipt.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["evidence"]["view"] == "full_frame_original_pixels_no_overlay"
    for call in token_receipt(run["run_id"])["calls"]:
        assert call["token_preflight_seconds"] >= 0
        assert call["generation_elapsed_seconds"] >= 0
        assert call["generation_started_at"] <= call["generation_finished_at"]
    with connect() as db:
        tools = [
            dict(r)
            for r in db.execute("SELECT name,state FROM harness_tools WHERE run_id=?", (run["run_id"],))
        ]
    assert {r["name"] for r in tools} == {"read_source_metadata", "read_tracks"}
    assert all(r["state"] == "completed" for r in tools)
    for path in (tmp_path / "appdata/harness_context" / run["run_id"]).glob("*/request.json"):
        p = json.loads(path.read_text(encoding="utf-8"))
        assert "JSON" in p["systemInstruction"]["parts"][0]["text"]
    assert Path(tmp_path / "authorization_scope.json").is_file()


def test_json_time_lookup_only_returns_requested_data_without_local_association(
    client, offline, tmp_path, monkeypatch
):
    from mouse_harness.behavior_test import snapshot_for_test
    from mouse_harness.harness_session import StageSession
    from mouse_harness.harness_tools import invoke

    run = prepared(client, offline, tmp_path, monkeypatch, whole=True, json_tools=True)
    snapshot = snapshot_for_test(run["run_id"])
    tracks = json.loads(Path(snapshot["prepared_evidence"]["tracks_file"]).read_text(encoding="utf-8"))
    chunk = snapshot["plan"]["chunks"][0]
    call = StageSession(snapshot, None).create_call(chunk, "behavior_detect")

    def read(args):
        return invoke(
            "read_tracks_at_times",
            args,
            snapshot=snapshot,
            chunk=chunk,
            tracks=tracks,
            attempt_id=call,
            evidence_round=0,
        )[0]

    result = read({"times_seconds": [0.0, 1.0, 3.0]})
    assert [f["frame"] for f in result["frames"]] == [0, 6, 18]
    assert result["association_performed_by_harness"] is False
    assert result["frames"][1]["detections"][0] == {
        k: tracks[6]["detections"][0][k] for k in ("track_id", "box")
    }
    assert "keypoints" not in result["frames"][0]["detections"][0]
    assert (
        len(
            read({"times_seconds": [0.0], "include_keypoints": True})["frames"][0]["detections"][0][
                "keypoints"
            ]
        )
        == 7
    )
    assert read({"times_seconds": [4.0]})["error"] == "TOOL_SCOPE_INVALID"
    assert read({"times_seconds": [-1.0]})["error"] == "TOOL_ARGUMENT_INVALID"
    metadata, _ = invoke(
        "read_source_metadata",
        {"filename": "other.json"},
        snapshot=snapshot,
        chunk=chunk,
        tracks=tracks,
        attempt_id=call,
        evidence_round=0,
    )
    assert metadata["error"] == "TOOL_ARGUMENT_INVALID"
