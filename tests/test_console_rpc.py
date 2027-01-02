"""WP-A tests: CollectorService 15 RPCs, Hub /api/console/* zero-persistence gateway, privacy guards, and PWA/SPA routes."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from daemon.agent_daemon import DemoAdapter, PersistentAgentDaemon, parse_args_with_config
from daemon.collector.config import CollectorConfig, load_collector_config, save_collector_config
from daemon.collector.daemon_loop import main as collector_cli_main
from daemon.collector.models import (
    AgentDef,
    DiscoverySnapshot,
    Evidence,
    McpServerInfo,
    ScanResult,
    WorkspaceCandidate,
)
from daemon.collector_service import CollectorService, is_loopback_hub_url
from server.app import create_app


async def _collect_until(ws, predicate, timeout: float = 5.0) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError(f"timed out waiting for websocket event; saw {events!r}")
        msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING, WSMsgType.ERROR):
            events.append({"type": "__closed__", "ws_type": str(msg.type)})
            if predicate({"type": "__closed__"}):
                return events
            raise AssertionError(f"socket closed before match; saw {events!r}")
        if msg.type != WSMsgType.TEXT:
            continue
        event = msg.json()
        events.append(event)
        if predicate(event):
            return events


def _dump_hub_sqlite_text(db) -> str:
    tables = [
        r[0]
        for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    parts: List[str] = []
    for tbl in tables:
        rows = db.conn.execute(f"SELECT * FROM {tbl}").fetchall()
        for row in rows:
            parts.append(json.dumps(dict(row), ensure_ascii=False))
    return "\n".join(parts)


def test_is_loopback_hub_url_and_config_roundtrip(tmp_path: Path) -> None:
    assert is_loopback_hub_url("ws://127.0.0.1:8765/ws/agent") is True
    assert is_loopback_hub_url("wss://localhost:8765/ws/agent") is True
    assert is_loopback_hub_url("ws://[::1]:8765/ws/agent") is True
    assert is_loopback_hub_url("wss://app.example.com:20191/ws/agent") is False
    assert is_loopback_hub_url("ws://192.168.1.50:8765/ws/agent") is False
    assert is_loopback_hub_url("") is False

    cfg = CollectorConfig.from_dict(
        {
            "collector": {
                "data_dir": str(tmp_path / "col"),
                "lookback_days": 5,
                "auto_run": True,
                "console": {
                    "enabled": True,
                    "privacy_mode": "invalid_mode_value",
                },
            }
        }
    )
    assert cfg.console_enabled is True
    assert cfg.console_privacy_mode == "standard"  # invalid falls back to standard
    assert cfg.auto_run is True
    assert cfg.lookback_days == 5

    cfg.console_privacy_mode = "full_owner"
    out_path = save_collector_config(cfg, tmp_path / "collector.yaml")
    reloaded = load_collector_config(out_path)
    assert reloaded.console_privacy_mode == "full_owner"
    assert reloaded.console_enabled is True
    assert reloaded.auto_run is True


def test_legacy_gui_removed_and_cli_help(capsys) -> None:
    root = Path(__file__).resolve().parent.parent
    assert not (root / "daemon" / "collector" / "gui.py").exists()
    assert not (root / "scripts" / "start_collector.cmd").exists()
    assert not (root / "scripts" / "start_collector.ps1").exists()

    rc = collector_cli_main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "/console" in captured.out
    assert "daemon.agent_daemon" in captured.out

    with pytest.raises(SystemExit) as exc_info:
        collector_cli_main(["--gui"])
    assert exc_info.value.code != 0


def test_agent_daemon_cli_no_collector_and_agent_config_flag(tmp_path: Path) -> None:
    cfg_file = tmp_path / "agent.yaml"
    cfg_file.write_text(
        "token: agt_test_123456\n"
        "collector:\n"
        "  enabled: true\n"
        "  data_dir: " + str(tmp_path / "col").replace("\\", "/") + "\n"
        "  console:\n"
        "    enabled: true\n"
        "    privacy_mode: disabled\n",
        encoding="utf-8",
    )
    ns = parse_args_with_config(["--agent-config", str(cfg_file), "--no-collector"])
    assert ns.no_collector is True
    assert ns.collector_cfg["console"]["privacy_mode"] == "disabled"

    daemon_no_col = PersistentAgentDaemon(
        "ws://127.0.0.1:8765/ws/agent",
        "agt_test_123456",
        DemoAdapter(),
        no_collector=True,
    )
    hello = daemon_no_col._build_hello_payload()
    assert hello["capabilities"] == ["chat"]
    assert hello["console_meta"] is None

    daemon_disabled = PersistentAgentDaemon(
        "ws://127.0.0.1:8765/ws/agent",
        "agt_test_123456",
        DemoAdapter(),
        collector_cfg=ns.collector_cfg,
    )
    hello2 = daemon_disabled._build_hello_payload()
    assert hello2["capabilities"] == ["chat"]
    assert hello2["console_meta"] is None


def test_console_auth_impersonation_offline_disabled_and_timeout(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "auth.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        app["console_rpc_timeout"] = 0.25
        async with TestServer(app) as server:
            anon = TestClient(server)
            owner = TestClient(server)
            bob = TestClient(server)
            await anon.start_server()
            await owner.start_server()
            await bob.start_server()
            try:
                # 1. Unauthenticated -> 401
                assert (await anon.get("/api/console/agents")).status == 401
                assert (
                    await anon.post("/api/console/agent-architect/rpc", json={"action": "collector.status"})
                ).status == 401

                # Login admin owner ('me') & register colleague ('bob')
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                assert (
                    await bob.post(
                        "/api/auth/register",
                        json={"handle": "bob", "display_name": "Bob", "password": "bobpass"},
                    )
                ).status == 201

                # Create Bob's own agent
                bob_ag_resp = await bob.post("/api/agents", json={"display_name": "Bob Bot"})
                assert bob_ag_resp.status == 201
                bob_agent = (await bob_ag_resp.json())["agent"]
                bob_agent_id = bob_agent["id"]

                # GET /api/console/agents returns strictly real owner's agents
                owner_list = await (await owner.get("/api/console/agents")).json()
                assert [a["id"] for a in owner_list["agents"]] == ["agent-architect"]
                bob_list = await (await bob.get("/api/console/agents")).json()
                assert [a["id"] for a in bob_list["agents"]] == [bob_agent_id]

                # 2. Not found -> 404 (missing id or human id)
                assert (
                    await owner.post("/api/console/does-not-exist/rpc", json={"action": "collector.status"})
                ).status == 404
                assert (
                    await owner.post("/api/console/user-owner/rpc", json={"action": "collector.status"})
                ).status == 404

                # 3. Cross-user unauthorized -> 403 NOT_AGENT_OWNER
                r_bob_cross = await bob.post(
                    "/api/console/agent-architect/rpc",
                    json={"action": "collector.status", "params": {}},
                )
                assert r_bob_cross.status == 403
                assert (await r_bob_cross.json())["error_code"] == "NOT_AGENT_OWNER"

                # 4. Admin impersonation MUST ALSO be rejected -> 403 NOT_AGENT_OWNER
                r_admin_impersonate = await owner.post(
                    f"/api/console/{bob_agent_id}/rpc",
                    json={
                        "action": "collector.status",
                        "params": {"owner_id": bob_agent["owner_id"], "sender_id": bob_agent["owner_id"]},
                        "owner_id": bob_agent["owner_id"],
                        "acting_user_id": bob_agent["owner_id"],
                    },
                )
                assert r_admin_impersonate.status == 403
                assert (await r_admin_impersonate.json())["error_code"] == "NOT_AGENT_OWNER"

                # 5. Offline agent -> 409 AGENT_OFFLINE
                r_off = await owner.post(
                    "/api/console/agent-architect/rpc",
                    json={"action": "collector.status", "params": {}},
                )
                assert r_off.status == 409
                assert (await r_off.json())["error_code"] == "AGENT_OFFLINE"

                # 6. Online agent WITHOUT collector_v1 capability -> 403 CONSOLE_DISABLED
                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_ag:
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "welcome")
                    await ws_ag.send_json({"type": "hello", "adapter": "demo", "capabilities": ["chat"]})
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "replay.done")

                    r_dis = await owner.post(
                        "/api/console/agent-architect/rpc",
                        json={"action": "collector.status", "params": {}},
                    )
                    assert r_dis.status == 403
                    assert (await r_dis.json())["error_code"] == "CONSOLE_DISABLED"

                # 7. Online agent WITH collector_v1 that hangs -> 504 RPC_TIMEOUT + zero leak
                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_ag:
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "welcome")
                    await ws_ag.send_json(
                        {
                            "type": "hello",
                            "adapter": "demo",
                            "capabilities": ["chat", "collector_v1", "sandbox_v1"],
                            "console_meta": {"hostname": "TEST-HOST", "platform": "win32"},
                        }
                    )
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "replay.done")

                    r_to = await owner.post(
                        "/api/console/agent-architect/rpc",
                        json={"action": "collector.status", "params": {}},
                    )
                    assert r_to.status == 504
                    assert (await r_to.json())["error_code"] == "RPC_TIMEOUT"
                    assert len(app["hub"].pending_console_rpcs) == 0

                # 8. Disconnect mid-RPC -> 409 AGENT_OFFLINE + zero leak
                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_ag:
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "welcome")
                    await ws_ag.send_json(
                        {
                            "type": "hello",
                            "adapter": "demo",
                            "capabilities": ["chat", "collector_v1", "sandbox_v1"],
                        }
                    )
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "replay.done")

                    rpc_task = asyncio.create_task(
                        owner.post(
                            "/api/console/agent-architect/rpc",
                            json={"action": "collector.status", "params": {}},
                        )
                    )
                    req_events = await _collect_until(ws_ag, lambda ev: ev.get("type") == "console.rpc.request")
                    assert req_events[-1]["verified_owner_id"] == "user-owner"
                    await ws_ag.close()
                    r_disc = await rpc_task
                    assert r_disc.status == 409
                    assert (await r_disc.json())["error_code"] == "AGENT_OFFLINE"
                    assert len(app["hub"].pending_console_rpcs) == 0
            finally:
                await anon.close()
                await owner.close()
                await bob.close()

    asyncio.run(run())


def test_presence_snapshot_strips_console_meta_for_non_owners(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "presence.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        async with TestServer(app) as server:
            owner = TestClient(server)
            bob = TestClient(server)
            await owner.start_server()
            await bob.start_server()
            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                assert (
                    await bob.post(
                        "/api/auth/register",
                        json={"handle": "bob", "display_name": "Bob", "password": "bobpass"},
                    )
                ).status == 201

                async with owner.ws_connect("/ws/user") as ws_owner, bob.ws_connect("/ws/user") as ws_bob:
                    await _collect_until(ws_owner, lambda ev: ev.get("type") == "presence.snapshot")
                    await _collect_until(ws_bob, lambda ev: ev.get("type") == "presence.snapshot")

                    async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_ag:
                        await _collect_until(ws_ag, lambda ev: ev.get("type") == "welcome")
                        await ws_ag.send_json(
                            {
                                "type": "hello",
                                "adapter": "cli:omp",
                                "capabilities": ["chat", "collector_v1", "sandbox_v1"],
                                "console_meta": {
                                    "hostname": "OWNER-SECRET-HOST",
                                    "platform": "darwin",
                                    "collector_enabled": True,
                                    "collector_auto_run": False,
                                    "scheduler_leader": False,
                                    "privacy_mode": "standard",
                                    "allow_private_reads": True,
                                    "last_collected_at": None,
                                },
                            }
                        )
                        await _collect_until(ws_ag, lambda ev: ev.get("type") == "replay.done")

                        owner_snaps = await _collect_until(
                            ws_owner,
                            lambda ev: ev.get("type") == "presence.snapshot"
                            and any(
                                p["id"] == "agent-architect" and (p.get("console_meta") or {}).get("hostname") == "OWNER-SECRET-HOST"
                                for p in ev.get("participants", [])
                            ),
                        )
                        owner_ag = next(
                            p for p in owner_snaps[-1]["participants"] if p["id"] == "agent-architect"
                        )
                        assert owner_ag["capabilities"] == ["chat", "collector_v1", "sandbox_v1"]
                        assert owner_ag["console_meta"]["hostname"] == "OWNER-SECRET-HOST"

                        bob_snaps = await _collect_until(
                            ws_bob,
                            lambda ev: ev.get("type") == "presence.snapshot"
                            and any(
                                p["id"] == "agent-architect" and p.get("adapter_name") == "cli:omp"
                                for p in ev.get("participants", [])
                            ),
                        )
                        bob_ag = next(
                            p for p in bob_snaps[-1]["participants"] if p["id"] == "agent-architect"
                        )
                        assert "capabilities" not in bob_ag
                        assert "console_meta" not in bob_ag
                        assert "OWNER-SECRET-HOST" not in json.dumps(bob_snaps, ensure_ascii=False)

                        # Also check /api/bootstrap pruning
                        owner_boot = await (await owner.get("/api/bootstrap")).json()
                        bob_boot = await (await bob.get("/api/bootstrap")).json()
                        ob_ag = next(p for p in owner_boot["participants"] if p["id"] == "agent-architect")
                        bb_ag = next(p for p in bob_boot["participants"] if p["id"] == "agent-architect")
                        assert ob_ag["console_meta"]["hostname"] == "OWNER-SECRET-HOST"
                        assert "console_meta" not in bb_ag
                        assert "capabilities" not in bb_ag

                        # console.meta.update refreshes owner only, still stripped for Bob
                        await ws_ag.send_json(
                            {
                                "type": "console.meta.update",
                                "console_meta": {
                                    "hostname": "OWNER-SECRET-HOST-V2",
                                    "platform": "darwin",
                                    "collector_auto_run": True,
                                },
                            }
                        )
                        owner_u = await _collect_until(
                            ws_owner,
                            lambda ev: ev.get("type") == "presence.snapshot"
                            and any(
                                p["id"] == "agent-architect"
                                and (p.get("console_meta") or {}).get("hostname") == "OWNER-SECRET-HOST-V2"
                                for p in ev.get("participants", [])
                            ),
                        )
                        assert owner_u
                        bob_u = await _collect_until(ws_bob, lambda ev: ev.get("type") == "presence.snapshot")
                        assert "OWNER-SECRET-HOST-V2" not in json.dumps(bob_u, ensure_ascii=False)
            finally:
                await owner.close()
                await bob.close()

    asyncio.run(run())


def test_all_15_rpc_actions_console_events_and_zero_hub_persistence(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "collector_data"
    sandbox_dir = tmp_path / "public_sandbox"
    privacy_file = tmp_path / "privacy.yaml"
    privacy_file.write_text(
        "hard_block_patterns:\n  - INTERNAL_BLOCK_TERM\nalias_map:\n  RAW_CODENAME: PUBLIC_ALIAS\n",
        encoding="utf-8",
    )

    # Patch Scanner.discover so collector.scan runs fast & deterministically with $HOME paths
    def _fake_discover(self):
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
                        notes=f"cfg in {fake_home / '.claude'}",
                    ),
                    installed=True,
                    version="1.2.3",
                    evidence=[Evidence(kind="config", detail=f"found {fake_home / '.claude'}", path=str(fake_home / ".claude" / "settings.json"))],
                    paths=[str(fake_home / ".claude")],
                    command_path=str(fake_home / ".local" / "bin" / "claude"),
                )
            ],
            mcp_servers=[
                McpServerInfo(
                    name="demo-mcp",
                    source_agent="claude_code",
                    config_path=str(fake_home / ".claude.json"),
                    transport="stdio",
                    target=str(fake_home / "bin" / "mcp-server"),
                )
            ],
            workspaces=[
                WorkspaceCandidate(
                    path=str(fake_home / "workspace" / "proj-alpha"),
                    name="proj-alpha",
                    is_git=True,
                    sources=[f"git:{fake_home / 'workspace' / 'proj-alpha'}"],
                    last_seen_ts=1700000000.0,
                )
            ],
        )

    monkeypatch.setattr("daemon.collector_service.Scanner.discover", _fake_discover)

    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "hub.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        sync_calls: List[int] = []

        async def _fake_sync() -> bool:
            sync_calls.append(1)
            return True

        async with TestServer(app) as server:
            hub_ws_url = f"ws://127.0.0.1:{server.port}/ws/agent"
            owner = TestClient(server)
            bob = TestClient(server)
            await owner.start_server()
            await bob.start_server()

            cfg = CollectorConfig(
                data_dir=str(data_dir),
                public_sandbox_dir=str(sandbox_dir),
                privacy_file=str(privacy_file),
                enabled_agents=[],
                git_enabled=False,
                console_enabled=True,
                console_privacy_mode="standard",
                auto_run=False,
            )
            svc = CollectorService(
                hub_ws_url=hub_ws_url,
                config_path=data_dir / "collector.yaml",
                config=cfg,
                home=fake_home,
                sync_summary_cb=_fake_sync,
            )
            daemon = PersistentAgentDaemon(
                hub_ws_url=hub_ws_url,
                token="dev-token-architect",
                adapter=DemoAdapter(),
                collector_service=svc,
                public_sandbox_cfg={"dir": str(sandbox_dir)},
            )
            daemon_task = asyncio.create_task(daemon.run_forever())

            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                assert (
                    await bob.post(
                        "/api/auth/register",
                        json={"handle": "bob", "display_name": "Bob", "password": "bobpass"},
                    )
                ).status == 201

                async with owner.ws_connect("/ws/user") as ws_owner, bob.ws_connect("/ws/user") as ws_bob:
                    # Wait until agent-architect is online with collector_v1
                    await _collect_until(
                        ws_owner,
                        lambda ev: ev.get("type") == "presence.snapshot"
                        and any(
                            p["id"] == "agent-architect"
                            and p.get("online")
                            and "collector_v1" in (p.get("capabilities") or [])
                            for p in ev.get("participants", [])
                        ),
                    )
                    await _collect_until(ws_bob, lambda ev: ev.get("type") == "presence.snapshot")

                    async def call_rpc(action: str, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
                        resp = await owner.post(
                            "/api/console/agent-architect/rpc",
                            json={"action": action, "params": params or {}},
                        )
                        assert resp.status == 200, f"{action} failed: {resp.status} {await resp.text()}"
                        body = await resp.json()
                        assert body["ok"] is True
                        return body["data"]

                    # 1. collector.status
                    st = await call_rpc("collector.status")
                    assert st["privacy_mode"] == "standard"
                    assert st["allow_private_reads"] is True  # loopback 127.0.0.1
                    assert st["auto_run"] is False
                    assert "total_events" in st["stats"]
                    assert "project_count" in st["stats"]
                    assert "digest_count" in st["stats"]

                    # 2. collector.scan ($HOME folded to ~)
                    scan = await call_rpc("collector.scan")
                    scan_blob = json.dumps(scan, ensure_ascii=False)
                    assert str(fake_home) not in scan_blob
                    assert fake_home.as_posix() not in scan_blob
                    assert scan["agents"][0]["main_path"] == "~/.claude"
                    assert scan["agents"][0]["evidence"][0]["path"] == "~/.claude/settings.json"
                    assert scan["mcp_servers"][0]["config_path"] == "~/.claude.json"
                    assert scan["workspaces"][0]["path"] == "~/workspace/proj-alpha"

                    # 3. collector.config.update (hot reload + save to collector.yaml)
                    upd = await call_rpc(
                        "collector.config.update",
                        {
                            "enabled_agents": [],
                            "cli_tool": "omp",
                            "model": "test-model-v1",
                            "collect_interval_minutes": 15,
                            "summarize_interval_minutes": 60,
                            "lookback_days": 4,
                            "mcp_enabled": True,
                            "mcp_servers": ["demo-mcp"],
                        },
                    )
                    assert upd["config"]["summarizer"]["model"] == "test-model-v1"
                    assert upd["config"]["schedule"]["lookback_days"] == 4
                    assert upd["config"]["sources"]["mcp_enabled"] is True
                    assert upd["config"]["sources"]["mcp_servers"] == ["demo-mcp"]
                    assert (data_dir / "collector.yaml").is_file()
                    reloaded = load_collector_config(data_dir / "collector.yaml")
                    assert reloaded.model == "test-model-v1"
                    assert reloaded.lookback_days == 4
                    # Disable external MCP before collector.run so unit test does not shell out to external CLI
                    await call_rpc("collector.config.update", {"mcp_enabled": False})

                    # 4. collector.daemon.toggle + single-instance .scheduler.lock
                    tog_on = await call_rpc("collector.daemon.toggle", {"auto_run": True})
                    assert tog_on["auto_run"] is True
                    assert tog_on["scheduler_leader"] is True
                    assert (data_dir / ".scheduler.lock").is_file()

                    # Second CollectorService on same data_dir must NOT become leader, but handles RPCs
                    svc2 = CollectorService(
                        hub_ws_url=hub_ws_url,
                        config_path=data_dir / "collector.yaml",
                        config=CollectorConfig(data_dir=str(data_dir), auto_run=True),
                        home=fake_home,
                    )
                    await svc2.start()
                    try:
                        assert svc2.scheduler_leader is False
                        r2 = await svc2.handle_rpc("collector.status", {})
                        assert r2["ok"] is True
                        assert r2["data"]["scheduler_leader"] is False
                    finally:
                        await svc2.stop()

                    tog_off = await call_rpc("collector.daemon.toggle", {"auto_run": False})
                    assert tog_off["auto_run"] is False
                    assert tog_off["scheduler_leader"] is False

                    # 5. collector.note.add (default visibility=private)
                    note_priv = await call_rpc(
                        "collector.note.add",
                        {"text": "SECRET_NOTE_ALPHA_9981 个人复盘备忘", "project_name": "ProjAlpha"},
                    )
                    assert note_priv["event_id"].startswith("quick_note:")
                    assert note_priv["project_name"] == "ProjAlpha"
                    note_pub = await call_rpc(
                        "collector.note.add",
                        {"text": "PUBLIC_PROGRESS_BETA_2201 已完成核心接口", "project_name": "ProjBeta", "visibility": "public"},
                    )
                    assert note_pub["project_name"] == "ProjBeta"

                    # 6. collector.run (async job -> console.event ONLY to owner)
                    today_str = datetime.date.today().strftime("%Y-%m-%d")
                    run_res = await call_rpc(
                        "collector.run",
                        {"mode": "collect_and_summarize", "target_date": today_str, "use_llm": False},
                    )
                    job_id = run_res["job_id"]
                    assert job_id.startswith("cjob_")
                    assert run_res["status"] == "running"

                    owner_run_events = await _collect_until(
                        ws_owner,
                        lambda ev: ev.get("type") == "console.event"
                        and ev.get("job_id") == job_id
                        and ev.get("event") == "job.done",
                    )
                    assert any(ev.get("event") == "job.progress" for ev in owner_run_events if ev.get("job_id") == job_id)
                    done_ev = owner_run_events[-1]
                    assert done_ev["agent_id"] == "agent-architect"
                    assert done_ev["result"]["digest_meta"]["period_key"] == today_str
                    assert svc.last_collected_at is not None

                    # 7. collector.reports.get (daily_public, daily_private, weekly, projects)
                    rep_pub = await call_rpc("collector.reports.get", {"kind": "daily_public", "period_key": today_str})
                    assert "PUBLIC_PROGRESS_BETA_2201" in rep_pub["markdown"]
                    assert "SECRET_NOTE_ALPHA_9981" not in rep_pub["markdown"]
                    assert today_str in rep_pub["available_periods"]

                    rep_priv = await call_rpc("collector.reports.get", {"kind": "daily_private", "period_key": today_str})
                    assert "SECRET_NOTE_ALPHA_9981" in rep_priv["markdown"]

                    rep_week = await call_rpc("collector.reports.get", {"kind": "weekly"})
                    assert "PUBLIC_PROGRESS_BETA_2201" in rep_week["markdown"]

                    rep_proj = await call_rpc("collector.reports.get", {"kind": "projects"})
                    assert any(c["project_name"] == "ProjBeta" for c in rep_proj["project_cards"])

                    # 8. collector.curate_draft
                    draft = await call_rpc("collector.curate_draft", {"target_date": today_str})
                    assert draft["draft_name"] == f"{today_str}.md"
                    assert "PUBLIC_PROGRESS_BETA_2201" in draft["draft_preview"]

                    # 9. sandbox.list
                    sb_list = await call_rpc("sandbox.list")
                    assert sb_list["has_policy"] is True
                    assert any(d["name"] == f"{today_str}.md" for d in sb_list["drafts"])
                    assert sb_list["published"] == []

                    # 10. sandbox.read (draft + policy)
                    sb_read_draft = await call_rpc("sandbox.read", {"kind": "draft", "name": f"{today_str}.md"})
                    assert "PUBLIC_PROGRESS_BETA_2201" in sb_read_draft["content"]
                    sb_read_policy = await call_rpc("sandbox.read", {"kind": "policy"})
                    assert sb_read_policy["name"] == "policy.md"
                    assert "事实层" in sb_read_policy["content"]

                    # 11. sandbox.preview_sanitize
                    fake_key = "sk-" + ("a" * 24) + "123456"
                    prev = await call_rpc(
                        "sandbox.preview_sanitize",
                        {"content": f"RAW_CODENAME key={fake_key} INTERNAL_BLOCK_TERM"},
                    )
                    assert prev["changed"] is True
                    assert "PUBLIC_ALIAS" in prev["clean_content"]
                    assert fake_key not in prev["clean_content"]
                    assert any("INTERNAL_BLOCK_TERM" in w for w in prev["warnings"])

                    # 12. sandbox.publish (draft_confirm + manual content)
                    pub1 = await call_rpc("sandbox.publish", {"name": f"{today_str}.md"})
                    assert pub1["name"] == f"{today_str}.md"
                    assert pub1["synced_cloud_summary"] is True
                    assert len(sync_calls) == 1

                    pub2 = await call_rpc(
                        "sandbox.publish",
                        {
                            "name": "manual-brief.md",
                            "content": "PUBLISHED_SANDBOX_FACT_5510 公开进展摘要",
                            "source": "manual",
                        },
                    )
                    assert pub2["name"] == "manual-brief.md"
                    assert pub2["synced_cloud_summary"] is True

                    sb_list2 = await call_rpc("sandbox.list")
                    pub_map = {p["name"]: p for p in sb_list2["published"]}
                    assert pub_map[f"{today_str}.md"]["sha256_ok"] is True
                    assert pub_map["manual-brief.md"]["sha256_ok"] is True

                    sb_read_pub = await call_rpc("sandbox.read", {"kind": "published", "name": "manual-brief.md"})
                    assert "PUBLISHED_SANDBOX_FACT_5510" in sb_read_pub["content"]

                    # 13. collector.qa.ask (colleague strictly sees published/ ONLY; owner sees private note)
                    qa_col = await call_rpc(
                        "collector.qa.ask",
                        {"question": "最近进展是什么", "scope": "colleague", "use_llm": False},
                    )
                    qa_col_evs = await _collect_until(
                        ws_owner,
                        lambda ev: ev.get("type") == "console.event"
                        and ev.get("job_id") == qa_col["job_id"]
                        and ev.get("event") == "job.done",
                    )
                    col_answer = qa_col_evs[-1]["result"]["answer"]
                    assert "PUBLISHED_SANDBOX_FACT_5510" in col_answer
                    assert "SECRET_NOTE_ALPHA_9981" not in col_answer

                    qa_own = await call_rpc(
                        "collector.qa.ask",
                        {"question": "SECRET_NOTE_ALPHA_9981", "scope": "owner", "use_llm": False},
                    )
                    qa_own_evs = await _collect_until(
                        ws_owner,
                        lambda ev: ev.get("type") == "console.event"
                        and ev.get("job_id") == qa_own["job_id"]
                        and ev.get("event") == "job.done",
                    )
                    own_answer = qa_own_evs[-1]["result"]["answer"]
                    assert "SECRET_NOTE_ALPHA_9981" in own_answer

                    # 14. sandbox.revoke
                    rev = await call_rpc("sandbox.revoke", {"name": "manual-brief.md"})
                    assert rev["removed"] is True
                    sb_list3 = await call_rpc("sandbox.list")
                    assert all(p["name"] != "manual-brief.md" for p in sb_list3["published"])

                    # 15. sandbox.policy.update
                    pol = await call_rpc(
                        "sandbox.policy.update",
                        {"content": "# Custom Policy\nPOLICY_MARKER_7733\n"},
                    )
                    assert pol["updated"] is True
                    assert pol["size"] > 0
                    pol_read = await call_rpc("sandbox.read", {"kind": "policy"})
                    assert "POLICY_MARKER_7733" in pol_read["content"]

                    # Verify colleague NEVER received ANY console.event!
                    sentinel_resp = await owner.post(
                        "/api/rooms/general/messages",
                        json={"content": "sentinel-check-bob-no-console-events"},
                    )
                    assert sentinel_resp.status == 201
                    bob_events = await _collect_until(
                        ws_bob,
                        lambda ev: ev.get("type") == "message.created"
                        and (ev.get("message") or {}).get("content") == "sentinel-check-bob-no-console-events",
                    )
                    assert not any(ev.get("type") == "console.event" for ev in bob_events)

                    # Verify ZERO Hub SQLite persistence of personal memory / notes / drafts / policy / config!
                    hub_dump = _dump_hub_sqlite_text(app["db"])
                    for secret_marker in (
                        "SECRET_NOTE_ALPHA_9981",
                        "PUBLIC_PROGRESS_BETA_2201",
                        "PUBLISHED_SANDBOX_FACT_5510",
                        "POLICY_MARKER_7733",
                        "test-model-v1",
                    ):
                        assert secret_marker not in hub_dump
            finally:
                daemon.stop()
                daemon_task.cancel()
                try:
                    await daemon_task
                except asyncio.CancelledError:
                    pass
                await owner.close()
                await bob.close()

    asyncio.run(run())


def test_standard_privacy_guard_non_loopback_and_no_remote_escalation(tmp_path: Path) -> None:
    async def run() -> None:
        data_dir = tmp_path / "col"
        sandbox_dir = tmp_path / "sb"
        cfg_path = data_dir / "collector.yaml"
        cfg = CollectorConfig(
            data_dir=str(data_dir),
            public_sandbox_dir=str(sandbox_dir),
            enabled_agents=[],
            git_enabled=False,
            console_enabled=True,
            console_privacy_mode="standard",
        )
        save_collector_config(cfg, cfg_path)

        # Case A: Remote non-loopback Hub + standard mode -> block private reads & remote escalation
        remote_svc = CollectorService(
            hub_ws_url="wss://app.example.com:20191/ws/agent",
            config_path=cfg_path,
        )
        assert remote_svc.is_loopback_hub is False
        assert remote_svc.allow_private_reads is False

        r_priv = await remote_svc.handle_rpc("collector.reports.get", {"kind": "daily_private"})
        assert r_priv["ok"] is False
        assert r_priv["error_code"] == "PRIVACY_MODE_RESTRICTED"

        r_qa_own = await remote_svc.handle_rpc(
            "collector.qa.ask",
            {"question": "秘密备忘", "scope": "owner", "use_llm": False},
        )
        assert r_qa_own["ok"] is False
        assert r_qa_own["error_code"] == "PRIVACY_MODE_RESTRICTED"

        # Remote privilege escalation attempts MUST be refused and never persisted
        for bad_params in (
            {"privacy_mode": "full_owner"},
            {"console_privacy_mode": "full_owner"},
            {"console": {"privacy_mode": "full_owner"}},
            {"lookback_days": 7, "privacy_mode": "full_owner"},
        ):
            r_esc = await remote_svc.handle_rpc("collector.config.update", bad_params)
            assert r_esc["ok"] is False
            assert r_esc["error_code"] == "PRIVACY_MODE_RESTRICTED"
            assert remote_svc.privacy_mode == "standard"
            assert load_collector_config(cfg_path).console_privacy_mode == "standard"

        # Public report & colleague QA still allowed in remote standard mode
        r_pub = await remote_svc.handle_rpc("collector.reports.get", {"kind": "daily_public"})
        assert r_pub["ok"] is True
        r_qa_col = await remote_svc.handle_rpc(
            "collector.qa.ask",
            {"question": "公开进展", "scope": "colleague", "use_llm": False},
        )
        assert r_qa_col["ok"] is True
        await remote_svc.stop()

        # Verify Hub HTTP gateway maps PRIVACY_MODE_RESTRICTED -> 403
        app = create_app(
            db_path=str(tmp_path / "priv_hub.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        async with TestServer(app) as server:
            owner = TestClient(server)
            await owner.start_server()
            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_ag:
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "welcome")
                    await ws_ag.send_json(
                        {
                            "type": "hello",
                            "adapter": "demo",
                            "capabilities": ["chat", "collector_v1", "sandbox_v1"],
                        }
                    )
                    await _collect_until(ws_ag, lambda ev: ev.get("type") == "replay.done")

                    rpc_task = asyncio.create_task(
                        owner.post(
                            "/api/console/agent-architect/rpc",
                            json={"action": "collector.reports.get", "params": {"kind": "daily_private"}},
                        )
                    )
                    reqs = await _collect_until(ws_ag, lambda ev: ev.get("type") == "console.rpc.request")
                    req = reqs[-1]
                    res = await remote_svc.handle_rpc(req["action"], req["params"])
                    await ws_ag.send_json({"type": "console.rpc.response", "req_id": req["req_id"], **res})
                    http_resp = await rpc_task
                    assert http_resp.status == 403
                    assert (await http_resp.json())["error_code"] == "PRIVACY_MODE_RESTRICTED"
            finally:
                await owner.close()

        # Case B: Remote Hub + local explicit full_owner -> private reads allowed
        cfg.console_privacy_mode = "full_owner"
        save_collector_config(cfg, cfg_path)
        full_svc = CollectorService(
            hub_ws_url="wss://app.example.com:20191/ws/agent",
            config_path=cfg_path,
        )
        assert full_svc.allow_private_reads is True
        assert (await full_svc.handle_rpc("collector.reports.get", {"kind": "daily_private"}))["ok"] is True
        assert (
            await full_svc.handle_rpc("collector.qa.ask", {"question": "回顾", "scope": "owner", "use_llm": False})
        )["ok"] is True
        await full_svc.stop()

    asyncio.run(run())


def test_list_rooms_last_message_and_spa_pwa_routes(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "rooms.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        db = app["db"]

        # Initially no messages -> last_message is None
        rooms_before = db.list_rooms_for_participant("user-owner")
        gen_before = next(r for r in rooms_before if r["id"] == "general")
        assert gen_before["last_message"] is None

        # Post a long multi-line message -> compressed & truncated to <= 80 chars
        owner_p = db.get_participant_by_id("user-owner")
        long_text = "第一行进度\n第二行详细说明 " + ("A" * 120)
        db.append_message("general", owner_p, long_text, mentions=[])

        rooms_after = db.list_rooms_for_participant("user-owner")
        gen_after = next(r for r in rooms_after if r["id"] == "general")
        lm = gen_after["last_message"]
        assert lm is not None
        assert lm["seq"] == 1
        assert lm["sender_name"] == owner_p["display_name"]
        assert lm["sender_kind"] == "human"
        assert "\n" not in lm["content_preview"]
        assert len(lm["content_preview"]) <= 80
        assert isinstance(lm["created_at"], float)

        # SPA & PWA routes
        async with TestServer(app) as server:
            client = TestClient(server)
            await client.start_server()
            try:
                for spa_path in ("/console", "/console/", "/rooms/general"):
                    r = await client.get(spa_path)
                    assert r.status == 200
                    assert "text/html" in r.headers.get("Content-Type", "")

                r_sw = await client.get("/sw.js")
                assert r_sw.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
                assert r_sw.headers.get("Service-Worker-Allowed") == "/"

                # Path traversal blocked on /icons/{name}
                r_trav = await client.get("/icons/..%2F..%2Fserver%2Fapp.py")
                assert r_trav.status == 404
            finally:
                await client.close()

    asyncio.run(run())
