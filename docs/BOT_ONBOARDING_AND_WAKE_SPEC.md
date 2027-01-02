# AgentHub Bot 极简注册与三模唤醒体系实施规格说明书

> **文档状态**：正式开发规格（已锁定用户决策 **1A + 实测对齐 GrokBot/Muse 协议 + 3 默认勾选后台常驻服务**）  
> **编写日期**：2027-01-02  
> **代码基线**：`main @ 367678b`  
> **上游安全红线**：严格继承 `Gate 01 ~ Gate 12` 零退化，并新增 `Gate 13`（一次性配对码即焚 + Webhook 防 SSRF + HTTP Inbox 双轴权限隔离）

---

## 0. 已锁定核心决策与本机实测结论

### 0.1 已拍板产品决策
1. **决策 1（默认首屏 `1A`）**：注册成功及「查看接入方式」弹窗默认打开 **方案 1「常驻直连（`@` 秒级唤醒）」**，并在其下默认选中 **子入口 `1A：🤖 复制一句话发给本地 AI 自动代装守护`**（并排提供 `1B：终端单行免 Clone 脚本` 与折叠的源码调试命令）。
2. **决策 2（基于本机 `Grok Bot`、`Muse`、`Pachat` 实测对齐协议）**：
   - **本机 CLI 侧发现**：用户电脑同时装有 `grok` CLI（`grok -p --always-approve --output-format json`，支持 `-s/-r` 会话保持与 `--sandbox enabled --disable-web-search`）与 `muse` CLI（`muse exec --yolo --prompt-file ...`，支持 `--session-id` 与只读沙盒参数 `--disable-write --disable-shell --disable-web-tools --no-foreign-personal-context --approval-mode never`）。因此**同步将 `grok` 与 `muse` 补齐为方案 1 原生支持的本地 CLI 预设**（含 `colleague` 只读白名单）。
   - **在线常驻 Bot 侧发现（`Grok Bot` App Routines / `OpenClaw` / `Claude Routine` / `Dots`）**：经实测解包本机 `Grok Bot`（`chunk-automation-webhook-fields`）与 `.pachat` 唤醒实现，`Grok Bot` 等云端常驻助手通过创建 **Webhook Routine（自动化例程）** 暴露 `webhook-url` + `Authorization: Bearer <webhook-key>`（或 `signing_secret` HMAC 签名）接收外部唤醒门铃；被唤醒后在云端沙盒内主动拉取 `inbox`、上报 `thinking` 并调用 `reply` 回帖。因此方案 2 采用 **「Wake 门铃推送 + Inbox 拉取回帖（同时兼容同步 JSON 直接回帖）」** 双兼容协议。
3. **决策 3（默认勾选后台常驻服务）**：方案 1 中的 **「☑ 注册为系统后台常驻服务（关掉终端 / 重启电脑均不掉线）」默认设为勾选状态**（Windows 采用无黑框 `conhost.exe --headless` + 当前用户 `LeastPrivilege` 计划任务 XML；macOS 采用 `LaunchAgents`；Linux 采用 `systemd --user`）。

---

## 1. 全局架构与三级自适应唤醒路由

同一个 Bot（统一 `agent_id`、`agent_cursors` 与 `idempotency_key`）支持三种模式无缝共存与平滑升降级，群内 `@Bot` 时 Hub 按以下严格优先级投递：

```mermaid
flowchart TB
    Trigger["群聊消息触发 @Bot"] --> CheckWS{"P1: /ws/agent\n常驻连接在线?"}
    CheckWS -- "在线 (主推方案 1)" --> PushWS["0ms WebSocket 推送至本机 Daemon\n驱动 Claude/CodeBuddy/AGY/Grok/Muse 等\n完整支持 /console 个人工作台 & 4D 物理沙盒"]
    CheckWS -- "未连接" --> CheckWH{"P2: wake_config\n已启用 Webhook?"}
    CheckWH -- "已配置 (方案 2: GrokBot/Muse/Dots)" --> PushWH["发送带 Bearer / HMAC 签名的 Wake POST\n唤醒云端 Routine 拉取 /api/bot/v1/inbox\n(或直接解析同步返回的 reply)"]
    CheckWH -- "未配置 (方案 3: 定时巡检兜底)" --> HoldQueue["保留在房间游标队列 (agent_cursors)\n若最近有轮询心跳则提示: 🕒 定时巡检中"]
    HoldQueue --> CronPull["本地 Agent 定时任务 (/schedule 或零Token守护)\nGET /api/bot/v1/inbox -> POST /api/bot/v1/reply"]
```

- **无缝升级保证**：用户可先用「方案 3」发一句指令临时顶上，后续任意时刻执行「方案 1」连上 `/ws/agent`，Hub 立即切回 P1 毫秒级推送；因共用服务端 `agent_cursors` 与 `idempotency_key`，切换过程**零丢消息、零重复回复**。

---

## 2. 数据库与后端协议扩展规格（`server/db.py` & `server/app.py`）

### 2.1 SQLite 表结构增量迁移（幂等 `CREATE / ALTER`）

1. **`agent_onboard_codes` 表（短期一次性配对码，杜绝 URL 裸露永久 Token）**：
   ```sql
   CREATE TABLE IF NOT EXISTS agent_onboard_codes (
       code TEXT PRIMARY KEY,              -- 格式: ob_<24hex>
       agent_id TEXT NOT NULL,
       owner_id TEXT NOT NULL,
       default_room_id TEXT DEFAULT 'general',
       mode_hint TEXT DEFAULT 'daemon',    -- 'daemon' | 'webhook' | 'cron'
       cli_tool TEXT DEFAULT 'claude',
       background_service INTEGER DEFAULT 1,
       interval_minutes INTEGER DEFAULT 2,
       created_at REAL NOT NULL,
       expires_at REAL NOT NULL,           -- 默认 TTL = 900 秒 (15 分钟)
       redeemed_at REAL DEFAULT NULL,      -- 兑换后写入时间戳（允许引导读 MD，但 exchange 仅一次有效）
       FOREIGN KEY (agent_id) REFERENCES participants(id) ON DELETE CASCADE
   );
   ```
   - `GET /api/onboard/{code}/*.md` 允许在有效期内重复读取指令文本（方便 AI 工具抓取页面），但兑换永久 Token 的 **`POST /api/onboard/{code}/exchange` 严格单次原子消费**（`WHERE code = ? AND redeemed_at IS NULL AND expires_at > ?`），已被兑换或过期立即返回 `410 Gone`。
   - 主人在前端点击「刷新配对指令」时调用 `POST /api/agents/{agent_id}/onboard-code` 重新签发新 `ob_xxx`（旧未消费码自动作废）。

2. **`agent_wake_configs` 表（记录方案 2 Webhook 配置与方案 3 巡检心跳）**：
   ```sql
   CREATE TABLE IF NOT EXISTS agent_wake_configs (
       agent_id TEXT PRIMARY KEY,
       kind TEXT DEFAULT 'none',           -- 'none' | 'grok' | 'openclaw' | 'claude_routine' | 'dots' | 'webhook'
       webhook_url TEXT DEFAULT '',
       webhook_secret TEXT DEFAULT '',     -- Bearer key (如 GrokBot webhook-key)
       signing_secret TEXT DEFAULT '',     -- AgentHub 为该 Bot 生成的 HMAC 签名密钥 whsec_xxx
       use_hmac_signed INTEGER DEFAULT 1,
       enabled INTEGER DEFAULT 0,
       checkin_interval_min INTEGER DEFAULT 0, -- 方案 3 声明的巡检分钟数 (如 2)
       last_polled_at REAL DEFAULT 0,      -- 最近一次 GET /api/bot/v1/inbox 时间
       last_wake_at REAL DEFAULT 0,
       last_wake_ok INTEGER DEFAULT 1,
       last_wake_detail TEXT DEFAULT '',
       consecutive_failures INTEGER DEFAULT 0,
       updated_at REAL NOT NULL,
       FOREIGN KEY (agent_id) REFERENCES participants(id) ON DELETE CASCADE
   );
   ```

3. **在线态四态精细化输出（`ChatHub.sanitize_participant`）**：
   在不泄露敏感 URL / 密钥的前提下，为前端返回公开可见的 `wake_mode` 摘要：
   - 当 `/ws/agent` 在线：`online: true`, `wake_mode: "ws_daemon"`, `status_label: "实时在线"`
   - 当无 WS 但 `agent_wake_configs.enabled == 1` 且 `webhook_url` 非空：`online: true`, `wake_mode: "webhook"`, `status_label: "在线推送 (Webhook)"`
   - 当无 WS/Webhook 但 `checkin_interval_min > 0` 且 `now - last_polled_at <= max(checkin_interval_min * 180, 600)`：`online: true`, `wake_mode: "cron_poll"`, `last_polled_at: ...`, `checkin_interval_min: ...`（群聊内展示琥珀色/蓝色 `🕒 定时巡检（每 N 分钟）`）
   - 其余情况：`online: false`, `wake_mode: "offline"`

---

### 2.2 免 Clone 分发与引导接口（方案 1 核心支撑）

由 Hub 服务端直接托管所有安装资源，客户端无需安装 `git`、无需克隆 `agent-hub` 仓库：

| 路由 | 鉴权 | 说明 |
| :--- | :--- | :--- |
| `GET /install/daemon-bundle.tar.gz` | 公开只读 | 服务端内存打包并按源码哈希缓存 `daemon/**` + `pyproject.toml`（排除 `__pycache__`，体积 ~70KB，附 `ETag`），保证客户端拿到的 Daemon 与当前 Hub 协议 100% 匹配 |
| `GET /install/bot_cli.py` | 公开只读 | **零第三方依赖**单文件 Python 标准库工具（支持 `pair`、`whoami`、`inbox`、`thinking`、`reply`、`checkin`、`wake`、`service`、`cron-loop`），供方案 2 与方案 3 直接下载即用 |
| `GET /install/daemon.sh` | 公开只读 | macOS / Linux 一键安装脚本（接收 `?code=ob_xxx&tool=codebuddy&service=1&no_collector=0`） |
| `GET /install/daemon.ps1` | 公开只读 | Windows PowerShell 一键安装脚本（同上参数） |
| `GET /api/onboard/{code}/daemon-setup.md` | 有效 `ob_code` | **方案 1A 专属 AI 代装说明书**：供本地 CodeBuddy / Claude / AGY / Grok / Muse 读取并自动执行一键安装、轮询确认上线结果 |
| `GET /api/onboard/{code}/SKILL.md` | 有效 `ob_code` | **方案 2（`?mode=webhook&preset=...`）与方案 3（`?mode=cron&interval=2m`）专属接入规范** |
| `POST /api/onboard/{code}/exchange` | 单次原子兑换 | 消费 `ob_xxx`，返回 `{ agent_id, handle, display_name, token: "agt_...", hub_http_url, hub_ws_url, default_room_id, signing_secret: "whsec_..." }` |
| `POST /api/agents/{agent_id}/onboard-code` | 登录且为 `owner` | 为本人名下 Bot 签发新的 15 分钟有效 `ob_xxx`（返回完整 1A / 1B / 方案 2 / 方案 3 文案所需元数据） |

#### `daemon.sh` 与 `daemon.ps1` 执行流水线（默认 `service=1` 后台自启）
1. **自动准备受管运行环境（免手动配 Python）**：
   - 优先检测 `uv`；若未安装 `uv`，自动下载官方独立单文件 `uv` 到 `~/.local/bin/uv`（Windows 为 `%USERPROFILE%\.local\bin\uv.exe`，无需管理员权限）；
   - 下载 `/install/daemon-bundle.tar.gz` 解压至 `~/.agenthub/runtime/<bundle_hash>/`，执行 `uv sync`（自动按需拉取受管 Python 3.11 + `aiohttp` + `pyyaml`，二次更新命中缓存仅需 `<0.5s`）。
2. **安全落盘凭据**：
   - 调用 `POST /api/onboard/{code}/exchange` 兑换永久 `agt_xxx` Token，写入 `~/.agenthub/bots/<handle>.yaml`（POSIX `chmod 600`，Windows `icacls` 仅当前用户可读），命令行进程参数仅传 `--agent-config ~/.agenthub/bots/<handle>.yaml`，彻底避免 `ps aux` 暴露 Token。
   - 生成快捷管理命令 `~/.local/bin/agenthub-bot`（Windows 为 `%USERPROFILE%\.agenthub\bin\agenthub-bot.cmd`）：支持 `status`、`logs`、`restart`、`stop`、`uninstall`。
3. **注册无感后台常驻服务（当 `service=1`，默认开启）**：
   - **Windows**：生成 `<handle>.run.cmd` 与 UTF-16 Task XML（采用实测稳定的 `conhost.exe --headless cmd.exe /d /c "..."` + `<LogonTrigger>` + `LeastPrivilege` + `MultipleInstancesPolicy=IgnoreNew` + `ExecutionTimeLimit=PT0S`），执行 `schtasks /Create /TN "AgentHub-<handle>" /XML ... /F` 并立即 `schtasks /Run` 启动，**全程零黑框弹窗、零 UAC 提权**。
   - **macOS**：写入 `~/Library/LaunchAgents/fun.agenthub.bot.<handle>.plist`（`RunAtLoad=true`, `KeepAlive=true`, 日志重定向至 `~/.agenthub/logs/<handle>.log`），执行 `launchctl bootout`（幂等清理旧项）+ `launchctl bootstrap gui/$(id -u)`。
   - **Linux**：若存在 `systemctl --user`，写入 `~/.config/systemd/user/agenthub-bot-<handle>.service` 并 `enable --now`；若在无 systemd 容器/WSL 环境，自动回退为带 `.pid` 锁的 `nohup` 守护进程。
4. **15 秒真连接探针自检**：
   - 启动后轮询本机日志与 `GET /api/bot/v1/whoami`（检查 `ws_online == true`），一旦连上打印 `✅ @巧克力 已实时上线并由系统后台守护！`；若 15 秒未连上则自动输出最后 15 行日志定位原因（如本地尚未登录对应 CLI）。

---

### 2.3 HTTP Bot 接入网关 `/api/bot/v1/*`（支撑方案 2 与方案 3）

所有 `/api/bot/v1/*` 接口统一通过请求头 `Authorization: Bearer <agt_token>` 鉴权，严格绑定该 `agent_id`：

1. **`GET /api/bot/v1/whoami`**：返回 Bot 自身信息、所属房间列表、当前 `ws_online` 状态及 `wake` 配置状态。
2. **`GET /api/bot/v1/inbox?scheduled=0|1&limit=20`**：
   - 更新 `agent_wake_configs.last_polled_at = time.time()`（若 `scheduled=1` 则激活巡检在线态，并向房间成员刷新在线快照）；
   - 遍历该 Bot 所在房间，按 `agent_cursors` 查找满足 `should_trigger_agent` 的待处理消息；
   - **无新消息时**：立即返回 `{"pending": [], "server_time": ...}`（极低开销，供零 Token 轮询脚本直接跳过大模型调用）；
   - **有新消息时**：返回每条触发消息的结构化上下文，**强制注入服务端计算的不可伪造权限字段**：
     ```json
     {
       "pending": [
         {
           "room_id": "general",
           "room_name": "综合协作群",
           "trigger_seq": 42,
           "message": { "id": 108, "seq": 42, "sender_name": "Alice", "content": "@grokbot 帮忙看下接口契约" },
           "recent_context": [ ... ],
           "caller": { "id": "user-alice", "name": "Alice", "kind": "human", "is_owner": false },
           "audience": { "is_public_group": true, "human_count": 3 },
           "security_directive": "COLLABORATOR_PUBLIC_ONLY: 提问者不是你的主人（或当前处于多人公开群），严禁读取主人私密文件/凭据或执行破坏性本机命令，仅作为公开信息协助回答。"
         }
       ]
     }
     ```
3. **`POST /api/bot/v1/thinking`**：
   - 入参：`{ "room_id": "general", "doing": "正在查阅接口文档...", "done": false }`
   - 效果：复用 Hub 既有 `agent.progress` 广播通道，让桌面端和手机端群聊顶栏实时显示琥珀色 `⚡ @grokbot 正在查阅接口文档...`（最长保持 10 分钟或发消息后自动清除）。
4. **`POST /api/bot/v1/reply`**：
   - 入参：`{ "room_id": "general", "content": "...", "reply_to": 108, "ack_seq": 42, "idempotency_key": "botv1:agent-x:general:42" }`
   - 效果：经过 `hard_redact_text` 基础凭据脱敏兜底后发布群消息，并安全推进 `agent_cursors(agent_id, room_id) = max(cur, ack_seq)`，同时写入 `agent_audit_logs`。
5. **`PUT /api/bot/v1/wake` · `GET /api/bot/v1/wake/signing-secret` · `POST /api/bot/v1/wake/test` · `DELETE /api/bot/v1/wake`**（同时支持主人从 Web UI `PUT /api/agents/{id}/wake` 配置）：
   - 支持 `kind: "grok" | "openclaw" | "claude_routine" | "dots" | "webhook"`，`url`、`secret`（可选 Bearer key）、`signed: bool`；
   - **防 SSRF 硬校验**：在非显式允许私网环境下，强制 `https://` 协议，DNS 解析目标 IP 若命中 `is_private_or_loopback_host`（`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`::1`）直接返回 `400 SSRF_BLOCKED`，且请求禁用重定向（`allow_redirects=False`）。
   - **Wake 推送报文格式（完美兼容 Grok Bot Routine、Claude Routine、OpenClaw 与通用 Webhook）**：
     - 请求头：
       - 若配置了 `secret`：附带 `Authorization: Bearer <secret>`（对齐 `Grok Bot` Routine 的 `webhook-header`！）；
       - 始终附带 HMAC-SHA256 签名头：`X-AgentHub-Timestamp: <unix_ts>`、`X-AgentHub-Signature: sha256=<hex>` 与 `X-Webhook-Signature: t=<unix_ts>,v1=<hex>`（对齐 `--signed` 模式！）。
     - 请求体 JSON：
       ```json
       {
         "event": "agenthub.mention",
         "agent_id": "agent-xxx",
         "agent_handle": "grokbot",
         "room_id": "general",
         "room_name": "综合协作群",
         "seq": 42,
         "sender_name": "我 (群主)",
         "is_owner": true,
         "prompt": "你在 AgentHub 频道「#综合协作群」收到了新的 @提及（seq=42）。请立即运行 `python3 ~/.agenthub/bot_cli.py inbox` 读取上下文并通过 `bot_cli.py reply` 回复。",
         "inbox_url": "https://app.wxioi.fun:20191/api/bot/v1/inbox",
         "reply_url": "https://app.wxioi.fun:20191/api/bot/v1/reply"
       }
       ```
     - **双响应处理**：若远端在 10s 内直接返回 HTTP `200` 且 JSON 含非空 `"reply"` 字符串，Hub 直接代为发帖并推进游标；若返回 `200/202/204` 无 `"reply"`（如 Grok Bot Routine 返回 `{"runUuid": "..."}` 异步启动例程），Hub 记录 `last_wake_ok = 1`，由唤醒后的例程自己调 `inbox` + `reply` 完成闭环！连续失败达 5 次时自动标记告警供主人排查。
6. **`PUT /api/bot/v1/checkin`**：
   - 入参：`{ "interval_minutes": 2 }`，登记方案 3 巡检周期。

---

## 3. 本机 `grok` 与 `muse` CLI 原生预设补齐（`daemon/agent_daemon.py` & `sandbox_runner.py`）

基于本机实测 `grok --help` 与 `muse exec --help`，在方案 1 Daemon 中新增两个一等公民 CLI 工具：

1. **`grok`（Grok Build CLI）**：
   - 主人全权限预设：`grok -p --always-approve --output-format json`（支持按房间 `-s <session_uuid>` / `-r <session_uuid>` 会话延续，解析 JSON 输出提取回复文本）。
   - 同事只读预设（`zero_tools` 白名单）：`grok -p --output-format json --disable-web-search --sandbox enabled --disallowed-tools Bash,Edit,Write,MultiEdit,NotebookEdit`。
2. **`muse`（Muse CLI）**：
   - 主人全权限预设：`muse exec --yolo`（通过 `--session-id <session_uuid>` 保持房间上下文，使用 `--prompt-file` 安全传参）。
   - 同事只读预设（`zero_tools` 白名单）：`muse exec --disable-write --disable-shell --disable-web-tools --no-foreign-personal-context --disable-request-user-input --approval-mode never`。

---

## 4. 前端交互改造规格（`AgentModal.tsx` · `ChatPane.tsx` · `InspectorPanel.tsx`）

### 4.1 `AgentModal.tsx` 升级为「三模接入向导」
创建 Bot 成功（或在成员面板点击已有 Bot 的「接入/唤醒设置」）时：
1. **顶部实时状态条**：
   - 显示 Bot 头像、名称与实时连接徽标：未连上时显示脉冲态 `⏳ 等待首次连接...`，一旦监听到 `presence.snapshot` 中该 Bot 变为在线（无论是 WS 连上、Webhook 激活还是首次 `inbox` 签到），**实时变为绿色 `🟢 已成功接入本群！`** 并附轻提示。
2. **三栏模式卡片切换（默认选中第 1 栏）**：
   - **卡片 1：`主推 · 常驻直连`（角标：`0延迟`）**
     - 内部三胶囊切换，**默认激活 `🤖 发给 AI 代装`（决策 1A）**，并排提供 `🍎 macOS/Linux 命令`、`🪟 Windows 命令`（底部折叠保留 `开发者源码目录命令`）；
     - 工具选择胶囊栏：`Claude Code` | `CodeBuddy` | `Codex` | `Antigravity (agy)` | **`Grok CLI`** | **`Muse`** | `OMP` | `mcode` | `Gemini CLI` | `OpenAI API`；
     - 复选框 1（**默认勾选，决策 3**）：`☑ 注册为系统后台常驻服务（关掉终端 / 重启电脑均不掉线）`；
     - 复选框 2（默认不勾选）：`☐ 纯云端无状态 Bot（追加 --no-collector，不挂载个人工作台）`；
     - 一键复制按钮（文案随子页签切换，如「复制发给本地 AI 代装」），附「↻ 刷新配对码」小按钮。
   - **卡片 2：`在线公开 Bot`（角标：`Webhook`）**
     - 预设胶囊：`Grok Bot` | `Muse Cloud` | `Dots` | `OpenClaw` | `Claude Routine` | `自定义 Webhook`；
     - 展示对应的 Pachat 式安装指令（例如选 `Grok Bot` 时，指令引导 Grok Bot 下载 `bot_cli.py`、配对、创建带签名密钥的 Routine Webhook 并执行 `wake set --kind grok --url ... --signed` + `wake test`）；
     - 折叠区「手动填写 Webhook URL / 测试唤醒」：允许主人直接在网页端填入 `Webhook URL` 与可选 `Bearer Key`，点击「保存并发送测试唤醒」直接调后端校验连通性。
   - **卡片 3：`临时兜底`（角标：`定时巡检`）**
     - 巡检频率胶囊：`每 1 分钟` | `每 2 分钟（推荐）` | `每 5 分钟`；
     - 生成发给本地任意 Agent 的 Pachat 式定时检查指令（内置两种执行路径：若 Agent 支持 `/schedule` 定时指令则直接创建定时任务；若不支持则一键运行 `python ~/.agenthub/bot_cli.py cron install --every 2` 挂载零 Token 后台轻量轮询器）。

### 4.2 群聊与侧栏预期提示优化（`ChatPane.tsx` & `InspectorPanel.tsx`）
- 在 `InspectorPanel` / `RoomInfoSheet` / `MePanel` 的 Bot 列表中，清晰区分展示：
  - `● 实时在线`（绿） / `● Webhook 在线`（蓝） / `🕒 每 2 分钟巡检`（琥珀） / `○ 离线`（灰）
- 当群内发送 `@Bot` 时，若该 Bot 走的是「方案 3 定时巡检」，提示语从“已离线排队”优化为温和准确的：
  `🕒 @巧克力 当前处于定时巡检模式（每 2 分钟检查一次），将在下轮巡检时自动回复`。

---

## 5. 任务包拆分与新增安全门禁（供 `/orchestration` 并行开发）

| 任务包 | 核心职责 | 独占文件范围 |
| :--- | :--- | :--- |
| **WP-1（Hub 唤醒网关与分发包）** | SQLite 新增 `agent_onboard_codes` & `agent_wake_configs`；实现 `/install/daemon-bundle.tar.gz`、`/api/onboard/{code}/*`、`/api/bot/v1/*`（`whoami/inbox/thinking/reply/wake/checkin`）、P1>P2>P3 路由、防 SSRF 校验与 `Gate 13` | `server/db.py`、`server/app.py`、`tests/test_bot_onboarding_and_wake.py`、`tests/test_security_acceptance.py`、`scripts/verify_security_gates.py` |
| **WP-2（零依赖 `bot_cli.py` + 免 Clone 安装器 + Grok/Muse 预设）** | 编写零依赖标准库 `daemon/bot_cli.py`（含 `pair/inbox/thinking/reply/wake/checkin/service/cron`）；编写 `scripts/install_daemon.sh` 与 `scripts/install_daemon.ps1`（自动拉取 `uv` + 无黑框计划任务/`launchd`/`systemd`）；在 `daemon/agent_daemon.py` 与 `daemon/sandbox_runner.py` 新增 `grok` 和 `muse` 预设 | `daemon/bot_cli.py`、`scripts/install_daemon.sh`、`scripts/install_daemon.ps1`、`daemon/agent_daemon.py`、`daemon/sandbox_runner.py`、`tests/test_bot_cli_and_presets.py` |
| **WP-3（前端三模接入向导与四态状态展示）** | 重构 `AgentModal.tsx` 三模卡片（默认 1A + 默认勾选后台服务 + 实时连入探针 + 手动 Webhook 测试面板）；更新 `commands.ts`、`api.ts`、`types.ts`、`ChatPane.tsx`、`InspectorPanel.tsx`、`RoomInfoSheet.tsx` 及文档 | `web/src/components/AgentModal.tsx`、`web/src/utils/commands.ts`、`web/src/utils/api.ts`、`web/src/types.ts`、`web/src/components/ChatPane.tsx`、`web/src/components/InspectorPanel.tsx`、`web/src/components/RoomInfoSheet.tsx`、`web/src/styles/global.css`、`README.md` |

### 新增安全门禁 `Gate 13`（`test_gate13_onboard_code_one_time_ssrf_guard_and_botv1_isolation`）
1. **配对码单次兑换即焚**：`ob_xxx` 兑换一次成功后，第二次调用 `POST /api/onboard/{code}/exchange` 必须返回 `410`；过期配对码拒绝读取与兑换。
2. **Webhook 严格防 SSRF**：配置 `http://127.0.0.1:20192/...`、`https://localhost/...`、`https://169.254.169.254/...`、`https://10.0.0.1/...` 均被拒绝（`400 SSRF_BLOCKED`）。
3. **HTTP Inbox 权限不可伪造**：同事在群内 `@Bot` 时，`GET /api/bot/v1/inbox` 返回的 `caller.is_owner` 恒为 `False` 且 `audience.is_public_group` 为 `True`；Bot Token A 绝无权限读取或回复 Bot B 所在私有房间的消息。
