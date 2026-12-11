"""Collector for ZCode (.zcode/cli/db/db.sqlite)."""

from __future__ import annotations

import json
import time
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


class ZcodeCollector(BaseCollector):
    source_name = "zcode"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        db_path = self.home / ".zcode" / "cli" / "db" / "db.sqlite"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return []

        wm_key = "zcode:sqlite:time_created"
        _, last_ts, _ = store.get_watermark(wm_key)
        query_min_ms = int(max(since_ts * 1000.0, (last_ts - 120.0) * 1000.0 if last_ts > 0 else 0))

        events: List[ActivityEvent] = []
        max_ts = last_ts

        try:
            sess_meta: Dict[str, tuple[str, str]] = {}
            for r in con.execute("SELECT id, title, directory, path FROM session WHERE time_deleted IS NULL"):
                sess_meta[str(r["id"])] = (
                    str(r["title"] or "").strip(),
                    normalize_cwd(str(r["directory"] or r["path"] or "")),
                )

            msg_rows = con.execute(
                """
                SELECT id, session_id, time_created, data, sequence
                FROM message
                WHERE time_created >= ?
                ORDER BY session_id, time_created ASC, sequence ASC
                LIMIT 1000
                """,
                (query_min_ms,),
            ).fetchall()

            parts_by_msg: Dict[str, List[Dict[str, Any]]] = {}
            msg_ids = [str(r["id"]) for r in msg_rows]
            if msg_ids:
                # Fetch parts in bounded batches
                for i in range(0, len(msg_ids), 200):
                    batch = msg_ids[i : i + 200]
                    placeholders = ",".join("?" for _ in batch)
                    for pr in con.execute(
                        f"SELECT message_id, data FROM part WHERE message_id IN ({placeholders}) ORDER BY sequence ASC",
                        batch,
                    ).fetchall():
                        try:
                            pdata = json.loads(pr["data"] or "{}")
                        except Exception:
                            continue
                        parts_by_msg.setdefault(str(pr["message_id"]), []).append(pdata)

            pending_user_by_sess: Dict[str, Dict[str, Any]] = {}

            def _emit(sid: str, u: Dict[str, Any], asst_texts: List[str], tools: List[str], ts: float) -> None:
                title, cwd = sess_meta.get(sid, ("", ""))
                ev = turn_to_event(
                    RawTurn(
                        source_agent="zcode",
                        session_id=sid,
                        turn_id=u["msg_id"],
                        timestamp=ts,
                        timestamp_iso=epoch_to_iso(ts),
                        cwd=cwd,
                        session_title=title,
                        user_text=u["text"],
                        assistant_text="\n".join(asst_texts),
                        tool_actions=list(dict.fromkeys(tools)),
                        raw_ref=str(db_path),
                    ),
                    denied_patterns=self.denied_patterns,
                    runtime_dir=self.runtime_dir,
                )
                if ev:
                    events.append(ev)

            for mr in msg_rows:
                mid = str(mr["id"])
                sid = str(mr["session_id"])
                ts = parse_timestamp(mr["time_created"], fallback=time.time())
                max_ts = max(max_ts, ts)
                try:
                    mdata = json.loads(mr["data"] or "{}")
                except Exception:
                    continue

                meta = mdata.get("metadata") if isinstance(mdata.get("metadata"), dict) else {}
                if meta.get("visibility") == "model-only":
                    continue

                role = str(mdata.get("role") or "")
                parts = parts_by_msg.get(mid, [])
                texts: List[str] = []
                tools: List[str] = []
                for p in parts:
                    if p.get("synthetic"):
                        continue
                    ptype = str(p.get("type") or "")
                    if ptype == "text" and p.get("text"):
                        texts.append(str(p["text"]).strip())
                    elif ptype == "tool" and p.get("tool"):
                        tools.append(str(p["tool"]))

                combined_text = "\n".join(t for t in texts if t).strip()
                if role == "user":
                    if not combined_text:
                        continue
                    prev = pending_user_by_sess.pop(sid, None)
                    if prev:
                        _emit(sid, prev, prev["asst"], prev["tools"], prev["ts"])
                    pending_user_by_sess[sid] = {
                        "msg_id": mid,
                        "text": combined_text,
                        "ts": ts,
                        "asst": [],
                        "tools": [],
                    }
                elif role == "assistant":
                    cur = pending_user_by_sess.get(sid)
                    if cur is None:
                        if not combined_text and not tools:
                            continue
                        cur = {
                            "msg_id": mid,
                            "text": "",
                            "ts": ts,
                            "asst": [],
                            "tools": [],
                        }
                        pending_user_by_sess[sid] = cur
                    if combined_text:
                        cur["asst"].append(combined_text)
                    cur["tools"].extend(tools)
                    cur["ts"] = max(cur["ts"], ts)

            for sid, cur in pending_user_by_sess.items():
                _emit(sid, cur, cur["asst"], cur["tools"], cur["ts"])
        except Exception:
            pass
        finally:
            con.close()

        if events:
            store.upsert_events(events)
        if max_ts > last_ts:
            store.set_watermark(wm_key, ts_val=max_ts)
        return events
