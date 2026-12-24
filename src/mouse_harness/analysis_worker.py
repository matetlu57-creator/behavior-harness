"""One durable conversation-analysis worker; each paid dispatch is recorded before network I/O."""

import copy
import hashlib
import json
import math
import os
import time
import threading
import sqlite3
from pathlib import Path

from .candidate_contract import build_payload, validate_response
from .candidate_provider import MAX_OUTPUT_TOKENS, VertexCandidateProvider, reserve_estimate, usage_cost
from .clip_export import build_bundle, write_bundle_archive
from .config import data_root
from .conversation_store import add_message, unresolved_scope
from .conversation_recovery import write_receipt, has_receipts
from .domain import DomainError
from .execution_policy import call_limit_reached
from .gcs_transport import TransportError
from .media_tools import inspect_video, resolve_media_tools, run_media_command
from .store import audit, connect, encode, initialize, now, uid
from .provider_profile import profile_for_plan


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def update_run(run_id, *, state=None, reserved=None, cost="unchanged", **changes):
    with connect() as db:
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        record = json.loads(row["record"])
        record.update(changes)
        db.execute(
            "UPDATE analysis_runs SET state=?,record=?,reserved_usd=?,cost_usd=?,updated_at=? WHERE id=?",
            (
                state or row["state"],
                encode(record),
                row["reserved_usd"] if reserved is None else reserved,
                row["cost_usd"] if cost == "unchanged" else cost,
                now(),
                run_id,
            ),
        )


def _call_table(table):
    if table not in {"analysis_attempts", "harness_calls"}:
        raise ValueError("unknown call ledger")
    return table


def update_attempt(attempt_id, state, *, table="analysis_attempts", **changes):
    table = _call_table(table)
    with connect() as db:
        row = db.execute(f"SELECT record FROM {table} WHERE id=?", (attempt_id,)).fetchone()
        record = json.loads(row[0])
        record.update(changes)
        db.execute(
            f"UPDATE {table} SET state=?,record=?,updated_at=? WHERE id=?",
            (state, encode(record), now(), attempt_id),
        )


def cancelled(run_id):
    with connect() as db:
        return bool(
            db.execute("SELECT cancel_requested FROM analysis_runs WHERE id=?", (run_id,)).fetchone()[0]
        )


def _reserve(run_id, attempt_id, amount, *, table="analysis_attempts"):
    from .stream_recovery import authorization_for_call

    table = _call_table(table)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        budget = json.loads(row["snapshot"])["budget_usd"]
        attempt = db.execute(f"SELECT * FROM {table} WHERE id=?", (attempt_id,)).fetchone()
        from .agent_faults import authorized_diagnostic

        diagnostic = authorized_diagnostic(db, row, attempt) if table == "harness_calls" else False
        recovery = authorization_for_call(db, row, attempt) if table == "harness_calls" else None
        if row["cancel_requested"]:
            raise DomainError("已停止后续模型派发。", "RUN_CANCELLED")
        if recovery and unresolved_scope(
            db,
            json.loads(row["snapshot"])["plan"],
            chunk=json.loads(attempt["record"])["chunk"],
            approved_calls=(recovery["target_unknown"],),
        ):
            raise DomainError("还有未单独授权的重叠未知请求。", "RUN_UNKNOWN_SCOPE")
        known_cost = row["cost_usd"]
        from .agent_repair import accepted_terminal_failures

        if known_cost is None and (diagnostic or accepted_terminal_failures(db, row)):
            known_cost = db.execute(
                "SELECT COALESCE(SUM(cost_usd),0) FROM (SELECT cost_usd FROM harness_calls WHERE run_id=? "
                "UNION ALL SELECT cost_usd FROM analysis_attempts WHERE run_id=?)",
                (run_id, run_id),
            ).fetchone()[0]
        if (known_cost is None and not (recovery and budget is None)) or (
            budget is not None and known_cost + row["reserved_usd"] + amount > budget + 1e-10
        ):
            raise DomainError(
                f"剩余模型估算预算不足，本块需预留 ${amount:.4f}；未派发生成请求。", "RUN_BUDGET_PAUSED"
            )
        db.execute(
            "UPDATE analysis_runs SET reserved_usd=reserved_usd+?,updated_at=? WHERE id=?",
            (amount, now(), run_id),
        )
        db.execute(
            f"UPDATE {table} SET reserved_usd=?,state='reserved',updated_at=? WHERE id=?",
            (amount, now(), attempt_id),
        )


def _settle(run_id, attempt_id, amount, *, table="analysis_attempts"):
    table = _call_table(table)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            f"SELECT reserved_usd,record,cost_usd FROM {table} WHERE id=?", (attempt_id,)
        ).fetchone()
        detail = json.loads(row["record"])
        if detail.get("usage_settled"):
            if amount != row["cost_usd"]:
                raise DomainError("已结算调用的费用不能静默改变。", "USAGE_SETTLEMENT_CONFLICT")
            return
        if amount is None:
            db.execute("UPDATE analysis_runs SET cost_usd=NULL,updated_at=? WHERE id=?", (now(), run_id))
        else:
            db.execute(
                "UPDATE analysis_runs SET reserved_usd=MAX(0,reserved_usd-?),updated_at=? WHERE id=?",
                (row[0], now(), run_id),
            )
            db.execute(
                f"UPDATE {table} SET reserved_usd=0,cost_usd=?,updated_at=? WHERE id=?",
                (amount, now(), attempt_id),
            )
            calls = list(
                db.execute(
                    "SELECT state,cost_usd,record FROM analysis_attempts WHERE run_id=? UNION ALL SELECT state,cost_usd,record FROM harness_calls WHERE run_id=?",
                    (run_id, run_id),
                )
            )
            unknown = any(
                json.loads(item["record"]).get("billing_conflict")
                or (
                    item["cost_usd"] is None
                    and (
                        item["state"] == "generation_dispatched"
                        or json.loads(item["record"]).get("dispatch_started")
                    )
                )
                for item in calls
            )
            # A later known response cannot settle an earlier unknown request.
            db.execute(
                "UPDATE analysis_runs SET cost_usd=? WHERE id=?",
                (None if unknown else sum(item["cost_usd"] or 0 for item in calls), run_id),
            )
        detail["usage_settled"] = amount is not None
        db.execute(f"UPDATE {table} SET record=? WHERE id=?", (encode(detail), attempt_id))


def mark_upload(run_id, attempt_id, uri, evidence_hash, *, table="analysis_attempts"):
    table = _call_table(table)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT cancel_requested FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        if row[0]:
            raise DomainError("已停止，尚未派发证据视频上传。", "RUN_CANCELLED")
        detail = json.loads(db.execute(f"SELECT record FROM {table} WHERE id=?", (attempt_id,)).fetchone()[0])
        detail.update(file_uri=uri, evidence_sha256=evidence_hash, upload_dispatch_started=True)
        db.execute(
            f"UPDATE {table} SET state='upload_dispatched',record=?,updated_at=? WHERE id=?",
            (encode(detail), now(), attempt_id),
        )


def mark_generation(
    run_id, attempt_id, request_hash, counted_tokens, calls, phase, *, table="analysis_attempts"
):
    from .stream_recovery import authorization_for_call

    table = _call_table(table)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        attempt = db.execute(f"SELECT * FROM {table} WHERE id=?", (attempt_id,)).fetchone()
        plan = json.loads(run["snapshot"])["plan"]
        from .agent_faults import authorized_diagnostic

        diagnostic = authorized_diagnostic(db, run, attempt) if table == "harness_calls" else False
        recovery = authorization_for_call(db, run, attempt) if table == "harness_calls" else None
        limit_reached = table == "harness_calls" and call_limit_reached(
            plan,
            calls - 1,
            db.execute(
                "SELECT COUNT(*) FROM harness_calls WHERE run_id=? AND chunk_no=? AND json_extract(record,'$.dispatch_started')=1",
                (run_id, attempt["chunk_no"]),
            ).fetchone()[0],
        )
        conflict = (
            False
            if diagnostic
            else unresolved_scope(
                db,
                plan,
                chunk=json.loads(attempt["record"])["chunk"],
                exclude_run=None if recovery else run_id,
                approved_calls=(recovery["target_unknown"],) if recovery else (),
            )
        )
        if run["cancel_requested"] or conflict or limit_reached:
            db.execute(
                "UPDATE analysis_runs SET reserved_usd=MAX(0,reserved_usd-?) WHERE id=?",
                (attempt["reserved_usd"], run_id),
            )
            db.execute(
                f"UPDATE {table} SET reserved_usd=0,state='cancelled_before_dispatch' WHERE id=?",
                (attempt_id,),
            )
            # Commit the known, undispatched reservation release before reporting cancellation.
            cancelled_before_dispatch = True
        else:
            detail = json.loads(attempt["record"])
            detail.update(
                request_sha256=request_hash,
                counted_input_tokens=counted_tokens,
                dispatch_started=True,
                usage_settled=False,
            )
            db.execute(
                f"UPDATE {table} SET state='generation_dispatched',record=?,updated_at=? WHERE id=?",
                (encode(detail), now(), attempt_id),
            )
            detail = json.loads(run["record"])
            detail.update(provider_calls=calls, actual_cloud_calls=calls, phase_label=phase)
            db.execute(
                "UPDATE analysis_runs SET state='analyzing',record=?,updated_at=? WHERE id=?",
                (encode(detail), now(), run_id),
            )
            cancelled_before_dispatch = False
    if cancelled_before_dispatch:
        if limit_reached:
            raise DomainError("已达到计划的模型调用上限，未派发。", "RUN_CALL_LIMIT")
        if conflict:
            raise DomainError("相同素材范围的原请求仍有未知结果，当前运行没有新增派发。", "RUN_UNKNOWN_SCOPE")
        raise DomainError("已停止，未派发当前生成请求。", "RUN_CANCELLED")


def _ass_time(seconds):
    # A label boundary must never occur after its source frame's presentation time.
    # With <=100 FPS, downward centisecond quantization gives each frame one label.
    ticks = max(0, math.floor(seconds * 100 + 1e-7))
    return f"{ticks // 360000}:{ticks // 6000 % 60:02}:{ticks // 100 % 60:02}.{ticks % 100:02}"


def prepare_evidence(snapshot, chunk, attempt_id, *, source_media_cache=None):
    run_id = snapshot["run_id"]
    root = data_root() / "analysis_evidence" / run_id / attempt_id
    root.mkdir(parents=True, exist_ok=False)
    whole = snapshot.get("plan", {}).get("evidence_mode") == "whole_video_v1"
    if whole:
        from .clip_export import _verify_inputs, _read_tracks, _pose_metadata, _check_media_mapping
        from .media_tools import SOURCE_VALIDATION_TIMEOUT_SECONDS

        report = snapshot["input_report"]
        paths, _, source_metadata = _verify_inputs(report)
        tools = resolve_media_tools()
        clip = inspect_video(
            paths["video"], tools["ffprobe"], timeout_seconds=SOURCE_VALIDATION_TIMEOUT_SECONDS
        )
        if chunk["start_frame"] != 0 or chunk["end_frame"] != clip["frame_count"]:
            raise DomainError(
                "整视频模式必须明确选择全部源帧，不能扩大局部授权。", "WHOLE_VIDEO_SCOPE_INVALID"
            )
        _check_media_mapping(report, source_metadata, clip, clip["frame_count"])
        yolo = report["track_format"] == "yolo_pose"
        tracks, _, _ = _read_tracks(
            paths["tracks.json"], 0, clip["frame_count"], clip["fps"], clip["frame_count"], yolo
        )
        pose = _pose_metadata(source_metadata, yolo)
        source_video = paths["video"]
    else:
        bundle = build_bundle(
            snapshot["input_report"],
            chunk["start_frame"],
            chunk["end_frame"],
            "Evidence",
            [],
            root / "source",
            source_media_cache=source_media_cache,
        )
        tracks = json.loads((Path(bundle["path"]) / "tracks.json").read_text(encoding="utf-8"))
        metadata = json.loads((Path(bundle["path"]) / "metadata.json").read_text(encoding="utf-8"))
        clip, pose = metadata["clip"], metadata["pose"]
        source_video = Path(bundle["path"]) / "clip.mp4"
    fps, width, height = clip["fps"], clip["width"], clip["height"]
    if whole and snapshot["plan"].get("evidence_style") == "original_pixels":
        video = root / "evidence.mp4"
        run_media_command(
            [
                tools["ffmpeg"],
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-copyts",
                "-i",
                source_video,
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-an",
                "-map_metadata",
                "-1",
                "-movflags",
                "+faststart",
                "-n",
                video,
            ],
            timeout_seconds=600,
        )
        decoded = inspect_video(video, tools["ffprobe"], timeout_seconds=600)
        if (
            decoded["frame_count"] != len(tracks)
            or not math.isclose(decoded["fps"], fps, rel_tol=1e-6)
            or decoded["audio_streams"]
        ):
            raise DomainError("原始画面去音后的帧映射或音轨核验失败。", "EVIDENCE_MAPPING_INVALID")
        return video, tracks, pose
    if fps > 100:
        raise DomainError(
            "当前逐帧视觉 ID 证据支持帧率不超过 100 FPS；未上传或调用模型。", "EVIDENCE_FPS_UNSUPPORTED"
        )
    font = max(16, round(height / 30))
    lines = [
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\n",
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Arial,{font},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1",
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for frame in tracks:
        begin, end = _ass_time(frame["frame"] / fps), _ass_time((frame["frame"] + 1) / fps)
        caption = f"{{\\an7\\pos(8,8)}}t={frame['frame'] / fps:.3f}s frame={chunk['start_frame'] + frame['frame']} visual_ID_unverified"
        lines.append(f"Dialogue: 0,{begin},{end},Default,,0,0,0,,{caption}")
        for detection in frame["detections"]:
            identifier = detection.get("track_id")
            if identifier is None:
                continue
            x, y = detection["box"][:2]
            x, y = max(0, min(width - font * 3, round(x))), max(font + 10, min(height - font, round(y)))
            lines.append(
                f"Dialogue: 1,{begin},{end},Default,,0,0,0,,{{\\an7\\pos({x},{y})\\c&H00FFFF&}}ID {identifier}"
            )
    (root / "overlay.ass").write_text("\n".join(lines), encoding="utf-8")
    tools = resolve_media_tools()
    video = root / "evidence.mp4"
    run_media_command(
        [
            tools["ffmpeg"],
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            source_video,
            "-vf",
            "ass=overlay.ass",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-movflags",
            "+faststart",
            "-n",
            video,
        ],
        cwd=root,
        timeout_seconds=600 if whole else 180,
    )
    decoded = inspect_video(video, tools["ffprobe"], timeout_seconds=600 if whole else 180)
    if decoded["frame_count"] != len(tracks) or not math.isclose(decoded["fps"], fps, rel_tol=1e-6):
        raise DomainError("证据视频叠层后的帧映射核验失败。", "EVIDENCE_MAPPING_INVALID")
    return video, tracks, pose


def _merge_candidates(items):
    result = []
    for item in sorted(items, key=lambda c: (c["behavior_id"], c["start_frame"], c["end_frame"])):
        if item.get("identity_revision") or "crop_start_frame" in item:
            # Each refined crop was checked against its own candidate. Combining
            # those events would invalidate the independently checked crop bounds.
            result.append(copy.deepcopy(item))
            continue
        match = next(
            (
                old
                for old in reversed(result)
                if old["participants_complete"]
                and item["participants_complete"]
                and item["visual_track_ids"]
                and old["behavior_id"] == item["behavior_id"]
                and set(old["visual_track_ids"]) == set(item["visual_track_ids"])
                and old.get("identity_revision") == item.get("identity_revision")
                and old["start_frame"] < item["end_frame"]
                and item["start_frame"] < old["end_frame"]
            ),
            None,
        )
        if match:
            if item["start_seconds"] < match["start_seconds"]:
                match["start_seconds"], match["onset_uncertainty"] = (
                    item["start_seconds"],
                    item["onset_uncertainty"],
                )
            if item["end_seconds"] > match["end_seconds"]:
                match["end_seconds"], match["offset_uncertainty"] = (
                    item["end_seconds"],
                    item["offset_uncertainty"],
                )
            match["start_frame"] = min(match["start_frame"], item["start_frame"])
            match["end_frame"] = max(match["end_frame"], item["end_frame"])
            match["confidence"] = min(
                (match["confidence"], item["confidence"]), key={"low": 0, "medium": 1, "high": 2}.get
            )
            match["sources"].extend(item["sources"])
        else:
            result.append(copy.deepcopy(item))
    return result


def publish_candidates(snapshot, candidates, *, source_media_cache=None):
    plan, run_id, conversation_id = snapshot["plan"], snapshot["run_id"], snapshot["conversation_id"]
    from dataclasses import asdict
    from .clip_overlap import POLICY, ClipSelection, inspect_selections, require_nonoverlap, stored_selections
    from .dataset_outputs import LABELS
    from .conversation_store import source_video_hash

    behaviors = {item["content"]["behavior_id"]: item for item in plan["behaviors"]}
    output = data_root() / "conversation_exports" / run_id
    output.mkdir(parents=True, exist_ok=True)
    policy = plan.get("clip_overlap_policy") == POLICY
    source_scoped = plan.get("delivery_policy") == "gemini_tools_archive_v1"
    jobs = []
    from . import participant_grounding

    if participant_grounding.enabled(plan):
        # Central verification against original tracks and tool receipts before writing bundle
        tracks_file = next(f["path"] for f in snapshot["input_report"]["files"] if f["name"] == "tracks.json")
        from .clip_export import _read_tracks

        report = snapshot["input_report"]
        full_tracks, _, _ = _read_tracks(
            Path(tracks_file),
            0,
            report["frame_count"],
            plan["fps"],
            report["frame_count"],
            report.get("track_format") == "yolo_pose",
        )
        for cand in candidates:
            b_def = behaviors[cand["behavior_id"]]["content"]
            participant_grounding.verify_participant_grounding(
                cand,
                b_def,
                full_tracks,
                plan["fps"],
                run_id=run_id,
                require_tool_query=plan.get("json_access") == "gemini_tools_v1",
            )

    for event in candidates if policy else _merge_candidates(candidates):
        if cancelled(run_id):
            break
        item = behaviors[event["behavior_id"]]
        content = item["content"]
        before = content.get("context_before_s") or 0
        after = content.get("context_after_s") or 0
        minimum = content.get("clip_duration_s")
        if "crop_start_frame" in event:
            start, end = event["crop_start_frame"], event["crop_end_frame"]
        elif minimum:
            extra = max(0, math.ceil(minimum * plan["fps"]) - (event["end_frame"] - event["start_frame"]))
            start, end = event["start_frame"] - extra // 2, event["end_frame"] + extra - extra // 2
            if start < plan["start_frame"]:
                end += plan["start_frame"] - start
                start = plan["start_frame"]
            if end > plan["end_frame"]:
                start -= end - plan["end_frame"]
                end = plan["end_frame"]
            start = max(plan["start_frame"], start)
        else:
            start = max(plan["start_frame"], event["start_frame"] - round(before * plan["fps"]))
            end = min(plan["end_frame"], event["end_frame"] + round(after * plan["fps"]))
        candidate_id = event.get("candidate_id") or uid()
        if source_scoped and not plan["start_frame"] <= start < end <= plan["end_frame"]:
            raise DomainError("裁剪范围超出当前已授权视频范围。", "EXPORT_SCOPE_INVALID")
        part_frames = end - start if source_scoped else 3000
        parts = math.ceil((end - start) / part_frames)
        for part_no, part_start in enumerate(range(start, end, part_frames)):
            part_end = min(end, part_start + part_frames)
            event_start, event_end = max(part_start, event["start_frame"]), min(part_end, event["end_frame"])
            if event_end <= event_start:
                continue
            with connect() as db:
                existing = db.execute(
                    "SELECT 1 FROM conversation_artifacts WHERE run_id=? AND json_extract(summary,'$.candidate_id')=? AND json_extract(summary,'$.start_seconds')=? AND json_extract(summary,'$.end_seconds')=?",
                    (run_id, candidate_id, part_start / plan["fps"], part_end / plan["fps"]),
                ).fetchone()
            if existing:
                continue
            jobs.append(
                {
                    "event": event,
                    "item": item,
                    "candidate_id": candidate_id,
                    "part_start": part_start,
                    "part_end": part_end,
                    "event_start": event_start,
                    "event_end": event_end,
                    "part_no": part_no,
                    "parts": parts,
                }
            )
    existing_selections = stored_selections(snapshot) if policy else []
    if policy:
        for job in jobs:
            event = job["event"]
            job["selection"] = ClipSelection(
                f"{job['candidate_id']}:{job['part_no']}",
                source_video_hash(plan),
                LABELS.get(event["behavior_id"], event["behavior_id"]),
                tuple(sorted(event["visual_track_ids"])),
                job["part_start"],
                job["part_end"],
                event["participants_complete"],
            )
        report = inspect_selections(existing_selections + [j["selection"] for j in jobs])
        update_run(run_id, clip_overlap_audit=report)
        require_nonoverlap(report)
    for job in jobs:
        event, item = job["event"], job["item"]
        content = item["content"]
        candidate_id, part_start, part_end, event_start, event_end, part_no, parts = (
            job[k]
            for k in (
                "candidate_id",
                "part_start",
                "part_end",
                "event_start",
                "event_end",
                "part_no",
                "parts",
            )
        )
        identifier = uid()
        origin = {
            "run_id": run_id,
            "candidate_id": candidate_id,
            "provider": "offline_fixture" if snapshot["execution_mode"] == "offline_fixture" else "vertex_ai",
            "model": "deterministic_protocol_fixture"
            if snapshot["execution_mode"] == "offline_fixture"
            else snapshot.get("provider_profile", plan.get("provider_profile", {})).get(
                "model", "gemini-3.8-flash"
            ),
            "request_sha256": event["sources"][0]["request_sha256"],
            "response_sha256": event["sources"][0]["response_sha256"],
            "evidence_id": event["sources"][0]["evidence_id"],
            "input_event_frame_range": {"start": event_start, "end": event_end},
            "participants_complete": event["participants_complete"],
            "candidate": {
                **event,
                "part": part_no + 1,
                "parts": parts,
                **(
                    {"grounding_policy": plan.get("participant_grounding_policy")}
                    if plan.get("participant_grounding_policy")
                    else {}
                ),
            },
            "execution_mode": snapshot["execution_mode"],
        }
        frozen = {
            "kind": "conversation_behavior",
            "entity_id": event["behavior_id"],
            "version": None,
            "base_behavior_version": item.get("version"),
            "plan_id": plan["id"],
            "content": content,
        }
        bundle = build_bundle(
            snapshot["input_report"],
            part_start,
            part_end,
            event["behavior_id"],
            [],
            output,
            participant_track_ids=event["visual_track_ids"],
            behavior_snapshot=frozen,
            analysis_candidate=origin,
            identity_binding=event.get("identity_binding"),
            source_media_cache=source_media_cache,
            source_scoped_export=source_scoped,
        )
        if policy:
            if (bundle["start_frame"], bundle["end_frame"]) != (part_start, part_end):
                raise DomainError("实际裁剪范围与已核验的区间不同，未登记产物。", "CROP_SELECTION_CHANGED")
            require_nonoverlap(inspect_selections(existing_selections + [job["selection"]]))
            existing_selections.append(job["selection"])
        archive = output / f"{identifier}.zip"
        archive_sha = write_bundle_archive(archive, bundle["files"])
        video = Path(bundle["path"]) / "clip.mp4"
        summary = {
            "id": identifier,
            "candidate_id": candidate_id,
            "behavior_id": event["behavior_id"],
            "behavior_name": content["display_name"],
            "start_seconds": part_start / plan["fps"],
            "end_seconds": part_end / plan["fps"],
            "duration_seconds": (part_end - part_start) / plan["fps"],
            "status": bundle["status"],
            "summary": event["visible_evidence_summary"],
            "preview_url": f"/conversations/{conversation_id}/artifacts/{identifier}/video",
            "download_url": f"/conversations/{conversation_id}/artifacts/{identifier}/download",
            "execution_mode": snapshot["execution_mode"],
            **({"clip_selection": asdict(job["selection"])} if policy else {}),
            "files": [{key: entry[key] for key in ("name", "bytes", "sha256")} for entry in bundle["files"]],
        }
        record = {
            "id": identifier,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "archive_path": str(archive),
            "archive_sha256": archive_sha,
            "video_path": str(video),
            "video_sha256": sha(video),
            "summary": summary,
            "created_at": now(),
        }
        # A complete immutable bundle survives an index failure. Recovery never calls a model.
        write_receipt(output / f"{identifier}.receipt.json", record)
        with connect() as db:
            db.execute(
                "INSERT INTO conversation_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    conversation_id,
                    run_id,
                    record["archive_path"],
                    record["archive_sha256"],
                    str(video),
                    record["video_sha256"],
                    encode(summary),
                    record["created_at"],
                ),
            )
            audit(
                db,
                "publish_conversation_candidate",
                identifier,
                {
                    "run_id": run_id,
                    "candidate_id": candidate_id,
                    "execution_mode": snapshot["execution_mode"],
                },
            )


def _handle_persisted_framework_failure(run_id: str, stage: str = "framework_execution") -> None:
    try:
        with connect() as db:
            row = db.execute("SELECT state, record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                return
            state = row["state"]
            if state != "failed":
                return
            rec = json.loads(row["record"]) if row["record"] else {}
            err_type = rec.get("error_type") or "UnhandledFrameworkError"
            err_msg = rec.get("error_message") or ""

            EXCLUDED_RUN_ERRORS = {
                "RUN_CANCELLED",
                "RUN_UNKNOWN_SCOPE",
                "USAGE_UNKNOWN",
                "RUN_BUDGET_PAUSED",
                "RUN_CALL_LIMIT",
                "REQUIRES_REVIEW",
                "OUTPUT_REVIEW_REQUIRED",
                "AGENT_CONFIRM_REQUIRED",
                "INDEPENDENT_RETEST_CONFIRM_REQUIRED",
                "PROGRESS_RECOVERY_BLOCKED",
                "STREAM_RECOVERY_INVALID",
                "target_clip_count_not_met",
            }
            if err_type in EXCLUDED_RUN_ERRORS:
                return
            if any(
                kw in err_msg for kw in ("人审", "取消", "数量目标未达标", "未知", "预算", "范围尚未确认")
            ):
                return

            from .engineering_tickets import create_ticket

            tb = rec.get("traceback") or f'File "analysis_runs", line 1, in {run_id}\n{err_type}: {err_msg}'
            create_ticket(
                error_type=err_type,
                error_message=err_msg,
                raw_traceback=tb,
                source_context={
                    "component": "analysis_worker",
                    "run_id": run_id,
                    "stage": stage,
                },
            )
    except Exception:
        pass


def process_one(provider_factory=None):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        active = db.execute(
            "SELECT id FROM analysis_runs WHERE state NOT IN ('queued','completed','budget_paused','outcome_unknown','failed','cancelled','interrupted','blocked_unknown_scope','awaiting_confirmation','awaiting_batch') LIMIT 1"
        ).fetchone()
        if active:
            return False
        row = db.execute(
            "SELECT * FROM analysis_runs WHERE state='queued' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            return False
        run_id, conversation_id = row["id"], row["conversation_id"]
        snapshot = json.loads(row["snapshot"])
        snapshot.update(
            run_id=run_id,
            conversation_id=conversation_id,
            execution_mode=snapshot.get("execution_mode", "vertex_ai"),
        )
        from .graph_definition import SUPPORTED_VERSIONS

        is_offline_graph = snapshot.get("analysis_contract") in SUPPORTED_VERSIONS
        from .behavior_test import VERSION as REAL_TEST_VERSION

        is_real_test = snapshot.get("analysis_contract") == REAL_TEST_VERSION
        from .config import legacy_cloud_allowed

        if (
            not is_offline_graph
            and not is_real_test
            and provider_factory is None
            and not legacy_cloud_allowed()
        ):
            record = json.loads(row["record"])
            record.update(
                phase_label="旧云端任务暂停，本轮仅允许LangGraph离线验收",
                error_message="未创建供应商、上传或发送请求。",
            )
            db.execute(
                "UPDATE analysis_runs SET state='interrupted',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
            return True
        conflict = None if is_offline_graph else unresolved_scope(db, snapshot["plan"], exclude_run=run_id)
        if conflict:
            record = json.loads(row["record"])
            record.update(
                phase_label="原同范围请求仍未知，未新增派发",
                error_message="请先核对原运行 " + conflict,
                blocked_by_run_id=conflict,
            )
            db.execute(
                "UPDATE analysis_runs SET state='blocked_unknown_scope',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), run_id),
            )
            add_message(
                db,
                conversation_id,
                "assistant",
                "原同范围请求尚未核对，当前运行未上传或派发新请求。",
                metadata={"run_id": run_id, "blocked_by_run_id": conflict},
            )
            return True
        db.execute("UPDATE analysis_runs SET state='validating',updated_at=? WHERE id=?", (now(), run_id))
    if is_offline_graph:
        from .graph_runtime import drive

        res = drive(run_id, provider=provider_factory() if provider_factory else None)
        _handle_persisted_framework_failure(run_id, stage="graph_runtime_execution")
        return res
    if is_real_test:
        if snapshot["plan"].get("agent_runtime") == "google_sdk_interactions_v1":
            from .autonomous_agent import execute

            res = execute(run_id, provider_factory=provider_factory)
            _handle_persisted_framework_failure(run_id, stage="autonomous_agent_execution")
            return res
        from .behavior_test import drive_test

        # The queue can resume a submitted local output review, never open a cloud provider.
        res = drive_test(run_id)
        _handle_persisted_framework_failure(run_id, stage="behavior_test_execution")
        return res
    if snapshot["plan"].get("workflow", {}).get("version") == "identity_first_v1":
        from .harness_runtime import process_identity

        res = process_identity(snapshot, provider_factory=provider_factory)
        _handle_persisted_framework_failure(run_id, stage="identity_execution")
        return res
    candidates, covered, calls = [], 0.0, 0
    source_media_cache = {}
    final_state, error_message = "completed", None
    current_attempt, dispatched = None, False
    try:
        plan = snapshot["plan"]
        minimum = MAX_OUTPUT_TOKENS * snapshot["pricing"]["output_per_million_usd"] / 1_000_000 * 1.2
        if snapshot["budget_usd"] < minimum:
            raise DomainError(
                f"本轮预算不足以预留单次输出，至少需要 ${minimum:.4f}；未上传、未调用模型。",
                "RUN_BUDGET_PAUSED",
            )
        factory = provider_factory or VertexCandidateProvider
        profile = profile_for_plan(plan)
        with factory(snapshot["cloud_settings"], profile=profile) as provider:
            snapshot["execution_mode"] = provider.mode
            update_run(run_id, execution_mode=provider.mode, executed_provider_profile=profile)
            for chunk in plan["chunks"]:
                if cancelled(run_id):
                    raise DomainError("已停止后续分析步骤。", "RUN_CANCELLED")
                current_attempt, dispatched = uid(), False
                with connect() as db:
                    stamp = now()
                    db.execute(
                        "INSERT INTO analysis_attempts VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            current_attempt,
                            run_id,
                            chunk["index"],
                            "preparing",
                            encode({"chunk": chunk}),
                            0,
                            None,
                            stamp,
                            stamp,
                        ),
                    )
                update_run(
                    run_id,
                    state="preparing",
                    phase_label=f"准备证据块 {chunk['index'] + 1}/{plan['chunk_count']}，核验源视频与轨迹",
                )
                video, tracks, pose_metadata = prepare_evidence(
                    snapshot, chunk, current_attempt, source_media_cache=source_media_cache
                )
                evidence_id = "evidence-" + current_attempt
                expected_uri = f"gs://{snapshot['cloud_settings']['bucket_name']}/conversation-analysis/{run_id}/{current_attempt}.mp4"
                payload = build_payload(
                    plan, chunk, expected_uri, evidence_id, tracks, pose_metadata=pose_metadata
                )
                request_hash = hashlib.sha256(encode(payload).encode()).hexdigest()
                with (video.parent / "provider-request.json").open("x", encoding="utf-8") as file:
                    file.write(encode(payload))
                if cancelled(run_id):
                    raise DomainError("已停止，未上传当前证据块。", "RUN_CANCELLED")
                update_run(
                    run_id,
                    state="uploading",
                    phase_label=f"上传已授权证据块 {chunk['index'] + 1}/{plan['chunk_count']}",
                )

                def before_upload(uri, current_attempt=current_attempt, video=video):
                    mark_upload(run_id, current_attempt, uri, sha(video))

                uri = provider.upload(video, run_id, current_attempt, before_upload)
                update_attempt(current_attempt, "uploaded", file_uri=uri, upload_verified=True)
                if uri != expected_uri:
                    raise DomainError("云端返回的证据 URI 与授权对象不一致。", "UPLOAD_BINDING_INVALID")
                if cancelled(run_id):
                    raise DomainError("已停止，当前视频已上传但尚未派发生成。", "RUN_CANCELLED")
                count = provider.count(
                    payload,
                    baseline_fps=plan.get("preflight_sampling_fps") or plan.get("sampling_fps") or 8.0,
                )
                update_attempt(
                    current_attempt,
                    "token_counted",
                    counted_input_tokens=count,
                    request_sha256=request_hash,
                    token_preflight=getattr(provider, "preflight_receipt", None),
                )
                reservation = reserve_estimate(count, snapshot["pricing"])
                _reserve(run_id, current_attempt, reservation)
                calls += 1
                mark_generation(
                    run_id,
                    current_attempt,
                    request_hash,
                    count,
                    calls,
                    f"模型分析证据块 {chunk['index'] + 1}/{plan['chunk_count']}；等待响应，不重复派发",
                )
                dispatched = True
                body = provider.generate(payload)
                response_path = video.parent / "provider-response.json"
                with response_path.open("x", encoding="utf-8") as file:
                    file.write(encode(body))
                response_hash = hashlib.sha256(encode(body).encode()).hexdigest()
                context_receipt = {
                    "api_profile": profile,
                    "evidence_id": evidence_id,
                    "source_video_sha256": plan.get("source_video_sha256"),
                    "request_sha256": request_hash,
                    "response_sha256": response_hash,
                    "response_file": response_path.name,
                    "storage": "complete_response_including_opaque_video_steps",
                    "automatic_replay_to_other_scopes": False,
                    "multi_turn_continuation_implemented": False,
                }
                context_path = video.parent / "video-context.json"
                with context_path.open("x", encoding="utf-8") as file:
                    file.write(encode(context_receipt))
                update_attempt(
                    current_attempt,
                    "response_saved",
                    video_context_receipt_sha256=sha(context_path),
                    video_context_policy="preserved_scoped_no_automatic_replay",
                )
                amount = usage_cost(body, snapshot["pricing"])
                _settle(run_id, current_attempt, amount)
                dispatched = False
                choices = body.get("candidates")
                finish_reason = (
                    choices[0].get("finishReason")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict)
                    else None
                )
                update_attempt(
                    current_attempt,
                    "responded",
                    response_sha256=response_hash,
                    usage=body.get("usageMetadata"),
                    generation_finish_reason=finish_reason,
                )
                events, coverage = validate_response(body, plan, chunk, evidence_id, tracks)
                source = {
                    "evidence_id": evidence_id,
                    "request_sha256": request_hash,
                    "response_sha256": response_hash,
                    "chunk": chunk,
                    "provider_profile": profile,
                    "video_context_receipt_sha256": sha(context_path),
                }
                for event in events:
                    event["sources"] = [{**source, "local_candidate": event.pop("local_observation")}]
                candidates.extend(events)
                covered += (chunk["core_end"] - chunk["core_start"]) / plan["fps"]
                update_attempt(current_attempt, "validated", candidates=events, coverage=coverage)
                update_run(
                    run_id,
                    coverage_seconds=covered,
                    candidate_count=len(candidates),
                    phase_label=f"已分析 {covered:.2f} 秒，正在整理候选",
                )
                if amount is None:
                    raise DomainError(
                        "模型已返回，但缺少完整 usage；保留费用预留并停止后续派发。", "USAGE_UNKNOWN"
                    )
                if amount > reservation + 1e-9:
                    raise DomainError(
                        "实际 token 费用估算超过本块预留，停止后续派发，保留已有结果。", "RUN_BUDGET_PAUSED"
                    )
    except DomainError as exc:
        error_message = exc.message
        final_state = {
            "RUN_CANCELLED": "cancelled",
            "RUN_BUDGET_PAUSED": "budget_paused",
            "USAGE_UNKNOWN": "outcome_unknown",
            "RUN_UNKNOWN_SCOPE": "blocked_unknown_scope",
        }.get(exc.code, "failed")
    except TransportError as exc:
        known_http_failure = (
            dispatched
            and exc.state == "http_error_no_retry"
            and exc.http_status in {400, 401, 403, 404, 405, 413, 415, 422, 429}
        )
        if known_http_failure:
            # Explicit validation/auth/quota rejection did not accept a generation.
            # This is an app estimate; only the Cloud bill confirms actual charges.
            _settle(run_id, current_attempt, 0.0)
            update_attempt(
                current_attempt,
                "failed_http_response",
                generation_http_status=exc.http_status,
                billing_basis="known_http_rejection_estimate_zero_cloud_bill_unverified",
                pricing_source=snapshot["pricing"]["source"],
            )
            final_state = "failed"
        else:
            final_state = (
                "outcome_unknown"
                if dispatched or "unknown" in exc.state or "unverified" in exc.state
                else "failed"
            )
        error_message = (
            "云请求结果未知，保留预留且不自动重试。请检查已保存的进度。"
            if final_state == "outcome_unknown"
            else f"云端请求失败（{exc.http_status or exc.state}），未自动重试。"
        )
    except Exception as exc:
        final_state = "outcome_unknown" if dispatched else "failed"
        error_message = "分析步骤异常，未自动重发；已保存的结果和账本保留。"
        update_run(run_id, error_type=type(exc).__name__)
        if not dispatched:
            try:
                from .engineering_tickets import create_ticket

                create_ticket(
                    error_type=type(exc).__name__,
                    error_message=str(exc) or error_message,
                    source_context={
                        "component": "analysis_worker",
                        "run_id": run_id,
                        "stage": "worker_execution",
                    },
                )
            except Exception:
                pass
    try:
        if candidates and not cancelled(run_id):
            update_run(run_id, state="exporting", phase_label="校验候选源帧并生成视频与三个 JSON")
            publish_candidates(snapshot, candidates, source_media_cache=source_media_cache)
    except Exception as exc:
        final_state = "failed"
        error_message = "候选已保留，但片段导出或登记失败；不会重新调用模型。完整文件的恢复收据保留在本机。"
        update_run(run_id, export_error_type=type(exc).__name__)
        try:
            from .engineering_tickets import create_ticket

            create_ticket(
                error_type=type(exc).__name__,
                error_message=str(exc) or error_message,
                source_context={
                    "component": "analysis_worker",
                    "run_id": run_id,
                    "stage": "candidate_export",
                },
            )
        except Exception:
            pass
        if has_receipts(run_id):
            update_run(
                run_id, recovery_url=f"/conversations/{conversation_id}/runs/{run_id}/recover-artifacts"
            )
    with connect() as db:
        own_unknown_cost = db.execute(
            "SELECT record FROM analysis_attempts WHERE run_id=? AND reserved_usd>0", (run_id,)
        ).fetchall()
    if any(json.loads(item[0]).get("dispatch_started") for item in own_unknown_cost):
        final_state = "outcome_unknown"
        error_message = (
            error_message or ""
        ) + " 仍有已派发请求的费用或结果未知，预留不会释放，也不允许用新计划重发同范围。"
    if cancelled(run_id) and final_state != "outcome_unknown":
        final_state = "cancelled"
    update_run(
        run_id,
        state=final_state,
        phase_label={
            "completed": "分析与候选导出完成",
            "budget_paused": "预算不足，已停止后续派发",
            "outcome_unknown": "请求或费用结果未知，未自动重试",
            "cancelled": "已停止后续步骤",
            "failed": "分析未能完整完成",
            "blocked_unknown_scope": "原同范围请求未知，当前未新增派发",
        }[final_state],
        error_message=error_message,
        result_status="candidates_unreviewed" if candidates else "no_candidate_conclusion_pending",
    )
    with connect() as db:
        count = db.execute(
            "SELECT COUNT(*) FROM conversation_artifacts WHERE run_id=? ", (run_id,)
        ).fetchone()[0]
        message = f"已处理 {covered:.2f} 秒 / {snapshot['plan']['source_end_seconds'] - snapshot['plan']['source_start_seconds']:.2f} 秒，生成 {count} 个待复核片段包。"
        if snapshot["execution_mode"] == "test_transport":
            message = "【软件验收：模拟供应商，不是模型或小鼠行为结论】" + message
        message += "\n" + (
            error_message
            or "只对已采样证据给出候选；未检出候选不等于原视频不存在短动作。身份与行为仍需复核。"
        )
        add_message(db, conversation_id, "assistant", message, metadata={"run_id": run_id})
    return True


def recover_interrupted():
    with connect() as db:
        rows = db.execute(
            "SELECT id,conversation_id FROM analysis_runs WHERE state NOT IN ('queued','completed','budget_paused','outcome_unknown','failed','cancelled','interrupted','blocked_unknown_scope','awaiting_confirmation','awaiting_batch')"
        ).fetchall()
        for row in rows:
            saved_snapshot = json.loads(
                db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (row["id"],)).fetchone()[0]
            )
            sdk_agent = saved_snapshot["plan"].get("agent_runtime") == "google_sdk_interactions_v1"
            attempts = db.execute(
                "SELECT state,record,reserved_usd FROM analysis_attempts WHERE run_id=?", (row["id"],)
            ).fetchall()
            attempts = list(attempts) + list(
                db.execute("SELECT state,record,reserved_usd FROM harness_calls WHERE run_id=?", (row["id"],))
            )
            dispatched = any(
                item["state"] == "generation_dispatched"
                or item["reserved_usd"] > 0
                and json.loads(item["record"]).get("dispatch_started")
                for item in attempts
            )
            graph_calls = db.execute(
                "SELECT id,state,record FROM graph_calls WHERE run_id=?", (row["id"],)
            ).fetchall()
            if sdk_agent:
                for item in graph_calls:
                    call = json.loads(item["record"])
                    paid = db.execute(
                        "SELECT state,record,reserved_usd FROM harness_calls WHERE id=?",
                        (call.get("paid_call_id"),),
                    ).fetchone()
                    if (
                        item["state"] == "started"
                        and paid
                        and paid["reserved_usd"] == 0
                        and not json.loads(paid["record"]).get("dispatch_started")
                    ):
                        db.execute(
                            "UPDATE graph_calls SET state='failed_before_or_known_dispatch' WHERE id=?",
                            (item["id"],),
                        )
                graph_calls = db.execute(
                    "SELECT state,record FROM graph_calls WHERE run_id=?", (row["id"],)
                ).fetchall()
            graph_unknown = any(
                item["state"] == "outcome_unknown"
                or item["state"] == "started"
                and not Path(json.loads(item["record"])["response_file"]).is_file()
                for item in graph_calls
            )
            dispatched = dispatched or graph_unknown
            state = "outcome_unknown" if dispatched else "interrupted"
            record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (row["id"],)).fetchone()[0]
            )
            record.update(
                phase_label="上次进程中断，已停止且不会自动重试",
                error_message="派发收据及费用预留保留，请先核对原运行。",
            )
            if record.get("execution_engine") == "langgraph":
                record.update(
                    phase_label="模拟操作响应未知，未重发"
                    if graph_unknown
                    else "离线图已暂停，等待确认后从检查点恢复",
                    error_message="模拟操作无完整响应，保留回执且禁止自动重发。"
                    if graph_unknown
                    else "本地响应和操作回执保留，不重复完成的模拟步骤。",
                )
            if has_receipts(row["id"]):
                record["recovery_url"] = (
                    f"/conversations/{row['conversation_id']}/runs/{row['id']}/recover-artifacts"
                )
            db.execute(
                "UPDATE analysis_runs SET state=?,record=?,updated_at=? WHERE id=?",
                (state, encode(record), now(), row["id"]),
            )


def main():
    initialize()
    lock = (data_root() / "analysis-worker.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            lock.write(b"0")
            lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return
    try:
        recover_interrupted()
        stopping = threading.Event()

        def heartbeat():
            while not stopping.is_set():
                try:
                    with connect() as db:
                        db.execute(
                            "INSERT OR REPLACE INTO runtime VALUES('analysis_worker_heartbeat',?)", (now(),)
                        )
                except (OSError, sqlite3.Error):
                    pass
                stopping.wait(2)

        heartbeat_thread = threading.Thread(target=heartbeat, name="analysis-heartbeat", daemon=True)
        heartbeat_thread.start()
        from .batch_queue import process_one as process_batch_queue
        from .autonomous_agent import process_recoverable

        while True:
            if not process_one() and not process_recoverable() and not process_batch_queue():
                time.sleep(1)
    finally:
        if "stopping" in locals():
            stopping.set()
            heartbeat_thread.join(timeout=4)
        lock.close()


if __name__ == "__main__":
    main()
