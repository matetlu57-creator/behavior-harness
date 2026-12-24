"""Deterministic clean release packager for Google Cloud deployment.

Strict whitelist packaging only: current Python source, built frontend assets,
runtime scripts, static reference definitions, and validated seed/cloud config.
Omits local caches, SQLite, artifacts, research files, credentials, and video.
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FIXED_TIMESTAMP = (2025, 1, 1, 0, 0, 0)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def validate_seed_data(seed_obj: dict) -> None:
    if not isinstance(seed_obj, dict):
        raise ValueError("Seed JSON must be an object at root level")
    exact_top = {"graph_config", "versions"}
    if set(seed_obj.keys()) != exact_top:
        raise ValueError(
            f"Seed must contain exact top-level keys {sorted(exact_top)}, got {sorted(seed_obj.keys())}"
        )
    if not isinstance(seed_obj["graph_config"], dict):
        raise ValueError("Seed 'graph_config' must be an object")
    versions = seed_obj["versions"]
    if not isinstance(versions, list):
        raise ValueError("Seed 'versions' must be a list")
    supported_kinds = {"prompt", "behavior", "workflow"}
    required_item_keys = {"kind", "entity_id", "content"}
    for idx, item in enumerate(versions):
        if not isinstance(item, dict):
            raise ValueError(f"Seed version item at index {idx} must be an object")
        if set(item.keys()) != required_item_keys:
            raise ValueError(
                f"Seed version item at index {idx} must have exact keys {sorted(required_item_keys)}"
            )
        if item.get("kind") not in supported_kinds:
            raise ValueError(f"Seed version item at index {idx} has unsupported kind: {item.get('kind')}")


def validate_cloud_config(config_obj: dict) -> None:
    if not isinstance(config_obj, dict):
        raise ValueError("Cloud config must be a JSON object")
    # Verify no private credentials or secrets in config
    forbidden_keys = {"private_key", "client_secret", "token", "password", "secret"}
    for k in config_obj:
        if any(fk in k.lower() for fk in forbidden_keys):
            raise ValueError(f"Cloud config contains disallowed sensitive key: {k}")


def collect_release_entries(root: Path, seed_path: Path, cloud_config_path: Path):
    # Mapping of relative archive path -> absolute source path or direct bytes
    entries: dict[str, tuple[Path | None, bytes | None]] = {}

    # 1. Python source: src/mouse_harness/**/*.py
    src_base = root / "src" / "mouse_harness"
    if src_base.is_dir():
        for p in sorted(src_base.rglob("*.py")):
            if p.is_file() and "__pycache__" not in p.parts:
                rel = p.relative_to(root).as_posix()
                entries[rel] = (p, None)

    # 2. Built frontend dist: frontend/dist actual built files
    frontend_dist = root / "frontend" / "dist"
    if frontend_dist.is_dir():
        for p in sorted(frontend_dist.rglob("*")):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                entries[rel] = (p, None)

    # 3. Packaging & dependency lockfiles
    for meta_file in ["pyproject.toml", "requirements.lock.txt", ".quality-gate.toml"]:
        p = root / meta_file
        if p.is_file():
            entries[meta_file] = (p, None)

    # 4. Runtime maintenance and repository validation scripts
    allowed_scripts = [
        "scripts/run_quality.py",
        "scripts/validate_repository.py",
        "scripts/gemini_maintainer.py",
        "scripts/vertex_cloud.py",
        "scripts/manage_baseline.py",
        "scripts/cloud_package.py",
    ]
    for rel_s in allowed_scripts:
        p = root / rel_s
        if p.is_file():
            entries[rel_s] = (p, None)

    # 5. Deploy scripts produced
    allowed_deploy_files = [
        "deploy/install.sh",
        "deploy/gce_deploy.py",
        "deploy/cloud_run_gateway.py",
        "deploy/gce_upgrade.py",
    ]
    for rel_d in allowed_deploy_files:
        p = root / rel_d
        if p.is_file():
            entries[rel_d] = (p, None)

    # 6. Static runtime reference files (.json, .txt only, under allowed directories, excluding *.example.json)
    spec_base = root / "reference" / "mouse_harness_codex_plan_v2"
    allowed_ref_subdirs = {"configs", "workflows", "prompts", "contracts"}
    if spec_base.is_dir():
        for subdir_name in allowed_ref_subdirs:
            sub = spec_base / subdir_name
            if sub.is_dir():
                for p in sorted(sub.rglob("*")):
                    if p.is_file() and p.suffix in {".json", ".txt"} and not p.name.endswith(".example.json"):
                        rel = p.relative_to(root).as_posix()
                        entries[rel] = (p, None)

    # 7. Source tests: tests/**/*.py only
    tests_base = root / "tests"
    if tests_base.is_dir():
        for p in sorted(tests_base.rglob("*.py")):
            if p.is_file() and "__pycache__" not in p.parts:
                rel = p.relative_to(root).as_posix()
                entries[rel] = (p, None)

    # 8. Selected release docs
    for doc in [
        "README.md",
        "AGENTS.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "docs/CLEAN_CLOUD_RELEASE.md",
    ]:
        p = root / doc
        if p.is_file():
            entries[doc] = (p, None)

    # 9. Seed and cloud config files validated and placed at deploy/
    seed_bytes = seed_path.read_bytes()
    seed_obj = json.loads(seed_bytes.decode("utf-8"))
    validate_seed_data(seed_obj)
    entries["deploy/seed.json"] = (None, seed_bytes)

    cfg_bytes = cloud_config_path.read_bytes()
    cfg_obj = json.loads(cfg_bytes.decode("utf-8"))
    validate_cloud_config(cfg_obj)
    entries["deploy/cloud-storage.json"] = (None, cfg_bytes)

    return entries


def build_package(
    root: Path, seed_path: Path, cloud_config_path: Path, output_dir: Path, release_id: str
) -> Path:
    if not release_id.isalnum() and not all(
        c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in release_id
    ):
        raise ValueError(f"Invalid release id '{release_id}'")

    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / f"mouse-harness-{release_id}.zip"
    if zip_path.exists():
        raise FileExistsError(f"Release output ZIP already exists: {zip_path}")

    entries = collect_release_entries(root, seed_path, cloud_config_path)

    # Calculate SHA256 manifest across all entries sorted deterministically
    manifest_files = []
    sorted_keys = sorted(entries.keys())
    file_data_map: dict[str, bytes] = {}

    for rel_path in sorted_keys:
        src_file, raw_bytes = entries[rel_path]
        if raw_bytes is not None:
            b = raw_bytes
        else:
            assert src_file is not None
            b = src_file.read_bytes()
        digest = sha256_bytes(b)
        manifest_files.append({"path": rel_path, "sha256": digest, "bytes": len(b)})
        file_data_map[rel_path] = b

    manifest_obj = {
        "release_id": release_id,
        "source_identity": "workspace_snapshot_clean_release",
        "files_count": len(manifest_files),
        "files": manifest_files,
    }
    manifest_bytes = json.dumps(manifest_obj, indent=2, sort_keys=True).encode("utf-8")
    file_data_map["release-manifest.json"] = manifest_bytes

    # Write deterministic ZIP
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path in sorted(file_data_map.keys()):
            b = file_data_map[rel_path]
            zinfo = zipfile.ZipInfo(filename=rel_path, date_time=FIXED_TIMESTAMP)
            # Permissions: standard 0o644 or 0o755 for scripts
            if rel_path.endswith(".sh") or rel_path.startswith("scripts/"):
                zinfo.external_attr = 0o100755 << 16
            else:
                zinfo.external_attr = 0o100644 << 16
            zf.writestr(zinfo, b)

    total_hash = sha256_file(zip_path)
    print(f"RELEASE_ID: {release_id}")
    print(f"TOTAL_FILES: {len(file_data_map)}")
    print(f"PACKAGE_PATH: {zip_path}")
    print(f"ZIP_SHA256: {total_hash}")
    return zip_path


def main():
    parser = argparse.ArgumentParser(description="Deterministic clean release packaging for Google Cloud.")
    parser.add_argument("--seed", required=True, type=Path, help="Path to sanitized initial seed JSON")
    parser.add_argument(
        "--cloud-config", required=True, type=Path, help="Path to public cloud configuration JSON"
    )
    parser.add_argument("--output", required=True, type=Path, help="Output directory for release ZIP")
    parser.add_argument("--release-id", required=True, help="Release identifier (e.g. 20250520-v1.0.0)")
    args = parser.parse_args()

    if not args.seed.is_file():
        sys.exit(f"Error: seed file not found at {args.seed}")
    if not args.cloud_config.is_file():
        sys.exit(f"Error: cloud config not found at {args.cloud_config}")

    try:
        build_package(
            ROOT, args.seed.resolve(), args.cloud_config.resolve(), args.output.resolve(), args.release_id
        )
    except Exception as exc:
        sys.exit(f"Package failure: {exc}")


if __name__ == "__main__":
    main()
