"""Collectors for Claude Code, WorkBuddy, and CodeBuddy local session logs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..models import ActivityEvent, RawTurn
from ..state_store import CollectorStateStore
from .base import (
    BaseCollector,
    epoch_to_iso,
    normalize_cwd,
    open_sqlite_readonly,
    parse_timestamp,
    read_jsonl_incremental,
    turn_to_event,
)


def _summarize_tool_use(name: str, inp: Any) -> str:
    label = (name or "tool").strip()
    if isinstance(inp, dict):
        for key in ("file_path", "path", "TargetFile", "command", "CommandLine", "pattern", "query"):
            val = inp.get(key)
            if val:
                s = str(val).strip().replace("\n", " ")
                if len(s) > 48:
                    s = s[:45] + "..."
                return f"{label}({s})"
    return label


def _extract_claude_content(content: Any) -> Tuple[str, List[str], bool]:
    """Return (text, tool_actions, is_tool_result_only)."""
    if isinstance(content, str):
        return content.strip(), [], False
    if not isinstance(content, list):
        return "", [], False

    texts: List[str] = []
    tools: List[str] = []
    has_tool_result = False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("text", "input_text", "output_text"):
            txt = str(block.get("text") or "").strip()
            if txt:
                texts.append(txt)
        elif btype == "tool_use":
            tools.append(_summarize_tool_use(str(block.get("name") or "tool"), block.get("input")))
        elif btype == "tool_result":
            has_tool_result = True
    is_tr_only = has_tool_result and not texts and not tools
    return "\n".join(texts).strip(), tools, is_tr_only


class ClaudeCodeCollector(BaseCollector):
    source_name = "claude"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        proj_root = self.home / ".claude" / "projects"
        if not proj_root.is_dir():
            return []

        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float, Dict[str, Any]]] = []

        for jsonl_file in proj_root.rglob("*.jsonl"):
            if "subagents" in jsonl_file.parts:
                continue
            try:
                mtime = jsonl_file.stat().st_mtime
            except OSError:
                continue
            wm_key = f"claude:file:{jsonl_file.as_posix()}"
            prev_offset, _, wm_extra = store.get_watermark(wm_key)
            if prev_offset == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                continue

            records, new_offset = read_jsonl_incremental(jsonl_file, store, wm_key)
            if not records:
                continue

            turns, new_extra = self._parse_records(records, jsonl_file, since_ts, initial_meta=wm_extra)
            for t in turns:
                ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                if ev:
                    events.append(ev)
            pending_watermarks.append((wm_key, new_offset, mtime, new_extra))

        if events:
            store.upsert_events(events)
        for wm_key, off, mt, extra in pending_watermarks:
            store.set_watermark(wm_key, offset_val=off, ts_val=mt, extra=extra)
        return events

    @staticmethod
    def _parse_records(
        records: List[Dict[str, Any]],
        file_path: Path,
        since_ts: float,
        initial_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[RawTurn], Dict[str, Any]]:
        turns: List[RawTurn] = []
        meta = initial_meta or {}
        session_id = str(meta.get("sid") or file_path.stem)
        last_cwd = str(meta.get("cwd") or "")
        cur_user: Optional[Dict[str, Any]] = None
        cur_asst_texts: List[str] = []
        cur_tools: List[str] = []
        cur_ts: float = 0.0

        def _flush() -> None:
            nonlocal cur_user, cur_asst_texts, cur_tools, cur_ts
            if cur_user is None:
                return
            ts = cur_ts or cur_user["ts"]
            if since_ts > 0 and ts < since_ts:
                cur_user = None
                cur_asst_texts = []
                cur_tools = []
                return
            turns.append(
                RawTurn(
                    source_agent="claude",
                    session_id=cur_user["session_id"],
                    turn_id=cur_user["turn_id"],
                    timestamp=ts,
                    timestamp_iso=epoch_to_iso(ts),
                    cwd=cur_user["cwd"] or last_cwd,
                    user_text=cur_user["text"],
                    assistant_text="\n".join(cur_asst_texts),
                    tool_actions=list(dict.fromkeys(cur_tools)),
                    raw_ref=str(file_path),
                )
            )
            cur_user = None
            cur_asst_texts = []
            cur_tools = []

        for idx, obj in enumerate(records):
            rtype = obj.get("type")
            if obj.get("cwd"):
                last_cwd = normalize_cwd(str(obj["cwd"]))
            if obj.get("sessionId"):
                session_id = str(obj["sessionId"])
            if rtype not in ("user", "assistant") or obj.get("isMeta"):
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            ts = parse_timestamp(obj.get("timestamp"), fallback=file_path.stat().st_mtime)
            text, tools, is_tr_only = _extract_claude_content(msg.get("content"))
            if rtype == "user":
                if is_tr_only or not text:
                    continue
                _flush()
                cur_user = {
                    "session_id": session_id,
                    "turn_id": str(obj.get("uuid") or f"u_{idx}_{int(ts)}"),
                    "ts": ts,
                    "cwd": last_cwd,
                    "text": text,
                }
                cur_ts = ts
            elif rtype == "assistant":
                if cur_user is None:
                    if not text and not tools:
                        continue
                    cur_user = {
                        "session_id": session_id,
                        "turn_id": str(obj.get("uuid") or f"a_{idx}_{int(ts)}"),
                        "ts": ts,
                        "cwd": last_cwd,
                        "text": "",
                    }
                if text:
                    cur_asst_texts.append(text)
                cur_tools.extend(tools)
                cur_ts = max(cur_ts, ts)

        _flush()
        return turns, {"sid": session_id, "cwd": last_cwd}


class _BuddyProjectCollector(BaseCollector):
    """Shared JSONL parser for WorkBuddy & CodeBuddy projects/<slug>/*.jsonl."""

    base_rel_dir: str = ".workbuddy"

    def _load_session_meta(self) -> Dict[str, Tuple[str, str]]:
        return {}

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        proj_root = self.home / self.base_rel_dir / "projects"
        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float, Dict[str, Any]]] = []
        session_meta = self._load_session_meta()
        seen_sessions: set[str] = set()

        if proj_root.is_dir():
            for jsonl_file in proj_root.rglob("*.jsonl"):
                if ".file-rollback." in jsonl_file.name:
                    continue
                try:
                    mtime = jsonl_file.stat().st_mtime
                except OSError:
                    continue
                wm_key = f"{self.source_name}:file:{jsonl_file.as_posix()}"
                prev_offset, _, wm_extra = store.get_watermark(wm_key)
                if prev_offset == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                    continue

                records, new_offset = read_jsonl_incremental(jsonl_file, store, wm_key)
                if not records:
                    continue

                turns, new_extra = self._parse_buddy_records(
                    records, jsonl_file, session_meta, since_ts, initial_meta=wm_extra
                )
                for t in turns:
                    seen_sessions.add(t.session_id)
                    ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                    if ev:
                        events.append(ev)
                pending_watermarks.append((wm_key, new_offset, mtime, new_extra))

        # Fallback for CodeBuddy/WorkBuddy history.jsonl prompts if no project jsonl recorded them
        hist_file = self.home / self.base_rel_dir / "history.jsonl"
        if hist_file.is_file():
            wm_hist = f"{self.source_name}:history:{hist_file.as_posix()}"
            h_records, h_off = read_jsonl_incremental(hist_file, store, wm_hist)
            if h_records:
                for idx, obj in enumerate(h_records):
                    ts = parse_timestamp(obj.get("timestamp"))
                    if since_ts > 0 and ts < since_ts:
                        continue
                    sid = str(obj.get("sessionId") or f"hist_{int(ts)}_{idx}")
                    if sid in seen_sessions:
                        continue
                    disp = str(obj.get("display") or "").strip()
                    cwd = normalize_cwd(str(obj.get("project") or ""))
                    t = RawTurn(
                        source_agent=self.source_name,
                        session_id=sid,
                        turn_id=f"hist_{int(ts)}_{idx}",
                        timestamp=ts,
                        timestamp_iso=epoch_to_iso(ts),
                        cwd=cwd,
                        user_text=disp,
                        raw_ref=str(hist_file),
                    )
                    ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                    if ev:
                        events.append(ev)
                pending_watermarks.append((wm_hist, h_off, time.time(), {}))

        if events:
            store.upsert_events(events)
        for wm_key, off, mt, extra in pending_watermarks:
            store.set_watermark(wm_key, offset_val=off, ts_val=mt, extra=extra)
        return events

    def _parse_buddy_records(
        self,
        records: List[Dict[str, Any]],
        file_path: Path,
        session_meta: Dict[str, Tuple[str, str]],
        since_ts: float,
        initial_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[RawTurn], Dict[str, Any]]:
        turns: List[RawTurn] = []
        init = initial_meta or {}
        session_id = str(init.get("sid") or file_path.stem)
        meta_title, meta_cwd = session_meta.get(session_id, ("", ""))
        ai_title = str(init.get("title") or meta_title)
        last_cwd = str(init.get("cwd") or meta_cwd)

        cur_user: Optional[Dict[str, Any]] = None
        cur_asst: List[str] = []
        cur_tools: List[str] = []
        cur_ts: float = 0.0

        def _flush() -> None:
            nonlocal cur_user, cur_asst, cur_tools, cur_ts
            if cur_user is None:
                return
            ts = cur_ts or cur_user["ts"]
            if since_ts > 0 and ts < since_ts:
                cur_user = None
                cur_asst = []
                cur_tools = []
                return
            turns.append(
                RawTurn(
                    source_agent=self.source_name,
                    session_id=cur_user["session_id"],
                    turn_id=cur_user["turn_id"],
                    timestamp=ts,
                    timestamp_iso=epoch_to_iso(ts),
                    cwd=cur_user["cwd"] or last_cwd,
                    session_title=ai_title,
                    user_text=cur_user["text"],
                    assistant_text="\n".join(cur_asst),
                    tool_actions=list(dict.fromkeys(cur_tools)),
                    raw_ref=str(file_path),
                )
            )
            cur_user = None
            cur_asst = []
            cur_tools = []

        for idx, obj in enumerate(records):
            if obj.get("sessionId"):
                session_id = str(obj["sessionId"])
                if session_id in session_meta and not ai_title:
                    ai_title, meta_cwd = session_meta[session_id]
                    if not last_cwd:
                        last_cwd = meta_cwd
            if obj.get("cwd"):
                last_cwd = normalize_cwd(str(obj["cwd"]))

            rtype = str(obj.get("type") or "")
            if rtype == "ai-title" and obj.get("aiTitle"):
                ai_title = str(obj["aiTitle"])
                continue
            if rtype in ("function_call", "tool_call"):
                tname = str(obj.get("name") or obj.get("toolName") or "tool")
                cur_tools.append(_summarize_tool_use(tname, obj.get("arguments") or obj.get("input")))
                continue
            if rtype != "message":
                continue

            role = str(obj.get("role") or "")
            ts = parse_timestamp(obj.get("timestamp"), fallback=file_path.stat().st_mtime)
            text, tools, is_tr_only = _extract_claude_content(obj.get("content"))

            if role == "user":
                if is_tr_only or not text:
                    continue
                _flush()
                cur_user = {
                    "session_id": session_id,
                    "turn_id": str(obj.get("id") or f"u_{idx}_{int(ts)}"),
                    "ts": ts,
                    "cwd": last_cwd,
                    "text": text,
                }
                cur_ts = ts
            elif role == "assistant":
                if cur_user is None:
                    if not text and not tools:
                        continue
                    cur_user = {
                        "session_id": session_id,
                        "turn_id": str(obj.get("id") or f"a_{idx}_{int(ts)}"),
                        "ts": ts,
                        "cwd": last_cwd,
                        "text": "",
                    }
                if text:
                    cur_asst.append(text)
                cur_tools.extend(tools)
                cur_ts = max(cur_ts, ts)

        _flush()
        return turns, {"sid": session_id, "cwd": last_cwd, "title": ai_title}


class WorkBuddyCollector(_BuddyProjectCollector):
    source_name = "workbuddy"
    base_rel_dir = ".workbuddy"

    def _load_session_meta(self) -> Dict[str, Tuple[str, str]]:
        db_path = self.home / ".workbuddy" / "workbuddy.db"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return {}
        meta: Dict[str, Tuple[str, str]] = {}
        try:
            rows = con.execute(
                "SELECT id, cwd, custom_title, title FROM sessions WHERE deleted_at IS NULL"
            ).fetchall()
            for r in rows:
                title = str(r["custom_title"] or r["title"] or "").strip()
                cwd = normalize_cwd(str(r["cwd"] or ""))
                meta[str(r["id"])] = (title, cwd)
        except Exception:
            pass
        finally:
            con.close()
        return meta


class CodeBuddyCollector(_BuddyProjectCollector):
    source_name = "codebuddy"
    base_rel_dir = ".codebuddy"
