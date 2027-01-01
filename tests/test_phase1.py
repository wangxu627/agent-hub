"""Phase 1 unit tests: permission tiers, session isolation, redaction, work ledger, smart ack, config precedence."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon.agent_daemon import (
    CLI_READONLY_PRESETS,
    CLI_TOOL_PRESETS,
    BaseAdapter,
    CLIAdapter,
    PersistentAgentDaemon,
    RoomSessionStore,
    normalize_hub_ws_url,
    parse_args_with_config,
    redact_sensitive_text,
    resolve_permission_tier,
    select_cli_command,
)
from daemon.work_ledger import collect_work_ledger, load_recent_ledger_context


def test_permission_tier_and_readonly_presets() -> None:
    caller_owner = {
        "sender_id": "user-owner",
        "is_owner": True,
        "owner_id": "user-owner",
        "sender_kind": "human",
    }
    caller_colleague = {
        "sender_id": "user-alice",
        "is_owner": False,
        "owner_id": "user-owner",
        "sender_kind": "human",
    }

    assert resolve_permission_tier(caller_owner) == "owner"
    assert resolve_permission_tier(caller_colleague) == "colleague"
    assert resolve_permission_tier(None, {"owner_id": "u1"}, {"sender_id": "u2"}) == "deny"
    assert resolve_permission_tier(None, {"owner_id": "u1"}, {"sender_id": "u1"}) == "deny"

    for tool in ("claude", "omp", "codex", "codebuddy"):
        owner_cmd, owner_mode = select_cli_command(tool, None, "owner", "readonly")
        assert owner_cmd == CLI_TOOL_PRESETS[tool]
        assert owner_mode == "owner"

        col_cmd, col_mode = select_cli_command(tool, None, "colleague", "readonly")
        assert col_cmd == CLI_READONLY_PRESETS[tool]
        assert col_cmd != CLI_TOOL_PRESETS[tool]
        assert col_mode == "colleague:readonly_sandbox"

    for tool in ("agy", "mcode", "zcode", "gemini", "mimocode"):
        denied_cmd, denied_mode = select_cli_command(tool, None, "colleague", "readonly")
        assert denied_cmd == ""
        assert denied_mode == "colleague:denied"

    full_cmd, full_mode = select_cli_command("claude", None, "colleague", "full")
    assert full_cmd != CLI_TOOL_PRESETS["claude"]
    assert "--allowedTools" in full_cmd
    assert full_mode != "colleague:full"


def test_session_key_isolation(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    store = RoomSessionStore(str(store_path))

    store.set("general", "sid-owner-123", 10, permission_tier="owner")
    store.set("general", "sid-colleague-456", 11, permission_tier="colleague")

    assert store.get("general", permission_tier="owner")["session_id"] == "sid-owner-123"
    assert store.get("general", permission_tier="colleague")["session_id"] == "sid-colleague-456"
    assert "general:owner" in store.data
    assert "general:colleague" in store.data

    # Reload from disk and verify isolation persists
    reloaded = RoomSessionStore(str(store_path))
    assert reloaded.get("general:owner", permission_tier=None)["session_id"] == "sid-owner-123"
    assert reloaded.get("general:colleague", permission_tier=None)["session_id"] == "sid-colleague-456"

    # Clearing colleague session must not touch owner session
    reloaded.clear("general", permission_tier="colleague")
    assert reloaded.get("general", permission_tier="owner")["session_id"] == "sid-owner-123"
    assert reloaded.get("general", permission_tier="colleague") == {}


def test_redact_sensitive_text() -> None:
    sample = (
        "Here are keys: sk-1234567890abcdef1234567890 "
        "ghp_abcdefghijklmnopqrstuvwxyz123456 "
        "agt_my_secret_agent_token_123456 "
        "AIzaSyDummyKeyValue123456789012345 "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQE...\n-----END RSA PRIVATE KEY-----"
    )
    redacted = redact_sensitive_text(sample)
    assert "sk-1234567890abcdef1234567890" not in redacted
    assert "ghp_abcdefghijklmnopqrstuvwxyz123456" not in redacted
    assert "agt_my_secret_agent_token_123456" not in redacted
    assert "AIzaSyDummyKeyValue123456789012345" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "MIIEowIBAAKCAQE" not in redacted
    assert "BEGIN RSA PRIVATE KEY" not in redacted
    assert redacted.count("[REDACTED]") >= 6


def test_work_ledger_writer_and_loader(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "ledger"
    repo_root = Path(__file__).resolve().parent.parent
    out_file = collect_work_ledger(
        workspaces=[str(repo_root)],
        ledger_dir=str(ledger_dir),
        lookback_days=2,
        target_date="2026-12-10",
    )
    assert out_file.exists()
    text = out_file.read_text(encoding="utf-8")
    assert "# Work Ledger - 2026-12-10" in text
    assert f"## Repo: {repo_root.name}" in text

    # Also test active_tasks.md + truncation
    (ledger_dir / "active_tasks.md").write_text("- [ ] Finish Phase 1", encoding="utf-8")
    ctx = load_recent_ledger_context(str(ledger_dir), lookback_days=2, max_chars=200)
    assert "Finish Phase 1" in ctx
    assert len(ctx) <= 200


def test_config_precedence_cli_overrides_yaml(tmp_path: Path) -> None:
    cfg_path = tmp_path / "agent.yaml"
    cfg_path.write_text(
        """
hub: "ws://127.0.0.1:9000/ws/agent"
token: "agt_from_yaml"
adapter: "cli"
cli_tool: "claude"
debounce: 2.5
timeout: 300
permissions:
  colleague_mode: "readonly"
  redact_secrets: true
""".strip(),
        encoding="utf-8",
    )

    ns = parse_args_with_config(["--config", str(cfg_path), "--token", "agt_from_cli", "--debounce", "0.2"])
    assert ns.token == "agt_from_cli"
    assert ns.debounce == 0.2
    assert ns.hub == "ws://127.0.0.1:9000/ws/agent"
    assert ns.cli_tool == "claude"
    assert ns.timeout == 300.0


class _DummyWS:
    def __init__(self) -> None:
        self.closed = False
        self.sent: List[Dict[str, Any]] = []

    async def send_json(self, data: Dict[str, Any]) -> None:
        self.sent.append(data)


class _SlowAdapter(BaseAdapter):
    def __init__(self, delay: float, reply_text: str) -> None:
        self.delay = delay
        self.reply_text = reply_text

    async def generate_reply(
        self,
        agent_info: Dict[str, Any],
        room: Dict[str, Any],
        message: Dict[str, Any],
        context: List[Dict[str, Any]],
        batch_messages: Optional[List[Dict[str, Any]]] = None,
        caller: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        return self.reply_text


def test_smart_ack_timing_branch_and_postprocess() -> None:
    async def run() -> None:
        # Branch 1: fast reply (< ack_delay_seconds) -> NO smart ack sent
        ws_fast = _DummyWS()
        daemon_fast = PersistentAgentDaemon(
            "ws://127.0.0.1:8765/ws/agent",
            "agt_test",
            _SlowAdapter(delay=0.02, reply_text="快速回答结果 sk-1234567890abcdef1234567890"),
            debounce_seconds=0.0,
            async_ack_cfg={"enabled": True, "ack_delay_seconds": 0.5, "notify_owner_on_colleague_task": True},
            redact_secrets=True,
        )
        daemon_fast.agent_info = {"id": "a1", "handle": "bot", "display_name": "Bot", "owner_name": "我 (群主)"}
        event = {
            "room": {"id": "general", "name": "综合协作群"},
            "message": {"id": 1, "seq": 1, "sender_id": "user-alice", "sender_name": "Alice", "sender_handle": "alice", "content": "hi"},
            "context": [],
            "caller": {
                "sender_id": "user-alice",
                "sender_name": "Alice",
                "sender_kind": "human",
                "is_owner": False,
                "owner_id": "user-owner",
                "owner_name": "我 (群主)",
            },
        }
        await daemon_fast._process_room_batch(ws_fast, "general", [event])  # type: ignore[arg-type]
        sent_msgs_fast = [p for p in ws_fast.sent if p.get("type") == "message.send"]
        assert len(sent_msgs_fast) == 1
        assert "正在查阅相关资料处理中" not in sent_msgs_fast[0]["content"]
        assert "[REDACTED]" in sent_msgs_fast[0]["content"]

        # Branch 2: slow reply (> ack_delay_seconds) -> smart ack sent + @owner appended
        ws_slow = _DummyWS()
        daemon_slow = PersistentAgentDaemon(
            "ws://127.0.0.1:8765/ws/agent",
            "agt_test",
            _SlowAdapter(delay=0.15, reply_text="这是完整的分析结果"),
            debounce_seconds=0.0,
            async_ack_cfg={"enabled": True, "ack_delay_seconds": 0.03, "notify_owner_on_colleague_task": True},
            redact_secrets=True,
        )
        daemon_slow.agent_info = {"id": "a1", "handle": "bot", "display_name": "Bot", "owner_name": "我 (群主)"}
        event2 = {
            "room": {"id": "general", "name": "综合协作群"},
            "message": {"id": 2, "seq": 2, "sender_id": "user-alice", "sender_name": "Alice", "sender_handle": "alice", "content": "check"},
            "context": [],
            "caller": {
                "sender_id": "user-alice",
                "sender_name": "Alice",
                "sender_kind": "human",
                "is_owner": False,
                "owner_id": "user-owner",
                "owner_name": "我 (群主)",
            },
        }
        await daemon_slow._process_room_batch(ws_slow, "general", [event2])  # type: ignore[arg-type]
        sent_msgs_slow = [p for p in ws_slow.sent if p.get("type") == "message.send"]
        assert len(sent_msgs_slow) == 2
        assert "正在查阅相关资料处理中" in sent_msgs_slow[0]["content"]
        assert "@我 (群主)" in sent_msgs_slow[1]["content"]

    asyncio.run(run())


def test_cli_adapter_colleague_vs_owner_runtime(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify colleague vs owner tier switches CLI command & session key and logs clearly at runtime."""
    recorded_calls: List[Dict[str, Any]] = []
    store = RoomSessionStore(str(tmp_path / "cli_sessions.json"))
    adapter = CLIAdapter(
        cmd_template="claude -p --dangerously-skip-permissions",
        tool_label="claude",
        session_store=store,
        colleague_mode="readonly",
    )

    monkeypatch.setattr("shutil.which", lambda exe, path=None: f"/usr/bin/{exe}")

    async def fake_exec(
        resolved_exe: str,
        extra_args: List[str],
        stdin_bytes: Optional[bytes],
        env: Dict[str, str],
        cwd_override: Optional[str] = None,
        progress_cb: Any = None,
        **_kwargs: Any,
    ) -> tuple[int, str, str]:
        recorded_calls.append(
            {
                "exe": resolved_exe,
                "args": extra_args,
                "prompt": stdin_bytes.decode("utf-8") if stdin_bytes else "",
            }
        )
        sid = "sid-colleague" if any("--allowedTools" in a for a in extra_args) else "sid-owner"
        return 0, json.dumps({"session_id": sid, "result": f"ok:{sid}"}), ""

    monkeypatch.setattr(adapter, "_exec_subprocess", fake_exec)

    async def run() -> None:
        room = {"id": "general", "name": "综合协作群"}
        agent_info = {"id": "ag1", "handle": "myclaude", "display_name": "我的Claude", "owner_id": "user-owner", "owner_name": "我 (群主)"}

        col_msg = {"id": 10, "seq": 10, "sender_id": "user-alice", "sender_name": "Alice", "sender_handle": "alice", "sender_kind": "human", "content": "昨天做了什么"}
        col_caller = {
            "sender_id": "user-alice",
            "sender_name": "Alice",
            "sender_kind": "human",
            "is_owner": False,
            "owner_id": "user-owner",
            "owner_name": "我 (群主)",
        }
        res_col = await adapter.generate_reply(agent_info, room, col_msg, [col_msg], caller=col_caller)
        assert res_col == "ok:sid-colleague"

        own_msg = {"id": 11, "seq": 11, "sender_id": "user-owner", "sender_name": "我 (群主)", "sender_handle": "me", "sender_kind": "human", "content": "帮我改下代码"}
        own_caller = {
            "sender_id": "user-owner",
            "sender_name": "我 (群主)",
            "sender_kind": "human",
            "is_owner": True,
            "owner_id": "user-owner",
            "owner_name": "我 (群主)",
        }
        private_audience = {"has_non_owner": False, "disclosure_scope": "owner_private"}
        res_own = await adapter.generate_reply(
            agent_info, room, own_msg, [own_msg], caller=own_caller, audience=private_audience
        )
        assert res_own == "ok:sid-owner"

    asyncio.run(run())

    captured = capsys.readouterr().out
    assert "tier=colleague (mode=colleague:readonly_sandbox)" in captured
    assert "tier=owner (mode=owner)" in captured
    assert "--allowedTools" in recorded_calls[0]["args"]
    assert '""' in recorded_calls[0]["args"] or "" in recorded_calls[0]["args"]
    assert "--dangerously-skip-permissions" in recorded_calls[1]["args"]
    assert "已公开沙盒资料" in recorded_calls[0]["prompt"]
    assert "[NEEDS_OWNER]" in recorded_calls[0]["prompt"]
    assert "owner 全权限模式" in recorded_calls[1]["prompt"]
    assert store.get("general", permission_tier="colleague", disclosure_scope="colleague_public")["session_id"] == "sid-colleague"
    assert store.get("general", permission_tier="owner", disclosure_scope="owner_private")["session_id"] == "sid-owner"


def test_normalize_hub_ws_url_for_lan_and_wildcard() -> None:
    assert normalize_hub_ws_url("ws://0.0.0.0:8765/ws/agent") == "ws://127.0.0.1:8765/ws/agent"
    assert normalize_hub_ws_url("ws://192.168.1.50:8765/ws/agent") == "ws://192.168.1.50:8765/ws/agent"
