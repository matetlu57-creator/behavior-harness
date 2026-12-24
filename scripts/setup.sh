#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock.txt
.venv/bin/python -m pip install --no-deps -e .
if [ ! -f frontend/dist/index.html ]; then
  pnpm --dir frontend install --frozen-lockfile
  pnpm --dir frontend build
fi
