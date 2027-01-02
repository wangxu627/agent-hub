"""Configuration loader and one-click auto-discovery initializer for the local collector."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .privacy import DEFAULT_COLLECTOR_DIR, DEFAULT_DENIED_PATH_PATTERNS
from .scanner import Scanner

DEFAULT_CLI_TOOL = "omp"
DEFAULT_CLI_MODEL = "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017"
DEFAULT_CONFIG_PATH = DEFAULT_COLLECTOR_DIR / "collector.yaml"
DEFAULT_PRIVACY_FILE = "~/.agenthub/privacy.yaml"
DEFAULT_PUBLIC_SANDBOX_DIR = "~/.agenthub/public_sandbox"
VALID_CONSOLE_PRIVACY_MODES = ("standard", "full_owner", "disabled")


def normalize_console_privacy_mode(value: Any) -> str:
    mode = str(value or "standard").strip().lower()
    return mode if mode in VALID_CONSOLE_PRIVACY_MODES else "standard"


@dataclass
class CollectorConfig:
    data_dir: str = str(DEFAULT_COLLECTOR_DIR)
    cli_tool: str = DEFAULT_CLI_TOOL
    model: str = DEFAULT_CLI_MODEL
    cli_cmd: str = ""
    timeout: float = 120.0
    collect_interval_minutes: int = 30
    summarize_interval_minutes: int = 120
    lookback_days: int = 2
    enabled_agents: List[str] = field(
        default_factory=lambda: [
            "workbuddy",
            "codebuddy",
            "mcode",
            "agy",
            "omp",
            "claude",
            "codex",
            "zcode",
            "copilot",
            "opencode",
        ]
    )
    git_enabled: bool = True
    git_author: str = ""
    workspaces: List[str] = field(default_factory=list)
    auto_discover_workspaces: bool = True
    doc_dirs: List[str] = field(default_factory=list)
    mcp_enabled: bool = False
    mcp_servers: List[str] = field(default_factory=list)
    owner_name: str = "我"
    role: str = "工程师"
    reporting_style: str = "简洁、条理清晰、按项目分点汇总进展、关键结论与下一步"
    denied_path_patterns: List[str] = field(default_factory=lambda: list(DEFAULT_DENIED_PATH_PATTERNS))
    privacy_file: str = DEFAULT_PRIVACY_FILE
    public_sandbox_dir: str = DEFAULT_PUBLIC_SANDBOX_DIR
    console_enabled: bool = True
    console_privacy_mode: str = "standard"
    auto_run: bool = False

    def __post_init__(self) -> None:
        self.console_enabled = bool(self.console_enabled)
        self.console_privacy_mode = normalize_console_privacy_mode(self.console_privacy_mode)
        self.auto_run = bool(self.auto_run)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "data_dir": self.data_dir,
            "auto_run": bool(self.auto_run),
            "console": {
                "enabled": bool(self.console_enabled),
                "privacy_mode": normalize_console_privacy_mode(self.console_privacy_mode),
            },
            "summarizer": {
                "cli_tool": self.cli_tool,
                "model": self.model,
                "cli_cmd": self.cli_cmd,
                "timeout": self.timeout,
            },
            "schedule": {
                "collect_interval_minutes": self.collect_interval_minutes,
                "summarize_interval_minutes": self.summarize_interval_minutes,
                "lookback_days": self.lookback_days,
            },
            "sources": {
                "enabled_agents": self.enabled_agents,
                "git_enabled": self.git_enabled,
                "git_author": self.git_author,
                "workspaces": self.workspaces,
                "auto_discover_workspaces": self.auto_discover_workspaces,
                "doc_dirs": self.doc_dirs,
                "mcp_enabled": self.mcp_enabled,
                "mcp_servers": self.mcp_servers,
            },
            "persona": {
                "owner_name": self.owner_name,
                "role": self.role,
                "reporting_style": self.reporting_style,
            },
            "privacy": {
                "denied_path_patterns": self.denied_path_patterns,
                "privacy_file": self.privacy_file,
            },
            "public_sandbox_dir": self.public_sandbox_dir,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CollectorConfig":
        col = raw.get("collector") if isinstance(raw.get("collector"), dict) else {}
        summ = (
            col.get("summarizer")
            if isinstance(col.get("summarizer"), dict)
            else (raw.get("summarizer") if isinstance(raw.get("summarizer"), dict) else {})
        )
        sched = (
            col.get("schedule")
            if isinstance(col.get("schedule"), dict)
            else (raw.get("schedule") if isinstance(raw.get("schedule"), dict) else {})
        )
        srcs = (
            col.get("sources")
            if isinstance(col.get("sources"), dict)
            else (raw.get("sources") if isinstance(raw.get("sources"), dict) else {})
        )
        pers = (
            col.get("persona")
            if isinstance(col.get("persona"), dict)
            else (raw.get("persona") if isinstance(raw.get("persona"), dict) else {})
        )
        priv = (
            col.get("privacy")
            if isinstance(col.get("privacy"), dict)
            else (raw.get("privacy") if isinstance(raw.get("privacy"), dict) else {})
        )
        console_raw = (
            col.get("console")
            if isinstance(col.get("console"), dict)
            else (raw.get("console") if isinstance(raw.get("console"), dict) else {})
        )

        if "enabled" in console_raw:
            console_enabled = bool(console_raw.get("enabled"))
        elif "console_enabled" in col:
            console_enabled = bool(col.get("console_enabled"))
        elif "console_enabled" in raw:
            console_enabled = bool(raw.get("console_enabled"))
        else:
            console_enabled = True

        raw_privacy_mode = (
            console_raw.get("privacy_mode")
            if "privacy_mode" in console_raw
            else (
                col.get("console_privacy_mode")
                if "console_privacy_mode" in col
                else (
                    col.get("privacy_mode")
                    if "privacy_mode" in col
                    else (
                        raw.get("console_privacy_mode")
                        if "console_privacy_mode" in raw
                        else raw.get("privacy_mode", "standard")
                    )
                )
            )
        )
        console_privacy_mode = normalize_console_privacy_mode(raw_privacy_mode)

        if "auto_run" in col:
            auto_run = bool(col.get("auto_run"))
        elif "auto_run" in sched:
            auto_run = bool(sched.get("auto_run"))
        elif "auto_run" in raw:
            auto_run = bool(raw.get("auto_run"))
        else:
            auto_run = False

        data_dir_val = col.get("data_dir") or raw.get("data_dir") or DEFAULT_COLLECTOR_DIR
        lookback_val = (
            sched.get("lookback_days")
            if "lookback_days" in sched
            else (col.get("lookback_days") if "lookback_days" in col else raw.get("lookback_days", 2))
        )
        collect_interval_val = (
            sched.get("collect_interval_minutes")
            if "collect_interval_minutes" in sched
            else (
                col.get("collect_interval_minutes")
                if "collect_interval_minutes" in col
                else raw.get("collect_interval_minutes", 30)
            )
        )
        summarize_interval_val = (
            sched.get("summarize_interval_minutes")
            if "summarize_interval_minutes" in sched
            else (
                col.get("summarize_interval_minutes")
                if "summarize_interval_minutes" in col
                else raw.get("summarize_interval_minutes", 120)
            )
        )

        return cls(
            data_dir=str(data_dir_val),
            cli_tool=str(summ.get("cli_tool") or DEFAULT_CLI_TOOL),
            model=str(summ.get("model") if "model" in summ else DEFAULT_CLI_MODEL),
            cli_cmd=str(summ.get("cli_cmd") or ""),
            timeout=float(summ.get("timeout", 120.0)),
            collect_interval_minutes=max(1, int(collect_interval_val)),
            summarize_interval_minutes=max(5, int(summarize_interval_val)),
            lookback_days=max(1, int(lookback_val)),
            enabled_agents=[str(x) for x in (srcs.get("enabled_agents") or cls().enabled_agents)],
            git_enabled=bool(srcs.get("git_enabled", True)),
            git_author=str(srcs.get("git_author") or ""),
            workspaces=[str(x) for x in (srcs.get("workspaces") or [])],
            auto_discover_workspaces=bool(srcs.get("auto_discover_workspaces", True)),
            doc_dirs=[str(x) for x in (srcs.get("doc_dirs") or [])],
            mcp_enabled=bool(srcs.get("mcp_enabled", False)),
            mcp_servers=[str(x) for x in (srcs.get("mcp_servers") or [])],
            owner_name=str(pers.get("owner_name") or "我"),
            role=str(pers.get("role") or "工程师"),
            reporting_style=str(
                pers.get("reporting_style") or "简洁、条理清晰、按项目分点汇总进展、关键结论与下一步"
            ),
            denied_path_patterns=[
                str(x) for x in (priv.get("denied_path_patterns") or DEFAULT_DENIED_PATH_PATTERNS)
            ],
            privacy_file=str(
                priv.get("privacy_file")
                or col.get("privacy_file")
                or raw.get("privacy_file")
                or DEFAULT_PRIVACY_FILE
            ),
            public_sandbox_dir=str(
                priv.get("public_sandbox_dir")
                or col.get("public_sandbox_dir")
                or raw.get("public_sandbox_dir")
                or DEFAULT_PUBLIC_SANDBOX_DIR
            ),
            console_enabled=console_enabled,
            console_privacy_mode=console_privacy_mode,
            auto_run=auto_run,
        )


def load_collector_config(path: Optional[str | Path] = None) -> CollectorConfig:
    cfg_path = Path(path).expanduser() if path else DEFAULT_CONFIG_PATH
    if not cfg_path.is_file():
        return CollectorConfig()
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return CollectorConfig()
    return CollectorConfig.from_dict(data)


def save_collector_config(cfg: CollectorConfig, path: Optional[str | Path] = None) -> Path:
    cfg_path = Path(path).expanduser() if path else DEFAULT_CONFIG_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        yaml.safe_dump(cfg.to_dict(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return cfg_path


def init_collector_config_from_scan(
    path: Optional[str | Path] = None,
    cli_tool: Optional[str] = None,
    model: Optional[str] = None,
) -> CollectorConfig:
    """One-click auto-discovery: detect installed agents, workspaces, and MCPs into collector.yaml."""
    snap = Scanner().discover()
    installed_collectors = [
        r.agent.collector_key
        for r in snap.agents
        if r.installed and r.agent.collector_key
    ]
    git_workspaces = [w.path for w in snap.workspaces if w.is_git][:20]
    mcp_names = list(dict.fromkeys(m.name for m in snap.mcp_servers))

    chosen_cli = cli_tool or DEFAULT_CLI_TOOL
    chosen_model = model if model is not None else (DEFAULT_CLI_MODEL if chosen_cli == "omp" else "")

    cfg = CollectorConfig(
        cli_tool=chosen_cli,
        model=chosen_model,
        enabled_agents=list(dict.fromkeys(installed_collectors)),
        workspaces=git_workspaces,
        mcp_enabled=False,
        mcp_servers=mcp_names,
    )
    save_collector_config(cfg, path)
    return cfg
