# AgentHub 安全边界加固 — Worker Agent 开发总纲与跨模块冻结契约

> **文档定位**：面向多 Worker Agent（Claude Code / Codex / Antigravity `agy` / OMP / Orca Worker）并行/分阶段开发的权威工程总纲。  
> **上游依据**：[../AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md)（最高优先级裁决依据）、[../SHARE_POLICY_ALIGNMENT.md](../SHARE_POLICY_ALIGNMENT.md)、[../SHARE_POLICY_REVIEW.md](../SHARE_POLICY_REVIEW.md)。  
> **代码基线**：`main @ 2dbe12f`  
> **核心目标**：在团队成员将挂载真实工作区与本地记忆库的 Daemon 接入群聊开放自动响应前，一次性补齐全部**执行边界、披露边界、服务端鉴权过滤、公开沙盒确认闸门与投递可靠性**。

---

## 1. 当前项目完成度与待开发差距全景

### 1.1 已合入 `main @ 2dbe12f` 的基线模块（无需重做）
- **Phase 1~3 基础底座**（`server/app.py`, `server/db.py`, `daemon/agent_daemon.py`, `daemon/work_ledger.py`, `daemon/worktree_manager.py`）：群聊 WebSocket 路由、密码登录与管理员用户管理、Vite + React 前端（`web/src/`）、基础密钥正则脱敏、任务审阅面板、审计表与 Worktree 管理器。
- **本地多源工作记忆收集器**（`daemon/collector/`）：10 款本地编码 Agent + Git + QuickNote + FileWatch + MCP 增量采集、SQLite FTS5 `memory.db`、日报/周报/项目卡蒸馏与 Tkinter GUI。
- **Team Todo 协作看板**（`server/team_todo.py`, `server/todo_cli.py`, `team-todo/`）：`/todo/` 与 `/board` 看板、原子抢单、租约续期、图片与通用文件附件。

### 1.2 `SHARE_POLICY_ALIGNMENT.md` 与 `AGENTHUB_SECURITY_DEV_SPEC.md` 对齐结论

`AGENTHUB_SECURITY_DEV_SPEC.md` 继承了 `SHARE_POLICY_ALIGNMENT.md` 的总体架构方向（**源头物理隔离优于在线审核、敏感草稿绝不上 Hub、不做逐条人工审批**），同时针对真实安全攻防面做出了 **7 项关键收紧与升级**（冲突处一律以 `AGENTHUB_SECURITY_DEV_SPEC.md` 为准）：

| 编号 | 领域 | 原 `SHARE_POLICY_ALIGNMENT.md` 方案 | 最终 `AGENTHUB_SECURITY_DEV_SPEC.md` 裁决要求 | `main @ 2dbe12f` 现状缺口 |
| :--- | :--- | :--- | :--- | :--- |
| **G1** | **权限维度** | 单一 `owner` vs `colleague`（仅看发送者） | **拆分为「执行权限」+「披露权限」双轴**：本人在多人群 `@自己的Bot` ≠ 私聊，严禁把私域记忆发给全群；其他 Bot 来 `@` 默认按 `colleague` 处理 | `agent_daemon.py` 仅单维 `permission_tier`，主人在多人群提问会向全群吐出私域记忆 |
| **G2** | **身份与防抖** | 仅指出 `dev` 模式 `sender_id` 可伪造 | **Fail-Closed 三铁律**：① `resolve_permission_tier` 判不出身份必须拒绝（现返回 `owner`）；② 禁用免绑会话 `dev` 冒充；③ 防抖合并禁止跨发送者/跨授权域混批提权 | `:122` 默认返回 `owner`；`:1374` 用 `batch[-1]` 最后一条的 `caller` 决定整批档位 |
| **G3** | **受限隔离深度** | 仅将 `colleague` 子进程 `cwd` 切到 `public_sandbox/`，且允许同事触发 `sandbox_prep` Worktree | **四维真隔离 + 禁同事 Worktree**：换 `cwd` 挡不住绝对路径读取；必须同时限制**可读文件范围、环境变量、MCP/连接器、网络访问**，做不到则禁对同事开放；**禁止同事触发 `sandbox_prep`**，主人触发失败严禁回退真实 `cwd` | 同事可读真实 `self.cwd` 及任意绝对路径；`zcode`/`mimocode`/`gemini`/`custom_cmd` 回退全权限；同事可触发全权限 Worktree |
| **G4** | **服务端鉴权过滤** | 仅补 `GET /api/audit-logs` 鉴权与 `task.upsert`/`agent.progress` 定向推送 | **全接口 + 实时流 + Team Todo 鉴权过滤 + 撤销重验**：覆盖 `audit-logs`、`tasks`、`bootstrap`、聊天历史、房间成员、`/todo/api/*` 认领与附件；权限撤销后排队任务与长连接在执行/提交前必须二次校验 | 多个 GET/管理接口无鉴权；`user_sockets` 无身份全站广播；`team_todo.py` 默认无会话绑定可任意冒充 `actor` |
| **G5** | **非模型出口** | 收口异常、`stderr` 进度、审计与待办噪音，`redact_hard` + `alias_map` | 同左，并强制**离线云端兜底默认关闭**，开启时同步源只能是**本人已确认的公开沙盒**（禁传工作账本/采集库原文）；对外统称**「工作助手」** | 6 条出站路径仍有原文泄露；`privacy.py` 硬编码个人项目词；人设仍称「个人数字替身」 |
| **G6** | **采集与公开沙盒** | Collector 默认改 `private`，本机 CLI 定时提炼进 `public_sandbox/` | **新增人工确认闸门**：L0/L1 默认 `private`，同事禁查 L0；**自动策展只能进 `drafts/` 草稿**，必须经**本人确认**后才可进入同事可读区 `published/`；支持非命令行成员手动维护 | `classify_initial_visibility` 默认 `public`；同事问答直查 L0 `events` 与 `ledger/daily/*.md`；无 `public_sandbox` |
| **G7** | **可靠投递** | 未涉及 | **上线硬门槛**：① 处理失败/超时严禁在 `finally` 推进游标；② 重连补消息突破 `limit=50` 静默截断；③ 重复投递幂等不重复回复、不重复建待办 | `:1473` 在 `finally` 无条件推进游标并 `ack`；`server/app.py:390` 硬编码 `limit=50`；无幂等键 |

---

## 2. 全局工程红线（所有 Worker Agent 必守）

1. **环境与包管理**：严格使用 `uv`（`uv sync` / `uv run pytest` / `uv run python -m ...`），Python 3.10+。若修改 `web/src/*`，必须执行 `cd web && npm run build` 同步编译产物到 `web/dist/`。
2. **零轮询架构**：严禁新增 `setInterval` 轮询聊天消息；所有聊天、状态、任务与审计推送走 WebSocket（Team Todo 保持现有 SSE）。
3. **跨平台兼容**：同时兼容 macOS、Linux、Windows（路径使用 `pathlib.Path`，注意 Windows 下子进程与路径大小写规范化）。
4. **明确不做清单（Spec §8 硬禁令）**：
   - ❌ **严禁**引入在线 `gpt-4o-mini` 等审核小模型做回复分类或自动改写。
   - ❌ **严禁**实现 `sensitivity: "held"` 将敏感回复草稿上传到 Hub 数据库。
   - ❌ **严禁**合并外部「围桌」项目代码。
   - ❌ **严禁**在本轮顺手添加 HUD 采集增强、讨论主持等非安全边界功能。
5. **个人隐私零入库**：共享仓库源码与测试中**严禁出现任何真实个人项目名、私有路径或业务代号**；一律使用本机 `~/.agenthub/privacy.yaml` 加载，仓库内只放通用脱敏模板 `privacy.example.yaml`。

---

## 3. 跨模块冻结接口与数据契约（Frozen Contracts）

为支持多个 Worker Agent 在独立 Worktree 并行开发且零冲突合入，以下跨模块契约**冻结不可擅改字段名**。

### 3.1 双轴权限枚举定义（Hub ↔ Daemon 共用语义）

- **执行权限档位 `ExecutionTier`**：
  - `"owner"`：已验证 `caller.is_owner is True` 且 `caller.sender_kind == "human"` 且 `caller.sender_id == agent.owner_id != ""`。
  - `"colleague"`：已验证有效 `caller.sender_id`，且非主人本人（含人类同事，以及**任何 `sender_kind == "agent"` 的其他 Bot**）。
  - `"deny"`：`caller` 缺失、`sender_id` 为空、`owner_id` 为空、签名/会话无效或无法判定身份时，**一律返回 `"deny"` 拒绝执行**。
- **披露受众范围 `DisclosureScope`**：
  - `"owner_private"`：**当且仅当** `ExecutionTier == "owner"` **且** `audience.has_non_owner is False`（即房间内除主人本人及其名下 Bot 外，无任何其他人类或他人名下 Bot）。
  - `"colleague_public"`：房间内存在任何非主人成员（`audience.has_non_owner is True`），或 `audience` 字段缺失时的**强制安全默认值**。
  > **核心矩阵**：
  > - `(owner, owner_private)`：主人私聊群 → 允许主人执行档 + 允许访问私域工作区/记忆。
  > - `(owner, colleague_public)`：**主人在多人群 `@自己的Bot`** → 允许主人明确指令，但**输出受众为全群**，禁止注入私域 L0/L1 账本，禁止将真实工作区私密内容直接发往公群（若涉及私域内容，仅在群内回安全提示或仅读取 `public_sandbox/published/`）。
  > - `(colleague, colleague_public)`：同事或其他 Bot 触发 → 强制四维受限沙箱执行 + 仅可读 `public_sandbox/published/` + 6 路出口硬过滤。
  > - `(deny, *)`：直接中止，不拉起任何 CLI/LLM，不推进游标（若因鉴权异常记录本地错误日志）。

### 3.2 WebSocket 协议契约（`server/app.py` ↔ `daemon/agent_daemon.py`）

#### (1) Hub 下推 `message.created`（`push_event_to_agent`）
```json
{
  "type": "message.created",
  "room": { "id": "general", "name": "综合协作群", "member_ids": ["user-owner", "user-alice", "agent-x"] },
  "message": { "id": 105, "seq": 42, "room_id": "general", "sender_id": "user-owner", "sender_kind": "human", "content": "..." },
  "context": [ ... ],
  "is_replay": false,
  "caller": {
    "sender_id": "user-owner",
    "sender_name": "我 (群主)",
    "sender_kind": "human",
    "is_owner": true,
    "owner_id": "user-owner",
    "owner_name": "我 (群主)"
  },
  "audience": {
    "room_id": "general",
    "human_member_ids": ["user-owner", "user-alice"],
    "has_non_owner": true,
    "disclosure_scope": "colleague_public"
  }
}
```
- **服务端硬规则**：
  - 若 `message["sender_kind"] == "agent"`，`caller["is_owner"]` **强制为 `false`**（防止其他 Bot 转述提权）。
  - `has_non_owner`：遍历房间当前全部成员（`room_members` JOIN `participants`），只要存在 `human` 且 `id != agent.owner_id`，**或**存在 `agent` 且 `owner_id != agent.owner_id`，则 `has_non_owner = true`，`disclosure_scope = "colleague_public"`；否则为 `false` / `"owner_private"`。

#### (2) Daemon 上行 `message.send`（新增幂等键 `idempotency_key`）
```json
{
  "type": "message.send",
  "room_id": "general",
  "content": "...",
  "reply_to": 105,
  "idempotency_key": "reply:agent-x:general:42"
}
```
- 智能回执（Smart Ack）使用 `"ack:agent-x:general:42"`；最终回复使用 `"reply:agent-x:general:42"`（批处理取批次 `max_seq`）。
- Hub 收到相同 `idempotency_key` 时幂等返回已存在消息并更新游标，**绝不重复插入或重复广播**。

#### (3) Daemon 上行 `task.upsert`（仅限 `[NEEDS_OWNER]` 越界待办）
```json
{
  "type": "task.upsert",
  "task_id": "T-agent-x-general-42",
  "room_id": "general",
  "source_message_id": 105,
  "title": "同事提问待确认：关于 Q3 接口排期...",
  "requester_id": "user-alice",
  "status": "waiting_owner",
  "summary": "[来自 Alice 的原问题] 请问 Q3 网关重构定在哪天上线？",
  "artifact_ref": ""
}
```
- **硬约束**：`summary` **只允许放经 `redact_hard` 脱敏后的同事原问题**，严禁携带模型生成的敏感回复草稿！Hub 按相同 `task_id` 幂等 `upsert`，且**仅向 `task.owner_id` 对应的已认证用户 WebSocket 推送**。

### 3.3 本机私密配置文件契约（`~/.agenthub/privacy.yaml`）

仓库根目录提供示例 `privacy.example.yaml`（不含任何真实个人词），运行时默认读取 `~/.agenthub/privacy.yaml`（可通过 `agent.yaml` 的 `share_policy.privacy_file` 或 `collector.yaml` 的 `privacy.privacy_file` 覆盖）：

```yaml
# ~/.agenthub/privacy.yaml（仅留本机，严禁提交 Git）
private_keywords:
  - "薪资"
  - "绩效"
  - "工资"
  - "面试"
  - "简历"
  - "离职"
  - "持仓"
  - "理财"

denied_path_patterns:
  - ".env*"
  - "*secret*"
  - "*token*"
  - "*.pem"
  - "*.key"
  - "*id_rsa*"
  - "*.ssh*"
  - "*auth.json*"
  - "*credentials*"

hard_block_patterns:
  - "薪资"
  - "绩效"
  - "离职"

hard_block_paths:
  - "~/.ssh"
  - "~/.agenthub/ledger"
  - "~/.agenthub/collector"

alias_map:
  # "内部项目代号": "某内部研发项目"
```

### 3.4 公开沙盒目录与函数契约（`~/.agenthub/public_sandbox/`）

```text
~/.agenthub/public_sandbox/
├── policy.md              # 三分法（事实层/判断层/私域层）策展规则模板，主人可编辑
├── drafts/                # 自动策展或外部导入的待审草稿（同事与受限 CLI 严禁读取！）
│   └── 2026-12-28.md
├── published/             # 经主人显式确认发布的公开文件（同事档唯一可读目录！）
│   ├── overview.md        # 手动维护或确认后的项目状态与 FAQ
│   └── 2026-12-28.md
└── manifest.json          # 记录已发布文件的 sha256、confirmed_at、confirmed_by、source
```

`daemon/work_ledger.py` 跨模块调用签名保持向后兼容并扩展：
```python
def load_recent_ledger_context(
    ledger_dir: Optional[str] = None,
    lookback_days: int = 2,
    max_chars: int = 4000,
    scope: str = "owner_private",  # 兼容 "owner" -> "owner_private", "colleague" -> "colleague_public"
    query: str = "",
    collector_dir: Optional[str] = None,
    public_sandbox_dir: Optional[str] = None,  # 默认 "~/.agenthub/public_sandbox"
) -> str:
```
- 当 `scope in ("colleague", "colleague_public")` 时：**严禁访问 `ledger_dir` 与 `collector_dir`**，仅从 `<public_sandbox_dir>/published/` 读取经 `manifest.json` 校验（或位于 `published/` 内）的 Markdown 内容！若为空则返回空字符串 `""`。

---

## 4. 任务包拆分、零冲突文件归属矩阵与执行顺序

全量工作拆分为 **4 个正交任务包（Work Packages）**，其中 **WP-1、WP-2、WP-3 文件归属完全正交，可由 3 个 Worker Agent 在各自 Git Worktree 中并行开发**，合入后由 **WP-4** 执行端到端 10 项安全门禁总验收。

```mermaid
flowchart LR
    C["00_MASTER 冻结契约"] --> WP1["WP-1: Hub 服务端鉴权\n归属过滤 & 重放幂等"]
    C --> WP2["WP-2: Daemon 双权限\n四维真隔离 & 出口收口"]
    C --> WP3["WP-3: 默认私密采集\n公开沙盒 & 确认发布"]
    WP1 --> WP4["WP-4: 零模型消耗\n10 项安全门禁总验收"]
    WP2 --> WP4
    WP3 --> WP4
```

| 任务包 | 详细规格文档 | 独占修改/新增文件范围（严禁越界改其他包文件） | 核心覆盖章节 |
| :--- | :--- | :--- | :--- |
| **WP-1** | [01_WP1_HUB_AUTH_AND_RELIABLE_DELIVERY.md](./01_WP1_HUB_AUTH_AND_RELIABLE_DELIVERY.md) | `server/db.py`<br>`server/app.py`<br>`server/team_todo.py`<br>`server/todo_cli.py`<br>`web/src/**` + `web/dist/**`<br>`tests/test_phase2.py`, `tests/test_team_todo.py`, `tests/test_security_server.py` | Spec §2, §3.1, §3.4, §3.5(云端兜底服务端), §6(重放与服务端幂等) |
| **WP-2** | [02_WP2_DAEMON_ISOLATION_AND_OUTBOUND_GATEWAY.md](./02_WP2_DAEMON_ISOLATION_AND_OUTBOUND_GATEWAY.md) | `daemon/share_policy.py` *(新)*<br>`daemon/sandbox_runner.py` *(新)*<br>`daemon/agent_daemon.py`<br>`daemon/worktree_manager.py`<br>`agent.example.yaml`, `privacy.example.yaml` *(新)*<br>`tests/test_phase1.py`, `tests/test_phase3.py`, `tests/test_security_daemon.py` | Spec §2, §3.1, §3.2, §3.3, §3.5, §5, §6(游标与客户端幂等) |
| **WP-3** | [03_WP3_DEFAULT_PRIVATE_COLLECTOR_AND_SANDBOX.md](./03_WP3_DEFAULT_PRIVATE_COLLECTOR_AND_SANDBOX.md) | `daemon/public_sandbox.py` *(新)*<br>`daemon/work_ledger.py`<br>`daemon/collector/privacy.py`<br>`daemon/collector/config.py`<br>`daemon/collector/summarizer.py`<br>`daemon/collector/daemon_loop.py`<br>`daemon/collector/gui.py`<br>`tests/test_collector.py`, `tests/test_public_sandbox.py` | Spec §3.5(去硬编码词), §3.6, §4 |
| **WP-4** | [04_WP4_SECURITY_ACCEPTANCE_SUITE.md](./04_WP4_SECURITY_ACCEPTANCE_SUITE.md) | `tests/test_security_acceptance.py` *(新)*<br>`scripts/verify_security_gates.py` *(新)* | Spec §7 全部 10 条上线前验收门禁 |

---

## 5. Worker Agent 派单启动 Prompt 模板

向任意 Coding Worker Agent 派发子任务时，直接复制以下对应模板：

```text
请严格按照以下两份规格文档完成 AgentHub 安全边界开发任务（WP-X）：
1. 总纲与冻结契约：docs/worker-specs/00_MASTER_OVERVIEW_AND_CONTRACTS.md
2. 本任务包详细规格：docs/worker-specs/0X_WPX_....md
（权威上游依据：docs/AGENTHUB_SECURITY_DEV_SPEC.md）

执行约束：
- 仅允许修改本任务包“独占文件范围”内列出的文件，严禁触碰其他任务包归属文件，严禁违背 §2 全局红线与 §8 明确不做清单。
- 使用 `uv run pytest ...` 与 `uv run python -m py_compile ...` 完成全部新增单测与存量单测回归，确保 100% 通过后再汇报交付。
```
