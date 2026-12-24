"""Bounded local media tooling; no downloads or changes to the host environment."""

import json
import math
import os
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from .domain import DomainError

MEDIA_TIMEOUT_SECONDS = 180
SOURCE_VALIDATION_TIMEOUT_SECONDS = 600
_BUNDLED_BIN = Path(__file__).resolve().parents[2] / "artifacts" / "tools" / "ffmpeg" / "bin"


def _tool_path(name, explicit=None):
    requested = explicit or os.environ.get(f"MOUSE_HARNESS_{name.upper()}")
    if requested:
        path = Path(requested).expanduser().resolve()
        if path.is_file():
            return str(path)
        raise DomainError(f"指定的 {name} 不存在。", "EXPORT_MEDIA_TOOL_MISSING", 503)
    for candidate in (_BUNDLED_BIN / f"{name}.exe", _BUNDLED_BIN / name):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise DomainError(f"缺少本地 {name}；请配置完整的 FFmpeg 与 ffprobe。", "EXPORT_MEDIA_TOOL_MISSING", 503)


def resolve_media_tools(ffmpeg_path=None, ffprobe_path=None):
    return {"ffmpeg": _tool_path("ffmpeg", ffmpeg_path), "ffprobe": _tool_path("ffprobe", ffprobe_path)}


def media_tool_status(ffmpeg_path=None, ffprobe_path=None):
    try:
        return {"available": True, **resolve_media_tools(ffmpeg_path, ffprobe_path)}
    except DomainError as exc:
        return {"available": False, "reason": exc.message}


def run_media_command(arguments, *, stdout=subprocess.PIPE, cwd=None, timeout_seconds=MEDIA_TIMEOUT_SECONDS):
    """Do not let corrupt or unexpectedly expensive media hold a request forever."""
    try:
        completed = subprocess.run(
            [str(value) for value in arguments],
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        raise DomainError(
            f"媒体处理超过 {timeout_seconds} 秒限制，未发布导出包。", "EXPORT_MEDIA_TIMEOUT"
        ) from exc
    except OSError as exc:
        raise DomainError("无法执行本地媒体工具。", "EXPORT_MEDIA_TOOL_ERROR", 503) from exc
    if completed.returncode or completed.stderr.strip():
        # stderr uses -v error. Treat decoder warnings emitted at this level as
        # failure, rather than accepting a partially recovered video.
        raise DomainError("视频解码或编码失败，未发布导出包。", "EXPORT_MEDIA_DECODE_ERROR")
    return completed.stdout


def _fraction(value, field):
    try:
        result = Fraction(str(value))
        if result <= 0 or not math.isfinite(float(result)):
            raise ValueError(field)
        return result
    except (ValueError, TypeError, ZeroDivisionError, OverflowError) as exc:
        raise DomainError(f"无法核验视频 {field}。", "EXPORT_MEDIA_MAPPING") from exc


def inspect_video(path, ffprobe, *, timeout_seconds=MEDIA_TIMEOUT_SECONDS):
    """Decode every frame to establish count and CFR, streaming PTS via disk."""
    payload = run_media_command(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=index,codec_type,codec_name,pix_fmt,width,height,avg_frame_rate,r_frame_rate,"
            "time_base,nb_frames,start_time:stream_tags=rotate:stream_side_data=rotation",
            "-of",
            "json",
            path,
        ],
        timeout_seconds=timeout_seconds,
    )
    try:
        streams = json.loads(payload)["streams"]
        videos = [stream for stream in streams if stream.get("codec_type") == "video"]
        if len(videos) != 1:
            raise ValueError("ambiguous video stream")
        stream = videos[0]
        width, height = stream["width"], stream["height"]
        if type(width) is not int or type(height) is not int or width < 1 or height < 1:
            raise ValueError("dimensions")
        rotation = [stream.get("tags", {}).get("rotate", 0)]
        rotation += [item.get("rotation", 0) for item in stream.get("side_data_list", [])]
        if any(float(value) % 360 for value in rotation):
            raise ValueError("rotation changes track coordinate interpretation")
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise DomainError("视频必须具有唯一、无旋转且尺寸明确的视频流。", "EXPORT_MEDIA_MAPPING") from exc
    fps = _fraction(stream.get("avg_frame_rate"), "平均帧率")
    nominal_fps = _fraction(stream.get("r_frame_rate"), "标称帧率")
    time_base = _fraction(stream.get("time_base"), "时间基准")
    if not math.isclose(float(fps), float(nominal_fps), rel_tol=1e-6, abs_tol=1e-8):
        raise DomainError("暂不支持可变帧率或帧率声明不一致的视频。", "EXPORT_UNSUPPORTED_VFR")
    tolerance = min(0.05 / float(fps), max(2 * float(time_base), 0.000003))
    count, first_pts = 0, None
    # Large tracks/video files are allowed at registration. PTS output must not
    # materialize a whole source video in Python memory.
    with tempfile.TemporaryFile() as timeline:
        run_media_command(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time,width,height",
                "-of",
                "compact=p=0:nk=0",
                path,
            ],
            stdout=timeline,
            timeout_seconds=timeout_seconds,
        )
        timeline.seek(0)
        for line in timeline:
            values = dict(
                part.split("=", 1) for part in line.decode("utf-8").strip().split("|") if "=" in part
            )
            if "best_effort_timestamp_time" not in values:
                if values:
                    raise DomainError("视频存在无时间戳的帧。", "EXPORT_MEDIA_MAPPING")
                continue
            try:
                pts = float(values["best_effort_timestamp_time"])
                if not math.isfinite(pts) or int(values["width"]) != width or int(values["height"]) != height:
                    raise ValueError("invalid decoded frame")
            except (ValueError, KeyError) as exc:
                raise DomainError("解码帧的时间戳或尺寸无效。", "EXPORT_MEDIA_MAPPING") from exc
            if first_pts is None:
                first_pts = pts
            expected = first_pts + count / float(fps)
            if abs(pts - expected) > tolerance:
                raise DomainError("视频时间戳不是连续固定帧率，无法安全按帧裁剪。", "EXPORT_UNSUPPORTED_VFR")
            count += 1
    if not count:
        raise DomainError("视频没有可解码帧。", "EXPORT_MEDIA_DECODE_ERROR")
    declared_count = stream.get("nb_frames")
    if declared_count not in (None, "N/A", str(count), count):
        raise DomainError("视频声明帧数与实际解码帧数不同。", "EXPORT_MEDIA_MAPPING")
    return {
        "fps": float(fps),
        "fps_fraction": str(fps),
        "width": width,
        "height": height,
        "frame_count": count,
        "first_pts": first_pts,
        "pts_tolerance": tolerance,
        "time_base": str(time_base),
        "audio_streams": sum(item.get("codec_type") == "audio" for item in streams),
        "codec_name": stream.get("codec_name"),
        "pixel_format": stream.get("pix_fmt"),
        "cfr_verified": True,
    }


def encode_clip(source, destination, start, end, source_media, ffmpeg):
    if source_media["width"] % 2 or source_media["height"] % 2:
        raise DomainError("无缩放的兼容 H.264 导出要求视频宽高为偶数。", "EXPORT_MEDIA_DIMENSIONS")
    run_media_command(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-noautorotate",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-vf",
            f"trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS",
            "-frames:v",
            str(end - start),
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            str(1 / Fraction(source_media["fps_fraction"])),
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
            "-n",
            destination,
        ]
    )
