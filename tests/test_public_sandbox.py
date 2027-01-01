"""Security tests for default-private collection, public sandbox gating, and colleague isolation."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from daemon.collector import daemon_loop
from daemon.collector.adapters import (
    AGENT_COLLECTOR_CLASSES,
    GitCollector,
    LocalFileWatchCollector,
    McpCatalogCollector,
    append_quick_note,
)
from daemon.collector.adapters.base import turn_to_event
from daemon.collector.config import CollectorConfig, load_collector_config, save_collector_config
from daemon.collector.models import ActivityEvent, DigestReport, RawTurn
from daemon.collector.privacy import (
    classify_initial_visibility,
    hard_redact_text,
    load_user_privacy_rules,
    redact_local_paths,
)
from daemon.collector.state_store import CollectorStateStore
from daemon.collector.summarizer import COLLEAGUE_EMPTY_SANDBOX_ANSWER, CollectorSummarizer
from daemon.public_sandbox import (
    PublicSandboxManager,
    main as sandbox_main,
    read_published_sandbox_context,
)
from daemon.work_ledger import load_recent_ledger_context


def test_no_personal_keywords_in_source_code() -> None:
    """Historical personal project keywords must never appear in shared daemon source."""
    # Construct fragments so the forbidden literals do not themselves enter the test source.
    forbidden = [
        "mini" + "4k",
        "电影" + "更新",
        "定期" + "存款",
        "portfolio" + "-monitor",
        "nas" + "-holdings",
    ]
    daemon_dir = Path(__file__).resolve().parent.parent / "daemon"
    offenders = []
    for path in daemon_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace").lower()
        for token in forbidden:
            if token.lower() in text:
                offenders.append((path.as_posix(), token))
    assert offenders == [], f"Hardcoded personal keywords found: {offenders}"

    rules = load_user_privacy_rules()
    assert isinstance(rules.get("alias_map"), dict)
    assert isinstance(rules.get("denied_path_patterns"), list)
    for token in forbidden:
        assert token.lower() not in json.dumps(rules, ensure_ascii=False).lower()


def test_default_private_l0_and_colleague_zero_l0_access(tmp_path: Path) -> None:
    # Default visibility is private even for ordinary engineering text
    assert (
        classify_initial_visibility(cwd=str(tmp_path / "repo"), user_text="重构 collector 模块")
        == "private"
    )

    # All 10 local agent collectors share turn_to_event -> every produced L0 event is private
    assert len(AGENT_COLLECTOR_CLASSES) == 10
    now = time.time()
    today = datetime.date.today().strftime("%Y-%m-%d")
    for key in AGENT_COLLECTOR_CLASSES:
        turn = RawTurn(
            source_agent=key,
            session_id=f"sess-{key}",
            turn_id="t1",
            timestamp=now,
            timestamp_iso=datetime.datetime.fromtimestamp(now).isoformat(),
            cwd=str(tmp_path / "workspace-demo"),
            project_name="demo",
            session_title="普通开发任务",
            user_text="重构 collector 模块并补充单测",
            assistant_text="已完成改造",
            tool_actions=["edit(collector.py)"],
        )
        ev = turn_to_event(turn)
        assert ev is not None, key
        assert ev.visibility == "private", key

    # Git collector -> git commit + status events default private
    repo = tmp_path / "proj-git"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev User"], check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: demo"], check=True, capture_output=True)
    (repo / "README.md").write_text("# Modified\n", encoding="utf-8")
    git_store = CollectorStateStore(tmp_path / "git_store")
    git_evs = GitCollector(workspaces=[str(repo)], lookback_days=2).collect(git_store)
    assert git_evs
    assert all(e.visibility == "private" for e in git_evs)

    # Quick note, file watch, and MCP catalog events also default private
    note_store = CollectorStateStore(tmp_path / "note_store")
    note_ev = append_quick_note(note_store, "普通随手记内容", project_name="demo")
    assert note_ev.visibility == "private"

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "plan.md").write_text("# Plan\n", encoding="utf-8")
    fw_evs = LocalFileWatchCollector(doc_dirs=[str(docs)]).collect(CollectorStateStore(tmp_path / "docs_store"))
    assert fw_evs and all(e.visibility == "private" for e in fw_evs)

    mcp_evs = McpCatalogCollector(
        mcp_names=["demo-mcp"],
        run_mcp_prompt_fn=lambda _p, _m: json.dumps(
            [{"project": "demo", "kind": "doc", "title": "公开会议纪要", "summary": "确认联调节奏"}]
        ),
    ).collect(CollectorStateStore(tmp_path / "mcp_store"))
    assert mcp_evs and all(e.visibility == "private" for e in mcp_evs)

    # Colleague scope: even explicitly-public L0 rows in memory.db stay inaccessible
    col_dir = tmp_path / "col_data"
    store = CollectorStateStore(col_dir)
    store.upsert_events(
        [
            ActivityEvent(
                event_id="e-pub-1",
                source_type="agent_session",
                source_agent="omp",
                session_id="s1",
                project_name="DemoService",
                workspace_path=str(tmp_path / "repo"),
                occurred_at=now,
                occurred_date=today,
                title="DemoService 进展",
                summary="L0 原始事件内容 SECRET_L0_PAYLOAD",
                visibility="public",
            )
        ]
    )
    cfg = CollectorConfig(
        data_dir=str(col_dir),
        public_sandbox_dir=str(tmp_path / "empty_sandbox"),
    )
    summarizer = CollectorSummarizer(store, cfg)
    bundle, ids = summarizer.build_context_bundle(question="DemoService", scope="colleague")
    assert bundle == "" and ids == []
    answer = summarizer.answer_question("DemoService 进展？", scope="colleague", use_llm=False)
    assert answer == COLLEAGUE_EMPTY_SANDBOX_ANSWER
    assert "SECRET_L0_PAYLOAD" not in answer

    ledger_ctx = load_recent_ledger_context(
        ledger_dir=None,
        scope="colleague",
        query="DemoService",
        collector_dir=str(col_dir),
        public_sandbox_dir=str(tmp_path / "empty_sandbox"),
    )
    assert ledger_ctx == ""


def test_draft_never_visible_until_owner_publishes(tmp_path: Path) -> None:
    sandbox_dir = tmp_path / "public_sandbox"
    mgr = PublicSandboxManager(sandbox_dir)

    assert (sandbox_dir / "policy.md").is_file()
    policy_text = (sandbox_dir / "policy.md").read_text(encoding="utf-8")
    assert "事实层" in policy_text and "判断层" in policy_text and "私域层" in policy_text
    assert mgr.drafts_dir.is_dir() and mgr.published_dir.is_dir()
    if os.name == "posix":
        assert (mgr.drafts_dir.stat().st_mode & 0o777) == 0o700

    draft = mgr.create_draft_from_markdown(
        "2026-12-28.md", "# 日报草稿\n\n- 完成 DemoService 接口联调。\n"
    )
    assert draft.parent == mgr.drafts_dir
    # Auto-curated drafts are strictly invisible to colleagues
    assert read_published_sandbox_context(sandbox_dir) == ""
    manifest = json.loads((sandbox_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1 and manifest["files"] == {}

    published = mgr.publish("2026-12-28.md")
    assert published.parent == mgr.published_dir
    ctx = read_published_sandbox_context(sandbox_dir)
    assert "DemoService 接口联调" in ctx

    manifest = json.loads((sandbox_dir / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["files"]["2026-12-28.md"]
    expected_sha = hashlib.sha256(published.read_bytes()).hexdigest()
    assert entry["sha256"] == expected_sha
    assert entry["source"] == "draft_confirm"
    assert entry["confirmed_at"]

    # Revoke immediately removes colleague visibility
    assert mgr.revoke("2026-12-28.md") is True
    assert read_published_sandbox_context(sandbox_dir) == ""
    manifest = json.loads((sandbox_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "2026-12-28.md" not in manifest["files"]


def test_symlink_and_unverified_file_blocked_in_published(tmp_path: Path) -> None:
    sandbox_dir = tmp_path / "public_sandbox"
    mgr = PublicSandboxManager(sandbox_dir)
    mgr.write_public("overview.md", "公开概览内容 OVERVIEW_OK\n")

    # 1. External private file + symlink escape inside published/
    outside = tmp_path / "outside_secret.env"
    outside.write_text("OUTSIDE_SECRET_TOKEN=topsecret\n", encoding="utf-8")
    link = mgr.published_dir / "escape.md"
    try:
        link.symlink_to(outside)
        has_symlink = True
    except (OSError, NotImplementedError):
        has_symlink = False

    # 2. Untracked file dropped into published/ without manifest registration
    (mgr.published_dir / "rogue.md").write_text("ROGUE_UNREGISTERED\n", encoding="utf-8")

    # 3. Manifest-registered file whose content was tampered with afterwards
    tampered_path = mgr.write_public("tampered.md", "原始已确认 TAMPER_ORIGINAL\n")
    tampered_path.write_text("原始已确认 TAMPER_ORIGINAL\nTAMPER_AFTER\n", encoding="utf-8")

    ctx = read_published_sandbox_context(sandbox_dir)
    assert "OVERVIEW_OK" in ctx
    assert "OUTSIDE_SECRET_TOKEN" not in ctx
    assert "topsecret" not in ctx
    assert "ROGUE_UNREGISTERED" not in ctx
    assert "TAMPER_ORIGINAL" not in ctx
    assert "TAMPER_AFTER" not in ctx
    if has_symlink:
        assert link.is_symlink()

    # max_chars boundary handling
    assert read_published_sandbox_context(sandbox_dir, max_chars=5)
    assert len(read_published_sandbox_context(sandbox_dir, max_chars=10)) <= 10
    assert read_published_sandbox_context(sandbox_dir, max_chars=0) == ""


def test_privacy_yaml_loading_and_hard_redaction(tmp_path: Path) -> None:
    privacy_yaml = tmp_path / "privacy.yaml"
    privacy_yaml.write_text(
        """
private_keywords:
  - "薪资"
  - "绩效"
denied_path_patterns:
  - ".env*"
  - "*secret*"
hard_block_patterns:
  - "内部机密词"
hard_block_paths:
  - "~/.ssh"
alias_map:
  "InternalProjX": "某内部研发项目"
""",
        encoding="utf-8",
    )
    rules = load_user_privacy_rules(privacy_yaml)
    assert rules["alias_map"]["InternalProjX"] == "某内部研发项目"
    assert "内部机密词" in rules["hard_block_patterns"]
    assert "~/.ssh" in rules["hard_block_paths"]

    missing_rules = load_user_privacy_rules(tmp_path / "does_not_exist.yaml")
    assert isinstance(missing_rules["denied_path_patterns"], list)
    assert missing_rules["alias_map"] == {}

    fake_sk = "sk-" + "abcdefghijklmnop123456"
    raw_content = (
        "### InternalProjX\n"
        "- 完成模块联调。\n"
        f"- token: {fake_sk}\n"
        "- 本机路径: /Users/someone/private-workspace/repo/file.py\n"
        "- 另一路径: C:\\Users\\someone\\private-workspace\\file.txt\n"
        "- 涉及内部机密词 的说明\n"
    )
    assert "/Users/someone" not in redact_local_paths(raw_content)
    assert "C:\\Users\\someone" not in redact_local_paths(raw_content)
    cleaned = hard_redact_text(raw_content, rules)
    assert "InternalProjX" not in cleaned
    assert "某内部研发项目" in cleaned
    assert fake_sk not in cleaned
    assert "/Users/someone" not in cleaned
    assert "C:\\Users\\someone" not in cleaned

    sandbox_dir = tmp_path / "public_sandbox"
    mgr = PublicSandboxManager(sandbox_dir, privacy_file=privacy_yaml)

    # Draft generation applies alias replacement, secret redaction, path erasure + warnings
    draft_path = mgr.create_draft_from_markdown("draft-2026-12-28.md", raw_content)
    draft_text = draft_path.read_text(encoding="utf-8")
    assert "InternalProjX" not in draft_text
    assert "某内部研发项目" in draft_text
    assert fake_sk not in draft_text
    assert "/Users/someone" not in draft_text
    assert "C:\\Users\\someone" not in draft_text
    assert "隐私扫描告警" in draft_text
    assert "内部机密词" in draft_text

    # Publishing + direct manual write both hard-redact before hitting published/
    mgr.publish("draft-2026-12-28.md")
    mgr.write_public("manual.md", raw_content, source="manual")
    pub_text = (mgr.published_dir / "manual.md").read_text(encoding="utf-8")
    assert "InternalProjX" not in pub_text
    assert "某内部研发项目" in pub_text
    assert fake_sk not in pub_text
    assert "/Users/someone" not in pub_text
    assert "C:\\Users\\someone" not in pub_text

    ctx = read_published_sandbox_context(sandbox_dir)
    assert "某内部研发项目" in ctx
    assert "InternalProjX" not in ctx
    assert fake_sk not in ctx
    assert "/Users/someone" not in ctx

    # import_external_file defaults to drafts/; only confirm=True publishes
    ext = tmp_path / "external_report.md"
    ext.write_text("# 外部汇报\n\n- ExternalProjX 相关进展 " + fake_sk + "\n", encoding="utf-8")
    imported_draft = mgr.import_external_file(ext, "external.md", confirm=False)
    assert imported_draft.parent == mgr.drafts_dir
    assert not (mgr.published_dir / "external.md").exists()
    imported_pub = mgr.import_external_file(ext, "external.md", confirm=True)
    assert imported_pub.parent == mgr.published_dir
    pub_external = imported_pub.read_text(encoding="utf-8")
    assert fake_sk not in pub_external


def test_public_sandbox_cli_and_curate_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sandbox_dir = tmp_path / "sandbox_cli"
    assert sandbox_main(["--sandbox-dir", str(sandbox_dir), "init"]) == 0
    assert (sandbox_dir / "policy.md").is_file()

    mgr = PublicSandboxManager(sandbox_dir)
    mgr.create_draft_from_markdown("2026-12-28.md", "# 草稿\n\n- CLI 草稿内容\n")

    assert sandbox_main(["--sandbox-dir", str(sandbox_dir), "list"]) == 0
    out = capsys.readouterr().out
    assert "2026-12-28.md" in out

    assert sandbox_main(["--sandbox-dir", str(sandbox_dir), "show-draft", "2026-12-28.md"]) == 0
    assert "CLI 草稿内容" in capsys.readouterr().out

    assert sandbox_main(["--sandbox-dir", str(sandbox_dir), "publish", "2026-12-28.md"]) == 0
    assert "CLI 草稿内容" in read_published_sandbox_context(sandbox_dir)

    assert (
        sandbox_main(
            [
                "--sandbox-dir",
                str(sandbox_dir),
                "write-public",
                "--name",
                "overview.md",
                "--text",
                "手动写入概览 OVERVIEW_TEXT",
            ]
        )
        == 0
    )
    assert "OVERVIEW_TEXT" in read_published_sandbox_context(sandbox_dir)

    assert sandbox_main(["--sandbox-dir", str(sandbox_dir), "revoke", "2026-12-28.md"]) == 0
    assert "CLI 草稿内容" not in read_published_sandbox_context(sandbox_dir)

    # daemon_loop --curate-draft writes drafts/ only, never published/
    data_dir = tmp_path / "collector_data"
    store = CollectorStateStore(data_dir)
    store.upsert_digest(
        DigestReport(
            digest_id="daily:2026-12-29",
            period_type="daily",
            period_key="2026-12-29",
            public_markdown="### DemoService\n- 完成公开接口联调。",
            private_markdown="私有备忘不应进入草稿",
            event_count=2,
            updated_at=time.time(),
        )
    )
    cfg = CollectorConfig(
        data_dir=str(data_dir),
        public_sandbox_dir=str(sandbox_dir),
        privacy_file=str(tmp_path / "missing_privacy.yaml"),
    )
    cfg_path = tmp_path / "collector.yaml"
    save_collector_config(cfg, cfg_path)
    loaded = load_collector_config(cfg_path)
    assert loaded.public_sandbox_dir == str(sandbox_dir)
    assert loaded.privacy_file == str(tmp_path / "missing_privacy.yaml")

    rc = daemon_loop.main(
        ["--config", str(cfg_path), "--curate-draft", "--date", "2026-12-29"]
    )
    assert rc == 0
    draft = sandbox_dir / "drafts" / "2026-12-29.md"
    assert draft.is_file()
    draft_text = draft.read_text(encoding="utf-8")
    assert "DemoService" in draft_text
    assert "私有备忘不应进入草稿" not in draft_text
    assert not (sandbox_dir / "published" / "2026-12-29.md").exists()
    assert "2026-12-29.md" not in json.loads(
        (sandbox_dir / "manifest.json").read_text(encoding="utf-8")
    )["files"]
