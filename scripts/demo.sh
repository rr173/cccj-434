#!/usr/bin/env bash
# One-command local demonstration: fresh seed, scenario run, server restart,
# and persistence verification.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

PORT="${PORT:-8000}"
DB="${DB:-$ROOT/data/demo.db}"
LOG1="/tmp/radio-rights-demo-server-1.log"
LOG2="/tmp/radio-rights-demo-server-2.log"
BASE="http://127.0.0.1:${PORT}"
PID1=""
PID2=""

cleanup() {
  if [[ -n "$PID1" ]]; then kill "$PID1" 2>/dev/null || true; fi
  if [[ -n "$PID2" ]]; then kill "$PID2" 2>/dev/null || true; fi
  wait 2>/dev/null || true
}
trap cleanup EXIT

rm -f "$DB" "$DB-wal" "$DB-shm"
echo ">> Starting fresh server on $BASE (db=$DB)"
python3 -m radio_rights.server --host 127.0.0.1 --port "$PORT" --db "$DB" --reset >"$LOG1" 2>&1 &
PID1=$!

echo ">> Running business scenarios"
if ! python3 -m radio_rights.demo --base-url "$BASE"; then
  echo "!! Scenario failed. Server log: $LOG1"
  exit 1
fi

echo ">> Stopping first server process"
kill "$PID1" 2>/dev/null || true
wait "$PID1" 2>/dev/null || true
PID1=""

echo ">> Restarting server against the same SQLite database"
python3 -m radio_rights.server --host 127.0.0.1 --port "$PORT" --db "$DB" --no-seed >"$LOG2" 2>&1 &
PID2=$!

echo ">> Verifying orders, listening versions and refunds after restart"
if ! python3 -m radio_rights.demo --base-url "$BASE" --verify-restart; then
  echo "!! Restart verification failed. Server log: $LOG2"
  exit 1
fi

echo ">> All demo flows completed. Logs: $LOG1, $LOG2"
