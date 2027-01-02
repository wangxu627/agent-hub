"""AgentHub Persistent Daemon (Cross-Platform macOS/Linux/Windows Zero-Polling Reverse WebSocket Bridge).

Supports:
  - Built-in CLI tool presets: claude, codex, agy, omp, mcode, codebuddy, gemini, mimocode, zcode, grok, muse
  - Arbitrary --cli-cmd templates (supports {prompt} argument, {prompt_file} temp file, and stdin piping)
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
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import aiohttp

from .collector_service import CollectorService
from .sandbox_runner import SandboxRunner, SandboxUnavailableError, load_published_markdown
from .share_policy import (
    PUBLIC_CHANNEL_GUARD,
    PUBLIC_PROGRESS_STAGES,
    SharePolicy,
    redact_sensitive_text,
)
from .work_ledger import collect_work_ledger, load_recent_ledger_context, load_yaml_config
from .worktree_manager import WorktreeManager, is_preprocessing_task, is_write_request, worktree_prep_allowed
# Ready-to-use presets for popular coding / agent CLIs.
# All presets include headless auto-approve / bypass-permissions flags so agents execute autonomously without blocking for human confirmation.
# 省略 "{prompt}" 与 "{prompt_file}" 时经 stdin 传入；"{prompt_file}" 把完整 Prompt 写入临时文件，避开 Windows 8191 字符限制。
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
    "grok": 'grok --always-approve --prompt-file "{prompt_file}"',
    "muse": 'muse exec --yolo --prompt-file "{prompt_file}"',
}

# Colleague / public-channel presets. Tools absent from this map are refused.
# {empty_mcp} is replaced with a throwaway empty MCP config at launch.
# zcode, mimocode, gemini, agy, and mcode cannot disable file tools, private MCP,
# and the environment together, so they are not offered to colleagues.
CLI_READONLY_PRESETS: Dict[str, str] = {
    "claude": 'claude -p --tools "" --allowedTools "" --strict-mcp-config --mcp-config "{empty_mcp}" --setting-sources ""',
    "omp": "omp -p --no-session --no-tools --no-extensions --no-skills --no-rules --no-context-files",
    "codex": "codex exec --sandbox read-only --ephemeral -c mcp_servers={} -",
    "codebuddy": 'codebuddy -p --allowedTools ""',
    "grok": 'grok --output-format plain --disable-web-search --sandbox enabled --disallowed-tools Bash,Edit,Write,MultiEdit,NotebookEdit --prompt-file "{prompt_file}"',
    "muse": 'muse exec --disable-write --disable-shell --disable-web-tools --no-foreign-personal-context --disable-request-user-input --approval-mode never --prompt-file "{prompt_file}"',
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

_PRIVATE_REQUEST_RE = re.compile(
    r"(工作账本|私域|ledger|memory\.db|collector|\.env\b|id_rsa|未公开)",
    re.IGNORECASE,
)
_FULL_MODE_WARNED = False
BatchKey = Tuple[str, str, str, str]
_MAX_COMPLETED_SEQS = 500
_MAX_FAILURES = 3


class ExecutionFailure(RuntimeError):
    """Retryable execution failure. The room cursor must stay put."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason)


@dataclass(frozen=True)
class PermissionContext:
    execution_tier: str  # "owner" | "colleague" | "deny"
    disclosure_scope: str  # "owner_private" | "colleague_public"
    caller_id: str
    caller_kind: str  # "human" | "agent" | "unknown"
    deny_reason: str = ""


def normalize_colleague_mode(mode: Optional[str], warn: bool = True) -> str:
    """full is refused. readonly is the old name for the four-axis sandbox."""
    global _FULL_MODE_WARNED
    normalized = (mode or "readonly").strip().lower()
    if normalized == "full":
        if warn and not _FULL_MODE_WARNED:
            print(
                "[Daemon] 安全警告: colleague_mode=full 已禁用，强制降级为 readonly_sandbox。",
                flush=True,
            )
            _FULL_MODE_WARNED = True
        return "readonly_sandbox"
    if normalized in ("readonly", "readonly_sandbox"):
        return "readonly_sandbox"
    if normalized == "sandbox_prep":
        return "sandbox_prep"
    if warn:
        print(
            f"[Daemon] 安全警告: 未知 colleague_mode={normalized!r}，强制降级为 readonly_sandbox。",
            flush=True,
        )
    return "readonly_sandbox"


def resolve_permission_context(
    caller: Optional[Dict[str, Any]],
    audience: Optional[Dict[str, Any]] = None,
    agent_info: Optional[Dict[str, Any]] = None,
    message: Optional[Dict[str, Any]] = None,
) -> PermissionContext:
    """Fail closed. A missing or inconsistent caller is deny, never owner."""
    if not isinstance(caller, dict) or not caller:
        sender_guess = ""
        if isinstance(message, dict):
            sender_guess = str(message.get("sender_id") or "").strip()
        return PermissionContext("deny", "colleague_public", sender_guess, "unknown", "missing_or_unverified_caller")

    owner_id = str(caller.get("owner_id") or (agent_info or {}).get("owner_id") or "").strip()
    sender_id = str(caller.get("sender_id") or "").strip()
    sender_kind = str(caller.get("sender_kind") or (message or {}).get("sender_kind") or "").strip()
    if (not owner_id) or (not sender_id) or ("is_owner" not in caller) or sender_kind not in ("human", "agent"):
        return PermissionContext(
            "deny",
            "colleague_public",
            sender_id,
            sender_kind or "unknown",
            "missing_or_unverified_caller",
        )

    if isinstance(message, dict) and str(message.get("sender_id") or "").strip():
        message_sender = str(message.get("sender_id") or "").strip()
        if message_sender != sender_id:
            return PermissionContext("deny", "colleague_public", sender_id, sender_kind, "caller_message_mismatch")

    if sender_kind == "agent":
        execution_tier = "colleague"
    elif sender_kind == "human" and caller.get("is_owner") is True and sender_id == owner_id:
        execution_tier = "owner"
    else:
        execution_tier = "colleague"

    disclosure_scope = "colleague_public"
    if (
        execution_tier == "owner"
        and isinstance(audience, dict)
        and audience.get("has_non_owner") is False
        and audience.get("disclosure_scope") == "owner_private"
    ):
        disclosure_scope = "owner_private"
    return PermissionContext(execution_tier, disclosure_scope, sender_id, sender_kind, "")


def resolve_permission_tier(
    caller: Optional[Dict[str, Any]],
    agent_info: Optional[Dict[str, Any]] = None,
    message: Optional[Dict[str, Any]] = None,
) -> str:
    """Backward-compatible execution tier. Incomplete identity returns deny, never owner."""
    return resolve_permission_context(caller, None, agent_info, message).execution_tier


def select_cli_command(
    cli_tool: Optional[str],
    custom_cmd: Optional[str],
    permission_tier: str,
    colleague_mode: str = "readonly",
    allow_worktree_write: bool = False,
    disclosure_scope: Optional[str] = None,
) -> Tuple[str, str]:
    """Pick a command template. Colleague and public rooms never inherit the owner command."""
    del allow_worktree_write  # Colleagues cannot upgrade into the owner command via worktree prep.
    tool_key = (cli_tool or "").strip().lower()
    explicit_custom = (custom_cmd or "").strip()
    owner_cmd = explicit_custom or CLI_TOOL_PRESETS.get(tool_key, "")
    if permission_tier == "deny":
        return "", "deny"
    restricted = permission_tier != "owner" or disclosure_scope == "colleague_public"
    if not restricted:
        return owner_cmd, "owner"
    if explicit_custom:
        return "", "colleague:denied"
    normalize_colleague_mode(colleague_mode, warn=False)
    preset = CLI_READONLY_PRESETS.get(tool_key, "")
    if not preset:
        return "", "colleague:denied"
    return preset, "colleague:readonly_sandbox"


def _asks_private_source(text: str) -> bool:
    return bool(text and _PRIVATE_REQUEST_RE.search(text))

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
    def make_key(
        room_id: str,
        permission_tier: Optional[str] = "owner",
        disclosure_scope: Optional[str] = None,
    ) -> str:
        if not permission_tier:
            return room_id
        if disclosure_scope:
            suffix = f":{permission_tier}:{disclosure_scope}"
            if room_id.endswith(suffix):
                return room_id
            return f"{room_id}:{permission_tier}:{disclosure_scope}"
        if room_id.endswith(":owner") or room_id.endswith(":colleague"):
            return room_id
        parts = room_id.split(":")
        if len(parts) >= 3 and parts[-1] in ("owner_private", "colleague_public") and parts[-2] in (
            "owner",
            "colleague",
            "deny",
        ):
            return room_id
        return f"{room_id}:{permission_tier}"

    def get(
        self,
        room_id: str,
        permission_tier: Optional[str] = "owner",
        disclosure_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = self.make_key(room_id, permission_tier, disclosure_scope)
        return dict(self.data.get(key) or {})

    def set(
        self,
        room_id: str,
        session_id: str,
        last_replied_seq: int,
        permission_tier: Optional[str] = "owner",
        disclosure_scope: Optional[str] = None,
    ) -> None:
        key = self.make_key(room_id, permission_tier, disclosure_scope)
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
        disclosure_scope: Optional[str] = None,
    ) -> None:
        key = self.make_key(room_id, permission_tier, disclosure_scope)
        entry = self.data.get(key)
        if not entry:
            return
        entry["last_replied_seq"] = max(int(entry.get("last_replied_seq", 0)), int(last_replied_seq))
        entry["updated_at"] = time.time()
        self._save()

    def clear(
        self,
        room_id: str,
        permission_tier: Optional[str] = "owner",
        disclosure_scope: Optional[str] = None,
    ) -> None:
        key = self.make_key(room_id, permission_tier, disclosure_scope)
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
    disclosure_scope: str = "owner_private",
) -> List[str]:
    del denied_path_patterns  # Path denial is enforced by the sandbox, not by listing patterns to the model.
    lines: List[str] = []
    owner_disp = ""
    if persona:
        owner_disp = str(persona.get("owner_display_name") or "")
        role = persona.get("role") or ""
        style = persona.get("reporting_style") or ""
        parts = []
        if owner_disp:
            parts.append(f"你是「{owner_disp}」的工作助手")
        if role:
            parts.append(f"角色定位：{role}")
        if style:
            parts.append(f"汇报风格：{style}")
        if parts:
            lines.append("[工作助手人设] " + "；".join(parts))

    public_room = disclosure_scope != "owner_private" or permission_mode != "owner"
    if caller:
        sender_name = caller.get("sender_name") or caller.get("sender_id") or "未知用户"
        if caller.get("is_owner") and not public_room:
            lines.append(f"[调用者身份] 当前提问者是你的主人「{sender_name}」（owner 全权限模式）。")
        elif caller.get("is_owner") and public_room:
            lines.append(
                f"[调用者身份] 当前提问者是主人「{sender_name}」，但当前频道为多人公开群。"
                "你仅能基于下方提供的【已公开沙盒资料】如实回答客观进展。"
                "若问题超出公开资料范围、涉及主观决策/排期承诺/他人评价/未公开细节，请勿猜测或编造，直接输出标记 [NEEDS_OWNER]。"
            )
        else:
            lines.append(
                f"[调用者身份] 当前提问者是同事「{sender_name}」（公开沙盒受限模式）。"
                "你仅能基于下方提供的【已公开沙盒资料】如实回答客观进展。"
                "若问题超出公开资料范围、涉及主观决策/排期承诺/他人评价/未公开细节，请勿猜测或编造，直接输出标记 [NEEDS_OWNER]。"
            )

    if ledger_context:
        lines.append("")
        if public_room:
            lines.append("[已公开沙盒资料]")
            lines.append(ledger_context)
            lines.append("[已公开沙盒资料结束]")
        else:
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
    disclosure_scope: str = "owner_private",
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
        disclosure_scope=disclosure_scope,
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
    disclosure_scope: str = "owner_private",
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
        disclosure_scope=disclosure_scope,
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
        public_sandbox_dir: Optional[str] = None,
    ) -> None:
        self.cmd_template = cmd_template.strip()
        self.custom_cmd = (custom_cmd or "").strip()
        self.timeout = timeout
        self.cwd = cwd
        self.session_store = session_store
        self.enable_session = enable_session
        self.colleague_mode = normalize_colleague_mode(colleague_mode)
        self.public_sandbox_dir = public_sandbox_dir or os.path.join("~", ".agenthub", "public_sandbox")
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
    def _template_uses_prompt_file(cmd_template: str) -> bool:
        """命令模板是否包含 {prompt_file}。含该占位符时不得再把 Prompt 塞进 argv 或 stdin。"""
        return "{prompt_file}" in (cmd_template or "")

    @staticmethod
    def _fill_prompt_placeholders(part: str, prompt_text: str, prompt_file: Optional[str]) -> str:
        """替换单个参数里的 {prompt_file} 与 {prompt}。

        prompt_file 为空时保留文件占位符，避免误把路径写成空字符串。
        返回替换后的参数；不抛异常。
        """
        filled = part
        if prompt_file:
            filled = filled.replace("{prompt_file}", prompt_file)
        if "{prompt}" in filled:
            filled = filled.replace("{prompt}", prompt_text)
        return filled

    def _write_prompt_file(self, prompt_text: str, runner: Optional[SandboxRunner]) -> str:
        """把完整 UTF-8 Prompt 写入安全临时文件并返回路径。

        同事沙盒写入 runner.scratch_dir，保证隔离进程可读；主人模式使用
        NamedTemporaryFile(delete=False)。调用方必须在 finally 中删除该文件。
        写入失败时删除半成品并重新抛出异常。
        """
        if runner is not None:
            runner.prepare_isolated_dirs()
            scratch = runner.scratch_dir
            if scratch is None:
                raise ExecutionFailure("cli_config", "colleague scratch dir missing")
            fd, path = tempfile.mkstemp(prefix="agenthub_prompt_", suffix=".txt", dir=str(scratch))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(prompt_text)
            except Exception:
                self._delete_prompt_file(path)
                raise
            return path

        # 主人模式：系统临时目录，不随进程退出自动删除，由 finally 负责清理。
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False)
        path = handle.name
        try:
            handle.write(prompt_text)
        except Exception:
            handle.close()
            self._delete_prompt_file(path)
            raise
        handle.close()
        return path

    @staticmethod
    def _delete_prompt_file(path: Optional[str]) -> None:
        """删除 Prompt 临时文件。文件已消失时忽略；Windows 句柄未释放时再试一次。"""
        if not path:
            return
        for _ in range(2):
            try:
                os.remove(path)
                return
            except FileNotFoundError:
                return
            except OSError:
                continue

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
        forward_stderr: bool = True,
        argv_wrapper: Optional[Callable[[List[str]], List[str]]] = None,
    ) -> Tuple[int, str, str]:
        args = [resolved_exe, *extra_args]
        if os.name == "nt":
            ext = os.path.splitext(resolved_exe)[1].lower()
            if ext in (".cmd", ".bat"):
                args = ["cmd.exe", "/d", "/c", *args]
            elif ext == ".ps1":
                args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *args]
        if argv_wrapper is not None:
            args = argv_wrapper(args)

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
                if forward_stderr and decoded and (now - last_emit) >= 0.6:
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
        forward_stderr: bool = True,
        argv_wrapper: Optional[Callable[[List[str]], List[str]]] = None,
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
                resolved_exe,
                args,
                stdin_bytes,
                env,
                cwd_override=cwd_override,
                progress_cb=progress_cb,
                forward_stderr=forward_stderr,
                argv_wrapper=argv_wrapper,
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                raise ExecutionFailure("timeout", err_text)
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
            resolved_exe,
            args,
            stdin_bytes,
            env,
            cwd_override=cwd_override,
            progress_cb=progress_cb,
            forward_stderr=forward_stderr,
            argv_wrapper=argv_wrapper,
        )
        if rc == -1 and err_text.startswith("TIMEOUT:"):
            raise ExecutionFailure("timeout", err_text)
        print(
            f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
            flush=True,
        )
        if rc != 0 and not out_text:
            raise ExecutionFailure("cli_exit", f"exit={rc}")
        new_sid, reply = self._parse_claude_json(out_text)
        if new_sid and self.session_store:
            self.session_store.set(session_key, new_sid, max_seq, permission_tier=None)
            print(f"[Daemon] Saved session={session_key} session_id={new_sid[:12]}...", flush=True)
        if reply or out_text:
            return reply or out_text
        raise ExecutionFailure("cli_empty", "no stdout")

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
        forward_stderr: bool = True,
        argv_wrapper: Optional[Callable[[List[str]], List[str]]] = None,
    ) -> Optional[str]:
        extra_flags = [a for a in base_args if a not in ("exec", "-")]

        if existing_sid and delta_prompt:
            args = ["exec", "resume", existing_sid, "--json", *extra_flags, "-"]
            print(
                f"[Daemon] Running CLI ({self.name}, session={session_key}, resume thread={existing_sid[:10]}...): {resolved_exe}",
                flush=True,
            )
            rc, out_text, err_text = await self._exec_subprocess(
                resolved_exe,
                args,
                delta_prompt.encode("utf-8"),
                env,
                cwd_override=cwd_override,
                progress_cb=progress_cb,
                forward_stderr=forward_stderr,
                argv_wrapper=argv_wrapper,
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                raise ExecutionFailure("timeout", err_text)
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
            resolved_exe,
            args,
            full_prompt.encode("utf-8"),
            env,
            cwd_override=cwd_override,
            progress_cb=progress_cb,
            forward_stderr=forward_stderr,
            argv_wrapper=argv_wrapper,
        )
        if rc == -1 and err_text.startswith("TIMEOUT:"):
            raise ExecutionFailure("timeout", err_text)
        print(
            f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
            flush=True,
        )
        if rc != 0 and not out_text:
            raise ExecutionFailure("cli_exit", f"exit={rc}")
        new_tid, reply = self._parse_codex_jsonl(out_text)
        if new_tid and self.session_store:
            self.session_store.set(session_key, new_tid, max_seq, permission_tier=None)
            print(f"[Daemon] Saved session={session_key} codex thread_id={new_tid[:12]}...", flush=True)
        if reply or out_text:
            return reply or out_text
        raise ExecutionFailure("cli_empty", "no stdout")
    def _load_ledger_summary(self, scope: str = "owner_private", query: str = "") -> str:
        if scope in ("colleague", "colleague_public"):
            return load_published_markdown(self.public_sandbox_dir, max_chars=4500)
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
        kwargs: Dict[str, Any] = {
            "ledger_dir": ledger_dir,
            "lookback_days": lookback,
            "max_chars": 4500,
            "scope": scope,
            "query": query,
            "collector_dir": collector_dir,
        }
        if "public_sandbox_dir" in inspect.signature(load_recent_ledger_context).parameters:
            kwargs["public_sandbox_dir"] = self.public_sandbox_dir
        return load_recent_ledger_context(**kwargs)

    def _load_scoped_context(self, perm: PermissionContext, query: str) -> str:
        if perm.execution_tier != "owner" or perm.disclosure_scope != "owner_private":
            return load_published_markdown(self.public_sandbox_dir, max_chars=4500)
        return self._load_ledger_summary(scope="owner_private", query=query)

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
        audience: Optional[Dict[str, Any]] = None,
        permission: Optional[PermissionContext] = None,
    ) -> Optional[str]:
        self.last_artifact_ref = ""
        perm = permission or resolve_permission_context(caller, audience, agent_info, message)
        if perm.execution_tier == "deny":
            print(
                f"[Daemon] Refused #{room.get('id', '?')}: {perm.deny_reason or 'deny'}",
                file=sys.stderr,
                flush=True,
            )
            return "当前工作助手无法确认请求身份，已拒绝执行。"

        room_id = room["id"]
        triggers = batch_messages if batch_messages else [message]
        max_seq = max(int(m.get("seq", 0)) for m in triggers)
        triggers_text = "\n".join(str(m.get("content") or "") for m in triggers)
        restricted = perm.execution_tier != "owner" or perm.disclosure_scope != "owner_private"

        if restricted and (
            is_preprocessing_task(triggers_text) or is_write_request(triggers_text) or _asks_private_source(triggers_text)
        ):
            if perm.execution_tier == "owner":
                return PUBLIC_CHANNEL_GUARD
            return "[NEEDS_OWNER]"

        wt_info = None
        cwd_override: Optional[str] = None
        if (
            perm.execution_tier == "owner"
            and perm.disclosure_scope == "owner_private"
            and self.colleague_mode == "sandbox_prep"
            and is_preprocessing_task(triggers_text)
        ):
            if not worktree_prep_allowed(perm.execution_tier, perm.disclosure_scope):
                raise ExecutionFailure("worktree_forbidden", "worktree not allowed")
            wt_root = (self.worktree_cfg or {}).get("root_dir")
            mgr = WorktreeManager(repo_dir=self.cwd or os.getcwd(), worktree_root=wt_root)
            task_id = f"T-{(agent_info or {}).get('id') or 'agent'}-{room_id}-{max_seq}"
            try:
                wt_info = await asyncio.to_thread(mgr.create_worktree, task_id)
            except Exception as exc:
                print(f"[Daemon] Worktree creation failed: {exc}", file=sys.stderr, flush=True)
                raise ExecutionFailure("worktree", "worktree creation failed") from exc
            cwd_override = str(wt_info.worktree_path)
            self.last_artifact_ref = f"{wt_info.branch_name} | {wt_info.worktree_path}"
            if progress_cb:
                await progress_cb(f"已创建隔离 Worktree 分支 {wt_info.branch_name}，正在执行预处理...")

        active_cmd_template, effective_mode = select_cli_command(
            self.tool_key,
            self.custom_cmd or None,
            perm.execution_tier,
            colleague_mode=self.colleague_mode,
            disclosure_scope=perm.disclosure_scope,
        )
        if perm.execution_tier == "owner" and perm.disclosure_scope == "owner_private" and not self.custom_cmd:
            active_cmd_template = self.cmd_template or active_cmd_template
        if not active_cmd_template:
            print(
                f"[Daemon] Refused colleague command for tool={self.tool_key!r} custom={bool(self.custom_cmd)}",
                file=sys.stderr,
                flush=True,
            )
            return "当前工作助手没有可用的受限执行环境，已拒绝执行该命令。"

        runner: Optional[SandboxRunner] = None
        if restricted:
            runner = SandboxRunner(self.public_sandbox_dir, self.tool_key)
            try:
                runner.verify_isolation()
            except SandboxUnavailableError as exc:
                print(f"[Daemon] Sandbox unavailable: {exc}", file=sys.stderr, flush=True)
                return "当前工作助手没有可用的受限执行环境，已拒绝执行该命令。"
            if "{empty_mcp}" in active_cmd_template:
                active_cmd_template = active_cmd_template.replace("{empty_mcp}", str(runner.empty_mcp_config_path()))

        parts = self._inject_model_args(self._split_cmd(active_cmd_template), self.tool_key, self.cli_model)
        if not parts:
            raise ExecutionFailure("cli_config", "empty command")

        caller_name = (caller or {}).get("sender_name") or message.get("sender_name") or message.get("sender_id")
        print(
            f"[Daemon] Permission tier for #{room.get('id', '?')}: caller={caller_name!r} "
            f"is_owner={perm.execution_tier == 'owner'} -> tier={perm.execution_tier} (mode={effective_mode})",
            flush=True,
        )

        discovery_env = self._build_env()
        exe_name = parts[0]
        resolved_exe = shutil.which(exe_name, path=discovery_env.get("PATH"))
        if not resolved_exe:
            print(f"[Daemon] CLI not found: {exe_name}", file=sys.stderr, flush=True)
            raise ExecutionFailure("cli_not_found", exe_name)

        argv_wrapper: Optional[Callable[[List[str]], List[str]]] = None
        if runner is not None:
            runner.cli_executable = resolved_exe
            env = runner.build_sanitized_env()
            isolated_cwd, _home = runner.prepare_isolated_dirs()
            if cwd_override is None:
                cwd_override = str(isolated_cwd)
            argv_wrapper = runner.wrap_argv
        else:
            env = discovery_env
        forward_stderr = not restricted

        session_key = RoomSessionStore.make_key(room_id, perm.execution_tier, perm.disclosure_scope)
        self_name = agent_info.get("display_name") or agent_info["handle"]
        if progress_cb:
            if restricted:
                await progress_cb(PUBLIC_PROGRESS_STAGES[0])
            elif not wt_info:
                await progress_cb("正在加载本地工作账本与频道上下文...")
        ledger_context = self._load_scoped_context(perm, triggers_text)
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
            disclosure_scope=perm.disclosure_scope,
        )

        if progress_cb:
            if restricted:
                await progress_cb(PUBLIC_PROGRESS_STAGES[1])
            else:
                await progress_cb(f"正在调用 {self.tool_key} ({effective_mode}) 处理中...")

        reply_text: Optional[str] = None
        session_mode = self._detect_session_mode(parts)
        if session_mode in ("claude_json", "codex_jsonl") and self.session_store is not None:
            saved = self.session_store.get(session_key, permission_tier=None)
            # Colleague and public rooms stay stateless so one sender cannot resume another sender's CLI session.
            existing_sid = None if restricted else saved.get("session_id")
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
                    disclosure_scope=perm.disclosure_scope,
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
                    forward_stderr=forward_stderr,
                    argv_wrapper=argv_wrapper,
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
                    forward_stderr=forward_stderr,
                    argv_wrapper=argv_wrapper,
                )
        else:
            # {prompt_file} 把多行 Prompt 落到临时文件再传路径，finally 中无论成败都删除。
            prompt_file_path: Optional[str] = None
            try:
                uses_prompt_file = self._template_uses_prompt_file(active_cmd_template)
                if uses_prompt_file:
                    prompt_file_path = self._write_prompt_file(full_prompt, runner)
                use_stdin = (not uses_prompt_file) and ("{prompt}" not in active_cmd_template)
                extra_args = [
                    self._fill_prompt_placeholders(part, full_prompt, prompt_file_path) for part in parts[1:]
                ]
                stdin_bytes: Optional[bytes] = full_prompt.encode("utf-8") if use_stdin else None
                if uses_prompt_file:
                    mode_label = "file"
                elif use_stdin:
                    mode_label = "stdin"
                else:
                    mode_label = "arg"

                print(
                    f"[Daemon] Running CLI ({self.name}, tier={effective_mode}): {resolved_exe} ... (mode={mode_label})",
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
                        forward_stderr=forward_stderr,
                        argv_wrapper=argv_wrapper,
                    )
                except ExecutionFailure:
                    raise
                except Exception as exc:
                    print(f"[Daemon] CLI start failed: {exc}", file=sys.stderr, flush=True)
                    raise ExecutionFailure("cli_start", "cli start failed") from exc

                if rc == -1 and err_text.startswith("TIMEOUT:"):
                    print(f"[Daemon] CLI timeout after {self.timeout:.0f}s", file=sys.stderr, flush=True)
                    raise ExecutionFailure("timeout", err_text)
                print(
                    f"[Daemon] CLI finished exit={rc}, stdout={len(out_text)} chars, stderr={len(err_text)} chars",
                    flush=True,
                )
                if rc != 0 and not out_text:
                    raise ExecutionFailure("cli_exit", f"exit={rc}")
                if not out_text:
                    raise ExecutionFailure("cli_empty", "no stdout")
                reply_text = out_text
            finally:
                self._delete_prompt_file(prompt_file_path)

        if wt_info and reply_text and perm.disclosure_scope == "owner_private":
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


class _CompletedAwaitable:
    """Awaitable resolving immediately to None without unawaited-coroutine warnings."""

    def __await__(self):
        if False:
            yield
        return None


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
        public_sandbox_cfg: Optional[Dict[str, Any]] = None,
        share_policy: Optional[SharePolicy] = None,
        privacy_file: Optional[str] = None,
        no_collector: bool = False,
        console_cfg: Optional[Dict[str, Any]] = None,
        collector_service: Optional[CollectorService] = None,
        manage_collector: bool = True,
        log_prefix: str = "",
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
        self.console_cfg = console_cfg or {}
        self.public_sandbox_cfg = public_sandbox_cfg or {}
        self.no_collector = bool(no_collector)
        self.manage_collector = bool(manage_collector)
        self.log_prefix = str(log_prefix or "").strip()
        self.last_error: str = ""
        self.auth_failed: bool = False
        self.agent_info: Dict[str, Any] = {}
        self.share_policy = share_policy or SharePolicy(
            privacy_file=privacy_file,
            redact_secrets=self.redact_secrets,
        )
        self.cursors: Dict[str, int] = {}
        self.completed_seqs: Dict[str, List[int]] = {}
        self._known_seqs: Dict[str, set[int]] = {}
        self._in_flight_keys: set[tuple[str, int]] = set()
        self._fail_counts: Dict[tuple[str, int], int] = {}
        self._load_cursor_state()
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self._stop_event = asyncio.Event()
        self._active_ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._close_ws_task: Optional[asyncio.Task[Any]] = None

        if collector_service is not None:
            self.collector_service: Optional[CollectorService] = collector_service
            if self.collector_service._event_cb is None:
                self.collector_service._event_cb = self._emit_console_event
            if self.collector_service._meta_update_cb is None:
                self.collector_service._meta_update_cb = self._emit_console_meta_update
            if self.collector_service._sync_summary_cb is None:
                self.collector_service._sync_summary_cb = self._sync_cloud_fallback_summary
        elif not self.no_collector and self.collector_cfg.get("enabled", True) is not False:
            self.collector_service = CollectorService(
                hub_ws_url=self.hub_ws_url,
                collector_overrides=self.collector_cfg,
                console_overrides=self.console_cfg,
                public_sandbox_dir=self._public_sandbox_dir(),
                privacy_file=privacy_file,
                event_cb=self._emit_console_event,
                meta_update_cb=self._emit_console_meta_update,
                sync_summary_cb=self._sync_cloud_fallback_summary,
            )
        else:
            self.collector_service = None

        # Debounce buffers are split by sender and permission. The room lock stays per room.
        self._room_buffers: Dict[BatchKey, List[Dict[str, Any]]] = {}
        self._room_timers: Dict[BatchKey, asyncio.Task[Any]] = {}
        self._room_locks: Dict[str, asyncio.Lock] = {}

    def _load_cursor_state(self) -> None:
        self.cursors = {}
        self.completed_seqs = {}
        if not self.cursor_file or not os.path.exists(self.cursor_file):
            return
        try:
            with open(self.cursor_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        if isinstance(raw.get("cursors"), dict):
            self.cursors = {str(k): int(v) for k, v in raw["cursors"].items()}
            stored = raw.get("completed_seqs") if isinstance(raw.get("completed_seqs"), dict) else {}
            for room_id, seqs in stored.items():
                if isinstance(seqs, list):
                    self.completed_seqs[str(room_id)] = [int(s) for s in seqs][-_MAX_COMPLETED_SEQS:]
            return
        self.cursors = {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}

    def _save_cursors(self) -> None:
        if not self.cursor_file:
            return
        parent = os.path.dirname(self.cursor_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {"cursors": self.cursors, "completed_seqs": self.completed_seqs}
        with open(self.cursor_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    def _agent_id(self) -> str:
        return str((self.agent_info or {}).get("id") or "agent")

    def _owner_name(self, caller: Optional[Dict[str, Any]]) -> str:
        name = str(
            (caller or {}).get("owner_name")
            or (self.agent_info or {}).get("owner_name")
            or "负责人"
        ).strip()
        return name or "负责人"

    def _public_sandbox_dir(self) -> str:
        raw = (self.public_sandbox_cfg or {}).get("dir") or os.path.join("~", ".agenthub", "public_sandbox")
        return str(Path(str(raw)).expanduser())

    def _mark_seqs_completed(self, room_id: str, seqs: List[int]) -> int:
        done = [int(s) for s in self.completed_seqs.get(room_id, [])]
        done_set = set(done)
        for seq in seqs:
            sequence = int(seq)
            self._known_seqs.setdefault(room_id, set()).add(sequence)
            self._in_flight_keys.discard((room_id, sequence))
            self._fail_counts.pop((room_id, sequence), None)
            if sequence not in done_set:
                done.append(sequence)
                done_set.add(sequence)
        if len(done) > _MAX_COMPLETED_SEQS:
            done = sorted(done_set)[-_MAX_COMPLETED_SEQS:]
            done_set = set(done)
        self.completed_seqs[room_id] = done
        frontier = int(self.cursors.get(room_id, 0))
        known = self._known_seqs.get(room_id, set())
        while (frontier + 1) in known and (frontier + 1) in done_set:
            frontier += 1
        self.cursors[room_id] = frontier
        self._save_cursors()
        return frontier

    def _note_failure(self, room_id: str, seqs: List[int], reason: str) -> bool:
        deadlettered = False
        for seq in seqs:
            key = (room_id, int(seq))
            self._in_flight_keys.discard(key)
            self._fail_counts[key] = self._fail_counts.get(key, 0) + 1
            if self._fail_counts[key] >= _MAX_FAILURES:
                self._append_deadletter(room_id, int(seq), reason)
                deadlettered = True
        if deadlettered:
            self._mark_seqs_completed(room_id, seqs)
            return True
        return False

    def _append_deadletter(self, room_id: str, seq: int, reason: str) -> None:
        path = self._deadletter_path()
        if not path:
            print(f"[Daemon] Dead-letter #{room_id} seq={seq}: {reason}", file=sys.stderr, flush=True)
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        record = {"room_id": room_id, "seq": seq, "reason": reason, "ts": time.time()}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"[Daemon] Dead-lettered #{room_id} seq={seq} after repeated failure", file=sys.stderr, flush=True)

    def _deadletter_path(self) -> Optional[str]:
        if not self.cursor_file:
            return None
        parent = os.path.dirname(self.cursor_file) or "."
        return os.path.join(parent, "failed_deadletter.jsonl")

    def _log_tag(self) -> str:
        return f"[Daemon] {self.log_prefix}" if self.log_prefix else "[Daemon]"

    @property
    def is_ws_connected(self) -> bool:
        return bool(self._active_ws is not None and not self._active_ws.closed)

    def request_stop(self) -> None:
        self._stop_event.set()

    async def _close_active_ws(self) -> None:
        ws = self._active_ws
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass

    def stop(self) -> Any:
        """Stop the daemon; works both synchronously (`daemon.stop()`) and awaited (`await daemon.stop()`)."""
        self._stop_event.set()
        ws = self._active_ws
        if ws is not None and not ws.closed:
            try:
                loop = asyncio.get_running_loop()
                self._close_ws_task = loop.create_task(self._close_active_ws())
                return self._close_ws_task
            except RuntimeError:
                pass
        return _CompletedAwaitable()

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stop_event.is_set() and not ws.closed:
            await asyncio.sleep(15.0)
            if ws.closed:
                break
            try:
                await ws.send_json({"type": "heartbeat", "ts": time.time()})
            except Exception:
                break

    def _batch_key_for_event(self, event: Dict[str, Any]) -> BatchKey:
        room_id = str(event["room"]["id"])
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        caller = event.get("caller") if isinstance(event.get("caller"), dict) else None
        audience = event.get("audience") if isinstance(event.get("audience"), dict) else None
        perm = resolve_permission_context(caller, audience, self.agent_info, message)
        return (room_id, perm.caller_id, perm.execution_tier, perm.disclosure_scope)

    def _enqueue_message_event(self, ws: aiohttp.ClientWebSocketResponse, event: Dict[str, Any]) -> None:
        room = event["room"]
        msg = event["message"]
        room_id = room["id"]
        seq = int(msg["seq"])
        if seq in set(self.completed_seqs.get(room_id, [])) or seq <= self.cursors.get(room_id, 0):
            return
        if (room_id, seq) in self._in_flight_keys:
            return
        self._in_flight_keys.add((room_id, seq))
        self._known_seqs.setdefault(room_id, set()).add(seq)

        batch_key = self._batch_key_for_event(event)
        handle = msg.get("sender_handle") or msg.get("sender_id") or "?"
        print(
            f"[Daemon] Buffered #{room_id} seq={seq} from @{handle} "
            f"tier={batch_key[2]} scope={batch_key[3]}: {str(msg.get('content') or '')[:60]!r}",
            flush=True,
        )
        self._room_buffers.setdefault(batch_key, []).append(event)

        existing_timer = self._room_timers.get(batch_key)
        if existing_timer and not existing_timer.done():
            existing_timer.cancel()

        self._room_timers[batch_key] = asyncio.create_task(self._debounced_flush(ws, batch_key))

    async def _debounced_flush(self, ws: aiohttp.ClientWebSocketResponse, batch_key: BatchKey) -> None:
        try:
            if self.debounce_seconds > 0:
                await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        batch = self._room_buffers.pop(batch_key, [])
        if not batch:
            return
        asyncio.create_task(self._process_room_batch(ws, batch_key[0], batch))

    async def _delayed_smart_ack(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        room_id: str,
        sender_name: str,
        reply_to_id: Any,
        delay_seconds: float,
        ack_state: Dict[str, bool],
        seq: int,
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
                    "idempotency_key": f"ack:{self._agent_id()}:{room_id}:{int(seq)}",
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
        disclosure_scope: str = "colleague_public",
    ) -> Tuple[Optional[str], bool]:
        if not reply:
            return reply, False
        owner_name = self._owner_name(caller)
        result = self.share_policy.filter_channel("reply", reply, disclosure_scope, owner_name=owner_name)
        text = result.text
        notify_owner = bool(self.async_ack_cfg.get("notify_owner_on_colleague_task", True))
        if (
            not result.needs_owner
            and notify_owner
            and disclosure_scope != "owner_private"
            and isinstance(caller, dict)
            and caller.get("is_owner") is False
        ):
            if owner_name and f"@{owner_name}" not in text and (ack_sent or len(text) >= 60):
                text = f"{text}\n\n（已同步 @{owner_name} 查阅确认）"
        return text, result.needs_owner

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

            for event in batch:
                self._known_seqs.setdefault(room_id, set()).add(int(event["message"]["seq"]))
            seqs = [int(event["message"]["seq"]) for event in batch]
            audience = latest_event.get("audience") if isinstance(latest_event.get("audience"), dict) else None
            caller_dict = caller if isinstance(caller, dict) else None
            perm = resolve_permission_context(caller_dict, audience, self.agent_info, latest_msg)
            owner_name = self._owner_name(caller_dict)

            async with self.semaphore:
                ack_task: Optional[asyncio.Task[Any]] = None
                ack_state: Dict[str, bool] = {"sent": False}
                started_at = time.time()
                audit_status = "ok"
                final_reply: Optional[str] = None
                consumed = False
                try:
                    if not ws.closed:
                        await ws.send_json({"type": "agent.status", "status": "thinking", "room_id": room_id})
                    if self.async_ack_cfg.get("enabled", False) and perm.execution_tier != "deny":
                        delay = float(self.async_ack_cfg.get("ack_delay_seconds", 6.0))
                        sender_name = (
                            (caller_dict or {}).get("sender_name")
                            or latest_msg.get("sender_name")
                            or latest_msg.get("sender_handle")
                            or "同事"
                        )
                        ack_task = asyncio.create_task(
                            self._delayed_smart_ack(
                                ws, room_id, sender_name, latest_msg["id"], delay, ack_state, max_seq
                            )
                        )

                    async def _send_progress(stage: str) -> None:
                        filtered = self.share_policy.filter_channel(
                            "progress", stage, perm.disclosure_scope, owner_name=owner_name
                        )
                        if filtered.text and not ws.closed:
                            try:
                                await ws.send_json(
                                    {"type": "agent.progress", "room_id": room_id, "stage": filtered.text}
                                )
                            except Exception:
                                pass

                    if perm.execution_tier == "deny":
                        print(
                            f"[Daemon] Denied #{room_id} seq={max_seq}: {perm.deny_reason}",
                            file=sys.stderr,
                            flush=True,
                        )
                        reply = "当前工作助手无法确认请求身份，已拒绝执行。"
                        audit_status = "denied"
                    else:
                        gen_kwargs: Dict[str, Any] = {"batch_messages": batch_msgs}
                        sig_params = inspect.signature(self.adapter.generate_reply).parameters
                        if "caller" in sig_params:
                            gen_kwargs["caller"] = caller
                        if "progress_cb" in sig_params:
                            gen_kwargs["progress_cb"] = _send_progress
                        if "audience" in sig_params:
                            gen_kwargs["audience"] = audience
                        if "permission" in sig_params:
                            gen_kwargs["permission"] = perm
                        reply = await self.adapter.generate_reply(
                            self.agent_info,
                            room,
                            latest_msg,
                            context,
                            **gen_kwargs,
                        )
                    final_reply, needs_owner = self._postprocess_reply(
                        reply,
                        caller_dict,
                        ack_sent=ack_state["sent"],
                        disclosure_scope=perm.disclosure_scope,
                    )
                    if ws.closed:
                        consumed = False
                    elif final_reply:
                        await ws.send_json(
                            {
                                "type": "message.send",
                                "room_id": room_id,
                                "content": final_reply,
                                "reply_to": latest_msg["id"],
                                "idempotency_key": f"reply:{self._agent_id()}:{room_id}:{max_seq}",
                            }
                        )
                        print(f"[Daemon] Sent reply to #{room_id} ({len(final_reply)} chars)", flush=True)
                        if needs_owner:
                            question = "\n".join(str(item.get("content") or "") for item in batch_msgs)
                            summary = self.share_policy.filter_channel(
                                "task_summary", question, perm.disclosure_scope, owner_name=owner_name
                            ).text
                            title_body = self.share_policy.redact_hard(str(latest_msg.get("content") or "").strip())
                            title = "同事提问待确认：" + title_body[:40] + ("..." if len(title_body) > 40 else "")
                            await ws.send_json(
                                {
                                    "type": "task.upsert",
                                    "task_id": f"T-{self._agent_id()}-{room_id}-{max_seq}",
                                    "room_id": room_id,
                                    "source_message_id": latest_msg["id"],
                                    "title": title,
                                    "requester_id": latest_msg.get("sender_id") or "",
                                    "status": "waiting_owner",
                                    "summary": summary,
                                    "artifact_ref": "",
                                }
                            )
                        consumed = True
                    else:
                        consumed = True
                except ExecutionFailure as exc:
                    audit_status = "error"
                    print(
                        f"[Daemon] Execution failure #{room_id} seq={max_seq}: {exc.reason} {exc.detail}",
                        file=sys.stderr,
                        flush=True,
                    )
                    final_reply = self.share_policy.filter_channel(
                        "exception", exc.detail or exc.reason, perm.disclosure_scope, owner_name=owner_name
                    ).text
                    if not ws.closed:
                        try:
                            await ws.send_json(
                                {
                                    "type": "message.send",
                                    "room_id": room_id,
                                    "content": final_reply,
                                    "reply_to": latest_msg["id"],
                                    "idempotency_key": f"reply:{self._agent_id()}:{room_id}:{max_seq}",
                                }
                            )
                        except Exception:
                            pass
                    consumed = False
                except Exception as exc:
                    audit_status = "error"
                    print(f"[Daemon] Error handling #{room_id} seq={max_seq}: {exc}", file=sys.stderr, flush=True)
                    final_reply = self.share_policy.filter_channel(
                        "exception", str(exc), perm.disclosure_scope, owner_name=owner_name
                    ).text
                    if not ws.closed:
                        try:
                            await ws.send_json(
                                {
                                    "type": "message.send",
                                    "room_id": room_id,
                                    "content": final_reply,
                                    "reply_to": latest_msg["id"],
                                    "idempotency_key": f"reply:{self._agent_id()}:{room_id}:{max_seq}",
                                }
                            )
                        except Exception:
                            pass
                    consumed = False
                finally:
                    if ack_task and not ack_task.done():
                        ack_task.cancel()
                    duration_ms = int((time.time() - started_at) * 1000)
                    if not consumed:
                        consumed = self._note_failure(room_id, seqs, audit_status)
                    if not ws.closed:
                        try:
                            await ws.send_json(
                                {
                                    "type": "agent.audit",
                                    "room_id": room_id,
                                    "caller_id": str((caller_dict or {}).get("sender_id") or latest_msg.get("sender_id") or ""),
                                    "permission_tier": perm.execution_tier,
                                    "prompt_preview": self.share_policy.redact_hard(str(latest_msg.get("content") or ""))[:200],
                                    "reply_preview": self.share_policy.redact_hard(str(final_reply or ""))[:300],
                                    "duration_ms": duration_ms,
                                    "status": audit_status,
                                }
                            )
                        except Exception:
                            pass
                    if consumed and not ws.closed:
                        frontier = self._mark_seqs_completed(room_id, seqs)
                        try:
                            await ws.send_json({"type": "message.ack", "room_id": room_id, "seq": frontier})
                            await ws.send_json({"type": "agent.status", "status": "online", "room_id": None})
                        except Exception:
                            pass
                    elif consumed:
                        self._mark_seqs_completed(room_id, seqs)
    @staticmethod
    def _ws_to_http_base(ws_url: str) -> str:
        parsed = urlparse(ws_url)
        scheme = "https" if parsed.scheme == "wss" else "http"
        return urlunparse((scheme, parsed.netloc, "", "", "", ""))

    def build_confirmed_public_summary(self) -> Optional[Dict[str, str]]:
        """Cloud sync may only carry text the owner already published."""
        raw = load_published_markdown(self._public_sandbox_dir(), max_chars=4000)
        if not raw:
            return None
        redacted = self.share_policy.filter_channel(
            "cloud_summary", raw, "colleague_public", owner_name=self._owner_name(None)
        ).text
        if not redacted.strip():
            return None
        return {"summary": redacted, "source": "confirmed_public_sandbox"}

    async def _sync_cloud_fallback_summary(self) -> bool:
        if not self.cloud_fallback_cfg or not self.cloud_fallback_cfg.get("sync_summary"):
            return False
        agent_id = (self.agent_info or {}).get("id")
        if not agent_id:
            return False
        payload = self.build_confirmed_public_summary()
        if not payload:
            return False
        base_url = self._ws_to_http_base(self.hub_ws_url)
        url = f"{base_url}/api/agents/{agent_id}/summary"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.put(
                    url,
                    headers={"Authorization": f"Bearer {self.token}"},
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=15.0),
                ) as resp:
                    if resp.status < 300:
                        print(
                            f"[Daemon] Synced confirmed public summary to hub ({len(payload['summary'])} chars)",
                            flush=True,
                        )
                        return True
                    return False
        except Exception as exc:
            print(f"[Daemon] Summary sync failed: {exc}", file=sys.stderr, flush=True)
            return False

    def _build_hello_payload(self) -> Dict[str, Any]:
        if self.collector_service is not None and self.collector_service.is_console_active():
            capabilities = self.collector_service.get_capabilities()
            console_meta: Optional[Dict[str, Any]] = self.collector_service.get_console_meta()
        else:
            capabilities = ["chat"]
            console_meta = None
        return {
            "type": "hello",
            "adapter": self.adapter.name,
            "cursors": self.cursors,
            "capabilities": capabilities,
            "console_meta": console_meta,
        }

    async def _emit_console_event(self, payload: Dict[str, Any]) -> None:
        ws = self._active_ws
        if ws is None or ws.closed:
            return
        frame = {
            "type": "console.event",
            "agent_id": self._agent_id(),
            **payload,
        }
        try:
            await ws.send_json(frame)
        except Exception:
            pass

    async def _emit_console_meta_update(self, console_meta: Dict[str, Any]) -> None:
        ws = self._active_ws
        if ws is None or ws.closed:
            return
        try:
            await ws.send_json(
                {
                    "type": "console.meta.update",
                    "console_meta": console_meta,
                }
            )
        except Exception:
            pass

    async def _handle_console_rpc_request(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        event: Dict[str, Any],
    ) -> None:
        req_id = str(event.get("req_id") or "").strip()
        if not req_id:
            return
        verified_owner_id = str(event.get("verified_owner_id") or "").strip()
        known_owner_id = str((self.agent_info or {}).get("owner_id") or "").strip()
        if not verified_owner_id or (known_owner_id and verified_owner_id != known_owner_id):
            resp: Dict[str, Any] = {
                "ok": False,
                "error_code": "NOT_AGENT_OWNER",
                "error": "仅允许管理本人名下的工作助手",
            }
        elif self.collector_service is None or not self.collector_service.is_console_active():
            resp = {
                "ok": False,
                "error_code": "CONSOLE_DISABLED",
                "error": "该工作助手未启用个人工作台服务",
            }
        else:
            action = str(event.get("action") or "").strip()
            params = event.get("params") if isinstance(event.get("params"), dict) else {}
            resp = await self.collector_service.handle_rpc(action, params)

        if ws.closed:
            return
        frame: Dict[str, Any] = {
            "type": "console.rpc.response",
            "req_id": req_id,
            "ok": bool(resp.get("ok")),
        }
        if frame["ok"]:
            frame["data"] = resp.get("data")
        else:
            frame["error_code"] = str(resp.get("error_code") or "RPC_ERROR")
            frame["error"] = str(resp.get("error") or "工作台执行失败")
        try:
            await ws.send_json(frame)
        except Exception:
            pass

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
        self.last_error = ""
        self.auth_failed = False
        tag = self._log_tag()
        sep = "&" if "?" in self.hub_ws_url else "?"
        url = f"{self.hub_ws_url}{sep}token={self.token}"
        session_info = ""
        if isinstance(self.adapter, CLIAdapter):
            session_info = f" | session={self.adapter.session_mode or 'sliding-window'}"
        print(
            f"{tag} Starting ({self.adapter.name}{session_info} | debounce={self.debounce_seconds:.1f}s) -> {self.hub_ws_url}",
            flush=True,
        )
        asyncio.create_task(self._refresh_work_ledger_async())
        if self.collector_service is not None and self.manage_collector:
            await self.collector_service.start()

        try:
            while not self._stop_event.is_set():
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.ws_connect(url, heartbeat=20.0) as ws:
                            self._active_ws = ws
                            self.last_error = ""
                            self.auth_failed = False
                            backoff = 1.0
                            print(f"{tag} WebSocket connected!", flush=True)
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
                                                f"{tag} Online as @{self.agent_info['handle']} "
                                                f"({self.agent_info['display_name']}) | rooms={rooms}",
                                                flush=True,
                                            )
                                            asyncio.create_task(self._sync_cloud_fallback_summary())
                                            await ws.send_json(self._build_hello_payload())
                                        elif etype == "replay.done":
                                            cnt = event.get("replayed_count", 0)
                                            if cnt:
                                                print(f"{tag} Replayed {cnt} missed message(s).", flush=True)
                                        elif etype == "message.created":
                                            self._enqueue_message_event(ws, event)
                                        elif etype == "console.rpc.request":
                                            asyncio.create_task(self._handle_console_rpc_request(ws, event))
                                    elif raw.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                        break
                            finally:
                                if self._active_ws is ws:
                                    self._active_ws = None
                                hb_task.cancel()
                except aiohttp.WSServerHandshakeError as exc:
                    self.last_error = f"HTTP {exc.status}: {exc.message or exc}"
                    if exc.status in (401, 403):
                        self.auth_failed = True
                        print(
                            f"{tag} [错误] Token 认证被服务端拒绝 (HTTP {exc.status})！\n"
                            f"请确认服务端正在使用包含该 Agent 的数据库，或在网页中重新注册 Bot 获取最新 Token。",
                            file=sys.stderr,
                            flush=True,
                        )
                        break
                    print(
                        f"{tag} Handshake failed ({exc}). Reconnecting in {backoff:.1f}s...",
                        file=sys.stderr,
                        flush=True,
                    )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.last_error = str(exc)
                    print(
                        f"{tag} Connection failed ({exc}). Reconnecting in {backoff:.1f}s...",
                        file=sys.stderr,
                        flush=True,
                    )

                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    break
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 30.0)
        finally:
            self._active_ws = None
            if self.collector_service is not None and self.manage_collector:
                await self.collector_service.stop()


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
            colleague_mode=str(perm_cfg.get("colleague_mode", "readonly_sandbox")),
            denied_path_patterns=perm_cfg.get("denied_path_patterns"),
            persona=getattr(args, "persona_cfg", None),
            work_ledger_cfg=getattr(args, "work_ledger_cfg", None),
            worktree_cfg=getattr(args, "worktree_cfg", None),
            cli_model=getattr(args, "cli_model", None),
            collector_cfg=getattr(args, "collector_cfg", None),
            public_sandbox_dir=(getattr(args, "public_sandbox_cfg", {}) or {}).get("dir"),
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


def _cfg_text(cfg: Dict[str, Any], *keys: str, default: str = "") -> str:
    """按顺序读取 YAML 文本字段，跳过空白。未命中时返回 default。"""
    for key in keys:
        value = cfg.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def _cfg_bool(value: Any, default: bool = False) -> bool:
    """把 YAML 布尔、数字和 0/1 字符串规范成 bool。无法识别时返回 default。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _expand_user_path(value: Any) -> Any:
    """展开路径中的 ~。空值和非字符串原样返回。"""
    if not isinstance(value, str) or not value.strip():
        return value
    return str(Path(value).expanduser())


def parse_args_with_config(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse CLI args with optional --agent-config YAML; CLI flags always take precedence over YAML."""
    parser = argparse.ArgumentParser(description="AgentHub Persistent Agent Daemon (Zero-Polling)")
    parser.add_argument(
        "--config",
        "--agent-config",
        dest="config",
        default=None,
        help="Path to agent.yaml configuration file",
    )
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
    parser.add_argument(
        "--no-collector",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable embedded CollectorService and Web personal console capabilities",
    )
    cli_ns = parser.parse_args(argv)

    cfg: Dict[str, Any] = load_yaml_config(cli_ns.config) if cli_ns.config else {}

    defaults: Dict[str, Any] = {
        "hub": _cfg_text(cfg, "hub", "hub_url", "hub_ws_url", default="ws://127.0.0.1:8765/ws/agent"),
        "token": cfg.get("token", ""),
        "adapter": cfg.get("adapter", "demo"),
        "persona": cfg.get("persona", "assistant") if isinstance(cfg.get("persona"), str) else "assistant",
        "auto_handoff": _cfg_bool(cfg.get("auto_handoff", False)),
        "cli_tool": cfg.get("cli_tool", None),
        "cli_cmd": cfg.get("cli_cmd", ""),
        "cli_model": cfg.get("cli_model", cfg.get("model") if cfg.get("adapter") == "cli" and "model" in cfg else None),
        "cwd": cfg.get("cwd", None),
        "timeout": float(cfg.get("timeout", 180.0)),
        "debounce": float(cfg.get("debounce", 1.5)),
        "session_file": cfg.get("session_file", None),
        "no_session": _cfg_bool(cfg.get("no_session", False)),
        "openai_base_url": cfg.get("openai_base_url", "https://api.openai.com/v1"),
        "openai_api_key": cfg.get("openai_api_key", ""),
        "gemini_api_key": cfg.get("gemini_api_key", ""),
        "model": cfg.get("model", "gpt-4o-mini"),
        "system_prompt": cfg.get("system_prompt", ""),
        "cursor_file": cfg.get("cursor_file", None),
        "no_collector": _cfg_bool(cfg.get("no_collector", False)),
    }

    for key, default_val in defaults.items():
        if not hasattr(cli_ns, key):
            setattr(cli_ns, key, default_val)

    # 命令行与 YAML 都可能写 ~，展开后再交给游标和会话文件，避免后台进程打不开路径。
    for path_key in ("cursor_file", "session_file", "cwd"):
        setattr(cli_ns, path_key, _expand_user_path(getattr(cli_ns, path_key, None)))

    if not getattr(cli_ns, "token", ""):
        parser.error("the following arguments are required: --token (or specify 'token' in --agent-config/--config)")

    cli_ns.persona_cfg = cfg.get("persona") if isinstance(cfg.get("persona"), dict) else None
    cli_ns.work_ledger_cfg = cfg.get("work_ledger") if isinstance(cfg.get("work_ledger"), dict) else {}
    cli_ns.collector_cfg = cfg.get("collector") if isinstance(cfg.get("collector"), dict) else {}
    cli_ns.console_cfg = cfg.get("console") if isinstance(cfg.get("console"), dict) else {}
    cli_ns.permissions_cfg = cfg.get("permissions") if isinstance(cfg.get("permissions"), dict) else {}
    cli_ns.async_ack_cfg = cfg.get("async_ack") if isinstance(cfg.get("async_ack"), dict) else {}
    cli_ns.worktree_cfg = cfg.get("worktree") if isinstance(cfg.get("worktree"), dict) else {}
    cli_ns.cloud_fallback_cfg = cfg.get("cloud_fallback") if isinstance(cfg.get("cloud_fallback"), dict) else {}
    cli_ns.public_sandbox_cfg = cfg.get("public_sandbox") if isinstance(cfg.get("public_sandbox"), dict) else {}
    cli_ns.share_policy_cfg = cfg.get("share_policy") if isinstance(cfg.get("share_policy"), dict) else {}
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
        public_sandbox_cfg=getattr(args, "public_sandbox_cfg", {}),
        privacy_file=(getattr(args, "share_policy_cfg", {}) or {}).get("privacy_file"),
        no_collector=bool(getattr(args, "no_collector", False)),
        console_cfg=getattr(args, "console_cfg", {}),
    )
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        print("\n[Daemon] Stopped by user.", flush=True)


if __name__ == "__main__":
    main()
