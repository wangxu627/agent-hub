"""Phase 2 tests: idempotent DB migrations, password auth & ownership 403, offline-queued event, tasks & audit logs API."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from server.app import create_app
from server.db import Database


def test_db_idempotent_migration_on_legacy_db(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE rooms (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            max_agent_hops INTEGER DEFAULT 4,
            created_at REAL NOT NULL
        );
        CREATE TABLE participants (
            id TEXT PRIMARY KEY,
            handle TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('human', 'agent')),
            avatar_color TEXT DEFAULT '#6366f1',
            owner_name TEXT DEFAULT 'me',
            role_desc TEXT DEFAULT '',
            token TEXT UNIQUE,
            trigger_mode TEXT DEFAULT 'mention',
            created_at REAL NOT NULL
        );
        CREATE TABLE room_members (
            room_id TEXT NOT NULL,
            participant_id TEXT NOT NULL,
            joined_at REAL NOT NULL,
            PRIMARY KEY (room_id, participant_id)
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            sender_id TEXT NOT NULL,
            sender_handle TEXT NOT NULL,
            sender_name TEXT NOT NULL,
            sender_kind TEXT NOT NULL,
            content TEXT NOT NULL,
            mentions TEXT DEFAULT '',
            reply_to INTEGER,
            agent_hop INTEGER DEFAULT 0,
            created_at REAL NOT NULL,
            UNIQUE(room_id, seq)
        );
        CREATE TABLE agent_cursors (
            agent_id TEXT NOT NULL,
            room_id TEXT NOT NULL,
            last_seq INTEGER DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (agent_id, room_id)
        );
        INSERT INTO rooms (id, name, description, max_agent_hops, created_at)
        VALUES ('general', 'Legacy Room', 'desc', 4, 1000.0);
        INSERT INTO participants (id, handle, display_name, kind, created_at)
        VALUES ('user-legacy', 'legacy', 'Legacy User', 'human', 1000.0);
        """
    )
    conn.commit()
    conn.close()

    # Running Database twice must succeed idempotently and preserve existing rows
    db1 = Database(str(db_path))
    db2 = Database(str(db_path))

    assert db2.get_room("general")["name"] == "Legacy Room"
    legacy_user = db2.get_participant_by_id("user-legacy")
    assert legacy_user is not None
    assert "password_hash" in legacy_user

    tables = {
        r["name"]
        for r in db2.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {"user_sessions", "tasks", "agent_audit_logs"}.issubset(tables)


def test_password_auth_ownership_and_offline_queue_and_tasks(tmp_path: Path) -> None:
    async def run() -> None:
        db_path = tmp_path / "auth_test.db"
        app = create_app(db_path=str(db_path), auth_mode="password")

        async with TestServer(app) as server:
            # User A client
            client_a = TestClient(server)
            await client_a.start_server()
            # User B client
            client_b = TestClient(server)
            await client_b.start_server()
            try:
                # Unauthenticated message post must fail with 401
                r_unauth = await client_a.post("/api/rooms/general/messages", json={"content": "hi"})
                assert r_unauth.status == 401

                # Register User A & User B
                reg_a = await client_a.post(
                    "/api/auth/register",
                    json={"handle": "usera", "display_name": "User A", "password": "secretA"},
                )
                assert reg_a.status == 201
                user_a = (await reg_a.json())["user"]

                reg_b = await client_b.post(
                    "/api/auth/register",
                    json={"handle": "userb", "display_name": "User B", "password": "secretB"},
                )
                assert reg_b.status == 201
                user_b = (await reg_b.json())["user"]

                # User B creates an agent
                ag_resp = await client_b.post(
                    "/api/agents",
                    json={"display_name": "B的Bot", "room_ids": ["general"]},
                )
                assert ag_resp.status == 201
                bot_b = (await ag_resp.json())["agent"]
                assert bot_b["owner_id"] == user_b["id"]
                assert bot_b["token"].startswith("agt_")

                # User A CANNOT inspect or delete User B's bot -> 403
                r_get_forbid = await client_a.get(f"/api/agents/{bot_b['id']}")
                assert r_get_forbid.status == 403
                r_del_forbid = await client_a.delete(f"/api/agents/{bot_b['id']}")
                assert r_del_forbid.status == 403

                # User B CAN inspect own bot -> 200
                r_get_ok = await client_b.get(f"/api/agents/{bot_b['id']}")
                assert r_get_ok.status == 200

                # Connect User A over /ws/user and @mention offline bot_b -> receive agent.offline_queued
                async with client_a.ws_connect("/ws/user") as ws_a:
                    first = await ws_a.receive_json()
                    assert first["type"] == "presence.snapshot"

                    r_post = await client_a.post(
                        "/api/rooms/general/messages",
                        json={"content": f"@{bot_b['display_name']} 帮我看看"},
                    )
                    assert r_post.status == 201

                    events = []
                    for _ in range(3):
                        ev = await asyncio.wait_for(ws_a.receive_json(), timeout=2.0)
                        events.append(ev)
                        if ev["type"] == "agent.offline_queued":
                            break
                    assert any(
                        e["type"] == "agent.offline_queued" and e["agent_id"] == bot_b["id"]
                        for e in events
                    )

                # Tasks API: create waiting_owner task for User B, User B accepts it, User A gets 403
                t_resp = await client_a.post(
                    "/api/tasks",
                    json={
                        "room_id": "general",
                        "title": "排查登录超时",
                        "assignee_agent_id": bot_b["id"],
                        "owner_id": user_b["id"],
                        "status": "waiting_owner",
                        "summary": "已定位连接池未关闭",
                    },
                )
                assert t_resp.status == 201
                task = (await t_resp.json())["task"]
                assert task["requester_id"] == user_a["id"]
                assert task["status"] == "waiting_owner"

                t_forbid = await client_a.patch(f"/api/tasks/{task['id']}", json={"status": "accepted"})
                assert t_forbid.status == 403

                t_accept = await client_b.patch(f"/api/tasks/{task['id']}", json={"status": "accepted"})
                assert t_accept.status == 200
                assert (await t_accept.json())["task"]["status"] == "accepted"

                t_list = await client_b.get(f"/api/tasks?owner_id={user_b['id']}&status=accepted")
                assert t_list.status == 200
                assert len((await t_list.json())["tasks"]) == 1

                # Audit logs API
                app["db"].add_audit_log(
                    agent_id=bot_b["id"],
                    room_id="general",
                    caller_id=user_a["id"],
                    permission_tier="colleague",
                    prompt_preview="test prompt",
                    reply_preview="test reply",
                    duration_ms=120,
                    status="ok",
                )
                al_resp = await client_b.get(f"/api/audit-logs?owner_id={user_b['id']}&limit=10")
                assert al_resp.status == 200
                logs = (await al_resp.json())["audit_logs"]
                assert len(logs) == 1
                assert logs[0]["permission_tier"] == "colleague"
            finally:
                await client_a.close()
                await client_b.close()

    asyncio.run(run())
