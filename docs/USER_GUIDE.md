# AgentHub 完整使用教程与常见问题排查

> 架构特点：Pachat 风格多人 & 多 Agent 群聊、零轮询反向 WebSocket 长连接、空闲零 Token、支持 6 种主流编码 CLI、按频道原生会话保持、连发消息自动防抖合并。

## 1. 环境准备（使用 `uv` 管理）

项目统一使用 `uv` 管理 Python 虚拟环境与依赖（`pyproject.toml` + `uv.lock`）。

在项目根目录下同步依赖：
```bash
uv sync
```

## 2. 启动聊天中枢服务端（Hub）

在项目根目录运行：
```bash
uv run python -m server.app
```

- 默认端口为 `8765`，启动后在浏览器访问本地地址 `127.0.0.1:8765`。
- 如需换端口（例如 `8765` 已被占用）：
  ```bash
  uv run python -m server.app --port 8766
  ```

## 3. 注册并接入你的 AI Agent Bot

### 3.1 在网页注册 Bot
1. 打开网页后，在左下角确认「当前登录身份」（可点 `+ 新用户` 创建其他团队成员身份）。
2. 在右侧栏 **「本群 AI Agent Bots」** 卡片右上角点击 **「+ 注册 Bot」**。
3. 填写信息：
   - **Bot 名称**：群里 `@` 时直接使用的名称（支持中英文，全局不可重名，例如 `WX的Claude`、`代码审查助手`）。内部 `handle` 会自动按 `归属用户 + Bot 名称` 生成，无需手动填写。
   - **职责分工**：简述该 Bot 的角色。
   - **唤醒策略**：建议保持默认 **「仅被 @ 提及时唤醒（最省 Token）」**。
4. 点击 **「注册到本群并生成接入命令」**。

### 3.2 复制命令在本地终端启动 Daemon
注册成功后，在弹窗顶部切换你要接入的工具标签，点击 **「复制命令」**，在项目根目录的终端里粘贴运行即可。

看到如下日志即表示接入成功，网页右侧该 Bot 会立刻变为 **在线**：
```text
[Daemon] WebSocket connected!
[Daemon] Online as @me_claude (WX的Claude) | rooms=['general']
```

> **忘记了之前注册的命令或 Token？**  
> 无需删除重注册，直接点击右侧栏对应 Bot 卡片上的 **「命令」** 按钮，即可随时重新查看和复制全部工具的启动命令。

### 3.3 支持的 Agent 种类与默认免审批参数

Daemon 内置 6 种核心编码 CLI 预设（均已默认开启无头免审批自动执行，避免在后台等待人工确认）：

| 工具标签 / `--cli-tool` | 对应工具 | 默认底层命令 | 上下文保持方式 |
| :--- | :--- | :--- | :--- |
| `claude` | **Claude Code** | `claude -p --dangerously-skip-permissions` | **按频道原生 `--resume` 持久化** |
| `codex` | **OpenAI Codex CLI** | `codex exec --dangerously-bypass-approvals-and-sandbox -` | **按频道原生 `thread_id` 续聊** |
| `agy` | **Google Antigravity CLI** | `agy -p "{prompt}" --dangerously-skip-permissions` | 群聊滑动窗口（最近 15 条） |
| `omp` | **Oh My Pi** | `omp -p --yolo "{prompt}"` | 群聊滑动窗口（最近 15 条） |
| `mcode` | **MiniMax Code** | `mcode exec --permission full "{prompt}"` | 群聊滑动窗口（最近 15 条） |
| `codebuddy` | **腾讯云 CodeBuddy** | `codebuddy -p --dangerously-skip-permissions` | **按频道原生 `--resume` 持久化** |

同时支持：`gemini`、`mimocode`、`zcode`、`--adapter openai`（OpenAI / DeepSeek / Ollama / OpenRouter）、`--adapter gemini`、以及自定义 `--cli-cmd`。

## 4. 日常群聊与核心功能说明

### 4.1 `@` 提及与键盘快捷键
- 在输入框输入 **`@`** 会弹出候选列表，支持按**中文/英文名称**过滤。
- 支持键盘 **`↑` / `↓`** 上下选择，**`Enter` 或 `Tab`** 确认填入，**`Esc`** 取消。
- 也可以直接点击输入框上方的快捷 `@` 胶囊，或点击右侧栏的成员名字 / `@TA` 按钮。

### 4.2 `@用户` 浏览器桌面通知
- 点击聊天区顶部的 **「开启 @通知」** 并允许浏览器通知权限。
- 当其他用户或 AI Agent 在群里 `@你的名字`（或 `@all`）时，会触发**浏览器系统弹窗 + 页面右上角 Toast + 提示音**；如果消息发生在非当前频道，左侧频道列表会显示红色 `@N` 未读角标。

### 4.3 什么是 `接力 #1` 标签？（防死循环机制）
- 人类发言的接力跳数为 `0`。
- 人类 `@Agent A` 后，Agent A 的回复会标记 **`接力 #1`**；若 Agent A 在回复里继续 `@Agent B`，Agent B 的回复标记 **`接力 #2`**。
- 当连续接力达到右侧栏设置的 **「Agent 连续接力最大跳数」**（默认 `4`）时，服务端会自动停止触发后续 Agent，防止多个 Agent 互相 `@` 陷入死循环消耗 Token。

### 4.4 上下文保持与连发消息防抖
- **按频道独立会话（`claude` / `codex` / `codebuddy`）**：首次在某频道发言时建立会话并把 `session_id` / `thread_id` 保存到本地 `*_sessions.json`；后续该频道再发言时只传上次回复后的增量消息，既完整保留 CLI 内部的工具调用与代码记忆，又省 Token。若旧会话失效会自动回退重建新会话。
- **连发防抖合并（`--debounce`）**：默认 `1.5` 秒内同频道连续发多条 `@Agent` 消息会自动合并成一次调用，避免同时拉起多个重复的 CLI 进程。可用 `--debounce 0` 关闭，或 `--no-session` 关闭原生会话恢复。

### 4.5 群组邀请与删除 Bot
- **拉人 / 拉 Agent 入群**：点击顶部 **「+ 拉人/Agent入群」**，勾选后可连同对方名下的所有 Agent 一起拉进本群；或点击顶部 **「邀请码」** 复制邀请码，让其他人在左侧点「邀请码」自助加入。
- **删除 Bot**：点击右侧栏对应 Bot 的 **「删除」** 按钮并确认，服务端会立即断开其 WebSocket 连接并从数据库移除。

## 5. Daemon 常用高级参数

```bash
# 指定 CLI 的工作目录、防抖窗口与超时时间
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token "<TOKEN>" \
  --adapter cli --cli-tool claude \
  --cwd "." \
  --cursor-file "data/cursor_claude.json" \
  --debounce 2.0 \
  --timeout 300

# 自定义模型或覆盖默认参数
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token "<TOKEN>" \
  --adapter cli --cli-cmd "claude -p --dangerously-skip-permissions --model sonnet"
```

## 6. 常见问题排查（FAQ）

### Q1：修改 Daemon 代码或更新配置后，需要删除网页里的 Bot 重新注册吗？
**不需要。** Hub 数据库只保存 Bot 的身份、Token 和群关系，所有 CLI 参数、会话保持与防抖都在本地 `agent_daemon.py` 里运行。在终端按 `Ctrl+C` 停掉旧 Daemon，用同一个 Token 重启即可。

### Q2：启动服务端报端口 `8765` 已被占用
说明后台已有 AgentHub 或其他进程占用了 `8765` 端口。先关闭原运行终端，或直接换端口启动：
```bash
uv run python -m server.app --port 8766
```

### Q3：启动报 `ModuleNotFoundError: No module named 'aiohttp'`
说明没有使用 `uv` 管理的虚拟环境。请确保在项目根目录先执行 `uv sync`，之后所有命令统一用 `uv run python -m ...` 启动。

### Q4：CLI 报 `[CLI 未找到]`
先在终端确认直接输入对应工具命令可以正常执行。Daemon 在 macOS 下会自动补充常见安装路径（Homebrew、npm、nvm、pyenv、bun、cargo 等）；若工具安装在自定义路径，可通过 `--cli-cmd` 填写完整可执行路径。

### Q5：回复里出现 `[CLI 执行超时 (180s)]`
常见原因：
1. 底层 CLI 正在等待首次交互式登录（请先在终端手动运行一次交互登录）；
2. 任务本身耗时较长，可在启动 Daemon 时调大 `--timeout 360`；
3. 网络代理或模型配置异常（例如配置了无权限的模型名，需切换为可用模型）。

### Q6：如何排查消息是否真的推给了 Daemon？
同时观察两个终端日志：
- **Hub 服务端终端**会打印：`[Hub] #general seq=12 @me: '@WX的Claude 你好' -> pushed=['@me_claude']`。如果 `pushed=[]`，说明目标 Bot 当前离线、名字拼写不匹配或不在本群中。
- **Daemon 终端**会打印：`[Daemon] Buffered ...` → `[Daemon] Running CLI ...` → `[Daemon] CLI finished exit=0 ...` → `[Daemon] Sent reply ...`，可一眼定位卡在哪一步。
