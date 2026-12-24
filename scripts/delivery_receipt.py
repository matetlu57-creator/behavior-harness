"""Create a source/build receipt and scan distributable files for common credential formats."""

import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    output = ROOT / "artifacts/acceptance"
    output.mkdir(parents=True, exist_ok=True)
    raw = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT
    )
    paths = sorted({ROOT / p.decode("utf-8") for p in raw.split(b"\0") if p})
    paths.extend(p for p in (ROOT / "frontend/dist").rglob("*") if p.is_file())
    patterns = [
        re.compile(rb"AIza[0-9A-Za-z_-]{35}"),
        re.compile(rb"AQ\.[A-Za-z0-9_-]{50}"),
        re.compile(rb"sk-[A-Za-z0-9_-]{32,}"),
        re.compile(rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    ]
    findings, large, files = [], [], []
    for path in paths:
        content = path.read_bytes()
        relative = path.relative_to(ROOT).as_posix()
        if any(p.search(content) for p in patterns):
            findings.append(relative)
        if len(content) > 50 * 1024 * 1024:
            large.append(relative)
        files.append({"path": relative, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
    data = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scope": json.loads((ROOT / "IMPLEMENTATION_STATUS.json").read_text(encoding="utf-8"))["scope"],
        "source_files": files,
        "credential_pattern_findings": findings,
        "files_over_50_mib": large,
        "scanner_limit": "common credential patterns only, not proof of absence of all possible secrets",
        "network_calls_by_receipt_script": 0,
        "github_writes": False,
    }
    (output / "delivery_manifest.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"Receipt: {len(files)} files; credential-pattern findings: {len(findings)}; files >50 MiB: {len(large)}"
    )
    return bool(findings or large)


if __name__ == "__main__":
    raise SystemExit(main())
