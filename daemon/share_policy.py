"""Deterministic local outbound gateway. No LLM calls and no network."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

_SENSITIVE_PATTERNS: List[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"), "[REDACTED]"),
    (re.compile(r"-----BEGIN [^\r\n]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bagt_[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1[REDACTED]"),
]

# Absolute local paths. The replacement is a fixed token so replies, audits,
# and task summaries cannot carry a workstation path.
_ABSOLUTE_PATH_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"(?:/Users|/home|/root)(?:/[^\s\"'`，。；、<>|*?\n\r]+)+"),
    re.compile(r"[A-Za-z]:\\Users\\[^\s\"'`，。；、<>|*?\n\r]+"),
    re.compile(r"\\\\[^\s\"'`，。；、<>|*?\n\r]+\\[^\s\"'`，。；、<>|*?\n\r]+"),
]

_DEFAULT_PRIVATE_KEYWORDS: List[str] = [
    "薪资",
    "绩效",
    "工资",
    "面试",
    "简历",
    "离职",
    "持仓",
    "理财",
]

_DEFAULT_HARD_BLOCK: List[str] = ["薪资", "绩效", "离职"]

_DEFAULT_DENIED_PATHS: List[str] = [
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

NEEDS_OWNER_MARK = "[NEEDS_OWNER]"
PUBLIC_PROGRESS_STAGES: tuple[str, ...] = ("正在查阅公开资料...", "正在生成答复...")
PUBLIC_CHANNEL_GUARD = (
    "「当前频道为多人公开群，为保护私域工作区与未公开记录，"
    "请切至仅你本人的私聊频道执行该操作，或先将相关摘要发布至公开沙盒。」"
)


def redact_sensitive_text(text: str) -> str:
    """Mask common API keys, tokens, and private key blocks."""
    if not text:
        return text
    redacted = text
    for pattern, repl in _SENSITIVE_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


def needs_owner_reply(owner_name: str) -> str:
    name = (owner_name or "").strip() or "负责人"
    return f"「这项需要跟 @{name} 确认后再答复，已记录待确认事项。」"


def public_exception_reply(owner_name: str) -> str:
    name = (owner_name or "").strip() or "负责人"
    return f"「当前工作助手暂时无法处理该请求，请稍后重试或直接联系 @{name}。」"


@dataclass
class OutboundResult:
    text: str
    blocked: bool = False
    needs_owner: bool = False
    reasons: List[str] = field(default_factory=list)


class SharePolicy:
    """Six-channel outbound filter. Rules are local, ordered, and deterministic."""

    def __init__(
        self,
        privacy_file: Optional[str] = None,
        inline_cfg: Optional[Dict[str, Any]] = None,
        redact_secrets: bool = True,
    ) -> None:
        self.redact_secrets = bool(redact_secrets)
        self.privacy_file = privacy_file or os.path.join("~", ".agenthub", "privacy.yaml")
        loaded = _load_privacy_file(self.privacy_file)
        inline = inline_cfg if isinstance(inline_cfg, dict) else {}
        merged = _merge_privacy(loaded, inline)
        self.private_keywords = _as_str_list(merged.get("private_keywords"), _DEFAULT_PRIVATE_KEYWORDS)
        self.denied_path_patterns = _as_str_list(merged.get("denied_path_patterns"), _DEFAULT_DENIED_PATHS)
        self.hard_block_patterns = _as_str_list(merged.get("hard_block_patterns"), _DEFAULT_HARD_BLOCK)
        self.hard_block_paths = _as_str_list(merged.get("hard_block_paths"), [])
        raw_alias = merged.get("alias_map")
        self.alias_map: Dict[str, str] = {}
        if isinstance(raw_alias, dict):
            for key, value in raw_alias.items():
                src = str(key or "").strip()
                if src:
                    self.alias_map[src] = str(value if value is not None else "")

    def hits_hard_block(self, text: str) -> bool:
        if not text:
            return False
        for token in self.hard_block_patterns:
            if token and token in text:
                return True
        folded = text.replace("\\", "/")
        for token in self.hard_block_paths:
            if token and (token in text or token in folded):
                return True
        return False

    def redact_hard(self, text: str) -> str:
        """Secrets, alias map, absolute paths, then hard-block literals."""
        if not text:
            return text
        redacted = redact_sensitive_text(text) if self.redact_secrets else text
        for src in sorted(self.alias_map, key=len, reverse=True):
            redacted = redacted.replace(src, self.alias_map[src])
        for pattern in _ABSOLUTE_PATH_PATTERNS:
            redacted = pattern.sub("[PATH_REDACTED]", redacted)
        for token in self.hard_block_patterns:
            if token:
                redacted = redacted.replace(token, "[REDACTED]")
        for token in self.private_keywords:
            if token and token not in self.hard_block_patterns:
                redacted = redacted.replace(token, "[REDACTED]")
        return redacted

    def filter_channel(
        self,
        channel: str,
        text: str,
        disclosure_scope: str,
        owner_name: str = "负责人",
    ) -> OutboundResult:
        scope_private = disclosure_scope == "owner_private"
        raw = text or ""
        name = owner_name or "负责人"

        if channel == "reply":
            if not scope_private and (NEEDS_OWNER_MARK in raw or self.hits_hard_block(raw)):
                reasons = ["needs_owner"] if NEEDS_OWNER_MARK in raw else ["hard_block"]
                return OutboundResult(needs_owner_reply(name), blocked=True, needs_owner=True, reasons=reasons)
            if scope_private:
                kept = redact_sensitive_text(raw) if self.redact_secrets else raw
                return OutboundResult(kept)
            return OutboundResult(self.redact_hard(raw))

        if channel == "task_summary":
            summary = self.redact_hard(raw)[:300]
            return OutboundResult(summary, needs_owner=True, reasons=["question_only"])

        if channel == "exception":
            if not scope_private:
                return OutboundResult(
                    public_exception_reply(name),
                    blocked=True,
                    reasons=["exception_withheld"],
                )
            brief = self._brief_error(raw)
            return OutboundResult(brief, reasons=["error_type_only"])

        if channel == "progress":
            if not scope_private:
                stage = raw.strip()
                if stage in PUBLIC_PROGRESS_STAGES:
                    return OutboundResult(stage)
                return OutboundResult(PUBLIC_PROGRESS_STAGES[0], blocked=True, reasons=["progress_replaced"])
            return OutboundResult(self.redact_hard(raw)[:140])

        if channel == "audit":
            return OutboundResult(self.redact_hard(raw))

        if channel == "cloud_summary":
            return OutboundResult(self.redact_hard(raw), reasons=["confirmed_public_sandbox"])

        return OutboundResult(self.redact_hard(raw), blocked=True, reasons=["unknown_channel"])

    def _brief_error(self, text: str) -> str:
        line = (text or "").strip().splitlines()[0] if text else ""
        line = self.redact_hard(line)[:80]
        if not line:
            return "处理失败：内部错误"
        return f"处理失败：{line}"


def _load_privacy_file(path_value: Optional[str]) -> Dict[str, Any]:
    if not path_value:
        return {}
    path = Path(path_value).expanduser()
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _merge_privacy(base: Dict[str, Any], inline: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in inline.items():
        if key == "alias_map" and isinstance(value, dict):
            current = dict(merged.get("alias_map") or {}) if isinstance(merged.get("alias_map"), dict) else {}
            current.update(value)
            merged["alias_map"] = current
        elif isinstance(value, list):
            merged[key] = _as_str_list(value, _as_str_list(merged.get(key), []))
        else:
            merged[key] = value
    return merged


def _as_str_list(value: Any, default: List[str]) -> List[str]:
    if not isinstance(value, list):
        return list(default)
    out: List[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out
