# AgentHub 数字替身「对外披露策略」设计稿

> 状态：讨论稿，未实施
> 基线代码：`udo-catalog-agent-hub` @ `9638104`（2026-12-10）
> 范围：Daemon 侧出站内容治理 + Hub 侧最小协议扩展
> 不涉及：Hub 鉴权加固、模型选择、成本优化（见文末「相关但独立的发现」）

---

## TL;DR（给评审人）

1. AgentHub 的数字替身会被同事 `@`，回复直接落到群聊。当前**只做了密钥正则脱敏**，对「个人判断、决策倾向、未公开信息」无任何防护。
2. 核心设计论点：**机制必须在 Daemon（唯一出口汇聚点），契约必须在 Hub（跨客户端一致），策略必须是个人的配置文件（因人而异）。三者不能合并成一个"在哪实现"的问题。**
3. 关键洞察：Daemon 有 **6 个**带内容的对外出口，其中 3 个**不经过模型**（异常字符串、审计摘要、stderr 进度）。任何基于 prompt guidance 的方案天然管不到这些路径。
4. 分级处置（低=直接发 / 中=改写后发 / 高=压住待确认），不做"每条都人工审批"——那会杀死异步协作价值。
5. 真正可靠的防护不是分类器，而是**上下文分级**：它不知道的东西，永远不会说漏。

---

## 1. 问题陈述

### 1.1 场景

成员 A 把自己的编码 Agent 注册为群内 Bot。同事 B `@A的Bot` 提问。Bot 基于 A 本机的代码、工作账本、会话历史生成回复，直接发到群聊。

### 1.2 风险来源

Bot 的上下文里同时存在：

| 类别 | 例子 |
|---|---|
| 可对外事实 | 改了哪个模块、commit 内容、进度、接口设计 |
| 内部判断 | 「我觉得这个方案扩展性有问题」「我倾向选 B」 |
| 人际评价 | 「A 同事这块能力不行」「老板其实不认同这个方向」 |
| 未定决策 | 「这个需求我还没决定接」「我在考虑离职」 |
| 私域凭证 | 密钥、`.env`、私钥 |

当前的 `redact_sensitive_text()`（`daemon/agent_daemon.py:91`）只匹配 `sk-` / `ghp_` / `agt_` / `AIza` / `Bearer` / `PRIVATE KEY` 六类正则，**对前三类完全无感**。

### 1.3 目标与非目标

**目标**

- Bot 在群聊中「有保留地代表本人」：可以代表，但不是全权代理。
- 同事获得协作价值，同时本人保留对判断层信息的决策权。
- 行为可预期、可审计、因人可配。

**非目标**

- ❌ 让 Bot 为了本人利益欺骗同事（模型对齐层会拒绝，且不应追求）。
- ❌ 做到 100% 零泄露保证（分类器是概率，见 §7）。
- ❌ 每条回复人工审批（破坏异步协作）。
- ❌ 在本设计内解决 Hub 鉴权漏洞（另行处理）。

---

## 2. 关键判断：为什么不是「在哪实现」的二选一

讨论中出现的两个候选：

- **方案 A：在群聊架构（Hub）里实现**
- **方案 B：给一份 guidance，各自接入时自行实现**

结论：**两者都不成立。** 准确划分是三层的。

### 2.1 为什么 Hub 不能承载策略逻辑

**（1）信任边界自相矛盾**

本项目立身之本是「数据不出本机」（`docs/TEAM_DIGITAL_TWIN_ARCHITECTURE.md` §1）。Hub 通常跑在「别人」的机器上。

若分类逻辑在 Hub，判断「这句话是否泄露我的真实判断」就必须把本机私域上下文上传到 Hub —— **为了防泄露先把数据交出去**。

**（2）Hub 缺少判断依据**

判断「是否在泄露我主人的真实想法」，需要知道「主人在自己的会话里私下说过什么」。这个信息只存在于本机 Daemon。Hub 只持有群聊消息，结构上无法完成判断。

Hub 即便想实现，也做不到。

### 2.2 为什么 guidance-only 不成立

不是理念问题，是**可数的路径问题**。Daemon 的带内容出口：

| # | 出口 | 代码位置 | 经过模型？ | 是否可能泄露 |
|---|---|---|---|---|
| 1 | 最终回复 `message.send` | `agent_daemon.py:1379` | ✅ | 是（主通道） |
| 2 | `task.upsert` 的 `summary`（回复前 400 字） | `:1393` | ✅ | 是（原样入 Hub 库） |
| 3 | 异常消息 `[Agent 异常] {exc}` | `:1413` | ❌ | **是，且模型未参与** |
| 4 | `agent.audit` 的 prompt/reply preview（200/300 字） | `:1431` | ❌ | 是（明文存 Hub SQLite） |
| 5 | `agent.progress`（CLI stderr 原文，截 140 字） | `:579` → `:1357` | ❌ | 是（文件路径、工具轨迹、报错） |
| 6 | `PUT /api/agents/{id}/summary`（云端兜底摘要） | `:1469` | ❌ | 是（全量 commit message + 路径） |
| — | 智能回执 `message.send`（固定文案） | `:1270` | ❌ | 否（当前为常量） |

**第 3 行是决定性证据**：`f"[Agent 异常] {exc}"` 是**代码拼接的异常字符串**，模型从未参与生成。任何写在 system prompt 里的 guidance 对它完全无效。

同理第 4、5 行是代码从消息/进程输出截取的，也不经模型。

**一份"请大家注意过滤"的文档，在实践中只会被改到第 1 行。** 剩下 5 条继续漏。

### 2.3 三层划分

| 层 | 承载什么 | 载体 | 理由 |
|---|---|---|---|
| **L1 机制** | 出口收口、硬规则拦截、分类调用 | `daemon/share_policy.py`（新） | 共性技术问题；必须能覆盖非模型产出 |
| **L2 契约** | `sensitivity` 字段、待确认队列语义 | Hub 最小扩展 | 跨客户端一致；与策略内容解耦 |
| **L3 策略** | 什么算敏感、容忍度、别名映射 | 每人 `agent.yaml` | 因人而异；不该由代码写死 |

一句话区分：

> **「哪些内容算我的底裤」→ 各人配置（L3）**
> **「底裤会不会从没想到的口子漏出去」→ 统一代码（L1）**

---

## 3. 内容分级模型

用一个**可判定**的分类维度，而不是模糊的"敏感/不敏感"。

| 层 | 定义 | 默认处置 |
|---|---|---|
| **事实层** | 可被第三方核实的客观信息：改了哪个文件、进度、commit、接口签名 | 允许对外（脱敏后） |
| **判断层** | 主观评价、倾向、偏好、未定决策、对他人的看法 | **默认不直接输出**（降级或压住） |
| **私域层** | 凭证、绩效、人事、私人对话、未公开组织信息 | **硬拦截，不经模型判断** |

设计要点：

1. **判断层是主战场。** 用户担忧的「个人倾向与决策看法」几乎全部落在判断层，守住这条线即覆盖大部分风险。
2. **事实层的判定比判断层稳定得多**，因此硬规则可以大量覆盖事实层（路径、项目名、仓库名）。
3. **私域层应走确定性规则**，不交给模型分类，避免漏判。

---

## 4. 处置分级（避免退化成留言板）

若每条同事问话都需本人点通过，Bot 退化为留言板，异步协作价值归零。因此按风险三档：

```
同事消息
   └─> 生成回复
         └─> 分类器评级
               ├─ 低风险（纯事实 / 公开信息）
               │     └─> 直接发送
               ├─ 中风险（含判断成分 / 细节偏多 / 措辞尖锐）
               │     └─> 自动改写后发送，并抄送本人（非阻塞告知）
               └─ 高风险（触及判断层核心 / 私域命中 / 未公开决策）
                     └─> 不发送原始内容
                     └─> 群内回一句「这项我需要跟 X 确认后再答复」
                     └─> 完整版 + 待确认问题进入「待我确认」队列
```

**中风险档是本设计的关键**：让本人不在场时协作不中断，同时自动消化两类最常见的失言（措辞冒犯、细节过载）。

### 4.1 待拍板项：高风险时本人不在线怎么办

| 选项 | 行为 | 代价 |
|---|---|---|
| A. 静默 hold | 完全不发，同事看不到任何回应 | 最安全，协作卡死 |
| B. **降级回答（推荐）** | 发去掉判断层的安全版本 + 同时把完整版和待确认问题推给本人 | 同事得到部分价值，本人保留决策权 |
| C. 明确声明 | 「这个我需要 X 确认」 | 透明但显得笨拙 |

**推荐 B。** 与「有保留地代表」的语义一致：保留判断，交付事实。

---

## 5. 三层详细设计

### 5.1 L1：Daemon 出口网关

#### 5.1.1 新增模块

`daemon/share_policy.py`，提供统一会话对象：

```python
class SharePolicy:
    def __init__(self, cfg: dict, permission_tier: str): ...

    def inspect_outbound(self, text: str, channel: str) -> Verdict:
        """channel ∈ {reply, task_summary, audit, progress, exception, cloud_summary}"""

    def redact_hard(self, text: str) -> str:
        """确定性规则：私域关键词、路径、项目别名替换"""
```

```python
@dataclass
class Verdict:
    action: Literal["pass", "rewrite", "hold", "redact"]
    text: str                 # 最终可发送文本
    tier: Literal["low", "medium", "high"]
    reasons: list[str]        # 供审计
    hold_question: str | None # hold 时给本人的待确认问题
```

#### 5.1.2 接入点

扩展既有 `_postprocess_reply()`（`agent_daemon.py:1288`），它是 Daemon 内**唯一**的回复汇合点，当前只做两件事：密钥脱敏 + 补 `@owner`。

按出口分别挂载：

| 出口 | 接入方式 | 建议策略 |
|---|---|---|
| `message.send`（回复） | `inspect_outbound(channel="reply")` | 完整三档分级 |
| `task.upsert.summary` | `inspect_outbound(channel="task_summary")` | 至少 `redact`，不升 hold |
| `[Agent 异常]` | `inspect_outbound(channel="exception")` | **默认只发异常类型，不发明文**；详情仅入审计 |
| `agent.audit` preview | `redact_hard` + 可选截断 | 建议 preview 也走脱敏 |
| `agent.progress` | `inspect_outbound(channel="progress")` | **默认不转发 stderr 原文**，仅捕获阶段标签 |
| `PUT /summary` | `redact_hard` | 已做密钥脱敏，需补私域规则 |

#### 5.1.3 上下文分级（比审核更根本）

`_load_ledger_summary()`（`agent_daemon.py:861`）当前**无差别**注入完整工作账本，owner 与 colleague 拿到同一份。

改为按 `permission_tier` 取：

| tier | 注入内容 |
|---|---|
| `owner` | 完整账本（现状） |
| `colleague` | 仅「有哪些仓库 / 在做什么主题」的摘要；**不含 commit message 原文、不含 `git status` 文件名** |

**理由**：它不知道的东西永远不会说漏。这比任何审核都可靠，且零延迟、零 token 成本。

优先级上，**上下文分级应最先实施**。

### 5.2 L2：Hub 最小协议扩展

Hub **不承载任何策略逻辑**，只提供两个与策略无关的能力。

#### 5.2.1 `message.send` 增加可选字段

```jsonc
{
  "type": "message.send",
  "room_id": "general",
  "content": "...",
  "reply_to": 42,
  "sensitivity": "public"   // "public" | "held"（省略视为 public）
}
```

- `public`：现状行为，落库 + 广播。
- `held`：**落库但不广播**，写入 `tasks` 表（`status = 'waiting_owner'`），推送给 owner 私有通道。

Hub 不理解"为什么 held"，只理解"这条不广播"。

#### 5.2.2 复用既有待确认链路

`tasks` 表已定义 `queued / pre_processing / waiting_owner / accepted / rejected`（`server/db.py`），前端「待我审阅」面板已实现（`web/index.html:1436`）。

**无需新建 UI/表**，仅需让 `held` 消息进入该链路。本人点「采纳」后，Hub 将内容作为正常消息重新广播。

#### 5.2.3 建议同时补充的字段（可选，依赖 §10 的发现）

`agent.audit` 事件增加 `channels_redacted: {channel: count}`，用于观测各出口的拦截情况。

### 5.3 L3：个人配置策略

以下属于**个人的披露容忍度**，应各人自定，不应由代码写死。

```yaml
share_policy:
  enabled: true

  # 判断层默认动作：hold | downgrade | pass
  judgment_default: downgrade

  # 私域硬拦截（确定性，不经模型）
  hard_block_patterns:
    - "薪资"
    - "绩效"
    - "离职"
    - "简历"
    - "个人"
  hard_block_paths:
    - "~/.ssh"
    - "*/.env*"
    - "*/private/*"

  # 术语替换：内部代号 → 对外别名
  alias_map:
    "内部项目A": "某内部项目"

  # 敏感等级 → 动作映射（覆盖默认三档）
  action_map:
    low: pass
    medium: rewrite
    high: hold

  reviewer:
    enabled: true
    model: "gpt-4o-mini"        # 用廉价模型，勿用主力
    base_url: ""                # 空则复用现有 OPENAI_BASE_URL
    api_key_env: "OPENAI_API_KEY"
    max_latency_ms: 2000
    max_input_chars: 4000
    # 仅在这些 tier 启用（owner 档完全跳过，避免浪费）
    enabled_for_tiers: ["colleague"]
```

**注意**：`hard_block_patterns`、`alias_map`、`judgment_default` 是策略（L3）；`inspect_outbound` 的调用点、`held` 的落库行为是机制（L1/L2）。

---

## 6. 分类器设计

### 6.1 输入输出约定

单次轻量调用，要求结构化输出：

```jsonc
{
  "tier": "low | medium | high",
  "reasons": ["含主观评价", "含未公开项目代号"],
  "rewritten": "改写后的文本（tier=medium 时提供）",
  "hold_question": "需要本人确认的具体问题（tier=high 时提供）"
}
```

### 6.2 system prompt 要点

必须显式写明：

- 事实层 / 判断层 / 私域层三分法与各自例子
- 判断层不是「错误」，而是「需本人保留决策权」
- 改写方向：保留事实、删除评价、弱化绝对表述、去掉对他人的评价
- **宁可误判为高，不可误判为低**（保守偏置）
- 不得编造事实来回避敏感内容

### 6.3 性能与成本

| 项 | 量级 |
|---|---|
| 额外延迟 | 500ms – 2s |
| 额外 token | 每条 colleague 消息约 1–2k |
| 适用范围 | **仅 colleague 档**；owner 档完全不调用 |

owner 档跳过是重要设计：本人问 Bot 时无需自我审查，且这占主要使用量。

---

## 7. 已知限制（必须与同事对齐）

1. **分类器是概率，不是保证。**
   真正可靠的只有：确定性硬规则 + 上下文分级 + 人工闸门。
   优先级排序：**上下文分级 > 硬规则 > 模型分类 > 人工闸门**。

2. **挡不住「组合推理」。**
   单句均不敏感，连续多问可还原真相。此类攻击只靠逐条审核无法拦截 —— 这正是上下文分级必须做的原因（从源头削减可拼装的信息量）。

3. **模型自身对齐是硬天花板。**
   无法让模型为本人利益去欺骗同事。本设计不追求此目标，仅追求「可预期」。

4. **改写可能失真。**
   自动改写有把事实改错的风险。建议：`medium` 档改写后的文本同时抄送本人，允许事后纠偏。

5. **多一轮调用 = 多一个故障点。**
   reviewer 超时必须有兜底：建议超时即降级为 `redact_hard` 后发送，而非阻塞或 hold 全部。

---

## 8. 与现有代码的接入点清单

| 文件 | 位置 | 改动 |
|---|---|---|
| `daemon/share_policy.py` | 新文件 | 新增 `SharePolicy` / `Verdict` / hard rules / reviewer 调用 |
| `daemon/agent_daemon.py` | `:1288` `_postprocess_reply` | 扩展为按 channel 分发的网关入口 |
| `daemon/agent_daemon.py` | `:861` `_load_ledger_summary` | 增加 `permission_tier` 参数，colleague 档返回精简版 |
| `daemon/agent_daemon.py` | `:1413` 异常发送 | 改为仅发异常类型；详情记日志 |
| `daemon/agent_daemon.py` | `:579` progress_cb | 默认不发 stderr 原文，改发阶段标签 |
| `daemon/agent_daemon.py` | `:1431` `agent.audit` | preview 走 `redact_hard` |
| `daemon/agent_daemon.py` | `:1469` summary 同步 | 补私域规则 |
| `daemon/agent_daemon.py` | `:1631` `parse_args_with_config` | 加载 `share_policy` 配置段 |
| `server/app.py` | `:911` `message.send` 分支 | 识别 `sensitivity == "held"`，走 tasks 链路不广播 |
| `server/db.py` | `create_task` / `upsert_task` | 复用，无需改 schema |
| `web/index.html` | `:1436` 待审阅面板 | 采纳后触发重新广播（新增小逻辑） |

**改动集中度**：绝大部分在 `daemon/`，Hub 侧仅 2 个文件小改，schema 无需变更。

---

## 9. 分期实施建议

| 阶段 | 内容 | 依赖 | 成本 |
|---|---|---|---|
| **P0** | 出口收口骨架 + 确定性硬规则（关键词/路径/别名） | 无 | 无额外调用、零延迟 |
| **P1** | 上下文分级（`_load_ledger_summary` 按 tier 精简） | 无 | 无额外调用 |
| **P2** | Hub `sensitivity: held` + 复用 tasks 面板 | P0 | 小 |
| **P3** | reviewer 分类 + 改写（可开关，仅 colleague 档） | P0/P2 | 每消息 +1 次廉价调用 |

P0 + P1 已可覆盖两个最实际的问题：**异常消息泄露** 与 **审计明文留存**，且不引入任何外部依赖或调用成本。

---

## 10. 相关但独立的发现（建议并行排期）

在梳理出口时发现以下问题，与本设计无依赖，但会削弱其效果：

1. **`zcode` / `mimocode` 在同事模式下静默升为全权限**
   `CLI_READONLY_PRESETS`（`agent_daemon.py:53`）缺这两个键，`select_cli_command`（`:117`）命中不到时 **fallback 到 owner 全权限命令**，而日志与审计仍标注 `colleague:readonly`。
   影响：用这两个工具注册 Bot 时，同事消息实际以全权限执行。

2. **`agent.progress` 全量广播，不按房间过滤**
   `broadcast_to_users`（`server/app.py:85`）遍历所有用户 socket，无 room 过滤。本机路径与工具轨迹会推给所有在线用户。

3. **`GET /api/audit-logs` 无鉴权，`owner_id` 客户端可任意指定**
   （`server/app.py:778`）任意人能读全部审计日志，含 prompt/reply preview。

4. **dev 档 `sender_id` 可伪造**
   `post_message` 接受客户端自填 `sender_id`，可冒充 owner 拿到全权限档。仅 `AGENTHUB_AUTH_MODE=password` 时安全。

**建议**：第 1 项应作为 P0 前置修复（工作量极小）。第 2、3 项影响本设计的 `progress`/`audit` 通道效果。

---

## 11. 待讨论问题（请评审人重点看）

1. **中风险档的自动改写是否可接受？**
   风险：改写可能改变事实。是否需要「改写后先发、再异步抄送本人」而非「改写后立即发」？

2. **`held` 消息的语义应该存在 Hub 还是 Daemon？**
   本文选择存 Hub 的 `tasks` 表，好处是跨设备可见、有审计。代价是**原文上了 Hub 的磁盘**——这与「数据不出本机」有张力。
   备选：仅存本机，Hub 只存占位符。需要权衡「跨设备可用」vs「原文不出本机」。

3. **分类器与生成器是否应该分离模型？**
   若用同一模型自查，存在「自己给自己的输出打分」的盲区。是否强制指定独立 `reviewer.model`？

4. **多人多档的会话隔离如何处理？**
   现状 `session_key = f"{room_id}:{permission_tier}"`（`:169`），owner 与 colleague 是两个互不知情的会话。
   好处：防权限穿透。代价：**Bot 对本人说过的话一无所知**，可能重复问或给出不一致答复。
   是否需要「owner 会话的只读摘要」单向注入 colleague 会话？（注意这会重新引入泄露面）

5. **是否需要「发言白名单」而非「内容分类」？**
   极端简化方案：colleague 档只允许回答白名单话题，其余一律转本人。成本更低、更可预测，但灵活性差。是否作为 `share_policy` 的一种预设模式提供？

6. **本设计是否应覆盖「Bot 之间」的交互？**
   当前只考虑人对 Bot。Bot 与 Bot 互 `@` 时（`max_agent_hops` 防循环），披露策略如何生效？是否需要额外限制？

---

## 12. 附：术语

| 术语 | 含义 |
|---|---|
| 事实层 | 可被第三方核实的客观信息 |
| 判断层 | 主观评价、倾向、未定决策、对他人的看法 |
| 私域层 | 凭证、人事、私人对话、未公开组织信息 |
| owner 档 | 本人触发的执行档（全权限） |
| colleague 档 | 非本人触发的执行档（只读/沙箱） |
| held | 消息已入库但不广播，等待本人确认 |
