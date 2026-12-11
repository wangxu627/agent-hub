"""Collector for Google Antigravity (agy CLI + Antigravity IDE brain transcripts & summaries DB)."""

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


def _summarize_ag_tool(tc: Any) -> str:
    if not isinstance(tc, dict):
        return ""
    name = str(tc.get("name") or "tool")
    args = tc.get("args")
    if isinstance(args, dict):
        for k in ("Path", "path", "CommandLine", "toolSummary", "query"):
            if args.get(k):
                val = str(args[k]).strip().replace("\n", " ")
                if len(val) > 45:
                    val = val[:42] + "..."
                return f"{name}({val})"
    return name


class AgyCollector(BaseCollector):
    source_name = "agy"

    def _base_dirs(self) -> List[Path]:
        dirs = [
            self.home / ".gemini" / "antigravity-cli",
            self.home / ".gemini" / "antigravity",
        ]
        return [d for d in dirs if d.is_dir()]

    def _load_conv_meta(self, base_dir: Path) -> Dict[str, Tuple[str, str]]:
        db_path = base_dir / "conversation_summaries.db"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return {}
        meta: Dict[str, Tuple[str, str]] = {}
        try:
            for r in con.execute("SELECT conversation_id, title, workspace_uris FROM conversation_summaries"):
                cid = str(r["conversation_id"])
                title = str(r["title"] or "").strip()
                cwd = ""
                try:
                    uris = json.loads(r["workspace_uris"] or "[]")
                    if isinstance(uris, list) and uris:
                        cwd = normalize_cwd(str(uris[0]))
                except Exception:
                    pass
                meta[cid] = (title, cwd)
        except Exception:
            pass
        finally:
            con.close()
        return meta

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float]] = []
        seen_convs: set[str] = set()

        for base_dir in self._base_dirs():
            conv_meta = self._load_conv_meta(base_dir)
            brain_dir = base_dir / "brain"
            if brain_dir.is_dir():
                for transcript in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
                    cid = transcript.parent.parent.parent.name
                    try:
                        mtime = transcript.stat().st_mtime
                    except OSError:
                        continue
                    wm_key = f"agy:transcript:{transcript.as_posix()}"
                    prev_off, _, _ = store.get_watermark(wm_key)
                    if prev_off == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                        continue

                    records, new_off = read_jsonl_incremental(transcript, store, wm_key)
                    if not records:
                        continue

                    seen_convs.add(cid)
                    title, cwd = conv_meta.get(cid, ("", ""))
                    turns = self._parse_transcript(records, cid, title, cwd, transcript, since_ts)
                    for t in turns:
                        ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                        if ev:
                            events.append(ev)
                    pending_watermarks.append((wm_key, new_off, mtime))

            hist_file = base_dir / "history.jsonl"
            if hist_file.is_file():
                wm_hist = f"agy:history:{hist_file.as_posix()}"
                h_recs, h_off = read_jsonl_incremental(hist_file, store, wm_hist)
                if h_recs:
                    for idx, obj in enumerate(h_recs):
                        ts = parse_timestamp(obj.get("timestamp"))
                        if since_ts > 0 and ts < since_ts:
                            continue
                        cid = str(obj.get("conversationId") or f"hist_{int(ts)}_{idx}")
                        if cid in seen_convs:
                            continue
                        disp = str(obj.get("display") or "").strip()
                        cwd = normalize_cwd(str(obj.get("workspace") or ""))
                        title, meta_cwd = conv_meta.get(cid, ("", ""))
                        t = RawTurn(
                            source_agent="agy",
                            session_id=cid,
                            turn_id=f"hist_{int(ts)}_{idx}",
                            timestamp=ts,
                            timestamp_iso=epoch_to_iso(ts),
                            cwd=cwd or meta_cwd,
                            session_title=title,
                            user_text=disp,
                            raw_ref=str(hist_file),
                        )
                        ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                        if ev:
                            events.append(ev)
                    pending_watermarks.append((wm_hist, h_off, time.time()))

        if events:
            store.upsert_events(events)
        for wm_key, off, mt in pending_watermarks:
            store.set_watermark(wm_key, offset_val=off, ts_val=mt)
        return events

    @staticmethod
    def _parse_transcript(
        records: List[Dict[str, Any]],
        cid: str,
        title: str,
        cwd: str,
        file_path: Path,
        since_ts: float,
    ) -> List[RawTurn]:
        turns: List[RawTurn] = []
        cur_user: Optional[Dict[str, Any]] = None
        cur_replies: List[str] = []
        cur_tools: List[str] = []
        cur_ts: float = 0.0

        def _flush() -> None:
            nonlocal cur_user, cur_replies, cur_tools, cur_ts
            if cur_user is None:
                return
            ts = cur_ts or cur_user["ts"]
            if since_ts > 0 and ts < since_ts:
                cur_user = None
                cur_replies = []
                cur_tools = []
                return
            turns.append(
                RawTurn(
                    source_agent="agy",
                    session_id=cid,
                    turn_id=cur_user["turn_id"],
                    timestamp=ts,
                    timestamp_iso=epoch_to_iso(ts),
                    cwd=cwd,
                    session_title=title,
                    user_text=cur_user["text"],
                    assistant_text=cur_replies[-1] if cur_replies else "",
                    tool_actions=list(dict.fromkeys(cur_tools)),
                    raw_ref=str(file_path),
                )
            )
            cur_user = None
            cur_replies = []
            cur_tools = []

        for idx, obj in enumerate(records):
            rtype = str(obj.get("type") or "")
            source = str(obj.get("source") or "")
            ts = parse_timestamp(obj.get("created_at"), fallback=file_path.stat().st_mtime)

            if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
                _flush()
                cur_user = {
                    "turn_id": f"step_{obj.get('step_index', idx)}",
                    "ts": ts,
                    "text": str(obj.get("content") or ""),
                }
                cur_ts = ts
            elif rtype == "PLANNER_RESPONSE":
                if cur_user is None:
                    cur_user = {
                        "turn_id": f"step_{obj.get('step_index', idx)}",
                        "ts": ts,
                        "text": "",
                    }
                for tc in obj.get("tool_calls") or []:
                    s = _summarize_ag_tool(tc)
                    if s:
                        cur_tools.append(s)
                content = str(obj.get("content") or "").strip()
                if content:
                    cur_replies.append(content)
                cur_ts = max(cur_ts, ts)

        _flush()
        return turns
