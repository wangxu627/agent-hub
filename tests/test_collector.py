"""Comprehensive hermetic tests for the local multi-source collector, summarizer, and AgentHub integration."""

from __future__ import annotations

import asyncio
import datetime
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from daemon.agent_daemon import CLIAdapter, PersistentAgentDaemon, RoomSessionStore, parse_args_with_config
from daemon.collector.adapters import (
    AgyCollector,
    ClaudeCodeCollector,
    CodeBuddyCollector,
    CodexCollector,
    CopilotCollector,
    GitCollector,
    LocalFileWatchCollector,
    McpCatalogCollector,
    McodeCollector,
    OmpCollector,
    OpenCodeCollector,
    QuickNoteCollector,
    WorkBuddyCollector,
    ZcodeCollector,
    append_quick_note,
)
from daemon.collector.adapters.base import derive_project_name, parse_timestamp
from daemon.collector.cli_runner import LocalCLIRunner
from daemon.collector.config import CollectorConfig, load_collector_config, save_collector_config
from daemon.collector.models import ActivityEvent
from daemon.collector.privacy import (
    INTERNAL_SENTINEL,
    classify_initial_visibility,
    clean_prompt_text,
    is_internal_collector_turn,
    is_noise_turn,
    redact_sensitive_text,
)
from daemon.collector.scanner import Scanner
from daemon.collector.state_store import CollectorStateStore
from daemon.collector.summarizer import CollectorSummarizer
from daemon.public_sandbox import PublicSandboxManager
from daemon.work_ledger import load_recent_ledger_context


def _today_str() -> str:
    return datetime.date.today().strftime("%Y-%m-%d")


def _today_ts(hour_offset: int = 0) -> float:
    now = time.time()
    return now - hour_offset * 60


def test_scanner_discovers_agents_mcps_and_workspaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / ".omp" / "agent").mkdir(parents=True)
    (home / ".omp" / "agent" / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "catalog-mcp": {
                        "command": "orca.exe",
                        "args": ["mcp", "connect", "--id", "1"],
                        "env": {"SECRET_TOKEN": "should-never-appear"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (home / ".minimax").mkdir(parents=True)
    (home / ".minimax" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"github": {"url": "https://api.githubcopilot.com/mcp"}}}),
        encoding="utf-8",
    )
    (home / ".zcode" / "cli" / "db").mkdir(parents=True)
    (home / ".zcode" / "cli" / "db" / "db.sqlite").write_text("", encoding="utf-8")
    (home / ".workbuddy").mkdir(parents=True)
    (home / ".codebuddy").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)

    repo = Path(__file__).resolve().parent.parent
    repo_daemon = repo / "daemon"
    repo_server = repo / "server"

    # Copilot CLI (.copilot/mcp-config.json + session-store.db)
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "mcp-config.json").write_text(
        json.dumps({"mcpServers": {"copilot-docs": {"command": "npx", "args": ["-y", "docs-mcp"]}}}),
        encoding="utf-8",
    )
    con_cp = sqlite3.connect(home / ".copilot" / "session-store.db")
    con_cp.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, updated_at TEXT)")
    con_cp.execute("INSERT INTO sessions VALUES ('cp-ws1', ?, ?)", (str(repo_daemon), datetime.datetime.now().isoformat()))
    con_cp.commit()
    con_cp.close()

    # OpenCode (.config/opencode/opencode.json + .local/share/opencode/opencode.db)
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / ".config" / "opencode" / "opencode.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "opencode-graph": {
                        "type": "local",
                        "command": ["python", "-m", "graph_mcp"],
                        "environment": {"API_KEY": "secret-opencode-key"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (home / ".local" / "share" / "opencode").mkdir(parents=True)
    con_oc = sqlite3.connect(home / ".local" / "share" / "opencode" / "opencode.db")
    con_oc.execute("CREATE TABLE session (id TEXT, directory TEXT, time_archived INTEGER, time_updated INTEGER)")
    con_oc.execute("INSERT INTO session VALUES ('oc-ws1', ?, NULL, ?)", (str(repo_server), int(time.time() * 1000)))
    con_oc.commit()
    con_oc.close()

    (home / ".workbuddy" / "workbuddy.db").touch()
    con_wb = sqlite3.connect(home / ".workbuddy" / "workbuddy.db")
    con_wb.execute("CREATE TABLE workspaces (path TEXT, last_opened_at INTEGER)")
    con_wb.execute("INSERT INTO workspaces VALUES (?, ?)", (str(repo), int(time.time() * 1000)))
    con_wb.commit()
    con_wb.close()

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    scanner = Scanner(home=home, skip_slow_env_probes=True)
    snap = scanner.discover()

    by_key = {r.agent.key: r for r in snap.agents}
    for aid in (
        "omp",
        "zcode",
        "antigravity",
        "claude_code",
        "codex",
        "minimax_code",
        "workbuddy",
        "codebuddy",
        "copilot_cli",
        "opencode",
    ):
        assert by_key[aid].installed, f"{aid} should be detected via config dirs"
        assert by_key[aid].supports_collection, f"{aid} should be checkable for collection"

    mcp_names = {m.name for m in snap.mcp_servers}
    assert {"catalog-mcp", "github", "copilot-docs", "opencode-graph"}.issubset(mcp_names)
    dumped_mcps = json.dumps([m.to_dict() for m in snap.mcp_servers])
    assert "should-never-appear" not in dumped_mcps
    assert "secret-opencode-key" not in dumped_mcps

    ws_paths = {Path(w.path).resolve() for w in snap.workspaces}
    assert {repo.resolve(), repo_daemon.resolve(), repo_server.resolve()}.issubset(ws_paths)


def test_privacy_guards_self_exclusion_and_timestamp_parsing(tmp_path: Path) -> None:
    rt = tmp_path / "collector" / "runtime"
    rt.mkdir(parents=True)

    assert is_internal_collector_turn(user_text=f"{INTERNAL_SENTINEL}\nSummarize", runtime_dir=rt)
    assert is_internal_collector_turn(cwd=str(rt), user_text="normal", runtime_dir=rt)
    assert not is_internal_collector_turn(cwd=str(tmp_path / "proj"), user_text="修复 bug", runtime_dir=rt)

    noisy = "<system-reminder>ignore</system-reminder>\n实际用户需求：优化 FTS 检索"
    assert clean_prompt_text(noisy) == "实际用户需求：优化 FTS 检索"
    assert is_noise_turn("hi", "hello")
    assert is_noise_turn("/model", "")
    assert not is_noise_turn("修复登录 Bug", "已修改 token 逻辑")

    assert classify_initial_visibility(cwd=r"C:\app\.env.local", user_text="edit") == "private"
    assert classify_initial_visibility(cwd=r"C:\app\repo", user_text="查看今年绩效与薪资") == "private"
    assert classify_initial_visibility(cwd=r"C:\app\repo", user_text="重构 collector 模块") == "private"

    fake_sk = "sk-" + "abcdefghijklmnop123456"
    fake_jwt = "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    redacted = redact_sensitive_text(f"token: {fake_sk} Bearer {fake_jwt}")
    assert fake_sk not in redacted
    assert fake_jwt not in redacted
    assert "[REDACTED]" in redacted

    # Epoch seconds, ms, and 7-digit ISO fractional timestamp
    assert parse_timestamp(1796957996) == pytest.approx(1796957996.0)
    assert parse_timestamp(1796957996000) == pytest.approx(1796957996.0)
    assert parse_timestamp("2026-12-11 05:20:24.9193796+00:00") > 1700000000.0


def test_all_seven_agent_adapters_and_incremental_watermarks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    store = CollectorStateStore(tmp_path / "store")
    now = _today_ts()
    iso_now = datetime.datetime.fromtimestamp(now).isoformat()

    # 1. Claude Code (plus partial trailing line test)
    claude_dir = home / ".claude" / "projects" / "demo"
    claude_dir.mkdir(parents=True)
    claude_file = claude_dir / "sess-c1.jsonl"
    line1 = json.dumps(
        {
            "type": "user",
            "uuid": "cu1",
            "sessionId": "sess-c1",
            "cwd": str(tmp_path / "repo-shared"),
            "timestamp": iso_now,
            "message": {"content": "排查 WebSocket 断线重连问题"},
        }
    )
    line2 = json.dumps(
        {
            "type": "assistant",
            "uuid": "ca1",
            "sessionId": "sess-c1",
            "timestamp": iso_now,
            "message": {"content": [{"type": "text", "text": "已定位心跳超时阈值过短并修复"}]},
        }
    )
    partial_line3 = '{"type": "user", "uuid": "cu2", "message": {"content": "half'
    claude_file.write_text(line1 + "\n" + line2 + "\n" + partial_line3, encoding="utf-8")

    evs_claude = ClaudeCodeCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_claude) == 1
    assert evs_claude[0].project_name == "repo-shared"
    assert "断线重连" in evs_claude[0].summary
    # Finish line 3 cleanly + line 4 without repeating cwd -> carryover from watermark extra must work
    with claude_file.open("a", encoding="utf-8") as fh:
        fh.write(
            f' finished"}}, "sessionId": "sess-c1", "timestamp": "{iso_now}"}}\n'
            + json.dumps(
                {
                    "type": "assistant",
                    "uuid": "ca2",
                    "sessionId": "sess-c1",
                    "timestamp": iso_now,
                    "message": {"content": "完成回归验证"},
                }
            )
            + "\n"
        )
    evs_claude_inc = ClaudeCodeCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_claude_inc) == 1
    assert evs_claude_inc[0].project_name == "repo-shared"

    # 2. WorkBuddy (workbuddy.db + projects/*.jsonl, skip rollback ndjson)
    wb_proj = home / ".workbuddy" / "projects" / "proj1"
    wb_proj.mkdir(parents=True)
    con_wb = sqlite3.connect(home / ".workbuddy" / "workbuddy.db")
    con_wb.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, custom_title TEXT, title TEXT, deleted_at TEXT)")
    con_wb.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, NULL)",
        ("wb-s1", str(tmp_path / "orca" / "workspaces" / "agent-hub" / "feat-a"), "工作收集调研", "原标题"),
    )
    con_wb.commit()
    con_wb.close()
    (wb_proj / "wb-s1.jsonl").write_text(
        json.dumps({"type": "message", "role": "user", "id": "wu1", "timestamp": iso_now, "content": [{"type": "text", "text": "调研各 Agent 日志目录"}]})
        + "\n"
        + json.dumps({"type": "message", "role": "assistant", "id": "wa1", "timestamp": iso_now, "content": [{"type": "text", "text": "已整理 7 个工具格式"}]})
        + "\n",
        encoding="utf-8",
    )
    (wb_proj / "wb-s1.file-rollback.ndjson.jsonl").write_text('{"type":"rollback"}\n', encoding="utf-8")
    evs_wb = WorkBuddyCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_wb) == 1
    assert evs_wb[0].project_name == "agent-hub"
    assert "工作收集调研" in evs_wb[0].title

    # 3. CodeBuddy (history.jsonl fallback)
    cb_dir = home / ".codebuddy"
    cb_dir.mkdir(parents=True)
    (cb_dir / "history.jsonl").write_text(
        json.dumps({"display": "检查发布脚本配置", "timestamp": int(now * 1000), "project": str(tmp_path / "repo-cb"), "sessionId": "cb-1"})
        + "\n",
        encoding="utf-8",
    )
    evs_cb = CodeBuddyCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_cb) == 1
    assert evs_cb[0].project_name == "repo-cb"

    # 4. Codex (state_5.sqlite + thread_history_1.sqlite)
    cx_dir = home / ".codex"
    cx_dir.mkdir(parents=True)
    con_st = sqlite3.connect(cx_dir / "state_5.sqlite")
    con_st.execute("CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, git_branch TEXT)")
    con_st.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", ("cx-t1", "优化索引构建", str(tmp_path / "repo-cx"), "main"))
    con_st.commit()
    con_st.close()
    con_hist = sqlite3.connect(cx_dir / "thread_history_1.sqlite")
    con_hist.execute("CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, started_at INTEGER, completed_at INTEGER, status TEXT)")
    con_hist.execute("CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, item_type TEXT, item_json TEXT)")
    con_hist.execute("INSERT INTO thread_turns VALUES ('cx-t1', 'turn-1', ?, ?, 'completed')", (int(now) - 10, int(now)))
    con_hist.execute(
        "INSERT INTO thread_items VALUES ('cx-t1', 'turn-1', 1, 'userMessage', ?)",
        (json.dumps({"content": [{"type": "text", "text": "重构 SQLite WAL 查询"}]}),),
    )
    con_hist.execute(
        "INSERT INTO thread_items VALUES ('cx-t1', 'turn-1', 2, 'fileChange', ?)",
        (json.dumps({"changes": [{"path": "state_store.py"}]}),),
    )
    con_hist.execute(
        "INSERT INTO thread_items VALUES ('cx-t1', 'turn-1', 3, 'agentMessage', ?)",
        (json.dumps({"text": "已添加 BM25 检索与回退策略"}),),
    )
    con_hist.commit()
    con_hist.close()
    evs_cx = CodexCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_cx) == 1
    assert "edit(state_store.py)" in evs_cx[0].tool_actions

    # 5. Antigravity (agy)
    agy_dir = home / ".gemini" / "antigravity-cli"
    tlog = agy_dir / "brain" / "cid-1" / ".system_generated" / "logs" / "transcript.jsonl"
    tlog.parent.mkdir(parents=True)
    con_ag = sqlite3.connect(agy_dir / "conversation_summaries.db")
    con_ag.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT)")
    con_ag.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", ("cid-1", "Antigravity 测试", json.dumps([str(tmp_path / "repo-ag")])))
    con_ag.commit()
    con_ag.close()
    tlog.write_text(
        "\n".join(
            [
                json.dumps({"type": "GENERIC", "content": "noise", "step_index": 0}),
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "设计多源采集方案", "step_index": 1, "created_at": iso_now}),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "完成 7 家适配器接入",
                        "tool_calls": [{"name": "write_file", "args": {"Path": "collector.py"}}],
                        "step_index": 2,
                        "created_at": iso_now,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    evs_ag = AgyCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_ag) == 1
    assert evs_ag[0].project_name == "repo-ag"
    assert any("write_file" in a for a in evs_ag[0].tool_actions)

    # 6. MiniMax Code (mcode v2 + runtime-state)
    mm_sqlite = home / ".minimax" / "v2" / "sqlite"
    mm_sqlite.mkdir(parents=True)
    con_mm = sqlite3.connect(mm_sqlite / "runtime-state.sqlite")
    con_mm.execute("CREATE TABLE local_runtime_sessions (session_id TEXT, title TEXT, project_workspace_dir TEXT, workspace_dir TEXT, updated_at_ms INTEGER)")
    con_mm.execute("INSERT INTO local_runtime_sessions VALUES ('mm-s1', 'MiniMax 验证', ?, ?, ?)", (str(tmp_path / "repo-mm"), str(tmp_path / "repo-mm"), int(now * 1000)))
    con_mm.commit()
    con_mm.close()
    mm_sess = home / ".minimax" / "v2" / "sessions" / "2026" / "12" / "11" / "s1"
    mm_sess.mkdir(parents=True)
    (mm_sess / "manifest.json").write_text(json.dumps({"sessionId": "mm-s1", "updatedAtMs": int(now * 1000)}), encoding="utf-8")
    (mm_sess / "messages.jsonl").write_text(
        json.dumps({"turn_id": "mt1", "message": {"role": "user", "timestamp": int(now * 1000), "content": [{"type": "text", "text": "清理 MCP 连接配置"}]}})
        + "\n"
        + json.dumps({"turn_id": "mt1", "message": {"role": "assistant", "timestamp": int(now * 1000), "content": [{"type": "text", "text": "已完成只读校验"}]}})
        + "\n",
        encoding="utf-8",
    )
    evs_mm = McodeCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_mm) == 1
    assert evs_mm[0].project_name == "repo-mm"

    # 7. OMP (including skipping internal sentinel turn!)
    omp_sess = home / ".omp" / "agent" / "sessions" / "demo"
    omp_sess.mkdir(parents=True)
    (omp_sess / "o1.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "session", "id": "omp-1", "cwd": str(tmp_path / "repo-omp")}),
                json.dumps({"type": "title", "title": "OMP 摘要引擎"}),
                json.dumps({"type": "message", "id": "om1", "timestamp": iso_now, "message": {"role": "user", "content": [{"type": "text", "text": "验证 deepseek flash 速度"}]}}),
                json.dumps({"type": "message", "id": "om2", "timestamp": iso_now, "message": {"role": "assistant", "content": [{"type": "text", "text": "端到端 1.2s 返回"}]}}),
                json.dumps({"type": "message", "id": "om3", "timestamp": iso_now, "message": {"role": "user", "content": [{"type": "text", "text": f"{INTERNAL_SENTINEL}\ninternal summary run"}]}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    evs_omp = OmpCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_omp) == 1
    assert "OMP 摘要引擎" in evs_omp[0].title

    # 8. ZCode (db.sqlite, filter model-only & synthetic)
    zc_dir = home / ".zcode" / "cli" / "db"
    zc_dir.mkdir(parents=True, exist_ok=True)
    con_zc = sqlite3.connect(zc_dir / "db.sqlite")
    con_zc.execute("CREATE TABLE session (id TEXT, title TEXT, directory TEXT, path TEXT, time_deleted INTEGER)")
    con_zc.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT, sequence INTEGER)")
    con_zc.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, sequence INTEGER, data TEXT)")
    con_zc.execute("INSERT INTO session VALUES ('zs1', 'ZCode 会话', ?, ?, NULL)", (str(tmp_path / "repo-zc"), str(tmp_path / "repo-zc")))
    con_zc.execute("INSERT INTO message VALUES ('zm0', 'zs1', ?, ?, 1)", (int(now * 1000) - 5000, json.dumps({"role": "user", "metadata": {"visibility": "model-only"}})))
    con_zc.execute("INSERT INTO part VALUES ('zp0', 'zm0', 'zs1', 1, ?)", (json.dumps({"type": "text", "text": "System runtime prompt", "synthetic": True}),))
    con_zc.execute("INSERT INTO message VALUES ('zm1', 'zs1', ?, ?, 2)", (int(now * 1000), json.dumps({"role": "user"})))
    con_zc.execute("INSERT INTO part VALUES ('zp1', 'zm1', 'zs1', 1, ?)", (json.dumps({"type": "text", "text": "给前端增加状态栏"}),))
    con_zc.execute("INSERT INTO message VALUES ('zm2', 'zs1', ?, ?, 3)", (int(now * 1000) + 1000, json.dumps({"role": "assistant"})))
    con_zc.execute("INSERT INTO part VALUES ('zp2', 'zm2', 'zs1', 1, ?)", (json.dumps({"type": "text", "text": "已完成 StatusBar 组件"}),))
    con_zc.commit()
    con_zc.close()
    evs_zc = ZcodeCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_zc) == 1
    assert "前端增加状态栏" in evs_zc[0].summary
    assert "System runtime prompt" not in evs_zc[0].summary

    # Verify incremental watermarks skip already processed JSONL data on second pass
    assert ClaudeCodeCollector(home=home).collect(store, since_ts=now - 3600) == []
    assert WorkBuddyCollector(home=home).collect(store, since_ts=now - 3600) == []
    assert OmpCollector(home=home).collect(store, since_ts=now - 3600) == []


def test_git_quick_note_file_watch_and_mcp_collectors(tmp_path: Path) -> None:
    store = CollectorStateStore(tmp_path / "store")
    repo = tmp_path / "proj-git"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev User"], check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: add collector core"], check=True, capture_output=True)
    # Create an unstaged modification on README.md (git status line starts with " M README.md")
    (repo / "README.md").write_text("# Demo modified\n", encoding="utf-8")

    git_evs = GitCollector(workspaces=[str(repo)], lookback_days=2).collect(store)
    assert any(e.source_type == "git_commit" and "feat: add collector core" in e.title for e in git_evs)
    wip = [e for e in git_evs if e.source_type == "git_status"]
    assert len(wip) == 1
    assert "README.md" in wip[0].summary  # must NOT slice off leading 'R'!

    # Quick note
    ev_note = append_quick_note(store, "和 PM 对齐周三发版节奏", project_name="发布规划")
    assert ev_note.source_agent == "quick_note"
    assert QuickNoteCollector().collect(store) == []  # watermark already advanced when appended

    # Local file watch
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "设计方案.md").write_text("# Spec\n", encoding="utf-8")
    (docs / ".env.secret").write_text("SECRET=123\n", encoding="utf-8")
    fw_evs = LocalFileWatchCollector(doc_dirs=[str(docs)]).collect(store)
    assert len(fw_evs) == 1
    assert "设计方案.md" in fw_evs[0].title

    # External MCP collector (mocked runner returning SharePoint + meeting JSON)
    mcp_evs = McpCatalogCollector(
        mcp_names=["catalog-mcp"],
        run_mcp_prompt_fn=lambda prompt, mcps: json.dumps(
            [{"project": "订单重构", "kind": "meeting", "title": "架构评审会", "summary": "确认本周完成联调"}]
        ),
    ).collect(store)
    assert len(mcp_evs) == 1
    assert mcp_evs[0].source_type == "mcp_catalog"


def test_cli_runner_summarizer_and_scope_isolation(tmp_path: Path) -> None:
    runner = LocalCLIRunner(cli_tool="omp", model="dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017", runtime_dir=tmp_path)
    argv, stdin_b = runner.build_invocation("测试总结")
    assert argv == [
        "omp",
        "-p",
        "--no-session",
        "--no-tools",
        "--no-extensions",
        "--no-skills",
        "--no-rules",
        "--no-context-files",
        "--model",
        "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017",
    ]
    assert stdin_b is not None and INTERNAL_SENTINEL in stdin_b.decode("utf-8")

    argv_mcp, _ = runner.build_invocation("查会议", mcp_names=["catalog-mcp"])
    assert "--only-mcp" in argv_mcp and "catalog-mcp" in argv_mcp

    store = CollectorStateStore(tmp_path / "mem")
    today = _today_str()
    now = time.time()
    store.upsert_events(
        [
            ActivityEvent(
                event_id="e-pub-1",
                source_type="agent_session",
                source_agent="omp",
                session_id="s1",
                project_name="AgentHub",
                workspace_path=r"C:\ws\agent-hub",
                occurred_at=now,
                occurred_date=today,
                title="完成 Collector 多源适配",
                summary="接入 7 家本地 Agent 与 FTS5 存储",
                visibility="public",
            ),
            ActivityEvent(
                event_id="e-priv-1",
                source_type="agent_session",
                source_agent="agy",
                session_id="s2",
                project_name="个人理财",
                workspace_path=r"C:\personal\.env",
                occurred_at=now,
                occurred_date=today,
                title="查询年终绩效与薪资明细",
                summary=f"仅个人可见：年终奖税前估算与密码 {'sk-' + '1234567890abcdefghijkl'}",
                visibility="private",
            ),
        ]
    )

    cfg = CollectorConfig(data_dir=str(tmp_path / "mem"), owner_name="王翔", public_sandbox_dir=str(tmp_path / "public_sandbox"))

    class _FakeRunner(LocalCLIRunner):
        def __init__(self) -> None:
            self.prompts: List[str] = []

        def run_prompt(self, prompt: str, mcp_names: Optional[List[str]] = None) -> str:
            self.prompts.append(prompt)
            if "严格输出单个 JSON 对象" in prompt:
                return json.dumps(
                    {
                        "public_markdown": "### AgentHub\n- 完成 7 家本地 Agent 采集器接入与增量测试。",
                        "private_markdown": "### 个人事项\n- 查看年终绩效评估。",
                        "project_cards": [
                            {
                                "project_name": "AgentHub",
                                "status": "active",
                                "progress_summary": "完成多源收集器开发与单测",
                                "latest_decisions": "默认使用 omp + DeepSeek V4.1 Flash",
                                "blockers": "无",
                                "recent_artifacts": "daemon/collector/*",
                                "visibility": "public",
                            },
                            {
                                "project_name": "个人理财",
                                "status": "active",
                                "progress_summary": "整理私人账目",
                                "latest_decisions": "",
                                "blockers": "",
                                "recent_artifacts": "",
                                "visibility": "private",
                            },
                        ],
                    },
                    ensure_ascii=False,
                )
            return "回答：" + prompt.split("问题：", 1)[-1].strip()

    fake_runner = _FakeRunner()
    summarizer = CollectorSummarizer(store, cfg, runner=fake_runner)
    digest = summarizer.summarize_date(target_date=today, use_llm=True)
    assert "7 家本地 Agent" in digest.public_markdown
    assert "年终绩效" in digest.private_markdown
    assert (store.daily_dir / f"{today}.md").is_file()
    assert (store.projects_dir / "AgentHub.md").is_file()

    # Colleague Q&A must NEVER see L0/L1/L2 or private memory before owner confirmation
    ans_col = summarizer.answer_question("我最近绩效和 AgentHub 做了什么？", scope="colleague", use_llm=False)
    assert "AgentHub" not in ans_col
    assert "年终绩效" not in ans_col
    assert "个人理财" not in ans_col
    assert "尚无本人确认发布的公开资料" in ans_col

    # Drafts stay invisible to colleagues; only owner-confirmed published content is readable
    sandbox = PublicSandboxManager(cfg.public_sandbox_dir)
    sandbox.create_draft_from_markdown(
        "2026-12-28.md", "### AgentHub\n- 完成 7 家本地 Agent 采集器接入与增量测试。"
    )
    sandbox.create_draft_from_markdown("secret-draft.md", "DRAFT_ONLY 未确认内容")
    ans_col_draft = summarizer.answer_question("我最近绩效和 AgentHub 做了什么？", scope="colleague", use_llm=False)
    assert "尚无本人确认发布的公开资料" in ans_col_draft
    assert "DRAFT_ONLY" not in ans_col_draft

    sandbox.publish("2026-12-28.md")
    ans_col = summarizer.answer_question("我最近绩效和 AgentHub 做了什么？", scope="colleague", use_llm=False)
    assert "AgentHub" in ans_col
    assert "7 家本地 Agent" in ans_col
    assert "DRAFT_ONLY" not in ans_col
    assert "年终绩效" not in ans_col
    assert "个人理财" not in ans_col

    # Owner Q&A sees both
    ans_own = summarizer.answer_question("我最近绩效和 AgentHub 做了什么？", scope="owner", use_llm=False)
    assert "AgentHub" in ans_own
    assert "个人理财" in ans_own

    # Deterministic offline fallback when runner raises
    class _BrokenRunner(LocalCLIRunner):
        def run_prompt(self, prompt: str, mcp_names: Optional[List[str]] = None) -> str:
            raise RuntimeError("offline")

    offline_digest = CollectorSummarizer(store, cfg, runner=_BrokenRunner()).summarize_date(target_date=today, use_llm=True)
    assert "AgentHub" in offline_digest.public_markdown


def test_agenthub_work_ledger_and_cli_adapter_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    col_dir = tmp_path / "collector_data"
    sandbox_dir = tmp_path / ".agenthub" / "public_sandbox"
    store = CollectorStateStore(col_dir)
    today = _today_str()
    now = time.time()
    store.upsert_events(
        [
            ActivityEvent(
                event_id="ev-hub-pub",
                source_type="git_commit",
                source_agent="git",
                session_id="abc",
                project_name="OrderService",
                workspace_path=r"C:\ws\order",
                occurred_at=now,
                occurred_date=today,
                title="修复超时重试",
                summary=f"完成网关重试退避逻辑 {'sk-' + 'secretsecretsecret123456'}",
                visibility="public",
            ),
            ActivityEvent(
                event_id="ev-hub-priv",
                source_type="quick_note",
                source_agent="quick_note",
                session_id="priv1",
                project_name="私人面试",
                workspace_path="",
                occurred_at=now,
                occurred_date=today,
                title="私人面经复盘",
                summary="私人跳槽准备细节",
                visibility="private",
            ),
        ]
    )

    # Before owner confirmation, colleague scope reads NOTHING from collector_dir/ledger_dir
    colleague_ctx = load_recent_ledger_context(
        ledger_dir=None,
        lookback_days=2,
        max_chars=4000,
        scope="colleague",
        query="OrderService",
        collector_dir=str(col_dir),
        public_sandbox_dir=str(sandbox_dir),
    )
    assert colleague_ctx == ""

    sandbox = PublicSandboxManager(sandbox_dir)
    sandbox.create_draft_from_markdown(
        "order-progress.md",
        "### OrderService\n- 完成网关重试退避逻辑，修复超时重试。",
    )
    sandbox.create_draft_from_markdown("draft-secret.md", "DRAFT_ONLY_SHOULD_NOT_LEAK")
    # Draft still not visible until explicit owner confirmation
    assert (
        load_recent_ledger_context(
            ledger_dir=None,
            lookback_days=2,
            max_chars=4000,
            scope="colleague",
            query="OrderService",
            collector_dir=str(col_dir),
            public_sandbox_dir=str(sandbox_dir),
        )
        == ""
    )

    sandbox.publish("order-progress.md")
    colleague_ctx = load_recent_ledger_context(
        ledger_dir=None,
        lookback_days=2,
        max_chars=4000,
        scope="colleague",
        query="OrderService",
        collector_dir=str(col_dir),
        public_sandbox_dir=str(sandbox_dir),
    )
    assert "OrderService" in colleague_ctx
    assert ("sk-" + "secretsecretsecret") not in colleague_ctx
    assert "私人面经复盘" not in colleague_ctx
    assert "DRAFT_ONLY_SHOULD_NOT_LEAK" not in colleague_ctx

    # Unknown scope fails closed to colleague/public sandbox (never reads private store)
    fail_closed_ctx = load_recent_ledger_context(
        ledger_dir=None,
        lookback_days=2,
        max_chars=4000,
        scope="something-unknown",
        query="私人",
        collector_dir=str(col_dir),
        public_sandbox_dir=str(sandbox_dir),
    )
    assert "私人面经复盘" not in fail_closed_ctx
    assert "OrderService" in fail_closed_ctx

    owner_ctx = load_recent_ledger_context(
        ledger_dir=None,
        lookback_days=2,
        max_chars=4000,
        scope="owner",
        query="私人",
        collector_dir=str(col_dir),
    )
    assert "私人面经复盘" in owner_ctx

    # Test CLIAdapter --model injection + collector context per caller permission tier
    recorded: List[Dict[str, Any]] = []
    adapter = CLIAdapter(
        cmd_template='omp -p --yolo "{prompt}"',
        tool_label="omp",
        session_store=RoomSessionStore(str(tmp_path / "sess.json")),
        cli_model="dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017",
        collector_cfg={"enabled": True, "data_dir": str(col_dir), "lookback_days": 2},
        public_sandbox_dir=str(sandbox_dir),
        colleague_mode="readonly_sandbox",
    )
    monkeypatch.setattr("shutil.which", lambda exe, path=None: f"/usr/bin/{exe}")

    async def fake_exec(
        resolved_exe,
        extra_args,
        stdin_bytes,
        env,
        cwd_override=None,
        progress_cb=None,
        forward_stderr=True,
        argv_wrapper=None,
    ):
        del resolved_exe, env, cwd_override, progress_cb, forward_stderr
        recorded.append(
            {
                "args": list(extra_args),
                "stdin": stdin_bytes.decode("utf-8") if stdin_bytes else "",
                "argv_wrapper": argv_wrapper,
            }
        )
        return 0, "ok", ""

    monkeypatch.setattr(adapter, "_exec_subprocess", fake_exec)

    async def run() -> None:
        room = {"id": "general", "name": "群"}
        agent_info = {"id": "a1", "handle": "me_bot", "display_name": "我的分身", "owner_id": "u-owner"}
        msg = {
            "id": 1,
            "seq": 1,
            "sender_id": "u-alice",
            "sender_name": "Alice",
            "sender_handle": "alice",
            "sender_kind": "human",
            "content": "OrderService 进展如何",
        }
        caller_col = {
            "sender_id": "u-alice",
            "sender_name": "Alice",
            "sender_kind": "human",
            "is_owner": False,
            "owner_id": "u-owner",
        }
        reply = await adapter.generate_reply(agent_info, room, msg, [msg], caller=caller_col)
        assert reply == "ok"

    asyncio.run(run())
    args = recorded[0]["args"]
    stdin_prompt = recorded[0]["stdin"]
    assert "--model" in args and "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017" in args
    assert "--no-tools" in args
    assert "--yolo" not in args
    assert recorded[0]["argv_wrapper"] is not None
    assert "完成网关重试退避逻辑" in stdin_prompt
    assert "OrderService" in stdin_prompt
    assert "私人面经复盘" not in stdin_prompt
    assert "DRAFT_ONLY_SHOULD_NOT_LEAK" not in stdin_prompt

    # Test YAML config save/load + parse_args_with_config collector section
    cfg_yaml = tmp_path / "collector.yaml"
    c = CollectorConfig(data_dir=str(col_dir), workspaces=[str(tmp_path)])
    save_collector_config(c, cfg_yaml)
    assert load_collector_config(cfg_yaml).cli_tool == "omp"

    agent_yaml = tmp_path / "agent.yaml"
    agent_yaml.write_text(
        f"""
token: "agt_tok"
adapter: "cli"
cli_tool: "omp"
cli_model: "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017"
collector:
  enabled: true
  data_dir: "{col_dir.as_posix()}"
""",
        encoding="utf-8",
    )
    ns = parse_args_with_config(["--config", str(agent_yaml)])
    assert ns.cli_model == "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017"
    assert ns.collector_cfg["enabled"] is True


def test_copilot_opencode_collectors_and_cli_runner(tmp_path: Path) -> None:
    home = tmp_path / "home"
    store = CollectorStateStore(tmp_path / "store")
    now = _today_ts()
    iso_now = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).isoformat()

    # Worktree/workdir project name normalization
    assert derive_project_name(str(tmp_path / "cat-56-af0d8e296e2d" / "workdir")) == "CAT-56"
    assert derive_project_name(str(tmp_path / "rabb-28-df99946d329f" / "workdir")) == "RABB-28"
    assert derive_project_name(str(tmp_path / "custom-repo" / "worktree")) == "custom-repo"

    # 1. GitHub Copilot CLI (~/.copilot/session-store.db)
    cp_dir = home / ".copilot"
    cp_dir.mkdir(parents=True)
    cp_db = cp_dir / "session-store.db"
    con_cp = sqlite3.connect(cp_db)
    con_cp.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, host_type TEXT, branch TEXT, summary TEXT, created_at TEXT, updated_at TEXT)"
    )
    con_cp.execute(
        "CREATE TABLE turns (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, turn_index INTEGER, user_message TEXT, assistant_response TEXT, timestamp TEXT)"
    )
    con_cp.execute(
        "CREATE TABLE session_files (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, file_path TEXT, tool_name TEXT, turn_index INTEGER, first_seen_at TEXT)"
    )
    con_cp.execute(
        "INSERT INTO sessions VALUES ('cp-s1', ?, 'org/agent-hub', 'github', 'main', 'hello', ?, ?)",
        (str(tmp_path / "agent-hub"), iso_now, iso_now),
    )
    con_cp.execute(
        "INSERT INTO turns (id, session_id, turn_index, user_message, assistant_response, timestamp) VALUES (1, 'cp-s1', 0, '重构 collector 注册逻辑', NULL, ?)",
        (iso_now,),
    )
    con_cp.execute(
        "INSERT INTO session_files (id, session_id, file_path, tool_name, turn_index, first_seen_at) VALUES (1, 'cp-s1', 'daemon/collector/scanner.py', 'edit', 0, ?)",
        (iso_now,),
    )
    con_cp.commit()
    con_cp.close()

    evs_cp1 = CopilotCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_cp1) == 1
    assert evs_cp1[0].project_name == "agent-hub"
    assert "重构 collector 注册逻辑" in evs_cp1[0].title  # unhelpful summary 'hello' ignored
    assert "edit(scanner.py)" in evs_cp1[0].tool_actions

    # Update delayed assistant_response on same turn id -> 15-row overlap picks it up & merges idempotently
    con_cp = sqlite3.connect(cp_db)
    con_cp.execute("UPDATE turns SET assistant_response = '已完成 Copilot 与 OpenCode 适配器注册' WHERE id = 1")
    con_cp.commit()
    con_cp.close()

    evs_cp2 = CopilotCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_cp2) == 1
    assert evs_cp2[0].event_id == evs_cp1[0].event_id
    assert "已完成 Copilot 与 OpenCode 适配器注册" in evs_cp2[0].summary
    assert store.get_stats()["by_agent"]["copilot"] == 1

    # 2. OpenCode (~/.local/share/opencode/opencode.db)
    oc_dir = home / ".local" / "share" / "opencode"
    oc_dir.mkdir(parents=True)
    oc_db = oc_dir / "opencode.db"
    now_ms = int(now * 1000)
    work_dir = str(tmp_path / "cat-56-af0d8e296e2d" / "workdir")
    con_oc = sqlite3.connect(oc_db)
    con_oc.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, path TEXT, time_created INTEGER, time_updated INTEGER, time_archived INTEGER)"
    )
    con_oc.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    con_oc.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    con_oc.execute(
        "INSERT INTO session VALUES ('oc-s1', NULL, ?, 'New session - 2026-12-11T00:00:00Z', ?, ?, ?, NULL)",
        (work_dir, work_dir, now_ms, now_ms),
    )
    con_oc.execute(
        "INSERT INTO session VALUES ('oc-sub1', 'oc-s1', ?, 'Subagent child', ?, ?, ?, NULL)",
        (work_dir, work_dir, now_ms, now_ms),
    )
    con_oc.execute(
        "INSERT INTO session VALUES ('oc-arch1', NULL, ?, 'Archived session', ?, ?, ?, ?)",
        (work_dir, work_dir, now_ms, now_ms, now_ms),
    )
    # Filtered model-only message + synthetic part
    con_oc.execute(
        "INSERT INTO message VALUES ('m0', 'oc-s1', ?, ?, ?)",
        (now_ms, now_ms, json.dumps({"role": "user", "metadata": {"visibility": "model-only"}})),
    )
    con_oc.execute(
        "INSERT INTO part VALUES ('p0', 'm0', 'oc-s1', ?, ?, ?)",
        (now_ms, now_ms, json.dumps({"type": "text", "text": "Internal system reminder", "synthetic": True})),
    )
    # Real user & assistant turn + tool call part
    con_oc.execute(
        "INSERT INTO message VALUES ('m1', 'oc-s1', ?, ?, ?)",
        (now_ms + 100, now_ms + 100, json.dumps({"role": "user", "path": {"cwd": work_dir}})),
    )
    con_oc.execute(
        "INSERT INTO part VALUES ('p1', 'm1', 'oc-s1', ?, ?, ?)",
        (now_ms + 100, now_ms + 100, json.dumps({"type": "text", "text": "排查 OpenCode 表结构并跑单测"})),
    )
    con_oc.execute(
        "INSERT INTO message VALUES ('m2', 'oc-s1', ?, ?, ?)",
        (now_ms + 200, now_ms + 200, json.dumps({"role": "assistant", "path": {"cwd": work_dir}})),
    )
    con_oc.execute(
        "INSERT INTO part VALUES ('p2', 'm2', 'oc-s1', ?, ?, ?)",
        (now_ms + 200, now_ms + 200, json.dumps({"type": "tool", "tool": "bash", "state": {"input": {"command": "pytest -v"}}})),
    )
    con_oc.execute(
        "INSERT INTO part VALUES ('p3', 'm2', 'oc-s1', ?, ?, ?)",
        (now_ms + 201, now_ms + 201, json.dumps({"type": "text", "text": "已确认无 time_deleted 与 sequence 列"})),
    )
    # Noise messages in subagent & archived sessions (should not be collected)
    con_oc.execute("INSERT INTO message VALUES ('ms', 'oc-sub1', ?, ?, ?)", (now_ms, now_ms, json.dumps({"role": "user"})))
    con_oc.execute("INSERT INTO part VALUES ('ps', 'ms', 'oc-sub1', ?, ?, ?)", (now_ms, now_ms, json.dumps({"type": "text", "text": "Subagent noise"})))
    con_oc.execute("INSERT INTO message VALUES ('ma', 'oc-arch1', ?, ?, ?)", (now_ms, now_ms, json.dumps({"role": "user"})))
    con_oc.execute("INSERT INTO part VALUES ('pa', 'ma', 'oc-arch1', ?, ?, ?)", (now_ms, now_ms, json.dumps({"type": "text", "text": "Archived noise"})))
    con_oc.commit()
    con_oc.close()

    evs_oc = OpenCodeCollector(home=home).collect(store, since_ts=now - 3600)
    assert len(evs_oc) == 1
    assert evs_oc[0].project_name == "CAT-56"
    assert "排查 OpenCode 表结构并跑单测" in evs_oc[0].title
    assert "排查 OpenCode 表结构并跑单测" in evs_oc[0].summary
    assert "bash(pytest -v)" in evs_oc[0].tool_actions
    assert "Internal system reminder" not in evs_oc[0].summary
    assert "Subagent noise" not in evs_oc[0].summary

    # 3. LocalCLIRunner invocations for copilot and opencode
    cp_argv, cp_stdin = LocalCLIRunner(cli_tool="copilot", model="gpt-5", runtime_dir=tmp_path).build_invocation("总结")
    assert cp_argv[:2] == ["copilot", "-s"]
    assert "--model" in cp_argv and "gpt-5" in cp_argv
    assert "-p" in cp_argv and cp_stdin is None

    oc_argv, oc_stdin = LocalCLIRunner(cli_tool="opencode", model="anthropic/claude-sonnet", runtime_dir=tmp_path).build_invocation("总结")
    assert oc_argv[:3] == ["opencode", "run", "--pure"]
    assert "-m" in oc_argv and "anthropic/claude-sonnet" in oc_argv
    assert oc_stdin is None
