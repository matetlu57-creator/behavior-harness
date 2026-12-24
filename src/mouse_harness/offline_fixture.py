"""Explicit synthetic protocol fixture. No network client, credentials or model SDK."""

import copy
import json
import subprocess

from .config import data_root
from .domain import DomainError, inspect_inputs
from .media_tools import resolve_media_tools
from .store import encode, uid
from .workflow_prompts import digest

NOTICE = "离线合成协议夹具；模拟模型输出，不是小鼠行为识别或身份结论。"


def create_material():
    root = data_root() / "offline_fixtures" / uid()
    root.mkdir(parents=True)
    fps, width, height, count = 6, 96, 64, 24
    frames, pixels = [], bytearray()
    for index in range(count):
        image = bytearray([230] * width * height * 3)
        detections = []
        for track in (1, 2, 3):
            x, y = 5 + track * 18 + index % 5, 8 + track * 10
            for yy in range(y, y + 8):
                for xx in range(x, x + 12):
                    offset = (yy * width + xx) * 3
                    image[offset : offset + 3] = bytes([30 * track, 40, 80])
            detections.append(
                {
                    "track_id": track,
                    "box": [x, y, x + 12, y + 8],
                    "keypoints": [[x + p + 1, y + 3, 0.9] for p in range(7)],
                    "detection_confidence": 0.95,
                    "class_id": 0,
                }
            )
        pixels.extend(image)
        frames.append({"frame": index, "time": index / fps, "detections": detections})
    video = root / "synthetic_offline.mp4"
    subprocess.run(
        [
            resolve_media_tools()["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            str(fps),
            "-i",
            "pipe:0",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        input=bytes(pixels),
        check=True,
        capture_output=True,
        timeout=30,
    )
    import hashlib

    metadata = {
        "schema_version": "1.0",
        "clip": {"fps": fps, "width": width, "height": height, "frame_count": count},
        "tracks": {"coordinate_system": "clip_pixels"},
        "pose": {
            "keypoint_names": ["nose", "left_ear", "right_ear", "neck", "left_hip", "right_hip", "tail"],
            "skeleton_edges": [[0, 1], [0, 2]],
        },
        "source": {"video_filename": video.name, "start_frame": 0, "end_frame": count},
        "binding": {"source_video_sha256": hashlib.sha256(video.read_bytes()).hexdigest()},
        "synthetic_fixture": True,
        "notice": NOTICE,
    }
    tracks, meta = root / "tracks.json", root / "metadata.json"
    tracks.write_text(encode(frames), encoding="utf-8")
    meta.write_text(encode(metadata), encoding="utf-8")
    report = inspect_inputs([video, tracks, meta])
    if not report.get("valid") or not report.get("input_complete"):
        raise DomainError("合成素材未通过本地输入校验。", "FIXTURE_INVALID")
    report.update(is_synthetic_fixture=True, fixture_notice=NOTICE)
    return report


class OfflineProvider:
    """Deterministic fixture responses exercise contracts, never visual inference."""

    mode = "offline_fixture"

    def generate(self, payload):
        context = None
        for item in reversed(payload["contents"]):
            for part in reversed(item["parts"]):
                if "text" in part:
                    try:
                        context = json.loads(part["text"]).get("application_context")
                    except (ValueError, AttributeError):
                        continue
                    if context:
                        break
            if context:
                break
        if not context:
            raise DomainError("离线请求缺少阶段上下文。", "FIXTURE_INVALID")
        ctx, stage = context, context["current_stage"]
        raw_ids = ctx.get("identity_policy") == "preserve_visual_ids"
        base = {k: ctx[k] for k in ("request_id", "evidence_revision", "evidence_ids")}
        if stage == "video_understand":
            value = {
                **base,
                "video_understanding": {
                    "scene_summary": NOTICE,
                    "visible_subjects_summary": "Synthetic fixture only",
                    "visibility_limitations": [NOTICE],
                    "temporal_observations": [],
                },
                "target_behaviors": [b["behavior_id"] for b in ctx["target_behaviors"]],
            }
        elif stage == "context_compress":
            value = {
                **base,
                "initial_context_sha256": ctx["initial_context_sha256"],
                "context_checkpoint_sha256": ctx["context_checkpoint_sha256"],
                "summary": NOTICE + " Preserve saved coverage, candidates and pending tools.",
                "open_questions": [NOTICE],
            }
        elif stage in {"export_files", "deliver_archive"}:
            replies = {
                p["functionResponse"]["name"]: p["functionResponse"]["response"]
                for c in payload["contents"]
                for p in c["parts"]
                if "functionResponse" in p
            }
            replies.update(ctx.get("delivery_receipts", {}))
            if stage == "export_files" and "stage_behavior_exports" not in replies:
                function, args = "stage_behavior_exports", {}
            elif stage == "deliver_archive" and "audit_run_exports" not in replies:
                function, args = "audit_run_exports", {"version": "draft"}
            elif stage == "deliver_archive" and "finalize_run_archive" not in replies:
                function, args = (
                    "finalize_run_archive",
                    {
                        "version": "draft",
                        "expected_manifest_sha256": replies["audit_run_exports"]["manifest_sha256"],
                    },
                )
            else:
                function = None
            if function:
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": function,
                                            "args": args,
                                            "id": "fixture-" + function,
                                        },
                                        "thoughtSignature": "offline-tool-signature",
                                    }
                                ],
                            },
                        }
                    ],
                    "offline_fixture": True,
                }
            value = {
                **base,
                "initial_context_sha256": ctx["initial_context_sha256"],
                "status": "staged" if stage == "export_files" else "ready",
                "archive_id": None if stage == "export_files" else replies["finalize_run_archive"]["id"],
                "notes": NOTICE,
            }
        elif stage == "identity_repair":
            value = {
                **base,
                "decision": "resolved",
                "notes": NOTICE,
                "segments": [
                    {
                        "unit_id": u["unit_id"],
                        "start_frame": u["start_frame"],
                        "end_frame": u["end_frame"],
                        "local_mouse_id": u["visual_track_id"] + 10,
                        "status": "assigned",
                        "duplicate_of": None,
                        "reason": NOTICE,
                    }
                    for u in ctx["observation_units_json"]
                ],
            }
        elif stage == "identity_review":
            value = {
                **base,
                "proposal_sha256": ctx["identity_review_context_json"]["proposal_sha256"],
                "decision": "accepted",
                "notes": NOTICE,
            }
        elif stage == "behavior_detect":
            visual_only = ctx.get("analysis_basis") == "video_pixels_only"
            # Fixed synthetic IDs belong to this fixture, never to visual inference.
            ids = (
                [1, 2, 3]
                if visual_only
                else sorted(
                    {d[0] for f in ctx["tracking_frames"] for d in f["detections"] if d[0] is not None}
                    if raw_ids
                    else {s["local_mouse_id"] for s in ctx["identity_segments"] if s["local_mouse_id"]}
                )
            )
            duration = ctx["clip_duration_seconds"]
            candidates, coverage = [], []
            for definition in ctx["target_behaviors"] if visual_only else ctx["behavior_definition_json"]:
                required = (definition.get("participant_count") or {}).get("min") or 1
                valid = required <= len(ids) and duration > 0.5
                coverage.append(
                    {
                        "behavior_id": definition["behavior_id"],
                        "decision": "candidates" if valid else "unresolved",
                        "notes": NOTICE,
                    }
                )
                if valid:
                    candidates.append(
                        {
                            "behavior_id": definition["behavior_id"],
                            "start_seconds": 0.25,
                            "end_seconds": float(duration - 0.25),
                            "onset_uncertainty": [0.25, 0.25],
                            "offset_uncertainty": [duration - 0.25, duration - 0.25],
                            **(
                                {"visual_track_ids": ids[:required], "participants_complete": True}
                                if raw_ids
                                else {"local_mouse_ids": ids[:required]}
                            ),
                            "confidence": "low",
                            "evidence_id": ctx["evidence_ids"][0],
                            "visible_evidence_summary": NOTICE,
                        }
                    )
            value = {
                **base,
                **({} if raw_ids else {"identity_revision": ctx["identity_revision"]}),
                "decision": "resolved",
                "candidates": candidates,
                "coverage": coverage,
            }
            if "video_understanding" in payload["generationConfig"]["responseSchema"]["properties"]:
                value["video_understanding"] = {
                    "scene_summary": NOTICE,
                    "visible_subjects_summary": "Synthetic fixture only",
                    "visibility_limitations": [NOTICE],
                    "temporal_observations": [],
                }
            if "analysis_progress" in payload["generationConfig"]["responseSchema"]["properties"]:
                value["analysis_progress"] = {
                    "start_seconds": float(ctx["discovery_progress"]["next_start_seconds"]),
                    "end_seconds": float(duration),
                    "has_more": False,
                    "notes": NOTICE,
                }
            if (
                "total_detected_count_per_category"
                in payload["generationConfig"]["responseSchema"]["properties"]
            ):
                cat_props = payload["generationConfig"]["responseSchema"]["properties"][
                    "total_detected_count_per_category"
                ]["properties"]
                target_counts = {
                    b["behavior_id"]: sum(1 for c in candidates if c["behavior_id"] == b["behavior_id"])
                    for b in (ctx["target_behaviors"] if visual_only else ctx["behavior_definition_json"])
                }
                value["total_detected_count_per_category"] = {k: target_counts.get(k, 0) for k in cat_props}
        else:
            duration = ctx["clip_duration_seconds"]
            value = {
                **base,
                **({} if raw_ids else {"identity_revision": ctx["identity_revision"]}),
                "decision": "resolved",
                "refinements": [
                    {
                        "candidate_id": item["candidate_id"],
                        "decision": "kept",
                        "event": copy.deepcopy(item["event"]),
                        "crop_start_seconds": 0.0,
                        "crop_end_seconds": float(duration),
                        "notes": NOTICE,
                    }
                    for item in ctx["event_review_context_json"]
                ],
            }
            if ctx.get("export_profile"):
                from .dataset_outputs import ROLES

                for item in value["refinements"]:
                    names = ROLES.get(item["event"]["behavior_id"], ())
                    item["participant_roles"] = [
                        {"role_name": name, "track_ids": [identifier]}
                        for name, identifier in zip(names, item["event"]["visual_track_ids"], strict=False)
                    ]
        if "initial_context_sha256" in payload["generationConfig"]["responseSchema"]["properties"]:
            value["initial_context_sha256"] = ctx["initial_context_sha256"]
        return {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "text": encode(value),
                                "thoughtSignature": "offline-fixture-" + digest(value)[:16],
                            },
                            {"nativeVideoContext": {"fixture": True, "opaque": "preserve-exactly"}},
                        ],
                    },
                }
            ],
            "offline_fixture": True,
        }
