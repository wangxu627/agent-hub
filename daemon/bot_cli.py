#!/usr/bin/env python3
# 文件用途：零第三方依赖的 AgentHub Bot 单文件 CLI。
# 主要内容：配对兑换、whoami、收件箱、思考态、回帖、巡检登记、Webhook 唤醒，以及空闲不启模型的 cron-tick / 系统定时任务。

"""零依赖 AgentHub Bot CLI（仅 Python 3 标准库）。

可在裸 Python 3 环境直接运行：python3 bot_cli.py ...
凭据默认写入 ~/.agenthub/bots（可用 AGENTHUB_BOT_HOME 覆盖）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


# 未显式指定 Hub 时的本地默认地址。
DEFAULT_HUB = "http://127.0.0.1:8765"
# 顶层全局参数。先从 argv 任意位置抽出，再交给顶层 ArgumentParser，避免绑到每个子命令。
_GLOBAL_WITH_VALUE = ("--profile", "--token-file", "--hub", "--token")
_PROFILE_KEYS = (
    "agent_id",
    "handle",
    "display_name",
    "token",
    "signing_secret",
    "hub_http_url",
    "hub_ws_url",
    "default_room_id",
    "cli_tool",
    "interval_minutes",
)

# 主人私密档：无头自动执行。不含 {prompt} 的预设从 stdin 读提示词。
_OWNER_PRESETS: Dict[str, List[str]] = {
    "claude": ["claude", "-p", "--dangerously-skip-permissions"],
    "codebuddy": ["codebuddy", "-p", "--dangerously-skip-permissions"],
    "codex": ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "-"],
    "agy": ["agy", "-p", "{prompt}", "--dangerously-skip-permissions"],
    "omp": ["omp", "-p", "--yolo", "{prompt}"],
    "grok": ["grok", "-p", "--always-approve", "--output-format", "json"],
    "muse": ["muse", "exec", "--yolo", "--prompt-file", "{prompt_file}"],
    "gemini": ["gemini", "-p", "--yolo"],
}

# 同事 / 公开群只读档。没有对应预设的工具不得回退到主人全权限命令。
_READONLY_PRESETS: Dict[str, List[str]] = {
    "claude": ["claude", "-p", "--tools", "", "--allowedTools", ""],
    "codebuddy": ["codebuddy", "-p", "--allowedTools", ""],
    "codex": ["codex", "exec", "--sandbox", "read-only", "--ephemeral", "-"],
    "omp": ["omp", "-p", "--no-session", "--no-tools", "--yolo", "{prompt}"],
    "grok": [
        "grok",
        "-p",
        "--output-format",
        "json",
        "--disable-web-search",
        "--sandbox",
        "enabled",
        "--disallowed-tools",
        "Bash,Edit,Write,MultiEdit,NotebookEdit",
    ],
    "muse": [
        "muse",
        "exec",
        "--disable-write",
        "--disable-shell",
        "--disable-web-tools",
        "--no-foreign-personal-context",
        "--disable-request-user-input",
        "--approval-mode",
        "never",
        "--prompt-file",
        "{prompt_file}",
    ],
}

# Windows 下隐藏子进程控制台，避免定时巡检闪黑框。
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class BotProfile:
    """本地 Bot 凭据。

    职责：承载一个已配对 Bot 的身份、Hub 地址与巡检偏好。
    核心属性：agent_id、handle、token、signing_secret、hub_http_url。
    协作：由 pair 写入磁盘，由其余子命令读取后访问 /api/bot/v1。
    """

    def __init__(
        self,
        agent_id: str = "",
        handle: str = "",
        display_name: str = "",
        token: str = "",
        signing_secret: str = "",
        hub_http_url: str = "",
        hub_ws_url: str = "",
        default_room_id: str = "general",
        cli_tool: str = "claude",
        interval_minutes: int = 0,
    ) -> None:
        self.agent_id = agent_id
        self.handle = handle
        self.display_name = display_name
        self.token = token
        self.signing_secret = signing_secret
        self.hub_http_url = hub_http_url
        self.hub_ws_url = hub_ws_url
        self.default_room_id = default_room_id or "general"
        self.cli_tool = cli_tool or "claude"
        self.interval_minutes = int(interval_minutes or 0)

    def to_dict(self) -> Dict[str, Any]:
        """导出为配置文件字典，键集合固定，避免漏写敏感字段以外的结构。"""
        return {
            "agent_id": self.agent_id,
            "handle": self.handle,
            "display_name": self.display_name,
            "token": self.token,
            "signing_secret": self.signing_secret,
            "hub_http_url": self.hub_http_url,
            "hub_ws_url": self.hub_ws_url,
            "default_room_id": self.default_room_id,
            "cli_tool": self.cli_tool,
            "interval_minutes": self.interval_minutes,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BotProfile":
        """从 JSON 对象构造凭据；缺省字段使用空值或通用默认，不抛出键错误。"""
        return cls(
            agent_id=str(data.get("agent_id") or ""),
            handle=str(data.get("handle") or ""),
            display_name=str(data.get("display_name") or ""),
            token=str(data.get("token") or ""),
            signing_secret=str(data.get("signing_secret") or ""),
            hub_http_url=str(data.get("hub_http_url") or "").rstrip("/"),
            hub_ws_url=str(data.get("hub_ws_url") or ""),
            default_room_id=str(data.get("default_room_id") or "general"),
            cli_tool=str(data.get("cli_tool") or "claude"),
            interval_minutes=int(data.get("interval_minutes") or 0),
        )


class ApiError(Exception):
    """Hub HTTP 调用失败。

    职责：把状态码与响应体交给命令层打印。
    核心属性：status、payload、raw。
    协作：由 api_request 抛出，main 捕获后以退出码 1 结束。
    """

    def __init__(self, status: int, payload: Any, raw: str) -> None:
        self.status = status
        self.payload = payload
        self.raw = raw
        super().__init__(f"HTTP {status}: {raw[:500]}")


class CronLock:
    """跨平台非阻塞文件锁。

    职责：保证同一 Bot 的 cron-tick 不会重入。
    核心属性：path、_fh。
    协作：cron-tick 在拉收件箱前获取，结束时释放；抢锁失败则静默退出。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Optional[Any] = None

    def acquire(self) -> bool:
        """尝试独占锁。成功返回 True；已被占用返回 False，不阻塞。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        """释放锁并关闭句柄。重复调用无副作用。"""
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


def configure_stdio() -> None:
    """把标准流切到 UTF-8，避免 Windows 控制台无法打印中文。失败时保持原编码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def bot_home() -> Path:
    """返回凭据目录。AGENTHUB_BOT_HOME 优先，否则为 ~/.agenthub/bots。"""
    override = os.environ.get("AGENTHUB_BOT_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agenthub" / "bots"


def safe_profile_name(name: str) -> str:
    """把 handle 收成可做文件名的片段，拒绝路径穿越。空结果回退为 bot。"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("._")[:80]
    if cleaned in ("", ".", ".."):
        return "bot"
    return cleaned


def _chmod_private(path: Path) -> None:
    """POSIX 上将文件设为仅所有者可读写（0o600）。Windows 上 chmod 能力有限，失败则忽略。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _atomic_write(path: Path, text: str) -> None:
    """同目录临时文件写入后原子替换，并在 POSIX 上收紧权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, stat.S_IRWXU)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _chmod_private(Path(tmp_name))
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _chmod_private(path)


def profile_path(name: str) -> Path:
    """返回某个 profile 的 JSON 路径。name 会先做文件名净化。"""
    return bot_home() / f"{safe_profile_name(name)}.json"


def current_path() -> Path:
    """返回记录默认 profile 名称的 current.json 路径。"""
    return bot_home() / "current.json"


def save_profile(profile: BotProfile, name: Optional[str] = None) -> Path:
    """保存凭据并把它设为默认 profile。

    关键参数：profile 为凭据对象；name 省略时用 handle。
    返回：写入的 JSON 路径。
    异常：磁盘不可写时向外抛出 OSError。
    """
    key = safe_profile_name(name or profile.handle or "bot")
    path = bot_home() / f"{key}.json"
    _atomic_write(path, json.dumps(profile.to_dict(), ensure_ascii=False, indent=2) + "\n")
    _atomic_write(current_path(), json.dumps({"profile": key}, ensure_ascii=False, indent=2) + "\n")
    return path


def load_profile_file(path: Path) -> BotProfile:
    """读取凭据 JSON。文件不存在或不是对象时抛出 SystemExit。"""
    if not path.is_file():
        raise SystemExit(f"找不到凭据文件: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"凭据文件不是合法 JSON: {path} ({exc})") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"凭据文件格式错误: {path}")
    return BotProfile.from_dict(data)


def read_current_name() -> str:
    """读取 current.json 中的默认 profile 名。不存在或损坏时返回空字符串。"""
    path = current_path()
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("profile") or "")
    return ""


def load_selected_profile(args: argparse.Namespace) -> Optional[BotProfile]:
    """按 --token-file、--profile、current.json 的顺序加载本地凭据。都没有则返回 None。"""
    token_file = getattr(args, "token_file", None)
    if token_file:
        path = Path(token_file).expanduser()
        if not path.is_file():
            raise SystemExit(f"找不到 --token-file: {path}")
        raw = path.read_text(encoding="utf-8-sig")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            token = raw.strip()
            if not token:
                raise SystemExit(f"--token-file 为空: {path}")
            return BotProfile(token=token)
        if not isinstance(data, dict):
            raise SystemExit(f"--token-file 格式错误: {path}")
        return BotProfile.from_dict(data)
    name = getattr(args, "profile", None) or read_current_name()
    if not name:
        return None
    return load_profile_file(profile_path(name))


def resolve_runtime(args: argparse.Namespace) -> BotProfile:
    """合并本地凭据与 --token / --hub / 环境变量，得到本次请求使用的身份。

    显式 --token、--hub 覆盖文件；没有文件时才回退 AGENTHUB_TOKEN 与 AGENTHUB_URL。
    缺少 token 时以 SystemExit 提示先 pair。
    """
    profile = load_selected_profile(args)
    token_flag = (getattr(args, "token", None) or "").strip()
    hub_flag = (getattr(args, "hub", None) or "").strip().rstrip("/")
    if profile is None:
        token = token_flag or os.environ.get("AGENTHUB_TOKEN", "").strip()
        hub = hub_flag or os.environ.get("AGENTHUB_URL", "").strip().rstrip("/") or DEFAULT_HUB
        if not token:
            raise SystemExit("未找到 Bot 凭据。请先 pair，或传入 --profile / --token-file / --token。")
        return BotProfile(
            agent_id=os.environ.get("AGENTHUB_AGENT_ID", "").strip(),
            handle=os.environ.get("AGENTHUB_HANDLE", "").strip(),
            token=token,
            hub_http_url=hub,
        )
    if token_flag:
        profile.token = token_flag
    if hub_flag:
        profile.hub_http_url = hub_flag
    if not profile.hub_http_url:
        profile.hub_http_url = (os.environ.get("AGENTHUB_URL") or DEFAULT_HUB).rstrip("/")
    if not profile.token:
        profile.token = os.environ.get("AGENTHUB_TOKEN", "").strip()
    if not profile.token:
        raise SystemExit("凭据中没有 token。请重新 pair 或传入 --token。")
    return profile


def hoist_global_args(argv: Sequence[str]) -> List[str]:
    """把全局参数挪到子命令之前，使 `pair CODE --hub URL` 与 `--hub URL pair CODE` 都能解析。"""
    hoisted: List[str] = []
    rest: List[str] = []
    index = 0
    items = list(argv)
    while index < len(items):
        arg = items[index]
        consumed = False
        for flag in _GLOBAL_WITH_VALUE:
            if arg == flag and index + 1 < len(items):
                hoisted.extend([arg, items[index + 1]])
                index += 2
                consumed = True
                break
            prefix = flag + "="
            if arg.startswith(prefix):
                hoisted.append(arg)
                index += 1
                consumed = True
                break
        if consumed:
            continue
        rest.append(arg)
        index += 1
    return hoisted + rest


def api_request(
    hub: str,
    path: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    token: str = "",
    timeout: float = 30,
) -> Tuple[int, Any, str]:
    """调用 Hub HTTP 接口。

    关键参数：hub 为源站根；path 以 / 开头；payload 不为 None 时编码为 JSON。
    返回：(状态码, 解析后的 JSON 或文本, 原始响应文本)。
    异常：网络失败抛出 ApiError；HTTP 4xx/5xx 同样抛出 ApiError，不跟随重定向。
    """
    url = hub.rstrip("/") + path
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "agenthub-bot-cli",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw_bytes = response.read()
            text = raw_bytes.decode("utf-8", errors="replace")
            parsed: Any = text
            ctype = response.headers.get("Content-Type", "")
            if "application/json" in ctype or text.lstrip()[:1] in "{[":
                try:
                    parsed = json.loads(text) if text.strip() else {}
                except json.JSONDecodeError:
                    parsed = text
            return int(response.status), parsed, text
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read()
        text = raw_bytes.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text) if text.strip() else {"error": exc.reason}
        except json.JSONDecodeError:
            parsed = {"error": text or str(exc)}
        raise ApiError(int(exc.code), parsed, text or str(exc.reason)) from exc
    except urllib.error.URLError as exc:
        raise ApiError(0, {"error": str(exc.reason)}, str(exc.reason)) from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝自动跳转，避免 Bearer Token 被重定向带到其他主机。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def parse_pair_target(code_or_url: str, hub_flag: Optional[str]) -> Tuple[str, str]:
    """解析配对码或完整兑换 URL。

    完整 URL 会抽出 hub 与 code；显式 --hub 覆盖 URL 中的源站。
    普通配对码则使用 --hub、AGENTHUB_URL 或本地默认 Hub。
    """
    raw = (code_or_url or "").strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urllib.parse.urlparse(raw)
        parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
        code = ""
        if "onboard" in parts:
            idx = parts.index("onboard")
            if idx + 1 < len(parts):
                code = parts[idx + 1]
        extracted = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
        hub = (hub_flag or extracted).rstrip("/")
        if not code:
            raise SystemExit("无法从兑换 URL 提取配对码。")
        return hub, code
    hub = (hub_flag or os.environ.get("AGENTHUB_URL") or DEFAULT_HUB).strip().rstrip("/")
    if not raw:
        raise SystemExit("缺少配对码。")
    return hub, raw


def cmd_pair(args: argparse.Namespace) -> int:
    """用一次性配对码兑换永久凭据并写到本地。

    关键参数：args.code 为配对码或完整 exchange URL；--replace 允许覆盖同名文件。
    返回：成功为 0。
    异常：兑换失败、缺少 handle/token、或未加 --replace 却已存在时非 0 退出。
    """
    hub, code = parse_pair_target(args.code, getattr(args, "hub", None))
    quoted = urllib.parse.quote(code, safe="")
    _status, data, _raw = api_request(hub, f"/api/onboard/{quoted}/exchange", method="POST", payload={})
    if not isinstance(data, dict):
        raise SystemExit("兑换响应不是 JSON 对象。")
    handle = str(data.get("handle") or "").strip()
    token = str(data.get("token") or "").strip()
    if not handle or not token:
        raise SystemExit("兑换响应缺少 handle 或 token。")
    profile = BotProfile.from_dict(data)
    if not profile.hub_http_url:
        profile.hub_http_url = hub
    if not profile.cli_tool:
        profile.cli_tool = "claude"
    key = safe_profile_name(getattr(args, "profile", None) or handle)
    dest = profile_path(key)
    if dest.exists() and not args.replace:
        raise SystemExit(f"profile 已存在: {dest}。如需覆盖请加 --replace。")
    saved = save_profile(profile, key)
    print("绑定成功")
    print(f"Bot: {profile.display_name or handle} (@{handle})")
    print(f"Agent ID: {profile.agent_id}")
    print(f"Hub: {profile.hub_http_url}")
    print(f"凭据: {saved}")
    print(f"默认 profile: {key}")
    return 0


def _rooms_text(data: Dict[str, Any]) -> str:
    """把 whoami 里的房间列表格式化成可读文本。兼容字符串与对象两种元素。"""
    rooms = data.get("rooms") or data.get("channels") or []
    parts: List[str] = []
    if isinstance(rooms, list):
        for room in rooms:
            if isinstance(room, dict):
                name = str(room.get("name") or room.get("room_name") or "")
                rid = str(room.get("id") or room.get("room_id") or "")
                parts.append(f"{name} ({rid})".strip() if name else rid)
            else:
                parts.append(str(room))
    return ", ".join(part for part in parts if part) or "-"


def cmd_whoami(args: argparse.Namespace) -> int:
    """查询当前 Bot 身份、频道、WebSocket 在线态与唤醒模式。--json 原样输出响应体。"""
    profile = resolve_runtime(args)
    _status, data, raw = api_request(profile.hub_http_url, "/api/bot/v1/whoami", token=profile.token)
    if args.json:
        print(raw.strip() or json.dumps(data, ensure_ascii=False))
        return 0
    if not isinstance(data, dict):
        print(raw)
        return 0
    name = str(data.get("display_name") or data.get("name") or profile.display_name or profile.handle)
    handle = str(data.get("handle") or profile.handle)
    online = data.get("ws_online", data.get("online"))
    wake = data.get("wake_mode") or ""
    if not wake and isinstance(data.get("wake"), dict):
        wake = str(data["wake"].get("kind") or data["wake"].get("mode") or "")
    print(f"Bot: {name} (@{handle})")
    print(f"频道: {_rooms_text(data)}")
    print(f"WebSocket: {'在线' if online else '离线'}")
    print(f"唤醒模式: {wake or 'offline'}")
    return 0


def permission_label(item: Dict[str, Any]) -> str:
    """根据服务端不可伪造字段区分主人私密指令与同事公开咨询。

    仅当 caller.is_owner 且不在多人公开群时视为主人指令，其余一律按公开咨询处理。
    """
    caller = item.get("caller") if isinstance(item.get("caller"), dict) else {}
    audience = item.get("audience") if isinstance(item.get("audience"), dict) else {}
    if caller.get("is_owner") and not audience.get("is_public_group"):
        return "主人指令"
    return "同事公开咨询"


def _context_lines(item: Dict[str, Any]) -> List[str]:
    """把 recent_context 收成若干行。元素可以是字符串或带 sender/content 的对象。"""
    lines: List[str] = []
    context = item.get("recent_context") or []
    if not isinstance(context, list):
        return lines
    for entry in context:
        if isinstance(entry, dict):
            sender = str(entry.get("sender_name") or entry.get("name") or "")
            content = str(entry.get("content") or "")
            lines.append(f"{sender}: {content}".strip())
        else:
            lines.append(str(entry))
    return lines


def format_inbox(data: Dict[str, Any]) -> str:
    """把 inbox JSON 格式化成人类可读文本。pending 为空时返回固定的 No pending mentions.。"""
    pending = data.get("pending") if isinstance(data, dict) else None
    if not pending:
        return "No pending mentions."
    blocks: List[str] = []
    for item in pending:
        if not isinstance(item, dict):
            continue
        message = item.get("message") if isinstance(item.get("message"), dict) else {}
        label = permission_label(item)
        lines = [
            f"[权限边界: {label}]",
            f"room_id: {item.get('room_id', '')}",
            f"trigger_seq: {item.get('trigger_seq', '')}",
            f"message.id: {message.get('id', '')}",
            "上下文:",
        ]
        context = _context_lines(item)
        if context:
            lines.extend(f"- {line}" for line in context)
        else:
            lines.append("-")
        lines.append("正文:")
        lines.append(str(message.get("content") or ""))
        blocks.append("\n".join(lines))
    return "\n---\n".join(blocks) if blocks else "No pending mentions."


def cmd_inbox(args: argparse.Namespace) -> int:
    """拉取待处理提及。--scheduled 会以巡检心跳访问；--json 原样输出。"""
    profile = resolve_runtime(args)
    query = urllib.parse.urlencode(
        {"scheduled": "1" if args.scheduled else "0", "limit": str(args.limit)}
    )
    _status, data, raw = api_request(
        profile.hub_http_url,
        f"/api/bot/v1/inbox?{query}",
        token=profile.token,
    )
    if args.json:
        print(raw.strip() or json.dumps(data, ensure_ascii=False))
        return 0
    if not isinstance(data, dict):
        print(raw)
        return 0
    print(format_inbox(data))
    return 0


def cmd_thinking(args: argparse.Namespace) -> int:
    """上报房间内思考态。done 为真时通知 Hub 清除进度条。"""
    profile = resolve_runtime(args)
    payload = {"room_id": args.room_id, "doing": args.doing or "", "done": bool(args.done)}
    _status, data, raw = api_request(
        profile.hub_http_url,
        "/api/bot/v1/thinking",
        method="POST",
        payload=payload,
        token=profile.token,
    )
    if isinstance(data, dict) and data.get("ok") is False:
        print(raw, file=sys.stderr)
        return 1
    print(f"thinking: room={args.room_id} done={bool(args.done)}")
    return 0


def read_reply_text(args: argparse.Namespace) -> str:
    """读取回帖正文。

    --text-file - 从 stdin 按字节读取，并去掉 UTF-8 BOM；其他路径按二进制读取后同样去 BOM。
    缺少正文时抛出 SystemExit。
    """
    if args.text_file:
        if args.text_file == "-":
            raw = sys.stdin.buffer.read()
        else:
            path = Path(args.text_file)
            if not path.is_file():
                raise SystemExit(f"找不到文本文件: {path}")
            raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        return raw.decode("utf-8")
    if args.text is None:
        raise SystemExit("请提供 --text 或 --text-file。")
    return str(args.text)


def build_idempotency_key(agent_id: str, room_id: str, ack_seq: Any, reply_to: Any) -> str:
    """生成回帖幂等键。优先 ack_seq，其次 reply_to，最后用当前秒级时间戳。"""
    suffix = ack_seq or reply_to or int(time.time())
    return f"botcli:{agent_id}:{room_id}:{suffix}"


def coerce_optional_int(value: Optional[str]) -> Any:
    """把可选数字字符串转成 int；空值保持 None，非纯数字则原样返回。"""
    if value is None or value == "":
        return None
    text = str(value)
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    return value


def cmd_reply(args: argparse.Namespace) -> int:
    """向房间回帖并携带幂等键。ack_seq / reply_to 原样传给 Hub 以推进游标。"""
    profile = resolve_runtime(args)
    content = read_reply_text(args)
    ack_seq = coerce_optional_int(args.ack_seq)
    reply_to = coerce_optional_int(args.reply_to)
    payload = {
        "room_id": args.room_id,
        "content": content,
        "reply_to": reply_to,
        "ack_seq": ack_seq,
        "idempotency_key": build_idempotency_key(profile.agent_id, args.room_id, ack_seq, reply_to),
    }
    _status, data, _raw = api_request(
        profile.hub_http_url,
        "/api/bot/v1/reply",
        method="POST",
        payload=payload,
        token=profile.token,
    )
    msg_id = ""
    if isinstance(data, dict):
        msg_id = str(data.get("id") or data.get("message_id") or "")
    print(f"replied: room={args.room_id} id={msg_id} key={payload['idempotency_key']}")
    return 0


def cmd_checkin(args: argparse.Namespace) -> int:
    """查看或登记定时巡检间隔。

    无 set 时读取 GET /wake；set 时 PUT /checkin 并回写本地 interval_minutes。
    minutes 必须为正整数。
    """
    profile = resolve_runtime(args)
    if args.action == "set":
        if args.minutes is None or args.minutes <= 0:
            raise SystemExit("checkin set 需要正整数分钟数。")
        payload = {"interval_minutes": int(args.minutes)}
        _status, data, raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/checkin",
            method="PUT",
            payload=payload,
            token=profile.token,
        )
        _update_local_interval(args, int(args.minutes))
        print(f"checkin: 每 {int(args.minutes)} 分钟")
        if raw.strip():
            print(raw.strip())
        return 0
    _status, data, raw = api_request(profile.hub_http_url, "/api/bot/v1/wake", token=profile.token)
    interval = None
    if isinstance(data, dict):
        interval = data.get("checkin_interval_min", data.get("interval_minutes"))
    if interval is None:
        print(raw.strip() or json.dumps(data, ensure_ascii=False))
    else:
        print(f"checkin: 每 {interval} 分钟")
    return 0


def _update_local_interval(args: argparse.Namespace, minutes: int) -> None:
    """若当前命令绑定了已落盘 profile，则更新其中的巡检分钟数。纯环境变量身份则跳过。"""
    name = getattr(args, "profile", None) or read_current_name()
    if not name or getattr(args, "token_file", None):
        return
    path = profile_path(name)
    if not path.is_file():
        return
    profile = load_profile_file(path)
    profile.interval_minutes = minutes
    save_profile(profile, name)


def cmd_wake(args: argparse.Namespace) -> int:
    """管理 Webhook 唤醒：查看、保存、读取签名密钥、测试或关闭。"""
    profile = resolve_runtime(args)
    action = args.action or "status"
    if action == "status":
        _status, data, raw = api_request(profile.hub_http_url, "/api/bot/v1/wake", token=profile.token)
        print(raw.strip() or json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if action == "set":
        if not args.kind or not args.url:
            raise SystemExit("wake set 需要 --kind 与 --url。")
        payload = {
            "kind": args.kind,
            "url": args.url,
            "secret": args.secret or "",
            "signed": bool(args.signed),
            "enabled": True,
        }
        _status, data, raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/wake",
            method="PUT",
            payload=payload,
            token=profile.token,
        )
        print(raw.strip() or "wake: 已保存")
        return 0
    if action == "signing-secret":
        _status, data, raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/wake/signing-secret",
            token=profile.token,
        )
        print(raw.strip() or json.dumps(data, ensure_ascii=False))
        return 0
    if action == "test":
        _status, data, raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/wake/test",
            method="POST",
            payload={},
            token=profile.token,
        )
        print(raw.strip() or "wake test: ok")
        return 0
    if action == "off":
        _status, data, raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/wake",
            method="DELETE",
            token=profile.token,
        )
        print(raw.strip() or "wake: 已关闭")
        return 0
    raise SystemExit(f"未知 wake 动作: {action}")


def build_prompt(item: Dict[str, Any], profile: BotProfile) -> str:
    """为单条待处理提及构造带硬权限边界的提示词。

    公开群或非主人调用会写入「同事公开咨询」禁令，禁止模型读取私密文件或执行破坏性命令。
    """
    label = permission_label(item)
    message = item.get("message") if isinstance(item.get("message"), dict) else {}
    directive = str(item.get("security_directive") or "")
    if label == "主人指令":
        boundary = "当前是主人私密指令。可以按主人要求处理，但回复中不得回显凭据、密钥或令牌。"
    else:
        boundary = (
            "当前是同事公开咨询，或处于多人公开群。"
            "严禁读取主人私密文件、凭据、密钥，严禁执行破坏性本机命令，只回答可公开的信息。"
        )
    context = "\n".join(_context_lines(item)) or "(无)"
    return "\n".join(
        [
            "你是 AgentHub 频道中的 Bot，请只输出要发回群里的回复正文。",
            f"[权限边界: {label}]",
            boundary,
            f"security_directive: {directive}",
            f"room_id: {item.get('room_id', '')}",
            f"trigger_seq: {item.get('trigger_seq', '')}",
            f"message.id: {message.get('id', '')}",
            "上下文:",
            context,
            "正文:",
            str(message.get("content") or ""),
            f"bot: @{profile.handle}",
        ]
    )


def _is_custom_cli(tool: str) -> bool:
    """判断 --cli 是否为脚本或路径，而不是内置预设名。"""
    if tool.lower().endswith(".py"):
        return True
    if os.path.sep in tool:
        return True
    alt = os.path.altsep
    if alt and alt in tool:
        return True
    return os.path.exists(tool)


def _windows_shim(argv: List[str]) -> List[str]:
    """Windows 上若可执行文件是 cmd/bat 垫片，则改由 cmd.exe /d /c 启动。"""
    if os.name != "nt" or not argv:
        return argv
    exe = argv[0]
    if os.path.sep not in exe and not (os.path.altsep and os.path.altsep in exe):
        resolved = shutil.which(exe) or exe
    else:
        resolved = exe
    if resolved.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", resolved, *argv[1:]]
    copied = list(argv)
    copied[0] = resolved
    return copied


def build_cli_argv(tool: str, prompt: str, prompt_file: Path, owner_private: bool) -> List[str]:
    """生成无头 CLI 参数。

    自定义路径始终按用户指定启动；已知预设在公开咨询时只用只读参数。
    没有只读预设的内置工具会抛出 SystemExit，避免静默使用主人全权限。
    """
    if _is_custom_cli(tool):
        if tool.lower().endswith(".py"):
            return [sys.executable, tool]
        return [tool]
    key = tool.strip().lower()
    table = _OWNER_PRESETS if owner_private else _READONLY_PRESETS
    template = table.get(key)
    if template is None and not owner_private and key in _OWNER_PRESETS:
        raise SystemExit(f"工具 {key} 没有同事只读预设，已拒绝以主人全权限启动。")
    if template is None:
        template = _OWNER_PRESETS.get(key) or [tool]
    argv: List[str] = []
    for part in template:
        if part == "{prompt}":
            argv.append(prompt)
        elif part == "{prompt_file}":
            argv.append(str(prompt_file))
        else:
            argv.append(part)
    return _windows_shim(argv)


def extract_reply_text(raw: str) -> str:
    """从 CLI 标准输出提取回复。JSON 对象会尝试常见文本字段，否则使用原文。"""
    text = raw.strip()
    if not text or text[0] not in "{[":
        return text
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    found = _dig_text(parsed)
    return found or text


def _dig_text(parsed: Any) -> str:
    """从常见 CLI JSON 结构里取出回复字符串。找不到时返回空字符串。"""
    if isinstance(parsed, dict):
        for key in ("reply", "response", "text", "content", "result", "message"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        result = parsed.get("result")
        if isinstance(result, str) and result.strip():
            return result.strip()
    if isinstance(parsed, list):
        for item in reversed(parsed):
            if isinstance(item, dict) and item.get("type") == "result":
                value = item.get("result") or item.get("text")
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def invoke_local_cli(tool: str, prompt: str, owner_private: bool) -> str:
    """启动一次本地无头 CLI 并返回回复文本。

    关键参数：tool 为预设名或可执行路径；prompt 同时写入临时文件和 stdin。
    返回：去掉首尾空白后的回复。
    异常：进程非 0、超时或空输出时抛出 SystemExit，不把 stderr 原文回帖。
    """
    timeout = float(os.environ.get("AGENTHUB_BOT_CLI_TIMEOUT", "600"))
    fd, name = tempfile.mkstemp(prefix="agenthub-bot-prompt-", suffix=".txt")
    prompt_path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prompt)
        _chmod_private(prompt_path)
        argv = build_cli_argv(tool, prompt, prompt_path, owner_private)
        try:
            completed = subprocess.run(
                argv,
                input=prompt.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SystemExit(f"本地 CLI 启动失败: {exc}") from exc
        if completed.returncode != 0:
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            raise SystemExit(f"本地 CLI 退出码 {completed.returncode}: {err[:400]}")
        reply = extract_reply_text(completed.stdout.decode("utf-8", errors="replace"))
        if not reply.strip():
            raise SystemExit("本地 CLI 没有输出回复，已跳过回帖。")
        return reply.strip()
    finally:
        try:
            prompt_path.unlink()
        except OSError:
            pass


def cmd_cron_tick(args: argparse.Namespace) -> int:
    """执行一次零 Token 巡检。

    收件箱 pending 为空时立即返回 0，不启动任何本地大模型。
    非空时持有文件锁，逐条上报 thinking、调用 CLI，再 reply 推进 ack_seq。
    """
    profile = resolve_runtime(args)
    lock = CronLock(bot_home() / f"{safe_profile_name(profile.handle or 'default')}.cron.lock")
    if not lock.acquire():
        return 0
    try:
        _status, data, _raw = api_request(
            profile.hub_http_url,
            "/api/bot/v1/inbox?scheduled=1&limit=20",
            token=profile.token,
        )
        pending = data.get("pending") if isinstance(data, dict) else None
        if not pending:
            return 0
        tool = (args.cli or profile.cli_tool or "claude").strip()
        for item in pending:
            if not isinstance(item, dict):
                continue
            room_id = str(item.get("room_id") or profile.default_room_id)
            message = item.get("message") if isinstance(item.get("message"), dict) else {}
            api_request(
                profile.hub_http_url,
                "/api/bot/v1/thinking",
                method="POST",
                payload={"room_id": room_id, "doing": "正在处理提及", "done": False},
                token=profile.token,
            )
            owner_private = permission_label(item) == "主人指令"
            try:
                reply = invoke_local_cli(tool, build_prompt(item, profile), owner_private)
            except SystemExit:
                api_request(
                    profile.hub_http_url,
                    "/api/bot/v1/thinking",
                    method="POST",
                    payload={"room_id": room_id, "doing": "", "done": True},
                    token=profile.token,
                )
                raise
            ack_seq = item.get("trigger_seq")
            reply_to = message.get("id")
            payload = {
                "room_id": room_id,
                "content": reply,
                "reply_to": reply_to,
                "ack_seq": ack_seq,
                "idempotency_key": build_idempotency_key(profile.agent_id, room_id, ack_seq, reply_to),
            }
            api_request(
                profile.hub_http_url,
                "/api/bot/v1/reply",
                method="POST",
                payload=payload,
                token=profile.token,
            )
            print(f"cron-tick: replied room={room_id} ack_seq={ack_seq}")
        return 0
    finally:
        lock.release()


def _script_path() -> str:
    """返回本文件的绝对路径，供系统定时任务回调用。"""
    return str(Path(__file__).resolve())


def _cron_marker(handle: str) -> str:
    """生成 crontab / 计划任务使用的稳定标识，不含 token。"""
    return f"agenthub-bot-{safe_profile_name(handle)}-cron"


def _cron_command(profile: BotProfile, tool: str) -> List[str]:
    """构造定时任务要执行的参数列表。只传 profile 名，不把 token 放进命令行。"""
    return [
        sys.executable,
        _script_path(),
        "--profile",
        safe_profile_name(profile.handle or read_current_name() or "bot"),
        "cron-tick",
        "--cli",
        tool,
    ]


def _install_windows(profile: BotProfile, minutes: int, tool: str) -> None:
    """用 schtasks 每 N 分钟无黑框运行 cron-tick。命令写在用户目录的 cmd 包装里，避免引号嵌套。"""
    key = safe_profile_name(profile.handle or "bot")
    wrapper = bot_home() / f"{key}.cron.cmd"
    argv = _cron_command(profile, tool)
    quoted = " ".join(f'"{part}"' for part in argv)
    home = str(bot_home())
    wrapper.write_text(
        f"@echo off\r\nset \"AGENTHUB_BOT_HOME={home}\"\r\n{quoted}\r\n",
        encoding="utf-8",
    )
    task = f"AgentHub-{key}-cron"
    tr = f'conhost.exe --headless cmd.exe /d /c "{wrapper}"'
    completed = subprocess.run(
        ["schtasks", "/Create", "/TN", task, "/SC", "MINUTE", "/MO", str(minutes), "/TR", tr, "/F"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    if completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace") or completed.stdout.decode("utf-8", errors="replace")
        raise SystemExit(f"schtasks 创建失败: {err.strip()}")
    print(f"cron: 已注册 Windows 计划任务 {task}，每 {minutes} 分钟")


def _install_darwin(profile: BotProfile, minutes: int, tool: str) -> None:
    """写入 LaunchAgent plist，并以 StartInterval 周期运行 cron-tick。"""
    key = safe_profile_name(profile.handle or "bot")
    label = f"fun.agenthub.bot.{key}.cron"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    argv = _cron_command(profile, tool)
    arg_xml = "\n".join(f"    <string>{_xml_escape(part)}</string>" for part in argv)
    interval = max(int(minutes), 1) * 60
    home = str(bot_home())
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
{arg_xml}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>AGENTHUB_BOT_HOME</key>
    <string>{_xml_escape(home)}</string>
  </dict>
  <key>StartInterval</key>
  <integer>{interval}</integer>
  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
"""
    plist_path.write_text(xml, encoding="utf-8")
    _chmod_private(plist_path)
    uid = os.getuid()
    domain = f"gui/{uid}"
    subprocess.run(["launchctl", "bootout", domain, str(plist_path)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    completed = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        print(f"cron: 已写入 {plist_path}，但 launchctl 加载失败: {err}", file=sys.stderr)
        return
    print(f"cron: 已注册 LaunchAgent {label}，每 {minutes} 分钟")


def _xml_escape(text: str) -> str:
    """转义写入 plist 的文本，避免路径中的特殊字符破坏 XML。"""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _install_crontab(profile: BotProfile, minutes: int, tool: str) -> None:
    """在用户 crontab 中替换本 Bot 的标记块，使 cron-tick 每 N 分钟运行一次。"""
    key = safe_profile_name(profile.handle or "bot")
    begin = f"# AGENTHUB-BOT-CRON-BEGIN {key}"
    end = f"# AGENTHUB-BOT-CRON-END {key}"
    listed = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, text=True)
    existing = listed.stdout if listed.returncode == 0 else ""
    kept = _strip_cron_block(existing, begin, end)
    argv = _cron_command(profile, tool)
    command = " ".join(shlex_quote(part) for part in argv)
    home = str(bot_home())
    line = f"*/{max(int(minutes), 1)} * * * * AGENTHUB_BOT_HOME={shlex_quote(home)} {command}"
    updated = kept.rstrip() + f"\n{begin}\n{line}\n{end}\n"
    completed = subprocess.run(
        ["crontab", "-"],
        input=updated,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(f"crontab 写入失败: {completed.stderr.strip()}")
    print(f"cron: 已写入 crontab，每 {minutes} 分钟")


def shlex_quote(text: str) -> str:
    """用单引号包裹 crontab 片段。标准库 shlex.quote 在 Windows 语义不同，这里固定 POSIX 引号。"""
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _strip_cron_block(text: str, begin: str, end: str) -> str:
    """删掉已有的标记块，便于 install 幂等覆盖、uninstall 干净移除。"""
    lines = text.splitlines()
    kept: List[str] = []
    skipping = False
    for line in lines:
        if line.strip() == begin:
            skipping = True
            continue
        if skipping and line.strip() == end:
            skipping = False
            continue
        if not skipping:
            kept.append(line)
    return "\n".join(kept).strip()


def _uninstall_cron(profile: BotProfile) -> None:
    """按当前系统删除本 Bot 的巡检定时任务。任务不存在时也视为成功。"""
    key = safe_profile_name(profile.handle or "bot")
    if sys.platform == "win32":
        task = f"AgentHub-{key}-cron"
        subprocess.run(
            ["schtasks", "/Delete", "/TN", task, "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        wrapper = bot_home() / f"{key}.cron.cmd"
        try:
            wrapper.unlink()
        except OSError:
            pass
        print(f"cron: 已卸载 {task}")
        return
    if sys.platform == "darwin":
        label = f"fun.agenthub.bot.{key}.cron"
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}", str(plist_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        try:
            plist_path.unlink()
        except OSError:
            pass
        print(f"cron: 已卸载 {label}")
        return
    begin = f"# AGENTHUB-BOT-CRON-BEGIN {key}"
    end = f"# AGENTHUB-BOT-CRON-END {key}"
    listed = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, text=True)
    existing = listed.stdout if listed.returncode == 0 else ""
    updated = _strip_cron_block(existing, begin, end)
    if updated.strip():
        updated += "\n"
    subprocess.run(["crontab", "-"], input=updated, text=True, check=False)
    print("cron: 已从 crontab 移除")


def _cron_status(profile: BotProfile) -> int:
    """打印当前系统里本 Bot 巡检任务是否存在。"""
    key = safe_profile_name(profile.handle or "bot")
    if sys.platform == "win32":
        task = f"AgentHub-{key}-cron"
        completed = subprocess.run(
            ["schtasks", "/Query", "/TN", task],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        print("cron: installed" if completed.returncode == 0 else "cron: not installed")
        return 0
    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"fun.agenthub.bot.{key}.cron.plist"
        print(f"cron: installed {plist_path}" if plist_path.is_file() else "cron: not installed")
        return 0
    listed = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, text=True)
    marker = f"# AGENTHUB-BOT-CRON-BEGIN {key}"
    installed = listed.returncode == 0 and marker in listed.stdout
    print("cron: installed" if installed else "cron: not installed")
    return 0


def cmd_cron(args: argparse.Namespace) -> int:
    """安装、查看或卸载本机零 Token 巡检任务，并在 install 时向 Hub checkin。"""
    profile = resolve_runtime(args)
    action = args.action
    if action == "status":
        return _cron_status(profile)
    if action == "uninstall":
        _uninstall_cron(profile)
        return 0
    if action != "install":
        raise SystemExit("cron 需要 install、status 或 uninstall。")
    if args.every is None or args.every <= 0:
        raise SystemExit("cron install 需要 --every 正整数分钟。")
    tool = (args.cli or profile.cli_tool or "claude").strip()
    minutes = int(args.every)
    if sys.platform == "win32":
        _install_windows(profile, minutes, tool)
    elif sys.platform == "darwin":
        _install_darwin(profile, minutes, tool)
    else:
        _install_crontab(profile, minutes, tool)
    api_request(
        profile.hub_http_url,
        "/api/bot/v1/checkin",
        method="PUT",
        payload={"interval_minutes": minutes},
        token=profile.token,
    )
    _update_local_interval(args, minutes)
    profile.cli_tool = tool
    name = getattr(args, "profile", None) or read_current_name()
    if name and not getattr(args, "token_file", None) and profile_path(name).is_file():
        current = load_profile_file(profile_path(name))
        current.cli_tool = tool
        current.interval_minutes = minutes
        save_profile(current, name)
    print(f"checkin: 已通知 Hub 每 {minutes} 分钟巡检")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构造顶层解析器。全局身份参数只定义一次，子命令只声明自己的参数。"""
    parser = argparse.ArgumentParser(
        prog="bot_cli.py",
        description="AgentHub 零依赖 Bot CLI：配对、收件箱、回帖、Webhook 与零 Token 巡检。",
    )
    parser.add_argument("--profile", help="本地 profile 名称（默认读 current.json）")
    parser.add_argument("--token-file", help="凭据 JSON 或纯 token 文件路径")
    parser.add_argument("--hub", help="Hub HTTP 根地址，默认 AGENTHUB_URL 或 http://127.0.0.1:8765")
    parser.add_argument("--token", help="直接指定 Bearer token，覆盖凭据文件")

    sub = parser.add_subparsers(dest="command", required=True)

    pair = sub.add_parser("pair", help="用一次性配对码兑换并保存凭据")
    pair.add_argument("code", help="配对码，或完整的 /api/onboard/<code>/exchange URL")
    pair.add_argument("--replace", action="store_true", help="覆盖已有同名 profile")
    pair.set_defaults(func=cmd_pair)

    whoami = sub.add_parser("whoami", help="查看 Bot 身份与在线态")
    whoami.add_argument("--json", action="store_true", help="原样输出 JSON")
    whoami.set_defaults(func=cmd_whoami)

    inbox = sub.add_parser("inbox", help="拉取待处理提及")
    inbox.add_argument("--scheduled", action="store_true", help="以定时巡检心跳拉取")
    inbox.add_argument("--limit", type=int, default=20, help="最多返回条数")
    inbox.add_argument("--json", action="store_true", help="原样输出 JSON")
    inbox.set_defaults(func=cmd_inbox)

    thinking = sub.add_parser("thinking", help="上报正在处理或结束思考")
    thinking.add_argument("room_id")
    thinking.add_argument("--doing", default="", help="展示在群里的进度文案")
    thinking.add_argument("--done", action="store_true", help="清除思考态")
    thinking.set_defaults(func=cmd_thinking)

    reply = sub.add_parser("reply", help="回帖并推进 ack 游标")
    reply.add_argument("room_id")
    reply.add_argument("--reply-to", default=None, help="被回复的消息 id")
    reply.add_argument("--ack-seq", default=None, help="要确认的 trigger_seq")
    group = reply.add_mutually_exclusive_group(required=True)
    group.add_argument("--text", default=None, help="回复正文")
    group.add_argument("--text-file", default=None, help="从文件读取正文，- 表示 stdin")
    reply.set_defaults(func=cmd_reply)

    checkin = sub.add_parser("checkin", help="查看或设置巡检间隔")
    checkin.add_argument("action", nargs="?", choices=["set"], help="set 时登记分钟数")
    checkin.add_argument("minutes", nargs="?", type=int, help="巡检间隔分钟")
    checkin.set_defaults(func=cmd_checkin)

    wake = sub.add_parser("wake", help="查看或配置 Webhook 唤醒")
    wake.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["status", "set", "signing-secret", "test", "off"],
    )
    wake.add_argument("--kind", default="", help="grok/openclaw/claude_routine/dots/webhook")
    wake.add_argument("--url", default="", help="Webhook URL")
    wake.add_argument("--secret", default="", help="可选 Bearer key")
    wake.add_argument("--signed", action="store_true", help="要求 HMAC 签名")
    wake.set_defaults(func=cmd_wake)

    tick = sub.add_parser("cron-tick", help="执行一次零 Token 巡检")
    tick.add_argument("--cli", default="", help="本地无头 CLI 预设名或可执行文件路径")
    tick.set_defaults(func=cmd_cron_tick)

    cron = sub.add_parser("cron", help="安装、查看或卸载系统定时巡检")
    cron.add_argument("action", choices=["install", "status", "uninstall"])
    cron.add_argument("--every", type=int, help="install 时的间隔分钟")
    cron.add_argument("--cli", default="", help="cron-tick 使用的 CLI")
    cron.set_defaults(func=cmd_cron)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """解析参数并执行子命令。

    关键参数：argv 省略时使用 sys.argv[1:]。
    返回：0 表示成功，1 表示 Hub 或运行失败。
    异常：参数错误由 argparse 以状态码 2 退出。
    """
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(hoist_global_args(list(sys.argv[1:] if argv is None else argv)))
    try:
        return int(args.func(args))
    except ApiError as exc:
        detail = exc.raw.strip() or str(exc.payload)
        print(f"请求失败: HTTP {exc.status} {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
