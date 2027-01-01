"""Desktop Tkinter Console for AI Agent Scanner, One-Click Collector, Reports, and Local Q&A."""

from __future__ import annotations

import csv
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover
    tk = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]

from .adapters import append_quick_note
from .config import (
    DEFAULT_CLI_MODEL,
    DEFAULT_CLI_TOOL,
    DEFAULT_CONFIG_PATH,
    CollectorConfig,
    load_collector_config,
    save_collector_config,
)
from .daemon_loop import CollectorEngine
from .models import DiscoverySnapshot, ScanResult
from .scanner import Scanner

# Dark flat theme consistent with ai_agent_scanner.py
BG = "#15171c"
PANEL = "#1c1f26"
PANEL2 = "#232731"
BORDER = "#2e3440"
FG = "#e8ebf2"
MUTED = "#98a2b3"
ACCENT = "#5b8cff"
GREEN = "#4ec9a0"
GREY = "#707a8a"
AMBER = "#f0b062"
SELECT = "#2b3a5e"
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
MONO = ("Consolas", 10)

CLI_ENGINE_CHOICES = ["omp", "claude", "codex", "agy", "mcode", "codebuddy", "zcode", "copilot", "opencode"]


class CollectorConsoleApp:
    def __init__(self, root: "tk.Tk", config_path: Optional[str] = None) -> None:
        self.root = root
        self.config_path = Path(config_path).expanduser() if config_path else DEFAULT_CONFIG_PATH
        self.config: CollectorConfig = load_collector_config(self.config_path)
        self.snapshot: Optional[DiscoverySnapshot] = None
        self.results: list[ScanResult] = []
        self.enabled_map: Dict[str, bool] = {k: True for k in self.config.enabled_agents}

        self.msgq: queue.Queue = queue.Queue()
        self.query = tk.StringVar()
        self.only_installed = tk.BooleanVar(value=False)
        self.status_text = tk.StringVar(value="准备就绪")

        # Connection / Summarizer controls
        self.cli_tool_var = tk.StringVar(value=self.config.cli_tool or DEFAULT_CLI_TOOL)
        self.model_var = tk.StringVar(value=self.config.model or DEFAULT_CLI_MODEL)
        self.interval_var = tk.StringVar(value=str(self.config.collect_interval_minutes))
        self.lookback_var = tk.StringVar(value=str(self.config.lookback_days))
        self.mcp_enabled_var = tk.BooleanVar(value=self.config.mcp_enabled)
        self.mcp_servers_var = tk.StringVar(value=", ".join(self.config.mcp_servers))

        # Report & Q&A controls
        self.report_mode_var = tk.StringVar(value="daily_public")
        self.note_text_var = tk.StringVar()
        self.note_proj_var = tk.StringVar(value="随手记")
        self.note_vis_var = tk.StringVar(value="private")
        self.qa_question_var = tk.StringVar()
        self.qa_scope_var = tk.StringVar(value="owner")

        # Public sandbox controls
        self.sandbox_name_var = tk.StringVar(value="overview.md")
        self._sandbox_selection: Optional[tuple[str, str]] = None

        # Background periodic loop state
        self._daemon_stop = threading.Event()
        self._daemon_thread: Optional[threading.Thread] = None

        self._build_style()
        self._build_ui()
        self.root.after(100, self._poll_queue)
        self.start_scan()
        self.refresh_report_view()
        self.refresh_sandbox_list()

    def _build_style(self) -> None:
        self.root.configure(bg=BG)
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=BG, foreground=FG, font=FONT)
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=FG, font=FONT)
        style.configure("Panel.TLabel", background=PANEL, foreground=FG, font=FONT)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=FONT)
        style.configure("Header.TLabel", background=BG, foreground=FG, font=("Microsoft YaHei UI", 14, "bold"))
        style.configure("TButton", background=PANEL2, foreground=FG, borderwidth=0, padding=(11, 6), font=FONT)
        style.map("TButton", background=[("active", SELECT)])
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", borderwidth=0, padding=(12, 6), font=FONT_B)
        style.map("Accent.TButton", background=[("active", "#4a78e0")])
        style.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG, borderwidth=1)
        style.configure("TCombobox", fieldbackground=PANEL2, foreground=FG, background=PANEL2)
        style.configure("TCheckbutton", background=BG, foreground=FG)
        style.map("TCheckbutton", background=[("active", BG)])
        style.configure("TRadiobutton", background=BG, foreground=FG)
        style.map("TRadiobutton", background=[("active", BG)])
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL2, foreground=MUTED, padding=(14, 7), font=FONT_B)
        style.map("TNotebook.Tab", background=[("selected", SELECT)], foreground=[("selected", FG)])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=28, borderwidth=0)
        style.map("Treeview", background=[("selected", SELECT)])
        style.configure("Treeview.Heading", background=PANEL2, foreground=MUTED, font=FONT_B, borderwidth=0, padding=(6, 6))
        style.layout("Treeview.Heading", [("Treeheading.cell", {"sticky": "nswe"})])

    def _build_ui(self) -> None:
        self.root.title("AgentHub Collector — 本地多 Agent 记忆收集与汇报工作台")
        self.root.geometry("1240x780")
        self.root.minsize(960, 620)

        header = ttk.Frame(self.root, padding=(18, 12, 18, 6))
        header.pack(fill="x")
        ttk.Label(header, text="AgentHub Work Collector", style="Header.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="  一键扫描连接本机 Agent · 自动采集沉淀 · 日周报生成 · 本地/团队问答",
            style="Muted.TLabel",
        ).pack(side="left", pady=(4, 0))

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=14, pady=(4, 6))

        self.tab_connect = ttk.Frame(self.nb)
        self.tab_reports = ttk.Frame(self.nb)
        self.tab_qa = ttk.Frame(self.nb)
        self.tab_sandbox = ttk.Frame(self.nb)
        self.nb.add(self.tab_connect, text="  1. 扫描与一键连接  ")
        self.nb.add(self.tab_reports, text="  2. 汇报与项目卡  ")
        self.nb.add(self.tab_qa, text="  3. 本地问答测试  ")
        self.nb.add(self.tab_sandbox, text="  4. 公开沙盒发布  ")

        self._build_connect_tab()
        self._build_reports_tab()
        self._build_qa_tab()
        self._build_sandbox_tab()

        # Bottom status bar
        bar = ttk.Frame(self.root, padding=(18, 4, 18, 10))
        bar.pack(fill="x")
        ttk.Label(bar, textvariable=self.status_text, style="Muted.TLabel").pack(side="left")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=140)
        self.progress.pack(side="right")

    def _build_connect_tab(self) -> None:
        toolbar = ttk.Frame(self.tab_connect, padding=(10, 10, 10, 8))
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="搜索", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        entry = ttk.Entry(toolbar, textvariable=self.query, width=22)
        entry.pack(side="left", padx=(0, 10))
        entry.bind("<KeyRelease>", lambda _e: self.refresh_table())
        ttk.Checkbutton(
            toolbar, text="仅显示已安装", variable=self.only_installed, command=self.refresh_table
        ).pack(side="left", padx=(0, 12))
        ttk.Button(toolbar, text="重新扫描", command=self.start_scan).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="切换勾选采集", command=self.toggle_selected_agent).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="导出 CSV", command=self.export_csv).pack(side="left", padx=(0, 6))

        ttk.Button(
            toolbar, text="一键连接并保存", style="Accent.TButton", command=self.one_click_connect
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            toolbar, text="立即采集并汇报", style="Accent.TButton", command=self.run_collect_now
        ).pack(side="right", padx=(6, 0))
        self.daemon_btn = ttk.Button(toolbar, text="启动定时守护", command=self.toggle_daemon)
        self.daemon_btn.pack(side="right")

        # Table
        table_frame = ttk.Frame(self.tab_connect, padding=(10, 0, 10, 6))
        table_frame.pack(fill="both", expand=True)
        columns = ("collect", "name", "category", "status", "version", "sources", "path", "key")
        self.tree = ttk.Treeview(
            table_frame,
            columns=columns,
            displaycolumns=("collect", "name", "category", "status", "version", "sources", "path"),
            show="headings",
            selectmode="browse",
        )
        headers = {
            "collect": ("采集连接", 86),
            "name": ("名称", 200),
            "category": ("类型", 130),
            "status": ("状态", 82),
            "version": ("版本", 110),
            "sources": ("检测来源", 210),
            "path": ("位置", 320),
        }
        for col, (text, width) in headers.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w", stretch=(col == "path"))

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.tree.tag_configure("on", foreground=GREEN)
        self.tree.tag_configure("off", foreground=GREY)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_detail())
        self.tree.bind("<Double-1>", lambda _e: self.toggle_selected_agent())

        # Runner + Discovery config panel
        cfg_panel = ttk.Frame(self.tab_connect, style="Panel.TFrame", padding=(12, 10))
        cfg_panel.pack(fill="x", padx=10, pady=(0, 6))

        row1 = ttk.Frame(cfg_panel, style="Panel.TFrame")
        row1.pack(fill="x", pady=(0, 6))
        ttk.Label(row1, text="汇总/问答 CLI:", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        cli_cb = ttk.Combobox(row1, textvariable=self.cli_tool_var, values=CLI_ENGINE_CHOICES, width=12, state="readonly")
        cli_cb.pack(side="left", padx=(0, 14))
        cli_cb.bind("<<ComboboxSelected>>", self._on_cli_change)

        ttk.Label(row1, text="模型:", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(row1, textvariable=self.model_var, width=48).pack(side="left", padx=(0, 14))

        ttk.Label(row1, text="采集间隔(分):", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(row1, textvariable=self.interval_var, width=6).pack(side="left", padx=(0, 12))

        ttk.Label(row1, text="回溯(天):", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(row1, textvariable=self.lookback_var, width=5).pack(side="left")

        row2 = ttk.Frame(cfg_panel, style="Panel.TFrame")
        row2.pack(fill="x", pady=(0, 6))
        ttk.Checkbutton(
            row2,
            text="启用已发现的外部 MCP 采集 (如 catalog-mcp)",
            variable=self.mcp_enabled_var,
        ).pack(side="left", padx=(0, 12))
        ttk.Entry(row2, textvariable=self.mcp_servers_var, width=42).pack(side="left", padx=(0, 12))
        ttk.Button(row2, text="打开配置目录", command=self.open_selected_path).pack(side="right")

        self.detail_text = tk.Text(
            cfg_panel, height=6, bg=PANEL, fg=FG, insertbackground=FG, font=MONO, relief="flat", wrap="word", highlightthickness=0
        )
        self.detail_text.pack(fill="x")
        self.detail_text.configure(state="disabled")

    def _build_reports_tab(self) -> None:
        # Quick note bar
        qbar = ttk.Frame(self.tab_reports, padding=(10, 10, 10, 6))
        qbar.pack(fill="x")
        ttk.Label(qbar, text="随手记:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(qbar, textvariable=self.note_text_var, width=48).pack(side="left", padx=(0, 8))
        ttk.Label(qbar, text="项目:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(qbar, textvariable=self.note_proj_var, width=16).pack(side="left", padx=(0, 8))
        ttk.Combobox(
            qbar, textvariable=self.note_vis_var, values=["private", "public"], width=8, state="readonly"
        ).pack(side="left", padx=(0, 8))
        ttk.Button(qbar, text="记入账本", style="Accent.TButton", command=self.add_quick_note).pack(side="left")

        # Mode switch bar
        mbar = ttk.Frame(self.tab_reports, padding=(10, 4, 10, 6))
        mbar.pack(fill="x")
        for val, lbl in [
            ("daily_public", "今日对外汇报 (Public)"),
            ("daily_private", "个人备忘附录 (Private)"),
            ("weekly", "本周工作汇总"),
            ("projects", "L2 项目状态卡"),
        ]:
            ttk.Radiobutton(
                mbar, text=lbl, value=val, variable=self.report_mode_var, command=self.refresh_report_view
            ).pack(side="left", padx=(0, 14))
        ttk.Button(mbar, text="一键复制内容", command=self.copy_report_text).pack(side="right", padx=(6, 0))
        ttk.Button(mbar, text="打开数据目录", command=self.open_collector_dir).pack(side="right", padx=(6, 0))
        ttk.Button(mbar, text="刷新", command=self.refresh_report_view).pack(side="right")

        self.report_text = tk.Text(
            self.tab_reports, bg=PANEL, fg=FG, insertbackground=FG, font=FONT, relief="flat", wrap="word", padx=14, pady=12
        )
        self.report_text.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def _build_qa_tab(self) -> None:
        bar = ttk.Frame(self.tab_qa, padding=(10, 10, 10, 8))
        bar.pack(fill="x")
        ttk.Label(bar, text="提问:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        qentry = ttk.Entry(bar, textvariable=self.qa_question_var, width=54)
        qentry.pack(side="left", padx=(0, 10))
        qentry.bind("<Return>", lambda _e: self.ask_question_async())

        ttk.Radiobutton(bar, text="本人视角 (全部)", value="owner", variable=self.qa_scope_var).pack(
            side="left", padx=(0, 8)
        )
        ttk.Radiobutton(bar, text="同事视角 (仅公开沙盒)", value="colleague", variable=self.qa_scope_var).pack(
            side="left", padx=(0, 12)
        )
        ttk.Button(bar, text="发送提问", style="Accent.TButton", command=self.ask_question_async).pack(side="left")

        self.qa_output = tk.Text(
            self.tab_qa, bg=PANEL, fg=FG, insertbackground=FG, font=FONT, relief="flat", wrap="word", padx=14, pady=12
        )
        self.qa_output.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.qa_output.insert(
            "1.0",
            "提示：先在「扫描与一键连接」点击「立即采集并汇报」，然后可以在这里输入问题测试：\n"
            "  • 今天我主要处理了哪些事情？\n"
            "  • agent-hub 目前进展和最新结论是什么？\n"
            "  • 切换到「同事视角」可模拟 AgentHub 群聊里同事 @你的Bot 时的隔离回复效果。\n",
        )

    def _build_sandbox_tab(self) -> None:
        bar = ttk.Frame(self.tab_sandbox, padding=(10, 10, 10, 8))
        bar.pack(fill="x")
        ttk.Label(bar, text="公开文档名:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(bar, textvariable=self.sandbox_name_var, width=28).pack(side="left", padx=(0, 10))
        ttk.Button(
            bar,
            text="脱敏检查并确认发布到公开沙盒",
            style="Accent.TButton",
            command=self.publish_sandbox_document,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            bar, text="撤下此公开文档", command=self.revoke_sandbox_document
        ).pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="刷新列表", command=self.refresh_sandbox_list).pack(side="left")

        body = ttk.Frame(self.tab_sandbox, padding=(10, 0, 10, 10))
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)
        left.pack(side="left", fill="y", padx=(0, 10))
        self.sandbox_tree = ttk.Treeview(
            left,
            columns=("kind", "name"),
            show="headings",
            selectmode="browse",
            height=24,
        )
        self.sandbox_tree.heading("kind", text="类别")
        self.sandbox_tree.heading("name", text="名称")
        self.sandbox_tree.column("kind", width=120, anchor="w")
        self.sandbox_tree.column("name", width=210, anchor="w")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.sandbox_tree.yview)
        self.sandbox_tree.configure(yscrollcommand=sb.set)
        self.sandbox_tree.pack(side="left", fill="y")
        sb.pack(side="left", fill="y")
        self.sandbox_tree.bind("<<TreeviewSelect>>", lambda _e: self.on_sandbox_select())

        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)
        ttk.Label(
            right,
            text="Markdown 编辑器（选中左侧草稿/公开文档/规则，或直接粘贴周报与项目 FAQ 后点击发布）",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        self.sandbox_editor = tk.Text(
            right,
            bg=PANEL,
            fg=FG,
            insertbackground=FG,
            font=FONT,
            relief="flat",
            wrap="word",
            padx=10,
            pady=10,
        )
        self.sandbox_editor.pack(fill="both", expand=True)

    def _sandbox_manager(self):
        from ..public_sandbox import PublicSandboxManager

        return PublicSandboxManager(
            self.config.public_sandbox_dir,
            privacy_file=self.config.privacy_file,
        )

    def refresh_sandbox_list(self) -> None:
        if not hasattr(self, "sandbox_tree"):
            return
        self.sandbox_tree.delete(*self.sandbox_tree.get_children())
        try:
            mgr = self._sandbox_manager()
        except Exception as exc:
            self.status_text.set(f"公开沙盒初始化失败: {exc}")
            return
        for name in mgr.list_drafts():
            self.sandbox_tree.insert("", "end", iid=f"draft:{name}", values=("待确认草稿", name))
        for name in mgr.list_published():
            self.sandbox_tree.insert("", "end", iid=f"published:{name}", values=("已公开内容", name))
        self.sandbox_tree.insert("", "end", iid="policy:policy.md", values=("策展规则", "policy.md"))

    def on_sandbox_select(self) -> None:
        sel = self.sandbox_tree.selection()
        if not sel:
            return
        iid = sel[0]
        try:
            kind, name = iid.split(":", 1)
        except ValueError:
            return
        self._sandbox_selection = (kind, name)
        mgr = self._sandbox_manager()
        content = ""
        try:
            if kind == "draft":
                content = mgr.read_draft(name)
            elif kind == "published":
                p = mgr.published_dir / name
                if p.is_file():
                    content = p.read_text(encoding="utf-8", errors="replace")
            else:
                if mgr.policy_path.is_file():
                    content = mgr.policy_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            self.status_text.set(f"读取公开沙盒失败: {exc}")
            return
        self.sandbox_name_var.set(name)
        self.sandbox_editor.delete("1.0", "end")
        self.sandbox_editor.insert("1.0", content)

    def publish_sandbox_document(self) -> None:
        name = self.sandbox_name_var.get().strip() or "overview.md"
        content = self.sandbox_editor.get("1.0", "end").rstrip() + "\n"
        mgr = self._sandbox_manager()
        sel = self._sandbox_selection
        source = "draft_confirm" if sel and sel[0] == "draft" else "manual"
        try:
            _clean, warnings = mgr.sanitize_public_text(content)
            target = mgr.write_public(name, content, source=source)
        except Exception as exc:
            messagebox.showerror("发布失败", str(exc), parent=self.root)
            return
        self.refresh_sandbox_list()
        self.status_text.set(f"已确认发布到公开沙盒: {target}")
        note = "\n".join(f"- {w}" for w in warnings) if warnings else "未发现硬规则风险提示。"
        messagebox.showinfo(
            "已发布到公开沙盒",
            f"已脱敏并写入：\n{target}\n\n硬规则扫描：\n{note}",
            parent=self.root,
        )

    def revoke_sandbox_document(self) -> None:
        sel = self._sandbox_selection
        name = ""
        if sel and sel[0] == "published":
            name = sel[1]
        if not name:
            name = self.sandbox_name_var.get().strip()
        if not name:
            messagebox.showinfo("提示", "请先选中一份已公开文档，或填写要撤下的文档名。", parent=self.root)
            return
        mgr = self._sandbox_manager()
        removed = mgr.revoke(name)
        self.refresh_sandbox_list()
        if removed:
            self.status_text.set(f"已撤下公开文档: {name}")
            messagebox.showinfo("已撤下", f"已从公开沙盒撤下：{name}", parent=self.root)
        else:
            self.status_text.set(f"未找到可撤下的公开文档: {name}")

    def _on_cli_change(self, _e: Any = None) -> None:
        if self.cli_tool_var.get() == "omp" and not self.model_var.get().strip():
            self.model_var.set(DEFAULT_CLI_MODEL)
        elif self.cli_tool_var.get() != "omp" and self.model_var.get().strip() == DEFAULT_CLI_MODEL:
            self.model_var.set("")

    # -- Background tasks -----------------------------------------------------
    def start_scan(self) -> None:
        self.status_text.set("正在扫描本机 AI 工具、MCP 与工作区…")
        self.progress.start(12)

        def worker() -> None:
            try:
                snap = Scanner().discover()
                self.msgq.put(("scan_done", snap))
            except Exception as exc:
                self.msgq.put(("error", repr(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _build_config_from_ui(self) -> CollectorConfig:
        enabled = [
            r.agent.collector_key
            for r in self.results
            if r.installed and r.agent.collector_key and self.enabled_map.get(r.agent.collector_key, True)
        ]
        if not enabled:
            enabled = list(self.config.enabled_agents)

        git_ws = [w.path for w in (self.snapshot.workspaces if self.snapshot else []) if w.is_git][:20]
        if not git_ws:
            git_ws = list(self.config.workspaces)

        try:
            interval = max(1, int(self.interval_var.get().strip() or 30))
        except ValueError:
            interval = 30
        try:
            lookback = max(1, int(self.lookback_var.get().strip() or 2))
        except ValueError:
            lookback = 2

        mcps = [m.strip() for m in self.mcp_servers_var.get().split(",") if m.strip()]
        cfg = CollectorConfig(
            data_dir=self.config.data_dir,
            cli_tool=self.cli_tool_var.get().strip() or DEFAULT_CLI_TOOL,
            model=self.model_var.get().strip(),
            cli_cmd=self.config.cli_cmd,
            timeout=self.config.timeout,
            collect_interval_minutes=interval,
            summarize_interval_minutes=self.config.summarize_interval_minutes,
            lookback_days=lookback,
            enabled_agents=list(dict.fromkeys(enabled)),
            git_enabled=True,
            git_author=self.config.git_author,
            workspaces=git_ws,
            auto_discover_workspaces=True,
            doc_dirs=self.config.doc_dirs,
            mcp_enabled=bool(self.mcp_enabled_var.get()),
            mcp_servers=mcps,
            owner_name=self.config.owner_name,
            role=self.config.role,
            reporting_style=self.config.reporting_style,
            denied_path_patterns=self.config.denied_path_patterns,
            privacy_file=self.config.privacy_file,
            public_sandbox_dir=self.config.public_sandbox_dir,
        )
        return cfg

    def one_click_connect(self) -> None:
        self.config = self._build_config_from_ui()
        saved = save_collector_config(self.config, self.config_path)
        self.status_text.set(
            f"已连接 {len(self.config.enabled_agents)} 个 Agent + {len(self.config.workspaces)} 个仓库 -> {saved}"
        )
        messagebox.showinfo(
            "一键连接成功",
            f"配置已保存到:\n{saved}\n\n"
            f"已勾选采集源: {', '.join(self.config.enabled_agents)}\n"
            f"汇总/问答引擎: {self.config.cli_tool} ({self.config.model or '默认模型'})",
            parent=self.root,
        )

    def run_collect_now(self) -> None:
        self.config = self._build_config_from_ui()
        save_collector_config(self.config, self.config_path)
        self.status_text.set(f"正在增量采集并通过 {self.config.cli_tool} 整理工作汇报…")
        self.progress.start(12)

        def worker() -> None:
            try:
                engine = CollectorEngine(config=self.config, config_path=self.config_path)
                res, digest = engine.collect_and_summarize(use_llm=True)
                self.msgq.put(("collect_done", (res, digest)))
            except Exception as exc:
                self.msgq.put(("error", repr(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_daemon(self) -> None:
        if self._daemon_thread and self._daemon_thread.is_alive():
            self._daemon_stop.set()
            self.daemon_btn.configure(text="启动定时守护")
            self.status_text.set("已停止后台定时采集")
            return

        self.config = self._build_config_from_ui()
        save_collector_config(self.config, self.config_path)
        self._daemon_stop.clear()
        self.daemon_btn.configure(text="停止定时守护")
        self.status_text.set(f"后台定时采集已启动（每 {self.config.collect_interval_minutes} 分钟）")

        def loop_worker() -> None:
            interval_sec = max(60, self.config.collect_interval_minutes * 60)
            last_run = 0.0
            while not self._daemon_stop.is_set():
                now = time.time()
                if now - last_run >= interval_sec:
                    try:
                        engine = CollectorEngine(config=self.config, config_path=self.config_path)
                        res, digest = engine.collect_and_summarize(use_llm=True)
                        self.msgq.put(("daemon_tick", (res, digest)))
                    except Exception as exc:
                        self.msgq.put(("status_note", f"定时采集警告: {exc}"))
                    last_run = now
                self._daemon_stop.wait(10.0)

        self._daemon_thread = threading.Thread(target=loop_worker, daemon=True)
        self._daemon_thread.start()

    def add_quick_note(self) -> None:
        txt = self.note_text_var.get().strip()
        if not txt:
            return
        engine = CollectorEngine(config=self.config, config_path=self.config_path)
        ev = append_quick_note(
            engine.store,
            txt,
            project_name=self.note_proj_var.get().strip() or "随手记",
            visibility=self.note_vis_var.get(),
        )
        self.note_text_var.set("")
        self.status_text.set(f"已记入随手记: {ev.title}")
        self.refresh_report_view()

    def refresh_report_view(self) -> None:
        engine = CollectorEngine(config=self.config, config_path=self.config_path)
        mode = self.report_mode_var.get()
        today = datetime.now()
        content = ""
        if mode == "daily_public":
            d = engine.store.get_digest("daily", today.strftime("%Y-%m-%d"))
            content = d.public_markdown if d else "今日暂无汇总，请先在「扫描与一键连接」点击「立即采集并汇报」。"
        elif mode == "daily_private":
            d = engine.store.get_digest("daily", today.strftime("%Y-%m-%d"))
            content = (d.private_markdown if d and d.private_markdown else "暂无个人备忘附录。")
        elif mode == "weekly":
            y, w, _ = today.isocalendar()
            d = engine.store.get_digest("weekly", f"{y}-W{w:02d}")
            content = d.public_markdown if d and d.public_markdown else "本周暂无汇总记录。"
        elif mode == "projects":
            cards = engine.store.list_project_cards(limit=30)
            if not cards:
                content = "暂无 L2 项目状态卡，请先执行一次「立即采集并汇报」。"
            else:
                blocks = []
                for c in cards:
                    blocks.append(
                        f"## {c.project_name} [{c.status} | {c.visibility}]\n"
                        f"- 进展：{c.progress_summary or '—'}\n"
                        f"- 结论：{c.latest_decisions or '—'}\n"
                        f"- 卡点：{c.blockers or '无'}\n"
                        f"- 产出：{c.recent_artifacts or '—'}"
                    )
                content = "\n\n".join(blocks)

        self.report_text.delete("1.0", "end")
        self.report_text.insert("1.0", content)

    def copy_report_text(self) -> None:
        txt = self.report_text.get("1.0", "end").strip()
        if not txt:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)
        self.status_text.set("已复制当前汇报内容到剪贴板")

    def open_collector_dir(self) -> None:
        target = str(Path(self.config.data_dir).expanduser())
        self._open_path(target)

    def ask_question_async(self) -> None:
        q = self.qa_question_var.get().strip()
        if not q:
            return
        scope = self.qa_scope_var.get()
        self.config = self._build_config_from_ui()
        self.status_text.set(f"正在通过 {self.config.cli_tool} 检索记忆并作答（{scope}）…")
        self.progress.start(12)

        def worker() -> None:
            try:
                engine = CollectorEngine(config=self.config, config_path=self.config_path)
                ans = engine.summarizer.answer_question(q, scope=scope, use_llm=True)
                self.msgq.put(("qa_done", (q, scope, ans)))
            except Exception as exc:
                self.msgq.put(("error", repr(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            kind, payload = self.msgq.get_nowait()
        except queue.Empty:
            pass
        else:
            if kind == "scan_done":
                self.progress.stop()
                self.snapshot = payload
                self.results = payload.agents
                if not self.mcp_servers_var.get().strip() and payload.mcp_servers:
                    self.mcp_servers_var.set(", ".join(dict.fromkeys(m.name for m in payload.mcp_servers)))
                installed = sum(1 for r in self.results if r.installed)
                collectors = sum(1 for r in self.results if r.installed and r.supports_collection)
                self.status_text.set(
                    f"已检测 {len(self.results)} 个工具（已安装 {installed}，可采集 {collectors}）"
                    f" | MCP {len(payload.mcp_servers)} 个 | 活跃仓库 {len(payload.workspaces)} 个"
                )
                self.refresh_table()
            elif kind == "collect_done":
                self.progress.stop()
                res, digest = payload
                self.status_text.set(
                    f"采集完成：新增/更新 {res['collected_count']} 条，总库 {res['stats']['total_events']} 条，已生成 {digest.period_key} 汇报"
                )
                self.refresh_report_view()
                self.nb.select(self.tab_reports)
            elif kind == "daemon_tick":
                res, digest = payload
                self.status_text.set(
                    f"定时采集刷新（{datetime.now():%H:%M:%S}）：新增 {res['collected_count']} 条 | {digest.period_key}"
                )
                self.refresh_report_view()
            elif kind == "qa_done":
                self.progress.stop()
                q, scope, ans = payload
                self.qa_output.delete("1.0", "end")
                self.qa_output.insert("1.0", f"【提问 ({scope})】{q}\n\n{ans}")
                self.status_text.set("问答完成")
            elif kind == "status_note":
                self.status_text.set(str(payload))
            elif kind == "error":
                self.progress.stop()
                self.status_text.set(f"操作失败: {payload}")
                messagebox.showerror("执行失败", str(payload), parent=self.root)
        self.root.after(100, self._poll_queue)

    # -- Table & detail helpers ----------------------------------------------
    def _visible(self) -> list[ScanResult]:
        q = self.query.get().strip().lower()
        out = []
        for r in self.results:
            if self.only_installed.get() and not r.installed:
                continue
            if q and q not in " ".join([r.agent.name, r.agent.vendor, r.agent.category, r.sources, r.main_path, r.version]).lower():
                continue
            out.append(r)
        return out

    def refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for r in self._visible():
            ckey = r.agent.collector_key
            if ckey:
                col_txt = "[✓] " + ckey if self.enabled_map.get(ckey, True) else "[ ] " + ckey
            else:
                col_txt = "—"
            self.tree.insert(
                "",
                "end",
                values=(
                    col_txt,
                    r.agent.name,
                    r.agent.category,
                    "已安装" if r.installed else "未检测到",
                    r.version or "—",
                    r.sources,
                    r.main_path,
                    r.agent.key,
                ),
                tags=("on" if r.installed else "off",),
            )

    def _selected_result(self) -> ScanResult | None:
        sel = self.tree.selection()
        if not sel:
            return None
        key = self.tree.set(sel[0], "key")
        return next((r for r in self.results if r.agent.key == key), None)

    def toggle_selected_agent(self) -> None:
        r = self._selected_result()
        if not r or not r.agent.collector_key:
            return
        ckey = r.agent.collector_key
        self.enabled_map[ckey] = not self.enabled_map.get(ckey, True)
        self.refresh_table()

    def show_detail(self) -> None:
        r = self._selected_result()
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        if r:
            lines = [
                f"{r.agent.name}  [{r.agent.vendor} / {r.agent.category}]  版本: {r.version or '—'}",
                f"说明: {r.agent.notes}",
                "检测证据: " + " | ".join(f"[{e.kind}] {e.detail}" for e in r.evidence),
            ]
            if self.snapshot and self.snapshot.workspaces:
                lines.append("最近发现仓库: " + ", ".join(w.name for w in self.snapshot.workspaces[:8] if w.is_git))
            self.detail_text.insert("1.0", "\n".join(lines))
        self.detail_text.configure(state="disabled")

    @staticmethod
    def _open_path(target: str) -> None:
        import os
        import subprocess

        if sys.platform == "win32":
            os.startfile(target)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.run(["open", target], check=False)
        else:
            subprocess.run(["xdg-open", target], check=False)

    def open_selected_path(self) -> None:
        r = self._selected_result()
        if not r or not r.paths:
            messagebox.showinfo("提示", "请先选中一个已安装的 Agent。", parent=self.root)
            return
        target = next((p for p in r.paths if Path(p).is_dir()), r.paths[0])
        self._open_path(target)

    def export_csv(self) -> None:
        if not self.results:
            return
        path = filedialog.asksaveasfilename(
            title="导出 CSV",
            defaultextension=".csv",
            initialfile=f"ai_agents_{datetime.now():%Y%m%d_%H%M}.csv",
            filetypes=(("CSV 文件", "*.csv"), ("所有文件", "*.*")),
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["名称", "厂商", "类型", "状态", "版本", "采集适配器", "检测来源", "安装位置", "说明"])
            for r in self.results:
                w.writerow(
                    [
                        r.agent.name,
                        r.agent.vendor,
                        r.agent.category,
                        "已安装" if r.installed else "未检测到",
                        r.version,
                        r.agent.collector_key,
                        r.sources,
                        r.main_path,
                        r.agent.notes,
                    ]
                )
        self.status_text.set(f"已导出: {path}")


def launch_gui(config_path: Optional[str] = None) -> int:
    if tk is None:
        print("当前 Python 环境缺少 tkinter，请使用命令行参数（如 --scan / --once / --ask）。", file=sys.stderr)
        return 1
    root = tk.Tk()
    CollectorConsoleApp(root, config_path=config_path)
    root.mainloop()
    return 0


def main() -> int:
    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
