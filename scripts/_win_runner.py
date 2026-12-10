"""Windows process supervisor for AgentHub server (ensures clean Ctrl+C shutdown)."""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from typing import List


def is_port_in_use(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((check_host, port)) == 0


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return ""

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
    host = os.environ.get("AGENTHUB_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("AGENTHUB_PORT", "8765"))
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    lan_ip = detect_lan_ip()
    with_demo = os.environ.get("AGENTHUB_NO_DEMO", "0").strip() != "1"
    py = sys.executable

    if is_port_in_use(host, port):
        print(
            f"[AgentHub] Error: {connect_host}:{port} is already in use.\n"
            f"  - If a previous AgentHub instance is still running, stop it first.\n"
            f"  - Or set a different port: set AGENTHUB_PORT=8766 && scripts\\start_server.cmd",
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
        print(f"[AgentHub] Starting server on {host}:{port} ...")
        hub_proc = subprocess.Popen([py, "-m", "server.app", "--host", host, "--port", str(port)])
        procs.append(hub_proc)

        for _ in range(40):
            if hub_proc.poll() is not None:
                print("[AgentHub] Server exited unexpectedly.", file=sys.stderr)
                return hub_proc.returncode or 1
            if is_port_in_use(host, port):
                break
            time.sleep(0.2)

        ws_url = f"ws://{connect_host}:{port}/ws/agent"

        if with_demo:
            print("[AgentHub] Starting built-in @architect daemon (zero-polling WebSocket)...")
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

            print("[AgentHub] Starting built-in @reviewer daemon (zero-polling WebSocket)...")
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
        print(f"  AgentHub Server 已启动 (bind={host}:{port})")
        print(f"  本机访问:   http://{connect_host}:{port}")
        if lan_ip and host == "0.0.0.0":
            print(f"  局域网访问: http://{lan_ip}:{port}")
            print(f"  局域网 Daemon 接入: ws://{lan_ip}:{port}/ws/agent")
        print("  内置成员: 我(@me), Alice(@alice), @architect, @reviewer")
        print("  (如只需纯服务端，可设 set AGENTHUB_NO_DEMO=1)")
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
