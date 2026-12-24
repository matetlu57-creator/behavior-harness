"""Immutable four-file exports of manually selected, explicitly unreviewed material.

The public frame interval is input-video-relative and half-open. This module
does no behavior analysis, identity repair, or human review.
"""

import copy
import hashlib
import json
import math
import re
import shutil
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import ijson

from .behavior_rules import validate_participant_selection
from .domain import JSON_LIMIT, VIDEO_SUFFIXES, DomainError, _inspect_detection, reject_constant
from .provider_profile import SUPPORTED_MODELS
from .media_tools import SOURCE_VALIDATION_TIMEOUT_SECONDS, encode_clip, inspect_video, resolve_media_tools

MAX_EXPORT_FRAMES = 3000
BUNDLE_NAMES = ("annotation.json", "metadata.json", "tracks.json", "clip.mp4")
_AUDIO_NOTE = "导出包只包含视频画面，不保留音轨；行为和参与者均为人工填写、未经复核。"


def _fail(message, code="EXPORT_INVALID_INPUT"):
    raise DomainError(message, code)


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_inputs(report):
    if not isinstance(report, dict) or not report.get("valid") or not report.get("input_complete"):
        _fail("请先完整登记并核验原视频、tracks.json 和 metadata.json。")
    files = report.get("files")
    if not isinstance(files, list):
        _fail("导入报告缺少源文件哈希。")
    paths, source_files = {}, []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            _fail("导入报告文件记录无效。")
        path = Path(entry["path"]).resolve()
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            _fail("导入报告缺少有效 SHA-256。")
        if not path.is_file() or _sha256(path) != digest.lower():
            _fail("登记后的源文件已改变或无法读取，请重新登记。", "EXPORT_SOURCE_CHANGED")
        kind = path.name if path.suffix.lower() == ".json" else "video"
        if kind in paths:
            _fail("导入报告存在重复输入。")
        if kind != "video" and path.name not in {"metadata.json", "tracks.json", "annotation.json"}:
            _fail("导入报告包含不支持的文件。")
        if kind == "video" and path.suffix.lower() not in VIDEO_SUFFIXES:
            _fail("导入报告视频类型不支持。")
        paths[kind] = path
        source_files.append(
            {"name": path.name, "path": str(path), "sha256": digest.lower(), "bytes": path.stat().st_size}
        )
    if not {"video", "metadata.json", "tracks.json"} <= paths.keys():
        _fail("导入报告缺少原视频、tracks.json 或 metadata.json。")
    if paths["metadata.json"].stat().st_size > JSON_LIMIT:
        _fail("metadata.json 超过大小限制。")
    try:
        metadata = json.loads(
            paths["metadata.json"].read_text(encoding="utf-8-sig"), parse_constant=reject_constant
        )
    except (ValueError, UnicodeError) as exc:
        raise DomainError("源 metadata.json 不是有效 JSON。", "EXPORT_INVALID_INPUT") from exc
    if not isinstance(metadata, dict):
        _fail("源 metadata.json 必须是对象。")
    binding = metadata.get("binding", {})
    if not isinstance(binding, dict):
        _fail("源 metadata binding 格式无效。")
    claimed_hash = binding.get("source_video_sha256")
    actual_hash = next(item["sha256"] for item in source_files if item["path"] == str(paths["video"]))
    if claimed_hash is not None and (
        not isinstance(claimed_hash, str) or claimed_hash.lower() != actual_hash
    ):
        _fail("源 metadata 与登记视频的 SHA-256 不符。", "EXPORT_SOURCE_BINDING")
    return paths, source_files, metadata


def _selection(start, end, behavior_id, participants, *, max_frames=MAX_EXPORT_FRAMES):
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        _fail("裁剪范围必须是非负整数半开区间 [开始帧, 结束帧)。")
    if end - start > max_frames:
        _fail(f"本次最多导出 {max_frames} 帧。", "EXPORT_LIMIT")
    if not isinstance(behavior_id, str) or not behavior_id.strip() or len(behavior_id) > 120:
        _fail("行为编号必须为 1 到 120 字符的人工标签。")
    if any(ord(char) < 32 for char in behavior_id):
        _fail("行为编号不得含控制字符。")
    if not isinstance(participants, list) or len(participants) > 64:
        _fail("参与者须为角色数组，最多 64 个角色。")
    validated, roles, ids = [], set(), set()
    for participant in participants:
        if not isinstance(participant, dict) or set(participant) - {"role_key", "role_name", "track_ids"}:
            _fail("参与者只接受 role_key、role_name 和 track_ids。")
        role_key, role_name, track_ids = (
            participant.get(key) for key in ("role_key", "role_name", "track_ids")
        )
        if any(
            not isinstance(value, str) or not value.strip() or len(value) > 120
            for value in (role_key, role_name)
        ):
            _fail("每个角色必须有非空 role_key 和 role_name。")
        if role_key in roles:
            _fail("参与者角色编号重复。")
        if not isinstance(track_ids, list) or not track_ids or len(track_ids) > 128:
            _fail("每个角色必须提供 1 到 128 个视觉跟踪编号；未确定参与者请使用空角色数组。")
        if any(type(track_id) is not int or track_id < 1 for track_id in track_ids) or len(
            set(track_ids)
        ) != len(track_ids):
            _fail("track_ids 必须是不重复的正整数视觉跟踪编号。")
        roles.add(role_key)
        ids.update(track_ids)
        validated.append({"role_key": role_key, "role_name": role_name, "track_ids": list(track_ids)})
    return validated, ids


def _validate_seconds(time_range):
    if not isinstance(time_range, dict) or set(time_range) != {"start", "end"}:
        _fail("按秒裁剪须提供完整的 start 和 end。")
    start, end = time_range["start"], time_range["end"]
    if (
        any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end))
        or start < 0
        or end <= start
    ):
        _fail("裁剪时间须为有限秒数，且 0 ≤ 开始时间 < 结束时间。")


def frame_interval_for_seconds(time_range, fps):
    """Cover the requested interval with full CFR frames; tolerate float boundary noise only."""
    _validate_seconds(time_range)
    if type(fps) not in (int, float) or not math.isfinite(fps) or fps <= 0:
        _fail("无法使用未核验的帧率换算时间。")

    def boundary(value, rounding):
        position = value * fps
        if not math.isfinite(position):
            _fail("裁剪时间超出可表示范围。")
        nearest = round(position)
        return nearest if abs(position - nearest) <= 1e-7 else rounding(position)

    return boundary(time_range["start"], math.floor), boundary(time_range["end"], math.ceil)


def _pose_metadata(metadata, yolo):
    pose = metadata.get("pose", {})
    if not isinstance(pose, dict):
        _fail("源 pose 格式无效。")
    names = (
        metadata.get("keypoint_names") if yolo else pose.get("keypoint_names", metadata.get("keypoint_names"))
    )
    if names is not None and (
        not isinstance(names, list)
        or len(names) != 7
        or any(not isinstance(value, str) or not value.strip() for value in names)
        or len(set(names)) != 7
    ):
        _fail("源关键点名称必须是七个不同名称。")
    if yolo and names is None:
        _fail("YOLO 转换需要 metadata.keypoint_names，禁止猜测左右耳顺序。", "EXPORT_KEYPOINT_ORDER")
    result = {
        "keypoint_names": names,
        "order_policy": "preserved_from_source" if names else "source_order_unnamed",
    }
    edges = pose.get("skeleton_edges")
    if edges is not None:
        if not isinstance(edges, list) or any(
            not isinstance(edge, list)
            or len(edge) != 2
            or any(type(i) is not int or not 0 <= i < 7 for i in edge)
            for edge in edges
        ):
            _fail("源 skeleton_edges 格式无效。")
        result["skeleton_edges"] = copy.deepcopy(edges)
    return result


def _read_tracks(path, start, end, fps, total_frames, yolo):
    selected, observed_ids, unassigned, next_index = [], set(), 0, 0
    try:
        with path.open("rb") as stream:
            if stream.read(3) != b"\xef\xbb\xbf":
                stream.seek(0)
            origin = stream.tell()
            char = stream.read(1)
            while char in (b" ", b"\t", b"\r", b"\n"):
                char = stream.read(1)
            if char != b"[":
                _fail("tracks.json 必须为帧数组。")
            stream.seek(origin)
            for frame in ijson.items(stream, "item", use_float=True):
                if (
                    not isinstance(frame, dict)
                    or type(frame.get("frame")) is not int
                    or frame["frame"] != next_index
                ):
                    _fail("轨迹必须从第 0 帧开始、按顺序连续且无重复或缺帧。", "EXPORT_SPARSE_TRACKS")
                next_index += 1
                if not start <= frame["frame"] < end:
                    continue
                for timestamp_field in ("time", "timestamp_seconds"):
                    if timestamp_field in frame:
                        timestamp = frame[timestamp_field]
                        if (
                            type(timestamp) not in (int, float)
                            or not math.isfinite(timestamp)
                            or abs(timestamp - frame["frame"] / fps) > max(0.000003, 0.002 / fps)
                        ):
                            _fail("轨迹时间戳与视频帧率不匹配，无法安全对齐。", "EXPORT_MEDIA_MAPPING")
                container = "pose_detections" if yolo else "detections"
                if ("detections" in frame and yolo) or ("pose_detections" in frame and not yolo):
                    _fail("轨迹检测格式与导入报告不同。")
                detections = frame.get(container, [])
                if not isinstance(detections, list):
                    _fail("轨迹检测容器必须为数组。")
                output_detections, frame_ids = [], set()
                for detection in detections:
                    _inspect_detection(detection, yolo)
                    track_id = detection.get("visual_track_id" if yolo else "track_id")
                    if track_id is not None and (
                        type(track_id) is not int or track_id < 1 or track_id in frame_ids
                    ):
                        _fail("轨迹中的视觉跟踪编号无效或在同一帧重复。")
                    if track_id is None:
                        unassigned += 1
                    else:
                        observed_ids.add(track_id)
                        frame_ids.add(track_id)
                    if yolo:
                        output = {
                            "track_id": track_id,
                            "box": detection["bbox_xyxy"],
                            "keypoints": [
                                [point[0], point[1], conf]
                                for point, conf in zip(
                                    detection["keypoints_px"], detection["keypoint_conf"], strict=True
                                )
                            ],
                        }
                        for source, target in (
                            ("box_conf", "detection_confidence"),
                            ("pose_quality", "pose_quality"),
                            ("class_id", "class_id"),
                        ):
                            if source in detection:
                                output[target] = detection[source]
                    else:
                        output = copy.deepcopy(detection)
                    output_detections.append(output)
                local_index = frame["frame"] - start
                selected.append(
                    {"frame": local_index, "time": local_index / fps, "detections": output_detections}
                )
    except (ValueError, UnicodeError, ijson.JSONError, OverflowError) as exc:
        raise DomainError("tracks.json 解析失败。", "EXPORT_INVALID_INPUT") from exc
    if next_index != total_frames or len(selected) != end - start:
        _fail("轨迹帧数与视频不符或所选片段缺帧。", "EXPORT_SPARSE_TRACKS")
    return selected, sorted(observed_ids), unassigned


def _check_media_mapping(report, metadata, media, end):
    declared = metadata.get("clip", metadata)
    if not isinstance(declared, dict):
        _fail("源 metadata.clip 无效。")
    for key in ("frame_count", "width", "height"):
        value = declared.get(key)
        if type(value) is not int or value != media[key]:
            _fail(f"源 metadata {key} 与视频实际解码结果不同或未声明。", "EXPORT_MEDIA_MAPPING")
    value = declared.get("fps")
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not math.isclose(value, media["fps"], rel_tol=1e-5, abs_tol=1e-6)
    ):
        _fail("源 metadata fps 与视频实际帧率不同或未声明。", "EXPORT_MEDIA_MAPPING")
    if end > media["frame_count"] or report.get("frame_count") != media["frame_count"]:
        _fail("所选帧越界或导入轨迹帧数与视频不同。", "EXPORT_MEDIA_MAPPING")


def _source_mapping(metadata, video, start, end, media):
    source = metadata.get("source")
    offset, filename = 0, video.name
    upstream_claim = None
    if isinstance(source, dict):
        upstream_claim = copy.deepcopy(source)
        first, last = source.get("start_frame"), source.get("end_frame")
        if (
            type(first) is int
            and type(last) is int
            and first >= 0
            and last - first + 1 == media["frame_count"]
        ):
            offset = first
            filename = source.get("video_filename", video.name)
    return {
        "video_filename": filename,
        "start_frame": offset + start,
        "end_frame": offset + end - 1,
        "start_time": (offset + start) / media["fps"],
        "end_time": (offset + end) / media["fps"],
        "frame_range_convention": "inclusive",
        "mapping_origin": "upstream_metadata_claim" if offset else "registered_input_video",
        "crop_region": {"x": 0, "y": 0, "w": media["width"], "h": media["height"]},
    }, upstream_claim


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def write_bundle_archive(destination, files):
    """Publish a complete ZIP only after its member CRCs have been checked."""
    destination = Path(destination)
    if destination.exists():
        _fail("导出ZIP已存在，不能覆盖。", "EXPORT_OUTPUT_PATH")
    temporary = destination.with_name(f".building-{destination.name}-{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for entry in files:
                archive.write(entry["path"], arcname=entry["name"])
        with zipfile.ZipFile(temporary) as archive:
            if (
                len(archive.namelist()) != 4
                or set(archive.namelist()) != set(BUNDLE_NAMES)
                or archive.testzip()
            ):
                _fail("导出ZIP文件集合或CRC无效。", "EXPORT_VERIFY_FAILED")
        sha = _sha256(temporary)
        temporary.rename(destination)
        return sha
    finally:
        temporary.unlink(missing_ok=True)


def _discard_staging(staging, output_root, bundle_id):
    # A recursive deletion is permitted only for this request's new direct child.
    target = staging.resolve()
    if target.parent != output_root or target.name != f".building-{bundle_id}":
        _fail("未发布目录路径已改变，请人工检查导出目录。", "EXPORT_OUTPUT_PATH")
    if target.exists():
        shutil.rmtree(target)


def build_bundle(
    report,
    start_frame,
    end_frame,
    behavior_id,
    participants,
    output_root,
    *,
    ffmpeg_path=None,
    ffprobe_path=None,
    behavior_snapshot=None,
    time_range=None,
    participant_track_ids=None,
    analysis_candidate=None,
    identity_binding=None,
    source_media_cache=None,
    source_scoped_export=False,
):
    """Export [start_frame, end_frame) into a new UUID directory, or publish nothing.

    ``participants`` contains only manually supplied role_key/role_name/track_ids.
    Empty roles explicitly leave participation unresolved; detections are never
    filtered down to these IDs. Returned hashes include metadata itself, whose
    embedded companion hashes cover the other three files without self-reference.
    """
    if analysis_candidate is not None:
        required = {
            "run_id",
            "candidate_id",
            "provider",
            "model",
            "request_sha256",
            "response_sha256",
            "evidence_id",
            "input_event_frame_range",
            "participants_complete",
            "candidate",
            "execution_mode",
        }
        if (
            not isinstance(analysis_candidate, dict)
            or set(analysis_candidate) != required
            or any(
                not isinstance(analysis_candidate.get(key), str)
                or not re.fullmatch(r"[a-f0-9]{32}", analysis_candidate[key])
                for key in ("run_id", "candidate_id")
            )
            or any(
                not isinstance(analysis_candidate.get(key), str)
                or not re.fullmatch(r"[a-f0-9]{64}", analysis_candidate[key])
                for key in ("request_sha256", "response_sha256")
            )
            or analysis_candidate["provider"]
            != (
                "offline_fixture"
                if analysis_candidate["execution_mode"] == "offline_fixture"
                else "vertex_ai"
            )
            or analysis_candidate["model"]
            not in (
                ("deterministic_protocol_fixture",)
                if analysis_candidate["execution_mode"] == "offline_fixture"
                else SUPPORTED_MODELS
            )
            or type(analysis_candidate["participants_complete"]) is not bool
            or analysis_candidate["execution_mode"] not in {"vertex_ai", "test_transport", "offline_fixture"}
            or time_range is not None
        ):
            _fail("模型候选来源字段不完整或无效。", "EXPORT_CANDIDATE_PROVENANCE")
        interval = analysis_candidate["input_event_frame_range"]
        if (
            not isinstance(interval, dict)
            or set(interval) != {"start", "end"}
            or any(type(interval[key]) is not int for key in interval)
            or not (
                type(start_frame) is int
                and type(end_frame) is int
                and start_frame <= interval["start"] < interval["end"] <= end_frame
            )
        ):
            _fail("候选事件边界必须在导出输入帧段内。", "EXPORT_CANDIDATE_PROVENANCE")
        analysis_candidate = copy.deepcopy(analysis_candidate)
    max_frames = MAX_EXPORT_FRAMES
    if source_scoped_export:
        if (
            analysis_candidate is None
            or not isinstance(report, dict)
            or type(report.get("frame_count")) is not int
        ):
            _fail("长片段导出需要已绑定来源的模型候选。", "EXPORT_CANDIDATE_PROVENANCE")
        max_frames = report["frame_count"]
    roles_assigned = participant_track_ids is None
    if identity_binding is not None:
        from .harness_state import verify_current_identity

        if analysis_candidate is None:
            _fail("身份派生导出需要完整的阶段来源。", "EXPORT_IDENTITY_INVALID")
        verify_current_identity(identity_binding)
        if analysis_candidate["candidate"].get("identity_revision") != identity_binding["id"]:
            _fail("事件与身份提交版本不一致。", "EXPORT_IDENTITY_INVALID")
    if not roles_assigned:
        if participants:
            _fail("参与者编号与旧版角色参数不能同时填写。")
        if not isinstance(participant_track_ids, list) or len(participant_track_ids) > 100:
            _fail("参与者编号须为不超过 100 个视觉跟踪 ID 的数组。")
        participants = (
            [{"role_key": "participant", "role_name": "Participant", "track_ids": participant_track_ids}]
            if participant_track_ids
            else []
        )
    if time_range is not None:
        if start_frame is not None or end_frame is not None:
            _fail("按帧与按秒裁剪只能选择一种。")
        _validate_seconds(time_range)
        participants, participant_ids = _selection(0, 1, behavior_id, participants, max_frames=max_frames)
    else:
        participants, participant_ids = _selection(
            start_frame, end_frame, behavior_id, participants, max_frames=max_frames
        )
    role_assignment_status = (
        "unresolved" if not participants else "legacy_manual_unreviewed" if roles_assigned else "unassigned"
    )
    behavior_snapshot = copy.deepcopy(behavior_snapshot)
    if behavior_snapshot is not None:
        if (
            not isinstance(behavior_snapshot, dict)
            or not isinstance(behavior_snapshot.get("content"), dict)
            or behavior_snapshot["content"].get("behavior_id") != behavior_id
            or not (
                type(behavior_snapshot.get("version")) is int
                and behavior_snapshot["version"] >= 1
                or analysis_candidate is not None
                and behavior_snapshot.get("version") is None
                and behavior_snapshot.get("kind") == "conversation_behavior"
                and isinstance(behavior_snapshot.get("plan_id"), str)
                and re.fullmatch(r"[a-f0-9]{32}", behavior_snapshot["plan_id"])
            )
        ):
            _fail("行为版本快照与材料标签不一致。", "EXPORT_BEHAVIOR_SNAPSHOT")
        from . import participant_grounding

        grounding_active = participant_grounding.enabled(behavior_snapshot.get("plan")) or (
            analysis_candidate
            and analysis_candidate.get("candidate", {}).get("grounding_policy")
            == participant_grounding.POLICY
        )
        if (
            grounding_active
            and analysis_candidate is not None
            and not analysis_candidate.get("participants_complete")
        ):
            _fail("未决或参与者不完整的候选不能作为正式合格片段导出。", "EXPORT_PARTICIPANT_UNRESOLVED")
        count_content = copy.deepcopy(behavior_snapshot["content"])
        if (
            analysis_candidate is not None
            and not analysis_candidate["participants_complete"]
            and not grounding_active
        ):
            count_content["participant_count"] = None
        participant_count = validate_participant_selection(
            count_content, participants, roles_assigned=roles_assigned
        )
        if (
            analysis_candidate is not None
            and not analysis_candidate["participants_complete"]
            and not grounding_active
        ):
            participant_count["rule"] = behavior_snapshot["content"].get("participant_count") or {
                "min": None,
                "max": None,
            }
            participant_count["rule_checked"] = False
            participant_count["status"] = "not_checked_participants_unresolved"
    else:
        participant_count = {
            "selected_count": len(participant_ids),
            "rule": {"min": None, "max": None},
            "rule_checked": False,
            "count_basis": "unique_selected_visual_track_ids_unreviewed",
        }
    paths, source_files, metadata = _verify_inputs(report)
    track_format = report.get("track_format")
    if track_format not in {"legacy", "yolo_pose"}:
        _fail("只支持单一 legacy 或 YOLO pose 轨迹格式。")
    pose = _pose_metadata(metadata, track_format == "yolo_pose")
    tools = resolve_media_tools(ffmpeg_path, ffprobe_path)
    video_hash = next(item["sha256"] for item in source_files if item["path"] == str(paths["video"]))
    tool = Path(tools["ffprobe"])
    cache_key = (video_hash, str(tool.resolve()), tool.stat().st_size, tool.stat().st_mtime_ns)
    cached_media = source_media_cache.get(cache_key) if source_media_cache is not None else None
    media = (
        copy.deepcopy(cached_media)
        if cached_media is not None
        else inspect_video(
            paths["video"], tools["ffprobe"], timeout_seconds=SOURCE_VALIDATION_TIMEOUT_SECONDS
        )
    )
    if time_range is not None:
        start_frame, end_frame = frame_interval_for_seconds(time_range, media["fps"])
        _selection(start_frame, end_frame, behavior_id, participants, max_frames=max_frames)
    _check_media_mapping(report, metadata, media, end_frame)
    selection = {
        "mode": "seconds" if time_range is not None else "frames",
        "requested": copy.deepcopy(time_range)
        if time_range is not None
        else {"start": start_frame, "end": end_frame},
        "rounding": "floor_start_ceil_end_boundary_tolerance_1e-7_frames"
        if time_range is not None
        else "exact_frames",
        "convention": "input_video_relative_start_inclusive_end_exclusive",
        "actual": {
            "start_frame": start_frame,
            "end_frame": end_frame,
            "start_seconds": start_frame / media["fps"],
            "end_seconds": end_frame / media["fps"],
            "duration_seconds": (end_frame - start_frame) / media["fps"],
            "fps": media["fps"],
        },
    }
    tracks, observed_ids, unassigned = _read_tracks(
        paths["tracks.json"],
        start_frame,
        end_frame,
        media["fps"],
        media["frame_count"],
        track_format == "yolo_pose",
    )
    observed_visual_ids = list(observed_ids)
    if identity_binding is not None:
        from .identity_contract import export_identity
        from .workflow_prompts import digest

        if (
            identity_binding["source_video_sha256"] != video_hash
            or identity_binding["input_revision"]
            != digest([{"name": f["name"], "sha256": f["sha256"]} for f in report["files"]])
            or not identity_binding["source_start_frame"]
            <= start_frame
            < end_frame
            <= identity_binding["source_end_frame"]
        ):
            _fail("身份映射不覆盖本视频及裁剪范围。", "EXPORT_IDENTITY_INVALID")
        tracks, observed_ids = export_identity(tracks, start_frame, identity_binding)
        unassigned = sum(d["track_id"] is None for f in tracks for d in f["detections"])
        participant_count["count_basis"] = "unique_ai_reviewed_local_mouse_ids"
    if participant_ids - set(observed_ids):
        _fail("人工填写的参与者在所选片段中没有对应视觉跟踪编号。", "EXPORT_PARTICIPANT_MISSING")
    output_root = Path(output_root).expanduser().resolve()
    if any(output_root == path.parent for path in paths.values()):
        _fail("请使用与源文件目录分开的导出目录。", "EXPORT_OUTPUT_PATH")
    output_root.mkdir(parents=True, exist_ok=True)
    bundle_id = uuid.uuid4().hex
    staging, destination = output_root / f".building-{bundle_id}", output_root / bundle_id
    staging.mkdir(exist_ok=False)
    try:
        encode_clip(paths["video"], staging / "clip.mp4", start_frame, end_frame, media, tools["ffmpeg"])
        decoded = inspect_video(staging / "clip.mp4", tools["ffprobe"])
        count = end_frame - start_frame
        if any(
            decoded[key] != value
            for key, value in (("frame_count", count), ("width", media["width"]), ("height", media["height"]))
        ):
            _fail("导出视频实际帧数或尺寸不符。", "EXPORT_VERIFY_FAILED")
        if abs(decoded["first_pts"]) > decoded["pts_tolerance"] or not math.isclose(
            decoded["fps"], media["fps"], rel_tol=1e-6
        ):
            _fail("导出视频时间原点或帧率不符。", "EXPORT_VERIFY_FAILED")
        annotation = {
            "behavior": behavior_id.strip(),
            "behavior_id": behavior_id.strip(),
            "mouse_ids": sorted(participant_ids),
            "participants": participants,
            "participant_count": participant_count,
            "behavior_version": behavior_snapshot["version"] if behavior_snapshot else None,
            "observed_visual_track_ids": observed_visual_ids,
            "participants_status": (
                "selected_ids_roles_unassigned"
                if participants and not roles_assigned
                else "manually_assigned_unreviewed"
                if participants
                else "unresolved"
            ),
            "role_assignment_status": role_assignment_status,
            "confidence": "unreviewed",
            "review_status": "unreviewed",
            "annotation_origin": "manual_material_selection",
            "behavior_result_status": "not_analyzed",
            "identity_semantics": "unverified_visual_track_id",
            "frame_range": {"start": 0, "end": count - 1},
            "time_range": {"start": 0.0, "end": count / media["fps"]},
        }
        export_status = "manual_unreviewed"
        notes = [_AUDIO_NOTE]
        if analysis_candidate is not None:
            actual_model = analysis_candidate["execution_mode"] == "vertex_ai"
            export_status = "model_candidate_unreviewed" if actual_model else "test_fixture_candidate"
            annotation.update(
                annotation_origin="model_candidate" if actual_model else "integration_test_fixture",
                behavior_result_status=export_status,
                participants_status="model_suggested_ids_unreviewed"
                if participants and actual_model
                else "unresolved",
                analysis_provenance=analysis_candidate,
            )
            notes = [
                "模型候选尚未人工复核；视觉跟踪 ID 不是生物学身份；仅导出视频画面，不含音轨。"
                if actual_model
                else "软件集成测试素材及模拟供应商结果，不是模型或小鼠行为分析结论。"
            ]
        if identity_binding is not None:
            annotation.update(
                identity_semantics="ai_reviewed_local_identity",
                identity_scope_id=identity_binding["scope_id"],
                identity_revision=identity_binding["id"],
                identity_status=identity_binding["status"],
                local_mouse_ids=sorted(participant_ids),
                participants_status="ai_reviewed_local_ids_behavior_unreviewed",
            )
            notes = [
                "身份为当前证据块内AI独立复核并经程序校验的局部映射，不是永久生物学身份；行为待人工复核。原始视觉ID及全部观测保留。"
            ]
        _write_json(staging / "annotation.json", annotation)
        _write_json(staging / "tracks.json", tracks)
        source, upstream_claim = _source_mapping(metadata, paths["video"], start_frame, end_frame, media)
        companion_hashes = {
            name: _sha256(staging / name) for name in ("annotation.json", "tracks.json", "clip.mp4")
        }
        output_metadata = {
            "schema_version": "1.0",
            "bundle_id": bundle_id,
            "export_scope": "manual_unreviewed_material",
            "review_status": "unreviewed",
            "identity_semantics": "unverified_visual_track_id",
            "clip": {
                "filename": "clip.mp4",
                "fps": media["fps"],
                "width": media["width"],
                "height": media["height"],
                "frame_count": count,
            },
            "tracks": {
                "frame_origin": 0,
                "time_origin": 0.0,
                "coordinate_system": "clip_pixels",
                "format": "legacy",
                "unassigned_observations": unassigned,
            },
            "pose": pose,
            "source": source,
            "selection": selection,
            "participant_count": participant_count,
            "role_assignment_status": role_assignment_status,
            "behavior_snapshot": behavior_snapshot,
            "provenance": {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "input_files": source_files,
                "input_frame_range": {"start": start_frame, "end": end_frame, "convention": "half_open"},
                "input_track_format": track_format,
                "upstream_source_claim": upstream_claim,
                "upstream_reviews_inherited": False,
                "source_video_binding_verified": bool(report.get("video_binding_verified")),
                "source_video": media,
                "source_validation_reused_with_matching_sha256": cached_media is not None,
                "output_video": decoded,
                "media_tools": tools,
                "companion_sha256": companion_hashes,
                "metadata_hash_policy": "metadata_sha256_returned_in_export_summary_to_avoid_self_reference",
            },
            "settings": {
                "frame_selection": "continuous_input_relative_half_open",
                "video_policy": "reencoded_h264_original_frames_no_overlay_no_spatial_crop",
                "audio_policy": "omitted_video_only",
                "encoder": "libx264",
                "crf": 18,
                "pixel_format": "yuv420p",
                "max_export_frames": max_frames,
                "subprocess_timeout_seconds": 180,
                "source_validation_timeout_seconds": SOURCE_VALIDATION_TIMEOUT_SECONDS,
            },
            "notes": notes,
        }
        if analysis_candidate is not None:
            output_metadata["export_scope"] = export_status
            output_metadata["analysis_provenance"] = analysis_candidate
        if identity_binding is not None:
            output_metadata.update(
                schema_version="2.0-local-identity",
                identity_semantics="ai_reviewed_local_identity",
                identity_binding=identity_binding,
                consumer_profile="harness_local_identity_v1",
            )
            output_metadata["tracks"]["format"] = "legacy_with_local_identity_and_raw_visual_id"
        _write_json(staging / "metadata.json", output_metadata)
        # Recheck after decoding/reading to catch a source changed during export.
        _verify_inputs(report)
        # Only populate this run-local cache after the source was rehashed again.
        # Every reuse still hashes every input and validates the current metadata.
        if source_media_cache is not None:
            source_media_cache[cache_key] = copy.deepcopy(media)
        if {path.name for path in staging.iterdir()} != set(BUNDLE_NAMES):
            _fail("导出目录文件集合不符。", "EXPORT_VERIFY_FAILED")
        files = [
            {
                "name": name,
                "path": str(destination / name),
                "bytes": (staging / name).stat().st_size,
                "sha256": _sha256(staging / name),
            }
            for name in BUNDLE_NAMES
        ]
        staging.rename(destination)
    except Exception:
        _discard_staging(staging, output_root, bundle_id)
        raise
    return {
        "bundle_id": bundle_id,
        "path": str(destination),
        "files": files,
        "hashes": {entry["name"]: entry["sha256"] for entry in files},
        "frame_count": count,
        "fps": media["fps"],
        "start_frame": start_frame,
        "end_frame": end_frame,
        "selection": selection,
        "participant_count": participant_count,
        "behavior_snapshot": behavior_snapshot,
        "role_assignment_status": role_assignment_status,
        "status": export_status,
        "notes": notes,
    }
