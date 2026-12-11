"""Collector for OpenCode (~/.local/share/opencode/opencode.db)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..models import ActivityEvent, RawTurn
from ..state_store import CollectorStateStore
from .base import (
    BaseCollector,
    epoch_to_iso,
    normalize_cwd,
    open_sqlite_readonly,
    parse_timestamp,
    turn_to_event,
)


def _summarize_opencode_part(p: Dict[str, Any]) -> Optional[str]:
    tool = str(p.get("tool") or "").strip()
    if not tool:
        return None
    state = p.get("state") if isinstance(p.get("state"), dict) else {}
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    for k in ("filePath", "file_path", "path", "command", "pattern", "query"):
        val = inp.get(k)
        if val:
            s = str(val).strip().replace("\n", " ")
            if len(s) > 45:
                s = s[:42] + "..."
            return f"{tool}({s})"
    if inp.get("patchText"):
        return f"{tool}(patch)"
    return tool


class OpenCodeCollector(BaseCollector):
    source_name = "opencode"

    def _find_db(self) -> Optional[Path]:
        candidates = [
            self.home / ".local" / "share" / "opencode" / "opencode.db",
            self.home / ".opencode" / "opencode.db",
        ]
        for c in candidates:
            if c.is_file():
                return c
        return None

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        db_path = self._find_db()
        if db_path is None:
            return []
        con = open_sqlite_readonly(db_path)
        if con is None:
            return []

        wm_key = "opencode:sqlite:time_updated"
        _, last_ts, _ = store.get_watermark(wm_key)
        query_min_ms = int(max(since_ts * 1000.0, (last_ts - 180.0) * 1000.0 if last_ts > 0 else 0))

        events: List[ActivityEvent] = []
        max_ts = last_ts

        try:
            # Query active sessions first (small index scan instead of scanning multi-GB message table)
            sess_rows = con.execute(
                """
                SELECT id, directory, title, path, time_updated
                FROM session
                WHERE time_archived IS NULL
                  AND (parent_id IS NULL OR parent_id = '')
                  AND time_updated >= ?
                ORDER BY time_updated ASC
                LIMIT 150
                """,
                (query_min_ms,),
            ).fetchall()

            for sr in sess_rows:
                sid = str(sr["id"])
                raw_title = str(sr["title"] or "").strip()
                title = "" if raw_title.lower().startswith("new session - ") else raw_title
                cwd = normalize_cwd(str(sr["directory"] or sr["path"] or ""))
                s_upd = parse_timestamp(sr["time_updated"], fallback=time.time())
                max_ts = max(max_ts, s_upd)

                # Index message_session_time_created_id_idx makes this lookup instant
                msg_rows = con.execute(
                    """
                    SELECT id, time_created, data
                    FROM message
                    WHERE session_id = ? AND time_created >= ?
                    ORDER BY time_created ASC, id ASC
                    LIMIT 400
                    """,
                    (sid, query_min_ms),
                ).fetchall()
                if not msg_rows:
                    continue

                msg_ids = [str(mr["id"]) for mr in msg_rows]
                parts_by_msg: Dict[str, List[Dict[str, Any]]] = {}
                for i in range(0, len(msg_ids), 200):
                    batch = msg_ids[i : i + 200]
                    placeholders = ",".join("?" for _ in batch)
                    for pr in con.execute(
                        f"SELECT message_id, data FROM part WHERE message_id IN ({placeholders}) ORDER BY time_created ASC, id ASC",
                        batch,
                    ).fetchall():
                        try:
                            pdata = json.loads(pr["data"] or "{}")
                        except Exception:
                            continue
                        if isinstance(pdata, dict):
                            parts_by_msg.setdefault(str(pr["message_id"]), []).append(pdata)

                cur_user: Optional[Dict[str, Any]] = None

                def _flush_turn(u: Dict[str, Any]) -> None:
                    ev = turn_to_event(
                        RawTurn(
                            source_agent="opencode",
                            session_id=sid,
                            turn_id=u["msg_id"],
                            timestamp=u["ts"],
                            timestamp_iso=epoch_to_iso(u["ts"]),
                            cwd=u["cwd"] or cwd,
                            session_title=title,
                            user_text=u["text"],
                            assistant_text="\n".join(u["asst"]),
                            tool_actions=list(dict.fromkeys(u["tools"])),
                            raw_ref=str(db_path),
                        ),
                        denied_patterns=self.denied_patterns,
                        runtime_dir=self.runtime_dir,
                    )
                    if ev:
                        events.append(ev)

                for mr in msg_rows:
                    mid = str(mr["id"])
                    mts = parse_timestamp(mr["time_created"], fallback=s_upd)
                    max_ts = max(max_ts, mts)
                    try:
                        mdata = json.loads(mr["data"] or "{}")
                    except Exception:
                        continue
                    meta = mdata.get("metadata") if isinstance(mdata.get("metadata"), dict) else {}
                    if meta.get("visibility") == "model-only":
                        continue

                    mpath = mdata.get("path") if isinstance(mdata.get("path"), dict) else {}
                    msg_cwd = normalize_cwd(str(mpath.get("cwd") or "")) or cwd

                    role = str(mdata.get("role") or "")
                    texts: List[str] = []
                    tools: List[str] = []
                    for p in parts_by_msg.get(mid, []):
                        if p.get("synthetic"):
                            continue
                        ptype = str(p.get("type") or "")
                        if ptype == "text" and p.get("text"):
                            texts.append(str(p["text"]).strip())
                        elif ptype == "tool":
                            act = _summarize_opencode_part(p)
                            if act:
                                tools.append(act)

                    combined_text = "\n".join(t for t in texts if t).strip()
                    if role == "user":
                        if not combined_text:
                            continue
                        if cur_user is not None:
                            _flush_turn(cur_user)
                        cur_user = {
                            "msg_id": mid,
                            "text": combined_text,
                            "ts": mts,
                            "cwd": msg_cwd,
                            "asst": [],
                            "tools": [],
                        }
                    elif role == "assistant":
                        if cur_user is None:
                            if not combined_text and not tools:
                                continue
                            cur_user = {
                                "msg_id": mid,
                                "text": "",
                                "ts": mts,
                                "cwd": msg_cwd,
                                "asst": [],
                                "tools": [],
                            }
                        if combined_text:
                            cur_user["asst"].append(combined_text)
                        cur_user["tools"].extend(tools)
                        cur_user["ts"] = max(cur_user["ts"], mts)

                if cur_user is not None:
                    _flush_turn(cur_user)
        except Exception:
            pass
        finally:
            con.close()

        if events:
            store.upsert_events(events)
        if max_ts > last_ts:
            store.set_watermark(wm_key, ts_val=max_ts)
        return events
