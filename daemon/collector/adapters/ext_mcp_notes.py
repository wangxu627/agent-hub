"""Extended collectors: Quick Notes, Local Working Docs Watcher, and External MCP (e.g. catalog-mcp)."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..models import ActivityEvent
from ..privacy import INTERNAL_SENTINEL, is_denied_path, redact_sensitive_text
from ..state_store import CollectorStateStore
from .base import BaseCollector, epoch_to_date, normalize_cwd, parse_timestamp, read_jsonl_incremental

WATCHED_DOC_SUFFIXES = {".md", ".docx", ".pptx", ".xlsx", ".pdf", ".xmind", ".txt"}
SKIP_DIR_NAMES = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "$RECYCLE.BIN"}


def append_quick_note(
    store: CollectorStateStore,
    content: str,
    project_name: str = "随手记",
    visibility: str = "private",
) -> ActivityEvent:
    """Persist a manual quick note (e.g., offline meeting/hallway alignment) into quick_notes.jsonl & memory.db."""
    now = time.time()
    today = epoch_to_date(now)
    clean_text = redact_sensitive_text(content.strip())
    note_id = hashlib.sha1(f"{now}:{clean_text}".encode("utf-8")).hexdigest()[:16]
    rec = {
        "note_id": note_id,
        "timestamp": now,
        "project_name": project_name.strip() or "随手记",
        "visibility": visibility if visibility in ("public", "private") else "private",
        "content": clean_text,
    }
    notes_jsonl = store.base_dir / "quick_notes.jsonl"
    if notes_jsonl.is_file():
        QuickNoteCollector(home=store.base_dir).collect(store)
    with notes_jsonl.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    notes_md = store.base_dir / "quick_notes.md"
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    with notes_md.open("a", encoding="utf-8") as fh:
        fh.write(f"- [{stamp}] [{rec['project_name']}] ({rec['visibility']}) {clean_text}\n")

    ev = ActivityEvent(
        event_id=f"quick_note:{note_id}",
        source_type="quick_note",
        source_agent="quick_note",
        session_id=note_id,
        project_name=rec["project_name"],
        workspace_path="",
        occurred_at=now,
        occurred_date=today,
        title=f"[随手记] {clean_text[:80]}",
        summary=clean_text,
        details=clean_text,
        tool_actions=["manual:note"],
        visibility=rec["visibility"],
        raw_ref=str(notes_jsonl),
        created_at=now,
    )
    store.upsert_events([ev])
    store.set_watermark(f"quick_note:file:{notes_jsonl.as_posix()}", offset_val=notes_jsonl.stat().st_size, ts_val=now)
    return ev


class QuickNoteCollector(BaseCollector):
    source_name = "quick_note"

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        notes_jsonl = store.base_dir / "quick_notes.jsonl"
        if not notes_jsonl.is_file():
            return []
        wm_key = f"quick_note:file:{notes_jsonl.as_posix()}"
        records, new_off = read_jsonl_incremental(notes_jsonl, store, wm_key)
        if not records:
            return []

        events: List[ActivityEvent] = []
        for idx, rec in enumerate(records):
            ts = parse_timestamp(rec.get("timestamp"), fallback=time.time())
            if since_ts > 0 and ts < since_ts:
                continue
            content = redact_sensitive_text(str(rec.get("content") or "").strip())
            if not content:
                continue
            nid = str(rec.get("note_id") or f"n_{int(ts)}_{idx}")
            proj = str(rec.get("project_name") or "随手记")
            vis = str(rec.get("visibility") or "private")
            events.append(
                ActivityEvent(
                    event_id=f"quick_note:{nid}",
                    source_type="quick_note",
                    source_agent="quick_note",
                    session_id=nid,
                    project_name=proj,
                    workspace_path="",
                    occurred_at=ts,
                    occurred_date=epoch_to_date(ts),
                    title=f"[随手记] {content[:80]}",
                    summary=content,
                    details=content,
                    tool_actions=["manual:note"],
                    visibility=vis if vis in ("public", "private") else "private",
                    raw_ref=str(notes_jsonl),
                    created_at=time.time(),
                )
            )
        if events:
            store.upsert_events(events)
        store.set_watermark(wm_key, offset_val=new_off, ts_val=time.time())
        return events


class LocalFileWatchCollector(BaseCollector):
    """Tracks recently created/modified office & markdown documents in configured folders."""

    source_name = "file_watch"

    def __init__(
        self,
        doc_dirs: Optional[List[str]] = None,
        home: Optional[Path] = None,
        denied_patterns: Optional[List[str]] = None,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(home=home, denied_patterns=denied_patterns, runtime_dir=runtime_dir)
        self.doc_dirs = list(doc_dirs or [])

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        if not self.doc_dirs:
            return []
        min_ts = since_ts or (time.time() - 86400 * 2)
        events: List[ActivityEvent] = []

        for raw_dir in self.doc_dirs:
            root = Path(normalize_cwd(raw_dir))
            if not root.is_dir():
                continue
            count = 0
            for f in self._walk_docs(root):
                if count >= 60:
                    break
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_mtime < min_ts:
                    continue
                fstr = str(f)
                if is_denied_path(fstr, self.denied_patterns):
                    continue
                count += 1
                day = epoch_to_date(st.st_mtime)
                fid = hashlib.sha1(f"{fstr}:{day}".encode("utf-8")).hexdigest()[:18]
                events.append(
                    ActivityEvent(
                        event_id=f"file:{fid}",
                        source_type="file_watch",
                        source_agent="file_watch",
                        session_id=f.name,
                        project_name=root.name or "本地文档",
                        workspace_path=str(f.parent),
                        occurred_at=st.st_mtime,
                        occurred_date=day,
                        title=f"[文档更新] {f.name}",
                        summary=redact_sensitive_text(f"更新文件：{f.name}（位于 {f.parent}）"),
                        details=redact_sensitive_text(f"Path: {fstr}\nSize: {st.st_size} bytes"),
                        tool_actions=[f"doc:{f.suffix.lower()}"],
                        visibility="private",
                        raw_ref=fstr,
                        created_at=time.time(),
                    )
                )

        if events:
            store.upsert_events(events)
        return events

    @staticmethod
    def _walk_docs(root: Path):
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > 4:
                continue
            try:
                for entry in cur.iterdir():
                    if entry.name.startswith("~$") or entry.name in SKIP_DIR_NAMES:
                        continue
                    if entry.is_dir():
                        stack.append((entry, depth + 1))
                    elif entry.is_file() and entry.suffix.lower() in WATCHED_DOC_SUFFIXES:
                        yield entry
            except OSError:
                continue


class McpCatalogCollector(BaseCollector):
    """Optional collector that queries configured external MCP servers (e.g. catalog-mcp) via CLI."""

    source_name = "mcp_catalog"

    def __init__(
        self,
        mcp_names: Optional[List[str]] = None,
        run_mcp_prompt_fn: Optional[Callable[[str, List[str]], str]] = None,
        lookback_hours: int = 24,
        home: Optional[Path] = None,
        denied_patterns: Optional[List[str]] = None,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(home=home, denied_patterns=denied_patterns, runtime_dir=runtime_dir)
        self.mcp_names = list(mcp_names or [])
        self.run_mcp_prompt_fn = run_mcp_prompt_fn
        self.lookback_hours = max(1, int(lookback_hours))

    def collect(self, store: CollectorStateStore, since_ts: float = 0.0) -> List[ActivityEvent]:
        if not self.mcp_names or self.run_mcp_prompt_fn is None:
            return []

        prompt = (
            f"{INTERNAL_SENTINEL}\n"
            f"请使用当前可用的只读 MCP 工具（{', '.join(self.mcp_names)}），"
            f"查询我最近 {self.lookback_hours} 小时内相关的外部协作记录"
            "（如 SharePoint/文档更新、会议纪要与 Action Items、Jira/Git PR/工单流转）。\n"
            "只返回严格 JSON 数组，每项包含："
            '{"project": "项目名", "kind": "meeting|doc|ticket|pr", "title": "简短标题", "summary": "核心结论或进展", "url": "可选链接"}。'
            "如果某类数据源不可用或无记录，跳过即可，不要编造任何内容。"
        )
        raw_out = ""
        try:
            raw_out = self.run_mcp_prompt_fn(prompt, self.mcp_names)
        except Exception:
            return []

        items = self._parse_json_array(raw_out)
        if not items:
            return []

        now = time.time()
        today = epoch_to_date(now)
        events: List[ActivityEvent] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = redact_sensitive_text(str(item.get("title") or "").strip())
            summary = redact_sensitive_text(str(item.get("summary") or "").strip())
            if not title and not summary:
                continue
            kind = str(item.get("kind") or "external")
            proj = str(item.get("project") or "外部协同")
            url = str(item.get("url") or "").strip()
            eid = hashlib.sha1(f"{today}:{proj}:{kind}:{title}".encode("utf-8")).hexdigest()[:18]
            events.append(
                ActivityEvent(
                    event_id=f"mcp:{eid}",
                    source_type="mcp_catalog",
                    source_agent="mcp",
                    session_id=kind,
                    project_name=proj,
                    workspace_path="",
                    occurred_at=now,
                    occurred_date=today,
                    title=f"[{kind}] {title or summary[:60]}",
                    summary=summary or title,
                    details=redact_sensitive_text(f"{summary}\n{url}".strip()),
                    tool_actions=[f"mcp:{m}" for m in self.mcp_names[:3]],
                    visibility="private",
                    raw_ref=url,
                    created_at=now,
                )
            )
        if events:
            store.upsert_events(events)
        return events

    @staticmethod
    def _parse_json_array(raw_text: str) -> List[Any]:
        if not raw_text:
            return []
        text = raw_text.strip()
        start = text.find("[")
        end = text.rfind("]")
        if start == -1 or end <= start:
            return []
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
