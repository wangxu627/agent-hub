"""Phase 3 tests: WorktreeManager, agent.progress WS streaming, and offline summary sync API."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp.test_utils import TestClient, TestServer

from daemon.worktree_manager import WorktreeManager, is_preprocessing_task, is_write_request
from server.app import create_app


def _init_temp_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def test_worktree_manager_lifecycle(tmp_path: Path) -> None:
    assert is_preprocessing_task("请帮我排查并修复订单超时 bug")
    assert not is_preprocessing_task("昨天你做了什么？")
    assert is_write_request("请修改 app.py 修复这个问题")
    assert not is_write_request("昨天提交了哪些内容？")

    repo_dir = tmp_path / "repo"
    wt_root = tmp_path / "worktrees"
    _init_temp_repo(repo_dir)

    mgr = WorktreeManager(repo_dir=str(repo_dir), worktree_root=str(wt_root))
    wt = mgr.create_worktree("T-101")
    assert wt.branch_name == "agent-prep/T-101"
    assert wt.worktree_path.is_dir()
    assert (wt.worktree_path / "README.md").is_file()

    # Modify file inside isolated worktree and verify main repo stays clean
    (wt.worktree_path / "README.md").write_text("# Modified in worktree\n", encoding="utf-8")
    status_short, diff_stat = WorktreeManager.collect_diff_summary(wt.worktree_path)
    assert "README.md" in status_short
    assert "README.md" in diff_stat
    assert (repo_dir / "README.md").read_text(encoding="utf-8") == "# Test Repo\n"

    # Cleanup resolved task worktree
    cleaned = mgr.cleanup_expired(max_age_days=7, resolved_task_ids={"T-101"}, delete_branch=True)
    assert "T-101" in cleaned
    assert not wt.worktree_path.exists()


def test_agent_progress_streaming_and_summary_sync(tmp_path: Path) -> None:
    async def run() -> None:
        db_path = tmp_path / "phase3.db"
        app = create_app(db_path=str(db_path), auth_mode="dev")
        async with TestServer(app) as server:
            user_client = TestClient(server)
            agent_client = TestClient(server)
            await user_client.start_server()
            await agent_client.start_server()
            try:
                login = await user_client.post("/api/auth/login", json={"handle": "me", "password": "admin123"})
                assert login.status == 200

                async with user_client.ws_connect("/ws/user") as ws_user:
                    first = await ws_user.receive_json()
                    assert first["type"] == "presence.snapshot"

                    async with agent_client.ws_connect("/ws/agent?token=dev-token-architect") as ws_agent:
                        welcome = await ws_agent.receive_json()
                        assert welcome["type"] == "welcome"
                        assert welcome["agent"]["owner_id"] == "user-owner"
                        await ws_agent.send_json({"type": "hello", "adapter": "cli:claude", "cursors": {}})
                        replay_done = await ws_agent.receive_json()
                        assert replay_done["type"] == "replay.done"

                        # Send agent.progress upstream -> user WS receives live progress
                        await ws_agent.send_json(
                            {
                                "type": "agent.progress",
                                "room_id": "general",
                                "stage": "正在检索 server/app.py 中的路由逻辑...",
                            }
                        )
                        progress_ev = None
                        for _ in range(5):
                            ev = await asyncio.wait_for(ws_user.receive_json(), timeout=2.0)
                            if ev["type"] == "agent.progress":
                                progress_ev = ev
                                break
                        assert progress_ev is not None
                        assert progress_ev["stage"] == "正在检索 server/app.py 中的路由逻辑..."
                        assert app["hub"].agent_sessions["agent-architect"].status_detail == progress_ev["stage"]

                        # Upload redacted summary via PUT /api/agents/{id}/summary with bearer token
                        put_resp = await agent_client.put(
                            "/api/agents/agent-architect/summary",
                            headers={"Authorization": "Bearer dev-token-architect"},
                            json={
                                "summary": "# Work Ledger\n- Completed Phase 3",
                                "source": "confirmed_public_sandbox",
                            },
                        )
                        assert put_resp.status == 200
                        stored = app["db"].get_agent_summary("agent-architect")
                        assert stored is not None
                        assert "Completed Phase 3" in stored["summary"]
            finally:
                await user_client.close()
                await agent_client.close()

    asyncio.run(run())
