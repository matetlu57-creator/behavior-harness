"""Execute the frontend helper, asserting the native GET path never creates a Blob."""

import shutil
import subprocess
from pathlib import Path


def test_native_get_download_and_post_diagnostics_compatibility():
    node = shutil.which("node")
    assert node, "Node.js is required by the frontend quality gate"
    result = subprocess.run(
        [node, str(Path(__file__).with_name("native_download.cjs"))],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "native GET and POST compatibility PASS" in result.stdout
