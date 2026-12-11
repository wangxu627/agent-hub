"""Collector for GitHub Copilot CLI (~/.copilot/session-store.db)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..models import ActivityEvent, RawTurn
from ..state_store import CollectorStateStore
from .base import (
    BaseCollector,
    derive_project_name,
    epoch_to_iso,
    normalize_cwd,
    open_sqlite_readonly,
    parse_timestamp,
    turn_to_event,
)


class CopilotCollector(BaseCollector):
    source_name = "copilot"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        db_path = self.home / ".copilot" / "session-store.db"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return []

        wm_key = "copilot:sqlite:turn_id"
        last_id, _, _ = store.get_watermark(wm_key)
        min_turn_id = max(0, int(last_id) - 15)

        events: List[ActivityEvent] = []
        max_id = int(last_id)

        try:
            sess_meta: Dict[str, Tuple[str, str, str]] = {}
            for r in con.execute("SELECT id, cwd, repository, summary FROM sessions"):
                cwd = normalize_cwd(str(r["cwd"] or ""))
                repo = str(r["repository"] or "").strip()
                title = str(r["summary"] or "").strip()
                sess_meta[str(r["id"])] = (title, cwd, repo)

            turn_rows = con.execute(
                """
                SELECT id, session_id, turn_index, user_message, assistant_response, timestamp
                FROM turns
                WHERE id > ?
                ORDER BY id ASC
                LIMIT 600
                """,
                (min_turn_id,),
            ).fetchall()

            session_files: Dict[Tuple[str, int], List[str]] = {}
            if turn_rows:
                sess_ids = list({str(r["session_id"]) for r in turn_rows})
                for i in range(0, len(sess_ids), 100):
                    batch = sess_ids[i : i + 100]
                    placeholders = ",".join("?" for _ in batch)
                    try:
                        for fr in con.execute(
                            f"""
                            SELECT session_id, turn_index, file_path, tool_name
                            FROM session_files
                            WHERE session_id IN ({placeholders})
                            ORDER BY id ASC
                            """,
                            batch,
                        ).fetchall():
                            sid_f = str(fr["session_id"])
                            tidx = int(fr["turn_index"]) if fr["turn_index"] is not None else -1
                            tool = str(fr["tool_name"] or "file").strip()
                            fname = Path(str(fr["file_path"] or "")).name
                            act = f"{tool}({fname})" if fname else tool
                            session_files.setdefault((sid_f, tidx), []).append(act)
                    except Exception:
                        pass

            for tr in turn_rows:
                row_id = int(tr["id"])
                max_id = max(max_id, row_id)
                ts = parse_timestamp(tr["timestamp"], fallback=time.time())
                if since_ts > 0 and ts < since_ts:
                    continue

                sid = str(tr["session_id"])
                tidx = int(tr["turn_index"]) if tr["turn_index"] is not None else row_id
                user_text = str(tr["user_message"] or "").strip()
                asst_text = str(tr["assistant_response"] or "").strip()
                title, cwd, repo = sess_meta.get(sid, ("", "", ""))

                proj = repo.rsplit("/", 1)[-1] if repo else derive_project_name(cwd, fallback="copilot")
                # Ignore unhelpful auto-summary like "hello" when turn has real content
                clean_title = "" if title.lower() in ("hello", "hi", "test") else title
                actions = list(dict.fromkeys(session_files.get((sid, tidx), [])))

                ev = turn_to_event(
                    RawTurn(
                        source_agent="copilot",
                        session_id=sid,
                        turn_id=f"turn_{tidx}_{row_id}",
                        timestamp=ts,
                        timestamp_iso=epoch_to_iso(ts),
                        cwd=cwd,
                        project_name=proj,
                        session_title=clean_title,
                        user_text=user_text,
                        assistant_text=asst_text,
                        tool_actions=actions[:15],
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

        if events:
            store.upsert_events(events)
        if max_id > int(last_id):
            store.set_watermark(wm_key, offset_val=max_id, ts_val=time.time())
        return events
