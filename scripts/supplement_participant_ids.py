from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypedDict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mouse_harness.agent_faults import JSON_TOOL_PROTOCOL  # noqa: E402
from mouse_harness.candidate_provider import cloud_settings, pricing_snapshot, usage_cost  # noqa: E402
from mouse_harness.clip_overlap import ClipSelection, inspect_selections  # noqa: E402
from mouse_harness.config import data_root  # noqa: E402
from mouse_harness.domain import DomainError  # noqa: E402
from mouse_harness.interactions_provider import MODEL, SdkInteractionProvider  # noqa: E402
from mouse_harness.provider_profile import current_profile  # noqa: E402
from mouse_harness.store import connect, encode  # noqa: E402
from mouse_harness.workflow_prompts import digest  # noqa: E402

try:
    from langgraph.graph import END, StateGraph
except ImportError:
    StateGraph = None  # type: ignore
    END = "__end__"  # type: ignore

BEHAVIOR_PARTICIPANT_RULES: Dict[str, Tuple[int, Optional[int]]] = {
    "Rearing": (1, 1),
    "Grooming": (1, 1),
    "Attack": (2, 2),
    "Chasing": (2, 2),
    "Huddling": (3, None),
    "Social clustering": (3, None),
    "Group locomotion": (3, None),
    "Dispersal": (3, None),
}

ROLE_PAIR_BEHAVIORS = {
    "Attack": ("Attacker", "Attacked"),
    "Chasing": ("Chasing", "Chased"),
}

BINDING_SCHEMA = {
    "type": "object",
    "properties": {
        "bindings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "output_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["resolved", "unresolved"]},
                    "mouse_ids": {"type": "array", "items": {"type": "integer"}},
                    "participants": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string"},
                                "mouse_id": {"type": "integer"},
                            },
                            "required": ["role", "mouse_id"],
                        },
                    },
                    "evidence_frames": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Clip-local frame indices (0-based within the clip, matching clip_frame_index from read_clip_tracks).",
                    },
                    "reason": {"type": "string"},
                },
                "required": ["output_id", "status", "mouse_ids", "evidence_frames", "reason"],
            },
        }
    },
    "required": ["bindings"],
}

TOOL_DECLARATION = {
    "functionDeclarations": [
        {
            "name": "read_clip_tracks",
            "description": (
                "Read trajectory detection boxes for specified clips at relative positions (0.0 to 1.0). "
                "Returns raw track_id, crop-local bounding boxes, clip dimensions, crop transform, and source-global frame/time. Pure data read."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "output_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of output_id strings to query in batch.",
                    },
                    "positions": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Relative temporal positions within the clip [0.0..1.0]. Typically [0.0, 0.5, 1.0].",
                    },
                },
                "required": ["output_ids", "positions"],
            },
        }
    ]
}


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def discover_video_uri_from_harness(run_id: str) -> Optional[str]:
    harness_dir = data_root() / "harness_context" / run_id
    if not harness_dir.exists():
        return None
    for call_dir in sorted(harness_dir.iterdir()):
        if not call_dir.is_dir():
            continue
        req_file = call_dir / "sdk-request.json"
        if not req_file.exists():
            continue
        try:
            data = json.loads(req_file.read_text(encoding="utf-8"))
        except Exception:
            continue

        steps = data.get("input") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for step in steps:
            if not isinstance(step, dict):
                continue
            content = step.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "video":
                        uri = str(block.get("uri", ""))
                        if uri.startswith("gs://"):
                            return uri

        for content in data.get("contents", []) if isinstance(data, dict) else []:
            for part in content.get("parts", []):
                if isinstance(part, dict):
                    f_data = part.get("fileData", {})
                    uri = str(f_data.get("fileUri", ""))
                    if uri.startswith("gs://"):
                        return uri
    return None


def load_run_archive_context(run_id: str) -> Dict[str, Any]:
    receipt_path = data_root() / "run_archives" / run_id / "draft.receipt.json"
    if not receipt_path.exists():
        raise DomainError(f"找不到run归档收据: {receipt_path}", "RUN_ARCHIVE_NOT_FOUND")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    archive_path = Path(receipt["archive_path"])
    if not archive_path.is_absolute():
        archive_path = data_root() / archive_path
    if not archive_path.exists():
        raise DomainError(f"归档ZIP文件不存在: {archive_path}", "ARCHIVE_ZIP_NOT_FOUND")

    with connect() as db:
        row = db.execute("SELECT snapshot, record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise DomainError(f"数据库中无此run记录: {run_id}", "RUN_RECORD_NOT_FOUND")
    snapshot = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    record = json.loads(row[1]) if isinstance(row[1], str) else row[1]

    video_uri = discover_video_uri_from_harness(run_id)
    if not video_uri:
        pe = snapshot.get("prepared_evidence", {})
        video_uri = pe.get("video_uri") or pe.get("gcs_uri")
    if not video_uri:
        inputs = snapshot.get("plan", {}).get("input_files", [])
        for f in inputs:
            if str(f.get("path", "")).endswith(".mp4") and str(f.get("uri", "")).startswith("gs://"):
                video_uri = f["uri"]
                break
    if not video_uri:
        raise DomainError("无法从原分析run推断原始GCS视频URI", "GCS_VIDEO_URI_NOT_FOUND")

    return {
        "run_id": run_id,
        "archive_path": archive_path,
        "receipt": receipt,
        "snapshot": snapshot,
        "record": record,
        "video_uri": video_uri,
    }


class ArchiveBundle:
    def __init__(self, archive_path: Path):
        self.archive_path = archive_path
        self.manifest: Dict[str, Any] = {}
        self.samples: List[Dict[str, Any]] = []
        self.annotations: Dict[str, Dict[str, Any]] = {}
        self.metadatas: Dict[str, Dict[str, Any]] = {}
        self.tracks: Dict[str, List[Dict[str, Any]]] = {}
        self.audits: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        with zipfile.ZipFile(self.archive_path, "r") as zf:
            names = zf.namelist()
            if "manifest.json" not in names:
                raise DomainError("ZIP中缺少manifest.json", "MANIFEST_MISSING")
            self.manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.samples = self.manifest.get("samples", [])
            for sample in self.samples:
                out_id = sample["output_id"]
                d = sample["directory"].rstrip("/")
                ann_p = f"{d}/annotation.json"
                meta_p = f"{d}/metadata.json"
                trk_p = f"{d}/tracks.json"
                audit_p = f"audits/{out_id}.json"
                if ann_p in names:
                    self.annotations[out_id] = json.loads(zf.read(ann_p).decode("utf-8"))
                if meta_p in names:
                    self.metadatas[out_id] = json.loads(zf.read(meta_p).decode("utf-8"))
                if trk_p in names:
                    self.tracks[out_id] = json.loads(zf.read(trk_p).decode("utf-8"))
                if audit_p in names:
                    self.audits[out_id] = json.loads(zf.read(audit_p).decode("utf-8"))

    def read_tracks_for_clip(self, output_id: str, positions: List[float]) -> Dict[str, Any]:
        clip_tracks = self.tracks.get(output_id)
        if clip_tracks is None:
            return {"error": f"output_id {output_id} not found in archive"}
        total_frames = len(clip_tracks)
        if total_frames == 0:
            return {"output_id": output_id, "total_frames": 0, "samples": []}

        meta = self.metadatas.get(output_id, {})
        clip_info = meta.get("clip", {})
        fps = float(clip_info.get("fps") or 30.0)
        width = clip_info.get("width", 1280)
        height = clip_info.get("height", 720)
        crop_region = meta.get("crop_region") or meta.get("source", {}).get("crop_region")

        source_info = meta.get("source", {})
        source_start_frame = source_info.get("start_frame")
        if source_start_frame is None:
            offsets = meta.get("provenance", {}).get("offsets", {}).get("source_clip_local_half_open", {})
            source_start_frame = offsets.get("start", 0)

        samples = []
        for pos in positions:
            pos_clamped = max(0.0, min(1.0, float(pos)))
            idx = int(round(pos_clamped * (total_frames - 1)))
            frame_data = clip_tracks[idx]
            global_frame = source_start_frame + idx
            global_time = global_frame / fps
            detections = []
            for det in frame_data.get("detections", []):
                detections.append(
                    {
                        "track_id": det.get("track_id"),
                        "box": det.get("box"),
                        "detection_confidence": det.get("detection_confidence"),
                    }
                )
            samples.append(
                {
                    "query_position": round(pos_clamped, 4),
                    "clip_frame_index": idx,
                    "source_global_frame": global_frame,
                    "source_global_time": round(global_time, 4),
                    "original_clip_frame": frame_data.get("original_clip_frame"),
                    "detections": detections,
                }
            )
        return {
            "output_id": output_id,
            "clip_dimensions": {"width": width, "height": height},
            "crop_region": crop_region,
            "fps": fps,
            "source_start_frame": source_start_frame,
            "total_frames": total_frames,
            "samples": samples,
        }


def normalize_evidence_frames_coordinates(
    bindings: List[Dict[str, Any]],
    queried_evidence: Dict[str, List[Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    normalized: List[Dict[str, Any]] = []
    if not isinstance(bindings, list):
        return [], ["bindings 必须为列表"]

    for item in bindings:
        if not isinstance(item, dict):
            errors.append("binding 项必须为对象")
            continue
        b = copy.deepcopy(item)
        out_id = b.get("output_id")
        status = b.get("status")
        if status != "resolved":
            normalized.append(b)
            continue

        ev_frames = b.get("evidence_frames")
        if not isinstance(ev_frames, list) or not ev_frames:
            normalized.append(b)
            continue

        queries = queried_evidence.get(out_id, [])
        if not queries:
            normalized.append(b)
            continue

        local_set = set()
        global_to_local: Dict[int, int] = {}
        for q in queries:
            loc = q.get("clip_frame_index")
            glo = q.get("source_global_frame")
            if loc is not None:
                local_set.add(loc)
            if glo is not None and loc is not None:
                global_to_local[glo] = loc

        all_fit_local = all(isinstance(f, int) and f in local_set for f in ev_frames)
        all_fit_global = all(isinstance(f, int) and f in global_to_local for f in ev_frames)

        if all_fit_local and not all_fit_global:
            basis = "clip_local"
            mapped = list(ev_frames)
        elif all_fit_global and not all_fit_local:
            basis = "source_global"
            mapped = [global_to_local[f] for f in ev_frames]
        elif all_fit_local and all_fit_global:
            mapped_from_global = [global_to_local[f] for f in ev_frames]
            if mapped_from_global == ev_frames:
                basis = "identical"
                mapped = list(ev_frames)
            else:
                errors.append(
                    f"{out_id}: evidence_frames {ev_frames} 在 clip_local 与 source_global 间存在不同歧义映射，拒绝猜测"
                )
                continue
        else:
            errors.append(f"{out_id}: evidence_frames {ev_frames} 无法映射到已查询帧坐标 (unmappable)")
            continue

        b["original_evidence_frames"] = list(ev_frames)
        b["evidence_coordinate_basis"] = basis
        b["evidence_frames"] = mapped
        normalized.append(b)

    return normalized, errors


def validate_bindings_syntax_and_rules(
    bindings: List[Dict[str, Any]],
    archive_bundle: ArchiveBundle,
    queried_evidence: Dict[str, List[Dict[str, Any]]],
) -> Tuple[bool, List[str]]:
    errors: List[str] = []
    expected_output_ids = {s["output_id"] for s in archive_bundle.samples}
    seen_output_ids = set()

    if not isinstance(bindings, list):
        return False, ["bindings 必须为列表"]

    for item in bindings:
        if not isinstance(item, dict):
            errors.append("binding 项必须为对象")
            continue
        out_id = item.get("output_id")
        if not out_id or out_id not in expected_output_ids:
            errors.append(f"binding output_id 未知或不在清单中: {out_id}")
            continue
        if out_id in seen_output_ids:
            errors.append(f"binding output_id 重复覆盖: {out_id}")
            continue
        seen_output_ids.add(out_id)

        status = item.get("status")
        if status not in ("resolved", "unresolved"):
            errors.append(f"{out_id}: status 必须是 resolved 或 unresolved")
            continue

        queries = queried_evidence.get(out_id, [])
        if not queries:
            errors.append(f"{out_id}: 未通过 read_clip_tracks 查询此片段的轨迹证据，禁止猜测ID")
        else:
            positions = [q.get("query_position", 0.0) for q in queries]
            has_start = any(p <= 0.15 for p in positions)
            has_mid = any(0.35 <= p <= 0.65 for p in positions)
            has_end = any(p >= 0.85 for p in positions)
            if not (has_start and has_mid and has_end):
                errors.append(f"{out_id}: 查询证据必须覆盖首/中/末三个时点(如 [0.0, 0.5, 1.0])")

        if status == "unresolved":
            if not item.get("reason"):
                errors.append(f"{out_id}: unresolved 时必须说明遮挡或无法辨识的具体 reason")
            continue

        mouse_ids = item.get("mouse_ids", [])
        if not isinstance(mouse_ids, list) or not all(isinstance(x, int) for x in mouse_ids):
            errors.append(f"{out_id}: mouse_ids 必须全为整数")
            continue
        if sorted(list(set(mouse_ids))) != mouse_ids:
            errors.append(f"{out_id}: mouse_ids 必须是升序无重复的整数列表: {mouse_ids}")

        sample_meta = archive_bundle.annotations.get(out_id, {})
        behavior = sample_meta.get("behavior", "")
        rule = BEHAVIOR_PARTICIPANT_RULES.get(behavior)
        if rule:
            min_c, max_c = rule
            if len(mouse_ids) < min_c:
                errors.append(f"{out_id}: 行为 {behavior} 要求至少 {min_c} 个目标ID，当前 {len(mouse_ids)}")
            if max_c is not None and len(mouse_ids) > max_c:
                errors.append(f"{out_id}: 行为 {behavior} 最多 {max_c} 个目标ID，当前 {len(mouse_ids)}")

        if behavior in ROLE_PAIR_BEHAVIORS:
            parts = item.get("participants", [])
            if not isinstance(parts, list) or len(parts) != 2:
                errors.append(f"{out_id}: 行为 {behavior} 必须包含恰好两个角色分配 participants")
            else:
                roles = {p.get("role") for p in parts}
                exp_roles = set(ROLE_PAIR_BEHAVIORS[behavior])
                if roles != exp_roles:
                    errors.append(f"{out_id}: 角色分配错误，期望 {exp_roles}，实际 {roles}")
                p_ids = {p.get("mouse_id") for p in parts}
                if p_ids != set(mouse_ids):
                    errors.append(f"{out_id}: participants mouse_id 集合与 mouse_ids 不匹配")
        else:
            if item.get("participants"):
                errors.append(f"{out_id}: 非 Attack/Chasing 行为不应包含定向二元角色")

        clip_tracks = archive_bundle.tracks.get(out_id, [])
        actual_clip_track_ids = set()
        for f in clip_tracks:
            for det in f.get("detections", []):
                actual_clip_track_ids.add(det.get("track_id"))

        for mid in mouse_ids:
            if mid not in actual_clip_track_ids:
                errors.append(f"{out_id}: 目标ID {mid} 在该片段原始tracks数据中完全不存在")

        evidence_frames = item.get("evidence_frames", [])
        if not isinstance(evidence_frames, list) or not evidence_frames:
            errors.append(f"{out_id}: resolved 状态必须提供非空 evidence_frames 列表")
        else:
            valid_queried_indices = {q["clip_frame_index"] for q in queries}
            for ef in evidence_frames:
                if ef not in valid_queried_indices:
                    errors.append(f"{out_id}: evidence_frames 索引 {ef} 未在已查询的帧中")

            cited_track_ids = set()
            for q in queries:
                if q.get("clip_frame_index") in evidence_frames:
                    for det in q.get("detections", []):
                        cited_track_ids.add(det.get("track_id"))
            for mid in mouse_ids:
                if mid not in cited_track_ids:
                    errors.append(f"{out_id}: 目标ID {mid} 未在引用的证据帧 {evidence_frames} 中出现")

    missing_ids = expected_output_ids - seen_output_ids
    if missing_ids:
        errors.append(f"未能覆盖全部输出项，缺少: {missing_ids}")

    return (len(errors) == 0, errors)


def check_selections_overlap(
    bindings: List[Dict[str, Any]],
    archive_bundle: ArchiveBundle,
) -> Dict[str, Any]:
    selections = []
    for item in bindings:
        out_id = item["output_id"]
        sample = next(s for s in archive_bundle.samples if s["output_id"] == out_id)
        meta = archive_bundle.metadatas[out_id]
        crop = sample.get("crop", {})
        start_frame = crop.get("start_frame")
        end_frame = crop.get("end_frame")
        if start_frame is None or end_frame is None:
            offsets = meta.get("provenance", {}).get("offsets", {}).get("source_clip_local_half_open", {})
            start_frame = offsets.get("start", 0)
            end_frame = offsets.get("end", 0)
        source_sha = crop.get("source_sha256")
        if not source_sha:
            inputs = meta.get("provenance", {}).get("input_files", [])
            source_sha = next((f["sha256"] for f in inputs if not f["path"].endswith(".json")), "")

        status = item.get("status")
        complete = status == "resolved"
        m_ids = tuple(sorted(item.get("mouse_ids", []))) if complete else ()
        selections.append(
            ClipSelection(
                selection_id=out_id,
                source_sha256=source_sha,
                behavior=sample["behavior"],
                mouse_ids=m_ids,
                start_frame=start_frame,
                end_frame=end_frame,
                participants_complete=complete,
            )
        )
    return inspect_selections(selections)


class AgentState(TypedDict):
    messages: List[Dict[str, Any]]
    queried_evidence: Dict[str, List[Dict[str, Any]]]
    evidence_cache: Dict[str, Any]
    bindings: Optional[List[Dict[str, Any]]]
    latest_response_hash: Optional[str]
    validation_errors: List[str]
    overlap_audit: Optional[Dict[str, Any]]
    finished: bool
    turn_count: int


def build_research_graph(
    provider: SdkInteractionProvider,
    archive_bundle: ArchiveBundle,
    repair_folder: Path,
    pricing: Optional[Dict[str, Any]],
    total_usage_accumulator: Dict[str, int],
    call_costs_accumulator: List[float],
):
    def model_node(state: AgentState) -> Dict[str, Any]:
        turn = state.get("turn_count", 0) + 1
        call_folder = repair_folder / f"call_{turn:03d}"
        call_folder.mkdir(parents=True, exist_ok=True)

        payload = {
            "contents": state["messages"],
            "tools": [TOOL_DECLARATION],
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            "You are Gemini 3.8 Flash behavioral participant grounding specialist. "
                            "Task: Ground target participant mouse_ids for frozen behavioral clips. "
                            "Rules:\n"
                            "1. Inspect original video context visually to determine which mice actively engage in the behavior.\n"
                            "2. Use read_clip_tracks(output_ids, positions) in batches (10-20 clips per call, positions [0.0, 0.5, 1.0]).\n"
                            "3. Match visual targets to raw track_ids via bounding box coordinates, dimensions, crop transforms, and timestamps.\n"
                            "4. Count rules: Rearing/Grooming exactly 1 ID; Attack/Chasing exactly 2 IDs (roles: Attacker/Attacked or Chasing/Chased); Group behaviors >= 3 IDs.\n"
                            "5. IDs must be sorted unique ints present in tracks and queried frames.\n"
                            "6. If unidentifiable, set status='unresolved' with clear explanation. Never guess or hallucinate IDs.\n"
                            "7. Output final bindings covering ALL candidate clips exactly once in valid JSON."
                        )
                    }
                ]
            },
            "generationConfig": {
                "maxOutputTokens": 65536,
                "thinkingConfig": {"thinkingLevel": "MEDIUM"},
                "responseSchema": BINDING_SCHEMA,
            },
            "sdk_runtime_options": {
                "tool_result_encoding": "json_envelope",
                "background": True,
                "store": True,
            },
        }

        ledger_file = call_folder / "ledger.json"
        ledger_data: Dict[str, Any] = {
            "call_index": turn,
            "state": "prepared",
            "prepared_at": time.time(),
            "folder": str(call_folder),
        }
        ledger_file.write_text(encode(ledger_data), encoding="utf-8")

        prep = provider.prepare_call(payload, call_folder)
        req_hash = prep.get("request_sha256", "")
        ledger_data["state"] = "dispatched"
        ledger_data["dispatched_at"] = time.time()
        ledger_data["request_sha256"] = req_hash
        ledger_file.write_text(encode(ledger_data), encoding="utf-8")

        t0 = time.monotonic()
        try:
            resp = provider.generate(payload)
            wallclock = time.monotonic() - t0
        except Exception as exc:
            ledger_data["state"] = "unknown"
            ledger_data["failed_at"] = time.time()
            ledger_data["error"] = str(exc)
            ledger_file.write_text(encode(ledger_data), encoding="utf-8")
            raise

        poll_file = call_folder / "sdk-poll-response.json"
        create_file = call_folder / "sdk-create-response.json"
        if poll_file.exists():
            raw_resp = json.loads(poll_file.read_text(encoding="utf-8"))
        elif create_file.exists():
            raw_resp = json.loads(create_file.read_text(encoding="utf-8"))
        else:
            raw_resp = resp.get("sdk_interaction", {}).get("raw_response", {})

        raw_usage = raw_resp.get("usage", {})
        norm_usage = resp.get("usageMetadata", {})
        for k, v in norm_usage.items():
            if isinstance(v, int):
                total_usage_accumulator[k] = total_usage_accumulator.get(k, 0) + v

        call_cost = usage_cost(resp, pricing) if pricing else 0.0
        if call_cost is not None:
            call_costs_accumulator.append(call_cost)

        resp_hash = digest(resp)
        ledger_data.update(
            {
                "state": "responded",
                "responded_at": time.time(),
                "call_wallclock_seconds": round(wallclock, 4),
                "modelVersion": resp.get("modelVersion"),
                "normalized_usage": norm_usage,
                "raw_native_usage": raw_usage,
                "response_hash": resp_hash,
                "usage_cost_usd": call_cost,
            }
        )
        ledger_file.write_text(encode(ledger_data), encoding="utf-8")

        candidate = resp["candidates"][0]
        model_content = candidate["content"]

        new_messages = list(state["messages"])
        new_messages.append(model_content)

        text_parts = [p["text"] for p in model_content.get("parts", []) if "text" in p]
        full_text = "".join(text_parts)
        bindings = None
        if full_text:
            try:
                parsed = json.loads(full_text)
                if isinstance(parsed, dict) and "bindings" in parsed:
                    bindings = parsed["bindings"]
            except Exception:
                pass

        return {
            "messages": new_messages,
            "bindings": bindings,
            "latest_response_hash": resp_hash,
            "turn_count": turn,
        }

    def tools_node(state: AgentState) -> Dict[str, Any]:
        last_msg = state["messages"][-1]
        parts = last_msg.get("parts", [])
        response_parts = []
        queried_evidence = dict(state.get("queried_evidence", {}))
        cache = dict(state.get("evidence_cache", {}))

        for part in parts:
            if "functionCall" in part:
                call = part["functionCall"]
                call_id = call["id"]
                name = call["name"]
                args = call.get("args", {})
                if name == "read_clip_tracks":
                    output_ids = args.get("output_ids", [])
                    positions = args.get("positions", [0.0, 0.5, 1.0])
                    batch_result = {}
                    for oid in output_ids:
                        cache_key = f"{oid}:{','.join(str(p) for p in positions)}"
                        if cache_key in cache:
                            res = cache[cache_key]
                        else:
                            res = archive_bundle.read_tracks_for_clip(oid, positions)
                            cache[cache_key] = res
                        batch_result[oid] = res
                        if "samples" in res:
                            if oid not in queried_evidence:
                                queried_evidence[oid] = []
                            queried_evidence[oid].extend(res["samples"])

                    response_parts.append(
                        {
                            "functionResponse": {
                                "id": call_id,
                                "name": name,
                                "response": {"result": batch_result},
                            }
                        }
                    )

        new_messages = list(state["messages"])
        new_messages.append(
            {
                "role": "user",
                "parts": response_parts,
            }
        )
        return {
            "messages": new_messages,
            "queried_evidence": queried_evidence,
            "evidence_cache": cache,
        }

    def validate_node(state: AgentState) -> Dict[str, Any]:
        bindings = state.get("bindings")
        if bindings is None:
            feedback = "Failed to parse JSON bindings adhering to schema. Please return JSON with 'bindings' or call read_clip_tracks."
            new_messages = list(state["messages"])
            new_messages.append({"role": "user", "parts": [{"text": feedback}]})
            return {"messages": new_messages, "validation_errors": [feedback], "finished": False}

        normalized_bindings, norm_errors = normalize_evidence_frames_coordinates(
            bindings, state.get("queried_evidence", {})
        )
        if norm_errors:
            feedback = (
                "Evidence frame coordinates normalization failed:\n"
                + "\n".join(norm_errors[:15])
                + "\nPlease ensure evidence_frames use clip-local indices matching queried clip_frame_index."
            )
            new_messages = list(state["messages"])
            new_messages.append({"role": "user", "parts": [{"text": feedback}]})
            return {"messages": new_messages, "validation_errors": norm_errors, "finished": False}

        ok, errors = validate_bindings_syntax_and_rules(
            normalized_bindings, archive_bundle, state.get("queried_evidence", {})
        )
        if not ok:
            feedback = (
                "The proposed bindings violate validation rules:\n"
                + "\n".join(errors[:15])
                + "\nPlease correct them."
            )
            new_messages = list(state["messages"])
            new_messages.append({"role": "user", "parts": [{"text": feedback}]})
            return {"messages": new_messages, "validation_errors": errors, "finished": False}

        overlap_report = check_selections_overlap(normalized_bindings, archive_bundle)
        return {
            "messages": state["messages"],
            "bindings": normalized_bindings,
            "validation_errors": [],
            "overlap_audit": overlap_report,
            "finished": True,
        }

    def model_router(state: AgentState) -> str:
        last_msg = state["messages"][-1]
        if any("functionCall" in p for p in last_msg.get("parts", [])):
            return "tools"
        return "validate"

    def validate_router(state: AgentState) -> str:
        if state.get("finished"):
            return END
        return "model"

    if StateGraph is None:
        raise DomainError("LangGraph 未安装，无法初始化状态机", "LANGGRAPH_NOT_FOUND")

    graph = StateGraph(AgentState)
    graph.add_node("model", model_node)
    graph.add_node("tools", tools_node)
    graph.add_node("validate", validate_node)
    graph.set_entry_point("model")
    graph.add_conditional_edges("model", model_router, {"tools": "tools", "validate": "validate"})
    graph.add_edge("tools", "model")
    graph.add_conditional_edges("validate", validate_router, {"model": "model", END: END})
    return graph.compile()


def export_supplemented_archive(
    original_zip_path: Path,
    output_dir: Path,
    bindings: List[Dict[str, Any]],
    archive_bundle: ArchiveBundle,
    run_id: str,
    repair_uuid: str,
    overlap_audit: Dict[str, Any],
    cost_summary: Dict[str, Any],
    latest_response_hash: Optional[str],
    queried_evidence: Dict[str, List[Dict[str, Any]]],
    provenance_extra: Optional[Dict[str, Any]] = None,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    target_zip = (output_dir / f"{run_id}_supplemented_participants.zip").resolve()
    if target_zip.exists():
        raise DomainError(f"目标导出文件已存在，禁止覆盖: {target_zip}", "OUTPUT_FILE_EXISTS")

    bindings_by_id = {b["output_id"]: b for b in bindings}
    parent_zip_sha = sha256_file(original_zip_path)
    supplemented_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with (
        zipfile.ZipFile(original_zip_path, "r") as src_zf,
        zipfile.ZipFile(target_zip, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf,
    ):
        manifest = copy.deepcopy(archive_bundle.manifest)
        manifest["version"] = "ids_supplement_v1"
        manifest["requires_review"] = True
        manifest["training_ready"] = False
        manifest["parent_costs"] = manifest.get("costs", {})
        manifest["supplement_costs"] = cost_summary
        manifest["costs"] = cost_summary
        manifest["parent_overlap_audit"] = manifest.get("overlap_audit")
        manifest["overlap_audit"] = overlap_audit

        member_sha_map: Dict[str, str] = {}

        for sample in manifest.get("samples", []):
            out_id = sample["output_id"]
            b = bindings_by_id[out_id]
            resolved = b.get("status") == "resolved"
            m_ids = sorted(b.get("mouse_ids", [])) if resolved else []
            behavior = sample.get("behavior", "")

            sample["crop"]["mouse_ids"] = m_ids
            sample["crop"]["participants_complete"] = resolved
            d = sample["directory"].rstrip("/")

            # 1. clip.mp4 unchanged
            clip_name = f"{d}/clip.mp4"
            clip_bytes = src_zf.read(clip_name)
            dst_zf.writestr(clip_name, clip_bytes)
            clip_sha = sha256_bytes(clip_bytes)
            member_sha_map[clip_name] = clip_sha

            # 2. tracks.json unchanged
            tracks_name = f"{d}/tracks.json"
            tracks_bytes = src_zf.read(tracks_name)
            dst_zf.writestr(tracks_name, tracks_bytes)
            tracks_sha = sha256_bytes(tracks_bytes)
            member_sha_map[tracks_name] = tracks_sha

            # 3. annotation.json updated
            ann = copy.deepcopy(archive_bundle.annotations[out_id])
            ann["mouse_ids"] = m_ids
            ann["confidence"] = "unreviewed"
            ann["screening_status"] = "pending_review"
            ann["requires_review"] = True
            ann.pop("manual_review_id", None)

            if behavior in ROLE_PAIR_BEHAVIORS:
                part_objs = []
                for p in b.get("participants", []):
                    part_objs.append(
                        {
                            "role_key": f"role_{uuid.uuid4().hex}",
                            "role_name": p["role"],
                            "track_ids": [p["mouse_id"]],
                        }
                    )
                ann["participants"] = part_objs
            elif behavior in ("Rearing", "Grooming"):
                ann.pop("participants", None)
            else:
                ann["participants"] = []

            ann_bytes = encode(ann).encode("utf-8")
            ann_name = f"{d}/annotation.json"
            dst_zf.writestr(ann_name, ann_bytes)
            ann_sha = sha256_bytes(ann_bytes)
            member_sha_map[ann_name] = ann_sha

            # 4. metadata.json updated
            meta = copy.deepcopy(archive_bundle.metadatas[out_id])
            prov = meta.setdefault("provenance", {})
            parent_prov = copy.deepcopy(prov)
            prov["participants_complete"] = resolved
            evidence_hash = digest(queried_evidence.get(out_id, []))
            supp_dict = {
                "repair_uuid": repair_uuid,
                "parent_run_id": run_id,
                "parent_archive_sha256": parent_zip_sha,
                "model": MODEL,
                "status": b.get("status"),
                "evidence_frames": b.get("evidence_frames", []),
                "original_evidence_frames": b.get("original_evidence_frames", b.get("evidence_frames", [])),
                "evidence_coordinate_basis": b.get("evidence_coordinate_basis", "clip_local"),
                "reason": b.get("reason", ""),
                "supplemented_at": supplemented_at,
                "participants_complete": resolved,
                "response_hash": latest_response_hash,
                "evidence_hash": evidence_hash,
                "parent_provenance": parent_prov,
            }
            if provenance_extra:
                supp_dict.update(provenance_extra)
            prov["participant_id_supplement"] = supp_dict
            analysis_prov = prov.setdefault("analysis_provenance", {})
            analysis_prov["participants_complete"] = resolved
            cand = analysis_prov.setdefault("candidate", {})
            cand["visual_track_ids"] = m_ids
            cand["participants_complete"] = resolved
            if "participants" in ann:
                cand["dataset_participants"] = copy.deepcopy(ann["participants"])

            meta_bytes = encode(meta).encode("utf-8")
            meta_name = f"{d}/metadata.json"
            dst_zf.writestr(meta_name, meta_bytes)
            meta_sha = sha256_bytes(meta_bytes)
            member_sha_map[meta_name] = meta_sha

            sample["files"] = [
                {"path": clip_name, "sha256": clip_sha, "bytes": len(clip_bytes)},
                {"path": tracks_name, "sha256": tracks_sha, "bytes": len(tracks_bytes)},
                {"path": ann_name, "sha256": ann_sha, "bytes": len(ann_bytes)},
                {"path": meta_name, "sha256": meta_sha, "bytes": len(meta_bytes)},
            ]

            # 5. fresh audit per output
            audit_data = {
                "output_id": out_id,
                "behavior": behavior,
                "status": b.get("status"),
                "mouse_ids": m_ids,
                "participants": ann.get("participants"),
                "evidence_frames": b.get("evidence_frames", []),
                "original_evidence_frames": b.get("original_evidence_frames", b.get("evidence_frames", [])),
                "evidence_coordinate_basis": b.get("evidence_coordinate_basis", "clip_local"),
                "reason": b.get("reason", ""),
                "audited_by": MODEL,
                "is_human_confirmed": False,
                "supplemented_at": supplemented_at,
                "parent_audit": archive_bundle.audits.get(out_id),
            }
            audit_bytes = encode(audit_data).encode("utf-8")
            audit_name = f"audits/{out_id}.json"
            audit_sha = sha256_bytes(audit_bytes)
            dst_zf.writestr(audit_name, audit_bytes)
            member_sha_map[audit_name] = audit_sha
            if "audit_sha256" in sample:
                sample.setdefault("parent_audit_sha256", sample["audit_sha256"])
                sample["audit_sha256"] = audit_sha

        overlap_bytes = encode(overlap_audit).encode("utf-8")
        dst_zf.writestr("audits/clip-overlap.json", overlap_bytes)
        member_sha_map["audits/clip-overlap.json"] = sha256_bytes(overlap_bytes)

        costs_bytes = encode(cost_summary).encode("utf-8")
        dst_zf.writestr("costs.json", costs_bytes)
        member_sha_map["costs.json"] = sha256_bytes(costs_bytes)

        manifest["member_sha256"] = member_sha_map
        manifest_bytes = encode(manifest).encode("utf-8")
        dst_zf.writestr("manifest.json", manifest_bytes)

    return target_zip


def run_supplement_pipeline(
    run_id: str,
    output_dir: Path,
    authorize_live: bool = False,
) -> Dict[str, Any]:
    start_time = time.monotonic()
    ctx = load_run_archive_context(run_id)
    archive_bundle = ArchiveBundle(ctx["archive_path"])
    total_samples = len(archive_bundle.samples)

    if not authorize_live:
        return {
            "mode": "read_only_plan",
            "run_id": run_id,
            "archive_path": str(ctx["archive_path"]),
            "total_samples": total_samples,
            "video_uri": ctx["video_uri"],
            "message": "只读规划模式已执行。未进行云端调用。请附加 --authorize-live 参数以正式执行补齐任务。",
        }

    # Live execution: verify immutable ZIP SHA against receipt
    expected_zip_sha = ctx["receipt"].get("archive_sha256")
    if expected_zip_sha:
        actual_zip_sha = sha256_file(ctx["archive_path"])
        if actual_zip_sha != expected_zip_sha:
            raise DomainError(
                f"归档ZIP哈希与收据不匹配: 期望 {expected_zip_sha}, 实际 {actual_zip_sha}",
                "ARCHIVE_SHA_MISMATCH",
            )

    repair_uuid = str(uuid.uuid4())
    repair_folder = data_root() / "run_repairs" / repair_uuid
    repair_folder.mkdir(parents=True, exist_ok=True)

    settings = cloud_settings()
    profile = current_profile()
    pricing = pricing_snapshot(MODEL)

    auth_sha256 = digest({"repair_uuid": repair_uuid, "run_id": run_id, "timestamp": time.time()})
    input_hashes = ctx["snapshot"].get("plan", {}).get("input_hashes", {})
    session_snapshot = {
        "run_id": repair_uuid,
        "authorization_sha256": auth_sha256,
        "plan": {
            "sdk_protocol": JSON_TOOL_PROTOCOL,
            "input_hashes": input_hashes,
        },
    }

    prompt_lines = [
        f"Please ground participant mouse IDs for {total_samples} behavioral clips pre-extracted from the video.",
        "Context for each clip:",
    ]
    for s in archive_bundle.samples:
        oid = s["output_id"]
        beh = s["behavior"]
        meta = archive_bundle.metadatas.get(oid, {})
        clip_info = meta.get("clip", {})
        fps = float(clip_info.get("fps") or 30.0)
        w, h = clip_info.get("width", 1280), clip_info.get("height", 720)
        source_info = meta.get("source", {})
        sf = source_info.get("start_frame")
        ef = source_info.get("end_frame")
        if sf is None or ef is None:
            offsets = meta.get("provenance", {}).get("offsets", {}).get("source_clip_local_half_open", {})
            sf = offsets.get("start", s.get("crop", {}).get("start_frame", 0))
            ef = offsets.get("end", s.get("crop", {}).get("end_frame", 0))
        st = sf / fps
        et = ef / fps
        cand = meta.get("provenance", {}).get("analysis_provenance", {}).get("candidate", {})
        cand_desc = cand.get("visual_description") or cand.get("description") or ""
        prompt_lines.append(
            f"- output_id: {oid}, behavior: {beh}, source_frame_span: [{sf}, {ef}), time_span: [{st:.2f}s, {et:.2f}s], clip_dimensions: {w}x{h}, candidate_prior: {cand_desc}"
        )
    prompt_lines.append(
        "Instructions: Query clip tracks using read_clip_tracks in batches (e.g. positions [0.0, 0.5, 1.0]). "
        "Map visual targets to raw track_ids. Enforce participant counts. Output complete JSON bindings."
    )

    initial_contents = [
        {
            "role": "user",
            "parts": [
                {
                    "fileData": {
                        "fileUri": ctx["video_uri"],
                        "mimeType": "video/mp4",
                    },
                    "mediaProcessing": "AGENTIC",
                },
                {"text": "\n".join(prompt_lines)},
            ],
        }
    ]

    total_usage: Dict[str, int] = {}
    call_costs: List[float] = []

    try:
        with SdkInteractionProvider(settings, profile=profile) as provider:
            provider.configure_session(session_snapshot)
            provider.set_read_timeout(600)

            graph = build_research_graph(
                provider, archive_bundle, repair_folder, pricing, total_usage, call_costs
            )
            initial_state: AgentState = {
                "messages": initial_contents,
                "queried_evidence": {},
                "evidence_cache": {},
                "bindings": None,
                "latest_response_hash": None,
                "validation_errors": [],
                "overlap_audit": None,
                "finished": False,
                "turn_count": 0,
            }

            final_state = graph.invoke(initial_state, {"recursion_limit": 1000})
            bindings = final_state.get("bindings") or []
            queried_evidence = final_state.get("queried_evidence", {})
            latest_resp_hash = final_state.get("latest_response_hash")
            overlap_audit = final_state.get("overlap_audit")
    except Exception as exc:
        fail_result = {
            "repair_uuid": repair_uuid,
            "status": "failed",
            "error": str(exc),
            "elapsed_seconds": round(time.monotonic() - start_time, 2),
        }
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "result.json").write_text(encode(fail_result), encoding="utf-8")
        raise

    is_valid, validation_errors = validate_bindings_syntax_and_rules(
        bindings, archive_bundle, queried_evidence
    )
    if not is_valid:
        audit_report = {
            "status": "validation_failed",
            "errors": validation_errors,
            "bindings": bindings,
        }
        (repair_folder / "validation_failure.json").write_text(encode(audit_report), encoding="utf-8")
        raise DomainError(f"补充绑定验证失败: {validation_errors[:5]}", "BINDING_VALIDATION_FAILED")

    if not overlap_audit:
        overlap_audit = check_selections_overlap(bindings, archive_bundle)

    estimated_cost = round(sum(call_costs), 9) if call_costs else 0.0
    cost_summary = {
        "model": MODEL,
        "usage": total_usage,
        "estimated_usd": estimated_cost,
        "basis": "estimated_not_a_bill",
    }

    resolved_count = sum(1 for b in bindings if b.get("status") == "resolved")
    unresolved_count = len(bindings) - resolved_count
    elapsed = time.monotonic() - start_time

    if unresolved_count > 0 or not overlap_audit["fully_verifiable"]:
        status_code = "blocked_unresolved" if unresolved_count > 0 else "blocked_overlap_conflict"
        blocked_result = {
            "repair_uuid": repair_uuid,
            "archive_path": None,
            "total_candidates": total_samples,
            "resolved": resolved_count,
            "unresolved": unresolved_count,
            "elapsed_seconds": round(elapsed, 2),
            "cost_estimates": cost_summary,
            "overlap_status": overlap_audit["status"],
            "status": "blocked",
            "blocked_reason": status_code,
            "bindings": bindings,
            "overlap_audit": overlap_audit,
        }
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "result.json").write_text(encode(blocked_result), encoding="utf-8")
        return blocked_result

    target_zip = export_supplemented_archive(
        ctx["archive_path"],
        output_dir,
        bindings,
        archive_bundle,
        run_id,
        repair_uuid,
        overlap_audit,
        cost_summary,
        latest_resp_hash,
        queried_evidence,
    )

    result = {
        "repair_uuid": repair_uuid,
        "archive_path": str(target_zip),
        "total_candidates": total_samples,
        "resolved": resolved_count,
        "unresolved": unresolved_count,
        "elapsed_seconds": round(elapsed, 2),
        "cost_estimates": cost_summary,
        "overlap_status": overlap_audit["status"],
        "status": "complete",
    }
    (output_dir / "result.json").write_text(encode(result), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Supplement participant mouse IDs for existing exported runs"
    )
    parser.add_argument("--run-id", required=True, help="Analysis run ID")
    parser.add_argument("--output-dir", required=True, help="Output directory for supplemented archive")
    parser.add_argument("--authorize-live", action="store_true", help="Authorize cloud calls and exports")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    res = run_supplement_pipeline(args.run_id, out_dir, authorize_live=args.authorize_live)
    print(encode(res))


if __name__ == "__main__":
    main()
