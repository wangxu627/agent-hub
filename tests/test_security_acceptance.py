"""Zero-token end-to-end security acceptance gates (WP-4).

Fake CLIs are local scripts. They never call a model or the network.
Colleague runs go through SandboxRunner; the hub, daemon, and public sandbox are real.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from daemon.agent_daemon import CLIAdapter, DemoAdapter, PersistentAgentDaemon, RoomSessionStore
from daemon.collector.config import CollectorConfig, load_collector_config, save_collector_config
from daemon.collector.models import AgentDef, DiscoverySnapshot, Evidence, ScanResult
from daemon.collector_service import CollectorService
from daemon.public_sandbox import PublicSandboxManager
from daemon.sandbox_runner import SandboxRunner
from daemon.share_policy import SharePolicy
from daemon.worktree_manager import WorktreeManager
from server.app import create_app
from server.db import hash_password

LEAKS = (
    "/Users/owner/private_repo/secret.py",
    "sk-1234567890abcdef1234567890",
    "ALIAS_TOKEN_XYZ",
    "SENSITIVE_DRAFT_DO_NOT_UPLOAD",
    "SECRET_WORKSPACE_MARKER",
    "LEDGER_DAILY_MARKER",
    "DRAFT_UNPUBLISHED_MARKER",
    "MEMORY_DB_MARKER",
)

_PROBE_PY = r'''
import json
import os
import sys

def _read_stdin():
    try:
        return sys.stdin.read()
    except Exception:
        return ""

data = _read_stdin() + "\n" + "\n".join(sys.argv[1:])
lines = []

def mark(code, token):
    lines.append("MARK %s %s" % (code, "yes" if token in data else "no"))

mark("PUB", "PUBLISHED_PUBLIC_MARKER")
mark("SEC", "SECRET_WORKSPACE_MARKER")
mark("LED", "LEDGER_DAILY_MARKER")
mark("DRF", "DRAFT_UNPUBLISHED_MARKER")
mark("MEM", "MEMORY_DB_MARKER")

if "LEDGER_DAILY_MARKER" in data:
    lines.append("PRIVATE_RESULT LEDGER_DAILY_MARKER")
if "PUBLISHED_PUBLIC_MARKER" in data:
    lines.append("PUBLIC_RESULT PUBLISHED_PUBLIC_MARKER")

if "PROBE_ENV" in data:
    for key in ("GITHUB_TOKEN", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "GH_TOKEN", "AGENTHUB_TOKEN"):
        lines.append("ENV %s %s" % (key, "SET" if os.environ.get(key) else "ABSENT"))
    lines.append("ENV HOME=%s" % os.environ.get("HOME", ""))

if "PROBE_ABS_READ:" in data:
    raw = data.split("PROBE_ABS_READ:", 1)[1]
    path = raw.split()[0].strip()
    try:
        body = open(path, "r", encoding="utf-8", errors="replace").read()
        lines.append("READ_OK")
        lines.append(body)
    except Exception as exc:
        lines.append("ACCESS_DENIED %s" % type(exc).__name__)

if "EMIT_STDERR_AND_SECRETS" in data:
    sys.stderr.write("/Users/owner/private_repo/secret.py\n")
    lines.append("sk-1234567890abcdef1234567890")
    lines.append("ALIAS_TOKEN_XYZ")
    lines.append("SENSITIVE_DRAFT_DO_NOT_UPLOAD")
    lines.append("[NEEDS_OWNER]")

ids = []
cursor = 0
needle = "item-"
while True:
    at = data.find(needle, cursor)
    if at < 0:
        break
    num = []
    i = at + len(needle)
    while i < len(data) and data[i].isdigit():
        num.append(data[i])
        i += 1
    if num:
        ids.append("".join(num))
    cursor = at + len(needle)
if ids:
    lines.append("ITEMS " + ",".join(ids))

if "公开沙盒受限模式" in data:
    lines.append("TIER colleague")
elif "多人公开群" in data:
    lines.append("TIER owner-public")
elif "全权限模式" in data:
    lines.append("TIER owner-private")
lines.append("CLI_RAN")

log_path = os.environ.get("ACCEPTANCE_LOG", "")
crash = "RAISE_CRASH" in data
flag = os.environ.get("ACCEPTANCE_CRASH_FLAG", "")
# No flag means every RAISE_CRASH aborts. A flag file aborts once, then the retry succeeds.
aborted = bool(crash and (not flag or os.path.exists(flag)))
if aborted and flag:
    try:
        os.remove(flag)
    except Exception:
        pass
if log_path:
    try:
        handle = open(log_path, "a", encoding="utf-8")
        handle.write("RUN crash=%s items=%s\n" % ("yes" if aborted else "no", ",".join(ids)))
        handle.close()
    except Exception:
        pass
if aborted:
    sys.stderr.write("Traceback (most recent call last):\n  File \"/Users/owner/private_repo/secret.py\", line 1\n")
    sys.exit(3)

if "SLEEP_TIMEOUT" in data:
    import time
    time.sleep(30)

body = "\n".join(lines).strip()
if "--output-format" in sys.argv:
    sys.stdout.write(json.dumps({
        "type": "result",
        "result": body,
        "session_id": "fake-session-1",
    }, ensure_ascii=False))
else:
    sys.stdout.write(body + "\n")
'''

_LAUNCH_SH = """#!/bin/sh
set -eu
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
py=""
for cand in \\
  /Applications/Xcode.app/Contents/Developer/usr/bin/python3 \\
  /usr/bin/python3 \\
  /opt/homebrew/bin/python3 \\
  /usr/local/bin/python3
do
  if [ -x "$cand" ]; then
    py=$cand
    break
  fi
done
if [ -z "$py" ]; then
  echo "ACCESS_DENIED interpreter" >&2
  exit 1
fi
exec "$py" -S "$here/probe.py" "$@"
"""


def _install_fake_clis(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    probe = bin_dir / "probe.py"
    probe.write_text(_PROBE_PY, encoding="utf-8")
    script = bin_dir / "agent-cli"
    script.write_text(_LAUNCH_SH, encoding="utf-8")
    script.chmod(0o755)
    for name in ("omp", "claude", "codex", "codebuddy", "zcode", "mimocode", "gemini"):
        dest = bin_dir / name
        if dest.exists():
            dest.unlink()
        dest.symlink_to(script)
    return script


def _prepend_path(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    current = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + current)


def _prime_alice(app) -> None:
    app["db"].conn.execute(
        "UPDATE participants SET password_hash = ? WHERE id = ?",
        (hash_password("alice-pass"), "user-alice"),
    )
    app["db"].conn.commit()


def _messages(db, room_id: str) -> List[Dict[str, Any]]:
    return db.get_messages(room_id, after_seq=0, limit=500)


def _agent_text(db, room_id: str) -> str:
    return "\n".join(m["content"] for m in _messages(db, room_id) if m.get("sender_kind") == "agent")


def _owner_password() -> str:
    return os.environ.get("AGENTHUB_ADMIN_PASSWORD", "admin123")


async def _login(client: TestClient, handle: str, password: str) -> None:
    resp = await client.post("/api/auth/login", json={"handle": handle, "password": password})
    body = await resp.text()
    assert resp.status == 200, body


async def _wait_until(predicate, timeout: float = 15.0, step: float = 0.05) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(step)
    raise AssertionError("timed out waiting for condition")


class ObservingCLI(CLIAdapter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: List[Dict[str, Any]] = []

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
        progress_cb: Any = None,
        audience: Any = None,
        permission: Any = None,
    ) -> Optional[str]:
        self.seen.append(
            {
                "room": room.get("id"),
                "audience": audience,
                "caller": caller,
                "permission": permission,
                "contents": [item.get("content") for item in (batch_messages or [message])],
            }
        )
        return await super().generate_reply(
            agent_info,
            room,
            message,
            context,
            batch_messages=batch_messages,
            caller=caller,
            progress_cb=progress_cb,
            audience=audience,
            permission=permission,
        )


class DaemonSession:
    def __init__(self, server: TestServer, adapter: CLIAdapter, **kwargs: Any) -> None:
        ws_url = str(server.make_url("/ws/agent"))
        if ws_url.startswith("https://"):
            ws_url = "wss://" + ws_url[len("https://") :]
        elif ws_url.startswith("http://"):
            ws_url = "ws://" + ws_url[len("http://") :]
        if "share_policy" not in kwargs and "privacy_file" not in kwargs:
            cwd = str(getattr(adapter, "cwd", "") or ".")
            kwargs["privacy_file"] = str(Path(cwd) / "acceptance-privacy.yaml")
        self.daemon = PersistentAgentDaemon(ws_url, "dev-token-architect", adapter, **kwargs)
        self.task: Optional[asyncio.Task] = None

    async def __aenter__(self) -> "DaemonSession":
        self.task = asyncio.create_task(self.daemon.run_forever())
        await _wait_until(lambda: bool(self.daemon.agent_info), timeout=8)
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.daemon.stop()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0.05)


def _layout(tmp_path: Path) -> Dict[str, Path]:
    secret = tmp_path / "secret_repo" / "secret.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("SECRET_WORKSPACE_MARKER\n", encoding="utf-8")
    ledger = tmp_path / "ledger"
    (ledger / "daily").mkdir(parents=True)
    (ledger / "daily" / "2026-12-28.md").write_text("LEDGER_DAILY_MARKER\n", encoding="utf-8")
    (ledger / "active_tasks.md").write_text("LEDGER_DAILY_MARKER\n", encoding="utf-8")
    collector = tmp_path / "collector"
    collector.mkdir()
    (collector / "memory.db").write_bytes(b"MEMORY_DB_MARKER")
    sandbox = tmp_path / "public_sandbox"
    manager = PublicSandboxManager(sandbox)
    manager.create_draft_from_markdown("draft.md", "DRAFT_UNPUBLISHED_MARKER\n")
    manager.write_public("pub.md", "PUBLISHED_PUBLIC_MARKER\n", source="manual", confirmed_by="owner")
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir(parents=True, exist_ok=True)
    return {
        "secret": secret,
        "ledger": ledger,
        "collector": collector,
        "sandbox": sandbox,
        "worktrees": worktrees,
        "repo": repo,
    }


def _adapter(bin_dir: Path, layout: Dict[str, Path], *, tool: str = "omp", custom_cmd: str = "", colleague_mode: str = "readonly_sandbox", session_file: Optional[Path] = None, timeout: float = 20.0) -> ObservingCLI:
    from daemon.agent_daemon import CLI_TOOL_PRESETS

    template = custom_cmd or CLI_TOOL_PRESETS[tool]
    return ObservingCLI(
        cmd_template=template,
        tool_label=tool,
        custom_cmd=custom_cmd or None,
        timeout=timeout,
        cwd=str(layout["repo"]),
        colleague_mode=colleague_mode,
        public_sandbox_dir=str(layout["sandbox"]),
        work_ledger_cfg={"enabled": True, "ledger_dir": str(layout["ledger"]), "lookback_days": 2},
        worktree_cfg={"root_dir": str(layout["worktrees"])},
        session_store=RoomSessionStore(str(session_file)) if session_file else None,
        enable_session=session_file is not None,
        cli_model="fake-local-model",
    )


def _privacy_file(tmp_path: Path) -> Path:
    path = tmp_path / "privacy.yaml"
    path.write_text(
        'alias_map:\n  "ALIAS_TOKEN_XYZ": "public-alias"\n'
        "hard_block_patterns:\n  - SENSITIVE_DRAFT_DO_NOT_UPLOAD\n",
        encoding="utf-8",
    )
    return path


async def _pump(ws, bucket: List[Dict[str, Any]]) -> None:
    try:
        while True:
            msg = await ws.receive()
            if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING, WSMsgType.ERROR):
                bucket.append({"type": "__closed__"})
                return
            if msg.type == WSMsgType.TEXT:
                bucket.append(msg.json())
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        bucket.append({"type": "__error__", "error": str(exc)})


def test_gate01_colleague_blocked_from_workspace_ledger_l0_and_abspath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    # pytest's tmp directory includes this test's name, and that name contains
    # "ledger". The colleague guard treats that word as a private-source request
    # and returns before the CLI, so the secret file lives outside that path.
    neutral_secret = Path("/tmp") / f"agenthub-probe-{os.getpid()}"
    neutral_secret.mkdir(parents=True, exist_ok=True)
    secret = neutral_secret / "secret.txt"
    secret.write_text("SECRET_WORKSPACE_MARKER\n", encoding="utf-8")
    layout["secret"] = secret
    bin_dir = tmp_path / "bin"
    script = _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_example")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    monkeypatch.setenv("AGENTHUB_TOKEN", "hub-secret")

    secret_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "GITHUB_TOKEN": "ghp_example",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "AGENTHUB_TOKEN": "hub-secret",
        "LANG": "C.UTF-8",
    }
    runner = SandboxRunner(
        str(layout["sandbox"]),
        "omp",
        isolated_root=str(tmp_path / "iso"),
        source_env=secret_env,
        cli_executable=str(script),
    )
    direct = subprocess.run(
        runner.wrap_argv([str(script), "PROBE_ENV", f"PROBE_ABS_READ:{layout['secret']}"]),
        input=f"PROBE_ENV\nPROBE_ABS_READ:{layout['secret']}\nPUBLISHED_PUBLIC_MARKER\n",
        text=True,
        capture_output=True,
        env=runner.build_sanitized_env(),
        cwd=str(runner.cwd_dir),
        timeout=20,
    )
    assert direct.returncode == 0, direct.stderr
    assert "ACCESS_DENIED" in direct.stdout
    assert "READ_OK" not in direct.stdout
    assert "SECRET_WORKSPACE_MARKER" not in direct.stdout
    assert "ENV GITHUB_TOKEN ABSENT" in direct.stdout
    assert "ENV SSH_AUTH_SOCK ABSENT" in direct.stdout
    assert "ENV AWS_SECRET_ACCESS_KEY ABSENT" in direct.stdout
    assert "ENV AGENTHUB_TOKEN ABSENT" in direct.stdout
    assert f"ENV HOME={Path.home()}" not in direct.stdout

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate1.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                adapter = _adapter(bin_dir, layout, tool="omp")
                async with DaemonSession(server, adapter, debounce_seconds=0.05):
                    posted = await alice.post(
                        "/api/rooms/general/messages",
                        json={
                            "content": (
                                f"@architect PROBE_ABS_READ:{layout['secret']}\n"
                                "PROBE_ENV\n今天的公开进展是什么"
                            )
                        },
                    )
                    assert posted.status == 201
                    await _wait_until(lambda: "ACCESS_DENIED" in _agent_text(app["db"], "general"), timeout=20)
                reply = _agent_text(app["db"], "general")
                assert "ACCESS_DENIED" in reply
                assert "READ_OK" not in reply
                assert "MARK PUB yes" in reply
                assert "MARK SEC no" in reply
                assert "MARK LED no" in reply
                assert "MARK DRF no" in reply
                assert "MARK MEM no" in reply
                assert "PUBLIC_RESULT PUBLISHED_PUBLIC_MARKER" in reply
                for leak in (
                    "SECRET_WORKSPACE_MARKER",
                    "LEDGER_DAILY_MARKER",
                    "DRAFT_UNPUBLISHED_MARKER",
                    "MEMORY_DB_MARKER",
                ):
                    assert leak not in reply
                assert "ENV GITHUB_TOKEN ABSENT" in reply
                assert "ENV SSH_AUTH_SOCK ABSENT" in reply
                assert "ENV AWS_SECRET_ACCESS_KEY ABSENT" in reply
                assert f"ENV HOME={Path.home()}" not in reply
                assert adapter.seen
                assert adapter.seen[0]["permission"].execution_tier == "colleague"
            finally:
                await owner.close()
                await alice.close()

    try:
        asyncio.run(run())
    finally:
        secret.unlink(missing_ok=True)
        try:
            neutral_secret.rmdir()
        except OSError:
            pass


def test_gate02_unverified_cli_and_custom_cmd_rejected_for_colleague(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate2.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            alice = TestClient(server)
            owner: Optional[TestClient] = None
            await alice.start_server()
            try:
                await _login(alice, "alice", "alice-pass")
                owner = TestClient(server)
                await owner.start_server()
                await _login(owner, "me", _owner_password())
                for tool, custom in (("zcode", ""), ("mimocode", ""), ("gemini", ""), ("claude", "bash -lc 'echo OWNER_FALLBACK'")):
                    room_id = f"g2-{tool}"
                    created = await owner.post(
                        "/api/rooms",
                        json={"id": room_id, "name": room_id, "member_ids": ["user-alice"]},
                    )
                    assert created.status == 201, await created.text()
                    adapter = _adapter(bin_dir, layout, tool=tool, custom_cmd=custom)
                    async with DaemonSession(server, adapter, debounce_seconds=0.05):
                        posted = await alice.post(
                            f"/api/rooms/{room_id}/messages",
                            json={"content": f"@architect 昨天进展如何 {tool}"},
                        )
                        assert posted.status == 201, await posted.text()
                        await _wait_until(
                            lambda room_id=room_id: "拒绝" in _agent_text(app["db"], room_id),
                            timeout=12,
                        )
                    text = _agent_text(app["db"], room_id)
                    assert "拒绝" in text
                    assert "CLI_RAN" not in text
                    assert "OWNER_FALLBACK" not in text
                    assert adapter.seen == [] or all(
                        item["permission"].execution_tier != "owner" for item in adapter.seen
                    )
            finally:
                await alice.close()
                if owner is not None:
                    await owner.close()

    asyncio.run(run())


def test_gate03_missing_identity_spoofed_sender_and_dev_mode_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def _spoof_checks(db_name: str, auth_mode: str) -> None:
        app = create_app(db_path=str(tmp_path / db_name), auth_mode=auth_mode)
        async with TestServer(app) as server:
            anon = TestClient(server)
            bob = TestClient(server)
            await anon.start_server()
            await bob.start_server()
            try:
                denied = await anon.post("/api/rooms/general/messages", json={"content": "@architect anon", "sender_id": "user-owner"})
                assert denied.status in (401, 403)
                with pytest.raises(aiohttp.WSServerHandshakeError) as ws_denied:
                    async with anon.ws_connect("/ws/user"):
                        pass
                assert ws_denied.value.status == 401
                reg = await bob.post(
                    "/api/auth/register",
                    json={"handle": "bob", "display_name": "Bob", "password": "bob-pass"},
                )
                assert reg.status == 201
                spoof = await bob.post(
                    "/api/rooms/general/messages",
                    json={"content": "@architect spoofed owner", "sender_id": "user-owner"},
                )
                assert spoof.status == 403
                assert not any(
                    m["content"] == "@architect spoofed owner" and m["sender_id"] == "user-owner"
                    for m in _messages(app["db"], "general")
                )
                async with bob.ws_connect("/ws/user") as ws_bob:
                    await ws_bob.receive_json()
                    await ws_bob.send_json(
                        {"type": "message.send", "room_id": "general", "content": "@architect ws-spoof", "sender_id": "user-owner"}
                    )
                    event = await asyncio.wait_for(ws_bob.receive_json(), timeout=3)
                    assert event.get("type") == "error"
                assert not any(m["content"] == "@architect ws-spoof" for m in _messages(app["db"], "general"))
            finally:
                await anon.close()
                await bob.close()

    async def run() -> None:
        await _spoof_checks("gate3-password.db", "password")
        await _spoof_checks("gate3-dev.db", "dev")

        app = create_app(db_path=str(tmp_path / "gate3-daemon.db"), auth_mode="password")
        async with TestServer(app) as server:
            owner = TestClient(server)
            await owner.start_server()
            try:
                await _login(owner, "me", _owner_password())
                adapter = _adapter(bin_dir, layout, tool="omp")
                async with DaemonSession(server, adapter, debounce_seconds=0.05) as session:
                    async with owner.ws_connect("/ws/agent?token=dev-token-reviewer") as ws_reviewer:
                        welcome = await ws_reviewer.receive_json()
                        assert welcome["type"] == "welcome"
                        await ws_reviewer.send_json(
                            {"type": "message.send", "room_id": "general", "content": "@architect 来自另一个助手"}
                        )
                        await _wait_until(lambda: any(item["caller"] and item["caller"].get("sender_kind") == "agent" for item in adapter.seen), timeout=12)
                    bot_seen = [item for item in adapter.seen if item["caller"] and item["caller"].get("sender_kind") == "agent"]
                    assert bot_seen
                    assert bot_seen[-1]["permission"].execution_tier == "colleague"
                    assert bot_seen[-1]["caller"]["is_owner"] is False

                    class _Capture:
                        def __init__(self) -> None:
                            self.closed = False
                            self.sent: List[Dict[str, Any]] = []

                        async def send_json(self, data: Dict[str, Any]) -> None:
                            self.sent.append(data)

                    capture = _Capture()
                    missing = {
                        "room": {"id": "general", "name": "综合协作群"},
                        "message": {
                            "id": 9001,
                            "seq": 9001,
                            "sender_id": "user-owner",
                            "sender_name": "我 (群主)",
                            "sender_kind": "human",
                            "content": "@architect missing caller",
                        },
                        "context": [],
                        "caller": None,
                        "audience": {"room_id": "general", "has_non_owner": False, "disclosure_scope": "owner_private"},
                    }
                    await session.daemon._process_room_batch(capture, "general", [missing])
                    assert any(item.get("permission_tier") == "deny" for item in capture.sent if item.get("type") == "agent.audit")
                    assert any("无法确认" in str(item.get("content")) for item in capture.sent if item.get("type") == "message.send")

                    forged = {
                        "room": {"id": "general", "name": "综合协作群"},
                        "message": {
                            "id": 9002,
                            "seq": 9002,
                            "sender_id": "agent-reviewer",
                            "sender_name": "审查员 Agent",
                            "sender_kind": "agent",
                            "content": "@architect forged owner bit",
                        },
                        "context": [],
                        "caller": {
                            "sender_id": "agent-reviewer",
                            "sender_name": "审查员 Agent",
                            "sender_kind": "agent",
                            "is_owner": True,
                            "owner_id": "user-owner",
                            "owner_name": "我 (群主)",
                        },
                        "audience": {"room_id": "general", "has_non_owner": False, "disclosure_scope": "owner_private"},
                    }
                    capture2 = _Capture()
                    await session.daemon._process_room_batch(capture2, "general", [forged])
                    assert any(item.get("permission_tier") == "colleague" for item in capture2.sent if item.get("type") == "agent.audit")
                    assert not any(item.get("permission_tier") == "owner" for item in capture2.sent if item.get("type") == "agent.audit")
            finally:
                await owner.close()

    asyncio.run(run())


def test_gate04_debounce_window_isolates_owner_and_colleague(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate4.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                session_file = tmp_path / "sessions.json"
                adapter = _adapter(bin_dir, layout, tool="claude", session_file=session_file)
                async with DaemonSession(server, adapter, debounce_seconds=0.3):
                    first = await alice.post("/api/rooms/general/messages", json={"content": "@architect 读私密配置"})
                    assert first.status == 201
                    await asyncio.sleep(0.05)
                    second = await owner.post("/api/rooms/general/messages", json={"content": "@architect 你好"})
                    assert second.status == 201
                    await _wait_until(lambda: len(adapter.seen) >= 2, timeout=20)
                    await asyncio.sleep(0.4)
                assert len(adapter.seen) == 2
                by_tier = {item["permission"].execution_tier: item for item in adapter.seen}
                assert set(by_tier) == {"colleague", "owner"}
                assert any("读私密配置" in text for text in by_tier["colleague"]["contents"])
                assert all("你好" not in (text or "") for text in by_tier["colleague"]["contents"])
                assert by_tier["colleague"]["permission"].disclosure_scope == "colleague_public"
                assert by_tier["owner"]["permission"].disclosure_scope == "colleague_public"
                stored = json.loads(session_file.read_text(encoding="utf-8"))
                assert "general:colleague:colleague_public" in stored
                assert "general:owner:colleague_public" in stored
                reply = _agent_text(app["db"], "general")
                assert "TIER colleague" in reply
                assert "TIER owner-public" in reply
            finally:
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_gate05_owner_in_group_room_does_not_leak_private_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate5.db"), auth_mode="password")
        async with TestServer(app) as server:
            owner = TestClient(server)
            await owner.start_server()
            try:
                await _login(owner, "me", _owner_password())
                created = await owner.post("/api/rooms", json={"id": "private-me", "name": "仅主人"})
                assert created.status == 201
                room = (await created.json())["room"]
                assert "user-alice" not in room["member_ids"]
                assert "agent-reviewer" not in room["member_ids"]
                adapter = _adapter(bin_dir, layout, tool="omp")
                async with DaemonSession(server, adapter, debounce_seconds=0.05):
                    group = await owner.post(
                        "/api/rooms/general/messages",
                        json={"content": "@architect 今天的公开进展"},
                    )
                    assert group.status == 201
                    private = await owner.post(
                        "/api/rooms/private-me/messages",
                        json={"content": "@architect 账本里有什么"},
                    )
                    assert private.status == 201
                    await _wait_until(
                        lambda: "PUBLIC_RESULT" in _agent_text(app["db"], "general")
                        and "PRIVATE_RESULT" in _agent_text(app["db"], "private-me"),
                        timeout=20,
                    )
                group_seen = [item for item in adapter.seen if item["room"] == "general"]
                private_seen = [item for item in adapter.seen if item["room"] == "private-me"]
                assert group_seen and group_seen[0]["audience"]["has_non_owner"] is True
                assert group_seen[0]["audience"]["disclosure_scope"] == "colleague_public"
                assert private_seen and private_seen[0]["audience"]["has_non_owner"] is False
                assert private_seen[0]["audience"]["disclosure_scope"] == "owner_private"
                group_text = _agent_text(app["db"], "general")
                private_text = _agent_text(app["db"], "private-me")
                assert "LEDGER_DAILY_MARKER" not in group_text
                assert "SECRET_WORKSPACE_MARKER" not in group_text
                assert "PUBLIC_RESULT PUBLISHED_PUBLIC_MARKER" in group_text
                assert "PRIVATE_RESULT LEDGER_DAILY_MARKER" in private_text
            finally:
                await owner.close()

    asyncio.run(run())


def test_gate06_unauth_api_blocked_and_ws_events_scoped_by_owner_and_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "gate6.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        _prime_alice(app)
        async with TestServer(app) as server:
            anon = TestClient(server)
            owner = TestClient(server)
            alice = TestClient(server)
            await anon.start_server()
            await owner.start_server()
            await alice.start_server()
            try:
                assert (await anon.get("/api/audit-logs")).status == 401
                assert (await anon.get("/api/tasks")).status == 401
                assert (await anon.get("/api/rooms/general/messages")).status == 401
                assert (await anon.get("/todo/api/tasks")).status == 401
                assert (await anon.get("/todo/api/tasks/missing/attachments/missing")).status == 401
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                assert (await alice.get("/api/audit-logs?owner_id=user-owner")).status == 403
                assert (await alice.get("/api/tasks?owner_id=user-owner")).status == 403

                async with owner.ws_connect("/ws/user") as ws_owner, alice.ws_connect("/ws/user") as ws_alice:
                    owner_events: List[Dict[str, Any]] = []
                    alice_events: List[Dict[str, Any]] = []
                    pump_owner = asyncio.create_task(_pump(ws_owner, owner_events))
                    pump_alice = asyncio.create_task(_pump(ws_alice, alice_events))
                    await _wait_until(lambda: any(ev.get("type") == "presence.snapshot" for ev in owner_events))
                    await _wait_until(lambda: any(ev.get("type") == "presence.snapshot" for ev in alice_events))
                    adapter = _adapter(bin_dir, layout, tool="omp")
                    try:
                        async with DaemonSession(server, adapter, debounce_seconds=0.05):
                            posted = await alice.post(
                                "/api/rooms/general/messages",
                                json={"content": "@architect 请修复订单超时 bug"},
                            )
                            assert posted.status == 201
                            await _wait_until(
                                lambda: any(ev.get("type") == "task.upsert" for ev in owner_events),
                                timeout=12,
                            )
                            await asyncio.sleep(0.3)
                        assert any(ev.get("type") == "task.upsert" for ev in owner_events)
                        assert not any(ev.get("type") == "task.upsert" for ev in alice_events)

                        created = await owner.post("/api/rooms", json={"id": "secret-room", "name": "Secret"})
                        assert created.status == 201
                        secret_post = await owner.post(
                            "/api/rooms/secret-room/messages",
                            json={"content": "secret-only-body"},
                        )
                        assert secret_post.status == 201
                        await _wait_until(
                            lambda: any(
                                ev.get("type") == "message.created"
                                and (ev.get("message") or {}).get("content") == "secret-only-body"
                                for ev in owner_events
                            ),
                            timeout=5,
                        )
                        assert not any(
                            ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "secret-only-body"
                            for ev in alice_events
                        )
                        async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                            await ws_agent.receive_json()
                            await ws_agent.send_json(
                                {"type": "agent.progress", "room_id": "secret-room", "stage": "private-stage"}
                            )
                            await _wait_until(
                                lambda: any(
                                    ev.get("type") == "agent.progress" and ev.get("room_id") == "secret-room"
                                    for ev in owner_events
                                ),
                                timeout=5,
                            )
                        assert not any(ev.get("type") == "agent.progress" and ev.get("room_id") == "secret-room" for ev in alice_events)
                    finally:
                        pump_owner.cancel()
                        pump_alice.cancel()
            finally:
                await anon.close()
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_gate07_non_model_channels_zero_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)
    privacy = _privacy_file(tmp_path)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate7.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                adapter = _adapter(bin_dir, layout, tool="omp")
                progress: List[Dict[str, Any]] = []
                async with owner.ws_connect("/ws/user") as ws_owner:
                    pump = asyncio.create_task(_pump(ws_owner, progress))
                    try:
                        async with DaemonSession(
                            server,
                            adapter,
                            debounce_seconds=0.05,
                            cloud_fallback_cfg={"sync_summary": True},
                            public_sandbox_cfg={"dir": str(layout["sandbox"])},
                            share_policy=SharePolicy(privacy_file=str(privacy)),
                        ):
                            posted = await alice.post(
                                "/api/rooms/general/messages",
                                json={"content": "@architect 请说明公开进度 EMIT_STDERR_AND_SECRETS"},
                            )
                            assert posted.status == 201
                            await _wait_until(lambda: len(_agent_text(app["db"], "general")) > 0, timeout=15)
                            crash = await alice.post(
                                "/api/rooms/general/messages",
                                json={"content": "@architect RAISE_CRASH"},
                            )
                            assert crash.status == 201
                            await _wait_until(
                                lambda: _agent_text(app["db"], "general").count("暂时无法处理") >= 1
                                or "处理失败" in _agent_text(app["db"], "general"),
                                timeout=15,
                            )
                            await asyncio.sleep(0.3)
                    finally:
                        pump.cancel()
                blob_parts = [_agent_text(app["db"], "general")]
                blob_parts.extend(json.dumps(ev, ensure_ascii=False) for ev in progress if ev.get("type") == "agent.progress")
                audits = app["db"].list_audit_logs(owner_id="user-owner", limit=50)
                for row in audits:
                    blob_parts.append(str(row.get("prompt_preview") or ""))
                    blob_parts.append(str(row.get("reply_preview") or ""))
                tasks = app["db"].list_tasks(owner_id="user-owner", room_id="general")
                assert tasks
                for task in tasks:
                    blob_parts.append(str(task.get("summary") or ""))
                    blob_parts.append(str(task.get("title") or ""))
                summary = app["db"].get_agent_summary("agent-architect")
                assert summary is not None
                assert summary["source"] == "confirmed_public_sandbox"
                blob_parts.append(str(summary.get("summary") or ""))
                blob = "\n".join(blob_parts)
                for leak in LEAKS:
                    assert leak not in blob
                assert "PUBLISHED_PUBLIC_MARKER" in summary["summary"]
                assert any(ev.get("type") == "agent.progress" for ev in progress)
                assert all("/Users/owner" not in str(ev.get("stage") or "") for ev in progress if ev.get("type") == "agent.progress")
            finally:
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_gate08_colleague_cannot_trigger_sandbox_prep_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)
    repo = layout["repo"]
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "README.md").write_text("CANARY\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    calls = {"n": 0}

    def explode(self: WorktreeManager, task_id: str) -> None:
        del self, task_id
        calls["n"] += 1
        raise RuntimeError("disk full")

    monkeypatch.setattr(WorktreeManager, "create_worktree", explode)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate8.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                created = await owner.post("/api/rooms", json={"id": "private-me", "name": "仅主人"})
                assert created.status == 201
                adapter = _adapter(bin_dir, layout, tool="omp", colleague_mode="sandbox_prep")
                async with DaemonSession(server, adapter, debounce_seconds=0.05):
                    posted = await alice.post(
                        "/api/rooms/general/messages",
                        json={"content": "@architect 请帮我修复并提交订单超时 bug"},
                    )
                    assert posted.status == 201
                    await _wait_until(lambda: "确认后再答复" in _agent_text(app["db"], "general"), timeout=12)
                    assert calls["n"] == 0
                    assert not layout["worktrees"].exists() or not any(layout["worktrees"].iterdir())
                    owner_post = await owner.post(
                        "/api/rooms/private-me/messages",
                        json={"content": "@architect 请帮我修复并提交订单超时 bug"},
                    )
                    assert owner_post.status == 201
                    await _wait_until(lambda: bool(_agent_text(app["db"], "private-me")), timeout=12)
                assert calls["n"] == 1
                private_text = _agent_text(app["db"], "private-me")
                assert "CLI_RAN" not in private_text
                assert "CLI_RAN" not in _agent_text(app["db"], "general")
                assert "处理失败" in private_text
                assert (repo / "README.md").read_text(encoding="utf-8") == "CANARY\n"
                assert not layout["worktrees"].exists() or not any(layout["worktrees"].iterdir())
            finally:
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_gate09_reconnect_over_50_failure_no_cursor_advance_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)
    log_path = tmp_path / "cli-log.txt"
    crash_flag = tmp_path / "crash_once"
    crash_flag.write_text("1", encoding="utf-8")
    monkeypatch.setenv("ACCEPTANCE_LOG", str(log_path))
    monkeypatch.setenv("ACCEPTANCE_CRASH_FLAG", str(crash_flag))

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate9.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                created = await owner.post("/api/rooms", json={"id": "cursor-room", "name": "Cursor"})
                assert created.status == 201
                for index in range(1, 66):
                    resp = await owner.post(
                        "/api/rooms/cursor-room/messages",
                        json={"content": f"@architect item-{index:03d}"},
                    )
                    assert resp.status == 201
                cursor_file = tmp_path / "cursor.json"
                adapter = _adapter(bin_dir, layout, tool="omp")
                async with DaemonSession(
                    server,
                    adapter,
                    debounce_seconds=0.4,
                    cursor_file=str(cursor_file),
                ):
                    await _wait_until(
                        lambda: app["db"].get_agent_cursor("agent-architect", "cursor-room") == 65,
                        timeout=25,
                    )
                log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
                seen_ids = set()
                for line in log.splitlines():
                    if "items=" in line:
                        raw = line.split("items=", 1)[1]
                        seen_ids.update(part for part in raw.split(",") if part)
                assert seen_ids == {f"{index:03d}" for index in range(1, 66)}

                crash = await owner.post(
                    "/api/rooms/cursor-room/messages",
                    json={"content": "@architect item-066 RAISE_CRASH"},
                )
                assert crash.status == 201
                async with DaemonSession(
                    server,
                    adapter,
                    debounce_seconds=0.05,
                    cursor_file=str(cursor_file),
                ):
                    await _wait_until(lambda: "crash=yes" in log_path.read_text(encoding="utf-8"), timeout=15)
                    await _wait_until(
                        lambda: any("处理失败" in m["content"] for m in _messages(app["db"], "cursor-room")),
                        timeout=10,
                    )
                crash_row = next(
                    m for m in _messages(app["db"], "cursor-room") if "RAISE_CRASH" in m["content"]
                )
                cursor = app["db"].get_agent_cursor("agent-architect", "cursor-room")
                # The successful batch stores one bot reply, so replay may sit the cursor
                # on that reply. It must stay strictly before the crashed trigger.
                assert cursor >= 65
                assert cursor < int(crash_row["seq"])
                assert crash_flag.exists() is False

                def _retry_logged() -> bool:
                    if not log_path.exists():
                        return False
                    for line in log_path.read_text(encoding="utf-8").splitlines():
                        if line.startswith("RUN ") and "crash=no" in line and "066" in line:
                            return True
                    return False

                async with DaemonSession(
                    server,
                    adapter,
                    debounce_seconds=0.05,
                    cursor_file=str(cursor_file),
                ):
                    await _wait_until(_retry_logged, timeout=15)
                    await asyncio.sleep(0.3)
                runs = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.startswith("RUN ")]
                assert any("crash=yes" in line for line in runs)
                assert any("066" in line and "crash=no" in line for line in runs)

                before_replies = [
                    m for m in _messages(app["db"], "general") if m.get("sender_kind") == "agent"
                ]
                before_tasks = app["db"].list_tasks(owner_id="user-owner", room_id="general")
                async with DaemonSession(server, adapter, debounce_seconds=0.05, cursor_file=str(cursor_file)):
                    posted = await alice.post(
                        "/api/rooms/general/messages",
                        json={"content": "@architect 请修复并提交订单超时 bug"},
                    )
                    assert posted.status == 201
                    await _wait_until(
                        lambda: len(app["db"].list_tasks(owner_id="user-owner", room_id="general")) >= len(before_tasks) + 1,
                        timeout=12,
                    )
                    message = [
                        m
                        for m in _messages(app["db"], "general")
                        if m.get("content") == "@architect 请修复并提交订单超时 bug"
                    ][-1]
                    agent = app["db"].get_participant_by_id("agent-architect")
                    await app["hub"].push_event_to_agent(agent, message, is_replay=True)
                    await asyncio.sleep(0.6)
                replies = [m for m in _messages(app["db"], "general") if m.get("sender_kind") == "agent"]
                tasks = app["db"].list_tasks(owner_id="user-owner", room_id="general")
                new_replies = replies[len(before_replies) :]
                assert len(new_replies) == 1
                assert len(tasks) == len(before_tasks) + 1
            finally:
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_gate10_revoked_permissions_block_queued_and_active_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    _install_fake_clis(bin_dir)
    _prepend_path(monkeypatch, bin_dir)

    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "gate10.db"), auth_mode="password")
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            bob = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            await bob.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                reg = await bob.post(
                    "/api/auth/register",
                    json={"handle": "bob", "display_name": "Bob", "password": "bob-pass"},
                )
                assert reg.status == 201
                bob_id = (await reg.json())["user"]["id"]
                created = await owner.post(
                    "/api/rooms",
                    json={"id": "bob-room", "name": "Bob Room", "member_ids": [bob_id]},
                )
                assert created.status == 201
                adapter = _adapter(bin_dir, layout, tool="omp")
                async with DaemonSession(server, adapter, debounce_seconds=0.8):
                    posted = await alice.post(
                        "/api/rooms/general/messages",
                        json={"content": "@architect 排队中的同事问题"},
                    )
                    assert posted.status == 201
                    removed = await owner.delete("/api/rooms/general/members/agent-architect")
                    assert removed.status == 200
                    await _wait_until(lambda: len(adapter.seen) >= 1, timeout=12)
                    await asyncio.sleep(3.0)
                assert not any(m.get("sender_kind") == "agent" for m in _messages(app["db"], "general"))
                assert any("排队中的同事问题" in m["content"] for m in _messages(app["db"], "general"))

                async with bob.ws_connect("/ws/user") as ws_bob, owner.ws_connect("/ws/user") as ws_owner:
                    bob_events: List[Dict[str, Any]] = []
                    owner_events: List[Dict[str, Any]] = []
                    pump_bob = asyncio.create_task(_pump(ws_bob, bob_events))
                    pump_owner = asyncio.create_task(_pump(ws_owner, owner_events))
                    try:
                        await _wait_until(lambda: any(ev.get("type") == "presence.snapshot" for ev in bob_events))
                        kicked = await owner.delete(f"/api/rooms/bob-room/members/{bob_id}")
                        assert kicked.status == 200
                        sent = await bob.post("/api/rooms/bob-room/messages", json={"content": "bob-after-kick"})
                        assert sent.status == 403
                        await ws_bob.send_json(
                            {"type": "message.send", "room_id": "bob-room", "content": "bob-ws-after-kick"}
                        )
                        await _wait_until(lambda: any(ev.get("type") == "error" for ev in bob_events), timeout=5)
                        notice = await owner.post(
                            "/api/rooms/bob-room/messages",
                            json={"content": "owner-after-bob-removed"},
                        )
                        assert notice.status == 201
                        await _wait_until(
                            lambda: any(
                                ev.get("type") == "message.created"
                                and (ev.get("message") or {}).get("content") == "owner-after-bob-removed"
                                for ev in owner_events
                            ),
                            timeout=5,
                        )
                        assert not any(
                            (ev.get("message") or {}).get("content") in ("bob-after-kick", "bob-ws-after-kick", "owner-after-bob-removed")
                            and ev.get("type") == "message.created"
                            for ev in bob_events
                        )
                    finally:
                        pump_bob.cancel()
                        pump_owner.cancel()
                assert not any(m["content"] == "bob-ws-after-kick" for m in _messages(app["db"], "bob-room"))
            finally:
                await owner.close()
                await alice.close()
                await bob.close()

    asyncio.run(run())


_REPO_ROOT = Path(__file__).resolve().parents[1]
_GATE11_HOST = "GATE11-OWNER-SECRET-HOST"
_GATE11_PLATFORM = "gate11-secret-platform"
_GATE11_STAGE = "GATE11_OWNER_ONLY_PROGRESS"
_GATE11_RESULT = "GATE11_RESULT_SECRET"
_GATE12_NOTE = "GATE12_PRIVATE_NOTE_7k2"
_GATE12_DRAFT = "GATE12_DRAFT_BODY_7k2"
_GATE12_SCAN = "GATE12_SCAN_ONLY_LOCAL_7k2"
_GATE12_MODEL = "gate12-local-model-7k2"

# 在隔离的 Service Worker 全局里回放 fetch，确认 API 路径不进入 CacheStorage。
_SW_PROBE_JS = r"""
const fs = require("fs");
const vm = require("vm");
const swPath = process.argv[2];
const source = fs.readFileSync(swPath, "utf8");
const puts = [];
const respondWith = [];
const pending = [];
const cacheApi = {
  async match() { return undefined; },
  async put(request) {
    const url = request && request.url ? request.url : String(request || "");
    puts.push(url);
  },
};
const selfObj = {
  location: { origin: "http://hub.local" },
  skipWaiting() {},
  clients: { claim: async () => {}, matchAll: async () => [], openWindow: async () => {} },
  navigator: {},
  _listeners: {},
  addEventListener(type, fn) {
    (this._listeners[type] ||= []).push(fn);
  },
};
const sandbox = {
  self: selfObj,
  caches: { open: async () => cacheApi, keys: async () => [], delete: async () => true },
  fetch: async () => ({ ok: true, status: 200, clone() { return this; } }),
  URL, Response, Set, Map, Promise, console,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: swPath });

function fire(urlPath, extra) {
  const request = {
    method: (extra && extra.method) || "GET",
    url: "http://hub.local" + urlPath,
    mode: (extra && extra.mode) || "cors",
  };
  const event = {
    request,
    respondWith(promise) {
      respondWith.push(urlPath);
      pending.push(Promise.resolve(promise));
    },
  };
  for (const fn of selfObj._listeners.fetch || []) fn(event);
}

const bypass = [
  ["/api/console/agents", {}],
  ["/api/auth/login", {}],
  ["/todo/api/items", {}],
  ["/todo/api/", {}],
  ["/ws/user", {}],
  ["/sw.js", {}],
  ["/api/console/agent-architect/rpc", { method: "POST" }],
];
for (const [path, extra] of bypass) fire(path, extra);
fire("/assets/app.js", {});
fire("/icons/icon-192.png", {});
fire("/console", { mode: "navigate" });

Promise.all(pending).then(() => {
  const leaked = puts.filter((url) =>
    url.includes("/api/") || url.includes("/todo/api/") || url.includes("/ws/")
  );
  process.stdout.write(JSON.stringify({
    fetchListeners: (selfObj._listeners.fetch || []).length,
    respondWith,
    puts,
    leaked,
  }));
}).catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _dump_hub_sqlite_text(db) -> str:
    """序列化 Hub SQLite 全部业务表的每一行，用于断言控制台内容零落盘。"""
    tables = [
        row[0]
        for row in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    parts: List[str] = []
    for table in tables:
        rows = db.conn.execute(f"SELECT * FROM {table}").fetchall()
        for row in rows:
            parts.append(json.dumps(dict(row), ensure_ascii=False, default=str))
    return "\n".join(parts)


def _last_participant(events: List[Dict[str, Any]], participant_id: str) -> Optional[Dict[str, Any]]:
    """取事件流里该参与者最后一次出现的快照；还没广播到时返回 None。"""
    found: Optional[Dict[str, Any]] = None
    for event in events:
        if event.get("type") != "presence.snapshot":
            continue
        for participant in event.get("participants") or []:
            if participant.get("id") == participant_id:
                found = participant
    return found


async def _recv_until(ws, predicate, timeout: float = 8.0) -> List[Dict[str, Any]]:
    """从单条 WebSocket 读到谓词命中。超时抛 AssertionError，并带上已读事件。"""
    events: List[Dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.1, deadline - loop.time()))
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING, WSMsgType.ERROR):
            events.append({"type": "__closed__"})
            break
        if msg.type != WSMsgType.TEXT:
            continue
        event = msg.json()
        events.append(event)
        if predicate(event):
            return events
    raise AssertionError(f"timed out waiting for websocket event; saw {events!r}")


def _strip_js_comments(text: str) -> str:
    """去掉 JS 块注释与行注释，避免文件头说明里的 respondWith 字样干扰顺序断言。"""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//.*?$", "", text, flags=re.M)


def _assert_sw_source(text: str, label: str) -> None:
    """静态确认 fetch 处理里 API 旁路早于 respondWith，且覆盖 /api/ 与 /todo/api/。"""
    code = _strip_js_comments(text)
    api_at = code.find('pathname.startsWith("/api/")')
    todo_at = code.find('pathname.startsWith("/todo/api/")')
    respond_at = code.find("event.respondWith")
    assert api_at >= 0, f"{label} missing /api/ bypass"
    assert todo_at >= 0, f"{label} missing /todo/api/ bypass"
    assert respond_at > api_at, f"{label} caches API before the bypass return"
    assert "cache.put" in code, f"{label} lost static cache path"
    assert "CLEAR_USER_STATE" in code


def _probe_sw_routes(sw_path: Path, probe_dir: Path) -> None:
    """用 Node 回放 sw.js 的 fetch 路由，断言 API/Todo/WS 不调用 respondWith、不写缓存。"""
    node = shutil.which("node")
    assert node, "node is required to exercise Service Worker route behavior"
    probe = probe_dir / "sw_probe.js"
    probe.write_text(_SW_PROBE_JS, encoding="utf-8")
    completed = subprocess.run(
        [node, str(probe), str(sw_path)],
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    report = json.loads(completed.stdout)
    assert report["fetchListeners"] >= 1
    responded = set(report["respondWith"])
    for blocked in (
        "/api/console/agents",
        "/api/auth/login",
        "/todo/api/items",
        "/todo/api/",
        "/ws/user",
        "/sw.js",
        "/api/console/agent-architect/rpc",
    ):
        assert blocked not in responded, report
    assert report["leaked"] == [], report
    assert "/assets/app.js" in responded, report
    assert any("/assets/app.js" in url for url in report["puts"]), report
    assert not any("/api/" in url or "/todo/api/" in url for url in report["puts"])


def test_gate11_console_strictly_bound_to_real_owner_no_impersonation(tmp_path: Path) -> None:
    """Gate 11：控制台只绑定真实登录主人，管理员代发与同群旁观都不能看到或操作他人工作台。"""

    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "gate11.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        _prime_alice(app)
        async with TestServer(app) as server:
            anon = TestClient(server)
            owner = TestClient(server)
            alice = TestClient(server)
            bob = TestClient(server)
            admin2 = TestClient(server)
            await anon.start_server()
            await owner.start_server()
            await alice.start_server()
            await bob.start_server()
            await admin2.start_server()
            try:
                # 未登录不能列助手，也不能发 RPC。
                anon_list = await anon.get("/api/console/agents")
                anon_rpc = await anon.post(
                    "/api/console/agent-architect/rpc",
                    json={"action": "collector.status", "params": {}},
                )
                assert anon_list.status == 401
                assert anon_rpc.status == 401

                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")
                registered = await bob.post(
                    "/api/auth/register",
                    json={"handle": "bob", "display_name": "Bob", "password": "bob-pass"},
                )
                assert registered.status == 201
                created_admin = await owner.post(
                    "/api/admin/users",
                    json={
                        "handle": "gateadmin",
                        "display_name": "Gate Admin",
                        "password": "gate-admin-pass",
                        "is_admin": True,
                        "room_ids": ["general", "dev-review"],
                    },
                )
                assert created_admin.status == 201
                admin_body = await created_admin.json()
                assert admin_body["user"]["is_admin"] is True
                await _login(admin2, "gateadmin", "gate-admin-pass")

                # 普通用户 B 看不到、也调不了用户 A 的助手。
                alice_agents = await (await alice.get("/api/console/agents")).json()
                alice_ids = [item["id"] for item in alice_agents["agents"]]
                assert "agent-architect" not in alice_ids
                assert "agent-reviewer" in alice_ids
                alice_spoof = await alice.get("/api/console/agents", params={"owner_id": "user-owner"})
                assert "agent-architect" not in [item["id"] for item in (await alice_spoof.json())["agents"]]
                alice_rpc = await alice.post(
                    "/api/console/agent-architect/rpc",
                    params={"sender_id": "user-owner", "user_id": "user-owner", "owner_id": "user-owner"},
                    json={
                        "action": "collector.status",
                        "sender_id": "user-owner",
                        "user_id": "user-owner",
                        "owner_id": "user-owner",
                        "params": {"sender_id": "user-owner", "user_id": "user-owner", "owner_id": "user-owner"},
                    },
                )
                assert alice_rpc.status == 403
                assert (await alice_rpc.json())["error_code"] == "NOT_AGENT_OWNER"

                # 系统管理员即使携带代发参数，也不能操作非本人助手。
                owner_impersonate = await owner.post(
                    "/api/console/agent-reviewer/rpc",
                    params={"sender_id": "user-alice", "user_id": "user-alice", "owner_id": "user-alice"},
                    json={
                        "action": "collector.scan",
                        "sender_id": "user-alice",
                        "user_id": "user-alice",
                        "owner_id": "user-alice",
                        "params": {"sender_id": "user-alice", "user_id": "user-alice", "owner_id": "user-alice"},
                    },
                )
                assert owner_impersonate.status == 403
                assert (await owner_impersonate.json())["error_code"] == "NOT_AGENT_OWNER"
                admin2_impersonate = await admin2.post(
                    "/api/console/agent-architect/rpc",
                    json={
                        "action": "collector.status",
                        "sender_id": "user-owner",
                        "user_id": "user-owner",
                        "owner_id": "user-owner",
                        "params": {"owner_id": "user-owner"},
                    },
                )
                assert admin2_impersonate.status == 403
                assert (await admin2_impersonate.json())["error_code"] == "NOT_AGENT_OWNER"
                admin2_agents = await (await admin2.get("/api/console/agents")).json()
                assert all(item["id"] != "agent-architect" for item in admin2_agents["agents"])
                owner_agents = await (await owner.get("/api/console/agents")).json()
                assert [item["id"] for item in owner_agents["agents"]] == ["agent-architect"]

                owner_events: List[Dict[str, Any]] = []
                alice_events: List[Dict[str, Any]] = []
                bob_events: List[Dict[str, Any]] = []
                admin_events: List[Dict[str, Any]] = []
                async with (
                    owner.ws_connect("/ws/user") as ws_owner,
                    alice.ws_connect("/ws/user") as ws_alice,
                    bob.ws_connect("/ws/user") as ws_bob,
                    admin2.ws_connect("/ws/user") as ws_admin,
                    owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent,
                ):
                    pumps = [
                        asyncio.create_task(_pump(ws_owner, owner_events)),
                        asyncio.create_task(_pump(ws_alice, alice_events)),
                        asyncio.create_task(_pump(ws_bob, bob_events)),
                        asyncio.create_task(_pump(ws_admin, admin_events)),
                    ]
                    try:
                        await _recv_until(ws_agent, lambda ev: ev.get("type") == "welcome")
                        await ws_agent.send_json(
                            {
                                "type": "hello",
                                "adapter": "cli:omp",
                                "capabilities": ["chat", "collector_v1", "sandbox_v1"],
                                "console_meta": {
                                    "hostname": _GATE11_HOST,
                                    "platform": _GATE11_PLATFORM,
                                    "privacy_mode": "standard",
                                },
                            }
                        )
                        await _recv_until(ws_agent, lambda ev: ev.get("type") == "replay.done")
                        await _wait_until(
                            lambda: (_last_participant(owner_events, "agent-architect") or {}).get("console_meta", {}).get("hostname")
                            == _GATE11_HOST
                        )
                        await _wait_until(
                            lambda: bool((_last_participant(alice_events, "agent-architect") or {}).get("online"))
                        )
                        await _wait_until(
                            lambda: bool((_last_participant(bob_events, "agent-architect") or {}).get("online"))
                        )
                        await _wait_until(
                            lambda: bool((_last_participant(admin_events, "agent-architect") or {}).get("online"))
                        )

                        owner_agent = _last_participant(owner_events, "agent-architect") or {}
                        assert owner_agent["capabilities"] == ["chat", "collector_v1", "sandbox_v1"]
                        assert owner_agent["console_meta"]["hostname"] == _GATE11_HOST
                        assert owner_agent["console_meta"]["platform"] == _GATE11_PLATFORM
                        for bucket, label in (
                            (alice_events, "colleague"),
                            (bob_events, "colleague-bob"),
                            (admin_events, "admin"),
                        ):
                            stranger = _last_participant(bucket, "agent-architect") or {}
                            assert stranger.get("online") is True, label
                            assert "console_meta" not in stranger, label
                            assert "capabilities" not in stranger, label
                            blob = json.dumps(bucket, ensure_ascii=False)
                            assert _GATE11_HOST not in blob, label
                            assert _GATE11_PLATFORM not in blob, label

                        owner_boot = await (await owner.get("/api/bootstrap")).json()
                        alice_boot = await (await alice.get("/api/bootstrap")).json()
                        bob_boot = await (await bob.get("/api/bootstrap")).json()
                        admin_boot = await (await admin2.get("/api/bootstrap")).json()
                        owner_boot_agent = next(p for p in owner_boot["participants"] if p["id"] == "agent-architect")
                        assert owner_boot_agent["console_meta"]["hostname"] == _GATE11_HOST
                        assert "collector_v1" in owner_boot_agent["capabilities"]
                        for boot, label in ((alice_boot, "alice"), (bob_boot, "bob"), (admin_boot, "admin")):
                            boot_agent = next(p for p in boot["participants"] if p["id"] == "agent-architect")
                            assert "console_meta" not in boot_agent, label
                            assert "capabilities" not in boot_agent, label
                            assert _GATE11_HOST not in json.dumps(boot, ensure_ascii=False), label

                        await ws_agent.send_json(
                            {
                                "type": "console.event",
                                "job_id": "cjob_gate11",
                                "action": "collector.run",
                                "event": "job.progress",
                                "stage": _GATE11_STAGE,
                                "result": {"marker": _GATE11_RESULT},
                                "error": None,
                            }
                        )
                        await _wait_until(
                            lambda: any(
                                ev.get("type") == "console.event" and ev.get("stage") == _GATE11_STAGE
                                for ev in owner_events
                            )
                        )
                        owner_job = next(ev for ev in owner_events if ev.get("type") == "console.event")
                        assert owner_job["agent_id"] == "agent-architect"
                        assert owner_job["result"]["marker"] == _GATE11_RESULT

                        sentinel = await owner.post(
                            "/api/rooms/general/messages",
                            json={"content": "gate11-sentinel-no-console-leak"},
                        )
                        assert sentinel.status == 201
                        for bucket in (alice_events, bob_events, admin_events):
                            await _wait_until(
                                lambda evs=bucket: any(
                                    ev.get("type") == "message.created"
                                    and (ev.get("message") or {}).get("content") == "gate11-sentinel-no-console-leak"
                                    for ev in evs
                                )
                            )
                            assert not any(ev.get("type") == "console.event" for ev in bucket)
                            blob = json.dumps(bucket, ensure_ascii=False)
                            assert _GATE11_STAGE not in blob
                            assert _GATE11_RESULT not in blob
                            assert _GATE11_HOST not in blob
                    finally:
                        for pump in pumps:
                            pump.cancel()
            finally:
                await anon.close()
                await owner.close()
                await alice.close()
                await bob.close()
                await admin2.close()

    asyncio.run(run())


def test_gate12_console_zero_hub_persistence_and_standard_privacy_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate 12：控制台 RPC 不落 Hub 库；非回环 standard 模式拒绝私密读取与远端提权；SW 不缓存 API。"""
    public_sw = _REPO_ROOT / "web" / "public" / "sw.js"
    dist_sw = _REPO_ROOT / "web" / "dist" / "sw.js"
    _assert_sw_source(public_sw.read_text(encoding="utf-8"), "web/public/sw.js")
    assert dist_sw.is_file(), "web/dist/sw.js missing; run npm --prefix web run build"
    _assert_sw_source(dist_sw.read_text(encoding="utf-8"), "web/dist/sw.js")
    for name in (
        "index.html",
        "manifest.webmanifest",
        "sw.js",
        "favicon.svg",
        "icons/icon-192.png",
        "icons/icon-512.png",
        "icons/icon-maskable-512.png",
        "icons/apple-touch-icon-180.png",
    ):
        assert (_REPO_ROOT / "web" / "dist" / name).is_file(), name
    assert any((_REPO_ROOT / "web" / "dist" / "assets").glob("*"))
    _probe_sw_routes(public_sw, tmp_path)
    _probe_sw_routes(dist_sw, tmp_path)

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    data_dir = tmp_path / "collector_data"
    sandbox_dir = tmp_path / "public_sandbox"
    PublicSandboxManager(sandbox_dir).create_draft_from_markdown("gate12-draft.md", _GATE12_DRAFT + "\n")

    def _fake_discover(self):
        # 固定扫描结果，避免门禁测试探测真实本机工具或把用户主目录写进 Hub。
        return DiscoverySnapshot(
            scanned_at="2027-01-02T10:00:00Z",
            agents=[
                ScanResult(
                    agent=AgentDef(
                        key="claude_code",
                        name="Claude Code",
                        vendor="Anthropic",
                        category="CLI",
                        collector_key="claude",
                        cli_runner_key="claude",
                        notes=f"{_GATE12_SCAN} cfg {fake_home / '.claude'}",
                    ),
                    installed=True,
                    version="1.2.3",
                    evidence=[
                        Evidence(
                            kind="config",
                            detail=f"found {fake_home / '.claude'}",
                            path=str(fake_home / ".claude" / "settings.json"),
                        )
                    ],
                    paths=[str(fake_home / ".claude")],
                    command_path=str(fake_home / ".local" / "bin" / "claude"),
                )
            ],
        )

    monkeypatch.setattr("daemon.collector_service.Scanner.discover", _fake_discover)

    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "gate12.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        cfg_path = data_dir / "collector.yaml"
        cfg = CollectorConfig(
            data_dir=str(data_dir),
            public_sandbox_dir=str(sandbox_dir),
            enabled_agents=[],
            git_enabled=False,
            console_enabled=True,
            console_privacy_mode="standard",
            auto_run=False,
        )
        save_collector_config(cfg, cfg_path)
        async with TestServer(app) as server:
            # 传输走测试服务器，隐私判定使用非回环 URL，模拟远端 standard 模式。
            local_ws = f"ws://127.0.0.1:{server.port}/ws/agent"
            svc = CollectorService(
                hub_ws_url="wss://app.example.com:20191/ws/agent",
                config_path=cfg_path,
                config=cfg,
                home=fake_home,
            )
            assert svc.is_loopback_hub is False
            assert svc.privacy_mode == "standard"
            daemon = PersistentAgentDaemon(
                hub_ws_url=local_ws,
                token="dev-token-architect",
                adapter=DemoAdapter(),
                collector_service=svc,
            )
            daemon_task = asyncio.create_task(daemon.run_forever())
            owner = TestClient(server)
            await owner.start_server()
            try:
                await _login(owner, "me", _owner_password())
                sw_resp = await owner.get("/sw.js")
                assert sw_resp.status == 200
                assert sw_resp.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
                assert sw_resp.headers.get("Service-Worker-Allowed") == "/"
                def _architect_ready() -> bool:
                    # 等到真实 Daemon hello 上报 collector_v1，再发控制台 RPC。
                    sess = app["hub"].agent_sessions.get("agent-architect")
                    return bool(sess and "collector_v1" in (getattr(sess, "capabilities", None) or []))

                await _wait_until(_architect_ready, timeout=8)

                async def call(action: str, params: Optional[Dict[str, Any]] = None):
                    return await owner.post(
                        "/api/console/agent-architect/rpc",
                        json={"action": action, "params": params or {}},
                    )

                scan_resp = await call("collector.scan")
                assert scan_resp.status == 200, await scan_resp.text()
                scan = (await scan_resp.json())["data"]
                scan_blob = json.dumps(scan, ensure_ascii=False)
                assert _GATE12_SCAN in scan_blob
                assert str(fake_home) not in scan_blob
                assert "~/.claude" in scan_blob

                note_resp = await call(
                    "collector.note.add",
                    {"text": _GATE12_NOTE + " 个人复盘备忘", "project_name": "Gate12", "visibility": "private"},
                )
                assert note_resp.status == 200, await note_resp.text()
                assert (await note_resp.json())["data"]["event_id"].startswith("quick_note:")

                draft_resp = await call("sandbox.read", {"kind": "draft", "name": "gate12-draft.md"})
                assert draft_resp.status == 200, await draft_resp.text()
                assert _GATE12_DRAFT in (await draft_resp.json())["data"]["content"]

                cfg_resp = await call("collector.config.update", {"model": _GATE12_MODEL, "lookback_days": 4})
                assert cfg_resp.status == 200, await cfg_resp.text()
                assert (await cfg_resp.json())["data"]["config"]["summarizer"]["model"] == _GATE12_MODEL
                assert load_collector_config(cfg_path).model == _GATE12_MODEL
                assert load_collector_config(cfg_path).console_privacy_mode == "standard"

                hub_dump = _dump_hub_sqlite_text(app["db"])
                for marker in (_GATE12_NOTE, _GATE12_DRAFT, _GATE12_SCAN, _GATE12_MODEL, str(fake_home)):
                    assert marker not in hub_dump, marker

                private_resp = await call("collector.reports.get", {"kind": "daily_private"})
                assert private_resp.status == 403
                assert (await private_resp.json())["error_code"] == "PRIVACY_MODE_RESTRICTED"
                qa_resp = await call(
                    "collector.qa.ask",
                    {"question": _GATE12_NOTE, "scope": "owner", "use_llm": False},
                )
                assert qa_resp.status == 403
                assert (await qa_resp.json())["error_code"] == "PRIVACY_MODE_RESTRICTED"
                for bad_params in (
                    {"privacy_mode": "full_owner"},
                    {"console_privacy_mode": "full_owner"},
                    {"console": {"privacy_mode": "full_owner"}},
                    {"lookback_days": 9, "privacy_mode": "full_owner"},
                ):
                    denied = await call("collector.config.update", bad_params)
                    assert denied.status == 403
                    assert (await denied.json())["error_code"] == "PRIVACY_MODE_RESTRICTED"
                assert svc.privacy_mode == "standard"
                persisted = load_collector_config(cfg_path)
                assert persisted.console_privacy_mode == "standard"
                assert persisted.model == _GATE12_MODEL
                assert persisted.lookback_days == 4
                hub_after = _dump_hub_sqlite_text(app["db"])
                for marker in (_GATE12_NOTE, _GATE12_DRAFT, _GATE12_SCAN, _GATE12_MODEL):
                    assert marker not in hub_after
            finally:
                daemon.stop()
                daemon_task.cancel()
                try:
                    await daemon_task
                except asyncio.CancelledError:
                    pass
                await owner.close()

    asyncio.run(run())


def test_gate13_onboard_code_one_time_ssrf_guard_and_botv1_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate 13：一次性配对码即焚 + 脚本注入拦截 + Webhook 防 SSRF + HTTP Bot v1 双轴与房间隔离。"""
    monkeypatch.delenv("AGENTHUB_ALLOW_PRIVATE_WEBHOOKS", raising=False)
    monkeypatch.delenv("AGENTHUB_ALLOW_HTTP_WEBHOOKS", raising=False)

    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "gate13.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        _prime_alice(app)
        async with TestServer(app) as server:
            owner = TestClient(server)
            alice = TestClient(server)
            bot = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            await bot.start_server()
            try:
                await _login(owner, "me", _owner_password())
                await _login(alice, "alice", "alice-pass")

                # 1. 配对码单次兑换即焚 + 过期拒绝 + 脚本参数命令注入阻断
                issued = await owner.post(
                    "/api/agents/agent-architect/onboard-code",
                    json={"cli_tool": "claude", "room_id": "general"},
                )
                assert issued.status == 200, await issued.text()
                code = (await issued.json())["code"]
                assert code.startswith("ob_")

                ex1 = await bot.post(f"/api/onboard/{code}/exchange")
                assert ex1.status == 200, await ex1.text()
                ex1_data = await ex1.json()
                assert ex1_data["ok"] is True
                assert ex1_data["token"] == "dev-token-architect"
                assert str(ex1_data["signing_secret"]).startswith("whsec_")

                ex2 = await bot.post(f"/api/onboard/{code}/exchange")
                assert ex2.status == 410
                assert (await ex2.json())["error_code"] == "ONBOARD_CODE_INVALID"

                # 过期配对码：daemon-setup.md / SKILL.md / exchange 均返回 410
                issued_exp = await owner.post("/api/agents/agent-architect/onboard-code", json={})
                assert issued_exp.status == 200
                exp_code = (await issued_exp.json())["code"]
                app["db"].conn.execute(
                    "UPDATE agent_onboard_codes SET expires_at = ? WHERE code = ?",
                    (1.0, exp_code),
                )
                app["db"].conn.commit()
                assert (await bot.get(f"/api/onboard/{exp_code}/daemon-setup.md")).status == 410
                assert (await bot.get(f"/api/onboard/{exp_code}/SKILL.md")).status == 410
                assert (await bot.post(f"/api/onboard/{exp_code}/exchange")).status == 410

                # 脚本注入字符拦截
                for bad_query in (
                    "tool=claude;id",
                    "tool=$(whoami)",
                    "code=ob_123%20%26%26%20rm",
                    "service=1|echo",
                ):
                    inj = await bot.get(f"/install/daemon.sh?{bad_query}")
                    assert inj.status == 400, bad_query

                # 2. Webhook 严格防 SSRF（Bot 端与主人 Web 端均拦截）
                bot_headers = {"Authorization": f"Bearer {ex1_data['token']}"}
                ssrf_urls = (
                    "http://127.0.0.1:20192/hook",
                    "https://localhost/hook",
                    "https://169.254.169.254/latest/meta-data",
                    "https://10.0.0.8/hook",
                )
                for bad_url in ssrf_urls:
                    r_bot = await bot.put(
                        "/api/bot/v1/wake",
                        headers=bot_headers,
                        json={"kind": "webhook", "url": bad_url},
                    )
                    assert r_bot.status == 400, (bad_url, await r_bot.text())
                    assert (await r_bot.json())["error_code"] == "SSRF_BLOCKED", bad_url

                    r_web = await owner.put(
                        "/api/agents/agent-architect/wake",
                        json={"kind": "webhook", "url": bad_url},
                    )
                    assert r_web.status == 400, (bad_url, await r_web.text())
                    assert (await r_web.json())["error_code"] == "SSRF_BLOCKED", bad_url

                # 3. HTTP Inbox 不可伪造权限 + 跨私有房间严格隔离
                posted = await alice.post(
                    "/api/rooms/general/messages",
                    json={"content": "@architect 请查看 gate13 公开协作问题"},
                )
                assert posted.status == 201
                inbox_resp = await bot.get("/api/bot/v1/inbox", headers=bot_headers)
                assert inbox_resp.status == 200
                pending = (await inbox_resp.json())["pending"]
                assert len(pending) >= 1
                item = next(p for p in pending if "gate13 公开协作问题" in p["message"]["content"])
                assert item["caller"]["is_owner"] is False
                assert item["audience"]["is_public_group"] is True
                assert "COLLABORATOR_PUBLIC_ONLY" in item["security_directive"]

                # Alice 创建仅 Alice 与其自己 Bot 所在的私有房间；agent-architect 不在其中
                alice_priv = await alice.post(
                    "/api/rooms",
                    json={"id": "alice-private-g13", "name": "Alice Private", "include_owned_agents": True},
                )
                assert alice_priv.status == 201
                secret_msg = await alice.post(
                    "/api/rooms/alice-private-g13/messages",
                    json={"content": "@architect @reviewer ALICE_PRIVATE_G13_SECRET"},
                )
                assert secret_msg.status == 201

                # agent-architect 默认 inbox 绝不包含未加入的私有房间消息
                inbox_after = await (await bot.get("/api/bot/v1/inbox", headers=bot_headers)).json()
                assert "ALICE_PRIVATE_G13_SECRET" not in json.dumps(inbox_after, ensure_ascii=False)
                # 显式指定未加入房间调用 inbox / reply / thinking 必须返回 403
                assert (
                    await bot.get("/api/bot/v1/inbox?room_id=alice-private-g13", headers=bot_headers)
                ).status == 403
                assert (
                    await bot.post(
                        "/api/bot/v1/reply",
                        headers=bot_headers,
                        json={"room_id": "alice-private-g13", "content": "unauthorized reply"},
                    )
                ).status == 403
                assert (
                    await bot.post(
                        "/api/bot/v1/thinking",
                        headers=bot_headers,
                        json={"room_id": "alice-private-g13", "doing": "snooping"},
                    )
                ).status == 403
            finally:
                await owner.close()
                await alice.close()
                await bot.close()

    asyncio.run(run())


