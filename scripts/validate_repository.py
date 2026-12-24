"""Check delivery structure and original reference hashes without modifying sources."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    "README.md",
    "AGENTS.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "pyproject.toml",
    "requirements.lock.txt",
    ".quality-gate.toml",
    "start.cmd",
    "stop.cmd",
    "frontend/pnpm-lock.yaml",
    "frontend/src/App.tsx",
    "src/mouse_harness/api.py",
    "tests/unit/test_domain.py",
    "tests/integration/test_api.py",
    "IMPLEMENTATION_STATUS.json",
]


def capability_claim_errors(status, root):
    errors = []
    if status["live_enabled"]:
        errors.append("The offline workspace must not enable automatic live analysis.")
    if status["real_video_tested"]:
        probe = status.get("media_validation", {})
        document = (root / probe.get("evidence_document", "")).resolve()
        if (
            probe.get("scope") != "reference_probe_and_synthetic_export_only"
            or probe.get("reference_video_probe") != "metadata_fps_mismatch_detected"
            or probe.get("synthetic_export") != "passed"
            or probe.get("biological_behavior_validated") is not False
            or probe.get("full_application_video_analysis") is not False
            or not document.is_relative_to(root.resolve())
            or not document.is_file()
        ):
            errors.append(
                "Media validation requires bounded evidence and cannot imply behavior or full-pipeline validation."
            )
    if status["real_api_tested"]:
        probe = status.get("standalone_api_probe", {})
        document = (root / probe.get("evidence_document", "")).resolve()
        if (
            probe.get("scope") != "text_and_synthetic_image_requests"
            or probe.get("text_generation") != "passed"
            or probe.get("image_transport") != "passed"
            or probe.get("application_api_integrated") is not False
            or not document.is_relative_to(root.resolve())
            or not document.is_file()
        ):
            errors.append(
                "Standalone API claim requires scoped evidence and must not imply application integration."
            )
    return errors


def main():
    errors = [f"Missing required file: {p}" for p in REQUIRED if not (ROOT / p).is_file()]
    spec = ROOT / "reference/mouse_harness_codex_plan_v2"
    manifest = json.loads((spec / "MANIFEST.json").read_text(encoding="utf-8"))
    for item in manifest["files"]:
        path = spec / item["path"]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            errors.append(f"Reference altered: {item['path']}")
    checked = 0
    for base in [ROOT / "src", ROOT / "frontend/src", ROOT / "scripts", ROOT / "tests"]:
        for path in base.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                checked += 1
                if path.stat().st_size > 50 * 1024 * 1024:
                    errors.append(f"Large source file: {path.relative_to(ROOT)}")
    status = json.loads((ROOT / "IMPLEMENTATION_STATUS.json").read_text(encoding="utf-8"))
    errors.extend(capability_claim_errors(status, ROOT))
    for error in errors:
        print("FAIL:", error)
    print(
        f"Repository: {'FAIL' if errors else 'PASS'}; {checked} source files; {len(manifest['files'])} reference hashes."
    )
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
