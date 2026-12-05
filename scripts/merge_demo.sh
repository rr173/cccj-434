#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

PORT="${MERGE_PORT:-8200}"
DB="${MERGE_DB:-data/merge.db}"
HOST=127.0.0.1
BASE="http://$HOST:$PORT"

python3 -m radio_rights.server --host "$HOST" --port "$PORT" --db "$DB" --reset \
  >/tmp/merge-demo-server.log 2>&1 &
SERVER_PID=$!
cleanup() { kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; }
trap cleanup EXIT

for _ in $(seq 1 40); do
  if curl -fsS "$BASE/api/health" >/dev/null 2>&1; then break; fi
  sleep 0.1
done

python3 -m radio_rights.merge_demo --base-url "$BASE"
