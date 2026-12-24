"""Submit, monitor, and query a live pure-video Gemini Helium AGENTIC run.

Reuses the upgraded pure-video harness (`video_only.run_video_with_report`,
`video_only_state.VideoOnlyState`, `video_only_helium.make_helium_analyzer`)
with isolated auto-refreshing ADC credentials, explicit timeouts, single-attempt
transport (zero SDK retries), raw response persistence before parsing, and
sanitized status/receipt files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import httpx  # noqa: E402

from mouse_harness.video_only import run_video_with_report  # noqa: E402
from mouse_harness.video_only_helium import (  # noqa: E402
    DEFAULT_MEDIA_PROCESSING,
    make_helium_analyzer,
)
from mouse_harness.video_only_state import VIDEO_MODEL, VideoOnlyState, canonical_sha256  # noqa: E402
from scripts.gemini_maintainer import load_isolated_adc_credentials  # noqa: E402
from scripts.vertex_cloud import load_settings  # noqa: E402

DEFAULT_UPLOAD_RECEIPT = ROOT / "outputs" / "video_only_upload_20261222" / "upload_receipt.json"
DEFAULT_RUN_DIR = ROOT / "outputs" / "video_only_run_20261223"
CONNECT_TIMEOUT_SECONDS = 30.0
READ_TIMEOUT_SECONDS = 900.0
WRITE_TIMEOUT_SECONDS = 120.0
POOL_TIMEOUT_SECONDS = 10.0
MAX_OUTPUT_TOKENS = 65536


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_text(text: str) -> str:
    redacted = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]+", r"\1[REDACTED]", text)
    redacted = re.sub(
        r"(?i)(key=|token=|credential=|secret=|password=)[^&\s'\"]+",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(r"https?://[^\s\"']+\?[^\s\"']*", "[REDACTED_URL_WITH_PARAMS]", redacted)
    return redacted[:4000]


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _summarize_diagnostics(diagnostics: dict[str, Any] | None) -> dict[str, Any] | None:
    if not diagnostics:
        return None
    return {
        "coverage": diagnostics.get("coverage", []),
        "coverage_count": len(diagnostics.get("coverage", [])),
        "excluded_clues_count": len(diagnostics.get("excluded_clues", [])),
        "unresolved_count": len(diagnostics.get("unresolved", [])),
        "warnings_count": len(diagnostics.get("warnings", [])),
        "zero_candidate_recheck": diagnostics.get("zero_candidate_recheck"),
    }


def _dump_sdk_response(response: Any) -> dict[str, Any]:
    dumped: dict[str, Any] = {}
    if hasattr(response, "model_dump"):
        try:
            dumped["raw"] = response.model_dump(mode="json", exclude_none=True)
        except Exception as exc:
            dumped["raw_dump_error"] = f"{type(exc).__name__}: {_sanitize_text(str(exc))}"
    text = getattr(response, "text", None)
    if isinstance(text, str):
        dumped["text"] = text
    model_version = getattr(response, "model_version", None)
    dumped["model_version"] = model_version if model_version else "unknown"
    usage = getattr(response, "usage_metadata", None)
    if usage is not None:
        if hasattr(usage, "model_dump"):
            dumped["usage_metadata"] = usage.model_dump(mode="json", exclude_none=True)
        elif isinstance(usage, dict):
            dumped["usage_metadata"] = usage
    candidates = getattr(response, "candidates", None) or []
    dumped["finish_reasons"] = [str(getattr(c, "finish_reason", None)) for c in candidates]
    return dumped


class _RecordingModelsProxy:
    def __init__(
        self,
        real_models: Any,
        *,
        run_dir: Path,
        status_path: Path,
        status_state: dict[str, Any],
        media_summary: dict[str, Any],
    ):
        self._real_models = real_models
        self._run_dir = run_dir
        self._status_path = status_path
        self._status_state = status_state
        self._media_summary = media_summary
        self._attempt = 0

    def generate_content(self, *, model: str, contents: Any, config: Any = None) -> Any:
        from google.genai import types

        if model != VIDEO_MODEL:
            raise ValueError(f"Unsupported video model: {model}")
        self._attempt += 1
        attempt = self._attempt

        patched_contents = list(contents)
        cfg_kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "max_output_tokens": MAX_OUTPUT_TOKENS,
        }
        if config is not None:
            if getattr(config, "response_mime_type", None):
                cfg_kwargs["response_mime_type"] = config.response_mime_type
            if getattr(config, "max_output_tokens", None):
                cfg_kwargs["max_output_tokens"] = int(config.max_output_tokens)
        gen_config = types.GenerateContentConfig(**cfg_kwargs)

        prompt_text = (
            patched_contents[-1] if patched_contents and isinstance(patched_contents[-1], str) else ""
        )
        part_dump = None
        if patched_contents and hasattr(patched_contents[0], "model_dump"):
            part_dump = patched_contents[0].model_dump(mode="json", by_alias=True, exclude_none=True)
        request_record = {
            "attempt": attempt,
            "started_at": _now_iso(),
            "model": model,
            "media_processing": DEFAULT_MEDIA_PROCESSING,
            "video_part": part_dump,
            "prompt_sha256": canonical_sha256(prompt_text),
            "prompt_length": len(prompt_text),
            "config": gen_config.model_dump(mode="json", exclude_none=True),
        }
        _atomic_write_json(self._run_dir / f"request_attempt_{attempt}.json", request_record)
        self._status_state.update(
            {
                "state": "waiting_helium",
                "attempt": attempt,
                "request_started_at": request_record["started_at"],
                "prompt_sha256": request_record["prompt_sha256"],
                "updated_at": _now_iso(),
            }
        )
        _atomic_write_json(self._status_path, self._status_state)
        print(
            f"[attempt {attempt}] Dispatching {model} ({DEFAULT_MEDIA_PROCESSING}, v1beta1)...",
            flush=True,
        )

        t0 = time.monotonic()
        response = self._real_models.generate_content(
            model=model,
            contents=patched_contents,
            config=gen_config,
        )
        elapsed = round(time.monotonic() - t0, 3)

        # Persist raw response BEFORE any local parsing or validation.
        raw_dump = _dump_sdk_response(response)
        raw_dump["attempt"] = attempt
        raw_dump["elapsed_seconds"] = elapsed
        raw_dump["received_at"] = _now_iso()
        raw_path = self._run_dir / f"raw_response_attempt_{attempt}.json"
        _atomic_write_json(raw_path, raw_dump)

        self._status_state.update(
            {
                "state": "helium_responded",
                "attempt": attempt,
                "last_elapsed_seconds": elapsed,
                "last_model_version": raw_dump.get("model_version"),
                "last_usage_metadata": raw_dump.get("usage_metadata"),
                "last_finish_reasons": raw_dump.get("finish_reasons"),
                "last_raw_response_path": str(raw_path),
                "updated_at": _now_iso(),
            }
        )
        _atomic_write_json(self._status_path, self._status_state)
        print(
            f"[attempt {attempt}] Responded in {elapsed}s "
            f"model={raw_dump.get('model_version')} finish={raw_dump.get('finish_reasons')} "
            f"usage={raw_dump.get('usage_metadata')}",
            flush=True,
        )
        return response


class _RecordingClientProxy:
    def __init__(self, sdk_client: Any, http_client: httpx.Client, models_proxy: _RecordingModelsProxy):
        self._sdk_client = sdk_client
        self._http_client = http_client
        self.models = models_proxy

    def close(self) -> None:
        try:
            self._sdk_client.close()
        finally:
            self._http_client.close()


def _build_recording_client(
    *,
    project_id: str,
    run_dir: Path,
    status_path: Path,
    status_state: dict[str, Any],
    media_summary: dict[str, Any],
    api_version: str = "v1beta1",
    location: str = "global",
) -> _RecordingClientProxy:
    from google import genai
    from google.genai import types

    settings = {**load_settings(), "project_id": project_id, "model": VIDEO_MODEL}
    creds = load_isolated_adc_credentials(settings)
    http_log = run_dir / "http_calls.jsonl"
    req_times: dict[int, float] = {}

    def on_request(request: httpx.Request) -> None:
        req_times[id(request)] = time.monotonic()
        _append_jsonl(
            http_log,
            {
                "event": "request",
                "at": _now_iso(),
                "method": request.method,
                "url": str(request.url).split("?", 1)[0],
                "content_bytes": len(request.content) if request.content else 0,
            },
        )

    def on_response(response: httpx.Response) -> None:
        t0 = req_times.pop(id(response.request), None)
        elapsed = round(time.monotonic() - t0, 3) if t0 is not None else None
        entry: dict[str, Any] = {
            "event": "response",
            "at": _now_iso(),
            "method": response.request.method,
            "url": str(response.request.url).split("?", 1)[0],
            "status_code": response.status_code,
            "elapsed_seconds": elapsed,
            "content_type": response.headers.get("content-type"),
        }
        if response.status_code >= 400:
            try:
                body = response.read().decode("utf-8", "replace")
                entry["error_snippet"] = _sanitize_text(body)
            except Exception:
                pass
        _append_jsonl(http_log, entry)

    http_client = httpx.Client(
        timeout=httpx.Timeout(
            connect=CONNECT_TIMEOUT_SECONDS,
            read=READ_TIMEOUT_SECONDS,
            write=WRITE_TIMEOUT_SECONDS,
            pool=POOL_TIMEOUT_SECONDS,
        ),
        event_hooks={"request": [on_request], "response": [on_response]},
    )
    sdk_client = genai.Client(
        enterprise=True,
        project=project_id,
        location=location,
        credentials=creds,
        http_options=types.HttpOptions(
            api_version=api_version,
            httpx_client=http_client,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    models_proxy = _RecordingModelsProxy(
        sdk_client.models,
        run_dir=run_dir,
        status_path=status_path,
        status_state=status_state,
        media_summary=media_summary,
    )
    return _RecordingClientProxy(sdk_client, http_client, models_proxy)


def cmd_status(run_dir: Path) -> int:
    status_path = run_dir / "status.json"
    state_db = run_dir / "state.sqlite3"
    report_path = run_dir / "result_report.json"
    out: dict[str, Any] = {"run_dir": str(run_dir)}
    if status_path.is_file():
        out["status"] = json.loads(status_path.read_text(encoding="utf-8"))
    else:
        out["status"] = None
    if state_db.is_file():
        with VideoOnlyState(state_db) as store:
            header = store.get_header()
            out["state_db"] = {
                "path": str(state_db),
                "header": (
                    {
                        "video_name": header["video_name"],
                        "video_sha256": header["video_sha256"],
                        "frame_count": header["frame_count"],
                        "fps_fraction": header["fps_fraction"],
                        "model_version": header["model_version"],
                        "analysis_status": header["analysis_status"],
                        "target_clip_count": header["target_clip_count"],
                    }
                    if header
                    else None
                ),
                "outcome_unknown_calls": store.outcome_unknown_calls(),
                "call_receipts": store.list_call_receipts(),
                "checked_ranges": store.get_checked_ranges(),
                "unchecked_ranges": store.get_unchecked_ranges(),
                "range_sources": store.get_range_sources(),
                "event_count": len(store.list_events()),
                "diagnostics": _summarize_diagnostics(store.get_diagnostics()),
                "checkpoints": [
                    {
                        "checkpoint_id": c["checkpoint_id"],
                        "checkpoint_key": c["checkpoint_key"],
                        "compaction_stage": c["compaction_stage"],
                    }
                    for c in store.list_checkpoints()
                ],
            }
    if report_path.is_file():
        out["report_summary"] = json.loads(report_path.read_text(encoding="utf-8"))
    http_log = run_dir / "http_calls.jsonl"
    if http_log.is_file():
        out["http_calls_tail"] = [
            json.loads(line) for line in http_log.read_text(encoding="utf-8").splitlines()[-10:] if line
        ]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    upload_receipt_path = Path(args.upload_receipt).resolve()
    receipt = json.loads(upload_receipt_path.read_text(encoding="utf-8"))
    gs_uri = receipt["gs_uri"]
    project_id = receipt["project_id"]
    local_video = Path(args.video or receipt["local_muted_video_path"]).resolve()
    if not local_video.is_file():
        raise FileNotFoundError(f"Local muted video not found: {local_video}")
    if not gs_uri.startswith("gs://"):
        raise ValueError(f"Expected gs:// URI, got {gs_uri}")

    ffprobe_meta = receipt["ffprobe"]
    fps_fraction = ffprobe_meta["avg_frame_rate"]
    media_summary = {
        "width": int(ffprobe_meta["width"]),
        "height": int(ffprobe_meta["height"]),
        "fps_fraction": fps_fraction,
        "frame_count": int(ffprobe_meta["nb_frames"]),
        "duration_seconds": float(ffprobe_meta["duration_seconds"]),
    }

    run_dir.mkdir(parents=True, exist_ok=True)
    status_path = run_dir / "status.json"
    state_db = run_dir / "state.sqlite3"
    clips_dir = run_dir / "clips"
    report_path = run_dir / "result_report.json"

    status_state: dict[str, Any] = {
        "state": "initializing",
        "pid": os.getpid(),
        "model": VIDEO_MODEL,
        "api_version": "v1beta1",
        "location": "global",
        "media_processing": DEFAULT_MEDIA_PROCESSING,
        "project_id": project_id,
        "gs_uri": gs_uri,
        "video_sha256_expected": receipt["sha256"],
        "local_video": str(local_video),
        "state_db": str(state_db),
        "clips_dir": str(clips_dir),
        "max_repair_attempts": args.max_repair_attempts,
        "zero_candidate_recheck_enabled": not args.no_zero_candidate_recheck,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "read_timeout_seconds": READ_TIMEOUT_SECONDS,
        "started_at": _now_iso(),
        "updated_at": _now_iso(),
        "resume": bool(args.resume),
    }
    _atomic_write_json(status_path, status_state)

    client_proxy = None
    try:
        client_proxy = _build_recording_client(
            project_id=project_id,
            run_dir=run_dir,
            status_path=status_path,
            status_state=status_state,
            media_summary=media_summary,
        )
        status_state.update({"state": "running_preflight_and_ffprobe", "updated_at": _now_iso()})
        _atomic_write_json(status_path, status_state)
        print(f"Starting pure-video harness run in {run_dir} (preflight + ffprobe + Helium)...", flush=True)

        with VideoOnlyState(state_db) as store:
            store.assert_no_outcome_unknown()
            analyzer = make_helium_analyzer(
                model=VIDEO_MODEL,
                client=client_proxy,
                project=project_id,
                location="global",
                api_version="v1beta1",
                state_store=store,
                max_repair_attempts=args.max_repair_attempts,
                video_uri=gs_uri,
                enable_zero_candidate_recheck=not args.no_zero_candidate_recheck,
                max_output_tokens=MAX_OUTPUT_TOKENS,
            )
            report = run_video_with_report(
                local_video,
                clips_dir,
                analyzer,
                model=VIDEO_MODEL,
                state_db=store,
                resume=bool(args.resume),
            )
        _atomic_write_json(report_path, report)
        status_state.update(
            {
                "state": "completed",
                "finished_at": _now_iso(),
                "updated_at": _now_iso(),
                "event_count": report["event_count"],
                "exported_count": report["exported_count"],
                "skipped_export_count": report["skipped_export_count"],
                "target_clips": report["target_clips"],
                "target_50_met": report["target_50_met"],
                "shortfall": report["shortfall"],
                "checked_ranges": report["checked_ranges"],
                "unchecked_ranges": report["unchecked_ranges"],
                "coverage_source": report["coverage_source"],
                "coverage_complete": report["coverage_complete"],
                "diagnostics": _summarize_diagnostics(report.get("diagnostics")),
                "report_path": str(report_path),
            }
        )
        _atomic_write_json(status_path, status_state)
        print(json.dumps(status_state, ensure_ascii=False, indent=2), flush=True)
        return 0
    except Exception as exc:
        err_msg = _sanitize_text(str(exc))
        fault = getattr(exc, "fault", None)
        outcome_unknown = bool(isinstance(fault, dict) and fault.get("outcome_unknown"))
        status_state.update(
            {
                "state": "paused_outcome_unknown" if outcome_unknown else "failed",
                "finished_at": _now_iso(),
                "updated_at": _now_iso(),
                "error_type": type(exc).__name__,
                "error_message": err_msg,
                "fault": fault,
                "field_errors": getattr(exc, "field_errors", None),
            }
        )
        _atomic_write_json(status_path, status_state)
        print(json.dumps(status_state, ensure_ascii=False, indent=2), file=sys.stderr, flush=True)
        return 1
    finally:
        if client_proxy is not None:
            client_proxy.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Submit and query pure-video Gemini Helium AGENTIC runs.")
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR))
    parser.add_argument("--upload-receipt", default=str(DEFAULT_UPLOAD_RECEIPT))
    parser.add_argument("--video", default=None)
    parser.add_argument("--max-repair-attempts", type=int, default=2)
    parser.add_argument("--no-zero-candidate-recheck", action="store_true")
    parser.add_argument("--resume", action="store_true")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--submit", action="store_true", help="Dispatch task to harness and receive results.")
    group.add_argument("--status", action="store_true", help="Read current status, receipts, and results.")
    args = parser.parse_args()
    if args.status:
        return cmd_status(Path(args.run_dir).resolve())
    return cmd_submit(args)


if __name__ == "__main__":
    raise SystemExit(main())
