"""Collector for OpenAI Codex CLI (state_5.sqlite + thread_history_1.sqlite + JSONL fallback)."""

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


def _extract_codex_user_text(item: Dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [str(c.get("text") or "").strip() for c in content if isinstance(c, dict) and c.get("text")]
        return "\n".join(parts).strip()
    return str(item.get("text") or "").strip()


class CodexCollector(BaseCollector):
    source_name = "codex"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        events: List[ActivityEvent] = []
        seen_ids: set[str] = set()

        sqlite_events = self._collect_sqlite(store, since_ts)
        for ev in sqlite_events:
            if ev.event_id not in seen_ids:
                seen_ids.add(ev.event_id)
                events.append(ev)

        jsonl_events = self._collect_jsonl_fallback(store, since_ts, seen_sessions={ev.session_id for ev in events})
        for ev in jsonl_events:
            if ev.event_id not in seen_ids:
                seen_ids.add(ev.event_id)
                events.append(ev)

        if events:
            store.upsert_events(events)
        return events

    def _collect_sqlite(self, store: CollectorStateStore, since_ts: float) -> List[ActivityEvent]:
        state_db = self.home / ".codex" / "state_5.sqlite"
        hist_db = self.home / ".codex" / "thread_history_1.sqlite"
        con_state = open_sqlite_readonly(state_db)
        con_hist = open_sqlite_readonly(hist_db)
        if con_hist is None:
            if con_state:
                con_state.close()
            return []

        thread_meta: Dict[str, Tuple[str, str, str]] = {}
        try:
            if con_state is not None:
                for r in con_state.execute("SELECT id, title, cwd, git_branch FROM threads"):
                    thread_meta[str(r["id"])] = (
                        str(r["title"] or ""),
                        normalize_cwd(str(r["cwd"] or "")),
                        str(r["git_branch"] or ""),
                    )
        except Exception:
            pass
        finally:
            if con_state:
                con_state.close()

        wm_key = "codex:sqlite:turns"
        _, last_ts, _ = store.get_watermark(wm_key)
        # Overlap by 5 minutes to avoid missing in-flight turns that completed out of order
        query_min_ts = max(since_ts, (last_ts - 300.0) if last_ts > 0 else 0.0)

        events: List[ActivityEvent] = []
        max_ts = last_ts
        try:
            turn_rows = con_hist.execute(
                """
                SELECT thread_id, turn_id, started_at, completed_at, status
                FROM thread_turns
                WHERE COALESCE(completed_at, started_at, 0) >= ?
                ORDER BY COALESCE(completed_at, started_at, 0) ASC
                LIMIT 500
                """,
                (int(query_min_ts),),
            ).fetchall()

            for tr in turn_rows:
                tid = str(tr["thread_id"])
                turn_id = str(tr["turn_id"])
                ts = parse_timestamp(tr["completed_at"] or tr["started_at"], fallback=time.time())
                max_ts = max(max_ts, ts)

                items = con_hist.execute(
                    """
                    SELECT item_type, item_json
                    FROM thread_items
                    WHERE thread_id = ? AND turn_id = ?
                    ORDER BY rollout_ordinal ASC
                    """,
                    (tid, turn_id),
                ).fetchall()

                user_parts: List[str] = []
                agent_parts: List[str] = []
                actions: List[str] = []
                for it in items:
                    itype = str(it["item_type"] or "")
                    try:
                        payload = json.loads(it["item_json"] or "{}")
                    except Exception:
                        continue
                    if itype == "userMessage":
                        u = _extract_codex_user_text(payload)
                        if u:
                            user_parts.append(u)
                    elif itype == "agentMessage":
                        a = str(payload.get("text") or "").strip()
                        if a:
                            agent_parts.append(a)
                    elif itype == "fileChange":
                        changes = payload.get("changes") or []
                        if isinstance(changes, list):
                            for ch in changes[:5]:
                                if isinstance(ch, dict) and ch.get("path"):
                                    actions.append(f"edit({Path(str(ch['path'])).name})")
                        else:
                            actions.append("fileChange")
                    elif itype == "commandExecution":
                        cmd = str(payload.get("command") or "").strip().replace("\n", " ")
                        if cmd:
                            actions.append(f"bash({cmd[:42]})")
                    elif itype == "mcpToolCall":
                        srv = payload.get("server") or ""
                        tool = payload.get("tool") or ""
                        if srv or tool:
                            actions.append(f"mcp({srv}.{tool})")

                title, cwd, _branch = thread_meta.get(tid, ("", "", ""))
                t = RawTurn(
                    source_agent="codex",
                    session_id=tid,
                    turn_id=turn_id,
                    timestamp=ts,
                    timestamp_iso=epoch_to_iso(ts),
                    cwd=cwd,
                    session_title=title,
                    user_text="\n".join(user_parts),
                    assistant_text="\n".join(agent_parts),
                    tool_actions=list(dict.fromkeys(actions)),
                    raw_ref=str(hist_db),
                )
                ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                if ev:
                    events.append(ev)
        except Exception:
            pass
        finally:
            con_hist.close()

        if max_ts > last_ts:
            store.set_watermark(wm_key, ts_val=max_ts)
        return events

    def _collect_jsonl_fallback(
        self,
        store: CollectorStateStore,
        since_ts: float,
        seen_sessions: set[str],
    ) -> List[ActivityEvent]:
        sess_root = self.home / ".codex" / "sessions"
        if not sess_root.is_dir():
            return []

        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float, Dict[str, Any]]] = []

        for jsonl_file in sess_root.rglob("*.jsonl"):
            try:
                mtime = jsonl_file.stat().st_mtime
            except OSError:
                continue
            wm_key = f"codex:file:{jsonl_file.as_posix()}"
            prev_offset, _, wm_extra = store.get_watermark(wm_key)
            if prev_offset == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                continue

            records, new_offset = read_jsonl_incremental(jsonl_file, store, wm_key)
            if not records:
                continue

            cwd = str(wm_extra.get("cwd") or "")
            sid = str(wm_extra.get("sid") or jsonl_file.stem)
            cur_user: Optional[Tuple[str, float, str]] = None
            cur_asst: List[str] = []

            for idx, obj in enumerate(records):
                otype = obj.get("type")
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if otype == "session_meta":
                    if payload.get("cwd"):
                        cwd = normalize_cwd(str(payload["cwd"]))
                    if payload.get("id"):
                        sid = str(payload["id"])
                elif otype == "event_msg":
                    ptype = payload.get("type")
                    ts = parse_timestamp(obj.get("timestamp"), fallback=mtime)
                    if ptype == "user_message":
                        if cur_user and sid not in seen_sessions:
                            u_id, u_ts, u_txt = cur_user
                            if since_ts <= 0 or u_ts >= since_ts:
                                ev = turn_to_event(
                                    RawTurn(
                                        source_agent="codex",
                                        session_id=sid,
                                        turn_id=u_id,
                                        timestamp=u_ts,
                                        timestamp_iso=epoch_to_iso(u_ts),
                                        cwd=cwd,
                                        user_text=u_txt,
                                        assistant_text="\n".join(cur_asst),
                                        raw_ref=str(jsonl_file),
                                    ),
                                    denied_patterns=self.denied_patterns,
                                    runtime_dir=self.runtime_dir,
                                )
                                if ev:
                                    events.append(ev)
                        cur_user = (f"j_{idx}_{int(ts)}", ts, str(payload.get("message") or ""))
                        cur_asst = []
                    elif ptype == "agent_message" and cur_user:
                        msg = str(payload.get("message") or "").strip()
                        if msg:
                            cur_asst.append(msg)

            if cur_user and sid not in seen_sessions:
                u_id, u_ts, u_txt = cur_user
                if since_ts <= 0 or u_ts >= since_ts:
                    ev = turn_to_event(
                        RawTurn(
                            source_agent="codex",
                            session_id=sid,
                            turn_id=u_id,
                            timestamp=u_ts,
                            timestamp_iso=epoch_to_iso(u_ts),
                            cwd=cwd,
                            user_text=u_txt,
                            assistant_text="\n".join(cur_asst),
                            raw_ref=str(jsonl_file),
                        ),
                        denied_patterns=self.denied_patterns,
                        runtime_dir=self.runtime_dir,
                    )
                    if ev:
                        events.append(ev)

            pending_watermarks.append((wm_key, new_offset, mtime, {"cwd": cwd, "sid": sid}))

        for wm_key, off, mt, extra in pending_watermarks:
            store.set_watermark(wm_key, offset_val=off, ts_val=mt, extra=extra)
        return events
