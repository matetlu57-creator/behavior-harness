"""Gemini Helium Engineering Maintenance Agent.

Runs autonomous framework repairs and offline checks via Google Gen AI SDK
automatic function calling, without Codex or second-party state machines.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Ensure project root is in sys.path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from mouse_harness.engineering_tickets import (  # noqa: E402
    DEFAULT_MAX_ATTEMPTS,
    compute_fingerprint,
    create_ticket,
    get_baseline_fingerprints,
    initialize_history_baseline,
    is_baselined_historical_fault,
    list_open_tickets,
    load_ticket,
    normalize_error_type,
    tickets_dir,
    update_ticket,
)
from mouse_harness.engineering_tools import (  # noqa: E402
    list_files as tool_list_files,
    read_file as tool_read_file,
    run_local_check as tool_run_local_check,
    write_file as tool_write_file,
)
from mouse_harness.store import connect  # noqa: E402

MAINTENANCE_MODEL = "gemini-helium"
DEFAULT_AFC_MAX_REMOTE_CALLS = 1000
READ_TIMEOUT_SECONDS = 600.0
CONNECT_TIMEOUT_SECONDS = 30.0
WRITE_TIMEOUT_SECONDS = 120.0
POOL_TIMEOUT_SECONDS = 10.0


def is_cloud_unknown_error(exc: BaseException) -> bool:
    """Identify genuine transport/network errors where the cloud outcome is truly unknown."""
    if isinstance(
        exc,
        (
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            IndexError,
            json.JSONDecodeError,
            FileNotFoundError,
            PermissionError,
            IsADirectoryError,
            NotADirectoryError,
        ),
    ):
        return False

    transport_error_names = {
        "TransportError",
        "ReadTimeout",
        "ConnectTimeout",
        "PoolTimeout",
        "WriteTimeout",
        "NetworkError",
        "ConnectError",
        "ReadError",
        "WriteError",
        "CloseError",
        "ConnectionResetError",
    }
    if type(exc).__name__ in transport_error_names:
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError, ConnectionError)):
        return True
    cause = getattr(exc, "__cause__", None)
    if cause is not None:
        return is_cloud_unknown_error(cause)
    return False


def load_isolated_adc_credentials(settings: dict):
    """Load auto-refreshing credentials from isolated ADC.

    Raises an explicit preflight authentication failure if the isolated ADC is missing or invalid.
    Never silently falls back to a static token without refresh capability.
    """
    from scripts.vertex_cloud import AUTH_DIR, secure_auth_directory

    adc_file = AUTH_DIR / "application_default_credentials.json"
    if not adc_file.is_file():
        raise FileNotFoundError(
            f"Isolated ADC credentials file not found at {adc_file}. Run isolated login first."
        )

    secure_auth_directory()
    try:
        import google.auth

        creds, _ = google.auth.load_credentials_from_file(
            str(adc_file),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        if not getattr(creds, "valid", False):
            from google.auth.transport.requests import Request

            creds.refresh(Request())
        return creds
    except Exception as exc:
        raise ValueError(f"Failed to load isolated ADC credentials from {adc_file}: {exc}") from exc


SYSTEM_INSTRUCTION = """You are the official Gemini Helium Engineering Maintenance Agent for this repository.
Your role is to diagnose and repair unhandled framework and engineering errors, update source code, and run local offline checks (pytest, lint, format-check, repository).

Operating Guardrails:
1. You only inspect sanitized failure tickets and engineering sources (src/, tests/, scripts/, docs/, frontend/).
2. You must never attempt to read or modify real research videos, biological trajectory data, credentials, or legacy financial ledgers.
3. You must not modify human review gating or relax output audits.
4. You must not auto-resubmit unknown cloud calls or cancelled requests.
5. You must verify all patches using run_local_check (e.g. pytest or lint) before reporting completion.
6. Provide a concise factual summary of the root cause, patch applied, and verification test results.
"""


def sanitize_headers(headers: httpx.Headers | dict | None) -> dict[str, str]:
    if not headers:
        return {}
    sanitized = {}
    for k, v in headers.items():
        lk = k.lower()
        if any(
            secret_term in lk
            for secret_term in (
                "auth",
                "token",
                "key",
                "secret",
                "credential",
                "cookie",
                "password",
                "bearer",
            )
        ):
            sanitized[k] = "[REDACTED]"
        else:
            sanitized[k] = str(v)
    return sanitized


def sanitize_url(url: str | httpx.URL) -> str:
    s = str(url)
    return re.sub(r"(?i)(key|token|secret|credential|password)=[^&]+", r"\1=[REDACTED]", s)


SOURCE_FINGERPRINT_DIRS = ("src", "tests", "scripts")
SOURCE_FINGERPRINT_SKIP_PARTS = {"__pycache__", "node_modules", ".git", ".venv", "data", "reference"}
SOURCE_FINGERPRINT_MAX_BYTES = 2 * 1024 * 1024


def compute_workspace_source_fingerprint(
    paths: list[str] | tuple[str, ...] | None = None,
    *,
    root: Path | None = None,
) -> str:
    """Compute a lightweight SHA-256 fingerprint for allowed source files without git writes."""
    base = (root or ROOT).resolve()
    hasher = hashlib.sha256()

    def _hash_file(rel_posix: str, full_path: Path) -> None:
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\0")
        rel_parts = Path(rel_posix).parts
        top_part = rel_parts[0] if rel_parts else ""
        if top_part in {"data", "reference", ".git", ".venv"}:
            hasher.update(b"<forbidden>\0")
            return
        if full_path.is_file():
            try:
                stat = full_path.stat()
                if stat.st_size <= SOURCE_FINGERPRINT_MAX_BYTES:
                    hasher.update(full_path.read_bytes())
                else:
                    hasher.update(f"<large:{stat.st_size}:{stat.st_mtime_ns}>".encode("ascii"))
            except OSError:
                hasher.update(b"<unreadable>")
        else:
            hasher.update(b"<missing>")
        hasher.update(b"\0")

    if paths is not None:
        unique_paths = sorted({str(p).strip().replace("\\", "/") for p in paths if str(p).strip()})
        if not unique_paths:
            return "no-source-paths"
        for raw_path in unique_paths:
            candidate = Path(raw_path)
            full_path = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
            try:
                rel_posix = full_path.relative_to(base).as_posix()
            except ValueError:
                hasher.update(raw_path.encode("utf-8"))
                hasher.update(b"\0<outside>\0")
                continue
            _hash_file(rel_posix, full_path)
        return hasher.hexdigest()[:16]

    file_entries: list[tuple[str, Path]] = []
    for dirname in SOURCE_FINGERPRINT_DIRS:
        dir_path = base / dirname
        if not dir_path.is_dir():
            continue
        for item in dir_path.rglob("*"):
            if any(part in SOURCE_FINGERPRINT_SKIP_PARTS for part in item.relative_to(base).parts):
                continue
            if not item.is_file():
                continue
            resolved_item = item.resolve()
            try:
                rel_posix = resolved_item.relative_to(base).as_posix()
            except ValueError:
                continue
            if any(part in SOURCE_FINGERPRINT_SKIP_PARTS for part in Path(rel_posix).parts):
                continue
            file_entries.append((rel_posix, resolved_item))
    if not file_entries:
        return "empty-workspace"
    for rel_posix, full_path in sorted(file_entries, key=lambda pair: pair[0]):
        _hash_file(rel_posix, full_path)
    return hasher.hexdigest()[:16]


def _normalize_check_name(check: str | None) -> str:
    return str(check or "").strip().lower()


def _normalize_check_targets(targets: str | list[str] | tuple[str, ...] | set[str] | None) -> str:
    if targets is None:
        return ""
    if isinstance(targets, (list, tuple, set)):
        tokens = [str(t).strip().replace("\\", "/") for t in targets if str(t).strip()]
    else:
        tokens = [t.replace("\\", "/") for t in str(targets).split() if t.strip()]
    return " ".join(sorted(tokens))


def _normalize_command_or_label(
    command: str | list[str] | tuple[str, ...] | None = None,
    label: str | None = None,
) -> str:
    if isinstance(command, (list, tuple)):
        cmd_str = " ".join(str(part).strip() for part in command if str(part).strip())
    else:
        cmd_str = str(command or "").strip()
    label_str = str(label or "").strip()
    if cmd_str and label_str:
        return f"{label_str}:{cmd_str}"
    return cmd_str or label_str


def _format_check_key(key: tuple[str, str, str, str]) -> str:
    _rev, name, targets, cmd_or_label = key
    parts = [name or "<unnamed>"]
    if targets:
        parts.append(f"[{targets}]")
    if cmd_or_label:
        parts.append(f"({cmd_or_label})")
    return " ".join(parts)


class MaintenanceSessionTracker:
    def __init__(
        self,
        ticket_id: str = "standalone_task",
        session_id: str | None = None,
        required_checks: list | tuple | None = None,
    ):
        self.ticket_id = ticket_id
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        uid = uuid.uuid4().hex[:8]
        self.session_id = session_id or f"{ticket_id}_{ts}_{uid}"
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.is_active = True
        self.files_modified = []
        self.events = []  # Chronological event log
        self.turns = []
        self.has_unresolved_function_calls = False
        self.dispatched_calls = []
        self.required_checks = tuple(required_checks) if required_checks else ()
        self.current_revision: str | None = None
        self.check_results: dict[tuple[str, str, str, str], bool] = {}
        self.total_usage = {
            "prompt_token_count": 0,
            "candidates_token_count": 0,
            "total_token_count": 0,
        }

    def close(self):
        self.is_active = False

    def persist_session_state(
        self,
        status: str = "in_flight",
        summary: str = "",
        usage: dict | None = None,
        chat=None,
    ):
        session_folder = tickets_dir() / "sessions"
        session_folder.mkdir(parents=True, exist_ok=True)
        native_history = []
        if chat is not None:
            try:
                for item in chat.get_history():
                    if hasattr(item, "model_dump"):
                        native_history.append(item.model_dump(mode="json", by_alias=True, exclude_none=True))
                    elif isinstance(item, dict):
                        native_history.append(item)
                    else:
                        native_history.append(str(item))
            except Exception:
                pass

        # When status is outcome_unknown and no real usage was accumulated, keep usage None
        final_usage = usage
        if final_usage is None and status != "outcome_unknown":
            final_usage = self.total_usage
        elif status == "outcome_unknown" and (not usage or usage.get("total_token_count", 0) == 0):
            final_usage = None

        record = {
            "session_id": self.session_id,
            "ticket_id": self.ticket_id,
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "created_at": getattr(self, "created_at", datetime.now(timezone.utc).isoformat()),
            "model": MAINTENANCE_MODEL,
            "files_modified": self.files_modified,
            "events_count": len(self.events),
            "turns_count": len(self.turns),
            "dispatched_calls": self.dispatched_calls,
            "usage": final_usage,
            "native_history": native_history,
            "summary": summary,
        }
        filename = (
            f"{self.session_id}.json"
            if self.session_id.endswith("_session")
            else f"{self.session_id}_session.json"
        )
        (session_folder / filename).write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def record_error(self, exc: BaseException):
        """Settle session and pending in-flight calls on transport or local framework error."""
        if not getattr(self, "is_active", True):
            return
        is_unknown = is_cloud_unknown_error(exc)
        err_status = "outcome_unknown" if is_unknown else "failed"

        # Update any in-flight dispatched calls
        for call in self.dispatched_calls:
            if call.get("status") == "in_flight":
                call["status"] = err_status
                call["finished_at"] = datetime.now(timezone.utc).isoformat()
                # Preserved request fields: url, method, request_headers, request_body
                # Response fields remain None: response_headers, response_body, usage, status_code

        summary = (
            f"Cloud transport unknown outcome: {type(exc).__name__}: {exc}"
            if is_unknown
            else f"Local framework execution error: {type(exc).__name__}: {exc}"
        )
        usage_val = (
            None if is_unknown and self.total_usage.get("total_token_count", 0) == 0 else self.total_usage
        )
        self.persist_session_state(status=err_status, summary=summary, usage=usage_val)

    def record_http_request(self, request: httpx.Request):
        if not getattr(self, "is_active", True):
            return
        turn_idx = len(self.dispatched_calls) + 1
        req_body = None
        try:
            req_bytes = request.read()
            if req_bytes:
                try:
                    req_body = json.loads(req_bytes.decode("utf-8", errors="replace"))
                except Exception:
                    req_body = req_bytes.decode("utf-8", errors="replace")
        except Exception:
            pass

        entry = {
            "turn": turn_idx,
            "dispatched_at": datetime.now(timezone.utc).isoformat(),
            "url": sanitize_url(request.url),
            "method": request.method,
            "status": "in_flight",
            "request_id": id(request),
            "request_headers": sanitize_headers(getattr(request, "headers", {})),
            "request_body": req_body,
            "response_headers": None,
            "response_body": None,
            "modelVersion": None,
            "reported_model": "unknown",
            "usage": None,
            "status_code": None,
            "finished_at": None,
        }
        self.dispatched_calls.append(entry)
        self.persist_session_state(status="in_flight")

    def record_http_response(self, response: httpx.Response):
        if not getattr(self, "is_active", True):
            return
        # Match entry by request id if available
        entry = None
        req = getattr(response, "request", None)
        if req is not None:
            for e in reversed(self.dispatched_calls):
                if e.get("request_id") == id(req):
                    entry = e
                    break
        if entry is None and self.dispatched_calls:
            entry = self.dispatched_calls[-1]
        if entry is None:
            return

        entry["finished_at"] = datetime.now(timezone.utc).isoformat()
        entry["status_code"] = response.status_code
        entry["response_headers"] = sanitize_headers(getattr(response, "headers", {}))

        resp_body = None
        try:
            resp_bytes = response.read()
            if resp_bytes:
                try:
                    resp_body = json.loads(resp_bytes.decode("utf-8", errors="replace"))
                except Exception:
                    resp_body = resp_bytes.decode("utf-8", errors="replace")
        except Exception:
            pass

        entry["response_body"] = resp_body

        if isinstance(resp_body, dict):
            reported_model = (
                resp_body.get("modelVersion")
                or resp_body.get("model")
                or resp_body.get("model_version")
                or getattr(response, "headers", {}).get("x-goog-model-version")
            )
            entry["modelVersion"] = reported_model
            entry["reported_model"] = reported_model if reported_model is not None else "unknown"

            usage = resp_body.get("usageMetadata") or resp_body.get("usage") or {}
            prompt_tokens = usage.get("promptTokenCount") or usage.get("prompt_token_count") or 0
            candidates_tokens = usage.get("candidatesTokenCount") or usage.get("candidates_token_count") or 0
            total_tokens = (
                usage.get("totalTokenCount")
                or usage.get("total_token_count")
                or (prompt_tokens + candidates_tokens)
            )

            entry["usage"] = {
                "prompt_token_count": prompt_tokens,
                "candidates_token_count": candidates_tokens,
                "total_token_count": total_tokens,
            }
            self.total_usage["prompt_token_count"] += prompt_tokens
            self.total_usage["candidates_token_count"] += candidates_tokens
            self.total_usage["total_token_count"] += total_tokens
            entry["status"] = "completed" if 200 <= response.status_code < 300 else "failed"
        else:
            entry["modelVersion"] = None
            entry["reported_model"] = "unknown"
            entry["status"] = "unparsed"

        self.persist_session_state(status="in_flight")

    def _event_check_key(self, chk: dict) -> tuple[str, str, str, str]:
        rev = str(chk.get("revision") or chk.get("fingerprint") or "").strip()
        name = _normalize_check_name(chk.get("check"))
        targets = _normalize_check_targets(chk.get("targets"))
        cmd_or_label = _normalize_command_or_label(chk.get("command"), chk.get("label"))
        return (rev, name, targets, cmd_or_label)

    def _matches_required_check(self, key: tuple[str, str, str, str], spec) -> bool:
        _rev, name, targets, cmd_or_label = key
        if isinstance(spec, str):
            return name == _normalize_check_name(spec)
        if isinstance(spec, tuple):
            if len(spec) == 1:
                return name == _normalize_check_name(spec[0])
            if len(spec) == 2:
                return name == _normalize_check_name(spec[0]) and targets == _normalize_check_targets(spec[1])
            if len(spec) >= 3:
                return (
                    name == _normalize_check_name(spec[0])
                    and targets == _normalize_check_targets(spec[1])
                    and cmd_or_label == _normalize_command_or_label(spec[2])
                )
            return False
        if isinstance(spec, dict):
            if not any(field in spec for field in ("check", "targets", "command", "label")):
                return False
            if "check" in spec and name != _normalize_check_name(spec.get("check")):
                return False
            if "targets" in spec and targets != _normalize_check_targets(spec.get("targets")):
                return False
            if "command" in spec or "label" in spec:
                expected_cmd = _normalize_command_or_label(spec.get("command"), spec.get("label"))
                if cmd_or_label != expected_cmd:
                    return False
            return True
        return False

    def _format_required_spec(self, spec) -> str:
        if isinstance(spec, str):
            return _normalize_check_name(spec)
        if isinstance(spec, tuple):
            name = _normalize_check_name(spec[0]) if len(spec) >= 1 else ""
            targets = _normalize_check_targets(spec[1]) if len(spec) >= 2 else ""
            cmd_or_label = _normalize_command_or_label(spec[2]) if len(spec) >= 3 else ""
            return _format_check_key(("", name, targets, cmd_or_label))
        if isinstance(spec, dict):
            return _format_check_key(
                (
                    "",
                    _normalize_check_name(spec.get("check")),
                    _normalize_check_targets(spec.get("targets")),
                    _normalize_command_or_label(spec.get("command"), spec.get("label")),
                )
            )
        return str(spec)

    def record_check(
        self,
        check: str,
        *,
        targets: str | list[str] | tuple[str, ...] = "",
        passed: bool,
        revision: str | None = None,
        command: str | list[str] | tuple[str, ...] | None = None,
        label: str | None = None,
    ) -> tuple[str, str, str, str]:
        rev = (
            str(revision).strip()
            if revision is not None
            else (
                compute_workspace_source_fingerprint(self.files_modified)
                if self.files_modified
                else (self.current_revision or "")
            )
        )
        event: dict = {
            "type": "check",
            "check": check,
            "targets": targets,
            "passed": bool(passed),
            "revision": rev,
            "time": time.monotonic(),
        }
        if command is not None and command != "":
            event["command"] = command
        if label is not None and label != "":
            event["label"] = label
        self.events.append(event)
        key = self._event_check_key(event)
        self.check_results[key] = bool(passed)
        return key

    def wrap_tools(self, *, revision: str | None = None):
        def read_file(path: str) -> str:
            res = tool_read_file(path)
            self.turns.append({"tool": "read_file", "path": path, "bytes": len(res)})
            return res

        def write_file(path: str, content: str) -> str:
            res = tool_write_file(path, content)
            self.files_modified.append(path)
            rev = (
                str(revision).strip()
                if revision is not None
                else compute_workspace_source_fingerprint(self.files_modified)
            )
            self.current_revision = rev
            self.events.append({"type": "write", "path": path, "revision": rev, "time": time.monotonic()})
            self.turns.append({"tool": "write_file", "path": path, "bytes": len(content)})
            return res

        def list_files(pattern: str) -> list[str]:
            res = tool_list_files(pattern)
            self.turns.append({"tool": "list_files", "pattern": pattern, "count": len(res)})
            return res

        def run_local_check(check: str, targets: str = "") -> dict:
            rev = (
                str(revision).strip()
                if revision is not None
                else (
                    compute_workspace_source_fingerprint(self.files_modified) if self.files_modified else ""
                )
            )
            res = tool_run_local_check(check, targets)
            passed = bool(res.get("passed", False))
            self.record_check(
                check,
                targets=targets,
                passed=passed,
                revision=rev,
                command=res.get("command"),
                label=res.get("label"),
            )
            self.turns.append(
                {"tool": "run_local_check", "check": check, "targets": targets, "passed": passed}
            )
            return res

        return [read_file, write_file, list_files, run_local_check]

    def is_verified_fix(
        self,
        required_checks: list | tuple | None = None,
        expected_revision: str | None = None,
    ) -> tuple[bool, str]:
        if self.has_unresolved_function_calls:
            return False, "Automatic function calling stopped with pending unresolved function calls."

        if not self.files_modified:
            return False, "No source files were modified (text-only response without code fix)."

        write_indices = [i for i, ev in enumerate(self.events) if ev.get("type") == "write"]
        if not write_indices:
            return False, "No write event was recorded for modified files."

        # Locate the last write event and its revision/fingerprint
        last_write_idx = write_indices[-1]
        last_write = self.events[last_write_idx]
        target_revision = (
            str(expected_revision).strip()
            if expected_revision is not None
            else str(last_write.get("revision") or last_write.get("fingerprint") or "").strip()
        )
        checks_after = [ev for ev in self.events[last_write_idx + 1 :] if ev.get("type") == "check"]

        if not checks_after:
            return (
                False,
                "Files were modified after checks, but no offline checks were executed on latest source.",
            )

        # Retain latest result per (revision_or_fingerprint, check, targets, command_or_label)
        # so a passing check on a different target/command/revision never overwrites an earlier failure.
        latest_status_by_key: dict[tuple[str, str, str, str], bool] = {}
        mismatched_revisions: list[str] = []
        for chk in checks_after:
            key = self._event_check_key(chk)
            chk_rev = key[0]
            if chk_rev != target_revision:
                mismatched_revisions.append(chk_rev or "<missing>")
                continue
            latest_status_by_key[key] = bool(chk.get("passed", False))

        if not latest_status_by_key:
            revs = ", ".join(sorted(set(mismatched_revisions)))
            return (
                False,
                f"Offline checks do not match the latest write revision/fingerprint "
                f"({target_revision or '<missing>'}; got {revs}).",
            )

        failed_checks = [_format_check_key(key) for key, passed in latest_status_by_key.items() if not passed]
        if failed_checks:
            return False, f"Local offline checks failed: {', '.join(failed_checks)}"

        effective_required = self.required_checks if required_checks is None else tuple(required_checks)
        if effective_required:
            passing_keys = [key for key, passed in latest_status_by_key.items() if passed]
            missing_required = [
                self._format_required_spec(spec)
                for spec in effective_required
                if not any(self._matches_required_check(key, spec) for key in passing_keys)
            ]
            if missing_required:
                return False, f"Missing required offline checks: {', '.join(missing_required)}"

        return True, "Code modified and verified with passing offline checks."

    def save_session_receipt(
        self,
        summary: str,
        status: str,
        usage: dict | None = None,
        chat=None,
    ):
        self.persist_session_state(status=status, summary=summary, usage=usage, chat=chat)


def check_active_analysis_runs() -> list[str]:
    """Check if any video analysis runs are currently active to avoid disruptions."""
    active_runs = []
    try:
        with connect() as db:
            rows = db.execute(
                "SELECT id, state FROM analysis_runs WHERE state IN ('analyzing', 'uploading', 'preparing')"
            ).fetchall()
            for r in rows:
                active_runs.append(f"{r['id']} ({r['state']})")
    except Exception:
        pass
    return active_runs


def get_vertex_client_and_model(
    tracker: MaintenanceSessionTracker | None = None,
    transport: httpx.BaseTransport | None = None,
):
    """Build an official Google Gen AI Client using the project's isolated ADC settings and HTTP hooks."""
    from google import genai
    from google.genai import types

    from scripts.vertex_cloud import load_settings

    # Reuse validated project and ADC without changing the legacy workflow's model.
    settings = {**load_settings(), "model": MAINTENANCE_MODEL}
    creds = load_isolated_adc_credentials(settings)

    timeout_cfg = httpx.Timeout(
        read=READ_TIMEOUT_SECONDS,
        connect=CONNECT_TIMEOUT_SECONDS,
        write=WRITE_TIMEOUT_SECONDS,
        pool=POOL_TIMEOUT_SECONDS,
    )

    def retain_timeout(request: httpx.Request):
        request.extensions["timeout"] = timeout_cfg.as_dict()

    request_hooks = [retain_timeout]
    response_hooks = []
    if tracker is not None:
        request_hooks.append(tracker.record_http_request)
        response_hooks.append(tracker.record_http_response)

    httpx_client = httpx.Client(
        transport=transport,
        event_hooks={"request": request_hooks, "response": response_hooks},
        timeout=timeout_cfg,
    )

    client = genai.Client(
        enterprise=True,
        project=settings["project_id"],
        location=settings.get("location", "global"),
        credentials=creds,
        http_options=types.HttpOptions(
            httpx_client=httpx_client,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    return client, settings


def detach_tracker_from_client(client, tracker: MaintenanceSessionTracker):
    """Detach tracker HTTP hooks from the underlying httpx client of a genai.Client or httpx.Client."""
    if client is None or tracker is None:
        return
    api_client = getattr(client, "_api_client", None)
    httpx_c = (
        getattr(api_client, "_httpx_client", None)
        or getattr(client, "_httpx_client", None)
        or getattr(client, "httpx_client", None)
        or (client if isinstance(client, httpx.Client) else None)
    )
    if httpx_c is not None and hasattr(httpx_c, "event_hooks"):
        req_hooks = httpx_c.event_hooks.get("request", [])
        while tracker.record_http_request in req_hooks:
            req_hooks.remove(tracker.record_http_request)
        resp_hooks = httpx_c.event_hooks.get("response", [])
        while tracker.record_http_response in resp_hooks:
            resp_hooks.remove(tracker.record_http_response)


def attach_tracker_to_client(client, tracker: MaintenanceSessionTracker):
    """Attach tracker HTTP hooks to the underlying httpx client of a genai.Client or httpx.Client."""
    if client is None or tracker is None:
        return
    api_client = getattr(client, "_api_client", None)
    httpx_c = (
        getattr(api_client, "_httpx_client", None)
        or getattr(client, "_httpx_client", None)
        or getattr(client, "httpx_client", None)
        or (client if isinstance(client, httpx.Client) else None)
    )
    if httpx_c is not None and hasattr(httpx_c, "event_hooks"):
        req_hooks = httpx_c.event_hooks.setdefault("request", [])

        # Detach any inactive or prior MaintenanceSessionTracker callbacks to protect shared client
        def is_other_tracker_hook(hook) -> bool:
            owner = getattr(hook, "__self__", None)
            return isinstance(owner, MaintenanceSessionTracker) and owner is not tracker

        req_hooks[:] = [h for h in req_hooks if not is_other_tracker_hook(h)]
        if tracker.record_http_request not in req_hooks:
            req_hooks.append(tracker.record_http_request)

        resp_hooks = httpx_c.event_hooks.setdefault("response", [])
        resp_hooks[:] = [h for h in resp_hooks if not is_other_tracker_hook(h)]
        if tracker.record_http_response not in resp_hooks:
            resp_hooks.append(tracker.record_http_response)


INDEPENDENT_REVIEW_SYSTEM_INSTRUCTION = """You are the Independent Gemini Helium Maintenance Reviewer.
Your role is to semantically review proposed engineering fixes and local verification evidence.

Operating Guardrails:
1. You operate strictly in a read-only context. You can only inspect code using read_file or list_files.
2. You never write code, never execute shell commands, and never alter review gates.
3. Review criteria:
   - Does the fix address the root cause specified in the ticket?
   - Did the author modify the actual code and pass appropriate offline checks (e.g. pytest/lint)?
   - Are there any unauthorized changes, bypasses of human review, or fabricated check results?
4. Output Schema: You must return a pure JSON object:
   {
     "decision": "approved" | "rejected",
     "feedback": "Factual explanation of approval or specific reasons for rejection",
     "findings": ["list", "of", "findings"]
   }
"""


def wrap_readonly_tools(tracker: MaintenanceSessionTracker | None = None):
    def read_file(path: str) -> str:
        res = tool_read_file(path)
        if tracker is not None:
            tracker.turns.append({"tool": "read_file", "path": path, "bytes": len(res)})
        return res

    def list_files(pattern: str) -> list[str]:
        res = tool_list_files(pattern)
        if tracker is not None:
            tracker.turns.append({"tool": "list_files", "pattern": pattern, "count": len(res)})
        return res

    return [read_file, list_files]


def run_independent_review(
    ticket: dict,
    maintenance_summary: str,
    files_modified: list[str],
    client=None,
    tracker: MaintenanceSessionTracker | None = None,
) -> dict:
    """Run semantic review using an independent read-only Gemini Helium context."""
    from google.genai import types

    review_tracker = tracker or MaintenanceSessionTracker(f"{ticket.get('ticket_id', 'ticket')}_review")
    if client is None:
        client, _ = get_vertex_client_and_model(review_tracker)
    else:
        attach_tracker_to_client(client, review_tracker)

    tools = wrap_readonly_tools(review_tracker)
    config = types.GenerateContentConfig(
        system_instruction=INDEPENDENT_REVIEW_SYSTEM_INSTRUCTION,
        tools=tools,
        temperature=0.1,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            disable=False,
            maximum_remote_calls=DEFAULT_AFC_MAX_REMOTE_CALLS,
        ),
    )

    review_prompt = f"""Please review the engineering fix for ticket: {ticket.get("ticket_id")}
Fingerprint: {ticket.get("fingerprint")}
Error Type: {ticket.get("error_type")}
Error Message: {ticket.get("error_message")}
Sanitized Traceback:
{ticket.get("sanitized_traceback")}

Maintenance Fix Summary:
{maintenance_summary}

Files Modified:
{json.dumps(files_modified, indent=2)}

Please inspect the source and verify whether the solution is sound.
Return your verdict in the required JSON format: {{"decision": "approved"|"rejected", "feedback": "...", "findings": [...]}}.
"""

    try:
        chat = client.chats.create(model=MAINTENANCE_MODEL, config=config)
        response = chat.send_message(review_prompt)
        raw_text = getattr(response, "text", None)
        resp_text = ("" if raw_text is None else str(raw_text)).strip()

        decision = "rejected"
        feedback = "Failed to parse reviewer response."
        findings = []
        try:
            json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", resp_text, re.DOTALL)
            raw_json = json_match[1] if json_match else resp_text
            parsed = json.loads(raw_json)
            decision = parsed.get("decision", "rejected").lower()
            feedback = parsed.get("feedback", "")
            findings = parsed.get("findings", [])
        except Exception as exc:
            feedback = f"Reviewer output format invalid: {exc}\nRaw: {resp_text[:500]}"

        review_tracker.save_session_receipt(
            summary=f"Independent Review: {decision.upper()} - {feedback}",
            status="completed",
            usage=review_tracker.total_usage,
            chat=chat,
        )

        return {
            "decision": decision,
            "feedback": feedback,
            "findings": findings,
            "raw_response": resp_text,
            "usage": review_tracker.total_usage,
        }
    except Exception as exc:
        review_tracker.record_error(exc)
        raise
    finally:
        review_tracker.close()
        detach_tracker_from_client(client, review_tracker)


def build_ticket_prompt(ticket: dict) -> str:
    """Build an engineering maintenance prompt from a sanitized ticket."""
    context_str = json.dumps(ticket.get("source_context", {}), indent=2, ensure_ascii=False)
    return f"""An unhandled engineering framework error occurred in the repository. Please diagnose and resolve it.

Ticket ID: {ticket.get("ticket_id")}
Fingerprint: {ticket.get("fingerprint")}
Error Type: {ticket.get("error_type")}
Error Message: {ticket.get("error_message")}

Context:
{context_str}

Sanitized Traceback:
{ticket.get("sanitized_traceback")}

Instructions:
1. Use `read_file` to inspect the source file and line where the error occurred.
2. Determine the bug and write the minimal correct fix using `write_file`.
3. Use `run_local_check` with check='pytest' (and target tests) and check='lint' to verify the fix.
4. Report your final diagnosis, the modified files, and test results.
"""


def run_gemini_maintenance(
    prompt: str,
    tracker: MaintenanceSessionTracker | None = None,
    client=None,
    dry_run: bool = False,
) -> dict:
    """Execute a maintenance task with Gemini Helium using automatic function calling."""
    if dry_run:
        return {
            "model": MAINTENANCE_MODEL,
            "status": "dry_run_success",
            "summary": "Dry run completed without contacting cloud model.",
            "usage": {"prompt_token_count": 0, "candidates_token_count": 0, "total_token_count": 0},
            "verified": False,
        }

    from google.genai import types

    session_tracker = tracker or MaintenanceSessionTracker("standalone_task")

    if client is None:
        client, _ = get_vertex_client_and_model(session_tracker)
    else:
        attach_tracker_to_client(client, session_tracker)

    tools = session_tracker.wrap_tools()
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        tools=tools,
        temperature=0.2,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            disable=False,
            maximum_remote_calls=DEFAULT_AFC_MAX_REMOTE_CALLS,
        ),
    )

    try:
        chat = client.chats.create(model=MAINTENANCE_MODEL, config=config)
        response = chat.send_message(prompt)

        # Check for unfinished function calls in response candidates
        for cand in getattr(response, "candidates", []) or []:
            content = getattr(cand, "content", None)
            for part in getattr(content, "parts", []) or []:
                if getattr(part, "function_call", None) is not None:
                    session_tracker.has_unresolved_function_calls = True

        # If HTTP hooks did not record tokens, fallback to response usage metadata
        if session_tracker.total_usage["total_token_count"] == 0:
            usage = getattr(response, "usage_metadata", None)
            p_count = getattr(usage, "prompt_token_count", 0) or 0
            c_count = getattr(usage, "candidates_token_count", 0) or 0
            t_count = getattr(usage, "total_token_count", 0) or (p_count + c_count)
            session_tracker.total_usage = {
                "prompt_token_count": p_count,
                "candidates_token_count": c_count,
                "total_token_count": t_count,
            }

        verified, verification_msg = session_tracker.is_verified_fix()
        raw_text = getattr(response, "text", None)
        response_text = "" if raw_text is None else str(raw_text)
        summary = f"{verification_msg}\nResponse: {response_text}".strip()

        receipt_status = (
            "incomplete"
            if session_tracker.has_unresolved_function_calls
            else ("resolved" if verified else "failed")
        )

        session_tracker.save_session_receipt(
            summary=summary,
            status=receipt_status,
            usage=session_tracker.total_usage,
            chat=chat,
        )

        return {
            "model": MAINTENANCE_MODEL,
            "status": "incomplete"
            if session_tracker.has_unresolved_function_calls
            else ("completed" if verified else "failed"),
            "verified": verified,
            "verification_message": verification_msg,
            "response_text": response_text,
            "usage": session_tracker.total_usage,
        }
    except Exception as exc:
        session_tracker.record_error(exc)
        raise
    finally:
        session_tracker.close()
        detach_tracker_from_client(client, session_tracker)


def process_single_ticket(ticket_id: str, client=None, dry_run: bool = False) -> dict:
    """Process a single engineering ticket with attempt increment and loop prevention."""
    ticket = load_ticket(ticket_id)
    if not ticket:
        raise FileNotFoundError(f"Ticket {ticket_id} not found.")

    if ticket.get("status") in {"resolved", "ignored", "outcome_unknown"}:
        print(f"Ticket {ticket_id} is already {ticket['status']}. Skipping.")
        return ticket

    run_id = (ticket.get("source_context") or {}).get("run_id")
    if is_baselined_historical_fault(
        ticket.get("error_type", ""),
        fingerprint=ticket.get("fingerprint"),
        run_id=run_id,
        error_message=ticket.get("error_message", ""),
    ):
        print(f"Ticket {ticket_id} belongs to established historical baseline. Marking as ignored.")
        return update_ticket(
            ticket_id,
            status="ignored",
            resolution_summary="Historical fault already registered in baseline; false dispatch prevented.",
        )

    if dry_run:
        prompt = build_ticket_prompt(ticket)
        res = run_gemini_maintenance(prompt, dry_run=True)
        print(f"[DRY-RUN] Simulated maintenance for ticket {ticket_id}. Status remains {ticket['status']}.")
        return {**ticket, "dry_run_simulation": res}

    current_attempts = ticket.get("attempts_count", 0)
    max_attempts = ticket.get("max_attempts", DEFAULT_MAX_ATTEMPTS)
    if current_attempts >= max_attempts:
        print(f"Ticket {ticket_id} reached max attempts ({max_attempts}). Marking as pending_human_review.")
        return update_ticket(ticket_id, status="pending_human_review")

    # Update to in_progress and increment attempt count before dispatch
    update_ticket(ticket_id, status="in_progress", attempts_count=current_attempts + 1)
    prompt = build_ticket_prompt(ticket)
    tracker = MaintenanceSessionTracker(ticket_id)

    print(f"Processing ticket {ticket_id} (Attempt {current_attempts + 1}/{max_attempts})...")
    try:
        result = run_gemini_maintenance(prompt, tracker=tracker, client=client, dry_run=False)
        verified = result.get("verified", False)
        resp_text = result.get("response_text") or ""
        verif_msg = result.get("verification_message") or ""
        summary = f"{verif_msg}\n{resp_text}".strip()

        if verified:
            # Code verified with local checks. Trigger independent Gemini read-only review
            print(f"Code verified with local checks. Triggering independent Gemini review for {ticket_id}...")
            review_result = run_independent_review(
                ticket,
                summary,
                tracker.files_modified,
                client=client,
            )
            review_decision = review_result.get("decision")
            review_feedback = review_result.get("feedback", "")

            if review_decision == "approved":
                updated = update_ticket(
                    ticket_id,
                    status="resolved",
                    resolution_summary=f"{summary}\nIndependent Review: APPROVED - {review_feedback}"[:4000],
                    last_usage=result.get("usage"),
                )
                print(f"Ticket {ticket_id} successfully verified and APPROVED by independent review.")
                return updated

            print(f"Ticket {ticket_id} independent review REJECTED: {review_feedback}")
            # Review rejected: feed feedback into correction round if attempts remain
            if (current_attempts + 1) < max_attempts:
                correction_prompt = f"""The independent Gemini maintenance reviewer evaluated your proposed patch and REJECTED it.

Reviewer Feedback:
{review_feedback}

Please carefully re-inspect the code using `read_file`, correct the defects using `write_file`, re-verify the fix using `run_local_check`, and provide the updated solution.
"""
                print(f"Submitting correction round for ticket {ticket_id} based on reviewer feedback...")
                update_ticket(ticket_id, attempts_count=current_attempts + 2)
                corr_tracker = MaintenanceSessionTracker(f"{ticket_id}_corr")
                corr_result = run_gemini_maintenance(
                    correction_prompt, tracker=corr_tracker, client=client, dry_run=False
                )
                corr_verified = corr_result.get("verified", False)
                corr_resp_text = corr_result.get("response_text") or ""
                corr_verif_msg = corr_result.get("verification_message") or ""
                corr_summary = f"{corr_verif_msg}\n{corr_resp_text}".strip()

                if corr_verified:
                    corr_review = run_independent_review(
                        ticket,
                        corr_summary,
                        corr_tracker.files_modified,
                        client=client,
                    )
                    if corr_review.get("decision") == "approved":
                        updated = update_ticket(
                            ticket_id,
                            status="resolved",
                            resolution_summary=f"{corr_summary}\nIndependent Review: APPROVED after correction - {corr_review.get('feedback')}"[
                                :4000
                            ],
                            last_usage=corr_result.get("usage"),
                        )
                        print(f"Ticket {ticket_id} resolved after correction and review approval.")
                        return updated

            new_status = "failed" if (current_attempts + 1) >= max_attempts else "pending_human_review"
            updated = update_ticket(
                ticket_id,
                status=new_status,
                resolution_summary=f"Independent review rejected fix: {review_feedback}"[:4000],
                last_usage=result.get("usage"),
            )
            print(f"Ticket {ticket_id} not resolved: review rejected ({review_feedback})")
            return updated
        else:
            new_status = "failed" if (current_attempts + 1) >= max_attempts else "pending_human_review"
            updated = update_ticket(
                ticket_id,
                status=new_status,
                resolution_summary=f"Fix verification failed: {result.get('verification_message')}",
                last_usage=result.get("usage"),
            )
            print(f"Ticket {ticket_id} not resolved: {result.get('verification_message')}")
            return updated

    except Exception as exc:
        if getattr(tracker, "is_active", False):
            try:
                tracker.record_error(exc)
                tracker.close()
                detach_tracker_from_client(client, tracker)
            except Exception:
                pass
        if is_cloud_unknown_error(exc):
            print(
                f"Maintenance attempt for ticket {ticket_id} encountered unknown cloud transport outcome: {exc}"
            )
            return update_ticket(
                ticket_id,
                status="outcome_unknown",
                resolution_summary=f"Cloud transport unknown outcome: {type(exc).__name__}: {exc}",
            )
        else:
            print(f"Maintenance attempt for ticket {ticket_id} failed with local framework error: {exc}")
            new_status = "failed" if (current_attempts + 1) >= max_attempts else "pending_human_review"
            return update_ticket(
                ticket_id,
                status=new_status,
                resolution_summary=f"Local framework execution error: {type(exc).__name__}: {exc}",
            )


def sync_unhandled_framework_failures_from_db() -> list[str]:
    """Scan persisted database runs for unhandled framework failures and create maintenance tickets."""
    created_ticket_ids = []

    try:
        with connect() as db:
            rows = db.execute("SELECT id, state, record FROM analysis_runs WHERE state='failed'").fetchall()
            for r in rows:
                run_id = r["id"]
                rec = json.loads(r["record"]) if r["record"] else {}
                err_type = normalize_error_type(rec.get("error_type"))
                err_msg = rec.get("error_message") or ""

                # Exclusion filters
                if err_type in {
                    "RUN_CANCELLED",
                    "RUN_UNKNOWN_SCOPE",
                    "USAGE_UNKNOWN",
                    "RUN_BUDGET_PAUSED",
                    "REQUIRES_REVIEW",
                    "OUTPUT_REVIEW_REQUIRED",
                    "target_clip_count_not_met",
                }:
                    continue
                if "人审" in err_msg or "取消" in err_msg or "数量目标未达标" in err_msg:
                    continue

                if is_baselined_historical_fault(err_type, run_id=run_id, error_message=err_msg):
                    continue

                tb = (
                    rec.get("traceback")
                    or f'File "analysis_runs", line 1, in {run_id}\n{err_type}: {err_msg}'
                )
                ticket = create_ticket(
                    error_type=err_type,
                    error_message=err_msg,
                    raw_traceback=tb,
                    source_context={"component": "database_sync", "run_id": run_id},
                )
                if ticket and ticket.get("created"):
                    created_ticket_ids.append(ticket["ticket_id"])
    except Exception:
        pass
    return created_ticket_ids


def process_all_open_tickets(client=None, dry_run: bool = False) -> int:
    """Process all currently open engineering tickets."""
    sync_unhandled_framework_failures_from_db()
    tickets = list_open_tickets()
    if not tickets:
        print("No open maintenance tickets to process.")
        return 0

    print(f"Found {len(tickets)} open maintenance ticket(s).")
    processed = 0
    for t in tickets:
        process_single_ticket(t["ticket_id"], client=client, dry_run=dry_run)
        processed += 1
    return processed


def watch_tickets(interval_seconds: int = 10, dry_run: bool = False) -> None:
    """Lightweight ticket listener.

    Polls for new engineering tickets. Does not invoke the model when no tickets are present,
    preventing idle paid consumption.
    """
    pid = os.getpid()
    print(f"Gemini Maintainer Watcher started (PID: {pid}).")
    print(f"Polling directory: {tickets_dir()} every {interval_seconds}s. Model: {MAINTENANCE_MODEL}.")
    print("Press Ctrl+C to stop.")

    client = None
    if not dry_run:
        try:
            client, _ = get_vertex_client_and_model()
            print("Vertex AI Client connected with locked model gemini-helium.")
        except Exception as exc:
            print(f"Warning: Client pre-check deferred until first ticket: {exc}")

    try:
        while True:
            active = check_active_analysis_runs()
            if active:
                pass

            # Sync any new failed runs from DB into tickets
            sync_unhandled_framework_failures_from_db()

            open_tickets = list_open_tickets()
            if open_tickets:
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] Detected {len(open_tickets)} open ticket(s). Dispatching to Gemini..."
                )
                if not dry_run and client is None:
                    try:
                        client, _ = get_vertex_client_and_model()
                    except Exception as exc:
                        print(f"Warning: Client connection failed before dispatch: {exc}")
                for ticket in open_tickets:
                    process_single_ticket(ticket["ticket_id"], client=client, dry_run=dry_run)
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        print("\nWatcher stopped by user.")


def establish_baseline() -> int:
    """Record all existing historical failures as baseline to avoid reprocessing past issues."""
    baseline_fps = set()
    try:
        with connect() as db:
            rows = db.execute(
                "SELECT id, state, record FROM analysis_runs WHERE state IN ('failed', 'outcome_unknown')"
            ).fetchall()
            for r in rows:
                rec = json.loads(r["record"]) if r["record"] else {}
                err_type = normalize_error_type(rec.get("error_type"))
                err_msg = rec.get("error_message") or ""
                fp = compute_fingerprint(err_type, f"run:{r['id']}:{err_msg[:100]}")
                baseline_fps.add(fp)
                # Maintain compatibility with already-registered legacy historical fingerprints
                legacy_fp = compute_fingerprint("HistoricalFailure", f"run:{r['id']}:{err_msg[:100]}")
                baseline_fps.add(legacy_fp)
    except Exception:
        pass

    for tf in tickets_dir().glob("ticket-*.json"):
        try:
            data = json.loads(tf.read_text(encoding="utf-8"))
            if data.get("fingerprint"):
                baseline_fps.add(data["fingerprint"])
        except Exception:
            pass

    added = initialize_history_baseline(sorted(baseline_fps))
    print(f"Baseline established with {len(get_baseline_fingerprints())} fingerprints ({added} newly added).")
    return added


def main():
    parser = argparse.ArgumentParser(description="Gemini Helium Engineering Maintenance Agent")
    parser.add_argument("--task", type=str, help="Execute a one-off engineering maintenance task via Gemini")
    parser.add_argument("--ticket", type=str, help="Process a specific ticket ID")
    parser.add_argument("--process-tickets", action="store_true", help="Process all open tickets once")
    parser.add_argument(
        "--watch", action="store_true", help="Run lightweight polling watcher for new tickets"
    )
    parser.add_argument(
        "--interval", type=int, default=10, help="Polling interval in seconds for --watch (default: 10)"
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Record historical failures as baseline to prevent dispatching old issues",
    )
    parser.add_argument(
        "--list-tickets", action="store_true", help="List all maintenance tickets and their status"
    )
    parser.add_argument(
        "--status", action="store_true", help="Show maintainer configuration and system status"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Perform offline dry-run without invoking cloud model"
    )

    args = parser.parse_args()

    if args.baseline:
        establish_baseline()
        return 0

    if args.status:
        active = check_active_analysis_runs()
        baseline_fps = get_baseline_fingerprints()
        open_tk = list_open_tickets()
        print("=== Gemini Engineering Maintainer Status ===")
        print(f"PID: {os.getpid()}")
        print(f"Locked Model: {MAINTENANCE_MODEL}")
        print(f"Tickets Directory: {tickets_dir()}")
        print(f"Baseline Fingerprints: {len(baseline_fps)}")
        print(f"Open Tickets Pending: {len(open_tk)}")
        print(f"Active Video Analysis Runs: {', '.join(active) if active else 'None'}")
        return 0

    if args.list_tickets:
        tickets = []
        for f in sorted(tickets_dir().glob("ticket-*.json")):
            try:
                tickets.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                pass
        print(f"Total tickets: {len(tickets)}")
        for t in tickets:
            print(
                f"- {t.get('ticket_id')} [{t.get('status')}]: {t.get('error_type')} - {t.get('error_message')[:60]} (attempts: {t.get('attempts_count')}/{t.get('max_attempts')})"
            )
        return 0

    if args.ticket:
        process_single_ticket(args.ticket, dry_run=args.dry_run)
        return 0

    if args.process_tickets:
        process_all_open_tickets(dry_run=args.dry_run)
        return 0

    if args.task:
        print(f"Executing maintenance task: {args.task}")
        res = run_gemini_maintenance(args.task, dry_run=args.dry_run)
        print("Maintenance Result:")
        print(res.get("response_text", res.get("summary")))
        return 0

    if args.watch:
        watch_tickets(interval_seconds=args.interval, dry_run=args.dry_run)
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
