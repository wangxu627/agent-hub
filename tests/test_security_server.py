"""WP-1 security tests: hub auth, room isolation, audience, revocation, replay, and Team Todo."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from server.app import create_app


async def _collect_until(ws, predicate, timeout: float = 5.0):
    events = []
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


def _count_messages(db, *, room_id: str | None = None, content: str | None = None, idempotency_key: str | None = None) -> int:
    clauses = []
    params: list = []
    if room_id is not None:
        clauses.append("room_id = ?")
        params.append(room_id)
    if content is not None:
        clauses.append("content = ?")
        params.append(content)
    if idempotency_key is not None:
        clauses.append("idempotency_key = ?")
        params.append(idempotency_key)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    row = db.conn.execute(f"SELECT COUNT(*) FROM messages {where}", params).fetchone()
    return int(row[0])


def test_unauth_endpoints_blocked(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "unauth.db"), auth_mode="password", todo_data_path=str(tmp_path / "todo.json"))
        async with TestServer(app) as server:
            client = TestClient(server)
            await client.start_server()
            try:
                assert (await client.get("/api/tasks")).status == 401
                assert (await client.get("/api/audit-logs")).status == 401
                assert (await client.get("/api/rooms/general/messages")).status == 401
                assert (await client.patch("/api/rooms/general", json={"max_agent_hops": 2})).status == 401
                assert (await client.get("/todo/api/tasks")).status == 401
                assert (await client.get("/todo/api/state")).status == 401
                assert (await client.get("/todo/api/health")).status == 200

                boot = await (await client.get("/api/bootstrap")).json()
                assert boot["rooms"] == []
                assert boot["participants"] == []
                assert boot["current_user"] is None
            finally:
                await client.close()

    asyncio.run(run())


def test_cross_user_isolation_and_room_scoping(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "iso.db"), auth_mode="password", todo_data_path=str(tmp_path / "todo.json"))
        async with TestServer(app) as server:
            owner = TestClient(server)
            bob = TestClient(server)
            await owner.start_server()
            await bob.start_server()
            try:
                login = await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})
                assert login.status == 200
                reg = await bob.post(
                    "/api/auth/register",
                    json={"handle": "userb", "display_name": "User B", "password": "secretB"},
                )
                assert reg.status == 201

                created = await owner.post("/api/rooms", json={"id": "secret-room", "name": "Secret"})
                assert created.status == 201
                assert (await created.json())["room"]["id"] == "secret-room"

                assert (await bob.get("/api/rooms/secret-room/messages")).status == 403
                denied = await bob.post("/api/rooms/secret-room/messages", json={"content": "bob should not send"})
                assert denied.status == 403
                assert _count_messages(app["db"], room_id="secret-room", content="bob should not send") == 0

                async with owner.ws_connect("/ws/user") as ws_owner, bob.ws_connect("/ws/user") as ws_bob:
                    await _collect_until(ws_owner, lambda ev: ev.get("type") == "presence.snapshot")
                    await _collect_until(ws_bob, lambda ev: ev.get("type") == "presence.snapshot")

                    async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                        await _collect_until(ws_agent, lambda ev: ev.get("type") == "welcome")

                        posted = await owner.post(
                            "/api/rooms/secret-room/messages",
                            json={"content": "secret-body-unique"},
                        )
                        assert posted.status == 201
                        sentinel = await owner.post(
                            "/api/rooms/general/messages",
                            json={"content": "general-sentinel-1"},
                        )
                        assert sentinel.status == 201

                        bob_events = await _collect_until(
                            ws_bob,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "general-sentinel-1",
                        )
                        assert not any(
                            ev.get("type") == "message.created"
                            and (
                                (ev.get("message") or {}).get("room_id") == "secret-room"
                                or (ev.get("message") or {}).get("content") == "secret-body-unique"
                            )
                            for ev in bob_events
                        )
                        await _collect_until(
                            ws_owner,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "secret-body-unique",
                        )

                        await ws_agent.send_json(
                            {"type": "agent.progress", "room_id": "secret-room", "stage": "reading secrets"}
                        )
                        sentinel2 = await owner.post(
                            "/api/rooms/general/messages",
                            json={"content": "general-sentinel-2"},
                        )
                        assert sentinel2.status == 201
                        bob_progress = await _collect_until(
                            ws_bob,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "general-sentinel-2",
                        )
                        assert not any(ev.get("type") == "agent.progress" for ev in bob_progress)
                        await _collect_until(
                            ws_owner,
                            lambda ev: ev.get("type") == "agent.progress" and ev.get("room_id") == "secret-room",
                        )

                        await ws_agent.send_json(
                            {
                                "type": "task.upsert",
                                "room_id": "secret-room",
                                "task_id": "T-SECRET-1",
                                "title": "private prep",
                                "summary": "[来自同事的原问题] secret question",
                                "status": "waiting_owner",
                            }
                        )
                        sentinel3 = await owner.post(
                            "/api/rooms/general/messages",
                            json={"content": "general-sentinel-3"},
                        )
                        assert sentinel3.status == 201
                        bob_tasks = await _collect_until(
                            ws_bob,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "general-sentinel-3",
                        )
                        assert not any(ev.get("type") == "task.upsert" for ev in bob_tasks)
                        task_ev = (
                            await _collect_until(ws_owner, lambda ev: ev.get("type") == "task.upsert")
                        )[-1]
                        assert task_ev["task"]["owner_id"] == "user-owner"
                        assert task_ev["task"]["id"] == "T-SECRET-1"
            finally:
                await owner.close()
                await bob.close()

    asyncio.run(run())


def test_audience_scope_and_bot_caller_downgrade(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "aud.db"), auth_mode="password")
        async with TestServer(app) as server:
            owner = TestClient(server)
            await owner.start_server()
            try:
                login = await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})
                assert login.status == 200
                created = await owner.post("/api/rooms", json={"id": "owner-dm", "name": "Owner DM"})
                assert created.status == 201
                room = (await created.json())["room"]
                assert "user-alice" not in room["member_ids"]
                assert "agent-architect" in room["member_ids"]

                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                    await _collect_until(ws_agent, lambda ev: ev.get("type") == "welcome")

                    private = await owner.post(
                        "/api/rooms/owner-dm/messages",
                        json={"content": "@architect private ping"},
                    )
                    assert private.status == 201
                    private_ev = (
                        await _collect_until(
                            ws_agent,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "@architect private ping",
                        )
                    )[-1]
                    assert private_ev["caller"]["is_owner"] is True
                    assert private_ev["caller"]["sender_kind"] == "human"
                    assert private_ev["audience"]["has_non_owner"] is False
                    assert private_ev["audience"]["disclosure_scope"] == "owner_private"
                    assert private_ev["audience"]["room_id"] == "owner-dm"

                    team = await owner.post(
                        "/api/rooms/general/messages",
                        json={"content": "@architect team ping"},
                    )
                    assert team.status == 201
                    team_ev = (
                        await _collect_until(
                            ws_agent,
                            lambda ev: ev.get("type") == "message.created"
                            and (ev.get("message") or {}).get("content") == "@architect team ping",
                        )
                    )[-1]
                    assert team_ev["caller"]["is_owner"] is True
                    assert team_ev["audience"]["has_non_owner"] is True
                    assert team_ev["audience"]["disclosure_scope"] == "colleague_public"

                    async with owner.ws_connect("/ws/agent?token=dev-token-reviewer") as ws_reviewer:
                        await _collect_until(ws_reviewer, lambda ev: ev.get("type") == "welcome")
                        await ws_reviewer.send_json(
                            {
                                "type": "message.send",
                                "room_id": "general",
                                "content": "@architect from reviewer",
                            }
                        )
                        other_ev = (
                            await _collect_until(
                                ws_agent,
                                lambda ev: ev.get("type") == "message.created"
                                and (ev.get("message") or {}).get("content") == "@architect from reviewer",
                            )
                        )[-1]
                        assert other_ev["caller"]["is_owner"] is False
                        assert other_ev["caller"]["sender_kind"] == "agent"
                        assert other_ev["caller"]["sender_id"] == "agent-reviewer"
            finally:
                await owner.close()

    asyncio.run(run())


def test_permission_revocation_recheck(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "revoke.db"), auth_mode="password")
        async with TestServer(app) as server:
            owner = TestClient(server)
            member = TestClient(server)
            await owner.start_server()
            await member.start_server()
            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                created = await owner.post("/api/rooms", json={"id": "secret-room", "name": "Secret"})
                assert created.status == 201

                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                    await _collect_until(ws_agent, lambda ev: ev.get("type") == "welcome")
                    await ws_agent.send_json(
                        {"type": "message.send", "room_id": "secret-room", "content": "before-kick"}
                    )
                    for _ in range(40):
                        if _count_messages(app["db"], room_id="secret-room", content="before-kick") == 1:
                            break
                        await asyncio.sleep(0.05)
                    assert _count_messages(app["db"], room_id="secret-room", content="before-kick") == 1

                    removed = await owner.delete("/api/rooms/secret-room/members/agent-architect")
                    assert removed.status == 200
                    await ws_agent.send_json(
                        {"type": "message.send", "room_id": "secret-room", "content": "after-kick"}
                    )
                    err_events = await _collect_until(ws_agent, lambda ev: ev.get("type") == "error")
                    assert any("无权" in str(ev.get("error") or "") or "no longer" in str(ev.get("error") or "") for ev in err_events)
                    await asyncio.sleep(0.1)
                    assert _count_messages(app["db"], room_id="secret-room", content="after-kick") == 0

                reg = await member.post(
                    "/api/auth/register",
                    json={"handle": "leaver", "display_name": "Leaver", "password": "secretL"},
                )
                assert reg.status == 201
                user_id = (await reg.json())["user"]["id"]
                async with member.ws_connect("/ws/user") as ws_user:
                    await _collect_until(ws_user, lambda ev: ev.get("type") == "presence.snapshot")
                    logged_out = await member.post("/api/auth/logout")
                    assert logged_out.status == 200
                    await _collect_until(ws_user, lambda ev: ev.get("type") in ("error", "__closed__"))
                    try:
                        await ws_user.send_json(
                            {"type": "message.send", "room_id": "general", "content": "after-logout"}
                        )
                    except Exception:
                        pass
                await asyncio.sleep(0.1)
                assert _count_messages(app["db"], content="after-logout") == 0

                reg2 = await member.post(
                    "/api/auth/register",
                    json={"handle": "removed", "display_name": "Removed", "password": "secretR"},
                )
                assert reg2.status == 201
                removed_id = (await reg2.json())["user"]["id"]
                async with member.ws_connect("/ws/user") as ws_removed:
                    await _collect_until(ws_removed, lambda ev: ev.get("type") == "presence.snapshot")
                    deleted = await owner.delete(f"/api/admin/users/{removed_id}")
                    assert deleted.status == 200
                    await _collect_until(ws_removed, lambda ev: ev.get("type") in ("error", "__closed__"))
                    try:
                        await ws_removed.send_json(
                            {"type": "message.send", "room_id": "general", "content": "after-delete"}
                        )
                    except Exception:
                        pass
                await asyncio.sleep(0.1)
                assert _count_messages(app["db"], content="after-delete") == 0
                assert user_id
            finally:
                await owner.close()
                await member.close()

    asyncio.run(run())


def test_replay_over_50_messages_and_idempotency(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(db_path=str(tmp_path / "replay.db"), auth_mode="password")
        async with TestServer(app) as server:
            owner = TestClient(server)
            await owner.start_server()
            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                cursor_room = (await (await owner.post("/api/rooms", json={"id": "cursor-room", "name": "Cursor"})).json())["room"]["id"]
                flood_room = (await (await owner.post("/api/rooms", json={"id": "flood-room", "name": "Flood"})).json())["room"]["id"]

                for i in range(9):
                    resp = await owner.post(f"/api/rooms/{cursor_room}/messages", json={"content": f"cursor-plain-{i}"})
                    assert resp.status == 201
                trigger = await owner.post(
                    f"/api/rooms/{cursor_room}/messages",
                    json={"content": "@architect cursor-trigger"},
                )
                assert trigger.status == 201
                for i in range(10):
                    resp = await owner.post(
                        f"/api/rooms/{cursor_room}/messages",
                        json={"content": f"cursor-after-{i}"},
                    )
                    assert resp.status == 201

                for i in range(125):
                    resp = await owner.post(
                        f"/api/rooms/{flood_room}/messages",
                        json={"content": f"@architect flood-{i:03d}"},
                    )
                    assert resp.status == 201

                async with owner.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                    await _collect_until(ws_agent, lambda ev: ev.get("type") == "welcome")
                    await ws_agent.send_json({"type": "hello", "adapter": "test", "cursors": {}})
                    replayed_contents = []
                    replay_done = None
                    deadline = asyncio.get_running_loop().time() + 30.0
                    while replay_done is None:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise AssertionError(f"replay did not finish; got {len(replayed_contents)} events")
                        event = await asyncio.wait_for(ws_agent.receive_json(), timeout=remaining)
                        if event.get("type") == "message.created" and event.get("is_replay"):
                            replayed_contents.append((event.get("message") or {}).get("content"))
                        elif event.get("type") == "replay.done":
                            replay_done = event
                    assert replay_done["replayed_count"] == 126
                    assert len(replayed_contents) == 126
                    assert "@architect cursor-trigger" in replayed_contents
                    assert not any(str(item).startswith("cursor-plain-") or str(item).startswith("cursor-after-") for item in replayed_contents)
                    for i in range(125):
                        assert f"@architect flood-{i:03d}" in replayed_contents

                    assert app["db"].get_agent_cursor("agent-architect", cursor_room) == 9
                    assert app["db"].get_agent_cursor("agent-architect", flood_room) == 0

                    await ws_agent.send_json(
                        {
                            "type": "message.send",
                            "room_id": flood_room,
                            "content": "dup-body",
                            "idempotency_key": "dup-key-1",
                        }
                    )
                    await ws_agent.send_json(
                        {
                            "type": "message.send",
                            "room_id": flood_room,
                            "content": "dup-body-again",
                            "idempotency_key": "dup-key-1",
                        }
                    )
                    await ws_agent.send_json(
                        {
                            "type": "message.send",
                            "room_id": flood_room,
                            "content": "idem-marker-xyz",
                        }
                    )
                    for _ in range(50):
                        if _count_messages(app["db"], room_id=flood_room, content="idem-marker-xyz") == 1:
                            break
                        await asyncio.sleep(0.05)
                    assert _count_messages(app["db"], room_id=flood_room, content="idem-marker-xyz") == 1
                    assert _count_messages(app["db"], idempotency_key="dup-key-1") == 1
                    assert app["db"].get_agent_cursor("agent-architect", cursor_room) == 9
            finally:
                await owner.close()

    asyncio.run(run())


def test_team_todo_auth_and_attachment_access_control(tmp_path: Path) -> None:
    async def run() -> None:
        app = create_app(
            db_path=str(tmp_path / "todo-sec.db"),
            auth_mode="password",
            todo_data_path=str(tmp_path / "todo.json"),
        )
        async with TestServer(app) as server:
            owner = TestClient(server)
            user_a = TestClient(server)
            user_b = TestClient(server)
            stranger = TestClient(server)
            await owner.start_server()
            await user_a.start_server()
            await user_b.start_server()
            await stranger.start_server()
            try:
                assert (await owner.post("/api/auth/login", json={"handle": "me", "password": "admin123"})).status == 200
                reg_a = await user_a.post(
                    "/api/auth/register",
                    json={"handle": "usera", "display_name": "User A", "password": "secretA"},
                )
                assert reg_a.status == 201
                reg_b = await user_b.post(
                    "/api/auth/register",
                    json={"handle": "userb", "display_name": "User B", "password": "secretB"},
                )
                assert reg_b.status == 201
                created = await owner.post("/api/rooms", json={"id": "secret-room", "name": "Secret"})
                assert created.status == 201

                public = await user_a.post(
                    "/todo/api/tasks",
                    json={"title": "Public claim", "actor": "User B", "assignee": "User B"},
                )
                assert public.status == 201
                public_task = (await public.json())["task"]
                assert public_task["createdBy"] == "User A"
                claimed = await user_a.post(
                    f"/todo/api/tasks/{public_task['id']}/claim",
                    json={"actor": "User B", "assignee": "User B"},
                )
                assert claimed.status == 200
                claimed_task = (await claimed.json())["task"]
                assert claimed_task["createdBy"] == "User A"
                assert claimed_task["assignee"] == "User A"
                state = await (await user_a.get("/todo/api/state")).json()
                claim_logs = [
                    item
                    for item in state["logs"]
                    if item.get("taskId") == public_task["id"] and item.get("action") == "claim"
                ]
                assert claim_logs and claim_logs[0]["actor"] == "User A"
                add_logs = [
                    item
                    for item in state["logs"]
                    if item.get("taskId") == public_task["id"] and item.get("action") == "add"
                ]
                assert add_logs and add_logs[0]["actor"] == "User A"

                secret = await owner.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Secret attachment",
                        "roomId": "secret-room",
                        "actor": "User B",
                        "attachments": [{"name": "secret.txt", "content": "top secret"}],
                    },
                )
                assert secret.status == 201
                secret_body = await secret.json()
                secret_task = secret_body["task"]
                att_url = secret_task["attachments"][0]["url"]
                assert (await stranger.get(att_url)).status == 401
                assert (await user_b.get(f"/todo/api/tasks/{secret_task['id']}")).status == 403
                assert (await user_b.get(att_url)).status == 403
                assert (await user_b.get("/todo/api/state")).status == 200
                visible_ids = [item["id"] for item in (await (await user_b.get("/todo/api/state")).json())["tasks"]]
                assert secret_task["id"] not in visible_ids
                assert (await owner.get(att_url)).status == 200
            finally:
                await owner.close()
                await user_a.close()
                await user_b.close()
                await stranger.close()

    asyncio.run(run())
