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


if [ "${AGENTHUB_SKIP_WEB_BUILD:-0}" != "1" ] && [ -f "web/package.json" ]; then
  if command -v npm >/dev/null 2>&1; then
    if [ ! -d "web/node_modules" ]; then
      echo "[AgentHub] Installing web dependencies (npm install)..."
      (cd web && npm install)
    fi
    NEEDS_BUILD=0
    if [ "${AGENTHUB_FORCE_WEB_BUILD:-0}" = "1" ] || [ ! -f "web/dist/index.html" ]; then
      NEEDS_BUILD=1
    elif find web/src web/index.html web/package.json web/tsconfig.json web/vite.config.ts -type f -newer web/dist/index.html 2>/dev/null | grep -q .; then
      NEEDS_BUILD=1
    fi
    if [ "$NEEDS_BUILD" = "1" ]; then
      echo "[AgentHub] Building web frontend (npm run build)..."
      (cd web && npm run build)
      echo "[AgentHub] Web build complete."
    else
      echo "[AgentHub] Web build up-to-date (web/dist)."
    fi
  elif [ ! -f "web/dist/index.html" ]; then
    echo "[AgentHub] Error: npm not found and web/dist is missing." >&2
    exit 1
  else
    echo "[AgentHub] npm not found; using prebuilt web/dist."
  fi
fi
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
