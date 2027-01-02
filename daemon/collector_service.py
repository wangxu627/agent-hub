"""Embedded single-process CollectorService for AgentHub Personal Console RPCs."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set
from urllib.parse import urlparse

from .collector.adapters import append_quick_note
from .collector.config import (
    CollectorConfig,
    load_collector_config,
    normalize_console_privacy_mode,
    save_collector_config,
)
from .collector.daemon_loop import CollectorEngine
from .collector.privacy import (
    load_user_privacy_rules,
    redact_local_paths,
    redact_sensitive_text,
    scan_privacy_warnings,
)
from .collector.scanner import Scanner
from .collector.state_store import CollectorStateStore
from .public_sandbox import PublicSandboxManager, _safe_md_name

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - POSIX
    import fcntl

_PROCESS_LOCK = threading.Lock()
_HELD_LOCK_PATHS: Set[str] = set()

_PRIVACY_RESTRICTED_DAILY_PRIVATE = (
    "当前本机处于 standard 隐私保护模式，禁止经远端 Hub 读取个人私密备忘（daily_private）。"
    "如需开启，请直接在本机编辑 ~/.agenthub/collector/collector.yaml 或 agent.yaml，"
    "将 console.privacy_mode 设为 \"full_owner\" 后重启，或通过本机回环 Hub（127.0.0.1 / localhost）访问。"
)
_PRIVACY_RESTRICTED_OWNER_QA = (
    "当前本机处于 standard 隐私保护模式，禁止经远端 Hub 执行 owner 全量私域问答。"
    "可切换为同事视角（colleague）测试公开沙盒，或在本机配置文件中设置 console.privacy_mode: \"full_owner\"。"
)
_PRIVACY_RESTRICTED_REMOTE_ESCALATION = (
    "安全策略禁止通过远端 RPC 修改 privacy_mode。"
    "请直接在本机编辑 ~/.agenthub/collector/collector.yaml 或 agent.yaml 后重启。"
)


def is_loopback_hub_url(ws_url: str) -> bool:
    """Return True only when Hub WebSocket URL targets local loopback host."""
    raw = str(ws_url or "").strip()
    if not raw:
        return False
    hostname = (urlparse(raw).hostname or "").strip().lower()
    return hostname in ("127.0.0.1", "localhost", "::1")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fold_home_path(text: str, home: Path) -> str:
    """Collapse user's $HOME prefix into '~' without leaking OS username."""
    if not text:
        return text
    out = str(text)
    home_str = str(home)
    home_posix = home.as_posix()
    candidates = []
    for cand in (home_str, home_posix, home_str.rstrip("\\/"), home_posix.rstrip("/")):
        if cand and cand not in candidates:
            candidates.append(cand)
    candidates.sort(key=len, reverse=True)
    flags = re.IGNORECASE if os.name == "nt" else 0
    for cand in candidates:
        pattern = re.compile(re.escape(cand) + r"(?=[\\/]|$)", flags)
        if pattern.search(out):
            out = pattern.sub("~", out)
    # Normalize slashes immediately following '~' so Windows paths read cleanly as ~/...
    if "~\\" in out:
        out = re.sub(r"~\\([^\s\"'`<>|)\]]*)", lambda m: "~/" + m.group(1).replace("\\", "/"), out)
    return out


class _SchedulerFileLock:
    """Cross-platform non-blocking single-instance lock (.scheduler.lock) for periodic collection."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._canon_path = os.path.normcase(os.path.abspath(str(lock_path)))
        self._fh: Optional[Any] = None
        self.acquired: bool = False

    def try_acquire(self) -> bool:
        if self.acquired:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _PROCESS_LOCK:
            if self._canon_path in _HELD_LOCK_PATHS:
                return False
            fh = None
            try:
                mode = "r+b" if self.lock_path.exists() else "w+b"
                fh = open(self.lock_path, mode)
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b" ")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - POSIX
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                meta = json.dumps({"pid": os.getpid(), "acquired_at": time.time()}).encode("utf-8")
                fh.seek(1)
                fh.write(b"\n" + meta + b"\n")
                fh.truncate()
                fh.flush()
                self._fh = fh
                self.acquired = True
                _HELD_LOCK_PATHS.add(self._canon_path)
                return True
            except OSError:
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
                return False

    def release(self) -> None:
        if not self.acquired:
            return
        with _PROCESS_LOCK:
            fh = self._fh
            self._fh = None
            self.acquired = False
            _HELD_LOCK_PATHS.discard(self._canon_path)
            if fh is not None:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover - POSIX
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass


class CollectorService:
    """Lazy-loaded local collector + public sandbox RPC service embedded inside agent_daemon."""

    def __init__(
        self,
        hub_ws_url: str = "ws://127.0.0.1:8765/ws/agent",
        config_path: Optional[str | Path] = None,
        config: Optional[CollectorConfig] = None,
        collector_overrides: Optional[Dict[str, Any]] = None,
        console_overrides: Optional[Dict[str, Any]] = None,
        public_sandbox_dir: Optional[str | Path] = None,
        privacy_file: Optional[str | Path] = None,
        home: Optional[Path] = None,
        event_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        meta_update_cb: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        sync_summary_cb: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> None:
        self.hub_ws_url = str(hub_ws_url or "")
        self.is_loopback_hub = is_loopback_hub_url(self.hub_ws_url)
        self.home = Path(home).expanduser() if home else Path.home()
        self._event_cb = event_cb
        self._meta_update_cb = meta_update_cb
        self._sync_summary_cb = sync_summary_cb

        col_ov = collector_overrides if isinstance(collector_overrides, dict) else {}
        con_ov = console_overrides if isinstance(console_overrides, dict) else {}
        nested_con_ov = col_ov.get("console") if isinstance(col_ov.get("console"), dict) else {}

        explicit_cfg_file = config_path or col_ov.get("config_file")
        if config is not None:
            self.config = config
        else:
            if explicit_cfg_file:
                self.config = load_collector_config(explicit_cfg_file)
            elif col_ov.get("data_dir"):
                candidate_cfg = Path(str(col_ov["data_dir"])).expanduser() / "collector.yaml"
                self.config = load_collector_config(candidate_cfg)
            else:
                self.config = load_collector_config()

        # Apply explicit agent.yaml overrides (agent.yaml takes precedence per spec 2.1).
        if col_ov.get("data_dir"):
            self.config.data_dir = str(col_ov["data_dir"])
        if "lookback_days" in col_ov and col_ov["lookback_days"] is not None:
            self.config.lookback_days = max(1, int(col_ov["lookback_days"]))
        if "collect_interval_minutes" in col_ov and col_ov["collect_interval_minutes"] is not None:
            self.config.collect_interval_minutes = max(1, int(col_ov["collect_interval_minutes"]))
        if "summarize_interval_minutes" in col_ov and col_ov["summarize_interval_minutes"] is not None:
            self.config.summarize_interval_minutes = max(5, int(col_ov["summarize_interval_minutes"]))
        if "auto_run" in col_ov and col_ov["auto_run"] is not None:
            self.config.auto_run = bool(col_ov["auto_run"])

        # Console overrides: nested collector.console overrides top-level console overrides
        merged_con: Dict[str, Any] = {}
        merged_con.update(con_ov)
        merged_con.update(nested_con_ov)
        if "enabled" in merged_con and merged_con["enabled"] is not None:
            self.config.console_enabled = bool(merged_con["enabled"])
        if "privacy_mode" in merged_con and merged_con["privacy_mode"] is not None:
            self.config.console_privacy_mode = normalize_console_privacy_mode(merged_con["privacy_mode"])
        elif "console_privacy_mode" in col_ov and col_ov["console_privacy_mode"] is not None:
            self.config.console_privacy_mode = normalize_console_privacy_mode(col_ov["console_privacy_mode"])

        if public_sandbox_dir:
            self.config.public_sandbox_dir = str(public_sandbox_dir)
        elif col_ov.get("public_sandbox_dir"):
            self.config.public_sandbox_dir = str(col_ov["public_sandbox_dir"])

        if privacy_file:
            self.config.privacy_file = str(privacy_file)
        elif col_ov.get("privacy_file"):
            self.config.privacy_file = str(col_ov["privacy_file"])

        self.config_path: Path = (
            Path(explicit_cfg_file).expanduser()
            if explicit_cfg_file
            else (Path(self.config.data_dir).expanduser() / "collector.yaml")
        )

        # Lazy handles
        self._engine: Optional[CollectorEngine] = None
        self._store: Optional[CollectorStateStore] = None
        self._sandbox: Optional[PublicSandboxManager] = None

        # Scheduler & async jobs
        self._lock: Optional[_SchedulerFileLock] = None
        self._scheduler_task: Optional[asyncio.Task[Any]] = None
        self._stop_event = asyncio.Event()
        self._job_tasks: Set[asyncio.Task[Any]] = set()
        self.last_collected_at: Optional[str] = None

    # -- Properties & Metadata ----------------------------------------------
    @property
    def privacy_mode(self) -> str:
        return normalize_console_privacy_mode(self.config.console_privacy_mode)

    @property
    def allow_private_reads(self) -> bool:
        mode = self.privacy_mode
        return (mode == "full_owner") or (mode == "standard" and self.is_loopback_hub)

    @property
    def scheduler_leader(self) -> bool:
        return bool(self._lock is not None and self._lock.acquired)

    def is_console_active(self) -> bool:
        return bool(self.config.console_enabled) and self.privacy_mode != "disabled"

    def get_capabilities(self) -> List[str]:
        if self.is_console_active():
            return ["chat", "collector_v1", "sandbox_v1"]
        return ["chat"]

    def get_console_meta(self) -> Dict[str, Any]:
        return {
            "hostname": socket.gethostname(),
            "platform": sys.platform,
            "collector_enabled": self.is_console_active(),
            "collector_auto_run": bool(self.config.auto_run),
            "scheduler_leader": self.scheduler_leader,
            "privacy_mode": self.privacy_mode,
            "allow_private_reads": self.allow_private_reads,
            "last_collected_at": self.last_collected_at,
        }

    # -- Lazy Subsystem Accessors -------------------------------------------
    def _get_store(self) -> CollectorStateStore:
        if self._store is None:
            self._store = CollectorStateStore(self.config.data_dir)
        return self._store

    def _get_engine(self) -> CollectorEngine:
        if self._engine is None:
            self._engine = CollectorEngine(
                config=self.config,
                config_path=self.config_path,
                home=self.home,
            )
            self._store = self._engine.store
        return self._engine

    def _get_sandbox(self) -> PublicSandboxManager:
        if self._sandbox is None:
            self._sandbox = PublicSandboxManager(
                self.config.public_sandbox_dir,
                privacy_file=self.config.privacy_file,
            )
        return self._sandbox

    def _reset_engine(self) -> None:
        self._engine = None
        self._store = None

    def _fold(self, text: str) -> str:
        return _fold_home_path(text, self.home)

    # -- Scheduler Lifecycle & Single-Instance Lock -------------------------
    def _ensure_lock_obj(self) -> _SchedulerFileLock:
        lock_path = Path(self.config.data_dir).expanduser() / ".scheduler.lock"
        if self._lock is not None and self._lock.lock_path != lock_path:
            self._lock.release()
            self._lock = None
        if self._lock is None:
            self._lock = _SchedulerFileLock(lock_path)
        return self._lock

    async def start(self) -> None:
        """Start periodic scheduler if auto_run is enabled (acquiring .scheduler.lock)."""
        self._stop_event.clear()
        await self._sync_scheduler_state()

    async def stop(self) -> None:
        """Stop periodic scheduler, cancel running jobs, and release .scheduler.lock."""
        self._stop_event.set()
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        self._scheduler_task = None
        if self._lock is not None:
            self._lock.release()
        for task in list(self._job_tasks):
            if not task.done():
                task.cancel()
        self._job_tasks.clear()

    async def _sync_scheduler_state(self) -> None:
        if self.config.auto_run:
            lock = self._ensure_lock_obj()
            acquired = lock.try_acquire()
            if acquired and (self._scheduler_task is None or self._scheduler_task.done()):
                self._stop_event.clear()
                self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        else:
            if self._scheduler_task and not self._scheduler_task.done():
                self._scheduler_task.cancel()
                try:
                    await self._scheduler_task
                except asyncio.CancelledError:
                    pass
            self._scheduler_task = None
            if self._lock is not None:
                self._lock.release()

    async def _scheduler_loop(self) -> None:
        last_collect = 0.0
        last_summarize = 0.0
        try:
            while not self._stop_event.is_set() and self.config.auto_run and self.scheduler_leader:
                collect_sec = max(60, self.config.collect_interval_minutes * 60)
                summarize_sec = max(300, self.config.summarize_interval_minutes * 60)
                now = time.time()
                try:
                    engine = self._get_engine()
                    if now - last_collect >= collect_sec:
                        res = await asyncio.to_thread(engine.collect_once)
                        last_collect = now
                        self.last_collected_at = _utc_now_iso()
                        print(
                            f"[CollectorService] Scheduled collect: {res['collected_count']} event(s)",
                            flush=True,
                        )
                        await self._notify_meta_update()
                    if now - last_summarize >= summarize_sec:
                        digest = await asyncio.to_thread(engine.summarizer.summarize_date, None, True)
                        last_summarize = now
                        print(
                            f"[CollectorService] Scheduled digest: {digest.period_key} ({digest.event_count} events)",
                            flush=True,
                        )
                        await self._invoke_sync_summary()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[CollectorService] Scheduler warning: {exc}", file=sys.stderr, flush=True)
                await asyncio.sleep(15.0)
        except asyncio.CancelledError:
            return

    # -- Event / Meta / Cloud Sync Callbacks --------------------------------
    async def _emit_event(
        self,
        job_id: str,
        action: str,
        event: str,
        stage: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        if self._event_cb is None:
            return
        payload: Dict[str, Any] = {
            "job_id": job_id,
            "action": action,
            "event": event,
            "stage": stage,
            "result": result,
            "error": error,
        }
        try:
            await self._event_cb(payload)
        except Exception:
            pass

    async def _notify_meta_update(self) -> None:
        if self._meta_update_cb is None:
            return
        try:
            await self._meta_update_cb(self.get_console_meta())
        except Exception:
            pass

    async def _invoke_sync_summary(self) -> bool:
        if self._sync_summary_cb is None:
            return False
        try:
            res = await self._sync_summary_cb()
            return bool(res)
        except Exception:
            return False

    def _spawn_job(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._job_tasks.add(task)
        task.add_done_callback(self._job_tasks.discard)
        return task

    # -- RPC Dispatcher -----------------------------------------------------
    async def handle_rpc(self, action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.is_console_active():
            return {
                "ok": False,
                "error_code": "CONSOLE_DISABLED",
                "error": "该工作助手未启用个人工作台服务",
            }
        clean_action = str(action or "").strip()
        p = params if isinstance(params, dict) else {}

        handlers: Dict[str, Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = {
            "collector.status": self._rpc_collector_status,
            "collector.scan": self._rpc_collector_scan,
            "collector.config.update": self._rpc_collector_config_update,
            "collector.daemon.toggle": self._rpc_collector_daemon_toggle,
            "collector.run": self._rpc_collector_run,
            "collector.note.add": self._rpc_collector_note_add,
            "collector.reports.get": self._rpc_collector_reports_get,
            "collector.curate_draft": self._rpc_collector_curate_draft,
            "collector.qa.ask": self._rpc_collector_qa_ask,
            "sandbox.list": self._rpc_sandbox_list,
            "sandbox.read": self._rpc_sandbox_read,
            "sandbox.preview_sanitize": self._rpc_sandbox_preview_sanitize,
            "sandbox.publish": self._rpc_sandbox_publish,
            "sandbox.revoke": self._rpc_sandbox_revoke,
            "sandbox.policy.update": self._rpc_sandbox_policy_update,
        }
        handler = handlers.get(clean_action)
        if handler is None:
            return {
                "ok": False,
                "error_code": "UNKNOWN_ACTION",
                "error": f"不支持的工作台操作: {clean_action}",
            }
        try:
            return await handler(p)
        except Exception as exc:
            safe_err = redact_sensitive_text(redact_local_paths(str(exc)))
            return {
                "ok": False,
                "error_code": "RPC_INTERNAL_ERROR",
                "error": safe_err or "本机工作台执行失败",
            }

    # -- Helper to sanitize config dict for remote response -----------------
    def _safe_config_dict(self) -> Dict[str, Any]:
        d = self.config.to_dict()
        d["data_dir"] = self._fold(str(d.get("data_dir") or ""))
        d["public_sandbox_dir"] = self._fold(str(d.get("public_sandbox_dir") or ""))
        if isinstance(d.get("privacy"), dict):
            d["privacy"]["privacy_file"] = self._fold(str(d["privacy"].get("privacy_file") or ""))
        if isinstance(d.get("sources"), dict):
            d["sources"]["workspaces"] = [self._fold(str(w)) for w in (d["sources"].get("workspaces") or [])]
            d["sources"]["doc_dirs"] = [self._fold(str(p)) for p in (d["sources"].get("doc_dirs") or [])]
        return d

    # -- 15 RPC Action Implementations --------------------------------------

    async def _rpc_collector_status(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        store = self._get_store()
        raw_stats = await asyncio.to_thread(store.get_stats)
        return {
            "ok": True,
            "data": {
                "config": self._safe_config_dict(),
                "stats": {
                    "total_events": int(raw_stats.get("total_events", 0)),
                    "project_count": int(raw_stats.get("project_cards", 0)),
                    "digest_count": int(raw_stats.get("digests", 0)),
                    "unsummarized_events": int(raw_stats.get("unsummarized_events", 0)),
                    "by_agent": raw_stats.get("by_agent") or {},
                },
                "auto_run": bool(self.config.auto_run),
                "scheduler_leader": self.scheduler_leader,
                "privacy_mode": self.privacy_mode,
                "allow_private_reads": self.allow_private_reads,
                "last_collected_at": self.last_collected_at,
            },
        }

    async def _rpc_collector_scan(self, params: Dict[str, Any]) -> Dict[str, Any]:
        skip_slow = bool(params.get("skip_slow_env_probes", False))
        snap = await asyncio.to_thread(
            lambda: Scanner(home=self.home, skip_slow_env_probes=skip_slow).discover()
        )
        agents_out: List[Dict[str, Any]] = []
        for item in snap.agents:
            d = item.to_dict()
            folded_main = self._fold(str(d.get("path") or "—"))
            folded_cmd = self._fold(str(d.get("command_path") or ""))
            folded_sources = self._fold(str(d.get("sources") or "—"))
            folded_evidence = [
                {
                    "kind": str(ev.get("kind") or ""),
                    "detail": self._fold(str(ev.get("detail") or "")),
                    "path": self._fold(str(ev.get("path") or "")),
                }
                for ev in (d.get("evidence") or [])
            ]
            agents_out.append(
                {
                    "key": d["key"],
                    "collector_key": d["collector_key"],
                    "name": d["name"],
                    "vendor": d["vendor"],
                    "category": d["category"],
                    "installed": bool(d["installed"]),
                    "supports_collection": bool(d["supports_collection"]),
                    "supports_cli_runner": bool(d.get("supports_cli_runner", False)),
                    "cli_runner_key": d.get("cli_runner_key", ""),
                    "default_model": d.get("default_model", ""),
                    "version": str(d.get("version") or ""),
                    "sources": folded_sources,
                    "main_path": folded_main,
                    "path": folded_main,
                    "command_path": folded_cmd,
                    "notes": self._fold(str(d.get("notes") or "")),
                    "evidence": folded_evidence,
                }
            )

        mcp_out = [
            {
                "name": m.name,
                "source_agent": m.source_agent,
                "config_path": self._fold(m.config_path),
                "transport": m.transport,
                "target": self._fold(m.target),
            }
            for m in snap.mcp_servers
        ]
        ws_out = [
            {
                "path": self._fold(w.path),
                "name": w.name,
                "is_git": bool(w.is_git),
                "sources": [self._fold(str(s)) for s in (w.sources or [])],
                "last_seen_ts": float(w.last_seen_ts or 0.0),
            }
            for w in snap.workspaces
        ]
        return {
            "ok": True,
            "data": {
                "scanned_at": snap.scanned_at,
                "agents": agents_out,
                "mcp_servers": mcp_out,
                "workspaces": ws_out,
            },
        }

    async def _rpc_collector_config_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        # Iron rule: NEVER allow remote RPC to alter privacy_mode (prevents remote privilege escalation).
        console_param = params.get("console")
        if (
            "privacy_mode" in params
            or "console_privacy_mode" in params
            or (isinstance(console_param, dict) and "privacy_mode" in console_param)
        ):
            return {
                "ok": False,
                "error_code": "PRIVACY_MODE_RESTRICTED",
                "error": _PRIVACY_RESTRICTED_REMOTE_ESCALATION,
            }

        if "enabled_agents" in params and isinstance(params["enabled_agents"], list):
            self.config.enabled_agents = [str(x).strip() for x in params["enabled_agents"] if str(x).strip()]
        if "cli_tool" in params and params["cli_tool"] is not None:
            tool = str(params["cli_tool"]).strip()
            if tool:
                self.config.cli_tool = tool
        if "model" in params and params["model"] is not None:
            self.config.model = str(params["model"]).strip()
        if "cli_cmd" in params and params["cli_cmd"] is not None:
            self.config.cli_cmd = str(params["cli_cmd"]).strip()
        if "collect_interval_minutes" in params and params["collect_interval_minutes"] is not None:
            self.config.collect_interval_minutes = max(1, int(params["collect_interval_minutes"]))
        if "summarize_interval_minutes" in params and params["summarize_interval_minutes"] is not None:
            self.config.summarize_interval_minutes = max(5, int(params["summarize_interval_minutes"]))
        if "lookback_days" in params and params["lookback_days"] is not None:
            self.config.lookback_days = max(1, int(params["lookback_days"]))
        if "git_enabled" in params and params["git_enabled"] is not None:
            self.config.git_enabled = bool(params["git_enabled"])
        if "git_author" in params and params["git_author"] is not None:
            self.config.git_author = str(params["git_author"]).strip()
        if "workspaces" in params and isinstance(params["workspaces"], list):
            self.config.workspaces = [str(x).strip() for x in params["workspaces"] if str(x).strip()]
        if "auto_discover_workspaces" in params and params["auto_discover_workspaces"] is not None:
            self.config.auto_discover_workspaces = bool(params["auto_discover_workspaces"])
        if "doc_dirs" in params and isinstance(params["doc_dirs"], list):
            self.config.doc_dirs = [str(x).strip() for x in params["doc_dirs"] if str(x).strip()]
        if "mcp_enabled" in params and params["mcp_enabled"] is not None:
            self.config.mcp_enabled = bool(params["mcp_enabled"])
        if "mcp_servers" in params and isinstance(params["mcp_servers"], list):
            self.config.mcp_servers = [str(x).strip() for x in params["mcp_servers"] if str(x).strip()]
        if "owner_name" in params and params["owner_name"] is not None:
            self.config.owner_name = str(params["owner_name"]).strip() or self.config.owner_name
        if "role" in params and params["role"] is not None:
            self.config.role = str(params["role"]).strip() or self.config.role
        if "reporting_style" in params and params["reporting_style"] is not None:
            self.config.reporting_style = str(params["reporting_style"]).strip() or self.config.reporting_style
        if "auto_run" in params and params["auto_run"] is not None:
            self.config.auto_run = bool(params["auto_run"])

        self._reset_engine()
        saved_path = await asyncio.to_thread(save_collector_config, self.config, self.config_path)
        await self._sync_scheduler_state()
        await self._notify_meta_update()

        return {
            "ok": True,
            "data": {
                "config": self._safe_config_dict(),
                "auto_run": bool(self.config.auto_run),
                "saved_path": self._fold(str(saved_path)),
            },
        }

    async def _rpc_collector_daemon_toggle(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if "auto_run" not in params:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "缺少参数 auto_run",
            }
        self.config.auto_run = bool(params["auto_run"])
        await asyncio.to_thread(save_collector_config, self.config, self.config_path)
        await self._sync_scheduler_state()
        await self._notify_meta_update()
        return {
            "ok": True,
            "data": {
                "auto_run": bool(self.config.auto_run),
                "scheduler_leader": self.scheduler_leader,
            },
        }

    async def _rpc_collector_run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        mode = str(params.get("mode") or "collect_and_summarize").strip()
        if mode not in ("collect_only", "collect_and_summarize"):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "mode 仅支持 collect_only 或 collect_and_summarize",
            }
        lookback_days = params.get("lookback_days")
        if lookback_days is not None:
            lookback_days = max(1, int(lookback_days))
        target_date = str(params.get("target_date") or "").strip() or None
        use_llm = bool(params.get("use_llm", True))
        job_id = f"cjob_{secrets.token_hex(6)}"

        async def _worker() -> None:
            try:
                await self._emit_event(
                    job_id,
                    "collector.run",
                    "job.progress",
                    stage="正在执行本地多源增量采集...",
                )
                engine = self._get_engine()
                col_res = await asyncio.to_thread(engine.collect_once, lookback_days)
                self.last_collected_at = _utc_now_iso()

                raw_stats = col_res.get("stats") if isinstance(col_res.get("stats"), dict) else {}
                safe_collect = {
                    "collected_count": int(col_res.get("collected_count", 0)),
                    "by_source": col_res.get("by_source") or {},
                    "stats": {
                        "total_events": int(raw_stats.get("total_events", 0)),
                        "project_count": int(raw_stats.get("project_cards", 0)),
                        "digest_count": int(raw_stats.get("digests", 0)),
                    },
                }

                digest_meta: Optional[Dict[str, Any]] = None
                if mode == "collect_and_summarize":
                    src_cnt = len(safe_collect["by_source"])
                    ev_cnt = safe_collect["collected_count"]
                    await self._emit_event(
                        job_id,
                        "collector.run",
                        "job.progress",
                        stage=f"已完成 {src_cnt} 个数据源增量采集（新增 {ev_cnt} 条），正在生成工作汇报...",
                    )
                    digest = await asyncio.to_thread(
                        engine.summarizer.summarize_date,
                        target_date,
                        use_llm,
                    )
                    digest_meta = {
                        "period_type": digest.period_type,
                        "period_key": digest.period_key,
                        "event_count": digest.event_count,
                        "updated_at": digest.updated_at,
                    }

                await self._notify_meta_update()
                await self._emit_event(
                    job_id,
                    "collector.run",
                    "job.done",
                    stage="采集与汇总完成" if mode == "collect_and_summarize" else "增量采集完成",
                    result={"collect": safe_collect, "digest_meta": digest_meta},
                )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                safe_err = redact_sensitive_text(redact_local_paths(str(exc)))
                await self._emit_event(
                    job_id,
                    "collector.run",
                    "job.error",
                    error=safe_err or "采集执行失败",
                )

        self._spawn_job(_worker())
        return {
            "ok": True,
            "data": {
                "job_id": job_id,
                "status": "running",
            },
        }

    async def _rpc_collector_note_add(self, params: Dict[str, Any]) -> Dict[str, Any]:
        text = str(params.get("text") or "").strip()
        if not text:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "随手记内容不能为空",
            }
        project_name = str(params.get("project_name") or "随手记").strip() or "随手记"
        raw_vis = str(params.get("visibility") or "private").strip().lower()
        visibility = raw_vis if raw_vis in ("private", "public") else "private"
        store = self._get_store()
        ev = await asyncio.to_thread(
            append_quick_note,
            store,
            text,
            project_name,
            visibility,
        )
        return {
            "ok": True,
            "data": {
                "event_id": ev.event_id,
                "project_name": ev.project_name,
                "title": ev.title,
                "created_at": ev.created_at,
            },
        }

    async def _rpc_collector_reports_get(self, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(params.get("kind") or "daily_public").strip()
        if kind not in ("daily_public", "daily_private", "weekly", "projects"):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "kind 必须是 daily_public / daily_private / weekly / projects",
            }
        if kind == "daily_private" and not self.allow_private_reads:
            return {
                "ok": False,
                "error_code": "PRIVACY_MODE_RESTRICTED",
                "error": _PRIVACY_RESTRICTED_DAILY_PRIVATE,
            }

        store = self._get_store()
        req_period = str(params.get("period_key") or "").strip()

        if kind in ("daily_public", "daily_private"):
            digests = await asyncio.to_thread(store.list_digests, "daily", 30)
            available = [d.period_key for d in digests]
            period_key = req_period or (available[0] if available else datetime.date.today().strftime("%Y-%m-%d"))
            digest = await asyncio.to_thread(store.get_digest, "daily", period_key)
            markdown = ""
            if digest is not None:
                markdown = digest.public_markdown if kind == "daily_public" else digest.private_markdown
            return {
                "ok": True,
                "data": {
                    "kind": kind,
                    "period_key": period_key,
                    "available_periods": available,
                    "markdown": markdown,
                },
            }

        if kind == "weekly":
            digests = await asyncio.to_thread(store.list_digests, "weekly", 20)
            available = [d.period_key for d in digests]
            if req_period:
                period_key = req_period
            elif available:
                period_key = available[0]
            else:
                y, w, _ = datetime.date.today().isocalendar()
                period_key = f"{y}-W{w:02d}"
            digest = await asyncio.to_thread(store.get_digest, "weekly", period_key)
            markdown = digest.public_markdown if digest is not None else ""
            return {
                "ok": True,
                "data": {
                    "kind": "weekly",
                    "period_key": period_key,
                    "available_periods": available,
                    "markdown": markdown,
                },
            }

        # kind == "projects"
        cards = await asyncio.to_thread(store.list_project_cards, None, 30)
        project_cards: List[Dict[str, Any]] = []
        md_lines: List[str] = []
        for c in cards:
            ws = self._fold(c.workspace_path)
            prog = redact_sensitive_text(redact_local_paths(c.progress_summary))
            dec = redact_sensitive_text(redact_local_paths(c.latest_decisions))
            blk = redact_sensitive_text(redact_local_paths(c.blockers))
            art = redact_sensitive_text(redact_local_paths(c.recent_artifacts))
            project_cards.append(
                {
                    "project_name": c.project_name,
                    "workspace_path": ws,
                    "status": c.status,
                    "progress_summary": prog,
                    "latest_decisions": dec,
                    "blockers": blk,
                    "recent_artifacts": art,
                    "visibility": c.visibility,
                    "last_event_at": c.last_event_at,
                    "updated_at": c.updated_at,
                }
            )
            md_lines.append(f"### {c.project_name} (`{c.status}`)")
            if prog:
                md_lines.append(f"- **进展**：{prog}")
            if dec and dec not in ("无", "暂无"):
                md_lines.append(f"- **结论**：{dec}")
            if blk and blk not in ("无", "暂无"):
                md_lines.append(f"- **卡点**：{blk}")
            if art:
                md_lines.append(f"- **产物**：{art}")
            md_lines.append("")

        return {
            "ok": True,
            "data": {
                "kind": "projects",
                "period_key": "all",
                "available_periods": ["all"],
                "markdown": "\n".join(md_lines).strip(),
                "project_cards": project_cards,
            },
        }

    async def _rpc_collector_curate_draft(self, params: Dict[str, Any]) -> Dict[str, Any]:
        date_str = str(params.get("target_date") or "").strip() or datetime.date.today().strftime("%Y-%m-%d")
        engine = self._get_engine()
        digest = await asyncio.to_thread(engine.store.get_digest, "daily", date_str)
        if digest is None:
            digest = await asyncio.to_thread(engine.summarizer.summarize_date, date_str, False)
        draft_path = await asyncio.to_thread(engine.curate_draft_from_digest, digest, date_str)
        preview = await asyncio.to_thread(draft_path.read_text, "utf-8", "replace")
        return {
            "ok": True,
            "data": {
                "draft_name": draft_path.name,
                "draft_preview": preview,
            },
        }

    async def _rpc_collector_qa_ask(self, params: Dict[str, Any]) -> Dict[str, Any]:
        question = str(params.get("question") or "").strip()
        if not question:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "问题不能为空",
            }
        scope = str(params.get("scope") or "colleague").strip().lower()
        if scope not in ("colleague", "owner"):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "scope 仅支持 colleague 或 owner",
            }
        if scope == "owner" and not self.allow_private_reads:
            return {
                "ok": False,
                "error_code": "PRIVACY_MODE_RESTRICTED",
                "error": _PRIVACY_RESTRICTED_OWNER_QA,
            }
        days = max(1, int(params.get("days") or 14))
        use_llm = bool(params.get("use_llm", True))
        job_id = f"cjob_{secrets.token_hex(6)}"

        async def _worker() -> None:
            try:
                stage_msg = (
                    "正在仅基于已确认公开沙盒文档（published/）检索回答..."
                    if scope == "colleague"
                    else "正在基于本地全量工作记忆库检索回答..."
                )
                await self._emit_event(job_id, "collector.qa.ask", "job.progress", stage=stage_msg)
                engine = self._get_engine()
                answer = await asyncio.to_thread(
                    engine.summarizer.answer_question,
                    question,
                    scope,
                    days,
                    use_llm,
                )
                await self._emit_event(
                    job_id,
                    "collector.qa.ask",
                    "job.done",
                    stage="问答完成",
                    result={
                        "question": question,
                        "scope": scope,
                        "answer": answer,
                    },
                )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                safe_err = redact_sensitive_text(redact_local_paths(str(exc)))
                await self._emit_event(
                    job_id,
                    "collector.qa.ask",
                    "job.error",
                    error=safe_err or "本地问答执行失败",
                )

        self._spawn_job(_worker())
        return {
            "ok": True,
            "data": {
                "job_id": job_id,
                "status": "running",
            },
        }

    async def _rpc_sandbox_list(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        mgr = self._get_sandbox()
        manifest = await asyncio.to_thread(mgr._load_manifest)
        files_map = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}

        drafts_out: List[Dict[str, Any]] = []
        for name in await asyncio.to_thread(mgr.list_drafts):
            p = mgr.drafts_dir / name
            try:
                st = p.stat()
                drafts_out.append({"name": name, "updated_at": float(st.st_mtime), "size": int(st.st_size)})
            except OSError:
                continue

        published_out: List[Dict[str, Any]] = []
        try:
            pub_root = mgr.published_dir.resolve(strict=True)
        except OSError:
            pub_root = mgr.published_dir

        for name in await asyncio.to_thread(mgr.list_published):
            p = mgr.published_dir / name
            entry = files_map.get(name) if isinstance(files_map.get(name), dict) else {}
            sha_ok = False
            try:
                resolved = p.resolve(strict=True)
                if resolved.is_relative_to(pub_root) and resolved.is_file():
                    expected = str(entry.get("sha256") or "").strip().lower()
                    if expected and _sha256_bytes(resolved.read_bytes()) == expected:
                        sha_ok = True
            except (OSError, ValueError):
                sha_ok = False
            published_out.append(
                {
                    "name": name,
                    "confirmed_at": str(entry.get("confirmed_at") or ""),
                    "confirmed_by": str(entry.get("confirmed_by") or ""),
                    "source": str(entry.get("source") or ""),
                    "sha256_ok": sha_ok,
                }
            )

        return {
            "ok": True,
            "data": {
                "drafts": drafts_out,
                "published": published_out,
                "has_policy": mgr.policy_path.is_file(),
            },
        }

    async def _rpc_sandbox_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(params.get("kind") or "").strip().lower()
        if kind not in ("draft", "published", "policy"):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMS",
                "error": "kind 必须是 draft / published / policy",
            }
        mgr = self._get_sandbox()
        rules = load_user_privacy_rules(self.config.privacy_file)

        if kind == "policy":
            name = "policy.md"
            content = (
                await asyncio.to_thread(mgr.policy_path.read_text, "utf-8", "replace")
                if mgr.policy_path.is_file()
                else ""
            )
        elif kind == "draft":
            raw_name = str(params.get("name") or "").strip()
            if not raw_name:
                return {"ok": False, "error_code": "INVALID_PARAMS", "error": "缺少文档名称 name"}
            name = _safe_md_name(raw_name)
            try:
                content = await asyncio.to_thread(mgr.read_draft, name)
            except FileNotFoundError:
                return {"ok": False, "error_code": "NOT_FOUND", "error": f"草稿不存在: {name}"}
        else:
            raw_name = str(params.get("name") or "").strip()
            if not raw_name:
                return {"ok": False, "error_code": "INVALID_PARAMS", "error": "缺少文档名称 name"}
            name = _safe_md_name(raw_name)
            target = mgr.published_dir / name
            if not target.is_file():
                return {"ok": False, "error_code": "NOT_FOUND", "error": f"已公开文档不存在: {name}"}
            content = await asyncio.to_thread(target.read_text, "utf-8", "replace")

        warnings = scan_privacy_warnings(content, rules)
        return {
            "ok": True,
            "data": {
                "kind": kind,
                "name": name,
                "content": content,
                "warnings": warnings,
            },
        }

    async def _rpc_sandbox_preview_sanitize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        content = str(params.get("content") or "")
        mgr = self._get_sandbox()
        clean_content, warnings = await asyncio.to_thread(mgr.sanitize_public_text, content)
        return {
            "ok": True,
            "data": {
                "clean_content": clean_content,
                "warnings": warnings,
                "changed": clean_content != content,
            },
        }

    async def _rpc_sandbox_publish(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raw_name = str(params.get("name") or "").strip()
        if not raw_name:
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "缺少文档名称 name"}
        mgr = self._get_sandbox()

        if "content" in params and params["content"] is not None:
            content = str(params["content"])
            source = str(params.get("source") or "manual").strip()
            if source not in ("draft_confirm", "manual"):
                source = "manual"
            _, warnings = await asyncio.to_thread(mgr.sanitize_public_text, content)
            target = await asyncio.to_thread(
                mgr.write_public,
                raw_name,
                content,
                source,
                "owner",
            )
        else:
            try:
                draft_text = await asyncio.to_thread(mgr.read_draft, raw_name)
            except FileNotFoundError:
                return {"ok": False, "error_code": "NOT_FOUND", "error": f"草稿不存在: {_safe_md_name(raw_name)}"}
            _, warnings = await asyncio.to_thread(mgr.sanitize_public_text, draft_text)
            target = await asyncio.to_thread(mgr.publish, raw_name, "owner")

        manifest = await asyncio.to_thread(mgr._load_manifest)
        entry = (manifest.get("files") or {}).get(target.name) or {}
        published_at = str(entry.get("confirmed_at") or _utc_now_iso())
        synced = await self._invoke_sync_summary()

        return {
            "ok": True,
            "data": {
                "name": target.name,
                "published_at": published_at,
                "warnings": warnings,
                "synced_cloud_summary": synced,
            },
        }

    async def _rpc_sandbox_revoke(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raw_name = str(params.get("name") or "").strip()
        if not raw_name:
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "缺少文档名称 name"}
        mgr = self._get_sandbox()
        safe_name = _safe_md_name(raw_name)
        removed = await asyncio.to_thread(mgr.revoke, safe_name, "owner")
        await self._invoke_sync_summary()
        return {
            "ok": True,
            "data": {
                "name": safe_name,
                "removed": bool(removed),
            },
        }

    async def _rpc_sandbox_policy_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if "content" not in params or params["content"] is None:
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "缺少参数 content"}
        content = str(params["content"])
        mgr = self._get_sandbox()
        await asyncio.to_thread(mgr.policy_path.write_text, content, "utf-8")
        return {
            "ok": True,
            "data": {
                "updated": True,
                "size": len(content.encode("utf-8")),
            },
        }
