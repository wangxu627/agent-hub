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
