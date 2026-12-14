"""Privacy guardrails, secret redaction, prompt noise stripping, and self-exclusion logic."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

INTERNAL_SENTINEL = "[AGENTHUB_COLLECTOR_INTERNAL]"
DEFAULT_COLLECTOR_DIR = Path.home() / ".agenthub" / "collector"
DEFAULT_RUNTIME_DIR = DEFAULT_COLLECTOR_DIR / "runtime"

DEFAULT_DENIED_PATH_PATTERNS: List[str] = [
    ".env*",
    "*secret*",
    "*token*",
    "*.pem",
    "*.key",
    "*id_rsa*",
    "*.ssh*",
    "*auth.json*",
    "*credentials*",
]

_SENSITIVE_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"-----BEGIN [^\r\n]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bagt_[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)((?:api[_-]?key|secret|password|passwd|token)\s*[:=]\s*['\"]?)([^\s'\",;]{12,})"),
        r"\1[REDACTED]",
    ),
]

_STRIP_BLOCK_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"<system-reminder\b[^>]*>[\s\S]*?</system-reminder>", re.IGNORECASE),
    re.compile(r"<system_message\b[^>]*>[\s\S]*?</system_message>", re.IGNORECASE),
    re.compile(r"<local-command-caveat>[\s\S]*?</local-command-caveat>", re.IGNORECASE),
    re.compile(r"<local-command-stdout>[\s\S]*?</local-command-stdout>", re.IGNORECASE),
    re.compile(r"<command-name>[\s\S]*?</command-name>", re.IGNORECASE),
    re.compile(r"<command-message>[\s\S]*?</command-message>", re.IGNORECASE),
    re.compile(r"<command-args>[\s\S]*?</command-args>", re.IGNORECASE),
    re.compile(r"<agent-context>[\s\S]*?</agent-context>", re.IGNORECASE),
    re.compile(r"<memory-v2-summary>[\s\S]*?</memory-v2-summary>", re.IGNORECASE),
    re.compile(r"<environment_context>[\s\S]*?</environment_context>", re.IGNORECASE),
    re.compile(r"<permissions instructions>[\s\S]*?</permissions instructions>", re.IGNORECASE),
    re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", re.IGNORECASE),
    re.compile(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", re.IGNORECASE),
]

_STRIP_TAG_ONLY: List[re.Pattern[str]] = [
    re.compile(r"</?USER_REQUEST>", re.IGNORECASE),
]

_TRIVIAL_PROMPTS = {
    "",
    "hi",
    "hello",
    "hey",
    "ok",
    "okay",
    "exit",
    "quit",
    "test",
    "ping",
    "/model",
    "/clear",
    "/help",
    "/exit",
    "/compact",
}

_PRIVATE_KEYWORDS = (
    "salary",
    "payroll",
    "hr ",
    "绩效",
    "薪资",
    "工资",
    "吐槽",
    "面试",
    "简历",
    "resume",
    "password",
    "credential",
    "private key",
    "mini4k",
    "电影更新",
    "定期存款",
    "持仓",
    "holdings",
    "portfolio-monitor",
    "nas-holdings",
    "美股",
    "a股",
    "股票",
    "基金",
    "理财",
    "炒股",
    "个人资产",
)


def redact_sensitive_text(text: str) -> str:
    """Mask secrets, tokens, API keys, and private keys."""
    if not text:
        return text
    out = text
    for pattern, repl in _SENSITIVE_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def clean_prompt_text(text: str) -> str:
    """Remove boilerplate system reminders and wrapper XML tags from user/assistant text."""
    if not text:
        return ""
    out = text
    for pat in _STRIP_BLOCK_PATTERNS:
        out = pat.sub("", out)
    for pat in _STRIP_TAG_ONLY:
        out = pat.sub("", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _norm_path(p: str) -> str:
    if not p:
        return ""
    cleaned = p.strip()
    if cleaned.startswith("\\\\?\\"):
        cleaned = cleaned[4:]
    return os.path.normcase(os.path.normpath(cleaned))


def is_internal_collector_turn(
    cwd: str = "",
    user_text: str = "",
    title: str = "",
    runtime_dir: Optional[Path] = None,
) -> bool:
    """Detect whether a local agent turn was spawned by the collector itself."""
    if INTERNAL_SENTINEL in (user_text or "") or INTERNAL_SENTINEL in (title or ""):
        return True
    rt = runtime_dir or DEFAULT_RUNTIME_DIR
    norm_cwd = _norm_path(cwd)
    if norm_cwd:
        rt_norm = _norm_path(str(rt))
        if norm_cwd == rt_norm or norm_cwd.startswith(rt_norm + os.sep):
            return True
        if "agenthub" in norm_cwd and "collector" in norm_cwd and "runtime" in norm_cwd:
            return True
    return False


def is_denied_path(path: str, patterns: Optional[Iterable[str]] = None) -> bool:
    """Check if a file/workspace path matches sensitive deny patterns."""
    if not path:
        return False
    pats = list(patterns) if patterns is not None else DEFAULT_DENIED_PATH_PATTERNS
    low = path.replace("\\", "/").lower()
    base = low.rsplit("/", 1)[-1]
    for pat in pats:
        p = pat.lower().strip()
        if not p:
            continue
        if fnmatch.fnmatch(base, p) or fnmatch.fnmatch(low, p) or (p.strip("*") in low and "*" not in p.strip("*")):
            return True
    return False


def is_noise_turn(user_text: str, assistant_text: str = "", tool_actions: Optional[List[str]] = None) -> bool:
    """Filter out empty/slash-only/ping turns that carry zero work signal."""
    u = (user_text or "").strip()
    a = (assistant_text or "").strip()
    acts = tool_actions or []
    if not u and not a and not acts:
        return True
    low_u = u.lower().strip()
    if low_u.startswith("/") and len(low_u) < 32 and not acts:
        return True
    if low_u in _TRIVIAL_PROMPTS and not acts and len(a) < 120:
        return True
    return False


def classify_initial_visibility(
    cwd: str = "",
    user_text: str = "",
    assistant_text: str = "",
    title: str = "",
    denied_patterns: Optional[Iterable[str]] = None,
) -> str:
    """Assign initial 'public' vs 'private' visibility before LLM refinement."""
    if is_denied_path(cwd, denied_patterns):
        return "private"
    combined = f"{title}\n{user_text}\n{assistant_text}".lower()
    for kw in _PRIVATE_KEYWORDS:
        if kw in combined:
            return "private"
    return "public"
