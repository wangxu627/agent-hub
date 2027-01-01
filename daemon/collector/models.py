"""Data models for AgentHub local collector, scanner, and tiered memory."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List


@dataclass(frozen=True)
class AgentDef:
    key: str
    name: str
    vendor: str
    category: str
    commands: tuple[str, ...] = ()
    npm: tuple[str, ...] = ()
    pip: tuple[str, ...] = ()
    config_dirs: tuple[str, ...] = ()
    roaming_dirs: tuple[str, ...] = ()
    config_files: tuple[str, ...] = ()
    app_dirs: tuple[str, ...] = ()
    vscode_ext: tuple[str, ...] = ()
    reg_keywords: tuple[str, ...] = ()
    notes: str = ""
    collector_key: str = ""
    cli_runner_key: str = ""
    default_model: str = ""


@dataclass
class Evidence:
    kind: str
    detail: str
    path: str = ""


@dataclass
class ScanResult:
    agent: AgentDef
    installed: bool = False
    version: str = ""
    version_source: str = ""
    evidence: list[Evidence] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    updated: str = ""
    command_path: str = ""

    @property
    def sources(self) -> str:
        return " / ".join(dict.fromkeys(e.kind for e in self.evidence)) or "—"

    @property
    def main_path(self) -> str:
        candidates: Iterable[str] = (p for p in self.paths if p)
        for p in candidates:
            return p
        return "—"

    @property
    def supports_collection(self) -> bool:
        return bool(self.agent.collector_key)

    @property
    def supports_cli_runner(self) -> bool:
        return bool(self.agent.cli_runner_key)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.agent.key,
            "name": self.agent.name,
            "vendor": self.agent.vendor,
            "category": self.agent.category,
            "installed": self.installed,
            "version": self.version,
            "version_source": self.version_source,
            "sources": self.sources,
            "path": self.main_path,
            "command_path": self.command_path,
            "updated": self.updated,
            "collector_key": self.agent.collector_key,
            "cli_runner_key": self.agent.cli_runner_key,
            "default_model": self.agent.default_model,
            "supports_collection": self.supports_collection,
            "supports_cli_runner": self.supports_cli_runner,
            "notes": self.agent.notes,
            "evidence": [{"kind": e.kind, "detail": e.detail, "path": e.path} for e in self.evidence],
        }


@dataclass
class McpServerInfo:
    name: str
    source_agent: str
    config_path: str
    transport: str = "stdio"
    target: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class WorkspaceCandidate:
    path: str
    name: str
    is_git: bool = False
    sources: list[str] = field(default_factory=list)
    last_seen_ts: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiscoverySnapshot:
    agents: list[ScanResult] = field(default_factory=list)
    mcp_servers: list[McpServerInfo] = field(default_factory=list)
    workspaces: list[WorkspaceCandidate] = field(default_factory=list)
    scanned_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scanned_at": self.scanned_at,
            "agents": [a.to_dict() for a in self.agents],
            "mcp_servers": [m.to_dict() for m in self.mcp_servers],
            "workspaces": [w.to_dict() for w in self.workspaces],
        }


@dataclass
class RawTurn:
    source_agent: str
    session_id: str
    turn_id: str
    timestamp: float
    timestamp_iso: str
    cwd: str = ""
    project_name: str = ""
    session_title: str = ""
    user_text: str = ""
    assistant_text: str = ""
    tool_actions: list[str] = field(default_factory=list)
    raw_ref: str = ""
    is_internal: bool = False


@dataclass
class ActivityEvent:
    event_id: str
    source_type: str
    source_agent: str
    session_id: str
    project_name: str
    workspace_path: str
    occurred_at: float
    occurred_date: str
    title: str
    summary: str
    details: str = ""
    tool_actions: list[str] = field(default_factory=list)
    visibility: str = "private"
    raw_ref: str = ""
    summarized: bool = False
    created_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ProjectCard:
    project_name: str
    workspace_path: str = ""
    status: str = "active"
    progress_summary: str = ""
    latest_decisions: str = ""
    blockers: str = ""
    recent_artifacts: str = ""
    visibility: str = "private"
    last_event_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DigestReport:
    digest_id: str
    period_type: str
    period_key: str
    public_markdown: str
    private_markdown: str = ""
    event_count: int = 0
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
