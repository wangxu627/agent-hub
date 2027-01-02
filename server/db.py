"""SQLite persistence layer for AgentHub (Pachat-like multi-user & multi-agent group chat)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    parts = stored_hash.split("$", 2)
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected_hex = parts
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000).hex()
    return hmac.compare_digest(digest, expected_hex)
VALID_WAKE_KINDS = ("none", "grok", "openclaw", "claude_routine", "dots", "webhook")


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
                idempotency_key TEXT DEFAULT NULL,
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

            CREATE TABLE IF NOT EXISTS user_sessions (
                session_token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY (user_id) REFERENCES participants(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL,
                source_message_id INTEGER,
                title TEXT NOT NULL,
                requester_id TEXT NOT NULL,
                assignee_agent_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued', 'pre_processing', 'waiting_owner', 'accepted', 'rejected')),
                summary TEXT DEFAULT '',
                artifact_ref TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_owner_status ON tasks(owner_id, status);

            CREATE TABLE IF NOT EXISTS agent_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id TEXT NOT NULL,
                room_id TEXT NOT NULL,
                caller_id TEXT NOT NULL,
                permission_tier TEXT NOT NULL,
                prompt_preview TEXT DEFAULT '',
                reply_preview TEXT DEFAULT '',
                duration_ms INTEGER DEFAULT 0,
                status TEXT DEFAULT 'ok',
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audit_agent_created ON agent_audit_logs(agent_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS agent_summaries (
                agent_id TEXT PRIMARY KEY,
                summary TEXT DEFAULT '',
                source TEXT DEFAULT '',
                updated_at REAL NOT NULL,
                FOREIGN KEY (agent_id) REFERENCES participants(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS agent_onboard_codes (
                code TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                default_room_id TEXT DEFAULT 'general',
                mode_hint TEXT DEFAULT 'daemon',
                cli_tool TEXT DEFAULT 'claude',
                background_service INTEGER DEFAULT 1,
                no_collector INTEGER DEFAULT 0,
                interval_minutes INTEGER DEFAULT 2,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                redeemed_at REAL DEFAULT NULL,
                FOREIGN KEY (agent_id) REFERENCES participants(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_onboard_codes_agent ON agent_onboard_codes(agent_id, expires_at DESC);

            CREATE TABLE IF NOT EXISTS agent_wake_configs (
                agent_id TEXT PRIMARY KEY,
                kind TEXT DEFAULT 'none',
                webhook_url TEXT DEFAULT '',
                webhook_secret TEXT DEFAULT '',
                signing_secret TEXT DEFAULT '',
                use_hmac_signed INTEGER DEFAULT 1,
                enabled INTEGER DEFAULT 0,
                checkin_interval_min INTEGER DEFAULT 0,
                last_polled_at REAL DEFAULT 0,
                last_wake_at REAL DEFAULT 0,
                last_wake_ok INTEGER DEFAULT 1,
                last_wake_detail TEXT DEFAULT '',
                consecutive_failures INTEGER DEFAULT 0,
                updated_at REAL NOT NULL,
                FOREIGN KEY (agent_id) REFERENCES participants(id) ON DELETE CASCADE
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
        if "password_hash" not in part_cols:
            self.conn.execute("ALTER TABLE participants ADD COLUMN password_hash TEXT DEFAULT ''")
        if "is_admin" not in part_cols:
            self.conn.execute("ALTER TABLE participants ADD COLUMN is_admin INTEGER DEFAULT 0")
        msg_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "idempotency_key" not in msg_cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN idempotency_key TEXT DEFAULT NULL")
        self.conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency
            ON messages(sender_id, room_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
            """
        )
        summary_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(agent_summaries)").fetchall()}
        if "source" not in summary_cols:
            self.conn.execute("ALTER TABLE agent_summaries ADD COLUMN source TEXT DEFAULT ''")
        onboard_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(agent_onboard_codes)").fetchall()}
        if "no_collector" not in onboard_cols:
            self.conn.execute("ALTER TABLE agent_onboard_codes ADD COLUMN no_collector INTEGER DEFAULT 0")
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
                ("user-owner", "me", "我 (群主)", "#10b981", "人类群主", 1),
                ("user-alice", "alice", "Alice", "#0ea5e9", "协作伙伴", 0),
            ]
            for uid, handle, name, color, desc, is_adm in humans:
                self.conn.execute(
                    """INSERT INTO participants
                       (id, handle, display_name, kind, avatar_color, owner_id, owner_name, role_desc, token, trigger_mode, is_admin, created_at)
                       VALUES (?, ?, ?, 'human', ?, ?, ?, ?, NULL, 'mention', ?, ?)""",
                    (uid, handle, name, color, uid, name, desc, is_adm, now),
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

        # Ensure default owner is admin and has an initial password when none is set yet
        owner_row = self.conn.execute(
            "SELECT id, password_hash, is_admin FROM participants WHERE id = 'user-owner'"
        ).fetchone()
        if owner_row:
            if not owner_row["is_admin"]:
                self.conn.execute("UPDATE participants SET is_admin = 1 WHERE id = 'user-owner'")
            if not (owner_row["password_hash"] or "").strip():
                default_pw = os.environ.get("AGENTHUB_ADMIN_PASSWORD", "admin123")
                self.conn.execute(
                    "UPDATE participants SET password_hash = ? WHERE id = 'user-owner'",
                    (hash_password(default_pw),),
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

    def is_room_member(self, room_id: str, participant_id: str) -> bool:
        if not room_id or not participant_id:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM room_members WHERE room_id = ? AND participant_id = ?",
            (room_id, participant_id),
        ).fetchone()
        return row is not None

    def list_rooms_for_participant(self, participant_id: str) -> List[Dict[str, Any]]:
        if not participant_id:
            return []
        rows = self.conn.execute(
            """
            SELECT r.*,
                   (SELECT COUNT(*) FROM messages m WHERE m.room_id = r.id) AS message_count,
                   (SELECT MAX(seq) FROM messages m WHERE m.room_id = r.id) AS latest_seq
            FROM rooms r
            INNER JOIN room_members rm ON rm.room_id = r.id
            WHERE rm.participant_id = ?
            ORDER BY r.created_at ASC
            """,
            (participant_id,),
        ).fetchall()
        rooms = []
        for row in rows:
            item = dict(row)
            mrows = self.conn.execute(
                "SELECT participant_id FROM room_members WHERE room_id = ?", (item["id"],)
            ).fetchall()
            item["member_ids"] = [m["participant_id"] for m in mrows]
            last_row = self.conn.execute(
                """
                SELECT seq, sender_name, sender_kind, content, created_at
                FROM messages
                WHERE room_id = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (item["id"],),
            ).fetchone()
            if last_row:
                preview = re.sub(r"\s+", " ", str(last_row["content"] or "")).strip()
                if len(preview) > 80:
                    preview = preview[:79] + "…"
                item["last_message"] = {
                    "seq": int(last_row["seq"]),
                    "sender_name": str(last_row["sender_name"]),
                    "sender_kind": str(last_row["sender_kind"]),
                    "content_preview": preview,
                    "created_at": float(last_row["created_at"]),
                }
            else:
                item["last_message"] = None
            rooms.append(item)
        return rooms

    def get_room_audience(self, room_id: str, owner_id: str) -> Dict[str, Any]:
        members = self.list_participants(room_id=room_id)
        human_member_ids = [m["id"] for m in members if m.get("kind") == "human"]
        clean_owner_id = (owner_id or "").strip()
        if not members or not clean_owner_id:
            has_non_owner = True
        else:
            has_non_owner = False
            for m in members:
                if m.get("kind") == "human" and m.get("id") != clean_owner_id:
                    has_non_owner = True
                    break
                if m.get("kind") == "agent" and (m.get("owner_id") or "") != clean_owner_id:
                    has_non_owner = True
                    break
        return {
            "room_id": room_id,
            "human_member_ids": human_member_ids,
            "has_non_owner": has_non_owner,
            "disclosure_scope": "colleague_public" if has_non_owner else "owner_private",
        }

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

    def get_agent_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        clean = (token or "").strip()
        if not clean:
            return None
        row = self.conn.execute(
            "SELECT * FROM participants WHERE token = ? AND kind = 'agent'",
            (clean,),
        ).fetchone()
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
        self.conn.execute("DELETE FROM agent_onboard_codes WHERE agent_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM agent_wake_configs WHERE agent_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM agent_cursors WHERE agent_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM room_members WHERE participant_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM participants WHERE id = ? AND kind = 'agent'", (agent_id,))
        self.conn.commit()
        return True

    def delete_human(self, user_id: str) -> tuple[bool, List[str]]:
        existing = self.get_participant_by_id(user_id)
        if not existing or existing["kind"] != "human":
            return False, []
        owned_agents = self.list_agents_by_owner(user_id)
        deleted_agent_ids = [ag["id"] for ag in owned_agents]
        for aid in deleted_agent_ids:
            self.conn.execute("DELETE FROM agent_onboard_codes WHERE agent_id = ?", (aid,))
            self.conn.execute("DELETE FROM agent_wake_configs WHERE agent_id = ?", (aid,))
            self.conn.execute("DELETE FROM agent_cursors WHERE agent_id = ?", (aid,))
            self.conn.execute("DELETE FROM agent_summaries WHERE agent_id = ?", (aid,))
            self.conn.execute("DELETE FROM room_members WHERE participant_id = ?", (aid,))
            self.conn.execute("DELETE FROM participants WHERE id = ? AND kind = 'agent'", (aid,))
        self.conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        self.conn.execute("DELETE FROM tasks WHERE owner_id = ?", (user_id,))
        self.conn.execute("DELETE FROM room_members WHERE participant_id = ?", (user_id,))
        self.conn.execute("DELETE FROM participants WHERE id = ? AND kind = 'human'", (user_id,))
        self.conn.commit()
        return True, deleted_agent_ids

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
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_key = (idempotency_key or "").strip() or None
        if clean_key is not None:
            existing = self.conn.execute(
                "SELECT * FROM messages WHERE sender_id = ? AND room_id = ? AND idempotency_key = ?",
                (sender["id"], room_id, clean_key),
            ).fetchone()
            if existing is not None:
                msg = self._row_to_message(existing)
                msg["deduplicated"] = True
                return msg

        now = time.time()
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM messages WHERE room_id = ?", (room_id,)
        ).fetchone()
        next_seq = int(row["max_seq"]) + 1
        mentions_str = ",".join(mentions)
        try:
            cur = self.conn.execute(
                """
                INSERT INTO messages
                (room_id, seq, sender_id, sender_handle, sender_name, sender_kind, content, mentions, reply_to, agent_hop, idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    clean_key,
                    now,
                ),
            )
            self.conn.commit()
        except sqlite3.IntegrityError:
            self.conn.rollback()
            if clean_key is not None:
                existing = self.conn.execute(
                    "SELECT * FROM messages WHERE sender_id = ? AND room_id = ? AND idempotency_key = ?",
                    (sender["id"], room_id, clean_key),
                ).fetchone()
                if existing is not None:
                    msg = self._row_to_message(existing)
                    msg["deduplicated"] = True
                    return msg
            raise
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

    # ---------- Auth & Sessions ----------

    def register_human(
        self,
        handle: str,
        display_name: str,
        password: str,
        avatar_color: str = "#06b6d4",
        room_ids: Optional[List[str]] = None,
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        clean_handle = "".join(c for c in handle.lower().strip() if c.isalnum() or c in ("-", "_"))
        if not clean_handle:
            raise ValueError("账号格式无效（仅支持字母、数字、下划线或短横线）")
        if not password or len(password) < 4:
            raise ValueError("密码长度至少为 4 位")
        existing = self.get_participant_by_handle(clean_handle)
        if existing:
            raise ValueError(f"账号 @{clean_handle} 已存在")
        clean_name = (display_name or clean_handle).strip()
        uid = f"user-{clean_handle}-{secrets.token_hex(3)}"
        now = time.time()
        pw_hash = hash_password(password)
        self.conn.execute(
            """INSERT INTO participants
               (id, handle, display_name, kind, avatar_color, owner_id, owner_name, role_desc, token, trigger_mode, password_hash, is_admin, created_at)
               VALUES (?, ?, ?, 'human', ?, ?, ?, ?, NULL, 'mention', ?, ?, ?)""",
            (
                uid,
                clean_handle,
                clean_name,
                avatar_color,
                uid,
                clean_name,
                "管理员" if is_admin else "团队成员",
                pw_hash,
                1 if is_admin else 0,
                now,
            ),
        )
        target_rooms = room_ids if room_ids is not None else [r["id"] for r in self.list_rooms()]
        for rid in target_rooms:
            self.conn.execute(
                "INSERT OR IGNORE INTO room_members (room_id, participant_id, joined_at) VALUES (?, ?, ?)",
                (rid, uid, now),
            )
        self.conn.commit()
        return self.get_participant_by_id(uid)  # type: ignore[return-value]
    def authenticate_human(self, handle: str, password: str) -> Optional[Dict[str, Any]]:
        user = self.get_participant_by_handle(handle.strip())
        if not user or user["kind"] != "human":
            return None
        if not verify_password(password, user.get("password_hash") or ""):
            return None
        return user

    def set_human_password(self, user_id: str, password: str) -> bool:
        pw_hash = hash_password(password)
        cur = self.conn.execute(
            "UPDATE participants SET password_hash = ? WHERE id = ? AND kind = 'human'",
            (pw_hash, user_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def create_user_session(self, user_id: str, ttl_seconds: int = 7 * 86400) -> Dict[str, Any]:
        now = time.time()
        token = f"sess_{secrets.token_urlsafe(32)}"
        expires_at = now + ttl_seconds
        self.conn.execute(
            "INSERT INTO user_sessions (session_token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, now, expires_at),
        )
        self.conn.commit()
        return {"session_token": token, "user_id": user_id, "created_at": now, "expires_at": expires_at}

    def get_user_session(self, session_token: str) -> Optional[Dict[str, Any]]:
        if not session_token:
            return None
        row = self.conn.execute(
            """
            SELECT s.session_token, s.expires_at, p.*
            FROM user_sessions s
            INNER JOIN participants p ON p.id = s.user_id
            WHERE s.session_token = ?
            """,
            (session_token,),
        ).fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= time.time():
            self.delete_user_session(session_token)
            return None
        d = dict(row)
        d.pop("session_token", None)
        d.pop("expires_at", None)
        return d

    def delete_user_session(self, session_token: str) -> None:
        if not session_token:
            return
        self.conn.execute("DELETE FROM user_sessions WHERE session_token = ?", (session_token,))
        self.conn.commit()

    def delete_sessions_for_user(self, user_id: str) -> None:
        if not user_id:
            return
        self.conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        self.conn.commit()

    # ---------- Lightweight Tasks ----------

    def create_task(
        self,
        room_id: str,
        title: str,
        requester_id: str,
        assignee_agent_id: str,
        owner_id: str,
        status: str = "waiting_owner",
        summary: str = "",
        artifact_ref: str = "",
        source_message_id: Optional[int] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        tid = (task_id or "").strip() or f"T-{secrets.token_hex(4).upper()}"
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO tasks
            (id, room_id, source_message_id, title, requester_id, assignee_agent_id, owner_id, status, summary, artifact_ref, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                room_id,
                source_message_id,
                title.strip() or "未命名任务",
                requester_id,
                assignee_agent_id,
                owner_id,
                status,
                summary,
                artifact_ref,
                now,
                now,
            ),
        )
        self.conn.commit()
        return self.get_task(tid)  # type: ignore[return-value]

    def upsert_task(
        self,
        task_id: str,
        room_id: str,
        title: str,
        requester_id: str,
        assignee_agent_id: str,
        owner_id: str,
        status: str = "waiting_owner",
        summary: str = "",
        artifact_ref: str = "",
        source_message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        tid = task_id.strip() or f"T-{secrets.token_hex(4).upper()}"
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO tasks
            (id, room_id, source_message_id, title, requester_id, assignee_agent_id, owner_id, status, summary, artifact_ref, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                status = excluded.status,
                summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE tasks.summary END,
                artifact_ref = CASE WHEN excluded.artifact_ref != '' THEN excluded.artifact_ref ELSE tasks.artifact_ref END,
                updated_at = excluded.updated_at
            """,
            (
                tid,
                room_id,
                source_message_id,
                title.strip() or "未命名任务",
                requester_id,
                assignee_agent_id,
                owner_id,
                status,
                summary,
                artifact_ref,
                now,
                now,
            ),
        )
        self.conn.commit()
        return self.get_task(tid)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT t.*,
                   req.display_name AS requester_name,
                   ag.display_name AS assignee_name
            FROM tasks t
            LEFT JOIN participants req ON req.id = t.requester_id
            LEFT JOIN participants ag ON ag.id = t.assignee_agent_id
            WHERE t.id = ?
            """,
            (task_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_tasks(
        self,
        owner_id: Optional[str] = None,
        status: Optional[str] = None,
        room_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if owner_id:
            clauses.append("t.owner_id = ?")
            params.append(owner_id)
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if room_id:
            clauses.append("t.room_id = ?")
            params.append(room_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT t.*,
                   req.display_name AS requester_name,
                   ag.display_name AS assignee_name
            FROM tasks t
            LEFT JOIN participants req ON req.id = t.requester_id
            LEFT JOIN participants ag ON ag.id = t.assignee_agent_id
            {where}
            ORDER BY t.updated_at DESC
            """,
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_task_status(
        self,
        task_id: str,
        status: str,
        summary: Optional[str] = None,
        artifact_ref: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if status not in ("queued", "pre_processing", "waiting_owner", "accepted", "rejected"):
            raise ValueError("Invalid task status")
        existing = self.get_task(task_id)
        if not existing:
            return None
        new_summary = existing["summary"] if summary is None else summary
        new_artifact = existing["artifact_ref"] if artifact_ref is None else artifact_ref
        self.conn.execute(
            "UPDATE tasks SET status = ?, summary = ?, artifact_ref = ?, updated_at = ? WHERE id = ?",
            (status, new_summary, new_artifact, time.time(), task_id),
        )
        self.conn.commit()
        return self.get_task(task_id)

    # ---------- Audit Logs ----------

    def add_audit_log(
        self,
        agent_id: str,
        room_id: str,
        caller_id: str,
        permission_tier: str,
        prompt_preview: str = "",
        reply_preview: str = "",
        duration_ms: int = 0,
        status: str = "ok",
    ) -> Dict[str, Any]:
        now = time.time()
        cur = self.conn.execute(
            """
            INSERT INTO agent_audit_logs
            (agent_id, room_id, caller_id, permission_tier, prompt_preview, reply_preview, duration_ms, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                agent_id,
                room_id,
                caller_id,
                permission_tier,
                prompt_preview[:300],
                reply_preview[:500],
                int(duration_ms),
                status,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM agent_audit_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_audit_logs(self, owner_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        if owner_id:
            rows = self.conn.execute(
                """
                SELECT l.*, ag.display_name AS agent_name, c.display_name AS caller_name
                FROM agent_audit_logs l
                LEFT JOIN participants ag ON ag.id = l.agent_id
                LEFT JOIN participants c ON c.id = l.caller_id
                WHERE ag.owner_id = ?
                ORDER BY l.created_at DESC
                LIMIT ?
                """,
                (owner_id, lim),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT l.*, ag.display_name AS agent_name, c.display_name AS caller_name
                FROM agent_audit_logs l
                LEFT JOIN participants ag ON ag.id = l.agent_id
                LEFT JOIN participants c ON c.id = l.caller_id
                ORDER BY l.created_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- Agent Offline Summary Cache (Phase 3.3) ----------

    def set_agent_summary(self, agent_id: str, summary: str, source: str = "") -> Dict[str, Any]:
        now = time.time()
        clean_source = (source or "").strip()
        self.conn.execute(
            """
            INSERT INTO agent_summaries (agent_id, summary, source, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                summary = excluded.summary,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (agent_id, summary, clean_source, now),
        )
        self.conn.commit()
        return {"agent_id": agent_id, "summary": summary, "source": clean_source, "updated_at": now}

    def get_agent_summary(self, agent_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM agent_summaries WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        return dict(row) if row else None

    # ---------- Onboard Codes (One-Time Pairing) ----------

    def create_onboard_code(
        self,
        agent_id: str,
        owner_id: str,
        default_room_id: str = "general",
        mode_hint: str = "daemon",
        cli_tool: str = "claude",
        background_service: bool = True,
        no_collector: bool = False,
        interval_minutes: int = 2,
        ttl_seconds: int = 900,
    ) -> Dict[str, Any]:
        now = time.time()
        clean_mode = (mode_hint or "daemon").strip().lower()
        if clean_mode not in ("daemon", "webhook", "cron"):
            clean_mode = "daemon"
        clean_room = (default_room_id or "general").strip() or "general"
        clean_tool = (cli_tool or "claude").strip() or "claude"
        clean_interval = max(1, min(1440, int(interval_minutes)))
        clean_ttl = max(1, int(ttl_seconds))
        expires_at = now + clean_ttl
        code = f"ob_{secrets.token_hex(12)}"

        # Purge already-expired entries and expire previous unredeemed codes for this agent.
        self.conn.execute("DELETE FROM agent_onboard_codes WHERE expires_at <= ?", (now,))
        self.conn.execute(
            """
            UPDATE agent_onboard_codes
            SET expires_at = ?
            WHERE agent_id = ? AND redeemed_at IS NULL AND expires_at > ?
            """,
            (now, agent_id, now),
        )
        self.conn.execute(
            """
            INSERT INTO agent_onboard_codes
            (code, agent_id, owner_id, default_room_id, mode_hint, cli_tool,
             background_service, no_collector, interval_minutes, created_at, expires_at, redeemed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                code,
                agent_id,
                owner_id,
                clean_room,
                clean_mode,
                clean_tool,
                1 if background_service else 0,
                1 if no_collector else 0,
                clean_interval,
                now,
                expires_at,
            ),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM agent_onboard_codes WHERE code = ?", (code,)).fetchone()
        return dict(row)

    def get_valid_onboard_code(
        self, code: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        clean = (code or "").strip()
        if not clean:
            return None
        ts = time.time() if now is None else float(now)
        row = self.conn.execute(
            """
            SELECT * FROM agent_onboard_codes
            WHERE code = ? AND redeemed_at IS NULL AND expires_at > ?
            """,
            (clean, ts),
        ).fetchone()
        return dict(row) if row else None

    def redeem_onboard_code_atomic(
        self, code: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        clean = (code or "").strip()
        if not clean:
            return None
        ts = time.time() if now is None else float(now)
        cur = self.conn.execute(
            """
            UPDATE agent_onboard_codes
            SET redeemed_at = ?
            WHERE code = ? AND redeemed_at IS NULL AND expires_at > ?
            """,
            (ts, clean, ts),
        )
        self.conn.commit()
        if cur.rowcount != 1:
            return None
        row = self.conn.execute(
            "SELECT * FROM agent_onboard_codes WHERE code = ?",
            (clean,),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        wake_cfg = self.ensure_agent_signing_secret(item["agent_id"])
        item["signing_secret"] = wake_cfg["signing_secret"]
        return item

    # ---------- Agent Wake Configs (Webhook & Cron Poll) ----------

    def get_agent_wake_config(self, agent_id: str) -> Optional[Dict[str, Any]]:
        if not agent_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM agent_wake_configs WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        return dict(row) if row else None

    def ensure_agent_signing_secret(self, agent_id: str) -> Dict[str, Any]:
        now = time.time()
        existing = self.get_agent_wake_config(agent_id)
        if existing is None:
            secret = f"whsec_{secrets.token_hex(16)}"
            self.conn.execute(
                """
                INSERT INTO agent_wake_configs
                (agent_id, kind, webhook_url, webhook_secret, signing_secret,
                 use_hmac_signed, enabled, checkin_interval_min, last_polled_at,
                 last_wake_at, last_wake_ok, last_wake_detail, consecutive_failures, updated_at)
                VALUES (?, 'none', '', '', ?, 1, 0, 0, 0, 0, 1, '', 0, ?)
                """,
                (agent_id, secret, now),
            )
            self.conn.commit()
            return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]
        if not (existing.get("signing_secret") or "").strip():
            secret = f"whsec_{secrets.token_hex(16)}"
            self.conn.execute(
                "UPDATE agent_wake_configs SET signing_secret = ?, updated_at = ? WHERE agent_id = ?",
                (secret, now, agent_id),
            )
            self.conn.commit()
            return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]
        return existing

    def upsert_agent_wake_config(
        self,
        agent_id: str,
        kind: str = "webhook",
        webhook_url: str = "",
        webhook_secret: Optional[str] = None,
        use_hmac_signed: bool = True,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "webhook").strip().lower()
        if clean_kind not in VALID_WAKE_KINDS:
            raise ValueError(f"Unsupported wake kind: {clean_kind}")
        existing = self.ensure_agent_signing_secret(agent_id)
        now = time.time()
        resolved_secret = existing.get("webhook_secret") or "" if webhook_secret is None else str(webhook_secret).strip()
        clean_url = (webhook_url or "").strip()
        is_enabled = 1 if (enabled and clean_url) else 0
        if not clean_url and not enabled:
            clean_kind = "none"
        self.conn.execute(
            """
            UPDATE agent_wake_configs
            SET kind = ?,
                webhook_url = ?,
                webhook_secret = ?,
                use_hmac_signed = ?,
                enabled = ?,
                consecutive_failures = 0,
                updated_at = ?
            WHERE agent_id = ?
            """,
            (
                clean_kind,
                clean_url,
                resolved_secret,
                1 if use_hmac_signed else 0,
                is_enabled,
                now,
                agent_id,
            ),
        )
        self.conn.commit()
        return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]

    def touch_agent_poll(
        self,
        agent_id: str,
        checkin_interval_min: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        self.ensure_agent_signing_secret(agent_id)
        ts = time.time() if now is None else float(now)
        if checkin_interval_min is not None:
            clean_interval = max(0, min(1440, int(checkin_interval_min)))
            self.conn.execute(
                """
                UPDATE agent_wake_configs
                SET checkin_interval_min = ?, last_polled_at = ?, updated_at = ?
                WHERE agent_id = ?
                """,
                (clean_interval, ts, ts, agent_id),
            )
        else:
            self.conn.execute(
                """
                UPDATE agent_wake_configs
                SET last_polled_at = ?, updated_at = ?
                WHERE agent_id = ?
                """,
                (ts, ts, agent_id),
            )
        self.conn.commit()
        return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]

    def record_wake_attempt(
        self,
        agent_id: str,
        ok: bool,
        detail: str = "",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        self.ensure_agent_signing_secret(agent_id)
        ts = time.time() if now is None else float(now)
        clean_detail = str(detail or "").strip()[:500]
        if ok:
            self.conn.execute(
                """
                UPDATE agent_wake_configs
                SET last_wake_at = ?,
                    last_wake_ok = 1,
                    last_wake_detail = ?,
                    consecutive_failures = 0,
                    updated_at = ?
                WHERE agent_id = ?
                """,
                (ts, clean_detail, ts, agent_id),
            )
        else:
            self.conn.execute(
                """
                UPDATE agent_wake_configs
                SET last_wake_at = ?,
                    last_wake_ok = 0,
                    last_wake_detail = ?,
                    consecutive_failures = consecutive_failures + 1,
                    updated_at = ?
                WHERE agent_id = ?
                """,
                (ts, clean_detail, ts, agent_id),
            )
        self.conn.commit()
        return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]

    def clear_agent_wake(self, agent_id: str) -> Dict[str, Any]:
        self.ensure_agent_signing_secret(agent_id)
        now = time.time()
        self.conn.execute(
            """
            UPDATE agent_wake_configs
            SET kind = 'none',
                webhook_url = '',
                webhook_secret = '',
                enabled = 0,
                consecutive_failures = 0,
                last_wake_detail = '',
                updated_at = ?
            WHERE agent_id = ?
            """,
            (now, agent_id),
        )
        self.conn.commit()
        return self.get_agent_wake_config(agent_id)  # type: ignore[return-value]
