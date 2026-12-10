#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

PORT="${AGENTHUB_PORT:-8765}"
HOST="${AGENTHUB_HOST:-0.0.0.0}"
CONNECT_HOST="$HOST"
if [ "$HOST" = "0.0.0.0" ] || [ -z "$HOST" ]; then
  CONNECT_HOST="127.0.0.1"
fi

LAN_IP="$(python3 -c '
import socket
ip = ""
try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
except Exception:
    pass
print(ip)
' 2>/dev/null || true)"

cleanup() {
  echo ""
  echo "[AgentHub] Stopping all processes..."
  kill "${HUB_PID:-}" "${ARCH_PID:-}" "${REV_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[AgentHub] Starting AgentHub server on ${HOST}:${PORT} ..."
python3 -m server.app --host "${HOST}" --port "${PORT}" &
HUB_PID=$!
sleep 1.2

if [ "${AGENTHUB_NO_DEMO:-0}" != "1" ]; then
  echo "[AgentHub] Starting built-in @architect daemon..."
  python3 -m daemon.agent_daemon \
    --hub "ws://${CONNECT_HOST}:${PORT}/ws/agent" \
    --token "dev-token-architect" \
    --adapter demo \
    --persona architect \
    --auto-handoff \
    --cursor-file "data/cursor_architect.json" &
  ARCH_PID=$!

  echo "[AgentHub] Starting built-in @reviewer daemon..."
  python3 -m daemon.agent_daemon \
    --hub "ws://${CONNECT_HOST}:${PORT}/ws/agent" \
    --token "dev-token-reviewer" \
    --adapter demo \
    --persona reviewer \
    --cursor-file "data/cursor_reviewer.json" &
  REV_PID=$!
fi

echo ""
echo "============================================================"
echo "  AgentHub Server 已启动 (bind=${HOST}:${PORT})"
echo "  本机访问: http://${CONNECT_HOST}:${PORT}"
if [ -n "$LAN_IP" ] && [ "$LAN_IP" != "127.0.0.1" ]; then
  echo "  局域网访问: http://${LAN_IP}:${PORT}"
  echo "  局域网 Daemon 接入: ws://${LAN_IP}:${PORT}/ws/agent"
fi
echo "  按 Ctrl+C 停止全部进程"
echo "============================================================"
wait
