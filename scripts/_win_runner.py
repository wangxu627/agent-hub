"""Windows process supervisor for AgentHub server (ensures clean Ctrl+C shutdown)."""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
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


def _run_npm(web_dir: Path, npm_exe: str, args: List[str]) -> int:
    if os.name == "nt":
        cmd = ["cmd.exe", "/d", "/c", npm_exe, *args]
    else:
        cmd = [npm_exe, *args]
    proc = subprocess.run(cmd, cwd=str(web_dir), check=False)
    return int(proc.returncode or 0)


def _web_needs_build(web_dir: Path) -> bool:
    if os.environ.get("AGENTHUB_FORCE_WEB_BUILD", "0").strip() == "1":
        return True
    dist_index = web_dir / "dist" / "index.html"
    if not dist_index.is_file():
        return True
    dist_mtime = dist_index.stat().st_mtime
    watch_files = [
        web_dir / "index.html",
        web_dir / "package.json",
        web_dir / "tsconfig.json",
        web_dir / "vite.config.ts",
    ]
    src_dir = web_dir / "src"
    if src_dir.is_dir():
        watch_files.extend(p for p in src_dir.rglob("*") if p.is_file())
    for p in watch_files:
        try:
            if p.is_file() and p.stat().st_mtime > dist_mtime:
                return True
        except OSError:
            continue
    return False


def ensure_web_built(root_dir: Path) -> bool:
    if os.environ.get("AGENTHUB_SKIP_WEB_BUILD", "0").strip() == "1":
        return True
    web_dir = root_dir / "web"
    pkg_json = web_dir / "package.json"
    if not pkg_json.is_file():
        return True

    dist_index = web_dir / "dist" / "index.html"
    npm_exe = shutil.which("npm")
    if not npm_exe:
        if dist_index.is_file():
            print("[AgentHub] npm not found; using prebuilt web/dist.", flush=True)
            return True
        print(
            "[AgentHub] Error: npm not found and web/dist is missing. Install Node.js or build web/ first.",
            file=sys.stderr,
        )
        return False

    node_modules = web_dir / "node_modules"
    if not node_modules.is_dir():
        print("[AgentHub] Installing web dependencies (npm install)...", flush=True)
        if _run_npm(web_dir, npm_exe, ["install"]) != 0:
            print("[AgentHub] Error: npm install failed in web/.", file=sys.stderr)
            return False

    if _web_needs_build(web_dir):
        print("[AgentHub] Building web frontend (npm run build)...", flush=True)
        if _run_npm(web_dir, npm_exe, ["run", "build"]) != 0:
            print("[AgentHub] Error: web build failed.", file=sys.stderr)
            return False
        print("[AgentHub] Web build complete.", flush=True)
    else:
        print("[AgentHub] Web build up-to-date (web/dist).", flush=True)
    return True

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
    root_dir = Path(__file__).resolve().parent.parent
    if not ensure_web_built(root_dir):
        return 1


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
