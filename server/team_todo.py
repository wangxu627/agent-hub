"""Agent-friendly Team Todo Kanban backend mounted under /todo in AgentHub."""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from aiohttp import web

SESSION_COOKIE_NAME = "agenthub_session"


@dataclass
class TodoActor:
    actor_id: str
    actor_name: str
    actor_handle: str
    actor_type: str  # "human" | "agent"
    is_admin: bool = False
    owner_id: str = ""
    session_token: str = ""
    is_static_token: bool = False


@dataclass
class TodoSSEClient:
    resp: web.StreamResponse
    actor: TodoActor

DATA_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)
DATA_URL_RE = re.compile(r"^data:([^;,]+)?;base64,(.+)$", re.DOTALL)
SAFE_ATT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_PER_TASK = 10
MAX_INLINE_TEXT_ATTACHMENT_BYTES = 256 * 1024
MAX_JSON_ATTACHMENT_BYTES = 2 * 1024 * 1024
TEXT_ATTACHMENT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".html",
    ".htm",
    ".json",
    ".csv",
    ".tsv",
    ".xml",
    ".yaml",
    ".yml",
    ".log",
    ".ini",
    ".conf",
    ".cfg",
    ".toml",
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".scss",
    ".less",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".bat",
    ".cmd",
    ".ps1",
    ".env",
    ".rs",
    ".go",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
}
PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
VALID_PRIORITIES = {"high", "medium", "low"}
VALID_TASK_TYPES = {"task", "bug"}
TASK_TYPE_LABELS = {"task": "普通任务", "bug": "Bug"}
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


def _sanitize_filename(name: Any, fallback: str = "attachment.bin") -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", raw)
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", cleaned).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:160]


def _guess_mime(filename: str, provided_mime: str = "") -> str:
    clean_provided = (provided_mime or "").split(";")[0].strip().lower()
    if clean_provided and clean_provided != "application/octet-stream":
        return clean_provided
    ext = Path(filename).suffix.lower()
    extra_map = {
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
        ".ts": "text/plain",
        ".tsx": "text/plain",
        ".jsx": "text/plain",
        ".log": "text/plain",
        ".ps1": "text/plain",
        ".toml": "text/plain",
    }
    if ext in extra_map:
        return extra_map[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return (guessed or "application/octet-stream").lower()


def _is_text_attachment(ext: str, mime_type: str, sample_bytes: Optional[bytes] = None) -> bool:
    ext_l = (ext or "").lower()
    mime_l = (mime_type or "").lower()
    if ext_l in TEXT_ATTACHMENT_EXTS:
        return True
    if mime_l.startswith("text/") or mime_l in (
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-javascript",
        "application/yaml",
        "application/x-yaml",
        "image/svg+xml",
    ):
        return True
    if not ext_l and sample_bytes is not None and len(sample_bytes) <= 65536 and b"\x00" not in sample_bytes:
        try:
            sample_bytes.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _sanitize_attachments_meta(attachments: Any) -> List[Dict[str, Any]]:
    if not isinstance(attachments, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in attachments[:MAX_ATTACHMENTS_PER_TASK]:
        if not isinstance(item, dict):
            continue
        att_id = str(item.get("id") or "").strip()
        storage_name = str(item.get("storageName") or "").strip()
        name = _sanitize_filename(item.get("name"), fallback="attachment")
        if not att_id or not SAFE_ATT_ID_RE.match(att_id):
            continue
        if not storage_name or "/" in storage_name or "\\" in storage_name or ".." in storage_name:
            continue
        ext = str(item.get("ext") or Path(name).suffix.lower())[:20]
        mime_type = _guess_mime(name, str(item.get("mimeType") or ""))
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        out.append(
            {
                "id": att_id,
                "name": name,
                "mimeType": mime_type,
                "size": size,
                "ext": ext,
                "isText": bool(item.get("isText", _is_text_attachment(ext, mime_type))),
                "storageName": storage_name,
                "uploadedAt": str(item.get("uploadedAt") or _iso_now()),
            }
        )
    return out


def serialize_attachment(
    task_id: str,
    att: Dict[str, Any],
    base_prefix: str = "/todo",
    *,
    store: Optional["TeamTodoStore"] = None,
    include_content: bool = False,
) -> Dict[str, Any]:
    att_id = att["id"]
    url = f"{base_prefix}/api/tasks/{task_id}/attachments/{att_id}"
    item: Dict[str, Any] = {
        "id": att_id,
        "name": att["name"],
        "mimeType": att["mimeType"],
        "size": att["size"],
        "ext": att["ext"],
        "isText": bool(att.get("isText")),
        "url": url,
        "downloadUrl": f"{url}?download=1",
        "jsonUrl": f"{url}?as=json",
        "uploadedAt": att.get("uploadedAt"),
    }
    if include_content and store is not None:
        file_path = store.get_attachment_path(att)
        if not file_path:
            item["contentOmittedReason"] = "missing"
        elif not item["isText"]:
            item["contentOmittedReason"] = "binary"
        else:
            try:
                fsize = file_path.stat().st_size
                if fsize > MAX_INLINE_TEXT_ATTACHMENT_BYTES:
                    item["contentOmittedReason"] = f"too_large_gt_{MAX_INLINE_TEXT_ATTACHMENT_BYTES}"
                else:
                    item["content"] = file_path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                item["contentOmittedReason"] = "non_utf8"
            except OSError:
                item["contentOmittedReason"] = "read_error"
    return item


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
        "type": raw.get("type") if raw.get("type") in VALID_TASK_TYPES else "task",
        "roomId": str(raw.get("roomId") or raw.get("room_id") or "").strip(),
        "images": images,
        "attachments": _sanitize_attachments_meta(raw.get("attachments")),
        "status": raw.get("status") if raw.get("status") in ("unclaimed", "claimed", "completed") else "unclaimed",
        "assignee": assignee_str,
        "assigneeType": assignee_type,
        "assigneeId": str(raw.get("assigneeId") or "").strip(),
        "assigneeOwnerId": str(raw.get("assigneeOwnerId") or "").strip(),
        "createdBy": _sanitize_actor(raw.get("createdBy"), "WX"),
        "createdById": str(raw.get("createdById") or "").strip(),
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


def serialize_task(
    task: Dict[str, Any],
    base_prefix: str = "/todo",
    include_images: bool = True,
    include_attachments: bool = False,
    store: Optional["TeamTodoStore"] = None,
) -> Dict[str, Any]:
    out = dict(task)
    imgs = task.get("images") or []
    out["imageCount"] = len(imgs)
    out["imageUrls"] = [f"{base_prefix}/api/tasks/{task['id']}/images/{idx}" for idx in range(len(imgs))]
    raw_atts = task.get("attachments") or []
    serialized_atts = [
        serialize_attachment(
            task["id"],
            att,
            base_prefix=base_prefix,
            store=store,
            include_content=include_attachments,
        )
        for att in raw_atts
    ]
    out["attachments"] = serialized_atts
    out["attachmentCount"] = len(serialized_atts)
    out["attachmentUrls"] = [a["url"] for a in serialized_atts]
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
        self.attachments_dir = self.data_file.parent / f"{self.data_file.stem}_attachments"
        self.seed_file = Path(seed_file) if seed_file else None
        self.base_prefix = base_prefix.rstrip("/") or ""
        self.lock = asyncio.Lock()
        self.sse_clients: List[TodoSSEClient] = []
        self._ensure_initialized()

    def save_attachment_bytes(self, filename: str, raw_bytes: bytes, mime_type: str = "") -> Dict[str, Any]:
        if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件体积过大（单个文件上限 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB）")
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        att_id = str(uuid.uuid4())
        safe_name = _sanitize_filename(filename)
        ext = Path(safe_name).suffix.lower()[:20]
        safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,15}", ext) else ""
        storage_name = f"{att_id}{safe_ext}"
        target = self.attachments_dir / storage_name
        tmp = self.attachments_dir / f".{storage_name}.tmp"
        tmp.write_bytes(raw_bytes)
        try:
            os.replace(tmp, target)
        except OSError:
            target.write_bytes(raw_bytes)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        resolved_mime = _guess_mime(safe_name, mime_type)
        is_text = _is_text_attachment(safe_ext or ext, resolved_mime, raw_bytes[:65536])
        return {
            "id": att_id,
            "name": safe_name,
            "mimeType": resolved_mime,
            "size": len(raw_bytes),
            "ext": safe_ext or ext,
            "isText": is_text,
            "storageName": storage_name,
            "uploadedAt": _iso_now(),
        }

    def find_staged_attachment(self, att_id: str) -> Optional[Path]:
        if not att_id or not SAFE_ATT_ID_RE.match(att_id) or not self.attachments_dir.is_dir():
            return None
        root = self.attachments_dir.resolve()
        for candidate in self.attachments_dir.glob(f"{att_id}*"):
            if candidate.is_file() and (candidate.name == att_id or candidate.name.startswith(f"{att_id}.")):
                resolved = candidate.resolve()
                if str(resolved).startswith(str(root)):
                    return resolved
        return None

    def get_attachment_path(self, att: Dict[str, Any]) -> Optional[Path]:
        storage_name = str(att.get("storageName") or "").strip()
        if not storage_name or "/" in storage_name or "\\" in storage_name or ".." in storage_name:
            return None
        root = self.attachments_dir.resolve()
        full = (self.attachments_dir / storage_name).resolve()
        if not str(full).startswith(str(root)) or not full.is_file():
            return None
        return full

    def resolve_task_attachments(
        self,
        raw_attachments: Any,
        existing_attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        if not isinstance(raw_attachments, list):
            return []
        existing_map = {a["id"]: a for a in (existing_attachments or []) if isinstance(a, dict) and a.get("id")}
        out: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        for item in raw_attachments[:MAX_ATTACHMENTS_PER_TASK]:
            if not isinstance(item, dict):
                continue
            att_id = str(item.get("id") or "").strip()
            if att_id and att_id in existing_map:
                if att_id not in seen_ids:
                    out.append(existing_map[att_id])
                    seen_ids.add(att_id)
                continue
            if att_id and SAFE_ATT_ID_RE.match(att_id):
                staged = self.find_staged_attachment(att_id)
                if staged is not None:
                    if att_id in seen_ids:
                        continue
                    safe_name = _sanitize_filename(item.get("name"), fallback=staged.name)
                    ext = (Path(safe_name).suffix.lower() or staged.suffix.lower())[:20]
                    resolved_mime = _guess_mime(safe_name, str(item.get("mimeType") or ""))
                    sample = b""
                    try:
                        with staged.open("rb") as fh:
                            sample = fh.read(65536)
                        size = staged.stat().st_size
                    except OSError:
                        continue
                    out.append(
                        {
                            "id": att_id,
                            "name": safe_name,
                            "mimeType": resolved_mime,
                            "size": size,
                            "ext": ext,
                            "isText": _is_text_attachment(ext, resolved_mime, sample),
                            "storageName": staged.name,
                            "uploadedAt": str(item.get("uploadedAt") or _iso_now()),
                        }
                    )
                    seen_ids.add(att_id)
                    continue

            # Inline attachment creation (dataBase64 / dataUrl / content)
            name = _sanitize_filename(item.get("name"), fallback="attachment.txt")
            mime_hint = str(item.get("mimeType") or "")
            raw_bytes: Optional[bytes] = None
            if isinstance(item.get("dataBase64"), str):
                try:
                    raw_bytes = base64.b64decode(item["dataBase64"], validate=False)
                except Exception as exc:
                    raise ValueError(f"附件 {name} base64 解码失败: {exc}") from exc
            elif isinstance(item.get("dataUrl"), str):
                m = DATA_URL_RE.match(item["dataUrl"])
                if not m:
                    raise ValueError(f"附件 {name} DataURL 格式无效")
                if not mime_hint and m.group(1):
                    mime_hint = m.group(1)
                try:
                    raw_bytes = base64.b64decode(m.group(2), validate=False)
                except Exception as exc:
                    raise ValueError(f"附件 {name} DataURL 解码失败: {exc}") from exc
            elif isinstance(item.get("content"), str):
                raw_bytes = item["content"].encode("utf-8")
                if not mime_hint:
                    mime_hint = _guess_mime(name, "text/plain")
            if raw_bytes is not None:
                saved = self.save_attachment_bytes(name, raw_bytes, mime_type=mime_hint)
                out.append(saved)
                seen_ids.add(saved["id"])
        return out

    def cleanup_unreferenced_attachments(self, data: Dict[str, Any], candidate_storage_names: List[str]) -> None:
        if not candidate_storage_names or not self.attachments_dir.is_dir():
            return
        referenced = {
            att.get("storageName")
            for t in data.get("tasks", [])
            for att in (t.get("attachments") or [])
            if isinstance(att, dict) and att.get("storageName")
        }
        root = self.attachments_dir.resolve()
        for storage_name in candidate_storage_names:
            if not storage_name or storage_name in referenced:
                continue
            if "/" in storage_name or "\\" in storage_name or ".." in storage_name:
                continue
            target = (self.attachments_dir / storage_name).resolve()
            if str(target).startswith(str(root)) and target.is_file():
                try:
                    target.unlink()
                except OSError:
                    pass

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

    def serialize_state(
        self,
        data: Dict[str, Any],
        include_images: bool = True,
        include_attachments: bool = False,
    ) -> Dict[str, Any]:
        return {
            "version": data.get("version", 1),
            "tasks": [
                serialize_task(
                    t,
                    base_prefix=self.base_prefix,
                    include_images=include_images,
                    include_attachments=include_attachments,
                    store=self,
                )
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
                task["assigneeId"] = ""
                task["assigneeOwnerId"] = ""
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
        *,
        can_access_room: Optional[Callable[[TodoActor, str], bool]] = None,
        is_session_alive: Optional[Callable[[TodoActor], bool]] = None,
    ) -> None:
        if not self.sse_clients:
            return

        dead: List[TodoSSEClient] = []
        for client in list(self.sse_clients):
            if is_session_alive is not None and not is_session_alive(client.actor):
                dead.append(client)
                continue
            if can_access_room is not None:
                visible_tasks = [
                    t for t in data.get("tasks", []) if can_access_room(client.actor, str(t.get("roomId") or ""))
                ]
                hidden_ids = {
                    t["id"]
                    for t in data.get("tasks", [])
                    if not can_access_room(client.actor, str(t.get("roomId") or ""))
                }
                visible_logs = [l for l in data.get("logs", []) if l.get("taskId") not in hidden_ids]
                client_data = {"version": data.get("version", 1), "tasks": visible_tasks, "logs": visible_logs}
            else:
                client_data = data
            sync_payload = (
                f"event: sync\ndata: {json.dumps(self.serialize_state(client_data, include_images=True), ensure_ascii=False)}\n\n"
            )
            agent_payload = ""
            if event_name:
                if task is None or can_access_room is None or can_access_room(client.actor, str(task.get("roomId") or "")):
                    light_event = {
                        "event": event_name,
                        "version": data.get("version", 1),
                        "timestamp": _iso_now(),
                        "task": serialize_task(task, base_prefix=self.base_prefix, include_images=False) if task else None,
                    }
                    agent_payload = f"event: task.event\ndata: {json.dumps(light_event, ensure_ascii=False)}\n\n"
            try:
                await client.resp.write(sync_payload.encode("utf-8"))
                if agent_payload:
                    await client.resp.write(agent_payload.encode("utf-8"))
            except Exception:
                dead.append(client)
        for client in dead:
            try:
                self.sse_clients.remove(client)
            except ValueError:
                pass


def _task_matches_agent_filter(
    task: Dict[str, Any],
    *,
    agent_name: Optional[str] = None,
    tag_filter: Optional[str] = None,
    agent_aliases: Optional[List[str]] = None,
) -> bool:
    if task.get("status") != "unclaimed":
        return False
    if not task.get("agentReady", True):
        return False
    target = (task.get("targetAgent") or "").strip().lower()
    if target:
        names: List[str] = []
        if agent_name:
            names.append(agent_name)
        if agent_aliases:
            names.extend(agent_aliases)
        norms = {name.strip().lower().lstrip("@") for name in names if name and str(name).strip()}
        norm_target = target.lstrip("@")
        if norm_target not in ("any", "all", "*") and norm_target not in norms:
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
    root = base_url.rstrip("/")
    todo_url = f"{root}{base_prefix}"
    api_base = f"{todo_url}/api"
    return {
        "name": "agenthub-team-todo",
        "version": "1.3.0",
        "description": "WX & Amoe 双人协作 Todo 看板（无需加入 AgentHub 群聊也可独立使用；支持任务/Bug 类型、原子认领、租约保活、进度上报、截图与文件附件读取、CLI/HTTP 接单）",
        "taskTypes": {"task": "普通任务", "bug": "Bug 缺陷"},
        "standaloneAgentSupported": True,
        "requiresHubWebsocket": False,
        "apiBase": api_base,
        "uiUrl": f"{todo_url}/",
        "guideUrl": f"{api_base}/agent/guide",
        "skillUrl": f"{todo_url}/SKILL.md",
        "llmsTxtUrl": f"{todo_url}/llms.txt",
        "cliDownload": f"{todo_url}/todo_cli.py",
        "cliModule": "server.todo_cli",
        "workflow": [
            "1. 查询待认领任务：GET /api/agent/next 或 POST /api/agent/claim-next（推荐，原子防冲突；可传 includeAttachments=true 直接内联文本附件）",
            "2. 若任务包含截图（imageCount > 0），通过 imageUrls 获取 PNG/WebP 原图：GET /api/tasks/{id}/images/{index}",
            "3. 若任务包含文件附件（attachmentCount > 0），可通过 GET /api/tasks/{id}/attachments/{attRef} 获取原文件，附加 ?as=json 获取 JSON 封装内容，或通过 CLI `read-attachment` / `--save-attachments` 读取",
            "4. 执行中持续上报进度与续租：POST /api/tasks/{id}/progress",
            "5. 需要人类补充信息时发表提问评论：POST /api/tasks/{id}/comment (needsInput=true)",
            "6. 完成后标注完成并附带产物清单：POST /api/tasks/{id}/complete",
            "7. 若遇阻无法继续，释放回总任务池：POST /api/tasks/{id}/release",
        ],
        "endpoints": {
            "health": f"GET {api_base}/health",
            "manifest": f"GET {api_base}/agent/manifest",
            "guideMarkdown": f"GET {api_base}/agent/guide",
            "listTasks": f"GET {api_base}/tasks?status=unclaimed&include_images=0&include_attachments=0",
            "listBugs": f"GET {api_base}/tasks?type=bug&include_images=0&include_attachments=0",
            "getTask": f"GET {api_base}/tasks/{{id}}?include_images=0&include_attachments=0",
            "getTaskImage": f"GET {api_base}/tasks/{{id}}/images/{{index}}",
            "listTaskAttachments": f"GET {api_base}/tasks/{{id}}/attachments?include_content=1",
            "getTaskAttachment": f"GET {api_base}/tasks/{{id}}/attachments/{{attRef}}",
            "getTaskAttachmentJson": f"GET {api_base}/tasks/{{id}}/attachments/{{attRef}}?as=json",
            "uploadAttachments": f"POST {api_base}/attachments",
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
            "uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --include-attachments --save-images data/todo_images --save-attachments data/todo_files",
            "uv run python -m server.todo_cli show <TASK_ID> --include-attachments --save-images data/todo_images --save-attachments data/todo_files",
            "uv run python -m server.todo_cli read-attachment <TASK_ID>",
            "uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 60 --message '已完成接口改造，运行单测中'",
            "uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder --note '已修复并验证通过' --artifact 'server/app.py'",
            "uv run python -m server.todo_cli release <TASK_ID> --agent claude-coder --reason '需要人类确认数据库迁移策略'",
        ],
    }


def build_agent_guide_markdown(base_url: str = "http://127.0.0.1:8765", base_prefix: str = "/todo") -> str:
    root = base_url.rstrip("/")
    todo_url = f"{root}{base_prefix}"
    api_base = f"{todo_url}/api"
    return f"""# Team Todo — Agent 整体接入与接单指南

> **无需接入 AgentHub 群聊也能直接使用**：任何本地或局域网内的 AI Agent（Claude Code / Codex / Antigravity `agy` / OMP / CodeBuddy / Cursor 等），即使未注册 AgentHub WebSocket Bot、未克隆 `agent-hub` 仓库，也可直接通过 **HTTP API** 或 **单文件零依赖 CLI** 认领并交付任务。

## 1. 接入入口速查
- **看板首页**：`{todo_url}/`
- **任务 API 基址**：`{api_base}`
- **完整文档 / Skill**：`{todo_url}/SKILL.md`（或 `{api_base}/agent/guide`、`{todo_url}/llms.txt`）
- **机器可读清单**：`{api_base}/agent/manifest`
- **零依赖单文件 CLI 下载**：`{todo_url}/todo_cli.py`（仅使用 Python 标准库）
- **鉴权说明**：默认免登录可直接调用；若服务端配置了 `TEAM_TODO_API_TOKEN`，写请求需携带 `Authorization: Bearer <TOKEN>`。

---

## 2. 方式 A：纯 HTTP API 接入（跨项目通用 · 零文件依赖）

### 第 1 步：查看或原子认领下一条待办任务
- **预览最高优先级待办**（不锁定）：
```bash
curl -s "{api_base}/agent/next?agent=claude-coder&include_attachments=1"
```
- **原子认领下一条任务**（推荐，防多 Agent 冲突；默认剥离 base64 大图，`includeAttachments: true` 可自动内联 ≤256KB 的文本附件）：
```bash
curl -s -X POST "{api_base}/agent/claim-next" \\
  -H "Content-Type: application/json" \\
  -d '{{"agent": "claude-coder", "tool": "claude", "leaseSeconds": 1800, "includeAttachments": true}}'
```
- 或认领指定 ID 任务：
```bash
curl -s -X POST "{api_base}/tasks/<TASK_ID>/claim" \\
  -H "Content-Type: application/json" \\
  -d '{{"assignee": "claude-coder", "assigneeType": "agent", "leaseSeconds": 1800, "includeAttachments": true}}'
```

### 第 2 步：按需读取截图与文件附件
- **读取截图**：若 `imageCount > 0`，遍历 `imageUrls` 下载原图：
```bash
curl -fsSL "{api_base}/tasks/<TASK_ID>/images/0" -o task_img_0.png
```
- **读取文件附件**：若 `attachmentCount > 0`，可查看 `attachments` 数组：
  - `GET {api_base}/tasks/<TASK_ID>/attachments?include_content=1`（列出全部附件并内联文本内容）
  - `GET {api_base}/tasks/<TASK_ID>/attachments/<ATT_REF>?as=json`（支持传附件 ID、下标 `0..N` 或文件名，返回 UTF-8 `content` 或 `contentBase64`）
  - `GET {api_base}/tasks/<TASK_ID>/attachments/<ATT_REF>?download=1`（下载原始二进制/文本文件）

### 第 3 步：执行中上报进度并续租
```bash
curl -s -X POST "{api_base}/tasks/<TASK_ID>/progress" \\
  -H "Content-Type: application/json" \\
  -d '{{"actor": "claude-coder", "progressPct": 50, "message": "正在修改并运行测试", "extendLeaseSeconds": 1800}}'
```

### 第 4 步：遇需求不明确时向人类提问
```bash
curl -s -X POST "{api_base}/tasks/<TASK_ID>/comment" \\
  -H "Content-Type: application/json" \\
  -d '{{"actor": "claude-coder", "actorType": "agent", "needsInput": true, "body": "请确认是否需要兼容旧版导出格式？"}}'
```

### 第 5 步：完成任务并附带产物，或阻塞退回
- **标注完成**：
```bash
curl -s -X POST "{api_base}/tasks/<TASK_ID>/complete" \\
  -H "Content-Type: application/json" \\
  -d '{{"actor": "claude-coder", "note": "已修复并验证通过", "verification": "pytest -q passed", "artifacts": ["server/team_todo.py"]}}'
```
- **无法继续时退回任务池**（不要长期占锁）：
```bash
curl -s -X POST "{api_base}/tasks/<TASK_ID>/release" \\
  -H "Content-Type: application/json" \\
  -d '{{"actor": "claude-coder", "reason": "缺少测试环境凭证"}}'
```

---

## 3. 方式 B：零依赖 CLI 接入（适合终端 Agent）

如果在 **任意其他项目目录** 使用，先下载单文件标准库 CLI（无需安装任何三方包）：
```bash
curl -fsSL "{todo_url}/todo_cli.py" -o todo_cli.py
python todo_cli.py --url "{todo_url}" list --status unclaimed
python todo_cli.py --url "{todo_url}" claim-next --agent claude-coder --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files
python todo_cli.py --url "{todo_url}" read-attachment <TASK_ID>
python todo_cli.py --url "{todo_url}" complete <TASK_ID> --agent claude-coder --note "已完成并验证"
```

如果直接在 **`agent-hub` 仓库内** 使用，可省去下载步骤直接运行：
```bash
uv run python -m server.todo_cli list --status unclaimed
uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --include-attachments --save-images data/todo_images --save-attachments data/todo_files
uv run python -m server.todo_cli read-attachment <TASK_ID>
uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 60 --message "处理中"
uv run python -m server.todo_cli comment <TASK_ID> --actor claude-coder --agent --needs-input --body "请确认边界条件"
uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder --note "已修复并验证" --artifact "server/team_todo.py"
uv run python -m server.todo_cli release <TASK_ID> --agent claude-coder --reason "阻塞原因"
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

    def _bearer_token(request: web.Request) -> str:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth.removeprefix("Bearer ").strip()
        return ""

    def _trusted_delegate(actor: TodoActor) -> bool:
        """Static API token or open (non-password) anonymous mode keeps the legacy body actor."""
        return actor.is_static_token

    def _authenticate_todo_actor(
        request: web.Request,
    ) -> Tuple[Optional[TodoActor], Optional[web.Response]]:
        """Resolve the caller. Password mode rejects anything that is not a real credential."""
        cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        bearer = _bearer_token(request)
        header_tok = request.headers.get("X-Todo-Token", "").strip()
        query_tok = request.query.get("token", "").strip()
        db = hub.db if hub is not None else None

        if db is not None:
            for tok in (cookie, bearer):
                if not tok:
                    continue
                user = db.get_user_session(tok)
                if user and user.get("kind") == "human":
                    return (
                        TodoActor(
                            actor_id=user["id"],
                            actor_name=user.get("display_name") or user.get("handle") or user["id"],
                            actor_handle=user.get("handle") or "",
                            actor_type="human",
                            is_admin=bool(user.get("is_admin")),
                            owner_id=user["id"],
                            session_token=tok,
                        ),
                        None,
                    )
            for tok in (bearer, header_tok, query_tok):
                if not tok:
                    continue
                agent = db.get_participant_by_token(tok)
                if agent and agent.get("kind") == "agent":
                    return (
                        TodoActor(
                            actor_id=agent["id"],
                            actor_name=agent.get("display_name") or agent.get("handle") or agent["id"],
                            actor_handle=agent.get("handle") or "",
                            actor_type="agent",
                            is_admin=False,
                            owner_id=str(agent.get("owner_id") or ""),
                            session_token=tok,
                        ),
                        None,
                    )

        required_token = (os.environ.get("TEAM_TODO_API_TOKEN") or "").strip()
        if required_token and required_token in (bearer, header_tok, query_tok):
            return (
                TodoActor(
                    actor_id="static-token",
                    actor_name="",
                    actor_handle="cli",
                    actor_type="agent",
                    is_static_token=True,
                ),
                None,
            )

        if app.get("auth_mode") == "password":
            return None, web.json_response({"error": "未登录或会话已过期"}, status=401)
        if required_token:
            return None, web.json_response({"error": "Invalid or missing Team Todo API token"}, status=401)
        return (
            TodoActor(
                actor_id="anonymous",
                actor_name="",
                actor_handle="",
                actor_type="human",
                is_static_token=True,
            ),
            None,
        )

    def _actor_label(actor: TodoActor, requested: Any, fallback: str = "") -> str:
        if _trusted_delegate(actor):
            return _sanitize_actor(requested, fallback or "WX")
        return _sanitize_actor(actor.actor_name, fallback or actor.actor_handle or actor.actor_id or "WX")

    def _can_access_room(actor: TodoActor, room_id: str) -> bool:
        clean_room = (room_id or "").strip()
        if not clean_room:
            return True
        if _trusted_delegate(actor) or hub is None:
            return True
        db = hub.db
        if actor.actor_type == "human":
            return db.is_room_member(clean_room, actor.actor_id)
        if db.is_room_member(clean_room, actor.actor_id):
            return True
        if actor.owner_id and db.is_room_member(clean_room, actor.owner_id):
            return True
        return False

    def _room_forbidden(actor: TodoActor, room_id: str) -> Optional[web.Response]:
        if _can_access_room(actor, room_id):
            return None
        return web.json_response({"error": "无权访问该房间的任务或附件"}, status=403)

    def _task_forbidden(actor: TodoActor, task: Dict[str, Any]) -> Optional[web.Response]:
        return _room_forbidden(actor, str(task.get("roomId") or ""))

    def _matches_target(task: Dict[str, Any], *names: str) -> bool:
        target = str(task.get("targetAgent") or "").strip()
        if not target or target.lower() in ("any", "all", "*"):
            return True
        low = target.lower()
        return any((name or "").strip().lower() == low for name in names)

    def _locked_by_other(actor: TodoActor, task: Dict[str, Any], requested_actor: str = "") -> bool:
        if task.get("status") != "claimed":
            return False
        assignee = str(task.get("assignee") or "").strip()
        assignee_id = str(task.get("assigneeId") or "").strip()
        if _trusted_delegate(actor):
            who = _sanitize_actor(requested_actor, "")
            if not who:
                return False
            return who != assignee and who != assignee_id
        if actor.is_admin:
            return False
        if assignee and assignee in {actor.actor_name, actor.actor_handle, actor.actor_id}:
            return False
        if assignee_id and assignee_id == actor.actor_id:
            return False
        return True

    def _forbid_if_locked(
        actor: TodoActor, task: Dict[str, Any], requested_actor: str = ""
    ) -> Optional[web.Response]:
        if _locked_by_other(actor, task, requested_actor):
            return web.json_response({"error": "无权修改他人已认领的任务"}, status=403)
        return None

    def _session_alive(actor: TodoActor) -> bool:
        if actor.is_static_token and actor.actor_id == "static-token":
            return bool((os.environ.get("TEAM_TODO_API_TOKEN") or "").strip())
        if actor.actor_id == "anonymous":
            return app.get("auth_mode") != "password"
        if hub is None:
            return True
        if actor.actor_type == "human":
            if not actor.session_token:
                return False
            user = hub.db.get_user_session(actor.session_token)
            return bool(user and user.get("id") == actor.actor_id)
        agent = hub.db.get_participant_by_id(actor.actor_id)
        return bool(agent and agent.get("kind") == "agent")

    def _public_state(actor: TodoActor, data: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        return store.serialize_state(_visible_data(actor, data), **kwargs)

    def _visible_data(actor: TodoActor, data: Dict[str, Any]) -> Dict[str, Any]:
        tasks = [t for t in data.get("tasks", []) if _can_access_room(actor, str(t.get("roomId") or ""))]
        visible_ids = {t.get("id") for t in tasks}
        logs = []
        for item in data.get("logs", []):
            tid = item.get("taskId")
            if tid and tid not in visible_ids:
                hidden = next((t for t in data.get("tasks", []) if t.get("id") == tid), None)
                if hidden is not None:
                    continue
            logs.append(item)
        return {"version": data.get("version", 1), "tasks": tasks, "logs": logs}

    async def _filtered_broadcast(
        data: Dict[str, Any],
        event_name: Optional[str] = None,
        task: Optional[Dict[str, Any]] = None,
    ) -> None:
        await TeamTodoStore.broadcast(
            store,
            data,
            event_name=event_name,
            task=task,
            can_access_room=_can_access_room,
            is_session_alive=_session_alive,
        )

    store.broadcast = _filtered_broadcast  # type: ignore[method-assign]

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

    async def _maybe_notify_hub(room_id: Optional[str], text: str, actor: Optional[TodoActor] = None) -> None:
        if not hub or not room_id or actor is None or _trusted_delegate(actor):
            return
        if not _can_access_room(actor, str(room_id)):
            return
        try:
            sender = hub.db.get_participant_by_id(actor.actor_id)
            if not sender or not hub.db.is_room_member(str(room_id), sender["id"]):
                return
            await hub.publish_message(room_id=str(room_id), sender=sender, content=text)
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

    async def serve_todo_cli(_: web.Request) -> web.Response:
        cli_file = Path(__file__).resolve().with_name("todo_cli.py")
        if not cli_file.is_file():
            return web.Response(status=404, text="todo_cli.py not found")
        return web.Response(
            text=cli_file.read_text(encoding="utf-8"),
            content_type="text/x-python",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'inline; filename="todo_cli.py"',
            },
        )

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
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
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
        initial = (
            "event: sync\ndata: "
            + json.dumps(_public_state(auth_actor, data, include_images=True), ensure_ascii=False)
            + "\n\n"
        )
        await resp.write(initial.encode("utf-8"))
        client = TodoSSEClient(resp=resp, actor=auth_actor)
        store.sse_clients.append(client)
        try:
            while True:
                await asyncio.sleep(25)
                if not _session_alive(auth_actor):
                    break
                await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                store.sse_clients.remove(client)
            except ValueError:
                pass
        return resp

    async def get_state_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        include_images = request.query.get("include_images", "1") not in ("0", "false", "no")
        include_attachments = request.query.get("include_attachments", "0") in ("1", "true", "yes")
        data = store.read_data()
        return web.json_response(
            _public_state(
                auth_actor,
                data,
                include_images=include_images,
                include_attachments=include_attachments,
            )
        )

    async def list_tasks_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        include_attachments = request.query.get("include_attachments", "0") in ("1", "true", "yes")
        status = (request.query.get("status") or "").strip()
        assignee = (request.query.get("assignee") or "").strip()
        priority = (request.query.get("priority") or "").strip()
        tag = (request.query.get("tag") or "").strip().lower()
        q = (request.query.get("q") or "").strip().lower()
        task_type = (request.query.get("type") or "").strip()
        agent_ready_param = request.query.get("agentReady")
        target_agent = (request.query.get("targetAgent") or "").strip().lower()

        data = store.read_data()
        tasks = data["tasks"]
        filtered: List[Dict[str, Any]] = []
        for t in tasks:
            if not _can_access_room(auth_actor, str(t.get("roomId") or "")):
                continue
            if status and t.get("status") != status:
                continue
            if assignee and (t.get("assignee") or "").lower() != assignee.lower():
                continue
            if priority and t.get("priority") != priority:
                continue
            if task_type and t.get("type", "task") != task_type:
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
                        " ".join(a.get("name", "") for a in (t.get("attachments") or [])),
                    ]
                ).lower()
                if q not in hay:
                    continue
            filtered.append(
                serialize_task(
                    t,
                    base_prefix=prefix,
                    include_images=include_images,
                    include_attachments=include_attachments,
                    store=store,
                )
            )

        return web.json_response({"version": data["version"], "count": len(filtered), "tasks": filtered})

    async def get_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        include_attachments = request.query.get("include_attachments", "0") in ("1", "true", "yes")
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        denied = _task_forbidden(auth_actor, task)
        if denied:
            return denied
        task_logs = [l for l in data["logs"] if l.get("taskId") == task_id]
        return web.json_response(
            {
                "version": data["version"],
                "task": serialize_task(
                    task,
                    base_prefix=prefix,
                    include_images=include_images,
                    include_attachments=include_attachments,
                    store=store,
                ),
                "logs": task_logs,
            }
        )

    async def get_task_image_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        try:
            idx = int(request.match_info["index"])
        except ValueError:
            return web.json_response({"error": "Invalid image index"}, status=400)
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        denied = _task_forbidden(auth_actor, task)
        if denied:
            return denied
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

    async def upload_attachments_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        ctype = (request.content_type or "").lower()
        if "multipart/form-data" not in ctype:
            return web.json_response({"error": "请使用 multipart/form-data 上传文件"}, status=400)
        try:
            reader = await request.multipart()
        except Exception as exc:
            return web.json_response({"error": f"解析上传数据失败: {exc}"}, status=400)

        uploaded: List[Dict[str, Any]] = []
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.filename is None and part.name not in ("file", "files", "attachment", "attachments"):
                await part.read(decode=False)
                continue
            if len(uploaded) >= MAX_ATTACHMENTS_PER_TASK:
                return web.json_response(
                    {"error": f"单次最多上传 {MAX_ATTACHMENTS_PER_TASK} 个附件"},
                    status=400,
                )
            filename = _sanitize_filename(part.filename or "attachment.bin")
            mime_type = str(part.headers.get("Content-Type") or "")
            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = await part.read_chunk(size=65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    return web.json_response(
                        {"error": f"文件「{filename}」超过大小上限（{MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB）"},
                        status=400,
                    )
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
            saved = store.save_attachment_bytes(filename, raw_bytes, mime_type=mime_type)
            uploaded.append(
                {
                    "id": saved["id"],
                    "name": saved["name"],
                    "mimeType": saved["mimeType"],
                    "size": saved["size"],
                    "ext": saved["ext"],
                    "isText": saved["isText"],
                    "uploadedAt": saved["uploadedAt"],
                }
            )
        if not uploaded:
            return web.json_response({"error": "未检测到有效上传文件"}, status=400)
        return web.json_response({"attachments": uploaded}, status=201)

    async def list_task_attachments_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        include_content = request.query.get("include_content", "0") in ("1", "true", "yes") or request.query.get(
            "include_attachments", "0"
        ) in ("1", "true", "yes")
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        denied = _task_forbidden(auth_actor, task)
        if denied:
            return denied
        atts = [
            serialize_attachment(
                task_id,
                att,
                base_prefix=prefix,
                store=store,
                include_content=include_content,
            )
            for att in (task.get("attachments") or [])
        ]
        return web.json_response({"taskId": task_id, "count": len(atts), "attachments": atts})

    async def get_task_attachment_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        att_ref = request.match_info["att_ref"]
        data = store.read_data()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task:
            return web.json_response({"error": "任务不存在"}, status=404)
        denied = _task_forbidden(auth_actor, task)
        if denied:
            return denied
        atts = task.get("attachments") or []
        att = next((a for a in atts if a.get("id") == att_ref), None)
        if att is None and att_ref.isdigit():
            idx = int(att_ref)
            if 0 <= idx < len(atts):
                att = atts[idx]
        if att is None:
            att = next((a for a in atts if a.get("name") == att_ref), None)
        if not att:
            return web.json_response({"error": "附件不存在"}, status=404)
        file_path = store.get_attachment_path(att)
        if not file_path:
            return web.json_response({"error": "附件文件已丢失"}, status=404)

        raw = file_path.read_bytes()
        mime = str(att.get("mimeType") or "application/octet-stream")
        as_format = (request.query.get("as") or request.query.get("format") or "").strip().lower()
        if as_format == "json":
            payload = serialize_attachment(task_id, att, base_prefix=prefix)
            if len(raw) > MAX_JSON_ATTACHMENT_BYTES:
                payload["contentOmittedReason"] = f"too_large_gt_{MAX_JSON_ATTACHMENT_BYTES}"
            else:
                decoded_text: Optional[str] = None
                if att.get("isText") or mime.startswith("text/") or mime in (
                    "application/json",
                    "application/xml",
                    "application/javascript",
                ):
                    try:
                        decoded_text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        decoded_text = None
                elif b"\x00" not in raw:
                    try:
                        decoded_text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        decoded_text = None
                if decoded_text is not None:
                    payload["encoding"] = "utf-8"
                    payload["content"] = decoded_text
                else:
                    payload["encoding"] = "base64"
                    payload["contentBase64"] = base64.b64encode(raw).decode("ascii")
            return web.json_response(payload)

        is_download = request.query.get("download", "0") in ("1", "true", "yes")
        disp_type = "attachment" if is_download else "inline"
        ascii_name = re.sub(r"[^a-zA-Z0-9._-]", "_", att["name"]) or "attachment"
        encoded_name = quote(att["name"], safe="")
        headers: Dict[str, str] = {
            "Content-Disposition": f"{disp_type}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=300",
        }
        ext_l = str(att.get("ext") or "").lower()
        if not is_download and (ext_l in (".html", ".htm", ".svg") or mime in ("text/html", "image/svg+xml")):
            headers["Content-Security-Policy"] = "sandbox"

        charset: Optional[str] = None
        if att.get("isText") or mime.startswith("text/") or mime in ("application/json", "application/xml", "application/javascript"):
            try:
                raw.decode("utf-8")
                charset = "utf-8"
            except UnicodeDecodeError:
                charset = None

        return web.Response(body=raw, content_type=mime, charset=charset, headers=headers)

    async def create_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        body = await _parse_body(request)
        raw_title = str(body.get("title") or "").strip()
        raw_desc = str(body.get("description") or "").strip()
        raw_note = str(body.get("note") or body.get("moduleTag") or "").strip()
        images = _sanitize_images(body.get("images"))
        try:
            attachments = store.resolve_task_attachments(body.get("attachments"))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        title = raw_title
        if not title:
            if raw_note:
                title = raw_note
            elif images:
                title = f"截图待办 ({len(images)}张)"
            elif attachments:
                title = (
                    f"附件待办：{attachments[0]['name']}"
                    if len(attachments) == 1
                    else f"附件待办 ({len(attachments)}个文件)"
                )
            else:
                return web.json_response({"error": "请输入文字、备注、图片或上传附件"}, status=400)

        room_id = str(body.get("roomId") or body.get("room_id") or "").strip()
        denied = _room_forbidden(auth_actor, room_id)
        if denied:
            return denied
        actor = _actor_label(auth_actor, body.get("actor") or body.get("author"), "WX")
        if _trusted_delegate(auth_actor):
            actor_type = _infer_actor_type(actor, body.get("actorType"))
            created_by_id = ""
        else:
            actor_type = auth_actor.actor_type if auth_actor.actor_type in ("human", "agent") else "human"
            created_by_id = auth_actor.actor_id
        now = _iso_now()
        task = normalize_task(
            {
                "id": str(uuid.uuid4()),
                "title": title,
                "description": raw_desc,
                "moduleTag": raw_note,
                "tags": body.get("tags"),
                "priority": body.get("priority") if body.get("priority") in VALID_PRIORITIES else "medium",
                "type": body.get("type") if body.get("type") in VALID_TASK_TYPES else "task",
                "roomId": room_id,
                "images": images,
                "attachments": attachments,
                "status": "unclaimed",
                "assignee": None,
                "assigneeType": None,
                "createdBy": actor,
                "createdById": created_by_id,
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
            type_part = "Bug" if task["type"] == "bug" else "任务"
            note_part = f" [备注: {task['moduleTag']}]" if task["moduleTag"] else ""
            img_part = f" [附 {len(images)} 张图片]" if images else ""
            att_part = f" [附 {len(attachments)} 个文件]" if attachments else ""
            target_part = f" [指定 Agent: {task['targetAgent']}]" if task["targetAgent"] else ""
            data["logs"].insert(
                0,
                make_log(
                    actor=actor,
                    actor_type=actor_type,
                    action="add",
                    task=task,
                    details=f"新建{type_part}{note_part}{img_part}{att_part}{target_part}",
                ),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)

        await store.broadcast(data, event_name="task.created", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": _public_state(auth_actor, data, include_images=True),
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
        assignee_id: str = "",
        assignee_owner_id: str = "",
    ) -> None:
        now_dt = _utc_now()
        now = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        task["status"] = "claimed"
        task["assignee"] = assignee
        task["assigneeType"] = assignee_type
        task["assigneeId"] = assignee_id or ""
        task["assigneeOwnerId"] = assignee_owner_id or ""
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
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        raw_assignee = body.get("assignee") or body.get("agent") or body.get("actor")
        if _trusted_delegate(auth_actor):
            assignee = _sanitize_actor(raw_assignee, "")
            if not assignee:
                return web.json_response({"error": "请提供认领人 assignee（如 WX、Amoe 或 Agent 名称）"}, status=400)
            assignee_type = _infer_actor_type(assignee, body.get("assigneeType") or body.get("actorType"))
            assignee_id = ""
            assignee_owner_id = ""
            actor = _actor_label(auth_actor, body.get("actor"), assignee)
            actor_type = _infer_actor_type(actor, body.get("actorType") or assignee_type)
        elif auth_actor.actor_type == "agent":
            assignee = auth_actor.actor_name
            assignee_type = "agent"
            assignee_id = auth_actor.actor_id
            assignee_owner_id = auth_actor.owner_id
            actor = auth_actor.actor_name
            actor_type = "agent"
        elif auth_actor.is_admin and _sanitize_actor(raw_assignee, "") not in ("", auth_actor.actor_name):
            assignee = _sanitize_actor(raw_assignee, "")
            assignee_type = _infer_actor_type(assignee, body.get("assigneeType") or body.get("actorType"))
            assignee_id = ""
            assignee_owner_id = ""
            actor = auth_actor.actor_name
            actor_type = "human"
        else:
            assignee = auth_actor.actor_name
            assignee_type = "human"
            assignee_id = auth_actor.actor_id
            assignee_owner_id = auth_actor.actor_id
            actor = auth_actor.actor_name
            actor_type = "human"
        expected_version = body.get("expectedVersion")

        async with store.lock:
            data = store.read_data()
            store.release_expired_leases_in_data(data)
            if expected_version is not None and int(expected_version) != int(data.get("version", 1)):
                return web.json_response(
                    {"error": "状态版本已更新，请刷新后重试", "state": _public_state(auth_actor, data)},
                    status=409,
                )
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在或已被删除"}, status=404)
            if task["status"] == "claimed":
                return web.json_response(
                    {
                        "error": f"认领冲突：该任务已被 {task['assignee']} 认领处理中，避免重复修改！",
                        "state": _public_state(auth_actor, data),
                    },
                    status=409,
                )
            if task["status"] == "completed":
                return web.json_response(
                    {
                        "error": f"该任务已由 {task.get('completedBy') or task.get('assignee')} 标注完成，如需修改请先重新打开。",
                        "state": _public_state(auth_actor, data),
                    },
                    status=409,
                )
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            if not _matches_target(task, assignee, auth_actor.actor_id, auth_actor.actor_handle, auth_actor.actor_name):
                return web.json_response({"error": "该任务已指定其他 Agent，当前身份不能认领"}, status=403)
            await _perform_claim(
                data,
                task,
                assignee=assignee,
                assignee_type=assignee_type,
                actor=actor,
                actor_type=actor_type,
                lease_seconds=body.get("leaseSeconds"),
                agent_meta=body.get("agentMeta") if isinstance(body.get("agentMeta"), dict) else body,
                assignee_id=assignee_id,
                assignee_owner_id=assignee_owner_id,
            )
            store.write_data(data)

        await store.broadcast(data, event_name="task.claimed", task=task)
        include_attachments = bool(body.get("includeAttachments", False))
        return web.json_response(
            {
                "task": serialize_task(
                    task,
                    base_prefix=prefix,
                    include_images=True,
                    include_attachments=include_attachments,
                    store=store,
                ),
                "state": _public_state(auth_actor, data),
            }
        )

    async def progress_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        raw_actor = body.get("actor") or body.get("agent") or ""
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
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            locked = _forbid_if_locked(auth_actor, task, str(raw_actor))
            if locked:
                return locked

            who = _actor_label(auth_actor, raw_actor, task.get("assignee") or "agent")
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
                        actor_type="agent" if task.get("assigneeType") == "agent" or auth_actor.actor_type == "agent" else "human",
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
                "state": _public_state(auth_actor, data),
            }
        )

    async def comment_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        comment_body = str(body.get("body") or body.get("comment") or body.get("message") or "").strip()
        if not comment_body:
            return web.json_response({"error": "评论内容不能为空"}, status=400)
        actor = _actor_label(auth_actor, body.get("actor") or body.get("author"), "WX")
        actor_type = (
            _infer_actor_type(actor, body.get("actorType"))
            if _trusted_delegate(auth_actor)
            else auth_actor.actor_type
        )
        needs_input = bool(body.get("needsInput", False))

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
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
            auth_actor,
        )
        return web.json_response(
            {
                "comment": comment,
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": _public_state(auth_actor, data),
            }
        )

    async def complete_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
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
                return web.json_response({"error": "该任务已经标注完成", "state": _public_state(auth_actor, data)}, status=409)
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            locked = _forbid_if_locked(auth_actor, task, str(actor_raw or ""))
            if locked:
                return locked

            who = _actor_label(auth_actor, actor_raw, task.get("assignee") or "WX")
            who_type = (
                _infer_actor_type(who, body.get("actorType") or task.get("assigneeType"))
                if _trusted_delegate(auth_actor)
                else auth_actor.actor_type
            )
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
            auth_actor,
        )
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": _public_state(auth_actor, data),
            }
        )

    async def release_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        raw_actor = body.get("actor") or body.get("agent") or ""
        reason = str(body.get("reason") or body.get("error") or "").strip()

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "claimed":
                return web.json_response(
                    {"error": "只能将处理中的任务退回总表", "state": _public_state(auth_actor, data)},
                    status=409,
                )
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            locked = _forbid_if_locked(auth_actor, task, str(raw_actor))
            if locked:
                return locked
            actor = _actor_label(auth_actor, raw_actor, task.get("assignee") or "WX")
            actor_type = (
                _infer_actor_type(actor, body.get("actorType"))
                if _trusted_delegate(auth_actor)
                else auth_actor.actor_type
            )
            prev_assignee = task.get("assignee")
            task["status"] = "unclaimed"
            task["assignee"] = None
            task["assigneeType"] = None
            task["assigneeId"] = ""
            task["assigneeOwnerId"] = ""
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
                "state": _public_state(auth_actor, data),
            }
        )

    async def transfer_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        raw_actor = body.get("actor") or body.get("author") or ""
        actor = _actor_label(auth_actor, raw_actor, "WX")
        actor_type = (
            _infer_actor_type(actor, body.get("actorType"))
            if _trusted_delegate(auth_actor)
            else auth_actor.actor_type
        )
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
                    {"error": "只能转交进行中的任务", "state": _public_state(auth_actor, data)},
                    status=409,
                )
            if task.get("assignee") == target:
                return web.json_response(
                    {"error": f"任务当前已在 {target} 名下", "state": _public_state(auth_actor, data)},
                    status=409,
                )
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            locked = _forbid_if_locked(auth_actor, task, str(raw_actor))
            if locked:
                return locked
            prev = task.get("assignee")
            now = _iso_now()
            task["assignee"] = target
            task["assigneeType"] = target_type
            task["assigneeId"] = ""
            task["assigneeOwnerId"] = ""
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
                "state": _public_state(auth_actor, data),
            }
        )

    async def reopen_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _actor_label(auth_actor, body.get("actor") or body.get("author"), "WX")
        actor_type = (
            _infer_actor_type(actor, body.get("actorType"))
            if _trusted_delegate(auth_actor)
            else auth_actor.actor_type
        )
        to_pool = bool(body.get("toPool", False))
        reason = str(body.get("reason") or "").strip()

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            if task["status"] != "completed":
                return web.json_response(
                    {"error": "只能重新打开已完成的任务", "state": _public_state(auth_actor, data)},
                    status=409,
                )
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied
            now = _iso_now()
            if to_pool or not task.get("assignee"):
                task["status"] = "unclaimed"
                task["assignee"] = None
                task["assigneeType"] = None
                task["assigneeId"] = ""
                task["assigneeOwnerId"] = ""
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
                "state": _public_state(auth_actor, data),
            }
        )

    async def patch_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _actor_label(auth_actor, body.get("actor") or body.get("author"), "WX")
        actor_type = (
            _infer_actor_type(actor, body.get("actorType"))
            if _trusted_delegate(auth_actor)
            else auth_actor.actor_type
        )

        async with store.lock:
            data = store.read_data()
            task = next((t for t in data["tasks"] if t["id"] == task_id), None)
            if not task:
                return web.json_response({"error": "任务不存在"}, status=404)
            denied = _task_forbidden(auth_actor, task)
            if denied:
                return denied

            changes: List[str] = []
            if "roomId" in body or "room_id" in body:
                next_room = str(body.get("roomId") if "roomId" in body else body.get("room_id") or "").strip()
                denied_room = _room_forbidden(auth_actor, next_room)
                if denied_room:
                    return denied_room
                if next_room != str(task.get("roomId") or ""):
                    changes.append(f"房间「{task.get('roomId') or '公共'}」→「{next_room or '公共'}」")
                    task["roomId"] = next_room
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
            if body.get("type") in VALID_TASK_TYPES and body["type"] != task.get("type", "task"):
                tmap = TASK_TYPE_LABELS
                changes.append(f"类型「{tmap[task.get('type', 'task')]}」→「{tmap[body['type']]}」")
                task["type"] = body["type"]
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

            removed_storage_names: List[str] = []
            if "attachments" in body:
                prev_atts = list(task.get("attachments") or [])
                try:
                    next_atts = store.resolve_task_attachments(body["attachments"], existing_attachments=prev_atts)
                except ValueError as exc:
                    return web.json_response({"error": str(exc)}, status=400)
                prev_ids = [a.get("id") for a in prev_atts]
                next_ids = [a.get("id") for a in next_atts]
                if next_ids != prev_ids:
                    changes.append(f"更新了文件附件（{len(prev_atts)} → {len(next_atts)} 个）")
                    next_storage = {a.get("storageName") for a in next_atts}
                    removed_storage_names = [
                        a.get("storageName") for a in prev_atts if a.get("storageName") not in next_storage
                    ]
                    task["attachments"] = next_atts

            edit_note = str(body.get("editNote") or "").strip()
            if edit_note:
                changes.append(f"修改记录：{edit_note}")

            if not changes:
                return web.json_response(
                    {
                        "task": serialize_task(task, base_prefix=prefix, include_images=True),
                        "state": _public_state(auth_actor, data),
                    }
                )

            task["updatedAt"] = _iso_now()
            data["logs"].insert(
                0,
                make_log(actor=actor, actor_type=actor_type, action="edit", task=task, details="；".join(changes)),
            )
            data["version"] = int(data.get("version", 1)) + 1
            store.write_data(data)
            if removed_storage_names:
                store.cleanup_unreferenced_attachments(data, removed_storage_names)

        await store.broadcast(data, event_name="task.updated", task=task)
        return web.json_response(
            {
                "task": serialize_task(task, base_prefix=prefix, include_images=True),
                "state": _public_state(auth_actor, data),
            }
        )

    async def delete_task_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        task_id = request.match_info["task_id"]
        body = await _parse_body(request)
        actor = _actor_label(auth_actor, body.get("actor") or body.get("author"), "WX")
        actor_type = (
            _infer_actor_type(actor, body.get("actorType"))
            if _trusted_delegate(auth_actor)
            else auth_actor.actor_type
        )

        async with store.lock:
            data = store.read_data()
            idx = next((i for i, t in enumerate(data["tasks"]) if t["id"] == task_id), -1)
            if idx == -1:
                return web.json_response({"error": "任务不存在"}, status=404)
            denied = _task_forbidden(auth_actor, data["tasks"][idx])
            if denied:
                return denied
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
            removed_storage = [
                a.get("storageName") for a in (removed.get("attachments") or []) if isinstance(a, dict) and a.get("storageName")
            ]
            if removed_storage:
                store.cleanup_unreferenced_attachments(data, removed_storage)

        await store.broadcast(data, event_name="task.deleted", task=removed)
        return web.json_response({"state": _public_state(auth_actor, data)})

    async def import_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        body = await _parse_body(request)
        actor = _actor_label(auth_actor, body.get("actor"), "WX")
        incoming = body.get("data") if isinstance(body.get("data"), dict) else body
        if not isinstance(incoming.get("tasks"), list) or not isinstance(incoming.get("logs"), list):
            return web.json_response({"error": "导入文件格式不正确（需要包含 tasks 和 logs）"}, status=400)

        async with store.lock:
            current = store.read_data()
            normalized_tasks = [normalize_task(t) for t in incoming["tasks"] if isinstance(t, dict)]
            imported_tasks = []
            dropped_ids = set()
            for task in normalized_tasks:
                if _can_access_room(auth_actor, str(task.get("roomId") or "")):
                    imported_tasks.append(task)
                elif task.get("id"):
                    dropped_ids.add(task["id"])
            imported_logs = [
                item
                for item in incoming["logs"]
                if isinstance(item, dict) and item.get("taskId") not in dropped_ids
            ]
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
        return web.json_response({"state": _public_state(auth_actor, next_data)})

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
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        if not _trusted_delegate(auth_actor) and auth_actor.actor_type == "agent":
            agent_name = auth_actor.actor_name
            agent_aliases = [auth_actor.actor_id, auth_actor.actor_handle, auth_actor.actor_name]
        else:
            agent_name = request.query.get("agent")
            agent_aliases = None
        tag_filter = request.query.get("tag")
        include_images = request.query.get("include_images", "0") in ("1", "true", "yes")
        include_attachments = request.query.get("include_attachments", "0") in ("1", "true", "yes")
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
            if _can_access_room(auth_actor, str(t.get("roomId") or ""))
            and _task_matches_agent_filter(
                t, agent_name=agent_name, tag_filter=tag_filter, agent_aliases=agent_aliases
            )
        ]
        sorted_candidates = _sort_unclaimed_for_agent(candidates)
        if not sorted_candidates:
            return web.json_response({"available": False, "version": data["version"], "task": None})
        return web.json_response(
            {
                "available": True,
                "version": data["version"],
                "remainingCount": len(sorted_candidates),
                "task": serialize_task(
                    sorted_candidates[0],
                    base_prefix=prefix,
                    include_images=include_images,
                    include_attachments=include_attachments,
                    store=store,
                ),
            }
        )

    async def agent_claim_next_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        body = await _parse_body(request)
        if not _trusted_delegate(auth_actor) and auth_actor.actor_type == "agent":
            agent_name = auth_actor.actor_name
            agent_aliases = [auth_actor.actor_id, auth_actor.actor_handle, auth_actor.actor_name]
            assignee_id = auth_actor.actor_id
            assignee_owner_id = auth_actor.owner_id
        elif _trusted_delegate(auth_actor):
            agent_name = _sanitize_actor(body.get("agent") or body.get("assignee") or body.get("actor"), "")
            agent_aliases = None
            assignee_id = ""
            assignee_owner_id = ""
        else:
            return web.json_response({"error": "仅已认证 Agent 可以自动认领任务"}, status=403)
        if not agent_name:
            return web.json_response({"error": "请提供 agent 名称（例如 claude-coder）"}, status=400)
        tag_filter = body.get("tag") or (",".join(body["tags"]) if isinstance(body.get("tags"), list) else None)
        include_images = bool(body.get("includeImages", False))
        include_attachments = bool(body.get("includeAttachments", False))
        lease_seconds = body.get("leaseSeconds")

        claimed_task: Optional[Dict[str, Any]] = None
        async with store.lock:
            data = store.read_data()
            released = store.release_expired_leases_in_data(data)
            candidates = [
                t
                for t in data["tasks"]
                if _can_access_room(auth_actor, str(t.get("roomId") or ""))
                and _task_matches_agent_filter(
                    t, agent_name=agent_name, tag_filter=tag_filter, agent_aliases=agent_aliases
                )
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
                    assignee_id=assignee_id,
                    assignee_owner_id=assignee_owner_id,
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
                    "task": serialize_task(
                        claimed_task,
                        base_prefix=prefix,
                        include_images=include_images,
                        include_attachments=include_attachments,
                        store=store,
                    ),
                }
            )
        if released:
            await store.broadcast(data)
        return web.json_response({"claimed": False, "version": data["version"], "task": None})

    async def agent_release_expired_handler(request: web.Request) -> web.Response:
        auth_actor, auth_err = _authenticate_todo_actor(request)
        if auth_err or auth_actor is None:
            return auth_err or web.json_response({"error": "未登录或会话已过期"}, status=401)
        async with store.lock:
            data = store.read_data()
            released = store.release_expired_leases_in_data(data)
            if released:
                store.write_data(data)
        if released:
            await store.broadcast(data)
        visible = [t for t in released if _can_access_room(auth_actor, str(t.get("roomId") or ""))]
        return web.json_response(
            {
                "releasedCount": len(visible),
                "releasedIds": [t["id"] for t in visible],
                "version": data["version"],
            }
        )

    # Register routes (API first, then static fallback)
    if prefix:
        app.router.add_get(prefix, redirect_root)
    app.router.add_get(f"{prefix}/", serve_index)
    app.router.add_get(f"{prefix}/SKILL.md", serve_skill_md)
    app.router.add_get(f"{prefix}/llms.txt", agent_guide_handler)
    app.router.add_get(f"{prefix}/todo_cli.py", serve_todo_cli)

    app.router.add_get(f"{prefix}/api/health", health_handler)
    app.router.add_get(f"{prefix}/api/events", sse_events_handler)
    app.router.add_get(f"{prefix}/api/state", get_state_handler)
    app.router.add_get(f"{prefix}/api/tasks", list_tasks_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}", get_task_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}/images/{{index}}", get_task_image_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}/attachments", list_task_attachments_handler)
    app.router.add_get(f"{prefix}/api/tasks/{{task_id}}/attachments/{{att_ref}}", get_task_attachment_handler)
    app.router.add_post(f"{prefix}/api/attachments", upload_attachments_handler)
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
