# AgentHub 移动端 PWA 适配与个人工作台（单 Daemon 融合）开发规格说明书

> **文档状态**：正式拍板开发规格（已锁定架构决策 **1A + 2B**，可直接用于后续编码与多 Agent 派单）  
> **编写日期**：2027-01-02  
> **代码基线**：`main @ 9b82d68`  
> **上游安全红线**：[AGENTHUB_SECURITY_DEV_SPEC.md](AGENTHUB_SECURITY_DEV_SPEC.md)（十项强制安全门禁零退化，并扩展 Gate 11 ~ Gate 12）  
> **关联模块文档**：[WORK_COLLECTOR_DESIGN_AND_GUIDE.md](WORK_COLLECTOR_DESIGN_AND_GUIDE.md) · [TEAM_TODO_GUIDE.md](TEAM_TODO_GUIDE.md) · [SECURITY_HARDENING_AND_DEPLOYMENT.md](SECURITY_HARDENING_AND_DEPLOYMENT.md)

---

## 0. 已拍板核心决策（Locked Decisions）

1. **决策 1A — 远端个人工作台默认采用保守隐私策略（`console.privacy_mode = "standard"`）**：
   - PC 端 `agent_daemon` 默认启用 `standard` 隐私保护模式：
     - **允许经远端 HTTPS/WSS Hub 管理**：本机工具扫描状态（`$HOME` 前缀自动脱敏折叠为 `~`）、采集源勾选与周期/模型配置热更新、触发立即采集/定时守护开关、录入随手记（`Quick Note`）、查看对外汇报（`daily_public` / `weekly` / 脱敏项目状态卡）、生成并审阅 `drafts/` 草稿、脱敏预检、本人确认发布/撤下 `published/` 公开沙盒文档、编辑 `policy.md`、以及执行「同事视角 (`colleague`)」问答测试。
     - **默认拦截经远端公网 Hub 传输私密原文**：读取 `daily_private`（个人备忘附录）与执行 `owner` 全量私域问答时，仅当满足以下任一条件才放行：① 当前连接的 Hub 为本机回环地址（`127.0.0.1` / `localhost` / `::1`）；② 主人在本机 `~/.agenthub/collector/collector.yaml` 或 `agent.yaml` 中显式设置 `console.privacy_mode: "full_owner"`。否则本机 Daemon 直接拒绝并返回结构化开启指引（`PRIVACY_MODE_RESTRICTED`）。
     - 支持设置 `console.privacy_mode: "disabled"` 完全关闭 Web 控制台能力。
2. **决策 2B — 彻底移除旧版 Tkinter 桌面 GUI，收敛为纯 Web「个人工作台」+ CLI**：
   - 直接删除 `daemon/collector/gui.py`、`scripts/start_collector.cmd`、`scripts/start_collector.ps1`，并移除 `daemon/collector/daemon_loop.py` 中的 `--gui` 参数。
   - PC 端日常只需运行**唯一常驻进程** `uv run python -m daemon.agent_daemon ...`，同时承载「群聊工作助手」与「工作记忆采集 + 公开沙盒后台」两套能力；保留纯命令行子命令（`--scan / --init / --once / --collect-only / --ask / --note / --report / --curate-draft`）供终端脚本调用，彻底消除 `_tkinter` 依赖与双进程写锁/重复汇总冲突。

---

## 1. 全局架构全景

```mermaid
flowchart TB
    subgraph Client["统一前端 Web & PWA (React 19 + TypeScript + Vite)"]
        Desktop["桌面宽屏 (>=1180px)\n左栏导航(群聊/工作台切换) + 主视图 + 右侧协作面板"]
        Tablet["平板/窄窗 (768px~1179px)\n双栏布局 + 右上角 ⋯ 滑出协作抽屉"]
        Mobile["手机端 / PWA (<768px · Pachat 风格)\n底部四栏 Tab (消息 / 助手待办 / 工作台 / 我的)\n+ 二级全屏聊天栈 + 底部抽屉 (Bottom Sheet)"]
        SW["Service Worker (/sw.js)\n静态外壳缓存 · /api 与 /todo/api 严禁缓存\nSW 原生通知跳转 + 主屏幕未读角标"]
    end

    subgraph Hub["AgentHub Server (server/app.py · 云端 TLS 如 app.wxioi.fun:20191)"]
        ChatAPI["群聊 / 任务 / Team Todo 路由\n/api/* · /todo/api/* · /ws/user"]
        ConsoleGW["个人工作台安全网关 (/api/console/*)\n强校验真实登录 session.user_id === agent.owner_id\n禁管理员代发 · 内存 Future 配对转发 · 0 数据库落盘"]
    end

    subgraph PC["用户 PC 唯一常驻进程: daemon.agent_daemon"]
        Worker["群聊执行引擎\n双轴权限 · 4D 物理沙盒 · 会话续聊"]
        ColSvc["内嵌 CollectorService (懒加载 + .scheduler.lock 单实例锁)\n28 工具探测 · 10 Agent/Git/MCP 增量采集\n日周报/项目卡汇总 · 双视角问答 · 公开沙盒管理"]
        Disk["本机存储 (~/.agenthub/)\ncollector/memory.db & collector.yaml\npublic_sandbox/{policy.md, drafts/, published/, manifest.json}"]
    end

    Desktop & Tablet & Mobile <-->|"HTTPS + /ws/user"| ChatAPI
    Desktop & Tablet & Mobile <-->|"本人 Cookie"| ConsoleGW
    ChatAPI <-->|"复用同一条 /ws/agent"| Worker
    ConsoleGW <-->|"console.rpc.* & console.event"| ColSvc
    ColSvc <--> Disk
    Worker -->|"owner 读私域 / colleague 仅读 published/"| Disk
```

---

## 2. 跨模块冻结接口与协议契约（Frozen Contracts）

为支持多任务包（WP-A ~ WP-D）独立并行开发、零冲突合入，以下字段名、路由、事件类型与组件签名**严格冻结**。

### 2.1 Daemon 配置与隐私策略契约

1. **`CollectorConfig`（`daemon/collector/config.py`）新增字段**：
   ```python
   console_enabled: bool = True
   console_privacy_mode: str = "standard"  # "standard" | "full_owner" | "disabled"
   auto_run: bool = False                  # 是否在 agent_daemon 内自动启动后台周期采集
   ```
   对应 `~/.agenthub/collector/collector.yaml` 与 `agent.yaml` 的 `collector:` / `console:` 节（两边均可配置，`agent.yaml` 显式字段优先；网页端保存时写回 `collector.yaml` 并热更新内存状态）：
   ```yaml
   collector:
     enabled: true
     data_dir: "~/.agenthub/collector"
     lookback_days: 3
     auto_run: false
     console:
       enabled: true
       privacy_mode: "standard"   # standard (默认) | full_owner | disabled
   ```
2. **`agent_daemon.py` CLI 参数**：
   - 默认挂载懒加载 `CollectorService`（不传任何新参数即可在网页「个人工作台」管理该 Daemon）。
   - 新增可选开关 `--no-collector`：显式禁用 `CollectorService`（用于纯无状态云端机器人或无需挂载采集器的场景）。
3. **本机回环判定规则（`is_loopback_hub_url(ws_url: str) -> bool`）**：
   - 解析 `urlparse(ws_url).hostname`，仅当值为 `"127.0.0.1"`、`"localhost"` 或 `"::1"` 时返回 `True`。
   - 私密读取放行判定：`allow_private = (privacy_mode == "full_owner") or (privacy_mode == "standard" and is_loopback_hub)`。

### 2.2 Daemon ↔ Hub `/ws/agent` 协议扩展契约

#### (1) `hello` 握手扩展与 `console.meta.update`（Daemon → Hub）
```json
{
  "type": "hello",
  "adapter": "cli",
  "cursors": { "general": 42 },
  "capabilities": ["chat", "collector_v1", "sandbox_v1"],
  "console_meta": {
    "hostname": "MacBook-Pro",
    "platform": "darwin",
    "collector_enabled": true,
    "collector_auto_run": false,
    "scheduler_leader": true,
    "privacy_mode": "standard",
    "allow_private_reads": false,
    "last_collected_at": "2027-01-02T09:30:00Z"
  }
}
```
- 当 Daemon 在运行期间切换了 `auto_run` 或完成一轮采集时，可主动发送：
  ```json
  {
    "type": "console.meta.update",
    "console_meta": { ... }
  }
  ```
- **Hub 隐私裁剪铁律**：`ChatHub.sanitize_participant(p, viewer_user_id=...)` 中，**仅当 `viewer_user_id == p["owner_id"]` 时**才保留 `capabilities` 与 `console_meta`；广播给同群其他成员时**必须剥离**这两个字段，防止泄露主人主机名与工作台状态。

#### (2) 同步管理调用 `console.rpc.request` / `console.rpc.response`
- **Hub → Daemon**：
  ```json
  {
    "type": "console.rpc.request",
    "req_id": "rpc_a1b2c3d4e5f60718",
    "verified_owner_id": "user-owner",
    "action": "collector.status",
    "params": {}
  }
  ```
- **Daemon → Hub**：
  ```json
  {
    "type": "console.rpc.response",
    "req_id": "rpc_a1b2c3d4e5f60718",
    "ok": true,
    "data": { ... }
  }
  ```
  失败时返回：
  ```json
  {
    "type": "console.rpc.response",
    "req_id": "rpc_a1b2c3d4e5f60718",
    "ok": false,
    "error_code": "PRIVACY_MODE_RESTRICTED",
    "error": "当前本机处于 standard 隐私保护模式..."
  }
  ```

#### (3) 长耗时异步进度与结果推送 `console.event`（Daemon → Hub → Owner `/ws/user`）
用于 `collector.run`（增量采集 + LLM 汇总）与 `collector.qa.ask`（本地记忆问答）：
```json
{
  "type": "console.event",
  "agent_id": "agent-123",
  "job_id": "cjob_99887766",
  "action": "collector.run",
  "event": "job.progress",
  "stage": "已完成 6 个数据源增量采集（新增 18 条），正在生成今日汇报...",
  "result": null,
  "error": null
}
```
完成帧 `event: "job.done"` 携带 `result: {...}`；异常帧 `event: "job.error"` 携带脱敏后的 `error: "..."`。
- **Hub 转发规则**：收到 `console.event` 后校验 `fresh_agent["owner_id"]` 非空，**仅调用 `await hub.send_to_user(fresh_agent["owner_id"], payload)`**，不落库、不打印正文、不广播到房间。

### 2.3 Hub HTTP API 与 `/ws/user` 扩展契约

#### (1) 新增个人工作台网关接口（`server/app.py`）
- `GET /api/console/agents`
  - 鉴权：必须通过 `_require_auth_user(request)` 获取真实会话用户 `user`（**严禁使用 `_resolve_acting_human`**）。未登录返回 `401`。
  - 返回：`{"agents": [...]}`，仅包含 `db.list_agents_by_owner(user["id"])` 的本人名下 Agent（附带 `online`、`capabilities`、`console_meta`）。
- `POST /api/console/{agent_id}/rpc`
  - 请求体：`{"action": "<action_name>", "params": { ... }}`
  - 严格状态码契约：
    - 未登录 → `401`
    - `agent_id` 不存在或非 `agent` → `404`
    - **`agent["owner_id"] != user["id"]`（含管理员切换他人身份场景）→ `403` `{"error": "仅允许管理本人名下的工作助手", "error_code": "NOT_AGENT_OWNER"}`**
    - Agent 当前未连接 `/ws/agent` → `409` `{"error": "该工作助手的本机 Daemon 当前离线", "error_code": "AGENT_OFFLINE"}`
    - Agent 未上报 `"collector_v1"` 能力 → `403` `{"error": "该工作助手未启用个人工作台服务", "error_code": "CONSOLE_DISABLED"}`
    - Daemon 执行返回 `ok: false` → `400`（若 `error_code == "PRIVACY_MODE_RESTRICTED"` 则返回 `403`），原样透传 `{"error": ..., "error_code": ...}`
    - 超时（默认 `20s`）→ `504` `{"error": "本机 Daemon 响应超时", "error_code": "RPC_TIMEOUT"}`
    - 成功 → `200` `{"ok": true, "data": ...}`

#### (2) 房间列表补充最后消息摘要（服务手机端会话列表）
在 `Database.list_rooms_for_participant(participant_id)`（`server/db.py`）返回的每个房间字典中新增可选字段 `last_message`：
```json
{
  "id": "general",
  "name": "综合协作群",
  "description": "...",
  "last_message": {
    "seq": 42,
    "sender_name": "我的Claude",
    "sender_kind": "agent",
    "content_preview": "已完成安全门禁验证...",
    "created_at": 1798854000.0
  }
}
```
若房间尚无消息，则 `last_message` 为 `null`。

#### (3) 全套 15 个 RPC Action 明细契约

| Action 名称 | `params` 入参 | `standard` 远端允许 | `data` 返回结构摘要 |
| :--- | :--- | :---: | :--- |
| `collector.status` | `{}` | ✅ | `{ config, stats: { total_events, project_count, digest_count }, auto_run, scheduler_leader, privacy_mode, allow_private_reads, last_collected_at }` |
| `collector.scan` | `{}` | ✅ *(路径折叠 `~`)* | `{ agents: [{ key, collector_key, name, vendor, category, installed, supports_collection, version, sources, main_path, notes, evidence }], mcp_servers: [...], workspaces: [...] }` |
| `collector.config.update` | `{ enabled_agents?, cli_tool?, model?, collect_interval_minutes?, summarize_interval_minutes?, lookback_days?, mcp_enabled?, mcp_servers?, auto_run? }` | ✅ | `{ config, auto_run, saved_path }`（保存至 `collector.yaml` 并实时唤醒调度器；**注意：`privacy_mode` 不允许通过远端 RPC 从 `standard` 提权改为 `full_owner`，必须在本机改配置文件！**） |
| `collector.daemon.toggle` | `{ auto_run: boolean }` | ✅ | `{ auto_run, scheduler_leader }` |
| `collector.run` | `{ mode: "collect_only" \| "collect_and_summarize", lookback_days?: number, target_date?: string }` | ✅ | `{ job_id, status: "running" }`（后续通过 `console.event` 推送进度与 `{ collect, digest_meta }`） |
| `collector.note.add` | `{ text: string, project_name?: string, visibility?: "private" \| "public" }` | ✅ | `{ event_id, project_name, title, created_at }`（默认 `visibility="private"`） |
| `collector.reports.get` | `{ kind: "daily_public" \| "daily_private" \| "weekly" \| "projects", period_key?: string }` | `daily_private` 受限，其余 ✅ | `{ kind, period_key, available_periods: string[], markdown: string, project_cards?: [...] }` |
| `collector.curate_draft` | `{ target_date?: string }` | ✅ | `{ draft_name, draft_preview }`（基于指定日汇报生成 `drafts/<date>.md`） |
| `collector.qa.ask` | `{ question: string, scope: "colleague" \| "owner", days?: number }` | `colleague` ✅ / `owner` 受限 | `{ job_id, status: "running" }`（后续通过 `console.event` 推送回答 `{ question, scope, answer }`） |
| `sandbox.list` | `{}` | ✅ | `{ drafts: [{ name, updated_at, size }], published: [{ name, confirmed_at, confirmed_by, source, sha256_ok }], has_policy: boolean }` |
| `sandbox.read` | `{ kind: "draft" \| "published" \| "policy", name: string }` | ✅ | `{ kind, name, content, warnings: string[] }` |
| `sandbox.preview_sanitize` | `{ content: string }` | ✅ | `{ clean_content: string, warnings: string[], changed: boolean }` |
| `sandbox.publish` | `{ name: string, content?: string, source?: "draft_confirm" \| "manual" }` | ✅ | `{ name, published_at, warnings: string[], synced_cloud_summary: boolean }`（若传 `content` 走 `write_public`，否则走 `publish(draft_name)`，成功后触发 `_sync_cloud_fallback_summary`） |
| `sandbox.revoke` | `{ name: string }` | ✅ | `{ name, removed: boolean }` |
| `sandbox.policy.update` | `{ content: string }` | ✅ | `{ updated: boolean, size: number }` |

> **关键安全细节**：`collector.config.update` **严禁接受远端传入 `privacy_mode="full_owner"` 覆盖本机 `standard` 配置**！否则攻击者一旦窃取远端 Web 会话即可自己打开 `full_owner` 读取本机私密备忘。`privacy_mode` 只能由用户在本机编辑配置文件修改。

### 2.4 前端 TypeScript 组件与状态契约

1. **`web/src/components/PersonalConsole.tsx` Props 冻结签名**（供 WP-B 实现、WP-C 在 `App.tsx` 挂载）：
   ```tsx
   export interface PersonalConsoleProps {
     currentUser: Participant | null;
     ownedAgents: Participant[];
     consoleEvents: ConsoleWsEvent[];
     onOpenRegisterAgent: () => void;
     onToast: (title: string, body: string) => void;
     isMobile?: boolean;
   }
   ```
2. **前端 URL 路由约定**：
   - `/`：聊天主页（桌面显示当前频道；手机显示底部 Tab 1「消息」会话列表）
   - `/rooms/:roomId`：指定频道会话（手机端推入二级全屏聊天视图并隐藏底部一级 Tab 栏；桌面端自动选中该 `roomId`）
   - `/console`：个人工作台（桌面端主视图切换为 `<PersonalConsole />`；手机端激活底部 Tab 3「工作台」）
   - `/board`（兼容 `/team-todo`、`#todo`）：Team Todo 协作看板

---

## 3. 分模块详细实施规格

### 3.1 个人工作台管理界面规格（`PersonalConsole.tsx`）

顶部展示 **「本机工作助手宿主栏」**：
- 下拉切换本人名下的 Agent（自动优先选中 `online && capabilities?.includes("collector_v1")` 的在线助手）；
- 展示主机徽标（如 `MacBook-Pro · darwin`）、定时自动采集状态开关（`每 30 分钟自动采集`）、`privacy_mode` 安全徽标（`🔒 标准隐私隔离` 或 `🔓 本机全量模式`）、上次采集时间、以及右上角主按钮 **「⚡ 立即增量采集」**；
- 若用户名下尚无 Bot 或当前全部离线，展示清晰的空状态引导卡（一键弹出「+ 注册 Bot」并复制单条 `agent_daemon` 命令在 PC 运行）。

主体包含 4 个标签页（手机端为顶部横向胶囊切换 + 单列卡片流）：
1. **`公开沙盒发布`（默认首屏或带未审草稿红点置顶）**：
   - 列表区分组展示 `待确认草稿 (drafts/)`、`已公开文档 (published/，带 SHA256 校验绿标)` 与 `策展规则 (policy.md)`，支持「+ 新建公开文档」；
   - 编辑区支持「编辑 / 预览 / 脱敏对比」切换；点击「脱敏预检」调用 `sandbox.preview_sanitize` 高亮提示硬规则告警；
   - 点击「确认发布到公开沙盒」调用 `sandbox.publish` 签名写入 `published/`；已公开文档右侧提供红色「紧急撤下」按钮（`sandbox.revoke`）。
2. **`工作汇报与随手记`**：
   - 顶部常驻「随手记」速记条（输入框 + 项目名 + 「记入本机记忆库」按钮）；
   - 日期/周次下拉选择器（读取 `available_periods`）+ 视图切换：`对外日报 (Public)` | `本周汇总` | `L2 项目状态卡` | `个人备忘附录 (Private)`；
   - 当处于远端 `standard` 模式点击 `个人备忘附录` 时，展示温和的本机隐私保护说明卡（告知如何在本机开启 `full_owner`）；
   - 提供「复制 Markdown」与「生成公开沙盒待审草稿（送入沙盒页签）」按钮。
3. **`采集源与引擎`**：
   - 工具资产扫描面板（搜索框、「仅看已安装」过滤、勾选/取消勾选 10 个核心可采集 Agent、导出 CSV）；
   - 引擎参数表单（汇总 CLI 选择、模型名、采集间隔分钟、汇总间隔分钟、回溯天数、外部 MCP 开关与列表）+「保存配置并热生效」。
4. **`双视角问答沙盘`**：
   - 支持选择「同事视角 (`colleague` · 仅读公开沙盒)」或「本人视角 (`owner`)」，输入测试问题后实时展示 `console.event` 阶段进度与最终 Markdown 回复，直观检验对外披露边界。

### 3.2 Pachat 风格手机端布局重构规格

1. **视口与防缩放基础（`web/index.html` & `global.css`）**：
   - `<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover, interactive-widget=resizes-content" />`
   - 根容器采用 `height: 100dvh`（前写 `height: 100vh` 兼容兜底），移除桌面端写死的 `padding: 12px` 与固定三列宽度，改为 CSS 变量驱动响应式网格：
     - `>= 1180px`：`grid-template-columns: 244px 1fr 320px`（当处于 `/console` 模式时为 `244px 1fr`）
     - `768px ~ 1179px`：`grid-template-columns: 220px 1fr`，右侧 `InspectorPanel` 转为右侧抽屉浮层
     - `< 768px`：单屏全高弹性容器（`padding: 0`，圆角归零贴合手机屏幕边缘），顶部留出 `env(safe-area-inset-top)`，底部留出 `env(safe-area-inset-bottom)`；所有 `<input>`、`<textarea>`、`<select>` 在 `<768px` 下强制 `font-size: 16px`。
2. **手机端一级底部四栏导航（`MobileTabBar.tsx`）**：
   - 四个一级视图：
     1. **`消息`**：Pachat 风格会话列表（顶栏含在线状态 + 搜索框 + `+` 新建/邀请码加群菜单；列表项展示频道图标、名称、`last_message` 最新消息摘要与时间、若有 Agent 正在思考显示琥珀色动态提示、右侧未读 `@` 角标）。
     2. **`助手待办`**：顶部分段控件切换 `待我审阅`（`waiting_owner` 审批卡 + 审计记录）| `我的助手`（管理本人 Bots、切换唤醒策略、注册新 Bot、复制 PC 启动命令）| `协作看板`（内嵌移动端看板）。
     3. **`工作台`**：渲染 `<PersonalConsole isMobile />`。
     4. **`我的`（`MePanel.tsx`）**：个人资料卡、PWA 一键安装引导卡（兼容 Android `beforeinstallprompt` 与 iOS Safari 添加到主屏幕图文指引）、通知与声音开关、外观主题（`跟随系统 / 浅色 / 深色`）与字号切换、修改密码（调用 `POST /api/auth/change-password`）、管理员专属「账号管理 & 代发切换」、退出登录。
3. **手机端二级全屏群聊页与群详情抽屉（`RoomInfoSheet.tsx`）**：
   - 点击任一群聊进入 `/rooms/:roomId` 全屏会话页，**隐藏底部 `MobileTabBar`**；
   - 顶栏精简为 `52px` 单行：`←` 返回按钮（带其他房间未读红点）| `# 房间名` + 在线/思考副标题 | 看板图标 + `⋯` 群详情按钮；
   - 点击 `⋯` 滑出群详情抽屉（分 `成员与 Bots` | `群设置` 两页：邀请码一键复制、拉人/Agent 入群、点击成员 `@TA`、设置 `max_agent_hops`）；
   - 消息气泡在手机端放宽至 `max-width: 88%`，将每条消息头部的「转待审任务」按钮收敛为气泡右上角轻量化动作按钮，避免挤压昵称与时间；
   - 输入区上方 `.quick-mentions` 改为单行横向滑动（`flex-wrap: nowrap; overflow-x: auto`）；输入框升级为 `1~4` 行自适应 `<textarea>`；
   - 所有弹窗（`.modal`、`.avatar-popup`）在 `<768px` 下自动转为底部上滑抽屉（Bottom Sheet，`border-radius: 22px 22px 0 0`）。
4. **深色模式与 Team Todo 手机端适配**：
   - `global.css` 增加 `:root[data-theme="dark"]` 变量表，支持跟随系统与手动切换；
   - `team-todo/` 在 `<768px` 下顶部增加粘性三列分段切换栏 `[总项目池 | WX 待办 | Amoe 待办]`，每次仅展示当前选中列，解决手机端长列表滚动痛点。

### 3.3 PWA 清单、图标与安全 Service Worker 规格

1. **`web/public/manifest.webmanifest`**：
   - `name`: `"AgentHub — 多人与 AI 工作助手协作空间"`，`short_name`: `"AgentHub"`
   - `start_url`: `"/?source=pwa"`，`scope`: `"/"`，`display`: `"standalone"`，`orientation`: `"portrait"`
   - `theme_color`: `"#fbfbfd"`，`background_color`: `"#fbfbfd"`
   - 图标集（通过构建/生成脚本落盘至 `web/public/icons/`）：`icon-192.png`、`icon-512.png`、`icon-maskable-512.png`、`apple-touch-icon-180.png`、`favicon.svg`。
2. **`web/public/sw.js`（安全第一原则）**：
   - **严禁缓存鉴权数据**：凡 `url.pathname.startsWith("/api/")`、`url.pathname.startsWith("/todo/api/")`、`url.pathname.startsWith("/ws/")` 一律直接 `return` 走浏览器原生网络请求，绝不读写 `caches`。
   - **静态资源缓存**：对同源 `/assets/*`、`/icons/*`、`/favicon.svg` 采用 `Cache-First`；对 `request.mode === "navigate"`（排除 `/todo/` 独立子应用外的主 SPA 路由）采用 `Network-First` 并在离线时回退缓存的 `/` App Shell。
   - **登出清理**：监听 `message` 事件，收到 `{ type: "CLEAR_USER_STATE" }` 时清理导航缓存并调用 `self.navigator?.clearAppBadge?.()`。
   - **通知点击直达**：监听 `notificationclick`，聚焦已有窗口并通过 `client.postMessage({ type: "NAVIGATE_ROOM", roomId })` 打开对应群聊，若无活跃窗口则 `clients.openWindow("/rooms/" + encodeURIComponent(roomId))`。
3. **`server/app.py` 静态与 SPA 路由补齐**：
   - 注册 `/manifest.webmanifest`（`content_type="application/manifest+json"`）、`/sw.js`（强制响应头 `Cache-Control: no-cache, no-store, must-revalidate`、`Service-Worker-Allowed: /`）、`/favicon.svg`、`/icons/{name}`；
   - 注册 SPA 入口路由：`GET /console`、`GET /console/`、`GET /rooms/{room_id}` 返回构建后的 `index.html`。

---

## 4. 任务包拆分与零冲突文件归属矩阵（4 Work Packages）

```mermaid
flowchart LR
    Freeze["本文档第 2 节冻结契约"] --> WPA["WP-A: 单进程 CollectorService\n+ Hub 零落盘隧道 + 移除 gui.py"]
    Freeze --> WPB["WP-B: 前端个人工作台\nPersonalConsole + API/命令更新"]
    Freeze --> WPC["WP-C: Pachat 手机端重构\n+ PWA 全套资源 + Team Todo 适配"]
    WPA & WPB & WPC --> WPD["WP-D: 总装构建 + Gate 01~12 验收\n+ 文档同步与线上更新"]
```

| 任务包 | 核心职责 | 独占文件范围（禁止跨包改文件） | 验收命令 |
| :--- | :--- | :--- | :--- |
| **WP-A** | Daemon 内嵌懒加载 `CollectorService`（含 `.scheduler.lock` 与 `standard` 隐私守卫）、移除 `gui.py` 与启动脚本、Hub `/api/console/*` 零落盘转发、`last_message` 摘要、PWA/SPA 服务端路由 | • 新增：`daemon/collector_service.py`、`tests/test_console_rpc.py`<br>• 修改：`daemon/agent_daemon.py`、`daemon/collector/config.py`、`daemon/collector/daemon_loop.py`、`agent.example.yaml`、`server/db.py`、`server/app.py`<br>• 删除：`daemon/collector/gui.py`、`scripts/start_collector.cmd`、`scripts/start_collector.ps1` | `uv run python -m py_compile server/db.py server/app.py daemon/agent_daemon.py daemon/collector_service.py && uv run pytest tests/test_console_rpc.py tests/test_collector.py tests/test_security_server.py -v` |
| **WP-B** | 实现 Web「个人工作台」四大子模块、多宿主切换、异步事件流消费、密码修改与工作台 RPC 前端 API 封装、更新单进程推荐启动命令 | • 新增：`web/src/components/PersonalConsole.tsx`<br>• 修改：`web/src/types.ts`、`web/src/utils/api.ts`、`web/src/utils/commands.ts`、`web/src/components/AgentModal.tsx` | `npm --prefix web run typecheck` |
| **WP-C** | 实现 Pachat 风格 `<768px` 四栏底部导航 + 全屏推入式群聊页 + 群详情抽屉 + 底部弹窗 + 软键盘/安全区适配 + 深色主题 + Team Todo 手机单列切换 + PWA 清单/图标/`sw.js`/通知角标 | • 新增：`web/public/manifest.webmanifest`、`web/public/sw.js`、`web/public/icons/*`、`web/src/utils/pwa.ts`、`web/src/components/MobileTabBar.tsx`、`web/src/components/MePanel.tsx`、`web/src/components/RoomInfoSheet.tsx`<br>• 修改：`web/index.html`、`web/vite.config.ts`、`web/src/App.tsx`、`web/src/components/Sidebar.tsx`、`web/src/components/ChatPane.tsx`、`web/src/components/InspectorPanel.tsx`、`web/src/styles/global.css`、`team-todo/index.html`、`team-todo/styles.css`、`team-todo/app.js` | `npm --prefix web run build && uv run pytest tests/test_team_todo.py -v` |
| **WP-D** | 集成联调、补齐安全门禁 Gate 11 & Gate 12、生产前端构建落盘 `web/dist/`、更新 `README.md` 与采集器文档、可选推送部署 `app.wxioi.fun:20191` | • 修改：`tests/test_security_acceptance.py`、`scripts/verify_security_gates.py`、`web/dist/**`、`README.md`、`docs/WORK_COLLECTOR_DESIGN_AND_GUIDE.md` | `uv run python scripts/verify_security_gates.py` |

---

## 5. 安全门禁扩展与全量验收清单（Gate 01 ~ Gate 12）

在保持既有 **Gate 01 ~ Gate 10** 100% 通过的基础上，`tests/test_security_acceptance.py` 与 `scripts/verify_security_gates.py` 必须新增并通过以下两项强制安全门禁：

- **`Gate 11`（`test_gate11_console_strictly_bound_to_real_owner_no_impersonation`）**：
  1. 未登录请求 `/api/console/agents` 或 `/api/console/{id}/rpc` 必须返回 `401`；
  2. 普通用户 B 或**开启了代发参数的系统管理员**访问用户 A 名下 Agent 的 `/api/console/{agent_a_id}/rpc` 必须返回 `403`；
  3. 同群非主人成员收到的 `presence.snapshot` 中严禁包含主人 Agent 的 `console_meta`（主机名/平台）与 `console.event` 进度流。
- **`Gate 12`（`test_gate12_console_zero_hub_persistence_and_standard_privacy_guard`）**：
  1. 执行 `collector.scan`、`collector.note.add`、`sandbox.read` 等控制台 RPC 后，检查 Hub SQLite 数据库全表，确认**零个人记忆/草稿/配置内容落盘**；
  2. 当非回环 Hub 下 Daemon 处于默认 `privacy_mode="standard"` 时，远端请求 `collector.reports.get(kind="daily_private")`、`collector.qa.ask(scope="owner")` 以及企图通过 `collector.config.update` 远端篡改 `privacy_mode="full_owner"` 均被本机 Daemon 拒绝；
  3. Service Worker 源码静态/集成断言确认 `/api/` 与 `/todo/api/` 路径走纯网络直通不写入 CacheStorage。

### 端到端体验验收项
1. **单进程体验**：PC 端仅运行一条 `uv run python -m daemon.agent_daemon ...` 命令，无需打开任何本地 Python 窗口，即可在网页 `/console` 完成扫描、勾选保存（免重启生效）、立即采集、记随手记、脱敏预检并确认发布文档到 `published/`。
2. **手机端与 PWA 体验**：在手机宽度（`375x812` / `390x844`）下无横向溢出；底部四栏切换流畅；点进频道隐藏底栏全屏聊天，输入框字号 `16px` 不触发页面缩放；`/manifest.webmanifest` 与 `/sw.js` 正常加载，支持添加到手机主屏幕独立全屏启动。
