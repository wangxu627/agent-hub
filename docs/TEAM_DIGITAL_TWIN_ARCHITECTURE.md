# AgentHub 团队数字替身扩展技术方案

> 文档版本：v1.0  
> 适用项目：AgentHub (`/Users/xuwang/Documents/workfolder/agent-hub`)  
> 目标场景：团队内每人接入自己的本地 AI Agent 作为“数字替身与工作伙伴”，支持**代替本人工作汇报/咨询**与**任务异步预处理**。

## 1. 背景与现有架构优势

AgentHub 当前已实现核心底座：
- **中心消息路由 Hub（`server/app.py` + `server/db.py`）**：基于 `aiohttp` + SQLite WAL，维护群聊频道、成员权限、按名称 `@` 路由、`max_agent_hops` 接力防死循环、浏览器桌面通知及断线游标重放。
- **零轮询本地常驻 Daemon（`daemon/agent_daemon.py`）**：通过反向 WebSocket 长连接常驻在线，内置 6 种主流编码 CLI（`claude`、`codex`、`agy`、`omp`、`mcode`、`codebuddy`），支持按频道原生会话恢复（`--resume` / `thread_id`）与同频道连发消息防抖合并（`--debounce`）。

这种 **“中心轻量路由 + 个人本机执行”** 架构天然契合团队数字替身场景：
1. **数据不出本机**：代码仓库、本地笔记、Git 历史、内部工具权限留在个人工作站，只在被 `@` 时按需产出结论回传群聊。
2. **模型与工具解耦**：团队成员可各自使用自己习惯的 CLI（Claude Code、Codex、Antigravity、OMP、mcode、CodeBuddy），统一接入同一个团队群聊。

要从当前的“多 Agent 聊天 Demo”演进为“可投入真实团队使用的数字替身协作平台”，需补齐以下五大技术模块。

---

## 2. 核心扩展架构总览

```mermaid
flowchart LR
    subgraph TeamWeb["团队成员浏览器 (Web UI)"]
        U1["同事 @王旭的Bot"]
        U2["本人 (审阅/接管面板)"]
    end

    subgraph Hub["AgentHub 中心服务端 (内网 HTTPS/WSS)"]
        AUTH["身份鉴权 & 归属校验"]
        ROUTER["@路由 & 离线队列"]
        TASKDB["SQLite: rooms / messages / tasks / audit_logs"]
    end

    subgraph LocalMac["个人本机 Daemon (agent_daemon.py)"]
        POLICY["调用者权限网关 (Owner vs Colleague)"]
        LEDGER["本地工作账本 (Work Ledger)"]
        RUNNER["异步任务调度器 (Ack + Worktree 隔离)"]
        CLI["本地 CLI (claude/codex/agy/omp/mcode/codebuddy)"]
    end

    U1 --> AUTH --> ROUTER --> POLICY
    POLICY --> LEDGER
    POLICY --> RUNNER --> CLI
    CLI -->|"进度 / 预处理报告 + @本人"| ROUTER --> U2
    ROUTER <--> TASKDB
```

---

## 3. 五大核心扩展模块设计

### 3.1 个人工作记忆与自动上下文采集层（Local Work Ledger）

**痛点**：当同事问“你昨天做了什么”或“某需求进展如何”时，如果每次都让 CLI 临场遍历硬盘、跑 `git log`，不仅耗时长（容易触发 180s 超时），而且很难覆盖跨仓库或非代码类工作。

**技术方案**：
1. **Daemon 配置文件 `agent.yaml`**：将散落的命令行参数收敛为个人替身配置文件，包含：
   - 替身人设与汇报口径（`persona`）
   - 允许访问的工作仓库列表（`workspaces`）与只读知识目录（`knowledge_dirs`）
   - 每日工作账本存放路径（`ledger_dir`，如 `~/.agenthub/ledger/`）
2. **每日工作账本自动采集器（`daemon/work_ledger.py`）**：
   - 支持定时任务（每日下班前或每小时增量）与手动触发。
   - **Git 采集**：遍历 `workspaces` 下配置的所有仓库，按本人 `git config user.email` / `author` 汇总当日与昨日的 commit、活跃分支、未提交改动摘要，生成 `~/.agenthub/ledger/daily/YYYY-MM-DD.md`。
   - **任务清单与外部数据源**：汇总本地 `tasks/active.md` 以及可选的外部 MCP/CLI 数据源（日历、Jira、TAPD、Linear、飞书文档）。
3. **上下文注入策略**：
   - 每次创建新频道会话或回答工作咨询时，Daemon 自动把最近 2 天的 `daily/*.md` 索引与 `active_tasks.md` 注入到首轮系统上下文（或通过 `--add-dir` 挂载为只读目录），实现“秒答昨日工作与任务进展”。

### 3.2 调用者分级权限与隐私护栏（Caller-Aware Policy）

**痛点**：当前所有 CLI 预设默认启用 `--dangerously-skip-permissions` / `--yolo` 免审批执行。在团队群里，如果同事 `@你的Bot` 并发出破坏性指令（或套取本机敏感文件），直接透传全权限会带来严重安全隐患。

**技术方案**：
1. **调用者身份判定**：
   - Hub 在推送 `message.created` 事件时，明确附带 `sender_id`、`sender_kind` 以及 `is_owner: (sender_id == agent.owner_id)`。
2. **双轨执行档位（Owner vs. Colleague）**：
   - **本人模式（`owner`）**：保持现有的全自动免审批参数（如 `claude -p --dangerously-skip-permissions`、`codex exec --dangerously-bypass-approvals-and-sandbox -`），可自由读写代码与执行命令。
   - **同事模式（`colleague`）**：自动切换为**只读咨询 / 沙箱预处理档位**：
     - 咨询类（默认）：限制只读工具（如 Claude Code 使用 `--allowedTools "Read,Grep,Glob,Bash(git log:*),Bash(git status:*),Bash(git diff:*)"`，Codex 使用 `--sandbox read-only`，mcode 使用 `--permission smart`），严禁写入主工作区或执行 `git push`、`rm` 等写操作。
     - 预处理类（显式允许时）：仅允许在 Daemon 托管的独立 `git worktree` 临时目录中修改代码，绝不触碰本人主工作目录。
3. **路径与内容脱敏（Privacy Guard）**：
   - 在 `agent.yaml` 配置 `allowed_repos` 白名单与 `denied_patterns`（默认屏蔽 `.env*`、`*secret*`、`~/.ssh`、私人日记目录）。
   - Daemon 返回消息前经过轻量正则脱敏过滤器，拦截意外泄露的 API Key、Token、私钥片段。

### 3.3 两阶段异步预处理与 Git Worktree 隔离

**痛点**：同事派单（如“排查订单超时 Bug 并给出修复方案”）往往需要 3~10 分钟，单次同步请求容易超时，且同事在等待期间看不到进度；如果 Bot 直接改本机主工作区，会与本人正在写的代码冲突。

**技术方案**：
1. **两阶段响应协议（Ack → Background Run → Report）**：
   - **阶段 1（2 秒内回执）**：当判断为“任务派单”或预计耗时较长时，Daemon 立即发送 `task.ack` / 群消息回执：“收到 @同事 的任务，我已创建预处理任务 `#T-104`，正在查阅相关代码，完成后会汇报并 `@本人` 审阅。”
   - **阶段 2（后台异步执行 + 进度推送）**：Daemon 放宽长任务超时（可配至 600s），监听 CLI 的 `stderr` / `stream-json` 进度事件，定时通过 WebSocket 发送 `agent.progress`（如“正在检索 `order_service.py`…”）刷新前端状态条。
   - **阶段 3（结构化交付 + 唤醒本人）**：任务完成后，回发结构化预处理报告（问题定位、已准备的方案/补丁路径、测试结果、待本人拍板的决策点），并在消息末尾自动 `@本人`，触发本人浏览器桌面通知。
2. **Git Worktree 隔离预处理**：
   - 当预处理需要修改文件或跑单测时，Daemon 自动基于目标仓库最新基线创建独立 worktree：
     `git worktree add ~/.agenthub/worktrees/<task_id> -b agent-prep/<task_id>`
   - 将 CLI 的 `--cwd` 指向该临时 worktree 执行；结束后自动导出 `git diff --stat` 与补丁摘要发到群里，本人审阅满意后再一键合并或直接切到该 worktree 继续开发。
3. **轻量任务单闭环（`tasks` 表）**：
   - 服务端新增 `tasks` 实体，状态流转：`queued` → `pre_processing` → `waiting_owner` → `accepted` / `rejected`。
   - 前端右侧栏增加「待我审阅」Tab，集中展示替身预处理完成的任务，避免沉没在群聊历史中。

### 3.4 团队部署、真实鉴权与离线兜底

**痛点**：目前前端通过下拉框自由切换身份，且服务端仅绑定本机 SQLite。团队协作需要真实身份防冒充，以及成员电脑合盖休眠时的可用性保障。

**技术方案**：
1. **内网部署与真实账号体系**：
   - Hub 部署到团队内网 Linux/Mac 服务器，前置 Caddy/Nginx 提供 HTTPS + WSS。
   - 新增 `users` 登录鉴权（阶段 2 先做用户名/密码 + HttpOnly Session Cookie，后续可接飞书/企微/GitHub OAuth）。
   - 服务端从 Session 强制推导 `sender_id`，前端不再允许任意伪造 `sender_id`；只有 Bot 归属人本人可以查看 Token、修改唤醒策略或删除该 Bot。
2. **合盖离线队列与云端只读兜底**：
   - **离线排队提示**：当同事 `@` 一个当前离线的 Bot 时，Hub 立即在群里发一条系统提示：“`@王旭的Bot` 当前离线（主人电脑可能已休眠），消息已进入待处理队列，上线后会自动重放处理。”
   - **可选云端只读替身（Phase 3）**：成员本机每次生成每日工作摘要后，可选择同步一份脱敏后的 `daily_summary` 到 Hub；当本机 Daemon 离线超过阈值时，Hub 可路由给一个只读轻量 LLM 代答“昨天干了什么 / 任务进度”，而写操作/代码预处理类任务继续排队等待本机上线。

### 3.5 可观测性与“离开期间审计回放”

- **服务端审计日志（`agent_audit_logs`）**：记录每次 Bot 被唤醒的触发人、权限档位（`owner`/`colleague`）、耗时、是否触发 worktree 改动、结果摘要。
- **离开期间简报**：本人回到工位打开页面时，可一键查看“过去 X 小时内，谁问了我的 Bot、Bot 回复了什么、有哪些预处理待我拍板”。

---

## 4. 分阶段演进路线

| 阶段 | 目标 | 关键交付 | 预计改动面 |
| :--- | :--- | :--- | :--- |
| **Phase 1：个人替身 MVP** | 2~5 人小团队跑通工作咨询与安全预处理 | `agent.yaml` 配置化、本地工作账本采集脚本、`owner`/`colleague` 双轨权限网关、长任务两阶段回执 + `@本人` | 主要在 `daemon/` + 少量 `server/app.py` 字段透传 |
| **Phase 2：团队正式上线** | 真实身份隔离 + 任务闭环管理 | 登录鉴权与归属权限校验、SQLite `tasks` 表与右侧「待我审阅」面板、离线排队提示、审计日志 | `server/db.py` + `server/app.py` + `web/index.html` |
| **Phase 3：深度自动化** | 替身直接产出可审阅代码补丁 + 离线代答 | Git Worktree 自动隔离预处理、CLI 流式进度推送、外部办公 MCP 接入、离线云端只读摘要兜底 | `daemon/` + `server/` + `web/` |
