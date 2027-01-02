# 文件用途：用内存 Hub 覆盖 bot_cli 的配对、收件箱、回帖、唤醒与零 Token 巡检。
# 主要内容：aiohttp TestServer 模拟 /api/onboard 与 /api/bot/v1，断言空收件箱不启子进程。

"""bot_cli 契约测试。不依赖真实 Hub，也不修改 server 包。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import textwrap
from pathlib import Path
from typing import Any, Dict, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from daemon import bot_cli


def _auth_ok(request: web.Request) -> bool:
    """确认 Bot 接口带上 Bearer，且声明 JSON。"""
    auth = request.headers.get("Authorization", "")
    ctype = request.headers.get("Content-Type", "")
    return auth == "Bearer agt_demo_token" and ctype.startswith("application/json")


async def _read_json(request: web.Request) -> Any:
    """读取有正文的请求。GET/DELETE 返回 None，避免空体解析失败。"""
    if request.method in ("POST", "PUT", "PATCH") and request.can_read_body:
        return await request.json()
    return None


def _make_app(state: Dict[str, Any]) -> web.Application:
    """组装模拟 Hub。state['calls'] 记录方法、路径、查询与正文，供断言闭环。"""
    app = web.Application()

    async def exchange(request: web.Request) -> web.Response:
        code = request.match_info["code"]
        state["codes"].append(code)
        hub = state["hub"]
        body = {
            "agent_id": "agent-demo",
            "handle": "demobot",
            "display_name": "演示助手",
            "token": "agt_demo_token",
            "signing_secret": "whsec_demo",
            "hub_http_url": hub,
            "hub_ws_url": hub.replace("http://", "ws://") + "/ws/agent",
            "default_room_id": "general",
        }
        state["calls"].append({"method": "POST", "path": request.path, "body": await _read_json(request)})
        return web.json_response(body)

    async def whoami(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        state["calls"].append({"method": "GET", "path": request.path})
        return web.json_response(
            {
                "display_name": "演示助手",
                "handle": "demobot",
                "rooms": [{"id": "general", "name": "综合协作群"}],
                "ws_online": True,
                "wake_mode": "webhook",
            }
        )

    async def inbox(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        state["calls"].append(
            {"method": "GET", "path": request.path, "query": dict(request.query)}
        )
        return web.json_response(state["inbox"])

    async def thinking(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        body = await _read_json(request)
        state["calls"].append({"method": "POST", "path": request.path, "body": body})
        return web.json_response({"ok": True})

    async def reply(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        body = await _read_json(request)
        state["calls"].append({"method": "POST", "path": request.path, "body": body})
        return web.json_response({"id": 9001, "ok": True})

    async def wake(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        body = await _read_json(request)
        state["calls"].append({"method": request.method, "path": request.path, "body": body})
        if request.method == "GET":
            return web.json_response({"kind": "webhook", "checkin_interval_min": 2, "enabled": True})
        if request.method == "DELETE":
            return web.json_response({"enabled": False})
        return web.json_response({"ok": True, "saved": body})

    async def checkin(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        body = await _read_json(request)
        state["calls"].append({"method": "PUT", "path": request.path, "body": body})
        return web.json_response({"ok": True, "interval_minutes": body.get("interval_minutes")})

    async def signing_secret(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        state["calls"].append({"method": "GET", "path": request.path})
        return web.json_response({"signing_secret": "whsec_demo"})

    async def wake_test(request: web.Request) -> web.Response:
        assert _auth_ok(request)
        state["calls"].append({"method": "POST", "path": request.path, "body": await _read_json(request)})
        return web.json_response({"ok": True, "detail": "delivered"})

    app.router.add_post("/api/onboard/{code}/exchange", exchange)
    app.router.add_get("/api/bot/v1/whoami", whoami)
    app.router.add_get("/api/bot/v1/inbox", inbox)
    app.router.add_post("/api/bot/v1/thinking", thinking)
    app.router.add_post("/api/bot/v1/reply", reply)
    app.router.add_get("/api/bot/v1/wake", wake)
    app.router.add_put("/api/bot/v1/wake", wake)
    app.router.add_delete("/api/bot/v1/wake", wake)
    app.router.add_put("/api/bot/v1/checkin", checkin)
    app.router.add_get("/api/bot/v1/wake/signing-secret", signing_secret)
    app.router.add_post("/api/bot/v1/wake/test", wake_test)
    return app


def _isolate(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """把凭据目录指到临时路径，并清掉可能污染解析顺序的环境变量。"""
    monkeypatch.setenv("AGENTHUB_BOT_HOME", str(home))
    monkeypatch.delenv("AGENTHUB_TOKEN", raising=False)
    monkeypatch.delenv("AGENTHUB_URL", raising=False)
    monkeypatch.delenv("AGENTHUB_AGENT_ID", raising=False)


def _run_cli(argv: List[str]) -> tuple[int, str, str]:
    """在当前线程执行 CLI，并捕获标准输出与错误输出。"""
    out = io.StringIO()
    err = io.StringIO()
    old_out, old_err = bot_cli.sys.stdout, bot_cli.sys.stderr
    bot_cli.sys.stdout = out
    bot_cli.sys.stderr = err
    try:
        rc = bot_cli.main(argv)
    finally:
        bot_cli.sys.stdout = old_out
        bot_cli.sys.stderr = old_err
    return rc, out.getvalue(), err.getvalue()


async def _call(argv: List[str]) -> tuple[int, str, str]:
    """把同步 CLI 丢到线程，避免 urllib 堵住 TestServer 所在事件循环。"""
    return await asyncio.to_thread(_run_cli, argv)


def _new_state() -> Dict[str, Any]:
    """每个用例独立的 Hub 记录。inbox 默认空，避免误启模型。"""
    return {
        "hub": "",
        "codes": [],
        "calls": [],
        "inbox": {"pending": [], "server_time": 1},
    }


async def _with_server(state: Dict[str, Any], coro: Any) -> Any:
    """启动模拟 Hub，把实际监听地址写回 state 后再跑用例协程。"""
    app = _make_app(state)
    async with TestServer(app) as server:
        state["hub"] = str(server.make_url("/")).rstrip("/")
        return await coro(state["hub"])


def test_pair_with_code_and_full_exchange_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pair 既接受短配对码，也接受完整兑换 URL，并写成默认 profile。"""
    _isolate(monkeypatch, tmp_path / "bots")
    state = _new_state()

    async def run(hub: str) -> None:
        rc, out, err = await _call(["pair", "ob_short", "--hub", hub])
        assert rc == 0, err
        assert "绑定成功" in out
        assert "@demobot" in out
        rc, out, err = await _call(["pair", f"{hub}/api/onboard/ob_fullurl/exchange", "--replace"])
        assert rc == 0, err
        assert state["codes"] == ["ob_short", "ob_fullurl"]

    asyncio.run(_with_server(state, run))
    saved = json.loads((tmp_path / "bots" / "demobot.json").read_text(encoding="utf-8"))
    assert saved["token"] == "agt_demo_token"
    assert saved["agent_id"] == "agent-demo"
    assert saved["signing_secret"] == "whsec_demo"
    current = json.loads((tmp_path / "bots" / "current.json").read_text(encoding="utf-8"))
    assert current["profile"] == "demobot"
    if os.name != "nt":
        mode = (tmp_path / "bots" / "demobot.json").stat().st_mode & 0o777
        assert mode == 0o600


def test_whoami_inbox_thinking_and_reply_text_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 whoami、空/非空收件箱、思考态，以及带 BOM 的 --text-file 回帖。"""
    home = tmp_path / "bots"
    _isolate(monkeypatch, home)
    state = _new_state()

    async def run(hub: str) -> None:
        rc, _out, err = await _call(["pair", "ob_short", "--hub", hub])
        assert rc == 0, err

        rc, out, err = await _call(["whoami"])
        assert rc == 0, err
        assert "演示助手" in out
        assert "@demobot" in out
        assert "综合协作群" in out
        assert "在线" in out
        assert "webhook" in out

        rc, out, err = await _call(["whoami", "--json"])
        assert rc == 0, err
        assert json.loads(out)["handle"] == "demobot"

        rc, out, err = await _call(["inbox"])
        assert rc == 0, err
        assert out.strip() == "No pending mentions."

        state["inbox"] = {
            "pending": [
                {
                    "room_id": "general",
                    "trigger_seq": 42,
                    "message": {"id": 108, "seq": 42, "sender_name": "Alice", "content": "@demobot hello"},
                    "recent_context": [{"sender_name": "Bob", "content": "先前讨论"}],
                    "caller": {"is_owner": False, "name": "Alice"},
                    "audience": {"is_public_group": True},
                    "security_directive": "COLLABORATOR_PUBLIC_ONLY",
                }
            ]
        }
        rc, out, err = await _call(["inbox", "--limit", "5"])
        assert rc == 0, err
        assert "[权限边界: 同事公开咨询]" in out
        assert "room_id: general" in out
        assert "trigger_seq: 42" in out
        assert "message.id: 108" in out
        assert "@demobot hello" in out

        rc, out, err = await _call(["inbox", "--json"])
        assert rc == 0, err
        assert json.loads(out)["pending"][0]["trigger_seq"] == 42

        rc, _out, err = await _call(["thinking", "general", "--doing", "正在查阅接口"])
        assert rc == 0, err

        text_path = tmp_path / "reply.txt"
        text_path.write_bytes("\ufeff代码块\n```py\nprint(1)\n```".encode("utf-8"))
        rc, out, err = await _call(
            ["reply", "general", "--reply-to", "108", "--ack-seq", "42", "--text-file", str(text_path)]
        )
        assert rc == 0, err
        assert "botcli:agent-demo:general:42" in out

        stdin_buf = io.BytesIO("\ufeff来自标准输入".encode("utf-8"))
        old_stdin = bot_cli.sys.stdin
        bot_cli.sys.stdin = io.TextIOWrapper(stdin_buf, encoding="utf-8")
        try:
            rc, _out, err = await _call(["reply", "general", "--text-file", "-"])
        finally:
            bot_cli.sys.stdin = old_stdin
        assert rc == 0, err

    asyncio.run(_with_server(state, run))
    thinking = next(call for call in state["calls"] if call["path"] == "/api/bot/v1/thinking")
    assert thinking["body"] == {"room_id": "general", "doing": "正在查阅接口", "done": False}
    replies = [call for call in state["calls"] if call["path"] == "/api/bot/v1/reply"]
    assert replies[0]["body"]["content"] == "代码块\n```py\nprint(1)\n```"
    assert replies[0]["body"]["reply_to"] == 108
    assert replies[0]["body"]["ack_seq"] == 42
    assert replies[0]["body"]["idempotency_key"] == "botcli:agent-demo:general:42"
    assert replies[1]["body"]["content"] == "来自标准输入"
    assert "\ufeff" not in replies[0]["body"]["content"]


def test_checkin_and_wake_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """checkin set 与 wake 的保存、签名密钥、测试、关闭都打到对应方法与路径。"""
    _isolate(monkeypatch, tmp_path / "bots")
    state = _new_state()

    async def run(hub: str) -> None:
        rc, _out, err = await _call(["--hub", hub, "--token", "agt_demo_token", "whoami"])
        assert rc == 0, err
        rc, out, err = await _call(["--hub", hub, "--token", "agt_demo_token", "checkin", "set", "2"])
        assert rc == 0, err
        assert "2" in out
        rc, _out, err = await _call(
            [
                "--hub",
                hub,
                "--token",
                "agt_demo_token",
                "wake",
                "set",
                "--kind",
                "grok",
                "--url",
                "https://example.com/hook",
                "--secret",
                "sek",
                "--signed",
            ]
        )
        assert rc == 0, err
        rc, out, err = await _call(["--hub", hub, "--token", "agt_demo_token", "wake", "signing-secret"])
        assert rc == 0, err
        assert "whsec_demo" in out
        rc, out, err = await _call(["--hub", hub, "--token", "agt_demo_token", "wake", "test"])
        assert rc == 0, err
        assert "delivered" in out
        rc, out, err = await _call(["--hub", hub, "--token", "agt_demo_token", "wake", "off"])
        assert rc == 0, err

    asyncio.run(_with_server(state, run))
    methods = [(call["method"], call["path"]) for call in state["calls"]]
    assert ("PUT", "/api/bot/v1/checkin") in methods
    assert ("PUT", "/api/bot/v1/wake") in methods
    assert ("GET", "/api/bot/v1/wake/signing-secret") in methods
    assert ("POST", "/api/bot/v1/wake/test") in methods
    assert ("DELETE", "/api/bot/v1/wake") in methods
    checkin = next(call for call in state["calls"] if call["path"] == "/api/bot/v1/checkin")
    assert checkin["body"] == {"interval_minutes": 2}
    wake_set = next(call for call in state["calls"] if call["method"] == "PUT" and call["path"] == "/api/bot/v1/wake")
    assert wake_set["body"] == {
        "kind": "grok",
        "url": "https://example.com/hook",
        "secret": "sek",
        "signed": True,
        "enabled": True,
    }


def test_cron_tick_empty_inbox_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """空 pending 必须立刻成功返回，且一次都不调用 subprocess.run。"""
    _isolate(monkeypatch, tmp_path / "bots")
    state = _new_state()
    spawned = {"n": 0}

    def _forbid(*_args: Any, **_kwargs: Any) -> None:
        spawned["n"] += 1
        raise AssertionError("空收件箱不应启动本地 CLI")

    monkeypatch.setattr(bot_cli.subprocess, "run", _forbid)

    async def run(hub: str) -> None:
        rc, _out, err = await _call(["pair", "ob_short", "--hub", hub])
        assert rc == 0, err
        rc, out, err = await _call(["cron-tick", "--cli", "claude"])
        assert rc == 0, err
        assert out.strip() == ""
        assert err.strip() == ""

    asyncio.run(_with_server(state, run))
    assert spawned["n"] == 0
    assert not any(call["path"] == "/api/bot/v1/reply" for call in state["calls"])
    inbox_calls = [call for call in state["calls"] if call["path"] == "/api/bot/v1/inbox"]
    assert inbox_calls[-1]["query"]["scheduled"] == "1"


def test_cron_tick_pending_runs_thinking_cli_and_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非空收件箱要走完 thinking、假 CLI、reply，并把权限边界写进提示词。"""
    home = tmp_path / "bots"
    _isolate(monkeypatch, home)
    state = _new_state()
    state["inbox"] = {
        "pending": [
            {
                "room_id": "general",
                "trigger_seq": 42,
                "message": {"id": 108, "content": "@demobot 看下契约"},
                "recent_context": [{"sender_name": "Alice", "content": "接口讨论"}],
                "caller": {"is_owner": False},
                "audience": {"is_public_group": True},
                "security_directive": "COLLABORATOR_PUBLIC_ONLY",
            }
        ]
    }
    log_path = tmp_path / "prompt.txt"
    fake = tmp_path / "fake_cli.py"
    fake.write_text(
        textwrap.dedent(
            """
            import os
            import sys
            from pathlib import Path
            raw = sys.stdin.buffer.read()
            Path(os.environ["BOT_CLI_FAKE_LOG"]).write_bytes(raw)
            sys.stdout.buffer.write("模拟回复".encode("utf-8"))
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOT_CLI_FAKE_LOG", str(log_path))

    async def run(hub: str) -> None:
        rc, _out, err = await _call(["pair", "ob_short", "--hub", hub])
        assert rc == 0, err
        rc, out, err = await _call(["cron-tick", "--cli", str(fake)])
        assert rc == 0, err
        assert "ack_seq=42" in out

    asyncio.run(_with_server(state, run))
    paths = [call["path"] for call in state["calls"]]
    assert paths.index("/api/bot/v1/thinking") < paths.index("/api/bot/v1/reply")
    thinking = next(call for call in state["calls"] if call["path"] == "/api/bot/v1/thinking")
    assert thinking["body"]["room_id"] == "general"
    assert thinking["body"]["done"] is False
    reply = next(call for call in state["calls"] if call["path"] == "/api/bot/v1/reply")
    assert reply["body"]["content"] == "模拟回复"
    assert reply["body"]["ack_seq"] == 42
    assert reply["body"]["reply_to"] == 108
    assert reply["body"]["idempotency_key"] == "botcli:agent-demo:general:42"
    prompt = log_path.read_text(encoding="utf-8")
    assert "[权限边界: 同事公开咨询]" in prompt
    assert "COLLABORATOR_PUBLIC_ONLY" in prompt
    assert "严禁读取主人私密文件" in prompt
