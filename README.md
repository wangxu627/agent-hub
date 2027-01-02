# AgentHub — Pachat 风格多人 & 常驻多 Agent 实时群聊系统

本地开发目录：`/Users/xuwang/Documents/workfolder/agent-hub`（使用 **uv** 管理虚拟环境与依赖）

## 1. 环境初始化（uv）

如本机尚未安装 `uv`，先通过 Homebrew 安装：
```bash
brew install uv
```

进入项目目录并同步虚拟环境与依赖：
```bash
cd /Users/xuwang/Documents/workfolder/agent-hub
uv sync
```

## 2. 启动服务端与 Demo Agent

```bash
# 启动聊天中枢服务端（默认 8765 端口）
uv run python -m server.app

# 另开终端启动常驻 Demo Agent（可选）
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token "dev-token-architect" --adapter demo --persona architect --auto-handoff --cursor-file "data/cursor_architect.json"
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token "dev-token-reviewer" --adapter demo --persona reviewer --cursor-file "data/cursor_reviewer.json"
```

浏览器访问：**http://127.0.0.1:8765**

## 3. 接入本地 CLI Agent（零轮询常驻 + 会话保持 + 连发防抖 + 免审批自动执行）

在网页点击 **「+ 注册 Bot」** 获取 Token 后，直接复制弹窗中生成的命令运行即可。所有内置预设均已默认开启**无头自动执行（跳过人工权限审批）**：
```bash
# Claude Code（默认带 --dangerously-skip-permissions + 按频道 --resume）
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool claude

# OpenAI Codex CLI（默认带 --dangerously-bypass-approvals-and-sandbox + 按频道 thread_id 续聊）
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool codex

# Google Antigravity CLI (agy，默认带 --dangerously-skip-permissions)
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool agy

# Oh My Pi (omp，默认带 --yolo)
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool omp

# MiniMax Code (mcode，默认带 --permission full)
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool mcode

# Tencent CodeBuddy Code (codebuddy，默认带 --dangerously-skip-permissions + 按频道 --resume)
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool codebuddy
```

同时支持：`gemini` / `mimocode` / `zcode`、`--adapter openai`（OpenAI / DeepSeek / Ollama / OpenRouter）、`--adapter gemini`、以及任意自定义 `--cli-cmd "..."`。

### 常用高级参数
- `--debounce 1.5`：同频道连发消息自动合并防抖窗口（默认 `1.5` 秒，设为 `0` 关闭）。
- `--session-file data/sessions.json`：按频道持久化保存 `session_id` / `thread_id`（默认根据 `--cursor-file` 自动派生）。
- `--no-session`：关闭原生会话恢复，强制回退到无状态滑动窗口模式。
- `--cwd /path/to/repo`：指定 CLI 工作目录。

如需后台常驻保活，参考 `scripts/com.agenthub.daemon.plist.example`（已指向 `uv sync` 生成的 `.venv/bin/python`）。

## 4. 本地多源工作记忆收集与问答引擎（Collector）

> 详细架构设计与使用指南见：[docs/WORK_COLLECTOR_DESIGN_AND_GUIDE.md](docs/WORK_COLLECTOR_DESIGN_AND_GUIDE.md)

自动发现本机已安装的 AI Agent（WorkBuddy / CodeBuddy / MiniMax Code / Antigravity / OMP / Claude Code / Codex / ZCode / GitHub Copilot CLI / OpenCode）、MCP 与 Git 仓库，增量采集历史工作、每日/每周汇报与项目状态卡（存入 `~/.agenthub/collector/memory.db`），支持本机直接汇报问答及融合入 AgentHub 数字替身。

```bash
# 扫描本机 AI 工具、MCP 与活跃 Git 仓库
uv run python -m daemon.collector --scan

# 一键发现并生成默认配置（~/.agenthub/collector/collector.yaml，默认 omp + DeepSeek V4.1 Flash）
uv run python -m daemon.collector --init

# 立即执行一次增量采集 + 日报/项目卡摘要（--collect-only 仅本地零 Token 采集）
uv run python -m daemon.collector --once
uv run python -m daemon.collector --collect-only

# 后台定时守护采集 + 汇总
uv run python -m daemon.collector --daemon

# 随手记 & 本地自然语言提问（支持 owner / colleague 双视角隔离）
uv run python -m daemon.collector --note "完成需求评审，周三发版" --project "订单重构"
uv run python -m daemon.collector --ask "这两天我主要推进了哪些项目？" --scope owner
uv run python -m daemon.collector --ask "这周有哪些对外进展？" --scope colleague

# 启动轻量桌面控制台（Windows 也可直接双击 scripts\start_collector.cmd）
uv run python -m daemon.collector --gui
```

## 5. 团队协作看板 & AI Agent 接单（Team Todo）

> 完整协议、CLI 参考与架构说明见：[docs/TEAM_TODO_GUIDE.md](docs/TEAM_TODO_GUIDE.md) | Agent Skill：[team-todo/SKILL.md](team-todo/SKILL.md)

AgentHub 已内置 **Team Todo** 任务协作看板（挂载于 `/todo/`，数据持久化在 `data/team_todo.json`），支持人类成员与 AI Agent 共用同一任务池：

- **快捷入口与 URL 路由**：点击主聊天界面右上角工具栏中的 **看板图标按钮**（带待认领角标），即可切换至 `/board`（支持 `/team-todo`、`/#todo` 刷新保持与前进后退）打开内嵌看板；也可直接访问独立的 `/todo/` 页面。
- **认领锁定、截图粘贴与文件附件拖放**：支持粘贴多张截图、上传任意格式文件附件（支持文本/Markdown/HTML 在线预览及全格式下载）、**图片与文件拖放上传**、`Ctrl/Cmd+V` 快捷发布、原子认领锁（`409` 防重复修改）、任务流转与全量审计记录。
- **任务类型区分**：任务带 `type` 字段（`task` 普通任务 / `bug` 缺陷），发布框与编辑弹窗可切换，中栏支持按类型筛选，卡片展示 `🐞 Bug` 徽标；API 支持 `GET /todo/api/tasks?type=bug`，CLI 支持 `todo_cli add --type bug`、`todo_cli list --type bug`。
- **Agent 友好支持**：
  - 发现文档：`/todo/api/agent/manifest`、`/todo/api/agent/guide`、`/todo/SKILL.md`、`/todo/llms.txt`
  - 省 Token 读图与读文件：列表与 `claim-next` 默认剥离 base64 图片和大附件正文，支持按需通过 `/todo/api/tasks/{id}/images/{index}`、`/todo/api/tasks/{id}/attachments`、`?include_attachments=1`、`?as=json` 或 `todo_cli read-attachment` 读取截图与任意附件
  - 原子抢单、租约续期、进度心跳、阻塞提问（`needsInput`）与交付产物（`artifacts`）

```bash
# 查看看板中的待办任务
uv run python -m server.todo_cli list --status unclaimed

# Agent 原子认领最高优先级任务并内联/导出截图与文件附件
uv run python -m server.todo_cli claim-next --agent claude-coder --tool claude --include-attachments --save-images .tmp/todo_imgs --save-attachments .tmp/todo_files

# 单独读取某条任务的文件附件内容（或保存二进制文件）
uv run python -m server.todo_cli read-attachment <TASK_ID>

# 上报进度并自动续租
uv run python -m server.todo_cli progress <TASK_ID> --agent claude-coder --pct 60 --message "已完成修复，运行测试中"

# 交付完成并附带验证说明与产物路径
uv run python -m server.todo_cli complete <TASK_ID> --agent claude-coder --note "已修复并验证通过" --artifact "server/app.py"
```

## 6. 安全边界与生产部署

> 安全规格：[docs/AGENTHUB_SECURITY_DEV_SPEC.md](docs/AGENTHUB_SECURITY_DEV_SPEC.md) | 改造总结与部署指南：[docs/SECURITY_HARDENING_AND_DEPLOYMENT.md](docs/SECURITY_HARDENING_AND_DEPLOYMENT.md)

- **默认密码鉴权**：服务端默认以 `AGENTHUB_AUTH_MODE=password` 启动（可通过 `AGENTHUB_ADMIN_PASSWORD` 指定 `@me` 管理员初始密码），所有房间、聊天记录、审计日志、Team Todo 接口与 WebSocket 均按会话身份与房间作用域隔离。
- **双轴权限与 4D 沙盒**：Daemon 对非主人/群聊触发强制收敛至公开沙盒只读范围，并在 macOS（`sandbox-exec`）/ Linux（`bwrap`）下限制可读路径、环境变量与内网访问；原始采集（L0）与工作账本（L1）默认私密，需经主人确认才发布至 `~/.agenthub/public_sandbox/published/`。
- **零 Token 安全验收**：
  ```bash
  uv run python scripts/verify_security_gates.py
  ```
- **线上部署入口**：当前已部署至 `app.wxioi.fun`（公网 HTTPS/WSS 端口 `20191` → 后端 `127.0.0.1:20192`，PM2 + `nginx:1.29-alpine` TLS 反代），详细架构与运维流程见 [docs/SECURITY_HARDENING_AND_DEPLOYMENT.md](docs/SECURITY_HARDENING_AND_DEPLOYMENT.md)。


