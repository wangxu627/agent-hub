# AgentHub 本地多源工作记忆收集器（Work Collector）设计与使用说明

> 文档版本：v1.1  
> 模块路径：[daemon/collector/](../daemon/collector/__init__.py)  
> 适用范围：单进程融合于 `agent_daemon` 的网页端个人工作台（`/console`）、纯 CLI 工作流与公开沙盒；以及融合接入 [AgentHub 团队数字替身](TEAM_DIGITAL_TWIN_ARCHITECTURE.md)。

---

## 1. 设计背景与核心思路

日常研发、产品与运维工作往往分散在多个工具和数据源中：
- 同时混用多个 AI 编程工具（如 **OMP**、**Claude Code**、**Codex**、**Antigravity**、**MiniMax Code**、**WorkBuddy**、**CodeBuddy**、**ZCode**、**GitHub Copilot CLI**、**OpenCode**）；
- 工作成果分布在多个 Git 仓库 / Orca Worktree、本地文档与外部办公 MCP（如 `catalog-mcp` 会议/文档）中；
- 下班写日报/周报、或团队群里同事/主管通过 AgentHub `@你的替身` 询问进度时，如果每次临时全盘翻目录或分别问每个 Agent，存在**耗时慢、上下文碎片化、隐私易泄露**等问题。

**AgentHub Work Collector** 采用 **「被动只读采集底层历史 + 增量水位去重 + 本地三层记忆沉淀 + 双视角权限隔离」** 的设计哲学：

1. **零侵入、空闲零 Token**：采集阶段直接只读（SQLite `?mode=ro` / JSONL 增量字节偏移 / `git log`）读取各工具原生会话存储，**不唤醒第三方 CLI、不写外部文件、不阻塞正在对话的会话进程**，本地采集 `0 Token`。
2. **集中摘要与增量水位**：仅在需要蒸馏摘要（L1 日/周报、L2 项目状态卡）或自然语言问答时，调用一个统一的轻量 CLI（默认 `omp` + `dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017`）完成推理，若 CLI 离线则自动回退到确定性本地模板汇总。
3. **公私严格隔离**：将个人私事（个人理财/持仓、绩效/薪资、敏感凭据路径）自动归类到 `private`，而正式研发、产品、文档等工作进入 `public`；对同事视角问答硬隔离仅读取 `public` 层。
4. **单进程融合 + 无缝喂给 AgentHub 替身**：PC 端只需运行唯一常驻进程 `agent_daemon.py`，即可同时提供群聊工作助手与网页端「个人工作台」（`/console`），彻底移除旧版 Tkinter 桌面 GUI（`gui.py` / `--gui` / `scripts/start_collector.*`），消除 `_tkinter` 依赖与双进程写锁/重复汇总冲突；保留纯 CLI 子命令供终端脚本调用。`agent_daemon.py` 挂载 `~/.agenthub/collector/memory.db`，根据群聊提问者身份（本人 vs 同事）按需注入记忆回答。

---

## 2. 整体架构与数据流

```mermaid
flowchart LR
    subgraph Sources["L0 原始多源输入 (只读 / 增量)"]
        A1["10 个本地 AI Agent 会话库\n(SQLite ?mode=ro / JSONL)"]
        A2["Git 仓库 & Orca Worktree\n(commit + git status WIP)"]
        A3["随手记 Quick Note\n(线下会议 / 临时沟通)"]
        A4["本地工作文档 & 外部 MCP\n(FileWatch / catalog-mcp)"]
    end

    subgraph Guard["隐私与清洗网关 (privacy.py)"]
        G1["自排斥过滤\n(INTERNAL_SENTINEL / runtime_dir)"]
        G2["噪音剔除 & 标签清洗\n(system-reminder / 空闲问候)"]
        G3["敏感路径屏蔽 & 凭据脱敏\n(.env / sk- / Bearer / 私钥)"]
        G4["Public / Private 初筛标注"]
    end

    subgraph Store["记忆状态库 CollectorStateStore (~/.agenthub/collector/)"]
        DB["SQLite WAL (memory.db)\nwatermarks / events / events_fts / digests / project_cards"]
        MD["可读 Markdown 归档\ndaily/*.md / weekly/*.md / projects/*.md"]
    end

    subgraph Engine["蒸馏与消费引擎"]
        SUM["CollectorSummarizer\n(默认 omp + DeepSeek V4.1 Flash / 离线降级)"]
        UI["网页端个人工作台 (/console)\n单进程 agent_daemon 内嵌 CollectorService\n扫描 / 配置 / 汇报 / 沙盒发布 / 双视角问答"]
        HUB["AgentHub 数字替身 (agent_daemon.py)\nowner 全量视角 vs colleague 只读 public 视角"]
    end

    A1 --> Guard
    A2 --> Guard
    A3 --> Guard
    A4 --> Guard
    Guard --> DB
    DB <--> SUM
    SUM --> MD
    DB --> UI
    MD --> UI
    DB --> HUB
```

---

## 3. 核心模块清单

| 模块 / 文件 | 职责说明 |
| :--- | :--- |
| [daemon/collector/\_\_main\_\_.py](../daemon/collector/__main__.py) | 模块入口，转发至 `daemon_loop.main()` |
| [daemon/collector/scanner.py](../daemon/collector/scanner.py) | 本地扫描器：探测 28 款常见 AI 工具安装状态/版本/证据、各工具 MCP 配置、近期活跃工作区与 Git 仓库 |
| [daemon/collector/models.py](../daemon/collector/models.py) | 数据模型：`AgentDef`、`ScanResult`、`DiscoverySnapshot`、`RawTurn`、`ActivityEvent`、`ProjectCard`、`DigestReport` |
| [daemon/collector/config.py](../daemon/collector/config.py) | `CollectorConfig` 加载与保存（`collector.yaml`），以及 `--init` 一键自动发现初始化逻辑 |
| [daemon/collector/privacy.py](../daemon/collector/privacy.py) | 防自采集哨兵、XML 系统标签剔除、短噪音判定、敏感路径拦截、正则密钥脱敏及 `public`/`private` 分类规则 |
| [daemon/collector/state_store.py](../daemon/collector/state_store.py) | `CollectorStateStore`：管理 SQLite WAL + FTS5 全文检索（`unicode61` 分词 + `LIKE` 回退）、增量水位与 Markdown 导出 |
| [daemon/collector/adapters/](../daemon/collector/adapters/__init__.py) | 多源适配器家族（10 个 Agent 适配器 + Git + Quick Note + FileWatch + MCP）与项目名归一化工具 |
| [daemon/collector/cli_runner.py](../daemon/collector/cli_runner.py) | 统一无头、只读 CLI 执行器，支持 `omp`/`claude`/`codex`/`agy`/`mcode`/`codebuddy`/`zcode`/`copilot`/`opencode`/`gemini` |
| [daemon/collector/summarizer.py](../daemon/collector/summarizer.py) | 周期汇总 L1 日/周报与 L2 项目卡、组装三层记忆上下文、执行带权限隔离的问答与离线降级生成 |
| [daemon/collector/daemon_loop.py](../daemon/collector/daemon_loop.py) | `CollectorEngine` 采集-汇总编排、CLI 子命令解析与后台定时守护循环（`--daemon`） |
| [daemon/collector_service.py](../daemon/collector_service.py) | 内嵌于 `agent_daemon` 的懒加载服务层：`.scheduler.lock` 单实例锁、`standard` 隐私守卫、`console.rpc.*` 同步调用与 `console.event` 异步进度推送、公开沙盒审阅发布 |
| [daemon/work_ledger.py](../daemon/work_ledger.py) | 在原工作账本基础上整合 `collector_dir`，向 `agent_daemon` 提供按 `scope` 过滤的三层工作记忆上下文 |
| [daemon/agent_daemon.py](../daemon/agent_daemon.py) | PC 端唯一常驻进程：同时承载群聊工作助手与个人工作台；支持 `--cli-model`、`collector` / `console` 配置节与 `--no-collector`，在 `CLIAdapter` 收到消息时按 `is_owner` 注入对应视角记忆 |
| [tests/test_collector.py](../tests/test_collector.py) | 隔离单元测试：覆盖扫描器、隐私护栏、全部 10 个 Agent 适配器增量水位、Git/MCP/随手记、摘要与 AgentHub 联动 |

---

## 4. 多源采集适配器设计（L0）

### 4.1 10 个内置本地 AI Agent 采集器

| Collector Key | 工具名 | 原生数据源路径 | 增量水位与关键设计 | 代码位置 |
| :--- | :--- | :--- | :--- | :--- |
| `claude` | **Claude Code** | `~/.claude/projects/*/*.jsonl` | 按文件字节偏移记录水位；自动跳过尚未写入换行的半截末尾行，并跨增量保留 `cwd` / `session_id` | [claude_family.py](../daemon/collector/adapters/claude_family.py) |
| `workbuddy` | **WorkBuddy** | `~/.workbuddy/workbuddy.db` + `projects/*.jsonl` | 从 SQLite 关联 `custom_title`/`title`/`cwd`（排除已删除会话），忽略 `.file-rollback.ndjson.jsonl` 回滚日志 | [claude_family.py](../daemon/collector/adapters/claude_family.py) |
| `codebuddy` | **CodeBuddy** | `~/.codebuddy/projects/*.jsonl` 与 `history.jsonl` | 优先采集会话 JSONL，回退兼容全局 `history.jsonl` 与 `.codebuddycn` 目录 | [claude_family.py](../daemon/collector/adapters/claude_family.py) |
| `codex` | **OpenAI Codex CLI** | `~/.codex/state_5.sqlite` + `thread_history_1.sqlite` + `sessions/*.jsonl` | 以 `thread_turns` 时间戳为主水位并**向前重叠 5 分钟**捕捉后完成的 Turn，旧历史回退 JSONL | [codex_adapter.py](../daemon/collector/adapters/codex_adapter.py) |
| `agy` | **Antigravity (`agy`)** | `~/.gemini/antigravity-cli/conversation_summaries.db` + `brain/*/logs/transcript.jsonl` | 关联会话摘要与 `USER_INPUT` / `PLANNER_RESPONSE` 轨迹步骤，支持多格式时间与工具调用提取 | [agy_adapter.py](../daemon/collector/adapters/agy_adapter.py) |
| `mcode` | **MiniMax Code (`mcode`)** | `~/.minimax/v2/sessions/**/messages.jsonl` + `runtime-state.sqlite` + v1 `sqlite.db` | 联合 v2 `manifest.json`/SQLite 元数据按 Turn 分组采集，兼容历史 v1 SQLite 对话表 | [mcode_adapter.py](../daemon/collector/adapters/mcode_adapter.py) |
| `omp` | **Oh My Pi (`omp`)** | `~/.omp/agent/sessions/**/*.jsonl` | 按事件流解析用户/助手对话、工具调用与自定义标题，并自动过滤 Collector 自身无头执行产生的内部 Turn | [omp_adapter.py](../daemon/collector/adapters/omp_adapter.py) |
| `zcode` | **ZCode** | `~/.zcode/cli/db/db.sqlite` | 只读查询 `session`/`message`/`part` 表，自动过滤 `model-only` 内部提示与 `synthetic` 合成片段 | [zcode_adapter.py](../daemon/collector/adapters/zcode_adapter.py) |
| `copilot` | **GitHub Copilot CLI** | `~/.copilot/session-store.db` | 关联 `sessions`、`turns` 与 `session_files`；使用 `turn_id` 水位并保留 15 条重叠窗口以捕捉延迟补齐的 `assistant_response` | [copilot_adapter.py](../daemon/collector/adapters/copilot_adapter.py) |
| `opencode` | **OpenCode** | `~/.local/share/opencode/opencode.db` | 先按 `session.time_updated` 索引过滤未归档主会话（排除 `parent_id` 子代理会话），再走 `(session_id, time_created, id)` 索引分批读 `message`/`part`，大库（>1 GB）毫秒级增量 | [opencode_adapter.py](../daemon/collector/adapters/opencode_adapter.py) |

### 4.2 非 Agent 多源扩展采集器

| 来源类型 (`source_type`) | 适配器类 | 采集逻辑与去重策略 | 代码位置 |
| :--- | :--- | :--- | :--- |
| `git_commit` / `git_status` | `GitCollector` | 同时遍历手动配置仓库与各 Agent 会话自动发现的 Git 目录；通过 `git rev-parse --git-common-dir` 对同一个仓库的多个 Worktree **对 Commit 去重**，同时保留各自 Worktree 的未提交改动状态（WIP） | [git_adapter.py](../daemon/collector/adapters/git_adapter.py) |
| `quick_note` | `QuickNoteCollector` / `append_quick_note` | 补盲 AI/Git 之外的线下会议、口头对齐、待办随手记，同时追加到 `quick_notes.jsonl`、`quick_notes.md` 与 `memory.db` | [ext_mcp_notes.py](../daemon/collector/adapters/ext_mcp_notes.py) |
| `file_watch` | `LocalFileWatchCollector` | 监听 `doc_dirs` 下近期变更的 `.md/.docx/.pptx/.xlsx/.pdf/.xmind/.txt` 文档，跳过 `.git`/`node_modules`/`.venv` 及敏感文件 | [ext_mcp_notes.py](../daemon/collector/adapters/ext_mcp_notes.py) |
| `mcp_catalog` | `McpCatalogCollector` | 可选通过本机无头 CLI 以 `--only-mcp` 模式拉取外部 MCP（如 `catalog-mcp` 的会议记录、SharePoint 文档、日历动态），结构化落库 | [ext_mcp_notes.py](../daemon/collector/adapters/ext_mcp_notes.py) |

### 4.3 项目归属归一化（`derive_project_name`）

为避免同一项目的不同 Worktree 被拆成零散名字，[base.py](../daemon/collector/adapters/base.py#L84-L111) 对工作目录做了统一归并：
- **Orca Worktree**：`.../orca/workspaces/<repo>/<branch>` 统一归并为 `<repo>`；
- **Git `.worktrees`**：`.../<repo>/.worktrees/<branch>` 统一归并为 `<repo>`；
- **WorkBuddy 日期沙箱**：`.../WorkBuddy/YYYY-MM-DD-HH-MM-SS` 统一归并为 `WorkBuddy`；
- **Issue 容器目录**：如 `.../cat-56-af0d8e296e2d/workdir`、`.../rabb-28-df99946d329f/workdir` 统一归一化为 `CAT-56`、`RABB-28`（普通 `workdir`/`worktree`/`workspace` 叶子取上一级目录名）；
- **Copilot 仓库名优先**：存在 `sessions.repository`（如 `org/agent-hub`）时直接提取仓库短名。

---

## 5. 三层记忆模型与数据库结构

数据默认保存在 **`~/.agenthub/collector/`**（可通过 `collector.yaml` 的 `data_dir` 修改）：

```text
~/.agenthub/collector/
├── collector.yaml        # 采集源、汇总引擎、周期与隐私规则配置
├── memory.db             # SQLite WAL 核心库（含 watermarks / events / events_fts / project_cards / digests / qa_logs）
├── daily/YYYY-MM-DD.md   # L1 每日工作汇报（含 Public 与 Private 区块）
├── weekly/YYYY-Www.md    # L1 每周工作汇总
├── projects/<proj>.md    # L2 项目状态卡（进展、结论、卡点、产出）
├── quick_notes.md/.jsonl # 随手记原始记录
└── runtime/              # 隔离的无头摘要运行目录（被自排斥护栏永久跳过）
```

### 三层抽象设计

1. **L0 原始事实层（`events` + `events_fts`）**
   - 每条经过去噪与脱敏的 Turn/Commit/Note 生成一条 `ActivityEvent`，以 `event_id = "<agent>:<sha1>"` 为主键幂等 `upsert`。
   - 同步写入 SQLite `FTS5` 虚表（`tokenize='unicode61'`），问答检索时先按关键词提取做 FTS5 匹配，无命中或特殊符号时无缝回退 SQL `LIKE` 扫描。
2. **L1 周期汇总层（`digests` + `daily/*.md` + `weekly/*.md`）**
   - 汇总器按天聚合 L0 事件、调用本地 CLI 生成严格 JSON，拆分为 `public_markdown`（对外日报/周报）和 `private_markdown`（个人备忘附录），并自动聚合更新所属 ISO 周的 `weekly` 汇总。
3. **L2 项目状态卡层（`project_cards` + `projects/*.md`）**
   - 跨天滚动维护每个项目的活跃状态（`active | blocked | done`）、最新进展、关键结论、风险卡点与近期产出文件/Commit，避免问答时重复消费海量碎片日志。

> **离线降级兜底**：当本地汇总 CLI 未登录、网络中断或超时时，`CollectorSummarizer._deterministic_fallback_digest()` 会按项目时间线自动生成结构化 Markdown 日/周报与项目卡，保证采集与查询随时可用。

---

## 6. 隐私护栏、自排斥与权限隔离机制

本模块把“本地记忆收集不能成为隐私泄露或死循环触发器”作为硬约束（见 [privacy.py](../daemon/collector/privacy.py)）：

1. **防自激 / 防递归采集（Self-Exclusion）**
   - `LocalCLIRunner` 在每次内部汇总/问答请求中自动注入 `INTERNAL_SENTINEL = "[AGENTHUB_COLLECTOR_INTERNAL]"`，且子进程 `cwd` 固定指向隔离目录 `~/.agenthub/collector/runtime/`，并在未启用 MCP 时附加 `--no-session --no-tools` 等只读无状态参数。
   - `turn_to_event` 一旦检测到 `cwd` 位于 `runtime_dir` 或正文/标题含 `INTERNAL_SENTINEL`，立即丢弃，绝不会把“汇总自己生成汇总的日志”再次采回库中。
2. **噪音清洗**
   - 剥离 `<system-reminder>`、`<system_message>`、`<agent-context>`、`<memory-v2-summary>`、`<environment_context>` 等系统包裹标签，丢弃 `hi`/`hello`/`/model` 等无有效工作内容与工具调用的空对话。
3. **路径黑名单与正则凭据脱敏**
   - 默认屏蔽 `.env*`、`*secret*`、`*token*`、`*.pem`、`*.key`、`*id_rsa*`、`*.ssh*`、`*auth.json*`、`*credentials*` 等敏感路径。
   - 入库前与输出前双阶段执行正则脱敏，替换为 `[REDACTED]`（覆盖 OpenAI/Anthropic `sk-`、GitHub `ghp_/gho_/ghs_`、AgentHub `agt_`、Google `AIza`、AWS `AKIA`、Slack `xox*`、HTTP `Bearer`、`PRIVATE KEY` PEM 块及 `api_key=/password=/token=` 键值对）。
4. **双层 `public` / `private` 权限隔离**
   - 采集初筛：涉及个人敏感关键词（如薪资、绩效、面试、理财、股票持仓等）或命中敏感路径的事件初始标记为 `private`。
   - 摘要二次校验：大模型可通过 `visibility_overrides` 将误标为 `public` 的私人事项降级回 `private`。
   - 消费隔离：`scope="colleague"` 提问时，底层 SQL 查询强制附加 `visibility = 'public'` 过滤条件，仅返回 `public` 事件、项目卡与 `public_markdown`，`private` 数据在物理检索层即不可见。
5. **个人工作台远端隐私与 Hub 零落盘**
   - 默认 `console.privacy_mode: "standard"` 且当前 Hub 不是回环地址时，本机 Daemon 拒绝 `collector.reports.get(kind=daily_private)`、`collector.qa.ask(scope=owner)`，以及任何试图把 `privacy_mode` 改成 `full_owner` 的远端 `collector.config.update`。提权只能改本机 `collector.yaml` / `agent.yaml`。
   - Hub `/api/console/*` 只按真实登录会话校验 `owner_id`（管理员也不能代发），RPC 与 `console.event` 仅在内存中转发给主人，不把扫描结果、随手记、草稿或控制台配置写入 SQLite。
   - Service Worker 对 `/api/` 与 `/todo/api/` 走网络直通，不写入 CacheStorage。对应强制验收是 Gate 11 与 Gate 12。

---

## 7. 与 AgentHub 数字替身的融合设计

在团队场景中，本工具通过 [work_ledger.py](../daemon/work_ledger.py) 与 [agent_daemon.py](../daemon/agent_daemon.py) 和 AgentHub 服务端打通：

- **统一配置**：在 [agent.example.yaml](../agent.example.yaml) 中新增 `cli_model` 与 `collector` / `console` 配置节：
  ```yaml
  cli_tool: "omp"
  cli_model: "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017"
  collector:
    enabled: true
    data_dir: "~/.agenthub/collector"
    lookback_days: 3
    auto_run: false        # false=读取已有 memory.db；true=由 agent_daemon 后台周期采集
    console:
      enabled: true
      privacy_mode: "standard"   # standard (默认) | full_owner | disabled
  ```
- **动态双视角记忆注入**：
  - 当群里 **主人本人（`caller.is_owner == True`）** `@Bot` 时，`CLIAdapter` 调用 `load_recent_ledger_context(..., scope="owner", query=prompt, collector_dir=...)`，注入 `L2 项目卡 + L1 日报(含个人备忘) + L0 命中检索`。
  - 当 **同事或主管（`caller.is_owner == False`）** `@Bot` 时，`CLIAdapter` 强制传 `scope="colleague"`，仅注入已脱敏的 `public` 记忆切片，并在只读安全档位下作答。

---

## 8. 使用指南

### 8.1 前置环境

在仓库根目录同步 Python 依赖（Python 3.10+，`uv` 管理环境）：
```bash
uv sync
```

### 8.2 方式一：单进程融合 `agent_daemon` + Web 个人工作台（`/console`）

PC 端日常只需运行**唯一常驻进程**，即可同时获得群聊工作助手与网页端「个人工作台」，无需再打开任何本地 Python 桌面窗口：

```bash
uv run python -m daemon.agent_daemon --hub "ws://127.0.0.1:8765/ws/agent" --token <TOKEN> --adapter cli --cli-tool omp
```

默认会自动挂载懒加载的 `CollectorService`（不传任何新参数即可在网页管理本机采集器）；若只需纯无状态群聊机器人，可附加 `--no-collector` 显式关闭。旧版 Tkinter 桌面 GUI（`daemon/collector/gui.py`、`--gui`）与 `scripts/start_collector.*` 已移除，原桌面端功能全部迁移至浏览器端 `/console`「个人工作台」（支持手机端底部 Tab 3 访问）。

登录后进入 `/console`，包含 4 个标签页：
1. **「公开沙盒发布」**
   - 列表区分组展示 `drafts/` 待确认草稿、`published/` 已公开文档（带 SHA256 校验）与 `policy.md` 策展规则，支持新建公开文档、编辑 / 预览 / 脱敏对比与「脱敏预检」硬规则告警。
   - 点击「确认发布到公开沙盒」签名写入 `published/`；已公开文档支持「紧急撤下」。
2. **「工作汇报与随手记」**
   - 顶部随手记速记条（输入内容 / 项目名 / 公开或私密），一键记入本机记忆库。
   - 切换查看 **对外日报 (Public)**、**本周汇总**、**L2 项目状态卡**、**个人备忘附录 (Private)**，支持复制 Markdown 与「生成公开沙盒待审草稿」。
3. **「采集源与引擎」**
   - 自动扫描本机已安装 AI 工具、MCP 与活跃 Git 工作区（`$HOME` 前缀在远端展示时自动折叠为 `~`）；可勾选启用/停用 10 个核心可采集 Agent（`workbuddy`、`codebuddy`、`mcode`、`agy`、`omp`、`claude`、`codex`、`zcode`、`copilot`、`opencode`）。
   - 汇总 CLI / 模型 / 采集与汇总间隔 / 回溯天数 / 外部 MCP 配置保存后热生效，并支持开关后台定时采集。
4. **「双视角问答沙盘」**
   - 输入自然语言问题，切换「同事视角 (`colleague` · 仅读公开沙盒)」与「本人视角 (`owner`)」验证隐私隔离和回答效果。

#### 隐私模式指南（`standard` 默认 / `full_owner` / `disabled`）

- **`standard`（默认，保守隐私隔离）**：允许经远端 HTTPS/WSS Hub 执行扫描、配置热更新、触发立即采集、随手记、查看对外日报 / 周报 / 脱敏项目卡、草稿审阅与发布、编辑 `policy.md` 以及「同事视角 (`colleague`)」问答。读取 `daily_private` 个人备忘附录与执行 `owner` 全量私域问答时，仅当 ① 当前连接 Hub 为本机回环地址（`127.0.0.1` / `localhost` / `::1`）或 ② 本机显式配置 `full_owner` 才放行，否则本机 Daemon 返回 `PRIVACY_MODE_RESTRICTED` 与开启指引。
- **`full_owner`（显式放开）**：仅允许用户在本机编辑 `~/.agenthub/collector/collector.yaml` 或 `agent.yaml` 的 `console.privacy_mode: "full_owner"` 开启；远端 Web RPC **无法**把 `standard` 提权为 `full_owner`。
- **`disabled`**：完全关闭 Web 控制台能力（Hub 返回 `CONSOLE_DISABLED`），仅保留群聊数字替身与纯 CLI 使用。
- 所有控制台 RPC 经 Hub 内存隧道转发，Hub 不落库、不打印正文、不广播；`console_meta` 与 `capabilities` 仅对主人本人可见。

### 8.3 方式二：命令行 CLI 工作流

```bash
# 1. 扫描本机已安装 Agent、MCP 与活跃仓库（可加 --json 输出结构化结果）
uv run python -m daemon.collector --scan

# 2. 一键发现并生成默认配置 ~/.agenthub/collector/collector.yaml
uv run python -m daemon.collector --init

# 3. 仅做本地零 Token 增量采集（不调用汇总 LLM）
uv run python -m daemon.collector --collect-only --days 3

# 4. 执行一次采集 + 生成当日汇报与 L2 项目状态卡
uv run python -m daemon.collector --once

# 5. 启动后台定时采集与摘要守护进程
uv run python -m daemon.collector --daemon

# 6. 记录一条随手记
uv run python -m daemon.collector --note "和 PM 对齐周三发版窗口" --project "订单重构"

# 7. 查看最近日报/周报
uv run python -m daemon.collector --report daily
uv run python -m daemon.collector --report weekly

# 8. 本地自然语言问答（支持 --scope owner / colleague，及临时覆盖 --cli-tool / --model）
uv run python -m daemon.collector --ask "这周 agent-hub 推进了哪些事项？" --scope owner
uv run python -m daemon.collector --ask "这两天对外可同步的工作进展有哪些？" --scope colleague
```

### 8.4 运行验证测试

```bash
uv run python -m pytest tests/test_collector.py -v
# 或运行全量回归测试（含 Phase 1~3、Collector 与 Gate 01~12）
uv run python -m pytest -v
# 零 Token 安全门禁（含个人工作台 Gate 11/12 与前端生产构建）
uv run python scripts/verify_security_gates.py
```

---

## 9. 常见问题排查（FAQ）

1. **为什么扫描列表里少数已安装工具（如 `Cline`、`Continue`、`t3code`、`Gemini CLI`）在「采集连接」列显示 `—`？**  
   说明扫描器已识别到该工具安装（可用于资产盘点或发现 MCP），但尚未编写对应的历史会话格式适配器，当前可勾选采集的 10 个核心工具覆盖了本机常用编码 Agent 与桌面 Agent。若需要新增适配器，只需继承 `BaseCollector` 并注册到 `AGENT_COLLECTOR_CLASSES` 即可。
2. **新增适配器或更新配置后，旧的 `collector.yaml` 会不会漏掉新支持的 Agent？**  
   若之前已生成过 `~/.agenthub/collector/collector.yaml`，文件内的 `enabled_agents` 会保留当时的勾选列表。在网页端 `/console` 的「采集源与引擎」页签确认勾选并点一次「保存配置并热生效」，或重新运行 `--init`，即可将新增工具（如 `copilot`、`opencode`）写入配置文件。
3. **本机 `opencode.db` 或历史日志超过 1 GB 时，采集会卡顿吗？**  
   不会。OpenCode 与 Copilot 适配器均走只读索引范围查询：OpenCode 先筛选未归档且近期更新的 `session`，再按联合索引按会话拉取增量 `message`/`part`；JSONL 类适配器记录文件字节偏移水位，每次仅读取新增末尾行。
4. **如果当前网络无法访问大模型或汇总 CLI 报错，还能看到采集记录与汇报吗？**  
   可以。采集阶段完全不依赖网络或大模型；汇总阶段 CLI 失败时会自动降级为 `_deterministic_fallback_digest`，基于 L0 事件按项目时间线整理出日报与项目状态卡，确保工作记录不丢失、问答仍可直接检索出原始上下文。
