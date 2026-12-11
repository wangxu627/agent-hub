"""Upgraded local AI Agent, MCP server, and active workspace scanner."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from .models import (
    AgentDef,
    DiscoverySnapshot,
    Evidence,
    McpServerInfo,
    ScanResult,
    WorkspaceCandidate,
)

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None


AGENTS: tuple[AgentDef, ...] = (
    AgentDef(
        "claude_code",
        "Claude Code",
        "Anthropic",
        "CLI 编码助手",
        commands=("claude",),
        npm=("@anthropic-ai/claude-code",),
        config_dirs=(".claude",),
        config_files=(".claude.json",),
        vscode_ext=("anthropic.claude-code",),
        notes="终端编码 Agent，支持 MCP / Skills / Hooks。",
        collector_key="claude",
        cli_runner_key="claude",
    ),
    AgentDef(
        "codex",
        "OpenAI Codex CLI",
        "OpenAI",
        "CLI 编码助手",
        commands=("codex",),
        npm=("@openai/codex",),
        config_dirs=(".codex",),
        notes="OpenAI 终端编码 Agent，支持 exec / 交互两种模式。",
        collector_key="codex",
        cli_runner_key="codex",
    ),
    AgentDef(
        "omp",
        "Oh My Pi (OMP)",
        "oh-my-pi",
        "CLI 编码助手",
        commands=("omp",),
        npm=("@oh-my-pi/omp",),
        config_dirs=(".omp",),
        app_dirs=("omp",),
        notes="多模型终端编码 Agent（默认推荐汇总/问答 CLI 引擎）。",
        collector_key="omp",
        cli_runner_key="omp",
        default_model="dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017",
    ),
    AgentDef(
        "minimax_code",
        "MiniMax Code (mcode)",
        "MiniMax",
        "CLI 编码助手",
        commands=("mcode", "minimax", "mmax"),
        npm=("@minimax-ai/code",),
        config_dirs=(".minimax", ".minimax-code", ".minimax-agent-cn", ".minimax-computer-use"),
        app_dirs=("MiniMax Code", "MiniMax Inside Code", "MiniMax"),
        reg_keywords=("minimax",),
        notes="MiniMax 终端编码 Agent（v2 会话日志 + sqlite.db）。",
        collector_key="mcode",
        cli_runner_key="mcode",
    ),
    AgentDef(
        "antigravity",
        "Antigravity (agy)",
        "Google",
        "AI IDE / 编辑器",
        commands=("agy",),
        app_dirs=("antigravity", "agy"),
        config_dirs=(".antigravity", ".gemini/antigravity-cli", ".gemini"),
        reg_keywords=("antigravity",),
        notes="Google Antigravity IDE 与 agy CLI。",
        collector_key="agy",
        cli_runner_key="agy",
    ),
    AgentDef(
        "codebuddy",
        "CodeBuddy CLI / IDE",
        "Tencent",
        "CLI / AI IDE",
        commands=("codebuddy",),
        app_dirs=("CodeBuddy CN", "codebuddy"),
        config_dirs=(".codebuddy", ".codebuddycn", ".codebuddy-cn"),
        reg_keywords=("codebuddy",),
        notes="腾讯 CodeBuddy 命令行与 IDE 助手。",
        collector_key="codebuddy",
        cli_runner_key="codebuddy",
    ),
    AgentDef(
        "workbuddy",
        "WorkBuddy",
        "Tencent",
        "桌面 AI Agent",
        app_dirs=("WorkBuddy",),
        config_dirs=(".workbuddy", "WorkBuddy"),
        reg_keywords=("workbuddy",),
        notes="腾讯桌面 AI Agent 平台（workbuddy.db + projects/*.jsonl）。",
        collector_key="workbuddy",
    ),
    AgentDef(
        "zcode",
        "ZCode",
        "ZCode",
        "CLI / AI IDE",
        commands=("zcode",),
        config_dirs=(".zcode",),
        reg_keywords=("zcode",),
        notes="ZCode AI 编码助手（.zcode/cli/db/db.sqlite）。",
        collector_key="zcode",
        cli_runner_key="zcode",
    ),
    AgentDef(
        "copilot_cli",
        "GitHub Copilot CLI",
        "GitHub / Microsoft",
        "CLI 编码助手",
        commands=("copilot",),
        npm=("@github/copilot",),
        config_dirs=(".copilot",),
        notes="GitHub Copilot 命令行代理（session-store.db）。",
        collector_key="copilot",
        cli_runner_key="copilot",
    ),
    AgentDef(
        "gemini_cli",
        "Gemini CLI",
        "Google",
        "CLI 编码助手",
        commands=("gemini",),
        npm=("@google/gemini-cli",),
        config_dirs=(".gemini",),
        notes="Google Gemini 终端编码工具。",
        cli_runner_key="gemini",
    ),
    AgentDef(
        "opencode",
        "OpenCode",
        "opencode-ai",
        "CLI 编码助手",
        commands=("opencode",),
        npm=("opencode-ai",),
        config_dirs=(".opencode", ".config/opencode", ".local/share/opencode"),
        vscode_ext=("sst-dev.opencode",),
        notes="开源终端编码 Agent（opencode.db + 多 provider）。",
        collector_key="opencode",
        cli_runner_key="opencode",
    ),
    AgentDef(
        "aider",
        "Aider",
        "Aider AI",
        "CLI 编码助手",
        commands=("aider",),
        pip=("aider-chat",),
        config_files=(".aider.conf.yml", ".aider.conf.yaml"),
        notes="基于 Git diff 的配对编程 CLI。",
    ),
    AgentDef(
        "qwen_code",
        "Qwen Code",
        "Alibaba Cloud",
        "CLI 编码助手",
        commands=("qwen",),
        npm=("@qwen-code/qwen-code",),
        config_dirs=(".qwen",),
        notes="通义千问终端编码 Agent。",
    ),
    AgentDef(
        "kimi_cli",
        "Kimi CLI",
        "Moonshot AI",
        "CLI 编码助手",
        commands=("kimi",),
        npm=("@moonshot-ai/kimi-cli",),
        config_dirs=(".kimi",),
        notes="Moonshot Kimi 终端编码 Agent。",
    ),
    AgentDef(
        "t3code",
        "t3code",
        "t3",
        "CLI 编码助手",
        commands=("t3",),
        npm=("t3",),
        notes="t3 命令行工具 / 编码助手。",
    ),
    AgentDef(
        "cursor",
        "Cursor",
        "Anysphere",
        "AI IDE / 编辑器",
        commands=("cursor",),
        app_dirs=("Cursor", "cursor"),
        config_dirs=(".cursor",),
        reg_keywords=("cursor",),
        notes="AI 原生代码编辑器。",
    ),
    AgentDef(
        "windsurf",
        "Windsurf",
        "Codeium",
        "AI IDE / 编辑器",
        commands=("windsurf",),
        app_dirs=("Windsurf", "windsurf"),
        config_dirs=(".windsurf",),
        reg_keywords=("windsurf",),
        notes="Codeium 出品的 AI IDE。",
    ),
    AgentDef(
        "zed",
        "Zed",
        "Zed Industries",
        "AI IDE / 编辑器",
        commands=("zed",),
        app_dirs=("Zed",),
        config_dirs=(".zed",),
        reg_keywords=("zed",),
        notes="高性能编辑器，内置 AI 协作功能。",
    ),
    AgentDef(
        "cline",
        "Cline",
        "Cline",
        "IDE 扩展",
        vscode_ext=("saoudrizwan.claude-dev",),
        config_dirs=(".cline",),
        notes="VS Code 中的自主编码 Agent。",
    ),
    AgentDef(
        "continue",
        "Continue",
        "Continue.dev",
        "IDE 扩展",
        vscode_ext=("continue.continue",),
        config_dirs=(".continue",),
        notes="开源 AI 代码助手扩展。",
    ),
    AgentDef(
        "mimo_agent",
        "MiMo Agent",
        "Xiaomi",
        "IDE 扩展",
        vscode_ext=("mimo-agent.mimo-agent",),
        notes="小米 MiMo 编码 Agent 扩展。",
    ),
    AgentDef(
        "pixel_agents",
        "Pixel Agents",
        "社区",
        "IDE 扩展",
        vscode_ext=("pablodelucca.pixel-agents",),
        notes="VS Code 像素风 Agent 状态可视化扩展。",
    ),
    AgentDef(
        "claude_desktop",
        "Claude Desktop",
        "Anthropic",
        "桌面 AI 应用",
        app_dirs=("Claude",),
        roaming_dirs=("Claude",),
        reg_keywords=("claude",),
        notes="Claude 桌面客户端。",
    ),
    AgentDef(
        "anythingllm",
        "AnythingLLM",
        "Mintplex Labs",
        "桌面 AI 应用",
        app_dirs=("AnythingLLM",),
        config_dirs=(".anythingllm",),
        reg_keywords=("anythingllm",),
        notes="本地知识库 / RAG 桌面应用。",
    ),
    AgentDef(
        "chatbox",
        "Chatbox",
        "ChatboxAI",
        "桌面 AI 应用",
        app_dirs=("Chatbox",),
        reg_keywords=("chatbox",),
        notes="多模型桌面聊天客户端。",
    ),
    AgentDef(
        "deepseek_harness",
        "DeepSeek Harness",
        "DeepSeek",
        "桌面 AI 应用",
        app_dirs=("DeepSeek Harness",),
        reg_keywords=("deepseek",),
        notes="DeepSeek 桌面编码 / 助手程序。",
    ),
    AgentDef(
        "ollama",
        "Ollama",
        "Ollama",
        "本地模型运行时",
        commands=("ollama",),
        app_dirs=("Ollama",),
        config_dirs=(".ollama",),
        reg_keywords=("ollama",),
        notes="本地大模型运行时，常作为 Agent 的后端。",
    ),
    AgentDef(
        "cc_switch",
        "CC Switch",
        "社区",
        "辅助工具",
        app_dirs=("CC Switch",),
        reg_keywords=("cc switch",),
        notes="Claude Code / Codex 配置切换工具。",
    ),
)


VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.\-]+)?)")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _normalize_workspace_path(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith("file://"):
        parsed = urlparse(s)
        p = unquote(parsed.path)
        if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        s = p
    if s.startswith("\\\\?\\"):
        s = s[4:]
    try:
        return str(Path(s).resolve())
    except Exception:
        return os.path.normpath(s)


class Scanner:
    def __init__(self, home: Optional[Path] = None, skip_slow_env_probes: bool = False) -> None:
        self.home = home or Path.home()
        self.local = Path(os.environ.get("LOCALAPPDATA", self.home / "AppData" / "Local"))
        self.roaming = Path(os.environ.get("APPDATA", self.home / "AppData" / "Roaming"))
        self.pf = [
            Path(p)
            for p in (
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            )
            if p
        ]
        self._skip_slow_env_probes = skip_slow_env_probes
        self.npm_roots = self._npm_roots()
        self.pip_packages = {} if skip_slow_env_probes else self._pip_packages()
        self.registry = self._registry_apps()
        self.vscode_exts = self._vscode_extensions()
        self._version_cache: dict[str, tuple[str, str]] = {}

    @staticmethod
    def _run(cmd: list[str], timeout: int = 10) -> str:
        try:
            kwargs: dict = {
                "capture_output": True,
                "text": True,
                "timeout": timeout,
                "errors": "replace",
                "stdin": subprocess.DEVNULL,
            }
            if NO_WINDOW:
                kwargs["creationflags"] = NO_WINDOW
            p = subprocess.run(cmd, **kwargs)
            return (p.stdout or "") + "\n" + (p.stderr or "")
        except Exception:
            return ""

    def _extra_bin_dirs(self) -> list[Path]:
        bins = [
            self.home / ".local" / "bin",
            self.local / "omp",
            self.local / "agy" / "bin",
            self.local / "codebuddy" / "bin",
            self.local / "Programs" / "omp",
            self.local / "Programs" / "agy" / "bin",
            Path(r"C:\nvm4w\nodejs"),
            self.roaming / "npm",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
        ]
        return [b for b in bins if b.is_dir()]

    def _npm_roots(self) -> list[Path]:
        roots: list[Path] = []
        if not self._skip_slow_env_probes:
            out = self._run(["npm", "root", "-g"], timeout=10).strip().splitlines()
            for line in out:
                if line and Path(line.strip()).exists():
                    roots.append(Path(line.strip()))
        candidates = [
            self.roaming / "npm" / "node_modules",
            Path(r"C:\nvm4w\nodejs\node_modules"),
            self.home / ".nvm" / "nodejs" / "node_modules",
        ]
        nvm_home = os.environ.get("NVM_HOME")
        if nvm_home:
            candidates.append(Path(nvm_home) / "nodejs" / "node_modules")
        for base in (self.home / ".workbuddy" / "binaries" / "node" / "versions",):
            if base.is_dir():
                candidates.extend(base.glob("*/node_modules"))
        for c in candidates:
            if c.exists() and c not in roots:
                roots.append(c)
        return roots

    def _pip_packages(self) -> dict[str, str]:
        out = self._run([sys.executable, "-m", "pip", "list", "--format=freeze"], timeout=20)
        result: dict[str, str] = {}
        for line in out.splitlines():
            if "==" in line:
                name, ver = line.split("==", 1)
                result[name.strip().lower().replace("_", "-")] = ver.strip()
        return result

    def _registry_apps(self) -> dict[str, str]:
        if winreg is None:
            return {}
        result: dict[str, str] = {}
        locations = (
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        )
        for hive, sub in locations:
            try:
                key = winreg.OpenKey(hive, sub)
            except OSError:
                continue
            i = 0
            while True:
                try:
                    child = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    ck = winreg.OpenKey(key, child)
                    name, _ = winreg.QueryValueEx(ck, "DisplayName")
                    try:
                        loc, _ = winreg.QueryValueEx(ck, "InstallLocation")
                    except OSError:
                        loc = ""
                    result[str(name).lower()] = str(loc)
                    winreg.CloseKey(ck)
                except OSError:
                    pass
            winreg.CloseKey(key)
        return result

    def _vscode_extensions(self) -> dict[str, tuple[str, str]]:
        result: dict[str, tuple[str, str]] = {}
        bases = [
            self.home / ".vscode" / "extensions",
            self.home / ".vscode-insiders" / "extensions",
            self.home / ".cursor" / "extensions",
            self.home / ".windsurf" / "extensions",
        ]
        for base in bases:
            if not base.is_dir():
                continue
            for child in base.iterdir():
                if not child.is_dir():
                    continue
                m = re.match(r"^(.+?)-(\d+\.\d+\.\d+)(?:-.*)?$", child.name)
                if not m:
                    continue
                ext_id, ver = m.group(1).lower(), m.group(2)
                prev = result.get(ext_id)
                if prev is None or ver > prev[0]:
                    result[ext_id] = (ver, str(child))
        return result

    def _find_command(self, cmd: str) -> tuple[str, str]:
        found = shutil.which(cmd)
        if found:
            return found, "PATH"
        for bdir in self._extra_bin_dirs():
            for suffix in ("", ".exe", ".cmd", ".bat", ".ps1"):
                cand = bdir / (cmd + suffix)
                if cand.is_file():
                    return str(cand), "LocalBin"
        for root in self.npm_roots:
            bin_dir = root / ".bin"
            for suffix in ("", ".cmd", ".exe", ".ps1"):
                candidate = bin_dir / (cmd + suffix)
                if candidate.exists():
                    return str(candidate), "npm bin"
        return "", ""

    def _npm_pkg(self, pkg: str) -> tuple[str, str]:
        for root in self.npm_roots:
            manifest = root / pkg / "package.json"
            if manifest.is_file():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
                    return str(data.get("version", "")), str(root / pkg)
                except Exception:
                    return "", str(root / pkg)
        return "", ""

    def _app_dir(self, name: str) -> str:
        for base in [self.local / "Programs", self.local, *self.pf]:
            candidate = base / name
            if candidate.is_dir():
                return str(candidate)
        return ""

    def _command_version(self, cmd: str, path: str) -> tuple[str, str]:
        cache_key = cmd + "|" + path
        if cache_key in self._version_cache:
            return self._version_cache[cache_key]
        result = ("", "")
        if path and not self._skip_slow_env_probes:
            run_args = [path, "--version"]
            if os.name == "nt":
                ext = Path(path).suffix.lower()
                if ext in (".cmd", ".bat"):
                    run_args = ["cmd.exe", "/d", "/c", path, "--version"]
                elif ext == ".ps1":
                    run_args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path, "--version"]
            out = self._run(run_args, timeout=10)
            for line in out.splitlines():
                line = line.strip()
                if not line or "warning" in line.lower():
                    continue
                m = VERSION_RE.search(line)
                if m:
                    result = (m.group(1), f"{cmd} --version")
                    break
        self._version_cache[cache_key] = result
        return result

    def _exe_versions(self, paths: Iterable[str]) -> dict[str, str]:
        if sys.platform != "win32" or self._skip_slow_env_probes:
            return {}
        candidates: list[str] = []
        for p in paths:
            try:
                d = Path(p)
                if not d.is_dir():
                    continue
                for exe in d.glob("*.exe"):
                    name = exe.name.lower()
                    if name.startswith(("uninstall", "repair", "elevate", "update")):
                        continue
                    candidates.append(str(exe))
            except OSError:
                pass
        if not candidates:
            return {}
        candidates = candidates[:60]
        ps = (
            "$paths=@("
            + ",".join("'" + c.replace("'", "''") + "'" for c in candidates)
            + ");foreach($p in $paths){if(Test-Path -LiteralPath $p){"
            "$v=(Get-Item -LiteralPath $p).VersionInfo.ProductVersion;"
            "if($v){Write-Output ($p+'|'+$v)}}}"
        )
        out = self._run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=25)
        result: dict[str, str] = {}
        for line in out.splitlines():
            if "|" in line:
                path, ver = line.split("|", 1)
                result[path.strip()] = ver.strip()
        return result

    @staticmethod
    def _dir_mtime(paths: Iterable[str]) -> str:
        stamps = []
        for p in paths:
            try:
                stamps.append(Path(p).stat().st_mtime)
            except OSError:
                pass
        if not stamps:
            return ""
        return datetime.fromtimestamp(max(stamps)).strftime("%Y-%m-%d")

    def scan_one(self, agent: AgentDef) -> ScanResult:
        r = ScanResult(agent=agent)
        all_paths: list[str] = []

        for cmd in agent.commands:
            path, kind = self._find_command(cmd)
            if path:
                r.evidence.append(Evidence(kind or "命令", cmd, path))
                all_paths.append(path)
                if not r.command_path:
                    r.command_path = path

        for pkg in agent.npm:
            ver, path = self._npm_pkg(pkg)
            if path:
                r.evidence.append(Evidence("npm 包", pkg + (f"@{ver}" if ver else ""), path))
                all_paths.append(path)
                if not r.version:
                    r.version, r.version_source = ver, f"npm {pkg}"

        for pkg in agent.pip:
            key = pkg.lower().replace("_", "-")
            if key in self.pip_packages:
                ver = self.pip_packages[key]
                r.evidence.append(Evidence("pip 包", f"{pkg}=={ver}", ""))
                if not r.version:
                    r.version, r.version_source = ver, f"pip {pkg}"

        for rel in agent.config_dirs:
            p = self.home / rel
            if p.is_dir():
                r.evidence.append(Evidence("配置目录", rel, str(p)))
                all_paths.append(str(p))
        for rel in agent.roaming_dirs:
            p = self.roaming / rel
            if p.is_dir():
                r.evidence.append(Evidence("配置目录", rel, str(p)))
                all_paths.append(str(p))
        for rel in agent.config_files:
            p = self.home / rel
            if p.is_file():
                r.evidence.append(Evidence("配置文件", rel, str(p)))
                all_paths.append(str(p))

        for ext in agent.vscode_ext:
            hit = self.vscode_exts.get(ext.lower())
            if hit:
                ver, path = hit
                r.evidence.append(Evidence("编辑器扩展", f"{ext}@{ver}", path))
                all_paths.append(path)
                if not r.version:
                    r.version, r.version_source = ver, f"扩展 {ext}"

        for name in agent.app_dirs:
            path = self._app_dir(name)
            if path:
                r.evidence.append(Evidence("安装目录", name, path))
                all_paths.append(path)

        for keyword in agent.reg_keywords:
            for display_name, loc in self.registry.items():
                if keyword in display_name:
                    r.evidence.append(Evidence("注册表", display_name, loc))
                    if loc:
                        all_paths.append(loc)
                    break

        if not r.version:
            for cmd in agent.commands:
                path, _ = self._find_command(cmd)
                if path:
                    ver, src = self._command_version(cmd, path)
                    if ver:
                        r.version, r.version_source = ver, src
                        break

        r.paths = list(dict.fromkeys(all_paths))
        r.updated = self._dir_mtime(r.paths)
        r.installed = bool(r.evidence)
        return r

    def scan_all(self) -> list[ScanResult]:
        results = [self.scan_one(a) for a in AGENTS]
        exe_versions = self._exe_versions(
            e.path for r in results for e in r.evidence if e.kind == "安装目录"
        )
        for r in results:
            if r.version:
                continue
            for e in r.evidence:
                if e.kind != "安装目录":
                    continue
                hits = [v for p, v in exe_versions.items() if Path(p).parent == Path(e.path)]
                if hits:
                    r.version, r.version_source = hits[0], "EXE 版本信息"
                    break
        return results

    def scan_mcp_servers(self) -> list[McpServerInfo]:
        """Discover configured MCP servers across local AI tools without reading secrets."""
        servers: list[McpServerInfo] = []
        seen: set[tuple[str, str]] = set()

        json_configs = [
            ("omp", self.home / ".omp" / "agent" / "mcp.json"),
            ("claude", self.home / ".claude.json"),
            ("claude", self.home / ".claude" / "settings.json"),
            ("mcode", self.home / ".minimax" / "mcp.json"),
            ("workbuddy", self.home / ".workbuddy" / "mcp.json"),
            ("codebuddy", self.home / ".codebuddy" / "mcp.json"),
            ("copilot", self.home / ".copilot" / "mcp-config.json"),
            ("opencode", self.home / ".config" / "opencode" / "opencode.json"),
            ("cursor", self.home / ".cursor" / "mcp.json"),
        ]
        for source_agent, cfg_path in json_configs:
            if not cfg_path.is_file():
                continue
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            raw_servers = (
                data.get("mcpServers")
                or data.get("mcp_servers")
                or data.get("servers")
                or data.get("mcp")
                or {}
            )
            if not isinstance(raw_servers, dict):
                continue
            for name, spec in raw_servers.items():
                if not isinstance(spec, dict):
                    continue
                transport = str(spec.get("type") or ("http" if spec.get("url") else "stdio"))
                cmd_val = spec.get("command")
                if isinstance(cmd_val, list):
                    cmd_str = " ".join(str(x) for x in cmd_val[:3])
                else:
                    cmd_str = str(cmd_val or "")
                target = str(spec.get("url") or cmd_str or "")
                key = (source_agent, str(name))
                if key not in seen:
                    seen.add(key)
                    servers.append(
                        McpServerInfo(
                            name=str(name),
                            source_agent=source_agent,
                            config_path=str(cfg_path),
                            transport=transport,
                            target=target,
                        )
                    )

        codex_toml = self.home / ".codex" / "config.toml"
        if codex_toml.is_file():
            try:
                text = codex_toml.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r"^\s*\[mcp_servers\.([^\]]+)\]", text, re.MULTILINE):
                    raw_name = m.group(1).strip()
                    name = raw_name if raw_name.startswith(('"', "'")) else raw_name.split(".")[0]
                    name = name.strip("\"'")
                    if not name:
                        continue
                    key = ("codex", name)
                    if key not in seen:
                        seen.add(key)
                        servers.append(
                            McpServerInfo(
                                name=name,
                                source_agent="codex",
                                config_path=str(codex_toml),
                                transport="toml",
                                target="",
                            )
                        )
            except Exception:
                pass

        return servers

    def scan_recent_workspaces(self, limit: int = 30) -> list[WorkspaceCandidate]:
        """Discover real existing local project directories & Git repos from local agent histories."""
        by_path: Dict[str, WorkspaceCandidate] = {}

        def _add(raw_path: str, source: str, ts: float = 0.0) -> None:
            if not raw_path:
                return
            norm = _normalize_workspace_path(raw_path)
            if not norm:
                return
            low = norm.lower().replace("\\", "/")
            # Skip temp/runtime/home-root noise
            if any(seg in low for seg in ("/appdata/local/temp", "/.agenthub/collector/runtime", "orca-acp-tool-free-run")):
                return
            p = Path(norm)
            if _normalize_workspace_path(str(self.home)).lower() == norm.lower():
                return
            if not p.is_dir():
                return
            # Normalize timestamps > 1e11 (ms -> s)
            ts_sec = ts / 1000.0 if ts > 1e11 else float(ts)
            cand = by_path.get(norm)
            if cand is None:
                is_git = (p / ".git").exists()
                cand = WorkspaceCandidate(
                    path=norm,
                    name=p.name or norm,
                    is_git=is_git,
                    sources=[source],
                    last_seen_ts=ts_sec,
                )
                by_path[norm] = cand
            else:
                if source not in cand.sources:
                    cand.sources.append(source)
                if ts_sec > cand.last_seen_ts:
                    cand.last_seen_ts = ts_sec

        # 1. WorkBuddy SQLite workspaces + sessions
        wb_db = self.home / ".workbuddy" / "workbuddy.db"
        if wb_db.is_file():
            con = None
            try:
                con = sqlite3.connect(wb_db.resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    for path_val, ts_val in con.execute("SELECT path, last_opened_at FROM workspaces ORDER BY last_opened_at DESC LIMIT 30"):
                        _add(str(path_val or ""), "workbuddy", float(ts_val or 0))
                except Exception:
                    pass
                try:
                    for cwd_val, ts_val in con.execute("SELECT cwd, updated_at FROM sessions WHERE cwd != '' ORDER BY updated_at DESC LIMIT 30"):
                        _add(str(cwd_val or ""), "workbuddy", float(ts_val or 0))
                except Exception:
                    pass
            except Exception:
                pass
            finally:
                if con is not None:
                    con.close()

        # 2. Codex state_5.sqlite threads
        cdx_db = self.home / ".codex" / "state_5.sqlite"
        if cdx_db.is_file():
            try:
                con = sqlite3.connect(f"file:{cdx_db.as_posix()}?mode=ro", uri=True)
                for cwd_val, ts_val in con.execute("SELECT cwd, updated_at_ms FROM threads WHERE cwd != '' ORDER BY updated_at_ms DESC LIMIT 40"):
                    _add(str(cwd_val or ""), "codex", float(ts_val or 0))
                con.close()
            except Exception:
                pass

        # 3. MiniMax v2 runtime-state.sqlite
        mm_db = self.home / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"
        if mm_db.is_file():
            try:
                con = sqlite3.connect(f"file:{mm_db.as_posix()}?mode=ro", uri=True)
                for ws_val, ts_val in con.execute("SELECT workspace_dir, updated_at_ms FROM local_runtime_sessions WHERE workspace_dir != '' ORDER BY updated_at_ms DESC LIMIT 40"):
                    _add(str(ws_val or ""), "mcode", float(ts_val or 0))
                con.close()
            except Exception:
                pass

        # 4. Antigravity conversation_summaries.db
        ag_db = self.home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
        if ag_db.is_file():
            try:
                con = sqlite3.connect(f"file:{ag_db.as_posix()}?mode=ro", uri=True)
                for uris_raw, ts_raw in con.execute("SELECT workspace_uris, last_modified_time FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 40"):
                    if not uris_raw:
                        continue
                    try:
                        uris = json.loads(uris_raw)
                    except Exception:
                        uris = []
                    ts_val = 0.0
                    if ts_raw:
                        try:
                            ts_val = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).timestamp()
                        except Exception:
                            pass
                    if isinstance(uris, list):
                        for u in uris:
                            _add(str(u), "agy", ts_val)
                con.close()
            except Exception:
                pass

        # 5. ZCode db.sqlite
        zc_db = self.home / ".zcode" / "cli" / "db" / "db.sqlite"
        if zc_db.is_file():
            try:
                con = sqlite3.connect(f"file:{zc_db.as_posix()}?mode=ro", uri=True)
                for dir_val, ts_val in con.execute("SELECT directory, time_updated FROM session WHERE directory != '' ORDER BY time_updated DESC LIMIT 30"):
                    _add(str(dir_val or ""), "zcode", float(ts_val or 0))
                con.close()
            except Exception:
                pass

        # 6. Claude history.jsonl
        cl_hist = self.home / ".claude" / "history.jsonl"
        if cl_hist.is_file():
            try:
                lines = cl_hist.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
                for ln in lines:
                    try:
                        obj = json.loads(ln)
                        _add(str(obj.get("project") or ""), "claude", float(obj.get("timestamp") or 0))
                    except Exception:
                        continue
            except Exception:
                pass

        # 7. CodeBuddy history.jsonl
        cb_hist = self.home / ".codebuddy" / "history.jsonl"
        if cb_hist.is_file():
            try:
                for ln in cb_hist.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
                    try:
                        obj = json.loads(ln)
                        _add(str(obj.get("project") or ""), "codebuddy", float(obj.get("timestamp") or 0))
                    except Exception:
                        continue
            except Exception:
                pass

        # 8. OMP sessions header lines (last 20 files)
        omp_dir = self.home / ".omp" / "agent" / "sessions"
        if omp_dir.is_dir():
            try:
                files = sorted(omp_dir.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
                for f in files:
                    with f.open("r", encoding="utf-8", errors="replace") as fh:
                        for _ in range(5):
                            ln = fh.readline()
                            if not ln:
                                break
                            try:
                                obj = json.loads(ln)
                                if obj.get("type") == "session" and obj.get("cwd"):
                                    _add(str(obj["cwd"]), "omp", f.stat().st_mtime)
                                    break
                            except Exception:
                                continue
            except Exception:
                pass

        # 9. GitHub Copilot CLI session-store.db
        cp_db = self.home / ".copilot" / "session-store.db"
        if cp_db.is_file():
            con = None
            try:
                con = sqlite3.connect(cp_db.resolve().as_uri() + "?mode=ro", uri=True)
                for cwd_val, ts_raw in con.execute(
                    "SELECT cwd, updated_at FROM sessions WHERE cwd != '' ORDER BY updated_at DESC LIMIT 30"
                ):
                    ts_val = 0.0
                    if ts_raw:
                        try:
                            ts_val = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).timestamp()
                        except Exception:
                            pass
                    _add(str(cwd_val or ""), "copilot", ts_val)
            except Exception:
                pass
            finally:
                if con is not None:
                    con.close()

        # 10. OpenCode opencode.db
        for oc_db in (
            self.home / ".local" / "share" / "opencode" / "opencode.db",
            self.home / ".opencode" / "opencode.db",
        ):
            if oc_db.is_file():
                con = None
                try:
                    con = sqlite3.connect(oc_db.resolve().as_uri() + "?mode=ro", uri=True)
                    for dir_val, ts_val in con.execute(
                        "SELECT directory, time_updated FROM session WHERE time_archived IS NULL AND directory != '' ORDER BY time_updated DESC LIMIT 30"
                    ):
                        _add(str(dir_val or ""), "opencode", float(ts_val or 0))
                except Exception:
                    pass
                finally:
                    if con is not None:
                        con.close()
                break

        items = sorted(by_path.values(), key=lambda w: (w.is_git, w.last_seen_ts), reverse=True)
        return items[:limit]

    def discover(self) -> DiscoverySnapshot:
        return DiscoverySnapshot(
            agents=self.scan_all(),
            mcp_servers=self.scan_mcp_servers(),
            workspaces=self.scan_recent_workspaces(),
            scanned_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )


def print_scan(snapshot: DiscoverySnapshot, as_json: bool = False, show_discover: bool = False) -> None:
    if as_json:
        print(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2))
        return

    found = [r for r in snapshot.agents if r.installed]
    collectors = [r for r in found if r.supports_collection]
    print(f"检测的 Agent 数量: {len(snapshot.agents)} | 已安装: {len(found)} | 支持记忆采集: {len(collectors)}\n")
    print(f"{'名称':<24}{'类型':<16}{'状态':<10}{'采集':<8}{'版本':<14}{'来源'}")
    print("-" * 98)
    for r in snapshot.agents:
        status = "已安装" if r.installed else "未检测到"
        col_mark = r.agent.collector_key or "—"
        print(f"{r.agent.name:<24}{r.agent.category:<16}{status:<10}{col_mark:<8}{(r.version or '—'):<14}{r.sources}")

    if show_discover:
        print(f"\n发现已配置 MCP Server ({len(snapshot.mcp_servers)}):")
        for m in snapshot.mcp_servers:
            print(f"  - [{m.source_agent}] {m.name} ({m.transport}) -> {m.target}")
        print(f"\n发现最近活跃工作区 ({len(snapshot.workspaces)}):")
        for w in snapshot.workspaces[:15]:
            git_tag = "[Git]" if w.is_git else "[Dir]"
            print(f"  - {git_tag} {w.path}  (来自: {', '.join(w.sources)})")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="扫描本机已安装 AI Agent、MCP 与活跃工作区")
    parser.add_argument("--scan", action="store_true", help="输出 Agent 扫描表格")
    parser.add_argument("--discover", action="store_true", help="额外输出 MCP 与最近活跃仓库")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出完整扫描结果")
    args = parser.parse_args(argv)

    snap = Scanner().discover()
    print_scan(snap, as_json=args.json, show_discover=args.discover or not args.scan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
