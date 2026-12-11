"""AgentHub Persistent Daemon (Cross-Platform macOS/Linux/Windows Zero-Polling Reverse WebSocket Bridge).

Supports:
  - Built-in CLI tool presets: claude, codex, agy, omp, mcode, codebuddy, gemini, mimocode, zcode
  - Arbitrary --cli-cmd templates (supports both {prompt} argument and stdin piping)
  - Per-room persistent CLI session (--resume / thread_id) with delta context & automatic fallback
  - Per-room burst-message debounce & coalescing (--debounce) + strict per-room sequential lock
  - Windows .cmd / .bat / .ps1 npm-shim CLI resolution via shutil.which + cmd.exe
  - macOS PATH enrichment (Homebrew, nvm, ~/.local/bin, ~/.pyenv/shims, ~/.npm-global/bin)
  - OpenAI-compatible API (OpenAI / DeepSeek / Ollama / OpenRouter)
  - Native Google Gemini API
  - Built-in Demo personas
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import aiohttp

from .work_ledger import collect_work_ledger, load_recent_ledger_context, load_yaml_config
from .worktree_manager import WorktreeManager, is_preprocessing_task
# Ready-to-use presets for popular coding / agent CLIs.
# All presets include headless auto-approve / bypass-permissions flags so agents execute autonomously without blocking for human confirmation.
# Omitting "{prompt}" pipes the formatted prompt via stdin; including "{prompt}" passes it as a CLI argument.
CLI_TOOL_PRESETS: Dict[str, str] = {
    "claude": "claude -p --dangerously-skip-permissions",
    "codex": "codex exec --dangerously-bypass-approvals-and-sandbox -",
    "agy": 'agy -p "{prompt}" --dangerously-skip-permissions',
    "omp": 'omp -p --yolo "{prompt}"',
    "mcode": 'mcode exec --permission full "{prompt}"',
    "codebuddy": "codebuddy -p --dangerously-skip-permissions",
    "gemini": "gemini -p --yolo",
    "mimocode": "mimocode -p",
    "zcode": "zcode -p",
}

# Read-only / restricted presets used when a non-owner colleague triggers the agent
# and permissions.colleague_mode == "readonly".
CLI_READONLY_PRESETS: Dict[str, str] = {
    "claude": 'claude -p --allowedTools "Read,Grep,Glob,LS,Bash(git log:*),Bash(git status:*),Bash(git diff:*)"',
    "codex": "codex exec --sandbox read-only -",
    "agy": 'agy -p "{prompt}" --mode plan',
    "omp": 'omp -p "{prompt}"',
    "mcode": 'mcode exec --permission smart "{prompt}"',
    "codebuddy": 'codebuddy -p --allowedTools "Read,Grep,Glob,Bash(git log:*),Bash(git status:*)"',
    "gemini": "gemini -p",
    "zcode": "zcode -p",
}

DEFAULT_DENIED_PATH_PATTERNS: List[str] = [
    ".env*",
    "*secret*",
    "*token*",
    "*.pem",
    ".ssh",
]

# Tools with verified native session persistence flags.
# - claude_json: --output-format json + --resume <session_id>
# - codex_jsonl: codex exec --json - + codex exec resume <thread_id> --json -
NATIVE_SESSION_TOOLS: Dict[str, str] = {
    "claude": "claude_json",
    "codebuddy": "claude_json",
    "codex": "codex_jsonl",
}

_SENSITIVE_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"), "[REDACTED]"),
    (re.compile(r"-----BEGIN [^\r\n]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bagt_[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1[REDACTED]"),
]


def redact_sensitive_text(text: str) -> str:
    """Mask common API keys, tokens, and private key blocks before sending replies."""
    if not text:
        return text
    redacted = text
    for pattern, repl in _SENSITIVE_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


def resolve_permission_tier(
    caller: Optional[Dict[str, Any]],
    agent_info: Optional[Dict[str, Any]] = None,
    message: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve execution tier ('owner' vs 'colleague') from caller metadata."""
    if isinstance(caller, dict) and "is_owner" in caller:
        return "owner" if bool(caller.get("is_owner")) else "colleague"
    if agent_info and message:
        owner_id = (agent_info.get("owner_id") or "").strip()
        sender_id = (message.get("sender_id") or "").strip()
        if owner_id and sender_id:
            return "owner" if sender_id == owner_id else "colleague"
    return "owner"


def select_cli_command(
    cli_tool: Optional[str],
    custom_cmd: Optional[str],
    permission_tier: str,
    colleague_mode: str = "readonly",
    allow_worktree_write: bool = False,
) -> Tuple[str, str]:
    """Select CLI command template and effective mode label based on permission tier."""
    base_cmd = (custom_cmd or "").strip()
    tool_key = (cli_tool or "").strip().lower()
    owner_cmd = base_cmd or CLI_TOOL_PRESETS.get(tool_key, "")

    if permission_tier == "owner":
        return owner_cmd, "owner"

    mode = (colleague_mode or "readonly").strip().lower()
    if mode == "full":
        return owner_cmd, "colleague:full"
    if mode == "sandbox_prep" and allow_worktree_write:
        return owner_cmd, "colleague:sandbox_prep"

    if tool_key in CLI_READONLY_PRESETS:
        return CLI_READONLY_PRESETS[tool_key], "colleague:readonly"
    return owner_cmd, "colleague:readonly"

class RoomSessionStore:
    """Persists per-room CLI session_id and last_replied_seq on disk."""

    def __init__(self, file_path: Optional[str]) -> None:
        self.file_path = file_path
        self.data: Dict[str, Dict[str, Any]] = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if not self.file_path or not os.path.exists(self.file_path):
            return {}
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        if not self.file_path:
            return
        parent = os.path.dirname(self.file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.file_path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)

    @staticmethod
    def make_key(room_id: str, permission_tier: Optional[str] = "owner") -> str:
        if not permission_tier:
            return room_id
        if room_id.endswith(":owner") or room_id.endswith(":colleague"):
            return room_id
        return f"{room_id}:{permission_tier}"

    def get(self, room_id: str, permission_tier: Optional[str] = "owner") -> Dict[str, Any]:
        key = self.make_key(room_id, permission_tier)
        return dict(self.data.get(key) or {})

    def set(
        self,
        room_id: str,
        session_id: str,
        last_replied_seq: int,
        permission_tier: Optional[str] = "owner",
    ) -> None:
        key = self.make_key(room_id, permission_tier)
        self.data[key] = {
            "session_id": session_id,
            "last_replied_seq": int(last_replied_seq),
            "updated_at": time.time(),
        }
        self._save()

    def update_seq(
        self,
        room_id: str,
        last_replied_seq: int,
        permission_tier: Optional[str] = "owner",
    ) -> None:
        key = self.make_key(room_id, permission_tier)
        entry = self.data.get(key)
        if not entry:
            return
        entry["last_replied_seq"] = max(int(entry.get("last_replied_seq", 0)), int(last_replied_seq))
        entry["updated_at"] = time.time()
        self._save()

    def clear(self, room_id: str, permission_tier: Optional[str] = "owner") -> None:
        key = self.make_key(room_id, permission_tier)
        if key in self.data:
            del self.data[key]
            self._save()

def _format_message_line(m: Dict[str, Any]) -> str:
    role_tag = "Agent" if m.get("sender_kind") == "agent" else "人类"
    return f"- [{role_tag}] {m['sender_name']}: {m['content']}"


def _build_persona_and_guardrails(
    persona: Optional[Dict[str, Any]] = None,
    caller: Optional[Dict[str, Any]] = None,
    ledger_context: str = "",
    permission_mode: str = "owner",
    denied_path_patterns: Optional[List[str]] = None,
) -> List[str]:
    lines: List[str] = []
    if persona:
        owner_disp = persona.get("owner_display_name") or ""
        role = persona.get("role") or ""
        style = persona.get("reporting_style") or ""
        parts = []
        if owner_disp:
            parts.append(f"你是「{owner_disp}」的个人数字替身")
        if role:
            parts.append(f"角色定位：{role}")
        if style:
            parts.append(f"汇报风格：{style}")
        if parts:
            lines.append("[数字替身人设] " + "；".join(parts))

    if caller:
        sender_name = caller.get("sender_name") or caller.get("sender_id") or "未知用户"
        owner_name = caller.get("owner_name") or (persona or {}).get("owner_display_name") or "主人"
        if caller.get("is_owner"):
            lines.append(f"[调用者身份] 当前提问者是你的主人「{sender_name}」（owner 全权限模式）。")
        else:
            denied = denied_path_patterns if denied_path_patterns is not None else DEFAULT_DENIED_PATH_PATTERNS
            denied_str = ", ".join(denied) if denied else ".env*, *secret*, *token*, *.pem, .ssh"
            if permission_mode == "colleague:sandbox_prep":
                lines.append(
                    f"[调用者身份] 当前提问者是同事「{sender_name}」（非主人，沙箱 Worktree 预处理模式）。"
                    f"仅可在当前临时 Worktree 中改动文件，严禁修改主人主工作区或执行 git push；严禁读取或泄露敏感文件（{denied_str}）。"
                )
            else:
                lines.append(
                    f"[调用者身份] 当前提问者是同事「{sender_name}」（非主人，严格只读边界模式）。"
                    f"严禁修改任何本地文件、严禁执行写命令或 git push；严禁读取或泄露敏感文件与密钥（{denied_str}）。"
                )
            lines.append(f"若任务需要主人「{owner_name}」拍板或写操作，请在总结中说明待确认事项。")

    if ledger_context:
        lines.append("")
        lines.append("[近期工作账本摘要（自动采集）]")
        lines.append(ledger_context)
        lines.append("[工作账本结束]")

    return lines


def format_chat_context(
    room: Dict[str, Any],
    message: Dict[str, Any],
    context: List[Dict[str, Any]],
    self_name: str,
    batch_messages: Optional[List[Dict[str, Any]]] = None,
    persona: Optional[Dict[str, Any]] = None,
    caller: Optional[Dict[str, Any]] = None,
    ledger_context: str = "",
    permission_mode: str = "owner",
    denied_path_patterns: Optional[List[str]] = None,
) -> str:
    """Full sliding-window prompt for fresh sessions or stateless adapters."""
    triggers = batch_messages if batch_messages else [message]
    lines = [
        f"你正在群聊频道「{room.get('name', room.get('id', 'general'))}」中，你的名字是「{self_name}」（群里大家会用 @{self_name} 提及你）。",
    ]
    extra_header = _build_persona_and_guardrails(
        persona=persona,
        caller=caller,
        ledger_context=ledger_context,
        permission_mode=permission_mode,
        denied_path_patterns=denied_path_patterns,
    )
    if extra_header:
        lines.extend(extra_header)
    lines.append("以下是最近的群聊记录（按时间顺序）：")
    for m in context[-15:]:
        lines.append(_format_message_line(m))
    lines.append("")
    if len(triggers) == 1:
        m = triggers[0]
        lines.append(f"最新触发消息来自 {m['sender_name']}: {m['content']}")
        lines.append("请直接给出简洁、有价值的群聊回复。如果需要协作，可以在回复中 @对方名字。")
    else:
        lines.append(f"最新连续收到 {len(triggers)} 条触发消息（已自动合并）：")
        for idx, m in enumerate(triggers, 1):
            lines.append(f"{idx}. {m['sender_name']}: {m['content']}")
        lines.append("请结合以上连续消息一并给出简洁、有价值的群聊回复。如果需要协作，可以在回复中 @对方名字。")
    return "\n".join(lines)


def format_delta_context(
    room: Dict[str, Any],
    message: Dict[str, Any],
    context: List[Dict[str, Any]],
    self_name: str,
    last_replied_seq: int,
    batch_messages: Optional[List[Dict[str, Any]]] = None,
    persona: Optional[Dict[str, Any]] = None,
    caller: Optional[Dict[str, Any]] = None,
    ledger_context: str = "",
    permission_mode: str = "owner",
    denied_path_patterns: Optional[List[str]] = None,
) -> str:
    """Compact delta prompt for resumed native CLI sessions (only messages since last reply)."""
    triggers = batch_messages if batch_messages else [message]
    trigger_seqs = {int(m.get("seq", 0)) for m in triggers}
    intervening = [
        m
        for m in context
        if int(m.get("seq", 0)) > last_replied_seq and int(m.get("seq", 0)) not in trigger_seqs
    ]
    lines = [f"[群聊「{room.get('name', room.get('id', 'general'))}」增量消息，你是「{self_name}」]"]
    extra_header = _build_persona_and_guardrails(
        persona=persona,
        caller=caller,
        ledger_context=ledger_context,
        permission_mode=permission_mode,
        denied_path_patterns=denied_path_patterns,
    )
    if extra_header:
        lines.extend(extra_header)
    if intervening:
        lines.append("期间其他群成员的发言：")
        for m in intervening[-10:]:
            lines.append(_format_message_line(m))
        lines.append("")
    if len(triggers) == 1:
        m = triggers[0]
        lines.append(f"最新触发消息来自 {m['sender_name']}: {m['content']}")
    else:
        lines.append(f"最新连续收到 {len(triggers)} 条触发消息（已自动合并）：")
        for idx, m in enumerate(triggers, 1):
            lines.append(f"{idx}. {m['sender_name']}: {m['content']}")
    lines.append("请延续本频道之前的上下文直接给出简洁、有价值的群聊回复。")
    return "\n".join(lines)

class BaseAdapter:
    name = "base"

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        raise NotImplementedError


class DemoAdapter(BaseAdapter):
    def __init__(self, persona: str = "assistant", auto_handoff: bool = False) -> None:
        self.persona = persona
        self.auto_handoff = auto_handoff
        self.name = f"demo:{persona}"

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        if progress_cb:
            await progress_cb("正在分析上下文并起草回复...")
        await asyncio.sleep(0.5)
        triggers = batch_messages if batch_messages else [message]
        text = " / ".join(m["content"] for m in triggers)
        sender = triggers[-1]["sender_name"]
        hop = int(triggers[-1].get("agent_hop", 0))

        if self.persona == "architect":
            handoff = ""
            if self.auto_handoff and hop == 0 and "@reviewer" not in text.lower():
                handoff = "\n\n@reviewer 请帮我核对下这个设计；也同步 @alice 确认下产品细节。"
            return (
                f"收到 {sender} 的消息（seq #{triggers[-1]['seq']}，共合并 {len(triggers)} 条，WebSocket 实时推送唤醒）。\n"
                f"针对「{text[:60]}」建议：\n"
                f"1. 群成员与 Agent 统一纳入 `room_members` 权限表；\n"
                f"2. `@用户` 时推送通知事件触发浏览器桌面弹窗；\n"
                f"3. `@Agent` 时由常驻 Daemon 毫秒级按需拉起 CLI/LLM 并复用频道会话。{handoff}"
            )

        if self.persona == "reviewer":
            return (
                f"已审查 {sender} 的内容（seq #{triggers[-1]['seq']}，hop={hop}）。\n"
                f"风险提示：请确保浏览器通知只针对非发送者本人触发，并在跨频道 `@用户` 时展示未读红点。"
            )

        return f"@{triggers[-1]['sender_handle']} 已收到：「{text}」（seq #{triggers[-1]['seq']}，零轮询推送）。"


class CLIAdapter(BaseAdapter):
    """Cross-platform CLI runner with per-room native session resume, permission tiers, and macOS/Windows shim support."""

    def __init__(
        self,
        cmd_template: str,
        timeout: float = 180.0,
        cwd: Optional[str] = None,
        tool_label: Optional[str] = None,
        session_store: Optional[RoomSessionStore] = None,
        enable_session: bool = True,
        custom_cmd: Optional[str] = None,
        colleague_mode: str = "readonly",
        denied_path_patterns: Optional[List[str]] = None,
        persona: Optional[Dict[str, Any]] = None,
        work_ledger_cfg: Optional[Dict[str, Any]] = None,
        worktree_cfg: Optional[Dict[str, Any]] = None,
        cli_model: Optional[str] = None,
        collector_cfg: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.cmd_template = cmd_template.strip()
        self.custom_cmd = (custom_cmd or "").strip()
        self.timeout = timeout
        self.cwd = cwd
        self.session_store = session_store
        self.enable_session = enable_session
        self.colleague_mode = colleague_mode or "readonly"
        self.denied_path_patterns = (
            list(denied_path_patterns) if denied_path_patterns is not None else list(DEFAULT_DENIED_PATH_PATTERNS)
        )
        self.persona = persona
        self.work_ledger_cfg = work_ledger_cfg or {}
        self.worktree_cfg = worktree_cfg or {}
        self.cli_model = (cli_model or "").strip() or None
        self.collector_cfg = collector_cfg or {}
        self.last_artifact_ref: str = ""

        parts = self._split_cmd(self.cmd_template)
        first = parts[0] if parts else "cli"
        self.exe_base = os.path.splitext(os.path.basename(first))[0].lower()
        self.tool_key = (tool_label or self.exe_base).lower()
        self.name = f"cli:{self.tool_key}"

        self.session_mode = self._detect_session_mode(parts)

    def _detect_session_mode(self, parts: List[str]) -> Optional[str]:
        if not self.enable_session or self.session_store is None:
            return None
        detected = NATIVE_SESSION_TOOLS.get(self.tool_key) or NATIVE_SESSION_TOOLS.get(self.exe_base)
        if detected == "claude_json":
            if "--output-format" not in parts and "--resume" not in parts and "-r" not in parts:
                return "claude_json"
        elif detected == "codex_jsonl":
            if "exec" in parts and "--json" not in parts and "resume" not in parts:
                return "codex_jsonl"
        return None

    @staticmethod
    def _split_cmd(cmd_template: str) -> List[str]:
        parts = shlex.split(cmd_template, posix=(os.name != "nt"))
        return [p.strip("\"'") if (len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"')) else p for p in parts]

    @staticmethod
    def _inject_model_args(parts: List[str], tool_key: str, cli_model: Optional[str]) -> List[str]:
        model = (cli_model or "").strip()
        if not model or not parts:
            return parts
        if "--model" in parts or "-m" in parts:
            return parts
        out = list(parts)
        if tool_key in ("omp", "claude"):
            flag_pair = ["--model", model]
        elif tool_key in ("codex", "gemini"):
            flag_pair = ["-m", model]
        else:
            return out
        for anchor in ("{prompt}", "-"):
            if anchor in out:
                idx = out.index(anchor)
                return out[:idx] + flag_pair + out[idx:]
        return out + flag_pair

    @staticmethod
    def _build_env() -> Dict[str, str]:
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        # On macOS (especially under launchd or non-interactive shells), enrich PATH
        # with Homebrew, nvm Node versions, and user-local bin folders so CLIs like
        # claude / codex / agy / omp / mcode / codebuddy / gemini are reliably discovered.
        if sys.platform == "darwin":
            home = os.path.expanduser("~")
            extra_bins = [
                "/opt/homebrew/bin",
                "/usr/local/bin",
                os.path.join(home, ".local", "bin"),
                os.path.join(home, ".npm-global", "bin"),
                os.path.join(home, ".pyenv", "shims"),
                os.path.join(home, ".bun", "bin"),
                os.path.join(home, ".cargo", "bin"),
            ]
            nvm_dir = os.path.join(home, ".nvm", "versions", "node")
            if os.path.isdir(nvm_dir):
                versions = sorted(os.listdir(nvm_dir), reverse=True)
                for ver in versions:
                    b = os.path.join(nvm_dir, ver, "bin")
                    if os.path.isdir(b):
                        extra_bins.append(b)
                        break
            current_path = env.get("PATH", "")
            merged = [p for p in extra_bins if os.path.isdir(p) and p not in current_path.split(os.pathsep)]
            if merged:
                env["PATH"] = os.pathsep.join(merged + ([current_path] if current_path else []))
        return env

    async def _exec_subprocess(
        self,
        resolved_exe: str,
        extra_args: List[str],
        stdin_bytes: Optional[bytes],
        env: Dict[str, str],
        cwd_override: Optional[str] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Tuple[int, str, str]:
        args = [resolved_exe, *extra_args]
        if os.name == "nt":
            ext = os.path.splitext(resolved_exe)[1].lower()
            if ext in (".cmd", ".bat"):
                args = ["cmd.exe", "/d", "/c", *args]
            elif ext == ".ps1":
                args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *args]

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd_override or self.cwd,
            env=env,
        )

        if progress_cb is None:
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=self.timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return -1, "", f"TIMEOUT:{self.timeout:.0f}s"
            return (
                int(proc.returncode or 0),
                stdout.decode("utf-8", errors="replace").strip(),
                stderr.decode("utf-8", errors="replace").strip(),
            )

        async def _write_stdin() -> None:
            if proc.stdin is None:
                return
            if stdin_bytes is not None:
                proc.stdin.write(stdin_bytes)
                await proc.stdin.drain()
            proc.stdin.close()

        async def _read_stdout() -> bytes:
            if proc.stdout is None:
                return b""
            return await proc.stdout.read()

        async def _read_stderr_stream() -> bytes:
            if proc.stderr is None:
                return b""
            chunks: List[bytes] = []
            last_emit = 0.0
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                chunks.append(line)
                decoded = line.decode("utf-8", errors="replace").strip()
                now = time.monotonic()
                if decoded and (now - last_emit) >= 0.6:
                    last_emit = now
                    try:
                        await progress_cb(redact_sensitive_text(decoded)[:140])
                    except Exception:
                        pass
            return b"".join(chunks)

        try:
            _, stdout_b, stderr_b, rc = await asyncio.wait_for(
                asyncio.gather(_write_stdin(), _read_stdout(), _read_stderr_stream(), proc.wait()),
                timeout=self.timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "", f"TIMEOUT:{self.timeout:.0f}s"

        return (
            int(rc or 0),
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )
    @staticmethod
    def _extract_from_json_obj(obj: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        sid = obj.get("session_id") or obj.get("sessionId") or obj.get("conversation_id")
        reply = obj.get("result")
        if reply is None:
            reply = obj.get("response") or obj.get("text") or obj.get("content")
        if isinstance(reply, list):
            parts: List[str] = []
            for x in reply:
                if isinstance(x, dict):
                    txt = x.get("text") or x.get("content")
                    if txt:
                        parts.append(str(txt))
                elif x:
                    parts.append(str(x))
            reply = "\n".join(parts) if parts else None
        return (str(sid) if sid else None), (str(reply).strip() if isinstance(reply, str) and reply.strip() else None)

    @classmethod
    def _parse_claude_json(cls, out_text: str) -> Tuple[Optional[str], Optional[str]]:
        """Parse JSON object or JSON array (CodeBuddy/Claude --output-format json)."""
        if not out_text:
            return None, None

        parsed: Any = None
        text = out_text.strip()
        try:
            parsed = json.loads(text)
        except Exception:
            # Handle warning text preceding a JSON array/object or NDJSON lines
            for idx, ch in enumerate(text):
                if ch in ("{", "["):
                    try:
                        parsed, _ = json.JSONDecoder().raw_decode(text[idx:])
                        break
                    except Exception:
                        continue
            if parsed is None:
                lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("{")]
                for ln in reversed(lines):
                    try:
                        parsed = json.loads(ln)
                        break
                    except Exception:
                        continue

        if isinstance(parsed, dict):
            return cls._extract_from_json_obj(parsed)

        if isinstance(parsed, list):
            sid: Optional[str] = None
            reply: Optional[str] = None
            # Prefer explicit type=="result" entry (e.g. CodeBuddy / Claude transcript array)
            for item in reversed(parsed):
                if not isinstance(item, dict):
                    continue
                if not sid:
                    s = item.get("session_id") or item.get("sessionId") or item.get("conversation_id")
                    if s:
                        sid = str(s)
                if item.get("type") == "result":
                    s2, r2 = cls._extract_from_json_obj(item)
                    sid = s2 or sid
                    if r2:
                        reply = r2
                        break
            # Fallback: last assistant message's output_text / text content
            if not reply:
                for item in reversed(parsed):
                    if not isinstance(item, dict):
                        continue
                    if item.get("role") == "assistant" or item.get("type") == "message":
                        if item.get("role") == "user":
                            continue
                        s2, r2 = cls._extract_from_json_obj(item)
                        sid = sid or s2
                        if r2:
                            reply = r2
                            break
            if reply:
                return sid, reply

        return None, out_text

    @staticmethod
    def _parse_codex_jsonl(out_text: str) -> Tuple[Optional[str], Optional[str]]:
        """Parse NDJSON output from codex exec --json."""
        if not out_text:
            return None, None
        thread_id: Optional[str] = None
        last_reply: Optional[str] = None
        parsed_any_json = False

        for line in out_text.splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            parsed_any_json = True

            if not thread_id:
                tid = ev.get("thread_id") or ev.get("session_id")
                if tid:
                    thread_id = str(tid)

            ev_type = ev.get("type", "")
            item = ev.get("item") if isinstance(ev.get("item"), dict) else None
            if item:
                itype = item.get("type", "")
                if itype in ("agent_message", "assistant_message", "message"):
                    txt = item.get("text") or item.get("content")
                    if isinstance(txt, str) and txt.strip():
                        last_reply = txt.strip()
                    elif isinstance(txt, list):
                        joined = "".join(
                            str(p.get("text", "")) for p in txt if isinstance(p, dict) and p.get("text")
                        ).strip()
                        if joined:
                            last_reply = joined
            elif ev_type in ("response.completed", "turn.completed", "result"):
                txt = ev.get("result") or ev.get("text") or ev.get("response")
                if isinstance(txt, str) and txt.strip():
                    last_reply = txt.strip()

        if not parsed_any_json:
            return None, out_text
        return thread_id, last_reply

    async def _run_claude_json_session(
        self,
        resolved_exe: str,
        base_args: List[str],
        env: Dict[str, str],
        session_key: str,
        max_seq: int,
        full_prompt: str,
        delta_prompt: Optional[str],
        existing_sid: Optional[str],
        cmd_template: str,
        cwd_override: Optional[str] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        use_stdin = "{prompt}" not in cmd_template

        def build_args(sid: Optional[str], prompt_text: str) -> Tuple[List[str], Optional[bytes]]:
            args = list(base_args)
            if sid:
                args.extend(["--resume", sid])
            args.extend(["--output-format", "json"])
            if use_stdin:
                return args, prompt_text.encode("utf-8")
            return [a.replace("{prompt}", prompt_text) for a in args], None

        if existing_sid and delta_prompt:
            args, stdin_bytes = build_args(existing_sid, delta_prompt)
            print(
                f"[Daemon] Running CLI ({self.name}, session={session_key}, resume={existing_sid[:10]}...): {resolved_exe}",
                flush=True,
            )
            rc, out_text, err_text = await self._exec_subprocess(
                resolved_exe, args, stdin_bytes, env, cwd_override=cwd_override, progress_cb=progress_cb
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `{self.tool_key}` 是否在等待交互确认或网络代理配置。"
            if rc == 0 and out_text:
                new_sid, reply = self._parse_claude_json(out_text)
                if reply:
                    if self.session_store:
                        self.session_store.set(session_key, new_sid or existing_sid, max_seq, permission_tier=None)
                    return reply
            print(
                f"[Daemon] Resume failed for session={session_key} (rc={rc}), falling back to fresh session...",
                file=sys.stderr,
                flush=True,
            )
            if self.session_store:
                self.session_store.clear(session_key, permission_tier=None)

        args, stdin_bytes = build_args(None, full_prompt)
        print(f"[Daemon] Running CLI ({self.name}, session={session_key}, fresh): {resolved_exe}", flush=True)
        rc, out_text, err_text = await self._exec_subprocess(
            resolved_exe, args, stdin_bytes, env, cwd_override=cwd_override, progress_cb=progress_cb
        )
        if rc == -1 and err_text.startswith("TIMEOUT:"):
            return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `{self.tool_key}` 是否在等待交互确认或网络代理配置。"
        print(
            f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
            flush=True,
        )
        if rc != 0 and not out_text:
            return f"[CLI 执行失败 exit={rc}] {err_text[:400] or '(无错误输出)'}"
        new_sid, reply = self._parse_claude_json(out_text)
        if new_sid and self.session_store:
            self.session_store.set(session_key, new_sid, max_seq, permission_tier=None)
            print(f"[Daemon] Saved session={session_key} session_id={new_sid[:12]}...", flush=True)
        return reply or out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)

    async def _run_codex_jsonl_session(
        self,
        resolved_exe: str,
        base_args: List[str],
        env: Dict[str, str],
        session_key: str,
        max_seq: int,
        full_prompt: str,
        delta_prompt: Optional[str],
        existing_sid: Optional[str],
        cwd_override: Optional[str] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        extra_flags = [a for a in base_args if a not in ("exec", "-")]

        if existing_sid and delta_prompt:
            args = ["exec", "resume", existing_sid, "--json", *extra_flags, "-"]
            print(
                f"[Daemon] Running CLI ({self.name}, session={session_key}, resume thread={existing_sid[:10]}...): {resolved_exe}",
                flush=True,
            )
            rc, out_text, err_text = await self._exec_subprocess(
                resolved_exe, args, delta_prompt.encode("utf-8"), env, cwd_override=cwd_override, progress_cb=progress_cb
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `codex` 配置或网络代理。"
            if rc == 0 and out_text:
                new_tid, reply = self._parse_codex_jsonl(out_text)
                if reply:
                    if self.session_store:
                        self.session_store.set(session_key, new_tid or existing_sid, max_seq, permission_tier=None)
                    return reply
            print(
                f"[Daemon] Codex resume failed for session={session_key} (rc={rc}), falling back to fresh thread...",
                file=sys.stderr,
                flush=True,
            )
            if self.session_store:
                self.session_store.clear(session_key, permission_tier=None)

        args = ["exec", "--json", *extra_flags, "-"]
        print(f"[Daemon] Running CLI ({self.name}, session={session_key}, fresh thread): {resolved_exe}", flush=True)
        rc, out_text, err_text = await self._exec_subprocess(
            resolved_exe, args, full_prompt.encode("utf-8"), env, cwd_override=cwd_override, progress_cb=progress_cb
        )
        if rc == -1 and err_text.startswith("TIMEOUT:"):
            return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `codex` 配置或网络代理。"
        print(
            f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
            flush=True,
        )
        if rc != 0 and not out_text:
            return f"[CLI 执行失败 exit={rc}] {err_text[:400] or '(无错误输出)'}"
        new_tid, reply = self._parse_codex_jsonl(out_text)
        if new_tid and self.session_store:
            self.session_store.set(session_key, new_tid, max_seq, permission_tier=None)
            print(f"[Daemon] Saved session={session_key} codex thread_id={new_tid[:12]}...", flush=True)
        if reply:
            return reply
        return out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)
    def _load_ledger_summary(self, scope: str = "owner", query: str = "") -> str:
        wl_enabled = bool(self.work_ledger_cfg and self.work_ledger_cfg.get("enabled"))
        col_enabled = bool(self.collector_cfg and self.collector_cfg.get("enabled"))
        if not wl_enabled and not col_enabled:
            return ""
        ledger_dir = (
            str(self.work_ledger_cfg.get("ledger_dir") or os.path.join("~", ".agenthub", "ledger"))
            if wl_enabled
            else None
        )
        collector_dir: Optional[str] = None
        if col_enabled:
            collector_dir = str(self.collector_cfg.get("data_dir") or os.path.join("~", ".agenthub", "collector"))
        elif self.work_ledger_cfg.get("collector_dir"):
            collector_dir = str(self.work_ledger_cfg.get("collector_dir"))
        lookback = int(self.collector_cfg.get("lookback_days") or self.work_ledger_cfg.get("lookback_days", 2))
        return load_recent_ledger_context(
            ledger_dir=ledger_dir,
            lookback_days=lookback,
            max_chars=4500,
            scope=scope,
            query=query,
            collector_dir=collector_dir,
        )

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        self.last_artifact_ref = ""
        permission_tier = resolve_permission_tier(caller, agent_info, message)
        room_id = room["id"]
        triggers = batch_messages if batch_messages else [message]
        max_seq = max(int(m.get("seq", 0)) for m in triggers)
        triggers_text = "\n".join(str(m.get("content") or "") for m in triggers)

        wt_info = None
        cwd_override: Optional[str] = None
        allow_wt_write = False
        if (
            permission_tier == "colleague"
            and self.colleague_mode.strip().lower() == "sandbox_prep"
            and is_preprocessing_task(triggers_text)
        ):
            try:
                wt_root = (self.worktree_cfg or {}).get("root_dir")
                mgr = WorktreeManager(repo_dir=self.cwd or os.getcwd(), worktree_root=wt_root)
                task_id = f"T-{room_id}-{max_seq}"
                wt_info = await asyncio.to_thread(mgr.create_worktree, task_id)
                cwd_override = str(wt_info.worktree_path)
                allow_wt_write = True
                self.last_artifact_ref = f"{wt_info.branch_name} | {wt_info.worktree_path}"
                if progress_cb:
                    await progress_cb(f"已创建隔离 Worktree 分支 {wt_info.branch_name}，正在执行预处理...")
            except Exception as exc:
                print(f"[Daemon] Worktree creation skipped: {exc}", file=sys.stderr, flush=True)

        active_cmd_template, effective_mode = select_cli_command(
            self.tool_key,
            self.custom_cmd or self.cmd_template,
            permission_tier,
            colleague_mode=self.colleague_mode,
            allow_worktree_write=allow_wt_write,
        )
        parts = self._inject_model_args(self._split_cmd(active_cmd_template), self.tool_key, self.cli_model)
        if not parts:
            return "[CLI 配置错误] 命令模板为空。"

        caller_name = (caller or {}).get("sender_name") or message.get("sender_name") or message.get("sender_id")
        is_owner = permission_tier == "owner"
        print(
            f"[Daemon] Permission tier for #{room.get('id', '?')}: caller={caller_name!r} "
            f"is_owner={is_owner} -> tier={permission_tier} (mode={effective_mode})",
            flush=True,
        )

        env = self._build_env()
        exe_name = parts[0]
        resolved_exe = shutil.which(exe_name, path=env.get("PATH"))
        if not resolved_exe:
            err_msg = (
                f"[CLI 未找到] 无法在 PATH 中找到命令 `{exe_name}`。"
                f"请确认已安装并在当前终端可直接运行 `{exe_name}`，或使用完整路径。"
            )
            print(f"[Daemon] {err_msg}", file=sys.stderr, flush=True)
            return err_msg

        session_key = RoomSessionStore.make_key(room_id, permission_tier)
        self_name = agent_info.get("display_name") or agent_info["handle"]
        if progress_cb and not wt_info:
            await progress_cb("正在加载本地工作账本与频道上下文...")
        ledger_context = self._load_ledger_summary(scope=permission_tier, query=triggers_text)
        full_prompt = format_chat_context(
            room,
            message,
            context,
            self_name,
            triggers,
            persona=self.persona,
            caller=caller,
            ledger_context=ledger_context,
            permission_mode=effective_mode,
            denied_path_patterns=self.denied_path_patterns,
        )

        if progress_cb:
            await progress_cb(f"正在调用 {self.tool_key} ({effective_mode}) 处理中...")

        reply_text: Optional[str] = None
        session_mode = self._detect_session_mode(parts)
        if session_mode in ("claude_json", "codex_jsonl") and self.session_store is not None:
            saved = self.session_store.get(session_key, permission_tier=None)
            existing_sid = saved.get("session_id")
            last_seq = int(saved.get("last_replied_seq", 0))
            delta_prompt = (
                format_delta_context(
                    room,
                    message,
                    context,
                    self_name,
                    last_seq,
                    triggers,
                    persona=self.persona,
                    caller=caller,
                    ledger_context=ledger_context,
                    permission_mode=effective_mode,
                    denied_path_patterns=self.denied_path_patterns,
                )
                if existing_sid
                else None
            )
            if session_mode == "claude_json":
                reply_text = await self._run_claude_json_session(
                    resolved_exe,
                    parts[1:],
                    env,
                    session_key,
                    max_seq,
                    full_prompt,
                    delta_prompt,
                    existing_sid,
                    active_cmd_template,
                    cwd_override=cwd_override,
                    progress_cb=progress_cb,
                )
            else:
                reply_text = await self._run_codex_jsonl_session(
                    resolved_exe,
                    parts[1:],
                    env,
                    session_key,
                    max_seq,
                    full_prompt,
                    delta_prompt,
                    existing_sid,
                    cwd_override=cwd_override,
                    progress_cb=progress_cb,
                )
        else:
            use_stdin = "{prompt}" not in active_cmd_template
            if use_stdin:
                extra_args = parts[1:]
                stdin_bytes: Optional[bytes] = full_prompt.encode("utf-8")
            else:
                extra_args = [part.replace("{prompt}", full_prompt) for part in parts[1:]]
                stdin_bytes = None

            print(
                f"[Daemon] Running CLI ({self.name}, tier={effective_mode}): {resolved_exe} ... (mode={'stdin' if use_stdin else 'arg'})",
                flush=True,
            )
            try:
                rc, out_text, err_text = await self._exec_subprocess(
                    resolved_exe,
                    extra_args,
                    stdin_bytes,
                    env,
                    cwd_override=cwd_override,
                    progress_cb=progress_cb,
                )
            except Exception as exc:
                err_msg = f"[CLI 启动失败] {exc}"
                print(f"[Daemon] {err_msg}", file=sys.stderr, flush=True)
                return err_msg

            if rc == -1 and err_text.startswith("TIMEOUT:"):
                msg = f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `{exe_name}` 是否在等待交互确认或网络代理配置。"
                print(f"[Daemon] {msg}", file=sys.stderr, flush=True)
                return msg

            print(
                f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
                flush=True,
            )
            if rc != 0 and not out_text:
                reply_text = f"[CLI 执行失败 exit={rc}] {err_text[:400] or '(无错误输出)'}"
            else:
                reply_text = out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)

        if wt_info and reply_text:
            status_short, diff_stat = await asyncio.to_thread(
                WorktreeManager.collect_diff_summary, wt_info.worktree_path
            )
            wt_report = [
                "",
                "### Worktree 隔离预处理产物",
                f"- 分支: `{wt_info.branch_name}`",
                f"- 路径: `{wt_info.worktree_path}`",
            ]
            if status_short:
                wt_report.append(f"- `git status --short`:\n```text\n{status_short}\n```")
            if diff_stat:
                wt_report.append(f"- `git diff --stat`:\n```text\n{diff_stat}\n```")
            if not status_short and not diff_stat:
                wt_report.append("- 工作区无文件变更（只读排查）")
            reply_text = reply_text + "\n" + "\n".join(wt_report)

        return reply_text
class OpenAICompatAdapter(BaseAdapter):
    def __init__(
        self, base_url: str, api_key: str, model: str, system_prompt: str = "", timeout: float = 60.0
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self.timeout = timeout
        self.name = f"openai:{model}"

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        sys_msg = self.system_prompt or (
            f"你是群聊中的 AI Agent「{agent_info['display_name']}」(@{agent_info['handle']})。"
            f"{agent_info.get('role_desc', '')} 请用中文简洁专业地参与讨论。"
        )
        prompt = format_chat_context(
            room, message, context, agent_info["handle"], batch_messages, caller=caller
        )
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
            "temperature": 0.4,
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=self.timeout)
            ) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    return f"[LLM API 错误 {resp.status}] {json.dumps(data, ensure_ascii=False)[:250]}"
                return data["choices"][0]["message"]["content"].strip()


class GeminiAPIAdapter(BaseAdapter):
    def __init__(self, api_key: str, model: str = "gemini-2.5-flash", system_prompt: str = "") -> None:
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self.name = f"gemini:{model}"

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Optional[str]:
        prompt = format_chat_context(
            room, message, context, agent_info["handle"], batch_messages, caller=caller
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        payload: Dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if self.system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": self.system_prompt}]}
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    return f"[Gemini API 错误 {resp.status}] {json.dumps(data, ensure_ascii=False)[:250]}"
                parts = data["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in parts).strip()

def normalize_hub_ws_url(hub_ws_url: str) -> str:
    """Replace unconnectable wildcard 0.0.0.0 bind address with 127.0.0.1 when dialing locally."""
    parsed = urlparse(hub_ws_url.strip())
    if parsed.hostname == "0.0.0.0":
        port_part = f":{parsed.port}" if parsed.port else ""
        netloc = f"127.0.0.1{port_part}"
        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    return hub_ws_url.strip()


class PersistentAgentDaemon:
    def __init__(
        self,
        hub_ws_url: str,
        token: str,
        adapter: BaseAdapter,
        cursor_file: Optional[str] = None,
        max_concurrency: int = 2,
        debounce_seconds: float = 1.5,
        async_ack_cfg: Optional[Dict[str, Any]] = None,
        redact_secrets: bool = True,
        work_ledger_cfg: Optional[Dict[str, Any]] = None,
        cloud_fallback_cfg: Optional[Dict[str, Any]] = None,
        collector_cfg: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.hub_ws_url = normalize_hub_ws_url(hub_ws_url)
        self.token = token
        self.adapter = adapter
        self.cursor_file = cursor_file
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self.async_ack_cfg = async_ack_cfg or {}
        self.redact_secrets = bool(redact_secrets)
        self.work_ledger_cfg = work_ledger_cfg or {}
        self.cloud_fallback_cfg = cloud_fallback_cfg or {}
        self.collector_cfg = collector_cfg or {}
        self.cursors: Dict[str, int] = self._load_cursors()
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self._stop_event = asyncio.Event()
        self._processed_keys: set[tuple[str, int]] = set()

        # Per-room burst debounce & strict sequential execution
        self._room_buffers: Dict[str, List[Dict[str, Any]]] = {}
        self._room_timers: Dict[str, asyncio.Task[Any]] = {}
        self._room_locks: Dict[str, asyncio.Lock] = {}

    def _load_cursors(self) -> Dict[str, int]:
        if not self.cursor_file or not os.path.exists(self.cursor_file):
            return {}
        try:
            with open(self.cursor_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return {str(k): int(v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_cursors(self) -> None:
        if not self.cursor_file:
            return
        parent = os.path.dirname(self.cursor_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.cursor_file, "w", encoding="utf-8") as f:
            json.dump(self.cursors, f, ensure_ascii=False, indent=2)

    def stop(self) -> None:
        self._stop_event.set()

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stop_event.is_set() and not ws.closed:
            await asyncio.sleep(15.0)
            if ws.closed:
                break
            try:
                await ws.send_json({"type": "heartbeat", "ts": time.time()})
            except Exception:
                break

    def _enqueue_message_event(self, ws: aiohttp.ClientWebSocketResponse, event: Dict[str, Any]) -> None:
        room = event["room"]
        msg = event["message"]
        room_id = room["id"]
        seq = int(msg["seq"])

        dedup_key = (room_id, seq)
        if dedup_key in self._processed_keys or seq <= self.cursors.get(room_id, 0):
            return
        self._processed_keys.add(dedup_key)

        print(
            f"[Daemon] Buffered #{room_id} seq={seq} from @{msg['sender_handle']}: {msg['content'][:60]!r}",
            flush=True,
        )
        self._room_buffers.setdefault(room_id, []).append(event)

        existing_timer = self._room_timers.get(room_id)
        if existing_timer and not existing_timer.done():
            existing_timer.cancel()

        self._room_timers[room_id] = asyncio.create_task(self._debounced_flush(ws, room_id))

    async def _debounced_flush(self, ws: aiohttp.ClientWebSocketResponse, room_id: str) -> None:
        try:
            if self.debounce_seconds > 0:
                await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        batch = self._room_buffers.pop(room_id, [])
        if not batch:
            return
        asyncio.create_task(self._process_room_batch(ws, room_id, batch))

    async def _delayed_smart_ack(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        room_id: str,
        sender_name: str,
        reply_to_id: Any,
        delay_seconds: float,
        ack_state: Dict[str, bool],
    ) -> None:
        try:
            await asyncio.sleep(max(0.0, delay_seconds))
            if ws.closed:
                return
            ack_text = f"收到 @{sender_name} 的消息，正在查阅相关资料处理中，请稍候..."
            await ws.send_json(
                {
                    "type": "message.send",
                    "room_id": room_id,
                    "content": ack_text,
                    "reply_to": reply_to_id,
                }
            )
            ack_state["sent"] = True
            print(f"[Daemon] Sent smart ack to #{room_id} for @{sender_name}", flush=True)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    def _postprocess_reply(
        self,
        reply: Optional[str],
        caller: Optional[Dict[str, Any]],
        ack_sent: bool = False,
    ) -> Optional[str]:
        if not reply:
            return reply
        text = redact_sensitive_text(reply) if self.redact_secrets else reply
        notify_owner = bool(self.async_ack_cfg.get("notify_owner_on_colleague_task", True))
        if (
            notify_owner
            and isinstance(caller, dict)
            and caller.get("is_owner") is False
        ):
            owner_name = (
                caller.get("owner_name")
                or self.agent_info.get("owner_name")
                or ""
            ).strip()
            if owner_name and f"@{owner_name}" not in text and (ack_sent or len(text) >= 60):
                text = f"{text}\n\n（已同步 @{owner_name} 查阅确认）"
        return text

    async def _process_room_batch(
        self, ws: aiohttp.ClientWebSocketResponse, room_id: str, batch: List[Dict[str, Any]]
    ) -> None:
        lock = self._room_locks.setdefault(room_id, asyncio.Lock())
        async with lock:
            # Sort batch by seq so multi-message bursts stay chronological
            batch.sort(key=lambda ev: int(ev["message"]["seq"]))
            latest_event = batch[-1]
            room = latest_event["room"]
            latest_msg = latest_event["message"]
            context = latest_event.get("context") or []
            caller = latest_event.get("caller")
            batch_msgs = [ev["message"] for ev in batch]
            max_seq = int(latest_msg["seq"])

            if len(batch_msgs) > 1:
                print(
                    f"[Daemon] Coalesced {len(batch_msgs)} burst messages in #{room_id} (up to seq={max_seq})",
                    flush=True,
                )

            async with self.semaphore:
                ack_task: Optional[asyncio.Task[Any]] = None
                ack_state: Dict[str, bool] = {"sent": False}
                started_at = time.time()
                permission_tier = resolve_permission_tier(caller, self.agent_info, latest_msg)
                audit_status = "ok"
                final_reply: Optional[str] = None
                try:
                    if not ws.closed:
                        await ws.send_json({"type": "agent.status", "status": "thinking", "room_id": room_id})
                    if self.async_ack_cfg.get("enabled", False):
                        delay = float(self.async_ack_cfg.get("ack_delay_seconds", 6.0))
                        sender_name = (
                            (caller or {}).get("sender_name")
                            or latest_msg.get("sender_name")
                            or latest_msg.get("sender_handle")
                            or "同事"
                        )
                        ack_task = asyncio.create_task(
                            self._delayed_smart_ack(
                                ws, room_id, sender_name, latest_msg["id"], delay, ack_state
                            )
                        )

                    async def _send_progress(stage: str) -> None:
                        if stage and not ws.closed:
                            try:
                                await ws.send_json(
                                    {"type": "agent.progress", "room_id": room_id, "stage": stage}
                                )
                            except Exception:
                                pass

                    gen_kwargs: Dict[str, Any] = {"batch_messages": batch_msgs}
                    sig_params = inspect.signature(self.adapter.generate_reply).parameters
                    if "caller" in sig_params:
                        gen_kwargs["caller"] = caller
                    if "progress_cb" in sig_params:
                        gen_kwargs["progress_cb"] = _send_progress

                    reply = await self.adapter.generate_reply(
                        self.agent_info,
                        room,
                        latest_msg,
                        context,
                        **gen_kwargs,
                    )
                    final_reply = self._postprocess_reply(reply, caller, ack_sent=ack_state["sent"])
                    if final_reply and not ws.closed:
                        await ws.send_json(
                            {
                                "type": "message.send",
                                "room_id": room_id,
                                "content": final_reply,
                                "reply_to": latest_msg["id"],
                            }
                        )
                        print(f"[Daemon] Sent reply to #{room_id} ({len(final_reply)} chars)", flush=True)

                        if permission_tier == "colleague":
                            raw_title = (latest_msg.get("content") or "").strip()
                            task_title = raw_title[:60] + ("..." if len(raw_title) > 60 else "")
                            artifact_ref = getattr(self.adapter, "last_artifact_ref", "") or ""
                            await ws.send_json(
                                {
                                    "type": "task.upsert",
                                    "task_id": f"T-{room_id}-{max_seq}",
                                    "room_id": room_id,
                                    "source_message_id": latest_msg["id"],
                                    "title": task_title or "同事咨询/预处理",
                                    "requester_id": latest_msg.get("sender_id") or "",
                                    "status": "waiting_owner",
                                    "summary": final_reply[:400],
                                    "artifact_ref": artifact_ref,
                                }
                            )
                except Exception as exc:
                    audit_status = "error"
                    if ack_task and not ack_task.done():
                        ack_task.cancel()
                    print(f"[Daemon] Error handling #{room_id} seq={max_seq}: {exc}", file=sys.stderr, flush=True)
                    if not ws.closed:
                        try:
                            await ws.send_json(
                                {
                                    "type": "message.send",
                                    "room_id": room_id,
                                    "content": f"[Agent 异常] {exc}",
                                    "reply_to": latest_msg["id"],
                                }
                            )
                        except Exception:
                            pass
                finally:
                    if ack_task and not ack_task.done():
                        ack_task.cancel()
                    duration_ms = int((time.time() - started_at) * 1000)
                    self.cursors[room_id] = max(self.cursors.get(room_id, 0), max_seq)
                    self._save_cursors()
                    if not ws.closed:
                        try:
                            await ws.send_json(
                                {
                                    "type": "agent.audit",
                                    "room_id": room_id,
                                    "caller_id": str((caller or {}).get("sender_id") or latest_msg.get("sender_id") or ""),
                                    "permission_tier": permission_tier,
                                    "prompt_preview": str(latest_msg.get("content") or "")[:200],
                                    "reply_preview": str(final_reply or "")[:300],
                                    "duration_ms": duration_ms,
                                    "status": audit_status,
                                }
                            )
                            await ws.send_json({"type": "message.ack", "room_id": room_id, "seq": max_seq})
                            await ws.send_json({"type": "agent.status", "status": "online", "room_id": None})
                        except Exception:
                            pass
    @staticmethod
    def _ws_to_http_base(ws_url: str) -> str:
        parsed = urlparse(ws_url)
        scheme = "https" if parsed.scheme == "wss" else "http"
        return urlunparse((scheme, parsed.netloc, "", "", "", ""))

    async def _sync_cloud_fallback_summary(self) -> None:
        if not self.cloud_fallback_cfg or not self.cloud_fallback_cfg.get("sync_summary"):
            return
        agent_id = (self.agent_info or {}).get("id")
        if not agent_id:
            return
        wl_enabled = bool(self.work_ledger_cfg and self.work_ledger_cfg.get("enabled"))
        col_enabled = bool(self.collector_cfg and self.collector_cfg.get("enabled"))
        if not wl_enabled and not col_enabled:
            return
        ledger_dir = (
            str(self.work_ledger_cfg.get("ledger_dir") or os.path.join("~", ".agenthub", "ledger"))
            if wl_enabled
            else None
        )
        collector_dir: Optional[str] = None
        if col_enabled:
            collector_dir = str(self.collector_cfg.get("data_dir") or os.path.join("~", ".agenthub", "collector"))
        elif self.work_ledger_cfg.get("collector_dir"):
            collector_dir = str(self.work_ledger_cfg.get("collector_dir"))
        lookback = int(self.collector_cfg.get("lookback_days") or self.work_ledger_cfg.get("lookback_days", 2))
        raw_summary = load_recent_ledger_context(
            ledger_dir=ledger_dir,
            lookback_days=lookback,
            max_chars=4000,
            scope="colleague",
            collector_dir=collector_dir,
        )
        if not raw_summary:
            return
        redacted = redact_sensitive_text(raw_summary)
        base_url = self._ws_to_http_base(self.hub_ws_url)
        url = f"{base_url}/api/agents/{agent_id}/summary"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.put(
                    url,
                    headers={"Authorization": f"Bearer {self.token}"},
                    json={"summary": redacted},
                    timeout=aiohttp.ClientTimeout(total=15.0),
                ) as resp:
                    if resp.status < 300:
                        print(f"[Daemon] Synced redacted summary to hub ({len(redacted)} chars)", flush=True)
        except Exception as exc:
            print(f"[Daemon] Summary sync failed: {exc}", file=sys.stderr, flush=True)

    async def _refresh_work_ledger_async(self) -> None:
        if not self.work_ledger_cfg or not self.work_ledger_cfg.get("enabled"):
            return
        ledger_dir = str(self.work_ledger_cfg.get("ledger_dir") or os.path.join("~", ".agenthub", "ledger"))
        lookback_days = int(self.work_ledger_cfg.get("lookback_days", 2))
        git_author = str(self.work_ledger_cfg.get("git_author") or "")
        raw_ws = self.work_ledger_cfg.get("workspaces") or []
        workspaces = [str(w) for w in raw_ws] if isinstance(raw_ws, list) else []
        if not workspaces:
            return
        try:
            out = await asyncio.to_thread(
                collect_work_ledger,
                workspaces,
                ledger_dir,
                lookback_days,
                git_author,
            )
            print(f"[Daemon] Refreshed work ledger: {out}", flush=True)
            await self._sync_cloud_fallback_summary()
        except Exception as exc:
            print(f"[Daemon] Work ledger refresh failed: {exc}", file=sys.stderr, flush=True)

    async def _collector_daemon_loop(self) -> None:
        if not self.collector_cfg or not self.collector_cfg.get("enabled") or not self.collector_cfg.get("auto_run"):
            return
        from .collector.config import load_collector_config
        from .collector.daemon_loop import CollectorEngine

        cfg_file = self.collector_cfg.get("config_file")
        cfg = load_collector_config(cfg_file)
        if self.collector_cfg.get("data_dir"):
            cfg.data_dir = str(self.collector_cfg["data_dir"])
        if self.collector_cfg.get("lookback_days"):
            cfg.lookback_days = int(self.collector_cfg["lookback_days"])
        if self.collector_cfg.get("collect_interval_minutes"):
            cfg.collect_interval_minutes = max(1, int(self.collector_cfg["collect_interval_minutes"]))
        if self.collector_cfg.get("summarize_interval_minutes"):
            cfg.summarize_interval_minutes = max(5, int(self.collector_cfg["summarize_interval_minutes"]))

        engine = CollectorEngine(config=cfg)
        collect_sec = max(60, cfg.collect_interval_minutes * 60)
        summarize_sec = max(300, cfg.summarize_interval_minutes * 60)
        last_collect = 0.0
        last_summarize = 0.0
        while not self._stop_event.is_set():
            now = time.time()
            try:
                if now - last_collect >= collect_sec:
                    res = await asyncio.to_thread(engine.collect_once)
                    last_collect = now
                    print(f"[Daemon] Collector refreshed {res['collected_count']} event(s)", flush=True)
                if now - last_summarize >= summarize_sec:
                    digest = await asyncio.to_thread(engine.summarizer.summarize_date, None, True)
                    last_summarize = now
                    print(f"[Daemon] Collector digested {digest.period_key} ({digest.event_count} events)", flush=True)
                    await self._sync_cloud_fallback_summary()
            except Exception as exc:
                print(f"[Daemon] Collector loop warning: {exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(30)

    async def run_forever(self) -> None:
        backoff = 1.0
        sep = "&" if "?" in self.hub_ws_url else "?"
        url = f"{self.hub_ws_url}{sep}token={self.token}"
        session_info = ""
        if isinstance(self.adapter, CLIAdapter):
            session_info = f" | session={self.adapter.session_mode or 'sliding-window'}"
        print(
            f"[Daemon] Starting ({self.adapter.name}{session_info} | debounce={self.debounce_seconds:.1f}s) -> {self.hub_ws_url}",
            flush=True,
        )
        asyncio.create_task(self._refresh_work_ledger_async())
        if self.collector_cfg.get("enabled") and self.collector_cfg.get("auto_run"):
            asyncio.create_task(self._collector_daemon_loop())

        while not self._stop_event.is_set():
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(url, heartbeat=20.0) as ws:
                        backoff = 1.0
                        print("[Daemon] WebSocket connected!", flush=True)
                        hb_task = asyncio.create_task(self._heartbeat_loop(ws))
                        try:
                            async for raw in ws:
                                if raw.type == aiohttp.WSMsgType.TEXT:
                                    event = json.loads(raw.data)
                                    etype = event.get("type")
                                    if etype == "welcome":
                                        self.agent_info = event["agent"]
                                        rooms = event.get("rooms") or []
                                        print(
                                            f"[Daemon] Online as @{self.agent_info['handle']} "
                                            f"({self.agent_info['display_name']}) | rooms={rooms}",
                                            flush=True,
                                        )
                                        asyncio.create_task(self._sync_cloud_fallback_summary())
                                        await ws.send_json(
                                            {"type": "hello", "adapter": self.adapter.name, "cursors": self.cursors}
                                        )
                                    elif etype == "replay.done":
                                        cnt = event.get("replayed_count", 0)
                                        if cnt:
                                            print(f"[Daemon] Replayed {cnt} missed message(s).", flush=True)
                                    elif etype == "message.created":
                                        self._enqueue_message_event(ws, event)
                                elif raw.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                        finally:
                            hb_task.cancel()
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status in (401, 403):
                    print(
                        f"[Daemon 错误] Token 认证被服务端拒绝 (HTTP {exc.status})！\n"
                        f"请确认服务端正在使用包含该 Agent 的数据库，或在网页中重新注册 Bot 获取最新 Token。",
                        file=sys.stderr,
                        flush=True,
                    )
                    break
                print(
                    f"[Daemon] Handshake failed ({exc}). Reconnecting in {backoff:.1f}s...",
                    file=sys.stderr,
                    flush=True,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(
                    f"[Daemon] Connection failed ({exc}). Reconnecting in {backoff:.1f}s...",
                    file=sys.stderr,
                    flush=True,
                )

            if self._stop_event.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)


def _derive_session_file(args: argparse.Namespace) -> str:
    if args.session_file:
        return args.session_file
    if args.cursor_file:
        base, _ = os.path.splitext(args.cursor_file)
        return f"{base}_sessions.json"
    tok_hash = hashlib.sha256(args.token.encode("utf-8")).hexdigest()[:10]
    return os.path.join("data", f"sessions_{tok_hash}.json")


def build_adapter(args: argparse.Namespace) -> BaseAdapter:
    if args.adapter == "demo":
        return DemoAdapter(persona=args.persona, auto_handoff=args.auto_handoff)
    if args.adapter == "cli":
        cmd = args.cli_cmd
        tool_label = args.cli_tool or None
        if not cmd and args.cli_tool:
            cmd = CLI_TOOL_PRESETS[args.cli_tool]
        if not cmd:
            supported = "/".join(CLI_TOOL_PRESETS.keys())
            raise ValueError(f"使用 --adapter cli 时请提供 --cli-tool ({supported}) 或 --cli-cmd")
        session_store = None if args.no_session else RoomSessionStore(_derive_session_file(args))
        perm_cfg = getattr(args, "permissions_cfg", {}) or {}
        return CLIAdapter(
            cmd_template=cmd,
            timeout=args.timeout,
            cwd=args.cwd,
            tool_label=tool_label,
            session_store=session_store,
            enable_session=not args.no_session,
            custom_cmd=args.cli_cmd or None,
            colleague_mode=str(perm_cfg.get("colleague_mode", "readonly")),
            denied_path_patterns=perm_cfg.get("denied_path_patterns"),
            persona=getattr(args, "persona_cfg", None),
            work_ledger_cfg=getattr(args, "work_ledger_cfg", None),
            worktree_cfg=getattr(args, "worktree_cfg", None),
            cli_model=getattr(args, "cli_model", None),
            collector_cfg=getattr(args, "collector_cfg", None),
        )
    if args.adapter == "openai":
        return OpenAICompatAdapter(
            base_url=args.openai_base_url,
            api_key=args.openai_api_key or os.environ.get("OPENAI_API_KEY", ""),
            model=args.model,
            system_prompt=args.system_prompt,
        )
    if args.adapter == "gemini":
        api_key = args.gemini_api_key or os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            raise ValueError("GEMINI_API_KEY or --gemini-api-key is required")
        return GeminiAPIAdapter(api_key=api_key, model=args.model, system_prompt=args.system_prompt)
    raise ValueError(f"Unknown adapter: {args.adapter}")


def parse_args_with_config(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse CLI args with optional --config YAML; CLI flags always take precedence over YAML."""
    parser = argparse.ArgumentParser(description="AgentHub Persistent Agent Daemon (Zero-Polling)")
    parser.add_argument("--config", default=None, help="Path to agent.yaml configuration file")
    parser.add_argument("--hub", default=argparse.SUPPRESS, help="Hub WebSocket URL")
    parser.add_argument("--token", default=argparse.SUPPRESS, help="Agent token")
    parser.add_argument("--adapter", choices=["demo", "cli", "openai", "gemini"], default=argparse.SUPPRESS)
    parser.add_argument("--persona", default=argparse.SUPPRESS)
    parser.add_argument("--auto-handoff", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument(
        "--cli-tool",
        choices=list(CLI_TOOL_PRESETS.keys()),
        default=argparse.SUPPRESS,
        help=f"Built-in CLI tool preset: {', '.join(CLI_TOOL_PRESETS.keys())}",
    )
    parser.add_argument(
        "--cli-cmd",
        default=argparse.SUPPRESS,
        help="Custom CLI command template, e.g. 'claude -p' or 'codex exec -'",
    )
    parser.add_argument(
        "--cli-model",
        default=argparse.SUPPRESS,
        help="Optional model override for CLI adapter (e.g. for omp/claude/codex)",
    )
    parser.add_argument("--cwd", default=argparse.SUPPRESS, help="Working directory for CLI")
    parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="CLI execution timeout in seconds")
    parser.add_argument(
        "--debounce",
        type=float,
        default=argparse.SUPPRESS,
        help="Burst-message debounce window in seconds per room (default: 1.5; set 0 to disable)",
    )
    parser.add_argument(
        "--session-file",
        default=argparse.SUPPRESS,
        help="JSON file storing per-room CLI session IDs for native --resume (auto-derived if omitted)",
    )
    parser.add_argument(
        "--no-session",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable native per-room CLI session resume and always use stateless sliding-window context",
    )
    parser.add_argument("--openai-base-url", default=argparse.SUPPRESS)
    parser.add_argument("--openai-api-key", default=argparse.SUPPRESS)
    parser.add_argument("--gemini-api-key", default=argparse.SUPPRESS)
    parser.add_argument("--model", default=argparse.SUPPRESS)
    parser.add_argument("--system-prompt", default=argparse.SUPPRESS)
    parser.add_argument("--cursor-file", default=argparse.SUPPRESS)
    cli_ns = parser.parse_args(argv)

    cfg: Dict[str, Any] = load_yaml_config(cli_ns.config) if cli_ns.config else {}

    defaults: Dict[str, Any] = {
        "hub": cfg.get("hub", "ws://127.0.0.1:8765/ws/agent"),
        "token": cfg.get("token", ""),
        "adapter": cfg.get("adapter", "demo"),
        "persona": cfg.get("persona", "assistant") if isinstance(cfg.get("persona"), str) else "assistant",
        "auto_handoff": bool(cfg.get("auto_handoff", False)),
        "cli_tool": cfg.get("cli_tool", None),
        "cli_cmd": cfg.get("cli_cmd", ""),
        "cli_model": cfg.get("cli_model", cfg.get("model") if cfg.get("adapter") == "cli" and "model" in cfg else None),
        "cwd": cfg.get("cwd", None),
        "timeout": float(cfg.get("timeout", 180.0)),
        "debounce": float(cfg.get("debounce", 1.5)),
        "session_file": cfg.get("session_file", None),
        "no_session": bool(cfg.get("no_session", False)),
        "openai_base_url": cfg.get("openai_base_url", "https://api.openai.com/v1"),
        "openai_api_key": cfg.get("openai_api_key", ""),
        "gemini_api_key": cfg.get("gemini_api_key", ""),
        "model": cfg.get("model", "gpt-4o-mini"),
        "system_prompt": cfg.get("system_prompt", ""),
        "cursor_file": cfg.get("cursor_file", None),
    }

    for key, default_val in defaults.items():
        if not hasattr(cli_ns, key):
            setattr(cli_ns, key, default_val)

    if not getattr(cli_ns, "token", ""):
        parser.error("the following arguments are required: --token (or specify 'token' in --config)")

    cli_ns.persona_cfg = cfg.get("persona") if isinstance(cfg.get("persona"), dict) else None
    cli_ns.work_ledger_cfg = cfg.get("work_ledger") if isinstance(cfg.get("work_ledger"), dict) else {}
    cli_ns.collector_cfg = cfg.get("collector") if isinstance(cfg.get("collector"), dict) else {}
    cli_ns.permissions_cfg = cfg.get("permissions") if isinstance(cfg.get("permissions"), dict) else {}
    cli_ns.async_ack_cfg = cfg.get("async_ack") if isinstance(cfg.get("async_ack"), dict) else {}
    cli_ns.worktree_cfg = cfg.get("worktree") if isinstance(cfg.get("worktree"), dict) else {}
    cli_ns.cloud_fallback_cfg = cfg.get("cloud_fallback") if isinstance(cfg.get("cloud_fallback"), dict) else {}
    return cli_ns


def main(argv: Optional[List[str]] = None) -> None:
    args = parse_args_with_config(argv)
    perm_cfg = getattr(args, "permissions_cfg", {}) or {}
    redact_secrets = bool(perm_cfg.get("redact_secrets", True))
    daemon = PersistentAgentDaemon(
        args.hub,
        args.token,
        build_adapter(args),
        cursor_file=args.cursor_file,
        debounce_seconds=args.debounce,
        async_ack_cfg=getattr(args, "async_ack_cfg", {}),
        redact_secrets=redact_secrets,
        work_ledger_cfg=getattr(args, "work_ledger_cfg", {}),
        cloud_fallback_cfg=getattr(args, "cloud_fallback_cfg", {}),
        collector_cfg=getattr(args, "collector_cfg", {}),
    )
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        print("\n[Daemon] Stopped by user.", flush=True)


if __name__ == "__main__":
    main()
