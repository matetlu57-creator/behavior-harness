"""Engineering repair classification, scope guards, circuit breaker, worktrees, and acceptance gates."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FAULT_RATE_LIMIT_OR_NETWORK = "rate_limit_or_network"
FAULT_SCHEMA_INVALID = "schema_invalid"
FAULT_REPRODUCIBLE_CODE_DEFECT = "reproducible_code_defect"
FAULT_BEHAVIOR_DISAGREEMENT = "behavior_disagreement"

CANONICAL_FAULT_CLASSES = frozenset(
    {
        FAULT_RATE_LIMIT_OR_NETWORK,
        FAULT_SCHEMA_INVALID,
        FAULT_REPRODUCIBLE_CODE_DEFECT,
        FAULT_BEHAVIOR_DISAGREEMENT,
    }
)

_UNKNOWN_OUTCOME_CODES = frozenset(
    {
        "USAGE_UNKNOWN",
        "RUN_UNKNOWN_SCOPE",
        "OUTCOME_UNKNOWN",
    }
)

_RATE_OR_NETWORK_CODES = frozenset(
    {
        "RATE_LIMITED",
        "RESOURCE_EXHAUSTED",
        "NETWORK_ERROR",
        "TIMEOUT",
        "SERVICE_UNAVAILABLE",
    }
)

_SCHEMA_CODES = frozenset(
    {
        "SCHEMA_INVALID",
        "INVALID_OUTPUT",
        "VALIDATION_ERROR",
    }
)

_BEHAVIOR_CODES = frozenset(
    {
        "BEHAVIOR_DISAGREEMENT",
        "REQUIRES_REVIEW",
    }
)

_RATE_OR_NETWORK_STATUSES = frozenset({408, 429, 502, 503, 504})

_RATE_OR_NETWORK_ERROR_TYPES = frozenset(
    {
        "ratelimiterror",
        "toomanyrequests",
        "serviceunavailable",
        "badgateway",
        "gatewaytimeout",
        "timeouterror",
        "timeout",
        "connectionerror",
        "connectionreseterror",
        "connectionabortederror",
        "connectionrefusederror",
        "networkerror",
        "httperror",
        "remotedisconnected",
        "resourceexhausted",
    }
)

_RATE_OR_NETWORK_MSG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?<![a-z0-9_])("
        r"rate[\s_\-]?limit(?:ed|ing)?|resource[\s_\-]?exhausted|"
        r"service[\s_\-]?unavailable|bad[\s_\-]?gateway|gateway[\s_\-]?timeout|"
        r"too many requests|timed[\s_\-]?out|timeout(?:error)?|"
        r"connection(?:error| reset| aborted| refused)|"
        r"network[\s_\-]?(?:error|timeout|unreachable|unavailable|reset|failure|issue)|"
        r"remotedisconnected"
        r")(?![a-z0-9_])"
    ),
    re.compile(r"\b(?:http|status|code|error|response)\s*[:=]?\s*(?:408|429|502|503|504)\b"),
    re.compile(
        r"\b(?:408|429|502|503|504)\s+"
        r"(?:too many requests|request timeout|bad gateway|service unavailable|"
        r"gateway timeout|transient|error|timeout|rate limit)\b"
    ),
)

_PROTECTED_REPO_PATHS: dict[str, str] = {
    "src/mouse_harness/engineering_repair.py": "acceptance_gate",
    "scripts/gemini_maintainer.py": "acceptance_gate",
    "scripts/validate_repository.py": "acceptance_gate",
    "scripts/run_quality.py": "acceptance_gate",
    "scripts/vertex_cloud.py": "auth",
    "src/mouse_harness/analysis_worker.py": "billing_budget_ledger",
    "src/mouse_harness/harness_session.py": "billing_budget_ledger",
    "src/mouse_harness/behavior_test.py": "billing_budget_ledger",
    "src/mouse_harness/conversation_store.py": "billing_budget_ledger",
    "src/mouse_harness/autonomous_agent.py": "billing_budget_ledger",
}

_PROTECTED_DIR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("data/", "raw_data"),
    ("reference/", "raw_data"),
    ("secrets/", "credentials"),
    (".secrets/", "credentials"),
    ("credentials/", "credentials"),
    ("raw_data/", "raw_data"),
    ("raw_videos/", "raw_data"),
)

_PROTECTED_EXACT_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".env", "credentials"),
    (".pem", "credentials"),
    (".key", "credentials"),
    (".p12", "credentials"),
    (".pfx", "credentials"),
    (".sqlite", "raw_data"),
    (".sqlite3", "raw_data"),
    (".db", "raw_data"),
    (".mp4", "raw_data"),
    (".avi", "raw_data"),
    (".mov", "raw_data"),
    (".mkv", "raw_data"),
)

_PROTECTED_FILENAMES: dict[str, str] = {
    "tracks.json": "raw_data",
    "service_account.json": "credentials",
    "credentials.json": "credentials",
    "run_quality.py": "acceptance_gate",
    "harness.sqlite3": "raw_data",
}

_PROTECTED_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|[_\-\.])(auth|oauth|authn|authz|login|sso)(?:[_\-\.]|$)"), "auth"),
    (
        re.compile(
            r"(?:^|[_\-\.])(credential|credentials|secret|secrets|token|tokens|apikey|api_key)(?:[_\-\.]|$)"
        ),
        "credentials",
    ),
    (
        re.compile(
            r"(?:^|[_\-\.])(billing|budget|ledger|harness_calls|quota|pricing|cost|payment|settlement)(?:[_\-\.]|$)"
        ),
        "billing_budget_ledger",
    ),
    (
        re.compile(r"(?:^|[_\-\.])(acceptance|quality_gate|verification_gate|gate)(?:[_\-\.]|$)"),
        "acceptance_gate",
    ),
    (
        re.compile(r"(?:^|[_\-\.])(rollback|revert|restore|recovery)(?:[_\-\.]|$)"),
        "rollback",
    ),
    (
        re.compile(r"(?:^|[_\-\.])(raw_video|raw_videos|trajectory|trajectories)(?:[_\-\.]|$)"),
        "raw_data",
    ),
)

REQUIRED_ACCEPTANCE_ITEMS: tuple[str, ...] = (
    "original_reproduction",
    "change_scope",
    "static_checks",
    "defect_regression",
    "integration_tests",
    "independent_review",
    "runtime_verification",
)


def classify_fault(
    error_type: str = "",
    error_message: str = "",
    *,
    error_code: str | None = None,
    outcome_unknown: bool = False,
    is_behavior_disagreement: bool = False,
    is_schema_error: bool = False,
    http_status: int | None = None,
    recurrence_count: int = 1,
) -> dict[str, Any]:
    """Classify an engineering fault into one of the 4 canonical handling categories."""
    err_type_l = str(error_type or "").strip().lower()
    err_msg_l = str(error_message or "").strip().lower()
    code_u = str(error_code or "").strip().upper()
    combined = f"{err_type_l} {err_msg_l}"

    is_unknown = (
        bool(outcome_unknown)
        or code_u in _UNKNOWN_OUTCOME_CODES
        or (
            "outcome_unknown" in combined
            or "结果未知" in err_msg_l
            or ("未知" in err_msg_l and "费用" in err_msg_l)
        )
    )
    if is_unknown:
        return {
            "fault_class": FAULT_RATE_LIMIT_OR_NETWORK,
            "allowed_action": "pause_and_check_original_result",
            "auto_retry_allowed": False,
            "requires_human_review": True,
            "outcome_unknown": True,
            "notes": (
                "Paid request outcome is unknown; stay paused, check the original result first, "
                "and do not auto-retry."
            ),
        }

    if (
        is_behavior_disagreement
        or code_u in _BEHAVIOR_CODES
        or any(
            marker in combined
            for marker in ("behavior_disagreement", "behavior disagreement", "行为分歧", "科学结论", "人审")
        )
    ):
        return {
            "fault_class": FAULT_BEHAVIOR_DISAGREEMENT,
            "allowed_action": "record_for_human_review",
            "auto_retry_allowed": False,
            "requires_human_review": True,
            "outcome_unknown": False,
            "notes": (
                "Record separately for human review or behavior definition evaluation; "
                "engineering repair must not rewrite scientific conclusions."
            ),
        }

    if (
        code_u in _RATE_OR_NETWORK_CODES
        or http_status in _RATE_OR_NETWORK_STATUSES
        or err_type_l in _RATE_OR_NETWORK_ERROR_TYPES
        or any(pattern.search(combined) for pattern in _RATE_OR_NETWORK_MSG_PATTERNS)
    ):
        return {
            "fault_class": FAULT_RATE_LIMIT_OR_NETWORK,
            "allowed_action": "backoff_and_check_original_result",
            "auto_retry_allowed": True,
            "requires_human_review": False,
            "outcome_unknown": False,
            "notes": (
                "Back off per server guidance and check original result before retrying; "
                "if outcome becomes unknown, pause immediately."
            ),
        }

    if (
        is_schema_error
        or code_u in _SCHEMA_CODES
        or any(
            marker in combined
            for marker in (
                "validationerror",
                "jsondecodeerror",
                "schema_invalid",
                "schema invalid",
                "invalid schema",
                "invalid json",
                "structured output",
                "pydantic",
            )
        )
    ):
        action = (
            "return_validation_errors_and_inspect_contract"
            if recurrence_count >= 2
            else "return_validation_errors_to_model"
        )
        return {
            "fault_class": FAULT_SCHEMA_INVALID,
            "allowed_action": action,
            "auto_retry_allowed": True,
            "requires_human_review": False,
            "outcome_unknown": False,
            "notes": (
                "Return concrete validation failures to the model; "
                "inspect output contract and parser if recurring."
            ),
        }

    return {
        "fault_class": FAULT_REPRODUCIBLE_CODE_DEFECT,
        "allowed_action": "isolate_worktree_reproduce_and_patch",
        "auto_retry_allowed": True,
        "requires_human_review": False,
        "outcome_unknown": False,
        "notes": (
            "Create an isolated git worktree from the failing revision, reproduce the failing test "
            "on old code, and apply a targeted patch without relaxing durations, deleting tests, "
            "or swallowing exceptions."
        ),
    }


def _normalize_repo_path(path: str | Path) -> str:
    raw = str(path or "").replace("\\", "/").strip().lower()
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def classify_protected_reason(path: str | Path) -> str | None:
    """Return the protection category for a path, or None if it is not protected."""
    norm = _normalize_repo_path(path)
    if not norm:
        return None

    for prefix, category in _PROTECTED_DIR_PREFIXES:
        if norm.startswith(prefix) or f"/{prefix}" in norm:
            return category

    for rel_path, category in _PROTECTED_REPO_PATHS.items():
        if norm == rel_path or norm.endswith(f"/{rel_path}"):
            return category

    filename = norm.rsplit("/", 1)[-1]
    if filename in _PROTECTED_FILENAMES:
        return _PROTECTED_FILENAMES[filename]
    if filename.startswith(".env.") or filename == ".env":
        return "credentials"

    for suffix, category in _PROTECTED_EXACT_SUFFIXES:
        if norm.endswith(suffix):
            return category

    for segment in norm.split("/"):
        if not segment:
            continue
        stem = segment.rsplit(".", 1)[0] if "." in segment else segment
        for pattern, category in _PROTECTED_TOKEN_PATTERNS:
            if pattern.search(stem):
                return category
    return None


def is_protected_path(path: str | Path) -> bool:
    """Return True if path falls under protected auth, billing/ledger, gate, rollback, data, or secrets."""
    return classify_protected_reason(path) is not None


def check_edit_scope(
    paths: Sequence[str | Path],
    *,
    allow_protected: bool = False,
) -> dict[str, Any]:
    """Validate whether a repair edit set touches protected paths requiring separate authorization."""
    protected: list[dict[str, str]] = []
    unprotected: list[str] = []

    for p in paths:
        norm = str(p).replace("\\", "/")
        reason = classify_protected_reason(p)
        if reason is not None:
            protected.append({"path": norm, "reason": reason})
        else:
            unprotected.append(norm)

    requires_auth = bool(protected)
    allowed = (not requires_auth) or bool(allow_protected)
    if requires_auth and not allowed:
        summary = ", ".join(f"{item['path']} ({item['reason']})" for item in protected)
        message = f"Protected path(s) require explicit separate authorization before editing: {summary}"
    elif requires_auth:
        message = "Protected path(s) present and explicitly authorized for this edit."
    else:
        message = "All paths are within normal engineering repair scope."

    return {
        "allowed": allowed,
        "requires_separate_authorization": requires_auth,
        "protected_paths": protected,
        "unprotected_paths": unprotected,
        "message": message,
    }


def _is_failed_attempt(attempt: dict[str, Any]) -> bool:
    if "passed" in attempt:
        return not bool(attempt["passed"])
    if "success" in attempt:
        return not bool(attempt["success"])
    if "status" in attempt:
        return str(attempt["status"]).strip().lower() not in {"passed", "pass", "ok", "resolved", "success"}
    return True


def _attempt_evidence_fingerprint(attempt: dict[str, Any]) -> str:
    raw = attempt.get("evidence_fingerprint") or attempt.get("evidence") or attempt.get("fingerprint")
    if raw is None:
        return ""
    return str(raw).strip()


def should_circuit_break(attempts: Sequence[dict[str, Any]], *, threshold: int = 2) -> bool:
    """Return True when >= threshold consecutive failures occur with no new evidence fingerprint."""
    if threshold <= 0:
        raise ValueError("threshold must be a positive integer")

    consecutive_no_new = 0
    seen_evidence: set[str] = set()

    for attempt in attempts:
        if not _is_failed_attempt(attempt):
            consecutive_no_new = 0
            seen_evidence.clear()
            continue

        evidence_fp = _attempt_evidence_fingerprint(attempt)
        if evidence_fp and evidence_fp not in seen_evidence:
            seen_evidence.add(evidence_fp)
            consecutive_no_new = 1
        else:
            consecutive_no_new += 1

        if consecutive_no_new >= threshold:
            return True

    return False


def create_isolated_worktree(
    repo_root: Path | str,
    revision: str,
    dest: Path | str,
) -> Path:
    """Create a detached isolated git worktree at `dest` for the given `revision`."""
    clean_rev = str(revision or "").strip()
    if not clean_rev or clean_rev.startswith("-") or any(ch.isspace() for ch in clean_rev):
        raise ValueError(f"Invalid git revision: {revision!r}")
    if "\x00" in clean_rev:
        raise ValueError("Revision must not contain null bytes")

    repo_path = Path(repo_root).resolve()
    dest_path = Path(dest).resolve()
    if dest_path == repo_path:
        raise ValueError("Worktree destination must not equal repo_root")
    if dest_path.exists() and any(dest_path.iterdir()):
        raise ValueError(f"Worktree destination already exists and is not empty: {dest_path}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(dest_path), clean_rev],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Failed to create isolated git worktree: {detail}")
    return dest_path


def remove_worktree(
    repo_root: Path | str,
    dest: Path | str,
    *,
    force: bool = False,
) -> None:
    """Remove a previously created isolated git worktree safely."""
    repo_path = Path(repo_root).resolve()
    dest_path = Path(dest).resolve()
    if dest_path == repo_path:
        raise ValueError("Refusing to remove repo_root as a worktree")

    cmd = ["git", "-C", str(repo_path), "worktree", "remove"]
    if force:
        cmd.append("--force")
    cmd.append(str(dest_path))

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Failed to remove git worktree: {detail}")

    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "prune"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _has_evidence_text(item: dict[str, Any]) -> bool:
    for key in ("evidence", "summary", "command", "details"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


@dataclass(frozen=True)
class AcceptanceEvidence:
    """Seven-item acceptance evidence gate required before closing a repair ticket."""

    original_reproduction: dict[str, Any] | None = None
    change_scope: dict[str, Any] | None = None
    static_checks: dict[str, Any] | None = None
    defect_regression: dict[str, Any] | None = None
    integration_tests: dict[str, Any] | None = None
    independent_review: dict[str, Any] | None = None
    runtime_verification: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AcceptanceEvidence:
        return cls(**{name: data.get(name) for name in REQUIRED_ACCEPTANCE_ITEMS})

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in REQUIRED_ACCEPTANCE_ITEMS}

    def validate(self) -> tuple[bool, list[str]]:
        """Validate all 7 acceptance items. Returns (can_close, error_messages)."""
        errors: list[str] = []
        for name in REQUIRED_ACCEPTANCE_ITEMS:
            item = getattr(self, name)
            if item is None:
                errors.append(f"missing:{name}")
                continue
            if not isinstance(item, dict):
                errors.append(f"invalid_type:{name}")
                continue
            if item.get("passed") is not True:
                errors.append(f"failed:{name}")
                continue
            if not _has_evidence_text(item):
                errors.append(f"missing_evidence:{name}")
                continue

            if name == "runtime_verification":
                loaded_rev = item.get("loaded_revision")
                if not isinstance(loaded_rev, str) or not loaded_rev.strip():
                    errors.append("missing_field:runtime_verification.loaded_revision")
                if item.get("restarted") is not True:
                    errors.append("not_restarted:runtime_verification.restarted")
                repeat_count = item.get("repeat_count")
                if not isinstance(repeat_count, int) or isinstance(repeat_count, bool) or repeat_count < 2:
                    errors.append("insufficient_repeats:runtime_verification.repeat_count")
                new_tokens = item.get("new_repair_tokens")
                if not isinstance(new_tokens, int) or isinstance(new_tokens, bool) or new_tokens != 0:
                    errors.append("unexpected_repair_tokens:runtime_verification.new_repair_tokens")

        return (not errors, errors)

    def can_close_ticket(self) -> bool:
        passed, _ = self.validate()
        return passed

    def require_valid(self) -> None:
        passed, errors = self.validate()
        if not passed:
            raise ValueError(f"Acceptance evidence incomplete or failed: {', '.join(errors)}")
