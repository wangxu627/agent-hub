"""Collector for Oh My Pi (OMP) local session JSONL files."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..models import ActivityEvent, RawTurn
from ..state_store import CollectorStateStore
from .base import (
    BaseCollector,
    epoch_to_iso,
    normalize_cwd,
    parse_timestamp,
    read_jsonl_incremental,
    turn_to_event,
)


def _extract_omp_content(content: Any) -> Tuple[str, List[str]]:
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
        if btype == "text":
            t = str(block.get("text") or "").strip()
            if t:
                texts.append(t)
        elif btype in ("toolCall", "tool_use"):
            tname = str(block.get("name") or "tool")
            args = block.get("arguments") or block.get("input") or {}
            hint = ""
            if isinstance(args, dict):
                for k in ("path", "file_path", "command", "pattern"):
                    if args.get(k):
                        hint = str(args[k]).strip().replace("\n", " ")[:40]
                        break
            tools.append(f"{tname}({hint})" if hint else tname)
    return "\n".join(texts).strip(), tools


class OmpCollector(BaseCollector):
    source_name = "omp"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        sess_root = self.home / ".omp" / "agent" / "sessions"
        if not sess_root.is_dir():
            return []

        events: List[ActivityEvent] = []
        pending_watermarks: List[Tuple[str, int, float, Dict[str, Any]]] = []

        for jsonl_file in sess_root.rglob("*.jsonl"):
            try:
                mtime = jsonl_file.stat().st_mtime
            except OSError:
                continue
            wm_key = f"omp:file:{jsonl_file.as_posix()}"
            prev_off, _, wm_extra = store.get_watermark(wm_key)
            if prev_off == 0 and since_ts > 0 and mtime < (since_ts - 86400):
                continue

            records, new_off = read_jsonl_incremental(jsonl_file, store, wm_key)
            if not records:
                continue

            turns, new_extra = self._parse_records(records, jsonl_file, since_ts, initial_meta=wm_extra)
            for t in turns:
                ev = turn_to_event(t, denied_patterns=self.denied_patterns, runtime_dir=self.runtime_dir)
                if ev:
                    events.append(ev)
            pending_watermarks.append((wm_key, new_off, mtime, new_extra))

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
        init = initial_meta or {}
        sid = str(init.get("sid") or file_path.stem)
        cwd = str(init.get("cwd") or "")
        title = str(init.get("title") or "")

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
                    source_agent="omp",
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
            rtype = str(obj.get("type") or "")
            if rtype == "session":
                if obj.get("id"):
                    sid = str(obj["id"])
                if obj.get("cwd"):
                    cwd = normalize_cwd(str(obj["cwd"]))
                continue
            if rtype in ("title", "title_change") and obj.get("title"):
                title = str(obj["title"]).strip()
                continue
            if rtype != "message":
                continue

            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            ts = parse_timestamp(obj.get("timestamp") or msg.get("timestamp"), fallback=file_path.stat().st_mtime)

            if role == "user":
                text, _ = _extract_omp_content(msg.get("content"))
                if not text:
                    continue
                _flush()
                cur_user = {
                    "turn_id": str(obj.get("id") or f"u_{idx}_{int(ts)}"),
                    "ts": ts,
                    "text": text,
                }
                cur_ts = ts
            elif role == "assistant":
                text, tools = _extract_omp_content(msg.get("content"))
                if cur_user is None:
                    if not text and not tools:
                        continue
                    cur_user = {
                        "turn_id": str(obj.get("id") or f"a_{idx}_{int(ts)}"),
                        "ts": ts,
                        "text": "",
                    }
                if text:
                    cur_asst.append(text)
                cur_tools.extend(tools)
                cur_ts = max(cur_ts, ts)

        _flush()
        return turns, {"sid": sid, "cwd": cwd, "title": title}
