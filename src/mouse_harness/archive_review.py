"""Local review of an immutable delivery archive, without the analysis worker."""

import asyncio
import csv
import hashlib
import io
import json
import re
import shutil
import subprocess
import threading
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .media_tools import resolve_media_tools

BEHAVIORS = {
    "Grooming": "理毛",
    "Rearing": "站立",
    "Chasing": "追逐",
    "Attack": "攻击",
    "Social clustering": "社交聚集",
    "Huddling": "抱团",
    "Group locomotion": "群体运动",
    "Dispersal": "散开",
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
DEFAULT_OVERLAY_CACHE_SIZE = 64
DEFAULT_UVICORN_KEEP_ALIVE_S = 65
PASS_RATE_UNAVAILABLE = "无法计算"


def review_server_loop_factory() -> asyncio.AbstractEventLoop:
    """Use SelectorEventLoop to avoid Windows Proactor WinError 10054 reset noise on Range aborts."""
    return asyncio.SelectorEventLoop()


def build_review_uvicorn_kwargs(
    app: FastAPI,
    *,
    host: str = "127.0.0.1",
    port: int = 8772,
    timeout_keep_alive: int = DEFAULT_UVICORN_KEEP_ALIVE_S,
    access_log: bool = False,
) -> dict:
    """Build hardened Uvicorn runtime kwargs for long-lived local review sessions."""
    return {
        "app": app,
        "host": host,
        "port": port,
        "timeout_keep_alive": max(5, int(timeout_keep_alive)),
        "timeout_graceful_shutdown": 5,
        "backlog": 128,
        "access_log": bool(access_log),
        "loop": "mouse_harness.archive_review:review_server_loop_factory",
    }


def _format_pass_rate_bucket(
    *,
    total: int,
    accepted: int,
    rejected: int,
    uncertain: int,
    pending: int,
) -> dict:
    decided = accepted + rejected
    pass_rate = None if decided == 0 else round(accepted / decided, 6)
    pass_rate_display = PASS_RATE_UNAVAILABLE if decided == 0 else f"{(accepted / decided) * 100:.1f}%"
    return {
        "total": total,
        "reviewed": total - pending,
        "accepted": accepted,
        "rejected": rejected,
        "uncertain": uncertain,
        "pending": pending,
        "decided": decided,
        "pass_rate": pass_rate,
        "pass_rate_display": pass_rate_display,
    }


def compute_pass_rate_stats(
    samples: list[dict],
    reviews: dict[str, dict],
    behaviors: dict[str, str] | None = None,
) -> dict:
    """Compute overall and per-behavior pass rates: accepted / (accepted + rejected)."""
    behavior_labels = dict(BEHAVIORS if behaviors is None else behaviors)
    counts_by_behavior: dict[str, dict[str, int]] = {}
    for beh in behavior_labels:
        counts_by_behavior[beh] = {
            "total": 0,
            "accepted": 0,
            "rejected": 0,
            "uncertain": 0,
            "pending": 0,
        }

    overall_counts = {"total": 0, "accepted": 0, "rejected": 0, "uncertain": 0, "pending": 0}
    for sample in samples:
        beh = sample["behavior"]
        if beh not in counts_by_behavior:
            counts_by_behavior[beh] = {
                "total": 0,
                "accepted": 0,
                "rejected": 0,
                "uncertain": 0,
                "pending": 0,
            }
        decision = reviews.get(sample["id"], {}).get("decision", "pending")
        if decision not in ("accepted", "rejected", "uncertain", "pending"):
            decision = "pending"
        overall_counts["total"] += 1
        overall_counts[decision] += 1
        counts_by_behavior[beh]["total"] += 1
        counts_by_behavior[beh][decision] += 1

    by_behavior = {
        beh: {
            "behavior": beh,
            "label": behavior_labels.get(beh, beh),
            **_format_pass_rate_bucket(**bucket),
        }
        for beh, bucket in counts_by_behavior.items()
    }
    return {
        "formula": "accepted / (accepted + rejected)",
        "overall": _format_pass_rate_bucket(**overall_counts),
        "by_behavior": by_behavior,
    }


class _BoundedOverlayCache:
    """Thread-safe bounded LRU cache of pre-serialized overlay JSON bytes keyed by file metadata."""

    def __init__(self, max_entries: int = DEFAULT_OVERLAY_CACHE_SIZE) -> None:
        self.max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[tuple, bytes] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: tuple) -> bytes | None:
        with self._lock:
            payload = self._entries.get(key)
            if payload is None:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return payload

    def set(self, key: tuple, payload: bytes) -> None:
        with self._lock:
            self._entries[key] = payload
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "rejected", "uncertain", "pending"]
    corrected_behavior: str = Field(max_length=100)
    note: str = Field(default="", max_length=4000)
    selected_mouse_ids: list[int] | None = None
    crop_start_frame: int | None = None
    crop_end_frame: int | None = None


class CropClipRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_frame: int = Field(ge=0)
    end_frame: int = Field(ge=0)
    mouse_ids: list[int] = Field(min_length=1)
    behavior: str = Field(max_length=100)
    note: str = Field(default="", max_length=4000)


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def create_archive_review_app(
    archive: Path,
    review_dir: Path,
    *,
    overlay_cache_size: int = DEFAULT_OVERLAY_CACHE_SIZE,
) -> FastAPI:
    archive, review_dir = archive.resolve(), review_dir.resolve()
    if review_dir == archive or review_dir.is_relative_to(archive):
        raise ValueError("审核记录必须保存在原始归档目录之外。")
    manifest_bytes = (archive / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    archive_hash = hashlib.sha256(manifest_bytes).hexdigest()
    samples, paths, entries, sample_map = [], {}, {}, {}
    for sample in manifest["samples"]:
        identifier = sample["output_id"]
        if identifier in entries:
            raise ValueError("归档内有重复的片段ID。")
        entries[identifier] = sample
        files = {}
        for item in sample["files"]:
            path = (archive / item["path"]).resolve()
            if not path.is_relative_to(archive):
                raise ValueError("归档文件路径超出归档目录。")
            files[path.name] = path
        if set(files) != {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}:
            raise ValueError("片段必须包含视频及三个JSON。")
        paths[identifier] = files
        annotation = json.loads(files["annotation.json"].read_text(encoding="utf-8"))
        metadata = json.loads(files["metadata.json"].read_text(encoding="utf-8"))
        provenance = metadata.get("provenance", {}).get("analysis_provenance", {})
        candidate = provenance.get("candidate", {})
        source = metadata["source"]
        sample_obj = {
            "id": identifier,
            "behavior": annotation["behavior"],
            "mouse_ids": annotation["mouse_ids"],
            "clip": metadata["clip"],
            "source": source,
            "event_frames": provenance.get("input_event_frame_range"),
            "model": provenance.get("model", "未记录"),
            "model_confidence": candidate.get("confidence", "未记录"),
            "evidence": candidate.get("visible_evidence_summary", ""),
            "refine_notes": candidate.get("refine_notes", ""),
            "participants_complete": candidate.get("participants_complete"),
        }
        samples.append(sample_obj)
        sample_map[identifier] = sample_obj
    samples.sort(key=lambda s: (s["source"]["start_frame"], s["behavior"], s["id"]))
    review_dir.mkdir(parents=True, exist_ok=True)
    review_file = review_dir / "reviews.json"
    history = json.loads(review_file.read_text(encoding="utf-8")) if review_file.exists() else []
    if any(r["archive_manifest_sha256"] != archive_hash for r in history):
        raise ValueError("此审核目录已用于另一份归档，请选用独立目录。")

    crops_root = (review_dir / "cropped_clips").resolve()
    crops_index_file = crops_root / "crops_index.json"
    crops_history: list[dict] = (
        json.loads(crops_index_file.read_text(encoding="utf-8")) if crops_index_file.exists() else []
    )
    if any(c.get("archive_manifest_sha256") != archive_hash for c in crops_history):
        raise ValueError("此裁剪目录已用于另一份归档，请选用独立目录。")

    app = FastAPI(title="行为候选人工审核", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    overlay_cache = _BoundedOverlayCache(max_entries=overlay_cache_size)
    app.state.overlay_cache = overlay_cache
    reviews_lock = threading.Lock()
    crops_lock = threading.Lock()

    @app.middleware("http")
    async def disable_ui_cache(request, call_next):
        response = await call_next(request)
        if request.url.path in ("/", "/index.html", "/review.css", "/review.js"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    def files_for(identifier):
        if identifier not in paths:
            raise HTTPException(404, "片段不存在。")
        return paths[identifier]

    def crop_dir_for(crop_id: str) -> tuple[dict, Path]:
        if not _SAFE_ID_RE.fullmatch(crop_id):
            raise HTTPException(404, "裁剪片段不存在。")
        with crops_lock:
            match = next((c for c in crops_history if c.get("crop_id") == crop_id), None)
        if match is None:
            raise HTTPException(404, "裁剪片段不存在。")
        cdir = (crops_root / crop_id).resolve()
        if not cdir.is_relative_to(crops_root) or not cdir.is_dir():
            raise HTTPException(404, "裁剪片段目录不存在。")
        return match, cdir

    def latest_reviews():
        with reviews_lock:
            return {r["sample_id"]: r for r in history}

    @app.get("/api/review")
    def index():
        current_reviews = latest_reviews()
        with crops_lock:
            current_crops = list(crops_history)
        return {
            "run_id": manifest["run_id"],
            "archive_manifest_sha256": archive_hash,
            "behaviors": BEHAVIORS,
            "samples": samples,
            "reviews": current_reviews,
            "pass_rate_summary": compute_pass_rate_stats(samples, current_reviews, BEHAVIORS),
            "review_file": str(review_file),
            "crops": current_crops,
            "crops_dir": str(crops_root),
        }

    @app.get("/api/crops")
    def list_crops():
        with crops_lock:
            current_crops = list(crops_history)
        return {"crops": current_crops, "crops_dir": str(crops_root)}

    @app.get("/api/clips/{identifier}/overlay")
    def overlay(identifier: str):
        files = files_for(identifier)
        tracks_path = files["tracks.json"]
        meta_path = files["metadata.json"]
        tracks_stat = tracks_path.stat()
        meta_stat = meta_path.stat()
        cache_key = (
            str(tracks_path),
            tracks_stat.st_mtime_ns,
            tracks_stat.st_size,
            str(meta_path),
            meta_stat.st_mtime_ns,
            meta_stat.st_size,
        )
        cached_bytes = overlay_cache.get(cache_key)
        if cached_bytes is not None:
            return Response(
                content=cached_bytes,
                media_type="application/json",
                headers={"Cache-Control": "no-cache"},
            )
        tracks = json.loads(tracks_path.read_text(encoding="utf-8"))
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        if len(tracks) != metadata["clip"]["frame_count"] or any(
            f["frame"] != i for i, f in enumerate(tracks)
        ):
            raise HTTPException(422, "轨迹帧与视频声明不一致，不能可靠叠加。")
        payload = {
            "frames": [
                [{"track_id": d["track_id"], "box": d["box"]} for d in f["detections"]] for f in tracks
            ]
        }
        payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        overlay_cache.set(cache_key, payload_bytes)
        return Response(
            content=payload_bytes,
            media_type="application/json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.api_route("/api/clips/{identifier}/{filename}", methods=["GET", "HEAD"])
    def media(identifier: str, filename: str):
        files = files_for(identifier)
        if filename not in files:
            raise HTTPException(404, "文件不存在。")
        return FileResponse(files[filename])

    @app.post("/api/clips/{identifier}/crop")
    def crop_clip(identifier: str, payload: CropClipRequest):
        files = files_for(identifier)
        if payload.behavior not in BEHAVIORS:
            raise HTTPException(422, "请选择已有行为类别。")
        clean_ids = sorted({int(m) for m in payload.mouse_ids})
        if not clean_ids or any(m < 0 for m in clean_ids):
            raise HTTPException(422, "请选择至少一个有效的非负目标 ID。")

        src_meta = json.loads(files["metadata.json"].read_text(encoding="utf-8"))
        clip_meta = dict(src_meta.get("clip", {}))
        frame_count = int(clip_meta.get("frame_count", 0))
        fps = float(clip_meta.get("fps") or 30.0)
        if (
            payload.start_frame < 0
            or payload.end_frame >= frame_count
            or payload.end_frame <= payload.start_frame
        ):
            raise HTTPException(422, f"裁剪起止帧范围无效（需满足 0 <= 起点 < 终点 < {frame_count}）。")

        tracks = json.loads(files["tracks.json"].read_text(encoding="utf-8"))
        if len(tracks) != frame_count or any(f.get("frame") != i for i, f in enumerate(tracks)):
            raise HTTPException(422, "轨迹帧与视频声明不一致，无法安全裁剪。")

        tools = resolve_media_tools()
        ffmpeg = tools["ffmpeg"]

        n_frames = payload.end_frame - payload.start_frame + 1
        duration_s = round(float(n_frames / max(fps, 1e-6)), 6)
        safe_beh = re.sub(r"[^A-Za-z0-9_-]+", "_", payload.behavior).strip("_") or "behavior"
        safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "_", identifier).strip("_") or "clip"
        crop_id = (
            f"{safe_beh}_{safe_sid}_f{payload.start_frame:04d}-{payload.end_frame:04d}_{uuid4().hex[:6]}"
        )
        crops_root.mkdir(parents=True, exist_ok=True)
        stage_dir = crops_root / f".stage_{crop_id}"
        target_dir = crops_root / crop_id
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)

        try:
            dst_mp4 = stage_dir / "clip.mp4"
            end_exclusive = payload.end_frame + 1
            cmd = [
                str(ffmpeg),
                "-nostdin",
                "-v",
                "error",
                "-noautorotate",
                "-i",
                str(files["clip.mp4"]),
                "-map",
                "0:v:0",
                "-vf",
                f"trim=start_frame={payload.start_frame}:end_frame={end_exclusive},setpts=PTS-STARTPTS",
                "-frames:v",
                str(n_frames),
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-y",
                str(dst_mp4),
            ]
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120
            )
            if proc.returncode != 0 or not dst_mp4.is_file():
                raise HTTPException(
                    500,
                    f"视频裁剪失败：{proc.stderr.strip() or proc.stdout.strip() or 'ffmpeg exited non-zero'}",
                )

            sliced_tracks = []
            for local_i, frame_obj in enumerate(tracks[payload.start_frame : end_exclusive]):
                sliced_tracks.append(
                    {
                        **frame_obj,
                        "frame": local_i,
                        "time": round(float(local_i / max(fps, 1e-6)), 6),
                    }
                )

            out_ann = {
                "behavior": payload.behavior,
                "mouse_ids": clean_ids,
                "participants": [],
                "confidence": "certain",
                "frame_range": {"start": 0, "end": n_frames - 1},
                "time_range": {"start": 0.0, "end": duration_s},
                "requires_review": False,
                "note": payload.note,
            }

            orig_source = dict(src_meta.get("source", {}))
            orig_clip_src = (
                dict(orig_source.get("clip", {})) if isinstance(orig_source.get("clip"), dict) else {}
            )
            orig_start_f = int(orig_source.get("start_frame", orig_clip_src.get("start_frame", 0)))
            orig_start_t = float(orig_source.get("start_time", orig_clip_src.get("start_time", 0.0)))
            new_start_f = orig_start_f + payload.start_frame
            new_end_f = orig_start_f + payload.end_frame
            new_start_t = round(orig_start_t + payload.start_frame / max(fps, 1e-6), 6)
            new_end_t = round(orig_start_t + end_exclusive / max(fps, 1e-6), 6)
            created_at = datetime.now(timezone.utc).isoformat()

            out_source = {
                **orig_source,
                "start_frame": new_start_f,
                "end_frame": new_end_f,
                "start_time": new_start_t,
                "end_time": new_end_t,
            }
            if orig_clip_src:
                out_source["clip"] = {
                    **orig_clip_src,
                    "start_frame": new_start_f,
                    "end_frame": new_end_f,
                    "start_time": new_start_t,
                    "end_time": new_end_t,
                }

            out_meta = {
                **src_meta,
                "clip": {
                    **clip_meta,
                    "frame_count": n_frames,
                    "decoded_duration_s": round(duration_s, 3),
                },
                "source": out_source,
                "crop_provenance": {
                    "crop_id": crop_id,
                    "parent_sample_id": identifier,
                    "parent_archive_manifest_sha256": archive_hash,
                    "local_frame_range": {"start": payload.start_frame, "end": payload.end_frame},
                    "selected_mouse_ids": clean_ids,
                    "behavior": payload.behavior,
                    "note": payload.note,
                    "created_at": created_at,
                },
            }

            (stage_dir / "annotation.json").write_text(
                json.dumps(out_ann, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (stage_dir / "metadata.json").write_text(
                json.dumps(out_meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (stage_dir / "tracks.json").write_text(
                json.dumps(sliced_tracks, ensure_ascii=False), encoding="utf-8"
            )
            stage_dir.replace(target_dir)
        except Exception:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        record = {
            "crop_id": crop_id,
            "sample_id": identifier,
            "run_id": manifest["run_id"],
            "archive_manifest_sha256": archive_hash,
            "behavior": payload.behavior,
            "mouse_ids": clean_ids,
            "start_frame": payload.start_frame,
            "end_frame": payload.end_frame,
            "frame_count": n_frames,
            "duration_s": round(duration_s, 3),
            "note": payload.note,
            "output_dir": str(target_dir),
            "created_at": created_at,
        }
        with crops_lock:
            updated = [*crops_history, record]
            _atomic_write_json(crops_index_file, updated)
            crops_history.append(record)
        return record

    @app.get("/api/crops/{crop_id}/bundle.zip")
    def download_crop_zip(crop_id: str):
        _, cdir = crop_dir_for(crop_id)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in ("annotation.json", "metadata.json", "tracks.json"):
                zf.write(cdir / name, arcname=f"{crop_id}/{name}", compress_type=zipfile.ZIP_DEFLATED)
            zf.write(cdir / "clip.mp4", arcname=f"{crop_id}/clip.mp4", compress_type=zipfile.ZIP_STORED)
        return Response(
            buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{crop_id}.zip"'},
        )

    @app.api_route("/api/crops/{crop_id}/{filename}", methods=["GET", "HEAD"])
    def crop_media(crop_id: str, filename: str):
        _, cdir = crop_dir_for(crop_id)
        if filename not in {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}:
            raise HTTPException(404, "文件不存在。")
        fpath = (cdir / filename).resolve()
        if not fpath.is_relative_to(cdir) or not fpath.is_file():
            raise HTTPException(404, "文件不存在。")
        return FileResponse(fpath)

    @app.delete("/api/crops/{crop_id}")
    def delete_crop(crop_id: str):
        _, cdir = crop_dir_for(crop_id)
        with crops_lock:
            remaining = [c for c in crops_history if c.get("crop_id") != crop_id]
            _atomic_write_json(crops_index_file, remaining)
            crops_history[:] = remaining
        shutil.rmtree(cdir, ignore_errors=True)
        return {"deleted": crop_id}

    @app.put("/api/reviews/{identifier}")
    def save_review(identifier: str, payload: ReviewDecision):
        files_for(identifier)
        if payload.corrected_behavior not in BEHAVIORS:
            raise HTTPException(422, "请选择已有行为类别。")
        frame_count = int(sample_map[identifier]["clip"]["frame_count"])
        selected_ids = None
        if payload.selected_mouse_ids is not None:
            selected_ids = sorted({int(x) for x in payload.selected_mouse_ids})
            if any(x < 0 for x in selected_ids):
                raise HTTPException(422, "目标 ID 不能为负数。")
        if payload.crop_start_frame is not None and not (0 <= payload.crop_start_frame < frame_count):
            raise HTTPException(422, "裁剪起始帧超出范围。")
        if payload.crop_end_frame is not None and not (0 <= payload.crop_end_frame < frame_count):
            raise HTTPException(422, "裁剪结束帧超出范围。")
        if (
            payload.crop_start_frame is not None
            and payload.crop_end_frame is not None
            and payload.crop_start_frame > payload.crop_end_frame
        ):
            raise HTTPException(422, "裁剪起始帧不能大于结束帧。")

        # Serialize saves in the threadpool via reviews_lock so blocking JSON disk I/O
        # never stalls the asyncio event loop for concurrent video/overlay requests.
        with reviews_lock:
            record = {
                "sample_id": identifier,
                "run_id": manifest["run_id"],
                "archive_manifest_sha256": archive_hash,
                "source_files": entries[identifier]["files"],
                "decision": payload.decision,
                "corrected_behavior": payload.corrected_behavior,
                "note": payload.note,
                "selected_mouse_ids": selected_ids,
                "crop_start_frame": payload.crop_start_frame,
                "crop_end_frame": payload.crop_end_frame,
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "revision": len(history) + 1,
                "reviewer_identity_assurance": "local_self_attestation_no_authentication",
            }
            _atomic_write_json(review_file, [*history, record])
            history.append(record)
        return record

    @app.get("/api/export/{kind}")
    def export(kind: Literal["json", "csv"]):
        if kind == "json":
            with reviews_lock:
                history_snapshot = list(history)
                latest_snapshot = {r["sample_id"]: r for r in history_snapshot}
            with crops_lock:
                crops_snapshot = list(crops_history)
            return Response(
                json.dumps(
                    {
                        "archive_manifest_sha256": archive_hash,
                        "run_id": manifest["run_id"],
                        "latest_reviews": latest_snapshot,
                        "pass_rate_summary": compute_pass_rate_stats(samples, latest_snapshot, BEHAVIORS),
                        "history": history_snapshot,
                        "crops": crops_snapshot,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                media_type="application/json",
                headers={"Content-Disposition": 'attachment; filename="behavior-reviews.json"'},
            )
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(
            [
                "sample_id",
                "model_behavior",
                "mouse_ids",
                "source_start_s",
                "source_end_s",
                "decision",
                "corrected_behavior",
                "note",
                "saved_at",
                "selected_mouse_ids",
                "crop_start_frame",
                "crop_end_frame",
            ]
        )
        decisions = latest_reviews()
        for sample in samples:
            review = decisions.get(sample["id"], {})
            # CSV text is for review, not spreadsheet formulas.
            note = review.get("note", "")
            if note.lstrip().startswith(("=", "+", "-", "@")):
                note = "'" + note
            sel_ids = review.get("selected_mouse_ids")
            writer.writerow(
                [
                    sample["id"],
                    sample["behavior"],
                    ";".join(map(str, sample["mouse_ids"])),
                    sample["source"]["start_time"],
                    sample["source"]["end_time"],
                    review.get("decision", "pending"),
                    review.get("corrected_behavior", ""),
                    note,
                    review.get("saved_at", ""),
                    ";".join(map(str, sel_ids)) if sel_ids is not None else "",
                    "" if review.get("crop_start_frame") is None else review.get("crop_start_frame"),
                    "" if review.get("crop_end_frame") is None else review.get("crop_end_frame"),
                ]
            )
        return Response(
            "\ufeff" + stream.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="behavior-reviews.csv"'},
        )

    app.mount("/", StaticFiles(directory=Path(__file__).parents[2] / "assets/archive_review", html=True))
    return app
