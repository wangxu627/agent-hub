# AgentHub 团队数字替身开发规格文档（Dev Spec）

> 用途：本规格文档面向 Coding Agent（如 Claude Code / Codex / agy / omp / mcode / CodeBuddy）直接执行开发。  
> 项目根目录：`/Users/xuwang/Documents/workfolder/agent-hub`  
> 运行环境：macOS / Linux / Windows，Python 3.10+，严格使用 **`uv`** 管理依赖（`uv sync` / `uv run python -m ...`）。

---

## 0. 全局工程约束（所有 Agent 必读）

1. **禁止轮询**：严禁引入任何 `setInterval` / 定时 HTTP 轮询消息机制；所有实时通信必须走 WebSocket（`/ws/user` 与 `/ws/agent`）。
2. **包管理规范**：新增 Python 依赖（如 `pyyaml`）必须写入 `pyproject.toml` 并保持 `uv sync` 可直接安装；不得依赖全局系统 Python 包。
3. **跨平台兼容**：路径拼接统一使用 `os.path.join` / `pathlib.Path`；子进程调用保留 Windows `.cmd`/`.bat`/`.ps1` shim 兼容与 macOS `PATH` 补全逻辑。
4. **向后兼容**：
   - 现有 `daemon/agent_daemon.py` 的全部 CLI 参数（`--hub`、`--token`、`--adapter`、`--cli-tool`、`--cli-cmd`、`--debounce`、`--session-file`、`--no-session`）必须保持兼容。
   - 现有 6 种必选 CLI 预设（`claude`、`codex`、`agy`、`omp`、`mcode`、`codebuddy`）不可删减；保留 CodeBuddy JSON 数组 `[...]` 与 Claude 单对象 `{...}` 双格式解析逻辑。
   - `@` 提及路由必须同时兼容 `display_name`（含中文/空格）与 `handle`。
5. **验收基线**：每个 Phase 完成后必须执行：
   ```bash
   uv run python -m py_compile server/db.py server/app.py daemon/agent_daemon.py
   ```
   并运行对应单元测试与端到端冒烟验证。

---

## 1. Phase 1 开发规格：个人替身配置、工作账本与双轨权限

### 1.1 目标
- 支持通过 `agent.yaml` 启动本地替身 Daemon。
- 自动采集本机多仓库 Git 提交与任务清单，生成每日工作账本，让替身能准确回答“昨天干了什么 / 任务进展”。
- 实现 **本人（`owner`）vs. 同事（`colleague`）双轨权限隔离**，同事触发时自动降级为只读/受限模式。
- 实现长任务**两阶段回执**（收到派单先秒回，完成后汇报并 `@本人`）。

### 1.2 服务端改动（`server/app.py`）
1. 在 `ChatHub.push_event_to_agent(agent, message, is_replay)` 的 WebSocket 推送载荷中增加调用者关系字段：
   ```json
   {
     "type": "message.created",
     "room": { "...": "..." },
     "message": { "...": "..." },
     "context": [ "..." ],
     "is_replay": false,
     "caller": {
       "sender_id": "user-alice",
       "sender_name": "Alice",
       "sender_kind": "human",
       "is_owner": false,
       "owner_id": "user-owner",
       "owner_name": "我 (群主)"
     }
   }
   ```
2. `welcome` 事件中确保 `agent` 字段包含 `owner_id` 与 `owner_name`。

### 1.3 Daemon 配置文件规格（`agent.yaml`）
- 新增可选参数 `--config path/to/agent.yaml`（依赖 `pyyaml>=6.0`，写入 `pyproject.toml`）。
- 命令行显式参数优先级高于 `agent.yaml`。
- 配置文件 Schema：
  ```yaml
  hub: "ws://127.0.0.1:8765/ws/agent"
  token: "agt_xxx"
  adapter: "cli"
  cli_tool: "claude"           # claude | codex | agy | omp | mcode | codebuddy | gemini
  cwd: "/Users/xuwang/Documents/workfolder/agent-hub"
  cursor_file: "data/cursor_claude.json"
  debounce: 1.5
  timeout: 300

  persona:
    owner_display_name: "王旭"
    role: "客户端与全栈工程师"
    reporting_style: "简洁、条理清晰、先给结论再列进展与风险"

  work_ledger:
    enabled: true
    ledger_dir: "~/.agenthub/ledger"
    lookback_days: 2
    workspaces:
      - "/Users/xuwang/Documents/workfolder/agent-hub"
    git_author: ""             # 为空时自动读取各仓库 git config user.email

  permissions:
    colleague_mode: "readonly" # readonly | sandbox_prep | full
    denied_path_patterns:
      - ".env*"
      - "*secret*"
      - "*token*"
      - "*.pem"
      - ".ssh"
    redact_secrets: true       # 回复前正则脱敏 sk- / ghp_ / agt_ / Bearer 等敏感串

  async_ack:
    enabled: true
    ack_delay_seconds: 6.0     # 超过 6 秒未返回时自动发一条“正在处理中”群回执
    notify_owner_on_colleague_task: true
  ```

### 1.4 本人 vs. 同事双轨权限矩阵（`daemon/agent_daemon.py`）

新增 `CLI_READONLY_PRESETS`（当 `caller.is_owner == False` 且 `permissions.colleague_mode == "readonly"` 时使用）：

| `--cli-tool` | `owner` 档位（默认全自动） | `colleague` 只读档位（安全降级） |
| :--- | :--- | :--- |
| `claude` | `claude -p --dangerously-skip-permissions` | `claude -p --allowedTools "Read,Grep,Glob,LS,Bash(git log:*),Bash(git status:*),Bash(git diff:*)"` |
| `codex` | `codex exec --dangerously-bypass-approvals-and-sandbox -` | `codex exec --sandbox read-only -` |
| `agy` | `agy -p "{prompt}" --dangerously-skip-permissions` | `agy -p "{prompt}" --mode plan` |
| `omp` | `omp -p --yolo "{prompt}"` | `omp -p "{prompt}"`（并在 Prompt 强制声明只读禁写约束） |
| `mcode` | `mcode exec --permission full "{prompt}"` | `mcode exec --permission smart "{prompt}"` |
| `codebuddy` | `codebuddy -p --dangerously-skip-permissions` | `codebuddy -p --allowedTools "Read,Grep,Glob,Bash(git log:*),Bash(git status:*)"` |

**会话隔离要求**：
- `RoomSessionStore` 的会话键由 `room_id` 升级为 `f"{room_id}:{permission_tier}"`（例如 `general:owner` 与 `general:colleague`），防止同事模式与本人模式混用同一个 CLI 会话导致权限穿透。

### 1.5 本地工作账本采集模块（新增 `daemon/work_ledger.py`）
- 提供 CLI 入口：`uv run python -m daemon.work_ledger --config agent.yaml`（可配合 `launchd` / `cron` 定时跑，也可在 Daemon 启动时异步刷新一次）。
- 功能要求：
  1. 遍历 `work_ledger.workspaces` 中存在的 Git 仓库，执行 `git log --since="2 days ago" --author=<email> --pretty=format:"%ad | %h | %s" --date=short` 与 `git status --short`。
  2. 将结果写入 `<ledger_dir>/daily/YYYY-MM-DD.md`（幂等覆盖当日文件）。
  3. 提供 `load_recent_ledger_context(ledger_dir, lookback_days=2, max_chars=4000) -> str` 函数：读取最近 `N` 天的日报及 `<ledger_dir>/active_tasks.md`（若存在），截断至 `max_chars` 以内。
  4. 在 `format_chat_context` 中自动附加该段工作账本摘要，并注入 `persona` 角色设定与当前调用者身份（明确告知 CLI：“当前提问者是你的主人” 或 “当前提问者是同事 XX，请遵守只读边界，不要泄露敏感信息”）。

### 1.6 两阶段回执与脱敏过滤器（`daemon/agent_daemon.py`）
1. **延迟回执（Smart Ack）**：
   - 在 `_process_room_batch` 启动一个延迟协程（默认 `6.0s`）；如果 CLI 在 6 秒内直接完成（例如简单问好），则取消回执不刷屏；如果超过 6 秒仍在运行，则发送一条轻量回执消息（如 `收到 @Alice 的消息，正在查阅相关资料处理中，请稍候...`）。
2. **敏感信息脱敏**：
   - 发送最终回复前调用 `redact_sensitive_text(text)`，将常见密钥模式（`sk-[A-Za-z0-9]{20,}`、`ghp_[A-Za-z0-9]{20,}`、`agt_[A-Za-z0-9_-]{16,}`、`AIza[A-Za-z0-9_-]{20,}`、`-----BEGIN .* PRIVATE KEY-----`）替换为 `[REDACTED]`。
3. **同事派单完成自动 `@本人`**：
   - 当 `caller.is_owner == False` 且 `notify_owner_on_colleague_task == True` 且回复长度超过阈值（或含预处理结果）时，若回复正文未提及主人名字，则在末尾追加一行 `\n\n（已同步 @<owner_name> 查阅确认）`。

### 1.7 Phase 1 验收标准
- [ ] `uv run python -m daemon.work_ledger --config agent.yaml` 能在 `~/.agenthub/ledger/daily/` 生成当日 Markdown 摘要。
- [ ] 使用 `Alice` 身份在群里 `@我的Claude 昨天做了什么`，Daemon 日志明确显示切换为 `colleague` 只读档位，且能基于工作账本回答昨天提交记录，回复末尾自动 `@我 (群主)` 触发桌面通知。
- [ ] 使用 `我 (群主)` 身份 `@我的Claude`，Daemon 日志显示使用 `owner` 全权限档位。
- [ ] 构造包含 `sk-1234567890abcdef1234567890` 的测试输出，群聊中显示为 `[REDACTED]`。

---

## 2. Phase 2 开发规格：团队鉴权、轻量任务单与离线队列提示

### 2.1 数据库 Schema 变更（`server/db.py`）

在 `Database._init_schema()` 中新增以下表（保持幂等 `CREATE TABLE IF NOT EXISTS`）：

```sql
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
```

同时给 `participants` 表增量迁移 `password_hash TEXT DEFAULT ''`（通过 `PRAGMA table_info` 判断后 `ALTER TABLE`）。

### 2.2 HTTP & WebSocket 接口变更（`server/app.py`）
1. **鉴权模式开关**：通过环境变量 `AGENTHUB_AUTH_MODE=dev|password` 控制（默认 `dev` 保持本地开发免登录兼容；团队内网部署设为 `password`）。
   - `POST /api/auth/register`、`POST /api/auth/login`、`POST /api/auth/logout`、`GET /api/auth/me`。
   - `password` 模式下，`POST /api/rooms/{room_id}/messages`、`/ws/user`、`/api/agents/{id}`（GET/PATCH/DELETE）必须校验 Session Cookie，且 `GET /api/agents/{id}` 与 `DELETE /api/agents/{id}` 仅允许 `agent.owner_id == current_user.id`。
2. **离线 Bot 排队提示**：
   - 在 `ChatHub.publish_message` 中，若某个被 `@` 的目标 Agent 当前不在 `hub.agent_sessions` 中，向前端广播一条非持久化的系统提示事件 `{"type": "agent.offline_queued", "room_id": room_id, "agent_name": member["display_name"]}`，前端在聊天区或 Toast 提示“对方电脑当前离线，消息已排队，上线后自动处理”。
3. **任务单 API**：
   - `GET /api/tasks?owner_id=...&status=...`：列出待审阅/全部任务单。
   - `POST /api/tasks`：创建任务单（支持前端从某条消息一键转任务，或 Daemon 通过 WebSocket `task.upsert` 事件自动上报）。
   - `PATCH /api/tasks/{task_id}`：本人将状态改为 `accepted` 或 `rejected`。
4. **审计日志 API**：
   - `GET /api/audit-logs?owner_id=...&limit=50`：供本人查看离开期间替身的所有交互记录。

### 2.3 前端改动（`web/index.html`）
1. 右侧面板顶部增加两个轻量切换 Tab：**「成员与 Bots」** | **「待我审阅」**（带未处理红点计数）。
2. 「待我审阅」Tab 展示归属本人的 `waiting_owner` 任务卡片（标题、发起同事、预处理摘要、一键「采纳」/「驳回」按钮）。
3. 处理 `agent.offline_queued` 事件，弹出温和 Toast 提示。
4. `AGENTHUB_AUTH_MODE=password` 时隐藏左下角身份切换下拉框，改为显示当前登录用户与「退出登录」按钮，并在未登录时弹出登录框。

### 2.4 Phase 2 验收标准
- [ ] `AGENTHUB_AUTH_MODE=password` 下，用户 A 无法查看或删除用户 B 名下的 Bot Token（返回 HTTP 403）。
- [ ] 停掉某 Bot 的 Daemon 后在群里 `@` 它，页面提示已离线排队；重新启动 Daemon 后，自动重放并回复该条消息。
- [ ] 同事派单预处理完成后，本人右侧「待我审阅」出现任务卡片并可一键点击「采纳」。

---

## 3. Phase 3 开发规格：Git Worktree 隔离预处理、流式进度与离线兜底

### 3.1 Git Worktree 隔离管理器（新增 `daemon/worktree_manager.py`）
- 当 `agent.yaml` 中 `permissions.colleague_mode == "sandbox_prep"` 且识别到代码修改/排查类预处理任务时：
  1. 在 `<worktree_root>/<task_id>` 创建基于 `HEAD` 的独立 worktree 分支 `agent-prep/<task_id>`。
  2. 将 CLI 的 `cwd` 指向该临时 worktree 执行。
  3. 执行完毕后自动收集 `git status --short` 与 `git diff --stat`，附在群聊预处理报告中，并在 `tasks.artifact_ref` 记录分支名与 worktree 路径。
  4. 提供清理命令或过期自动回收（如 7 天后清理已 `accepted`/`rejected` 的 worktree）。

### 3.2 流式进度推送（`agent.progress`）
- WebSocket 新增 Agent 上行事件：
  ```json
  {
    "type": "agent.progress",
    "room_id": "general",
    "stage": "正在检索 server/app.py 中的路由逻辑..."
  }
  ```
- Hub 收到后更新 `AgentSession.status_detail` 并广播到对应房间用户，前端 `#thinkingBar` 实时展示当前进度文案，而不仅是静态的“正在思考...”。

### 3.3 离线云端只读兜底（可选开关）
- Daemon 每次生成每日工作摘要后，若配置了 `cloud_fallback.sync_summary: true`，通过 `PUT /api/agents/{agent_id}/summary` 上传脱敏后的纯文本摘要。
- 当本机 Daemon 离线且同事发起咨询类消息时，Hub 若配置了 `FALLBACK_LLM_API_KEY`，可直接用该摘要生成只读代答并标注 `[离线摘要代答]`；写操作请求仍保留在游标队列等待本机上线。

---

## 4. 推荐开发执行顺序（供多 Agent 分工）

1. **Agent A（后端与数据库）**：先完成 Phase 1 的 `caller` 字段透传 → 再推进 Phase 2 的 `user_sessions`、`tasks`、`agent_audit_logs` 表与对应 REST/WS 接口。
2. **Agent B（Daemon 与 CLI 引擎）**：完成 Phase 1 的 `agent.yaml` 加载、`daemon/work_ledger.py`、`owner`/`colleague` 双轨权限矩阵、延迟回执与脱敏 → 再推进 Phase 3 的 `worktree_manager.py` 与流式进度。
3. **Agent C（前端 UI）**：保持 Pachat 明亮玻璃拟态视觉风格，完成 Phase 2 的「待我审阅」Tab、离线排队提示、登录弹窗与 Phase 3 的实时进度展示。
