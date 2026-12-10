"""AgentHub Server: Event-driven WebSocket Chat Hub for Multi-User & Multi-Agent Group Chat."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from aiohttp import WSMsgType, web

from .db import Database

MENTION_RE = re.compile(r"@([^\s@，。！？,.:;!?()（）]+)")
AVATAR_KEY_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


@dataclass
class AgentSession:
    agent_id: str
    handle: str
    ws: web.WebSocketResponse
    connected_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    status: str = "online"  # online | thinking
    status_room_id: Optional[str] = None
    adapter_name: str = "unknown"


class ChatHub:
    """Central real-time message router, membership manager & presence broker."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.user_sockets: Set[web.WebSocketResponse] = set()
        self.agent_sessions: Dict[str, AgentSession] = {}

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

    def sanitize_participant(self, p: Dict[str, Any], include_token: bool = False) -> Dict[str, Any]:
        item = dict(p)
        if not include_token:
            item.pop("token", None)
        if item["kind"] == "agent":
            sess = self.agent_sessions.get(item["id"])
            item["online"] = sess is not None
            item["status"] = sess.status if sess else "offline"
            item["status_room_id"] = sess.status_room_id if sess else None
            item["connected_at"] = sess.connected_at if sess else None
            item["last_heartbeat"] = sess.last_heartbeat if sess else None
            item["adapter_name"] = sess.adapter_name if sess else None
        else:
            item["online"] = True
            item["status"] = "online"
        return item

    async def broadcast_to_users(self, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False)
        dead: List[web.WebSocketResponse] = []
        for ws in list(self.user_sockets):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_str(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.user_sockets.discard(ws)

    async def broadcast_presence(self) -> None:
        participants = [self.sanitize_participant(p) for p in self.db.list_participants()]
        await self.broadcast_to_users({"type": "presence.snapshot", "participants": participants})

    async def broadcast_rooms(self) -> None:
        await self.broadcast_to_users({"type": "rooms.snapshot", "rooms": self.db.list_rooms()})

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
    ) -> bool:
        sess = self.agent_sessions.get(agent["id"])
        if not sess or sess.ws.closed:
            return False
        room = self.db.get_room(message["room_id"])
        recent_context = self.db.get_recent_messages(message["room_id"], limit=12)
        owner_id = agent.get("owner_id") or ""
        owner_name = agent.get("owner_name") or "me"
        sender_id = message.get("sender_id") or ""
        caller = {
            "sender_id": sender_id,
            "sender_name": message.get("sender_name") or "",
            "sender_kind": message.get("sender_kind") or "human",
            "is_owner": bool(owner_id and sender_id == owner_id),
            "owner_id": owner_id,
            "owner_name": owner_name,
        }
        payload = {
            "type": "message.created",
            "room": room,
            "message": message,
            "context": recent_context,
            "is_replay": is_replay,
            "caller": caller,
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
        )
        msg["mentioned_human_ids"] = mentioned_human_ids

        await self.broadcast_to_users(
            {
                "type": "message.created",
                "room_name": room["name"],
                "message": msg,
                "mentioned_human_ids": mentioned_human_ids,
            }
        )

        max_hops = int(room.get("max_agent_hops", 4))
        triggered: List[str] = []
        for member in members:
            if member["kind"] != "agent":
                continue
            if self.should_trigger_agent(member, msg, max_hops):
                ok = await self.push_event_to_agent(member, msg, is_replay=False)
                if ok:
                    triggered.append(f"@{member['handle']}")
        print(
            f"[Hub] #{room_id} seq={msg['seq']} @{sender['handle']}: {content[:60]!r} -> pushed={triggered}",
            flush=True,
        )
        return msg

    async def replay_missed_messages(
        self, agent: Dict[str, Any], client_cursors: Dict[str, int]
    ) -> int:
        replayed = 0
        rooms = self.db.get_agent_rooms(agent["id"])
        for room_id in rooms:
            room = self.db.get_room(room_id)
            if not room:
                continue
            server_cursor = self.db.get_agent_cursor(agent["id"], room_id)
            client_cursor = int(client_cursors.get(room_id, 0))
            since_seq = max(server_cursor, client_cursor)
            missed = self.db.get_messages(room_id, after_seq=since_seq, limit=50)
            max_hops = int(room.get("max_agent_hops", 4))
            for msg in missed:
                if self.should_trigger_agent(agent, msg, max_hops):
                    ok = await self.push_event_to_agent(agent, msg, is_replay=True)
                    if ok:
                        replayed += 1
                else:
                    self.db.set_agent_cursor(agent["id"], room_id, msg["seq"])
        return replayed


def create_app(db_path: str = "data/agent_hub.db") -> web.Application:
    db = Database(db_path=db_path)
    hub = ChatHub(db=db)
    app = web.Application()
    app["db"] = db
    app["hub"] = hub

    web_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web"))

    async def index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(os.path.join(web_dir, "index.html"))

    async def get_bootstrap(_: web.Request) -> web.Response:
        rooms = db.list_rooms()
        participants = [hub.sanitize_participant(p) for p in db.list_participants()]
        return web.json_response({"rooms": rooms, "participants": participants})

    async def list_room_messages(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        after_seq = int(request.query.get("after_seq", "0"))
        limit = int(request.query.get("limit", "100"))
        msgs = db.get_messages(room_id, after_seq=after_seq, limit=limit)
        return web.json_response({"room_id": room_id, "messages": msgs})

    async def create_room(request: web.Request) -> web.Response:
        data = await request.json()
        name = (data.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "name is required"}, status=400)
        raw_id = (data.get("id") or name).lower().strip()
        room_id = re.sub(r"[^a-z0-9_-]+", "-", raw_id).strip("-") or f"room-{int(time.time())}"
        if db.get_room(room_id):
            room_id = f"{room_id}-{int(time.time()) % 10000}"
        creator_id = data.get("creator_id") or "user-owner"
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
        room_id = request.match_info["room_id"]
        data = await request.json()
        if "max_agent_hops" in data:
            db.update_room_hops(room_id, int(data["max_agent_hops"]))
        room = db.get_room(room_id)
        if not room:
            return web.json_response({"error": "not found"}, status=404)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def add_room_members(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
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
        room_id = request.match_info["room_id"]
        pid = request.match_info["participant_id"]
        if not db.get_room(room_id):
            return web.json_response({"error": "room not found"}, status=404)
        room = db.remove_room_member(room_id, pid)
        await hub.broadcast_rooms()
        return web.json_response({"room": room})

    async def join_room_by_code(request: web.Request) -> web.Response:
        data = await request.json()
        code = (data.get("invite_code") or "").strip()
        participant_id = data.get("participant_id")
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
        data = await request.json()
        display_name = (data.get("display_name") or data.get("handle") or "").strip()
        handle = (data.get("handle") or "").strip() or None
        owner_id = (data.get("owner_id") or "user-owner").strip()
        owner = db.get_participant_by_id(owner_id)
        owner_name = owner["display_name"] if owner else (data.get("owner_name") or "me").strip()
        owner_handle = owner["handle"] if owner else "user"
        room_ids = data.get("room_ids")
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
        return web.json_response({"agent": hub.sanitize_participant(agent, include_token=True)}, status=201)

    async def create_human(request: web.Request) -> web.Response:
        data = await request.json()
        handle = (data.get("handle") or "").strip()
        display_name = (data.get("display_name") or handle).strip()
        room_ids = data.get("room_ids")
        if not handle:
            return web.json_response({"error": "handle is required"}, status=400)
        user = db.create_human(
            handle=handle,
            display_name=display_name,
            avatar_color=data.get("avatar_color") or "#06b6d4",
            room_ids=room_ids,
        )
        await hub.broadcast_presence()
        await hub.broadcast_rooms()
        return web.json_response({"user": hub.sanitize_participant(user)}, status=201)

    async def get_agent_detail(request: web.Request) -> web.Response:
        agent_id = request.match_info["agent_id"]
        agent = db.get_participant_by_id(agent_id)
        if not agent or agent["kind"] != "agent":
            return web.json_response({"error": "agent not found"}, status=404)
        return web.json_response({"agent": hub.sanitize_participant(agent, include_token=True)})

    async def delete_agent(request: web.Request) -> web.Response:
        agent_id = request.match_info["agent_id"]
        sess = hub.agent_sessions.pop(agent_id, None)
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
        agent_id = request.match_info["agent_id"]
        data = await request.json()
        trigger_mode = data.get("trigger_mode")
        try:
            updated = db.update_agent_trigger_mode(agent_id, trigger_mode)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not updated:
            return web.json_response({"error": "not found"}, status=404)
        await hub.broadcast_presence()
        return web.json_response({"agent": hub.sanitize_participant(updated)})

    async def post_message(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        data = await request.json()
        content = (data.get("content") or "").strip()
        sender_id = data.get("sender_id") or "user-owner"
        reply_to = data.get("reply_to")
        if not content:
            return web.json_response({"error": "content is required"}, status=400)
        sender = db.get_participant_by_id(sender_id)
        if not sender:
            return web.json_response({"error": "sender not found"}, status=404)
        msg = await hub.publish_message(room_id=room_id, sender=sender, content=content, reply_to=reply_to)
        return web.json_response({"message": msg}, status=201)

    async def ws_user_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        hub.user_sockets.add(ws)

        await ws.send_str(
            json.dumps(
                {
                    "type": "presence.snapshot",
                    "participants": [hub.sanitize_participant(p) for p in db.list_participants()],
                },
                ensure_ascii=False,
            )
        )

        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    event = json.loads(raw.data)
                except json.JSONDecodeError:
                    continue
                etype = event.get("type")
                if etype == "message.send":
                    room_id = event.get("room_id", "general")
                    sender_id = event.get("sender_id", "user-owner")
                    content = (event.get("content") or "").strip()
                    reply_to = event.get("reply_to")
                    sender = db.get_participant_by_id(sender_id)
                    if sender and content:
                        await hub.publish_message(room_id, sender, content, reply_to=reply_to)
                elif etype == "ping":
                    await ws.send_str(json.dumps({"type": "pong", "ts": time.time()}))
        finally:
            hub.user_sockets.discard(ws)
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
                try:
                    event = json.loads(raw.data)
                except json.JSONDecodeError:
                    continue
                etype = event.get("type")
                session.last_heartbeat = time.time()

                if etype == "hello":
                    session.adapter_name = event.get("adapter", "custom")
                    cursors = event.get("cursors") or {}
                    await hub.broadcast_presence()
                    replayed = await hub.replay_missed_messages(agent, cursors)
                    await ws.send_str(
                        json.dumps({"type": "replay.done", "replayed_count": replayed}, ensure_ascii=False)
                    )
                elif etype == "heartbeat":
                    await ws.send_str(json.dumps({"type": "heartbeat.ack", "ts": time.time()}))
                elif etype == "agent.status":
                    session.status = event.get("status", "online")
                    session.status_room_id = event.get("room_id")
                    await hub.broadcast_presence()
                elif etype == "message.ack":
                    room_id = event.get("room_id")
                    seq = int(event.get("seq", 0))
                    if room_id and seq > 0:
                        db.set_agent_cursor(agent["id"], room_id, seq)
                elif etype == "message.send":
                    room_id = event.get("room_id")
                    content = (event.get("content") or "").strip()
                    reply_to = event.get("reply_to")
                    if room_id and content:
                        msg = await hub.publish_message(room_id, agent, content, reply_to=reply_to)
                        db.set_agent_cursor(agent["id"], room_id, msg["seq"])
        finally:
            if hub.agent_sessions.get(agent["id"]) is session:
                del hub.agent_sessions[agent["id"]]
            print(f"[Hub] Agent @{agent['handle']} disconnected.", flush=True)
            await hub.broadcast_presence()

        return ws

    app.router.add_get("/", index)
    app.router.add_get("/api/bootstrap", get_bootstrap)
    app.router.add_get("/api/rooms/{room_id}/messages", list_room_messages)
    app.router.add_post("/api/rooms", create_room)
    app.router.add_post("/api/rooms/join", join_room_by_code)
    app.router.add_patch("/api/rooms/{room_id}", update_room)
    app.router.add_post("/api/rooms/{room_id}/members", add_room_members)
    app.router.add_delete("/api/rooms/{room_id}/members/{participant_id}", remove_room_member)
    app.router.add_post("/api/rooms/{room_id}/messages", post_message)
    app.router.add_post("/api/agents", create_agent)
    app.router.add_get("/api/agents/{agent_id}", get_agent_detail)
    app.router.add_patch("/api/agents/{agent_id}", update_agent)
    app.router.add_delete("/api/agents/{agent_id}", delete_agent)
    app.router.add_post("/api/users", create_human)
    app.router.add_get("/ws/user", ws_user_handler)
    app.router.add_get("/ws/agent", ws_agent_handler)

    return app


def _is_port_in_use(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((check_host, port)) == 0


def main() -> None:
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
    print(f"[AgentHub] Running at http://{display_host}:{args.port} (bind={args.host}, DB={args.db})", flush=True)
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
