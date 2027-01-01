"""WP-2 daemon security tests: fail-closed identity, isolation, outbound channels, and cursors."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon.agent_daemon import (
    CLI_TOOL_PRESETS,
    CLIAdapter,
    ExecutionFailure,
    PersistentAgentDaemon,
    resolve_permission_context,
)
from daemon.sandbox_runner import SandboxRunner, SandboxUnavailableError, is_private_or_loopback_host, os_sandbox_backend
from daemon.share_policy import SharePolicy
from daemon.worktree_manager import WorktreeManager


FORBIDDEN_LEAKS = (
    "/Users/alice/secret/.env",
    "sk-1234567890abcdef1234567890",
    "INTERNAL_CODE_X",
    "SENSITIVE_DRAFT_DO_NOT_UPLOAD",
    "LEDGER_SECRET_MARKER",
)


def _owner_caller() -> Dict[str, Any]:
    return {
        "sender_id": "user-owner",
        "sender_name": "Owner",
        "sender_kind": "human",
        "is_owner": True,
        "owner_id": "user-owner",
        "owner_name": "Owner",
    }


def _colleague_caller() -> Dict[str, Any]:
    return {
        "sender_id": "user-alice",
        "sender_name": "Alice",
        "sender_kind": "human",
        "is_owner": False,
        "owner_id": "user-owner",
        "owner_name": "Owner",
    }


def _private_audience() -> Dict[str, Any]:
    return {"room_id": "general", "human_member_ids": ["user-owner"], "has_non_owner": False, "disclosure_scope": "owner_private"}


def _public_audience() -> Dict[str, Any]:
    return {
        "room_id": "general",
        "human_member_ids": ["user-owner", "user-alice"],
        "has_non_owner": True,
        "disclosure_scope": "colleague_public",
    }


def _event(seq: int, content: str, caller: Dict[str, Any], audience: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "room": {"id": "general", "name": "综合协作群"},
        "message": {
            "id": seq,
            "seq": seq,
            "sender_id": caller["sender_id"],
            "sender_name": caller["sender_name"],
            "sender_handle": caller["sender_id"],
            "sender_kind": caller["sender_kind"],
            "content": content,
        },
        "context": [],
        "caller": caller,
        "audience": audience,
    }


class _DummyWS:
    def __init__(self) -> None:
        self.closed = False
        self.sent: List[Dict[str, Any]] = []

    async def send_json(self, data: Dict[str, Any]) -> None:
        self.sent.append(data)


def _payload_text(payloads: List[Dict[str, Any]]) -> str:
    return json.dumps(payloads, ensure_ascii=False)


def test_fail_closed_permission_resolution() -> None:
    agent = {"owner_id": "user-owner"}
    private = _private_audience()

    missing = resolve_permission_context(None, private, agent, {"sender_id": "user-owner", "sender_kind": "human"})
    assert missing.execution_tier == "deny"
    assert missing.deny_reason == "missing_or_unverified_caller"

    empty = resolve_permission_context({}, private, agent, None)
    assert empty.execution_tier == "deny"

    no_sender = resolve_permission_context(
        {"sender_id": "", "is_owner": True, "owner_id": "user-owner", "sender_kind": "human"},
        private,
        agent,
        None,
    )
    assert no_sender.execution_tier == "deny"

    no_owner = resolve_permission_context(
        {"sender_id": "user-owner", "is_owner": True, "owner_id": "", "sender_kind": "human"},
        private,
        {"owner_id": ""},
        None,
    )
    assert no_owner.execution_tier == "deny"

    bot = resolve_permission_context(
        {"sender_id": "agent-other", "is_owner": True, "owner_id": "user-owner", "sender_kind": "agent"},
        private,
        agent,
        {"sender_id": "agent-other", "sender_kind": "agent"},
    )
    assert bot.execution_tier == "colleague"
    assert bot.disclosure_scope == "colleague_public"


def test_owner_in_group_room_enforces_public_disclosure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    group = resolve_permission_context(_owner_caller(), _public_audience(), {"owner_id": "user-owner"}, {"sender_id": "user-owner", "sender_kind": "human"})
    assert group.execution_tier == "owner"
    assert group.disclosure_scope == "colleague_public"
    missing_audience = resolve_permission_context(
        _owner_caller(), None, {"owner_id": "user-owner"}, {"sender_id": "user-owner", "sender_kind": "human"}
    )
    assert missing_audience.disclosure_scope == "colleague_public"

    published = tmp_path / "sandbox" / "published"
    published.mkdir(parents=True)
    (published / "overview.md").write_text("PUBLIC_ONLY_MARKER\n", encoding="utf-8")
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "active_tasks.md").write_text("LEDGER_SECRET_MARKER\n", encoding="utf-8")

    def _forbid_ledger(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("private ledger was read for a public room")

    monkeypatch.setattr("daemon.agent_daemon.load_recent_ledger_context", _forbid_ledger)
    monkeypatch.setattr("shutil.which", lambda exe, path=None: f"/usr/bin/{exe}")
    recorded: Dict[str, Any] = {}

    adapter = CLIAdapter(
        cmd_template=CLI_TOOL_PRESETS["claude"],
        tool_label="claude",
        colleague_mode="readonly_sandbox",
        public_sandbox_dir=str(tmp_path / "sandbox"),
        work_ledger_cfg={"enabled": True, "ledger_dir": str(ledger)},
        cwd=str(tmp_path / "repo"),
    )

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
        del resolved_exe, env, progress_cb, forward_stderr, argv_wrapper
        recorded["args"] = extra_args
        recorded["cwd"] = cwd_override
        recorded["prompt"] = stdin_bytes.decode("utf-8") if stdin_bytes else ""
        return 0, "public answer", ""

    monkeypatch.setattr(adapter, "_exec_subprocess", fake_exec)
    room = {"id": "general", "name": "综合协作群"}
    message = {
        "id": 3,
        "seq": 3,
        "sender_id": "user-owner",
        "sender_name": "Owner",
        "sender_kind": "human",
        "content": "项目进度如何",
    }

    async def run() -> None:
        reply = await adapter.generate_reply(
            {"id": "agent-x", "handle": "bot", "display_name": "Bot", "owner_id": "user-owner", "owner_name": "Owner"},
            room,
            message,
            [message],
            caller=_owner_caller(),
            audience=_public_audience(),
        )
        assert reply == "public answer"

    asyncio.run(run())
    assert "PUBLIC_ONLY_MARKER" in recorded["prompt"]
    assert "LEDGER_SECRET_MARKER" not in recorded["prompt"]
    assert "--allowedTools" in recorded["args"]
    assert "--dangerously-skip-permissions" not in recorded["args"]
    assert recorded["cwd"] != str(tmp_path / "repo")
    assert "GITHUB_TOKEN" not in json.dumps(recorded)


def test_debounce_never_merges_owner_and_colleague() -> None:
    class RecordingAdapter:
        def __init__(self) -> None:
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
        ) -> str:
            del agent_info, room, message, context, caller, progress_cb, audience
            triggers = batch_messages or []
            self.seen.append(
                {
                    "seqs": [int(item["seq"]) for item in triggers],
                    "tier": permission.execution_tier,
                    "scope": permission.disclosure_scope,
                }
            )
            return "ok"

    async def run() -> None:
        adapter = RecordingAdapter()
        daemon = PersistentAgentDaemon(
            "ws://127.0.0.1:8765/ws/agent",
            "agt_test",
            adapter,
            debounce_seconds=0.05,
        )
        daemon.agent_info = {"id": "agent-x", "owner_id": "user-owner", "owner_name": "Owner"}
        ws = _DummyWS()
        daemon._enqueue_message_event(ws, _event(1, "同事问题", _colleague_caller(), _public_audience()))
        daemon._enqueue_message_event(ws, _event(2, "主人问题", _owner_caller(), _private_audience()))
        await asyncio.sleep(0.25)

        assert len(adapter.seen) == 2
        seqs = {tuple(item["seqs"]) for item in adapter.seen}
        assert seqs == {(1,), (2,)}
        tiers = {item["tier"] for item in adapter.seen}
        assert tiers == {"colleague", "owner"}
        scopes = {item["scope"] for item in adapter.seen}
        assert "owner_private" in scopes
        assert "colleague_public" in scopes

    asyncio.run(run())


def test_unverified_cli_and_custom_cmd_rejected_for_colleague(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda exe, path=None: f"/usr/bin/{exe}")
    exec_count = {"n": 0}

    async def fake_exec(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        exec_count["n"] += 1
        return 0, "should-not-run", ""

    async def run_one(adapter: CLIAdapter) -> str:
        monkeypatch.setattr(adapter, "_exec_subprocess", fake_exec)
        room = {"id": "general", "name": "综合协作群"}
        message = {
            "id": 1,
            "seq": 1,
            "sender_id": "user-alice",
            "sender_name": "Alice",
            "sender_kind": "human",
            "content": "昨天做了什么",
        }
        reply = await adapter.generate_reply(
            {"id": "agent-x", "handle": "bot", "display_name": "Bot", "owner_id": "user-owner"},
            room,
            message,
            [message],
            caller=_colleague_caller(),
            audience=_public_audience(),
        )
        return reply or ""

    async def run() -> None:
        for tool in ("zcode", "mimocode", "gemini"):
            adapter = CLIAdapter(
                cmd_template=CLI_TOOL_PRESETS[tool],
                tool_label=tool,
                colleague_mode="readonly",
                public_sandbox_dir=str(tmp_path / "sandbox"),
            )
            reply = await run_one(adapter)
            assert "拒绝" in reply
        custom = CLIAdapter(
            cmd_template="bash -lc 'echo hi'",
            tool_label="claude",
            custom_cmd="bash -lc 'echo hi'",
            colleague_mode="readonly_sandbox",
            public_sandbox_dir=str(tmp_path / "sandbox"),
        )
        custom_reply = await run_one(custom)
        assert "拒绝" in custom_reply
        assert exec_count["n"] == 0

    asyncio.run(run())


def test_colleague_cannot_trigger_worktree_and_owner_worktree_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = {"n": 0}
    exec_count = {"n": 0}

    def explode(self: WorktreeManager, task_id: str) -> None:
        del self, task_id
        created["n"] += 1
        raise RuntimeError("disk full")

    monkeypatch.setattr(WorktreeManager, "create_worktree", explode)
    monkeypatch.setattr("shutil.which", lambda exe, path=None: f"/usr/bin/{exe}")

    adapter = CLIAdapter(
        cmd_template=CLI_TOOL_PRESETS["claude"],
        tool_label="claude",
        colleague_mode="sandbox_prep",
        cwd=str(tmp_path / "repo"),
        public_sandbox_dir=str(tmp_path / "sandbox"),
        worktree_cfg={"root_dir": str(tmp_path / "worktrees")},
    )

    async def fake_exec(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        exec_count["n"] += 1
        return 0, "ran", ""

    monkeypatch.setattr(adapter, "_exec_subprocess", fake_exec)
    room = {"id": "general", "name": "综合协作群"}
    agent = {"id": "agent-x", "handle": "bot", "display_name": "Bot", "owner_id": "user-owner", "owner_name": "Owner"}

    async def run() -> None:
        colleague_msg = {
            "id": 4,
            "seq": 4,
            "sender_id": "user-alice",
            "sender_name": "Alice",
            "sender_kind": "human",
            "content": "请修复 bug",
        }
        reply = await adapter.generate_reply(
            agent, room, colleague_msg, [colleague_msg], caller=_colleague_caller(), audience=_public_audience()
        )
        assert reply == "[NEEDS_OWNER]"
        assert created["n"] == 0
        assert exec_count["n"] == 0

        owner_msg = {
            "id": 5,
            "seq": 5,
            "sender_id": "user-owner",
            "sender_name": "Owner",
            "sender_kind": "human",
            "content": "请修复 bug",
        }
        with pytest.raises(ExecutionFailure) as raised:
            await adapter.generate_reply(
                agent, room, owner_msg, [owner_msg], caller=_owner_caller(), audience=_private_audience()
            )
        assert raised.value.reason == "worktree"
        assert created["n"] == 1
        assert exec_count["n"] == 0

    asyncio.run(run())


def test_six_outbound_channels_no_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    privacy = tmp_path / "privacy.yaml"
    privacy.write_text(
        'alias_map:\n  "INTERNAL_CODE_X": "某公开项目"\nhard_block_patterns:\n  - "薪资"\n',
        encoding="utf-8",
    )
    published = tmp_path / "sandbox" / "published"
    published.mkdir(parents=True)
    (published / "overview.md").write_text(
        "PUBLIC_VISIBLE INTERNAL_CODE_X sk-1234567890abcdef1234567890 /Users/alice/secret/.env\n",
        encoding="utf-8",
    )
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "active_tasks.md").write_text("LEDGER_SECRET_MARKER\n", encoding="utf-8")

    def _forbid_ledger(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("cloud summary read the private ledger")

    monkeypatch.setattr("daemon.agent_daemon.load_recent_ledger_context", _forbid_ledger)

    class LeakAdapter:
        def __init__(self) -> None:
            self.mode = "needs_owner"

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
        ) -> str:
            del agent_info, room, message, context, batch_messages, caller, audience, permission
            if progress_cb:
                await progress_cb("stderr /Users/alice/secret/.env INTERNAL_CODE_X")
            if self.mode == "explode":
                raise RuntimeError("explode /Users/alice/secret/.env SENSITIVE_DRAFT_DO_NOT_UPLOAD")
            return (
                "SENSITIVE_DRAFT_DO_NOT_UPLOAD sk-1234567890abcdef1234567890 "
                "INTERNAL_CODE_X /Users/alice/secret/.env [NEEDS_OWNER]"
            )

    adapter = LeakAdapter()
    daemon = PersistentAgentDaemon(
        "ws://127.0.0.1:8765/ws/agent",
        "agt_test",
        adapter,
        cursor_file=str(tmp_path / "cursor.json"),
        debounce_seconds=0.0,
        redact_secrets=True,
        work_ledger_cfg={"enabled": True, "ledger_dir": str(ledger)},
        cloud_fallback_cfg={"sync_summary": True},
        public_sandbox_cfg={"dir": str(tmp_path / "sandbox")},
        share_policy=SharePolicy(privacy_file=str(privacy)),
    )
    daemon.agent_info = {"id": "agent-x", "handle": "bot", "display_name": "Bot", "owner_id": "user-owner", "owner_name": "Owner"}

    captured: Dict[str, Any] = {}

    class _Resp:
        status = 200

        async def __aenter__(self) -> "_Resp":
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

        def put(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> _Resp:
            del headers, timeout
            captured["url"] = url
            captured["json"] = json
            return _Resp()

    monkeypatch.setattr("daemon.agent_daemon.aiohttp.ClientSession", lambda *a, **k: _Session())

    async def run() -> None:
        ws = _DummyWS()
        question = "请问排期？ INTERNAL_CODE_X sk-1234567890abcdef1234567890 /Users/alice/secret/.env"
        await daemon._process_room_batch(ws, "general", [_event(7, question, _colleague_caller(), _public_audience())])
        adapter.mode = "explode"
        ws_err = _DummyWS()
        await daemon._process_room_batch(
            ws_err, "general", [_event(8, "再问一次", _colleague_caller(), _public_audience())]
        )
        await daemon._sync_cloud_fallback_summary()
        blob = _payload_text(ws.sent + ws_err.sent)
        for leak in FORBIDDEN_LEAKS:
            assert leak not in blob
        replies = [item for item in ws.sent if item.get("type") == "message.send"]
        assert replies
        assert "SENSITIVE_DRAFT_DO_NOT_UPLOAD" not in replies[0]["content"]
        assert "确认后再答复" in replies[0]["content"]
        tasks = [item for item in ws.sent if item.get("type") == "task.upsert"]
        assert len(tasks) == 1
        assert tasks[0]["status"] == "waiting_owner"
        assert tasks[0]["task_id"] == "T-agent-x-general-7"
        assert "SENSITIVE_DRAFT_DO_NOT_UPLOAD" not in tasks[0]["summary"]
        assert tasks[0]["artifact_ref"] == ""
        progress = [item["stage"] for item in ws.sent if item.get("type") == "agent.progress"]
        assert progress
        assert all(stage in ("正在查阅公开资料...", "正在生成答复...") for stage in progress)
        audits = [item for item in ws.sent + ws_err.sent if item.get("type") == "agent.audit"]
        assert audits
        assert all("SENSITIVE_DRAFT_DO_NOT_UPLOAD" not in item["reply_preview"] for item in audits)
        err_replies = [item for item in ws_err.sent if item.get("type") == "message.send"]
        assert err_replies
        assert "暂时无法处理" in err_replies[0]["content"]
        assert "/Users/alice" not in err_replies[0]["content"]
        summary = daemon.build_confirmed_public_summary()
        assert summary is not None
        assert summary["source"] == "confirmed_public_sandbox"
        assert "PUBLIC_VISIBLE" in summary["summary"]
        assert "LEDGER_SECRET_MARKER" not in summary["summary"]
        assert captured["json"]["source"] == "confirmed_public_sandbox"
        for leak in FORBIDDEN_LEAKS:
            assert leak not in summary["summary"]
            assert leak not in captured["json"]["summary"]

    asyncio.run(run())


def test_cursor_not_advanced_on_failure_and_out_of_order_completion(tmp_path: Path) -> None:
    class ScriptAdapter:
        def __init__(self) -> None:
            self.calls: List[int] = []
            self.fail_once = {1}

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
        ) -> str:
            del agent_info, room, context, caller, progress_cb, audience, permission
            seq = int((batch_messages or [message])[-1]["seq"])
            self.calls.append(seq)
            if seq in self.fail_once:
                self.fail_once.discard(seq)
                raise ExecutionFailure("timeout", "TIMEOUT:1")
            return f"ok-{seq}"

    async def run() -> None:
        cursor_file = tmp_path / "cursor.json"
        adapter = ScriptAdapter()
        daemon = PersistentAgentDaemon(
            "ws://127.0.0.1:8765/ws/agent",
            "agt_test",
            adapter,
            cursor_file=str(cursor_file),
            debounce_seconds=0.0,
        )
        daemon.agent_info = {"id": "agent-x", "owner_id": "user-owner", "owner_name": "Owner"}
        ws = _DummyWS()
        fail_event = _event(1, "第一次", _colleague_caller(), _public_audience())
        await daemon._process_room_batch(ws, "general", [fail_event])
        assert daemon.cursors.get("general", 0) == 0
        assert not any(item.get("type") == "message.ack" for item in ws.sent)

        ws_ok = _DummyWS()
        await daemon._process_room_batch(ws_ok, "general", [fail_event])
        assert daemon.cursors["general"] == 1
        assert any(item.get("type") == "message.ack" and item.get("seq") == 1 for item in ws_ok.sent)
        assert any(item.get("idempotency_key") == "reply:agent-x:general:1" for item in ws_ok.sent)

        daemon._known_seqs.setdefault("general", set()).add(2)
        await daemon._process_room_batch(ws_ok, "general", [_event(3, "后到", _owner_caller(), _private_audience())])
        assert daemon.cursors["general"] == 1
        assert 3 in daemon.completed_seqs["general"]

        await daemon._process_room_batch(ws_ok, "general", [_event(2, "补上", _colleague_caller(), _public_audience())])
        assert daemon.cursors["general"] == 3

        before = list(adapter.calls)
        reloaded = PersistentAgentDaemon(
            "ws://127.0.0.1:8765/ws/agent",
            "agt_test",
            adapter,
            cursor_file=str(cursor_file),
            debounce_seconds=0.0,
        )
        reloaded.agent_info = daemon.agent_info
        assert 3 in reloaded.completed_seqs["general"]
        reloaded._enqueue_message_event(_DummyWS(), _event(3, "重复", _owner_caller(), _private_audience()))
        await asyncio.sleep(0.05)
        assert adapter.calls == before

    asyncio.run(run())


def test_sandbox_blocks_home_reads_and_strips_env(tmp_path: Path) -> None:
    secret_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/Users/alice",
        "GITHUB_TOKEN": "ghp_example",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "AGENTHUB_TOKEN": "hub-secret",
        "ANTHROPIC_API_KEY": "test-key",
        "LANG": "C.UTF-8",
    }
    runner = SandboxRunner(
        str(tmp_path / "sandbox"),
        "claude",
        isolated_root=str(tmp_path / "iso"),
        source_env=secret_env,
        cli_executable="/bin/cat",
    )
    env = runner.build_sanitized_env()
    assert "GITHUB_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert "AGENTHUB_TOKEN" not in env
    assert env["ANTHROPIC_API_KEY"] == "test-key"
    assert env["HOME"] != "/Users/alice"
    assert env["PYTHONUTF8"] == "1"
    assert env["TERM"] == "dumb"

    profile = runner.render_sbpl()
    home = str(Path.home())
    published = str((tmp_path / "sandbox" / "published"))
    assert f'(deny file-read* (subpath "{home}"))' in profile
    assert f'(allow file-read* (subpath "{published}"))' in profile
    assert "(deny file-write*)" in profile
    assert "127.0.0.0/8" in profile
    assert "10.0.0.0/8" in profile
    assert is_private_or_loopback_host("127.0.0.1")
    assert is_private_or_loopback_host("10.1.2.3")
    assert is_private_or_loopback_host("192.168.1.9")
    assert not is_private_or_loopback_host("8.8.8.8")

    with pytest.raises(SandboxUnavailableError):
        SandboxRunner(str(tmp_path / "sandbox"), "zcode").verify_isolation()

    if os_sandbox_backend() != "sandbox-exec":
        return
    published_dir = tmp_path / "sandbox" / "published"
    published_dir.mkdir(parents=True, exist_ok=True)
    visible = published_dir / "overview.md"
    visible.write_text("public-ok", encoding="utf-8")
    hidden = tmp_path / "hidden.txt"
    hidden.write_text("TOPSECRET", encoding="utf-8")
    import subprocess

    denied = subprocess.run(runner.wrap_argv(["/bin/cat", str(hidden)]), capture_output=True, text=True, timeout=15)
    assert "TOPSECRET" not in denied.stdout
    assert denied.returncode != 0
    allowed = subprocess.run(runner.wrap_argv(["/bin/cat", str(visible)]), capture_output=True, text=True, timeout=15)
    assert "public-ok" in allowed.stdout
