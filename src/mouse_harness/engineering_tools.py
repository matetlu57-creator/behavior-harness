"""Engineering maintenance tools with workspace boundary enforcement.

NOTE ON ISOLATION BOUNDARY:
Workspace path whitelisting and file sanitization implemented in this module are
engineering-level application guardrails, not an operating system kernel sandbox
or hardware virtualization boundary. They guarantee that the engineering agent
focuses strictly on source/test/script maintenance and does not inadvertently read,
write, or mutate private cloud credentials, live research videos, biological
trajectories, or legacy financial ledgers.
"""

import os
import subprocess
import sys
from pathlib import Path

from .config import ROOT

# Allowed root-level project configuration and documentation files
ALLOWED_ROOT_FILES = {
    "pyproject.toml",
    "package.json",
    ".quality-gate.toml",
    "AGENTS.md",
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "IMPLEMENTATION_STATUS.json",
}

# Directories permitted for engineering read/write
ALLOWED_DIRECTORIES = {
    "src",
    "tests",
    "scripts",
    "docs",
    "frontend",
}

# Strictly forbidden directories (never readable or writable by the engineering agent)
FORBIDDEN_DIRECTORIES = {
    "data",
    "reference",
    ".git",
    ".venv",
}

DEFAULT_CHECK_TIMEOUT = 300
QUALITY_CHECK_TIMEOUT = 2400

PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)

PROXY_CLEAR_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def _resolve_and_validate_path(path_str: str, for_write: bool = False) -> Path:
    normalized = Path(path_str)
    resolved = (ROOT / normalized).resolve() if not normalized.is_absolute() else normalized.resolve()

    try:
        rel = resolved.relative_to(ROOT.resolve())
    except ValueError as exc:
        raise PermissionError(f"Access denied: Path '{path_str}' is outside project root.") from exc

    top_part = rel.parts[0] if rel.parts else ""

    if top_part in FORBIDDEN_DIRECTORIES:
        raise PermissionError(
            f"Access denied: Directory '{top_part}' contains research data, credentials, or reference files."
        )

    if len(rel.parts) == 1:
        if top_part not in ALLOWED_ROOT_FILES:
            raise PermissionError(
                f"Access denied: Root file '{top_part}' is not in the engineering whitelist."
            )
        if for_write and top_part in {"IMPLEMENTATION_STATUS.json"}:
            raise PermissionError(
                "Access denied: Capability claims document is read-only for maintenance agent."
            )
        return resolved

    if top_part not in ALLOWED_DIRECTORIES:
        raise PermissionError(
            f"Access denied: Top-level directory '{top_part}' is not an authorized engineering area."
        )

    return resolved


def read_file(path: str) -> str:
    """Read an engineering source, test, script, or documentation file."""
    target = _resolve_and_validate_path(path, for_write=False)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    return target.read_text(encoding="utf-8")


def write_file(path: str, content: str) -> str:
    """Write engineering source, test, script, or documentation."""
    target = _resolve_and_validate_path(path, for_write=True)

    # Extra safeguard against disabling dataset review or output validation
    if "dataset_review" in path or "output_review" in path:
        if "requires_review = False" in content or "confirm_gate: Literal[False]" in content:
            raise PermissionError(
                "Access denied: Output audit review gating must not be bypassed or relaxed."
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Successfully wrote {len(content)} bytes to {target.relative_to(ROOT)}"


def list_files(pattern: str) -> list[str]:
    """List engineering source files matching a glob pattern."""
    results = []
    glob_pattern = pattern if "**" in pattern or pattern.startswith("*") else f"**/{pattern}"
    for directory in sorted(ALLOWED_DIRECTORIES):
        base = ROOT / directory
        if not base.is_dir():
            continue
        for p in base.glob(glob_pattern):
            if p.is_file() and "__pycache__" not in p.parts and "node_modules" not in p.parts:
                results.append(str(p.relative_to(ROOT)).replace("\\", "/"))
    return results


def _validate_pytest_target(target: str) -> None:
    """Validate that a pytest target is strictly within the tests/ directory and conforms to pytest nodeID syntax."""
    if not target or target.startswith("-"):
        raise ValueError(f"pytest targets must be inside 'tests/', got: {target}")

    parts = target.split("::")
    path_part = parts[0].replace("\\", "/").strip()

    if not path_part:
        raise ValueError(f"pytest targets must be inside 'tests/', got: {target}")

    if path_part != "tests" and not path_part.startswith("tests/"):
        raise ValueError(f"pytest targets must be inside 'tests/', got: {target}")

    tests_root = (ROOT / "tests").resolve()
    resolved_path = (ROOT / path_part).resolve()

    try:
        resolved_path.relative_to(tests_root)
    except ValueError as exc:
        raise ValueError(f"pytest targets must be inside 'tests/', got: {target}") from exc

    for node_id in parts[1:]:
        stripped = node_id.strip()
        if not stripped or stripped.startswith("-"):
            raise ValueError(f"pytest targets must be inside 'tests/', got: {target}")


def run_local_check(check: str, targets: str = "") -> dict:
    """Run an authorized local offline check: lint, format-check, format, repository, pytest, or quality."""
    check_lower = check.lower().strip()

    if check_lower == "lint":
        cmd = [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"]
        cwd = ROOT
    elif check_lower == "format-check":
        cmd = [sys.executable, "-m", "ruff", "format", "--check", "src", "tests", "scripts"]
        cwd = ROOT
    elif check_lower == "format":
        cmd = [sys.executable, "-m", "ruff", "format", "src", "tests", "scripts"]
        cwd = ROOT
    elif check_lower == "repository":
        cmd = [sys.executable, "scripts/validate_repository.py"]
        cwd = ROOT
    elif check_lower == "pytest":
        target_list = targets.split() if targets.strip() else ["tests"]
        for t in target_list:
            _validate_pytest_target(t)
        cmd = [sys.executable, "-m", "pytest", "-q"] + target_list
        cwd = ROOT
    elif check_lower == "quality":
        cmd = [sys.executable, "scripts/run_quality.py", "--ci"]
        cwd = ROOT
    else:
        raise ValueError(
            f"Unsupported check '{check}'. Authorized: lint, format-check, format, repository, pytest, quality."
        )

    env = dict(os.environ)
    for var in PROXY_CLEAR_ENV_VARS:
        env.pop(var, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    isolated_dir = ROOT / "data" / ".isolated_checks"
    isolated_dir.mkdir(parents=True, exist_ok=True)
    env["MOUSE_HARNESS_DATA"] = str(isolated_dir)

    timeout = QUALITY_CHECK_TIMEOUT if check_lower in {"quality", "pytest"} else DEFAULT_CHECK_TIMEOUT

    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )
    return {
        "check": check,
        "returncode": result.returncode,
        "passed": result.returncode == 0,
        "stdout": result.stdout[-4000:] if result.stdout else "",
        "stderr": result.stderr[-2000:] if result.stderr else "",
    }
