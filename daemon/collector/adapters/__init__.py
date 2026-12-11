"""Collector adapter registry and shared helpers."""

from .agy_adapter import AgyCollector
from .base import BaseCollector, derive_project_name, normalize_cwd, parse_timestamp
from .claude_family import ClaudeCodeCollector, CodeBuddyCollector, WorkBuddyCollector
from .codex_adapter import CodexCollector
from .copilot_adapter import CopilotCollector
from .ext_mcp_notes import LocalFileWatchCollector, McpCatalogCollector, QuickNoteCollector, append_quick_note
from .git_adapter import GitCollector
from .mcode_adapter import McodeCollector
from .omp_adapter import OmpCollector
from .opencode_adapter import OpenCodeCollector
from .zcode_adapter import ZcodeCollector

AGENT_COLLECTOR_CLASSES = {
    "claude": ClaudeCodeCollector,
    "workbuddy": WorkBuddyCollector,
    "codebuddy": CodeBuddyCollector,
    "codex": CodexCollector,
    "agy": AgyCollector,
    "mcode": McodeCollector,
    "omp": OmpCollector,
    "zcode": ZcodeCollector,
    "copilot": CopilotCollector,
    "opencode": OpenCodeCollector,
}

__all__ = [
    "AGENT_COLLECTOR_CLASSES",
    "AgyCollector",
    "BaseCollector",
    "ClaudeCodeCollector",
    "CodeBuddyCollector",
    "CodexCollector",
    "CopilotCollector",
    "GitCollector",
    "LocalFileWatchCollector",
    "McpCatalogCollector",
    "McodeCollector",
    "OmpCollector",
    "OpenCodeCollector",
    "QuickNoteCollector",
    "WorkBuddyCollector",
    "ZcodeCollector",
    "append_quick_note",
    "derive_project_name",
    "normalize_cwd",
    "parse_timestamp",
]
