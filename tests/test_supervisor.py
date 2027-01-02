"""Unit and integration tests for WP-A1 single-host multi-bot supervisor."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon.agent_daemon import DemoAdapter, PersistentAgentDaemon
from daemon.supervisor import BotConfigSpec, DaemonSupervisor, resolve_home_dir


def _write_bot_yaml(
    home_dir: Path,
    filename: str,
    *,
    handle: Optional[str] = None,
    display_name: Optional[str] = None,
    token: str = "tok-default",
    adapter: str = "demo",
    cli_tool: str = "",
    hub: str = "wss://hub.example.test/ws/agent",
    enabled: bool = True,
    no_collector: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> Path:
    bots_dir = home_dir / "bots"
    bots_dir.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "token": token,
        "adapter": adapter,
        "hub": hub,
        "enabled": enabled,
        "no_collector": no_collector,
    }
    if handle is not None:
        payload["handle"] = handle
    if display_name is not None:
        payload["display_name"] = display_name
    if cli_tool:
        payload["cli_tool"] = cli_tool
    if extra:
        payload.update(extra)
    path = bots_dir / filename
    path.write_text(yaml.safe_dump(payload, sort_keys=True, allow_unicode=True), encoding="utf-8")
    return path


def _touch_reload(home_dir: Path, marker: Optional[str] = None) -> None:
    trigger = home_dir / "reload.trigger"
    trigger.write_text(marker or f"{time.time_ns()}\n", encoding="utf-8")


def _read_state(home_dir: Path) -> Dict[str, Any]:
    return json.loads((home_dir / "supervisor.state.json").read_text(encoding="utf-8"))


async def _wait_until(predicate, timeout: float = 4.0, interval: float = 0.03) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


class FakeCollectorService:
    """Deterministic fake CollectorService tracking exact instance & lifecycle counts."""

    def __init__(self, spec: BotConfigSpec, home_dir: Path, tracker: "FakeRuntimeTracker") -> None:
        self.owner_init_handle = spec.handle
        self.home_dir = home_dir
        self.tracker = tracker
        self.started = False
        self.start_count = 0
        self.stop_count = 0
        self._event_cb = None
        self._meta_update_cb = None
        self._sync_summary_cb = None

    def is_console_active(self) -> bool:
        return self.started

    def get_capabilities(self) -> List[str]:
        return ["chat", "collector_v1", "sandbox_v1"]

    def get_console_meta(self) -> Dict[str, Any]:
        return {"collector_enabled": True, "scheduler_leader": True}

    async def start(self) -> None:
        self.started = True
        self.start_count += 1
        self.tracker.active_collectors += 1
        self.tracker.max_concurrent_collectors = max(
            self.tracker.max_concurrent_collectors,
            self.tracker.active_collectors,
        )

    async def stop(self) -> None:
        if self.started:
            self.started = False
            self.tracker.active_collectors -= 1
        self.stop_count += 1


class FakeDaemon:
    """Deterministic fake PersistentAgentDaemon for fast lifecycle testing."""

    def __init__(
        self,
        spec: BotConfigSpec,
        collector_service: Optional[Any],
        is_collector_owner: bool,
        tracker: "FakeRuntimeTracker",
        *,
        fail_auth: bool = False,
        connect_delay: float = 0.0,
    ) -> None:
        self.spec = spec
        self.handle = spec.handle
        self.collector_service = collector_service
        self.is_collector_owner = is_collector_owner
        self.tracker = tracker
        self.fail_auth = fail_auth
        self.connect_delay = connect_delay

        self.agent_info: Dict[str, Any] = {
            "id": f"agent-{spec.handle}",
            "handle": spec.handle,
            "display_name": spec.display_name,
        }
        self._stop_event = asyncio.Event()
        self._connected = False
        self.last_error: str = ""
        self.auth_failed: bool = False
        self.stop_called = False
        self.run_started = False
        self.run_finished = False

    @property
    def is_ws_connected(self) -> bool:
        return self._connected

    async def _emit_console_event(self, payload: Dict[str, Any]) -> None:
        del payload

    async def _emit_console_meta_update(self, meta: Dict[str, Any]) -> None:
        del meta

    async def _sync_cloud_fallback_summary(self) -> bool:
        return True

    def request_stop(self) -> None:
        self._stop_event.set()

    async def stop(self) -> None:
        self.stop_called = True
        self._connected = False
        self._stop_event.set()

    async def run_forever(self) -> None:
        self.run_started = True
        if self.connect_delay > 0:
            await asyncio.sleep(self.connect_delay)
        if self.fail_auth:
            self.auth_failed = True
            self.last_error = "HTTP 401: invalid token"
            self._connected = False
            self.run_finished = True
            return
        self._connected = True
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            raise
        finally:
            self._connected = False
            self.run_finished = True


class FakeRuntimeTracker:
    """Collects all FakeDaemon & FakeCollectorService creations for assertions."""

    def __init__(self, auth_fail_tokens: Optional[set[str]] = None) -> None:
        self.collectors: List[FakeCollectorService] = []
        self.daemons: List[FakeDaemon] = []
        self.daemons_by_handle: Dict[str, List[FakeDaemon]] = {}
        self.active_collectors: int = 0
        self.max_concurrent_collectors: int = 0
        self.auth_fail_tokens: set[str] = auth_fail_tokens or set()

    def collector_factory(self, spec: BotConfigSpec, home_dir: Path) -> FakeCollectorService:
        col = FakeCollectorService(spec, home_dir, self)
        self.collectors.append(col)
        return col

    def daemon_factory(
        self,
        spec: BotConfigSpec,
        collector_service: Optional[Any],
        is_collector_owner: bool,
    ) -> FakeDaemon:
        daemon = FakeDaemon(
            spec,
            collector_service,
            is_collector_owner,
            self,
            fail_auth=(spec.token in self.auth_fail_tokens),
        )
        self.daemons.append(daemon)
        self.daemons_by_handle.setdefault(spec.handle, []).append(daemon)
        return daemon

    def start_count(self, handle: str) -> int:
        return len(self.daemons_by_handle.get(handle, []))

    def latest(self, handle: str) -> FakeDaemon:
        return self.daemons_by_handle[handle][-1]


def test_multi_bot_startup_state_schema_and_pid_lifecycle(tmp_path: Path) -> None:
    """2+ bots start concurrently in one loop, write accurate state + PID, and clean up on shutdown."""
    home = tmp_path / "agenthub"
    runtime_dir = home / "runtime"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "active.json").write_text(json.dumps({"version": "abc123def456"}), encoding="utf-8")

    _write_bot_yaml(
        home,
        "my_claude.yaml",
        display_name="My Claude",
        token="tok-claude",
        adapter="cli",
        cli_tool="claude",
    )
    _write_bot_yaml(
        home,
        "my_codex.yaml",
        display_name="My Codex",
        token="tok-codex",
        adapter="cli",
        cli_tool="codex",
    )
    # Files that MUST be ignored by scanner
    (home / "bots" / ".hidden.yaml").write_text("token: tok-hidden\n", encoding="utf-8")
    (home / "bots" / "draft.yaml.tmp").write_text("token: tok-tmp\n", encoding="utf-8")
    (home / "bots" / "backup.yaml.bak").write_text("token: tok-bak\n", encoding="utf-8")
    (home / "bots" / "no_token.yaml").write_text("handle: missing_tok\nadapter: demo\n", encoding="utf-8")
    (home / "bots" / "corrupt.yaml").write_text("token: [unclosed\n", encoding="utf-8")

    tracker = FakeRuntimeTracker()
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=10.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and _read_state(home)["bots"].get("my_claude", {}).get("state") == "online"
                and _read_state(home)["bots"].get("my_codex", {}).get("state") == "online"
            )

            assert (home / "supervisor.pid").is_file()
            assert int((home / "supervisor.pid").read_text(encoding="utf-8").strip()) == os.getpid()

            state = _read_state(home)
            assert state["pid"] == os.getpid()
            assert state["home_dir"] == str(home.resolve())
            assert state["runtime_version"] == "abc123def456"
            assert state["collector_owner_handle"] == "my_claude"
            assert isinstance(state["started_at"], float)
            assert isinstance(state["updated_at"], float)
            assert set(state["bots"].keys()) == {"my_claude", "my_codex"}

            claude_bot = state["bots"]["my_claude"]
            assert claude_bot["handle"] == "my_claude"
            assert claude_bot["display_name"] == "My Claude"
            assert claude_bot["cli_tool"] == "claude"
            assert claude_bot["adapter"] == "cli"
            assert claude_bot["hub"] == "wss://hub.example.test/ws/agent"
            assert claude_bot["enabled"] is True
            assert claude_bot["state"] == "online"
            assert claude_bot["ws_online"] is True
            assert claude_bot["console_host"] is True
            assert claude_bot["last_error"] == ""
            assert isinstance(claude_bot["updated_at"], float)

            codex_bot = state["bots"]["my_codex"]
            assert codex_bot["console_host"] is False
            assert codex_bot["ws_online"] is True
            assert codex_bot["state"] == "online"

            # Verify no temp files left behind
            leftovers = list(home.glob("supervisor.state.json.*.tmp"))
            assert leftovers == []
        finally:
            await sup.stop()
            await task

        assert not (home / "supervisor.pid").exists()
        assert tracker.active_collectors == 0
        assert all(d.stop_called and d.run_finished for d in tracker.daemons)
        final_state = _read_state(home)
        assert final_state["collector_owner_handle"] is None
        assert final_state["bots"]["my_claude"]["state"] == "stopped"
        assert final_state["bots"]["my_codex"]["state"] == "stopped"

    asyncio.run(scenario())


def test_hot_add_via_reload_trigger_without_restarting_existing_bots(tmp_path: Path) -> None:
    """Adding bot_c.yaml + touching reload.trigger starts bot_c immediately without disturbing bot_a/bot_b."""
    home = tmp_path / "agenthub"
    _write_bot_yaml(home, "bot_a.yaml", token="tok-a")
    _write_bot_yaml(home, "bot_b.yaml", token="tok-b")

    tracker = FakeRuntimeTracker()
    # Long poll_interval proves reload.trigger drives instant reconcile
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=60.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and _read_state(home)["bots"].get("bot_a", {}).get("state") == "online"
                and _read_state(home)["bots"].get("bot_b", {}).get("state") == "online"
            )
            daemon_a = tracker.latest("bot_a")
            daemon_b = tracker.latest("bot_b")

            _write_bot_yaml(home, "bot_c.yaml", display_name="Bot C", token="tok-c")
            _touch_reload(home, "add-bot-c")

            await _wait_until(lambda: _read_state(home)["bots"].get("bot_c", {}).get("state") == "online", timeout=2.0)

            assert tracker.start_count("bot_a") == 1
            assert tracker.start_count("bot_b") == 1
            assert tracker.start_count("bot_c") == 1
            assert tracker.latest("bot_a") is daemon_a
            assert tracker.latest("bot_b") is daemon_b
            assert not daemon_a.stop_called
            assert not daemon_b.stop_called
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_hot_modify_and_disable_only_affects_target_bot(tmp_path: Path) -> None:
    """Modifying bot_a restarts only bot_a; setting enabled: false stops it and marks state == 'stopped'."""
    home = tmp_path / "agenthub"
    _write_bot_yaml(home, "bot_a.yaml", display_name="Bot A v1", token="tok-a", no_collector=True)
    _write_bot_yaml(home, "bot_b.yaml", display_name="Bot B", token="tok-b", no_collector=False)

    tracker = FakeRuntimeTracker()
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=60.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and _read_state(home)["bots"].get("bot_a", {}).get("state") == "online"
                and _read_state(home)["bots"].get("bot_b", {}).get("state") == "online"
            )
            daemon_a_v1 = tracker.latest("bot_a")
            daemon_b_v1 = tracker.latest("bot_b")

            # Hot-modify bot_a only
            _write_bot_yaml(home, "bot_a.yaml", display_name="Bot A v2", token="tok-a", no_collector=True)
            _touch_reload(home, "modify-bot-a")

            await _wait_until(
                lambda: tracker.start_count("bot_a") == 2
                and _read_state(home)["bots"]["bot_a"]["display_name"] == "Bot A v2"
                and _read_state(home)["bots"]["bot_a"]["state"] == "online"
            )
            assert daemon_a_v1.stop_called and daemon_a_v1.run_finished
            assert tracker.start_count("bot_b") == 1
            assert tracker.latest("bot_b") is daemon_b_v1
            assert not daemon_b_v1.stop_called

            # Disable bot_a
            daemon_a_v2 = tracker.latest("bot_a")
            _write_bot_yaml(
                home,
                "bot_a.yaml",
                display_name="Bot A v2",
                token="tok-a",
                enabled=False,
                no_collector=True,
            )
            _touch_reload(home, "disable-bot-a")

            await _wait_until(lambda: _read_state(home)["bots"]["bot_a"]["state"] == "stopped")
            state = _read_state(home)
            assert state["bots"]["bot_a"]["enabled"] is False
            assert state["bots"]["bot_a"]["state"] == "stopped"
            assert state["bots"]["bot_a"]["ws_online"] is False
            assert state["bots"]["bot_a"]["console_host"] is False
            assert daemon_a_v2.stop_called and daemon_a_v2.run_finished
            assert tracker.start_count("bot_b") == 1
            assert state["bots"]["bot_b"]["state"] == "online"
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_hot_remove_stops_bot_and_removes_from_state(tmp_path: Path) -> None:
    """Deleting bot_b.yaml stops bot_b and deletes its entry from supervisor.state.json."""
    home = tmp_path / "agenthub"
    _write_bot_yaml(home, "bot_a.yaml", token="tok-a")
    bot_b_path = _write_bot_yaml(home, "bot_b.yaml", token="tok-b")

    tracker = FakeRuntimeTracker()
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=60.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and set(_read_state(home)["bots"].keys()) == {"bot_a", "bot_b"}
                and _read_state(home)["bots"]["bot_b"]["state"] == "online"
            )
            daemon_a = tracker.latest("bot_a")
            daemon_b = tracker.latest("bot_b")

            bot_b_path.unlink()
            _touch_reload(home, "remove-bot-b")

            await _wait_until(lambda: "bot_b" not in _read_state(home)["bots"])
            assert daemon_b.stop_called and daemon_b.run_finished
            assert tracker.start_count("bot_a") == 1
            assert tracker.latest("bot_a") is daemon_a
            assert not daemon_a.stop_called
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_single_collector_invariant_and_seamless_handoff(tmp_path: Path) -> None:
    """3 bots with no_collector=false create strictly 1 CollectorService; removing owner hands off cleanly."""
    home = tmp_path / "agenthub"
    bot_a_path = _write_bot_yaml(home, "bot_a.yaml", token="tok-a", no_collector=False)
    bot_b_path = _write_bot_yaml(home, "bot_b.yaml", token="tok-b", no_collector=False)
    bot_c_path = _write_bot_yaml(home, "bot_c.yaml", token="tok-c", no_collector=False)

    tracker = FakeRuntimeTracker()
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=60.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and all(
                    _read_state(home)["bots"].get(h, {}).get("state") == "online"
                    for h in ("bot_a", "bot_b", "bot_c")
                )
            )
            # Strictly 1 CollectorService created & running, owned by bot_a (first sorted)
            assert len(tracker.collectors) == 1
            assert tracker.active_collectors == 1
            assert tracker.max_concurrent_collectors == 1
            shared_col = tracker.collectors[0]
            assert tracker.latest("bot_a").collector_service is shared_col
            assert tracker.latest("bot_a").is_collector_owner is True
            assert tracker.latest("bot_b").collector_service is None
            assert tracker.latest("bot_b").is_collector_owner is False
            assert tracker.latest("bot_c").collector_service is None
            assert tracker.latest("bot_c").is_collector_owner is False

            state = _read_state(home)
            assert state["collector_owner_handle"] == "bot_a"
            assert state["bots"]["bot_a"]["console_host"] is True
            assert state["bots"]["bot_b"]["console_host"] is False
            assert state["bots"]["bot_c"]["console_host"] is False

            # Remove collector owner bot_a -> seamless handoff to bot_b without disturbing bot_c
            bot_a_path.unlink()
            _touch_reload(home, "remove-owner-a")

            await _wait_until(
                lambda: _read_state(home)["collector_owner_handle"] == "bot_b"
                and _read_state(home)["bots"]["bot_b"]["state"] == "online"
                and _read_state(home)["bots"]["bot_b"]["console_host"] is True
            )
            assert len(tracker.collectors) == 1
            assert tracker.active_collectors == 1
            assert tracker.max_concurrent_collectors == 1
            assert tracker.latest("bot_b").collector_service is shared_col
            assert tracker.latest("bot_b").is_collector_owner is True
            assert shared_col._event_cb == tracker.latest("bot_b")._emit_console_event
            assert tracker.start_count("bot_c") == 1  # bot_c was NOT restarted

            # Explicitly prefer bot_c via host.yaml primary_collector_bot
            (home / "host.yaml").write_text("primary_collector_bot: bot_c\n", encoding="utf-8")
            _touch_reload(home, "prefer-bot-c")

            await _wait_until(
                lambda: _read_state(home)["collector_owner_handle"] == "bot_c"
                and _read_state(home)["bots"]["bot_c"]["console_host"] is True
                and _read_state(home)["bots"]["bot_b"]["console_host"] is False
            )
            assert len(tracker.collectors) == 1
            assert tracker.active_collectors == 1
            assert tracker.max_concurrent_collectors == 1
            assert tracker.latest("bot_c").collector_service is shared_col
            assert tracker.latest("bot_b").collector_service is None

            # Remove remaining bots -> shared collector stops cleanly, supervisor stays alive
            bot_b_path.unlink()
            bot_c_path.unlink()
            _touch_reload(home, "remove-all")

            await _wait_until(
                lambda: _read_state(home)["bots"] == {}
                and _read_state(home)["collector_owner_handle"] is None
            )
            assert tracker.active_collectors == 0
            assert shared_col.stop_count == 1
            assert not task.done()
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_zero_bots_idle_startup_then_picks_up_first_bot(tmp_path: Path) -> None:
    """Supervisor starts cleanly with zero bots and immediately runs the first bot added."""
    home = tmp_path / "empty_agenthub"
    tracker = FakeRuntimeTracker()
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=60.0,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(lambda: (home / "supervisor.state.json").is_file())
            state = _read_state(home)
            assert state["bots"] == {}
            assert state["collector_owner_handle"] is None
            assert len(tracker.collectors) == 0
            assert not task.done()

            _write_bot_yaml(home, "first_bot.yaml", token="tok-first")
            _touch_reload(home, "first-bot")

            await _wait_until(lambda: _read_state(home)["bots"].get("first_bot", {}).get("state") == "online")
            state = _read_state(home)
            assert state["collector_owner_handle"] == "first_bot"
            assert state["bots"]["first_bot"]["console_host"] is True
            assert len(tracker.collectors) == 1
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_auth_failed_status_and_recovery_on_token_update(tmp_path: Path) -> None:
    """Bots rejected with 401/403 report state == 'auth_failed' and recover when token is updated."""
    home = tmp_path / "agenthub"
    _write_bot_yaml(home, "bot_a.yaml", token="bad-token")

    tracker = FakeRuntimeTracker(auth_fail_tokens={"bad-token"})
    sup = DaemonSupervisor(
        home_dir=home,
        poll_interval=0.2,
        trigger_check_interval=0.03,
        daemon_factory=tracker.daemon_factory,
        collector_factory=tracker.collector_factory,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and _read_state(home)["bots"].get("bot_a", {}).get("state") == "auth_failed"
            )
            state = _read_state(home)
            assert state["bots"]["bot_a"]["ws_online"] is False
            assert "401" in state["bots"]["bot_a"]["last_error"]

            # Wait past a poll cycle to confirm we do NOT tight-loop respawn auth_failed bots
            await asyncio.sleep(0.35)
            assert tracker.start_count("bot_a") == 1

            # Updating token changes SHA-256 fingerprint and restarts cleanly
            _write_bot_yaml(home, "bot_a.yaml", token="good-token")
            _touch_reload(home, "fix-token")

            await _wait_until(lambda: _read_state(home)["bots"]["bot_a"]["state"] == "online")
            assert tracker.start_count("bot_a") == 2
            assert _read_state(home)["bots"]["bot_a"]["last_error"] == ""
        finally:
            await sup.stop()
            await task

    asyncio.run(scenario())


def test_persistent_daemon_lifecycle_hooks_and_default_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify PersistentAgentDaemon manage_collector=False, is_ws_connected, stop(), and supervisor default factory."""
    home = tmp_path / "agenthub"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENTHUB_HOME", str(home))
    assert resolve_home_dir(None) == home.resolve()

    (home / "host.yaml").write_text("hub_url: https://hub.example.org\n", encoding="utf-8")
    _write_bot_yaml(home, "alpha.yaml", token="tok-alpha", hub="", no_collector=False)
    _write_bot_yaml(home, "beta.yaml", token="tok-beta", hub="", no_collector=False)

    sup = DaemonSupervisor(home_dir=None)
    specs = sup.scan_bot_configs()
    assert specs["alpha"].hub_ws_url == "wss://hub.example.org/ws/agent"
    assert specs["beta"].hub_ws_url == "wss://hub.example.org/ws/agent"

    fake_col = FakeCollectorService(specs["alpha"], home, FakeRuntimeTracker())
    owner_daemon = sup._default_daemon_factory(specs["alpha"], fake_col, True)
    non_owner_daemon = sup._default_daemon_factory(specs["beta"], None, False)

    assert owner_daemon.manage_collector is False
    assert owner_daemon.no_collector is False
    assert owner_daemon.collector_service is fake_col
    assert owner_daemon.log_prefix == "[Bot:@alpha]"
    assert non_owner_daemon.manage_collector is False
    assert non_owner_daemon.no_collector is True
    assert non_owner_daemon.collector_service is None
    assert non_owner_daemon.log_prefix == "[Bot:@beta]"

    # Verify is_ws_connected & awaitable/sync stop() + manage_collector=False behavior
    class DummyWS:
        def __init__(self) -> None:
            self.closed = False
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1
            self.closed = True

    async def verify_hooks() -> None:
        daemon = PersistentAgentDaemon(
            "ws://127.0.0.1:1/ws/agent",
            "tok-test",
            DemoAdapter(),
            collector_service=fake_col,  # type: ignore[arg-type]
            manage_collector=False,
            log_prefix="[Bot:@hook]",
        )
        assert daemon.is_ws_connected is False
        ws = DummyWS()
        daemon._active_ws = ws  # type: ignore[assignment]
        assert daemon.is_ws_connected is True

        await daemon.stop()
        assert daemon._stop_event.is_set()
        assert ws.closed is True
        assert ws.close_calls == 1
        assert daemon.is_ws_connected is False

        # run_forever with stop_event already set exits without touching collector start/stop
        await daemon.run_forever()
        assert fake_col.start_count == 0
        assert fake_col.stop_count == 0

        # Backward-compatible synchronous stop() works without await
        daemon2 = PersistentAgentDaemon(
            "ws://127.0.0.1:1/ws/agent",
            "tok-sync",
            DemoAdapter(),
            no_collector=True,
        )
        daemon2.stop()
        assert daemon2._stop_event.is_set()

    asyncio.run(verify_hooks())


def test_real_websocket_supervisor_online_and_401_auth_failed(tmp_path: Path) -> None:
    """Real PersistentAgentDaemon instances under DaemonSupervisor over a real local WS server."""
    from aiohttp import web

    home = tmp_path / "real_ws_hub"
    hello_frames: Dict[str, Dict[str, Any]] = {}

    async def ws_handler(request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "")
        if token == "bad-tok":
            raise web.HTTPUnauthorized(text="invalid token")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        handle = "good_bot" if token == "good-tok" else "peer_bot"
        await ws.send_json(
            {
                "type": "welcome",
                "agent": {"id": f"id-{handle}", "handle": handle, "display_name": f"Display {handle}"},
                "rooms": ["general"],
            }
        )
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "hello":
                    hello_frames[handle] = data
        return ws

    async def scenario() -> None:
        app = web.Application()
        app.router.add_get("/ws/agent", ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        ws_url = f"ws://127.0.0.1:{port}/ws/agent"

        _write_bot_yaml(home, "good_bot.yaml", token="good-tok", hub=ws_url, no_collector=False)
        _write_bot_yaml(home, "peer_bot.yaml", token="peer-tok", hub=ws_url, no_collector=False)
        _write_bot_yaml(home, "bad_bot.yaml", token="bad-tok", hub=ws_url, no_collector=True)

        tracker = FakeRuntimeTracker()
        sup = DaemonSupervisor(
            home_dir=home,
            poll_interval=60.0,
            trigger_check_interval=0.03,
            collector_factory=tracker.collector_factory,
        )
        task = asyncio.create_task(sup.run_forever())
        try:
            await _wait_until(
                lambda: (home / "supervisor.state.json").is_file()
                and _read_state(home)["bots"].get("good_bot", {}).get("state") == "online"
                and _read_state(home)["bots"].get("peer_bot", {}).get("state") == "online"
                and _read_state(home)["bots"].get("bad_bot", {}).get("state") == "auth_failed"
                and "good_bot" in hello_frames
                and "peer_bot" in hello_frames,
                timeout=6.0,
            )
            state = _read_state(home)
            assert state["collector_owner_handle"] == "good_bot"
            assert state["bots"]["good_bot"]["ws_online"] is True
            assert state["bots"]["good_bot"]["display_name"] == "Display good_bot"
            assert state["bots"]["good_bot"]["console_host"] is True
            assert state["bots"]["peer_bot"]["console_host"] is False
            assert state["bots"]["bad_bot"]["ws_online"] is False
            assert "401" in state["bots"]["bad_bot"]["last_error"]
            assert len(tracker.collectors) == 1
            assert tracker.active_collectors == 1
            # Non-owner bot advertises chat-only capabilities
            assert hello_frames["peer_bot"]["capabilities"] == ["chat"]
        finally:
            await sup.stop()
            await task
            await runner.cleanup()

        assert tracker.active_collectors == 0

    asyncio.run(scenario())

