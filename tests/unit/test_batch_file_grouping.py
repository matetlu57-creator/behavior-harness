"""Run the frontend's actual pure grouping function against directory boundaries."""

import shutil
import subprocess
from pathlib import Path


def test_batch_frontend_file_grouping():
    node = shutil.which("node")
    assert node, "Node.js is required by this project's frontend quality gate"
    script = Path(__file__).with_name("batch_files.cjs")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "10 deterministic cases PASS" in result.stdout
