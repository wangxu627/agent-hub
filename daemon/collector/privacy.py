"""Privacy guardrails, secret redaction, prompt noise stripping, and self-exclusion logic."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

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

# Only generic secret categories remain hard-coded in the shared repository.
# All personal keywords, aliases, hard-block terms, and path exclusions belong in
# the local-only ~/.agenthub/privacy.yaml (loaded via load_user_privacy_rules).
_GENERIC_PRIVATE_KEYWORDS = (
    "password",
    "credential",
    "private key",
    "secret",
)

DEFAULT_PRIVACY_FILE = Path.home() / ".agenthub" / "privacy.yaml"

_POSIX_LOCAL_PATH_RE = re.compile(
    r"(?<![\w.~:/])/(?:Users|home|root|private|var|tmp|opt|mnt|Volumes|srv|data|etc|Library|Applications|Desktop|Documents|Downloads)(?:/[^\s\"'`<>|)\]]+)+"
)
_WIN_LOCAL_PATH_RE = re.compile(
    r"(?i)(?<![\w])[A-Za-z]:\\(?:[^\\\s\"'`<>|:*?]+\\?)+"
)
_HOME_LOCAL_PATH_RE = re.compile(r"(?<![\w])~/(?:[^\s\"'`<>|)\]]+)")


def default_privacy_file() -> Path:
    """Resolve the default local privacy config path dynamically (respects HOME changes)."""
    return Path.home() / ".agenthub" / "privacy.yaml"


def apply_alias_map(text: str, alias_map: Optional[Dict[str, str]] = None) -> str:
    """Replace internal code names with owner-approved public aliases."""
    if not text or not alias_map or not isinstance(alias_map, dict):
        return text
    out = text
    for key in sorted(alias_map.keys(), key=lambda k: len(str(k)), reverse=True):
        src = str(key)
        dst = str(alias_map[key])
        if src and src in out:
            out = out.replace(src, dst)
    return out


def redact_local_paths(text: str) -> str:
    """Erase absolute local filesystem paths (home directories, drive paths, temp paths)."""
    if not text:
        return text
    out = _HOME_LOCAL_PATH_RE.sub("[LOCAL_PATH]", text)
    out = _WIN_LOCAL_PATH_RE.sub("[LOCAL_PATH]", out)
    out = _POSIX_LOCAL_PATH_RE.sub("[LOCAL_PATH]", out)
    return out


def _default_privacy_rules() -> Dict[str, Any]:
    return {
        "private_keywords": list(_GENERIC_PRIVATE_KEYWORDS),
        "denied_path_patterns": list(DEFAULT_DENIED_PATH_PATTERNS),
        "hard_block_patterns": [],
        "hard_block_paths": [],
        "alias_map": {},
    }


def load_user_privacy_rules(privacy_file: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load local-only privacy rules from ~/.agenthub/privacy.yaml (graceful defaults if absent)."""
    rules = _default_privacy_rules()
    path = Path(privacy_file).expanduser() if privacy_file else default_privacy_file()
    if not path.is_file():
        return rules
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return rules
    if not isinstance(data, dict):
        return rules

    for list_key in (
        "private_keywords",
        "denied_path_patterns",
        "hard_block_patterns",
        "hard_block_paths",
    ):
        raw = data.get(list_key)
        if isinstance(raw, (list, tuple)):
            vals = [str(x).strip() for x in raw if str(x).strip()]
            if list_key == "denied_path_patterns" and not vals:
                vals = list(DEFAULT_DENIED_PATH_PATTERNS)
            rules[list_key] = vals

    raw_alias = data.get("alias_map")
    if isinstance(raw_alias, dict):
        rules["alias_map"] = {
            str(k): str(v) for k, v in raw_alias.items() if str(k).strip()
        }
    return rules


def hard_redact_text(text: str, privacy_rules: Optional[Dict[str, Any]] = None) -> str:
    """Apply hard outbound redaction: alias_map + credential regex + local path erasure."""
    if not text:
        return text
    rules = privacy_rules if isinstance(privacy_rules, dict) else load_user_privacy_rules()
    out = apply_alias_map(text, rules.get("alias_map") or {})
    out = redact_sensitive_text(out)
    out = redact_local_paths(out)
    return out


def scan_privacy_warnings(text: str, privacy_rules: Optional[Dict[str, Any]] = None) -> List[str]:
    """Return hard-block keyword/path warnings for annotating a curated draft."""
    if not text:
        return []
    rules = privacy_rules if isinstance(privacy_rules, dict) else load_user_privacy_rules()
    warnings: List[str] = []
    low = text.lower()
    for pat in rules.get("hard_block_patterns") or []:
        p = str(pat).strip()
        if p and p.lower() in low:
            warnings.append(f"命中硬阻断词: {p}")
    expanded = str(text)
    for raw_path in rules.get("hard_block_paths") or []:
        p = str(raw_path).strip()
        if not p:
            continue
        candidates = {p, str(Path(p).expanduser())}
        for cand in candidates:
            if cand and cand.lower() in expanded.lower():
                warnings.append(f"命中硬阻断路径: {p}")
                break
    return warnings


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
    """Default-private policy: all automatically collected L0 records start as 'private'.

    Public exposure only happens through the owner-confirmed public sandbox
    (~/.agenthub/public_sandbox/published/), never via automatic classification.
    """
    return "private"
