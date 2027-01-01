"""Zero-token end-to-end security acceptance gates (WP-4).

Fake CLIs are local scripts. They never call a model or the network.
Colleague runs go through SandboxRunner; the hub, daemon, and public sandbox are real.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from daemon.agent_daemon import CLIAdapter, PersistentAgentDaemon, RoomSessionStore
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
