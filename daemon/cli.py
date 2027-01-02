#!/usr/bin/env python3
"""Official `agenthub` CLI for Single-Host Multi-Bot Supervisor management.

Pure Python standard library + PyYAML (zero extra dependencies such as aiohttp).
Manages `~/.agenthub` (or `--home` / `AGENTHUB_HOME`):
  - host.yaml, bots/<handle>.yaml (0600 / icacls), reload.trigger
  - runtime/versions/<etag12>/ & runtime/active.json
  - Single OS autostart service per machine (Windows Task Scheduler / macOS LaunchAgent / Linux systemd)
  - Lazy supervisor runner (`agenthub daemon run`)
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import inspect
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape

import yaml


# Built-in AI CLI tool presets (mirrors daemon.agent_daemon.CLI_TOOL_PRESETS without importing aiohttp).
CLI_TOOL_NAMES: Tuple[str, ...] = (
    "claude",
    "codex",
    "agy",
    "grok",
    "muse",
    "codebuddy",
    "omp",
    "mcode",
    "gemini",
    "mimocode",
    "zcode",
)

# Service identifiers (shared contract across WP-A1 / WP-A2 / WP-A3).
WIN_TASK_NAME = "AgentHub-Host"
WIN_TASK_URI = r"\AgentHub-Host"
MACOS_LABEL = "fun.agenthub.supervisor"
LINUX_UNIT_NAME = "agenthub-supervisor.service"

# Online verification defaults (module-level so tests can tune cleanly).
WAIT_ONLINE_TIMEOUT = 15.0
WAIT_ONLINE_POLL_INTERVAL = 1.0
HTTP_TIMEOUT = 15.0
DOCTOR_VERSION_TIMEOUT = 2.0

_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0
_CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0
_SENSITIVE_KEYS = frozenset({"token", "signing_secret", "openai_api_key", "gemini_api_key"})


class CliError(RuntimeError):
    """User-facing CLI error that exits cleanly with code 1."""


class HttpError(CliError):
    """HTTP error returned by AgentHub server."""

    def __init__(self, status: int, payload: Any, raw: str, url: str = "") -> None:
        self.status = status
        self.payload = payload
        self.raw = raw
        self.url = url
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("error") or payload.get("detail") or payload.get("message") or "").strip()
        if not detail:
            detail = (raw or "").strip()[:300]
        msg = f"HTTP {status}: {detail}" if detail else f"HTTP {status}"
        super().__init__(msg)


# ---------------------------------------------------------------------------
# Stdio, Platform, Path & URL Helpers
# ---------------------------------------------------------------------------


def configure_stdio() -> None:
    """Switch stdout/stderr to UTF-8 on Windows to avoid GBK encoding crashes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _platform_kind() -> str:
    """Return normalized platform identifier: 'windows', 'macos', or 'linux'."""
    if os.name == "nt" or sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def resolve_home(explicit_home: Optional[str] = None) -> Path:
    """Resolve AgentHub home directory: --home > AGENTHUB_HOME > ~/.agenthub."""
    if explicit_home and explicit_home.strip():
        return Path(explicit_home.strip()).expanduser().resolve()
    env_home = os.environ.get("AGENTHUB_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".agenthub").resolve()


def _default_home() -> Path:
    return (Path.home() / ".agenthub").resolve()


def validate_handle(handle: str) -> str:
    """Validate bot handle against strict safe-filename regex (no path traversal)."""
    cleaned = (handle or "").strip()
    if not cleaned or cleaned in (".", "..") or not _HANDLE_RE.fullmatch(cleaned):
        raise CliError(f"非法 bot handle: {handle!r}（仅允许字母、数字、.、_、-）")
    return cleaned


def normalize_http_url(url: str) -> str:
    """Normalize HTTP(S) or WS(S) Hub URL into HTTP(S) base URL without trailing slash."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith("wss://"):
        raw = "https://" + raw[len("wss://") :]
    elif raw.startswith("ws://"):
        raw = "http://" + raw[len("ws://") :]
    if raw.endswith("/ws/agent"):
        raw = raw[: -len("/ws/agent")]
    return raw.rstrip("/")


def derive_ws_url(url: str) -> str:
    """Convert HTTP(S) Hub base URL into WebSocket /ws/agent URL (preserving existing ws(s) URLs)."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith(("ws://", "wss://")):
        parsed = urllib.parse.urlparse(raw)
        if not parsed.path or parsed.path == "/":
            return raw + "/ws/agent"
        return raw
    if raw.startswith("https://"):
        return "wss://" + raw[len("https://") :] + "/ws/agent"
    if raw.startswith("http://"):
        return "ws://" + raw[len("http://") :] + "/ws/agent"
    return "ws://" + raw + "/ws/agent"


def build_enriched_path(base_path: Optional[str] = None) -> str:
    """Build enriched PATH including common user tool directories across OSes."""
    current = os.environ.get("PATH", "") if base_path is None else base_path
    home = Path.home()
    extras: List[str] = [
        str(home / ".local" / "bin"),
        str(home / ".cargo" / "bin"),
        str(home / ".npm-global" / "bin"),
    ]
    if _platform_kind() == "windows":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            extras.append(str(Path(appdata) / "npm"))
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            extras.append(str(Path(localappdata) / "Programs"))
    else:
        extras.extend(["/opt/homebrew/bin", "/usr/local/bin"])

    parts: List[str] = []
    seen: set[str] = set()
    sep = os.pathsep
    for item in [*(current.split(sep) if current else []), *extras]:
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.lower() if _platform_kind() == "windows" else cleaned
        if key not in seen:
            seen.add(key)
            parts.append(cleaned)
    return sep.join(parts)


def find_uv_executable() -> Optional[str]:
    """Locate `uv` binary using enriched PATH."""
    return shutil.which("uv", path=build_enriched_path())


# ---------------------------------------------------------------------------
# File, YAML/JSON & Permission Helpers
# ---------------------------------------------------------------------------


def _tighten_secret_permissions(path: Path) -> None:
    """Apply strict owner-only permissions: chmod 0600 on POSIX, icacls on Windows."""
    if _platform_kind() == "windows":
        username = os.environ.get("USERNAME", "").strip()
        if not username:
            return
        try:
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:(R,W)"],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError:
            pass
    else:
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def _ensure_home_dirs(home: Path) -> None:
    """Ensure standard ~/.agenthub subdirectories exist."""
    for sub in (home, home / "bots", home / "cursors", home / "logs", home / "runtime", home / "runtime" / "versions"):
        sub.mkdir(parents=True, exist_ok=True)
    if _platform_kind() != "windows":
        try:
            os.chmod(home / "bots", stat.S_IRWXU)
        except OSError:
            pass


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    secret: bool = False,
    encoding: str = "utf-8",
    newline: str = "\n",
) -> None:
    """Atomically write text via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if secret and _platform_kind() != "windows":
        try:
            os.chmod(path.parent, stat.S_IRWXU)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            fh.write(text)
        if secret and _platform_kind() != "windows":
            _tighten_secret_permissions(tmp_path)
        os.replace(tmp_name, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if secret:
        _tighten_secret_permissions(path)


def _read_yaml_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _read_json_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def read_host_yaml(home: Path) -> Dict[str, Any]:
    return _read_yaml_file(home / "host.yaml")


def save_host_yaml_defaults(home: Path, *, hub_url: Optional[str] = None) -> Dict[str, Any]:
    """Ensure host.yaml records hub_url if not already set, preserving existing keys."""
    host_path = home / "host.yaml"
    data = read_host_yaml(home)
    changed = False
    if hub_url:
        norm = normalize_http_url(hub_url)
        if norm and not str(data.get("hub_url") or "").strip():
            data["hub_url"] = norm
            changed = True
    if changed or (hub_url and not host_path.exists()):
        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        _atomic_write_text(host_path, text, secret=False)
    return data


def touch_reload_trigger(home: Path) -> Path:
    """Write current unix timestamp to reload.trigger to wake DaemonSupervisor immediately."""
    trigger = home / "reload.trigger"
    _atomic_write_text(trigger, f"{time.time():.6f}\n", secret=False)
    return trigger


def read_active_runtime(home: Path) -> Dict[str, Any]:
    """Read runtime/active.json, falling back to runtime/current if present."""
    active_path = home / "runtime" / "active.json"
    data = _read_json_file(active_path)
    if data:
        result = dict(data)
        result.setdefault("version", "")
        result.setdefault("etag", "")
        result.setdefault("hub_url", "")
        result.setdefault("path", "")
        result.setdefault("updated_at", None)
        result["active_json_exists"] = True
        return result
    current_path = home / "runtime" / "current"
    if current_path.exists():
        return {
            "version": "current",
            "etag": "",
            "hub_url": "",
            "path": str(current_path.resolve()),
            "updated_at": None,
            "active_json_exists": False,
        }
    return {
        "version": "",
        "etag": "",
        "hub_url": "",
        "path": "",
        "updated_at": None,
        "active_json_exists": False,
    }


def resolve_runtime_dir(home: Path) -> Path:
    """Resolve active runtime project directory for service launch."""
    active = read_active_runtime(home)
    active_dir = str(active.get("path") or "").strip()
    if active_dir:
        candidate = Path(active_dir).expanduser()
        if candidate.exists():
            return candidate.resolve()
    current = home / "runtime" / "current"
    if current.exists():
        return current.resolve()
    # Fallback to the package root containing this cli.py (development / editable install).
    return Path(__file__).resolve().parents[1]


def infer_hub_url(home: Path, explicit_hub: Optional[str] = None) -> Optional[str]:
    """Infer Hub HTTP base URL: --hub > host.yaml > active.json > bots/*.yaml > AGENTHUB_URL."""
    if explicit_hub and explicit_hub.strip():
        return normalize_http_url(explicit_hub)

    host_cfg = read_host_yaml(home)
    host_hub = str(host_cfg.get("hub_url") or "").strip()
    if host_hub:
        return normalize_http_url(host_hub)

    active = read_active_runtime(home)
    active_hub = str(active.get("hub_url") or "").strip()
    if active_hub:
        return normalize_http_url(active_hub)

    bots_dir = home / "bots"
    if bots_dir.is_dir():
        for yaml_path in sorted(bots_dir.glob("*.yaml")):
            cfg = _read_yaml_file(yaml_path)
            for key in ("hub_http_url", "hub", "hub_url", "hub_ws_url"):
                val = str(cfg.get(key) or "").strip()
                if val:
                    norm = normalize_http_url(val)
                    if norm:
                        return norm

    env_hub = os.environ.get("AGENTHUB_URL", "").strip()
    if env_hub:
        return normalize_http_url(env_hub)
    return None


def _cursor_file_value(home: Path, handle: str) -> str:
    if home.resolve() == _default_home():
        return f"~/.agenthub/cursors/cursor_{handle}.json"
    return str(home / "cursors" / f"cursor_{handle}.json")


def write_bot_yaml(
    home: Path,
    *,
    handle: str,
    display_name: str,
    hub_ws_url: str,
    hub_http_url: str,
    token: str,
    cli_tool: str = "claude",
    adapter: str = "cli",
    no_collector: bool = False,
    enabled: bool = True,
    extra: Optional[Dict[str, Any]] = None,
) -> Path:
    """Write bots/<handle>.yaml atomically with strict secret permissions."""
    safe_handle = validate_handle(handle)
    bot_path = home / "bots" / f"{safe_handle}.yaml"
    payload: Dict[str, Any] = {
        "handle": safe_handle,
        "display_name": display_name or safe_handle,
        "hub": hub_ws_url,
        "hub_http_url": normalize_http_url(hub_http_url),
        "token": token,
        "adapter": adapter or "cli",
        "cli_tool": cli_tool or "claude",
        "cursor_file": _cursor_file_value(home, safe_handle),
        "no_collector": bool(no_collector),
        "enabled": bool(enabled),
    }
    if extra:
        for k, v in extra.items():
            if k not in payload:
                payload[k] = v
    text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    _atomic_write_text(bot_path, text, secret=True)
    return bot_path


# ---------------------------------------------------------------------------
# Process Liveness & Supervisor State
# ---------------------------------------------------------------------------


def is_pid_alive(pid: int) -> bool:
    """Check OS process liveness without killing or sending destructive signals."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if _platform_kind() == "windows":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def read_supervisor_pid(home: Path) -> Optional[int]:
    """Read supervisor PID from supervisor.pid (falling back to supervisor.state.json)."""
    pid_path = home / "supervisor.pid"
    if pid_path.is_file():
        try:
            val = int(pid_path.read_text(encoding="utf-8").strip())
            if val > 0:
                return val
        except (ValueError, OSError):
            pass
    state = read_supervisor_state(home)
    raw_pid = state.get("pid")
    try:
        val = int(raw_pid) if raw_pid is not None else 0
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def read_supervisor_state(home: Path) -> Dict[str, Any]:
    return _read_json_file(home / "supervisor.state.json")


def is_supervisor_running(home: Path) -> Tuple[bool, Optional[int]]:
    pid = read_supervisor_pid(home)
    if pid is not None and is_pid_alive(pid):
        return True, pid
    return False, pid


def _terminate_pid(pid: int) -> None:
    """Best-effort graceful termination of a process by PID."""
    if not is_pid_alive(pid):
        return
    if _platform_kind() == "windows":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError:
            pass
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HTTP Client (urllib.request only)
# ---------------------------------------------------------------------------


def http_json_request(
    method: str,
    url: str,
    *,
    token: Optional[str] = None,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = HTTP_TIMEOUT,
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Perform an HTTP JSON request using urllib.request with clear error handling."""
    req_headers: Dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "agenthub-cli/0.2",
    }
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    if headers:
        req_headers.update(headers)

    data: Optional[bytes] = None
    upper = method.upper()
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif upper in ("POST", "PUT", "PATCH"):
        data = b"{}"
        req_headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=upper)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            payload = json.loads(raw_err) if raw_err.strip() else None
        except Exception:
            payload = None
        raise HttpError(exc.code, payload, raw_err, url=url) from exc
    except urllib.error.URLError as exc:
        raise CliError(f"无法连接 Hub ({url}): {exc.reason}") from exc
    except (TimeoutError, OSError) as exc:
        raise CliError(f"请求 Hub 失败 ({url}): {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CliError(f"Hub 返回了非 JSON 响应 ({url}): {exc}") from exc


def http_download_bundle(
    url: str,
    *,
    if_none_match: Optional[str] = None,
    timeout: float = 60.0,
) -> Tuple[int, Optional[bytes], str]:
    """Download daemon-bundle.tar.gz with optional If-None-Match.

    Returns (status_code, body_or_none, normalized_etag).
    """
    req_headers: Dict[str, str] = {"User-Agent": "agenthub-cli/0.2"}
    if if_none_match:
        clean_inm = _clean_etag(if_none_match)
        if clean_inm:
            req_headers["If-None-Match"] = f'"{clean_inm}"'
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            etag = _clean_etag(resp.headers.get("ETag") or "")
            if not etag and body:
                etag = hashlib.sha256(body).hexdigest()
            return int(getattr(resp, "status", 200)), body, etag
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            etag = _clean_etag(exc.headers.get("ETag") or if_none_match or "")
            return 304, None, etag
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise HttpError(exc.code, None, raw_err, url=url) from exc
    except urllib.error.URLError as exc:
        raise CliError(f"下载 daemon bundle 失败 ({url}): {exc.reason}") from exc
    except (TimeoutError, OSError) as exc:
        raise CliError(f"下载 daemon bundle 超时或出错 ({url}): {exc}") from exc


def _clean_etag(raw: str) -> str:
    val = (raw or "").strip()
    if val.startswith("W/"):
        val = val[2:].strip()
    return val.strip('"').strip("'").strip()


def _extract_whoami_identity(resp: Dict[str, Any]) -> Tuple[str, str, bool]:
    """Extract (handle, display_name, ws_online) from /api/bot/v1/whoami response."""
    agent = resp.get("agent") if isinstance(resp.get("agent"), dict) else {}
    handle = str(agent.get("handle") or resp.get("handle") or "").strip()
    display_name = str(agent.get("display_name") or resp.get("display_name") or handle).strip()
    ws_online = bool(resp.get("ws_online"))
    return handle, display_name, ws_online


def poll_bot_online(
    hub_http_url: str,
    token: str,
    *,
    timeout: Optional[float] = None,
    poll_interval: Optional[float] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Poll GET <hub>/api/bot/v1/whoami until ws_online == True or timeout."""
    wait_sec = WAIT_ONLINE_TIMEOUT if timeout is None else float(timeout)
    interval = WAIT_ONLINE_POLL_INTERVAL if poll_interval is None else float(poll_interval)
    whoami_url = f"{normalize_http_url(hub_http_url)}/api/bot/v1/whoami"
    deadline = time.monotonic() + max(0.0, wait_sec)
    last_resp: Dict[str, Any] = {}
    while True:
        try:
            resp = http_json_request("GET", whoami_url, token=token, timeout=min(5.0, HTTP_TIMEOUT))
            last_resp = resp
            if bool(resp.get("ws_online")):
                return True, resp
        except CliError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, last_resp
        time.sleep(min(interval, remaining))


# ---------------------------------------------------------------------------
# OS Autostart Service Management (Single Host Service per Machine)
# ---------------------------------------------------------------------------


def _run_cmd(cmd: Sequence[str], *, check: bool = False, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise CliError(f"系统命令不存在: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CliError(f"命令执行超时: {' '.join(cmd)}") from exc


def _autostart_paths(home: Path) -> Dict[str, Path]:
    kind = _platform_kind()
    if kind == "windows":
        return {
            "config": home / "supervisor.task.xml",
            "runner": home / "supervisor.run.cmd",
        }
    if kind == "macos":
        return {
            "config": Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist",
        }
    return {
        "config": Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT_NAME,
    }


def _build_supervisor_command(home: Path, runtime_dir: Path) -> List[str]:
    uv_bin = find_uv_executable()
    if uv_bin:
        return [
            uv_bin,
            "run",
            "--directory",
            str(runtime_dir),
            "--project",
            str(runtime_dir),
            "python",
            "-m",
            "daemon.cli",
            "daemon",
            "run",
            "--home",
            str(home),
        ]
    return [sys.executable, "-m", "daemon.cli", "daemon", "run", "--home", str(home)]


def _render_windows_runner(home: Path, runtime_dir: Path, log_path: Path) -> str:
    uv_bin = find_uv_executable()
    if uv_bin:
        exec_line = (
            f'"{uv_bin}" run --directory "{runtime_dir}" --project "{runtime_dir}" '
            f'python -m daemon.cli daemon run --home "{home}" >> "{log_path}" 2>&1'
        )
    else:
        exec_line = (
            f'"{sys.executable}" -m daemon.cli daemon run --home "{home}" >> "{log_path}" 2>&1'
        )
    lines = [
        "@echo off",
        "setlocal",
        "set PYTHONUTF8=1",
        "set PYTHONIOENCODING=utf-8",
        f'set "AGENTHUB_HOME={home}"',
        f'cd /d "{runtime_dir}"',
        exec_line,
    ]
    return "\r\n".join(lines) + "\r\n"


def _render_windows_task_xml(runner_path: Path) -> str:
    run_escaped = xml_escape(str(runner_path), {'"': "&quot;"})
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>AgentHub Single-Host Multi-Bot Supervisor</Description>\n"
        f"    <URI>{WIN_TASK_URI}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Enabled>true</Enabled>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        "      <Command>conhost.exe</Command>\n"
        f"      <Arguments>--headless cmd.exe /d /c &quot;{run_escaped}&quot;</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _render_macos_plist(home: Path, runtime_dir: Path, log_path: Path) -> str:
    cmd = _build_supervisor_command(home, runtime_dir)
    args_xml = "\n".join(f"    <string>{xml_escape(arg)}</string>" for arg in cmd)
    enriched_path = xml_escape(build_enriched_path())
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "  <key>Label</key>\n"
        f"  <string>{MACOS_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"{args_xml}\n"
        "  </array>\n"
        "  <key>WorkingDirectory</key>\n"
        f"  <string>{xml_escape(str(runtime_dir))}</string>\n"
        "  <key>EnvironmentVariables</key>\n"
        "  <dict>\n"
        "    <key>PATH</key>\n"
        f"    <string>{enriched_path}</string>\n"
        "    <key>PYTHONUTF8</key>\n"
        "    <string>1</string>\n"
        "    <key>AGENTHUB_HOME</key>\n"
        f"    <string>{xml_escape(str(home))}</string>\n"
        "  </dict>\n"
        "  <key>RunAtLoad</key>\n"
        "  <true/>\n"
        "  <key>KeepAlive</key>\n"
        "  <true/>\n"
        "  <key>StandardOutPath</key>\n"
        f"  <string>{xml_escape(str(log_path))}</string>\n"
        "  <key>StandardErrorPath</key>\n"
        f"  <string>{xml_escape(str(log_path))}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _render_linux_unit(home: Path, runtime_dir: Path, log_path: Path) -> str:
    cmd = _build_supervisor_command(home, runtime_dir)
    exec_start = " ".join(f'"{part}"' for part in cmd)
    return (
        "[Unit]\n"
        "Description=AgentHub Single-Host Multi-Bot Supervisor\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={runtime_dir}\n"
        f'Environment="PYTHONUTF8=1"\n'
        f'Environment="AGENTHUB_HOME={home}"\n'
        f'Environment="PATH={build_enriched_path()}"\n'
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=3\n"
        f"StandardOutput=append:{log_path}\n"
        f"StandardError=append:{log_path}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _systemd_user_available() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        res = _run_cmd(["systemctl", "--user", "show-environment"], timeout=5.0)
        return res.returncode == 0
    except CliError:
        return False


def get_autostart_status(home: Path) -> Dict[str, Any]:
    """Inspect single host OS autostart status cleanly without side effects."""
    kind = _platform_kind()
    paths = _autostart_paths(home)
    cfg_path = paths["config"]
    runtime_dir = resolve_runtime_dir(home)

    if kind == "windows":
        installed = cfg_path.is_file()
        registered = False
        if shutil.which("schtasks"):
            try:
                res = _run_cmd(["schtasks", "/Query", "/TN", WIN_TASK_NAME], timeout=5.0)
                registered = res.returncode == 0
            except CliError:
                registered = False
        return {
            "platform": "windows",
            "kind": "schtasks",
            "name": WIN_TASK_URI,
            "installed": installed or registered,
            "config_exists": installed,
            "registered": registered,
            "config_path": str(cfg_path),
            "runner_path": str(paths["runner"]),
            "runtime_dir": str(runtime_dir),
        }

    if kind == "macos":
        installed = cfg_path.is_file()
        loaded = False
        if installed and shutil.which("launchctl"):
            try:
                res = _run_cmd(["launchctl", "list", MACOS_LABEL], timeout=5.0)
                loaded = res.returncode == 0
            except CliError:
                loaded = False
        return {
            "platform": "macos",
            "kind": "launchd",
            "name": MACOS_LABEL,
            "installed": installed,
            "config_exists": installed,
            "registered": loaded,
            "config_path": str(cfg_path),
            "runtime_dir": str(runtime_dir),
        }

    # Linux
    installed = cfg_path.is_file()
    systemd_ok = _systemd_user_available()
    enabled = False
    if installed and systemd_ok:
        try:
            res = _run_cmd(["systemctl", "--user", "is-enabled", LINUX_UNIT_NAME], timeout=5.0)
            enabled = res.returncode == 0
        except CliError:
            enabled = False
    return {
        "platform": "linux",
        "kind": "systemd-user" if systemd_ok else "nohup",
        "name": LINUX_UNIT_NAME,
        "installed": installed,
        "config_exists": installed,
        "registered": enabled,
        "systemd_available": systemd_ok,
        "config_path": str(cfg_path),
        "runtime_dir": str(runtime_dir),
    }


def enable_autostart(home: Path, *, start_now: bool = False) -> Dict[str, Any]:
    """Install/update the single OS autostart service for AgentHub supervisor."""
    _ensure_home_dirs(home)
    kind = _platform_kind()
    paths = _autostart_paths(home)
    runtime_dir = resolve_runtime_dir(home)
    log_path = home / "logs" / "supervisor.log"
    if not log_path.exists():
        log_path.touch()

    if kind == "windows":
        runner_path = paths["runner"]
        xml_path = paths["config"]
        runner_text = _render_windows_runner(home, runtime_dir, log_path)
        _atomic_write_text(runner_path, runner_text, encoding="utf-8", newline="")
        xml_text = _render_windows_task_xml(runner_path)
        # Task Scheduler expects UTF-16 LE with BOM.
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        xml_path.write_bytes(xml_text.encode("utf-16"))
        res = _run_cmd(["schtasks", "/Create", "/TN", WIN_TASK_NAME, "/XML", str(xml_path), "/F"])
        if res.returncode != 0:
            raise CliError(f"注册 Windows 计划任务失败: {(res.stderr or res.stdout).strip()}")
        if start_now:
            run_res = _run_cmd(["schtasks", "/Run", "/TN", WIN_TASK_NAME])
            if run_res.returncode != 0:
                raise CliError(f"启动 Windows 计划任务失败: {(run_res.stderr or run_res.stdout).strip()}")
        return get_autostart_status(home)

    if kind == "macos":
        plist_path = paths["config"]
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(plist_path, _render_macos_plist(home, runtime_dir, log_path))
        _run_cmd(["launchctl", "unload", str(plist_path)])
        res = _run_cmd(["launchctl", "load", "-w", str(plist_path)])
        if res.returncode != 0:
            raise CliError(f"加载 macOS LaunchAgent 失败: {(res.stderr or res.stdout).strip()}")
        return get_autostart_status(home)

    # Linux
    unit_path = paths["config"]
    if _systemd_user_available():
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(unit_path, _render_linux_unit(home, runtime_dir, log_path))
        _run_cmd(["systemctl", "--user", "daemon-reload"])
        args = ["systemctl", "--user", "enable"]
        if start_now:
            args.append("--now")
        args.append(LINUX_UNIT_NAME)
        res = _run_cmd(args)
        if res.returncode != 0:
            raise CliError(f"启用 systemd 用户服务失败: {(res.stderr or res.stdout).strip()}")
    elif start_now:
        _spawn_supervisor_detached(home, runtime_dir, log_path)
    return get_autostart_status(home)


def disable_autostart(home: Path) -> Dict[str, Any]:
    """Remove the single OS autostart service."""
    kind = _platform_kind()
    paths = _autostart_paths(home)

    if kind == "windows":
        if shutil.which("schtasks"):
            _run_cmd(["schtasks", "/End", "/TN", WIN_TASK_NAME])
            _run_cmd(["schtasks", "/Delete", "/TN", WIN_TASK_NAME, "/F"])
        for p in paths.values():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return get_autostart_status(home)

    if kind == "macos":
        plist_path = paths["config"]
        if plist_path.exists() and shutil.which("launchctl"):
            _run_cmd(["launchctl", "unload", str(plist_path)])
        try:
            plist_path.unlink(missing_ok=True)
        except OSError:
            pass
        return get_autostart_status(home)

    unit_path = paths["config"]
    if _systemd_user_available():
        _run_cmd(["systemctl", "--user", "disable", "--now", LINUX_UNIT_NAME])
    try:
        unit_path.unlink(missing_ok=True)
    except OSError:
        pass
    if _systemd_user_available():
        _run_cmd(["systemctl", "--user", "daemon-reload"])
    return get_autostart_status(home)


def _spawn_supervisor_detached(home: Path, runtime_dir: Path, log_path: Path) -> int:
    """Fallback launcher: start supervisor detached and record supervisor.pid."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = _build_supervisor_command(home, runtime_dir)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["AGENTHUB_HOME"] = str(home)
    env["PATH"] = build_enriched_path(env.get("PATH"))
    with open(log_path, "ab") as log_fh:
        kwargs: Dict[str, Any] = {
            "cwd": str(runtime_dir),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
        }
        if _platform_kind() == "windows":
            kwargs["creationflags"] = _CREATE_NO_WINDOW | _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
    _atomic_write_text(home / "supervisor.pid", f"{proc.pid}\n")
    return int(proc.pid)


def start_supervisor_host(home: Path) -> Dict[str, Any]:
    """Start the single host supervisor via OS service manager or detached fallback."""
    _ensure_home_dirs(home)
    running, pid = is_supervisor_running(home)
    if running:
        return {"started": False, "already_running": True, "pid": pid, "method": "existing"}

    status = get_autostart_status(home)
    kind = _platform_kind()
    runtime_dir = resolve_runtime_dir(home)
    log_path = home / "logs" / "supervisor.log"

    if kind == "windows" and status.get("registered"):
        res = _run_cmd(["schtasks", "/Run", "/TN", WIN_TASK_NAME])
        if res.returncode == 0:
            return {"started": True, "already_running": False, "pid": read_supervisor_pid(home), "method": "schtasks"}
    elif kind == "macos" and status.get("config_exists"):
        plist_path = _autostart_paths(home)["config"]
        _run_cmd(["launchctl", "unload", str(plist_path)])
        res = _run_cmd(["launchctl", "load", "-w", str(plist_path)])
        if res.returncode == 0:
            return {"started": True, "already_running": False, "pid": read_supervisor_pid(home), "method": "launchd"}
    elif kind == "linux" and status.get("config_exists") and status.get("systemd_available"):
        res = _run_cmd(["systemctl", "--user", "start", LINUX_UNIT_NAME])
        if res.returncode == 0:
            return {"started": True, "already_running": False, "pid": read_supervisor_pid(home), "method": "systemd-user"}

    new_pid = _spawn_supervisor_detached(home, runtime_dir, log_path)
    return {"started": True, "already_running": False, "pid": new_pid, "method": "nohup"}


def stop_supervisor_host(home: Path) -> Dict[str, Any]:
    """Stop the single host supervisor cleanly."""
    was_running, pid = is_supervisor_running(home)
    status = get_autostart_status(home)
    kind = _platform_kind()

    if kind == "windows" and status.get("registered"):
        _run_cmd(["schtasks", "/End", "/TN", WIN_TASK_NAME])
    elif kind == "macos" and status.get("config_exists"):
        plist_path = _autostart_paths(home)["config"]
        if shutil.which("launchctl"):
            _run_cmd(["launchctl", "unload", str(plist_path)])
    elif kind == "linux" and status.get("config_exists") and status.get("systemd_available"):
        _run_cmd(["systemctl", "--user", "stop", LINUX_UNIT_NAME])

    cur_pid = read_supervisor_pid(home) or pid
    if cur_pid and is_pid_alive(cur_pid):
        _terminate_pid(cur_pid)

    pid_path = home / "supervisor.pid"
    try:
        if pid_path.exists():
            stale = read_supervisor_pid(home)
            if not stale or not is_pid_alive(stale):
                pid_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {"stopped": True, "was_running": was_running, "pid": cur_pid}


def restart_supervisor_host(home: Path) -> Dict[str, Any]:
    """Restart the single host supervisor."""
    stop_supervisor_host(home)
    time.sleep(0.2)
    return start_supervisor_host(home)


def ensure_supervisor_running(home: Path, *, install_autostart: bool = True) -> Dict[str, Any]:
    """Ensure supervisor is running; if already alive, hot-reload via reload.trigger."""
    running, pid = is_supervisor_running(home)
    if running:
        touch_reload_trigger(home)
        return {"running": True, "pid": pid, "reloaded": True, "started": False}

    if install_autostart:
        try:
            enable_autostart(home, start_now=True)
            touch_reload_trigger(home)
            now_running, new_pid = is_supervisor_running(home)
            return {"running": True if now_running else True, "pid": new_pid, "reloaded": False, "started": True}
        except CliError:
            # Fall back to detached start if OS service manager is unavailable in this environment.
            pass

    res = start_supervisor_host(home)
    touch_reload_trigger(home)
    return {"running": True, "pid": res.get("pid"), "reloaded": False, "started": True}


# ---------------------------------------------------------------------------
# Legacy Per-Bot Service Detection & Cleanup
# ---------------------------------------------------------------------------


def detect_legacy_services(home: Path) -> List[Dict[str, str]]:
    """Detect legacy per-bot services (plist / systemd unit / Windows task.xml)."""
    found: List[Dict[str, str]] = []
    # Windows legacy tasks: ~/.agenthub/bots/<handle>.task.xml
    bots_dir = home / "bots"
    if bots_dir.is_dir():
        for xml_path in sorted(bots_dir.glob("*.task.xml")):
            handle = xml_path.name[: -len(".task.xml")]
            if handle:
                found.append(
                    {
                        "kind": "windows_schtasks",
                        "handle": handle,
                        "name": f"AgentHub-{handle}",
                        "path": str(xml_path),
                    }
                )
    # macOS legacy LaunchAgents
    launch_dir = Path.home() / "Library" / "LaunchAgents"
    if launch_dir.is_dir():
        for plist in sorted(launch_dir.glob("fun.agenthub.bot.*.plist")):
            handle = plist.name[len("fun.agenthub.bot.") : -len(".plist")]
            if handle:
                found.append(
                    {
                        "kind": "macos_launchd",
                        "handle": handle,
                        "name": f"fun.agenthub.bot.{handle}",
                        "path": str(plist),
                    }
                )
    # Linux legacy systemd user units
    systemd_dir = Path.home() / ".config" / "systemd" / "user"
    if systemd_dir.is_dir():
        for unit in sorted(systemd_dir.glob("agenthub-bot-*.service")):
            handle = unit.name[len("agenthub-bot-") : -len(".service")]
            if handle:
                found.append(
                    {
                        "kind": "linux_systemd",
                        "handle": handle,
                        "name": unit.name,
                        "path": str(unit),
                    }
                )
    return found


def cleanup_legacy_bot_service(home: Path, handle: str) -> List[str]:
    """Best-effort cleanup of any legacy per-bot service artifacts for <handle>."""
    safe_handle = validate_handle(handle)
    cleaned: List[str] = []

    # Windows
    task_name = f"AgentHub-{safe_handle}"
    task_xml = home / "bots" / f"{safe_handle}.task.xml"
    run_cmd = home / "bots" / f"{safe_handle}.run.cmd"
    if _platform_kind() == "windows" and shutil.which("schtasks"):
        try:
            q = _run_cmd(["schtasks", "/Query", "/TN", task_name], timeout=5.0)
            if q.returncode == 0:
                _run_cmd(["schtasks", "/End", "/TN", task_name], timeout=5.0)
                _run_cmd(["schtasks", "/Delete", "/TN", task_name, "/F"], timeout=5.0)
                cleaned.append(f"schtasks:{task_name}")
        except CliError:
            pass
    for p in (task_xml, run_cmd):
        if p.exists():
            try:
                p.unlink()
                cleaned.append(str(p))
            except OSError:
                pass

    # macOS
    plist = Path.home() / "Library" / "LaunchAgents" / f"fun.agenthub.bot.{safe_handle}.plist"
    if plist.exists():
        if shutil.which("launchctl"):
            try:
                _run_cmd(["launchctl", "unload", str(plist)], timeout=5.0)
            except CliError:
                pass
        try:
            plist.unlink()
            cleaned.append(str(plist))
        except OSError:
            pass

    # Linux
    unit_name = f"agenthub-bot-{safe_handle}.service"
    unit = Path.home() / ".config" / "systemd" / "user" / unit_name
    if unit.exists():
        if _systemd_user_available():
            try:
                _run_cmd(["systemctl", "--user", "disable", "--now", unit_name], timeout=5.0)
            except CliError:
                pass
        try:
            unit.unlink()
            cleaned.append(str(unit))
        except OSError:
            pass
        if _systemd_user_available():
            try:
                _run_cmd(["systemctl", "--user", "daemon-reload"], timeout=5.0)
            except CliError:
                pass

    # Legacy nohup pidfile / service-kind markers
    pid_file = home / "bots" / f"{safe_handle}.pid"
    if pid_file.exists():
        try:
            legacy_pid = int(pid_file.read_text(encoding="utf-8").strip())
            cur_sup_pid = read_supervisor_pid(home)
            if legacy_pid > 0 and legacy_pid != cur_sup_pid and is_pid_alive(legacy_pid):
                _terminate_pid(legacy_pid)
        except (ValueError, OSError):
            pass
        try:
            pid_file.unlink()
            cleaned.append(str(pid_file))
        except OSError:
            pass

    svc_kind = home / "bots" / f"{safe_handle}.service-kind"
    if svc_kind.exists():
        try:
            svc_kind.unlink()
            cleaned.append(str(svc_kind))
        except OSError:
            pass

    return cleaned


# ---------------------------------------------------------------------------
# Snapshot & Formatting (list / status)
# ---------------------------------------------------------------------------


def _index_state_bots(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Index bots from supervisor.state.json whether stored as a dict or a list."""
    raw = state.get("bots")
    indexed: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                handle = str(v.get("handle") or k).strip()
                indexed[handle] = v
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                handle = str(item.get("handle") or "").strip()
                if handle:
                    indexed[handle] = item
    return indexed


def collect_host_snapshot(home: Path) -> Dict[str, Any]:
    """Collect supervisor, runtime, autostart, and bot state (NEVER exposes raw tokens)."""
    sup_running, sup_pid = is_supervisor_running(home)
    sup_state = read_supervisor_state(home)
    state_bots = _index_state_bots(sup_state)
    runtime = read_active_runtime(home)
    autostart = get_autostart_status(home)
    host_cfg = read_host_yaml(home)

    collector_owner = str(
        sup_state.get("collector_owner")
        or sup_state.get("primary_collector_bot")
        or sup_state.get("collector_bot")
        or ""
    ).strip()
    if not collector_owner:
        for h, entry in state_bots.items():
            if entry.get("console_host") or entry.get("is_collector"):
                collector_owner = h
                break
    if not collector_owner:
        collector_owner = str(host_cfg.get("primary_collector_bot") or "").strip()

    bots: List[Dict[str, Any]] = []
    bots_dir = home / "bots"
    if bots_dir.is_dir():
        for yaml_path in sorted(bots_dir.glob("*.yaml")):
            cfg = _read_yaml_file(yaml_path)
            handle = str(cfg.get("handle") or yaml_path.stem).strip()
            st = state_bots.get(handle, {})
            enabled = bool(cfg.get("enabled", True))
            if sup_running and st:
                bot_state = str(st.get("state") or st.get("status") or ("running" if enabled else "disabled"))
                ws_online = bool(st.get("ws_online", st.get("online", False)))
                console_host = bool(st.get("console_host", st.get("is_collector", collector_owner == handle)))
            elif not enabled:
                bot_state = "disabled"
                ws_online = False
                console_host = False
            else:
                bot_state = "running" if sup_running else "stopped"
                ws_online = False
                console_host = bool(sup_running and collector_owner == handle)

            hub_http = str(cfg.get("hub_http_url") or normalize_http_url(str(cfg.get("hub") or ""))).strip()
            bot_entry: Dict[str, Any] = {
                "handle": handle,
                "display_name": str(cfg.get("display_name") or st.get("display_name") or handle),
                "cli_tool": str(cfg.get("cli_tool") or st.get("cli_tool") or ""),
                "adapter": str(cfg.get("adapter") or "cli"),
                "enabled": enabled,
                "no_collector": bool(cfg.get("no_collector", False)),
                "state": bot_state,
                "ws_online": ws_online,
                "console_host": console_host,
                "hub_http_url": hub_http,
                "config_path": str(yaml_path),
            }
            if st.get("last_error"):
                bot_entry["last_error"] = str(st["last_error"])
            # Defensive double-check: never leak secrets.
            for secret_key in _SENSITIVE_KEYS:
                bot_entry.pop(secret_key, None)
            bots.append(bot_entry)

    return {
        "home": str(home),
        "hub_url": infer_hub_url(home) or "",
        "supervisor": {
            "running": sup_running,
            "pid": sup_pid,
            "started_at": sup_state.get("started_at"),
            "updated_at": sup_state.get("updated_at"),
        },
        "runtime": runtime,
        "autostart": autostart,
        "collector_owner": collector_owner or None,
        "bots": bots,
    }


def _format_bot_table(bots: Sequence[Dict[str, Any]]) -> str:
    if not bots:
        return "（尚未注册任何本地 Bot，运行 `agenthub setup <code>` 或 `agenthub add <code>` 添加）"
    headers = ("HANDLE", "DISPLAY_NAME", "TOOL", "ENABLED", "STATE", "WS_ONLINE", "CONSOLE_HOST")
    rows: List[Tuple[str, ...]] = []
    for b in bots:
        rows.append(
            (
                str(b.get("handle", "")),
                str(b.get("display_name", "")),
                str(b.get("cli_tool", "")),
                "yes" if b.get("enabled") else "no",
                str(b.get("state", "")),
                "online" if b.get("ws_online") else "offline",
                "yes" if b.get("console_host") else "-",
            )
        )
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers), fmt.format(*("-" * w for w in widths))]
    for r in rows:
        lines.append(fmt.format(*r))
    return "\n".join(lines)


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _tail_log_lines(path: Path, n: int = 20) -> List[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:] if n > 0 else []
    except OSError:
        return []


# ---------------------------------------------------------------------------
# Subcommand Implementations
# ---------------------------------------------------------------------------


def _register_bot_flow(
    home: Path,
    *,
    onboard_code: Optional[str],
    token_arg: Optional[str],
    handle_arg: Optional[str],
    display_name_arg: Optional[str],
    hub_arg: Optional[str],
    tool_arg: Optional[str],
    no_collector_arg: bool,
    no_service: bool,
    no_wait: bool,
    install_autostart: bool,
    as_json: bool,
) -> int:
    _ensure_home_dirs(home)
    hub_http = infer_hub_url(home, hub_arg)
    if not hub_http:
        raise CliError("缺少 Hub 地址，请通过 --hub https://... 指定，或先在 host.yaml 中配置。")

    save_host_yaml_defaults(home, hub_url=hub_http)

    token = ""
    handle = (handle_arg or "").strip()
    display_name = (display_name_arg or "").strip()
    hub_ws = ""
    resolved_tool = (tool_arg or "").strip()
    resolved_no_collector = bool(no_collector_arg)

    if onboard_code:
        exchange_url = f"{hub_http}/api/onboard/{urllib.parse.quote(onboard_code.strip(), safe='')}/exchange"
        ex = http_json_request("POST", exchange_url, body={})
        token = str(ex.get("token") or "").strip()
        handle = handle or str(ex.get("handle") or ex.get("agent_handle") or "").strip()
        display_name = display_name or str(ex.get("display_name") or ex.get("displayName") or handle).strip()
        ex_http = normalize_http_url(str(ex.get("hub_http_url") or ""))
        if ex_http:
            hub_http = ex_http
        hub_ws = str(ex.get("hub_ws_url") or ex.get("hub") or "").strip()
        if not resolved_tool:
            resolved_tool = str(ex.get("cli_tool") or "").strip() or "claude"
        if not no_collector_arg and bool(ex.get("no_collector")):
            resolved_no_collector = True
    elif token_arg:
        token = token_arg.strip()
        if not handle or not display_name:
            who = http_json_request("GET", f"{hub_http}/api/bot/v1/whoami", token=token)
            w_handle, w_display, _ = _extract_whoami_identity(who)
            handle = handle or w_handle
            display_name = display_name or w_display
        if not resolved_tool:
            resolved_tool = "claude"
    else:
        raise CliError("请提供一次性配对码 <onboard_code> 或 --token。")

    if not token:
        raise CliError("兑换/鉴权结果缺少 token")
    safe_handle = validate_handle(handle)
    display_name = display_name or safe_handle
    hub_ws = hub_ws or derive_ws_url(hub_http)

    bot_yaml = write_bot_yaml(
        home,
        handle=safe_handle,
        display_name=display_name,
        hub_ws_url=hub_ws,
        hub_http_url=hub_http,
        token=token,
        cli_tool=resolved_tool,
        no_collector=resolved_no_collector,
        enabled=True,
    )

    if no_service:
        touch_reload_trigger(home)
        sup_running, _ = is_supervisor_running(home)
    else:
        svc = ensure_supervisor_running(home, install_autostart=install_autostart)
        sup_running = bool(svc.get("running"))

    ws_online: Optional[bool] = None
    log_tail: List[str] = []
    if not no_wait:
        online, _ = poll_bot_online(hub_http, token)
        ws_online = online
        if not online:
            log_tail = _tail_log_lines(home / "logs" / "supervisor.log", 20)

    result: Dict[str, Any] = {
        "ok": True if (no_wait or ws_online) else False,
        "handle": safe_handle,
        "display_name": display_name,
        "cli_tool": resolved_tool,
        "hub_http_url": hub_http,
        "hub_ws_url": hub_ws,
        "no_collector": resolved_no_collector,
        "bot_yaml": str(bot_yaml),
        "supervisor_running": sup_running,
        "ws_online": ws_online,
        "waited": not no_wait,
    }
    if not no_wait and not ws_online:
        result["error"] = f"{int(WAIT_ONLINE_TIMEOUT)} 秒内未检测到 ws_online"
        result["log_tail"] = log_tail

    if as_json:
        _print_json(result)
    elif no_wait:
        print(f"已写入 Bot 配置: {bot_yaml} (@{display_name} / {safe_handle})，已触发热加载。")
    elif ws_online:
        print(f"✅ @{display_name} ({safe_handle}) 已实时连入 AgentHub 并由后台常驻守护！")
    else:
        print(f"⚠️ {int(WAIT_ONLINE_TIMEOUT)} 秒内未检测到 @{display_name} ({safe_handle}) 在线，最近日志：", file=sys.stderr)
        if log_tail:
            for line in log_tail:
                print(line, file=sys.stderr)
        else:
            print(f"（日志文件尚不存在: {home / 'logs' / 'supervisor.log'}）", file=sys.stderr)

    return 0 if result["ok"] else 1


def cmd_setup(args: argparse.Namespace, home: Path) -> int:
    """Idempotent host initialization + optional bot registration."""
    if args.onboard_code or args.token:
        return _register_bot_flow(
            home,
            onboard_code=args.onboard_code,
            token_arg=args.token,
            handle_arg=getattr(args, "handle", None),
            display_name_arg=getattr(args, "display_name", None),
            hub_arg=args.hub,
            tool_arg=args.tool,
            no_collector_arg=bool(args.no_collector),
            no_service=bool(args.no_service),
            no_wait=bool(args.no_wait),
            install_autostart=True,
            as_json=bool(args.json),
        )

    # Host-only idempotent initialization (no onboard_code and no --token).
    _ensure_home_dirs(home)
    hub_http = infer_hub_url(home, args.hub)
    if hub_http:
        save_host_yaml_defaults(home, hub_url=hub_http)
    sup_running = False
    if not args.no_service:
        svc = ensure_supervisor_running(home, install_autostart=True)
        sup_running = bool(svc.get("running"))
    else:
        sup_running, _ = is_supervisor_running(home)

    payload = {
        "ok": True,
        "home": str(home),
        "hub_url": hub_http or "",
        "supervisor_running": sup_running,
        "autostart": get_autostart_status(home),
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"✅ AgentHub 宿主目录已初始化: {home}")
        if hub_http:
            print(f"   默认 Hub: {hub_http}")
        print(f"   Supervisor 运行状态: {'运行中' if sup_running else '未运行'}")
    return 0


def cmd_add(args: argparse.Namespace, home: Path) -> int:
    """1-second incremental onboarding for Bot #2, #3, ... (zero bundle download, zero uv sync)."""
    return _register_bot_flow(
        home,
        onboard_code=args.onboard_code,
        token_arg=None,
        handle_arg=None,
        display_name_arg=None,
        hub_arg=args.hub,
        tool_arg=args.tool,
        no_collector_arg=bool(args.no_collector),
        no_service=False,
        no_wait=bool(args.no_wait),
        install_autostart=False,
        as_json=bool(args.json),
    )


def cmd_list(args: argparse.Namespace, home: Path) -> int:
    snap = collect_host_snapshot(home)
    bots = snap["bots"]
    if args.json:
        _print_json(
            {
                "bots": bots,
                "count": len(bots),
                "supervisor_running": snap["supervisor"]["running"],
                "supervisor_pid": snap["supervisor"]["pid"],
            }
        )
    else:
        print(_format_bot_table(bots))
    return 0


def cmd_status(args: argparse.Namespace, home: Path) -> int:
    snap = collect_host_snapshot(home)
    if args.json:
        _print_json(snap)
        return 0

    sup = snap["supervisor"]
    rt = snap["runtime"]
    auto = snap["autostart"]
    sup_str = f"运行中 (PID {sup['pid']})" if sup["running"] else "已停止"
    rt_ver = rt.get("version") or "未安装"
    rt_path = rt.get("path") or "-"
    auto_str = f"已安装 ({auto.get('kind')})" if auto.get("installed") else f"未安装 ({auto.get('kind')})"

    print(f"AgentHub Home    : {snap['home']}")
    print(f"Supervisor       : {sup_str}")
    print(f"Runtime Version  : {rt_ver}")
    print(f"Runtime Path     : {rt_path}")
    print(f"Autostart        : {auto_str}")
    print(f"Collector Owner  : {snap['collector_owner'] or '-'}")
    print(f"Hub URL          : {snap['hub_url'] or '-'}")
    print("")
    print(_format_bot_table(snap["bots"]))
    return 0


def _update_bot_yaml_field(home: Path, handle: str, updates: Dict[str, Any]) -> Tuple[Path, Dict[str, Any]]:
    safe_handle = validate_handle(handle)
    bot_path = home / "bots" / f"{safe_handle}.yaml"
    if not bot_path.is_file():
        raise CliError(f"未找到 Bot 配置: {safe_handle} ({bot_path})")
    cfg = _read_yaml_file(bot_path)
    cfg.update(updates)
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    _atomic_write_text(bot_path, text, secret=True)
    return bot_path, cfg


def cmd_start(args: argparse.Namespace, home: Path) -> int:
    if args.handle:
        bot_path, _ = _update_bot_yaml_field(home, args.handle, {"enabled": True})
        touch_reload_trigger(home)
        running, pid = is_supervisor_running(home)
        sup_started = False
        if not running:
            svc = start_supervisor_host(home)
            running = True
            pid = svc.get("pid")
            sup_started = bool(svc.get("started"))
        payload = {
            "ok": True,
            "action": "start",
            "handle": args.handle,
            "enabled": True,
            "bot_yaml": str(bot_path),
            "supervisor_running": running,
            "supervisor_pid": pid,
            "supervisor_started": sup_started,
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"已启用 Bot `{args.handle}` 并触发热加载。")
        return 0

    res = start_supervisor_host(home)
    payload = {"ok": True, "action": "start", "target": "supervisor", **res}
    if args.json:
        _print_json(payload)
    else:
        if res.get("already_running"):
            print(f"AgentHub Supervisor 已在运行 (PID {res.get('pid')})。")
        else:
            print(f"已启动 AgentHub Supervisor (方式: {res.get('method')}, PID: {res.get('pid')})。")
    return 0


def cmd_stop(args: argparse.Namespace, home: Path) -> int:
    if args.handle:
        bot_path, _ = _update_bot_yaml_field(home, args.handle, {"enabled": False})
        touch_reload_trigger(home)
        payload = {
            "ok": True,
            "action": "stop",
            "handle": args.handle,
            "enabled": False,
            "bot_yaml": str(bot_path),
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"已停用 Bot `{args.handle}` 并触发热加载。")
        return 0

    res = stop_supervisor_host(home)
    payload = {"ok": True, "action": "stop", "target": "supervisor", **res}
    if args.json:
        _print_json(payload)
    else:
        print("已停止 AgentHub Supervisor。")
    return 0


def cmd_restart(args: argparse.Namespace, home: Path) -> int:
    if args.handle:
        ts = round(time.time(), 6)
        bot_path, cfg = _update_bot_yaml_field(home, args.handle, {"_restarted_at": ts})
        touch_reload_trigger(home)
        payload = {
            "ok": True,
            "action": "restart",
            "handle": args.handle,
            "enabled": bool(cfg.get("enabled", True)),
            "restarted_at": ts,
            "bot_yaml": str(bot_path),
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"已触发重启 Bot `{args.handle}`。")
        return 0

    res = restart_supervisor_host(home)
    payload = {"ok": True, "action": "restart", "target": "supervisor", **res}
    if args.json:
        _print_json(payload)
    else:
        print(f"已重启 AgentHub Supervisor (方式: {res.get('method')}, PID: {res.get('pid')})。")
    return 0


def cmd_logs(args: argparse.Namespace, home: Path) -> int:
    handle = validate_handle(args.handle) if args.handle else None
    sup_log = home / "logs" / "supervisor.log"
    use_legacy = False
    log_path = sup_log
    if not sup_log.is_file() and handle:
        legacy_log = home / "logs" / f"{handle}.log"
        if legacy_log.is_file():
            log_path = legacy_log
            use_legacy = True

    if not log_path.is_file():
        raise CliError(f"日志文件不存在: {log_path}")

    needle = handle.lower() if (handle and not use_legacy) else None
    n_lines = max(0, int(args.lines))

    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        all_lines = fh.readlines()
        if needle:
            matched = [line for line in all_lines if needle in line.lower()]
        else:
            matched = all_lines
        tail = matched[-n_lines:] if n_lines > 0 else []
        for line in tail:
            sys.stdout.write(line)
        sys.stdout.flush()

        if not args.follow:
            return 0

        pos = fh.tell()
        try:
            while True:
                try:
                    cur_size = log_path.stat().st_size
                except OSError:
                    cur_size = pos
                if cur_size < pos:
                    fh.seek(0)
                    pos = 0
                line = fh.readline()
                if line:
                    pos = fh.tell()
                    if not needle or needle in line.lower():
                        sys.stdout.write(line)
                        sys.stdout.flush()
                else:
                    time.sleep(0.25)
        except KeyboardInterrupt:
            return 0


def cmd_remove(args: argparse.Namespace, home: Path) -> int:
    safe_handle = validate_handle(args.handle)
    bot_path = home / "bots" / f"{safe_handle}.yaml"
    existed = bot_path.is_file()
    if existed:
        bot_path.unlink()
    legacy_cleaned = cleanup_legacy_bot_service(home, safe_handle)
    touch_reload_trigger(home)

    if not existed and not legacy_cleaned:
        raise CliError(f"未找到 Bot `{safe_handle}`（{bot_path} 不存在）")

    payload = {
        "ok": True,
        "handle": safe_handle,
        "removed_yaml": existed,
        "bot_yaml": str(bot_path),
        "legacy_cleaned": legacy_cleaned,
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"已移除 Bot `{safe_handle}` 并通知 Supervisor 断开连接。")
        if legacy_cleaned:
            print(f"已清理旧版单 Bot 残留项: {', '.join(legacy_cleaned)}")
    return 0


def _probe_executable(name: str, enriched_path: str, *, probe_version: bool = True) -> Dict[str, Any]:
    found = shutil.which(name, path=enriched_path)
    if not found and name == "python":
        found = shutil.which("python3", path=enriched_path) or sys.executable
    if not found:
        return {"name": name, "installed": False, "path": None, "version": None}

    version_str: Optional[str] = None
    if probe_version:
        try:
            res = subprocess.run(
                [found, "--version"],
                capture_output=True,
                text=True,
                timeout=DOCTOR_VERSION_TIMEOUT,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
            output = (res.stdout or res.stderr or "").strip()
            if output:
                version_str = output.splitlines()[0].strip()[:120]
        except (subprocess.TimeoutExpired, OSError):
            version_str = None
    return {"name": name, "installed": True, "path": found, "version": version_str}


def cmd_doctor(args: argparse.Namespace, home: Path) -> int:
    enriched = build_enriched_path()
    cli_tools: Dict[str, Dict[str, Any]] = {}
    for tool in CLI_TOOL_NAMES:
        cli_tools[tool] = _probe_executable(tool, enriched, probe_version=True)

    system_tools: Dict[str, Dict[str, Any]] = {
        "uv": _probe_executable("uv", enriched, probe_version=True),
        "python": _probe_executable("python", enriched, probe_version=True),
    }

    sup_running, sup_pid = is_supervisor_running(home)
    autostart = get_autostart_status(home)
    runtime = read_active_runtime(home)
    runtime_path = str(runtime.get("path") or "")
    runtime_ok = bool(runtime_path and Path(runtime_path).is_dir())
    legacy_services = detect_legacy_services(home)

    suggestions: List[str] = []
    if legacy_services:
        suggestions.append("检测到旧版单 Bot 服务，建议运行 `agenthub migrate-legacy` 统一迁移到单机多 Bot Supervisor。")
    if not system_tools["uv"]["installed"]:
        suggestions.append("未检测到 `uv`，建议安装 Astral uv 以支持受管 Python 运行时。")
    if not any(info["installed"] for info in cli_tools.values()):
        suggestions.append("未检测到任何受支持的本地 AI CLI（如 claude / codex / gemini），请先安装至少一个 CLI。")

    payload = {
        "ok": True,
        "home": str(home),
        "platform": _platform_kind(),
        "cli_tools": cli_tools,
        "installed_cli_tools": [k for k, v in cli_tools.items() if v["installed"]],
        "system_tools": system_tools,
        "supervisor": {
            "running": sup_running,
            "pid": sup_pid,
            "state_file_exists": (home / "supervisor.state.json").is_file(),
        },
        "autostart": autostart,
        "runtime": {
            **runtime,
            "path_exists": runtime_ok,
        },
        "legacy_services": legacy_services,
        "suggestions": suggestions,
    }

    if args.json:
        _print_json(payload)
        return 0

    print(f"AgentHub Doctor ({payload['platform']})")
    print(f"Home             : {home}")
    print(f"Supervisor       : {'运行中 (PID ' + str(sup_pid) + ')' if sup_running else '未运行'}")
    print(f"Autostart        : {'已安装' if autostart.get('installed') else '未安装'} ({autostart.get('kind')})")
    print(f"Runtime          : {runtime.get('version') or '未配置'} -> {runtime_path or '-'}")
    print("")
    print("System Tools:")
    for name, info in system_tools.items():
        mark = "OK" if info["installed"] else "MISSING"
        ver = f" ({info['version']})" if info["version"] else ""
        print(f"  - {name:<10} [{mark}] {info['path'] or '-'}{ver}")
    print("")
    print("AI CLI Tools:")
    for name, info in cli_tools.items():
        mark = "OK" if info["installed"] else "-"
        ver = f" ({info['version']})" if info["version"] else ""
        print(f"  - {name:<10} [{mark}] {info['path'] or ''}{ver}")
    if legacy_services:
        print("")
        print(f"Legacy Per-Bot Services ({len(legacy_services)}):")
        for svc in legacy_services:
            print(f"  - {svc['handle']} ({svc['kind']}): {svc['path']}")
    if suggestions:
        print("")
        print("Suggestions:")
        for s in suggestions:
            print(f"  * {s}")
    return 0


def cmd_autostart(args: argparse.Namespace, home: Path) -> int:
    action = args.autostart_action
    if action == "status":
        st = get_autostart_status(home)
        if args.json:
            _print_json(st)
        else:
            print(f"Platform   : {st['platform']} ({st['kind']})")
            print(f"Service    : {st['name']}")
            print(f"Installed  : {'yes' if st['installed'] else 'no'}")
            print(f"Registered : {'yes' if st['registered'] else 'no'}")
            print(f"Config     : {st['config_path']}")
            print(f"Runtime    : {st['runtime_dir']}")
        return 0

    if action == "enable":
        st = enable_autostart(home, start_now=False)
        if args.json:
            _print_json({"ok": True, "action": "enable", **st})
        else:
            print(f"✅ 已启用开机自启服务: {st['name']} ({st['config_path']})")
        return 0

    if action == "disable":
        st = disable_autostart(home)
        if args.json:
            _print_json({"ok": True, "action": "disable", **st})
        else:
            print(f"已移除开机自启服务: {st['name']}")
        return 0

    raise CliError(f"未知 autostart 操作: {action}")


# ---------------------------------------------------------------------------
# Versioned Bundle Update (NEVER deletes an in-use version dir)
# ---------------------------------------------------------------------------


def _safe_extract_tar_gz(bundle_bytes: bytes, dest_dir: Path) -> Path:
    """Safely extract tar.gz bundle into dest_dir (blocking path traversal) and return project root."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    import io

    with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            name = member.name
            if not name or name.startswith(("/", "\\")):
                raise CliError(f"非法 tar 成员路径: {name!r}")
            target = (resolved_dest / name).resolve()
            try:
                target.relative_to(resolved_dest)
            except ValueError as exc:
                raise CliError(f"检测到 tar 路径穿越: {name!r}") from exc
            if member.issym() or member.islnk():
                raise CliError(f"bundle 不允许包含符号/硬链接: {name!r}")
        extract_kwargs: Dict[str, Any] = {}
        if "filter" in inspect.signature(tf.extract).parameters:
            extract_kwargs["filter"] = "data"
        for member in members:
            tf.extract(member, path=resolved_dest, **extract_kwargs)

    if (resolved_dest / "pyproject.toml").is_file() and (resolved_dest / "daemon").is_dir():
        return resolved_dest
    subdirs = [p for p in resolved_dest.iterdir() if p.is_dir()]
    if len(subdirs) == 1 and (subdirs[0] / "pyproject.toml").is_file() and (subdirs[0] / "daemon").is_dir():
        return subdirs[0]
    raise CliError("daemon-bundle.tar.gz 缺少 pyproject.toml 或 daemon/ 目录")


def _run_uv_sync(project_dir: Path) -> None:
    """Run `uv sync` in the unpacked version directory."""
    uv_bin = find_uv_executable()
    if not uv_bin:
        raise CliError("找不到 `uv`，无法在新的运行时目录执行 `uv sync`。")
    env = dict(os.environ)
    env["PATH"] = build_enriched_path(env.get("PATH"))
    res = subprocess.run(
        [uv_bin, "sync"],
        cwd=str(project_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        creationflags=_CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()[-500:]
        raise CliError(f"`uv sync` 执行失败 (退出码 {res.returncode}): {detail}")


def _update_posix_current_symlink(home: Path, version_dir: Path) -> None:
    """Atomically update runtime/current symlink on POSIX (best-effort)."""
    if _platform_kind() == "windows":
        return
    runtime_root = home / "runtime"
    current_link = runtime_root / "current"
    if current_link.exists() and not current_link.is_symlink():
        # Legacy real directory; never delete an active dir in-place.
        return
    tmp_link = runtime_root / f".current.tmp.{os.getpid()}"
    try:
        tmp_link.unlink(missing_ok=True)
        rel_target = os.path.relpath(version_dir, runtime_root)
        os.symlink(rel_target, tmp_link)
        os.replace(tmp_link, current_link)
    except OSError:
        try:
            tmp_link.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_old_versions(home: Path, *, active_dir: Path, keep_recent: int = 2) -> List[str]:
    """Best-effort prune unused runtime/versions/* keeping active + N most recent."""
    versions_dir = home / "runtime" / "versions"
    if not versions_dir.is_dir():
        return []
    active_resolved = active_dir.resolve()
    candidates: List[Tuple[float, Path]] = []
    for child in versions_dir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((mtime, child))
    candidates.sort(key=lambda pair: pair[0], reverse=True)

    keep_set = {active_resolved}
    for _, p in candidates:
        if len(keep_set) >= max(1, keep_recent):
            break
        keep_set.add(p.resolve())

    pruned: List[str] = []
    for _, p in candidates:
        if p.resolve() in keep_set:
            continue
        try:
            shutil.rmtree(p)
            pruned.append(p.name)
        except (PermissionError, OSError):
            # Windows may keep old running executables locked; ignore cleanly.
            pass
    return pruned


def cmd_update(args: argparse.Namespace, home: Path) -> int:
    _ensure_home_dirs(home)
    hub_http = infer_hub_url(home, args.hub)
    if not hub_http:
        raise CliError("缺少 Hub 地址，请通过 --hub https://... 指定。")

    active = read_active_runtime(home)
    current_etag = _clean_etag(str(active.get("etag") or ""))
    current_version = str(active.get("version") or "")
    current_path = str(active.get("path") or "")

    bundle_url = f"{hub_http}/install/daemon-bundle.tar.gz"
    inm = None if args.force else (current_etag or None)
    status_code, body, latest_etag = http_download_bundle(bundle_url, if_none_match=inm)

    if status_code == 304 or (current_etag and latest_etag == current_etag and not args.force):
        payload = {
            "ok": True,
            "updated": False,
            "up_to_date": True,
            "update_available": False,
            "version": current_version,
            "etag": current_etag or latest_etag,
            "path": current_path,
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"已是最新版本 ({current_version or latest_etag[:12]})，无需更新。")
        return 0

    if body is None:
        raise CliError("服务端返回空 bundle 内容")

    safe_etag_prefix = re.sub(r"[^A-Za-z0-9._-]+", "", latest_etag[:12]) or hashlib.sha256(body).hexdigest()[:12]

    if args.check:
        payload = {
            "ok": True,
            "updated": False,
            "up_to_date": False,
            "update_available": True,
            "current_version": current_version,
            "current_etag": current_etag,
            "latest_version": safe_etag_prefix,
            "latest_etag": latest_etag,
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"发现新版本: {safe_etag_prefix}（当前: {current_version or '未安装'}），运行 `agenthub update` 进行更新。")
        return 0

    versions_dir = home / "runtime" / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)
    target_version = safe_etag_prefix
    target_dir = versions_dir / target_version
    if target_dir.exists():
        # Never delete or overwrite an active/existing version directory in-place!
        target_version = f"{safe_etag_prefix}-{int(time.time())}"
        target_dir = versions_dir / target_version

    stage_dir = versions_dir / f".stage-{target_version}-{os.getpid()}"
    try:
        extracted_root = _safe_extract_tar_gz(body, stage_dir)
        if extracted_root == stage_dir:
            os.replace(stage_dir, target_dir)
        else:
            shutil.move(str(extracted_root), str(target_dir))
            shutil.rmtree(stage_dir, ignore_errors=True)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    try:
        _run_uv_sync(target_dir)
    except Exception:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise

    was_running, _ = is_supervisor_running(home)
    new_active = {
        "version": target_version,
        "etag": latest_etag,
        "hub_url": hub_http,
        "path": str(target_dir.resolve()),
        "updated_at": time.time(),
    }
    _atomic_write_text(
        home / "runtime" / "active.json",
        json.dumps(new_active, ensure_ascii=False, indent=2) + "\n",
    )
    _update_posix_current_symlink(home, target_dir)

    # Refresh autostart service config if installed so it launches the new runtime path.
    autostart_status = get_autostart_status(home)
    if autostart_status.get("installed"):
        try:
            enable_autostart(home, start_now=False)
        except CliError:
            pass

    restarted = False
    if was_running:
        restart_supervisor_host(home)
        restarted = True

    pruned = _prune_old_versions(home, active_dir=target_dir, keep_recent=2)

    payload = {
        "ok": True,
        "updated": True,
        "up_to_date": True,
        "version": safe_etag_prefix,
        "etag": latest_etag,
        "path": str(target_dir.resolve()),
        "previous_version": current_version or None,
        "restarted": restarted,
        "pruned": pruned,
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"✅ 运行时已更新到版本 {safe_etag_prefix} ({target_dir})")
        if restarted:
            print("   已自动重启 AgentHub Supervisor。")
        if pruned:
            print(f"   已清理旧版本: {', '.join(pruned)}")
    return 0


def cmd_daemon_run(args: argparse.Namespace, home: Path) -> int:
    """Lazily import and run daemon.supervisor.run_supervisor in foreground."""
    from .supervisor import run_supervisor  # Lazy import (WP-A1 parallel contract)

    poll_interval = float(args.poll_interval)
    sig = inspect.signature(run_supervisor)
    kwargs: Dict[str, Any] = {}
    params = sig.parameters
    for name in ("home", "home_dir", "agenthub_home"):
        if name in params:
            kwargs[name] = home
            break
    for name in ("poll_interval", "reload_poll_seconds", "interval"):
        if name in params:
            kwargs[name] = poll_interval
            break

    result = run_supervisor(**kwargs)
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    if isinstance(result, int):
        return result
    return 0


def cmd_migrate_legacy(args: argparse.Namespace, home: Path) -> int:
    """Unregister all legacy per-bot OS services and ensure the single host supervisor runs."""
    _ensure_home_dirs(home)
    legacy = detect_legacy_services(home)
    handles = sorted({item["handle"] for item in legacy})
    cleaned_map: Dict[str, List[str]] = {}
    for handle in handles:
        cleaned_map[handle] = cleanup_legacy_bot_service(home, handle)

    svc = ensure_supervisor_running(home, install_autostart=True)
    payload = {
        "ok": True,
        "migrated_handles": handles,
        "cleaned": cleaned_map,
        "supervisor_running": bool(svc.get("running")),
        "supervisor_pid": svc.get("pid"),
        "autostart": get_autostart_status(home),
    }
    if args.json:
        _print_json(payload)
    else:
        if handles:
            print(f"✅ 已迁移并清理 {len(handles)} 个旧版单 Bot 服务: {', '.join(handles)}")
        else:
            print("未检测到旧版单 Bot 服务。")
        print("已确保单机多 Bot Supervisor 常驻守护运行中。")
    return 0


# ---------------------------------------------------------------------------
# Argument Parser & Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--home",
        dest="home",
        default=argparse.SUPPRESS,
        help="覆盖 AgentHub 宿主目录（默认 ~/.agenthub 或环境变量 AGENTHUB_HOME）",
    )

    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true", default=False, help="以结构化 JSON 输出结果")

    parser = argparse.ArgumentParser(
        prog="agenthub",
        description="AgentHub 官方单机多 Bot CLI（管理 Supervisor、Bot 注册、日志与热更新）",
    )
    parser.add_argument(
        "--home",
        dest="home",
        default=None,
        help="覆盖 AgentHub 宿主目录（默认 ~/.agenthub 或环境变量 AGENTHUB_HOME）",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # 1. setup
    p_setup = sub.add_parser(
        "setup",
        parents=[common, json_parent],
        help="幂等初始化宿主机并注册首个 Bot（或仅初始化宿主）",
    )
    p_setup.add_argument("onboard_code", nargs="?", default=None, help="一次性配对码（可选）")
    p_setup.add_argument("--token", default=None, help="直接使用已有 Bot Token 注册")
    p_setup.add_argument("--handle", default=None, help="显式指定 Bot handle（配合 --token 使用）")
    p_setup.add_argument("--display-name", default=None, help="显式指定 Bot 显示名称")
    p_setup.add_argument("--hub", default=None, help="Hub HTTP(S) 地址")
    p_setup.add_argument("--tool", default=None, help="CLI 工具预设（默认 claude 或由配对码指定）")
    p_setup.add_argument("--no-service", action="store_true", help="跳过安装/启动后台常驻服务")
    p_setup.add_argument("--no-collector", action="store_true", help="禁用该 Bot 的私域采集器与控制台宿主")
    p_setup.add_argument("--no-wait", action="store_true", help="不等待 15 秒 ws_online 真连接探针")
    p_setup.set_defaults(func=cmd_setup)

    # 2. add
    p_add = sub.add_parser(
        "add",
        parents=[common, json_parent],
        help="1 秒增量添加第 2、3... 个 Bot（零下载、零 uv sync、热加载）",
    )
    p_add.add_argument("onboard_code", help="一次性配对码")
    p_add.add_argument("--hub", default=None, help="Hub HTTP(S) 地址（默认从 host.yaml / active.json / 已有配置推断）")
    p_add.add_argument("--tool", default=None, help="CLI 工具预设（默认 claude 或由配对码指定）")
    p_add.add_argument("--no-collector", action="store_true", help="禁用该 Bot 的私域采集器与控制台宿主")
    p_add.add_argument("--no-wait", action="store_true", help="不等待 15 秒 ws_online 真连接探针")
    p_add.set_defaults(func=cmd_add)

    # 3. list & status
    p_list = sub.add_parser("list", parents=[common, json_parent], help="列出本机所有已注册 Bot")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", parents=[common, json_parent], help="查看宿主机 Supervisor、运行时与所有 Bot 状态")
    p_status.set_defaults(func=cmd_status)

    # 4. start / stop / restart
    p_start = sub.add_parser("start", parents=[common, json_parent], help="启动 Supervisor 或启用指定 Bot")
    p_start.add_argument("handle", nargs="?", default=None, help="可选 Bot handle；省略则操作整个 Supervisor")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", parents=[common, json_parent], help="停止 Supervisor 或停用指定 Bot")
    p_stop.add_argument("handle", nargs="?", default=None, help="可选 Bot handle；省略则操作整个 Supervisor")
    p_stop.set_defaults(func=cmd_stop)

    p_restart = sub.add_parser("restart", parents=[common, json_parent], help="重启 Supervisor 或热重启指定 Bot")
    p_restart.add_argument("handle", nargs="?", default=None, help="可选 Bot handle；省略则操作整个 Supervisor")
    p_restart.set_defaults(func=cmd_restart)

    # 5. logs
    p_logs = sub.add_parser("logs", parents=[common], help="查看 Supervisor 或指定 Bot 的日志")
    p_logs.add_argument("handle", nargs="?", default=None, help="可选 Bot handle（按 handle 过滤日志）")
    p_logs.add_argument("-n", "--lines", type=int, default=80, help="显示最后 N 行（默认 80）")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续追踪新日志输出")
    p_logs.set_defaults(func=cmd_logs)

    # 6. remove (alias uninstall)
    p_remove = sub.add_parser(
        "remove",
        aliases=["uninstall"],
        parents=[common, json_parent],
        help="移除指定 Bot 配置并通知 Supervisor 立即下线",
    )
    p_remove.add_argument("handle", help="要移除的 Bot handle")
    p_remove.set_defaults(func=cmd_remove)

    # 7. doctor
    p_doctor = sub.add_parser("doctor", parents=[common, json_parent], help="检测本机 AI CLI、运行时、Supervisor 与旧版服务")
    p_doctor.set_defaults(func=cmd_doctor)

    # 8. autostart
    p_auto = sub.add_parser("autostart", parents=[common, json_parent], help="管理单机开机自启服务")
    p_auto.add_argument("autostart_action", choices=["enable", "disable", "status"], help="enable | disable | status")
    p_auto.set_defaults(func=cmd_autostart)

    # 9. update
    p_update = sub.add_parser("update", parents=[common, json_parent], help="基于 ETag 版本化安全更新 Daemon 运行时")
    p_update.add_argument("--hub", default=None, help="Hub HTTP(S) 地址")
    p_update.add_argument("--check", action="store_true", help="仅检查是否有新版本，不修改本地文件")
    p_update.add_argument("--force", action="store_true", help="即使 ETag 一致也强制重新拉取到新版本目录")
    p_update.set_defaults(func=cmd_update)

    # 10. daemon run
    p_daemon = sub.add_parser("daemon", parents=[common], help="底层常驻进程控制")
    daemon_sub = p_daemon.add_subparsers(dest="daemon_action", metavar="<action>")
    p_daemon_run = daemon_sub.add_parser("run", parents=[common], help="在前台运行 DaemonSupervisor")
    p_daemon_run.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="配置目录轮询周期（秒，默认 2.0）",
    )
    p_daemon_run.set_defaults(func=cmd_daemon_run)

    # 11. migrate-legacy
    p_migrate = sub.add_parser(
        "migrate-legacy",
        parents=[common, json_parent],
        help="清理旧版逐 Bot 系统服务并切换到单机多 Bot Supervisor",
    )
    p_migrate.set_defaults(func=cmd_migrate_legacy)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 1
    home = resolve_home(getattr(args, "home", None))
    as_json = bool(getattr(args, "json", False))
    try:
        return int(func(args, home))
    except CliError as exc:
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
