"""Tests for Team Todo Kanban integration, Agent-friendly APIs, lease/concurrency semantics, and todo_cli."""

from __future__ import annotations

import asyncio
import base64
import json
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

                # SPA URL routes (/board, /team-todo) serve AgentHub shell directly
                for spa_route in ("/board", "/board/", "/team-todo", "/team-todo/"):
                    r_spa = await client.get(spa_route)
                    assert r_spa.status == 200, f"expected 200 for {spa_route}"
                    spa_html = await r_spa.text()
                    assert 'id="root"' in spa_html

                # /todo/ returns HTML
                r_index = await client.get("/todo/")
                assert r_index.status == 200
                html = await r_index.text()
                assert "协作 Todo 看板" in html
                assert 'data-collapse-col="CENTER"' in html

                r_app_js = await client.get("/todo/app.js")
                assert r_app_js.status == 200
                app_js_text = await r_app_js.text()
                assert "toggle-collapse" in app_js_text

                r_styles = await client.get("/todo/styles.css")
                assert r_styles.status == 200
                styles_text = await r_styles.text()
                assert ".task-card.is-collapsed" in styles_text

                # Sensitive files must stay 403
                for secret in ("/todo/server.js", "/todo/data.json", "/todo/start.bat"):
                    r_sec = await client.get(secret)
                    assert r_sec.status == 403, f"expected 403 for {secret}, got {r_sec.status}"

                # Agent manifest + guide
                r_manifest = await client.get("/todo/api/agent/manifest")
                assert r_manifest.status == 200
                manifest = await r_manifest.json()
                assert manifest["name"] == "agenthub-team-todo"
                assert manifest["requiresHubWebsocket"] is False
                assert manifest["standaloneAgentSupported"] is True
                assert manifest["cliDownload"].endswith("/todo/todo_cli.py")
                assert manifest["endpoints"]["claimNextTask"].endswith("/todo/api/agent/claim-next")

                r_guide = await client.get("/todo/api/agent/guide")
                assert r_guide.status == 200
                guide_text = await r_guide.text()
                assert "/todo/api/agent/claim-next" in guide_text
                assert "/todo/todo_cli.py" in guide_text
                assert "无需接入 AgentHub" in guide_text

                r_cli_dl = await client.get("/todo/todo_cli.py")
                assert r_cli_dl.status == 200
                cli_source = await r_cli_dl.text()
                assert "def build_parser()" in cli_source
                assert "read-attachment" in cli_source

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


def test_team_todo_agent_workflow_images_priority_and_concurrency(tmp_path: Path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("TEAM_TODO_API_TOKEN", "test-todo-token")
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            client = TestClient(server, headers={"Authorization": "Bearer test-todo-token"})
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


def test_team_todo_attachments_multipart_inline_cli_and_cleanup(tmp_path: Path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("TEAM_TODO_API_TOKEN", "test-todo-token")
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            client = TestClient(server, headers={"Authorization": "Bearer test-todo-token"})
            await client.start_server()
            try:
                # 1. Multipart upload with .txt, .md, .html, and binary .bin
                form = aiohttp.FormData()
                form.add_field("files", b"hello plain text", filename="notes.txt", content_type="text/plain")
                form.add_field("files", "# Markdown Spec\n- item 1".encode("utf-8"), filename="spec.md", content_type="text/markdown")
                form.add_field("files", b"<html><body><h1>Hi</h1></body></html>", filename="page.html", content_type="text/html")
                form.add_field("files", b"\x00\x01\x02\x03BIN", filename="archive.bin", content_type="application/octet-stream")

                r_up = await client.post("/todo/api/attachments", data=form)
                assert r_up.status == 201
                uploaded = (await r_up.json())["attachments"]
                assert len(uploaded) == 4
                assert uploaded[0]["isText"] is True
                assert uploaded[1]["ext"] == ".md"
                assert uploaded[2]["ext"] == ".html"
                assert uploaded[3]["isText"] is False

                # 2. Create attachment-only task (auto-generates title)
                r_create = await client.post(
                    "/todo/api/tasks",
                    json={
                        "actor": "WX",
                        "attachments": uploaded,
                    },
                )
                assert r_create.status == 201
                created_task = (await r_create.json())["task"]
                task_id = created_task["id"]
                assert created_task["title"] == "附件待办 (4个文件)"
                assert created_task["attachmentCount"] == 4
                assert len(created_task["attachmentUrls"]) == 4

                # 3. Fetch inline and download=1, plus sandbox CSP for HTML
                txt_att = created_task["attachments"][0]
                html_att = created_task["attachments"][2]
                bin_att = created_task["attachments"][3]

                r_txt = await client.get(txt_att["url"])
                assert r_txt.status == 200
                assert await r_txt.text() == "hello plain text"

                r_html = await client.get(html_att["url"])
                assert r_html.status == 200
                assert r_html.headers.get("Content-Security-Policy") == "sandbox"
                assert r_html.headers.get("X-Content-Type-Options") == "nosniff"

                r_dl = await client.get(bin_att["downloadUrl"])
                assert r_dl.status == 200
                assert "attachment" in r_dl.headers.get("Content-Disposition", "")
                assert await r_dl.read() == b"\x00\x01\x02\x03BIN"

                # 4. PATCH task to drop 3 attachments and keep only txt_att -> cleans up unreferenced files on disk
                store = app["team_todo_store"]
                assert len(list(store.attachments_dir.iterdir())) == 4

                r_patch = await client.patch(
                    f"/todo/api/tasks/{task_id}",
                    json={
                        "actor": "Amoe",
                        "attachments": [txt_att],
                    },
                )
                assert r_patch.status == 200
                patched = (await r_patch.json())["task"]
                assert patched["attachmentCount"] == 1
                assert len(list(store.attachments_dir.iterdir())) == 1

                # 5. CLI add --attach & show --save-attachments
                sample_md = tmp_path / "cli_attach.md"
                sample_md.write_text("# CLI Attachment\nOK", encoding="utf-8")
                base_url = str(server.make_url("/todo"))

                rc_add = await asyncio.to_thread(
                    todo_cli.main,
                    [
                        "--url",
                        base_url,
                        "add",
                        "--title",
                        "Task from CLI with file",
                        "--attach",
                        str(sample_md),
                        "--actor",
                        "WX",
                    ],
                )
                assert rc_add == 0

                r_list = await client.get("/todo/api/tasks?q=cli_attach.md")
                assert r_list.status == 200
                found_tasks = (await r_list.json())["tasks"]
                assert len(found_tasks) == 1
                cli_task_id = found_tasks[0]["id"]

                dl_dir = tmp_path / "cli_dl"
                rc_show = await asyncio.to_thread(
                    todo_cli.main,
                    [
                        "--url",
                        base_url,
                        "show",
                        cli_task_id,
                        "--save-attachments",
                        str(dl_dir),
                    ],
                )
                assert rc_show == 0
                downloaded = list(dl_dir.glob("*cli_attach.md"))
                assert len(downloaded) == 1
                assert downloaded[0].read_text(encoding="utf-8") == "# CLI Attachment\nOK"

                # 5b. Agent attachment reading APIs (include_attachments, list, ?as=json, by filename, claim-next, read-attachment CLI)
                r_default_task = await client.get(f"/todo/api/tasks/{task_id}")
                assert r_default_task.status == 200
                default_att = (await r_default_task.json())["task"]["attachments"][0]
                assert "content" not in default_att
                assert default_att["jsonUrl"].endswith("?as=json")

                r_inlined = await client.get(f"/todo/api/tasks/{task_id}?include_attachments=1")
                assert r_inlined.status == 200
                inlined_att = (await r_inlined.json())["task"]["attachments"][0]
                assert inlined_att["content"] == "hello plain text"

                r_att_list = await client.get(f"/todo/api/tasks/{task_id}/attachments?include_content=1")
                assert r_att_list.status == 200
                att_list_body = await r_att_list.json()
                assert att_list_body["count"] == 1
                assert att_list_body["attachments"][0]["content"] == "hello plain text"

                # By filename + ?as=json
                r_att_json = await client.get(f"/todo/api/tasks/{task_id}/attachments/notes.txt?as=json")
                assert r_att_json.status == 200
                att_json_body = await r_att_json.json()
                assert att_json_body["encoding"] == "utf-8"
                assert att_json_body["content"] == "hello plain text"

                # Re-upload a binary file to a second task to test base64 JSON + agent claim-next includeAttachments
                bin_payload = base64.b64encode(b"\x00\xffBIN").decode("ascii")
                r_create2 = await client.post(
                    "/todo/api/tasks",
                    json={
                        "title": "Agent file reading test",
                        "priority": "high",
                        "actor": "WX",
                        "attachments": [
                            {"name": "spec.md", "content": "# Spec\nRead me 中文说明"},
                            {"name": "blob.bin", "mimeType": "application/octet-stream", "dataBase64": bin_payload},
                        ],
                    },
                )
                assert r_create2.status == 201
                task2_id = (await r_create2.json())["task"]["id"]

                r_next = await client.get("/todo/api/agent/next?agent=claude-reader&include_attachments=1")
                assert r_next.status == 200
                next_task = (await r_next.json())["task"]
                assert next_task["id"] == task2_id
                assert next_task["attachments"][0]["content"] == "# Spec\nRead me 中文说明"
                assert next_task["attachments"][1]["contentOmittedReason"] == "binary"

                r_bin_json = await client.get(f"/todo/api/tasks/{task2_id}/attachments/blob.bin?as=json")
                assert r_bin_json.status == 200
                bin_json = await r_bin_json.json()
                assert bin_json["encoding"] == "base64"
                assert base64.b64decode(bin_json["contentBase64"]) == b"\x00\xffBIN"

                # CLI read-attachment --out and --include-attachments on show
                out_file = tmp_path / "read_single.md"
                rc_read = await asyncio.to_thread(
                    todo_cli.main,
                    ["--url", base_url, "read-attachment", task2_id, "spec.md", "--out", str(out_file)],
                )
                assert rc_read == 0
                assert out_file.read_text(encoding="utf-8") == "# Spec\nRead me 中文说明"

                rc_read_all = await asyncio.to_thread(
                    todo_cli.main,
                    ["--url", base_url, "read-attachment", task2_id],
                )
                assert rc_read_all == 0

                rc_claim_next = await asyncio.to_thread(
                    todo_cli.main,
                    [
                        "--url",
                        base_url,
                        "claim-next",
                        "--agent",
                        "claude-reader",
                        "--include-attachments",
                    ],
                )
                assert rc_claim_next == 0

                r_del2 = await client.delete(f"/todo/api/tasks/{task2_id}", json={"actor": "WX"})
                assert r_del2.status == 200

                # 6. Deleting task cleans up remaining attachment file
                r_del = await client.delete(f"/todo/api/tasks/{task_id}", json={"actor": "WX"})
                assert r_del.status == 200
                assert not store.find_staged_attachment(txt_att["id"])
            finally:
                await client.close()

    asyncio.run(run())


def test_team_todo_task_type_defaults_bug_filter_patch_and_cli(tmp_path: Path, capsys, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("TEAM_TODO_API_TOKEN", "test-todo-token")
        db_path = tmp_path / "hub.db"
        todo_path = tmp_path / "team_todo.json"
        # Legacy record without a type field must normalize to "task"
        todo_path.write_text(
            json.dumps(
                {
                    "version": 3,
                    "tasks": [{"id": "legacy-1", "title": "Legacy task without type", "status": "unclaimed"}],
                    "logs": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        app = create_app(db_path=str(db_path), auth_mode="none", todo_data_path=str(todo_path))

        async with TestServer(app) as server:
            base_url = str(server.make_url("/todo"))
            client = TestClient(server, headers={"Authorization": "Bearer test-todo-token"})
            await client.start_server()
            try:
                r_legacy = await client.get("/todo/api/tasks/legacy-1")
                assert r_legacy.status == 200
                assert (await r_legacy.json())["task"]["type"] == "task"

                r_bug = await client.post(
                    "/todo/api/tasks",
                    json={"title": "Login returns 500", "type": "bug", "actor": "WX"},
                )
                assert r_bug.status == 201
                bug_id = (await r_bug.json())["task"]["id"]

                r_plain = await client.post(
                    "/todo/api/tasks",
                    json={"title": "Write release notes", "actor": "WX"},
                )
                plain_task = (await r_plain.json())["task"]
                assert plain_task["type"] == "task"
                plain_id = plain_task["id"]

                r_invalid = await client.post(
                    "/todo/api/tasks",
                    json={"title": "Unknown type", "type": "feature", "actor": "WX"},
                )
                assert (await r_invalid.json())["task"]["type"] == "task"

                r_bugs = await client.get("/todo/api/tasks?type=bug")
                bug_tasks = (await r_bugs.json())["tasks"]
                assert [t["id"] for t in bug_tasks] == [bug_id]

                r_patch = await client.patch(
                    f"/todo/api/tasks/{plain_id}",
                    json={"actor": "Amoe", "type": "bug"},
                )
                assert r_patch.status == 200
                assert (await r_patch.json())["task"]["type"] == "bug"

                r_state = await client.get("/todo/api/state")
                edit_logs = [
                    log
                    for log in (await r_state.json())["logs"]
                    if log.get("action") == "edit" and log.get("taskId") == plain_id
                ]
                assert edit_logs and "类型「普通任务」→「Bug」" in edit_logs[0]["details"]

                rc = await asyncio.to_thread(
                    todo_cli.main,
                    ["--url", base_url, "add", "--title", "CLI reported bug", "--type", "bug", "--actor", "WX"],
                )
                assert rc == 0

                rc_list = await asyncio.to_thread(
                    todo_cli.main,
                    ["--url", base_url, "list", "--type", "bug"],
                )
                assert rc_list == 0
                cli_out = capsys.readouterr().out
                assert "CLI reported bug" in cli_out
                assert "[BUG]" in cli_out

                r_bug_titles = await client.get("/todo/api/tasks?type=bug")
                titles = [t["title"] for t in (await r_bug_titles.json())["tasks"]]
                assert "CLI reported bug" in titles
            finally:
                await client.close()

    asyncio.run(run())
