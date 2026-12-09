"""SQLite persistence layer for AgentHub (Pachat-like multi-user & multi-agent group chat)."""

from __future__ import annotations

import os
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional


class Database:
    """Thread-safe SQLite wrapper with WAL mode, room memberships, and per-room monotonic sequences."""

    def __init__(self, db_path: str = "data/agent_hub.db") -> None:
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()
        self._seed_defaults()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                invite_code TEXT UNIQUE,
                max_agent_hops INTEGER DEFAULT 4,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS participants (
                id TEXT PRIMARY KEY,
                handle TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('human', 'agent')),
                avatar_color TEXT DEFAULT '#6366f1',
                owner_id TEXT DEFAULT '',
                owner_name TEXT DEFAULT 'me',
                role_desc TEXT DEFAULT '',
                token TEXT UNIQUE,
                trigger_mode TEXT DEFAULT 'mention' CHECK(trigger_mode IN ('mention', 'all', 'human_only')),
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS room_members (
                room_id TEXT NOT NULL,
                participant_id TEXT NOT NULL,
                joined_at REAL NOT NULL,
                PRIMARY KEY (room_id, participant_id),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE,
                FOREIGN KEY (participant_id) REFERENCES participants(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                sender_id TEXT NOT NULL,
                sender_handle TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                sender_kind TEXT NOT NULL,
                content TEXT NOT NULL,
                mentions TEXT DEFAULT '',
                reply_to INTEGER,
                agent_hop INTEGER DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(room_id, seq),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_messages_room_seq ON messages(room_id, seq);

            CREATE TABLE IF NOT EXISTS agent_cursors (
                agent_id TEXT NOT NULL,
                room_id TEXT NOT NULL,
                last_seq INTEGER DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (agent_id, room_id)
            );
            """
        )
        room_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(rooms)").fetchall()}
        if "invite_code" not in room_cols:
            self.conn.execute("ALTER TABLE rooms ADD COLUMN invite_code TEXT")
        part_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(participants)").fetchall()}
        if "owner_id" not in part_cols:
            self.conn.execute("ALTER TABLE participants ADD COLUMN owner_id TEXT DEFAULT ''")
        if "avatar" not in part_cols:
            self.conn.execute("ALTER TABLE participants ADD COLUMN avatar TEXT DEFAULT ''")
        self.conn.commit()

    def _seed_defaults(self) -> None:
        now = time.time()
        cur = self.conn.execute("SELECT COUNT(*) FROM rooms")
        if cur.fetchone()[0] == 0:
            self.conn.execute(
                "INSERT INTO rooms (id, name, description, invite_code, max_agent_hops, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("general", "综合协作群", "多人与各自常驻 AI Agent 实时协作的主频道", "JOIN-GEN01", 4, now),
            )
            self.conn.execute(
                "INSERT INTO rooms (id, name, description, invite_code, max_agent_hops, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("dev-review", "代码评审室", "方案评审、代码检查与跨 Agent 互相核对", "JOIN-DEV02", 4, now),
            )
        else:
            for r in self.conn.execute("SELECT id, invite_code FROM rooms").fetchall():
                if not r["invite_code"]:
                    code = f"JOIN-{secrets.token_hex(3).upper()}"
                    self.conn.execute("UPDATE rooms SET invite_code = ? WHERE id = ?", (code, r["id"]))

        cur = self.conn.execute("SELECT COUNT(*) FROM participants WHERE kind='human'")
        if cur.fetchone()[0] == 0:
            humans = [
                ("user-owner", "me", "我 (群主)", "#10b981", "人类群主"),
                ("user-alice", "alice", "Alice", "#0ea5e9", "协作伙伴"),
            ]
            for uid, handle, name, color, desc in humans:
                self.conn.execute(
                    """INSERT INTO participants
                       (id, handle, display_name, kind, avatar_color, owner_id, owner_name, role_desc, token, trigger_mode, created_at)
                       VALUES (?, ?, ?, 'human', ?, ?, ?, ?, NULL, 'mention', ?)""",
                    (uid, handle, name, color, uid, name, desc, now),
                )
            for room_id in ("general", "dev-review"):
                self.conn.execute(
                    "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                    (room_id, "user-owner", now),
                )
            self.conn.execute(
                "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                ("general", "user-alice", now),
            )

        cur = self.conn.execute("SELECT COUNT(*) FROM participants WHERE kind='agent'")
        if cur.fetchone()[0] == 0:
            demo_agents = [
                (
                    "agent-architect",
                    "architect",
                    "架构师 Agent",
                    "#e07a5f",
                    "user-owner",
                    "我 (群主)",
                    "负责系统设计、技术选型与架构拆解",
                    "dev-token-architect",
                    "mention",
                ),
                (
                    "agent-reviewer",
                    "reviewer",
                    "审查员 Agent",
                    "#eab308",
                    "user-alice",
                    "Alice",
                    "负责挑刺、边界条件检查与代码/方案评审",
                    "dev-token-reviewer",
                    "mention",
                ),
            ]
            for aid, handle, name, color, oid, oname, desc, token, tmode in demo_agents:
                self.conn.execute(
                    """INSERT INTO participants
                       (id, handle, display_name, kind, avatar_color, owner_id, owner_name, role_desc, token, trigger_mode, created_at)
                       VALUES (?, ?, ?, 'agent', ?, ?, ?, ?, ?, ?, ?)""",
                    (aid, handle, name, color, oid, oname, desc, token, tmode, now),
                )
                for room_id in ("general", "dev-review"):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                        (room_id, aid, now),
                    )
        self.conn.commit()

    def list_rooms(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT r.*,
                   (SELECT COUNT(*) FROM messages m WHERE m.room_id = r.id) AS message_count,
                   (SELECT MAX(seq) FROM messages m WHERE m.room_id = r.id) AS latest_seq
            FROM rooms r
            ORDER BY r.created_at ASC
            """
        ).fetchall()
        rooms = []
        for row in rows:
            item = dict(row)
            mrows = self.conn.execute(
                "SELECT participant_id FROM room_members WHERE room_id = ?", (item["id"],)
            ).fetchall()
            item["member_ids"] = [m["participant_id"] for m in mrows]
            rooms.append(item)
        return rooms

    def get_room(self, room_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        mrows = self.conn.execute(
            "SELECT participant_id FROM room_members WHERE room_id = ?", (room_id,)
        ).fetchall()
        item["member_ids"] = [m["participant_id"] for m in mrows]
        return item

    def get_room_by_invite_code(self, invite_code: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT id FROM rooms WHERE UPPER(invite_code) = UPPER(?)", (invite_code.strip(),)
        ).fetchone()
        return self.get_room(row["id"]) if row else None

    def create_room(
        self,
        room_id: str,
        name: str,
        description: str = "",
        max_agent_hops: int = 4,
        creator_id: str = "user-owner",
        initial_member_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        invite_code = f"JOIN-{secrets.token_hex(3).upper()}"
        self.conn.execute(
            "INSERT INTO rooms (id, name, description, invite_code, max_agent_hops, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (room_id, name, description, invite_code, max_agent_hops, now),
        )
        members = set(initial_member_ids or [])
        if creator_id:
            members.add(creator_id)
        for pid in members:
            self.conn.execute(
                "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                (room_id, pid, now),
            )
        self.conn.commit()
        return self.get_room(room_id)  # type: ignore[return-value]

    def add_room_members(self, room_id: str, participant_ids: List[str]) -> Dict[str, Any]:
        now = time.time()
        for pid in participant_ids:
            if self.get_participant_by_id(pid):
                self.conn.execute(
                    "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                    (room_id, pid, now),
                )
        self.conn.commit()
        return self.get_room(room_id)  # type: ignore[return-value]

    def remove_room_member(self, room_id: str, participant_id: str) -> Dict[str, Any]:
        self.conn.execute(
            "DELETE FROM room_members WHERE room_id = ? AND participant_id = ?",
            (room_id, participant_id),
        )
        self.conn.commit()
        return self.get_room(room_id)  # type: ignore[return-value]

    def update_room_hops(self, room_id: str, max_agent_hops: int) -> None:
        self.conn.execute(
            "UPDATE rooms SET max_agent_hops = ? WHERE id = ?",
            (max(1, min(10, max_agent_hops)), room_id),
        )
        self.conn.commit()

    def list_participants(self, room_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if room_id:
            rows = self.conn.execute(
                """
                SELECT p.* FROM participants p
                INNER JOIN room_members rm ON rm.participant_id = p.id
                WHERE rm.room_id = ?
                ORDER BY p.kind DESC, p.created_at ASC
                """,
                (room_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM participants ORDER BY kind DESC, created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_agents_by_owner(self, owner_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM participants WHERE kind = 'agent' AND owner_id = ?", (owner_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_participant_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM participants WHERE token = ?", (token,)).fetchone()
        return dict(row) if row else None

    def get_participant_by_id(self, participant_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
        return dict(row) if row else None

    def get_participant_by_handle(self, handle: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM participants WHERE LOWER(handle) = LOWER(?)", (handle,)).fetchone()
        return dict(row) if row else None

    def get_participant_by_display_name(self, display_name: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM participants WHERE LOWER(TRIM(display_name)) = LOWER(TRIM(?))",
            (display_name,),
        ).fetchone()
        return dict(row) if row else None

    def delete_agent(self, agent_id: str) -> bool:
        existing = self.get_participant_by_id(agent_id)
        if not existing or existing["kind"] != "agent":
            return False
        self.conn.execute("DELETE FROM agent_cursors WHERE agent_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM room_members WHERE participant_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM participants WHERE id = ? AND kind = 'agent'", (agent_id,))
        self.conn.commit()
        return True

    def get_agent_rooms(self, agent_id: str) -> List[str]:
        rows = self.conn.execute(
            "SELECT room_id FROM room_members WHERE participant_id = ?", (agent_id,)
        ).fetchall()
        return [r["room_id"] for r in rows]

    def _generate_agent_handle(self, owner_handle: str, display_name: str) -> str:
        owner_slug = "".join(c for c in owner_handle.lower().strip() if c.isascii() and (c.isalnum() or c in ("-", "_"))) or "user"
        name_slug = "".join(c for c in display_name.lower().strip() if c.isascii() and (c.isalnum() or c in ("-", "_")))
        base = f"{owner_slug}_{name_slug}" if name_slug else f"{owner_slug}_bot_{secrets.token_hex(2)}"
        base = base[:40]
        candidate = base
        idx = 2
        while self.get_participant_by_handle(candidate):
            candidate = f"{base}_{idx}"
            idx += 1
        return candidate

    def create_agent(
        self,
        display_name: str,
        handle: Optional[str] = None,
        owner_id: str = "user-owner",
        owner_name: str = "我 (群主)",
        owner_handle: str = "me",
        role_desc: str = "",
        trigger_mode: str = "mention",
        avatar_color: str = "#8b5cf6",
        avatar: str = "",
        room_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        clean_name = display_name.strip()
        if not clean_name:
            raise ValueError("Bot 名称不能为空")
        if self.get_participant_by_display_name(clean_name):
            raise ValueError(f"名称「{clean_name}」已被使用，请换一个不重名的名称")
        if handle and handle.strip():
            clean_handle = "".join(c for c in handle.lower().strip() if c.isascii() and (c.isalnum() or c in ("-", "_")))
            if not clean_handle or self.get_participant_by_handle(clean_handle):
                clean_handle = self._generate_agent_handle(owner_handle, clean_name)
        else:
            clean_handle = self._generate_agent_handle(owner_handle, clean_name)
        agent_id = f"agent-{clean_handle}-{secrets.token_hex(3)}"
        token = f"agt_{secrets.token_urlsafe(24)}"
        now = time.time()
        display_name = clean_name
        self.conn.execute(
            """INSERT INTO participants
               (id, handle, display_name, kind, avatar_color, avatar, owner_id, owner_name, role_desc, token, trigger_mode, created_at)
               VALUES (?, ?, ?, 'agent', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (agent_id, clean_handle, display_name, avatar_color, avatar, owner_id, owner_name, role_desc, token, trigger_mode, now),
        )
        target_rooms = room_ids if room_ids is not None else [r["id"] for r in self.list_rooms()]
        for rid in target_rooms:
            self.conn.execute(
                "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                (rid, agent_id, now),
            )
        self.conn.commit()
        return self.get_participant_by_id(agent_id)  # type: ignore[return-value]

    def create_human(
        self,
        handle: str,
        display_name: str,
        avatar_color: str = "#06b6d4",
        room_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        clean_handle = "".join(c for c in handle.lower().strip() if c.isalnum() or c in ("-", "_"))
        if not clean_handle:
            raise ValueError("Invalid handle")
        existing = self.get_participant_by_handle(clean_handle)
        if existing:
            if room_ids:
                for rid in room_ids:
                    self.add_room_members(rid, [existing["id"]])
            return existing
        uid = f"user-{clean_handle}-{secrets.token_hex(3)}"
        now = time.time()
        self.conn.execute(
            """INSERT INTO participants
               (id, handle, display_name, kind, avatar_color, owner_id, owner_name, role_desc, token, trigger_mode, created_at)
               VALUES (?, ?, ?, 'human', ?, ?, ?, '群成员', NULL, 'mention', ?)""",
            (uid, clean_handle, display_name, avatar_color, uid, display_name, now),
        )
        target_rooms = room_ids if room_ids is not None else [r["id"] for r in self.list_rooms()]
        for rid in target_rooms:
            self.conn.execute(
                "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                (rid, uid, now),
            )
        self.conn.commit()
        return self.get_participant_by_id(uid)  # type: ignore[return-value]

    def update_agent_trigger_mode(self, agent_id: str, trigger_mode: str) -> Optional[Dict[str, Any]]:
        if trigger_mode not in ("mention", "all", "human_only"):
            raise ValueError("Invalid trigger_mode")
        self.conn.execute(
            "UPDATE participants SET trigger_mode = ? WHERE id = ? AND kind = 'agent'",
            (trigger_mode, agent_id),
        )
        self.conn.commit()
        return self.get_participant_by_id(agent_id)

    def append_message(
        self,
        room_id: str,
        sender: Dict[str, Any],
        content: str,
        mentions: List[str],
        reply_to: Optional[int] = None,
        agent_hop: int = 0,
    ) -> Dict[str, Any]:
        now = time.time()
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM messages WHERE room_id = ?", (room_id,)
        ).fetchone()
        next_seq = int(row["max_seq"]) + 1
        mentions_str = ",".join(mentions)
        cur = self.conn.execute(
            """
            INSERT INTO messages
            (room_id, seq, sender_id, sender_handle, sender_name, sender_kind, content, mentions, reply_to, agent_hop, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                room_id,
                next_seq,
                sender["id"],
                sender["handle"],
                sender["display_name"],
                sender["kind"],
                content,
                mentions_str,
                reply_to,
                agent_hop,
                now,
            ),
        )
        self.conn.commit()
        return self._row_to_message(
            self.conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        )

    def get_messages(
        self, room_id: str, after_seq: int = 0, limit: int = 100
    ) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM messages
            WHERE room_id = ? AND seq > ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (room_id, after_seq, limit),
        ).fetchall()
        return [self._row_to_message(r) for r in rows]

    def get_recent_messages(self, room_id: str, limit: int = 15) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM messages WHERE room_id = ? ORDER BY seq DESC LIMIT ?
            ) sub ORDER BY seq ASC
            """,
            (room_id, limit),
        ).fetchall()
        return [self._row_to_message(r) for r in rows]

    def get_message_by_id(self, msg_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return self._row_to_message(row) if row else None

    def get_agent_cursor(self, agent_id: str, room_id: str) -> int:
        row = self.conn.execute(
            "SELECT last_seq FROM agent_cursors WHERE agent_id = ? AND room_id = ?",
            (agent_id, room_id),
        ).fetchone()
        return int(row["last_seq"]) if row else 0

    def set_agent_cursor(self, agent_id: str, room_id: str, last_seq: int) -> None:
        self.conn.execute(
            """
            INSERT INTO agent_cursors (agent_id, room_id, last_seq, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(agent_id, room_id) DO UPDATE SET
                last_seq = MAX(agent_cursors.last_seq, excluded.last_seq),
                updated_at = excluded.updated_at
            """,
            (agent_id, room_id, last_seq, time.time()),
        )
        self.conn.commit()

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["mentions"] = [m for m in d["mentions"].split(",") if m] if d.get("mentions") else []
        return d
