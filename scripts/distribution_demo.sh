#!/usr/bin/env bash
# 发行交接一键演示：重置数据库 → 启动本地模拟平台 → 启动后端 →
# phase1（受理/幂等/互斥/回执丢失检查点）→ 重启后端（同一 SQLite）→
# phase2（恢复续跑、离线重试、延迟/重送回执、独家完成、裁定下架、
#         许可失效终止、普通撤销与迟到回执防护）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

API_PORT="${API_PORT:-8100}"
MOCK_PORT="${MOCK_PORT:-8101}"
DB="${DB:-$ROOT/data/distribution.db}"
API_BASE="http://127.0.0.1:${API_PORT}"
MOCK_BASE="http://127.0.0.1:${MOCK_PORT}"
LOG_MOCK="/tmp/distribution-demo-mock.log"
LOG_API1="/tmp/distribution-demo-api-1.log"
LOG_API2="/tmp/distribution-demo-api-2.log"
PID_MOCK=""
PID_API1=""
PID_API2=""

cleanup() {
  [[ -n "$PID_API2" ]] && kill "$PID_API2" 2>/dev/null || true
  [[ -n "$PID_API1" ]] && kill "$PID_API1" 2>/dev/null || true
  [[ -n "$PID_MOCK" ]] && kill "$PID_MOCK" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

wait_http() {
  local url="$1" tries="${2:-60}"
  for _ in $(seq 1 "$tries"); do
    if curl -fsS -o /dev/null "$url" 2>/dev/null; then return 0; fi
    sleep 0.25
  done
  echo "!! service did not become healthy: $url" >&2
  return 1
}

rm -f "$DB" "$DB-wal" "$DB-shm"
echo ">> Starting local mock partner platforms on $MOCK_BASE (log $LOG_MOCK)"
python3 -u -m radio_rights.mock_platform --host 127.0.0.1 --port "$MOCK_PORT" \
  >"$LOG_MOCK" 2>&1 &
PID_MOCK=$!
wait_http "$MOCK_BASE/mock/health"

echo ">> Starting distribution backend #1 on $API_BASE (db=$DB, reset)"
python3 -u -m radio_rights.server --host 127.0.0.1 --port "$API_PORT" \
  --db "$DB" --reset >"$LOG_API1" 2>&1 &
PID_API1=$!
wait_http "$API_BASE/api/health"

echo ">> Phase 1: submit / idempotency / exclusivity guards / lost-receipt checkpoint"
if ! python3 -m radio_rights.distribution_demo --base-url "$API_BASE" \
      --mock-url "$MOCK_BASE" --phase phase1; then
  echo "!! Phase 1 failed. API log: $LOG_API1 ; mock log: $LOG_MOCK" >&2
  exit 1
fi

echo ">> Restarting distribution backend against the same SQLite database"
kill "$PID_API1" 2>/dev/null || true
wait "$PID_API1" 2>/dev/null || true
PID_API1=""

python3 -u -m radio_rights.server --host 127.0.0.1 --port "$API_PORT" \
  --db "$DB" --no-seed >"$LOG_API2" 2>&1 &
PID_API2=$!
wait_http "$API_BASE/api/health"

echo ">> Phase 2: resume after restart; faults, ruling takedown, termination and cancel"
if ! python3 -m radio_rights.distribution_demo --base-url "$API_BASE" \
      --mock-url "$MOCK_BASE" --phase phase2; then
  echo "!! Phase 2 failed. API log: $LOG_API2 ; mock log: $LOG_MOCK" >&2
  exit 1
fi

echo
echo ">> Distribution handover demo completed."
echo "   Logs: $LOG_MOCK, $LOG_API1, $LOG_API2"
echo "   State: /tmp/dist-demo-state.json"
