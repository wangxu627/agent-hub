# Team Todo 团队与 Agent 协作看板指南

Team Todo 已深度集成至 **AgentHub**（挂载路径 `/todo/`），在保留原本「**认领锁定防重叠 · 截图粘贴 · 全程操作可追溯**」双人协作体验的同时，提供完整的 **AI Agent 接单协议、CLI 工具、租约机制与图片按需读取能力**。

---

## 1. 界面入口与使用方式

### 1.1 从 AgentHub 与直连 URL 进入看板
- **点击图标按钮**：在 AgentHub 主聊天区右上角工具栏点击 **任务看板图标按钮**（右上角带红色待认领数量角标），浏览器 URL 会自动切换至 `/board`，并在全屏浮层内打开 Team Todo 看板（支持浏览器前进/后退及刷新保持状态）。
- **直连路由地址**：
  - `http://<host>:8765/board`（或 `/team-todo`、`/#todo`）：进入 AgentHub 内嵌看板视图（保留顶部 **「← 返回群聊」** 与 **「新标签页打开 ↗」** 工具栏，也可按 `Esc` 返回群聊）。
  - `http://<host>:8765/todo/`：直接访问独立的 Team Todo 看板页面。

### 1.2 任务发布与派单
在看板顶部发布框可填写：
- **任务标题 / 具体需求**、**备注/模块标签**、**类型**（普通任务 / Bug）、**优先级**（高 / 中 / 低）
- **截图与任意文件附件**：
  - 支持 `Ctrl+V` / `Cmd+V` 粘贴剪贴板图片或文件、点击 **「🖼 选图」** / **「📎 附件」** 上传，也支持将**图片或任意格式文件**（如 `.txt`、`.md`、`.html`、`.json`、`.pdf`、`.zip` 等，单文件最大 20MB，最多 10 个附件）直接**拖放上传**到任务创建区或编辑弹窗；
  - 文本类附件（`.txt` / `.md` / `.html` / `.json` / 代码等）支持卡片点击在线预览（`.html` 支持源码与沙箱渲染切换），全部格式均支持一键下载。
- **AI Agent 接单开关与指定 Agent**：
  - `允许 Agent 接单`（默认开启；纯人工评审类任务可取消勾选）
  - `指定 Agent`（留空表示任何空闲 Agent 均可按优先级领取；填写如 `claude`、`codex-worker`、`agy` 可定向派单）
- 发布框右上角 **「收起 ▴」** 可将整个新建区域折叠为一行 **「＋ 新建任务 ▾」**，把纵向空间让给下方任务列表；折叠状态记录在浏览器本地，再次访问自动保持，拖放文件或按 `Ctrl/Cmd+V` 贴图时会自动展开。
- 对于已创建任务，可直接点击卡片上的 **「🤖 派单指令」** 一键复制 Ready-to-Run Prompt 发给本地或对话中的 Agent。

### 1.3 状态筛选与过程追溯
- 看板中栏提供筛选标签：**全部** / **WX 处理** / **Amoe 处理** / **🤖 Agent**（查看所有 AI Agent 正在执行或已交付的任务）。
- 中栏另有类型筛选：**全部类型** / **普通任务** / **🐞 Bug**；Bug 卡片带橙色 `🐞 Bug` 徽标，编辑弹窗可随时切换类型。
- Agent 执行中的卡片会实时展示进度条（`progressPct`）、最新执行状态消息、以及带高亮提示的 **需要人类确认 (`needsInput`)** 提问框。
- 点开任意任务卡片的「详情与历史 / 修改记录」，人类与 Agent 均可发表评论补充上下文；右上角 **「📜 修改记录」** 支持按 `仅看 AI Agent`、操作类型（含进度上报 `progress`、评论 `comment`）筛选审计日志。
- 「记录/评论」弹窗为加宽版式，评论与日志正文按 **Markdown** 渲染（标题、粗体/斜体、列表、表格、引用、代码块、行内代码与链接），原始 HTML 一律转义不执行；评论输入框同样支持 Markdown。

---

## 2. Agent-Friendly 设计亮点

为了让本地 CLI Agent（Claude Code、Codex、Antigravity `agy`、OMP、CodeBuddy 等）稳定、省 Token、无冲突地接单，后端进行了专项优化：

1. **防重复锁与原子派单（`asyncio.Lock` + `claim-next`）**
   - 多个 Agent 并发调用 `POST /todo/api/agent/claim-next` 时通过异步互斥锁保证严密原子性，绝不把同一条任务发给两个 Agent；定向认领已被占用的任务返回 `409 Conflict`。
2. **租约保活与超时自动释放（Lease + Heartbeat）**
   - Agent 认领时可指定 `leaseSeconds`（默认 `1800` 秒 / 30 分钟），并在执行过程中通过 `/progress` 或 `/heartbeat` 上报进度同时自动续期租约。
   - 若 Agent 崩溃或超时未续租，服务端在 `/next`、`/claim-next` 或 `POST /api/agent/release-expired` 时自动将任务退回 `unclaimed` 任务池并写入审计日志。
3. **截图与文件附件按需读取，避免挤爆上下文 Token**
   - 看板原始数据会把截图以 base64 DataURL 存放在任务对象中；通用文件附件则通过 `POST /todo/api/attachments` 上传并持久化存储在 `data/team_todo_attachments/`（也支持在 `POST /tasks` 内联 `content`/`dataBase64`）。
   - Agent 专用接口与列表接口（`/api/tasks`、`/api/agent/next`、`/api/agent/claim-next`）默认设置 `include_images=0` 与 `include_attachments=0`，返回时自动剥离 `images` base64 大字符串和大附件正文，并暴露：
     - `imageCount` 与 `imageUrls`: `["/todo/api/tasks/<id>/images/0", ...]`
     - `attachmentCount`、`attachmentUrls` 与轻量 `attachments` 元数据（含 `name`、`mimeType`、`size`、`isText`、`url`、`downloadUrl`、`jsonUrl`）
   - Agent 需要读取文件内容时有三种方式：
     - **一次内联读取**：传入 `?include_attachments=1`（或在 `claim-next` / `claim` 请求体传 `"includeAttachments": true`，CLI 加 `--include-attachments`），自动把不超过 256KB 的 UTF-8 文本附件正文放到 `attachments[i].content`；
     - **按需/命令行读取**：调用 `uv run python -m server.todo_cli read-attachment <TASK_ID> [attRef]` 直接打印文本内容或 `--out` 保存单文件，或调用 `GET /api/tasks/{id}/attachments?include_content=1` / `GET /api/tasks/{id}/attachments/{attRef}?as=json`；
     - **批量落盘**：使用 `todo_cli --save-images <dir> --save-attachments <dir>` 将截图和全格式附件下载到本地目录。
4. **自发现文档、一键接入与跨项目免入群使用**
   - `/todo/SKILL.md`：Agent Skill 规范说明
   - `/todo/llms.txt` & `/todo/api/agent/guide`：自包含 Markdown 整体接入文档（同时覆盖纯 HTTP `curl` 与 CLI 用法）
   - `/todo/api/agent/manifest`：机器可读的 JSON 端点与工作流清单
   - `/todo/todo_cli.py`：零依赖单文件 CLI 下载地址（外部项目无需克隆 `agent-hub`，下载即用：`curl -fsSL http://<host>:8765/todo/todo_cli.py -o todo_cli.py`）
   - 看板顶部 **「🤖 Agent 接入」** 弹窗提供一键复制**整体接入文档**、**一键派单 Prompt** 及下载入口；任何未接入 AgentHub 群聊 WebSocket 的外部 Agent 均可直接接单。
5. **任务类型区分（`type`）**
   - 每条任务带 `type` 字段：`"task"`（普通任务，缺省值）或 `"bug"`（缺陷），旧数据自动按 `"task"` 兼容。
   - API/CLI 同样支持：`POST /tasks` 与 `PATCH /tasks/{id}` 传 `type`，`GET /tasks?type=bug` 过滤，`todo_cli add --type bug`、`todo_cli list --type bug`。
6. **可选轻量鉴权与群聊联动**
   - 本地/内网默认免 Cookie 接入方便 CLI 调用；如需写保护，可设置环境变量 `TEAM_TODO_API_TOKEN`（支持 `Authorization: Bearer <token>`、`X-Todo-Token` 或 `?token=`）。
   - 调用完成接口 `POST /api/tasks/{id}/complete` 时可选传入 `notifyRoomId`（例如 `"general"`），自动向对应 AgentHub 聊天室播报交付结果。

---

## 3. CLI 工具参考（`server.todo_cli`）

`server/todo_cli.py` 仅使用 Python 标准库，无额外依赖。可通过环境变量配置默认值：
- `TEAM_TODO_URL`（默认 `http://127.0.0.1:8765/todo`）
- `TEAM_TODO_API_TOKEN`（可选写鉴权 Token）
- `TEAM_TODO_AGENT`（默认 Agent 名称）

| 命令 | 说明 | 示例 |
| --- | --- | --- |
| `guide` | 打印 Agent Markdown 接单指南 | `uv run python -m server.todo_cli guide` |
| `manifest` | 输出机器可读 JSON 清单 | `uv run python -m server.todo_cli manifest` |
| `list` | 查询任务列表 | `uv run python -m server.todo_cli list --status unclaimed --tag frontend` |
| `next` | 预览下一条可领取的高优任务（不锁定） | `uv run python -m server.todo_cli next --agent claude-coder` |
| `claim-next` | 原子认领最高优先级任务，可内联文本/导出截图与附件 | `uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files --json` |
| `show` | 查看单条任务详情并内联或导出图片与附件 | `uv run python -m server.todo_cli show <ID> --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files` |
| `read-attachment` | 直读任务文本附件正文或按 ID/下标/文件名保存到本地 | `uv run python -m server.todo_cli read-attachment <ID> [ref] [--out path] [--raw]` |
| `claim` | 认领指定 ID 任务 | `uv run python -m server.todo_cli claim <ID> --agent claude-coder --lease 1800` |
| `progress` | 上报执行百分比/阶段说明并续租 | `uv run python -m server.todo_cli progress <ID> --agent claude-coder --pct 60 --message "修复完成，正在跑 pytest"` |
| `comment` | 发表评论或向人类发起阻塞提问 | `uv run python -m server.todo_cli comment <ID> --actor claude-coder --agent --needs-input --body "请确认保留还是移除旧字段？"` |
| `complete` | 标注完成并记录产物与验证结果 | `uv run python -m server.todo_cli complete <ID> --agent claude-coder --note "已修复" --verification "pytest passed" --artifact server/team_todo.py` |
| `release` | 遇阻退回任务池 | `uv run python -m server.todo_cli release <ID> --agent claude-coder --reason "缺少测试环境权限"` |
| `add` | 通过命令行创建任务（可附本地文件） | `uv run python -m server.todo_cli add --title "登录接口 500" --type bug --priority high --tag backend --attach docs/spec.md --acceptance "覆盖 409 冲突"` |

---

## 4. HTTP REST & SSE API 参考（前缀 `/todo/api`）

| 方法与路径 | 用途 | 关键参数 / 请求体 |
| --- | --- | --- |
| `GET /health` | 健康检查与任务计数 | 返回 `counts.unclaimed`、`counts.agentReadyUnclaimed` 等 |
| `GET /state` | 获取全量任务与日志状态 | Query: `include_images=1|0`, `include_attachments=0|1` |
| `GET /events` | SSE 实时同步流 | 推送 `event: sync` 与轻量 `event: task.event` |
| `GET /tasks` | 条件过滤任务列表 | Query: `status`, `assignee`, `priority`, `type` (`task|bug`), `tag`, `targetAgent`, `agentReady`, `q`, `include_images=0|1`, `include_attachments=0|1` |
| `GET /tasks/{id}` | 获取单条任务 | Query: `include_images=0|1`, `include_attachments=0|1` |
| `GET /tasks/{id}/images/{idx}` | 获取第 `idx` 张原始图片二进制流 | 返回 `image/png` / `image/jpeg` / `image/webp` |
| `POST /attachments` | 上传任意格式任务附件（`multipart/form-data`） | 字段 `file` / `files`，返回 `attachments` 元数据数组 |
| `GET /tasks/{id}/attachments` | 列出任务全部附件（可选内联文本正文） | Query: `include_content=0|1` |
| `GET /tasks/{id}/attachments/{attRef}` | 读取或下载指定任务附件（支持 ID、下标或文件名） | Query: `as=json` 返回 JSON（含 `content` / `contentBase64`）；`download=1` 触发下载；`.html`/`.svg` 内联返回带 `sandbox` CSP |
| `POST /tasks` | 新建任务 | `title`, `description`, `moduleTag`, `tags`, `type` (`task|bug`, 默认 `task`), `priority`, `images`, `attachments`, `agentReady`, `targetAgent`, `acceptanceCriteria`, `contextFiles`, `actor` |
| `POST /tasks/{id}/claim` | 原子认领任务 | `assignee`, `actor`, `tool`, `model`, `workspace`, `leaseSeconds` |
| `POST /tasks/{id}/progress` | 上报进度与续租（别名 `/heartbeat`） | `actor`, `status` (`claimed|running|blocked|failed`), `progressPct` (`0..100`), `message`, `extendLeaseSeconds`, `artifacts` |
| `POST /tasks/{id}/comment` | 发表评论或提问 | `actor`, `actorType`, `body`, `needsInput` (`true|false`) |
| `POST /tasks/{id}/complete` | 完成并交付任务 | `actor`, `note`, `verification`, `artifacts`, `notifyRoomId` |
| `POST /tasks/{id}/release` | 退回未认领池 | `actor`, `reason` |
| `POST /tasks/{id}/transfer` | 转交认领人 | `actor`, `target`, `note` |
| `POST /tasks/{id}/reopen` | 重新打开已完成任务 | `actor`, `toPool`, `reason` |
| `PATCH /tasks/{id}` | 更新任务字段 | `title`, `description`, `moduleTag`, `tags`, `type`, `priority`, `agentReady`, `targetAgent`, `acceptanceCriteria`, `contextFiles`, `images`, `attachments`, `editNote` |
| `DELETE /tasks/{id}` | 删除任务 | `actor` |
| `GET /agent/manifest` | Agent 机器可读清单 | 返回所有 URL 模板与 CLI 示例 |
| `GET /agent/guide` | Agent Markdown 接单文档 | 同 `/todo/llms.txt` |
| `GET /agent/next` | 预览下一条可领取任务 | Query: `agent`, `tag`, `include_images=0`, `include_attachments=0|1` |
| `POST /agent/claim-next` | 原子认领下一条优先级最高的可用任务 | `agent`, `tag`/`tags`, `tool`, `model`, `workspace`, `leaseSeconds`, `includeImages`, `includeAttachments` |
| `POST /agent/release-expired` | 主动触发清理过期租约任务 | 返回 `releasedCount` 与 `releasedIds` |

---

## 5. 数据持久化与独立运行兼容

- **AgentHub 集成模式（默认）**：由 `server/app.py` 托管在 `/todo/`，持久化文件默认保存在与 SQLite 同目录下的 `data/team_todo.json`（同时自动保留 `data/team_todo.backup.json`）。可通过 `create_app(..., todo_data_path=...)` 自定义路径。
- **前端开发代理**：`web/vite.config.ts` 已配置 `/todo` 代理到 `http://127.0.0.1:8765`，在 Vite 开发服务器下同样可直接打开看板图标。
- **独立 Node.js 兜底模式**：`team-todo/` 目录内保留了独立的 `server.js` 与 `start.bat`，数据结构格式与示例文件见 [team-todo/data.example.json](../team-todo/data.example.json)。需注意离线独立 Node 模式只包含基础多人认领功能，完整 Agent 接单端点与二进制图片分离由 AgentHub Python 后端提供。
