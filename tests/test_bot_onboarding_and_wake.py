"""WP-1 tests: one-time onboarding codes, no-clone distribution, anti-SSRF, /api/bot/v1/*, and 3-tier wake routing."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import socket
import tarfile
from pathlib import Path
from typing import Any, Dict, List

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from server.app import create_app, validate_webhook_url
from server.db import hash_password


def _prime_alice(app: web.Application) -> None:
    app["db"].conn.execute(
        "UPDATE participants SET password_hash = ? WHERE id = 'user-alice'",
        (hash_password("alice-pass"),),
    )
    app["db"].conn.commit()


async def _login(client: TestClient, handle: str, password: str) -> None:
    resp = await client.post("/api/auth/login", json={"handle": handle, "password": password})
    assert resp.status == 200, await resp.text()


async def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("timed out waiting for condition")


def test_onboard_code_lifecycle_and_atomic_exchange(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "onboard.db"),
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
                await _login(owner, "me", "admin123")
                await _login(alice, "alice", "alice-pass")

                # Auth & ownership checks
                assert (await anon.post("/api/agents/agent-architect/onboard-code", json={})).status == 401
                assert (await alice.post("/api/agents/agent-architect/onboard-code", json={})).status == 403

                fwd_headers = {
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "hub.example.com:20191",
                }
                r1 = await owner.post(
                    "/api/agents/agent-architect/onboard-code",
                    headers=fwd_headers,
                    json={
                        "room_id": "dev-review",
                        "cli_tool": "codebuddy",
                        "background_service": True,
                        "no_collector": True,
                        "interval_minutes": 5,
                        "preset": "grokbot",
                    },
                )
                assert r1.status == 200, await r1.text()
                d1 = await r1.json()
                code1 = d1["code"]
                assert code1.startswith("ob_") and len(code1) == 27
                assert d1["ttl_seconds"] == 900
                assert d1["hub_url"] == "https://hub.example.com:20191"
                assert d1["urls"]["daemon_setup_md"].startswith(
                    f"https://hub.example.com:20191/api/onboard/{code1}/daemon-setup.md"
                )
                assert "tool=codebuddy" in d1["urls"]["daemon_sh"]
                assert "service=1" in d1["urls"]["daemon_sh"]
                assert "no_collector=1" in d1["urls"]["daemon_sh"]
                assert f"/install/daemon.ps1?code={code1}" in d1["urls"]["daemon_ps1"]
                assert "mode=webhook&preset=grokbot" in d1["urls"]["webhook_skill_md"]
                assert "mode=cron&interval=5m" in d1["urls"]["cron_skill_md"]

                # daemon-setup.md fast-path (agenthub CLI already installed): 1-second add
                fast_md = await anon.get(
                    f"/api/onboard/{code1}/daemon-setup.md", headers=fwd_headers
                )
                assert fast_md.status == 200
                fast_text = await fast_md.text()
                assert (
                    f'agenthub add {code1} --hub "https://hub.example.com:20191" '
                    "--tool codebuddy --no-collector"
                ) in fast_text
                assert "command -v agenthub" in fast_text
                assert "Get-Command agenthub -ErrorAction SilentlyContinue" in fast_text
                assert "uv sync" in fast_text
                assert "DaemonSupervisor" in fast_text

                # Re-issuing invalidates previous unredeemed code for the same agent
                r2 = await owner.post(
                    "/api/agents/agent-architect/onboard-code",
                    headers=fwd_headers,
                    json={
                        "room_id": "general",
                        "cli_tool": "grok",
                        "background_service": False,
                        "no_collector": False,
                        "interval_minutes": 3,
                    },
                )
                assert r2.status == 200
                code2 = (await r2.json())["code"]
                assert code2 != code1
                assert (await anon.post(f"/api/onboard/{code1}/exchange")).status == 410

                # Markdown guides can be read repeatedly before redemption
                for _ in range(2):
                    setup_md = await anon.get(f"/api/onboard/{code2}/daemon-setup.md", headers=fwd_headers)
                    assert setup_md.status == 200
                    setup_text = await setup_md.text()
                    assert f"https://hub.example.com:20191/install/daemon.sh?code={code2}" in setup_text
                    assert f"https://hub.example.com:20191/install/daemon.ps1?code={code2}" in setup_text
                    assert (
                        f'agenthub add {code2} --hub "https://hub.example.com:20191" '
                        "--tool grok"
                    ) in setup_text
                    assert "--no-collector" not in setup_text
                    for cli_cmd in (
                        "agenthub status",
                        "agenthub list",
                        "agenthub logs [handle]",
                        "agenthub doctor",
                        "agenthub restart [handle]",
                        "agenthub remove <handle>",
                        "agenthub update",
                        "agenthub autostart status",
                    ):
                        assert cli_cmd in setup_text

                wh_skill = await anon.get(
                    f"/api/onboard/{code2}/SKILL.md?mode=webhook&preset=grokbot",
                    headers=fwd_headers,
                )
                assert wh_skill.status == 200
                wh_text = await wh_skill.text()
                assert f"POST https://hub.example.com:20191/api/onboard/{code2}/exchange" in wh_text
                assert "PUT https://hub.example.com:20191/api/bot/v1/wake" in wh_text
                assert '"kind": "grok"' in wh_text
                assert "POST https://hub.example.com:20191/api/bot/v1/wake/test" in wh_text
                assert "GET https://hub.example.com:20191/api/bot/v1/inbox" in wh_text
                assert "POST https://hub.example.com:20191/api/bot/v1/reply" in wh_text
                assert "X-Webhook-Signature" in wh_text
                assert "/install/bot_cli.py" not in wh_text
                assert "curl -fsSL" not in wh_text

                cron_skill = await anon.get(
                    f"/api/onboard/{code2}/SKILL.md?mode=cron&interval=3m",
                    headers=fwd_headers,
                )
                assert cron_skill.status == 200
                cron_text = await cron_skill.text()
                assert f"pair {code2}" in cron_text
                assert "cron install --every 3" in cron_text
                assert "checkin --interval 3" in cron_text

                # Concurrent / double exchange: strictly one succeeds
                ex_a, ex_b = await asyncio.gather(
                    anon.post(f"/api/onboard/{code2}/exchange", headers=fwd_headers),
                    anon.post(f"/api/onboard/{code2}/exchange", headers=fwd_headers),
                )
                statuses = sorted([ex_a.status, ex_b.status])
                assert statuses == [200, 410]
                ok_resp = ex_a if ex_a.status == 200 else ex_b
                ok_data = await ok_resp.json()
                assert ok_data["ok"] is True
                assert ok_data["agent_id"] == "agent-architect"
                assert ok_data["handle"] == "architect"
                assert ok_data["token"] == "dev-token-architect"
                assert ok_data["signing_secret"].startswith("whsec_")
                assert ok_data["hub_http_url"] == "https://hub.example.com:20191"
                assert ok_data["hub_ws_url"] == "wss://hub.example.com:20191/ws/agent"
                assert ok_data["default_room_id"] == "general"
                assert ok_data["cli_tool"] == "grok"
                assert ok_data["background_service"] is False
                assert ok_data["no_collector"] is False
                assert ok_data["interval_minutes"] == 3

                # Redeemed code also returns 410 on markdown endpoints
                assert (await anon.get(f"/api/onboard/{code2}/daemon-setup.md")).status == 410
                assert (await anon.get(f"/api/onboard/{code2}/SKILL.md")).status == 410
            finally:
                await anon.close()
                await owner.close()
                await alice.close()

    asyncio.run(run())


def test_install_distribution_endpoints_and_injection_guard(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "dist.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        async with TestServer(app) as server:
            client = TestClient(server)
            await client.start_server()
            try:
                # 1. daemon-bundle.tar.gz + ETag / 304
                resp = await client.get("/install/daemon-bundle.tar.gz")
                assert resp.status == 200
                assert resp.content_type == "application/gzip"
                etag = resp.headers.get("ETag")
                assert etag and len(etag) > 10
                raw_bytes = await resp.read()
                with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
                    names = tf.getnames()
                assert "pyproject.toml" in names
                assert "daemon/agent_daemon.py" in names
                assert "daemon/sandbox_runner.py" in names
                assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)

                resp_304 = await client.get("/install/daemon-bundle.tar.gz", headers={"If-None-Match": etag})
                assert resp_304.status == 304

                # HEAD /install/daemon-bundle.tar.gz: exact ETag, empty body, 304 with If-None-Match
                head_resp = await client.head("/install/daemon-bundle.tar.gz")
                assert head_resp.status == 200
                assert head_resp.headers.get("ETag") == etag
                assert await head_resp.read() == b""

                head_304 = await client.head(
                    "/install/daemon-bundle.tar.gz", headers={"If-None-Match": etag}
                )
                assert head_304.status == 304
                assert head_304.headers.get("ETag") == etag
                assert await head_304.read() == b""

                # 2. bot_cli.py returns valid Python
                cli_resp = await client.get("/install/bot_cli.py")
                assert cli_resp.status == 200
                cli_src = await cli_resp.text()
                compile(cli_src, "bot_cli.py", "exec")

                # 3. daemon.sh & daemon.ps1 placeholder replacement
                fwd = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "app.test.local:443"}
                sh_resp = await client.get(
                    "/install/daemon.sh?code=ob_abcdef123456&tool=muse&service=0&no_collector=1",
                    headers=fwd,
                )
                assert sh_resp.status == 200
                sh_body = await sh_resp.text()
                assert "__AGENTHUB_BASE_URL__" not in sh_body
                assert "__ONBOARD_CODE__" not in sh_body
                assert "__CLI_TOOL__" not in sh_body
                assert "__INSTALL_SERVICE__" not in sh_body
                assert "__NO_COLLECTOR__" not in sh_body
                assert "https://app.test.local:443" in sh_body
                assert "ob_abcdef123456" in sh_body
                assert "muse" in sh_body

                ps_resp = await client.get(
                    "/install/daemon.ps1?code=ob_abcdef123456&tool=grok&service=1&no_collector=0",
                    headers=fwd,
                )
                assert ps_resp.status == 200
                ps_body = await ps_resp.text()
                assert "__ONBOARD_CODE__" not in ps_body
                assert "ob_abcdef123456" in ps_body
                assert "grok" in ps_body

                # 4. Command injection rejection
                for endpoint in ("/install/daemon.sh", "/install/daemon.ps1"):
                    for bad in (
                        "tool=claude;id",
                        "tool=$(id)",
                        "tool=`id`",
                        "code=ob_1'echo",
                        "service=1&no_collector=0;rm",
                    ):
                        r = await client.get(f"{endpoint}?{bad}")
                        assert r.status == 400, (endpoint, bad)
                        assert (await r.json())["error_code"] == "INVALID_SCRIPT_PARAM"
            finally:
                await client.close()

    asyncio.run(run())


def test_webhook_ssrf_guard_and_dns_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTHUB_ALLOW_PRIVATE_WEBHOOKS", raising=False)
    monkeypatch.delenv("AGENTHUB_ALLOW_HTTP_WEBHOOKS", raising=False)

    blocked_urls = (
        "http://127.0.0.1:20192/hook",
        "https://127.0.0.1/hook",
        "https://localhost/hook",
        "https://printer.local/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.8/hook",
        "https://172.16.5.4/hook",
        "https://192.168.1.9/hook",
        "https://[::1]/hook",
        "https://[fe80::1]/hook",
        "https://[fc00::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
    )
    for bad in blocked_urls:
        with pytest.raises(ValueError) as exc_info:
            validate_webhook_url(bad)
        assert getattr(exc_info.value, "error_code", "") == "SSRF_BLOCKED", bad

    # DNS resolution resolving a public-looking hostname to private IP must be blocked
    def fake_getaddrinfo_private(host: str, port: Any, *args: Any, **kwargs: Any):
        del host, args, kwargs
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.88.1", int(port or 443)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_private)
    with pytest.raises(ValueError) as exc_dns:
        validate_webhook_url("https://rebind.example.com/hook")
    assert getattr(exc_dns.value, "error_code", "") == "SSRF_BLOCKED"

    # Public IP passes with https://; plain http:// rejected unless AGENTHUB_ALLOW_HTTP_WEBHOOKS=1
    def fake_getaddrinfo_public(host: str, port: Any, *args: Any, **kwargs: Any):
        del host, args, kwargs
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_public)
    assert validate_webhook_url("https://hooks.example.com/wake") == "https://hooks.example.com/wake"
    with pytest.raises(ValueError) as exc_http:
        validate_webhook_url("http://hooks.example.com/wake")
    assert getattr(exc_http.value, "error_code", "") == "HTTPS_REQUIRED"

    monkeypatch.setenv("AGENTHUB_ALLOW_HTTP_WEBHOOKS", "1")
    assert validate_webhook_url("http://hooks.example.com/wake") == "http://hooks.example.com/wake"


def test_bot_v1_protocol_inbox_thinking_reply_checkin_and_redaction(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "botv1.db"),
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
                await _login(owner, "me", "admin123")
                await _login(alice, "alice", "alice-pass")

                # Unauth / invalid token -> 401
                assert (await bot.get("/api/bot/v1/whoami")).status == 401
                assert (
                    await bot.get("/api/bot/v1/inbox", headers={"Authorization": "Bearer wrong-token"})
                ).status == 401

                headers = {"Authorization": "Bearer dev-token-architect"}

                # whoami
                who = await bot.get("/api/bot/v1/whoami", headers=headers)
                assert who.status == 200
                who_data = await who.json()
                assert who_data["agent"]["id"] == "agent-architect"
                assert who_data["ws_online"] is False
                assert any(r["id"] == "general" for r in who_data["rooms"])

                # Owner creates an owner-only private room
                priv = await owner.post(
                    "/api/rooms",
                    json={"id": "owner-only", "name": "Owner Only", "include_owned_agents": True},
                )
                assert priv.status == 201

                # Colleague Alice mentions @architect in public room 'general'
                m_pub = await alice.post(
                    "/api/rooms/general/messages",
                    json={"content": "@architect 帮忙评审接口契约"},
                )
                assert m_pub.status == 201
                pub_msg = (await m_pub.json())["message"]

                # Owner mentions @architect in private room 'owner-only'
                m_priv = await owner.post(
                    "/api/rooms/owner-only/messages",
                    json={"content": "@architect 检查私密部署清单"},
                )
                assert m_priv.status == 201
                priv_msg = (await m_priv.json())["message"]

                # Inbox with scheduled=1 activates cron_poll online state
                inbox_resp = await bot.get("/api/bot/v1/inbox?scheduled=1&limit=20", headers=headers)
                assert inbox_resp.status == 200
                pending = (await inbox_resp.json())["pending"]
                assert len(pending) == 2

                pub_item = next(p for p in pending if p["room_id"] == "general")
                assert pub_item["trigger_seq"] == pub_msg["seq"]
                assert pub_item["caller"]["is_owner"] is False
                assert pub_item["audience"]["is_public_group"] is True
                assert pub_item["audience"]["human_count"] == 2
                assert "COLLABORATOR_PUBLIC_ONLY" in pub_item["security_directive"]

                priv_item = next(p for p in pending if p["room_id"] == "owner-only")
                assert priv_item["trigger_seq"] == priv_msg["seq"]
                assert priv_item["caller"]["is_owner"] is True
                assert priv_item["audience"]["is_public_group"] is False
                assert priv_item["audience"]["human_count"] == 1
                assert "OWNER_PRIVATE_ROOM" in priv_item["security_directive"]

                # Thinking broadcasts agent.progress to room members
                async with owner.ws_connect("/ws/user") as ws_owner:
                    events: List[Dict[str, Any]] = []

                    async def pump():
                        async for raw in ws_owner:
                            if raw.type == WSMsgType.TEXT:
                                events.append(json.loads(raw.data))

                    pump_task = asyncio.create_task(pump())
                    try:
                        await _wait_until(lambda: any(e.get("type") == "presence.snapshot" for e in events))
                        th = await bot.post(
                            "/api/bot/v1/thinking",
                            headers=headers,
                            json={"room_id": "general", "doing": "正在分析接口契约..."},
                        )
                        assert th.status == 200
                        await _wait_until(
                            lambda: any(
                                e.get("type") == "agent.progress" and e.get("stage") == "正在分析接口契约..."
                                for e in events
                            )
                        )
                        th_done = await bot.post(
                            "/api/bot/v1/thinking",
                            headers=headers,
                            json={"room_id": "general", "done": True},
                        )
                        assert th_done.status == 200
                    finally:
                        pump_task.cancel()

                # Reply redacts secrets, advances cursor, writes audit log, and deduplicates
                rep = await bot.post(
                    "/api/bot/v1/reply",
                    headers=headers,
                    json={
                        "room_id": "general",
                        "content": "接口审查完成，注意勿泄露 sk-1234567890abcdef1234567890 或 agt_1234567890abcdef123456",
                        "reply_to": pub_msg["id"],
                        "ack_seq": pub_msg["seq"],
                        "idempotency_key": "botv1:test:general:1",
                    },
                )
                assert rep.status == 201
                rep_msg = (await rep.json())["message"]
                assert "sk-1234567890abcdef1234567890" not in rep_msg["content"]
                assert "agt_1234567890abcdef123456" not in rep_msg["content"]
                assert "[REDACTED]" in rep_msg["content"]
                assert app["db"].get_agent_cursor("agent-architect", "general") == pub_msg["seq"]

                # Duplicate idempotency_key returns deduplicated message without creating a second row
                rep_dup = await bot.post(
                    "/api/bot/v1/reply",
                    headers=headers,
                    json={
                        "room_id": "general",
                        "content": "duplicate body",
                        "reply_to": pub_msg["id"],
                        "ack_seq": pub_msg["seq"],
                        "idempotency_key": "botv1:test:general:1",
                    },
                )
                assert rep_dup.status == 201
                assert (await rep_dup.json())["message"]["id"] == rep_msg["id"]

                # Audit log recorded
                audits = app["db"].list_audit_logs(owner_id="user-owner", limit=10)
                assert any(a["agent_id"] == "agent-architect" and a["room_id"] == "general" for a in audits)

                # After ack_seq, general message is no longer pending
                inbox_after = await (await bot.get("/api/bot/v1/inbox?room_id=general", headers=headers)).json()
                assert inbox_after["pending"] == []

                # Checkin endpoint updates interval
                chk = await bot.put(
                    "/api/bot/v1/checkin",
                    headers=headers,
                    json={"interval_minutes": 5},
                )
                assert chk.status == 200
                assert (await chk.json())["checkin_interval_min"] == 5
                assert (
                    await bot.put("/api/bot/v1/checkin", headers=headers, json={"interval_minutes": 9999})
                ).status == 400
            finally:
                await owner.close()
                await alice.close()
                await bot.close()

    asyncio.run(run())


def test_three_tier_wake_routing_and_four_state_presence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTHUB_ALLOW_PRIVATE_WEBHOOKS", "1")

    received_wakes: List[Dict[str, Any]] = []
    mode_box = {"mode": "async"}  # async | sync_reply | redirect

    async def mock_webhook_handler(request: web.Request) -> web.Response:
        raw_body = await request.read()
        received_wakes.append(
            {
                "headers": dict(request.headers),
                "raw_body": raw_body,
                "json": json.loads(raw_body.decode("utf-8")),
            }
        )
        if mode_box["mode"] == "redirect":
            return web.Response(status=302, headers={"Location": "http://127.0.0.1:1/never"})
        if mode_box["mode"] == "sync_reply":
            return web.json_response({"reply": "同步Webhook回复，脱敏 sk-abcdefghijklmnopqrstuvwx"})
        return web.json_response({"runUuid": "run-123"}, status=202)

    async def run() -> None:
        hook_app = web.Application()
        hook_app.router.add_post("/hook", mock_webhook_handler)
        app = create_app(
            db_path=str(tmp_path / "routing.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        _prime_alice(app)

        async with TestServer(hook_app) as hook_server, TestServer(app) as server:
            hook_url = f"http://127.0.0.1:{hook_server.port}/hook"
            owner = TestClient(server)
            alice = TestClient(server)
            bot = TestClient(server)
            await owner.start_server()
            await alice.start_server()
            await bot.start_server()
            try:
                await _login(owner, "me", "admin123")
                await _login(alice, "alice", "alice-pass")
                bot_headers = {"Authorization": "Bearer dev-token-architect"}

                async def get_architect_presence() -> Dict[str, Any]:
                    boot = await (await owner.get("/api/bootstrap")).json()
                    return next(p for p in boot["participants"] if p["id"] == "agent-architect")

                # State 4: offline
                p0 = await get_architect_presence()
                assert p0["online"] is False
                assert p0["wake_mode"] == "offline"

                # State 3: cron_poll + P3 agent.offline_queued carries wake_mode & checkin_interval_min
                assert (
                    await bot.put("/api/bot/v1/checkin", headers=bot_headers, json={"interval_minutes": 2})
                ).status == 200
                p_cron = await get_architect_presence()
                assert p_cron["online"] is True
                assert p_cron["wake_mode"] == "cron_poll"
                assert p_cron["checkin_interval_min"] == 2
                assert p_cron["last_polled_at"] is not None

                async with owner.ws_connect("/ws/user") as ws_owner:
                    ws_events: List[Dict[str, Any]] = []

                    async def pump():
                        async for raw in ws_owner:
                            if raw.type == WSMsgType.TEXT:
                                ws_events.append(json.loads(raw.data))

                    pt = asyncio.create_task(pump())
                    try:
                        await _wait_until(lambda: any(e.get("type") == "presence.snapshot" for e in ws_events))
                        await owner.post("/api/rooms/general/messages", json={"content": "@architect cron test"})
                        await _wait_until(
                            lambda: any(e.get("type") == "agent.offline_queued" for e in ws_events)
                        )
                        oq = next(e for e in ws_events if e.get("type") == "agent.offline_queued")
                        assert oq["wake_mode"] == "cron_poll"
                        assert oq["checkin_interval_min"] == 2
                    finally:
                        pt.cancel()

                # Non-owner cannot manage owner's agent wake config
                assert (await alice.get("/api/agents/agent-architect/wake")).status == 403
                assert (
                    await alice.put("/api/agents/agent-architect/wake", json={"kind": "grok", "url": hook_url})
                ).status == 403

                # State 2: Webhook configured via Bot v1 + signing-secret + test
                put_resp = await bot.put(
                    "/api/bot/v1/wake",
                    headers=bot_headers,
                    json={"kind": "grok", "url": hook_url, "secret": "grok-bearer-xyz", "signed": True},
                )
                assert put_resp.status == 200
                sec_resp = await bot.get("/api/bot/v1/wake/signing-secret", headers=bot_headers)
                assert sec_resp.status == 200
                signing_secret = (await sec_resp.json())["signing_secret"]
                assert signing_secret.startswith("whsec_")

                # Presence never leaks webhook_url / webhook_secret / signing_secret
                p_wh = await get_architect_presence()
                assert p_wh["online"] is True
                assert p_wh["wake_mode"] == "webhook"
                p_blob = json.dumps(p_wh, ensure_ascii=False)
                assert hook_url not in p_blob
                assert "grok-bearer-xyz" not in p_blob
                assert signing_secret not in p_blob

                # Owner wake test verifies connectivity
                test_resp = await owner.post("/api/agents/agent-architect/wake/test", json={})
                assert test_resp.status == 200
                test_data = await test_resp.json()
                assert test_data["ok"] is True
                assert test_data["status_code"] == 202

                # P2 async mention wake: verify Bearer + HMAC signature headers
                received_wakes.clear()
                mode_box["mode"] = "async"
                await owner.post("/api/rooms/general/messages", json={"content": "@architect P2 async wake"})
                await _wait_until(lambda: len(received_wakes) == 1)
                w = received_wakes[0]
                assert w["headers"].get("Authorization") == "Bearer grok-bearer-xyz"
                ts = w["headers"]["X-AgentHub-Timestamp"]
                expected_hex = hmac.new(
                    signing_secret.encode("utf-8"),
                    f"{ts}.".encode("utf-8") + w["raw_body"],
                    hashlib.sha256,
                ).hexdigest()
                assert w["headers"]["X-AgentHub-Signature"] == f"sha256={expected_hex}"
                assert w["headers"]["X-Webhook-Signature"] == f"t={ts},v1={expected_hex}"
                assert w["json"]["event"] == "agenthub.mention"
                assert w["json"]["agent_id"] == "agent-architect"
                assert w["json"]["is_owner"] is True
                assert w["json"]["inbox_url"].endswith("/api/bot/v1/inbox")
                assert w["json"]["thinking_url"].endswith("/api/bot/v1/thinking")
                assert w["json"]["reply_url"].endswith("/api/bot/v1/reply")
                assert "bot_cli.py" not in w["json"]["prompt"]

                # P2 sync JSON {"reply": "..."} auto-posts redacted reply & advances cursor
                received_wakes.clear()
                mode_box["mode"] = "sync_reply"
                sent_sync = await alice.post(
                    "/api/rooms/general/messages",
                    json={"content": "@architect P2 sync reply"},
                )
                sync_seq = (await sent_sync.json())["message"]["seq"]
                await _wait_until(
                    lambda: any(
                        "同步Webhook回复" in m["content"]
                        for m in app["db"].get_messages("general", after_seq=0, limit=100)
                    )
                )
                all_msgs = app["db"].get_messages("general", after_seq=0, limit=100)
                reply_row = next(m for m in all_msgs if "同步Webhook回复" in m["content"])
                assert "sk-abcdefghijklmnopqrstuvwx" not in reply_row["content"]
                assert "[REDACTED]" in reply_row["content"]
                assert app["db"].get_agent_cursor("agent-architect", "general") >= sync_seq

                # Redirect response is NOT followed (allow_redirects=False) and recorded as failure
                mode_box["mode"] = "redirect"
                redir_test = await bot.post("/api/bot/v1/wake/test", headers=bot_headers, json={})
                assert redir_test.status == 200
                redir_data = await redir_test.json()
                assert redir_data["ok"] is False
                assert redir_data["status_code"] == 302

                # State 1 (P1): WebSocket daemon takes precedence over Webhook
                received_wakes.clear()
                mode_box["mode"] = "async"
                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                    welcome = await ws_agent.receive_json()
                    assert welcome["type"] == "welcome"
                    p_ws = await get_architect_presence()
                    assert p_ws["online"] is True
                    assert p_ws["wake_mode"] == "ws_daemon"

                    await owner.post("/api/rooms/general/messages", json={"content": "@architect P1 ws wins"})
                    ev = await ws_agent.receive_json()
                    assert ev["type"] == "message.created"
                    assert ev["message"]["content"] == "@architect P1 ws wins"
                    await asyncio.sleep(0.2)
                    assert len(received_wakes) == 0

                # DELETE wake config disables webhook
                del_resp = await owner.delete("/api/agents/agent-architect/wake")
                assert del_resp.status == 200
                assert (await del_resp.json())["wake"]["enabled"] is False
            finally:
                await owner.close()
                await alice.close()
                await bot.close()

    asyncio.run(run())
