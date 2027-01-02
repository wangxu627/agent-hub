# AgentHub 安全边界改造总结与生产部署指南

> 本文档汇总 2027-01 落地的安全边界四阶段改造（WP-1 ~ WP-4）以及 `app.wxioi.fun` 生产环境部署架构与运维说明。
> 原始安全规格见：[docs/AGENTHUB_SECURITY_DEV_SPEC.md](AGENTHUB_SECURITY_DEV_SPEC.md)；协作开发契约见：[docs/worker-specs/00_MASTER_OVERVIEW_AND_CONTRACTS.md](worker-specs/00_MASTER_OVERVIEW_AND_CONTRACTS.md)。

---

## 一、安全边界四阶段改造汇总（WP-1 ~ WP-4）

本轮改造围绕「**源头隔离优于出口审核、双轴权限（执行权限 × 披露权限）、失败即拒绝、默认私密**」原则落地，全部变更已合并至 `main` 并通过零 Token 安全门禁验证。

### 1. WP-1：Hub 鉴权、房间与 Team Todo 隔离及可靠投递（commit `0935f25`）
- **核心改动文件**：`server/app.py`、`server/db.py`、`server/team_todo.py`、`server/todo_cli.py`、`team-todo/app.js`、`web/src/App.tsx`、`web/dist/*`、`tests/test_security_server.py`、`pyproject.toml`
- **关键能力**：
  - 默认启用 `AGENTHUB_AUTH_MODE=password` 会话鉴权；`dev` 模式仅限本地显式调试且严格禁止未认证冒充，所有写操作与敏感读取均绑定后端已验证身份。
  - **房间与归属过滤**：`GET /api/bootstrap` 未登录返回空房间与空成员；`GET /api/tasks`、`GET /api/audit-logs` 与 WebSocket `task.upsert` / `agent.progress` 按用户归属及房间可见性隔离推送。
  - **Bot 降权与受众元数据**：跨用户或 Bot 间 `@` 触发默认降级为 `colleague` 档位，消息附带 `audience` 元数据（识别群聊 vs 私聊受众）。
  - **Team Todo 作用域隔离**：`/todo/api/*`（除公开 `/todo/api/health` 与 `/todo/api/agent/*` 文档接口）全部接入登录会话或 Bearer Token 校验，按房间/项目隔离任务读写、认领与附件访问。
  - **可靠投递**：断线重连支持超过 50 条消息的分页补发，消息写入支持 `idempotency_key` 幂等去重，Agent 回复消息不再提前误推进 `agent_cursors`。

### 2. WP-2：Daemon 双轴权限、4D 沙盒与六通道出口收口（commit `7989716`）
- **核心改动文件**：`daemon/share_policy.py`、`daemon/sandbox_runner.py`、`daemon/agent_daemon.py`、`daemon/worktree_manager.py`、`privacy.example.yaml`、`agent.example.yaml`、`tests/test_security_daemon.py`、`tests/test_phase1.py`、`tests/test_phase3.py`
- **关键能力**：
  - **双轴权限判定（Fail-Closed）**：缺失发送者身份、无法验证的调用者或 `dev` 模式伪造身份一律拒绝执行；`PermissionContext` 同时约束执行档位（`owner` / `colleague`）与披露范围（`private` / `public_sandbox`）。主人在多人公开群中 `@` 自己的 Bot，披露范围同样收敛为公开沙盒，防止私域记忆泄露给同群成员。
  - **同批防抖隔离**：同一防抖窗口内的消息按 `(sender_id, tier, scope)` 独立分桶并隔离会话上下文，杜绝不同发送者混用权限档位或会话 ID。
  - **同事档白名单与 4D 物理沙盒**：
    - 仅允许经确认的只读 CLI 预设进入同事档，未命中预设或自定义 `--cli-cmd` 在同事档直接拒绝，绝不静默回退主人全权限。
    - `daemon/sandbox_runner.py` 在 macOS 上使用 `sandbox-exec`（Seatbelt，限制只读工作目录为公开沙盒 `published/`、屏蔽 `$HOME` 与敏感目录、拒绝内网回环及 RFC1918 地址，同时允许 Python/Xcode 工具链运行）、在 Linux 上使用 `bwrap`（Bubblewrap）做挂载与环境变量裁剪隔离。
    - 禁止同事触发 `sandbox_prep` 打开真实仓库 worktree。
  - **六通道出口收口**：异常报错、执行进度（`stderr` 不透传原文）、审计日志 `preview`（硬脱敏）、越界待办摘要（仅留原问题，不上传回复片段）、云端摘要同步与离线代答均按策略收口。
  - **前沿游标推进 & 权限撤销重检**：处理失败时绝不推进本地/远端游标；权限被撤销时拦截队列中和活跃中的会话任务。

### 3. WP-3：默认私密采集与公开沙盒确认发布流（commit `e1f452c`）
- **核心改动文件**：`daemon/public_sandbox.py`、`daemon/collector/privacy.py`、`daemon/collector/config.py`、`daemon/collector/daemon_loop.py`、`daemon/collector/summarizer.py`、`daemon/collector/gui.py`、`daemon/work_ledger.py`、`daemon/collector/adapters/{git_adapter.py,ext_mcp_notes.py}`、`daemon/collector/models.py`、`tests/test_public_sandbox.py`、`tests/test_collector.py`
- **关键能力**：
  - **移除源码个人关键词**：清理 `privacy.py` 中硬编码的个人项目关键词，仅保留通用脱敏词并由本机 `~/.agenthub/privacy.yaml`（参考 [privacy.example.yaml](../privacy.example.yaml)）加载 `redact_hard`、`exclude_paths` 与 `alias_map`。
  - **L0/L1 默认私密**：`classify_initial_visibility()` 及 Git、文件监控、MCP、随手记等采集源默认全部标记为 `private`，仅留本机。
  - **公开沙盒草稿-确认-发布流水线**：新增 `daemon/public_sandbox.py`（含 CLI 与 `--curate-draft`），支持在 `~/.agenthub/public_sandbox/` 中生成 `drafts/` 草稿、经主人确认后原子发布至 `published/`，并维护 `manifest.json` SHA256 校验与符号链接逃逸防护；Collector GUI 新增第 4 个公开沙盒管理页签。
  - **严格可读边界**：`work_ledger.py` 与 `summarizer.py` 在 `colleague` 视角下仅允许检索 `published/` 已发布内容，禁止直读 L0 原始事件与工作账本原文。

### 4. WP-4：零 Token 10 项安全门禁与集成修复（commit `bd7e6f2`）
- **核心改动文件**：`tests/test_security_acceptance.py`、`scripts/verify_security_gates.py`、`server/app.py`、`daemon/sandbox_runner.py`、`tests/test_collector.py`、`tests/test_phase3.py`
- **一键验证**：
  ```bash
  uv run python scripts/verify_security_gates.py
  ```
- **覆盖项**：
  1. `py_compile` 语法检查（`server/` 与 `daemon/`）
  2. 源码扫描（禁用个人词 SHA256 扫描 + 通用隐私词表检查）
  3. 全量 `pytest`（包含 10 项端到端安全门禁 `Gate 01` ~ `Gate 10`）
  4. 前端构建校验（`web/node_modules` 存在时执行 `npm --prefix web run build`）

---

## 二、生产环境部署架构（`app.wxioi.fun:20191`）

### 1. 端口规划与选型依据
- **公网 HTTPS/WSS 入口端口**：`20191`
- **后端本地监听地址**：`127.0.0.1:20192`
- **选型原因**：
  1. **避开已占用高密度端口段**：服务器 `20502..20526` 已被十余个既有服务集中占用，而 `20190` 之后的 `20191..20229` 区间完全空闲（下一个已占用端口为 `20230`），且已确认云安全组对 `20191` 放行外部访问。
  2. **兼容 `app.wxioi.fun` 全站 HSTS**：该域名下发了不区分端口的 `Strict-Transport-Security: max-age=31536000`，浏览器会自动把同域名任意端口的 `http://` 请求升级为 `https://`。若让 AgentHub 直接明文监听公网端口会导致 TLS 握手失败。
  3. **复用无 `sudo` TLS 反代容器模式**：宿主机 `/etc/nginx` 及 `/etc/nginx/ssl/wxioi.fun/privkey.pem` 为 `root` 权限管理；采用独立 `nginx:1.29-alpine` 容器以 `network_mode: host` 终结 `20191` TLS 与 WebSocket Upgrade，将流量转发至仅绑定 `127.0.0.1:20192` 的 AgentHub 后端，最小化公网暴露面。

### 2. 部署拓扑与目录结构
```text
公网客户端 / 远端 Daemon
   │  HTTPS / WSS (:20191, TLSv1.2/1.3 + HTTP/2)
   ▼
Docker 容器: agenthub-proxy (nginx:1.29-alpine, network_mode: host)
   │  http://127.0.0.1:20192 (Upgrade / Connection / X-Forwarded-Proto)
   ▼
PM2 守护进程: agent-hub (uv .venv python -m server.app)
   │
   ▼
SQLite WAL: /home/rabbitlbj/workfolder/agent-hub/data/agent_hub.db & team_todo.json
```

远端 `/home/rabbitlbj/workfolder/agent-hub/` 部署文件（不纳入 Git 版本控制）：
- `.env`（权限 `0600`，严禁入库）：
  ```ini
  AGENTHUB_AUTH_MODE=password
  AGENTHUB_HOST=127.0.0.1
  AGENTHUB_PORT=20192
  AGENTHUB_DB=/home/rabbitlbj/workfolder/agent-hub/data/agent_hub.db
  AGENTHUB_ADMIN_PASSWORD=<strong-random-password>
  ```
- `deploy/run.sh`（权限 `0700`）：加载 `.env` 后以 `.venv/bin/python -m server.app` 启动服务。
- `ecosystem.config.cjs`：PM2 进程配置（进程名 `agent-hub`），配合 `pm2 save` 与主机 `@reboot pm2 resurrect` 实现开机自启。
- `deploy/docker-compose.yml` 与 `deploy/nginx-proxy.conf`：托管 `agenthub-proxy` 容器（`restart: unless-stopped`），挂载 `/etc/nginx/ssl/wxioi.fun:/etc/nginx/ssl:ro`，开启长超时（`proxy_read_timeout 3600s`）及 `proxy_buffering off` 以稳定承载 `/ws/user` 与 `/ws/agent` 长连接。

### 3. 日常运维与更新流程
在本地打包干净的 `main`（不携带本地 `data/`、`.venv/` 或开发期密钥）同步至远端并重启：

```bash
# 1. 从本地同步代码快照到远端
git archive --format=tar HEAD | ssh rabbitlbj@app.wxioi.fun 'tar -xf - -C ~/workfolder/agent-hub'

# 2. 远端更新依赖、校验安全门禁并重启服务
ssh rabbitlbj@app.wxioi.fun '
  export PATH="$HOME/.local/bin:$PATH"
  cd ~/workfolder/agent-hub
  uv sync --frozen
  pm2 restart agent-hub
  docker compose -f deploy/docker-compose.yml up -d --force-recreate
'
```

> 注：通过 `git archive` 部署的运行目录不含 `.git` 元数据，因此若在远端目录直接跑全量 `pytest`，仅依赖本仓库 `.git` 历史扫描的 `tests/test_phase1.py::test_work_ledger_writer_and_loader` 会因找不到 `.git` 仓库而失败，其余全部单测与 10 项安全门禁均通过。

### 4. 部署验收检查清单
- **本地全量验证**（`main @ bd7e6f2`）：`uv run python scripts/verify_security_gates.py` 退出码 `0`，57 项测试全部通过，10/10 安全门禁 PASS。
- **远端公网连通与安全基线实测**（`https://app.wxioi.fun:20191`）：
  - `GET /`：HTTP/2 `200`，加载前端静态产物 `index-BVnfwaAm.js`，响应包含 `strict-transport-security: max-age=31536000`。
  - 未登录 `GET /api/bootstrap`：返回 `auth_mode="password"`、`current_user=null`、`rooms=[]`、`participants=[]`。
  - 未登录 `GET /todo/api/tasks`：返回 `401`；`GET /todo/api/health` 返回 `200`。
  - `@me` 登录后 `GET /api/bootstrap` 与 `wss://app.wxioi.fun:20191/ws/user` WebSocket 握手均正常（收到首帧 `presence.snapshot`）。

---

## 三、三模接入安全机制与 Gate 11 ~ Gate 13

同一 Bot 可以在三种接入方式之间升降级。安全上不靠客户端自报身份，而靠服务端绑定的 Token、游标和不可伪造的权限字段。

### 1. 三模接入

- **常驻直连（主推）**：一次性配对码 `POST /api/onboard/{code}/exchange` 单次即焚后，才发放长期 `agt_` Token。安装脚本不得把 Token 放进进程参数；凭据文件在 POSIX 上为 `0600`。在线判定以 `/ws/agent` 为准，`@` 走毫秒级推送，个人工作台仍受 Gate 11 / Gate 12 约束。
- **在线公开 Bot（Webhook）**：只允许显式启用的 `https` 门铃。配置了 secret 时附带 `Authorization: Bearer`，并始终附带 HMAC 签名头。请求禁止跟随重定向。云端 Routine 被唤醒后用 Bot Token 拉 inbox，不能凭 Webhook 调用方伪造主人身份。
- **定时巡检（兜底）**：`daemon/bot_cli.py cron-tick` 在 `pending` 为空时直接退出，不启动本地大模型。有提及时，提示词必须区分「主人指令」与「同事公开咨询」；公开群即使调用者是主人，也按公开咨询处理。系统定时任务只传 `--profile`，不传 Token。回帖携带 `idempotency_key` 与 `ack_seq`，避免巡检重入造成重复回复。

### 2. Gate 11 ~ Gate 13

- **Gate 11**（`test_gate11_console_strictly_bound_to_real_owner_no_impersonation`）：未登录访问个人工作台返回 `401`；其他用户或开启代发的管理员访问他人 Agent 的控制台 RPC 返回 `403`；同群非主人的在线快照不得包含主人控制台元数据或控制台事件流。
- **Gate 12**（`test_gate12_console_zero_hub_persistence_and_standard_privacy_guard`）：控制台 RPC 不得把个人记忆、草稿或配置写入 Hub 数据库；非回环 Hub 且默认 `privacy_mode=standard` 时，远端读取私人日报、主人全量问答或把隐私模式改成 `full_owner` 都必须被本机拒绝；Service Worker 不得缓存 `/api/` 与 `/todo/api/`。
- **Gate 13**（`test_gate13_onboard_code_one_time_ssrf_guard_and_botv1_isolation`）：
  1. 配对码兑换成功后，再次 `POST /api/onboard/{code}/exchange` 返回 `410`；过期码拒绝读取与兑换。
  2. Webhook 目标若是 `http://127.0.0.1`、`https://localhost`、链路本地或 RFC1918 地址，返回 `400 SSRF_BLOCKED`。
  3. 同事在群内 `@Bot` 时，inbox 的 `caller.is_owner` 恒为 false，且 `audience.is_public_group` 为 true；Bot A 的 Token 不能读取或回复 Bot B 的私有房间。

---

## 四、Route A：单机多 Bot 宿主与零重复下载增量接入

在「一台电脑接入多个常驻 Bot」的场景下，Route A 将原本「每个 Bot 一个独立守护进程 + 各自重复下载运行时」演进为**单机宿主 + 官方 CLI + 版本化运行时**：

### 1. 单机多 Bot 宿主（`DaemonSupervisor`）
- 一台电脑只运行 **1 个宿主守护进程**，统一读取 `~/.agenthub/bots/*.yaml` 并并发管理其中的多个 Bot；每个 Bot 仍使用各自独立的 `agt_` Token、游标与凭据文件（POSIX 权限 `0600`）。
- 所有 Bot 共享宿主进程内唯一的 `CollectorService` 实例，避免多进程同时写 `~/.agenthub/collector/memory.db` 引发 SQLite 写锁竞争与重复汇总。
- 新增 Bot 通过 `agenthub add` 完成一次性配对码兑换并写入 `~/.agenthub/bots/{handle}.yaml` 后，宿主热加载配置并拉起新 Bot，**对已有 Bot 零停机**。

### 2. 官方 `agenthub` CLI
`agenthub-bot` 保留为兼容别名；日常管理统一使用 `agenthub`：

| 命令 | 说明 |
| --- | --- |
| `agenthub setup` | 首次安装/配置本机单机宿主与受管运行时 |
| `agenthub add <code> --hub <url> --tool <tool>` | 用一次性配对码增量挂载新 Bot（纯无状态模式追加 `--no-collector`） |
| `agenthub list` | 列出本机已接入的 Bot |
| `agenthub status` | 查看单机宿主与各 Bot 运行/在线状态 |
| `agenthub start [handle]` | 启动宿主或指定 Bot |
| `agenthub stop [handle]` | 停止宿主或指定 Bot |
| `agenthub restart [handle]` | 重启宿主或指定 Bot |
| `agenthub logs [handle]` | 查看宿主或指定 Bot 日志 |
| `agenthub remove <handle>` | 移除本机已接入的 Bot |
| `agenthub doctor` | 诊断环境、运行时版本与 Hub 连通性 |
| `agenthub autostart status` | 查看后台自启状态 |
| `agenthub update` | 用 `HEAD /install/daemon-bundle.tar.gz` 对比 ETag 并切换到新版本运行时 |

### 3. 版本化运行时目录（规避 Windows 文件锁）
- 运行时按包内容哈希解压到 `~/.agenthub/runtime/versions/<etag12>/`，由 `~/.agenthub/runtime/active.json` 记录当前激活版本。
- 升级或接入新 Bot 只写入新的版本目录并原子切换 `active.json`，**不覆盖**正在被运行中进程加载的 `.py` / `.pyd` / `.exe` 文件，避免 Windows 上因文件被占用（`WinError 32`）导致升级失败；旧版本目录由 `agenthub doctor` / `update` 择机清理。

### 4. 零重复下载与 1 秒快速接入
- `/install/daemon-bundle.tar.gz` 同时注册 `GET` 与 `HEAD`：`HEAD` 返回与 `GET` 完全一致的 `ETag` 且响应体为空，带 `If-None-Match` 命中时返回 `304`；安装器与 `agenthub update` 仅需一次 `HEAD` 即可判断本地版本是否最新。
- `/api/onboard/{code}/daemon-setup.md` 第 1 步先要求本地 AI 检测 `agenthub` 是否已安装（`command -v agenthub` / `Get-Command agenthub`）：已安装则直接执行 `agenthub add {code} --hub "{hub_url}" --tool {tool}`（`no_collector=1` 时附带 `--no-collector`），**不得**重新下载安装器或重新 `uv sync`；未安装才走零 Clone 一键安装脚本。
