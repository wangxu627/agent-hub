"""SQLite memory store with incremental watermarks, FTS5 search, L1 digests, and L2 project cards."""

from __future__ import annotations

from contextlib import contextmanager
import datetime
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .models import ActivityEvent, DigestReport, ProjectCard
from .privacy import DEFAULT_COLLECTOR_DIR


class CollectorStateStore:
    """Manages ~/.agenthub/collector/memory.db and human-readable Markdown artifacts."""

    def __init__(self, base_dir: Optional[str | Path] = None) -> None:
        self.base_dir = Path(base_dir).expanduser() if base_dir else DEFAULT_COLLECTOR_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.base_dir / "memory.db"
        self.daily_dir = self.base_dir / "daily"
        self.weekly_dir = self.base_dir / "weekly"
        self.projects_dir = self.base_dir / "projects"
        self.runtime_dir = self.base_dir / "runtime"
        for d in (self.daily_dir, self.weekly_dir, self.projects_dir, self.runtime_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.fts_enabled = False
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        con = self._connect()
        try:
            with con:
                yield con
        finally:
            con.close()

    def _init_schema(self) -> None:
        with self._db() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS watermarks (
                    source_key TEXT PRIMARY KEY,
                    offset_val INTEGER NOT NULL DEFAULT 0,
                    ts_val REAL NOT NULL DEFAULT 0.0,
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    source_agent TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    project_name TEXT NOT NULL DEFAULT '',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    occurred_at REAL NOT NULL,
                    occurred_date TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    tool_actions_json TEXT NOT NULL DEFAULT '[]',
                    visibility TEXT NOT NULL DEFAULT 'public',
                    raw_ref TEXT NOT NULL DEFAULT '',
                    summarized INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_date ON events(occurred_date, occurred_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_unsummarized ON events(summarized, occurred_at ASC);
                CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_name, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS project_cards (
                    project_name TEXT PRIMARY KEY,
                    workspace_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    progress_summary TEXT NOT NULL DEFAULT '',
                    latest_decisions TEXT NOT NULL DEFAULT '',
                    blockers TEXT NOT NULL DEFAULT '',
                    recent_artifacts TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'public',
                    last_event_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS digests (
                    digest_id TEXT PRIMARY KEY,
                    period_type TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    public_markdown TEXT NOT NULL DEFAULT '',
                    private_markdown TEXT NOT NULL DEFAULT '',
                    event_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_digests_period ON digests(period_type, period_key);

                CREATE TABLE IF NOT EXISTS qa_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    matched_event_ids TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );
                """
            )
            try:
                con.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                        event_id UNINDEXED,
                        project_name,
                        source_agent,
                        title,
                        summary,
                        details,
                        tokenize='unicode61'
                    )
                    """
                )
                self.fts_enabled = True
            except sqlite3.OperationalError:
                self.fts_enabled = False

    # -- Watermarks -----------------------------------------------------------
    def get_watermark(self, source_key: str) -> Tuple[int, float, Dict[str, Any]]:
        with self._db() as con:
            row = con.execute(
                "SELECT offset_val, ts_val, extra_json FROM watermarks WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            if not row:
                return 0, 0.0, {}
            try:
                extra = json.loads(row["extra_json"] or "{}")
            except Exception:
                extra = {}
            return int(row["offset_val"]), float(row["ts_val"]), extra if isinstance(extra, dict) else {}

    def set_watermark(
        self,
        source_key: str,
        offset_val: int = 0,
        ts_val: float = 0.0,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = time.time()
        extra_str = json.dumps(extra or {}, ensure_ascii=False)
        with self._db() as con:
            con.execute(
                """
                INSERT INTO watermarks (source_key, offset_val, ts_val, extra_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    offset_val = excluded.offset_val,
                    ts_val = excluded.ts_val,
                    extra_json = excluded.extra_json,
                    updated_at = excluded.updated_at
                """,
                (source_key, int(offset_val), float(ts_val), extra_str, now),
            )

    # -- Events (L0) ----------------------------------------------------------
    def upsert_events(self, events: List[ActivityEvent]) -> int:
        if not events:
            return 0
        now = time.time()
        inserted = 0
        with self._db() as con:
            for ev in events:
                exists = con.execute(
                    "SELECT 1 FROM events WHERE event_id = ?",
                    (ev.event_id,),
                ).fetchone()
                actions_json = json.dumps(ev.tool_actions, ensure_ascii=False)
                created_at = ev.created_at or now
                if not exists:
                    inserted += 1
                    con.execute(
                        """
                        INSERT INTO events (
                            event_id, source_type, source_agent, session_id, project_name,
                            workspace_path, occurred_at, occurred_date, title, summary,
                            details, tool_actions_json, visibility, raw_ref, summarized, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev.event_id,
                            ev.source_type,
                            ev.source_agent,
                            ev.session_id,
                            ev.project_name,
                            ev.workspace_path,
                            ev.occurred_at,
                            ev.occurred_date,
                            ev.title,
                            ev.summary,
                            ev.details,
                            actions_json,
                            ev.visibility,
                            ev.raw_ref,
                            1 if ev.summarized else 0,
                            created_at,
                        ),
                    )
                    if self.fts_enabled:
                        con.execute(
                            """
                            INSERT INTO events_fts (event_id, project_name, source_agent, title, summary, details)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                ev.event_id,
                                ev.project_name,
                                ev.source_agent,
                                ev.title,
                                ev.summary,
                                ev.details,
                            ),
                        )
                else:
                    con.execute(
                        """
                        UPDATE events SET
                            title = excluded.title,
                            summary = excluded.summary,
                            details = excluded.details,
                            tool_actions_json = excluded.tool_actions_json,
                            occurred_at = MAX(occurred_at, excluded.occurred_at)
                        WHERE event_id = ?
                        """,
                        (ev.event_id,),
                    ) if False else con.execute(
                        """
                        UPDATE events SET
                            title = ?,
                            summary = ?,
                            details = ?,
                            tool_actions_json = ?,
                            occurred_at = MAX(occurred_at, ?)
                        WHERE event_id = ?
                        """,
                        (ev.title, ev.summary, ev.details, actions_json, ev.occurred_at, ev.event_id),
                    )
                    if self.fts_enabled:
                        con.execute("DELETE FROM events_fts WHERE event_id = ?", (ev.event_id,))
                        con.execute(
                            """
                            INSERT INTO events_fts (event_id, project_name, source_agent, title, summary, details)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                ev.event_id,
                                ev.project_name,
                                ev.source_agent,
                                ev.title,
                                ev.summary,
                                ev.details,
                            ),
                        )
        return inserted

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> ActivityEvent:
        try:
            actions = json.loads(row["tool_actions_json"] or "[]")
        except Exception:
            actions = []
        return ActivityEvent(
            event_id=row["event_id"],
            source_type=row["source_type"],
            source_agent=row["source_agent"],
            session_id=row["session_id"],
            project_name=row["project_name"],
            workspace_path=row["workspace_path"],
            occurred_at=float(row["occurred_at"]),
            occurred_date=row["occurred_date"],
            title=row["title"],
            summary=row["summary"],
            details=row["details"],
            tool_actions=actions if isinstance(actions, list) else [],
            visibility=row["visibility"],
            raw_ref=row["raw_ref"],
            summarized=bool(row["summarized"]),
            created_at=float(row["created_at"]),
        )

    def get_unsummarized_events(self, limit: int = 300) -> List[ActivityEvent]:
        with self._db() as con:
            rows = con.execute(
                "SELECT * FROM events WHERE summarized = 0 ORDER BY occurred_at ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_event(r) for r in rows]

    def mark_events_summarized(
        self,
        event_ids: List[str],
        visibility_updates: Optional[Dict[str, str]] = None,
    ) -> None:
        if not event_ids:
            return
        vis_map = visibility_updates or {}
        with self._db() as con:
            for eid in event_ids:
                if eid in vis_map and vis_map[eid] in ("public", "private"):
                    con.execute(
                        "UPDATE events SET summarized = 1, visibility = ? WHERE event_id = ?",
                        (vis_map[eid], eid),
                    )
                else:
                    con.execute("UPDATE events SET summarized = 1 WHERE event_id = ?", (eid,))

    def query_events(
        self,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        date_str: Optional[str] = None,
        visibility: Optional[str] = None,
        source_agent: Optional[str] = None,
        project_name: Optional[str] = None,
        limit: int = 200,
    ) -> List[ActivityEvent]:
        clauses: List[str] = []
        params: List[Any] = []
        if start_ts is not None:
            clauses.append("occurred_at >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            clauses.append("occurred_at <= ?")
            params.append(float(end_ts))
        if date_str:
            clauses.append("occurred_date = ?")
            params.append(date_str)
        if visibility:
            clauses.append("visibility = ?")
            params.append(visibility)
        if source_agent:
            clauses.append("source_agent = ?")
            params.append(source_agent)
        if project_name:
            clauses.append("project_name = ?")
            params.append(project_name)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM events {where} ORDER BY occurred_at DESC LIMIT ?"
        params.append(int(limit))
        with self._db() as con:
            rows = con.execute(sql, params).fetchall()
            return [self._row_to_event(r) for r in rows]

    def search_events(
        self,
        query_text: str,
        visibility: Optional[str] = None,
        days: int = 14,
        limit: int = 25,
    ) -> List[ActivityEvent]:
        min_ts = time.time() - max(1, days) * 86400
        tokens = [t for t in re.findall(r"[0-9A-Za-z_\-\u4e00-\u9fff]+", query_text or "") if len(t) >= 2]
        if not tokens:
            return self.query_events(start_ts=min_ts, visibility=visibility, limit=limit)

        results: List[ActivityEvent] = []
        seen_ids: set[str] = set()
        with self._db() as con:
            if self.fts_enabled:
                fts_query = " OR ".join(f'"{t}"' for t in tokens[:8])
                sql = """
                    SELECT e.* FROM events_fts f
                    JOIN events e ON e.event_id = f.event_id
                    WHERE events_fts MATCH ? AND e.occurred_at >= ?
                """
                params: List[Any] = [fts_query, min_ts]
                if visibility:
                    sql += " AND e.visibility = ?"
                    params.append(visibility)
                sql += " ORDER BY bm25(events_fts), e.occurred_at DESC LIMIT ?"
                params.append(int(limit))
                try:
                    for row in con.execute(sql, params).fetchall():
                        ev = self._row_to_event(row)
                        if ev.event_id not in seen_ids:
                            seen_ids.add(ev.event_id)
                            results.append(ev)
                except sqlite3.OperationalError:
                    pass

            if len(results) < limit:
                like_clauses = []
                like_params: List[Any] = [min_ts]
                for tok in tokens[:5]:
                    like_clauses.append("(title LIKE ? OR summary LIKE ? OR details LIKE ? OR project_name LIKE ?)")
                    pat = f"%{tok}%"
                    like_params.extend([pat, pat, pat, pat])
                sql2 = f"SELECT * FROM events WHERE occurred_at >= ? AND ({' OR '.join(like_clauses)})"
                if visibility:
                    sql2 += " AND visibility = ?"
                    like_params.append(visibility)
                sql2 += " ORDER BY occurred_at DESC LIMIT ?"
                like_params.append(int(limit))
                for row in con.execute(sql2, like_params).fetchall():
                    ev = self._row_to_event(row)
                    if ev.event_id not in seen_ids:
                        seen_ids.add(ev.event_id)
                        results.append(ev)
                    if len(results) >= limit:
                        break
        return results

    # -- Project Cards (L2) ---------------------------------------------------
    def upsert_project_card(self, card: ProjectCard) -> None:
        now = time.time()
        with self._db() as con:
            con.execute(
                """
                INSERT INTO project_cards (
                    project_name, workspace_path, status, progress_summary,
                    latest_decisions, blockers, recent_artifacts, visibility,
                    last_event_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_name) DO UPDATE SET
                    workspace_path = CASE WHEN excluded.workspace_path != '' THEN excluded.workspace_path ELSE project_cards.workspace_path END,
                    status = excluded.status,
                    progress_summary = excluded.progress_summary,
                    latest_decisions = excluded.latest_decisions,
                    blockers = excluded.blockers,
                    recent_artifacts = excluded.recent_artifacts,
                    visibility = excluded.visibility,
                    last_event_at = MAX(project_cards.last_event_at, excluded.last_event_at),
                    updated_at = excluded.updated_at
                """,
                (
                    card.project_name,
                    card.workspace_path,
                    card.status,
                    card.progress_summary,
                    card.latest_decisions,
                    card.blockers,
                    card.recent_artifacts,
                    card.visibility,
                    card.last_event_at,
                    card.updated_at or now,
                ),
            )
        self._write_project_markdown(card)

    def list_project_cards(self, visibility: Optional[str] = None, limit: int = 30) -> List[ProjectCard]:
        sql = "SELECT * FROM project_cards"
        params: List[Any] = []
        if visibility:
            sql += " WHERE visibility = ?"
            params.append(visibility)
        sql += " ORDER BY last_event_at DESC, updated_at DESC LIMIT ?"
        params.append(int(limit))
        with self._db() as con:
            rows = con.execute(sql, params).fetchall()
            return [
                ProjectCard(
                    project_name=r["project_name"],
                    workspace_path=r["workspace_path"],
                    status=r["status"],
                    progress_summary=r["progress_summary"],
                    latest_decisions=r["latest_decisions"],
                    blockers=r["blockers"],
                    recent_artifacts=r["recent_artifacts"],
                    visibility=r["visibility"],
                    last_event_at=float(r["last_event_at"]),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            ]

    def _write_project_markdown(self, card: ProjectCard) -> Path:
        safe = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", card.project_name).strip("_") or "project"
        out = self.projects_dir / f"{safe}.md"
        lines = [
            f"# 项目状态卡：{card.project_name}",
            "",
            f"- 状态：`{card.status}` | 可见性：`{card.visibility}`",
            f"- 工作区：`{card.workspace_path or '—'}`",
            f"- 更新时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "## 当前进展",
            card.progress_summary or "（暂无）",
            "",
            "## 关键结论与决策",
            card.latest_decisions or "（暂无）",
            "",
            "## 风险与卡点",
            card.blockers or "（暂无）",
            "",
            "## 近期产出",
            card.recent_artifacts or "（暂无）",
            "",
        ]
        out.write_text("\n".join(lines), encoding="utf-8")
        return out

    # -- Digests (L1) ---------------------------------------------------------
    def upsert_digest(self, digest: DigestReport) -> Path:
        now = time.time()
        with self._db() as con:
            con.execute(
                """
                INSERT INTO digests (
                    digest_id, period_type, period_key, public_markdown,
                    private_markdown, event_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(digest_id) DO UPDATE SET
                    public_markdown = excluded.public_markdown,
                    private_markdown = excluded.private_markdown,
                    event_count = excluded.event_count,
                    updated_at = excluded.updated_at
                """,
                (
                    digest.digest_id,
                    digest.period_type,
                    digest.period_key,
                    digest.public_markdown,
                    digest.private_markdown,
                    digest.event_count,
                    digest.updated_at or now,
                ),
            )
        return self._write_digest_markdown(digest)

    def _write_digest_markdown(self, digest: DigestReport) -> Path:
        if digest.period_type == "weekly":
            out = self.weekly_dir / f"{digest.period_key}.md"
            header = f"# 每周工作汇总 - {digest.period_key}"
        else:
            out = self.daily_dir / f"{digest.period_key}.md"
            header = f"# 每日工作汇总 - {digest.period_key}"

        sections = [
            header,
            "",
            f"> 更新时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 覆盖事件数：{digest.event_count}",
            "",
            "## 对外工作汇报 (Public)",
            digest.public_markdown.strip() or "（本周期暂无可对外汇报的记录）",
            "",
        ]
        if digest.private_markdown.strip():
            sections.extend(
                [
                    "---",
                    "",
                    "## 个人上下文附录 (Private - 仅自己可见)",
                    digest.private_markdown.strip(),
                    "",
                ]
            )
        out.write_text("\n".join(sections), encoding="utf-8")
        return out

    def get_digest(self, period_type: str, period_key: str) -> Optional[DigestReport]:
        digest_id = f"{period_type}:{period_key}"
        with self._db() as con:
            r = con.execute("SELECT * FROM digests WHERE digest_id = ?", (digest_id,)).fetchone()
            if not r:
                return None
            return DigestReport(
                digest_id=r["digest_id"],
                period_type=r["period_type"],
                period_key=r["period_key"],
                public_markdown=r["public_markdown"],
                private_markdown=r["private_markdown"],
                event_count=int(r["event_count"]),
                updated_at=float(r["updated_at"]),
            )

    def list_digests(self, period_type: Optional[str] = None, limit: int = 14) -> List[DigestReport]:
        sql = "SELECT * FROM digests"
        params: List[Any] = []
        if period_type:
            sql += " WHERE period_type = ?"
            params.append(period_type)
        sql += " ORDER BY period_key DESC, updated_at DESC LIMIT ?"
        params.append(int(limit))
        with self._db() as con:
            rows = con.execute(sql, params).fetchall()
            return [
                DigestReport(
                    digest_id=r["digest_id"],
                    period_type=r["period_type"],
                    period_key=r["period_key"],
                    public_markdown=r["public_markdown"],
                    private_markdown=r["private_markdown"],
                    event_count=int(r["event_count"]),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            ]

    def log_qa(self, question: str, scope: str, answer: str, event_ids: List[str]) -> None:
        with self._db() as con:
            con.execute(
                "INSERT INTO qa_logs (question, scope, answer, matched_event_ids, created_at) VALUES (?, ?, ?, ?, ?)",
                (question, scope, answer, json.dumps(event_ids, ensure_ascii=False), time.time()),
            )

    def get_stats(self) -> Dict[str, Any]:
        with self._db() as con:
            total = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            unsummarized = con.execute("SELECT COUNT(*) FROM events WHERE summarized = 0").fetchone()[0]
            projects = con.execute("SELECT COUNT(*) FROM project_cards").fetchone()[0]
            digests = con.execute("SELECT COUNT(*) FROM digests").fetchone()[0]
            by_agent = {
                r["source_agent"]: int(r["cnt"])
                for r in con.execute("SELECT source_agent, COUNT(*) AS cnt FROM events GROUP BY source_agent").fetchall()
            }
            return {
                "total_events": int(total),
                "unsummarized_events": int(unsummarized),
                "project_cards": int(projects),
                "digests": int(digests),
                "by_agent": by_agent,
                "db_path": str(self.db_path),
            }
