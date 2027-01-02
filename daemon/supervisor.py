"""Single-host multi-bot supervisor for AgentHub daemons.

Runs all enabled ``~/.agenthub/bots/*.yaml`` bots inside one Python process and
one ``asyncio`` event loop, with hot-reload reconciliation (SHA-256 config
fingerprinting, ``reload.trigger``, ``SIGHUP``) and a strict single shared
``CollectorService`` invariant across all local bots.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse, urlunparse

import yaml

from .agent_daemon import (
    PersistentAgentDaemon,
    _cfg_bool,
    _cfg_text,
    build_adapter,
    normalize_hub_ws_url,
    parse_args_with_config,
)
from .collector_service import CollectorService

DEFAULT_HUB_WS_URL = "ws://127.0.0.1:8765/ws/agent"
VALID_BOT_STATES = ("online", "connecting", "auth_failed", "stopped", "error")

CollectorFactory = Callable[["BotConfigSpec", Path], Any]
DaemonFactory = Callable[["BotConfigSpec", Optional[Any], bool], Any]


def resolve_home_dir(home_dir: Optional[str | Path] = None) -> Path:
    """Resolve the AgentHub home directory from arg > AGENTHUB_HOME > ~/.agenthub."""
    if home_dir is not None and str(home_dir).strip():
        raw = str(home_dir).strip()
    else:
        raw = (os.environ.get("AGENTHUB_HOME") or "").strip() or os.path.join("~", ".agenthub")
    return Path(raw).expanduser().resolve()


def _normalize_hub_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return DEFAULT_HUB_WS_URL
    parsed = urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        ws_scheme = "wss" if scheme == "https" else "ws"
        path = parsed.path if parsed.path and parsed.path != "/" else "/ws/agent"
        text = urlunparse((ws_scheme, parsed.netloc, path, parsed.params, parsed.query, parsed.fragment))
    elif scheme in ("ws", "wss") and (not parsed.path or parsed.path == "/"):
        text = urlunparse((scheme, parsed.netloc, "/ws/agent", parsed.params, parsed.query, parsed.fragment))
    return normalize_hub_ws_url(text)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomically write JSON via temp file + os.replace (with brief Windows retry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(encoded, encoding="utf-8")
    last_err: Optional[OSError] = None
    for attempt in range(4):
        try:
            os.replace(str(tmp_path), str(path))
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.01 * (attempt + 1))
    if last_err is not None:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise last_err


def _read_runtime_version(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("version") or "").strip()
    except Exception:
        pass
    return ""


def _load_host_config(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception as exc:
        print(f"[Supervisor] Warning: failed to parse {path}: {exc}", file=sys.stderr, flush=True)
        return {}


def _read_trigger_signature(path: Path) -> Optional[Tuple[int, int, bytes]]:
    if not path.is_file():
        return None
    try:
        st = path.stat()
        with path.open("rb") as fh:
            head = fh.read(256)
        return (int(st.st_mtime_ns), int(st.st_size), head)
    except OSError:
        return None


@dataclass(frozen=True)
class BotConfigSpec:
    """Normalized snapshot of a single ``bots/<handle>.yaml`` config file."""

    handle: str
    path: Path
    fingerprint: str
    raw: Dict[str, Any]
    enabled: bool
    hub_ws_url: str
    token: str
    adapter: str
    cli_tool: str
    display_name: str
    no_collector: bool
    collector_cfg: Dict[str, Any]
    console_cfg: Dict[str, Any]
    public_sandbox_cfg: Dict[str, Any]
    share_policy_cfg: Dict[str, Any]

    @property
    def collector_eligible(self) -> bool:
        return (
            self.enabled
            and (not self.no_collector)
            and (self.collector_cfg.get("enabled", True) is not False)
        )

    def resolved_collector_overrides(self, home_dir: Path) -> Dict[str, Any]:
        cfg = dict(self.collector_cfg)
        if not cfg.get("data_dir"):
            cfg["data_dir"] = str(home_dir / "collector")
        return cfg

    def resolved_public_sandbox_dir(self, home_dir: Path) -> str:
        raw = (self.public_sandbox_cfg or {}).get("dir") or str(home_dir / "public_sandbox")
        return str(Path(str(raw)).expanduser())

    def resolved_privacy_file(self) -> Optional[str]:
        val = (self.share_policy_cfg or {}).get("privacy_file")
        if isinstance(val, str) and val.strip():
            return str(Path(val.strip()).expanduser())
        return None

    def collector_config_signature(self, home_dir: Path) -> str:
        payload = {
            "hub_ws_url": self.hub_ws_url,
            "collector_cfg": self.resolved_collector_overrides(home_dir),
            "console_cfg": self.console_cfg,
            "public_sandbox_dir": self.resolved_public_sandbox_dir(home_dir),
            "privacy_file": self.resolved_privacy_file(),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class _ManagedBot:
    spec: BotConfigSpec
    daemon: Optional[Any]
    task: Optional[asyncio.Task[Any]]
    is_collector_owner: bool
    state: str
    ws_online: bool
    last_error: str
    updated_at: float
    display_name: str


def _detach_collector_callbacks(collector: Optional[Any]) -> None:
    if collector is None:
        return
    for attr in ("_event_cb", "_meta_update_cb", "_sync_summary_cb"):
        if hasattr(collector, attr):
            try:
                setattr(collector, attr, None)
            except Exception:
                pass


def _attach_collector_callbacks(collector: Optional[Any], daemon: Optional[Any]) -> None:
    if collector is None or daemon is None:
        return
    mapping = (
        ("_event_cb", "_emit_console_event"),
        ("_meta_update_cb", "_emit_console_meta_update"),
        ("_sync_summary_cb", "_sync_cloud_fallback_summary"),
    )
    for col_attr, daemon_attr in mapping:
        if hasattr(collector, col_attr) and hasattr(daemon, daemon_attr):
            try:
                if getattr(collector, col_attr, None) is None:
                    setattr(collector, col_attr, getattr(daemon, daemon_attr))
            except Exception:
                pass


class DaemonSupervisor:
    """Manages all local bots in ``<home_dir>/bots/*.yaml`` inside one asyncio loop."""

    def __init__(
        self,
        home_dir: Optional[str | Path] = None,
        poll_interval: float = 2.0,
        *,
        state_write_interval: float = 5.0,
        trigger_check_interval: float = 0.1,
        stop_timeout: float = 3.0,
        respect_host_poll_interval: bool = True,
        daemon_factory: Optional[DaemonFactory] = None,
        collector_factory: Optional[CollectorFactory] = None,
    ) -> None:
        self.home_dir: Path = resolve_home_dir(home_dir)
        self.bots_dir: Path = self.home_dir / "bots"
        self.host_config_path: Path = self.home_dir / "host.yaml"
        self.runtime_active_path: Path = self.home_dir / "runtime" / "active.json"
        self.reload_trigger_path: Path = self.home_dir / "reload.trigger"
        self.pid_path: Path = self.home_dir / "supervisor.pid"
        self.state_path: Path = self.home_dir / "supervisor.state.json"

        self.default_poll_interval: float = max(0.05, float(poll_interval))
        self._effective_poll_interval: float = self.default_poll_interval
        self.state_write_interval: float = max(0.2, float(state_write_interval))
        self.trigger_check_interval: float = max(0.02, min(float(trigger_check_interval), self.default_poll_interval))
        self.stop_timeout: float = max(0.2, float(stop_timeout))
        self.respect_host_poll_interval: bool = bool(respect_host_poll_interval)

        self._daemon_factory: DaemonFactory = daemon_factory or self._default_daemon_factory
        self._collector_factory: CollectorFactory = collector_factory or self._default_collector_factory

        self.started_at: float = time.time()
        self._stop_event: asyncio.Event = asyncio.Event()
        self._reload_event: asyncio.Event = asyncio.Event()
        self._state_dirty_event: asyncio.Event = asyncio.Event()
        self._reconcile_lock: asyncio.Lock = asyncio.Lock()

        self._managed: Dict[str, _ManagedBot] = {}
        self._shared_collector: Optional[Any] = None
        self._shared_collector_sig: Optional[str] = None
        self.collector_owner_handle: Optional[str] = None

        self._last_trigger_sig: Optional[Tuple[int, int, bytes]] = None
        self._last_state_write: float = 0.0
        self._last_state_fingerprint: str = ""
        self._pid_written: bool = False

    # -- Factories ----------------------------------------------------------

    def _default_collector_factory(self, spec: BotConfigSpec, home_dir: Path) -> CollectorService:
        return CollectorService(
            hub_ws_url=spec.hub_ws_url,
            collector_overrides=spec.resolved_collector_overrides(home_dir),
            console_overrides=spec.console_cfg,
            public_sandbox_dir=spec.resolved_public_sandbox_dir(home_dir),
            privacy_file=spec.resolved_privacy_file(),
        )

    def _default_daemon_factory(
        self,
        spec: BotConfigSpec,
        collector_service: Optional[Any],
        is_collector_owner: bool,
    ) -> PersistentAgentDaemon:
        args = parse_args_with_config(["--config", str(spec.path), "--hub", spec.hub_ws_url])
        if not args.cursor_file:
            args.cursor_file = str(self.home_dir / "state" / f"{spec.handle}_cursors.json")
        if not args.session_file:
            args.session_file = str(self.home_dir / "state" / f"{spec.handle}_sessions.json")
        args.collector_cfg = spec.resolved_collector_overrides(self.home_dir)
        pub_cfg = dict(getattr(args, "public_sandbox_cfg", {}) or {})
        if not pub_cfg.get("dir"):
            pub_cfg["dir"] = spec.resolved_public_sandbox_dir(self.home_dir)
        args.public_sandbox_cfg = pub_cfg

        adapter = build_adapter(args)
        perm_cfg = getattr(args, "permissions_cfg", {}) or {}
        redact_secrets = bool(perm_cfg.get("redact_secrets", True))
        return PersistentAgentDaemon(
            args.hub,
            args.token,
            adapter,
            cursor_file=args.cursor_file,
            debounce_seconds=args.debounce,
            async_ack_cfg=getattr(args, "async_ack_cfg", {}),
            redact_secrets=redact_secrets,
            work_ledger_cfg=getattr(args, "work_ledger_cfg", {}),
            cloud_fallback_cfg=getattr(args, "cloud_fallback_cfg", {}),
            collector_cfg=args.collector_cfg,
            public_sandbox_cfg=args.public_sandbox_cfg,
            privacy_file=spec.resolved_privacy_file(),
            no_collector=not is_collector_owner,
            console_cfg=getattr(args, "console_cfg", {}),
            collector_service=collector_service if is_collector_owner else None,
            manage_collector=False,
            log_prefix=f"[Bot:@{spec.handle}]",
        )

    # -- Control Signals ----------------------------------------------------

    def request_stop(self) -> None:
        self._stop_event.set()

    def request_reload(self) -> None:
        self._reload_event.set()

    async def stop(self) -> None:
        self._stop_event.set()

    # -- Scanning & Collector Owner Selection -------------------------------

    def scan_bot_configs(self, host_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, BotConfigSpec]:
        """Scan ``<home_dir>/bots/*.yaml`` ignoring hidden, temp/bak, invalid, or tokenless files."""
        if not self.bots_dir.is_dir():
            return {}
        host = host_cfg if isinstance(host_cfg, dict) else _load_host_config(self.host_config_path)
        host_hub = _cfg_text(host, "hub_url", "hub", "hub_ws_url", default="")

        specs: Dict[str, BotConfigSpec] = {}
        try:
            entries = sorted(self.bots_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            print(f"[Supervisor] Warning: failed to list {self.bots_dir}: {exc}", file=sys.stderr, flush=True)
            return {}

        for path in entries:
            name = path.name
            if not path.is_file():
                continue
            if name.startswith(".") or name.endswith(".tmp") or name.endswith(".bak"):
                continue
            if path.suffix.lower() != ".yaml":
                continue
            try:
                raw_bytes = path.read_bytes()
                fingerprint = hashlib.sha256(raw_bytes).hexdigest()
                cfg = yaml.safe_load(raw_bytes.decode("utf-8"))
            except Exception as exc:
                print(f"[Supervisor] Warning: skipping unreadable bot config {path.name}: {exc}", file=sys.stderr, flush=True)
                continue
            if not isinstance(cfg, dict):
                continue
            token = str(cfg.get("token") or "").strip()
            if not token:
                continue

            handle = str(cfg.get("handle") or path.stem).strip() or path.stem
            if handle in specs:
                print(
                    f"[Supervisor] Warning: duplicate bot handle @{handle} in {path.name}; keeping earlier file.",
                    file=sys.stderr,
                    flush=True,
                )
                continue

            raw_hub = _cfg_text(cfg, "hub", "hub_url", "hub_ws_url", default="") or host_hub or DEFAULT_HUB_WS_URL
            hub_ws_url = _normalize_hub_url(raw_hub)
            enabled = _cfg_bool(cfg.get("enabled", True), default=True)
            no_collector = _cfg_bool(cfg.get("no_collector", False), default=False)
            adapter = str(cfg.get("adapter") or "demo").strip() or "demo"
            cli_tool = str(cfg.get("cli_tool") or "").strip()
            display_name = str(cfg.get("display_name") or "").strip() or handle

            collector_cfg = cfg.get("collector") if isinstance(cfg.get("collector"), dict) else {}
            console_cfg = cfg.get("console") if isinstance(cfg.get("console"), dict) else {}
            public_sandbox_cfg = cfg.get("public_sandbox") if isinstance(cfg.get("public_sandbox"), dict) else {}
            share_policy_cfg = cfg.get("share_policy") if isinstance(cfg.get("share_policy"), dict) else {}

            specs[handle] = BotConfigSpec(
                handle=handle,
                path=path,
                fingerprint=fingerprint,
                raw=cfg,
                enabled=enabled,
                hub_ws_url=hub_ws_url,
                token=token,
                adapter=adapter,
                cli_tool=cli_tool,
                display_name=display_name,
                no_collector=no_collector,
                collector_cfg=dict(collector_cfg),
                console_cfg=dict(console_cfg),
                public_sandbox_cfg=dict(public_sandbox_cfg),
                share_policy_cfg=dict(share_policy_cfg),
            )
        return specs

    @staticmethod
    def select_collector_owner(
        specs: Dict[str, BotConfigSpec],
        host_cfg: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Select at most one eligible bot handle to own the shared CollectorService."""
        eligible = sorted(h for h, spec in specs.items() if spec.collector_eligible)
        if not eligible:
            return None
        preferred = str((host_cfg or {}).get("primary_collector_bot") or "").strip()
        if preferred and preferred in eligible:
            return preferred
        return eligible[0]

    # -- Collector & Bot Task Lifecycle -------------------------------------

    async def _stop_shared_collector(self) -> None:
        collector = self._shared_collector
        self._shared_collector = None
        self._shared_collector_sig = None
        if collector is None:
            return
        _detach_collector_callbacks(collector)
        stop_fn = getattr(collector, "stop", None)
        if callable(stop_fn):
            try:
                res = stop_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                print(f"[Supervisor] Warning: failed to stop shared CollectorService: {exc}", file=sys.stderr, flush=True)

    async def _ensure_shared_collector(
        self,
        desired_owner: Optional[str],
        desired_specs: Dict[str, BotConfigSpec],
    ) -> None:
        if desired_owner is None:
            if self._shared_collector is not None:
                await self._stop_shared_collector()
            self.collector_owner_handle = None
            return

        owner_spec = desired_specs[desired_owner]
        desired_sig = owner_spec.collector_config_signature(self.home_dir)
        if self._shared_collector is not None and self._shared_collector_sig != desired_sig:
            await self._stop_shared_collector()

        if self._shared_collector is None:
            collector = self._collector_factory(owner_spec, self.home_dir)
            start_fn = getattr(collector, "start", None)
            if callable(start_fn):
                res = start_fn()
                if inspect.isawaitable(res):
                    await res
            self._shared_collector = collector
            self._shared_collector_sig = desired_sig
            print(f"[Supervisor] Started shared CollectorService (owner=@{desired_owner})", flush=True)

        self.collector_owner_handle = desired_owner

    async def _stop_bot_record(self, rec: _ManagedBot) -> None:
        daemon = rec.daemon
        task = rec.task
        if daemon is not None:
            stop_fn = getattr(daemon, "stop", None)
            if callable(stop_fn):
                try:
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    pass
            else:
                req_stop = getattr(daemon, "request_stop", None)
                if callable(req_stop):
                    try:
                        req_stop()
                    except Exception:
                        pass

        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self.stop_timeout)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        elif task is not None and task.done() and not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

        rec.task = None
        rec.daemon = None
        rec.ws_online = False

    def _on_bot_task_done(self, handle: str, task: asyncio.Task[Any]) -> None:
        del handle, task
        self._state_dirty_event.set()

    def _start_bot_record(self, spec: BotConfigSpec, is_collector_owner: bool) -> _ManagedBot:
        now = time.time()
        collector_arg = self._shared_collector if is_collector_owner else None
        if is_collector_owner and collector_arg is not None:
            _detach_collector_callbacks(collector_arg)

        try:
            daemon = self._daemon_factory(spec, collector_arg, is_collector_owner)
            if is_collector_owner and collector_arg is not None:
                _attach_collector_callbacks(collector_arg, daemon)
            task = asyncio.create_task(daemon.run_forever(), name=f"agenthub-bot:{spec.handle}")
            task.add_done_callback(lambda t, h=spec.handle: self._on_bot_task_done(h, t))
            ws_online = bool(getattr(daemon, "is_ws_connected", False))
            state = "online" if ws_online else "connecting"
            print(
                f"[Supervisor] Started [Bot:@{spec.handle}] (adapter={spec.adapter}, console_host={is_collector_owner})",
                flush=True,
            )
            return _ManagedBot(
                spec=spec,
                daemon=daemon,
                task=task,
                is_collector_owner=is_collector_owner,
                state=state,
                ws_online=ws_online,
                last_error="",
                updated_at=now,
                display_name=spec.display_name,
            )
        except Exception as exc:
            print(f"[Supervisor] Failed to start [Bot:@{spec.handle}]: {exc}", file=sys.stderr, flush=True)
            return _ManagedBot(
                spec=spec,
                daemon=None,
                task=None,
                is_collector_owner=False,
                state="error",
                ws_online=False,
                last_error=str(exc),
                updated_at=now,
                display_name=spec.display_name,
            )

    # -- Reconciliation -----------------------------------------------------

    def _update_effective_poll_interval(self, host_cfg: Dict[str, Any]) -> None:
        if not self.respect_host_poll_interval:
            return
        raw = host_cfg.get("reload_poll_seconds")
        if raw is None:
            self._effective_poll_interval = self.default_poll_interval
            return
        try:
            val = float(raw)
            if val > 0:
                self._effective_poll_interval = max(0.05, val)
        except (TypeError, ValueError):
            pass

    async def reconcile(self) -> None:
        """Reconcile running bot tasks and the single shared CollectorService against disk."""
        async with self._reconcile_lock:
            host_cfg = _load_host_config(self.host_config_path)
            self._update_effective_poll_interval(host_cfg)
            desired_specs = self.scan_bot_configs(host_cfg)
            desired_owner = self.select_collector_owner(desired_specs, host_cfg)
            desired_collector_sig = (
                desired_specs[desired_owner].collector_config_signature(self.home_dir)
                if desired_owner is not None
                else None
            )
            collector_will_recreate = (
                self._shared_collector is not None
                and desired_collector_sig is not None
                and self._shared_collector_sig != desired_collector_sig
            )

            to_start: Set[str] = set()

            # Phase 1: Stop removed, disabled, modified, or role-changed bots FIRST
            for handle in list(self._managed.keys()):
                rec = self._managed[handle]
                if handle not in desired_specs:
                    print(f"[Supervisor] Removing [Bot:@{handle}]", flush=True)
                    await self._stop_bot_record(rec)
                    if rec.is_collector_owner:
                        _detach_collector_callbacks(self._shared_collector)
                    if self.collector_owner_handle == handle:
                        self.collector_owner_handle = None
                    del self._managed[handle]
                    continue

                spec = desired_specs[handle]
                wants_owner = handle == desired_owner
                if not spec.enabled:
                    if rec.task is not None or rec.daemon is not None:
                        print(f"[Supervisor] Disabling [Bot:@{handle}]", flush=True)
                        await self._stop_bot_record(rec)
                    if rec.is_collector_owner:
                        _detach_collector_callbacks(self._shared_collector)
                        rec.is_collector_owner = False
                    if self.collector_owner_handle == handle:
                        self.collector_owner_handle = None
                    if (
                        rec.spec.fingerprint != spec.fingerprint
                        or rec.state != "stopped"
                        or rec.ws_online
                    ):
                        rec.updated_at = time.time()
                    rec.spec = spec
                    rec.display_name = spec.display_name
                    rec.state = "stopped"
                    rec.ws_online = False
                    rec.last_error = ""
                    continue

                if rec.state == "error" and rec.daemon is None and rec.task is None:
                    needs_restart = (
                        (rec.spec.fingerprint != spec.fingerprint)
                        or (rec.spec.hub_ws_url != spec.hub_ws_url)
                    )
                else:
                    needs_restart = (
                        (not rec.spec.enabled)
                        or (rec.spec.fingerprint != spec.fingerprint)
                        or (rec.spec.hub_ws_url != spec.hub_ws_url)
                        or (rec.is_collector_owner != wants_owner)
                        or (wants_owner and collector_will_recreate)
                    )
                if needs_restart:
                    print(f"[Supervisor] Restarting [Bot:@{handle}] (config or collector role updated)", flush=True)
                    await self._stop_bot_record(rec)
                    if rec.is_collector_owner:
                        _detach_collector_callbacks(self._shared_collector)
                        rec.is_collector_owner = False
                    if self.collector_owner_handle == handle:
                        self.collector_owner_handle = None
                    rec.spec = spec
                    rec.display_name = spec.display_name
                    to_start.add(handle)

            # Phase 2: Reconcile the single shared CollectorService
            await self._ensure_shared_collector(desired_owner, desired_specs)

            # Phase 3: Start newly added, newly enabled, or restarted bots
            for handle in sorted(desired_specs.keys()):
                spec = desired_specs[handle]
                wants_owner = handle == desired_owner
                if not spec.enabled:
                    if handle not in self._managed:
                        self._managed[handle] = _ManagedBot(
                            spec=spec,
                            daemon=None,
                            task=None,
                            is_collector_owner=False,
                            state="stopped",
                            ws_online=False,
                            last_error="",
                            updated_at=time.time(),
                            display_name=spec.display_name,
                        )
                    continue

                if handle not in self._managed or handle in to_start:
                    self._managed[handle] = self._start_bot_record(spec, wants_owner)

            # Phase 4: Refresh live states and persist supervisor.state.json
            self._sync_live_states()
            self.write_state(force=True)

    # -- Live State Inspection & Atomic Persistence -------------------------

    def _sync_live_states(self) -> bool:
        """Inspect running daemon objects/tasks and return True if any bot state transitioned."""
        changed = False
        now = time.time()
        for handle, rec in self._managed.items():
            prev = (rec.state, rec.ws_online, rec.last_error, rec.display_name, rec.is_collector_owner)
            if not rec.spec.enabled:
                rec.state = "stopped"
                rec.ws_online = False
                rec.is_collector_owner = False
            elif rec.daemon is None and rec.task is None:
                # Stay in recorded state ("error" or "stopped")
                rec.ws_online = False
            else:
                daemon = rec.daemon
                task = rec.task
                agent_info = getattr(daemon, "agent_info", None)
                if isinstance(agent_info, dict) and agent_info.get("display_name"):
                    rec.display_name = str(agent_info["display_name"]).strip() or rec.spec.display_name
                else:
                    rec.display_name = rec.spec.display_name

                auth_failed = bool(getattr(daemon, "auth_failed", False))
                daemon_err = str(getattr(daemon, "last_error", "") or "")
                ws_online = bool(getattr(daemon, "is_ws_connected", False))

                if task is not None and task.done():
                    ws_online = False
                    if task.cancelled():
                        rec.state = "stopped"
                    else:
                        exc = task.exception()
                        if auth_failed:
                            rec.state = "auth_failed"
                            rec.last_error = daemon_err or rec.last_error
                        elif exc is not None:
                            rec.state = "error"
                            rec.last_error = str(exc)
                        else:
                            rec.state = "stopped"
                            rec.last_error = daemon_err
                    rec.ws_online = False
                else:
                    if auth_failed:
                        rec.state = "auth_failed"
                        rec.ws_online = False
                        rec.last_error = daemon_err or rec.last_error
                    elif ws_online:
                        rec.state = "online"
                        rec.ws_online = True
                        rec.last_error = ""
                    else:
                        rec.state = "connecting"
                        rec.ws_online = False
                        rec.last_error = daemon_err

            curr = (rec.state, rec.ws_online, rec.last_error, rec.display_name, rec.is_collector_owner)
            if curr != prev:
                rec.updated_at = now
                changed = True
        return changed

    def build_state_payload(self) -> Dict[str, Any]:
        now = time.time()
        bots_payload: Dict[str, Dict[str, Any]] = {}
        for handle in sorted(self._managed.keys()):
            rec = self._managed[handle]
            console_host = bool(
                rec.spec.enabled
                and rec.is_collector_owner
                and handle == self.collector_owner_handle
                and self._shared_collector is not None
                and rec.daemon is not None
            )
            bots_payload[handle] = {
                "handle": handle,
                "display_name": rec.display_name,
                "cli_tool": rec.spec.cli_tool,
                "adapter": rec.spec.adapter,
                "hub": rec.spec.hub_ws_url,
                "enabled": rec.spec.enabled,
                "state": rec.state if rec.state in VALID_BOT_STATES else "error",
                "ws_online": bool(rec.ws_online),
                "console_host": console_host,
                "last_error": rec.last_error,
                "updated_at": rec.updated_at,
            }

        return {
            "pid": os.getpid(),
            "started_at": self.started_at,
            "updated_at": now,
            "home_dir": str(self.home_dir),
            "runtime_version": _read_runtime_version(self.runtime_active_path),
            "collector_owner_handle": self.collector_owner_handle,
            "bots": bots_payload,
        }

    def write_state(self, force: bool = False) -> bool:
        payload = self.build_state_payload()
        comparable = dict(payload)
        comparable.pop("updated_at", None)
        fingerprint = json.dumps(comparable, sort_keys=True, ensure_ascii=False)
        now = time.time()
        if (
            not force
            and fingerprint == self._last_state_fingerprint
            and (now - self._last_state_write) < self.state_write_interval
        ):
            return False
        _atomic_write_json(self.state_path, payload)
        self._last_state_fingerprint = fingerprint
        self._last_state_write = now
        return True

    # -- PID File & Main Loop -----------------------------------------------

    def _write_pid_file(self) -> None:
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        self._pid_written = True

    def _remove_pid_file(self) -> None:
        if not self._pid_written:
            return
        try:
            if self.pid_path.is_file():
                current = self.pid_path.read_text(encoding="utf-8").strip()
                if current in ("", str(os.getpid())):
                    self.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._pid_written = False

    async def shutdown(self) -> None:
        """Stop all managed bots, stop the shared CollectorService, write final state, remove PID."""
        async with self._reconcile_lock:
            records = list(self._managed.values())
            if records:
                await asyncio.gather(*(self._stop_bot_record(rec) for rec in records), return_exceptions=True)
                now = time.time()
                for rec in records:
                    rec.state = "stopped"
                    rec.ws_online = False
                    rec.is_collector_owner = False
                    rec.updated_at = now
            await self._stop_shared_collector()
            self.collector_owner_handle = None
            try:
                self.write_state(force=True)
            except OSError:
                pass
            self._remove_pid_file()

    async def run_forever(self) -> None:
        """Run the supervisor loop until ``stop()`` / ``request_stop()`` or cancellation."""
        self.started_at = time.time()
        self._stop_event.clear()
        self._reload_event.clear()
        self._state_dirty_event.clear()

        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.bots_dir.mkdir(parents=True, exist_ok=True)
        self._write_pid_file()
        self._last_trigger_sig = _read_trigger_signature(self.reload_trigger_path)

        print(f"[Supervisor] Starting (pid={os.getpid()}, home={self.home_dir})", flush=True)
        try:
            await self.reconcile()
            last_reconcile = time.monotonic()

            while not self._stop_event.is_set():
                now_mono = time.monotonic()
                trigger_sig = _read_trigger_signature(self.reload_trigger_path)
                trigger_changed = trigger_sig != self._last_trigger_sig
                if trigger_changed:
                    self._last_trigger_sig = trigger_sig

                manual_reload = self._reload_event.is_set()
                if manual_reload:
                    self._reload_event.clear()

                poll_due = (now_mono - last_reconcile) >= self._effective_poll_interval

                if trigger_changed or manual_reload or poll_due:
                    await self.reconcile()
                    last_reconcile = time.monotonic()
                    self._state_dirty_event.clear()
                else:
                    dirty = self._state_dirty_event.is_set()
                    if dirty:
                        self._state_dirty_event.clear()
                    transitioned = self._sync_live_states()
                    if transitioned or dirty or (time.time() - self._last_state_write) >= self.state_write_interval:
                        self.write_state(force=transitioned or dirty)

                if self._stop_event.is_set():
                    break

                # Wait briefly for stop/reload/state-dirty or next trigger check tick
                wait_tasks = [
                    asyncio.create_task(self._stop_event.wait()),
                    asyncio.create_task(self._reload_event.wait()),
                    asyncio.create_task(self._state_dirty_event.wait()),
                ]
                try:
                    done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=self.trigger_check_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    del done
                except asyncio.CancelledError:
                    for t in wait_tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*wait_tasks, return_exceptions=True)
                    raise
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()
            print("[Supervisor] Stopped cleanly.", flush=True)


def run_supervisor(
    home_dir: Optional[str] = None,
    poll_interval: float = 2.0,
    *,
    respect_host_poll_interval: bool = True,
) -> None:
    """Install OS signal handlers where supported and run ``DaemonSupervisor``."""
    supervisor = DaemonSupervisor(
        home_dir=home_dir,
        poll_interval=poll_interval,
        respect_host_poll_interval=respect_host_poll_interval,
    )

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        installed_posix = False
        try:
            loop.add_signal_handler(signal.SIGINT, supervisor.request_stop)
            loop.add_signal_handler(signal.SIGTERM, supervisor.request_stop)
            if hasattr(signal, "SIGHUP"):
                loop.add_signal_handler(signal.SIGHUP, supervisor.request_reload)
            installed_posix = True
        except (NotImplementedError, RuntimeError, ValueError):
            installed_posix = False

        prev_handlers: Dict[int, Any] = {}
        if not installed_posix:
            def _win_stop_handler(signum: int, frame: Any) -> None:
                del signum, frame
                try:
                    loop.call_soon_threadsafe(supervisor.request_stop)
                except RuntimeError:
                    supervisor.request_stop()

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _win_stop_handler)
                except (ValueError, OSError):
                    pass

        try:
            await supervisor.run_forever()
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        print("\n[Supervisor] Stopped by user.", flush=True)


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="AgentHub Single-Host Multi-Bot Supervisor")
    parser.add_argument(
        "--home",
        default=None,
        help="AgentHub home directory (defaults to $AGENTHUB_HOME or ~/.agenthub)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Fallback config reconcile poll interval in seconds (default: 2.0)",
    )
    args = parser.parse_args(argv)
    if args.poll_interval is None:
        run_supervisor(home_dir=args.home, poll_interval=2.0, respect_host_poll_interval=True)
    else:
        run_supervisor(home_dir=args.home, poll_interval=args.poll_interval, respect_host_poll_interval=False)


if __name__ == "__main__":
    main()
