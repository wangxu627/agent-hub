# Review：《AgentHub 数字替身「对外披露策略」设计稿》评审与融合方案建议

整体来看，Amoe 这份设计稿（`agenthub-share-policy-design.md`）工程质量很高——尤其是对 Daemon **6 个出站通道**和 **存量权限漏洞（§10）** 的源码级盘点非常扎实。

在具体落地上，核心建议是做一次**收敛与融合**：
- **全盘采纳（约 35% 共识与互补）**：Amoe 梳理的 **P0 非模型出口止血（§2.2 / §5.1）**、**三层职责边界（§2.1 / §2.3）** 以及 **§10 的 4 个独立安全漏洞修复**，非常关键，建议直接作为 P0 落地。
- **重点调整（约 65% 路线收敛）**：在「如何防说漏 / 谁决定什么能说」的核心机制上，设计稿目前的路线（只裁账本字符串 + 出口挂 `gpt-4o-mini` 分类改写 + 把拦截原文存 Hub）在现有代码下存在 **3 个穿透性漏洞与过度设计**，建议替换为更轻、更硬核的 **「物理公开沙盒 + 本机定时/按需记忆策展」** 方案。

---

## 一、 方案核心差异对照

| 维度 | Amoe 设计稿方案（`agenthub-share-policy-design.md`） | 建议融合方案（物理公开沙盒 + 记忆维护） | 评估说明 |
| :--- | :--- | :--- | :--- |
| **源头隔离深度** | **Prompt 级裁剪（§5.1.3）**：仅给 `_load_ledger_summary` 分 tier 裁文本，CLI 仍在真实主工作区 `self.cwd` 运行 | **物理目录级隔离**：`colleague` 常规问答强制将子进程 `cwd` 锁死在 `~/.agenthub/public_sandbox/` | 设计稿漏掉了 CLI 自身的本地文件读取工具（见下文 #1） |
| **判断层处置** | **在线小模型分类 + 自动改写（§4, §6）**：每次回复后再调一次 `gpt-4o-mini` 打分并抹平主观措辞 | **事前按主人规则生成沙盒**：用三分法作默认模板，主人自主决定把哪些进展/观点写进沙盒，在线直出不改写 | 省去额外 API Key 配置、0.5~2s 在线延迟及改歪口径的风险 |
| **高敏拦截落盘** | **原文上 Hub（§5.2）**：`sensitivity: "held"` 把敏感草稿发到 Hub 塞进 `tasks` 表等本人点采纳 | **敏感原文绝不出本机**：Bot 在沙盒内根本读不到私密信息；答不出的问题只在 `tasks` 记“同事的原问题” | 现有代码下 `task.upsert` 会全员广播，存敏感草稿会直接泄密（见下文 #2） |
| **非模型旁路收口** | **盘点出 6 个出口（§2.2）**：封堵 `[Agent 异常]`、`stderr` 进度、`audit` 明文的非模型泄漏 | **完全采纳并合入 P0** | Amoe 这块抓得极准，纯沙盒也必须配合出口止血 |
| **架构职责边界** | **L1 机制在 Daemon / L2 契约在 Hub / L3 策略归个人（§2.1, §2.3）**，论证 Hub 不能跑审核 | **完全一致**（数据不出本机，Hub 只管路由和公开摘要） | 方向完全对齐 |
| **存量安全 Bug** | **§10 揪出 4 个真实权限漏洞**（`zcode`/`mimocode` 提权、`progress` 全站广播、`audit-logs` 无鉴权等） | **核对源码 100% 属实，建议补充 `custom_cmd` 兜底后一并作为 P0 修复** | 方向完全对齐 |

---

## 二、 针对设计稿的 5 点代码级 Review 意见

### 1. 【关键漏口】§5.1.3 理念完全正确，但只改 `_load_ledger_summary()` 拦不住 CLI 读盘
- **设计稿论点**：第 16 行与 §5.1.3 点出了本质——*“真正可靠的防护不是分类器，而是上下文分级：它不知道的东西，永远不会说漏。”*
- **源码现状**：§8 的接入清单只改了 `agent_daemon.py:861` 的 `_load_ledger_summary()`。但在 `agent_daemon.py:53-61, 534` 中，Claude / Codex / CodeBuddy 等在 `colleague:readonly` 档位下依然拥有 `Read, Grep, Glob, LS, Bash(git log:*), Bash(git diff:*)` 等工具权限，且子进程 `cwd` 仍是主人的真实代码仓 `self.cwd`。
- **风险**：就算不在 Prompt 里注入账本摘要，同事只要问一句“帮我读一下仓库里的 `AGENTS.md` 或最近 5 条 `git log`”，CLI 现场读盘就能把私有记忆、未公开分支和注释吐槽全捞出来。**只有把 `colleague` 默认 `cwd` 物理锁死到独立的 `public_sandbox/` 目录，§5.1.3 的“不让它知道”才真正闭环。**

### 2. 【泄密风险】§5.2 把 `held` 敏感草稿存入 Hub `tasks` 表，在当前代码下会触发全员广播
- **设计稿设计**：§5.2.1 提议高风险回复通过 `sensitivity: "held"` 发往 Hub 存入 `tasks` 表，§8 认为“Hub 仅需小改”。
- **源码现状**：查看 `server/app.py:88, 1072`，当前 Hub 处理 `task.upsert` 时执行的是 `await hub.broadcast_to_users({"type": "task.upsert", "task": task})`——**不按房间、也不按 `owner_id` 过滤，直接把完整 `task` JSON 推给所有在线用户的浏览器 WebSocket**；前端只是在 `web/src/components/InspectorPanel.tsx:60` 用 `tasks.filter(t => t.owner_id === currentSenderId)` 做了视图层隐藏。
- **风险**：如果把因高敏而拦截的草稿原文塞进 `tasks.summary`，任何同事打开浏览器 DevTools 的 WebSocket 面板都能直接看到原文。同时，正如 §11.2 所顾虑的，把敏感草稿传到公用 Hub SQLite 本身也与 §2.1「数据不出本机」的原则冲突。

### 3. 【复杂度收益比】§7 列出的 5 大限制，恰好说明可以砍掉 §6 在线 `reviewer` 小模型
- 设计稿 §7 很客观地列出了在线分类器的短板：**① 概率漏判、② 挡不住多轮提问拼图（组合推理）、③ `medium` 自动改写可能篡改技术事实或主人真实态度、④ 每条消息增加 0.5~2s 延迟与超时故障点、⑤ 要求所有人额外配置一套 `OPENAI_API_KEY`（打破了当前 BYO-CLI 免配 Key 的优势）**。
- 如果改用 **「本机定时/按需记忆整理 → 写入 `public_sandbox/` → 在线只读沙盒」**：
  - 沙盒外信息物理不存在 → **天然免疫“多轮组合推理”**；
  - 主人想释放的判断/倾向（哪怕是明确反对某个方案）提前按个人意愿写进沙盒，不想说的压根不进沙盒 → **无需出口小模型猜测改写，零口径失真**；
  - 定时整理任务直接调用本机已登录的 CLI → **无需额外申请和配置 `gpt-4o-mini` Key**；
  - 顺带把设计稿 **§11.4（owner 与 colleague 会话隔离不通）** 和 **§11.5（发言白名单）** 一并解了：定时记忆整理本身就是一条受主人规则控制、从 `owner` 私域向 `colleague` 公开沙盒单向同步的脱敏管道。

### 4. 【代码基线同步】§5.2.2 与 §8 引用的前端路径需更新
- 设计稿引用了旧版单文件前端 `web/index.html:1436`。
- 当前最新代码前端已迁移至 Vite + React（`web/index.html` 仅剩挂载壳），「待我审阅」面板与状态流转现位于 `web/src/components/InspectorPanel.tsx:339-395` 及 `web/src/App.tsx`。

### 5. 【补充漏洞】§10 第 1 条的同事档提权漏洞还需覆盖 `custom_cmd`
- 核对 `daemon/agent_daemon.py:47-48, 53-61, 138-140`：Amoe 发现 `mimocode` 和 `zcode` 漏配 `CLI_READONLY_PRESETS` 导致静默回退到 `owner_cmd` 完全属实。
- **补充一点**：在 `select_cli_command`（`:125-140`）中，任何未命中预设或使用自定义 `cmd` 的工具在 `colleague:readonly` 分支下都会 fallback 到 `owner_cmd`（全权限），同时审计日志仍记录为 `colleague:readonly`。建议改为 **fail-closed 白名单机制**（未配置只读命令模板的工具禁止在 `colleague` 模式下直接跑主工作区）。

---

## 三、 强烈建议保留的设计稿精华

Amoe 在设计稿中挖出的以下两部分价值极高，无论底层采用沙盒还是审核都必须保留：

1. **§2.2 盘点的「3 个非模型泄漏出口」硬收口**
   - **`agent_daemon.py:1417` 异常透传**：`[Agent 异常] {exc}` 会把本机路径或报错堆栈直接发到群里 → 改为群内仅回泛化错误提示，详细堆栈仅留本机日志。
   - **`agent_daemon.py:579` `stderr` 进度透传**：CLI 的 `stderr` 常含正在扫描的本地文件名，且 `server/app.py:1029` 全员广播 → `colleague` 档停止转发原始 `stderr` 文本，仅发固定阶段状态（如“正在查阅公开记录…”）。
   - **`agent_daemon.py:1431` + `server/app.py:900` 审计与广播收权**：`GET /api/audit-logs` 补齐登录态与 `owner_id == user["id"]` 校验；`task.upsert` 改为仅向 `owner_id` 对应连接定向推送，不再全站广播。
2. **§5.3 的确定性硬规则 `redact_hard`（`hard_block_patterns` + `alias_map`） + 助手身份口径**
   - 在 `_postprocess_reply()` 中做纯内存正则与 `alias_map` 内部代号替换（0 延迟、不调模型），配合将 `agent_daemon.py:234` 的「个人数字替身」统一改为「X 的工作助手」，性价比极高。

---

## 四、 建议收敛后的分期落地路线（供拍板）

把双方方案合并后，整体工程量更小、边界更硬：

1. **P0：安全漏洞与非模型出口止血（直接按 Amoe 设计稿 §5.1 硬规则 + §10 实施）**
   - 修复 `zcode`/`mimocode`/`custom_cmd` 同事档提权、`GET /api/audit-logs` 未鉴权、`task.upsert` 与 `agent.progress` 全站无过滤广播；
   - 收口异常消息与 `stderr` 进度，落地零延迟 `redact_hard`（敏感词拦截 + `alias_map` 术语替换）；
   - Prompt 口径从「数字替身」切换为「个人助手」。
2. **P1：物理公开沙盒 + 定时/手动记忆策展（升级原设计稿 P1）**
   - 建立 `~/.agenthub/public_sandbox/`，用 Amoe 总结的「事实 / 判断 / 私域三分法」作为 `public_sandbox/policy.md` 的**默认出厂模板**（使用者可随时按个人意愿修改规则或直接补充对外观点）；
   - 新增记忆维护任务（支持每日凌晨定时 / 休眠唤醒后增量运行 / 手动一键整理），复用本机已有 CLI 将私域 `work_ledger` 提炼为公开沙盒 Markdown，并同步给云端离线兜底摘要（`PUT /api/agents/{id}/summary`）；
   - `colleague` 常规咨询强制锁死 `cwd = ~/.agenthub/public_sandbox/`（代码预处理场景仍走显式白名单仓库的隔离 `git worktree`）。
3. **P2：轻量化越界转待办（简化原设计稿 P2，原文不上 Hub）**
   - 取消 `sensitivity: "held"` 上传敏感草稿的设计；
   - 沙盒内未覆盖或需本人拍板的问题，Bot 直接回复“需跟 X 确认”并附带 `[NEEDS_OWNER]` 标记，仅将**同事的原问题**写入 `tasks` 的 `waiting_owner` 提醒主人（同时改掉目前每条同事消息都无脑写 `waiting_owner` 的噪音逻辑）。
4. **砍掉原 P3（在线 `reviewer` 小模型分类与自动改写）**
   - 不引入额外模型依赖、不改写回复措辞，保持在线链路零额外延迟与零 API Key 负担。
