#!/usr/bin/env bash
set -euo pipefail
export MELD_SANDBOX_DATA="${MELD_SANDBOX_DATA:-/var/lib/meld-sandbox}"
python3 -m meldsandbox.api --host 127.0.0.1 --port 3000 &
api=$!
cleanup() { kill "$runner" "$api" 2>/dev/null || true; wait 2>/dev/null || true; }
trap cleanup EXIT INT TERM
sleep .5
python3 -m meldsandbox.runner --host 127.0.0.1 --port 3003 --api-url http://127.0.0.1:3000 &
runner=$!
wait -n "$api" "$runner"
