"""Collector orchestrator, periodic daemon loop, and CLI entrypoints."""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adapters import (
    AGENT_COLLECTOR_CLASSES,
    GitCollector,
    LocalFileWatchCollector,
    McpCatalogCollector,
    QuickNoteCollector,
    append_quick_note,
)
from .cli_runner import LocalCLIRunner
from .config import (
    CollectorConfig,
    init_collector_config_from_scan,
    load_collector_config,
)
from .models import ActivityEvent, DigestReport
from .scanner import Scanner, print_scan
from .privacy import load_user_privacy_rules
from .state_store import CollectorStateStore
from .summarizer import CollectorSummarizer
from ..public_sandbox import PublicSandboxManager


class CollectorEngine:
    """Runs multi-source incremental collection, periodic summarization, and local Q&A."""

    def __init__(
        self,
        config: Optional[CollectorConfig] = None,
        config_path: Optional[str | Path] = None,
        home: Optional[Path] = None,
    ) -> None:
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.config = config or load_collector_config(self.config_path)
        self.home = home or Path.home()
        self.store = CollectorStateStore(self.config.data_dir)
        self.runner = LocalCLIRunner(
            cli_tool=self.config.cli_tool,
            model=self.config.model,
            cli_cmd=self.config.cli_cmd,
            timeout=self.config.timeout,
            runtime_dir=self.store.runtime_dir,
        )
        self.summarizer = CollectorSummarizer(self.store, self.config, runner=self.runner)

    def collect_once(self, lookback_days: Optional[int] = None) -> Dict[str, Any]:
        days = max(1, int(lookback_days or self.config.lookback_days))
        since_ts = time.time() - days * 86400
        collected: List[ActivityEvent] = []
        counts_by_source: Dict[str, int] = {}

        # 1. Local Agent Session Collectors
        for key in self.config.enabled_agents:
            cls = AGENT_COLLECTOR_CLASSES.get(key)
            if not cls:
                continue
            collector = cls(
                home=self.home,
                denied_patterns=self.config.denied_path_patterns,
                runtime_dir=self.store.runtime_dir,
            )
            try:
                evs = collector.collect(self.store, since_ts=since_ts)
                collected.extend(evs)
                counts_by_source[key] = len(evs)
            except Exception as exc:
                counts_by_source[f"{key}:error"] = 0
                print(f"[Collector] Adapter '{key}' warning: {exc}", file=sys.stderr, flush=True)

        # 2. Git & Worktrees (configured + auto-discovered from active sessions)
        if self.config.git_enabled:
            extra_ws = [ev.workspace_path for ev in collected if ev.workspace_path]
            if self.config.auto_discover_workspaces:
                try:
                    discovered = Scanner(home=self.home, skip_slow_env_probes=True).scan_recent_workspaces(limit=20)
                    extra_ws.extend([w.path for w in discovered if w.is_git])
                except Exception:
                    pass
            git_col = GitCollector(
                workspaces=self.config.workspaces,
                git_author=self.config.git_author,
                lookback_days=max(days, 3),
                home=self.home,
                denied_patterns=self.config.denied_path_patterns,
                runtime_dir=self.store.runtime_dir,
            )
            git_evs = git_col.collect(self.store, since_ts=since_ts, extra_workspaces=extra_ws)
            collected.extend(git_evs)
            counts_by_source["git"] = len(git_evs)

        # 3. Quick Notes
        qn_evs = QuickNoteCollector(
            home=self.home,
            denied_patterns=self.config.denied_path_patterns,
            runtime_dir=self.store.runtime_dir,
        ).collect(self.store, since_ts=since_ts)
        collected.extend(qn_evs)
        if qn_evs:
            counts_by_source["quick_note"] = len(qn_evs)

        # 4. Local Document Watcher (optional)
        if self.config.doc_dirs:
            fw_evs = LocalFileWatchCollector(
                doc_dirs=self.config.doc_dirs,
                home=self.home,
                denied_patterns=self.config.denied_path_patterns,
                runtime_dir=self.store.runtime_dir,
            ).collect(self.store, since_ts=since_ts)
            collected.extend(fw_evs)
            counts_by_source["file_watch"] = len(fw_evs)

        # 5. External MCP Collector (optional, e.g. catalog-mcp)
        if self.config.mcp_enabled and self.config.mcp_servers:
            mcp_col = McpCatalogCollector(
                mcp_names=self.config.mcp_servers,
                run_mcp_prompt_fn=lambda p, mcps: self.runner.run_prompt(p, mcp_names=mcps),
                lookback_hours=days * 24,
                home=self.home,
                denied_patterns=self.config.denied_path_patterns,
                runtime_dir=self.store.runtime_dir,
            )
            mcp_evs = mcp_col.collect(self.store, since_ts=since_ts)
            collected.extend(mcp_evs)
            counts_by_source["mcp_catalog"] = len(mcp_evs)

        return {
            "collected_count": len(collected),
            "by_source": counts_by_source,
            "stats": self.store.get_stats(),
        }

    def collect_and_summarize(
        self,
        lookback_days: Optional[int] = None,
        target_date: Optional[str] = None,
        use_llm: bool = True,
    ) -> Tuple[Dict[str, Any], DigestReport]:
        col_res = self.collect_once(lookback_days=lookback_days)
        digest = self.summarizer.summarize_date(target_date=target_date, use_llm=use_llm)
        return col_res, digest

    def curate_draft_from_digest(
        self,
        digest: DigestReport,
        target_date: Optional[str] = None,
    ) -> Path:
        """Generate an owner-review draft in drafts/ ONLY (never writes published/)."""
        date_str = target_date or digest.period_key
        manager = PublicSandboxManager(
            self.config.public_sandbox_dir,
            privacy_file=self.config.privacy_file,
        )
        rules = load_user_privacy_rules(self.config.privacy_file)
        body = (digest.public_markdown or "").strip()
        content = (
            f"# 公开沙盒待审草稿 - {date_str}\n\n"
            "> 来源：Collector 自动策展（仅写入 drafts/，未经本人确认不会对同事可见）\n\n"
            f"{body}\n"
        )
        return manager.create_draft_from_markdown(
            f"{date_str}.md",
            content,
            privacy_rules=rules,
        )

    def run_daemon(self) -> None:
        collect_sec = max(60, self.config.collect_interval_minutes * 60)
        summarize_sec = max(300, self.config.summarize_interval_minutes * 60)
        last_collect = 0.0
        last_summarize = 0.0
        print(
            f"[CollectorDaemon] Started | engine={self.config.cli_tool} model={self.config.model or 'default'} "
            f"| collect={self.config.collect_interval_minutes}m | summarize={self.config.summarize_interval_minutes}m",
            flush=True,
        )
        try:
            while True:
                now = time.time()
                if now - last_collect >= collect_sec:
                    res = self.collect_once()
                    last_collect = now
                    print(
                        f"[CollectorDaemon] Collected {res['collected_count']} event(s) | {res['by_source']}",
                        flush=True,
                    )
                if now - last_summarize >= summarize_sec:
                    digest = self.summarizer.summarize_date(use_llm=True)
                    last_summarize = now
                    print(
                        f"[CollectorDaemon] Refreshed digest {digest.period_key} ({digest.event_count} events)",
                        flush=True,
                    )
                    try:
                        draft_path = self.curate_draft_from_digest(digest)
                        print(
                            f"[CollectorDaemon] Updated pending draft {draft_path} (drafts only; owner confirmation required)",
                            flush=True,
                        )
                    except Exception as exc:
                        print(f"[CollectorDaemon] Draft curation warning: {exc}", flush=True)
                time.sleep(15)
        except KeyboardInterrupt:
            print("\n[CollectorDaemon] Stopped by user.", flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AgentHub 本地多源工作记忆收集器")
    parser.add_argument("--config", default=None, help="collector.yaml 配置文件路径")
    parser.add_argument("--scan", action="store_true", help="扫描本机已安装 Agent、MCP 与活跃仓库")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出扫描或采集结果")
    parser.add_argument("--init", action="store_true", help="一键连接本机已安装 Agent 并生成默认配置")
    parser.add_argument("--once", action="store_true", help="立即执行一次采集与汇报汇总")
    parser.add_argument("--collect-only", action="store_true", help="仅执行本地零 Token 增量采集，不调用汇总 CLI")
    parser.add_argument("--daemon", action="store_true", help="启动后台定时采集与汇总守护循环")
    parser.add_argument("--ask", default=None, help="基于已收集的工作记忆进行自然语言提问")
    parser.add_argument("--scope", choices=["owner", "colleague"], default="owner", help="问答视角（默认 owner）")
    parser.add_argument("--note", default=None, help="添加一条手动随手记")
    parser.add_argument("--project", default="随手记", help="配合 --note 指定项目名")
    parser.add_argument("--report", choices=["daily", "weekly"], default=None, help="打印当日或本周工作汇报")
    parser.add_argument("--days", type=int, default=None, help="回溯天数")
    parser.add_argument("--cli-tool", default=None, help="覆盖默认汇总/问答 CLI（默认 omp）")
    parser.add_argument("--model", default=None, help="覆盖模型（默认 dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017）")
    parser.add_argument("--curate-draft", action="store_true", help="基于当日汇报生成待本人确认的公开沙盒草稿（仅写入 drafts/）")
    parser.add_argument("--date", default=None, help="配合 --curate-draft 指定日期 YYYY-MM-DD（默认今天）")
    args = parser.parse_args(argv)

    if args.scan:
        snap = Scanner().discover()
        print_scan(snap, as_json=args.json, show_discover=True)
        return 0

    if args.init:
        cfg = init_collector_config_from_scan(
            path=args.config,
            cli_tool=args.cli_tool,
            model=args.model,
        )
        print(f"已自动发现并保存配置:")
        print(f"- 已连接采集源 ({len(cfg.enabled_agents)}): {', '.join(cfg.enabled_agents)}")
        print(f"- 自动关联 Git 仓库 ({len(cfg.workspaces)}): {cfg.workspaces[:5]}")
        print(f"- 默认汇总/问答 CLI: {cfg.cli_tool} (model={cfg.model or 'default'})")
        return 0

    cfg = load_collector_config(args.config)
    if args.cli_tool:
        cfg.cli_tool = args.cli_tool
    if args.model is not None:
        cfg.model = args.model

    engine = CollectorEngine(config=cfg, config_path=args.config)

    if args.note:
        ev = append_quick_note(engine.store, args.note, project_name=args.project)
        print(f"[QuickNote] 已记录到 {ev.project_name}: {ev.summary}")
        return 0

    if args.curate_draft:
        date_str = args.date or datetime.date.today().strftime("%Y-%m-%d")
        digest = engine.store.get_digest("daily", date_str)
        if digest is None:
            digest = engine.summarizer.summarize_date(target_date=date_str, use_llm=False)
        try:
            draft_path = engine.curate_draft_from_digest(digest, target_date=date_str)
        except Exception as exc:
            print(f"生成公开沙盒草稿失败: {exc}", file=sys.stderr)
            return 1
        print(f"已生成公开沙盒待审草稿（仅 drafts/，同事不可见）: {draft_path}")
        print("请审阅后执行本人确认发布命令:")
        print(f"  uv run python -m daemon.public_sandbox show-draft {draft_path.name}")
        print(f"  uv run python -m daemon.public_sandbox publish {draft_path.name}")
        return 0

    if args.ask:
        ans = engine.summarizer.answer_question(
            args.ask,
            scope=args.scope,
            days=args.days or 14,
            use_llm=True,
        )
        print(ans)
        return 0

    if args.report:
        today = datetime.date.today()
        if args.report == "daily":
            d = engine.store.get_digest("daily", today.strftime("%Y-%m-%d"))
        else:
            y, w, _ = today.isocalendar()
            d = engine.store.get_digest("weekly", f"{y}-W{w:02d}")
        if not d:
            print("暂无对应汇报，请先运行 --once 生成。")
            return 1
        print(d.public_markdown or "（无对外汇报内容）")
        if d.private_markdown:
            print("\n--- 个人上下文附录 (Private) ---\n" + d.private_markdown)
        return 0

    if args.collect_only:
        res = engine.collect_once(lookback_days=args.days)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.once:
        res, digest = engine.collect_and_summarize(lookback_days=args.days, use_llm=True)
        if args.json:
            print(json.dumps({"collect": res, "digest": digest.to_dict()}, ensure_ascii=False, indent=2))
        else:
            print(f"[采集完成] 新增/更新事件: {res['collected_count']} | 来源分布: {res['by_source']}")
            print(f"[总库状态] {res['stats']}")
            print(f"\n=== {digest.period_key} 对外工作汇报 (Public) ===\n{digest.public_markdown}")
            if digest.private_markdown:
                print(f"\n=== 个人上下文附录 (Private) ===\n{digest.private_markdown}")
        return 0

    if args.daemon:
        engine.run_daemon()
        return 0

    print(
        "提示：旧版 Tkinter 桌面 GUI 已移除。\n"
        "推荐仅运行单进程守护并通过网页 /console 管理个人工作台：\n"
        "  uv run python -m daemon.agent_daemon --config agent.yaml\n"
        "或直接调用命令行子命令：\n"
        "  --scan / --init / --once / --collect-only / --ask / --note / --report / --curate-draft\n"
    )
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
