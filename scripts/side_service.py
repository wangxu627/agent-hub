"""LAN Side Service for Team Todo live modification via Antigravity (agy) + main server restart.

Runs independently from the main AgentHub server (default port 8766) so LAN teammates
can request modifications to Team Todo, stream progress, run tests, and cleanly restart
the main AgentHub server (default port 8765, started via scripts/start_server.ps1).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from aiohttp import ClientSession, ClientTimeout, web


ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT_DIR / "data" / "side_service"
JOBS_DIR = STATE_DIR / "jobs"
UPLOADS_DIR = STATE_DIR / "uploads"
STATE_FILE = STATE_DIR / "state.json"
MAIN_LOG_FILE = STATE_DIR / "agenthub_server.log"

DATA_IMAGE_RE = re.compile(r"^data:(image/(?:png|jpeg|jpg|webp|gif));base64,(.+)$", re.DOTALL | re.IGNORECASE)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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


def find_agy_executable() -> Optional[str]:
    env_agy = os.environ.get("SIDE_SERVICE_AGY_BIN", "").strip()
    if env_agy and Path(env_agy).is_file():
        return env_agy
    found = shutil.which("agy")
    if found:
        return found
    win_default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if win_default.is_file():
        return str(win_default)
    return None


def find_venv_python() -> str:
    venv_py = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


async def run_subprocess_capture(
    cmd: List[str],
    cwd: Path = ROOT_DIR,
    timeout: float = 60.0,
) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return -1, "", f"Command timed out after {timeout}s"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _is_port_open(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((check_host, port)) == 0


def _list_main_server_pids(main_port: int) -> List[int]:
    """Find PIDs belonging to the main AgentHub server (_win_runner, server.app, built-in demo daemons)."""
    my_pid = os.getpid()
    pids: Set[int] = set()

    if os.name == "nt":
        ps_script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "Get-CimInstance Win32_Process | ForEach-Object {"
            "  $cl = $_.CommandLine;"
            "  if ($cl) { Write-Output ($_.ProcessId.ToString() + '|' + $_.ParentProcessId.ToString() + '|' + $cl) }"
            "}"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.split("|", 2)
                if len(parts) != 3:
                    continue
                try:
                    pid = int(parts[0].strip())
                except ValueError:
                    continue
                cmdline = parts[2]
                if pid == my_pid:
                    continue
                if "side_service.py" in cmdline:
                    continue
                is_runner = "_win_runner.py" in cmdline
                is_server = "server.app" in cmdline and (f"--port {main_port}" in cmdline or "--port" not in cmdline)
                is_builtin_demo = (
                    "daemon.agent_daemon" in cmdline
                    and ("dev-token-architect" in cmdline or "dev-token-reviewer" in cmdline)
                )
                if is_runner or is_server or is_builtin_demo:
                    pids.add(pid)
        except Exception:
            pass

        try:
            netstat_res = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            port_token = f":{main_port}"
            for line in netstat_res.stdout.splitlines():
                if "LISTENING" in line and port_token in line:
                    cols = line.split()
                    if cols:
                        local_addr = cols[1] if len(cols) >= 2 else ""
                        if local_addr.endswith(port_token):
                            try:
                                pid = int(cols[-1])
                                if pid != my_pid and pid > 0:
                                    pids.add(pid)
                            except ValueError:
                                pass
        except Exception:
            pass

    return sorted(pids)


async def check_main_server_health(main_port: int) -> Dict[str, Any]:
    url = f"http://127.0.0.1:{main_port}/todo/api/health"
    pids = await asyncio.to_thread(_list_main_server_pids, main_port)
    try:
        async with ClientSession(timeout=ClientTimeout(total=2.0)) as session:
            async with session.get(url) as resp:
                data = await resp.json()
                return {
                    "online": resp.status == 200,
                    "status": resp.status,
                    "health": data,
                    "pids": pids,
                }
    except Exception as exc:
        return {
            "online": False,
            "status": None,
            "error": str(exc),
            "pids": pids,
        }


def _kill_pids_sync(pids: List[int]) -> List[str]:
    notes: List[str] = []
    for pid in pids:
        if pid <= 0 or pid == os.getpid():
            continue
        if os.name == "nt":
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            )
            notes.append(f"taskkill PID {pid}: rc={res.returncode}")
        else:
            try:
                os.kill(pid, 15)
                notes.append(f"SIGTERM PID {pid}")
            except ProcessLookupError:
                pass
    return notes


def _spawn_main_server_sync(main_host: str, main_port: int) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    py_exe = find_venv_python()
    runner_script = ROOT_DIR / "scripts" / "_win_runner.py"
    env = os.environ.copy()
    env["AGENTHUB_HOST"] = main_host
    env["AGENTHUB_PORT"] = str(main_port)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    log_handle = open(MAIN_LOG_FILE, "w", encoding="utf-8", errors="replace")
    try:
        popen_kwargs: Dict[str, Any] = {
            "cwd": str(ROOT_DIR),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen([py_exe, str(runner_script)], **popen_kwargs)
        return int(proc.pid)
    finally:
        log_handle.close()


def tail_file(path: Path, max_lines: int = 80) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


class SideServiceManager:
    def __init__(self, main_host: str, main_port: int, side_port: int, auth_token: str = "") -> None:
        self.main_host = main_host
        self.main_port = main_port
        self.side_port = side_port
        self.auth_token = auth_token.strip()
        self.lan_ip = detect_lan_ip()
        self.agy_bin = find_agy_executable()

        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.job_order: List[str] = []
        self.conversation_id: str = ""
        self.active_job_id: Optional[str] = None
        self.active_proc: Optional[asyncio.subprocess.Process] = None
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.restart_lock = asyncio.Lock()
        self.sse_clients: Set[web.StreamResponse] = set()
        self.worker_task: Optional[asyncio.Task[None]] = None

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        self._load_state()

    def _load_state(self) -> None:
        if not STATE_FILE.is_file():
            return
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.conversation_id = str(raw.get("conversation_id") or "").strip()
            saved_jobs = raw.get("jobs") or []
            for j in saved_jobs[-40:]:
                jid = str(j.get("id") or "").strip()
                if not jid:
                    continue
                if j.get("status") in ("queued", "running_agy", "testing", "restarting_server"):
                    j["status"] = "interrupted"
                    j["finishedAt"] = j.get("finishedAt") or _iso_now()
                self.jobs[jid] = j
                self.job_order.append(jid)
        except Exception:
            pass

    def _save_state(self) -> None:
        ordered = [self.jobs[jid] for jid in self.job_order[-40:] if jid in self.jobs]
        payload = {
            "conversation_id": self.conversation_id,
            "jobs": ordered,
        }
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)

    async def broadcast(self, event_name: str, data: Dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
        dead: List[web.StreamResponse] = []
        for resp in list(self.sse_clients):
            try:
                await resp.write(msg)
            except Exception:
                dead.append(resp)
        for d in dead:
            self.sse_clients.discard(d)

    def _append_log(self, job: Dict[str, Any], line: str) -> None:
        logs: List[str] = job.setdefault("logs", [])
        ts = datetime.now().strftime("%H:%M:%S")
        entry = f"[{ts}] {line}"
        logs.append(entry)
        if len(logs) > 400:
            del logs[: len(logs) - 400]

    def _save_images(self, job_id: str, images: Any) -> List[str]:
        if not isinstance(images, list):
            return []
        saved_paths: List[str] = []
        for idx, item in enumerate(images[:6]):
            if not isinstance(item, str):
                continue
            m = DATA_IMAGE_RE.match(item.strip())
            if not m:
                continue
            mime, b64 = m.group(1).lower(), m.group(2)
            ext = "jpg" if "jpeg" in mime or "jpg" in mime else mime.split("/")[-1]
            try:
                raw = base64.b64decode(b64, validate=False)
            except Exception:
                continue
            if len(raw) > 10 * 1024 * 1024:
                continue
            out_path = UPLOADS_DIR / f"{job_id}_{idx}.{ext}"
            out_path.write_bytes(raw)
            saved_paths.append(str(out_path))
        return saved_paths

    def _build_task_file(self, job: Dict[str, Any]) -> Path:
        job_id = job["id"]
        spec_path = JOBS_DIR / f"{job_id}.md"
        image_paths: List[str] = job.get("imagePaths") or []
        images_section = ""
        if image_paths:
            lines = "\n".join(f"- `{p}`" for p in image_paths)
            images_section = (
                "\n## 附带截图\n"
                "用户附带了以下本地截图文件，请使用 `read_file` 查看图片内容以理解 UI/问题上下文：\n"
                f"{lines}\n"
            )

        content = f"""# Team Todo 局域网协作修改任务 ({job_id})

- 发起人: `{job['requester']}` (来源 IP: `{job.get('remoteIp', 'unknown')}`)
- 发起时间: `{job['createdAt']}`
- 项目根目录: `{ROOT_DIR}`

## 用户需求
{job['prompt']}
{images_section}
## 执行规范与安全边界（务必严格遵守）
1. **允许修改范围**：仅限与 Team Todo 直接相关的代码、文档和测试：
   - `team-todo/`（前端看板页面、JS/CSS/HTML）
   - `server/team_todo.py`（Team Todo 后端路由与数据逻辑）
   - `server/todo_cli.py`（Team Todo CLI）
   - `tests/test_team_todo.py`（Team Todo 测试）
   - `docs/TEAM_TODO_GUIDE.md`、`team-todo/SKILL.md`
   - 仅当修改涉及 AgentHub 主界面嵌入的 `/board` 入口时，才允许改动 `web/src/` 中对应部分。
2. **禁止操作**：
   - 严禁修改、清空或覆盖 `data/team_todo.json`、`data/team_todo.backup.json`、`data/agent_hub.db` 等持久化业务数据。
   - 严禁修改 `scripts/side_service.py` 或 `scripts/start_side_service.ps1`。
   - **不要**自己尝试杀掉或重启 `8765` / `8766` 端口进程！Side Service 会在你完成后统一运行测试并自动重启 `8765` 主服务。
3. **验证要求**：
   - 修改 Python 代码后，请运行 `.venv\\Scripts\\python.exe -m pytest tests/test_team_todo.py -q` 验证通过。
   - 若修改了 `team-todo/app.js` 等 JS 文件且本机有 `node`，请顺手跑 `node --check team-todo/app.js` 检查语法。
4. **输出要求**：
   - 请用简洁的中文总结：修改了哪些文件、做了什么改动、以及验证结果。
"""
        spec_path.write_text(content, encoding="utf-8")
        return spec_path

    async def restart_main_server(self, reason: str = "manual") -> Dict[str, Any]:
        async with self.restart_lock:
            await self.broadcast("server_status", {"restarting": True, "reason": reason})
            old_pids = await asyncio.to_thread(_list_main_server_pids, self.main_port)
            kill_notes = await asyncio.to_thread(_kill_pids_sync, old_pids)

            # Wait for port to become free
            for _ in range(25):
                if not _is_port_open("127.0.0.1", self.main_port):
                    break
                await asyncio.sleep(0.4)

            if _is_port_open("127.0.0.1", self.main_port):
                # One more sweep in case a child lingered
                extra_pids = await asyncio.to_thread(_list_main_server_pids, self.main_port)
                kill_notes.extend(await asyncio.to_thread(_kill_pids_sync, extra_pids))
                for _ in range(15):
                    if not _is_port_open("127.0.0.1", self.main_port):
                        break
                    await asyncio.sleep(0.4)

            if _is_port_open("127.0.0.1", self.main_port):
                result = {
                    "ok": False,
                    "error": f"端口 {self.main_port} 仍被占用，无法重启",
                    "killNotes": kill_notes,
                }
                await self.broadcast("server_status", {"restarting": False, "result": result})
                return result

            launcher_pid = await asyncio.to_thread(_spawn_main_server_sync, self.main_host, self.main_port)

            health_res: Dict[str, Any] = {"online": False}
            for _ in range(90):  # up to 45s (covers optional npm run build)
                health_res = await check_main_server_health(self.main_port)
                if health_res.get("online"):
                    break
                await asyncio.sleep(0.5)

            result = {
                "ok": bool(health_res.get("online")),
                "launcherPid": launcher_pid,
                "killNotes": kill_notes,
                "health": health_res,
                "logTail": "" if health_res.get("online") else tail_file(MAIN_LOG_FILE, 60),
            }
            await self.broadcast("server_status", {"restarting": False, "result": result})
            return result

    async def enqueue_job(
        self,
        *,
        requester: str,
        prompt: str,
        remote_ip: str,
        auto_restart: bool = True,
        run_tests: bool = True,
        continue_conversation: bool = True,
        images: Any = None,
    ) -> Dict[str, Any]:
        job_id = f"job-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        image_paths = self._save_images(job_id, images)
        job: Dict[str, Any] = {
            "id": job_id,
            "requester": (requester or "LAN用户").strip()[:40] or "LAN用户",
            "remoteIp": remote_ip,
            "prompt": prompt.strip(),
            "imagePaths": image_paths,
            "imageCount": len(image_paths),
            "autoRestart": bool(auto_restart),
            "runTests": bool(run_tests),
            "continueConversation": bool(continue_conversation),
            "status": "queued",
            "createdAt": _iso_now(),
            "startedAt": None,
            "finishedAt": None,
            "conversationId": "",
            "responseText": "",
            "streamBuffer": "",
            "logs": [],
            "changedFiles": [],
            "diffStat": "",
            "testResult": None,
            "restartResult": None,
            "error": "",
        }
        self._append_log(job, f"任务已入队 (发起人: {job['requester']} @ {remote_ip})")
        self.jobs[job_id] = job
        self.job_order.append(job_id)
        self._save_state()
        await self.queue.put(job_id)
        await self.broadcast("job_updated", self.public_job(job))
        return job

    def public_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": job["id"],
            "requester": job["requester"],
            "remoteIp": job.get("remoteIp", ""),
            "prompt": job["prompt"],
            "imageCount": job.get("imageCount", 0),
            "autoRestart": job.get("autoRestart", True),
            "runTests": job.get("runTests", True),
            "continueConversation": job.get("continueConversation", True),
            "status": job["status"],
            "createdAt": job["createdAt"],
            "startedAt": job.get("startedAt"),
            "finishedAt": job.get("finishedAt"),
            "conversationId": job.get("conversationId", ""),
            "responseText": job.get("responseText", ""),
            "streamBuffer": job.get("streamBuffer", ""),
            "logs": job.get("logs", [])[-150:],
            "changedFiles": job.get("changedFiles", []),
            "diffStat": job.get("diffStat", ""),
            "testResult": job.get("testResult"),
            "restartResult": job.get("restartResult"),
            "error": job.get("error", ""),
        }

    async def _run_agy_once(self, job: Dict[str, Any], spec_path: Path, use_conv_id: str) -> Tuple[int, Dict[str, Any]]:
        assert self.agy_bin is not None
        short_prompt = f"请阅读并执行任务说明文件 {spec_path} 中的所有要求，修改完成后汇报改动与验证结果。"
        cmd = [
            self.agy_bin,
            "-p",
            short_prompt,
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        if use_conv_id:
            cmd.extend(["--conversation", use_conv_id])

        self._append_log(job, f"启动 agy ({'续聊 ' + use_conv_id[:8] if use_conv_id else '新会话'})...")
        await self.broadcast("job_updated", self.public_job(job))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(ROOT_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
        )
        self.active_proc = proc
        result_obj: Dict[str, Any] = {}
        stderr_lines: List[str] = []

        async def read_stderr() -> None:
            assert proc.stderr is not None
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    stderr_lines.append(text)
                    self._append_log(job, f"[stderr] {text[:240]}")

        stderr_task = asyncio.create_task(read_stderr())

        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                self._append_log(job, line[:300])
                await self.broadcast("job_updated", self.public_job(job))
                continue

            etype = evt.get("event")
            if etype == "init":
                cid = str(evt.get("conversation_id") or "").strip()
                if cid:
                    job["conversationId"] = cid
                    self._append_log(job, f"agy 会话已建立: {cid}")
                    await self.broadcast("job_updated", self.public_job(job))
            elif etype == "step_update":
                su = evt.get("step_update") or {}
                stype = su.get("step_type") or ""
                state = su.get("state") or ""
                delta = su.get("text_delta") or ""
                if delta:
                    job["streamBuffer"] = (job.get("streamBuffer") or "") + delta
                tool_name = su.get("tool_name") or su.get("name") or ""
                if tool_name and state in ("ACTIVE", "RUNNING", "PENDING"):
                    self._append_log(job, f"调用工具: {tool_name}")
                elif stype and stype != "agent_response" and state == "DONE":
                    self._append_log(job, f"步骤完成: {stype}")
                if delta or tool_name:
                    await self.broadcast("job_updated", self.public_job(job))
            elif etype == "result":
                res = evt.get("result") or {}
                result_obj = res
                cid = str(res.get("conversation_id") or job.get("conversationId") or "").strip()
                if cid:
                    job["conversationId"] = cid
                if res.get("response"):
                    job["responseText"] = str(res.get("response"))
                dur = res.get("duration_seconds")
                self._append_log(job, f"agy 返回状态: {res.get('status')} (耗时 {dur:.1f}s)" if isinstance(dur, (int, float)) else f"agy 返回状态: {res.get('status')}")
                await self.broadcast("job_updated", self.public_job(job))

        await stderr_task
        rc = await proc.wait()
        self.active_proc = None
        if rc != 0 and stderr_lines and not result_obj.get("error"):
            result_obj["stderr"] = "\n".join(stderr_lines[-20:])
        return int(rc), result_obj

    async def cancel_active_job(self) -> bool:
        proc = self.active_proc
        if proc is None or proc.returncode is not None:
            return False
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        else:
            proc.terminate()
        if self.active_job_id and self.active_job_id in self.jobs:
            job = self.jobs[self.active_job_id]
            job["status"] = "cancelled"
            job["error"] = "用户手动中止"
            self._append_log(job, "任务已被手动中止")
            await self.broadcast("job_updated", self.public_job(job))
        return True

    async def worker_loop(self) -> None:
        while True:
            job_id = await self.queue.get()
            try:
                job = self.jobs.get(job_id)
                if not job or job.get("status") == "cancelled":
                    continue
                await self._execute_job(job)
            except Exception as exc:
                if job_id in self.jobs:
                    j = self.jobs[job_id]
                    j["status"] = "error"
                    j["error"] = f"Internal worker error: {exc}"
                    j["finishedAt"] = _iso_now()
                    self._append_log(j, j["error"])
                    self._save_state()
                    await self.broadcast("job_updated", self.public_job(j))
            finally:
                self.active_job_id = None
                self.queue.task_done()

    async def _execute_job(self, job: Dict[str, Any]) -> None:
        self.active_job_id = job["id"]
        job["status"] = "running_agy"
        job["startedAt"] = _iso_now()
        self._save_state()
        await self.broadcast("job_updated", self.public_job(job))

        if not self.agy_bin:
            job["status"] = "error"
            job["error"] = "未找到 agy CLI 可执行文件，请检查 PATH 或设置 SIDE_SERVICE_AGY_BIN。"
            job["finishedAt"] = _iso_now()
            self._append_log(job, job["error"])
            self._save_state()
            await self.broadcast("job_updated", self.public_job(job))
            return

        spec_path = self._build_task_file(job)
        use_conv = self.conversation_id if job.get("continueConversation") else ""
        rc, res_obj = await self._run_agy_once(job, spec_path, use_conv)

        # Fallback to a fresh conversation if resume failed
        if rc != 0 and use_conv and job.get("status") != "cancelled":
            self._append_log(job, "续聊会话失败，自动开启全新会话重试...")
            job["streamBuffer"] = ""
            rc, res_obj = await self._run_agy_once(job, spec_path, "")

        if job.get("status") == "cancelled":
            job["finishedAt"] = _iso_now()
            self._save_state()
            await self.broadcast("job_updated", self.public_job(job))
            return

        if rc != 0 or res_obj.get("status") not in (None, "SUCCESS"):
            job["status"] = "error"
            job["error"] = res_obj.get("stderr") or f"agy 执行失败 (exit={rc}, status={res_obj.get('status')})"
            job["finishedAt"] = _iso_now()
            self._append_log(job, f"执行失败: {job['error']}")
            self._save_state()
            await self.broadcast("job_updated", self.public_job(job))
            return

        if job.get("conversationId"):
            self.conversation_id = job["conversationId"]
        if not job.get("responseText") and job.get("streamBuffer"):
            job["responseText"] = job["streamBuffer"]

        # Inspect git changes
        _, st_out, _ = await run_subprocess_capture(["git", "status", "--short"], cwd=ROOT_DIR, timeout=15)
        _, diff_out, _ = await run_subprocess_capture(["git", "diff", "--stat"], cwd=ROOT_DIR, timeout=15)
        job["changedFiles"] = [line.strip() for line in st_out.splitlines() if line.strip()][:60]
        job["diffStat"] = diff_out.strip()

        # Run pytest verification if requested
        tests_ok = True
        if job.get("runTests", True):
            job["status"] = "testing"
            self._append_log(job, "正在运行 pytest tests/test_team_todo.py ...")
            await self.broadcast("job_updated", self.public_job(job))
            py_exe = find_venv_python()
            trc, tout, terr = await run_subprocess_capture(
                [py_exe, "-m", "pytest", "tests/test_team_todo.py", "-q"],
                cwd=ROOT_DIR,
                timeout=120,
            )
            tests_ok = trc == 0
            job["testResult"] = {
                "ok": tests_ok,
                "returncode": trc,
                "output": (tout + "\n" + terr).strip()[-2500:],
            }
            self._append_log(job, "测试通过 ✓" if tests_ok else f"测试失败 (rc={trc})，跳过自动重启")
            await self.broadcast("job_updated", self.public_job(job))

        if job.get("autoRestart", True) and tests_ok:
            job["status"] = "restarting_server"
            self._append_log(job, f"正在重启主服务 (端口 {self.main_port})...")
            await self.broadcast("job_updated", self.public_job(job))
            restart_res = await self.restart_main_server(reason=f"job:{job['id']}")
            job["restartResult"] = restart_res
            if restart_res.get("ok"):
                self._append_log(job, f"主服务 (端口 {self.main_port}) 已重启并健康就绪 ✓")
            else:
                self._append_log(job, f"主服务重启失败: {restart_res.get('error') or 'health check failed'}")
                job["error"] = restart_res.get("error") or "主服务重启后健康检查未通过"
                job["status"] = "error"
                job["finishedAt"] = _iso_now()
                self._save_state()
                await self.broadcast("job_updated", self.public_job(job))
                return

        job["status"] = "done" if tests_ok else "error"
        if not tests_ok and not job.get("error"):
            job["error"] = "pytest 验证未通过，请查看测试输出并继续指示修复"
        job["finishedAt"] = _iso_now()
        self._save_state()
        await self.broadcast("job_updated", self.public_job(job))


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Team Todo · AI 协作修改与重启控制台</title>
  <style>
    :root {
      --bg: #0f172a;
      --panel: #1e293b;
      --panel-2: #0b1220;
      --border: #334155;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-2: #6366f1;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .topbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 22px;
      background: #111827;
      border-bottom: 1px solid var(--border);
      position: sticky;
      top: 0;
      z-index: 10;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 17px; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--panel);
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
    .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
    .dot.err { background: var(--err); }
    .dot.warn { background: var(--warn); }
    .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
    .btn {
      border: 1px solid var(--border);
      background: var(--panel);
      color: var(--text);
      padding: 7px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .btn:hover:not(:disabled) { border-color: var(--accent); }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn.primary { background: linear-gradient(135deg, var(--accent-2), #2563eb); border-color: transparent; color: #fff; }
    .btn.danger { background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.5); color: #fca5a5; }
    .container {
      max-width: 1320px;
      margin: 0 auto;
      padding: 20px;
      display: grid;
      grid-template-columns: 440px 1fr;
      gap: 18px;
    }
    @media (max-width: 980px) {
      .container { grid-template-columns: 1fr; }
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
    }
    .card h2 { margin: 0 0 12px; font-size: 15px; display: flex; align-items: center; justify-content: space-between; }
    label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 5px; font-weight: 600; }
    input[type="text"], input[type="password"], textarea {
      width: 100%;
      background: var(--panel-2);
      border: 1px solid var(--border);
      color: var(--text);
      border-radius: 8px;
      padding: 9px 11px;
      font-size: 13px;
      font-family: inherit;
    }
    textarea { min-height: 140px; resize: vertical; }
    input:focus, textarea:focus { outline: none; border-color: var(--accent); }
    .field { margin-bottom: 12px; }
    .checks { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; font-size: 13px; }
    .checks label { display: flex; align-items: center; gap: 7px; color: var(--text); font-weight: 400; margin: 0; cursor: pointer; }
    .img-strip { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
    .img-thumb { position: relative; width: 72px; height: 72px; border-radius: 8px; overflow: hidden; border: 1px solid var(--border); }
    .img-thumb img { width: 100%; height: 100%; object-fit: cover; }
    .img-thumb button {
      position: absolute; top: 2px; right: 2px; width: 20px; height: 20px;
      border-radius: 50%; border: none; background: rgba(0,0,0,0.75); color: #fff; cursor: pointer; font-size: 12px;
    }
    .history-list { display: flex; flex-direction: column; gap: 8px; max-height: 360px; overflow-y: auto; margin-top: 12px; }
    .job-item {
      border: 1px solid var(--border);
      background: var(--panel-2);
      border-radius: 8px;
      padding: 10px 12px;
      cursor: pointer;
    }
    .job-item.active { border-color: var(--accent); background: rgba(56, 189, 248, 0.08); }
    .job-meta { display: flex; justify-content: space-between; align-items: center; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
    .job-prompt { font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .status-pill { font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; }
    .st-done { background: rgba(34,197,94,0.18); color: #86efac; }
    .st-error, .st-cancelled, .st-interrupted { background: rgba(239,68,68,0.18); color: #fca5a5; }
    .st-running_agy, .st-testing, .st-restarting_server, .st-queued { background: rgba(56,189,248,0.18); color: #7dd3fc; }
    pre {
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      font-size: 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 340px;
      overflow-y: auto;
      margin: 6px 0 12px;
    }
    .section-title { font-size: 12px; font-weight: 700; color: var(--muted); text-transform: uppercase; margin-top: 10px; }
    .hint { font-size: 12px; color: var(--muted); }
    .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <span>🛠️ Team Todo · Antigravity Side Service</span>
      <span class="badge" id="mainHealthBadge"><span class="dot" id="mainHealthDot"></span><span id="mainHealthText">检查主服务中...</span></span>
    </div>
    <div class="toolbar">
      <a class="btn" id="openTodoLink" href="#" target="_blank">📋 打开 Team Todo</a>
      <a class="btn" id="openHubLink" href="#" target="_blank">💬 打开 AgentHub</a>
      <button class="btn" id="btnRestartMain" onclick="restartMainServer()">🔄 重启主服务 (8765)</button>
      <button class="btn" onclick="viewMainLog()">📄 主服务日志</button>
    </div>
  </div>

  <div class="container">
    <div>
      <div class="card">
        <h2>
          <span>向 Antigravity 提交修改需求</span>
          <span class="hint" id="convBadge">新会话</span>
        </h2>
        <div class="field">
          <label>你的称呼（方便团队记录是谁改的）</label>
          <input type="text" id="requesterInput" placeholder="例如：Amoe / WX" />
        </div>
        <div class="field" id="tokenField" style="display:none;">
          <label>访问口令 (Side Service Token)</label>
          <input type="password" id="tokenInput" placeholder="输入访问 Token" />
        </div>
        <div class="field">
          <label>修改需求（支持直接 Ctrl+V 粘贴截图，或拖拽图片到输入框）</label>
          <textarea id="promptInput" placeholder="例如：在 Team Todo 卡片上增加复制任务链接按钮，或者修复移动端筛选栏换行问题..."></textarea>
          <div class="row" style="margin-top:6px;">
            <input type="file" id="fileInput" accept="image/*" multiple style="display:none" />
            <button class="btn" type="button" onclick="document.getElementById('fileInput').click()">🖼️ 添加截图</button>
            <span class="hint">快捷键 Ctrl/Cmd + Enter 发送</span>
          </div>
          <div class="img-strip" id="imgStrip"></div>
        </div>
        <div class="checks">
          <label><input type="checkbox" id="chkTests" checked /> 修改后运行 <code>pytest tests/test_team_todo.py</code> 验证</label>
          <label><input type="checkbox" id="chkRestart" checked /> 验证通过后自动重启主服务 (8765)</label>
          <label><input type="checkbox" id="chkContinue" checked /> 延续上一次 Antigravity 修改对话上下文</label>
        </div>
        <div class="row">
          <button class="btn primary" id="btnSubmit" onclick="submitJob()" style="flex:1; justify-content:center;">🚀 提交修改并重启</button>
          <button class="btn" type="button" onclick="resetConversation()" title="清空记忆，下次全新对话">🧹 新开会话</button>
        </div>
      </div>

      <div class="card" style="margin-top: 16px;">
        <h2><span>最近修改记录</span><span class="hint" id="queueCount"></span></h2>
        <div class="history-list" id="historyList">
          <div class="hint">暂无记录</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>
        <span id="detailTitle">任务执行详情</span>
        <div class="row">
          <span class="status-pill" id="detailStatus" style="display:none;"></span>
          <button class="btn danger" id="btnCancel" style="display:none;" onclick="cancelActiveJob()">🛑 中止任务</button>
        </div>
      </h2>
      <div id="detailEmpty" class="hint">在左侧输入修改需求提交后，这里会实时显示 Antigravity 的改代码进度、测试结果、改动文件清单与 8765 服务重启状态。</div>
      <div id="detailBody" style="display:none;">
        <div class="section-title">需求内容</div>
        <pre id="detailPrompt"></pre>

        <div class="section-title">Antigravity 实时输出 / 结果总结</div>
        <pre id="detailResponse">(等待输出...)</pre>

        <div class="section-title">执行日志</div>
        <pre id="detailLogs"></pre>

        <div id="detailFilesWrap" style="display:none;">
          <div class="section-title">Git 改动文件 & Diff 统计</div>
          <pre id="detailFiles"></pre>
        </div>

        <div id="detailTestWrap" style="display:none;">
          <div class="section-title">Pytest 验证结果</div>
          <pre id="detailTest"></pre>
        </div>

        <div id="detailRestartWrap" style="display:none;">
          <div class="section-title">主服务 (8765) 重启状态</div>
          <pre id="detailRestart"></pre>
        </div>
      </div>
    </div>
  </div>

  <script>
    let state = { jobs: [], selectedJobId: null, mainPort: 8765, requiresToken: false };
    let pendingImages = [];

    const requesterEl = document.getElementById("requesterInput");
    const tokenEl = document.getElementById("tokenInput");
    const promptEl = document.getElementById("promptInput");
    requesterEl.value = localStorage.getItem("side_requester") || "";
    tokenEl.value = localStorage.getItem("side_token") || "";
    requesterEl.addEventListener("input", () => localStorage.setItem("side_requester", requesterEl.value));
    tokenEl.addEventListener("input", () => localStorage.setItem("side_token", tokenEl.value));

    function authHeaders() {
      const h = { "Content-Type": "application/json" };
      const t = tokenEl.value.trim();
      if (t) h["X-Side-Token"] = t;
      return h;
    }

    function addImageFile(file) {
      if (!file || !file.type.startsWith("image/")) return;
      const reader = new FileReader();
      reader.onload = () => {
        if (pendingImages.length < 6) {
          pendingImages.push(reader.result);
          renderImages();
        }
      };
      reader.readAsDataURL(file);
    }

    function renderImages() {
      const strip = document.getElementById("imgStrip");
      strip.innerHTML = pendingImages.map((src, i) => `
        <div class="img-thumb">
          <img src="${src}" />
          <button onclick="pendingImages.splice(${i},1);renderImages()">×</button>
        </div>
      `).join("");
    }

    promptEl.addEventListener("paste", (e) => {
      const items = (e.clipboardData || {}).items || [];
      for (const item of items) {
        if (item.type && item.type.startsWith("image/")) {
          addImageFile(item.getAsFile());
        }
      }
    });
    promptEl.addEventListener("dragover", (e) => e.preventDefault());
    promptEl.addEventListener("drop", (e) => {
      e.preventDefault();
      for (const f of (e.dataTransfer?.files || [])) addImageFile(f);
    });
    promptEl.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        submitJob();
      }
    });
    document.getElementById("fileInput").addEventListener("change", (e) => {
      for (const f of e.target.files) addImageFile(f);
      e.target.value = "";
    });

    function statusLabel(st) {
      const map = {
        queued: "排队中",
        running_agy: "Antigravity 修改中",
        testing: "运行测试中",
        restarting_server: "重启主服务中",
        done: "已完成",
        error: "失败",
        cancelled: "已中止",
        interrupted: "已中断"
      };
      return map[st] || st;
    }

    function renderAll() {
      const hist = document.getElementById("historyList");
      if (!state.jobs.length) {
        hist.innerHTML = '<div class="hint">暂无记录</div>';
      } else {
        const sorted = [...state.jobs].reverse();
        hist.innerHTML = sorted.map((j) => `
          <div class="job-item ${j.id === state.selectedJobId ? 'active' : ''}" onclick="selectJob('${j.id}')">
            <div class="job-meta">
              <span>${escapeHtml(j.requester)} · ${j.createdAt.slice(11,19)}</span>
              <span class="status-pill st-${j.status}">${statusLabel(j.status)}</span>
            </div>
            <div class="job-prompt">${escapeHtml(j.prompt)}</div>
          </div>
        `).join("");
      }

      const job = state.jobs.find((j) => j.id === state.selectedJobId) || state.jobs[state.jobs.length - 1];
      if (!job) return;
      state.selectedJobId = job.id;

      document.getElementById("detailEmpty").style.display = "none";
      document.getElementById("detailBody").style.display = "block";
      document.getElementById("detailTitle").textContent = `${job.id} (${job.requester})`;
      const pill = document.getElementById("detailStatus");
      pill.style.display = "inline-block";
      pill.className = `status-pill st-${job.status}`;
      pill.textContent = statusLabel(job.status);

      const isActive = ["running_agy", "testing", "restarting_server"].includes(job.status);
      document.getElementById("btnCancel").style.display = job.status === "running_agy" ? "inline-flex" : "none";

      document.getElementById("detailPrompt").textContent = job.prompt + (job.imageCount ? `\n[附带 ${job.imageCount} 张截图]` : "");
      document.getElementById("detailResponse").textContent =
        job.responseText || job.streamBuffer || (isActive ? "正在思考与编辑代码..." : (job.error || "(无文本输出)"));
      document.getElementById("detailLogs").textContent = (job.logs || []).join("\n") || "(无日志)";

      const filesWrap = document.getElementById("detailFilesWrap");
      if ((job.changedFiles && job.changedFiles.length) || job.diffStat) {
        filesWrap.style.display = "block";
        document.getElementById("detailFiles").textContent =
          (job.changedFiles || []).join("\n") + (job.diffStat ? "\n\n" + job.diffStat : "");
      } else {
        filesWrap.style.display = "none";
      }

      const testWrap = document.getElementById("detailTestWrap");
      if (job.testResult) {
        testWrap.style.display = "block";
        document.getElementById("detailTest").textContent =
          `状态: ${job.testResult.ok ? "通过 ✓" : "失败 ✗"} (rc=${job.testResult.returncode})\n\n${job.testResult.output || ""}`;
      } else {
        testWrap.style.display = "none";
      }

      const rstWrap = document.getElementById("detailRestartWrap");
      if (job.restartResult) {
        rstWrap.style.display = "block";
        document.getElementById("detailRestart").textContent = JSON.stringify(job.restartResult, null, 2);
      } else {
        rstWrap.style.display = "none";
      }
    }

    function escapeHtml(s) {
      return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }

    function selectJob(id) {
      state.selectedJobId = id;
      renderAll();
    }

    async function loadStatus() {
      const resp = await fetch("/api/status");
      const data = await resp.json();
      state.jobs = data.jobs || [];
      state.mainPort = data.mainPort || 8765;
      state.requiresToken = !!data.requiresToken;
      document.getElementById("tokenField").style.display = state.requiresToken ? "block" : "none";
      document.getElementById("convBadge").textContent = data.conversationId ? `会话 ${data.conversationId.slice(0,8)}` : "新会话";

      const host = location.hostname || "127.0.0.1";
      document.getElementById("openTodoLink").href = `http://${host}:${state.mainPort}/todo/`;
      document.getElementById("openHubLink").href = `http://${host}:${state.mainPort}/`;

      updateMainHealth(data.mainHealth);
      if (!state.selectedJobId && state.jobs.length) {
        state.selectedJobId = state.jobs[state.jobs.length - 1].id;
      }
      renderAll();
    }

    function updateMainHealth(h) {
      const dot = document.getElementById("mainHealthDot");
      const txt = document.getElementById("mainHealthText");
      if (h && h.online) {
        dot.className = "dot ok";
        const c = (h.health && h.health.counts) || {};
        txt.textContent = `主服务 ${state.mainPort} 在线 (任务总数: ${c.total ?? "?"})`;
      } else {
        dot.className = "dot err";
        txt.textContent = `主服务 ${state.mainPort} 离线`;
      }
    }

    async function refreshHealth() {
      try {
        const resp = await fetch("/api/main/health");
        const data = await resp.json();
        updateMainHealth(data);
      } catch {}
    }

    async function submitJob() {
      const prompt = promptEl.value.trim();
      if (!prompt) { alert("请先填写需要修改的内容"); return; }
      const btn = document.getElementById("btnSubmit");
      btn.disabled = true;
      try {
        const resp = await fetch("/api/jobs", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            requester: requesterEl.value.trim() || "LAN用户",
            prompt,
            images: pendingImages,
            runTests: document.getElementById("chkTests").checked,
            autoRestart: document.getElementById("chkRestart").checked,
            continueConversation: document.getElementById("chkContinue").checked,
          }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          alert(data.error || "提交失败");
          return;
        }
        promptEl.value = "";
        pendingImages = [];
        renderImages();
        upsertJob(data.job);
        state.selectedJobId = data.job.id;
        renderAll();
      } finally {
        btn.disabled = false;
      }
    }

    async function cancelActiveJob() {
      await fetch("/api/jobs/cancel", { method: "POST", headers: authHeaders() });
    }

    async function resetConversation() {
      await fetch("/api/conversation/reset", { method: "POST", headers: authHeaders() });
      document.getElementById("convBadge").textContent = "新会话";
    }

    async function restartMainServer() {
      const btn = document.getElementById("btnRestartMain");
      btn.disabled = true;
      document.getElementById("mainHealthDot").className = "dot warn";
      document.getElementById("mainHealthText").textContent = `正在重启主服务 ${state.mainPort}...`;
      try {
        const resp = await fetch("/api/main/restart", { method: "POST", headers: authHeaders() });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          alert("重启失败: " + (data.error || data.logTail || "未知错误"));
        }
        await refreshHealth();
      } finally {
        btn.disabled = false;
      }
    }

    async function viewMainLog() {
      const resp = await fetch("/api/main/logs");
      const data = await resp.json();
      document.getElementById("detailEmpty").style.display = "none";
      document.getElementById("detailBody").style.display = "block";
      document.getElementById("detailTitle").textContent = "主服务日志 (agenthub_server.log)";
      document.getElementById("detailResponse").textContent = data.log || "(暂无由 Side Service 重启产生的日志，当前可能由终端直接运行中)";
    }

    function upsertJob(job) {
      const idx = state.jobs.findIndex((x) => x.id === job.id);
      if (idx >= 0) state.jobs[idx] = job;
      else state.jobs.push(job);
    }

    function connectSSE() {
      const es = new EventSource("/api/events");
      es.addEventListener("job_updated", (e) => {
        const job = JSON.parse(e.data);
        upsertJob(job);
        if (job.conversationId) {
          document.getElementById("convBadge").textContent = `会话 ${job.conversationId.slice(0,8)}`;
        }
        renderAll();
      });
      es.addEventListener("server_status", (e) => {
        const data = JSON.parse(e.data);
        if (data.restarting) {
          document.getElementById("mainHealthDot").className = "dot warn";
          document.getElementById("mainHealthText").textContent = `主服务 ${state.mainPort} 重启中...`;
        } else {
          refreshHealth();
        }
      });
    }

    loadStatus().then(connectSSE);
    setInterval(refreshHealth, 8000);
  </script>
</body>
</html>
"""


def _check_auth(manager: SideServiceManager, request: web.Request) -> Optional[web.Response]:
    if not manager.auth_token:
        return None
    header = request.headers.get("X-Side-Token", "").strip()
    auth = request.headers.get("Authorization", "").strip()
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    qtok = request.query.get("token", "").strip()
    if manager.auth_token in (header, bearer, qtok):
        return None
    return web.json_response({"error": "Invalid or missing Side Service token"}, status=401)


def create_side_app(
    *,
    main_host: str = "0.0.0.0",
    main_port: int = 8765,
    side_port: int = 8766,
    auth_token: str = "",
) -> web.Application:
    manager = SideServiceManager(
        main_host=main_host,
        main_port=main_port,
        side_port=side_port,
        auth_token=auth_token,
    )
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app["manager"] = manager

    async def on_startup(_app: web.Application) -> None:
        manager.worker_task = asyncio.create_task(manager.worker_loop())

    async def on_cleanup(_app: web.Application) -> None:
        if manager.worker_task:
            manager.worker_task.cancel()
            try:
                await manager.worker_task
            except asyncio.CancelledError:
                pass

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def index(_request: web.Request) -> web.Response:
        return web.Response(text=HTML_PAGE, content_type="text/html", charset="utf-8")

    async def health(_request: web.Request) -> web.Response:
        main_health = await check_main_server_health(manager.main_port)
        return web.json_response(
            {
                "ok": True,
                "service": "team-todo-side-service",
                "sidePort": manager.side_port,
                "mainPort": manager.main_port,
                "lanIp": manager.lan_ip,
                "agyFound": bool(manager.agy_bin),
                "activeJobId": manager.active_job_id,
                "queueSize": manager.queue.qsize(),
                "mainHealth": main_health,
            }
        )

    async def status(_request: web.Request) -> web.Response:
        main_health = await check_main_server_health(manager.main_port)
        return web.json_response(
            {
                "mainPort": manager.main_port,
                "sidePort": manager.side_port,
                "lanIp": manager.lan_ip,
                "agyFound": bool(manager.agy_bin),
                "requiresToken": bool(manager.auth_token),
                "conversationId": manager.conversation_id,
                "activeJobId": manager.active_job_id,
                "mainHealth": main_health,
                "jobs": [manager.public_job(manager.jobs[jid]) for jid in manager.job_order[-30:] if jid in manager.jobs],
            }
        )

    async def create_job(request: web.Request) -> web.Response:
        denied = _check_auth(manager, request)
        if denied:
            return denied
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return web.json_response({"error": "prompt is required"}, status=400)

        remote_ip = request.remote or ""
        job = await manager.enqueue_job(
            requester=str(body.get("requester") or "LAN用户"),
            prompt=prompt,
            remote_ip=remote_ip,
            auto_restart=bool(body.get("autoRestart", True)),
            run_tests=bool(body.get("runTests", True)),
            continue_conversation=bool(body.get("continueConversation", True)),
            images=body.get("images"),
        )
        return web.json_response({"ok": True, "job": manager.public_job(job)}, status=201)

    async def get_job(request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        job = manager.jobs.get(jid)
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response({"job": manager.public_job(job)})

    async def cancel_job(request: web.Request) -> web.Response:
        denied = _check_auth(manager, request)
        if denied:
            return denied
        ok = await manager.cancel_active_job()
        return web.json_response({"ok": ok})

    async def reset_conv(request: web.Request) -> web.Response:
        denied = _check_auth(manager, request)
        if denied:
            return denied
        manager.conversation_id = ""
        manager._save_state()
        return web.json_response({"ok": True})

    async def main_health_handler(_request: web.Request) -> web.Response:
        return web.json_response(await check_main_server_health(manager.main_port))

    async def main_restart_handler(request: web.Request) -> web.Response:
        denied = _check_auth(manager, request)
        if denied:
            return denied
        res = await manager.restart_main_server(reason=f"manual:{request.remote or 'local'}")
        return web.json_response(res, status=200 if res.get("ok") else 500)

    async def main_logs_handler(_request: web.Request) -> web.Response:
        return web.json_response({"log": tail_file(MAIN_LOG_FILE, 120)})

    async def events_sse(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)
        manager.sse_clients.add(resp)
        try:
            await resp.write(b": connected\n\n")
            while True:
                await asyncio.sleep(20)
                await resp.write(b": ping\n\n")
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            manager.sse_clients.discard(resp)
        return resp

    app.router.add_get("/", index)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/jobs", create_job)
    app.router.add_get("/api/jobs/{job_id}", get_job)
    app.router.add_post("/api/jobs/cancel", cancel_job)
    app.router.add_post("/api/conversation/reset", reset_conv)
    app.router.add_get("/api/main/health", main_health_handler)
    app.router.add_post("/api/main/restart", main_restart_handler)
    app.router.add_get("/api/main/logs", main_logs_handler)
    app.router.add_get("/api/events", events_sse)
    return app


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Team Todo LAN Side Service")
    parser.add_argument("--host", default=os.environ.get("SIDE_SERVICE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SIDE_SERVICE_PORT", "8766")))
    parser.add_argument("--main-host", default=os.environ.get("AGENTHUB_HOST", "0.0.0.0"))
    parser.add_argument("--main-port", type=int, default=int(os.environ.get("AGENTHUB_PORT", "8765")))
    parser.add_argument("--token", default=os.environ.get("SIDE_SERVICE_TOKEN", ""))
    args = parser.parse_args()

    lan_ip = detect_lan_ip()
    app = create_side_app(
        main_host=args.main_host,
        main_port=args.main_port,
        side_port=args.port,
        auth_token=args.token,
    )

    print("============================================================", flush=True)
    print(f"  Team Todo Side Service 已启动 (bind={args.host}:{args.port})", flush=True)
    print(f"  本机控制台:   http://127.0.0.1:{args.port}", flush=True)
    if lan_ip and args.host == "0.0.0.0":
        print(f"  局域网控制台: http://{lan_ip}:{args.port}", flush=True)
    print(f"  管理主服务端口: {args.main_port}", flush=True)
    print(f"  Antigravity CLI: {find_agy_executable() or '未找到'}", flush=True)
    print("============================================================", flush=True)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
