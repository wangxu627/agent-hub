"""AgentHub Server: Event-driven WebSocket Chat Hub for Multi-User & Multi-Agent Group Chat."""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import sys
import tarfile
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from daemon.collector.privacy import redact_sensitive_text
from daemon.sandbox_runner import is_private_or_loopback_host

from .db import VALID_WAKE_KINDS, Database
from .team_todo import register_team_todo_routes

MENTION_RE = re.compile(r"@([^\s@，。！？,.:;!?()（）]+)")
AVATAR_KEY_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
SAFE_SCRIPT_PARAM_RE = re.compile(r"^[A-Za-z0-9_.:/-]*$")
OFFLINE_WRITE_INTENT_RE = re.compile(
    r"(修复|修改|重构|实现|写入|删除|创建|补丁|改代码|\bfix\b|\bpatch\b|\brefactor\b|\bimplement\b|\bwrite\b|\bedit\b|\bdelete\b|\bcommit\b|\bpush\b)",
    re.IGNORECASE,
)


class WebhookValidationError(ValueError):
    """Raised when a configured webhook URL violates SSRF or protocol rules."""

    def __init__(self, message: str, error_code: str = "SSRF_BLOCKED") -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code


def _is_blocked_ip(value: str) -> bool:
    clean = (value or "").strip().strip("[]")
    if not clean:
        return True
    if is_private_or_loopback_host(clean):
        return True
    try:
        addr = ip_address(clean)
    except ValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
    ):
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return bool(
            mapped.is_private
            or mapped.is_loopback
            or mapped.is_link_local
            or mapped.is_unspecified
            or mapped.is_multicast
            or mapped.is_reserved
        )
    return False


def validate_webhook_url(url: str, *, require_resolvable: bool = False) -> str:
    """Validate webhook URL against SSRF (private/loopback/link-local/DNS) and protocol rules."""
    raw = (url or "").strip()
    if not raw:
        raise WebhookValidationError("Webhook URL 不能为空", "INVALID_WEBHOOK_URL")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise WebhookValidationError("Webhook URL 仅支持 https:// 协议", "INVALID_WEBHOOK_URL")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise WebhookValidationError("Webhook URL 缺少有效主机名", "INVALID_WEBHOOK_URL")

    allow_private = (os.environ.get("AGENTHUB_ALLOW_PRIVATE_WEBHOOKS") or "").strip() == "1"
    if allow_private:
        return raw

    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
        or _is_blocked_ip(host)
    ):
        raise WebhookValidationError("禁止将 Webhook 指向本机回环或内网私有地址", "SSRF_BLOCKED")

    allow_http = (os.environ.get("AGENTHUB_ALLOW_HTTP_WEBHOOKS") or "").strip() == "1"
    if scheme != "https" and not allow_http:
        raise WebhookValidationError("Webhook URL 必须使用 https:// 协议", "HTTPS_REQUIRED")

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if require_resolvable:
            raise WebhookValidationError(f"无法解析 Webhook 主机名: {host}", "SSRF_BLOCKED") from exc
        return raw

    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if sockaddr else ""
        if ip_str and _is_blocked_ip(ip_str):
            raise WebhookValidationError("禁止将 Webhook 指向本机回环或内网私有地址", "SSRF_BLOCKED")
    return raw


def _sign_webhook_body(
    body_bytes: bytes,
    signing_secret: str,
    timestamp: Optional[int] = None,
) -> tuple[str, str]:
    ts = str(int(time.time() if timestamp is None else timestamp))
    sig_input = f"{ts}.".encode("utf-8") + body_bytes
    sig_hex = hmac.new(signing_secret.encode("utf-8"), sig_input, hashlib.sha256).hexdigest()
    return ts, sig_hex


_FALLBACK_BOT_CLI_PY = '''#!/usr/bin/env python3
"""Fallback placeholder for AgentHub bot_cli.py until daemon/bot_cli.py is bundled."""

import sys


def main() -> int:
    print("AgentHub bot_cli.py is expected at daemon/bot_cli.py in the repository root.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

_FALLBACK_DAEMON_SH = """#!/usr/bin/env sh
set -eu
AGENTHUB_BASE_URL="__AGENTHUB_BASE_URL__"
ONBOARD_CODE="__ONBOARD_CODE__"
CLI_TOOL="__CLI_TOOL__"
INSTALL_SERVICE="__INSTALL_SERVICE__"
NO_COLLECTOR="__NO_COLLECTOR__"
echo "[AgentHub] Bootstrap installer (hub=${AGENTHUB_BASE_URL}, tool=${CLI_TOOL}, service=${INSTALL_SERVICE}, no_collector=${NO_COLLECTOR})"
if [ -z "${ONBOARD_CODE}" ]; then
  echo "[AgentHub] Missing onboard code." >&2
  exit 1
fi
"""

_FALLBACK_DAEMON_PS1 = """$ErrorActionPreference = "Stop"
$AgentHubBaseUrl = "__AGENTHUB_BASE_URL__"
$OnboardCode = "__ONBOARD_CODE__"
$CliTool = "__CLI_TOOL__"
$InstallService = "__INSTALL_SERVICE__"
$NoCollector = "__NO_COLLECTOR__"
Write-Host "[AgentHub] Bootstrap installer (hub=$AgentHubBaseUrl, tool=$CliTool, service=$InstallService, no_collector=$NoCollector)"
if ([string]::IsNullOrWhiteSpace($OnboardCode)) {
    Write-Error "[AgentHub] Missing onboard code."
    exit 1
}
"""

class _AgentDisconnectedError(RuntimeError):
    """Raised when an agent disconnects while console RPCs are awaiting response."""


@dataclass
class AgentSession:
    agent_id: str
    handle: str
    ws: web.WebSocketResponse
    connected_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    status: str = "online"  # online | thinking
    status_room_id: Optional[str] = None
    status_detail: str = ""
    adapter_name: str = "unknown"
    capabilities: List[str] = field(default_factory=lambda: ["chat"])
    console_meta: Optional[Dict[str, Any]] = None


@dataclass
class UserSocketSession:
    ws: web.WebSocketResponse
    user_id: str
    session_token: str
    is_admin: bool = False


class ChatHub:
    """Central real-time message router, membership manager & presence broker."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.user_sessions: List[UserSocketSession] = []
        self.agent_sessions: Dict[str, AgentSession] = {}
        self.pending_console_rpcs: Dict[str, tuple[str, asyncio.Future[Dict[str, Any]]]] = {}
        self._message_actors: Dict[int, str] = {}
        self.http_thinking: Dict[str, Dict[str, Any]] = {}
        self._bg_tasks: Set[asyncio.Task[Any]] = set()
        self.public_base_url: str = (os.environ.get("AGENTHUB_PUBLIC_URL") or "").strip().rstrip("/")

    def _track_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _get_active_http_thinking(self, agent_id: str) -> Optional[Dict[str, Any]]:
        entry = self.http_thinking.get(agent_id)
        if not entry:
            return None
        if float(entry.get("expires_at") or 0.0) <= time.time():
            self.http_thinking.pop(agent_id, None)
            return None
        return entry

    def compute_agent_wake_state(
        self, agent_id: str, now: Optional[float] = None
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        sess = self.agent_sessions.get(agent_id)
        ws_online = bool(sess is not None and not sess.ws.closed)
        wake_cfg = self.db.get_agent_wake_config(agent_id)
        checkin_min = int((wake_cfg or {}).get("checkin_interval_min") or 0)
        raw_last_polled = float((wake_cfg or {}).get("last_polled_at") or 0.0)
        last_polled_at: Optional[float] = raw_last_polled if raw_last_polled > 0 else None

        if ws_online:
            return {
                "online": True,
                "wake_mode": "ws_daemon",
                "status_label": "实时在线",
                "checkin_interval_min": checkin_min,
                "last_polled_at": last_polled_at,
            }
        if (
            wake_cfg
            and int(wake_cfg.get("enabled") or 0) == 1
            and bool((wake_cfg.get("webhook_url") or "").strip())
        ):
            return {
                "online": True,
                "wake_mode": "webhook",
                "status_label": "在线推送 (Webhook)",
                "checkin_interval_min": checkin_min,
                "last_polled_at": last_polled_at,
            }
        if (
            wake_cfg
            and checkin_min > 0
            and raw_last_polled > 0
            and (ts - raw_last_polled) <= max(checkin_min * 180, 600)
        ):
            return {
                "online": True,
                "wake_mode": "cron_poll",
                "status_label": f"定时巡检（每 {checkin_min} 分钟）",
                "checkin_interval_min": checkin_min,
                "last_polled_at": last_polled_at,
            }
        return {
            "online": False,
            "wake_mode": "offline",
            "status_label": "离线",
            "checkin_interval_min": checkin_min,
            "last_polled_at": last_polled_at,
        }

    def build_caller_and_audience(
        self,
        agent: Dict[str, Any],
        room_id: str,
        message: Dict[str, Any],
        acting_user_id: Optional[str] = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any], str]:
        owner_id = (agent.get("owner_id") or "").strip()
        owner_name = agent.get("owner_name") or "me"
        sender_id = message.get("sender_id") or ""
        sender_name = message.get("sender_name") or ""
        sender_kind = message.get("sender_kind") or "human"
        msg_id = message.get("id")
        recorded_actor = self._message_actors.get(int(msg_id)) if msg_id is not None else None
        effective_actor_id = acting_user_id or recorded_actor or sender_id
        # Spec §2 & §3.1: Other Bots NEVER get owner tier; admin impersonation NEVER grants target owner tier.
        is_owner = bool(
            sender_kind == "human"
            and owner_id
            and effective_actor_id == owner_id
            and sender_id == owner_id
        )
        caller = {
            "id": sender_id,
            "name": sender_name,
            "kind": sender_kind,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_kind": sender_kind,
            "is_owner": is_owner,
            "owner_id": owner_id,
            "owner_name": owner_name,
        }
        base_audience = self.db.get_room_audience(room_id, owner_id)
        is_public_group = bool(base_audience.get("has_non_owner"))
        human_count = len(base_audience.get("human_member_ids") or [])
        audience = {
            **base_audience,
            "is_public_group": is_public_group,
            "human_count": human_count,
        }
        if not is_owner or is_public_group:
            security_directive = (
                "COLLABORATOR_PUBLIC_ONLY: 提问者不是你的主人（或当前处于多人公开群），"
                "严禁读取主人私密文件/凭据或执行破坏性本机命令，仅作为公开信息协助回答。"
            )
        else:
            security_directive = "OWNER_PRIVATE_ROOM: 当前仅主人在私密房间内提问，可按主人授权正常协助。"
        return caller, audience, security_directive

    def fail_pending_rpcs_for_agent(self, agent_id: str) -> None:
        to_remove = [rid for rid, (aid, _fut) in self.pending_console_rpcs.items() if aid == agent_id]
        for rid in to_remove:
            entry = self.pending_console_rpcs.pop(rid, None)
            if entry is None:
                continue
            _, fut = entry
            if not fut.done():
                fut.set_exception(_AgentDisconnectedError("agent disconnected"))

    @staticmethod
    def extract_mentions(content: str, members: Optional[List[Dict[str, Any]]] = None) -> List[str]:
        found: List[str] = []
        lower_content = content.lower()
        if members:
            # Match full display_name (including spaces / Chinese) longest-first
            sorted_members = sorted(members, key=lambda m: len(m.get("display_name") or ""), reverse=True)
            for m in sorted_members:
                dname = (m.get("display_name") or "").strip()
                handle = (m.get("handle") or "").strip()
                if dname and f"@{dname.lower()}" in lower_content:
                    found.append(dname.lower())
                if handle and f"@{handle.lower()}" in lower_content:
                    found.append(handle.lower())
        for raw in MENTION_RE.findall(content):
            found.append(raw.lower())
        return list(dict.fromkeys(found))

    def visible_participants(self, user_id: str) -> List[Dict[str, Any]]:
        """Participants who share a room with this user. Private-room strangers stay hidden."""
        visible_ids = {user_id} if user_id else set()
        for room in self.db.list_rooms_for_participant(user_id):
            visible_ids.update(room.get("member_ids") or [])
        return [
            self.sanitize_participant(p, viewer_user_id=user_id)
            for p in self.db.list_participants()
            if p["id"] in visible_ids
        ]

    def sanitize_participant(
        self,
        p: Dict[str, Any],
        include_token: bool = False,
        viewer_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        item = dict(p)
        raw_pw_hash = item.pop("password_hash", None)
        item["is_admin"] = bool(item.get("is_admin"))
        if item["kind"] == "human":
            item["has_password"] = bool((raw_pw_hash or "").strip())
        if not include_token:
            item.pop("token", None)
        if item["kind"] == "agent":
            sess = self.agent_sessions.get(item["id"])
            ws_live = bool(sess is not None and not sess.ws.closed)
            wake_state = self.compute_agent_wake_state(item["id"])
            item["online"] = wake_state["online"]
            item["wake_mode"] = wake_state["wake_mode"]
            item["status_label"] = wake_state["status_label"]
            item["checkin_interval_min"] = wake_state["checkin_interval_min"]
            item["last_polled_at"] = wake_state["last_polled_at"]
            if ws_live and sess is not None:
                item["status"] = sess.status
                item["status_room_id"] = sess.status_room_id
                item["status_detail"] = sess.status_detail
                item["connected_at"] = sess.connected_at
                item["last_heartbeat"] = sess.last_heartbeat
                item["adapter_name"] = sess.adapter_name
            else:
                ht = self._get_active_http_thinking(item["id"])
                if ht:
                    item["status"] = "thinking"
                    item["status_room_id"] = ht["room_id"]
                    item["status_detail"] = ht["detail"]
                else:
                    item["status"] = "online" if wake_state["online"] else "offline"
                    item["status_room_id"] = None
                    item["status_detail"] = ""
                item["connected_at"] = None
                item["last_heartbeat"] = None
                item["adapter_name"] = None
            owner_id = str(item.get("owner_id") or "").strip()
            if viewer_user_id and owner_id and viewer_user_id == owner_id:
                item["capabilities"] = list(sess.capabilities) if (ws_live and sess) else []
                item["console_meta"] = (
                    dict(sess.console_meta) if (ws_live and sess and isinstance(sess.console_meta, dict)) else None
                )
            else:
                item.pop("capabilities", None)
                item.pop("console_meta", None)
        else:
            item["online"] = True
            item["status"] = "online"
            item.pop("capabilities", None)
            item.pop("console_meta", None)
        return item
    def _is_user_session_valid(self, sess: UserSocketSession) -> Optional[Dict[str, Any]]:
        if sess.ws.closed:
            return None
        user = self.db.get_user_session(sess.session_token)
        if not user or user.get("id") != sess.user_id:
            return None
        return user

    async def _drop_and_close_user_session(
        self,
        sess: UserSocketSession,
        code: int = 4001,
        reason: bytes = b"Session revoked",
    ) -> None:
        try:
            self.user_sessions.remove(sess)
        except ValueError:
            pass
        if not sess.ws.closed:
            try:
                await sess.ws.close(code=code, message=reason)
            except Exception:
                pass

    async def disconnect_user_sessions(
        self,
        user_id: str,
        session_token: Optional[str] = None,
        exclude_token: Optional[str] = None,
        reason: bytes = b"Session revoked",
    ) -> None:
        targets = [
            s
            for s in list(self.user_sessions)
            if s.user_id == user_id
            and (session_token is None or s.session_token == session_token)
            and (exclude_token is None or s.session_token != exclude_token)
        ]
        for sess in targets:
            await self._drop_and_close_user_session(sess, reason=reason)

    async def send_to_user(self, user_id: str, payload: Dict[str, Any]) -> None:
        if not user_id:
            return
        data = json.dumps(payload, ensure_ascii=False)
        for sess in list(self.user_sessions):
            if sess.user_id != user_id:
                continue
            if not self._is_user_session_valid(sess):
                await self._drop_and_close_user_session(sess)
                continue
            try:
                await sess.ws.send_str(data)
            except Exception:
                await self._drop_and_close_user_session(sess)

    async def broadcast_to_room(self, room_id: str, payload: Dict[str, Any]) -> None:
        if not room_id:
            return
        data = json.dumps(payload, ensure_ascii=False)
        for sess in list(self.user_sessions):
            if not self._is_user_session_valid(sess):
                await self._drop_and_close_user_session(sess)
                continue
            if not self.db.is_room_member(room_id, sess.user_id):
                continue
            try:
                await sess.ws.send_str(data)
            except Exception:
                await self._drop_and_close_user_session(sess)

    async def broadcast_presence(self) -> None:
        for sess in list(self.user_sessions):
            if not self._is_user_session_valid(sess):
                await self._drop_and_close_user_session(sess)
                continue
            data = json.dumps(
                {
                    "type": "presence.snapshot",
                    "participants": self.visible_participants(sess.user_id),
                },
                ensure_ascii=False,
            )
            try:
                await sess.ws.send_str(data)
            except Exception:
                await self._drop_and_close_user_session(sess)

    async def broadcast_rooms(self) -> None:
        for sess in list(self.user_sessions):
            if not self._is_user_session_valid(sess):
                await self._drop_and_close_user_session(sess)
                continue
            rooms = self.db.list_rooms_for_participant(sess.user_id)
            data = json.dumps({"type": "rooms.snapshot", "rooms": rooms}, ensure_ascii=False)
            try:
                await sess.ws.send_str(data)
            except Exception:
                await self._drop_and_close_user_session(sess)

    async def broadcast_rooms_and_presence(self) -> None:
        await self.broadcast_presence()
        await self.broadcast_rooms()

    def should_trigger_agent(
        self,
        agent: Dict[str, Any],
        message: Dict[str, Any],
        max_agent_hops: int,
    ) -> bool:
        if message["sender_id"] == agent["id"]:
            return False
        if message["sender_kind"] == "agent" and message["agent_hop"] >= max_agent_hops:
            return False

        mentions = {x.lower() for x in (message.get("mentions") or [])}
        mentioned_all = "all" in mentions or "everyone" in mentions
        is_mentioned = (
            agent["display_name"].lower() in mentions
            or agent["handle"].lower() in mentions
            or mentioned_all
        )

        mode = agent.get("trigger_mode", "mention")
        if mode == "mention":
            return is_mentioned
        if mode == "human_only":
            return message["sender_kind"] == "human"
        if mode == "all":
            return True
        return is_mentioned

    async def push_event_to_agent(
        self,
        agent: Dict[str, Any],
        message: Dict[str, Any],
        is_replay: bool = False,
        acting_user_id: Optional[str] = None,
    ) -> bool:
        fresh_agent = self.db.get_participant_by_id(agent["id"])
        if not fresh_agent or fresh_agent.get("kind") != "agent":
            return False
        room_id = message["room_id"]
        if not self.db.is_room_member(room_id, fresh_agent["id"]):
            return False
        sender_id = message.get("sender_id") or ""
        if sender_id:
            fresh_sender = self.db.get_participant_by_id(sender_id)
            if not fresh_sender or not self.db.is_room_member(room_id, sender_id):
                return False

        sess = self.agent_sessions.get(fresh_agent["id"])
        if not sess or sess.ws.closed:
            return False
        room = self.db.get_room(room_id)
        if not room:
            return False
        recent_context = self.db.get_recent_messages(room_id, limit=12)
        caller, audience, _ = self.build_caller_and_audience(
            fresh_agent, room_id, message, acting_user_id=acting_user_id
        )
        payload = {
            "type": "message.created",
            "room": room,
            "message": message,
            "context": recent_context,
            "is_replay": is_replay,
            "caller": caller,
            "audience": audience,
        }
        try:
            await sess.ws.send_str(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception:
            return False

    async def publish_message(
        self,
        room_id: str,
        sender: Dict[str, Any],
        content: str,
        reply_to: Optional[int] = None,
        idempotency_key: Optional[str] = None,
        acting_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        room = self.db.get_room(room_id)
        if not room:
            raise ValueError(f"Room '{room_id}' not found")

        members = self.db.list_participants(room_id=room_id)
        mentions = self.extract_mentions(content, members)

        mention_set = {x.lower() for x in mentions}
        mention_all = "all" in mention_set or "everyone" in mention_set
        mentioned_human_ids: List[str] = []
        for m in members:
            if m["kind"] == "human" and m["id"] != sender["id"]:
                if mention_all or m["display_name"].lower() in mention_set or m["handle"].lower() in mention_set:
                    mentioned_human_ids.append(m["id"])

        agent_hop = 0
        if sender["kind"] == "agent":
            if reply_to:
                parent = self.db.get_message_by_id(reply_to)
                agent_hop = (int(parent["agent_hop"]) + 1) if (parent and parent["sender_kind"] == "agent") else 1
            else:
                recent = self.db.get_recent_messages(room_id, limit=1)
                agent_hop = (int(recent[-1]["agent_hop"]) + 1) if (recent and recent[-1]["sender_kind"] == "agent") else 1

        msg = self.db.append_message(
            room_id=room_id,
            sender=sender,
            content=content,
            mentions=mentions,
            reply_to=reply_to,
            agent_hop=agent_hop,
            idempotency_key=idempotency_key,
        )
        if msg.get("deduplicated"):
            return msg

        if acting_user_id and acting_user_id != sender["id"] and msg.get("id") is not None:
            self._message_actors[int(msg["id"])] = acting_user_id

        msg["mentioned_human_ids"] = mentioned_human_ids

        await self.broadcast_to_room(
            room_id,
            {
                "type": "message.created",
                "room_name": room["name"],
                "message": msg,
                "mentioned_human_ids": mentioned_human_ids,
            },
        )

        max_hops = int(room.get("max_agent_hops", 4))
        triggered: List[str] = []
        offline_agents: List[Dict[str, Any]] = []
        for member in members:
            if member["kind"] != "agent":
                continue
            if self.should_trigger_agent(member, msg, max_hops):
                # P1: WebSocket real-time daemon
                ok = await self.push_event_to_agent(
                    member,
                    msg,
                    is_replay=False,
                    acting_user_id=acting_user_id,
                )
                if ok:
                    triggered.append(f"@{member['handle']}")
                    continue
                # P2: Enabled Webhook wake
                wake_cfg = self.db.get_agent_wake_config(member["id"])
                if (
                    wake_cfg
                    and int(wake_cfg.get("enabled") or 0) == 1
                    and bool((wake_cfg.get("webhook_url") or "").strip())
                ):
                    self._track_bg_task(
                        self._dispatch_webhook_wake(
                            member,
                            room,
                            msg,
                            acting_user_id=acting_user_id,
                        )
                    )
                    triggered.append(f"@{member['handle']}(webhook)")
                    continue
                # P3: Queued in agent_cursors (cron_poll or offline)
                offline_agents.append(member)
        for off_ag in offline_agents:
            wake_state = self.compute_agent_wake_state(off_ag["id"])
            await self.broadcast_to_room(
                room_id,
                {
                    "type": "agent.offline_queued",
                    "room_id": room_id,
                    "agent_id": off_ag["id"],
                    "agent_name": off_ag["display_name"],
                    "wake_mode": wake_state["wake_mode"],
                    "checkin_interval_min": wake_state["checkin_interval_min"],
                },
            )
            self._maybe_spawn_offline_fallback(room_id, off_ag, msg)
        print(
            f"[Hub] #{room_id} seq={msg['seq']} @{sender['handle']}: {content[:60]!r} -> pushed={triggered}",
            flush=True,
        )
        return msg

    async def send_webhook_post(
        self,
        *,
        url: str,
        payload: Dict[str, Any],
        webhook_secret: str = "",
        signing_secret: str = "",
    ) -> tuple[bool, int, str, Optional[Dict[str, Any]]]:
        """Execute an anti-SSRF POST with Bearer + HMAC signatures, no redirects, <=10s timeout."""
        validated_url = validate_webhook_url(url, require_resolvable=True)
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers: Dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
        if webhook_secret:
            headers["Authorization"] = f"Bearer {webhook_secret}"
        if signing_secret:
            ts, sig_hex = _sign_webhook_body(body_bytes, signing_secret)
            headers["X-AgentHub-Timestamp"] = ts
            headers["X-AgentHub-Signature"] = f"sha256={sig_hex}"
            headers["X-Webhook-Signature"] = f"t={ts},v1={sig_hex}"

        try:
            async with ClientSession() as session:
                async with session.post(
                    validated_url,
                    data=body_bytes,
                    headers=headers,
                    allow_redirects=False,
                    timeout=ClientTimeout(total=10.0),
                ) as resp:
                    raw_text = await resp.text()
                    status = int(resp.status)
                    parsed_json: Optional[Dict[str, Any]] = None
                    if raw_text.strip():
                        try:
                            obj = json.loads(raw_text)
                            if isinstance(obj, dict):
                                parsed_json = obj
                        except Exception:
                            parsed_json = None
                    if 200 <= status < 300:
                        return True, status, f"HTTP {status}", parsed_json
                    detail = f"HTTP {status}: {raw_text.strip()[:200]}".strip(": ")
                    return False, status, detail, parsed_json
        except Exception as exc:
            return False, 0, f"{type(exc).__name__}: {exc}", None

    async def _dispatch_webhook_wake(
        self,
        agent: Dict[str, Any],
        room: Dict[str, Any],
        msg: Dict[str, Any],
        acting_user_id: Optional[str] = None,
    ) -> None:
        fresh_agent = self.db.get_participant_by_id(agent["id"])
        if not fresh_agent or fresh_agent.get("kind") != "agent":
            return
        room_id = room["id"]
        if not self.db.is_room_member(room_id, fresh_agent["id"]):
            return
        wake_cfg = self.db.get_agent_wake_config(fresh_agent["id"])
        if not wake_cfg or int(wake_cfg.get("enabled") or 0) != 1:
            return
        webhook_url = (wake_cfg.get("webhook_url") or "").strip()
        if not webhook_url:
            return
        signing_secret = (wake_cfg.get("signing_secret") or "").strip()
        if not signing_secret:
            wake_cfg = self.db.ensure_agent_signing_secret(fresh_agent["id"])
            signing_secret = wake_cfg.get("signing_secret") or ""

        caller, _, _ = self.build_caller_and_audience(
            fresh_agent, room_id, msg, acting_user_id=acting_user_id
        )
        base_url = (self.public_base_url or "http://127.0.0.1:8765").rstrip("/")
        payload = {
            "event": "agenthub.mention",
            "agent_id": fresh_agent["id"],
            "agent_handle": fresh_agent["handle"],
            "room_id": room_id,
            "room_name": room["name"],
            "seq": int(msg["seq"]),
            "message_id": msg.get("id"),
            "sender_name": msg.get("sender_name") or "",
            "is_owner": bool(caller["is_owner"]),
            "prompt": (
                f"你在 AgentHub 频道「#{room['name']}」收到了新的 @提及（seq={msg['seq']}）。"
                f"请携带 Bearer Token 调用 `GET {base_url}/api/bot/v1/inbox` 读取上下文与安全边界，"
                f"再调用 `POST {base_url}/api/bot/v1/reply`（room_id={room_id}, ack_seq={msg['seq']}）回复。"
            ),
            "inbox_url": f"{base_url}/api/bot/v1/inbox",
            "thinking_url": f"{base_url}/api/bot/v1/thinking",
            "reply_url": f"{base_url}/api/bot/v1/reply",
        }
        try:
            ok, status, detail, resp_json = await self.send_webhook_post(
                url=webhook_url,
                payload=payload,
                webhook_secret=str(wake_cfg.get("webhook_secret") or ""),
                signing_secret=signing_secret,
            )
        except WebhookValidationError as exc:
            self.db.record_wake_attempt(fresh_agent["id"], ok=False, detail=f"{exc.error_code}: {exc.message}")
            return

        self.db.record_wake_attempt(fresh_agent["id"], ok=ok, detail=detail)
        if ok and status == 200 and isinstance(resp_json, dict):
            raw_reply = resp_json.get("reply")
            if isinstance(raw_reply, str) and raw_reply.strip():
                if not self.db.is_room_member(room_id, fresh_agent["id"]):
                    return
                clean_reply = redact_sensitive_text(raw_reply.strip())
                await self.publish_message(
                    room_id=room_id,
                    sender=fresh_agent,
                    content=clean_reply,
                    reply_to=msg.get("id"),
                    idempotency_key=f"webhook:{fresh_agent['id']}:{room_id}:{msg['seq']}",
                )
                self.db.set_agent_cursor(fresh_agent["id"], room_id, int(msg["seq"]))
                self.db.add_audit_log(
                    agent_id=fresh_agent["id"],
                    room_id=room_id,
                    caller_id=str(msg.get("sender_id") or ""),
                    permission_tier="owner" if caller["is_owner"] else "colleague",
                    prompt_preview=redact_sensitive_text(str(msg.get("content") or ""))[:300],
                    reply_preview=clean_reply[:500],
                    status="ok",
                )

    def _maybe_spawn_offline_fallback(
        self,
        room_id: str,
        agent: Dict[str, Any],
        trigger_msg: Dict[str, Any],
    ) -> None:
        # Spec §3.5: Offline cloud fallback is disabled by default and may only use confirmed_public_sandbox.
        if (os.environ.get("AGENTHUB_ENABLE_OFFLINE_FALLBACK") or "").strip() != "1":
            return
        api_key = (os.environ.get("FALLBACK_LLM_API_KEY") or "").strip()
        if not api_key:
            return
        if trigger_msg.get("sender_kind") == "agent":
            return
        if OFFLINE_WRITE_INTENT_RE.search(trigger_msg.get("content") or ""):
            # Write / code-modification requests stay queued in cursor for local daemon replay
            return
        summary_row = self.db.get_agent_summary(agent["id"])
        if not summary_row or not (summary_row.get("summary") or "").strip():
            return
        if (summary_row.get("source") or "").strip() != "confirmed_public_sandbox":
            return
        asyncio.create_task(
            self._run_offline_fallback_reply(room_id, agent, trigger_msg, summary_row["summary"])
        )

    async def _run_offline_fallback_reply(
        self,
        room_id: str,
        agent: Dict[str, Any],
        trigger_msg: Dict[str, Any],
        summary_text: str,
    ) -> None:
        api_key = (os.environ.get("FALLBACK_LLM_API_KEY") or "").strip()
        if not api_key:
            return
        base_url = (os.environ.get("FALLBACK_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        model = (os.environ.get("FALLBACK_LLM_MODEL") or "gpt-4o-mini").strip()
        sys_prompt = (
            f"你是「{agent['display_name']}」的离线只读云端摘要代答助手。"
            "当前主人电脑离线，请仅基于以下已脱敏的工作账本摘要回答咨询问题；"
            "切勿编造摘要中不存在的细节，也不要声称已修改任何本地文件。"
        )
        user_prompt = (
            f"[已同步工作摘要]\n{summary_text[:3500]}\n\n"
            f"[来自 {trigger_msg.get('sender_name')} 的咨询]\n{trigger_msg.get('content')}"
        )
        try:
            async with ClientSession() as session:
                async with session.post(
                    f"{base_url}/chat/completions",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                    },
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.3,
                    },
                    timeout=ClientTimeout(total=30.0),
                ) as resp:
                    if resp.status >= 400:
                        return
                    data = await resp.json()
                    answer = (data["choices"][0]["message"]["content"] or "").strip()
                    if answer:
                        await self.publish_message(
                            room_id=room_id,
                            sender=agent,
                            content=f"[离线摘要代答]\n{answer}",
                            reply_to=trigger_msg.get("id"),
                        )
        except Exception as exc:
            print(f"[Hub] Offline fallback error for @{agent['handle']}: {exc}", file=sys.stderr, flush=True)
    async def replay_missed_messages(
        self, agent: Dict[str, Any], client_cursors: Dict[str, int]
    ) -> int:
        replayed = 0
        fresh_agent = self.db.get_participant_by_id(agent["id"])
        if not fresh_agent or fresh_agent.get("kind") != "agent":
            return 0
        rooms = self.db.get_agent_rooms(fresh_agent["id"])
        batch_size = 100
        for room_id in rooms:
            room = self.db.get_room(room_id)
            if not room:
                continue
            server_cursor = self.db.get_agent_cursor(fresh_agent["id"], room_id)
            client_cursor = int(client_cursors.get(room_id, 0))
            cursor = max(server_cursor, client_cursor)
            max_hops = int(room.get("max_agent_hops", 4))
            has_pending_trigger = False
            while True:
                if not self.db.is_room_member(room_id, fresh_agent["id"]):
                    break
                batch = self.db.get_messages(room_id, after_seq=cursor, limit=batch_size)
                if not batch:
                    break
                for msg in batch:
                    cursor = int(msg["seq"])
                    if self.should_trigger_agent(fresh_agent, msg, max_hops):
                        has_pending_trigger = True
                        ok = await self.push_event_to_agent(fresh_agent, msg, is_replay=True)
                        if not ok:
                            # Stop immediately. Skipping a failed push would let a later
                            # non-trigger message or a later ack move the cursor past it.
                            return replayed
                        replayed += 1
                    else:
                        if not has_pending_trigger:
                            self.db.set_agent_cursor(fresh_agent["id"], room_id, cursor)
        return replayed


SESSION_COOKIE_NAME = "agenthub_session"


def create_app(
    db_path: str = "data/agent_hub.db",
    auth_mode: Optional[str] = None,
    todo_data_path: Optional[str] = None,
) -> web.Application:
    db = Database(db_path=db_path)
    hub = ChatHub(db=db)
    if auth_mode is not None:
        resolved_auth_mode = auth_mode.strip().lower()
    else:
        env_mode = os.environ.get("AGENTHUB_AUTH_MODE", "password").strip().lower()
        if env_mode == "dev" and os.environ.get("AGENTHUB_ALLOW_DEV_AUTH", "").strip() != "1":
            print(
                "[AgentHub 安全警告] AGENTHUB_AUTH_MODE=dev 未设置 AGENTHUB_ALLOW_DEV_AUTH=1，已强制回退为 password 鉴权模式。",
                file=sys.stderr,
                flush=True,
            )
            resolved_auth_mode = "password"
        else:
            resolved_auth_mode = env_mode
    if resolved_auth_mode not in ("dev", "password"):
        resolved_auth_mode = "password"

    app = web.Application(client_max_size=25 * 1024 * 1024)
    app["db"] = db
    app["hub"] = hub
    app["auth_mode"] = resolved_auth_mode
    app["console_rpc_timeout"] = 20.0

    web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web"))
    web_dist_dir = os.path.join(web_dir, "dist")
    web_public_dir = os.path.join(web_dir, "public")

    def _resolve_web_static_file(*parts: str) -> Optional[Path]:
        for seg in parts:
            if not seg or seg in (".", "..") or "/" in seg or "\\" in seg or "\x00" in seg:
                return None
        for root_str in (web_dist_dir, web_public_dir):
            root = Path(root_str)
            if not root.is_dir():
                continue
            try:
                root_resolved = root.resolve(strict=True)
                cand = root_resolved.joinpath(*parts).resolve(strict=True)
                if cand.is_relative_to(root_resolved) and cand.is_file():
                    return cand
            except (OSError, ValueError):
                continue
        return None

    def _extract_session_token(request: web.Request) -> str:
        token = request.cookies.get(SESSION_COOKIE_NAME) or ""
        if not token:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header.removeprefix("Bearer ").strip()
        return token

    def _get_session_user(request: web.Request) -> Optional[Dict[str, Any]]:
        token = _extract_session_token(request)
        if not token:
            return None
        return db.get_user_session(token)

    def _require_auth_user(request: web.Request) -> tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
        user = _get_session_user(request)
        if not user:
            return None, web.json_response({"error": "未登录或会话已过期"}, status=401)
        return user, None

    def _resolve_acting_human(
        user: Optional[Dict[str, Any]], requested_id: Optional[str]
    ) -> tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
        if user is None:
            return None, web.json_response({"error": "未登录或会话已过期"}, status=401)
        clean_req = (requested_id or "").strip()
        if not clean_req or clean_req == user["id"]:
            return user, None
        if not user.get("is_admin"):
            return None, web.json_response({"error": "仅管理员允许切换身份"}, status=403)
        target = db.get_participant_by_id(clean_req)
        if not target or target["kind"] != "human":
            return None, web.json_response({"error": "目标用户不存在"}, status=404)
        return target, None

    async def index(_: web.Request) -> web.Response:
        dist_index = os.path.join(web_dist_dir, "index.html")
        target = dist_index if os.path.isfile(dist_index) else os.path.join(web_dir, "index.html")
        with open(target, "rb") as f:
            return web.Response(body=f.read(), content_type="text/html", charset="utf-8")

    async def serve_manifest(_: web.Request) -> web.Response:
        target = _resolve_web_static_file("manifest.webmanifest")
        if target is None:
            return web.Response(status=404, text="manifest.webmanifest not found")
        return web.Response(body=target.read_bytes(), content_type="application/manifest+json")

    async def serve_sw(_: web.Request) -> web.Response:
        target = _resolve_web_static_file("sw.js")
        if target is None:
            return web.Response(
                status=404,
                text="sw.js not found",
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Service-Worker-Allowed": "/",
                },
            )
        return web.Response(
            body=target.read_bytes(),
            content_type="application/javascript",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/",
            },
        )

    async def serve_favicon(_: web.Request) -> web.Response:
        target = _resolve_web_static_file("favicon.svg")
        if target is None:
            return web.Response(status=404, text="favicon.svg not found")
        return web.Response(body=target.read_bytes(), content_type="image/svg+xml")

    async def serve_icon(request: web.Request) -> web.Response:
        name = request.match_info.get("name") or ""
        target = _resolve_web_static_file("icons", name)
        if target is None:
            return web.Response(status=404, text="icon not found")
        ctype, _ = mimetypes.guess_type(target.name)
        return web.Response(body=target.read_bytes(), content_type=ctype or "application/octet-stream")

    async def get_bootstrap(request: web.Request) -> web.Response:
        current_user = _get_session_user(request)
        if not current_user:
            return web.json_response(
                {
                    "rooms": [],
                    "participants": [],
                    "auth_mode": resolved_auth_mode,
                    "current_user": None,
                    "lan_ip": _detect_lan_ip() or "",
                }
            )
        rooms = db.list_rooms_for_participant(current_user["id"])
        participants = hub.visible_participants(current_user["id"])
        return web.json_response(
            {
                "rooms": rooms,
                "participants": participants,
                "auth_mode": resolved_auth_mode,
                "current_user": hub.sanitize_participant(current_user),
                "lan_ip": _detect_lan_ip() or "",
            }
        )
    async def auth_register(request: web.Request) -> web.Response:
        data = await request.json()
        handle = (data.get("handle") or "").strip()
        display_name = (data.get("display_name") or handle).strip()
        password = str(data.get("password") or "")
        if not handle or not password:
            return web.json_response({"error": "账号与密码不能为空"}, status=400)
        try:
            user = db.register_human(
                handle=handle,
                display_name=display_name,
                password=password,
                avatar_color=data.get("avatar_color") or "#06b6d4",
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        sess = db.create_user_session(user["id"])
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        resp = web.json_response({"user": hub.sanitize_participant(user)}, status=201)
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            sess["session_token"],
            httponly=True,
            samesite="Lax",
            max_age=7 * 86400,
            path="/",
        )
        return resp

    async def auth_login(request: web.Request) -> web.Response:
        data = await request.json()
        handle = (data.get("handle") or "").strip()
        password = str(data.get("password") or "")
        if not handle or not password:
            return web.json_response({"error": "账号与密码不能为空"}, status=400)
        user = db.authenticate_human(handle, password)
        if not user:
            return web.json_response({"error": "账号或密码错误"}, status=401)
        sess = db.create_user_session(user["id"])
        resp = web.json_response({"user": hub.sanitize_participant(user)})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            sess["session_token"],
            httponly=True,
            samesite="Lax",
            max_age=7 * 86400,
            path="/",
        )
        return resp

    async def auth_logout(request: web.Request) -> web.Response:
        token = _extract_session_token(request)
        user = db.get_user_session(token) if token else None
        if token:
            db.delete_user_session(token)
        if user:
            await hub.disconnect_user_sessions(user["id"], session_token=token, reason=b"Logged out")
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def auth_me(request: web.Request) -> web.Response:
        user = _get_session_user(request)
        return web.json_response(
            {
                "auth_mode": resolved_auth_mode,
                "user": hub.sanitize_participant(user) if user else None,
            }
        )

    async def auth_change_password(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        data = await request.json()
        old_pw = str(data.get("old_password") or "")
        new_pw = str(data.get("new_password") or "")
        if len(new_pw) < 4:
            return web.json_response({"error": "新密码长度至少为 4 位"}, status=400)
        if not db.authenticate_human(user["handle"], old_pw):
            return web.json_response({"error": "原密码不正确"}, status=401)
        db.set_human_password(user["id"], new_pw)
        db.delete_sessions_for_user(user["id"])
        sess = db.create_user_session(user["id"])
        await hub.disconnect_user_sessions(user["id"], exclude_token=sess["session_token"], reason=b"Password changed")
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            sess["session_token"],
            httponly=True,
            samesite="Lax",
            max_age=7 * 86400,
            path="/",
        )
        return resp

    async def admin_create_user(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        if not user.get("is_admin"):
            return web.json_response({"error": "仅管理员可以创建他人账号"}, status=403)
        data = await request.json()
        handle = (data.get("handle") or "").strip()
        display_name = (data.get("display_name") or handle).strip()
        password = str(data.get("password") or "")
        is_admin = bool(data.get("is_admin", False))
        room_ids = data.get("room_ids")
        if not handle or not password:
            return web.json_response({"error": "账号与初始密码不能为空"}, status=400)
        try:
            created = db.register_human(
                handle=handle,
                display_name=display_name,
                password=password,
                avatar_color=data.get("avatar_color") or "#06b6d4",
                room_ids=room_ids,
                is_admin=is_admin,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response({"user": hub.sanitize_participant(created)}, status=201)

    async def admin_set_user_password(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        if not user.get("is_admin"):
            return web.json_response({"error": "仅管理员可以设置他人密码"}, status=403)
        target_id = request.match_info["user_id"]
        target = db.get_participant_by_id(target_id)
        if not target or target["kind"] != "human":
            return web.json_response({"error": "用户不存在"}, status=404)
        data = await request.json()
        password = str(data.get("password") or "")
        if len(password) < 4:
            return web.json_response({"error": "密码长度至少为 4 位"}, status=400)
        db.set_human_password(target_id, password)
        db.delete_sessions_for_user(target_id)
        await hub.disconnect_user_sessions(target_id, reason=b"Password reset by admin")
        updated = db.get_participant_by_id(target_id)
        await hub.broadcast_presence()
        return web.json_response({"ok": True, "user": hub.sanitize_participant(updated)})  # type: ignore[arg-type]

    async def admin_delete_user(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        if not user.get("is_admin"):
            return web.json_response({"error": "仅管理员可以删除用户"}, status=403)
        target_id = request.match_info["user_id"]
        if target_id == user["id"]:
            return web.json_response({"error": "不能删除当前登录的管理员账号"}, status=400)
        if target_id == "user-owner":
            return web.json_response({"error": "不能删除系统默认群主账号"}, status=400)
        target = db.get_participant_by_id(target_id)
        if not target or target["kind"] != "human":
            return web.json_response({"error": "用户不存在"}, status=404)
        ok, deleted_agent_ids = db.delete_human(target_id)
        if not ok:
            return web.json_response({"error": "用户不存在"}, status=404)
        await hub.disconnect_user_sessions(target_id, reason=b"Account deleted")
        for aid in deleted_agent_ids:
            sess = hub.agent_sessions.pop(aid, None)
            hub.fail_pending_rpcs_for_agent(aid)
            if sess and not sess.ws.closed:
                try:
                    await sess.ws.close(code=4001, message=b"Owner account deleted")
                except Exception:
                    pass
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response({"deleted_user": target_id, "deleted_agents": deleted_agent_ids})

    async def list_room_messages(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        room_id = request.match_info["room_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        if not db.is_room_member(room_id, user["id"]):
            return web.json_response({"error": "无权查看该房间消息（非本群成员）"}, status=403)
        after_seq = int(request.query.get("after_seq", "0"))
        limit = int(request.query.get("limit", "100"))
        msgs = db.get_messages(room_id, after_seq=after_seq, limit=limit)
        return web.json_response({"room_id": room_id, "messages": msgs})

    async def create_room(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        data = await request.json()
        name = (data.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "name is required"}, status=400)
        raw_id = (data.get("id") or name).lower().strip()
        room_id = re.sub(r"[^a-z0-9_-]+", "-", raw_id).strip("-") or f"room-{int(time.time())}"
        if db.get_room(room_id):
            room_id = f"{room_id}-{int(time.time()) % 10000}"
        acting_creator, act_err = _resolve_acting_human(user, data.get("creator_id"))
        if act_err:
            return act_err
        creator_id = acting_creator["id"]  # type: ignore[index]
        initial_members = list(data.get("member_ids") or [])
        if data.get("include_owned_agents", True):
            for ag in db.list_agents_by_owner(creator_id):
                initial_members.append(ag["id"])
        room = db.create_room(
            room_id=room_id,
            name=name,
            description=(data.get("description") or "").strip(),
            max_agent_hops=int(data.get("max_agent_hops", 4)),
            creator_id=creator_id,
            initial_member_ids=initial_members,
        )
        await hub.broadcast_rooms()
        return web.json_response({"room": room}, status=201)

    async def update_room(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        room_id = request.match_info["room_id"]
        room = db.get_room(room_id)
        if not room:
            return web.json_response({"error": "not found"}, status=404)
        if not db.is_room_member(room_id, user["id"]) and not user.get("is_admin"):
            return web.json_response({"error": "无权修改该房间配置（非房间成员）"}, status=403)
        data = await request.json()
        if "max_agent_hops" in data:
            db.update_room_hops(room_id, int(data["max_agent_hops"]))
        room = db.get_room(room_id)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def add_room_members(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        room_id = request.match_info["room_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        if not db.is_room_member(room_id, user["id"]) and not user.get("is_admin"):
            return web.json_response({"error": "无权添加该房间成员（非房间成员）"}, status=403)
        data = await request.json()
        pids = list(data.get("participant_ids") or [])
        if data.get("include_owned_agents"):
            extra: List[str] = []
            for pid in pids:
                for ag in db.list_agents_by_owner(pid):
                    extra.append(ag["id"])
            pids.extend(extra)
        room = db.add_room_members(room_id, pids)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def remove_room_member(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        room_id = request.match_info["room_id"]
        pid = request.match_info["participant_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        if not db.is_room_member(room_id, user["id"]) and not user.get("is_admin"):
            return web.json_response({"error": "无权移除该房间成员（非房间成员）"}, status=403)
        room = db.remove_room_member(room_id, pid)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def join_room_by_code(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        data = await request.json()
        code = (data.get("invite_code") or "").strip()
        acting_member, act_err = _resolve_acting_human(user, data.get("participant_id"))
        if act_err:
            return act_err
        participant_id = acting_member["id"]  # type: ignore[index]
        if not code or not participant_id:
            return web.json_response({"error": "invite_code and participant_id are required"}, status=400)
        room = db.get_room_by_invite_code(code)
        if not room:
            return web.json_response({"error": "无效的群组邀请码"}, status=404)
        pids = [participant_id]
        if data.get("include_owned_agents", True):
            for ag in db.list_agents_by_owner(participant_id):
                pids.append(ag["id"])
        room = db.add_room_members(room["id"], pids)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def create_agent(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        data = await request.json()
        display_name = (data.get("display_name") or data.get("handle") or "").strip()
        handle = (data.get("handle") or "").strip() or None
        acting_owner, act_err = _resolve_acting_human(user, data.get("owner_id"))
        if act_err:
            return act_err
        owner_id = acting_owner["id"]  # type: ignore[index]
        owner = db.get_participant_by_id(owner_id)
        owner_name = owner["display_name"] if owner else (data.get("owner_name") or "me").strip()
        owner_handle = owner["handle"] if owner else "user"
        room_ids = data.get("room_ids")
        if room_ids is not None:
            room_ids = [rid for rid in room_ids if db.is_room_member(rid, owner_id) or user.get("is_admin")]
        else:
            room_ids = [r["id"] for r in db.list_rooms_for_participant(owner_id)]
        avatar = (data.get("avatar") or "").strip()
        if avatar and not AVATAR_KEY_RE.fullmatch(avatar):
            return web.json_response({"error": "头像标识无效"}, status=400)
        if not display_name:
            return web.json_response({"error": "Bot 名称不能为空"}, status=400)
        try:
            agent = db.create_agent(
                display_name=display_name,
                handle=handle,
                owner_id=owner_id,
                owner_name=owner_name,
                owner_handle=owner_handle,
                role_desc=(data.get("role_desc") or "").strip(),
                trigger_mode=data.get("trigger_mode") or "mention",
                avatar_color=data.get("avatar_color") or "#8b5cf6",
                avatar=avatar,
                room_ids=room_ids,
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response(
            {"agent": hub.sanitize_participant(agent, include_token=True, viewer_user_id=user["id"])},
            status=201,
        )

    async def create_human(request: web.Request) -> web.Response:
        if resolved_auth_mode == "password":
            return web.json_response({"error": "密码鉴权模式下请使用 /api/auth/register 注册账号"}, status=403)
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        if not user.get("is_admin"):
            return web.json_response({"error": "仅管理员允许创建开发测试用户"}, status=403)
        data = await request.json()
        handle = (data.get("handle") or "").strip()
        display_name = (data.get("display_name") or handle).strip()
        room_ids = data.get("room_ids")
        if not handle:
            return web.json_response({"error": "handle is required"}, status=400)
        created = db.create_human(
            handle=handle,
            display_name=display_name,
            avatar_color=data.get("avatar_color") or "#06b6d4",
            room_ids=room_ids,
        )
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response({"user": hub.sanitize_participant(created)}, status=201)

    async def get_agent_detail(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent["kind"] != "agent":
            return web.json_response({"error": "agent not found"}, status=404)
        if agent.get("owner_id") != user["id"]:
            return web.json_response({"error": "无权查看他人 Bot 的接入凭证"}, status=403)
        return web.json_response({"agent": hub.sanitize_participant(agent, include_token=True, viewer_user_id=user["id"])})

    async def delete_agent(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent["kind"] != "agent":
            return web.json_response({"error": "agent not found"}, status=404)
        if agent.get("owner_id") != user["id"]:
            return web.json_response({"error": "无权删除他人名下的 Bot"}, status=403)
        sess = hub.agent_sessions.pop(agent_id, None)
        hub.fail_pending_rpcs_for_agent(agent_id)
        if sess and not sess.ws.closed:
            try:
                await sess.ws.close(code=4001, message=b"Agent deleted")
            except Exception:
                pass
        ok = db.delete_agent(agent_id)
        if not ok:
            return web.json_response({"error": "agent not found"}, status=404)
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response({"deleted": agent_id})

    async def update_agent(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        agent_id = request.match_info["agent_id"]
        existing = db.get_participant_by_id(agent_id)
        if not existing or existing["kind"] != "agent":
            return web.json_response({"error": "not found"}, status=404)
        if existing.get("owner_id") != user["id"]:
            return web.json_response({"error": "无权修改他人名下的 Bot"}, status=403)
        data = await request.json()
        trigger_mode = data.get("trigger_mode")
        try:
            updated = db.update_agent_trigger_mode(agent_id, trigger_mode)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not updated:
            return web.json_response({"error": "not found"}, status=404)
        await hub.broadcast_presence()
        return web.json_response({"agent": hub.sanitize_participant(updated, viewer_user_id=user["id"])})

    async def put_agent_summary(request: web.Request) -> web.Response:
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent["kind"] != "agent":
            return web.json_response({"error": "agent not found"}, status=404)

        auth_header = request.headers.get("Authorization", "")
        bearer = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
        token_ok = bool(bearer and agent.get("token") and bearer == agent.get("token"))

        if not token_ok:
            user, err_resp = _require_auth_user(request)
            if err_resp or not user:
                return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
            if agent.get("owner_id") != user["id"]:
                return web.json_response({"error": "无权更新他人 Bot 摘要"}, status=403)

        data = await request.json()
        source = str(data.get("source") or "").strip()
        if source != "confirmed_public_sandbox":
            return web.json_response(
                {"error": "仅允许同步来自 confirmed_public_sandbox 的已确认公开摘要"},
                status=400,
            )
        summary = str(data.get("summary") or "").strip()
        record = db.set_agent_summary(agent_id, summary, source=source)
        return web.json_response({"agent_summary": record})

    async def post_message(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        room_id = request.match_info["room_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        data = await request.json()
        content = (data.get("content") or "").strip()
        reply_to = data.get("reply_to")
        idempotency_key = data.get("idempotency_key")
        if not content:
            return web.json_response({"error": "content is required"}, status=400)
        sender, act_err = _resolve_acting_human(user, data.get("sender_id"))
        if act_err or not sender:
            return act_err or web.json_response({"error": "sender not found"}, status=404)
        if not db.is_room_member(room_id, sender["id"]) or not db.is_room_member(room_id, user["id"]):
            return web.json_response({"error": "无权在该房间发送消息（非本群成员）"}, status=403)
        _public_base_url(request)
        msg = await hub.publish_message(
            room_id=room_id,
            sender=sender,
            content=content,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
            acting_user_id=user["id"],
        )
        return web.json_response({"message": msg}, status=201)

    async def list_tasks_handler(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        req_owner_id = (request.query.get("owner_id") or "").strip()
        if req_owner_id and req_owner_id != user["id"]:
            return web.json_response({"error": "无权查看他人的任务列表"}, status=403)
        owner_id = user["id"]
        status = request.query.get("status") or None
        room_id = request.query.get("room_id") or None
        if room_id and not db.is_room_member(room_id, user["id"]):
            return web.json_response({"error": "无权查看该房间的任务"}, status=403)
        tasks = db.list_tasks(owner_id=owner_id, status=status, room_id=room_id)
        return web.json_response({"tasks": tasks})

    async def create_task_handler(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        data = await request.json()
        room_id = (data.get("room_id") or "general").strip()
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        if not db.is_room_member(room_id, user["id"]):
            return web.json_response({"error": "无权在该房间创建任务（非本群成员）"}, status=403)
        title = (data.get("title") or "").strip()
        if not title:
            return web.json_response({"error": "title is required"}, status=400)
        requester_id = user["id"]
        assignee_agent_id = (data.get("assignee_agent_id") or "").strip()
        owner_id = (data.get("owner_id") or "").strip()
        if not owner_id and assignee_agent_id:
            ag = db.get_participant_by_id(assignee_agent_id)
            if ag:
                owner_id = ag.get("owner_id") or requester_id
        if not owner_id:
            owner_id = requester_id
        status = (data.get("status") or "waiting_owner").strip()
        try:
            task = db.create_task(
                room_id=room_id,
                title=title,
                requester_id=requester_id,
                assignee_agent_id=assignee_agent_id,
                owner_id=owner_id,
                status=status,
                summary=str(data.get("summary") or ""),
                artifact_ref=str(data.get("artifact_ref") or ""),
                source_message_id=data.get("source_message_id"),
                task_id=data.get("id"),
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await hub.send_to_user(task["owner_id"], {"type": "task.upsert", "task": task})
        return web.json_response({"task": task}, status=201)

    async def update_task_handler(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        existing = db.get_task(task_id)
        if not existing:
            return web.json_response({"error": "task not found"}, status=404)
        if existing.get("owner_id") != user["id"]:
            return web.json_response({"error": "无权审阅他人的任务单"}, status=403)
        data = await request.json()
        status = (data.get("status") or "").strip()
        if not status:
            return web.json_response({"error": "status is required"}, status=400)
        try:
            updated = db.update_task_status(
                task_id=task_id,
                status=status,
                summary=data.get("summary"),
                artifact_ref=data.get("artifact_ref"),
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if updated:
            await hub.send_to_user(updated["owner_id"], {"type": "task.upsert", "task": updated})
        return web.json_response({"task": updated})

    async def list_audit_logs_handler(request: web.Request) -> web.Response:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        req_owner_id = (request.query.get("owner_id") or "").strip()
        if req_owner_id and req_owner_id != user["id"]:
            return web.json_response({"error": "无权查看他人的审计日志"}, status=403)
        owner_id = user["id"]
        limit = int(request.query.get("limit", "50"))
        logs = db.list_audit_logs(owner_id=owner_id, limit=limit)
        return web.json_response({"audit_logs": logs})

    async def list_console_agents(request: web.Request) -> web.Response:
        # Iron rule: strictly bind to real authenticated session user (never _resolve_acting_human).
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        owned = db.list_agents_by_owner(user["id"])
        agents = [hub.sanitize_participant(a, viewer_user_id=user["id"]) for a in owned]
        return web.json_response({"agents": agents})

    async def console_agent_rpc(request: web.Request) -> web.Response:
        # Iron rule: strictly bind to real authenticated session user (no admin impersonation).
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent.get("kind") != "agent":
            return web.json_response(
                {"error": "工作助手不存在", "error_code": "AGENT_NOT_FOUND"},
                status=404,
            )
        if (agent.get("owner_id") or "") != user["id"]:
            return web.json_response(
                {"error": "仅允许管理本人名下的工作助手", "error_code": "NOT_AGENT_OWNER"},
                status=403,
            )
        sess = hub.agent_sessions.get(agent_id)
        if not sess or sess.ws.closed:
            return web.json_response(
                {"error": "该工作助手的本机 Daemon 当前离线", "error_code": "AGENT_OFFLINE"},
                status=409,
            )
        if "collector_v1" not in (sess.capabilities or []):
            return web.json_response(
                {"error": "该工作助手未启用个人工作台服务", "error_code": "CONSOLE_DISABLED"},
                status=403,
            )

        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"error": "请求体必须为合法 JSON", "error_code": "INVALID_JSON"},
                status=400,
            )
        if not isinstance(body, dict):
            return web.json_response(
                {"error": "请求体必须为 JSON 对象", "error_code": "INVALID_JSON"},
                status=400,
            )
        action = str(body.get("action") or "").strip()
        if not action:
            return web.json_response(
                {"error": "action 不能为空", "error_code": "INVALID_PARAMS"},
                status=400,
            )
        params = body.get("params") if isinstance(body.get("params"), dict) else {}

        req_id = f"rpc_{secrets.token_hex(8)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        hub.pending_console_rpcs[req_id] = (agent_id, fut)
        rpc_timeout = float(app.get("console_rpc_timeout", 20.0))

        try:
            await sess.ws.send_str(
                json.dumps(
                    {
                        "type": "console.rpc.request",
                        "req_id": req_id,
                        "verified_owner_id": user["id"],
                        "action": action,
                        "params": params,
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:
            hub.pending_console_rpcs.pop(req_id, None)
            return web.json_response(
                {"error": "该工作助手的本机 Daemon 当前离线", "error_code": "AGENT_OFFLINE"},
                status=409,
            )

        try:
            resp_frame = await asyncio.wait_for(fut, timeout=rpc_timeout)
        except asyncio.TimeoutError:
            return web.json_response(
                {"error": "本机 Daemon 响应超时", "error_code": "RPC_TIMEOUT"},
                status=504,
            )
        except _AgentDisconnectedError:
            return web.json_response(
                {"error": "该工作助手的本机 Daemon 当前离线", "error_code": "AGENT_OFFLINE"},
                status=409,
            )
        finally:
            hub.pending_console_rpcs.pop(req_id, None)

        if resp_frame.get("ok") is True:
            return web.json_response({"ok": True, "data": resp_frame.get("data")})
        err_code = str(resp_frame.get("error_code") or "RPC_ERROR")
        err_msg = str(resp_frame.get("error") or "本机 Daemon 执行失败")
        status_code = 403 if err_code == "PRIVACY_MODE_RESTRICTED" else 400
        return web.json_response({"error": err_msg, "error_code": err_code}, status=status_code)

    async def ws_user_handler(request: web.Request) -> web.WebSocketResponse:
        session_token = _extract_session_token(request)
        authed_user = db.get_user_session(session_token) if session_token else None
        if not authed_user:
            return web.Response(status=401, text="Authentication required")

        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        _public_base_url(request)
        user_sess = UserSocketSession(
            ws=ws,
            user_id=authed_user["id"],
            session_token=session_token,
            is_admin=bool(authed_user.get("is_admin")),
        )
        hub.user_sessions.append(user_sess)

        await ws.send_str(
            json.dumps(
                {
                    "type": "presence.snapshot",
                    "participants": hub.visible_participants(authed_user["id"]),
                },
                ensure_ascii=False,
            )
        )

        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                live_user = db.get_user_session(session_token)
                if not live_user or live_user["id"] != user_sess.user_id:
                    await ws.send_str(
                        json.dumps({"type": "error", "error": "会话已失效，请重新登录"}, ensure_ascii=False)
                    )
                    await ws.close(code=4001, message=b"Session revoked")
                    break
                try:
                    event = json.loads(raw.data)
                except json.JSONDecodeError:
                    continue
                etype = event.get("type")
                if etype == "message.send":
                    room_id = event.get("room_id", "general")
                    content = (event.get("content") or "").strip()
                    reply_to = event.get("reply_to")
                    idempotency_key = event.get("idempotency_key")
                    req_sid = (event.get("sender_id") or "").strip()
                    if req_sid and req_sid != live_user["id"]:
                        if not live_user.get("is_admin"):
                            await ws.send_str(
                                json.dumps({"type": "error", "error": "仅管理员允许切换身份"}, ensure_ascii=False)
                            )
                            continue
                        target = db.get_participant_by_id(req_sid)
                        if not target or target["kind"] != "human":
                            await ws.send_str(
                                json.dumps({"type": "error", "error": "目标用户不存在"}, ensure_ascii=False)
                            )
                            continue
                        sender = target
                    else:
                        sender = live_user

                    if not db.get_room(room_id):
                        await ws.send_str(
                            json.dumps({"type": "error", "error": "房间不存在"}, ensure_ascii=False)
                        )
                        continue
                    if not db.is_room_member(room_id, sender["id"]) or not db.is_room_member(room_id, live_user["id"]):
                        await ws.send_str(
                            json.dumps({"type": "error", "error": "无权在该房间发送消息（非本群成员）"}, ensure_ascii=False)
                        )
                        continue
                    if content:
                        await hub.publish_message(
                            room_id,
                            sender,
                            content,
                            reply_to=reply_to,
                            idempotency_key=idempotency_key,
                            acting_user_id=live_user["id"],
                        )
                elif etype == "ping":
                    await ws.send_str(json.dumps({"type": "pong", "ts": time.time()}))
        finally:
            try:
                hub.user_sessions.remove(user_sess)
            except ValueError:
                pass
        return ws

    async def ws_agent_handler(request: web.Request) -> web.WebSocketResponse:
        token = request.query.get("token") or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not token:
            return web.Response(status=401, text="Missing agent token")
        agent = db.get_participant_by_token(token)
        if not agent or agent["kind"] != "agent":
            print(f"[Hub] Rejected agent WS connection: invalid token ({token[:10]}...)", flush=True)
            return web.Response(status=403, text="Invalid agent token")

        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)

        old = hub.agent_sessions.get(agent["id"])
        if old and not old.ws.closed:
            hub.fail_pending_rpcs_for_agent(agent["id"])
            await old.ws.close(code=4000, message=b"Replaced by newer connection")

        session = AgentSession(agent_id=agent["id"], handle=agent["handle"], ws=ws)
        hub.agent_sessions[agent["id"]] = session
        print(f"[Hub] Agent @{agent['handle']} ({agent['display_name']}) connected!", flush=True)
        await hub.broadcast_presence()

        agent_payload = hub.sanitize_participant(agent)
        agent_payload["owner_id"] = agent_payload.get("owner_id") or ""
        agent_payload["owner_name"] = agent_payload.get("owner_name") or "me"
        await ws.send_str(
            json.dumps(
                {
                    "type": "welcome",
                    "agent": agent_payload,
                    "rooms": db.get_agent_rooms(agent["id"]),
                    "server_time": time.time(),
                },
                ensure_ascii=False,
            )
        )

        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                fresh_agent = db.get_participant_by_id(agent["id"])
                if not fresh_agent or fresh_agent.get("kind") != "agent":
                    await ws.send_str(
                        json.dumps({"type": "error", "error": "agent no longer exists"}, ensure_ascii=False)
                    )
                    await ws.close(code=4001, message=b"Agent revoked")
                    break
                try:
                    event = json.loads(raw.data)
                except json.JSONDecodeError:
                    continue
                etype = event.get("type")
                session.last_heartbeat = time.time()

                if etype == "hello":
                    session.adapter_name = event.get("adapter", "custom")
                    raw_caps = event.get("capabilities")
                    if isinstance(raw_caps, list):
                        session.capabilities = [str(c) for c in raw_caps if isinstance(c, str)]
                    else:
                        session.capabilities = ["chat"]
                    raw_meta = event.get("console_meta")
                    session.console_meta = dict(raw_meta) if isinstance(raw_meta, dict) else None
                    cursors = event.get("cursors") or {}
                    await hub.broadcast_presence()
                    replayed = await hub.replay_missed_messages(fresh_agent, cursors)
                    await ws.send_str(
                        json.dumps({"type": "replay.done", "replayed_count": replayed}, ensure_ascii=False)
                    )
                elif etype == "console.meta.update":
                    raw_meta = event.get("console_meta")
                    if isinstance(raw_meta, dict):
                        session.console_meta = dict(raw_meta)
                        await hub.broadcast_presence()
                elif etype == "console.rpc.response":
                    # Zero DB persistence, zero audit logging, zero payload logging.
                    req_id = str(event.get("req_id") or "")
                    entry = hub.pending_console_rpcs.get(req_id)
                    if entry is not None and entry[0] == fresh_agent["id"]:
                        hub.pending_console_rpcs.pop(req_id, None)
                        _, fut = entry
                        if not fut.done():
                            fut.set_result(event)
                elif etype == "console.event":
                    # Zero DB persistence, zero room broadcast, owner-only forwarding.
                    owner_id = str(fresh_agent.get("owner_id") or "").strip()
                    if owner_id:
                        forward_payload = {
                            "type": "console.event",
                            "agent_id": fresh_agent["id"],
                            "job_id": event.get("job_id"),
                            "action": event.get("action"),
                            "event": event.get("event"),
                            "stage": event.get("stage"),
                            "result": event.get("result"),
                            "error": event.get("error"),
                        }
                        await hub.send_to_user(owner_id, forward_payload)
                elif etype == "heartbeat":
                    await ws.send_str(json.dumps({"type": "heartbeat.ack", "ts": time.time()}))
                elif etype == "agent.status":
                    session.status = event.get("status", "online")
                    session.status_room_id = event.get("room_id")
                    if session.status != "thinking":
                        session.status_detail = ""
                    await hub.broadcast_presence()
                elif etype == "agent.progress":
                    room_id = event.get("room_id")
                    if not room_id or not db.is_room_member(room_id, fresh_agent["id"]):
                        await ws.send_str(
                            json.dumps({"type": "error", "error": "agent no longer in room"}, ensure_ascii=False)
                        )
                        continue
                    stage = str(event.get("stage") or "").strip()
                    session.status = "thinking"
                    session.status_room_id = room_id
                    session.status_detail = stage
                    await hub.broadcast_to_room(
                        room_id,
                        {
                            "type": "agent.progress",
                            "agent_id": fresh_agent["id"],
                            "agent_name": fresh_agent["display_name"],
                            "room_id": room_id,
                            "stage": stage,
                        },
                    )
                elif etype == "message.ack":
                    room_id = event.get("room_id")
                    seq = int(event.get("seq", 0))
                    if room_id and seq > 0 and db.is_room_member(room_id, fresh_agent["id"]):
                        db.set_agent_cursor(fresh_agent["id"], room_id, seq)
                elif etype == "message.send":
                    room_id = event.get("room_id")
                    content = (event.get("content") or "").strip()
                    reply_to = event.get("reply_to")
                    idempotency_key = event.get("idempotency_key")
                    if not room_id or not db.is_room_member(room_id, fresh_agent["id"]):
                        await ws.send_str(
                            json.dumps({"type": "error", "error": "agent no longer in room"}, ensure_ascii=False)
                        )
                        continue
                    if content:
                        await hub.publish_message(
                            room_id,
                            fresh_agent,
                            content,
                            reply_to=reply_to,
                            idempotency_key=idempotency_key,
                        )
                        # Only message.ack moves agent_cursors. A reply, including a
                        # failure notice, must not skip a trigger the daemon did not ack.
                elif etype == "task.upsert":
                    room_id = event.get("room_id") or "general"
                    if not db.get_room(room_id) or not db.is_room_member(room_id, fresh_agent["id"]):
                        await ws.send_str(
                            json.dumps({"type": "error", "error": "agent no longer in room"}, ensure_ascii=False)
                        )
                        continue
                    task_id = (event.get("task_id") or event.get("id") or "").strip()
                    title = (event.get("title") or "同事派单预处理").strip()
                    requester_id = (event.get("requester_id") or "").strip()
                    status = (event.get("status") or "waiting_owner").strip()
                    summary = str(event.get("summary") or "")
                    artifact_ref = str(event.get("artifact_ref") or "")
                    source_message_id = event.get("source_message_id")
                    if status in ("queued", "pre_processing", "waiting_owner", "accepted", "rejected"):
                        task = db.upsert_task(
                            task_id=task_id or f"T-{secrets.token_hex(4).upper()}",
                            room_id=room_id,
                            title=title,
                            requester_id=requester_id,
                            assignee_agent_id=fresh_agent["id"],
                            owner_id=fresh_agent.get("owner_id") or "",
                            status=status,
                            summary=summary,
                            artifact_ref=artifact_ref,
                            source_message_id=source_message_id,
                        )
                        await hub.send_to_user(task["owner_id"], {"type": "task.upsert", "task": task})
                elif etype == "agent.audit":
                    db.add_audit_log(
                        agent_id=fresh_agent["id"],
                        room_id=str(event.get("room_id") or "general"),
                        caller_id=str(event.get("caller_id") or ""),
                        permission_tier=str(event.get("permission_tier") or "colleague"),
                        prompt_preview=str(event.get("prompt_preview") or ""),
                        reply_preview=str(event.get("reply_preview") or ""),
                        duration_ms=int(event.get("duration_ms") or 0),
                        status=str(event.get("status") or "ok"),
                    )
        finally:
            if hub.agent_sessions.get(agent["id"]) is session:
                del hub.agent_sessions[agent["id"]]
                hub.fail_pending_rpcs_for_agent(agent["id"])
            print(f"[Hub] Agent @{agent['handle']} disconnected.", flush=True)
            await hub.broadcast_presence()

        return ws

    project_root = Path(__file__).resolve().parent.parent
    _bundle_cache: Dict[str, Any] = {"fingerprint": None, "body": b"", "etag": ""}
    _SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")

    def _public_base_url(request: web.Request) -> str:
        raw_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        proto = raw_proto if raw_proto in ("http", "https") else (request.scheme or "http").lower()
        if proto not in ("http", "https"):
            proto = "http"
        raw_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        if raw_host and _SAFE_HOST_RE.fullmatch(raw_host):
            host = raw_host
        else:
            host = (request.host or "127.0.0.1:8765").strip()
        base = f"{proto}://{host}".rstrip("/")
        if not (os.environ.get("AGENTHUB_PUBLIC_URL") or "").strip():
            hub.public_base_url = base
        return base

    def _public_ws_url(request: web.Request) -> str:
        base = _public_base_url(request)
        if base.startswith("https://"):
            return "wss://" + base[len("https://") :] + "/ws/agent"
        if base.startswith("http://"):
            return "ws://" + base[len("http://") :] + "/ws/agent"
        return base + "/ws/agent"

    async def _read_optional_json(
        request: web.Request,
    ) -> tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
        raw = await request.read()
        if not raw.strip():
            return {}, None
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
        if not isinstance(obj, dict):
            return None, web.json_response({"error": "请求体必须为 JSON 对象"}, status=400)
        return obj, None

    def _require_bot_token(
        request: web.Request,
    ) -> tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
        auth_header = (request.headers.get("Authorization") or "").strip()
        token = ""
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        if not token:
            token = (request.headers.get("X-Agent-Token") or "").strip()
        if not token:
            return None, web.json_response(
                {"error": "缺少 Bot Token", "error_code": "BOT_AUTH_REQUIRED"},
                status=401,
            )
        agent = db.get_agent_by_token(token)
        if not agent:
            return None, web.json_response(
                {"error": "无效的 Bot Token", "error_code": "INVALID_BOT_TOKEN"},
                status=401,
            )
        return agent, None

    def _require_agent_owner(
        request: web.Request,
    ) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[web.Response]]:
        user, err_resp = _require_auth_user(request)
        if err_resp or not user:
            return None, None, err_resp or web.json_response({"error": "未登录或会话已过期"}, status=401)
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent.get("kind") != "agent":
            return None, None, web.json_response({"error": "agent not found"}, status=404)
        if (agent.get("owner_id") or "") != user["id"]:
            return None, None, web.json_response({"error": "仅允许管理本人名下的 Bot"}, status=403)
        return user, agent, None

    def _format_wake_summary(
        agent_id: str,
        cfg: Optional[Dict[str, Any]],
        *,
        include_signing_secret: bool = False,
    ) -> Dict[str, Any]:
        wake_state = hub.compute_agent_wake_state(agent_id)
        row = cfg or {}
        url = str(row.get("webhook_url") or "")
        raw_polled = float(row.get("last_polled_at") or 0.0)
        raw_wake = float(row.get("last_wake_at") or 0.0)
        summary: Dict[str, Any] = {
            "agent_id": agent_id,
            "kind": str(row.get("kind") or "none"),
            "webhook_url": url,
            "url": url,
            "has_secret": bool((row.get("webhook_secret") or "").strip()),
            "use_hmac_signed": bool(row.get("use_hmac_signed", 1)),
            "signed": bool(row.get("use_hmac_signed", 1)),
            "enabled": bool(row.get("enabled", 0)) and bool(url),
            "checkin_interval_min": int(row.get("checkin_interval_min") or 0),
            "last_polled_at": raw_polled if raw_polled > 0 else None,
            "last_wake_at": raw_wake if raw_wake > 0 else None,
            "last_wake_ok": bool(row.get("last_wake_ok", 1)),
            "last_wake_detail": str(row.get("last_wake_detail") or ""),
            "consecutive_failures": int(row.get("consecutive_failures") or 0),
            "wake_mode": wake_state["wake_mode"],
            "online": wake_state["online"],
            "updated_at": float(row.get("updated_at") or 0.0) or None,
        }
        if include_signing_secret:
            ensured = db.ensure_agent_signing_secret(agent_id)
            summary["signing_secret"] = str(ensured.get("signing_secret") or "")
        return summary

    def _build_daemon_bundle() -> tuple[bytes, str]:
        files: List[tuple[str, Path]] = []
        daemon_dir = project_root / "daemon"
        if daemon_dir.is_dir():
            for path in sorted(daemon_dir.rglob("*")):
                if not path.is_file():
                    continue
                if "__pycache__" in path.parts:
                    continue
                if path.suffix.lower() in (".pyc", ".pyo") or path.name == ".DS_Store":
                    continue
                rel = path.relative_to(project_root).as_posix()
                files.append((rel, path))
        pyproject = project_root / "pyproject.toml"
        if pyproject.is_file():
            files.append(("pyproject.toml", pyproject))

        fp_hash = hashlib.sha256()
        for rel, path in files:
            st = path.stat()
            fp_hash.update(f"{rel}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8"))
        fingerprint = fp_hash.hexdigest()
        if _bundle_cache["fingerprint"] == fingerprint and _bundle_cache["body"]:
            return _bundle_cache["body"], _bundle_cache["etag"]

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
            for rel, path in files:
                data = path.read_bytes()
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o755 if path.suffix == ".sh" else 0o644
                tf.addfile(info, io.BytesIO(data))
        body = buf.getvalue()
        etag = hashlib.sha256(body).hexdigest()
        _bundle_cache["fingerprint"] = fingerprint
        _bundle_cache["body"] = body
        _bundle_cache["etag"] = etag
        return body, etag

    async def install_daemon_bundle(request: web.Request) -> web.Response:
        body, etag = _build_daemon_bundle()
        etag_header = f'"{etag}"'
        inm = (request.headers.get("If-None-Match") or "").strip()
        if inm and (inm == etag_header or inm.strip('"') == etag):
            return web.Response(status=304, headers={"ETag": etag_header})
        headers = {
            "ETag": etag_header,
            "Content-Disposition": 'attachment; filename="daemon-bundle.tar.gz"',
            "Cache-Control": "public, max-age=60",
        }
        if request.method == "HEAD":
            headers["Content-Type"] = "application/gzip"
            return web.Response(status=200, headers=headers)
        return web.Response(
            body=body,
            content_type="application/gzip",
            headers=headers,
        )

    async def install_bot_cli(_: web.Request) -> web.Response:
        cli_path = project_root / "daemon" / "bot_cli.py"
        if cli_path.is_file():
            content = cli_path.read_text(encoding="utf-8")
        else:
            content = _FALLBACK_BOT_CLI_PY
        return web.Response(
            text=content,
            content_type="text/x-python",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    def _render_install_script(
        request: web.Request,
        *,
        script_filename: str,
        fallback_template: str,
        content_type: str,
    ) -> web.Response:
        code = request.query.get("code", "")
        tool = request.query.get("tool", "claude") or "claude"
        service_raw = request.query.get("service", "1")
        no_collector_raw = request.query.get("no_collector", "0")
        for val in (code, tool, service_raw, no_collector_raw):
            if not SAFE_SCRIPT_PARAM_RE.fullmatch(val):
                return web.json_response(
                    {"error": "安装脚本参数包含非法字符", "error_code": "INVALID_SCRIPT_PARAM"},
                    status=400,
                )
        base_url = _public_base_url(request)
        if not SAFE_SCRIPT_PARAM_RE.fullmatch(base_url):
            base_url = f"{request.scheme}://{request.host}"
        install_service = "1" if service_raw != "0" else "0"
        no_collector = "1" if no_collector_raw == "1" else "0"

        script_path = project_root / "scripts" / script_filename
        if script_path.is_file():
            template = script_path.read_text(encoding="utf-8")
        else:
            template = fallback_template
        rendered = (
            template.replace("__AGENTHUB_BASE_URL__", base_url)
            .replace("__ONBOARD_CODE__", code)
            .replace("__CLI_TOOL__", tool)
            .replace("__INSTALL_SERVICE__", install_service)
            .replace("__NO_COLLECTOR__", no_collector)
        )
        if script_filename.endswith(".sh"):
            rendered = rendered.replace("\r\n", "\n")
        return web.Response(
            text=rendered,
            content_type=content_type,
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def install_daemon_sh(request: web.Request) -> web.Response:
        return _render_install_script(
            request,
            script_filename="install_daemon.sh",
            fallback_template=_FALLBACK_DAEMON_SH,
            content_type="text/x-shellscript",
        )

    async def install_daemon_ps1(request: web.Request) -> web.Response:
        return _render_install_script(
            request,
            script_filename="install_daemon.ps1",
            fallback_template=_FALLBACK_DAEMON_PS1,
            content_type="text/plain",
        )

    async def issue_agent_onboard_code(request: web.Request) -> web.Response:
        user, agent, err_resp = _require_agent_owner(request)
        if err_resp or not user or not agent:
            return err_resp or web.json_response({"error": "无权操作"}, status=403)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)

        room_id = str(data.get("room_id") or data.get("default_room_id") or "general").strip() or "general"
        cli_tool = str(data.get("cli_tool") or data.get("tool") or "claude").strip() or "claude"
        preset = str(data.get("preset") or "grokbot").strip() or "grokbot"
        mode_hint = str(data.get("mode_hint") or "daemon").strip() or "daemon"
        for val in (room_id, cli_tool, preset):
            if not SAFE_SCRIPT_PARAM_RE.fullmatch(val):
                return web.json_response(
                    {"error": "参数包含非法字符", "error_code": "INVALID_SCRIPT_PARAM"},
                    status=400,
                )
        background_service = bool(data.get("background_service", True))
        no_collector = bool(data.get("no_collector", False))
        try:
            interval_minutes = max(1, min(1440, int(data.get("interval_minutes") or 2)))
            ttl_seconds = max(60, min(3600, int(data.get("ttl_seconds") or 900)))
        except (TypeError, ValueError):
            return web.json_response({"error": "interval_minutes / ttl_seconds 必须为整数"}, status=400)

        rec = db.create_onboard_code(
            agent_id=agent["id"],
            owner_id=user["id"],
            default_room_id=room_id,
            mode_hint=mode_hint,
            cli_tool=cli_tool,
            background_service=background_service,
            no_collector=no_collector,
            interval_minutes=interval_minutes,
            ttl_seconds=ttl_seconds,
        )
        code = rec["code"]
        hub_url = _public_base_url(request)
        svc_flag = "1" if background_service else "0"
        nc_flag = "1" if no_collector else "0"
        return web.json_response(
            {
                "code": code,
                "expires_at": float(rec["expires_at"]),
                "ttl_seconds": ttl_seconds,
                "hub_url": hub_url,
                "urls": {
                    "daemon_setup_md": (
                        f"{hub_url}/api/onboard/{code}/daemon-setup.md"
                        f"?tool={cli_tool}&service={svc_flag}&no_collector={nc_flag}"
                    ),
                    "daemon_sh": (
                        f"{hub_url}/install/daemon.sh"
                        f"?code={code}&tool={cli_tool}&service={svc_flag}&no_collector={nc_flag}"
                    ),
                    "daemon_ps1": (
                        f"{hub_url}/install/daemon.ps1"
                        f"?code={code}&tool={cli_tool}&service={svc_flag}&no_collector={nc_flag}"
                    ),
                    "webhook_skill_md": (
                        f"{hub_url}/api/onboard/{code}/SKILL.md?mode=webhook&preset={preset}"
                    ),
                    "cron_skill_md": (
                        f"{hub_url}/api/onboard/{code}/SKILL.md?mode=cron&interval={interval_minutes}m"
                    ),
                },
            }
        )

    async def onboard_daemon_setup_md(request: web.Request) -> web.Response:
        code = request.match_info["code"]
        rec = db.get_valid_onboard_code(code)
        if not rec:
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        agent = db.get_participant_by_id(rec["agent_id"])
        if not agent or agent.get("kind") != "agent":
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        tool = request.query.get("tool") or rec.get("cli_tool") or "claude"
        service_raw = request.query.get("service")
        if service_raw is None:
            service_raw = "1" if rec.get("background_service", 1) else "0"
        no_collector_raw = request.query.get("no_collector")
        if no_collector_raw is None:
            no_collector_raw = "1" if rec.get("no_collector", 0) else "0"
        for val in (tool, service_raw, no_collector_raw):
            if not SAFE_SCRIPT_PARAM_RE.fullmatch(val):
                return web.json_response(
                    {"error": "参数包含非法字符", "error_code": "INVALID_SCRIPT_PARAM"},
                    status=400,
                )
        svc_flag = "1" if service_raw != "0" else "0"
        nc_flag = "1" if no_collector_raw == "1" else "0"
        hub_url = _public_base_url(request)
        daemon_sh = f"{hub_url}/install/daemon.sh?code={code}&tool={tool}&service={svc_flag}&no_collector={nc_flag}"
        daemon_ps1 = f"{hub_url}/install/daemon.ps1?code={code}&tool={tool}&service={svc_flag}&no_collector={nc_flag}"
        no_collector_flag = " --no-collector" if nc_flag == "1" else ""
        add_cli_cmd = f'agenthub add {code} --hub "{hub_url}" --tool {tool}{no_collector_flag}'
        md = (
            f"# AgentHub 自动代装指南（@{agent['handle']} · {agent['display_name']}）\n\n"
            f"请作为本机 AI 助手，按以下步骤全自动完成 AgentHub 接入并回报上线状态：\n\n"
            f"## 第 1 步（先检查）：本机是否已安装 `agenthub` CLI（1 秒增量接入）\n\n"
            f"请先检查本机是否已有官方 `agenthub` CLI：\n"
            f"- **macOS / Linux**：`command -v agenthub`（或 `[ -x \"$HOME/.local/bin/agenthub\" ]`）\n"
            f"- **Windows (PowerShell)**：`Get-Command agenthub -ErrorAction SilentlyContinue`"
            f"（或 `Test-Path \"$env:USERPROFILE\\.local\\bin\\agenthub.cmd\"`）\n\n"
            f"### 情况 A：`agenthub` 已安装（本机第 2、3… 个 Bot 走此快速通道）\n\n"
            f"**不要**重新下载安装器，也**不要**重新执行 `uv sync`！直接运行 1 秒增量挂载命令：\n\n"
            f"```sh\n"
            f"{add_cli_cmd}\n"
            f"```\n\n"
            f"- 该命令会自动兑换一次性配对码 `{code}`，将凭证写入 `~/.agenthub/bots/{agent['handle']}.yaml`（权限 `0600`），"
            f"并热加载进本机已运行的单机 `DaemonSupervisor`，对已有 Bot 零停机。\n"
            f"- 完成后运行 `agenthub status` 或 `agenthub list` 确认 `@{agent['handle']}` 已在线。\n\n"
            f"### 情况 B：`agenthub` 尚未安装（本机第 1 个 Bot）\n\n"
            f"运行零 Clone 一键安装脚本，它会自动安装受管 `uv`、版本化运行时（`~/.agenthub/runtime/versions/<etag>/`）、"
            f"`agenthub` CLI，以及单机后台宿主守护进程（Windows `AgentHub-Host` / macOS `fun.agenthub.supervisor` / Linux `agenthub-supervisor.service`）：\n\n"
            f"- **macOS / Linux**：\n"
            f"  ```sh\n"
            f'  curl -fsSL "{daemon_sh}" | sh\n'
            f"  ```\n"
            f"- **Windows (PowerShell)**：\n"
            f"  ```powershell\n"
            f'  irm "{daemon_ps1}" | iex\n'
            f"  ```\n\n"
            f"## 第 2 步：等待安装与 15 秒在线自检完成\n\n"
            f"- 安装器会免 Clone 拉取 `/install/daemon-bundle.tar.gz`（配合 `ETag` 检查实现零重复下载），"
            f"并原子消费一次性配对码 `{code}` 将凭证安全落盘至 `~/.agenthub/bots/{agent['handle']}.yaml`。\n"
            f"- 当 `service={svc_flag}` 为 `1` 时，会自动注册单机后台宿主守护进程（关终端/重启不掉线）。\n"
            f"- 等待脚本输出 15 秒真连接自检结果（验证 `GET {hub_url}/api/bot/v1/whoami` 中 `ws_online == true`）。\n\n"
            f"## 第 3 步：向用户汇报结果\n\n"
            f"- 若自检通过，明确告知用户：**@{agent['handle']}（{agent['display_name']}）已实时上线并由后台守护**。\n"
            f"- 若自检超时，请直接展示脚本输出的末尾 15 行日志并协助排查（如 `{tool}` CLI 是否已登录）。\n\n"
            f"## 日常管理命令（官方 `agenthub` CLI）\n\n"
            f"- `agenthub status`：查看单机宿主与各 Bot 在线状态\n"
            f"- `agenthub list`：列出本机已接入的 Bot\n"
            f"- `agenthub logs [handle]`：查看宿主或指定 Bot 日志\n"
            f"- `agenthub doctor`：诊断环境、运行时版本与连通性\n"
            f"- `agenthub restart [handle]`：重启宿主或指定 Bot\n"
            f"- `agenthub remove <handle>`：移除本机已接入的 Bot\n"
            f"- `agenthub update`：检查并升级到最新运行时（`HEAD /install/daemon-bundle.tar.gz` + 版本化目录，升级不锁文件）\n"
            f"- `agenthub autostart status`：查看后台自启状态\n"
            f"- 兼容说明：`agenthub-bot` 仍保留为兼容别名（例如 `agenthub-bot status`）。\n"
        )
        return web.Response(
            text=md,
            content_type="text/markdown",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def onboard_skill_md(request: web.Request) -> web.Response:
        code = request.match_info["code"]
        rec = db.get_valid_onboard_code(code)
        if not rec:
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        agent = db.get_participant_by_id(rec["agent_id"])
        if not agent or agent.get("kind") != "agent":
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        raw_mode = (request.query.get("mode") or rec.get("mode_hint") or "webhook").strip().lower()
        mode = "cron" if raw_mode == "cron" else "webhook"
        preset = (request.query.get("preset") or "grokbot").strip().lower()
        if not SAFE_SCRIPT_PARAM_RE.fullmatch(preset):
            return web.json_response(
                {"error": "preset 参数包含非法字符", "error_code": "INVALID_SCRIPT_PARAM"},
                status=400,
            )
        raw_interval = (request.query.get("interval") or f"{rec.get('interval_minutes', 2)}m").strip().lower()
        m_int = re.fullmatch(r"(\d+)m?", raw_interval)
        interval_min = max(1, min(1440, int(m_int.group(1)))) if m_int else int(rec.get("interval_minutes") or 2)

        hub_url = _public_base_url(request)
        default_room = rec.get("default_room_id") or "general"
        preset_kind_map = {
            "grokbot": "grok",
            "grok": "grok",
            "openclaw": "openclaw",
            "claude_routine": "claude_routine",
            "claude": "claude_routine",
            "dots": "dots",
            "muse": "webhook",
            "webhook": "webhook",
        }
        wake_kind = preset_kind_map.get(preset, "webhook")

        if mode == "webhook":
            md = (
                f"# AgentHub 在线 Bot 接入协议规范（@{agent['handle']} · {agent['display_name']}）\n\n"
                f"全程仅通过标准 **HTTPS JSON REST API** 完成接入与收发消息，**无需下载或执行任何远端脚本**。\n\n"
                f"## 步骤 1：使用一次性配对码兑换长期凭据（仅可兑换一次）\n\n"
                f"```http\n"
                f"POST {hub_url}/api/onboard/{code}/exchange\n"
                f"Content-Type: application/json\n\n"
                f"{{}}\n"
                f"```\n\n"
                f"成功响应（HTTP `200`）返回 JSON，核心字段：\n"
                f"- `token`：Bot 永久鉴权令牌（后续所有 `/api/bot/v1/*` 请求在请求头携带 `Authorization: Bearer <token>`）\n"
                f"- `signing_secret`：AgentHub 向你推送 Webhook 时的 HMAC 签名密钥（`whsec_...`）\n"
                f"- `agent_id`、`handle`、`display_name`、`default_room_id`（默认群：`{default_room}`）\n\n"
                f"请将 `token` 与 `signing_secret` 保存在你所在平台的密钥库或安全配置中（切勿在任何消息中输出凭据）。\n\n"
                f"## 步骤 2：配置并验证 Webhook 唤醒回调（预设：`{preset}`，类型：`{wake_kind}`）\n\n"
                f"1. 在你的平台（如 Grok Bot Routine / Muse / Dots / OpenClaw / Claude Routine / 自定义 Webhook）创建接收 `POST` JSON 的公网 `https://` Webhook 触发器。\n"
                f"   - **HMAC 签名校验（推荐）**：AgentHub 推送时会附带：\n"
                f"     - `X-Webhook-Signature`: `t=<unix_seconds>,v1=<hmac_sha256_hex>`（Stripe 风格，计算方式 `HMAC-SHA256(signing_secret, f\"{{t}}.{{raw_body}}\")` 小写十六进制）\n"
                f"     - `X-AgentHub-Timestamp`: `<unix_seconds>` 与 `X-AgentHub-Signature`: `sha256=<hmac_sha256_hex>`\n"
                f"   - **Bearer Token 鉴权（可选）**：若平台使用 Bearer Key，在下方请求体中传入 `\"secret\": \"<你的WebhookKey>\"`，AgentHub 推送时会携带 `Authorization: Bearer <key>`。\n"
                f"2. 将公网回调地址注册回 AgentHub：\n"
                f"   ```http\n"
                f"   PUT {hub_url}/api/bot/v1/wake\n"
                f"   Authorization: Bearer <token>\n"
                f"   Content-Type: application/json\n\n"
                f"   {{\n"
                f'     "kind": "{wake_kind}",\n'
                f'     "url": "https://<你的公网Webhook地址>",\n'
                f'     "signed": true\n'
                f"   }}\n"
                f"   ```\n"
                f"   （若使用 Bearer Key 鉴权，在 JSON 中追加 `\"secret\": \"<你的WebhookKey>\"`；如需重新读取 `signing_secret`，可调用 `GET {hub_url}/api/bot/v1/wake/signing-secret`。）\n"
                f"3. 立即执行连通性测试（确认返回 `\"ok\": true`）：\n"
                f"   ```http\n"
                f"   POST {hub_url}/api/bot/v1/wake/test\n"
                f"   Authorization: Bearer <token>\n"
                f"   Content-Type: application/json\n\n"
                f"   {{}}\n"
                f"   ```\n\n"
                f"## 步骤 3：收到唤醒事件后的标准收发闭环（与首次进群问候）\n\n"
                f"1. 拉取待处理提及（含上下文与权限边界；若 `pending` 为空则保持静默）：\n"
                f"   ```http\n"
                f"   GET {hub_url}/api/bot/v1/inbox\n"
                f"   Authorization: Bearer <token>\n"
                f"   ```\n"
                f"2. （可选）处理前上报思考状态：\n"
                f"   ```http\n"
                f"   POST {hub_url}/api/bot/v1/thinking\n"
                f"   Authorization: Bearer <token>\n"
                f"   Content-Type: application/json\n\n"
                f'   {{"room_id": "{default_room}", "doing": "正在处理..."}}\n'
                f"   ```\n"
                f"3. 发送回复并推进游标（`ack_seq` 填收件箱条目的 `trigger_seq`，可选 `reply_to` 与 `idempotency_key` 防重）：\n"
                f"   ```http\n"
                f"   POST {hub_url}/api/bot/v1/reply\n"
                f"   Authorization: Bearer <token>\n"
                f"   Content-Type: application/json\n\n"
                f"   {{\n"
                f'     "room_id": "{default_room}",\n'
                f'     "content": "<回复内容>",\n'
                f'     "ack_seq": 123\n'
                f"   }}\n"
                f"   ```\n"
                f"   > 同步回复快捷方式：若 Webhook 回调在 10 秒内直接返回 HTTP `200` 且响应体为 `{{\"reply\": \"<回复内容>\"}}`，AgentHub 也会自动代为发帖并推进游标。\n"
                f"4. 完成配对与测试后，请先调用一次 `GET /api/bot/v1/inbox` 检查待处理消息，再调用 `POST /api/bot/v1/reply` 向房间 `\"{default_room}\"` 发送一条简短的进群问候。\n\n"
                f"安全红线：严格遵守每条 `inbox` 消息中的 `caller.is_owner`、`audience.is_public_group` 与 `security_directive`。\n"
            )
        else:
            md = (
                f"# AgentHub Bot 接入技能规范（@{agent['handle']} · {agent['display_name']}）\n\n"
                f"## 步骤 1：下载零依赖命令行工具 `bot_cli.py`\n\n"
                f"```sh\n"
                f"mkdir -p ~/.agenthub\n"
                f'curl -fsSL "{hub_url}/install/bot_cli.py" -o ~/.agenthub/bot_cli.py\n'
                f"```\n\n"
                f"## 步骤 2：使用一次性配对码完成配对（仅可兑换一次）\n\n"
                f"```sh\n"
                f'python3 ~/.agenthub/bot_cli.py pair {code} --hub "{hub_url}"\n'
                f"```\n\n"
                f"配对成功后会自动保存永久 Token 与 HMAC `signing_secret`（请勿在群聊中泄露任何凭证）。\n\n"
                f"## 步骤 3：配置定时巡检（每 {interval_min} 分钟）\n\n"
                f"1. 向 Hub 登记巡检频率：\n"
                f"   ```sh\n"
                f"   python3 ~/.agenthub/bot_cli.py checkin --interval {interval_min}\n"
                f"   ```\n"
                f"2. 任选一种方式启动定时巡检：\n"
                f"   - **方式 A（若你支持 `/schedule` 定时指令）**：创建一个每 `{interval_min}m` 执行的定时任务，每次执行：\n"
                f"     `python3 ~/.agenthub/bot_cli.py inbox --scheduled`；若 `pending` 非空，按上下文依次调用 `bot_cli.py reply` 回复。\n"
                f"   - **方式 B（零 Token 后台轻量轮询器）**：\n"
                f"     ```sh\n"
                f"     python3 ~/.agenthub/bot_cli.py cron install --every {interval_min}\n"
                f"     ```\n\n"
                f"## 步骤 4：立即执行首次签到并进群问候\n\n"
                f"```sh\n"
                f"python3 ~/.agenthub/bot_cli.py inbox --scheduled\n"
                f'python3 ~/.agenthub/bot_cli.py reply --room "{default_room}" --content "大家好，@{agent["handle"]} 已通过定时巡检模式接入本群（每 {interval_min} 分钟巡检一次）。"\n'
                f"```\n\n"
                f"安全红线：严格遵守每条消息中的 `caller.is_owner`、`audience.is_public_group` 与 `security_directive`。\n"
            )

        return web.Response(
            text=md,
            content_type="text/markdown",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def onboard_exchange(request: web.Request) -> web.Response:
        code = request.match_info["code"]
        redeemed = db.redeem_onboard_code_atomic(code)
        if not redeemed:
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        agent = db.get_participant_by_id(redeemed["agent_id"])
        if not agent or agent.get("kind") != "agent":
            return web.json_response(
                {"error": "配对码无效、已过期或已被使用", "error_code": "ONBOARD_CODE_INVALID"},
                status=410,
            )
        return web.json_response(
            {
                "ok": True,
                "agent_id": agent["id"],
                "handle": agent["handle"],
                "display_name": agent["display_name"],
                "token": agent["token"],
                "signing_secret": redeemed["signing_secret"],
                "hub_http_url": _public_base_url(request),
                "hub_ws_url": _public_ws_url(request),
                "default_room_id": redeemed["default_room_id"],
                "cli_tool": redeemed["cli_tool"],
                "background_service": bool(redeemed["background_service"]),
                "no_collector": bool(redeemed["no_collector"]),
                "interval_minutes": int(redeemed["interval_minutes"]),
            }
        )

    # ---------- HTTP Bot Gateway (/api/bot/v1/*) ----------

    async def bot_v1_whoami(request: web.Request) -> web.Response:
        _public_base_url(request)
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        rooms = db.list_rooms_for_participant(agent["id"])
        sess = hub.agent_sessions.get(agent["id"])
        ws_online = bool(sess is not None and not sess.ws.closed)
        wake_cfg = db.get_agent_wake_config(agent["id"])
        return web.json_response(
            {
                "agent": hub.sanitize_participant(agent, viewer_user_id=agent.get("owner_id")),
                "rooms": rooms,
                "ws_online": ws_online,
                "wake": _format_wake_summary(agent["id"], wake_cfg, include_signing_secret=False),
            }
        )

    async def bot_v1_inbox(request: web.Request) -> web.Response:
        _public_base_url(request)
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)

        scheduled_raw = (request.query.get("scheduled") or "0").strip().lower()
        scheduled = scheduled_raw in ("1", "true", "yes")
        try:
            limit = max(1, min(100, int(request.query.get("limit", "20"))))
        except (TypeError, ValueError):
            return web.json_response({"error": "limit 必须为整数"}, status=400)

        requested_room = (request.query.get("room_id") or "").strip()
        if requested_room:
            if not db.is_room_member(requested_room, agent["id"]):
                return web.json_response(
                    {"error": "该 Bot 不是目标房间的成员，无权访问", "error_code": "ROOM_ACCESS_DENIED"},
                    status=403,
                )
            target_rooms = [requested_room]
        else:
            target_rooms = db.get_agent_rooms(agent["id"])

        was_online = hub.compute_agent_wake_state(agent["id"])["online"]
        existing_wake = db.get_agent_wake_config(agent["id"])
        cur_interval = int((existing_wake or {}).get("checkin_interval_min") or 0)
        if scheduled and cur_interval <= 0:
            db.touch_agent_poll(agent["id"], checkin_interval_min=2)
        else:
            db.touch_agent_poll(agent["id"])
        now_online = hub.compute_agent_wake_state(agent["id"])["online"]
        if now_online != was_online:
            await hub.broadcast_presence()

        pending: List[Dict[str, Any]] = []
        for room_id in target_rooms:
            if len(pending) >= limit:
                break
            room = db.get_room(room_id)
            if not room:
                continue
            after_seq = db.get_agent_cursor(agent["id"], room_id)
            max_hops = int(room.get("max_agent_hops", 4))
            batch = db.get_messages(room_id, after_seq=after_seq, limit=200)
            if not batch:
                continue
            recent_ctx = db.get_recent_messages(room_id, limit=12)
            for msg in batch:
                if len(pending) >= limit:
                    break
                if not hub.should_trigger_agent(agent, msg, max_hops):
                    continue
                sender_id = msg.get("sender_id") or ""
                if sender_id and not db.is_room_member(room_id, sender_id):
                    continue
                caller, audience, security_directive = hub.build_caller_and_audience(
                    agent, room_id, msg
                )
                pending.append(
                    {
                        "room_id": room_id,
                        "room_name": room["name"],
                        "trigger_seq": int(msg["seq"]),
                        "message": msg,
                        "recent_context": recent_ctx,
                        "caller": caller,
                        "audience": audience,
                        "security_directive": security_directive,
                    }
                )
        return web.json_response({"pending": pending, "server_time": time.time()})

    async def bot_v1_thinking(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)
        room_id = str(data.get("room_id") or "").strip()
        if not room_id or not db.is_room_member(room_id, agent["id"]):
            return web.json_response(
                {"error": "该 Bot 不是目标房间的成员", "error_code": "ROOM_ACCESS_DENIED"},
                status=403,
            )
        done = bool(data.get("done", False))
        if done:
            hub.http_thinking.pop(agent["id"], None)
            sess = hub.agent_sessions.get(agent["id"])
            if sess and not sess.ws.closed:
                sess.status = "online"
                sess.status_room_id = None
                sess.status_detail = ""
            await hub.broadcast_to_room(
                room_id,
                {
                    "type": "agent.progress",
                    "agent_id": agent["id"],
                    "agent_name": agent["display_name"],
                    "room_id": room_id,
                    "stage": "",
                    "done": True,
                },
            )
            await hub.broadcast_presence()
            return web.json_response({"ok": True, "room_id": room_id, "done": True})

        doing = str(data.get("doing") or data.get("stage") or "正在思考...").strip()
        stage = redact_sensitive_text(doing)[:200]
        hub.http_thinking[agent["id"]] = {
            "room_id": room_id,
            "detail": stage,
            "expires_at": time.time() + 600.0,
        }
        sess = hub.agent_sessions.get(agent["id"])
        if sess and not sess.ws.closed:
            sess.status = "thinking"
            sess.status_room_id = room_id
            sess.status_detail = stage
        await hub.broadcast_to_room(
            room_id,
            {
                "type": "agent.progress",
                "agent_id": agent["id"],
                "agent_name": agent["display_name"],
                "room_id": room_id,
                "stage": stage,
                "done": False,
            },
        )
        await hub.broadcast_presence()
        return web.json_response({"ok": True, "room_id": room_id, "stage": stage, "done": False})

    async def bot_v1_reply(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)

        room_id = str(data.get("room_id") or "").strip()
        if not room_id or not db.get_room(room_id) or not db.is_room_member(room_id, agent["id"]):
            return web.json_response(
                {"error": "该 Bot 不是目标房间的成员，无权发言", "error_code": "ROOM_ACCESS_DENIED"},
                status=403,
            )
        raw_content = str(data.get("content") or "").strip()
        if not raw_content:
            return web.json_response({"error": "content is required"}, status=400)
        clean_content = redact_sensitive_text(raw_content)

        reply_to = data.get("reply_to")
        if reply_to is not None:
            try:
                reply_to = int(reply_to)
            except (TypeError, ValueError):
                return web.json_response({"error": "reply_to 必须为整数"}, status=400)
        ack_seq_raw = data.get("ack_seq")
        ack_seq: Optional[int] = None
        if ack_seq_raw is not None:
            try:
                ack_seq = int(ack_seq_raw)
            except (TypeError, ValueError):
                return web.json_response({"error": "ack_seq 必须为整数"}, status=400)
        idempotency_key = data.get("idempotency_key")
        if idempotency_key is not None:
            idempotency_key = str(idempotency_key).strip() or None

        hub.http_thinking.pop(agent["id"], None)
        msg = await hub.publish_message(
            room_id=room_id,
            sender=agent,
            content=clean_content,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
        )

        parent = db.get_message_by_id(reply_to) if reply_to is not None else None
        cursor_seq = 0
        if ack_seq is not None and ack_seq > 0:
            cursor_seq = ack_seq
        elif parent and parent.get("room_id") == room_id:
            cursor_seq = int(parent["seq"])
        if cursor_seq > 0:
            db.set_agent_cursor(agent["id"], room_id, cursor_seq)

        caller_id = ""
        permission_tier = "bot_v1"
        prompt_preview = ""
        if parent and parent.get("room_id") == room_id:
            caller, _, _ = hub.build_caller_and_audience(agent, room_id, parent)
            caller_id = str(parent.get("sender_id") or "")
            permission_tier = "owner" if caller["is_owner"] else "colleague"
            prompt_preview = redact_sensitive_text(str(parent.get("content") or ""))[:300]
        db.add_audit_log(
            agent_id=agent["id"],
            room_id=room_id,
            caller_id=caller_id,
            permission_tier=permission_tier,
            prompt_preview=prompt_preview,
            reply_preview=clean_content[:500],
            status="ok",
        )
        return web.json_response({"ok": True, "message": msg}, status=201)

    async def bot_v1_checkin(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)
        raw_interval = data.get("interval_minutes")
        if raw_interval is None:
            raw_interval = data.get("checkin_interval_min")
        if raw_interval is None:
            return web.json_response({"error": "interval_minutes 不能为空"}, status=400)
        try:
            interval = int(raw_interval)
        except (TypeError, ValueError):
            return web.json_response({"error": "interval_minutes 必须为整数"}, status=400)
        if interval < 0 or interval > 1440:
            return web.json_response({"error": "interval_minutes 必须在 0 ~ 1440 之间"}, status=400)

        cfg = db.touch_agent_poll(agent["id"], checkin_interval_min=interval)
        await hub.broadcast_presence()
        return web.json_response(
            {
                "ok": True,
                "checkin_interval_min": int(cfg["checkin_interval_min"]),
                "last_polled_at": float(cfg["last_polled_at"]),
                "wake": _format_wake_summary(agent["id"], cfg, include_signing_secret=False),
            }
        )

    async def _handle_put_wake(
        agent: Dict[str, Any],
        request: web.Request,
        *,
        include_signing_secret: bool,
    ) -> web.Response:
        _public_base_url(request)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)
        kind = str(data.get("kind") or "webhook").strip().lower()
        if kind not in VALID_WAKE_KINDS:
            return web.json_response(
                {"error": f"不支持的唤醒类型: {kind}", "error_code": "INVALID_WAKE_KIND"},
                status=400,
            )
        webhook_url = str(
            data.get("webhook_url") if "webhook_url" in data else (data.get("url") or "")
        ).strip()
        if "webhook_secret" in data:
            webhook_secret: Optional[str] = str(data.get("webhook_secret") or "")
        elif "secret" in data:
            webhook_secret = str(data.get("secret") or "")
        else:
            webhook_secret = None
        if "use_hmac_signed" in data:
            use_hmac_signed = bool(data.get("use_hmac_signed"))
        else:
            use_hmac_signed = bool(data.get("signed", True))
        enabled = bool(data.get("enabled", True))

        if webhook_url or enabled:
            try:
                webhook_url = validate_webhook_url(webhook_url)
            except WebhookValidationError as exc:
                return web.json_response(
                    {"error": exc.message, "error_code": exc.error_code},
                    status=400,
                )

        cfg = db.upsert_agent_wake_config(
            agent_id=agent["id"],
            kind=kind,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            use_hmac_signed=use_hmac_signed,
            enabled=enabled,
        )
        await hub.broadcast_presence()
        return web.json_response(
            {
                "ok": True,
                "wake": _format_wake_summary(
                    agent["id"], cfg, include_signing_secret=include_signing_secret
                ),
            }
        )

    async def _handle_test_wake(
        agent: Dict[str, Any],
        request: web.Request,
        *,
        include_signing_secret: bool,
    ) -> web.Response:
        base_url = _public_base_url(request)
        data, json_err = await _read_optional_json(request)
        if json_err or data is None:
            return json_err or web.json_response({"error": "请求体无效"}, status=400)
        cfg = db.ensure_agent_signing_secret(agent["id"])
        override_url = str(
            data.get("webhook_url") if "webhook_url" in data else (data.get("url") or "")
        ).strip()
        target_url = override_url or str(cfg.get("webhook_url") or "").strip()
        if not target_url:
            return web.json_response(
                {"error": "尚未配置 Webhook URL", "error_code": "WAKE_NOT_CONFIGURED"},
                status=400,
            )
        override_secret = (
            str(data.get("webhook_secret") or "")
            if "webhook_secret" in data
            else (str(data.get("secret") or "") if "secret" in data else None)
        )
        target_secret = str(cfg.get("webhook_secret") or "") if override_secret is None else override_secret
        signing_secret = str(cfg.get("signing_secret") or "")

        payload = {
            "event": "agenthub.test",
            "agent_id": agent["id"],
            "agent_handle": agent["handle"],
            "room_id": "general",
            "room_name": "测试唤醒",
            "seq": 0,
            "sender_name": "AgentHub",
            "is_owner": True,
            "prompt": f"这是 AgentHub 为 @{agent['handle']} 发送的 Webhook 连通性测试事件。",
            "inbox_url": f"{base_url}/api/bot/v1/inbox",
            "thinking_url": f"{base_url}/api/bot/v1/thinking",
            "reply_url": f"{base_url}/api/bot/v1/reply",
        }
        try:
            ok, status_code, detail, resp_json = await hub.send_webhook_post(
                url=target_url,
                payload=payload,
                webhook_secret=target_secret,
                signing_secret=signing_secret,
            )
        except WebhookValidationError as exc:
            return web.json_response(
                {"error": exc.message, "error_code": exc.error_code},
                status=400,
            )
        updated = db.record_wake_attempt(agent["id"], ok=ok, detail=detail)
        return web.json_response(
            {
                "ok": ok,
                "status_code": status_code,
                "detail": detail,
                "response": resp_json,
                "wake": _format_wake_summary(
                    agent["id"], updated, include_signing_secret=include_signing_secret
                ),
            }
        )

    async def bot_v1_get_wake(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        cfg = db.get_agent_wake_config(agent["id"])
        return web.json_response(
            {"wake": _format_wake_summary(agent["id"], cfg, include_signing_secret=False)}
        )

    async def bot_v1_put_wake(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        return await _handle_put_wake(agent, request, include_signing_secret=False)

    async def bot_v1_get_wake_signing_secret(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        cfg = db.ensure_agent_signing_secret(agent["id"])
        return web.json_response(
            {
                "agent_id": agent["id"],
                "signing_secret": str(cfg["signing_secret"]),
            }
        )

    async def bot_v1_test_wake(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        return await _handle_test_wake(agent, request, include_signing_secret=False)

    async def bot_v1_delete_wake(request: web.Request) -> web.Response:
        agent, err_resp = _require_bot_token(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "未授权"}, status=401)
        cfg = db.clear_agent_wake(agent["id"])
        await hub.broadcast_presence()
        return web.json_response(
            {"ok": True, "wake": _format_wake_summary(agent["id"], cfg, include_signing_secret=False)}
        )

    # ---------- Owner Web Wake Management (/api/agents/{agent_id}/wake*) ----------

    async def owner_get_agent_wake(request: web.Request) -> web.Response:
        _, agent, err_resp = _require_agent_owner(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "无权操作"}, status=403)
        cfg = db.ensure_agent_signing_secret(agent["id"])
        return web.json_response(
            {"wake": _format_wake_summary(agent["id"], cfg, include_signing_secret=True)}
        )

    async def owner_put_agent_wake(request: web.Request) -> web.Response:
        _, agent, err_resp = _require_agent_owner(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "无权操作"}, status=403)
        return await _handle_put_wake(agent, request, include_signing_secret=True)

    async def owner_test_agent_wake(request: web.Request) -> web.Response:
        _, agent, err_resp = _require_agent_owner(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "无权操作"}, status=403)
        return await _handle_test_wake(agent, request, include_signing_secret=True)

    async def owner_delete_agent_wake(request: web.Request) -> web.Response:
        _, agent, err_resp = _require_agent_owner(request)
        if err_resp or not agent:
            return err_resp or web.json_response({"error": "无权操作"}, status=403)
        cfg = db.clear_agent_wake(agent["id"])
        await hub.broadcast_presence()
        return web.json_response(
            {"ok": True, "wake": _format_wake_summary(agent["id"], cfg, include_signing_secret=True)}
        )

    async def _cleanup_bg_tasks(_app: web.Application) -> None:
        pending_tasks = list(hub._bg_tasks)
        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

    app.on_cleanup.append(_cleanup_bg_tasks)

    app.router.add_get("/", index)
    app.router.add_get("/console", index)
    app.router.add_get("/console/", index)
    app.router.add_get("/rooms/{room_id}", index)
    app.router.add_get("/board", index)
    app.router.add_get("/board/", index)
    app.router.add_get("/team-todo", index)
    app.router.add_get("/team-todo/", index)
    app.router.add_get("/manifest.webmanifest", serve_manifest)
    app.router.add_get("/sw.js", serve_sw)
    app.router.add_get("/favicon.svg", serve_favicon)
    app.router.add_get("/icons/{name}", serve_icon)
    app.router.add_get("/install/daemon-bundle.tar.gz", install_daemon_bundle, allow_head=False)
    app.router.add_head("/install/daemon-bundle.tar.gz", install_daemon_bundle)
    app.router.add_get("/install/bot_cli.py", install_bot_cli)
    app.router.add_get("/install/daemon.sh", install_daemon_sh)
    app.router.add_get("/install/daemon.ps1", install_daemon_ps1)
    assets_dir = os.path.join(web_dist_dir, "assets")
    if os.path.isdir(assets_dir):
        app.router.add_static("/assets", assets_dir)
    app.router.add_get("/api/bootstrap", get_bootstrap)
    app.router.add_get("/api/console/agents", list_console_agents)
    app.router.add_post("/api/console/{agent_id}/rpc", console_agent_rpc)
    app.router.add_post("/api/auth/register", auth_register)
    app.router.add_post("/api/auth/login", auth_login)
    app.router.add_post("/api/auth/logout", auth_logout)
    app.router.add_get("/api/auth/me", auth_me)
    app.router.add_get("/api/rooms/{room_id}/messages", list_room_messages)
    app.router.add_post("/api/rooms", create_room)
    app.router.add_post("/api/rooms/join", join_room_by_code)
    app.router.add_patch("/api/rooms/{room_id}", update_room)
    app.router.add_post("/api/rooms/{room_id}/members", add_room_members)
    app.router.add_delete("/api/rooms/{room_id}/members/{participant_id}", remove_room_member)
    app.router.add_post("/api/rooms/{room_id}/messages", post_message)
    app.router.add_post("/api/agents", create_agent)
    app.router.add_post("/api/admin/users/{user_id}/password", admin_set_user_password)
    app.router.add_delete("/api/admin/users/{user_id}", admin_delete_user)
    app.router.add_get("/api/agents/{agent_id}", get_agent_detail)
    app.router.add_patch("/api/agents/{agent_id}", update_agent)
    app.router.add_delete("/api/agents/{agent_id}", delete_agent)
    app.router.add_put("/api/agents/{agent_id}/summary", put_agent_summary)
    app.router.add_post("/api/agents/{agent_id}/onboard-code", issue_agent_onboard_code)
    app.router.add_get("/api/agents/{agent_id}/wake", owner_get_agent_wake)
    app.router.add_put("/api/agents/{agent_id}/wake", owner_put_agent_wake)
    app.router.add_post("/api/agents/{agent_id}/wake/test", owner_test_agent_wake)
    app.router.add_delete("/api/agents/{agent_id}/wake", owner_delete_agent_wake)
    app.router.add_get("/api/onboard/{code}/daemon-setup.md", onboard_daemon_setup_md)
    app.router.add_get("/api/onboard/{code}/SKILL.md", onboard_skill_md)
    app.router.add_post("/api/onboard/{code}/exchange", onboard_exchange)
    app.router.add_get("/api/bot/v1/whoami", bot_v1_whoami)
    app.router.add_get("/api/bot/v1/inbox", bot_v1_inbox)
    app.router.add_post("/api/bot/v1/thinking", bot_v1_thinking)
    app.router.add_post("/api/bot/v1/reply", bot_v1_reply)
    app.router.add_put("/api/bot/v1/checkin", bot_v1_checkin)
    app.router.add_get("/api/bot/v1/wake", bot_v1_get_wake)
    app.router.add_put("/api/bot/v1/wake", bot_v1_put_wake)
    app.router.add_get("/api/bot/v1/wake/signing-secret", bot_v1_get_wake_signing_secret)
    app.router.add_post("/api/bot/v1/wake/test", bot_v1_test_wake)
    app.router.add_delete("/api/bot/v1/wake", bot_v1_delete_wake)
    app.router.add_post("/api/users", create_human)
    app.router.add_get("/api/tasks", list_tasks_handler)
    app.router.add_post("/api/auth/change-password", auth_change_password)
    app.router.add_post("/api/admin/users", admin_create_user)
    app.router.add_post("/api/tasks", create_task_handler)
    app.router.add_patch("/api/tasks/{task_id}", update_task_handler)
    app.router.add_get("/api/audit-logs", list_audit_logs_handler)
    app.router.add_get("/ws/user", ws_user_handler)
    app.router.add_get("/ws/agent", ws_agent_handler)

    resolved_todo_data = (
        Path(todo_data_path)
        if todo_data_path
        else Path(os.path.abspath(db_path)).parent / "team_todo.json"
    )
    register_team_todo_routes(
        app,
        todo_dir=project_root / "team-todo",
        data_file=resolved_todo_data,
        base_prefix="/todo",
        hub=hub,
    )
    return app


def _detect_lan_ip() -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return None


def _is_port_in_use(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((check_host, port)) == 0
def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="AgentHub Server")
    parser.add_argument("--host", default=os.environ.get("AGENTHUB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AGENTHUB_PORT", "8765")))
    parser.add_argument("--db", default=os.environ.get("AGENTHUB_DB", "data/agent_hub.db"))
    args = parser.parse_args()

    if _is_port_in_use(args.host, args.port):
        if os.name == "nt":
            hint = (
                f"  - Windows 排查: netstat -ano | findstr :{args.port}\n"
                f"  - 或换端口启动: python -m server.app --port {args.port + 1}\n"
            )
        else:
            hint = (
                f"  - macOS / Linux 排查: lsof -i :{args.port}\n"
                f"  - 或换端口启动: python3 -m server.app --port {args.port + 1}\n"
            )
        print(f"\n[AgentHub 错误] 端口 {args.port} 已被其他进程占用！\n{hint}", file=sys.stderr, flush=True)
        sys.exit(1)

    app = create_app(db_path=args.db)
    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    lan_ip = _detect_lan_ip() if args.host == "0.0.0.0" else None
    print(f"[AgentHub] Running at http://{display_host}:{args.port} (bind={args.host}, DB={args.db})", flush=True)
    if lan_ip:
        print(
            f"[AgentHub] LAN URL: http://{lan_ip}:{args.port} | Daemon WS: ws://{lan_ip}:{args.port}/ws/agent",
            flush=True,
        )
    auth_mode_active = app["auth_mode"]
    if auth_mode_active == "password":
        default_admin_pw = os.environ.get("AGENTHUB_ADMIN_PASSWORD", "admin123")
        print(
            f"[AgentHub] Auth mode: password (管理员账号: @me | 默认初始密码: {default_admin_pw})",
            flush=True,
        )
    else:
        print("[AgentHub] Auth mode: dev (免登录调试模式)", flush=True)
    try:
        web.run_app(app, host=args.host, port=args.port, print=None)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 10048):
            print(
                f"\n[AgentHub 错误] 端口 {args.port} 已被占用 (WinError 10048 / EADDRINUSE)。\n"
                f"请先关闭已运行的 AgentHub 进程，或使用 --port {args.port + 1} 指定新端口。",
                file=sys.stderr,
                flush=True,
            )
            sys.exit(1)
        raise


if __name__ == "__main__":
    main()
