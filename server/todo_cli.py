"""Zero-dependency CLI client for AI Agents interacting with Team Todo in AgentHub.

Usage examples:
    uv run python -m server.todo_cli guide
    uv run python -m server.todo_cli list --status unclaimed
    uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --save-images .tmp/todo_imgs
    uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 50 --msg "Running unit tests"
    uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder --note "Fixed bug" --artifact server/foo.py --verification "pytest -q passed"
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_URL = os.environ.get("TEAM_TODO_URL", "http://127.0.0.1:8765/todo")
DEFAULT_TOKEN = os.environ.get("TEAM_TODO_API_TOKEN", "")
DEFAULT_AGENT = os.environ.get("TEAM_TODO_AGENT", "")
DATA_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)


def _normalize_base_url(raw: str) -> str:
    return raw.strip().rstrip("/")


def _request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    token: str = "",
) -> Tuple[int, Any, str]:
    url = f"{base_url}{path}"
    headers: Dict[str, str] = {"Accept": "application/json, text/markdown, */*"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data_bytes: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            text = raw.decode("utf-8", errors="replace")
            if "application/json" in ctype:
                return resp.status, json.loads(text), text
            return resp.status, text, text
    except urllib.error.HTTPError as err:
        raw = err.read()
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = {"error": text or str(err)}
        return err.code, parsed, text


def _download_bytes(base_url: str, path_or_url: str, token: str = "") -> Tuple[bytes, str]:
    if path_or_url.startswith(("http://", "https://")):
        url = path_or_url
    elif path_or_url.startswith("/todo/"):
        root = base_url[:-5] if base_url.endswith("/todo") else base_url
        url = f"{root}{path_or_url}"
    else:
        url = f"{base_url}/{path_or_url.lstrip('/')}"
    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read(), resp.headers.get("Content-Type", "image/png")


def _save_task_images(
    base_url: str,
    task: Dict[str, Any],
    dest_dir: str,
    *,
    token: str = "",
) -> List[str]:
    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: List[str] = []
    task_id = str(task.get("id") or "task")

    images = task.get("images") or []
    image_urls = task.get("imageUrls") or []

    if images:
        for idx, data_url in enumerate(images):
            m = DATA_IMAGE_RE.match(str(data_url))
            if not m:
                continue
            mime, b64 = m.group(1), m.group(2)
            ext = mimetypes.guess_extension(mime) or ".png"
            if ext == ".jpe":
                ext = ".jpg"
            target = out_dir / f"{task_id}_img_{idx}{ext}"
            target.write_bytes(base64.b64decode(b64))
            saved.append(str(target))
    elif image_urls:
        for idx, img_url in enumerate(image_urls):
            raw, mime = _download_bytes(base_url, str(img_url), token=token)
            ext = mimetypes.guess_extension(mime.split(";")[0].strip()) or ".png"
            if ext == ".jpe":
                ext = ".jpg"
            target = out_dir / f"{task_id}_img_{idx}{ext}"
            target.write_bytes(raw)
            saved.append(str(target))
    return saved


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_task_summary(task: Dict[str, Any], saved_images: Optional[List[str]] = None) -> None:
    prio_map = {"high": "HIGH", "medium": "MED", "low": "LOW"}
    prio = prio_map.get(str(task.get("priority", "medium")), "MED")
    status = task.get("status", "unclaimed")
    assignee = task.get("assignee") or "-"
    print(f"[{prio}] {task.get('id')} ({status} | assignee={assignee})")
    print(f"  Title: {task.get('title')}")
    if task.get("moduleTag"):
        print(f"  Module/Tag: {task.get('moduleTag')}")
    if task.get("tags"):
        print(f"  Tags: {', '.join(task['tags'])}")
    if task.get("targetAgent"):
        print(f"  TargetAgent: {task.get('targetAgent')}")
    if task.get("description"):
        print(f"  Description: {task.get('description')}")
    if task.get("acceptanceCriteria"):
        print("  Acceptance Criteria:")
        for c in task["acceptanceCriteria"]:
            print(f"    - {c}")
    if task.get("contextFiles"):
        print("  Context Files:")
        for f in task["contextFiles"]:
            print(f"    - {f}")
    if task.get("imageCount"):
        print(f"  Images: {task['imageCount']} attached ({', '.join(task.get('imageUrls') or [])})")
    if saved_images:
        print("  Saved Images:")
        for p in saved_images:
            print(f"    - {p}")
    run = task.get("agentRun") or {}
    if run.get("status") and run.get("status") != "idle":
        pct = f"{run['progressPct']}%" if run.get("progressPct") is not None else "-"
        print(f"  AgentRun: {run.get('status')} ({pct}) {run.get('progressMessage') or ''}")
    if task.get("comments"):
        print(f"  Comments ({len(task['comments'])}):")
        for c in task["comments"][-5:]:
            flag = " [NEEDS_INPUT]" if c.get("needsInput") else ""
            who = c.get("actor") or c.get("author") or "unknown"
            print(f"    - {who}{flag}: {c.get('body')}")
    if task.get("artifacts"):
        print("  Artifacts:")
        for a in task["artifacts"]:
            print(f"    - {a.get('label')}: {a.get('value')}")
    if task.get("completionNote"):
        print(f"  CompletionNote: {task.get('completionNote')}")


def _require_agent(args: argparse.Namespace) -> str:
    agent = getattr(args, "agent", "") or DEFAULT_AGENT
    if not agent:
        print("Error: please specify --agent <name> or set TEAM_TODO_AGENT.", file=sys.stderr)
        sys.exit(2)
    return agent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m server.todo_cli",
        description="CLI for AI Agents to discover, claim, update, and complete Team Todo tasks.",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Team Todo base URL (default: {DEFAULT_URL})")
    parser.add_argument("--token", default=DEFAULT_TOKEN, help="Optional TEAM_TODO_API_TOKEN")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print raw JSON output")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("guide", help="Print the agent integration markdown guide")
    sub.add_parser("manifest", help="Print the machine-readable agent manifest JSON")

    p_list = sub.add_parser("list", help="List tasks")
    p_list.add_argument("--status", choices=["unclaimed", "claimed", "completed"])
    p_list.add_argument("--assignee")
    p_list.add_argument("--tag")
    p_list.add_argument("--agent", help="Filter by targetAgent compatibility")
    p_list.add_argument("--agent-ready", dest="agent_ready", choices=["true", "false"])
    p_list.add_argument("--q", help="Keyword search")
    p_list.add_argument("--include-images", action="store_true")

    p_next = sub.add_parser("next", help="Preview the highest-priority claimable task")
    p_next.add_argument("--agent", help="Agent name to match targetAgent")
    p_next.add_argument("--tag")
    p_next.add_argument("--include-images", action="store_true")

    p_cnext = sub.add_parser("claim-next", help="Atomically claim the next available task")
    p_cnext.add_argument("--agent", default=DEFAULT_AGENT)
    p_cnext.add_argument("--tag")
    p_cnext.add_argument("--tool", default="")
    p_cnext.add_argument("--model", default="")
    p_cnext.add_argument("--workspace", default=os.getcwd())
    p_cnext.add_argument("--lease", type=int, default=1800, help="Lease seconds (default 1800)")
    p_cnext.add_argument("--save-images", default="", help="Directory to download attached screenshots")

    p_show = sub.add_parser("show", help="Show full details of a task")
    p_show.add_argument("task_id")
    p_show.add_argument("--include-images", action="store_true")
    p_show.add_argument("--save-images", default="", help="Directory to save attached screenshots")

    p_claim = sub.add_parser("claim", help="Claim a specific task")
    p_claim.add_argument("task_id")
    p_claim.add_argument("--agent", default=DEFAULT_AGENT)
    p_claim.add_argument("--tool", default="")
    p_claim.add_argument("--model", default="")
    p_claim.add_argument("--workspace", default=os.getcwd())
    p_claim.add_argument("--lease", type=int, default=1800)
    p_claim.add_argument("--save-images", default="")

    p_prog = sub.add_parser("progress", help="Report execution progress and renew lease")
    p_prog.add_argument("task_id")
    p_prog.add_argument("--agent", default=DEFAULT_AGENT)
    p_prog.add_argument("--pct", type=int, default=None)
    p_prog.add_argument("--msg", "--message", dest="msg", default="")
    p_prog.add_argument("--status", default="running", choices=["claimed", "running", "blocked", "failed"])
    p_prog.add_argument("--lease", type=int, default=None)

    p_cmt = sub.add_parser("comment", help="Add a comment or question to a task")
    p_cmt.add_argument("task_id")
    p_cmt.add_argument("--author", "--actor", dest="author", default=DEFAULT_AGENT)
    p_cmt.add_argument("--agent", action="store_true", help="Mark author explicitly as agent")
    p_cmt.add_argument("--body", required=True)
    p_cmt.add_argument("--needs-input", action="store_true")

    p_done = sub.add_parser("complete", help="Mark a task completed with delivery summary/artifacts")
    p_done.add_argument("task_id")
    p_done.add_argument("--agent", default=DEFAULT_AGENT)
    p_done.add_argument("--note", default="")
    p_done.add_argument("--verification", default="")
    p_done.add_argument("--artifact", action="append", default=[], help="Delivered file path, PR, or commit")
    p_done.add_argument("--notify-room", default="", help="Optional AgentHub room ID to post notification")

    p_rel = sub.add_parser("release", help="Release a claimed task back to the pool")
    p_rel.add_argument("task_id")
    p_rel.add_argument("--agent", default=DEFAULT_AGENT)
    p_rel.add_argument("--reason", default="")

    p_add = sub.add_parser("add", help="Create a new task")
    p_add.add_argument("--title", default="")
    p_add.add_argument("--desc", default="")
    p_add.add_argument("--tag", default="")
    p_add.add_argument("--priority", default="medium", choices=["high", "medium", "low"])
    p_add.add_argument("--target-agent", default="")
    p_add.add_argument("--acceptance", action="append", default=[])
    p_add.add_argument("--context-file", action="append", default=[])
    p_add.add_argument("--no-agent-ready", action="store_true")
    p_add.add_argument("--actor", default=DEFAULT_AGENT or "WX")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    base_url = _normalize_base_url(args.url)
    token = args.token or ""

    if args.command == "guide":
        code, data, raw = _request(base_url, "/api/agent/guide", token=token)
        if code >= 400:
            _print_json(data)
            return 1
        print(raw if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.command == "manifest":
        code, data, _ = _request(base_url, "/api/agent/manifest", token=token)
        _print_json(data)
        return 0 if code < 400 else 1

    if args.command == "list":
        qs: Dict[str, str] = {}
        if args.status:
            qs["status"] = args.status
        if args.assignee:
            qs["assignee"] = args.assignee
        if args.tag:
            qs["tag"] = args.tag
        if args.agent:
            qs["targetAgent"] = args.agent
        if args.agent_ready:
            qs["agentReady"] = args.agent_ready
        if args.q:
            qs["q"] = args.q
        if args.include_images:
            qs["include_images"] = "1"
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        code, data, _ = _request(base_url, f"/api/tasks{suffix}", token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        tasks = data.get("tasks", [])
        print(f"Found {len(tasks)} task(s):")
        for t in tasks:
            _print_task_summary(t)
        return 0

    if args.command == "next":
        qs = {}
        if args.agent:
            qs["agent"] = args.agent
        if args.tag:
            qs["tag"] = args.tag
        if args.include_images:
            qs["include_images"] = "1"
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        code, data, _ = _request(base_url, f"/api/agent/next{suffix}", token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        if not data.get("available"):
            print("No claimable tasks available.")
            return 0
        print(f"Available tasks matching filter: {data.get('remainingCount')}")
        _print_task_summary(data["task"])
        return 0

    if args.command == "claim-next":
        agent = _require_agent(args)
        payload: Dict[str, Any] = {
            "agent": agent,
            "tool": args.tool,
            "model": args.model,
            "workspace": args.workspace,
            "leaseSeconds": args.lease,
        }
        if args.tag:
            payload["tag"] = args.tag
        code, data, _ = _request(base_url, "/api/agent/claim-next", method="POST", payload=payload, token=token)
        if code >= 400:
            _print_json(data)
            return 1
        task = data.get("task")
        saved: List[str] = []
        if task and args.save_images:
            saved = _save_task_images(base_url, task, args.save_images, token=token)
            data["savedImages"] = saved
        if args.as_json:
            _print_json(data)
            return 0
        if not data.get("claimed"):
            print("No claimable tasks available.")
            return 0
        print("Claimed task:")
        _print_task_summary(task, saved_images=saved)
        return 0

    if args.command == "show":
        inc = "1" if args.include_images else "0"
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}?include_images={inc}", token=token)
        if code >= 400:
            _print_json(data)
            return 1
        task = data.get("task", {})
        saved: List[str] = []
        if args.save_images:
            saved = _save_task_images(base_url, task, args.save_images, token=token)
            data["savedImages"] = saved
        if args.as_json:
            _print_json(data)
            return 0
        _print_task_summary(task, saved_images=saved)
        return 0

    if args.command == "claim":
        agent = _require_agent(args)
        payload = {
            "assignee": agent,
            "actor": agent,
            "actorType": "agent",
            "assigneeType": "agent",
            "tool": args.tool,
            "model": args.model,
            "workspace": args.workspace,
            "leaseSeconds": args.lease,
        }
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}/claim", method="POST", payload=payload, token=token)
        if code >= 400:
            _print_json(data)
            return 1
        task = data.get("task", {})
        saved: List[str] = []
        if args.save_images:
            saved = _save_task_images(base_url, task, args.save_images, token=token)
            data["savedImages"] = saved
        if args.as_json:
            _print_json(data)
            return 0
        _print_task_summary(task, saved_images=saved)
        return 0

    if args.command == "progress":
        agent = _require_agent(args)
        payload = {
            "actor": agent,
            "actorType": "agent",
            "status": args.status,
            "message": args.msg,
        }
        if args.pct is not None:
            payload["progressPct"] = args.pct
        if args.lease is not None:
            payload["extendLeaseSeconds"] = args.lease
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}/progress", method="POST", payload=payload, token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        _print_task_summary(data.get("task", {}))
        return 0

    if args.command == "comment":
        author = args.author or DEFAULT_AGENT
        if not author:
            print("Error: please specify --author <name> or set TEAM_TODO_AGENT.", file=sys.stderr)
            return 2
        payload = {
            "actor": author,
            "body": args.body,
            "needsInput": bool(args.needs_input),
        }
        if getattr(args, "agent", False):
            payload["actorType"] = "agent"
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}/comment", method="POST", payload=payload, token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        print("Comment added.")
        _print_task_summary(data.get("task", {}))
        return 0

    if args.command == "complete":
        agent = _require_agent(args)
        payload = {
            "actor": agent,
            "actorType": "agent",
            "note": args.note,
            "verification": args.verification,
            "artifacts": args.artifact,
        }
        if args.notify_room:
            payload["notifyRoomId"] = args.notify_room
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}/complete", method="POST", payload=payload, token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        print("Task completed:")
        _print_task_summary(data.get("task", {}))
        return 0

    if args.command == "release":
        agent = _require_agent(args)
        payload = {
            "actor": agent,
            "actorType": "agent",
            "reason": args.reason,
        }
        code, data, _ = _request(base_url, f"/api/tasks/{args.task_id}/release", method="POST", payload=payload, token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        print("Task released back to pool:")
        _print_task_summary(data.get("task", {}))
        return 0

    if args.command == "add":
        payload = {
            "title": args.title,
            "description": args.desc,
            "moduleTag": args.tag,
            "priority": args.priority,
            "agentReady": not args.no_agent_ready,
            "targetAgent": args.target_agent,
            "acceptanceCriteria": args.acceptance,
            "contextFiles": args.context_file,
            "actor": args.actor,
        }
        code, data, _ = _request(base_url, "/api/tasks", method="POST", payload=payload, token=token)
        if code >= 400 or args.as_json:
            _print_json(data)
            return 0 if code < 400 else 1
        print("Task created:")
        _print_task_summary(data.get("task", {}))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
