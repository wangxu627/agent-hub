"""Tests for Team Todo Kanban integration, Agent-friendly APIs, lease/concurrency semantics, and todo_cli."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from server.app import create_app
from server import todo_cli


SAMPLE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
SAMPLE_DATA_URL = f"data:image/png;base64,{SAMPLE_PNG_B64}"


def test_team_todo_static_security_and_agent_discovery(tmp_path: Path) -> None:
    async def run() -> None:
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            client = TestClient(server)
            await client.start_server()
            try:
                # /todo redirects to /todo/
                r_redir = await client.get("/todo", allow_redirects=False)
                assert r_redir.status in (301, 302, 307, 308)
                assert r_redir.headers["Location"] == "/todo/"

                # /todo/ returns HTML
                r_index = await client.get("/todo/")
                assert r_index.status == 200
                html = await r_index.text()
                assert "协作 Todo 看板" in html

                # Sensitive files must stay 403
                for secret in ("/todo/server.js", "/todo/data.json", "/todo/start.bat"):
                    r_sec = await client.get(secret)
                    assert r_sec.status == 403, f"expected 403 for {secret}, got {r_sec.status}"

                # Agent manifest + guide
                r_manifest = await client.get("/todo/api/agent/manifest")
                assert r_manifest.status == 200
                manifest = await r_manifest.json()
                assert manifest["name"] == "agenthub-team-todo"
                assert manifest["endpoints"]["claimNextTask"].endswith("/todo/api/agent/claim-next")

                r_guide = await client.get("/todo/api/agent/guide")
                assert r_guide.status == 200
                guide_text = await r_guide.text()
                assert "/todo/api/agent/claim-next" in guide_text

                r_llms = await client.get("/todo/llms.txt")
                assert r_llms.status == 200

                r_skill = await client.get("/todo/SKILL.md")
                assert r_skill.status == 200
                skill_text = await r_skill.text()
                assert "agenthub-team-todo" in skill_text
                assert "server.todo_cli" in skill_text
            finally:
                await client.close()

    asyncio.run(run())


def test_team_todo_agent_workflow_images_priority_and_concurrency(tmp_path: Path) -> None:
    async def run() -> None:
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            client = TestClient(server)
            await client.start_server()
            try:
                # 1. Create tasks: low, high (targetAgent=codex), medium with screenshot, non-agentReady
                r_low = await client.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Low priority cleanup",
                        "priority": "low",
                        "tags": ["cleanup"],
                        "actor": "WX",
                    },
                )
                assert r_low.status == 201

                r_manual = await client.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Human-only UI review",
                        "priority": "high",
                        "agentReady": False,
                        "actor": "Amoe",
                    },
                )
                assert r_manual.status == 201

                r_img = await client.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Fix layout overflow on mobile",
                        "description": "See screenshot",
                        "moduleTag": "frontend",
                        "priority": "high",
                        "images": [SAMPLE_DATA_URL],
                        "acceptanceCriteria": ["No horizontal scrollbar", "Pass build"],
                        "contextFiles": ["web/src/styles/global.css"],
                        "actor": "WX",
                    },
                )
                assert r_img.status == 201
                img_task_id = (await r_img.json())["task"]["id"]

                r_codex_only = await client.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Codex specific task",
                        "priority": "high",
                        "targetAgent": "codex-worker",
                        "actor": "WX",
                    },
                )
                assert r_codex_only.status == 201

                # 2. List with default include_images=0 strips base64 payload & provides imageUrls
                r_list = await client.get("/todo/api/tasks?status=unclaimed")
                assert r_list.status == 200
                tasks_map = {t["id"]: t for t in (await r_list.json())["tasks"]}
                assert tasks_map[img_task_id]["images"] == []
                assert tasks_map[img_task_id]["imageCount"] == 1
                assert tasks_map[img_task_id]["imageUrls"] == [f"/todo/api/tasks/{img_task_id}/images/0"]

                # Binary image download works
                r_bin = await client.get(f"/todo/api/tasks/{img_task_id}/images/0")
                assert r_bin.status == 200
                assert r_bin.headers["Content-Type"].startswith("image/png")
                assert await r_bin.read() == base64.b64decode(SAMPLE_PNG_B64)

                # 3. Preview next for claude-coder should skip agentReady=False & targetAgent=codex-worker
                r_next = await client.get("/todo/api/agent/next?agent=claude-coder")
                assert r_next.status == 200
                next_body = await r_next.json()
                assert next_body["available"] is True
                assert next_body["task"]["id"] == img_task_id

                # 4. Atomic claim + conflict 409
                r_claim = await client.post(
                    f"/todo/api/tasks/{img_task_id}/claim",
                    json={
                        "assignee": "claude-coder",
                        "actor": "claude-coder",
                        "tool": "claude",
                        "model": "sonnet",
                        "leaseSeconds": 120,
                    },
                )
                assert r_claim.status == 200
                claimed = (await r_claim.json())["task"]
                assert claimed["status"] == "claimed"
                assert claimed["assigneeType"] == "agent"
                assert claimed["agentRun"]["leaseSeconds"] == 120

                r_conflict = await client.post(
                    f"/todo/api/tasks/{img_task_id}/claim",
                    json={"assignee": "codex-worker", "actor": "codex-worker"},
                )
                assert r_conflict.status == 409

                # 5. Progress update & comment with needsInput
                r_prog = await client.post(
                    f"/todo/api/tasks/{img_task_id}/progress",
                    json={
                        "actor": "claude-coder",
                        "progressPct": 45,
                        "message": "Adjusted responsive grid CSS",
                        "status": "running",
                        "extendLeaseSeconds": 300,
                    },
                )
                assert r_prog.status == 200
                prog_task = (await r_prog.json())["task"]
                assert prog_task["agentRun"]["progressPct"] == 45
                assert prog_task["agentRun"]["status"] == "running"

                r_cmt = await client.post(
                    f"/todo/api/tasks/{img_task_id}/comment",
                    json={
                        "author": "claude-coder",
                        "body": "Should 768px breakpoint hide sidebar or collapse it?",
                        "needsInput": True,
                    },
                )
                assert r_cmt.status == 200
                cmt_task = (await r_cmt.json())["task"]
                assert len(cmt_task["comments"]) == 1
                assert cmt_task["comments"][0]["needsInput"] is True

                # 6. Complete with artifacts + verification
                r_done = await client.post(
                    f"/todo/api/tasks/{img_task_id}/complete",
                    json={
                        "actor": "claude-coder",
                        "note": "Fixed mobile CSS flex wrap",
                        "verification": "npm run build passed",
                        "artifacts": ["web/src/styles/global.css", {"type": "commit", "label": "abc1234", "value": "abc1234"}],
                    },
                )
                assert r_done.status == 200
                done_task = (await r_done.json())["task"]
                assert done_task["status"] == "completed"
                assert done_task["agentRun"]["status"] == "completed"
                assert done_task["agentRun"]["progressPct"] == 100
                assert len(done_task["artifacts"]) == 2
                assert "npm run build passed" in done_task["completionNote"]

                # 7. Concurrent claim-next race on remaining single codex-specific task
                codex_id = (await r_codex_only.json())["task"]["id"]
                c1, c2 = await asyncio.gather(
                    client.post("/todo/api/agent/claim-next", json={"agent": "codex-worker", "tag": ""}),
                    client.post("/todo/api/agent/claim-next", json={"agent": "codex-worker", "tag": ""}),
                )
                b1 = await c1.json()
                b2 = await c2.json()
                assert b1["claimed"] is True and b2["claimed"] is True
                claimed_ids = {b1["task"]["id"], b2["task"]["id"]}
                # Only two claimable tasks remained for codex-worker: codex_id (high) and low (low)
                assert codex_id in claimed_ids
                assert len(claimed_ids) == 2

                # Next claim-next should return claimed=False (only agentReady=False remains)
                r_empty = await client.post("/todo/api/agent/claim-next", json={"agent": "codex-worker"})
                assert (await r_empty.json())["claimed"] is False

                # 8. Release task back to pool & verify lease expiry auto-release
                r_rel = await client.post(
                    f"/todo/api/tasks/{codex_id}/release",
                    json={"actor": "codex-worker", "reason": "Switching to higher priority item"},
                )
                assert r_rel.status == 200
                assert (await r_rel.json())["task"]["status"] == "unclaimed"

                # Claim with short lease, then rewind leaseExpiresAt in store file and call release-expired
                r_short = await client.post(
                    f"/todo/api/tasks/{codex_id}/claim",
                    json={"assignee": "codex-worker", "leaseSeconds": 60},
                )
                assert r_short.status == 200

                store = app["team_todo_store"]
                raw_data = store.read_data()
                past_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
                for t in raw_data["tasks"]:
                    if t["id"] == codex_id:
                        t["agentRun"]["leaseExpiresAt"] = past_iso
                store.write_data(raw_data)

                r_exp = await client.post("/todo/api/agent/release-expired")
                assert r_exp.status == 200
                exp_json = await r_exp.json()
                assert codex_id in exp_json["releasedIds"]
            finally:
                await client.close()

    asyncio.run(run())


def test_team_todo_optional_token_and_cli(tmp_path: Path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("TEAM_TODO_API_TOKEN", "secret-todo-token")
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            base_url = str(server.make_url("/todo"))

            # Unauthenticated write rejected when TEAM_TODO_API_TOKEN is set
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{base_url}/api/tasks", json={"title": "Blocked"}) as resp:
                    assert resp.status == 401

            # CLI calls run blocking urllib inside thread so event loop stays responsive
            rc = await asyncio.to_thread(
                todo_cli.main,
                [
                    "--url",
                    base_url,
                    "--token",
                    "secret-todo-token",
                    "add",
                    "--title",
                    "CLI created task",
                    "--tag",
                    "cli",
                    "--priority",
                    "high",
                    "--acceptance",
                    "Works via CLI",
                    "--actor",
                    "WX",
                ],
            )
            assert rc == 0

            # Attach an image directly to the created task via HTTP so we also test --save-images
            async with aiohttp.ClientSession(headers={"Authorization": "Bearer secret-todo-token"}) as session:
                async with session.post(
                    f"{base_url}/api/tasks",
                    json={"title": "Task with screenshot", "priority": "high", "images": [SAMPLE_DATA_URL]},
                ) as resp:
                    assert resp.status == 201

            img_dir = tmp_path / "downloaded_imgs"
            rc2 = await asyncio.to_thread(
                todo_cli.main,
                [
                    "--url",
                    base_url,
                    "--token",
                    "secret-todo-token",
                    "--json",
                    "claim-next",
                    "--agent",
                    "agy-worker",
                    "--tool",
                    "agy",
                    "--save-images",
                    str(img_dir),
                ],
            )
            assert rc2 == 0

            # Verify first claimed task (CLI created task or screenshot task)
            saved_files = list(img_dir.glob("*"))
            # Claim the second one too so screenshot definitely downloads
            rc3 = await asyncio.to_thread(
                todo_cli.main,
                [
                    "--url",
                    base_url,
                    "--token",
                    "secret-todo-token",
                    "claim-next",
                    "--agent",
                    "agy-worker",
                    "--save-images",
                    str(img_dir),
                ],
            )
            assert rc3 == 0
            saved_files = list(img_dir.glob("*.png"))
            assert len(saved_files) == 1
            assert saved_files[0].read_bytes() == base64.b64decode(SAMPLE_PNG_B64)

            # Complete the second task via CLI
            task_id = saved_files[0].name.split("_img_")[0]
            rc4 = await asyncio.to_thread(
                todo_cli.main,
                [
                    "--url",
                    base_url,
                    "--token",
                    "secret-todo-token",
                    "complete",
                    task_id,
                    "--agent",
                    "agy-worker",
                    "--note",
                    "Done from CLI",
                    "--artifact",
                    "server/todo_cli.py",
                ],
            )
            assert rc4 == 0

    asyncio.run(run())
