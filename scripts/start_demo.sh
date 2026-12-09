#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

PORT="${AGENTHUB_PORT:-8765}"
HOST="${AGENTHUB_HOST:-127.0.0.1}"

cleanup() {
  echo ""
  echo "[AgentHub] Stopping all processes..."
  kill "${HUB_PID:-}" "${ARCH_PID:-}" "${REV_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[1/3] Starting AgentHub server at http://${HOST}:${PORT} ..."
python3 -m server.app &
HUB_PID=$!
sleep 1.2

echo "[2/3] Starting persistent @architect daemon (zero-polling WebSocket)..."
python3 -m daemon.agent_daemon \
  --hub "ws://${HOST}:${PORT}/ws/agent" \
  --token "dev-token-architect" \
  --adapter demo \
  --persona architect \
  --auto-handoff \
  --cursor-file "data/cursor_architect.json" &
ARCH_PID=$!

echo "[3/3] Starting persistent @reviewer daemon (zero-polling WebSocket)..."
python3 -m daemon.agent_daemon \
  --hub "ws://${HOST}:${PORT}/ws/agent" \
  --token "dev-token-reviewer" \
  --adapter demo \
  --persona reviewer \
  --cursor-file "data/cursor_reviewer.json" &
REV_PID=$!

echo ""
echo "============================================================"
echo "  AgentHub 已启动! 打开浏览器访问: http://${HOST}:${PORT}"
echo "  在线 Demo Agent: @architect, @reviewer (按 Ctrl+C 全部停止)"
echo "============================================================"
wait
