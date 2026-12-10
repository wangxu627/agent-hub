"""Windows process supervisor for AgentHub demo (ensures clean Ctrl+C shutdown)."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from typing import List


def is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def terminate_all(procs: List[subprocess.Popen[bytes]]) -> None:
    for p in procs:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                    capture_output=True,
                    check=False,
                )
            except Exception:
                pass
        elif p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
    deadline = time.time() + 3.0
    for p in procs:
        if p.poll() is None:
            remaining = max(0.1, deadline - time.time())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except Exception:
                    pass

def main() -> int:
    host = os.environ.get("AGENTHUB_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENTHUB_PORT", "8765"))
    py = sys.executable

    if is_port_in_use(host, port):
        print(
            f"[AgentHub] Error: {host}:{port} is already in use.\n"
            f"  - If a previous AgentHub instance is still running, stop it first.\n"
            f"  - Or set a different port: set AGENTHUB_PORT=8766 && scripts\\start_demo.cmd",
            file=sys.stderr,
        )
        return 1

    procs: List[subprocess.Popen[bytes]] = []
    stop_requested = False

    def handle_sig(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_sig)

    try:
        print(f"[1/3] Starting AgentHub server at http://{host}:{port} ...")
        hub_proc = subprocess.Popen([py, "-m", "server.app"])
        procs.append(hub_proc)

        for _ in range(40):
            if hub_proc.poll() is not None:
                print("[AgentHub] Server exited unexpectedly.", file=sys.stderr)
                return hub_proc.returncode or 1
            if is_port_in_use(host, port):
                break
            time.sleep(0.2)

        ws_url = f"ws://{host}:{port}/ws/agent"

        print("[2/3] Starting persistent @architect daemon (zero-polling WebSocket)...")
        procs.append(
            subprocess.Popen(
                [
                    py,
                    "-m",
                    "daemon.agent_daemon",
                    "--hub",
                    ws_url,
                    "--token",
                    "dev-token-architect",
                    "--adapter",
                    "demo",
                    "--persona",
                    "architect",
                    "--auto-handoff",
                    "--cursor-file",
                    os.path.join("data", "cursor_architect.json"),
                ]
            )
        )

        print("[3/3] Starting persistent @reviewer daemon (zero-polling WebSocket)...")
        procs.append(
            subprocess.Popen(
                [
                    py,
                    "-m",
                    "daemon.agent_daemon",
                    "--hub",
                    ws_url,
                    "--token",
                    "dev-token-reviewer",
                    "--adapter",
                    "demo",
                    "--persona",
                    "reviewer",
                    "--cursor-file",
                    os.path.join("data", "cursor_reviewer.json"),
                ]
            )
        )

        print()
        print("============================================================")
        print(f"  AgentHub 已启动! 打开浏览器访问: http://{host}:{port}")
        print("  内置成员: 我(@me), Alice(@alice), @architect, @reviewer")
        print("  按 Ctrl+C 停止全部进程")
        print("============================================================")

        while not stop_requested:
            for p in procs:
                if p.poll() is not None:
                    stop_requested = True
                    break
            time.sleep(0.5)

    except KeyboardInterrupt:
        pass
    finally:
        print("\n[AgentHub] Stopping all processes...")
        terminate_all(procs)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
