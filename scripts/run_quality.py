"""Use the same check-only commands locally and in CI."""

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ci", action="store_true")
    parser.parse_args()
    node = shutil.which("node")
    if not node:
        print("FAIL: Node.js is required for frontend validation.")
        return 1
    checks = [
        ("repository", [sys.executable, "scripts/validate_repository.py"], ROOT),
        ("format", [sys.executable, "-m", "ruff", "format", "--check", "src", "tests", "scripts"], ROOT),
        ("lint", [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"], ROOT),
        ("tests", [sys.executable, "-m", "pytest", "-q", "--junitxml=artifacts/acceptance/pytest.xml"], ROOT),
        (
            "frontend_format",
            [
                node,
                "node_modules/prettier/bin/prettier.cjs",
                "--check",
                "src",
                "index.html",
                "vite.config.ts",
            ],
            ROOT / "frontend",
        ),
        (
            "typescript",
            [node, "node_modules/typescript/bin/tsc", "-b", "--pretty", "false"],
            ROOT / "frontend",
        ),
        ("build", [node, "node_modules/vite/bin/vite.js", "build"], ROOT / "frontend"),
    ]
    results = []
    output_dir = ROOT / "artifacts/acceptance"
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, cmd, cwd in checks:
        print(f"Checking {name}...", flush=True)
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        (output_dir / f"{name}.log").write_text(r.stdout + r.stderr, encoding="utf-8")
        results.append({"name": name, "passed": r.returncode == 0, "command": cmd[1:]})
        print(f"{name}: {'PASS' if r.returncode == 0 else 'FAIL'}", flush=True)
        if r.returncode:
            print((r.stdout + r.stderr)[-6000:])
    (output_dir / "quality.json").write_text(
        json.dumps(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "results": results,
                "all_passed": all(r["passed"] for r in results),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
