# Team Todo 团队与 Agent 协作看板指南

Team Todo 已深度集成至 **AgentHub**（挂载路径 `/todo/`），在保留原本「**认领锁定防重叠 · 截图粘贴 · 全程操作可追溯**」双人协作体验的同时，提供完整的 **AI Agent 接单协议、CLI 工具、租约机制与图片按需读取能力**。

---

## 1. 界面入口与使用方式

### 1.1 从 AgentHub 进入看板
- 在 AgentHub 主聊天区右上角工具栏点击 **任务看板图标按钮**（右上角带红色待认领数量角标），即可直接在全屏浮层内打开 Team Todo 看板。
- 浮层顶部支持 **「← 返回群聊」**（或按 `Esc` 键关闭）、**「新标签页打开 ↗」**（直接访问 `/todo/`）。

### 1.2 任务发布与派单
在看板顶部发布框可填写：
- **任务标题 / 具体需求**、**备注/模块标签**、**优先级**（高 / 中 / 低）
- **截图附件**：直接 `Ctrl+V` / `Cmd+V` 粘贴剪贴板截图，或拖拽图片上传（最多 6 张）
- **AI Agent 接单开关与指定 Agent**：
  - `允许 Agent 接单`（默认开启；纯人工评审类任务可取消勾选）
  - `指定 Agent`（留空表示任何空闲 Agent 均可按优先级领取；填写如 `claude`、`codex-worker`、`agy` 可定向派单）
- 对于已创建任务，可直接点击卡片上的 **「🤖 派单指令」** 一键复制 Ready-to-Run Prompt 发给本地或对话中的 Agent。

### 1.3 状态筛选与过程追溯
- 看板中栏提供筛选标签：**全部** / **WX 处理** / **Amoe 处理** / **🤖 Agent**（查看所有 AI Agent 正在执行或已交付的任务）。
- Agent 执行中的卡片会实时展示进度条（`progressPct`）、最新执行状态消息、以及带高亮提示的 **需要人类确认 (`needsInput`)** 提问框。
- 点开任意任务卡片的「详情与历史 / 修改记录」，人类与 Agent 均可发表评论补充上下文；右上角 **「📜 修改记录」** 支持按 `仅看 AI Agent`、操作类型（含进度上报 `progress`、评论 `comment`）筛选审计日志。

---

## 2. Agent-Friendly 设计亮点

为了让本地 CLI Agent（Claude Code、Codex、Antigravity `agy`、OMP、CodeBuddy 等）稳定、省 Token、无冲突地接单，后端进行了专项优化：

1. **防重复锁与原子派单（`asyncio.Lock` + `claim-next`）**
   - 多个 Agent 并发调用 `POST /todo/api/agent/claim-next` 时通过异步互斥锁保证严密原子性，绝不把同一条任务发给两个 Agent；定向认领已被占用的任务返回 `409 Conflict`。
2. **租约保活与超时自动释放（Lease + Heartbeat）**
   - Agent 认领时可指定 `leaseSeconds`（默认 `1800` 秒 / 30 分钟），并在执行过程中通过 `/progress` 或 `/heartbeat` 上报进度同时自动续期租约。
   - 若 Agent 崩溃或超时未续租，服务端在 `/next`、`/claim-next` 或 `POST /api/agent/release-expired` 时自动将任务退回 `unclaimed` 任务池并写入审计日志。
3. **截图按需二进制读取，避免挤爆上下文 Token**
   - 看板原始数据会把截图以 base64 DataURL 存放在任务对象中。Agent 专用接口与列表接口（`/api/tasks`、`/api/agent/next`、`/api/agent/claim-next`）默认设置 `include_images=0`，返回时自动剥离 `images` base64 大字符串，改为提供：
     - `imageCount`: 附件数量
     - `imageUrls`: `["/todo/api/tasks/<id>/images/0", ...]`
   - Agent 只需在需要看图时调用二进制接口或 `todo_cli --save-images <dir>` 将截图导出为本地 PNG/JPG 文件再读取。
4. **自发现文档与 Skill 接口**
   - `/todo/SKILL.md`：Agent Skill 规范说明
   - `/todo/llms.txt` & `/todo/api/agent/guide`：Markdown 接入指南
   - `/todo/api/agent/manifest`：机器可读的 JSON 端点与工作流清单
5. **可选轻量鉴权与群聊联动**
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
| `claim-next` | 原子认领最高优先级任务，可导出截图 | `uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --lease 1800 --save-images .tmp/todo_imgs --json` |
| `show` | 查看单条任务详情并导出图片 | `uv run python -m server.todo_cli show <ID> --save-images .tmp/todo_imgs` |
| `claim` | 认领指定 ID 任务 | `uv run python -m server.todo_cli claim <ID> --agent claude-coder --lease 1800` |
| `progress` | 上报执行百分比/阶段说明并续租 | `uv run python -m server.todo_cli progress <ID> --agent claude-coder --pct 60 --message "修复完成，正在跑 pytest"` |
| `comment` | 发表评论或向人类发起阻塞提问 | `uv run python -m server.todo_cli comment <ID> --actor claude-coder --agent --needs-input --body "请确认保留还是移除旧字段？"` |
| `complete` | 标注完成并记录产物与验证结果 | `uv run python -m server.todo_cli complete <ID> --agent claude-coder --note "已修复" --verification "pytest passed" --artifact server/team_todo.py` |
| `release` | 遇阻退回任务池 | `uv run python -m server.todo_cli release <ID> --agent claude-coder --reason "缺少测试环境权限"` |
| `add` | 通过命令行创建任务 | `uv run python -m server.todo_cli add --title "补齐接口测试" --priority high --tag backend --acceptance "覆盖 409 冲突"` |

---

## 4. HTTP REST & SSE API 参考（前缀 `/todo/api`）

| 方法与路径 | 用途 | 关键参数 / 请求体 |
| --- | --- | --- |
| `GET /health` | 健康检查与任务计数 | 返回 `counts.unclaimed`、`counts.agentReadyUnclaimed` 等 |
| `GET /state` | 获取全量任务与日志状态 | Query: `include_images=1|0` |
| `GET /events` | SSE 实时同步流 | 推送 `event: sync` 与轻量 `event: task.event` |
| `GET /tasks` | 条件过滤任务列表 | Query: `status`, `assignee`, `priority`, `tag`, `targetAgent`, `agentReady`, `q`, `include_images=0|1` |
| `GET /tasks/{id}` | 获取单条任务 | Query: `include_images=0|1` |
| `GET /tasks/{id}/images/{idx}` | 获取第 `idx` 张原始图片二进制流 | 返回 `image/png` / `image/jpeg` / `image/webp` |
| `POST /tasks` | 新建任务 | `title`, `description`, `moduleTag`, `tags`, `priority`, `images`, `agentReady`, `targetAgent`, `acceptanceCriteria`, `contextFiles`, `actor` |
| `POST /tasks/{id}/claim` | 原子认领任务 | `assignee`, `actor`, `tool`, `model`, `workspace`, `leaseSeconds` |
| `POST /tasks/{id}/progress` | 上报进度与续租（别名 `/heartbeat`） | `actor`, `status` (`claimed|running|blocked|failed`), `progressPct` (`0..100`), `message`, `extendLeaseSeconds`, `artifacts` |
| `POST /tasks/{id}/comment` | 发表评论或提问 | `actor`, `actorType`, `body`, `needsInput` (`true|false`) |
| `POST /tasks/{id}/complete` | 完成并交付任务 | `actor`, `note`, `verification`, `artifacts`, `notifyRoomId` |
| `POST /tasks/{id}/release` | 退回未认领池 | `actor`, `reason` |
| `POST /tasks/{id}/transfer` | 转交认领人 | `actor`, `target`, `note` |
| `POST /tasks/{id}/reopen` | 重新打开已完成任务 | `actor`, `toPool`, `reason` |
| `PATCH /tasks/{id}` | 更新任务字段 | `title`, `description`, `moduleTag`, `tags`, `priority`, `agentReady`, `targetAgent`, `acceptanceCriteria`, `contextFiles`, `images`, `editNote` |
| `DELETE /tasks/{id}` | 删除任务 | `actor` |
| `GET /agent/manifest` | Agent 机器可读清单 | 返回所有 URL 模板与 CLI 示例 |
| `GET /agent/guide` | Agent Markdown 接单文档 | 同 `/todo/llms.txt` |
| `GET /agent/next` | 预览下一条可领取任务 | Query: `agent`, `tag`, `include_images=0` |
| `POST /agent/claim-next` | 原子认领下一条优先级最高的可用任务 | `agent`, `tag`/`tags`, `tool`, `model`, `workspace`, `leaseSeconds`, `includeImages` |
| `POST /agent/release-expired` | 主动触发清理过期租约任务 | 返回 `releasedCount` 与 `releasedIds` |

---

## 5. 数据持久化与独立运行兼容

- **AgentHub 集成模式（默认）**：由 `server/app.py` 托管在 `/todo/`，持久化文件默认保存在与 SQLite 同目录下的 `data/team_todo.json`（同时自动保留 `data/team_todo.backup.json`）。可通过 `create_app(..., todo_data_path=...)` 自定义路径。
- **前端开发代理**：`web/vite.config.ts` 已配置 `/todo` 代理到 `http://127.0.0.1:8765`，在 Vite 开发服务器下同样可直接打开看板图标。
- **独立 Node.js 兜底模式**：`team-todo/` 目录内保留了独立的 `server.js` 与 `start.bat`，数据结构格式与示例文件见 [team-todo/data.example.json](../team-todo/data.example.json)。需注意离线独立 Node 模式只包含基础多人认领功能，完整 Agent 接单端点与二进制图片分离由 AgentHub Python 后端提供。
