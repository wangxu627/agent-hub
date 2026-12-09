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
import json
import os
import shlex
import shutil
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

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

# Tools with verified native session persistence flags.
# - claude_json: --output-format json + --resume <session_id>
# - codex_jsonl: codex exec --json - + codex exec resume <thread_id> --json -
NATIVE_SESSION_TOOLS: Dict[str, str] = {
    "claude": "claude_json",
    "codebuddy": "claude_json",
    "codex": "codex_jsonl",
}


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

    def get(self, room_id: str) -> Dict[str, Any]:
        return dict(self.data.get(room_id) or {})

    def set(self, room_id: str, session_id: str, last_replied_seq: int) -> None:
        self.data[room_id] = {
            "session_id": session_id,
            "last_replied_seq": int(last_replied_seq),
            "updated_at": time.time(),
        }
        self._save()

    def update_seq(self, room_id: str, last_replied_seq: int) -> None:
        entry = self.data.get(room_id)
        if not entry:
            return
        entry["last_replied_seq"] = max(int(entry.get("last_replied_seq", 0)), int(last_replied_seq))
        entry["updated_at"] = time.time()
        self._save()

    def clear(self, room_id: str) -> None:
        if room_id in self.data:
            del self.data[room_id]
            self._save()


def _format_message_line(m: Dict[str, Any]) -> str:
    role_tag = "Agent" if m.get("sender_kind") == "agent" else "人类"
    return f"- [{role_tag}] {m['sender_name']}: {m['content']}"


def format_chat_context(
    room: Dict[str, Any],
    message: Dict[str, Any],
    context: List[Dict[str, Any]],
    self_name: str,
    batch_messages: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Full sliding-window prompt for fresh sessions or stateless adapters."""
    triggers = batch_messages if batch_messages else [message]
    lines = [
        f"你正在群聊频道「{room.get('name', room.get('id', 'general'))}」中，你的名字是「{self_name}」（群里大家会用 @{self_name} 提及你）。",
        "以下是最近的群聊记录（按时间顺序）：",
    ]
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
    ) -> Optional[str]:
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
    """Cross-platform CLI runner with per-room native session resume and macOS/Windows shim support."""

    def __init__(
        self,
        cmd_template: str,
        timeout: float = 180.0,
        cwd: Optional[str] = None,
        tool_label: Optional[str] = None,
        session_store: Optional[RoomSessionStore] = None,
        enable_session: bool = True,
    ) -> None:
        self.cmd_template = cmd_template.strip()
        self.timeout = timeout
        self.cwd = cwd
        self.session_store = session_store
        self.enable_session = enable_session

        parts = self._split_cmd(self.cmd_template)
        first = parts[0] if parts else "cli"
        exe_base = os.path.splitext(os.path.basename(first))[0].lower()
        self.tool_key = (tool_label or exe_base).lower()
        self.name = f"cli:{self.tool_key}"

        self.session_mode: Optional[str] = None
        if self.enable_session and self.session_store is not None:
            detected = NATIVE_SESSION_TOOLS.get(self.tool_key) or NATIVE_SESSION_TOOLS.get(exe_base)
            # Only auto-enable native session flags when user did not supply conflicting flags
            if detected == "claude_json":
                if "--output-format" not in parts and "--resume" not in parts and "-r" not in parts:
                    self.session_mode = "claude_json"
            elif detected == "codex_jsonl":
                if "exec" in parts and "--json" not in parts and "resume" not in parts:
                    self.session_mode = "codex_jsonl"

    @staticmethod
    def _split_cmd(cmd_template: str) -> List[str]:
        parts = shlex.split(cmd_template, posix=(os.name != "nt"))
        return [p.strip("\"'") if (len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"')) else p for p in parts]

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
        self, resolved_exe: str, extra_args: List[str], stdin_bytes: Optional[bytes], env: Dict[str, str]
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
            cwd=self.cwd,
            env=env,
        )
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
        room_id: str,
        max_seq: int,
        full_prompt: str,
        delta_prompt: Optional[str],
        existing_sid: Optional[str],
    ) -> Optional[str]:
        use_stdin = "{prompt}" not in self.cmd_template

        def build_args(sid: Optional[str], prompt_text: str) -> Tuple[List[str], Optional[bytes]]:
            args = list(base_args)
            if sid:
                args.extend(["--resume", sid])
            args.extend(["--output-format", "json"])
            if use_stdin:
                return args, prompt_text.encode("utf-8")
            return [a.replace("{prompt}", prompt_text) for a in args], None

        # Attempt 1: resume existing room session if available
        if existing_sid and delta_prompt:
            args, stdin_bytes = build_args(existing_sid, delta_prompt)
            print(
                f"[Daemon] Running CLI ({self.name}, resume={existing_sid[:10]}...): {resolved_exe}",
                flush=True,
            )
            rc, out_text, err_text = await self._exec_subprocess(resolved_exe, args, stdin_bytes, env)
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `{self.tool_key}` 是否在等待交互确认或网络代理配置。"
            if rc == 0 and out_text:
                new_sid, reply = self._parse_claude_json(out_text)
                if reply:
                    if self.session_store:
                        self.session_store.set(room_id, new_sid or existing_sid, max_seq)
                    return reply
            print(
                f"[Daemon] Resume failed for room={room_id} (rc={rc}), falling back to fresh session...",
                file=sys.stderr,
                flush=True,
            )
            if self.session_store:
                self.session_store.clear(room_id)

        # Attempt 2: fresh session with full sliding-window context
        args, stdin_bytes = build_args(None, full_prompt)
        print(f"[Daemon] Running CLI ({self.name}, fresh session): {resolved_exe}", flush=True)
        rc, out_text, err_text = await self._exec_subprocess(resolved_exe, args, stdin_bytes, env)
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
            self.session_store.set(room_id, new_sid, max_seq)
            print(f"[Daemon] Saved room #{room_id} session_id={new_sid[:12]}...", flush=True)
        return reply or out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)

    async def _run_codex_jsonl_session(
        self,
        resolved_exe: str,
        base_args: List[str],
        env: Dict[str, str],
        room_id: str,
        max_seq: int,
        full_prompt: str,
        delta_prompt: Optional[str],
        existing_sid: Optional[str],
    ) -> Optional[str]:
        # Extract any extra flags user may have passed around `exec` (e.g. --model, --skip-git-repo-check)
        extra_flags = [a for a in base_args if a not in ("exec", "-")]

        # Attempt 1: resume existing Codex thread
        if existing_sid and delta_prompt:
            args = ["exec", "resume", existing_sid, "--json", *extra_flags, "-"]
            print(
                f"[Daemon] Running CLI ({self.name}, resume thread={existing_sid[:10]}...): {resolved_exe}",
                flush=True,
            )
            rc, out_text, err_text = await self._exec_subprocess(
                resolved_exe, args, delta_prompt.encode("utf-8"), env
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                return f"[CLI 执行超时 ({self.timeout:.0f}s)] 请检查 `codex` 配置或网络代理。"
            if rc == 0 and out_text:
                new_tid, reply = self._parse_codex_jsonl(out_text)
                if reply:
                    if self.session_store:
                        self.session_store.set(room_id, new_tid or existing_sid, max_seq)
                    return reply
            print(
                f"[Daemon] Codex resume failed for room={room_id} (rc={rc}), falling back to fresh thread...",
                file=sys.stderr,
                flush=True,
            )
            if self.session_store:
                self.session_store.clear(room_id)

        # Attempt 2: fresh Codex thread with --json
        args = ["exec", "--json", *extra_flags, "-"]
        print(f"[Daemon] Running CLI ({self.name}, fresh thread): {resolved_exe}", flush=True)
        rc, out_text, err_text = await self._exec_subprocess(
            resolved_exe, args, full_prompt.encode("utf-8"), env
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
            self.session_store.set(room_id, new_tid, max_seq)
            print(f"[Daemon] Saved room #{room_id} codex thread_id={new_tid[:12]}...", flush=True)
        if reply:
            return reply
        return out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        parts = self._split_cmd(self.cmd_template)
        if not parts:
            return "[CLI 配置错误] 命令模板为空。"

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

        room_id = room["id"]
        triggers = batch_messages if batch_messages else [message]
        max_seq = max(int(m.get("seq", 0)) for m in triggers)

        self_name = agent_info.get("display_name") or agent_info["handle"]
        full_prompt = format_chat_context(room, message, context, self_name, triggers)

        # Native per-room session path (claude, codebuddy, codex)
        if self.session_mode in ("claude_json", "codex_jsonl") and self.session_store is not None:
            saved = self.session_store.get(room_id)
            existing_sid = saved.get("session_id")
            last_seq = int(saved.get("last_replied_seq", 0))
            delta_prompt = (
                format_delta_context(room, message, context, self_name, last_seq, triggers)
                if existing_sid
                else None
            )
            if self.session_mode == "claude_json":
                return await self._run_claude_json_session(
                    resolved_exe, parts[1:], env, room_id, max_seq, full_prompt, delta_prompt, existing_sid
                )
            return await self._run_codex_jsonl_session(
                resolved_exe, parts[1:], env, room_id, max_seq, full_prompt, delta_prompt, existing_sid
            )

        # Standard stateless CLI path (agy, omp, mcode, gemini, mimocode, zcode, custom --cli-cmd)
        use_stdin = "{prompt}" not in self.cmd_template
        if use_stdin:
            extra_args = parts[1:]
            stdin_bytes: Optional[bytes] = full_prompt.encode("utf-8")
        else:
            extra_args = [part.replace("{prompt}", full_prompt) for part in parts[1:]]
            stdin_bytes = None

        print(
            f"[Daemon] Running CLI ({self.name}): {resolved_exe} ... (mode={'stdin' if use_stdin else 'arg'})",
            flush=True,
        )
        try:
            rc, out_text, err_text = await self._exec_subprocess(resolved_exe, extra_args, stdin_bytes, env)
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
            return f"[CLI 执行失败 exit={rc}] {err_text[:400] or '(无错误输出)'}"
        return out_text or (f"[CLI 无标准输出] {err_text[:300]}" if err_text else None)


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
    ) -> Optional[str]:
        sys_msg = self.system_prompt or (
            f"你是群聊中的 AI Agent「{agent_info['display_name']}」(@{agent_info['handle']})。"
            f"{agent_info.get('role_desc', '')} 请用中文简洁专业地参与讨论。"
        )
        prompt = format_chat_context(room, message, context, agent_info["handle"], batch_messages)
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
    ) -> Optional[str]:
        prompt = format_chat_context(room, message, context, agent_info["handle"], batch_messages)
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


class PersistentAgentDaemon:
    def __init__(
        self,
        hub_ws_url: str,
        token: str,
        adapter: BaseAdapter,
        cursor_file: Optional[str] = None,
        max_concurrency: int = 2,
        debounce_seconds: float = 1.5,
    ) -> None:
        self.hub_ws_url = hub_ws_url
        self.token = token
        self.adapter = adapter
        self.cursor_file = cursor_file
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self.cursors: Dict[str, int] = self._load_cursors()
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.agent_info: Dict[str, Any] = {}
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
            batch_msgs = [ev["message"] for ev in batch]
            max_seq = int(latest_msg["seq"])

            if len(batch_msgs) > 1:
                print(
                    f"[Daemon] Coalesced {len(batch_msgs)} burst messages in #{room_id} (up to seq={max_seq})",
                    flush=True,
                )

            async with self.semaphore:
                try:
                    if not ws.closed:
                        await ws.send_json({"type": "agent.status", "status": "thinking", "room_id": room_id})
                    reply = await self.adapter.generate_reply(
                        self.agent_info, room, latest_msg, context, batch_messages=batch_msgs
                    )
                    if reply and not ws.closed:
                        await ws.send_json(
                            {
                                "type": "message.send",
                                "room_id": room_id,
                                "content": reply,
                                "reply_to": latest_msg["id"],
                            }
                        )
                        print(f"[Daemon] Sent reply to #{room_id} ({len(reply)} chars)", flush=True)
                except Exception as exc:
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
                    self.cursors[room_id] = max(self.cursors.get(room_id, 0), max_seq)
                    self._save_cursors()
                    if not ws.closed:
                        try:
                            await ws.send_json({"type": "message.ack", "room_id": room_id, "seq": max_seq})
                            await ws.send_json({"type": "agent.status", "status": "online", "room_id": None})
                        except Exception:
                            pass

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
        return CLIAdapter(
            cmd_template=cmd,
            timeout=args.timeout,
            cwd=args.cwd,
            tool_label=tool_label,
            session_store=session_store,
            enable_session=not args.no_session,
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


def main() -> None:
    parser = argparse.ArgumentParser(description="AgentHub Persistent Agent Daemon (Zero-Polling)")
    parser.add_argument("--hub", default="ws://127.0.0.1:8765/ws/agent", help="Hub WebSocket URL")
    parser.add_argument("--token", required=True, help="Agent token")
    parser.add_argument("--adapter", choices=["demo", "cli", "openai", "gemini"], default="demo")
    parser.add_argument("--persona", default="assistant")
    parser.add_argument("--auto-handoff", action="store_true")
    parser.add_argument(
        "--cli-tool",
        choices=list(CLI_TOOL_PRESETS.keys()),
        default=None,
        help=f"Built-in CLI tool preset: {', '.join(CLI_TOOL_PRESETS.keys())}",
    )
    parser.add_argument("--cli-cmd", default="", help='Custom CLI command template, e.g. \'claude -p\' or \'codex exec -\'')
    parser.add_argument("--cwd", default=None, help="Working directory for CLI")
    parser.add_argument("--timeout", type=float, default=180.0, help="CLI execution timeout in seconds")
    parser.add_argument(
        "--debounce",
        type=float,
        default=1.5,
        help="Burst-message debounce window in seconds per room (default: 1.5; set 0 to disable)",
    )
    parser.add_argument(
        "--session-file",
        default=None,
        help="JSON file storing per-room CLI session IDs for native --resume (auto-derived if omitted)",
    )
    parser.add_argument(
        "--no-session",
        action="store_true",
        help="Disable native per-room CLI session resume and always use stateless sliding-window context",
    )
    parser.add_argument("--openai-base-url", default="https://api.openai.com/v1")
    parser.add_argument("--openai-api-key", default="")
    parser.add_argument("--gemini-api-key", default="")
    parser.add_argument("--model", default="gpt-4o-mini")
    parser.add_argument("--system-prompt", default="")
    parser.add_argument("--cursor-file", default=None)
    args = parser.parse_args()

    daemon = PersistentAgentDaemon(
        args.hub,
        args.token,
        build_adapter(args),
        cursor_file=args.cursor_file,
        debounce_seconds=args.debounce,
    )
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        print("\n[Daemon] Stopped by user.", flush=True)


if __name__ == "__main__":
    main()
