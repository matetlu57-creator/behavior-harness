"""Immutable local runtime baseline preservation, verification, and isolated restore.

Packs actual production source code, necessary tests, scripts, dependency lock,
package versions, config snapshot, and verification level into an immutable bundle.
Never packs .venv, node_modules, research videos, trajectories, DBs, or credentials.
"""

import hashlib
import importlib.metadata
import json
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .workflow_prompts import digest

CORE_PACKAGES = [
    "google-genai",
    "langgraph",
    "langgraph-checkpoint",
    "langgraph-checkpoint-sqlite",
    "httpx",
    "fastapi",
    "pydantic",
    "pytest",
    "ruff",
]

INCLUDED_PREFIXES = ("src/", "tests/", "scripts/", "docs/")
INCLUDED_FILES = ("requirements.lock.txt", "pyproject.toml")
EXCLUDED_PATTERNS = (
    "__pycache__",
    ".pyc",
    ".pytest_cache",
    ".git",
    ".venv",
    "node_modules",
    ".sqlite3",
    ".db",
    ".mp4",
    ".avi",
    ".mov",
    ".mkv",
    ".npy",
    ".npz",
    "harness_context",
    "graph_runs",
    "conversation_exports",
    "analysis_evidence",
)


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_excluded(path_str: str) -> bool:
    normalized = path_str.replace("\\", "/")
    return any(ex in normalized for ex in EXCLUDED_PATTERNS)


def collect_baseline_files(repo_root: Path) -> list[Path]:
    repo_root = repo_root.resolve()
    collected = []
    for rel_file in INCLUDED_FILES:
        target = repo_root / rel_file
        if target.is_file() and not _is_excluded(str(target)):
            collected.append(target)

    for prefix in INCLUDED_PREFIXES:
        folder = repo_root / prefix.rstrip("/")
        if not folder.is_dir():
            continue
        for p in folder.rglob("*"):
            if p.is_file() and not _is_excluded(str(p)):
                collected.append(p)

    return sorted(set(collected), key=lambda p: str(p.relative_to(repo_root)).replace("\\", "/"))


def get_core_package_versions() -> dict[str, str]:
    versions = {}
    for pkg in CORE_PACKAGES:
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            versions[pkg] = "not_installed"
    return versions


def create_baseline(
    repo_root: Path,
    output_dir: Path,
    *,
    baseline_id: str = "baseline_20261101_v1",
    verification_level: str = "protocol_test_passed",
    verification_notes: str | None = None,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    target_dir = output_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=False)

    archive_path = target_dir / "source_bundle.tar.gz"
    files = collect_baseline_files(repo_root)

    file_hashes: dict[str, dict[str, Any]] = {}
    with tarfile.open(archive_path, "w:gz") as tar:
        for file_path in files:
            rel_name = str(file_path.relative_to(repo_root)).replace("\\", "/")
            f_sha = _file_sha256(file_path)
            f_bytes = file_path.stat().st_size
            file_hashes[rel_name] = {"sha256": f_sha, "bytes": f_bytes}
            tar.add(file_path, arcname=rel_name)

    archive_sha = _file_sha256(archive_path)

    manifest: dict[str, Any] = {
        "baseline_id": baseline_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "verification_level": verification_level,
        "verification_notes": verification_notes
        or (
            "Synthetic text probe verified; whole-video AGENTIC comprehension is pending retest "
            "and MUST NOT be labeled known-good-video."
        ),
        "historical_material_audit": {
            "known_success_run": "598161898af74181ad0feed63e7205d5",
            "known_success_scope": (
                "technical export only 5 clips; cancelled/rejected for quantity; not behavioral acceptance"
            ),
            "exact_598_source_binding_complete": False,
            "missing_uncertainties": [
                "Early frozen manifest runtime-frozen.json had live_dispatch_started=false; exact source binding to run 598 cannot be authenticated without fabrication.",
                "No git commits exist on master; dirty/index state preserved.",
                "Backup source root in artifacts/framework_supervisor_20261101/before predates supervisor/repair changes.",
            ],
        },
        "failure_run": {
            "run_id": "c86257dc7018485596ca9eee328e312e",
            "failure_reason": (
                "continuation failed: unimplemented/Internal error encountered on read_source_metadata; "
                "foreground continuation returned HTTP 501; outcome/cost unknown; no replay"
            ),
        },
        "protocol_probes": {
            "synthetic_text_probe_background_passed": True,
            "synthetic_text_probe_foreground_passed": True,
            "scientific_video_agentic_passed": False,
        },
        "runtime_environment": {
            "python_version": sys.version,
            "python_executable": sys.executable,
            "core_packages": get_core_package_versions(),
            "lock_file_sha256": _file_sha256(repo_root / "requirements.lock.txt")
            if (repo_root / "requirements.lock.txt").is_file()
            else None,
        },
        "config_snapshot": {
            "default_thinking_level": "MEDIUM",
            "category_count_policy": "count_before_list_v1",
            "target_event_count": 50,
            "evidence_mode": "whole_video_v1",
            "max_output_tokens": 65536,
        },
        "archive_filename": "source_bundle.tar.gz",
        "archive_sha256": archive_sha,
        "archive_bytes": archive_path.stat().st_size,
        "total_source_files": len(file_hashes),
        "file_hashes": file_hashes,
    }

    manifest_path = target_dir / "baseline_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    manifest["manifest_sha256"] = digest(manifest)
    return manifest


def verify_baseline(baseline_dir: Path) -> dict[str, Any]:
    baseline_dir = baseline_dir.resolve()
    manifest_path = baseline_dir / "baseline_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing baseline_manifest.json in {baseline_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    archive_path = baseline_dir / manifest.get("archive_filename", "source_bundle.tar.gz")
    if not archive_path.is_file():
        raise FileNotFoundError(f"Missing archive file {archive_path}")

    actual_archive_sha = _file_sha256(archive_path)
    if actual_archive_sha != manifest["archive_sha256"]:
        raise ValueError(
            f"Archive SHA256 mismatch: expected {manifest['archive_sha256']}, got {actual_archive_sha}"
        )

    file_errors = []
    verified_files = 0
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        tar_map = {m.name: m for m in members if m.isfile()}
        expected_hashes = manifest["file_hashes"]

        if set(tar_map.keys()) != set(expected_hashes.keys()):
            missing = set(expected_hashes.keys()) - set(tar_map.keys())
            extra = set(tar_map.keys()) - set(expected_hashes.keys())
            if missing:
                file_errors.append(f"Archive missing files: {sorted(missing)[:5]}")
            if extra:
                file_errors.append(f"Archive has unexpected files: {sorted(extra)[:5]}")

        for rel_name, exp in expected_hashes.items():
            if rel_name not in tar_map:
                continue
            fobj = tar.extractfile(tar_map[rel_name])
            if fobj is None:
                file_errors.append(f"Could not extract {rel_name}")
                continue
            hasher = hashlib.sha256()
            while chunk := fobj.read(65536):
                hasher.update(chunk)
            actual_sha = hasher.hexdigest()
            if actual_sha != exp["sha256"]:
                file_errors.append(f"SHA mismatch for {rel_name}: expected {exp['sha256']}, got {actual_sha}")
            else:
                verified_files += 1

    return {
        "verified": len(file_errors) == 0,
        "baseline_id": manifest["baseline_id"],
        "verification_level": manifest["verification_level"],
        "total_files": len(manifest["file_hashes"]),
        "verified_files": verified_files,
        "archive_sha256": actual_archive_sha,
        "errors": file_errors,
    }


def restore_baseline_isolated(
    baseline_dir: Path,
    target_dir: Path,
    *,
    current_repo_root: Path | None = None,
) -> dict[str, Any]:
    baseline_dir = baseline_dir.resolve()
    target_dir = target_dir.resolve()

    if current_repo_root is not None:
        repo_root = current_repo_root.resolve()
        if target_dir == repo_root or target_dir in repo_root.parents:
            raise ValueError(f"Restoring directly over production directory {repo_root} is forbidden.")

    if target_dir.exists() and any(target_dir.iterdir()):
        raise ValueError(
            f"Target directory {target_dir} is not empty; isolated restore must be non-overwriting."
        )

    target_dir.mkdir(parents=True, exist_ok=True)

    verification = verify_baseline(baseline_dir)
    if not verification["verified"]:
        raise ValueError(f"Cannot restore baseline; verification failed: {verification['errors']}")

    manifest = json.loads((baseline_dir / "baseline_manifest.json").read_text(encoding="utf-8"))
    archive_path = baseline_dir / manifest["archive_filename"]

    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(target_dir)

    restored_errors = []
    restored_count = 0
    for rel_name, exp in manifest["file_hashes"].items():
        restored_file = target_dir / rel_name
        if not restored_file.is_file():
            restored_errors.append(f"Restored file missing: {rel_name}")
            continue
        actual_sha = _file_sha256(restored_file)
        if actual_sha != exp["sha256"]:
            restored_errors.append(f"Restored file SHA mismatch: {rel_name}")
        else:
            restored_count += 1

    if restored_errors:
        raise ValueError(f"Restored files hash check failed: {restored_errors[:5]}")

    return {
        "restored": True,
        "baseline_id": manifest["baseline_id"],
        "target_dir": str(target_dir),
        "files_restored": restored_count,
        "verified_sha256": True,
    }
