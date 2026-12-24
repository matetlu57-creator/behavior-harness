"""Validation shared by UI endpoints and the offline rehearsal worker."""

import difflib
import hashlib
import json
import math
import re
from pathlib import Path

import ijson

from .config import SPEC


class DomainError(Exception):
    def __init__(self, message, code="INVALID_INPUT", status=422):
        self.message, self.code, self.status = message, code, status
        super().__init__(message)


def read_spec(path):
    return json.loads((SPEC / path).read_text(encoding="utf-8"))


REGISTRY = {n["type"]: n for n in read_spec("workflows/node_registry.json")["registry"]}
DEFAULT_GRAPH = read_spec("workflows/default.workflow.json")
PROMPT_VARIABLES = read_spec("prompts/PROMPT_VARIABLES.json")["variables"]


def validate_prompt(entity_id, content):
    template = SPEC / "prompts" / f"{entity_id}.txt"
    if entity_id not in {p.stem for p in (SPEC / "prompts").glob("*.txt")}:
        raise DomainError("未知提示词模板。")
    if not isinstance(content, str) or not content.strip() or len(content) > 60000:
        raise DomainError("提示词不能为空，且不得超过 60,000 字符。")
    variables = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", content))
    required = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", template.read_text(encoding="utf-8")))
    errors = [f"缺少变量：{v}" for v in sorted(required - variables)]
    errors += [f"未知变量：{v}" for v in sorted(variables - set(PROMPT_VARIABLES))]
    residue = re.sub(r"\{\{\s*\w+\s*\}\}", "", content)
    if "{{" in residue or "}}" in residue:
        errors.append("变量括号不完整，请使用变量卡片插入。")
    if errors:
        raise DomainError("；".join(errors), "PROMPT_VARIABLE_ERROR")
    return sorted(variables)


def validate_workflow(graph):
    try:
        return _validate_workflow(graph)
    except (TypeError, KeyError, AttributeError) as exc:
        raise DomainError("工作流字段类型不正确，请恢复默认模板或检查节点与连线。", "WORKFLOW_GUARD") from exc


def _validate_workflow(graph):
    if not isinstance(graph, dict):
        raise DomainError("工作流必须是对象。")
    nodes, edges, limits = graph.get("nodes", []), graph.get("edges", []), graph.get("limits", {})
    if not isinstance(nodes, list) or not isinstance(edges, list) or not isinstance(limits, dict):
        raise DomainError("节点、连线或限制的格式不正确。")
    expected = {n["id"]: n["type"] for n in DEFAULT_GRAPH["nodes"]}
    if any(not isinstance(n, dict) for n in nodes) or len(nodes) != len(expected):
        raise DomainError("首版必须保留全部 18 个白名单节点。", "WORKFLOW_GUARD")
    if {n.get("id"): n.get("type") for n in nodes} != expected:
        raise DomainError("缺少系统节点、节点重复或包含非白名单类型。", "WORKFLOW_GUARD")
    for node in nodes:
        pos = node.get("position", {})
        if not isinstance(pos, dict) or any(
            type(pos.get(k)) not in (int, float) or not math.isfinite(pos[k]) for k in ("x", "y")
        ):
            raise DomainError("节点位置必须是有限数值。")
        settings = node.get("settings", {})
        if not isinstance(settings, dict) or set(settings) - {"prompt_file"}:
            raise DomainError("节点包含未支持的参数；禁止任意代码。", "WORKFLOW_GUARD")
        if REGISTRY[node["type"]]["kind"] == "model":
            if settings.get("prompt_file") != REGISTRY[node["type"]]["prompt"]:
                raise DomainError("模型节点需绑定对应阶段的提示词模板。", "WORKFLOW_GUARD")
    actual = []
    for edge in edges:
        if not isinstance(edge, dict):
            raise DomainError("连线格式不合法。")
        actual.append((edge.get("source"), edge.get("outcome"), edge.get("target")))
    required = {(e["source"], e["outcome"], e["target"]) for e in DEFAULT_GRAPH["edges"]}
    if len(actual) != len(required) or set(actual) != required:
        raise DomainError(
            "首版安全主链固定：连线不得绕过身份、预算或导出检查；可恢复默认连线。", "WORKFLOW_GUARD"
        )
    for key, maximum in [
        ("max_model_calls_per_scope", 8),
        ("max_refinement_rounds", 3),
        ("max_total_attempts_per_logical_request", 2),
        ("max_graph_transitions_per_scope", 200),
    ]:
        if type(limits.get(key)) is not int or not 1 <= limits[key] <= maximum:
            raise DomainError(f"{key} 必须在 1 到 {maximum} 之间。")
    for field in ("entry", "system_guards", "resume_semantics", "driver", "execution_scope", "format"):
        if graph.get(field) != DEFAULT_GRAPH.get(field):
            raise DomainError(f"系统执行规则 {field} 不可改写。", "WORKFLOW_GUARD")
    return {
        "valid": True,
        "nodes": len(nodes),
        "edges": len(edges),
        "execution": "offline_rehearsal_only",
        "message": "结构校验通过；首版仅执行离线演练。",
    }


def diff_text(before, after):
    def lines(value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        return text.splitlines(keepends=True)

    return "".join(difflib.unified_diff(lines(before), lines(after), fromfile="历史版本", tofile="当前版本"))


VIDEO_SUFFIXES = {".mp4", ".avi", ".mkv", ".mov"}
JSON_NAMES = {"tracks.json", "metadata.json", "annotation.json"}
TRACKS_LIMIT = 256 * 1024 * 1024
JSON_LIMIT = 32 * 1024 * 1024
VIDEO_LIMIT = 8 * 1024 * 1024 * 1024


def input_size_limit(name):
    if name == "tracks.json":
        return TRACKS_LIMIT
    return JSON_LIMIT if Path(name).suffix.lower() == ".json" else VIDEO_LIMIT


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _confidence(value):
    return _finite(value) and 0 <= value <= 1


def _inspect_detection(detection, yolo):
    if not isinstance(detection, dict):
        raise DomainError("检测必须为对象。")
    box = detection.get("bbox_xyxy" if yolo else "box")
    points = detection.get("keypoints_px" if yolo else "keypoints")
    if not isinstance(box, list) or len(box) != 4 or not isinstance(points, list):
        raise DomainError("每个检测需要四维 box / bbox_xyxy 和 keypoints 数组。")
    width = 2 if yolo else 3
    if len(points) != 7 or any(not isinstance(p, list) or len(p) != width for p in points):
        raise DomainError("要求七个关键点；不会补造缺失点。")
    if any(not _finite(v) for v in box + [v for point in points for v in point]):
        raise DomainError("坐标和置信度必须是有限数值。")
    if box[2] < box[0] or box[3] < box[1]:
        raise DomainError("检测框方向无效。")
    confidences = detection.get("keypoint_conf") if yolo else [p[2] for p in points]
    if not isinstance(confidences, list) or len(confidences) != 7:
        raise DomainError("keypoint_conf 必须包含七个置信度。")
    if any(not _confidence(v) for v in confidences):
        raise DomainError("关键点置信度必须是 0 到 1 之间的有限数值。")
    for field in ("box_conf", "pose_quality"):
        if field in detection and not _confidence(detection[field]):
            raise DomainError(f"{field} 必须是 0 到 1 之间的有限数值。")
    track_id = (
        detection.get("visual_track_id")
        if yolo
        else detection.get("track_id", detection.get("visual_track_id"))
    )
    # Null explicitly denotes an unassigned observation, never a biological identity.
    if track_id is not None and (type(track_id) is not int or track_id < 1):
        raise DomainError("track_id / visual_track_id 必须是正整数或 null（未分配）。")
    if yolo and "visual_track_id" not in detection:
        raise DomainError("YOLO 检测缺少 visual_track_id；未分配时请显式使用 null。")
    return track_id


def _inspect_tracks(path, report):
    seen, formats, track_ids = set(), set(), set()
    unassigned = 0
    try:
        with path.open("rb") as stream:
            # Both legacy and project JSON allow a UTF-8 BOM. Check the root because
            # items(..., 'item') alone would silently accept a non-array object.
            if stream.read(3) != b"\xef\xbb\xbf":
                stream.seek(0)
            start = stream.tell()
            char = stream.read(1)
            while char in (b" ", b"\t", b"\r", b"\n"):
                char = stream.read(1)
            if char != b"[":
                raise DomainError("tracks.json 必须是非空帧数组。")
            stream.seek(start)
            for frame in ijson.items(stream, "item", use_float=True):
                if not isinstance(frame, dict) or type(frame.get("frame")) is not int:
                    raise DomainError("轨迹帧缺少整数 frame。")
                index = frame["frame"]
                if index < 0 or index in seen:
                    raise DomainError("轨迹帧索引重复或为负数。")
                seen.add(index)
                if "timestamp_seconds" in frame and (
                    not _finite(frame["timestamp_seconds"]) or frame["timestamp_seconds"] < 0
                ):
                    raise DomainError("timestamp_seconds 必须是非负有限数值。")
                containers = {"detections", "pose_detections"} & frame.keys()
                if len(containers) > 1:
                    raise DomainError("同一帧不能同时声明 detections 和 pose_detections。")
                if not containers:
                    if set(frame) - {"frame", "timestamp_seconds"}:
                        raise DomainError("无法识别轨迹检测容器；需要 detections 或 pose_detections。")
                    # Preserve existing legacy frame-only empty observations.
                    formats.add("legacy")
                    continue
                container = next(iter(containers))
                yolo = container == "pose_detections"
                formats.add("yolo_pose" if yolo else "legacy")
                detections = frame[container]
                if not isinstance(detections, list):
                    raise DomainError(f"{container} 必须为数组。")
                assigned_in_frame = set()
                for detection in detections:
                    track_id = _inspect_detection(detection, yolo)
                    if track_id is not None:
                        if track_id in assigned_in_frame:
                            raise DomainError("同一帧 visual_track_id 重复。")
                        assigned_in_frame.add(track_id)
                        track_ids.add(track_id)
                    else:
                        unassigned += 1
                    report["observations"] += 1
    except (ValueError, UnicodeError, ijson.JSONError, OverflowError) as exc:
        raise DomainError("tracks.json 不是有效的 UTF-8 JSON。") from exc
    if not seen:
        raise DomainError("tracks.json 必须是非空帧数组。")
    report["frame_count"] = len(seen)
    report["source_frame_range"] = [min(seen), max(seen) + 1]
    report["track_format"] = next(iter(formats)) if len(formats) == 1 else "mixed"
    report["visual_track_ids"] = sorted(track_ids)
    report["unassigned_observations"] = unassigned
    if max(seen) - min(seen) + 1 != len(seen):
        report["warnings"].append("轨迹存在缺帧，不会自动补齐。")


def inspect_inputs(paths):
    """Read source JSON without altering it; report source claims separately from verification."""
    report = {
        "files": [],
        "warnings": [],
        "valid": True,
        "video_available": False,
        "frame_count": None,
        "observations": 0,
        "inherited_reviews": False,
        "media_verified": False,
        "video_binding_verified": False,
        "input_complete": False,
        "missing_required_files": [],
        "track_format": None,
        "visual_track_ids": [],
        "unassigned_observations": 0,
        "identity_semantics": "unverified_visual_track_id",
        "coordinate_system": "待核验",
    }
    parsed, tracks_path, video_hashes, names = {}, None, [], set()
    for value in paths:
        path = Path(value).expanduser().resolve()
        if not path.is_file() or (path.name not in JSON_NAMES and path.suffix.lower() not in VIDEO_SUFFIXES):
            raise DomainError(f"文件不存在或类型不支持：{path.name}")
        if path.name.casefold() in names:
            raise DomainError("输入文件名不得重复。")
        names.add(path.name.casefold())
        if path.stat().st_size > input_size_limit(path.name):
            raise DomainError(f"{path.name} 超过单文件大小限制。")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        report["files"].append(
            {"name": path.name, "path": str(path), "bytes": path.stat().st_size, "sha256": digest.hexdigest()}
        )
        if path.suffix.lower() != ".json":
            if video_hashes:
                raise DomainError("每次导入仅接受一个对应原视频。")
            video_hashes.append(digest.hexdigest())
            report["video_available"] = True
            continue
        if path.name == "tracks.json":
            tracks_path = path
            continue
        try:
            parsed[path.name] = json.loads(
                path.read_text(encoding="utf-8-sig"), parse_constant=reject_constant
            )
        except (ValueError, UnicodeError) as exc:
            raise DomainError(f"{path.name} 不是有效的 UTF-8 JSON。") from exc
    metadata = parsed.get("metadata.json", {})
    if not isinstance(metadata, dict):
        raise DomainError("metadata.json 必须为对象。")
    if tracks_path is not None:
        _inspect_tracks(tracks_path, report)
    else:
        report["warnings"].append("缺少 tracks.json，尚未验证轨迹。")
        report["valid"] = False
    flat = "frame_count" in metadata and "clip" not in metadata
    clip = (
        {k: metadata[k] for k in ("source", "fps", "frame_count", "width", "height") if k in metadata}
        if flat
        else metadata.get("clip", {})
    )
    if not isinstance(clip, dict) or not isinstance(metadata.get("tracks", {}), dict):
        raise DomainError("metadata.clip / tracks 必须为对象。")
    report["declared_clip"] = clip
    report["coordinate_system"] = metadata.get("tracks", {}).get(
        "coordinate_system", "pixel" if flat and report["track_format"] == "yolo_pose" else "待核验"
    )
    for field in ("frame_count", "width", "height"):
        if field in clip and (type(clip[field]) is not int or clip[field] < 1):
            raise DomainError(f"metadata {field} 必须为正整数。")
    if "fps" in clip and (not _finite(clip["fps"]) or clip["fps"] <= 0):
        raise DomainError("metadata fps 必须为正的有限数值。")
    if "keypoint_names" in metadata and (
        not isinstance(metadata["keypoint_names"], list)
        or len(metadata["keypoint_names"]) != 7
        or any(not isinstance(n, str) or not n for n in metadata["keypoint_names"])
        or len(set(metadata["keypoint_names"])) != 7
    ):
        raise DomainError("metadata keypoint_names 必须包含七个不同的关键点名称。")
    semantics = metadata.get("identity_semantics", "unverified_visual_track_id")
    if not isinstance(semantics, str) or not semantics.strip():
        raise DomainError("metadata identity_semantics 必须为非空字符串。")
    report["identity_semantics"] = semantics
    if clip.get("frame_count") is not None and clip["frame_count"] != report["frame_count"]:
        report["warnings"].append("metadata 声明帧数与轨迹帧数不同。")
        report["valid"] = False
    if not metadata:
        report["warnings"].append("缺少 metadata.json，坐标与来源待核验。")
        report["valid"] = False
    binding = metadata.get("binding", {})
    if not isinstance(binding, dict):
        raise DomainError("metadata binding 必须为对象。")
    expected_hash = binding.get("source_video_sha256")
    if expected_hash is not None:
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash):
            raise DomainError("source_video_sha256 必须为 64 位 SHA-256。")
        report["declared_source_video_sha256"] = expected_hash.lower()
        if video_hashes:
            report["video_binding_verified"] = expected_hash.lower() == video_hashes[0]
            if not report["video_binding_verified"]:
                report["valid"] = False
                report["warnings"].append("原视频 SHA-256 与 metadata 来源绑定不符，请选择对应原视频。")
    elif video_hashes:
        report["warnings"].append("metadata 未声明原视频 SHA-256，无法核对来源绑定。")
    report["missing_required_files"] = (
        ([] if tracks_path else ["tracks.json"])
        + ([] if metadata else ["metadata.json"])
        + ([] if video_hashes else ["original_video"])
    )
    report["input_complete"] = not report["missing_required_files"]
    if not report["video_available"]:
        report["warnings"].append("缺少对应原视频；未验证播放、原帧映射、身份或行为。")
    else:
        report["warnings"].append("视频仅完成文件登记与哈希；解码、PTS 和轨迹对齐尚未验证。")
    report["warnings"].append("visual_track_id 仅为视觉跟踪编号，不代表已确认的生物身份。")
    if metadata.get("provenance") or parsed.get("annotation.json"):
        report["warnings"].append("旧标注仅保留为来源参考，不继承 human_confirmed 或旧审核。")
    return report


def reject_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")
