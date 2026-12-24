"""Resolve application resources without changing system configuration."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "reference" / "mouse_harness_codex_plan_v2"


def legacy_cloud_allowed():
    """Legacy contract tests opt in explicitly; offline migration defaults to no dispatch."""
    return os.environ.get("MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED") == "1"


def data_root() -> Path:
    root = Path(os.environ.get("MOUSE_HARNESS_DATA", ROOT / "data")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root
