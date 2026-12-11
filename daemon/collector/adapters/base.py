"""Base collector interface, incremental JSONL reader, timestamp normalization, and turn conversion."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from ..models import ActivityEvent, RawTurn
from ..privacy import (
    classify_initial_visibility,
    clean_prompt_text,
    is_internal_collector_turn,
    is_noise_turn,
    redact_sensitive_text,
)
from ..state_store import CollectorStateStore


def parse_timestamp(val: Any, fallback: float = 0.0) -> float:
    """Parse seconds, milliseconds, or ISO-8601 datetime strings into epoch seconds."""
    if val is None or val == "":
        return fallback
    if isinstance(val, (int, float)):
        num = float(val)
        if num <= 0:
            return fallback
        return num / 1000.0 if num > 1e11 else num
    s = str(val).strip()
    if not s:
        return fallback
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        num = float(s)
        return num / 1000.0 if num > 1e11 else num
    # Normalize ISO-8601 (handle trailing Z and >6 fractional digits on Python 3.10)
    iso = s.replace("Z", "+00:00").replace(" ", "T", 1)
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{2}:\d{2}|)$", iso)
    if m:
        frac = (m.group(2) + "000000")[:6]
        iso = f"{m.group(1)}.{frac}{m.group(3)}"
    try:
        dt = datetime.datetime.fromisoformat(iso)
        return dt.timestamp()
    except Exception:
        return fallback


def epoch_to_date(ts: float) -> str:
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except Exception:
        return datetime.date.today().strftime("%Y-%m-%d")


def epoch_to_iso(ts: float) -> str:
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def normalize_cwd(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith("file://"):
        parsed = urlparse(s)
        p = unquote(parsed.path)
        if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        s = p
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return os.path.normpath(s)


def derive_project_name(cwd: str, fallback: str = "general") -> str:
    """Derive a clean, consistent project grouping name from a working directory."""
    norm = normalize_cwd(cwd)
    if not norm:
        return fallback
    parts = [p for p in Path(norm).parts if p not in ("/", "\\") and not p.endswith(":\\")]
    low_parts = [p.lower() for p in parts]
    # Group Orca worktrees under parent repo name
    for idx in range(len(low_parts) - 2):
        if low_parts[idx] == "orca" and low_parts[idx + 1] == "workspaces":
            return parts[idx + 2]
    # Group .worktrees/<branch> under repo name
    for idx, seg in enumerate(low_parts):
        if seg == ".worktrees" and idx > 0:
            return parts[idx - 1]
    # Group dated WorkBuddy playground directories neatly
    if len(parts) >= 2 and low_parts[-2] == "workbuddy" and re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$", parts[-1]):
        return "WorkBuddy"
    # Skip temp/home/container-leaf noise
    name = Path(norm).name
    if name.lower() in ("workdir", "worktree", "workspace") and len(parts) >= 2:
        parent = parts[-2]
        m_cat = re.match(r"^([a-z]+-\d+)-[0-9a-f]{6,}$", parent, re.IGNORECASE)
        return m_cat.group(1).upper() if m_cat else parent
    home_name = Path.home().name.lower()
    if not name or name.lower() in ("temp", "tmp", home_name):
        return fallback
    return name


def open_sqlite_readonly(db_path: Path) -> Optional[sqlite3.Connection]:
    """Open a local SQLite database strictly in read-only mode."""
    if not db_path.is_file():
        return None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        return con
    except Exception:
        return None


def read_jsonl_incremental(
    file_path: Path,
    store: CollectorStateStore,
    source_key: str,
    start_from_zero: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """Read only complete newly appended JSON lines from file_path without locking writers."""
    if not file_path.is_file():
        return [], 0
    try:
        size = file_path.stat().st_size
    except OSError:
        return [], 0

    offset, _, _ = store.get_watermark(source_key)
    if start_from_zero or offset > size:
        offset = 0
    if offset == size:
        return [], offset

    records: List[Dict[str, Any]] = []
    new_offset = offset
    try:
        with file_path.open("rb") as fh:
            fh.seek(offset)
            while True:
                line = fh.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    # Partial trailing line still being written
                    break
                new_offset = fh.tell()
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        records.append(obj)
                except Exception:
                    continue
    except OSError:
        return [], offset
    return records, new_offset


def _clip(text: str, limit: int) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if len(t) <= limit:
        return t
    return t[: max(0, limit - 3)].rstrip() + "..."


def turn_to_event(
    turn: RawTurn,
    denied_patterns: Optional[Iterable[str]] = None,
    runtime_dir: Optional[Path] = None,
) -> Optional[ActivityEvent]:
    """Normalize, filter, redact, and convert a RawTurn into an ActivityEvent."""
    if turn.is_internal or is_internal_collector_turn(
        cwd=turn.cwd,
        user_text=turn.user_text,
        title=turn.session_title,
        runtime_dir=runtime_dir,
    ):
        return None

    clean_user = clean_prompt_text(turn.user_text)
    clean_assistant = clean_prompt_text(turn.assistant_text)
    if is_noise_turn(clean_user, clean_assistant, turn.tool_actions):
        return None

    visibility = classify_initial_visibility(
        cwd=turn.cwd,
        user_text=clean_user,
        assistant_text=clean_assistant,
        title=turn.session_title,
        denied_patterns=denied_patterns,
    )

    project = turn.project_name or derive_project_name(turn.cwd, fallback=turn.source_agent)
    raw_title = turn.session_title.strip() or _clip(clean_user, 90) or f"{turn.source_agent} 会话"
    title = redact_sensitive_text(_clip(raw_title, 120))

    summary_parts: List[str] = []
    if clean_user:
        summary_parts.append(f"诉求：{_clip(clean_user, 220)}")
    if turn.tool_actions:
        summary_parts.append(f"动作：{', '.join(turn.tool_actions[:8])}")
    if clean_assistant:
        summary_parts.append(f"结论：{_clip(clean_assistant, 280)}")
    summary = redact_sensitive_text(" | ".join(summary_parts))

    detail_lines: List[str] = []
    if clean_user:
        detail_lines.append(f"[User] {clean_user[:1200]}")
    if turn.tool_actions:
        detail_lines.append(f"[Tools] {', '.join(turn.tool_actions[:20])}")
    if clean_assistant:
        detail_lines.append(f"[Assistant] {clean_assistant[:1500]}")
    details = redact_sensitive_text("\n".join(detail_lines))

    ts = turn.timestamp or time.time()
    digest_key = hashlib.sha1(f"{turn.source_agent}|{turn.session_id}|{turn.turn_id}".encode("utf-8")).hexdigest()[:20]
    event_id = f"{turn.source_agent}:{digest_key}"

    return ActivityEvent(
        event_id=event_id,
        source_type="agent_session",
        source_agent=turn.source_agent,
        session_id=turn.session_id,
        project_name=project,
        workspace_path=normalize_cwd(turn.cwd),
        occurred_at=ts,
        occurred_date=epoch_to_date(ts),
        title=title,
        summary=summary,
        details=details,
        tool_actions=[redact_sensitive_text(a) for a in turn.tool_actions[:20]],
        visibility=visibility,
        raw_ref=turn.raw_ref,
        summarized=False,
        created_at=time.time(),
    )


class BaseCollector:
    """Interface for all local data collectors."""

    source_name: str = "base"

    def __init__(
        self,
        home: Optional[Path] = None,
        denied_patterns: Optional[List[str]] = None,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        self.home = home or Path.home()
        self.denied_patterns = denied_patterns
        self.runtime_dir = runtime_dir

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        raise NotImplementedError
