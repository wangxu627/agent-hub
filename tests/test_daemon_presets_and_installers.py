# 文件用途：校验 grok/muse 预设、{prompt_file} 清理，以及免 Clone 安装脚本语法。
# 主要内容：主人/同事命令构造、沙盒环境裁剪、--agent-config 回退、Route A 安装器不变量、bash -n 与 PowerShell AST。

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon.agent_daemon import (
    CLI_READONLY_PRESETS,
    CLI_TOOL_PRESETS,
    CLIAdapter,
    ExecutionFailure,
    parse_args_with_config,
    select_cli_command,
)
from daemon.sandbox_runner import VERIFIED_COLLEAGUE_TOOLS, SandboxRunner

ROOT = Path(__file__).resolve().parents[1]
PROMPT_MARKER = '第一行 "双引号" 与 `反引号`\n第二行 \'单引号\' 结束'


def _owner_caller() -> Dict[str, Any]:
    """构造主人调用者，供私聊档位走全权限预设。"""
    return {
        "sender_id": "user-owner",
        "sender_name": "Owner",
        "sender_kind": "human",
        "is_owner": True,
        "owner_id": "user-owner",
        "owner_name": "Owner",
    }


def _colleague_caller() -> Dict[str, Any]:
    """构造同事调用者，供只读沙盒档位。"""
    return {
        "sender_id": "user-alice",
        "sender_name": "Alice",
        "sender_kind": "human",
        "is_owner": False,
        "owner_id": "user-owner",
        "owner_name": "Owner",
    }


def _private_audience() -> Dict[str, Any]:
    """主人私聊受众，避免被降级到同事公开档。"""
    return {"has_non_owner": False, "disclosure_scope": "owner_private"}


def _public_audience() -> Dict[str, Any]:
    """公开群受众，同事与主人在群内都应走只读预设。"""
    return {"has_non_owner": True, "disclosure_scope": "colleague_public"}


def _message(content: str, sender_id: str = "user-owner") -> Dict[str, Any]:
    """构造一条不含写操作关键词的触发消息。"""
    return {
        "id": 1,
        "seq": 1,
        "sender_id": sender_id,
        "sender_name": "Owner" if sender_id == "user-owner" else "Alice",
        "sender_kind": "human",
        "content": content,
    }


async def _run_prompt_file(
    adapter: CLIAdapter,
    *,
    caller: Dict[str, Any],
    audience: Dict[str, Any],
    fake_mode: str,
    sink: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """用假 CLI 跑一次 generate_reply，并记录临时文件在执行期间的内容。

    fake_mode 为 ok / exit / raise。异常抛出前先把记录写入 sink，便于断言清理。
    """
    recorded: Dict[str, Any] = sink if sink is not None else {}

    async def fake_exec(
        resolved_exe: str,
        extra_args: List[str],
        stdin_bytes: Optional[bytes],
        env: Dict[str, str],
        cwd_override: Optional[str] = None,
        progress_cb: Any = None,
        forward_stderr: bool = True,
        argv_wrapper: Any = None,
    ) -> tuple[int, str, str]:
        del resolved_exe, cwd_override, progress_cb, forward_stderr, argv_wrapper
        recorded["args"] = list(extra_args)
        recorded["stdin"] = stdin_bytes
        recorded["env"] = dict(env)
        path = extra_args[extra_args.index("--prompt-file") + 1]
        recorded["path"] = path
        recorded["existed"] = os.path.isfile(path)
        recorded["text"] = Path(path).read_text(encoding="utf-8")
        if fake_mode == "raise":
            raise RuntimeError("fake cli crashed")
        if fake_mode == "exit":
            return 3, "", "fake failure"
        return 0, "ok-reply", ""

    adapter._exec_subprocess = fake_exec  # type: ignore[method-assign]
    room = {"id": "general", "name": "综合协作群"}
    message = _message(PROMPT_MARKER, sender_id=str(caller["sender_id"]))
    reply = await adapter.generate_reply(
        {"id": "agent-x", "handle": "bot", "display_name": "Bot", "owner_id": "user-owner"},
        room,
        message,
        [message],
        caller=caller,
        audience=audience,
    )
    recorded["reply"] = reply
    return recorded


def test_prompt_file_writes_multiline_quotes_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """主人档位把带引号和反引号的多行 Prompt 写入临时文件，成功后必须删除。"""
    monkeypatch.setattr("shutil.which", lambda exe, path=None: str(tmp_path / exe))
    adapter = CLIAdapter(
        cmd_template=CLI_TOOL_PRESETS["grok"],
        tool_label="grok",
        timeout=10,
        cwd=str(tmp_path),
        enable_session=False,
    )
    recorded = asyncio.run(
        _run_prompt_file(adapter, caller=_owner_caller(), audience=_private_audience(), fake_mode="ok")
    )
    assert recorded["existed"] is True
    assert PROMPT_MARKER in recorded["text"]
    assert "`反引号`" in recorded["text"]
    assert recorded["stdin"] is None
    assert "--always-approve" in recorded["args"]
    assert recorded["path"] in recorded["args"]
    assert not os.path.exists(recorded["path"])
    assert "scratch" not in Path(recorded["path"]).parts


@pytest.mark.parametrize("fake_mode", ["exit", "raise"])
def test_prompt_file_cleaned_up_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_mode: str
) -> None:
    """假 CLI 非零退出或抛异常后，临时文件仍要被 finally 删除。"""
    monkeypatch.setattr("shutil.which", lambda exe, path=None: str(tmp_path / exe))
    adapter = CLIAdapter(
        cmd_template='muse exec --yolo --prompt-file "{prompt_file}"',
        tool_label="muse",
        timeout=10,
        cwd=str(tmp_path),
        enable_session=False,
    )
    holder: Dict[str, Any] = {}

    async def run() -> None:
        # 异常会中断返回值，路径先记到外部容器再断言清理。
        try:
            await _run_prompt_file(
                adapter,
                caller=_owner_caller(),
                audience=_private_audience(),
                fake_mode=fake_mode,
                sink=holder,
            )
        except ExecutionFailure:
            return
        raise AssertionError("expected ExecutionFailure")

    asyncio.run(run())
    assert holder["existed"] is True
    assert PROMPT_MARKER in holder["text"]
    assert not os.path.exists(holder["path"])


def test_colleague_prompt_file_uses_scratch_and_readonly_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同事档位把 Prompt 写入沙盒 scratch，并使用 muse 只读旗标。"""
    monkeypatch.setattr("shutil.which", lambda exe, path=None: str(tmp_path / exe))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")
    monkeypatch.setenv("XAI_API_KEY", "xai-should-strip")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_strip")
    adapter = CLIAdapter(
        cmd_template=CLI_TOOL_PRESETS["muse"],
        tool_label="muse",
        timeout=10,
        cwd=str(tmp_path),
        enable_session=False,
        public_sandbox_dir=str(tmp_path / "sandbox"),
    )
    recorded = asyncio.run(
        _run_prompt_file(adapter, caller=_colleague_caller(), audience=_public_audience(), fake_mode="ok")
    )
    assert "--disable-write" in recorded["args"]
    assert "--disable-shell" in recorded["args"]
    assert "--yolo" not in recorded["args"]
    assert Path(recorded["path"]).parent.name == "scratch"
    assert recorded["env"].get("ANTHROPIC_API_KEY") == "anthropic-test"
    assert "XAI_API_KEY" not in recorded["env"]
    assert "GITHUB_TOKEN" not in recorded["env"]
    assert not os.path.exists(recorded["path"])


def test_grok_muse_presets_and_sandbox_env(tmp_path: Path) -> None:
    """主人与同事档位的命令模板，以及 SandboxRunner 白名单和环境裁剪。"""
    assert CLI_TOOL_PRESETS["grok"] == 'grok --always-approve --prompt-file "{prompt_file}"'
    assert CLI_TOOL_PRESETS["muse"] == 'muse exec --yolo --prompt-file "{prompt_file}"'
    assert "disallowed-tools" in CLI_READONLY_PRESETS["grok"]
    assert "--disable-web-tools" in CLI_READONLY_PRESETS["muse"]
    assert select_cli_command("grok", None, "owner", "readonly") == (CLI_TOOL_PRESETS["grok"], "owner")
    assert select_cli_command("muse", None, "colleague", "readonly") == (
        CLI_READONLY_PRESETS["muse"],
        "colleague:readonly_sandbox",
    )
    assert VERIFIED_COLLEAGUE_TOOLS["grok"] == "zero_tools"
    assert VERIFIED_COLLEAGUE_TOOLS["muse"] == "zero_tools"

    grok = SandboxRunner(
        str(tmp_path / "sandbox"),
        "grok",
        isolated_root=str(tmp_path / "grok-iso"),
        source_env={
            "PATH": "/usr/bin",
            "XAI_API_KEY": "xai",
            "GROK_API_KEY": "grok",
            "OPENAI_API_KEY": "oa",
            "OPENAI_BASE_URL": "https://example.invalid",
            "ANTHROPIC_API_KEY": "strip-me",
            "GITHUB_TOKEN": "nope",
        },
    )
    grok.verify_isolation()
    grok_env = grok.build_sanitized_env()
    assert grok_env["XAI_API_KEY"] == "xai"
    assert grok_env["GROK_API_KEY"] == "grok"
    assert grok_env["OPENAI_API_KEY"] == "oa"
    assert "ANTHROPIC_API_KEY" not in grok_env
    assert "GITHUB_TOKEN" not in grok_env

    muse = SandboxRunner(
        str(tmp_path / "sandbox"),
        "muse",
        isolated_root=str(tmp_path / "muse-iso"),
        source_env={
            "PATH": "/usr/bin",
            "ANTHROPIC_API_KEY": "anthropic",
            "ANTHROPIC_BASE_URL": "https://anthropic.invalid",
            "OPENAI_API_KEY": "oa",
            "XAI_API_KEY": "strip-me",
            "AWS_SECRET_ACCESS_KEY": "strip-me",
        },
    )
    muse.verify_isolation()
    muse_env = muse.build_sanitized_env()
    assert muse_env["ANTHROPIC_API_KEY"] == "anthropic"
    assert muse_env["OPENAI_API_KEY"] == "oa"
    assert "XAI_API_KEY" not in muse_env
    assert "AWS_SECRET_ACCESS_KEY" not in muse_env


def test_agent_config_yaml_supplies_startup_without_cli_token(tmp_path: Path) -> None:
    """--agent-config 单独提供 hub_url、token、cli_tool 与 no_collector；命令行显式参数优先。"""
    cfg = tmp_path / "bot.yaml"
    cfg.write_text(
        "\n".join(
            [
                "hub_url: ws://127.0.0.1:9999/ws/agent",
                "token: agt_from_yaml_only",
                "adapter: cli",
                "cli_tool: grok",
                "cursor_file: ~/.agenthub/cursors/cursor_demo.json",
                "no_collector: true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    ns = parse_args_with_config(["--agent-config", str(cfg)])
    assert ns.hub == "ws://127.0.0.1:9999/ws/agent"
    assert ns.token == "agt_from_yaml_only"
    assert ns.adapter == "cli"
    assert ns.cli_tool == "grok"
    assert ns.no_collector is True
    assert ns.cursor_file.endswith(os.path.join(".agenthub", "cursors", "cursor_demo.json"))
    assert not str(ns.cursor_file).startswith("~")

    overridden = parse_args_with_config(
        ["--agent-config", str(cfg), "--hub", "ws://cli-override/ws/agent", "--token", "agt_cli_wins", "--cli-tool", "muse"]
    )
    assert overridden.hub == "ws://cli-override/ws/agent"
    assert overridden.token == "agt_cli_wins"
    assert overridden.cli_tool == "muse"
    assert overridden.no_collector is True


def _find_posix_shell() -> Optional[str]:
    """查找可用于 sh -n 的 bash 或 sh。找不到时返回 None。

    Windows 上优先 Git Bash。System32 的 bash.exe 是 WSL 入口，不接受 Windows 路径。
    """
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\Program Files\Git\bin\sh.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if not found:
            continue
        if os.name == "nt" and "system32" in found.lower():
            continue
        return found
    return None


def test_install_daemon_sh_placeholders_and_syntax() -> None:
    """安装脚本必须保留 WP-1 占位符与 Route A 不变量，并通过 bash -n。"""
    script = ROOT / "scripts" / "install_daemon.sh"
    assert b"\r" not in script.read_bytes(), "install_daemon.sh 必须使用 LF 换行符"
    text = script.read_text(encoding="utf-8")
    required = [
        'HUB_URL="${AGENTHUB_URL:-__AGENTHUB_BASE_URL__}"',
        'ONBOARD_CODE="${AGENTHUB_ONBOARD_CODE:-__ONBOARD_CODE__}"',
        'CLI_TOOL="${AGENTHUB_TOOL:-__CLI_TOOL__}"',
        'INSTALL_SERVICE="${AGENTHUB_SERVICE:-__INSTALL_SERVICE__}"',
        'NO_COLLECTOR="${AGENTHUB_NO_COLLECTOR:-__NO_COLLECTOR__}"',
        "/install/daemon-bundle.tar.gz",
        "/install/bot_cli.py",
        "uv sync",
        "/api/onboard/",
        "/exchange",
        "chmod 600",
        "agenthub-bot",
        "launchctl unload",
        "launchctl load -w",
        "RunAtLoad",
        "KeepAlive",
        "systemctl --user",
        "nohup",
        ".pid",
        "/api/bot/v1/whoami",
        "ws_online",
        "--agent-config",
        "已实时连入 AgentHub 并由后台常驻守护！",
        "runtime/current",
        "active.json",
        "versions",
        "If-None-Match",
        "ETag",
        "reload.trigger",
        "python -m daemon.cli",
        "~/.local/bin/agenthub",
        "fun.agenthub.supervisor",
        "agenthub-supervisor.service",
    ]
    for token in required:
        assert token in text
    shell = _find_posix_shell()
    if shell is None:
        pytest.skip("本机没有 bash/sh，跳过 -n 语法检查")
    proc = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_install_daemon_ps1_placeholders_and_ast() -> None:
    """PowerShell 安装脚本必须保留占位符与 Route A 不变量，且 Parser.ParseFile 报告 0 个语法错误。"""
    script = ROOT / "scripts" / "install_daemon.ps1"
    text = script.read_text(encoding="utf-8")
    required = [
        "__AGENTHUB_BASE_URL__",
        "__ONBOARD_CODE__",
        "__CLI_TOOL__",
        "__INSTALL_SERVICE__",
        "__NO_COLLECTOR__",
        "conhost.exe",
        "--headless",
        "conhost.exe --headless",
        "<LogonTrigger>",
        "<LogonType>InteractiveToken</LogonType>",
        "<RunLevel>LeastPrivilege</RunLevel>",
        "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
        "<StartWhenAvailable>true</StartWhenAvailable>",
        "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>",
        "schtasks",
        "icacls",
        "/inheritance:r",
        "${env:USERNAME}:(R,W)",
        "agenthub-bot.cmd",
        "/api/bot/v1/whoami",
        "ws_online",
        "--agent-config",
        "已实时连入 AgentHub 并由后台常驻守护！",
        "daemon-bundle.tar.gz",
        "uv",
        "active.json",
        "versions",
        "If-None-Match",
        "ETag",
        "reload.trigger",
        "agenthub.cmd",
        "AgentHub-Host",
        "python -m daemon.cli",
    ]
    for token in required:
        assert token in text
    # 不得无条件删除可能被 Bot #1 锁住的 runtime\\current。
    assert "Remove-Item -LiteralPath $Current -Recurse -Force" not in text
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        pytest.skip("本机没有 PowerShell/pwsh，跳过 AST 语法检查")
    # -Command 会吃掉后续参数，路径必须写进命令字符串，不能依赖 $args。
    quoted = str(script).replace("'", "''")
    checker = (
        f"$path = '{quoted}'; "
        "$tokens = $null; $errors = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.ToString() }; exit 1 }; "
        "exit 0"
    )
    proc = subprocess.run(
        [powershell, "-NoProfile", "-Command", checker],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
