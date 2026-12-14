# AgentHub 对外披露策略评审回执与落地对齐清单

> 状态：评审对齐完成，待按 P0 → P1 → P2 落地实施
> 关联文档：[SHARE_POLICY_DESIGN.md](./SHARE_POLICY_DESIGN.md)（原设计稿） · [SHARE_POLICY_REVIEW.md](./SHARE_POLICY_REVIEW.md)（融合方案评审）
> 核对代码基线：`main` (`5589e82`) / `origin/feature/dev-spec-phase1-3` (`f57eafe`) / `origin/collection-tool` (`eab32ab`)，核对日期：2026-12-11

---

## 一、 共识拍板：完全赞同的收敛方向

[SHARE_POLICY_REVIEW.md](./SHARE_POLICY_REVIEW.md) 对原设计稿提出的「**物理公开沙盒 + 本机定时/按需记忆策展**」融合方案，在安全性、延迟和可维护性上均优于原方案的「Prompt 裁剪 + 在线小模型复审」，确认按以下三条收敛共识推进：

1. **源头物理隔离替代 Prompt 级裁剪**：`colleague` 常规咨询强制锁死子进程 `cwd = ~/.agenthub/public_sandbox/`（或配置指定目录），彻底解决 CLI 通过 `Read` / `Grep` / `git log` 等只读工具直接读取真实主工作区的问题。
2. **取消在线审核器与敏感草稿上 Hub**：砍掉在线 `gpt-4o-mini` 分类/改写及 `sensitivity: "held"` 存 Hub 的方案，避免全员广播泄密、0.5–2s 额外延迟、额外 API Key 配置以及主观口径被改写失真。
3. **P0 非模型出口止血与存量漏洞先行**：保留并优先落地原设计稿的 6 个出站通道收口、`redact_hard` + `alias_map` 硬规则、「个人助手」身份口径，以及 §10 安全漏洞 + `custom_cmd` fail-closed 修复。

---

## 二、 最新代码现状核对（`origin/collection-tool` @ `eab32ab`）

核对远端最新 `origin/collection-tool` 分支源码，该分支目前主要完成了**多源本地工作记忆采集器**（`daemon/collector/`）与 `owner`/`colleague` 数据分层雏形；**评审中拍板的 P0 安全止血与 P1 物理沙盒均尚未写进代码**：

| 目标项 | `origin/collection-tool` (`eab32ab`) 现状 | 对应源码位置 |
| :--- | :--- | :--- |
| **同事档 CLI 权限隔离** | `zcode` 仍仅配置 `zcode -p`（缺只读模式约束）；`mimocode` 在 `CLI_READONLY_PRESETS` 中缺失；未命中预设或自定义命令仍静默回退到全权限 `owner_cmd` | `daemon/agent_daemon.py:53-62, 139-141` |
| **Hub 鉴权与广播范围** | `GET /api/audit-logs` 仍未校验登录态与 `owner_id`；`task.upsert` 与 `agent.progress` 仍通过 `hub.broadcast_to_users` 全员无过滤广播 | `server/app.py:871, 897, 900-904, 1029, 1072` |
| **非模型异常与待办噪音** | 异常捕获仍直接向群内发送 `[Agent 异常] {exc}`；每次 `colleague` 回复后仍无条件发送 `task.upsert` 并附带 `summary: final_reply[:400]` | `daemon/agent_daemon.py:1434-1450, 1458-1465` |
| **硬规则与物理沙盒** | 尚无 `public_sandbox/`、`redact_hard`、`alias_map`、`[NEEDS_OWNER]` 逻辑；`colleague` 仍运行于宿主真实 `cwd` | `daemon/agent_daemon.py`（未引入） |
| **Collector 默认可见性** | 初始分类默认标为 `public`（黑名单排除）；且 `colleague` 提问会直接检索 L0 原始 `events` 表 | `daemon/collector/privacy.py:200-214`<br>`daemon/collector/summarizer.py:282-296` |
| **个人硬编码过滤词** | 源码中写死了个人项目私有关键词（`mini4k`、`portfolio-monitor`、`nas-holdings`） | `daemon/collector/privacy.py:100, 105-106` |

> **上线前硬前提**：在 P0 安全止血未合入前，不建议将挂载了真实工作区或本地记忆库的 Daemon 接入团队群开放 `colleague` 自动响应。

---

## 三、 建议在 P1 阶段补充对齐的 4 项设计

[SHARE_POLICY_REVIEW.md](./SHARE_POLICY_REVIEW.md) 主要解决了“如何防说漏”，结合 `collection-tool` 的实现现状与团队内不同角色的工作习惯，建议在进入 P1 开发前补充对齐以下 4 点：

### 1. 反转 Collector 默认边界：从“默认公开”改为“默认私密 → 白名单策展入沙盒”

- **现状问题**：目前 `classify_initial_visibility()`（`daemon/collector/privacy.py:200-214`）只要未命中拒绝路径和私有关键词，默认返回 `public`；离线兜底和 `build_context_bundle()`（`daemon/collector/summarizer.py:234-296`）也会把 `public` 事件及 L0 原始 `events` 直接暴露给 `colleague` 检索。
- **对齐要求**：
  - 原始采集数据（L0 `events`）与个人工作账本（L1）**默认全部为 `private` 且仅留本地**，`colleague` 模式禁止直查未脱敏的 L0 `events` 表；
  - 只有通过本地策展流水线脱敏提炼、或由本人显式确认写入 `~/.agenthub/public_sandbox/` 的 Markdown 摘要，才构成 `colleague` 的可读公开知识面。

### 2. 清理源码硬编码的个人私有关键词，抽离为本机配置模板

- **现状问题**：`daemon/collector/privacy.py:100, 105-106` 将个人关注项目关键词直接写死在公共仓库源码中。
- **对齐要求**：
  - 将个人隐私关键词、排除路径与 `alias_map` 从仓库源码移至本机配置（如 `~/.agenthub/privacy.yaml` 或 `public_sandbox/policy.md`），仓库仅保留通用凭证正则与配置示例模板；
  - 避免团队成员把各自的“不愿公开事项清单”反过来写进共享 Git 仓库。

### 3. P1 记忆策展做「统一骨架 + 可插拔个人管道」，兼容非代码工作流

团队成员并非全部时间都在本地写代码（例如业务沟通、Jira 推进、站会协调、发布验证、日程/文档协作等），如果 P1 仅绑定“本机扫描 Git + AI 编码会话”，容易出现**非研发成员缺工作量、已有成熟汇报流程的成员被迫重跑两套总结**的问题。建议 P1 策展层提供统一输出契约（写入 `public_sandbox/` 的标准 Markdown 目录结构），同时允许三种灵活接入方式：

1. **默认开箱模式**：使用内置 Collector + 三分法 `policy.md` 出厂模板，零配置跑通“事实 / 边界 / 脱敏进展”生成。
2. **外部 L1 产物直接接入（兼容现有个人自动化）**：支持将个人既有的定时汇报（如 ZCode / 脚本每日产出的脱敏「口述摘要 / 本日焦点 / 对外进展」）通过配置目录或钩子直接同步到 `public_sandbox/`，避免重复总结或口径冲突。
3. **可扩展数据源与个人 Prompt 模板**：允许个人在配置中开关或追加非代码数据源（日历纪要、Jira 变更、发布标签状态、人工 Quick Note），并微调提炼规则与侧重点。

### 4. 为非 CLI 重度成员保留轻量化手动维护入口

- Review 中 P1 假设每日通过本机 CLI 自动维护 `public_sandbox/`；对于不常使用终端 CLI 的同事（如 PM、运营、策划），建议保留极简替代路径：
  - 在现有的采集器桌面 GUI（`daemon/collector/gui.py`）或 Web 管理端提供“手动编辑/粘贴公开摘要到沙盒”的能力；
  - 即使不开任何自动采集与 CLI 定时任务，同事也能把周报/项目 FAQ 直接放进沙盒，低门槛获得“工作助手”能力。

---

## 四、 建议实施与合入顺序

1. **Step 1 — P0 安全止血（独立优先合入 `main`）**
   - `daemon/agent_daemon.py`：`CLI_READONLY_PRESETS` 补齐 `zcode`/`mimocode` 只读参数，并将 `select_cli_command` 改为 fail-closed 白名单；异常消息与 `stderr` 进度去敏；接入 `redact_hard` + `alias_map` 与「工作助手」口径。
   - `server/app.py`：`GET /api/audit-logs` 补齐鉴权与 `owner_id` 校验；`task.upsert` / `agent.progress` 收窄为按 `owner_id` 或目标房间定向推送，停止全站广播。
2. **Step 2 — 合并功能分支并落地 P1 物理沙盒**
   - 合并 `feature/dev-spec-phase1-3`（密码鉴权与 React 前端）与 `collection-tool`（多源采集框架）时，同步完成：
     - Collector 初始可见性默认改 `private`，`colleague` 禁查 L0 `events`；
     - 清除 `privacy.py` 硬编码个人关键词，外置为个人配置；
     - 建立 `~/.agenthub/public_sandbox/`，锁死 `colleague` 默认 `cwd`，打通“默认三分法模板 + 外部 L1 摘要接入 + 手动编辑”三种沙盒写入方式。
3. **Step 3 — 落地 P2 `[NEEDS_OWNER]` 轻量化待办**
   - 仅当回复触发越界或需要本人拍板（带 `[NEEDS_OWNER]` 标记）时创建 `waiting_owner` 任务，且 `tasks` 只记录同事原问题，不再每次对话无条件建任务或上传回复片段。
