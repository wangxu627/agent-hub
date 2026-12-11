"""Collector for MiniMax Code / Mavis (v2 sessions messages.jsonl + runtime-state.sqlite + v1 sqlite.db)."""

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


def _extract_mm_content(content: Any) -> Tuple[str, List[str]]:
    if isinstance(content, str):
        return content.strip(), []
    if not isinstance(content, list):
        return "", []
    texts: List[str] = []
    tools: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("text", "input_text", "output_text"):
            t = str(block.get("text") or "").strip()
            if t:
                texts.append(t)
        elif btype in ("toolCall", "tool_use"):
            tname = str(block.get("name") or block.get("toolName") or "tool")
            args = block.get("arguments") or block.get("input") or {}
            hint = ""
            if isinstance(args, dict):
                for k in ("path", "file_path", "command", "pattern"):
                    if args.get(k):
                        hint = str(args[k]).strip().replace("\n", " ")[:40]
                        break
            tools.append(f"{tname}({hint})" if hint else tname)
    return "\n".join(texts).strip(), tools


class McodeCollector(BaseCollector):
    source_name = "mcode"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        events: List[ActivityEvent] = []
        seen_ids: set[str] = set()

        for ev in self._collect_v2(store, since_ts):
            if ev.event_id not in seen_ids:
                seen_ids.add(ev.event_id)
                events.append(ev)

        for ev in self._collect_v1_sqlite(store, since_ts):
            if ev.event_id not in seen_ids:
                seen_ids.add(ev.event_id)
                events.append(ev)

        if events:
            store.upsert_events(events)
        return events

    def _load_v2_session_meta(self) -> Dict[str, Tuple[str, str, float]]:
        rt_db = self.home / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"
        con = open_sqlite_readonly(rt_db)
        if con is None:
            return {}
        meta: Dict[str, Tuple[str, str, float]] = {}
        try:
            for r in con.execute(
                "SELECT session_id, title, project_workspace_dir, workspace_dir, updated_at_ms FROM local_runtime_sessions"
            ):
                sid = str(r["session_id"])
                title = str(r["title"] or "").strip()
                cwd = normalize_cwd(str(r["project_workspace_dir"] or r["workspace_dir"] or ""))
                ts = parse_timestamp(r["updated_at_ms"])
                meta[sid] = (title, cwd, ts)
        except Exception:
            pass
        finally:
            con.close()
        return meta

    def _collect_v2(self, store: CollectorStateStore, since_ts: float) -> List[ActivityEvent]:
        v2_root = self.home / ".minimax" / "v2" / "sessions"
        if not v2_root.is_dir():
            return []

        session_meta = self._load_v2_session_meta()
        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float]] = []

        for msg_file in v2_root.rglob("messages.jsonl"):
            try:
                mtime = msg_file.stat().st_mtime
            except OSError:
                continue
            wm_key = f"mcode:v2:{msg_file.as_posix()}"
            prev_off, _, _ = store.get_watermark(wm_key)
            if prev_off == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                continue

            records, new_off = read_jsonl_incremental(msg_file, store, wm_key)
            if not records:
                continue

            sid = ""
            man_file = msg_file.parent / "manifest.json"
            man_ts = mtime
            if man_file.is_file():
                try:
                    man = json.loads(man_file.read_text(encoding="utf-8", errors="replace"))
                    sid = str(man.get("sessionId") or "")
                    man_ts = parse_timestamp(man.get("updatedAtMs") or man.get("createdAtMs"), fallback=mtime)
                except Exception:
                    pass
            if not sid:
                sid = msg_file.parent.name

            title, cwd, meta_ts = session_meta.get(sid, ("", "", man_ts))
            turns = self._parse_v2_messages(records, sid, title, cwd, meta_ts, msg_file, since_ts)
            for t in turns:
                ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                if ev:
                    events.append(ev)
            pending_watermarks.append((wm_key, new_off, mtime))

        for wm_key, off, mt in pending_watermarks:
            store.set_watermark(wm_key, offset_val=off, ts_val=mt)
        return events

    @staticmethod
    def _parse_v2_messages(
        records: List[Dict[str, Any]],
        sid: str,
        title: str,
        cwd: str,
        fallback_ts: float,
        file_path: Path,
        since_ts: float,
    ) -> List[RawTurn]:
        turns: List[RawTurn] = []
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
                    source_agent="mcode",
                    session_id=sid,
                    turn_id=cur_user["turn_id"],
                    timestamp=ts,
                    timestamp_iso=epoch_to_iso(ts),
                    cwd=cwd,
                    session_title=title,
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
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            ts = parse_timestamp(msg.get("timestamp") or obj.get("timestamp"), fallback=fallback_ts)
            if role == "user":
                text, _ = _extract_mm_content(msg.get("content"))
                if not text:
                    continue
                _flush()
                cur_user = {
                    "turn_id": str(obj.get("turn_id") or obj.get("message_id") or f"u_{idx}"),
                    "ts": ts,
                    "text": text,
                }
                cur_ts = ts
            elif role == "assistant":
                text, tools = _extract_mm_content(msg.get("content"))
                if cur_user is None:
                    if not text and not tools:
                        continue
                    cur_user = {
                        "turn_id": str(obj.get("turn_id") or obj.get("message_id") or f"a_{idx}"),
                        "ts": ts,
                        "text": "",
                    }
                if text:
                    cur_asst.append(text)
                cur_tools.extend(tools)
                cur_ts = max(cur_ts, ts)

        _flush()
        return turns

    def _collect_v1_sqlite(self, store: CollectorStateStore, since_ts: float) -> List[ActivityEvent]:
        db_path = self.home / ".minimax" / "sqlite.db"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return []

        wm_key = "mcode:sqlite_v1:msg_id"
        last_id, _, _ = store.get_watermark(wm_key)
        events: List[ActivityEvent] = []
        max_id = last_id

        try:
            sess_map: Dict[str, Tuple[str, str]] = {}
            for r in con.execute("SELECT session_id, title, workspace_dir FROM sessions"):
                sess_map[str(r["session_id"])] = (
                    str(r["title"] or ""),
                    normalize_cwd(str(r["workspace_dir"] or "")),
                )

            rows = con.execute(
                """
                SELECT id, session_id, role, timestamp, data
                FROM session_messages
                WHERE id > ?
                ORDER BY id ASC
                LIMIT 500
                """,
                (int(last_id),),
            ).fetchall()

            cur_user: Optional[Dict[str, Any]] = None
            for r in rows:
                max_id = max(max_id, int(r["id"]))
                ts = parse_timestamp(r["timestamp"], fallback=time.time())
                if since_ts > 0 and ts < since_ts:
                    continue
                sid = str(r["session_id"])
                role = str(r["role"] or "")
                try:
                    data = json.loads(r["data"] or "{}")
                except Exception:
                    data = {}
                txt = str(data.get("msg_content") or "").strip()
                title, cwd = sess_map.get(sid, ("", ""))

                if role == "user" and txt:
                    if cur_user is not None:
                        ev = turn_to_event(
                            RawTurn(
                                source_agent="mcode",
                                session_id=cur_user["sid"],
                                turn_id=cur_user["tid"],
                                timestamp=cur_user["ts"],
                                timestamp_iso=epoch_to_iso(cur_user["ts"]),
                                cwd=cur_user["cwd"],
                                session_title=cur_user["title"],
                                user_text=cur_user["text"],
                                raw_ref=str(db_path),
                            ),
                            denied_patterns=self.denied_patterns,
                            runtime_dir=self.runtime_dir,
                        )
                        if ev:
                            events.append(ev)
                    cur_user = {"sid": sid, "tid": f"v1_{r['id']}", "ts": ts, "cwd": cwd, "title": title, "text": txt}
                elif role == "assistant" and txt:
                    if cur_user and cur_user["sid"] == sid:
                        ev = turn_to_event(
                            RawTurn(
                                source_agent="mcode",
                                session_id=sid,
                                turn_id=cur_user["tid"],
                                timestamp=ts,
                                timestamp_iso=epoch_to_iso(ts),
                                cwd=cwd,
                                session_title=title,
                                user_text=cur_user["text"],
                                assistant_text=txt,
                                raw_ref=str(db_path),
                            ),
                            denied_patterns=self.denied_patterns,
                            runtime_dir=self.runtime_dir,
                        )
                        if ev:
                            events.append(ev)
                        cur_user = None
            if cur_user is not None:
                ev = turn_to_event(
                    RawTurn(
                        source_agent="mcode",
                        session_id=cur_user["sid"],
                        turn_id=cur_user["tid"],
                        timestamp=cur_user["ts"],
                        timestamp_iso=epoch_to_iso(cur_user["ts"]),
                        cwd=cur_user["cwd"],
                        session_title=cur_user["title"],
                        user_text=cur_user["text"],
                        raw_ref=str(db_path),
                    ),
                    denied_patterns=self.denied_patterns,
                    runtime_dir=self.runtime_dir,
                )
                if ev:
                    events.append(ev)
        except Exception:
            pass
        finally:
            con.close()

        if max_id > last_id:
            store.set_watermark(wm_key, offset_val=max_id)
        return events
