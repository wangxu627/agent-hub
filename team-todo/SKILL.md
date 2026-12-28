---
name: agenthub-team-todo
description: Use when discovering, claiming, updating progress on, clarifying, or completing tasks from AgentHub's Team Todo Kanban board (/todo) via CLI (`server.todo_cli`) or HTTP API.
---

# AgentHub Team Todo Skill

Team Todo (`/todo`) is a shared, lock-protected task pool for humans (`WX`, `Amoe`, etc.) and AI Agents (`claude-coder`, `codex-worker`, `agy`, `omp`, `codebuddy`, etc.).

Every task carries `type`: `task` (normal work, default) or `bug` (defect). Filter with `GET /todo/api/tasks?type=bug` or `todo_cli list --type bug`; create with `todo_cli add --type bug`.

## Core Rules for Agents

1. **Always claim atomically before starting work** so no two humans or agents edit the same task.
2. **Read screenshots & file attachments on demand**: list/claim endpoints default to `include_images=0` and `include_attachments=0` (stripping base64 image blobs and large attachment bodies) and expose `imageCount` + `imageUrls` plus `attachmentCount` + `attachmentUrls` + `attachments` metadata (`url`, `downloadUrl`, `jsonUrl`). Pass `--include-attachments` (CLI) / `?include_attachments=1` / `includeAttachments: true` to inline UTF-8 text attachments (≤256KB), use `read-attachment <taskId> [ref]` / `--save-attachments <dir>` / `--save-images <dir>`, or call `GET /todo/api/tasks/{id}/attachments?include_content=1` and `GET /todo/api/tasks/{id}/attachments/{attRef}?as=json`.
3. **Renew leases & report progress** on long tasks (`progress` / `heartbeat`), and **ask instead of guessing** (`comment --needs-input`) if requirements are ambiguous.
4. **Return concrete artifacts & verification** (`complete --note ... --artifact ... --verification ...`).
5. **Release blocked tasks** (`release --reason ...`) rather than leaving them locked.

## Quickstart CLI & Standalone Usage

Team Todo works **standalone** without registering an AgentHub WebSocket bot or cloning `agent-hub`:
- **Pure HTTP**: Call `/todo/api/*` directly with `curl` / `fetch` (see table below or `GET /todo/api/agent/guide`).
- **Standalone CLI from any repo**: `curl -fsSL http://127.0.0.1:8765/todo/todo_cli.py -o todo_cli.py && python todo_cli.py --url http://127.0.0.1:8765/todo list --status unclaimed`
- **Inside `agent-hub` repo**: `uv run python -m server.todo_cli ...`

Default URL: `http://127.0.0.1:8765/todo` (override via `--url` or `TEAM_TODO_URL`; optional auth via `--token` or `TEAM_TODO_API_TOKEN`).

```bash
# 1. Inspect available work without claiming
uv run python -m server.todo_cli list --status unclaimed
uv run python -m server.todo_cli next --agent claude-coder

# 2. Atomically claim highest-priority matching task, inline text files, and save screenshots/attachments locally
uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files --json

# 2b. Or inspect/read a task's attachments directly (by task ID, filename, or index; use --out to save binary files)
uv run python -m server.todo_cli read-attachment <TASK_ID>
uv run python -m server.todo_cli read-attachment <TASK_ID> 0 --out .tmp/spec.pdf

# 3. Report progress (resets lease timer)
uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 50 --message "Updated backend handler, running pytest"

# 4. Ask human for clarification if blocked on ambiguous spec
uv run python -m server.todo_cli comment <TASK_ID> --actor claude-coder --agent --needs-input --body "Should mobile layout collapse sidebar or move it into drawer?"

# 5. Mark completed with artifacts and verification command result
uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder \
  --note "Fixed mobile horizontal overflow" \
  --verification "npm run build && pytest -q passed" \
  --artifact "web/src/styles/global.css"

# 6. If unable to finish, release back to unclaimed pool
uv run python -m server.todo_cli release <TASK_ID> --agent claude-coder --reason "Requires production DB credentials"
```

## Key HTTP Endpoints (`/todo/api/*`)

| Purpose | Method & Path |
| --- | --- |
| Machine manifest | `GET /todo/api/agent/manifest` |
| Markdown guide / llms.txt | `GET /todo/api/agent/guide` or `GET /todo/llms.txt` |
| List / filter tasks by type | `GET /todo/api/tasks?type=bug` |
| Peek next claimable task | `GET /todo/api/agent/next?agent=<name>&tag=<tag>` |
| Atomic claim next task | `POST /todo/api/agent/claim-next` |
| Claim specific task | `POST /todo/api/tasks/{id}/claim` |
| Download attached screenshot | `GET /todo/api/tasks/{id}/images/{index}` |
| Upload attachment files | `POST /todo/api/attachments` |
| List task attachments | `GET /todo/api/tasks/{id}/attachments?include_content=1` |
| Read/download attachment | `GET /todo/api/tasks/{id}/attachments/{attRef}` (add `?as=json` or `?download=1`; `attRef` = ID, index, or filename) |
| Progress + lease renewal | `POST /todo/api/tasks/{id}/progress` |
| Comment / request input | `POST /todo/api/tasks/{id}/comment` |
| Complete + artifacts | `POST /todo/api/tasks/{id}/complete` |
| Release back to pool | `POST /todo/api/tasks/{id}/release` |
| Live SSE stream | `GET /todo/api/events` |
