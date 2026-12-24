"""Source-derived training-layout drafts and audited, immutable review successors."""

import copy
import json
import math
import re
import shutil
import uuid
import zipfile
from pathlib import Path

from .clip_export import BUNDLE_NAMES, _discard_staging, _sha256, _write_json, write_bundle_archive
from .conversation_recovery import write_receipt
from .domain import DomainError, _inspect_detection, reject_constant
from .media_tools import inspect_video, resolve_media_tools
from .workflow_prompts import digest
from .source_taxonomy import single_mouse_taxonomy

PROFILE = "dataset_review_v1"
DURATION_PROFILE = "dataset_review_v2"
LAYOUT = "behavior_clip_folders_v1"
LAYOUT_PROMPT = """【冻结输出目录契约】按annotation.json中的标准英文behavior分类，每个行为片段使用独立clip_id文件夹：{behavior}/{clip_id}/。每段文件夹严格包含clip.mp4、annotation.json、metadata.json、tracks.json四个文件；同一行为的多段结果分别保存，不合并到一个片段文件夹。服务器草案、审核后的版本及下载包均执行此结构，审核清单与费用回执放在包外层。仅在export_files阶段调用stage_behavior_exports落盘；仅在deliver_archive阶段调用audit_run_exports、finalize_run_archive审核和封包，不自行指定磁盘路径或将全部片段平铺。"""
LABELS = {
    "Static": "Static",
    "Locomotion": "Locomotion",
    "Grooming": "Grooming",
    "Rearing": "Rearing",
    "Isolation": "Isolation",
    "Approach": "Approach",
    "Together": "Together",
    "Chasing": "Chasing",
    "Attack": "Attack",
    "Snout-head_contact": "Snout-head_contact",
    "Snout-rear_contact": "Snout-rear_contact",
    "Huddling": "Huddling",
    "SocialAggregation": "Social clustering",
    "GroupSynchronousMovement": "Group locomotion",
    "GroupDispersal": "Dispersal",
    "Social clustering": "Social clustering",
    "Group locomotion": "Group locomotion",
    "Dispersal": "Dispersal",
}
SOLO = {"Grooming", "Locomotion", "Rearing"}
UNROLED = {"Static", "Isolation", "Dispersal", "Group locomotion", "Social clustering", "Huddling"}
ROLES = {
    "Approach": ("Approaching", "Approached"),
    "Attack": ("Attacker", "Attacked"),
    "Chasing": ("Chasing", "Chased"),
    "Snout-head_contact": ("Snout_contacting", "Head_contacted"),
    "Snout-rear_contact": ("Snout_contacting", "Rear_contacted"),
}
KEYPOINTS = ["nose", "right_ear", "left_ear", "base_of_neck", "left_hip", "right_hip", "base_of_tail"]
SKELETON = [[0, 1], [0, 2], [1, 3], [2, 3], [3, 4], [3, 5], [4, 6], [5, 6]]
ALIASES = {"neck": "base_of_neck", "tail": "base_of_tail", "tail_root": "base_of_tail"}

CROP_PROMPT = """【用户裁剪规则：纯视觉、源帧边界】依据视频中可见的身体支撑、肢体/口鼻动作和相对运动关系定位边界；描述角色使用视觉方位和动作，不用编号推断动作。
起点为必要动作首次可确认成立的位置，剔除此前的漫步和预备停顿；结束使用首次不再满足条件的时点作为不包含的边界，不把解除后的画面混入动作。保持onset/offset不确定区间，采样不足不得声称看到了逐帧瞬态。
分别处理追逐转攻击、聚集转扎堆和群体分散；社会聚集/分散保留判断过程所需的可见前态/后态，动作区间与导出区间分开。仅当本次目标包括Approach时，接触首帧不属于Approach，最后无接触帧对应闭区间末帧。
原参考文档的像素/速度、频率、投影比例、面积倍数、0.15秒平滑及0.5秒拆分仅为待标定草案，当前不启用这些门槛；秒数不可按固定5帧套用所有FPS。使用已确认人数，不扩展本轮八类目标，不要求被截断片段编造完整动作闭环。
本输出审核流程的精查项另返回participant_roles：每项只含role_name、track_ids。仅对实际可见且能对应画面标号的方向给出角色；看不清就返回[]并说明，交人工复核，不按ID大小猜主被动。攻击为Attacker/Attacked，追逐为Chasing/Chased；单体及无角色群体返回[]。程序生成role_key。
"""

OUTPUT_PROMPT = """【训练结构生成与输出审核】程序依据视频容器和原始逐帧检测生成三个JSON及clip.mp4，模型不重写轨迹、不制造坐标、关键点、置信度、帧率、哈希或审核记录。
annotation使用训练集英文标签；单体participants省略/null，无角色群体为[]，有方向双体为两个规定角色。左右耳等七关键点按已声明来源名称重排到标准顺序，不能只改名称。
外部frame_range为0至N-1闭区间；time_range.end=(N-1)/fps是末帧时间戳，视频实际时长N/fps另记。内部裁剪保持半开源帧段。source.end_frame=start_frame+N-1，source.end_time=end_frame/fps。
输出先经程序逐帧对齐、结构、来源、角色和实际媒体核验，再逐样本人工确认。只有真实行为人工确认回执可写human_confirmed、requires_review=false及24位manual_review_id；软件夹具通过仍待真实复核。失败或拒绝不进入正式训练集，保留原候选与审核依据。
三个独立Markdown代码块仅用于展示/下载预览，顺序为json:annotation.json、json:metadata.json、json:tracks.json；磁盘文件本身是纯JSON。阶段API仍只返回responseSchema指定的结构化结果。
"""

DURATION_OUTPUT_PROMPT = OUTPUT_PROMPT.replace(
    "time_range.end=(N-1)/fps是末帧时间戳，视频实际时长N/fps另记",
    "time_range.end=N/fps是结束不包含的片段时间边界；最后一帧自身的时间戳仍为(N-1)/fps",
).replace("source.end_time=end_frame/fps", "source.end_time=(end_frame+1)/fps")


def role_observations(behavior, ids, roles, *, required):
    """Validate event-relative visual roles; UUIDs are application-generated."""
    label = LABELS.get(behavior)
    if label is None:
        raise DomainError("行为没有已确认的训练标签映射。", "OUTPUT_LABEL_INVALID")
    ids = sorted(ids)
    if label in SOLO | UNROLED:
        if roles:
            raise DomainError("单体/无角色行为不接受方向角色。", "OUTPUT_ROLES_INVALID")
        return []
    if not roles and not required:
        return []
    names = [r["role_name"] for r in roles]
    assigned = [i for r in roles for i in r["track_ids"]]
    expected = ROLES.get(label)
    symmetric = (label == "Together" and names == ["TogetherPairParticipant"]) or (
        label == "Snout-head_contact" and names == ["ContactPairParticipant_DirectionUnresolved"]
    )
    if (
        len(ids) != 2
        or len(set(ids)) != 2
        or sorted(assigned) != ids
        or (
            not symmetric
            and (
                expected is None
                or sorted(names) != sorted(expected)
                or any(len(r["track_ids"]) != 1 for r in roles)
            )
        )
        or (symmetric and len(roles[0]["track_ids"]) != 2)
    ):
        raise DomainError("角色、方向或参与者集合不符合本行为规范；不能猜测补齐。", "OUTPUT_ROLES_INVALID")
    return copy.deepcopy(roles)


def read_parent(artifact):
    summary = json.loads(artifact["summary"]) if isinstance(artifact["summary"], str) else artifact["summary"]
    root = Path(artifact["video_path"]).parent
    expected = {f["name"]: f["sha256"] for f in summary["files"]}
    if set(expected) != set(BUNDLE_NAMES) or _sha256(artifact["archive_path"]) != artifact["archive_sha256"]:
        raise DomainError("原候选包的索引或哈希已改变。", "OUTPUT_PARENT_CHANGED")
    with zipfile.ZipFile(artifact["archive_path"]) as archive:
        if len(archive.namelist()) != 4 or set(archive.namelist()) != set(BUNDLE_NAMES) or archive.testzip():
            raise DomainError("原候选ZIP成员或CRC无效。", "OUTPUT_PARENT_CHANGED")
        for name in BUNDLE_NAMES:
            if _sha256(root / name) != expected[name] or _member_sha256(archive, name) != expected[name]:
                raise DomainError("原候选文件与ZIP不一致或已改变。", "OUTPUT_PARENT_CHANGED")
    values = [
        json.loads((root / name).read_text(encoding="utf-8"), parse_constant=reject_constant)
        for name in BUNDLE_NAMES[:3]
    ]
    return {
        "annotation": values[0],
        "metadata": values[1],
        "tracks": values[2],
        "video": str(root / "clip.mp4"),
        "parent_archive_sha256": artifact["archive_sha256"],
    }


def _member_sha256(archive, name):
    import hashlib

    with archive.open(name) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def normalize(parent, *, export_profile=PROFILE):
    a, m = parent["annotation"], parent["metadata"]
    label = LABELS.get(a["behavior"])
    if label is None:
        raise DomainError("未登记的训练集行为名称。", "OUTPUT_LABEL_INVALID")
    names = m["pose"].get("keypoint_names")
    normalized = [ALIASES.get(n, n) for n in names] if names else []
    if len(normalized) != 7 or set(normalized) != set(KEYPOINTS):
        raise DomainError("来源七关键点名称缺失或无法一一映射，不能猜左右耳顺序。", "OUTPUT_POSE_ORDER")
    permutation = [normalized.index(n) for n in KEYPOINTS]
    clip = copy.deepcopy(m["clip"])
    count, fps = clip["frame_count"], clip["fps"]
    duration_end = export_profile == DURATION_PROFILE
    start = m["provenance"]["input_frame_range"]["start"]
    tracks = copy.deepcopy(parent["tracks"])
    missing_classes = sum("class_id" not in d for f in tracks for d in f["detections"])
    class_contract = single_mouse_taxonomy(m["provenance"]["input_files"]) if missing_classes else None
    for frame in tracks:
        frame.update(
            original_clip_frame=start + frame["frame"], original_clip_time=(start + frame["frame"]) / fps
        )
        for d in frame["detections"]:
            d["keypoints"] = [d["keypoints"][i] for i in permutation]
            if class_contract is not None and "class_id" not in d:
                d["class_id"] = class_contract["class_id"]
    proposed = a.get("analysis_provenance", {}).get("candidate", {}).get("dataset_participants", [])
    roles = role_observations(label, a["mouse_ids"], proposed, required=False)
    annotation = {
        "behavior": label,
        "mouse_ids": sorted(a["mouse_ids"]),
        "confidence": "unreviewed",
        "frame_range": {"start": 0, "end": count - 1},
        "time_range": {"start": 0.0, "end": (count if duration_end else count - 1) / fps},
        "screening_status": "pending_review",
        "requires_review": True,
    }
    if label not in SOLO:
        annotation["participants"] = [{"role_key": "role_" + uuid.uuid4().hex, **r} for r in roles]
    source = {
        key: copy.deepcopy(m["source"][key])
        for key in ("video_filename", "start_frame", "end_frame", "start_time", "end_time", "crop_region")
    }
    source["end_time"] = (source["end_frame"] + int(duration_end)) / fps
    metadata = {
        "schema_version": "1.0",
        "clip": clip,
        "tracks": {"frame_origin": 0, "time_origin": 0.0, "coordinate_system": "clip_pixels"},
        "pose": {"keypoint_names": KEYPOINTS, "skeleton_edges": SKELETON},
        "source": source,
        "provenance": {
            "offsets": {
                "source_clip_local_half_open": {"start": start, "end": start + count},
                "recording_absolute_inclusive": {"start": source["start_frame"], "end": source["end_frame"]},
            },
            "video_encoding": "H.264/yuv420p, frame-exact re-encode, audio omitted",
            "source_container_fps": m["provenance"]["source_video"]["fps"],
            "clip_duration_seconds": count / fps,
            "time_range_end_semantics": "exclusive_end_boundary" if duration_end else "last_frame_timestamp",
            "source_keypoint_names": names,
            "canonical_from_source_indices": permutation,
            "parent_archive_sha256": parent["parent_archive_sha256"],
            "input_files": m["provenance"]["input_files"],
            "source_mapping_origin": m["source"].get("mapping_origin"),
            "analysis_provenance": a.get("analysis_provenance"),
            "output_profile": export_profile,
            "identity_semantics": "unverified_visual_track_id",
        },
    }
    if class_contract is not None:
        metadata["provenance"]["class_id_completion"] = {
            **class_contract,
            "completed_detection_count": missing_classes,
        }
    return {"annotation": annotation, "metadata": metadata, "tracks": tracks}


def write_bundle(root, identifier, values, video):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    destination = root / identifier
    receipt = root / f"{identifier}.receipt.json"
    if receipt.exists():
        saved = json.loads(receipt.read_text(encoding="utf-8"))
        verify_bundle(saved)
        return saved
    staging = root / f".building-{identifier}"
    staging.mkdir()
    try:
        shutil.copyfile(video, staging / "clip.mp4")
        for key, name in (
            ("annotation", "annotation.json"),
            ("metadata", "metadata.json"),
            ("tracks", "tracks.json"),
        ):
            _write_json(staging / name, values[key])
        hashes = {name: _sha256(staging / name) for name in BUNDLE_NAMES}
        staging.rename(destination)
        archive_path = root / f"{identifier}.zip"
        archive_sha = write_bundle_archive(
            archive_path, [{"name": name, "path": str(destination / name)} for name in BUNDLE_NAMES]
        )
        result = {
            "path": str(destination),
            "hashes": hashes,
            "archive_path": str(archive_path),
            "archive_sha256": archive_sha,
        }
        write_receipt(receipt, result)
    except Exception:
        _discard_staging(staging, root, identifier)
        raise
    return result


def audit_bundle(bundle, parent, *, human_review=None, export_profile=PROFILE):
    verify_bundle(bundle)
    root = Path(bundle["path"])
    a, m, tracks = [
        json.loads((root / name).read_text(encoding="utf-8"), parse_constant=reject_constant)
        for name in BUNDLE_NAMES[:3]
    ]
    media = inspect_video(root / "clip.mp4", resolve_media_tools()["ffprobe"])
    count, fps = m["clip"]["frame_count"], m["clip"]["fps"]
    duration_end = export_profile == DURATION_PROFILE
    if (
        count != len(tracks)
        or count != media["frame_count"]
        or count < 1
        or any(m["clip"][k] != media[k] for k in ("width", "height"))
        or not math.isclose(fps, media["fps"], rel_tol=1e-6)
        or media["codec_name"] != "h264"
        or media["pixel_format"] != "yuv420p"
        or media["audio_streams"] != 0
        or a["frame_range"] != {"start": 0, "end": count - 1}
        or a["time_range"]["start"] != 0
        or not math.isclose(
            a["time_range"]["end"], (count if duration_end else count - 1) / fps, abs_tol=1e-9
        )
        or m["pose"] != {"keypoint_names": KEYPOINTS, "skeleton_edges": SKELETON}
        or m["provenance"]["output_profile"] != export_profile
        or m["provenance"]["time_range_end_semantics"]
        != ("exclusive_end_boundary" if duration_end else "last_frame_timestamp")
    ):
        raise DomainError("视频、逐帧数、时间端点或骨架不一致。", "OUTPUT_AUDIT_FAILED")
    provenance, source = m["provenance"], m["source"]
    span = provenance["offsets"]["source_clip_local_half_open"]
    if (
        span["end"] - span["start"] != count
        or source["end_frame"] != source["start_frame"] + count - 1
        or not math.isclose(source["start_time"], source["start_frame"] / fps, abs_tol=1e-9)
        or not math.isclose(source["end_time"], (source["end_frame"] + int(duration_end)) / fps, abs_tol=1e-9)
        or provenance["parent_archive_sha256"] != parent["parent_archive_sha256"]
        or _sha256(root / "clip.mp4") != _sha256(parent["video"])
    ):
        raise DomainError("来源帧段、时间或父视频绑定不一致。", "OUTPUT_AUDIT_FAILED")
    observed = set()
    permutation = provenance["canonical_from_source_indices"]
    original_names = parent["metadata"]["pose"]["keypoint_names"]
    normalized_names = [ALIASES.get(n, n) for n in original_names]
    original_span = parent["metadata"]["provenance"]["input_frame_range"]
    if (
        permutation != [normalized_names.index(n) for n in KEYPOINTS]
        or provenance["source_keypoint_names"] != original_names
        or span != {"start": original_span["start"], "end": original_span["end"]}
    ):
        raise DomainError("骨架重排或来源帧段声明不符合原候选。", "OUTPUT_AUDIT_FAILED")
    if (
        any(
            source[key] != parent["metadata"]["source"][key]
            for key in ("video_filename", "start_frame", "end_frame", "crop_region")
        )
        or provenance["offsets"]["recording_absolute_inclusive"]
        != {"start": source["start_frame"], "end": source["end_frame"]}
        or m["tracks"] != {"frame_origin": 0, "time_origin": 0.0, "coordinate_system": "clip_pixels"}
        or m["clip"]["filename"] != "clip.mp4"
        or a["behavior"] != LABELS[parent["annotation"]["behavior"]]
    ):
        raise DomainError("训练标签、坐标原点或全局来源映射与父候选不符。", "OUTPUT_AUDIT_FAILED")
    if len(parent["tracks"]) != count:
        raise DomainError("原始观测帧数不符。", "OUTPUT_AUDIT_FAILED")
    missing_classes = sum("class_id" not in d for f in parent["tracks"] for d in f["detections"])
    class_contract = (
        single_mouse_taxonomy(parent["metadata"]["provenance"]["input_files"]) if missing_classes else None
    )
    expected_completion = (
        {**class_contract, "completed_detection_count": missing_classes} if class_contract else None
    )
    if provenance.get("class_id_completion") != expected_completion:
        raise DomainError("缺失类别的标准化来源声明不一致。", "OUTPUT_AUDIT_FAILED")
    for index, (frame, original) in enumerate(zip(tracks, parent["tracks"], strict=True)):
        if (
            frame["frame"] != index
            or not math.isclose(frame["time"], index / fps, abs_tol=1e-9)
            or frame["original_clip_frame"] != span["start"] + index
            or not math.isclose(frame["original_clip_time"], frame["original_clip_frame"] / fps, abs_tol=1e-9)
            or len(frame["detections"]) != len(original["detections"])
        ):
            raise DomainError("逐帧时间、源帧或完整检测数量不符。", "OUTPUT_AUDIT_FAILED")
        for d, old in zip(frame["detections"], original["detections"], strict=True):
            _inspect_detection(d, False)
            if (
                type(d.get("detection_confidence")) not in (int, float)
                or not math.isfinite(d["detection_confidence"])
                or not 0 <= d["detection_confidence"] <= 1
                or type(d.get("class_id")) is not int
                or d["class_id"] < 0
            ):
                raise DomainError("检测置信度或类别编号无效/缺失，不能补造。", "OUTPUT_AUDIT_FAILED")
            expected = {**old, "keypoints": [old["keypoints"][i] for i in permutation]}
            if class_contract is not None and "class_id" not in old:
                expected["class_id"] = class_contract["class_id"]
            if (
                d != expected
                or not {"track_id", "box", "keypoints", "detection_confidence", "class_id"} <= d.keys()
            ):
                raise DomainError("框、ID、置信度或关键点未按来源保真转换。", "OUTPUT_AUDIT_FAILED")
            if d["track_id"] is not None:
                observed.add(d["track_id"])
    if a["mouse_ids"] != sorted(set(a["mouse_ids"])) or set(a["mouse_ids"]) - observed:
        raise DomainError("参与编号缺失、重复或不在输出观测内。", "OUTPUT_AUDIT_FAILED")
    roles = [{"role_name": r["role_name"], "track_ids": r["track_ids"]} for r in a.get("participants") or []]
    if any(
        set(r) != {"role_key", "role_name", "track_ids"}
        or not re.fullmatch(r"role_[a-f0-9]{32}", r["role_key"])
        for r in a.get("participants") or []
    ):
        raise DomainError("角色字段或UUID格式不符。", "OUTPUT_AUDIT_FAILED")
    genuine = human_review is not None and human_review["review_kind"] == "human_behavior"
    if (
        human_review
        and "decision" in human_review
        and (
            a["mouse_ids"] != sorted(human_review["decision"]["mouse_ids"])
            or roles != human_review["decision"]["participants"]
        )
    ):
        raise DomainError("输出参与者或方向与实际审核决定不符。", "OUTPUT_AUDIT_FAILED")
    if genuine and parent["annotation"].get("analysis_provenance", {}).get("execution_mode") != "vertex_ai":
        raise DomainError("软件测试来源不能发布为真实行为人审。", "OUTPUT_REVIEW_KIND")
    role_observations(a["behavior"], a["mouse_ids"], roles, required=genuine)
    if (
        a["behavior"] in SOLO
        and a.get("participants") is not None
        or a["behavior"] in UNROLED
        and a.get("participants") != []
    ):
        raise DomainError("participants多态结构不符。", "OUTPUT_AUDIT_FAILED")
    if genuine:
        if (
            a["confidence"] != "human_confirmed"
            or a["screening_status"] != "human_confirmed"
            or a["requires_review"] is not False
            or a.get("manual_review_id") != human_review["manual_review_id"]
        ):
            raise DomainError("正式审核字段未绑定真实审核回执。", "OUTPUT_AUDIT_FAILED")
    elif (
        a["confidence"] == "human_confirmed"
        or a["screening_status"] == "human_confirmed"
        or a["requires_review"] is not True
        or "manual_review_id" in a
    ):
        raise DomainError("未人工审核或软件夹具不能声明human_confirmed。", "OUTPUT_AUDIT_FAILED")
    candidate = parent["annotation"].get("analysis_provenance", {}).get("candidate", {})
    duration_rule = candidate.get("duration_requirement")
    duration_gate = None
    if duration_rule:
        from .behavior_rules import duration_satisfies

        event_seconds = candidate["end_seconds"] - candidate["start_seconds"]
        if (
            not duration_satisfies(event_seconds, duration_rule)
            or not duration_satisfies(count / fps, duration_rule)
            or provenance["analysis_provenance"] != parent["annotation"]["analysis_provenance"]
        ):
            raise DomainError("实际行为与输出片段未分别满足冻结时长规则。", "OUTPUT_AUDIT_FAILED")
        duration_gate = {**duration_rule, "event_seconds": event_seconds, "clip_seconds": count / fps}
    report = {
        "profile": export_profile,
        "passed": True,
        "frame_count": count,
        "checks": [
            "four_files_and_hashes",
            "decoded_media",
            "frame_and_time_alignment",
            "canonical_pose_permutation",
            "all_source_detections_preserved",
            "participants_and_review_provenance",
        ],
        "bundle_hashes": bundle["hashes"],
        "parent_archive_sha256": parent["parent_archive_sha256"],
        "human_confirmed": genuine,
    }
    if duration_gate:
        report["duration_gate"] = duration_gate
        report["checks"].append("event_and_clip_duration_requirement")
    return {**report, "sha256": digest(report)}


def verify_bundle(bundle):
    root = Path(bundle["path"])
    if set(f.name for f in root.iterdir()) != set(BUNDLE_NAMES) or set(bundle["hashes"]) != set(BUNDLE_NAMES):
        raise DomainError("审核输出必须恰好四个文件。", "OUTPUT_AUDIT_FAILED")
    if _sha256(bundle["archive_path"]) != bundle["archive_sha256"]:
        raise DomainError("审核ZIP哈希不符。", "OUTPUT_AUDIT_FAILED")
    with zipfile.ZipFile(bundle["archive_path"]) as archive:
        if len(archive.namelist()) != 4 or set(archive.namelist()) != set(BUNDLE_NAMES) or archive.testzip():
            raise DomainError("审核ZIP成员或CRC不符。", "OUTPUT_AUDIT_FAILED")
        for name, sha in bundle["hashes"].items():
            if _sha256(root / name) != sha or _member_sha256(archive, name) != sha:
                raise DomainError("审核输出文件与ZIP哈希不符。", "OUTPUT_AUDIT_FAILED")


def reviewed_values(draft, decision, *, review_kind, reviewer, note):
    values = copy.deepcopy(draft)
    a = values["annotation"]
    a["mouse_ids"] = sorted(decision["mouse_ids"])
    roles = role_observations(a["behavior"], a["mouse_ids"], decision["participants"], required=True)
    if a["behavior"] not in SOLO:
        a["participants"] = [{"role_key": "role_" + uuid.uuid4().hex, **r} for r in roles]
    genuine = review_kind == "human_behavior"
    if genuine:
        a.update(
            confidence="human_confirmed",
            screening_status="human_confirmed",
            requires_review=False,
            manual_review_id=decision["sample_review_id"],
        )
    else:
        a.update(screening_status="offline_software_reviewed", requires_review=True)
    values["metadata"]["provenance"]["review"] = {
        "review_kind": review_kind,
        "reviewer_label": reviewer,
        "note": note,
        "decision": decision,
        "reviewer_identity_assurance": "local_self_attestation_no_authentication",
    }
    return values
