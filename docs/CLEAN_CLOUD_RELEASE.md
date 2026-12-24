# Clean Cloud Release & Deployment Guide

## Overview
This release packaging pipeline produces deterministic, auditable release archives for the Mouse Harness runtime target on Google Cloud (`example-harness-project`).

### Guarantees
- **Strict Whitelist Only**: Only Python source code (`src/mouse_harness/**/*.py`), actual built frontend distribution (`frontend/dist/**`), static plan reference definitions (`.json`, `.txt`), maintenance scripts, locked dependencies, and source tests (`tests/**/*.py`) are included.
- **Zero Artifact / State Leakage**: Local SQLite databases, caches (`__pycache__`), `.venv`, `.git`, research files, local logs, ADC credentials, video fixtures, and historical test results are completely excluded.
- **Immutable Release Directories**: Each deployment creates an immutable release folder (`/opt/mouse-harness/releases/<RELEASE_ID>`) with an atomic `current` symlink.
- **Persistent Disk for SQLite**: SQLite databases and runtime output reside on persistent volume `/var/lib/mouse-harness` (never FUSE/GCS).

---

## 1. Creating a Release Package

Execute `scripts/cloud_package.py`:

```bash
python scripts/cloud_package.py \
  --seed path/to/sanitized-seed.json \
  --cloud-config path/to/cloud-storage.json \
  --output artifacts/releases \
  --release-id 20250520-v1.0.0
```

This validates:
1. Seed top-level keys (`graph_config`, `versions`, `kinds`) and kind definitions (`prompt`, `behavior`, `workflow`).
2. Cloud storage configuration without API keys or secret credentials.
3. Generates `release-manifest.json` containing SHA-256 digests for all files.
4. Refuses to overwrite existing releases.

---

## 2. Deploying to Debian 12 Compute Engine VM

Transfer the release package to the target host and run the idempotent installer as root:

```bash
sudo ./deploy/install.sh /tmp/mouse-harness-20250520-v1.0.0.zip
```

The script will:
1. Install Debian 12 packages: `python3`, `python3-venv`, `ffmpeg`, `curl`, `ca-certificates`.
2. Create dedicated unprivileged system user `mouseharness`.
3. Create an isolated virtual environment using exact `requirements.lock.txt` versions.
4. Point `/opt/mouse-harness/current` to `/opt/mouse-harness/releases/20250520-v1.0.0`.
5. Configure systemd unit `mouse-harness.service` running `python -m mouse_harness.cloud_runtime`.
6. Enforce attached service account metadata auth (`MOUSE_HARNESS_AUTH_MODE=compute_metadata`).
