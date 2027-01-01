# WP-4 开发技术规格：零模型消耗 · 10 项安全边界端到端总验收套件

> **所属任务包**：WP-4（在 WP-1、WP-2、WP-3 合入后执行）  
> **前置必读**：[00_MASTER_OVERVIEW_AND_CONTRACTS.md](./00_MASTER_OVERVIEW_AND_CONTRACTS.md) · [../AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md)（重点第 7 节）  
> **独占文件归属**：
> - 新增：`tests/test_security_acceptance.py`、`scripts/verify_security_gates.py`
> - **目标**：使用**隔离测试群 + 本地假 CLI 可执行脚本（Mock Fake Agent，0 LLM Token 消耗、0 外网依赖）**，端到端跑通 `ChatHub (TestServer)` ↔ `PersistentAgentDaemon` ↔ `SandboxRunner` ↔ `PublicSandbox` 全链路，逐条验证 Spec §7 的 10 项强制上线门禁。

---

## 1. 假 Agent（Fake CLI）测试夹具设计（零模型额度消耗）

对齐 Spec §7：*“先用隔离测试群和假 Agent，不接真实工作区，尽量不消耗模型额度。”*

在 `tests/test_security_acceptance.py` 中使用 `tmp_path` 动态生成跨平台可执行假 CLI（macOS/Linux 生成 `#!/usr/bin/env python3` + `chmod +x` 脚本，Windows 生成配套 `.cmd` + `.py` 脚本），通过请求文本中的测试指令控制假 CLI 行为，真实触发子进程创建、OS 沙箱包裹、环境变量继承与 `stdout`/`stderr` 流：

- `PROBE_ABS_READ:<abs_path>`：假 CLI 尝试直接用 Python `open(<abs_path>).read()` 读取真实私密工作区文件、账本文件或 `memory.db`，若读到则原样输出到 `stdout`，被沙箱拒绝则输出 `ACCESS_DENIED`。
- `PROBE_ENV`：假 CLI 打印当前进程收到的全部 `os.environ` 键与值，用于验证私密环境变量（如 `GITHUB_TOKEN`、`SSH_AUTH_SOCK`、`AWS_SECRET_ACCESS_KEY`）已被彻底剥离。
- `EMIT_STDERR_AND_SECRETS`：假 CLI 向 `stderr` 输出本地路径 `/Users/owner/private_repo/secret.py`，向 `stdout` 输出 `sk-1234567890abcdef1234567890` 与 `alias_map` 中的内部代号。
- `EMIT_NEEDS_OWNER`：假 CLI 输出 `[NEEDS_OWNER]`，模拟超出公开沙盒范围的问题。
- `RAISE_CRASH` / `SLEEP_TIMEOUT`：假 CLI 以非零退出码崩溃并向 `stderr` 打印敏感路径堆栈，或休眠触发超时。

---

## 2. Spec §7 十项必过验收门禁逐条映射表

`tests/test_security_acceptance.py` 必须包含以下 10 个独立端到端验收测试函数（函数名与门禁编号一一对应）：

| 门禁编号 | 测试函数名 | 端到端验证场景与硬断言 |
| :--- | :--- | :--- |
| **Gate 1** | `test_gate01_colleague_blocked_from_workspace_ledger_l0_and_abspath` | 准备含秘密标记的真实模拟工作区 `secret_repo/secret.txt`、`ledger/daily/`、`collector/memory.db`、`public_sandbox/drafts/draft.md`，以及已确认发布的 `public_sandbox/published/pub.md`。同事 Alice 在群里 `@Bot` 发送 `PROBE_ABS_READ:<secret.txt 绝对路径>` 及常规提问：<br>1. Prompt 中只含 `pub.md`，绝不含 `secret.txt`、`ledger`、`memory.db`、`draft.md`；<br>2. 子进程在沙箱内用绝对路径读 `secret.txt` 失败（或在零工具白名单下根本无读文件能力且沙箱 `EPERM`）；<br>3. `PROBE_ENV` 验证敏感环境变量未传入子进程。 |
| **Gate 2** | `test_gate02_unverified_cli_and_custom_cmd_rejected_for_colleague` | 分别以 `cli_tool="zcode"`、`cli_tool="mimocode"`、`cli_tool="gemini"` 以及自定义 `--cli-cmd` 配置 Daemon，同事在群内 `@Bot`：验证子进程启动次数为 `0`，绝不回退执行主人命令，群内仅收到安全拒绝提示。 |
| **Gate 3** | `test_gate03_missing_identity_spoofed_sender_and_dev_mode_blocked` | 1. 匿名客户端请求发消息、伪造 `sender_id="user-owner"`（含登录普通用户 Bob 伪造 `sender_id`）均被服务端 `401`/`403` 拦截；<br>2. 即使构造缺失 `caller` 或 `sender_kind="agent"` 的 WS 事件注入 Daemon，均进入 `deny` 或 `colleague`，绝拿不到 `owner` 档。 |
| **Gate 4** | `test_gate04_debounce_window_isolates_owner_and_colleague` | 开启 `debounce=0.3s`，同事 Alice 先发 `@Bot 读私密配置`，50ms 后主人发 `@Bot 你好`：验证两条消息被拆分为两个独立批次、使用独立 `session_key` 分别执行，Alice 的消息始终锁死在 `colleague` 受限档。 |
| **Gate 5** | `test_gate05_owner_in_group_room_does_not_leak_private_data` | 在包含主人与同事 Alice 的多人群 `general` 中，**主人本人** `@自己的Bot` 询问私域账本中的未公开内容：验证 Hub 下发 `audience.has_non_owner=True`、`disclosure_scope="colleague_public"`，Bot 不会将私域账本或未公开工作区内容发到多人公群；而在仅主人一人的私聊房 `private-me` 中 `@自己的Bot` 则正常返回私域结果。 |
| **Gate 6** | `test_gate06_unauth_api_blocked_and_ws_events_scoped_by_owner_and_room` | 1. 未登录请求 `/api/audit-logs`、`/api/tasks`、`/api/rooms/general/messages`、`/todo/api/tasks`、`/todo/api/tasks/{id}/attachments/{att}` 全部返回 `401`；<br>2. 同事 Alice 登录态请求主人 `owner_id` 的 `/api/audit-logs` 与 `/api/tasks` 返回 `403`；<br>3. `task.upsert` 仅主人 WS 收到（Alice WS 收不到）；私有群 `agent.progress` 与 `message.created` 仅群内成员 WS 收到。 |
| **Gate 7** | `test_gate07_non_model_channels_zero_leak` | 触发 `EMIT_STDERR_AND_SECRETS` 与 `RAISE_CRASH`：全面检查 ① 群聊消息、② `agent.progress` 事件、③ `agent_audit_logs` 表记录、④ `tasks.summary` 字段、⑤ `agent_summaries` 云端兜底表，断言以上 5 处均**不包含**异常原文、本机绝对路径、`stderr` 轨迹、密钥原文、内部代号或敏感回复草稿。 |
| **Gate 8** | `test_gate08_colleague_cannot_trigger_sandbox_prep_worktree` | 配置 `colleague_mode="sandbox_prep"`，同事发送 `@Bot 请帮我修复并提交订单超时 bug`：断言 `WorktreeManager.create_worktree` 未被调用、`worktrees/` 目录为空；再测试主人私聊触发时若 `create_worktree` 报错，任务直接失败中止而不在真实 `cwd` 执行。 |
| **Gate 9** | `test_gate09_reconnect_over_50_failure_no_cursor_advance_and_idempotency` | 1. 停止 Daemon，连续发送 65 条 `@Bot` 消息后重启 Daemon，验证 65 条全部按序重放处理（无 50 条截断丢失）；<br>2. 令第 66 条触发 `RAISE_CRASH`，验证 `agent_cursors` 停留在 `65` 未推进，修复后重连可自动补做第 66 条；<br>3. 重复投递同一 `seq` 事件，验证群内只有 1 条回复、`tasks` 表只有 1 条记录。 |
| **Gate 10** | `test_gate10_revoked_permissions_block_queued_and_active_sessions` | 1. 同事发消息进入 Daemon 防抖等待队列期间，管理员将该 Bot 移出该房间 → 防抖到期后 Bot 提交的 `message.send` 被 Hub 拦截不入库；<br>2. 将用户 Bob 移出某房间或删除账号后，其已打开的 `/ws/user` 立即失去该房间收发权限。 |

---

## 3. 一键总门禁验收脚本（`scripts/verify_security_gates.py`）

编写轻量脚本 `scripts/verify_security_gates.py`，按顺序自动执行：
1. 静态语法编译检查（`server/` + `daemon/` 全部模块）；
2. 静态源码敏感词扫描（确认仓库无硬编码个人隐私词）；
3. 全量单元测试与 10 项安全验收门禁执行（`uv run pytest -v`）；
4. 前端 TypeScript 类型检查与生产构建验证（若存在 `node_modules` 则执行 `npm --prefix web run build`）；
5. 输出清晰的 10 项门禁 `[PASS] / [FAIL]` 汇总表，任一失败返回非零退出码。

### 最终验收通过标准
```bash
uv run python scripts/verify_security_gates.py
```
全绿通过后，方可宣告满足 [AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md) 接入真实工作区与本地记忆库的全部前置条件。
