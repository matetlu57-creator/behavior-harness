#!/usr/bin/env bash
set -euo pipefail

# Production Linux (Debian 12) installation script for Google Cloud VM.
# Usage: sudo ./install.sh <RELEASE_ZIP_PATH>

if [[ $EUID -ne 0 ]]; then
   echo "[ERROR] install.sh must be run as root" >&2
   exit 1
fi

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <RELEASE_ZIP_PATH>" >&2
    exit 1
fi

RELEASE_ZIP="$(realpath "$1")"
if [[ ! -f "$RELEASE_ZIP" ]]; then
    echo "[ERROR] Release ZIP not found: $RELEASE_ZIP" >&2
    exit 1
fi

APP_USER="mouseharness"
APP_GROUP="mouseharness"
INSTALL_BASE="/opt/mouse-harness"
RELEASES_DIR="$INSTALL_BASE/releases"
CURRENT_SYMLINK="$INSTALL_BASE/current"
DATA_DIR="/var/lib/mouse-harness"
TMP_DIR="/var/lib/mouse-harness/tmp"
CONFIG_ENV="/etc/mouse-harness.env"
SYSTEMD_SERVICE="/etc/systemd/system/mouse-harness.service"

echo "=== [1/6] Installing Debian dependencies ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends python3 python3-venv python3-pip ffmpeg unzip curl ca-certificates

echo "=== [2/6] Provisioning dedicated system user and directories ==="
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    useradd --system --shell /usr/sbin/nologin --home-dir "$INSTALL_BASE" "$APP_USER"
fi

mkdir -p "$RELEASES_DIR"
mkdir -p "$DATA_DIR" "$TMP_DIR"
chown -R "$APP_USER:$APP_GROUP" "$DATA_DIR"
chmod 750 "$DATA_DIR"
chmod 770 "$TMP_DIR"

echo "=== [3/6] Unpacking release ==="
TMP_UNPACK="$(mktemp -d)"
trap 'rm -rf "$TMP_UNPACK"' EXIT

unzip -q "$RELEASE_ZIP" -d "$TMP_UNPACK"
if [[ ! -f "$TMP_UNPACK/release-manifest.json" ]]; then
    echo "[ERROR] Invalid release: release-manifest.json missing" >&2
    exit 1
fi

RELEASE_ID="$(python3 -c '
import json, sys, re
manifest = json.load(open(sys.argv[1]))
rid = manifest.get("release_id", "").strip()
if not rid:
    sys.exit("ERROR: release_id is empty")
if "/" in rid or "\\" in rid or ".." in rid or not re.match(r"^[a-zA-Z0-9_.-]+$", rid):
    sys.exit(f"ERROR: invalid release_id: {rid}")
print(rid)
' "$TMP_UNPACK/release-manifest.json")"

echo "Verifying manifest checksums for unpacked files..."
python3 -c '
import hashlib, json, pathlib, sys
base = pathlib.Path(sys.argv[1])
manifest = json.load(open(base / "release-manifest.json"))
for item in manifest.get("files", []):
    rel_path = item["path"]
    expected_sha = item["sha256"]
    target = base / rel_path
    if not target.is_file():
        sys.exit(f"ERROR: missing unpacked file {rel_path}")
    actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        sys.exit(f"ERROR: checksum mismatch for {rel_path}")
'	"$TMP_UNPACK"

TARGET_RELEASE="$RELEASES_DIR/$RELEASE_ID"
if [[ -d "$TARGET_RELEASE" ]]; then
    echo "[ERROR] Release $RELEASE_ID is already installed at $TARGET_RELEASE" >&2
    exit 1
fi

mv "$TMP_UNPACK" "$TARGET_RELEASE"
chown -R root:root "$TARGET_RELEASE"
chmod -R u=rwX,go=rX "$TARGET_RELEASE"

echo "=== [4/6] Creating isolated runtime virtual environment ==="
VENV_DIR="$TARGET_RELEASE/.venv"
python3 -m venv "$VENV_DIR"
if [[ -f "$TARGET_RELEASE/requirements.lock.txt" ]]; then
    "$VENV_DIR/bin/pip" install --no-cache-dir -r "$TARGET_RELEASE/requirements.lock.txt"
fi

# Switch symlink atomically
ln -sfn "$TARGET_RELEASE" "$CURRENT_SYMLINK"

echo "=== [5/6] Setting environment configuration ==="
if [[ ! -f "$CONFIG_ENV" ]]; then
    cat <<EOF > "$CONFIG_ENV"
MOUSE_HARNESS_AUTH_MODE=compute_metadata
MOUSE_HARNESS_DATA=/var/lib/mouse-harness
TMPDIR=/var/lib/mouse-harness/tmp
PORT=8080
HOST=0.0.0.0
EOF
    chmod 640 "$CONFIG_ENV"
    chown root:"$APP_GROUP" "$CONFIG_ENV"
fi

echo "=== [6/6] Configuring and activating systemd service ==="
cat <<EOF > "$SYSTEMD_SERVICE"
[Unit]
Description=Mouse Harness Cloud Runtime
After=network.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_GROUP
WorkingDirectory=$CURRENT_SYMLINK
EnvironmentFile=-$CONFIG_ENV
Environment="PYTHONPATH=$CURRENT_SYMLINK/src"
ExecStart=$CURRENT_SYMLINK/.venv/bin/python -m mouse_harness.cloud_runtime --seed deploy/seed.json --config deploy/cloud-storage.json serve
Restart=on-failure
RestartSec=5s
LimitNOFILE=65536
ProtectSystem=strict
ReadWritePaths=$DATA_DIR
ProtectHome=yes
PrivateTmp=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable mouse-harness
systemctl restart mouse-harness

echo "Waiting up to 60s for health check (http://127.0.0.1:8080/api/v1/health)..."
HEALTHY=0
for i in {1..60}; do
    RESP="$(curl -fsS http://127.0.0.1:8080/api/v1/health 2>/dev/null || true)"
    if [[ -n "$RESP" ]]; then
        WORKER_ALIVE="$(python3 -c 'import json, sys; data = json.loads(sys.argv[1]); print(str(data.get("analysis_worker_alive", False)).lower())' "$RESP" 2>/dev/null || true)"
        if [[ "$WORKER_ALIVE" == "true" ]]; then
            HEALTHY=1
            break
        fi
    fi
    sleep 1
done

if [[ $HEALTHY -ne 1 ]]; then
    echo "[ERROR] Health check failed or analysis_worker_alive is not true within 60s" >&2
    systemctl status mouse-harness --no-pager || true
    exit 1
fi

echo "=== Mouse Harness release $RELEASE_ID successfully deployed ==="
