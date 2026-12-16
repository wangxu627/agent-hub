"""Agent-friendly Team Todo Kanban backend mounted under /todo in AgentHub."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from aiohttp import web

DATA_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)
PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
VALID_PRIORITIES = {"high", "medium", "low"}
DEFAULT_HUMAN_ACTORS = {"WX", "Amoe"}
BLOCKED_STATIC_NAMES = {"data.json", "data.backup.json", "data.json.tmp", "server.js", "start.bat"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        clean = value.strip()
        if clean.endswith("Z"):
            clean = clean[:-1] + "+00:00"
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _sanitize_actor(actor: Any, fallback: str = "WX") -> str:
    if not isinstance(actor, str):
        return fallback
    cleaned = re.sub(r"[\r\n\t]+", " ", actor).strip()
    if not cleaned:
        return fallback
    return cleaned[:64]


def _infer_actor_type(actor: str, explicit_type: Any = None) -> str:
    if explicit_type in ("human", "agent"):
        return str(explicit_type)
    low = actor.lower()
    if low.startswith(("agent:", "bot:", "claude", "codex", "agy", "omp", "mcode", "codebuddy", "gemini")):
        return "agent"
    if actor in DEFAULT_HUMAN_ACTORS:
        return "human"
    return "human"


def _sanitize_images(images: Any) -> List[str]:
    if not isinstance(images, list):
        return []
    out: List[str] = []
    for item in images:
        if isinstance(item, str) and DATA_IMAGE_RE.match(item):
            out.append(item)
            if len(out) >= 6:
                break
    return out


def _sanitize_tags(tags: Any, fallback_note: str = "") -> List[str]:
    out: List[str] = []
    if isinstance(tags, list):
        for t in tags:
            s = str(t or "").strip()
            if s and s not in out:
                out.append(s[:40])
    elif isinstance(tags, str) and tags.strip():
        for part in re.split(r"[,，\s]+", tags.strip()):
            if part and part not in out:
                out.append(part[:40])
    if not out and fallback_note:
        for part in re.split(r"[,，/]+", fallback_note):
            s = part.strip()
            if s and s not in out:
                out.append(s[:40])
    return out[:12]


def _sanitize_acceptance(criteria: Any) -> List[str]:
    if isinstance(criteria, list):
        return [str(x).strip() for x in criteria if str(x or "").strip()][:20]
    if isinstance(criteria, str):
        lines = [line.lstrip("-* ").strip() for line in criteria.splitlines()]
        return [x for x in lines if x][:20]
    return []


def _sanitize_artifacts(artifacts: Any) -> List[Dict[str, str]]:
    if not isinstance(artifacts, list):
        return []
    out: List[Dict[str, str]] = []
    for item in artifacts[:20]:
        if isinstance(item, str) and item.strip():
            val = item.strip()
            out.append({"type": "artifact", "label": val[:80], "value": val})
        elif isinstance(item, dict):
            val = str(item.get("value") or item.get("path") or item.get("url") or "").strip()
            label = str(item.get("label") or val).strip()
            atype = str(item.get("type") or "artifact").strip() or "artifact"
            if val or label:
                out.append({"type": atype[:24], "label": label[:120], "value": val[:500]})
    return out


def _default_agent_run() -> Dict[str, Any]:
    return {
        "status": "idle",
        "agentId": "",
        "agentName": "",
        "tool": "",
        "model": "",
        "sessionId": "",
        "workspace": "",
        "progressPct": None,
        "progressMessage": "",
        "heartbeatAt": None,
        "leaseSeconds": None,
        "leaseExpiresAt": None,
        "lastError": "",
    }


def normalize_task(raw: Dict[str, Any]) -> Dict[str, Any]:
    now = _iso_now()
    images = _sanitize_images(raw.get("images"))
    module_tag = str(raw.get("moduleTag") or raw.get("note") or "").strip()
    assignee = raw.get("assignee")
    assignee_str = str(assignee).strip() if assignee else None
    assignee_type = raw.get("assigneeType")
    if assignee_str and assignee_type not in ("human", "agent"):
        assignee_type = _infer_actor_type(assignee_str)
    elif not assignee_str:
        assignee_type = None

    raw_run = raw.get("agentRun") if isinstance(raw.get("agentRun"), dict) else {}
    agent_run = _default_agent_run()
    agent_run.update({k: raw_run.get(k, v) for k, v in agent_run.items()})

    return {
        "id": str(raw.get("id") or uuid.uuid4()),
        "title": str(raw.get("title") or "").strip() or "未命名任务",
        "description": str(raw.get("description") or "").strip(),
        "moduleTag": module_tag,
        "tags": _sanitize_tags(raw.get("tags"), fallback_note=module_tag),
        "priority": raw.get("priority") if raw.get("priority") in VALID_PRIORITIES else "medium",
        "images": images,
        "status": raw.get("status") if raw.get("status") in ("unclaimed", "claimed", "completed") else "unclaimed",
        "assignee": assignee_str,
        "assigneeType": assignee_type,
        "createdBy": _sanitize_actor(raw.get("createdBy"), "WX"),
        "createdByType": raw.get("createdByType") if raw.get("createdByType") in ("human", "agent") else "human",
        "createdAt": str(raw.get("createdAt") or now),
        "updatedAt": str(raw.get("updatedAt") or now),
        "claimedAt": raw.get("claimedAt"),
        "completedAt": raw.get("completedAt"),
        "completedBy": raw.get("completedBy"),
        "completionNote": str(raw.get("completionNote") or "").strip(),
        "agentReady": True if raw.get("agentReady") is None else bool(raw.get("agentReady")),
        "targetAgent": str(raw.get("targetAgent") or "").strip(),
        "repo": str(raw.get("repo") or "").strip(),
        "branch": str(raw.get("branch") or "").strip(),
        "acceptanceCriteria": _sanitize_acceptance(raw.get("acceptanceCriteria")),
        "artifacts": _sanitize_artifacts(raw.get("artifacts")),
        "comments": list(raw.get("comments")) if isinstance(raw.get("comments"), list) else [],
        "agentRun": agent_run,
    }


def serialize_task(task: Dict[str, Any], base_prefix: str = "/todo", include_images: bool = True) -> Dict[str, Any]:
    out = dict(task)
    imgs = task.get("images") or []
    out["imageCount"] = len(imgs)
    out["imageUrls"] = [f"{base_prefix}/api/tasks/{task['id']}/images/{idx}" for idx in range(len(imgs))]
    if not include_images:
        out["images"] = []
    return out


def make_log(
    *,
    actor: str,
    action: str,
    task: Optional[Dict[str, Any]],
    details: str = "",
    actor_type: Optional[str] = None,
) -> Dict[str, Any]:
    resolved_actor = _sanitize_actor(actor, "WX")
    return {
        "id": str(uuid.uuid4()),
        "timestamp": _iso_now(),
        "actor": resolved_actor,
        "actorType": _infer_actor_type(resolved_actor, actor_type),
        "action": action,
        "taskId": task["id"] if task else None,
        "taskTitle": task["title"] if task else "",
        "moduleTag": (task.get("moduleTag") or "") if task else "",
        "details": details or "",
    }


class TeamTodoStore:
    """Thread/async-safe JSON store with backup rotation and SSE broadcast."""

    def __init__(self, data_file: Path, seed_file: Optional[Path] = None, base_prefix: str = "/todo") -> None:
        self.data_file = Path(data_file)
        self.backup_file = self.data_file.with_name(f"{self.data_file.stem}.backup.json")
        self.seed_file = Path(seed_file) if seed_file else None
        self.base_prefix = base_prefix.rstrip("/") or ""
        self.lock = asyncio.Lock()
        self.sse_clients: Set[web.StreamResponse] = set()
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.data_file.exists():
            if self.seed_file and self.seed_file.is_file():
                try:
                    shutil.copy2(self.seed_file, self.data_file)
                    return
                except OSError:
                    pass
            initial = {"version": 1, "tasks": [], "logs": []}
            self.data_file.write_text(json.dumps(initial, ensure_ascii=False, indent=2), encoding="utf-8")

    def read_data(self) -> Dict[str, Any]:
        self._ensure_initialized()
        try:
            raw = self.data_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            tasks = [normalize_task(t) for t in (parsed.get("tasks") or []) if isinstance(t, dict)]
            logs = [l for l in (parsed.get("logs") or []) if isinstance(l, dict)]
            version = parsed.get("version") if isinstance(parsed.get("version"), int) else 1
            return {"version": version, "tasks": tasks, "logs": logs}
        except Exception:
            return {"version": 1, "tasks": [], "logs": []}

    def write_data(self, data: Dict[str, Any]) -> None:
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        if self.data_file.exists():
            try:
                shutil.copy2(self.data_file, self.backup_file)
            except OSError:
                pass
        tmp = self.data_file.with_suffix(".tmp")
        text = json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(text, encoding="utf-8")
        try:
            os.replace(tmp, self.data_file)
        except OSError:
            self.data_file.write_text(text, encoding="utf-8")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def serialize_state(self, data: Dict[str, Any], include_images: bool = True) -> Dict[str, Any]:
        return {
            "version": data.get("version", 1),
            "tasks": [
                serialize_task(t, base_prefix=self.base_prefix, include_images=include_images)
                for t in data.get("tasks", [])
            ],
            "logs": data.get("logs", []),
        }

    def release_expired_leases_in_data(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        now = _utc_now()
        released: List[Dict[str, Any]] = []
        for task in data.get("tasks", []):
            if task.get("status") != "claimed":
                continue
            run = task.get("agentRun") or {}
            exp = _parse_iso(run.get("leaseExpiresAt"))
            if exp and now > exp:
                prev = task.get("assignee") or run.get("agentName") or "Agent"
                task["status"] = "unclaimed"
                task["assignee"] = None
                task["assigneeType"] = None
                task["claimedAt"] = None
                task["updatedAt"] = _iso_now()
                run["status"] = "idle"
                run["leaseExpiresAt"] = None
                run["lastError"] = "lease expired"
                task["agentRun"] = run
                data["logs"].insert(
                    0,
                    make_log(
                        actor="system",
                        actor_type="agent",
                        action="release",
                        task=task,
                        details=f"Agent {prev} 租约到期，任务已自动退回总任务池",
                    ),
                )
                released.append(task)
        if released:
            data["version"] = int(data.get("version", 1)) + 1
        return released

    async def broadcast(
        self,
        data: Dict[str, Any],
        event_name: Optional[str] = None,
        task: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self.sse_clients:
            return
        sync_payload = f"event: sync\ndata: {json.dumps(self.serialize_state(data, include_images=True), ensure_ascii=False)}\n\n"
        agent_payload = ""
        if event_name:
            light_event = {
                "event": event_name,
                "version": data.get("version", 1),
                "timestamp": _iso_now(),
                "task": serialize_task(task, base_prefix=self.base_prefix, include_images=False) if task else None,
            }
            agent_payload = f"event: task.event\ndata: {json.dumps(light_event, ensure_ascii=False)}\n\n"

        dead: List[web.StreamResponse] = []
        for resp in list(self.sse_clients):
            try:
                await resp.write(sync_payload.encode("utf-8"))
                if agent_payload:
                    await resp.write(agent_payload.encode("utf-8"))
            except Exception:
                dead.append(resp)
        for resp in dead:
            self.sse_clients.discard(resp)


def _task_matches_agent_filter(
    task: Dict[str, Any],
    *,
    agent_name: Optional[str] = None,
    tag_filter: Optional[str] = None,
) -> bool:
    if task.get("status") != "unclaimed":
        return False
    if not task.get("agentReady", True):
        return False
    target = (task.get("targetAgent") or "").strip().lower()
    if target:
        if not agent_name:
            return False
        norm_agent = agent_name.strip().lower().lstrip("@")
        norm_target = target.lstrip("@")
        if norm_target not in ("any", "all", "*") and norm_target != norm_agent:
            return False
    if tag_filter:
        wanted = {x.strip().lower() for x in tag_filter.split(",") if x.strip()}
        task_tags = {t.lower() for t in (task.get("tags") or [])}
        if task.get("moduleTag"):
            task_tags.add(str(task["moduleTag"]).strip().lower())
        if wanted and not (wanted & task_tags):
            return False
    return True


def _sort_unclaimed_for_agent(tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        tasks,
        key=lambda t: (
            PRIORITY_RANK.get(t.get("priority", "medium"), 1),
            t.get("createdAt") or "",
        ),
    )


def build_agent_manifest(base_url: str, base_prefix: str = "/todo") -> Dict[str, Any]:
    api_base = f"{base_url.rstrip('/')}{base_prefix}/api"
    return {
        "name": "agenthub-team-todo",
        "version": "1.1.0",
        "description": "WX & Amoe 双人协作 Todo 看板（AgentHub 内置任务池，支持原子认领、租约保活、进度上报、截图读取与 CLI 接单）",
        "apiBase": api_base,
        "uiUrl": f"{base_url.rstrip('/')}{base_prefix}/",
        "guideUrl": f"{api_base}/agent/guide",
        "cliModule": "server.todo_cli",
        "workflow": [
            "1. 查询待认领任务：GET /api/agent/next 或 POST /api/agent/claim-next（推荐，原子防冲突）",
            "2. 若任务包含截图（imageCount > 0），通过 imageUrls 获取 PNG/WebP 原图：GET /api/tasks/{id}/images/{index}",
            "3. 执行中持续上报进度与续租：POST /api/tasks/{id}/progress",
            "4. 需要人类补充信息时发表提问评论：POST /api/tasks/{id}/comment (needsInput=true)",
            "5. 完成后标注完成并附带产物清单：POST /api/tasks/{id}/complete",
            "6. 若遇阻无法继续，释放回总任务池：POST /api/tasks/{id}/release",
        ],
        "endpoints": {
            "health": f"GET {api_base}/health",
            "manifest": f"GET {api_base}/agent/manifest",
            "guideMarkdown": f"GET {api_base}/agent/guide",
            "listTasks": f"GET {api_base}/tasks?status=unclaimed&include_images=0",
            "getTask": f"GET {api_base}/tasks/{{id}}?include_images=0",
            "getTaskImage": f"GET {api_base}/tasks/{{id}}/images/{{index}}",
            "peekNextTask": f"GET {api_base}/agent/next?agent=claude",
            "claimNextTask": f"POST {api_base}/agent/claim-next",
            "claimTask": f"POST {api_base}/tasks/{{id}}/claim",
            "reportProgress": f"POST {api_base}/tasks/{{id}}/progress",
            "addComment": f"POST {api_base}/tasks/{{id}}/comment",
            "completeTask": f"POST {api_base}/tasks/{{id}}/complete",
            "releaseTask": f"POST {api_base}/tasks/{{id}}/release",
            "createTask": f"POST {api_base}/tasks",
            "eventsSSE": f"GET {api_base}/events",
        },
        "cliExamples": [
            "uv run python -m server.todo_cli list --status unclaimed",
            "uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800",
            "uv run python -m server.todo_cli show <TASK_ID> --save-images data/todo_images",
            "uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 60 --message '已完成接口改造，运行单测中'",
            "uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder --note '已修复并验证通过' --artifact 'server/app.py'",
            "uv run python -m server.todo_cli release <TASK_ID> --agent claude-coder --reason '需要人类确认数据库迁移策略'",
        ],
    }


def build_agent_guide_markdown(base_url: str = "http://127.0.0.1:8765", base_prefix: str = "/todo") -> str:
    api_base = f"{base_url.rstrip('/')}{base_prefix}/api"
    return f"""# Team Todo — Agent 接单与协作指南

你是接入 AgentHub Team Todo 看板的 AI Agent。本看板采用**认领锁定机制**防止多个人类或多个 Agent 重复修改同一任务。

## 1. 快速接入信息
- 看板页面：`{base_url.rstrip('/')}{base_prefix}/`
- 机器可读清单：`{api_base}/agent/manifest`
- 任务 API 基址：`{api_base}`
- 推荐 CLI 工具：`uv run python -m server.todo_cli`

## 2. 标准接单工作流（推荐直接用 CLI 或 HTTP API）

### 第 1 步：查看并原子认领下一条待办任务
使用 CLI：
```bash
uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --save-images data/todo_images
```
或 HTTP API：
```bash
curl -s -X POST "{api_base}/agent/claim-next" \\
  -H "Content-Type: application/json" \\
  -d '{{"agent": "claude-coder", "tool": "claude", "leaseSeconds": 1800}}'
```
> 注意：默认列表与 `/agent/next` 会省略 base64 图片以节省上下文 Token；若 `imageCount > 0`，请查看 `imageUrls`（`/api/tasks/{{id}}/images/{{idx}}`）或使用 `--save-images` 导出图片文件后再读取。

### 第 2 步：执行过程中上报进度与续租
```bash
uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 50 --message "正在修改后端并补充测试"
```

### 第 3 步：遇到需求不明确时向人类提问
```bash
uv run python -m server.todo_cli comment <TASK_ID> --actor claude-coder --agent --needs-input --body "请确认报错页面是否需要兼容旧版导出格式？"
```

### 第 4 步：完成任务并附上修改说明与产物
```bash
uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder \\
  --note "已修复问题并通过 pytest 验证" \\
  --artifact "server/team_todo.py"
```

### 第 5 步：若被阻塞或无法完成，退回总任务池
```bash
uv run python -m server.todo_cli release <TASK_ID> --agent claude-coder --reason "缺少测试环境凭证"
```
"""


def register_team_todo_routes(
    app: web.Application,
    *,
    todo_dir: Path,
    data_file: Path,
    base_prefix: str = "/todo",
    hub: Any = None,
) -> TeamTodoStore:
    """Mount Team Todo UI + REST/SSE + Agent-friendly endpoints onto an aiohttp Application."""
    todo_root = Path(todo_dir).resolve()
    seed_file = todo_root / "data.json"
    prefix = "/" + base_prefix.strip("/") if base_prefix.strip("/") else ""
    store = TeamTodoStore(data_file=data_file, seed_file=seed_file if seed_file.is_file() else None, base_prefix=prefix)
    app["team_todo_store"] = store

    def _check_api_token(request: web.Request) -> Optional[web.Response]:
        required_token = (os.environ.get("TEAM_TODO_API_TOKEN") or "").strip()
        if not required_token:
            return None
        auth = request.headers.get("Authorization", "")
        bearer = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        header_tok = request.headers.get("X-Todo-Token", "").strip()
        query_tok = request.query.get("token", "").strip()
        if required_token in (bearer, header_tok, query_tok):
            return None
        return web.json_response({"error": "Invalid or missing Team Todo API token"}, status=401)

    async def _parse_body(request: web.Request) -> Dict[str, Any]:
        raw = await request.read()
        if len(raw) > 15 * 1024 * 1024:
            raise web.HTTPBadRequest(text=json.dumps({"error": "内容或图片体积过大（上限 15MB）"}), content_type="application/json")
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed
        except Exception as exc:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"Invalid JSON: {exc}"}), content_type="application/json")

    def _base_url(request: web.Request) -> str:
        return f"{request.scheme}://{request.host}"

    async def _maybe_notify_hub(room_id: Optional[str], text: str) -> None:
        if not hub or not room_id:
            return
        try:
            sender = hub.db.get_participant_by_id("user-owner")
            if sender:
                await hub.publish_message(room_id=room_id, sender=sender, content=text)
        except Exception:
            pass

    async def redirect_root(_: web.Request) -> web.Response:
        raise web.HTTPFound(f"{prefix}/")

    async def serve_index(_: web.Request) -> web.Response:
        target = todo_root / "index.html"
        if not target.is_file():
            return web.Response(status=404, text="team-todo/index.html not found")
        return web.Response(body=target.read_bytes(), content_type="text/html", charset="utf-8", headers={"Cache-Control": "no-store"})

    async def serve_skill_md(request: web.Request) -> web.Response:
        skill_file = todo_root / "SKILL.md"
        if skill_file.is_file():
            text = skill_file.read_text(encoding="utf-8")
        else:
            text = build_agent_guide_markdown(_base_url(request), prefix)
        return web.Response(text=text, content_type="text/markdown", charset="utf-8", headers={"Cache-Control": "no-store"})

    async def serve_static(request: web.Request) -> web.Response:
        rel = request.match_info["filename"]
        norm = rel.replace("\\", "/").lstrip("/")
        if not norm or ".." in norm.split("/") or norm in BLOCKED_STATIC_NAMES:
            return web.Response(status=403, text="Forbidden")
        full = (todo_root / norm).resolve()
        if not str(full).startswith(str(todo_root)) or not full.is_file():
            return web.Response(status=404, text="Not Found")
        ext = full.suffix.lower()
        mime_map = {
            ".html": "text/html",
            ".css": "text/css",
            ".js": "application/javascript",
            ".json": "application/json",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".md": "text/markdown",
            ".txt": "text/plain",
        }
        return web.Response(
            body=full.read_bytes(),
            content_type=mime_map.get(ext, "application/octet-stream"),
            charset="utf-8" if ext in (".html", ".css", ".js", ".json", ".md", ".txt") else None,
            headers={"Cache-Control": "no-store"},
        )

    async def health_handler(_: web.Request) -> web.Response:
        data = store.read_data()
        tasks = data["tasks"]
        return web.json_response(
            {
                "ok": True,
                "version": data["version"],
                "counts": {
                    "total": len(tasks),
                    "unclaimed": sum(1 for t in tasks if t["status"] == "unclaimed"),
                    "claimed": sum(1 for t in tasks if t["status"] == "claimed"),
                    "completed": sum(1 for t in tasks if t["status"] == "completed"),
                    "agentReadyUnclaimed": sum(
                        1 for t in tasks if t["status"] == "unclaimed" and t.get("agentReady", True)
                    ),
                },
            }
        )

    async def sse_events_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)
        data = store.read_data()
        initial = f"event: sync\ndata: {json.dumps(store.serialize_state(data, include_images=True), ensure_ascii=False)}\n\n"
        await resp.write(initial.encode("utf-8"))
        store.sse_clients.add(resp)
        try:
            while True:
                await asyncio.sleep(25)
                await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            store.sse_clients.discard(resp)
        return resp

    async def get_state_handler(request: web.Request) -> web.Response:
        include_images = request.query.get("include_images", "1") not in ("0", "false", "no")
        data = store.read_data()
        return web.json_response(store.serialize_state(data, include_images=include_images))

    async def list_tasks_handler(request: web.Request) -> web.Response:
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        status = (request.query.get("status") or "").strip()
        assignee = (request.query.get("assignee") or "").strip()
        priority = (request.query.get("priority") or "").strip()
        tag = (request.query.get("tag") or "").strip().lower()
        q = (request.query.get("q") or "").strip().lower()
        agent_ready_param = request.query.get("agentReady")
        target_agent = (request.query.get("targetAgent") or "").strip().lower()

        data = store.read_data()
        tasks = data["tasks"]
        filtered: List[Dict[str, Any]] = []
        for t in tasks:
            if status and t.get("status") != status:
                continue
            if assignee and (t.get("assignee") or "").lower() != assignee.lower():
                continue
            if priority and t.get("priority") != priority:
                continue
            if agent_ready_param is not None:
                want_ready = agent_ready_param.lower() in ("1", "true", "yes")
                if bool(t.get("agentReady", True)) != want_ready:
                    continue
            if target_agent:
                ta = (t.get("targetAgent") or "").lower()
                if ta and ta not in ("any", "all", "*", target_agent):
                    continue
            if tag:
                tags_set = {x.lower() for x in (t.get("tags") or [])}
                if t.get("moduleTag"):
                    tags_set.add(str(t["moduleTag"]).lower())
                if tag not in tags_set:
                    continue
            if q:
                hay = " ".join(
                    [
                        t.get("title", ""),
                        t.get("description", ""),
                        t.get("moduleTag", ""),
                        t.get("assignee") or "",
                        t.get("completionNote", ""),
                        " ".join(t.get("tags") or []),
                    ]
                ).lower()
                if q not in hay:
                    continue
            filtered.append(serialize_task(t, base_prefix=prefix, include_images=include_images))

        return web.json_response({"version": data["version"], "count": len(filtered), "tasks": filtered})

    async def get_task_handler(request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        task_logs = [l for l in data["logs"] if l.get("taskId") == task_id]
        return web.json_response(
            {
                "version": data["version"],
                "task": serialize_task(task, base_prefix=prefix, include_images=include_images),
                "logs": task_logs,
            }
        )

    async def get_task_image_handler(request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        try:
            idx = int(request.match_info["index"])
        except ValueError:
            return web.json_response({"error": "Invalid image index"}, status=400)
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        imgs = task.get("images") or []
        if idx < 0 or idx >= len(imgs):
            return web.json_response({"error": "图片不存在"}, status=404)
        m = DATA_IMAGE_RE.match(imgs[idx])
        if not m:
            return web.json_response({"error": "图片格式无效"}, status=422)
        mime, b64_data = m.group(1), m.group(2)
        try:
            raw = base64.b64decode(b64_data)
        except Exception:
            return web.json_response({"error": "图片解码失败"}, status=422)
        return web.Response(body=raw, content_type=mime, headers={"Cache-Control": "public, max-age=300"})

    async def create_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        body = await _parse_body(request)
        raw_title = str(body.get("title") or "").strip()
        raw_desc = str(body.get("description") or "").strip()
        raw_note = str(body.get("note") or body.get("moduleTag") or "").strip()
        images = _sanitize_images(body.get("images"))

        title = raw_title
        if not title:
            if raw_note:
                title = raw_note
            elif images:
                title = f"截图待办 ({len(images)}张)"
            else:
                return web.json_response({"error": "请输入文字、备注或粘贴一张图片"}, status=400)

        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))
        now = _iso_now()
        task = normalize_task(
            {
                "id": str(uuid.uuid4()),
                "title": title,
                "description": raw_desc,
                "moduleTag": raw_note,
                "tags": body.get("tags"),
                "priority": body.get("priority") if body.get("priority") in VALID_PRIORITIES else "medium",
                "images": images,
                "status": "unclaimed",
                "assignee": None,
                "assigneeType": None,
                "createdBy": actor,
                "createdByType": actor_type,
                "createdAt": now,
                "updatedAt": now,
                "agentReady": True if body.get("agentReady") is None else bool(body.get("agentReady")),
                "targetAgent": str(body.get("targetAgent") or "").strip(),
                "repo": str(body.get("repo") or "").strip(),
                "branch": str(body.get("branch") or "").strip(),
                "acceptanceCriteria": body.get("acceptanceCriteria"),
            }
        )

        async with store.lock:
            data = store.read_data()
            data["tasks"].insert(0, task)
            note_part = f" [备注: {task['moduleTag']}]" if task["moduleTag"] else ""
            img_part = f" [附 {len(images)} 张图片]" if images else ""
            target_part = f" [指定 Agent: {task['targetAgent']}]" if task["targetAgent"] else ""
            data["logs"].insert(
                0,
                make_log(
                    actor=actor,
                    actor_type=actor_type,
                    action="add",
                    task=task,
                    details=f"新建任务{note_part}{img_part}{target_part}",
                ),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.created", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data, include_images=True),
            },
            status=201,
        )

    async def _perform_claim(
        data: Dict[str, Any],
        task: Dict[str, Any],
        *,
        assignee: str,
        assignee_type: str,
        actor: str,
        actor_type: str,
        lease_seconds: Optional[int] = None,
        agent_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        now_dt = _utc_now()
        now = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        task["status"] = "claimed"
        task["assignee"] = assignee
        task["assigneeType"] = assignee_type
        task["claimedAt"] = now
        task["updatedAt"] = now

        if assignee_type == "agent":
            meta = agent_meta or {}
            lease = int(lease_seconds) if lease_seconds and int(lease_seconds) > 0 else 1800
            exp = (now_dt + timedelta(seconds=lease)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            task["agentRun"] = {
                "status": "claimed",
                "agentId": str(meta.get("agentId") or assignee),
                "agentName": str(meta.get("agentName") or assignee),
                "tool": str(meta.get("tool") or ""),
                "model": str(meta.get("model") or ""),
                "sessionId": str(meta.get("sessionId") or ""),
                "workspace": str(meta.get("workspace") or ""),
                "progressPct": 0,
                "progressMessage": str(meta.get("message") or "已认领，准备开始执行"),
                "heartbeatAt": now,
                "leaseSeconds": lease,
                "leaseExpiresAt": exp,
                "lastError": "",
            }
        else:
            task["agentRun"] = _default_agent_run()

        prefix_tag = "🤖 " if assignee_type == "agent" else ""
        details = (
            f"{prefix_tag}{assignee} 认领了该任务"
            if actor == assignee
            else f"{actor} 将任务分配给 {prefix_tag}{assignee}"
        )
        data["logs"].insert(0, make_log(actor=actor, actor_type=actor_type, action="claim", task=task, details=details))
        data["version"] = int(data.get("version", 1)) + 1

    async def claim_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        raw_assignee = body.get("assignee") or body.get("agent")
        assignee = _sanitize_actor(raw_assignee, "")
        if not assignee:
            return web.json_response({"error": "请提供认领人 assignee（如 WX、Amoe 或 Agent 名称）"}, status=400)
        assignee_type = _infer_actor_type(assignee, body.get("assigneeType") or body.get("actorType"))
        actor = _sanitize_actor(body.get("actor"), assignee)
        actor_type = _infer_actor_type(actor, body.get("actorType") or assignee_type)
        expected_version = body.get("expectedVersion")

        async with store.lock:
            data = store.read_data()
            store.release_expired_leases_in_data(data)
            if expected_version is not None and int(expected_version) != int(data.get("version", 1)):
                return web.json_response(
                    {"error": "状态版本已更新，请刷新后重试", "state": store.serialize_state(data)},
                    status=409,
                )
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在或已被删除"}, status=404)
            if task["status"] == "claimed":
                return web.json_response(
                    {
                        "error": f"认领冲突：该任务已被 {task['assignee']} 认领处理中，避免重复修改！",
                        "state": store.serialize_state(data),
                    },
                    status=409,
                )
            if task["status"] == "completed":
                return web.json_response(
                    {
                        "error": f"该任务已由 {task.get('completedBy') or task.get('assignee')} 标注完成，如需修改请先重新打开。",
                        "state": store.serialize_state(data),
                    },
                    status=409,
                )
            await _perform_claim(
                data,
                task,
                assignee=assignee,
                assignee_type=assignee_type,
                actor=actor,
                actor_type=actor_type,
                lease_seconds=body.get("leaseSeconds"),
                agent_meta=body.get("agentMeta") if isinstance(body.get("agentMeta"), dict) else body,
            )
            store.write_data(data)

        await store.broadcast(data, event_name="task.claimed", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def progress_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("agent"), "")
        message = str(body.get("message") or body.get("stage") or "").strip()
        pct = body.get("progressPct")
        run_status = body.get("status")
        extend_lease = body.get("extendLeaseSeconds") or body.get("leaseSeconds")
        partial_artifacts = _sanitize_artifacts(body.get("artifacts"))

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "claimed":
                return web.json_response({"error": "只能为处理中的任务上报进度"}, status=409)

            who = actor or task.get("assignee") or "agent"
            now_dt = _utc_now()
            now = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            run = task.get("agentRun") or _default_agent_run()
            run["agentName"] = run.get("agentName") or who
            run["agentId"] = run.get("agentId") or who
            run["heartbeatAt"] = now
            run["status"] = run_status if run_status in ("claimed", "running", "blocked", "failed") else "running"
            if pct is not None:
                try:
                    run["progressPct"] = max(0, min(100, int(pct)))
                except (TypeError, ValueError):
                    pass
            prev_msg = run.get("progressMessage") or ""
            if message:
                run["progressMessage"] = message
            if body.get("error"):
                run["lastError"] = str(body.get("error"))[:400]
            lease = int(extend_lease) if extend_lease else (run.get("leaseSeconds") or 1800)
            run["leaseSeconds"] = lease
            run["leaseExpiresAt"] = (now_dt + timedelta(seconds=lease)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            task["agentRun"] = run

            if partial_artifacts:
                existing_vals = {a.get("value") for a in task.get("artifacts", [])}
                for art in partial_artifacts:
                    if art.get("value") not in existing_vals:
                        task["artifacts"].append(art)

            task["updatedAt"] = now
            if message and message != prev_msg:
                pct_label = f" ({run['progressPct']}%)" if run.get("progressPct") is not None else ""
                data["logs"].insert(
                    0,
                    make_log(
                        actor=who,
                        actor_type="agent",
                        action="progress",
                        task=task,
                        details=f"执行进度{pct_label}：{message}",
                    ),
                )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.progress", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def comment_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        comment_body = str(body.get("body") or body.get("comment") or body.get("message") or "").strip()
        if not comment_body:
            return web.json_response({"error": "评论内容不能为空"}, status=400)
        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))
        needs_input = bool(body.get("needsInput", False))

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            now = _iso_now()
            comment = {
                "id": str(uuid.uuid4()),
                "timestamp": now,
                "actor": actor,
                "actorType": actor_type,
                "body": comment_body,
                "needsInput": needs_input,
            }
            task.setdefault("comments", []).append(comment)
            if needs_input and task.get("status") == "claimed":
                run = task.get("agentRun") or _default_agent_run()
                run["status"] = "blocked"
                run["progressMessage"] = f"等待确认：{comment_body[:80]}"
                task["agentRun"] = run
            task["updatedAt"] = now
            tag = " [需人工确认]" if needs_input else ""
            data["logs"].insert(
                0,
                make_log(
                    actor=actor,
                    actor_type=actor_type,
                    action="comment",
                    task=task,
                    details=f"补充评论{tag}：{comment_body}",
                ),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.commented", task=task)
        await _maybe_notify_hub(
            body.get("notifyRoomId"),
            f"[Team Todo] **{actor}** 在任务「{task['title']}」留言{tag}：{comment_body}",
        )
        return web.json_response(
            {
                "comment": comment,
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def complete_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor_raw = body.get("actor") or body.get("agent")
        note = str(body.get("note") or body.get("summary") or "").strip()
        artifacts = _sanitize_artifacts(body.get("artifacts"))
        verification = str(body.get("verification") or "").strip()

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在或已被删除"}, status=404)
            if task["status"] == "completed":
                return web.json_response({"error": "该任务已经标注完成", "state": store.serialize_state(data)}, status=409)

            who = _sanitize_actor(actor_raw, task.get("assignee") or "WX")
            who_type = _infer_actor_type(who, body.get("actorType") or task.get("assigneeType"))
            now = _iso_now()
            task["status"] = "completed"
            if not task.get("assignee"):
                task["assignee"] = who
                task["assigneeType"] = who_type
                task["claimedAt"] = now
            task["completedAt"] = now
            task["completedBy"] = who
            combined_note = note
            if verification:
                combined_note = f"{note}\n验证：{verification}".strip() if note else f"验证：{verification}"
            task["completionNote"] = combined_note
            if artifacts:
                existing_vals = {a.get("value") for a in task.get("artifacts", [])}
                for art in artifacts:
                    if art.get("value") not in existing_vals:
                        task.setdefault("artifacts", []).append(art)
            if task.get("assigneeType") == "agent" or who_type == "agent":
                run = task.get("agentRun") or _default_agent_run()
                run["status"] = "completed"
                run["progressPct"] = 100
                run["heartbeatAt"] = now
                run["leaseExpiresAt"] = None
                if note:
                    run["progressMessage"] = note[:200]
                task["agentRun"] = run
            task["updatedAt"] = now

            art_part = f" · 产物 {len(artifacts)} 项" if artifacts else ""
            details = f"标注完成 · 修改说明：{combined_note}{art_part}" if combined_note else f"标注完成{art_part}"
            data["logs"].insert(0, make_log(actor=who, actor_type=who_type, action="complete", task=task, details=details))
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.completed", task=task)
        await _maybe_notify_hub(
            body.get("notifyRoomId"),
            f"[Team Todo] **{who}** 已完成任务「{task['title']}」{f'：{combined_note}' if combined_note else ''}",
        )
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def release_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("agent"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))
        reason = str(body.get("reason") or body.get("error") or "").strip()

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "claimed":
                return web.json_response(
                    {"error": "只能将处理中的任务退回总表", "state": store.serialize_state(data)},
                    status=409,
                )
            prev_assignee = task.get("assignee")
            task["status"] = "unclaimed"
            task["assignee"] = None
            task["assigneeType"] = None
            task["claimedAt"] = None
            task["updatedAt"] = _iso_now()
            run = task.get("agentRun") or _default_agent_run()
            run["status"] = "idle"
            run["leaseExpiresAt"] = None
            if reason:
                run["lastError"] = reason[:400]
            task["agentRun"] = run

            details = f"从 {prev_assignee} 退回总任务池 · 原因：{reason}" if reason else f"从 {prev_assignee} 退回总任务池"
            data["logs"].insert(0, make_log(actor=actor, actor_type=actor_type, action="release", task=task, details=details))
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.released", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def transfer_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))
        target = _sanitize_actor(body.get("target"), "")
        target_type = _infer_actor_type(target, body.get("targetType"))
        note = str(body.get("note") or "").strip()
        if not target:
            return web.json_response({"error": "目标认领人无效"}, status=400)

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "claimed":
                return web.json_response(
                    {"error": "只能转交进行中的任务", "state": store.serialize_state(data)},
                    status=409,
                )
            if task.get("assignee") == target:
                return web.json_response(
                    {"error": f"任务当前已在 {target} 名下", "state": store.serialize_state(data)},
                    status=409,
                )
            prev = task.get("assignee")
            now = _iso_now()
            task["assignee"] = target
            task["assigneeType"] = target_type
            task["claimedAt"] = now
            task["updatedAt"] = now
            if target_type == "agent":
                task["agentRun"] = {
                    **_default_agent_run(),
                    "status": "claimed",
                    "agentId": target,
                    "agentName": target,
                    "progressMessage": f"由 {prev} 转交给 {target}",
                    "heartbeatAt": now,
                }
            else:
                task["agentRun"] = _default_agent_run()

            details = f"从 {prev} 转交给 {target} · 备注：{note}" if note else f"从 {prev} 转交给 {target}"
            data["logs"].insert(0, make_log(actor=actor, actor_type=actor_type, action="transfer", task=task, details=details))
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.transferred", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def reopen_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))
        to_pool = bool(body.get("toPool", False))
        reason = str(body.get("reason") or "").strip()

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "completed":
                return web.json_response(
                    {"error": "只能重新打开已完成的任务", "state": store.serialize_state(data)},
                    status=409,
                )
            now = _iso_now()
            if to_pool or not task.get("assignee"):
                task["status"] = "unclaimed"
                task["assignee"] = None
                task["assigneeType"] = None
                task["claimedAt"] = None
                task["agentRun"] = _default_agent_run()
            else:
                task["status"] = "claimed"
            task["completedAt"] = None
            task["completedBy"] = None
            task["updatedAt"] = now

            target_desc = "放回总任务池" if task["status"] == "unclaimed" else f"恢复至 {task['assignee']} 进行中"
            details = f"重新打开任务（{target_desc}）· 原因：{reason}" if reason else f"重新打开任务（{target_desc}）"
            data["logs"].insert(0, make_log(actor=actor, actor_type=actor_type, action="reopen", task=task, details=details))
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.reopened", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def patch_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)

            changes: List[str] = []
            if "title" in body:
                next_title = str(body["title"] or "").strip()
                if not next_title:
                    return web.json_response({"error": "任务标题不能为空"}, status=400)
                if next_title != task["title"]:
                    changes.append(f"标题「{task['title']}」→「{next_title}」")
                    task["title"] = next_title
            if "description" in body:
                next_desc = str(body["description"] or "").strip()
                if next_desc != task["description"]:
                    changes.append("更新了任务描述")
                    task["description"] = next_desc
            if "moduleTag" in body:
                next_tag = str(body["moduleTag"] or "").strip()
                if next_tag != task["moduleTag"]:
                    changes.append(f"模块「{task['moduleTag'] or '无'}」→「{next_tag or '无'}」")
                    task["moduleTag"] = next_tag
            if "tags" in body:
                next_tags = _sanitize_tags(body["tags"])
                if next_tags != task.get("tags"):
                    changes.append("更新了结构化标签")
                    task["tags"] = next_tags
            if body.get("priority") in VALID_PRIORITIES and body["priority"] != task["priority"]:
                pmap = {"high": "高", "medium": "中", "low": "低"}
                changes.append(f"优先级「{pmap[task['priority']]}」→「{pmap[body['priority']]}」")
                task["priority"] = body["priority"]
            if "completionNote" in body:
                next_note = str(body["completionNote"] or "").strip()
                if next_note != task["completionNote"]:
                    changes.append(f"修改说明更新为：{next_note or '无'}")
                    task["completionNote"] = next_note
            if "agentReady" in body:
                next_ready = bool(body["agentReady"])
                if next_ready != task.get("agentReady", True):
                    changes.append("允许 Agent 接单" if next_ready else "暂停 Agent 接单")
                    task["agentReady"] = next_ready
            if "targetAgent" in body:
                next_target = str(body["targetAgent"] or "").strip()
                if next_target != task.get("targetAgent", ""):
                    changes.append(f"指定 Agent「{next_target or '任意'}」")
                    task["targetAgent"] = next_target
            if "repo" in body:
                next_repo = str(body["repo"] or "").strip()
                if next_repo != task.get("repo", ""):
                    changes.append("更新了关联仓库")
                    task["repo"] = next_repo
            if "branch" in body:
                next_branch = str(body["branch"] or "").strip()
                if next_branch != task.get("branch", ""):
                    changes.append("更新了目标分支")
                    task["branch"] = next_branch
            if "acceptanceCriteria" in body:
                next_ac = _sanitize_acceptance(body["acceptanceCriteria"])
                if next_ac != task.get("acceptanceCriteria", []):
                    changes.append("更新了验收标准")
                    task["acceptanceCriteria"] = next_ac
            if "images" in body:
                next_imgs = _sanitize_images(body["images"])
                prev_cnt = len(task.get("images") or [])
                if next_imgs != (task.get("images") or []):
                    changes.append(f"更新了附件图片（{prev_cnt} → {len(next_imgs)} 张）")
                    task["images"] = next_imgs

            edit_note = str(body.get("editNote") or "").strip()
            if edit_note:
                changes.append(f"修改记录：{edit_note}")

            if not changes:
                return web.json_response(
                    {
                        "task": serialize_task(task, base_prefix=prefix, include_images=True),
                        "state": store.serialize_state(data),
                    }
                )

            task["updatedAt"] = _iso_now()
            data["logs"].insert(
                0,
                make_log(actor=actor, actor_type=actor_type, action="edit", task=task, details="；".join(changes)),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.updated", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": store.serialize_state(data),
            }
        )

    async def delete_task_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor") or body.get("author"), "WX")
        actor_type = _infer_actor_type(actor, body.get("actorType"))

        async with store.lock:
            data = store.read_data()
            idx = next((i for i, t in enumerate(data["tasks"]) if t["id"] == task_id), -1)
            if idx == -1:
                return web.json_response({"error": "任务不存在"}, status=404)
            removed = data["tasks"].pop(idx)
            status_desc = (
                "待认领"
                if removed["status"] == "unclaimed"
                else (f"{removed['assignee']} 处理中" if removed["status"] == "claimed" else "已完成")
            )
            data["logs"].insert(
                0,
                make_log(
                    actor=actor,
                    actor_type=actor_type,
                    action="delete",
                    task=removed,
                    details=f"删除任务（原状态：{status_desc}）",
                ),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.deleted", task=removed)
        return web.json_response({"state": store.serialize_state(data)})

    async def import_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        body = await _parse_body(request)
        actor = _sanitize_actor(body.get("actor"), "WX")
        incoming = body.get("data") if isinstance(body.get("data"), dict) else body
        if not isinstance(incoming.get("tasks"), list) or not isinstance(incoming.get("logs"), list):
            return web.json_response({"error": "导入文件格式不正确（需要包含 tasks 和 logs）"}, status=400)

        async with store.lock:
            current = store.read_data()
            imported_tasks = [normalize_task(t) for t in incoming["tasks"] if isinstance(t, dict)]
            imported_logs = [l for l in incoming["logs"] if isinstance(l, dict)]
            next_data = {
                "version": int(current.get("version", 1)) + 1,
                "tasks": imported_tasks,
                "logs": [
                    make_log(
                        actor=actor,
                        action="import",
                        task=None,
                        details=f"导入备份数据（{len(imported_tasks)} 条任务，{len(imported_logs)} 条历史记录）",
                    ),
                    *imported_logs,
                ],
            }
            store.write_data(next_data)

        await store.broadcast(next_data)
        return web.json_response({"state": store.serialize_state(next_data)})

    # ---- Agent-friendly Endpoints ----

    async def agent_manifest_handler(request: web.Request) -> web.Response:
        return web.json_response(build_agent_manifest(_base_url(request), prefix))

    async def agent_guide_handler(request: web.Request) -> web.Response:
        return web.Response(
            text=build_agent_guide_markdown(_base_url(request), prefix),
            content_type="text/markdown",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def agent_next_handler(request: web.Request) -> web.Response:
        agent_name = request.query.get("agent")
        tag_filter = request.query.get("tag")
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        async with store.lock:
            data = store.read_data()
            released = store.release_expired_leases_in_data(data)
            if released:
                store.write_data(data)
        if released:
            await store.broadcast(data)

        candidates = [
            t
            for t in data["tasks"]
            if _task_matches_agent_filter(t, agent_name=agent_name, tag_filter=tag_filter)
        ]
        sorted_candidates = _sort_unclaimed_for_agent(candidates)
        if not sorted_candidates:
            return web.json_response({"available": False, "version": data["version"], "task": None})
        return web.json_response(
            {
                "available": True,
                "version": data["version"],
                "remainingCount": len(sorted_candidates),
                "task": serialize_task(sorted_candidates[0], base_prefix=prefix, include_images=include_images),
            }
        )

    async def agent_claim_next_handler(request: web.Request) -> web.Response:
        auth_err = _check_api_token(request)
        if auth_err:
            return auth_err
        body = await _parse_body(request)
        agent_name = _sanitize_actor(body.get("agent") or body.get("assignee") or body.get("actor"), "")
        if not agent_name:
            return web.json_response({"error": "请提供 agent 名称（例如 claude-coder）"}, status=400)
        tag_filter = body.get("tag") or (",".join(body["tags"]) if isinstance(body.get("tags"), list) else None)
        include_images = bool(body.get("includeImages", False))
        lease_seconds = body.get("leaseSeconds")

        claimed_task: Optional[Dict[str, Any]] = None
        async with store.lock:
            data = store.read_data()
            released = store.release_expired_leases_in_data(data)
            candidates = [
                t
                for t in data["tasks"]
                if _task_matches_agent_filter(t, agent_name=agent_name, tag_filter=tag_filter)
            ]
            sorted_candidates = _sort_unclaimed_for_agent(candidates)
            if sorted_candidates:
                claimed_task = sorted_candidates[0]
                await _perform_claim(
                    data,
                    claimed_task,
                    assignee=agent_name,
                    assignee_type="agent",
                    actor=agent_name,
                    actor_type="agent",
                    lease_seconds=lease_seconds,
                    agent_meta=body.get("agentMeta") if isinstance(body.get("agentMeta"), dict) else body,
                )
                store.write_data(data)
            elif released:
                store.write_data(data)

        if claimed_task:
            await store.broadcast(data, event_name="task.claimed", task=claimed_task)
            return web.json_response(
                {
                    "claimed": True,
                    "version": data["version"],
                    "task": serialize_task(claimed_task, base_prefix=prefix, include_images=include_images),
                }
            )
        if released:
            await store.broadcast(data)
        return web.json_response({"claimed": False, "version": data["version"], "task": None})

    async def agent_release_expired_handler(_: web.Request) -> web.Response:
        async with store.lock:
            data = store.read_data()
            released = store.release_expired_leases_in_data(data)
            if released:
                store.write_data(data)
        if released:
            await store.broadcast(data)
        return web.json_response(
            {
                "releasedCount": len(released),
                "releasedIds": [t["id"] for t in released],
                "version": data["version"],
            }
        )

    # Register routes (API first, then static fallback)
    if prefix:
        app.router.add_get(prefix, redirect_root)
    app.router.add_get(f"{prefix}/", serve_index)
    app.router.add_get(f"{prefix}/SKILL.md", serve_skill_md)
    app.router.add_get(f"{prefix}/llms.txt", agent_guide_handler)

    app.router.add_get(f"{prefix}/api/health", health_handler)
    app.router.add_get(f"{prefix}/api/events", sse_events_handler)
    app.router.add_get(f"{prefix}/api/state", get_state_handler)
    app.router.add_get(f"{prefix}/api/tasks", list_tasks_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}", get_task_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}/images/{{index}}", get_task_image_handler)
    app.router.add_post(f"{prefix}/api/tasks", create_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/claim", claim_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/progress", progress_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/heartbeat", progress_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/comment", comment_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/complete", complete_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/release", release_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/transfer", transfer_task_handler)
    app.router.add_post(f"{prefix}/api/tasks/{{task_id}}/reopen", reopen_task_handler)
    app.router.add_patch(f"{prefix}/api/tasks/{{task_id}}", patch_task_handler)
    app.router.add_delete(f"{prefix}/api/tasks/{{task_id}}", delete_task_handler)
    app.router.add_post(f"{prefix}/api/import", import_handler)

    app.router.add_get(f"{prefix}/api/agent/manifest", agent_manifest_handler)
    app.router.add_get(f"{prefix}/api/agent/guide", agent_guide_handler)
    app.router.add_get(f"{prefix}/api/agent/next", agent_next_handler)
    app.router.add_post(f"{prefix}/api/agent/claim-next", agent_claim_next_handler)
    app.router.add_post(f"{prefix}/api/agent/release-expired", agent_release_expired_handler)

    app.router.add_get(f"{prefix}/{{filename:.+}}", serve_static)
    return store
