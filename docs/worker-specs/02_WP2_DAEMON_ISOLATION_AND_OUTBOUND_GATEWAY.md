# WP-2 开发技术规格：Daemon 双权限引擎、四维受限沙箱、非模型出口收口与游标可靠投递

> **所属任务包**：WP-2（可与 WP-1、WP-3 并行开发）  
> **前置必读**：[00_MASTER_OVERVIEW_AND_CONTRACTS.md](./00_MASTER_OVERVIEW_AND_CONTRACTS.md) · [../AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md)  
> **代码基线**：`main @ 2dbe12f`  
> **独占文件归属**：
> - 新增：`daemon/share_policy.py`、`daemon/sandbox_runner.py`、`privacy.example.yaml`
> - 修改：`daemon/agent_daemon.py`、`daemon/worktree_manager.py`、`agent.example.yaml`
> - 测试：修改 `tests/test_phase1.py`、`tests/test_phase3.py`；新增 `tests/test_security_daemon.py`
> - **禁改边界**：严禁修改 `server/**`、`web/**`、`daemon/collector/**`、`daemon/work_ledger.py`。

---

## 1. 本任务包解决的安全问题（对齐 Spec §2, §3.1~§3.3, §3.5, §5, §6）

核对 `main @ 2dbe12f` 中 `daemon/agent_daemon.py`，当前存在以下穿透性漏洞，必须在本任务包彻底修复：

1. **身份未知默认给主人全权限（Spec §3.1）**：`resolve_permission_tier`（`:109-122`）在 `caller` 缺失或 `owner_id`/`sender_id` 为空时返回 `"owner"`！
2. **本人在多人群提问泄密（Spec §2）**：未区分「执行权限」与「披露权限」，主人在多人群 `@自己的Bot` 时会加载完整私域记忆、在真实工作区跑全权限命令并把结果直接发回公群。
3. **防抖合并跨身份提权与串会话（Spec §3.1）**：`_enqueue_message_event`（`:1283`）按 `room_id` 合并消息，`_process_room_batch`（`:1374-1378`）取 `batch[-1]` 最后一条消息的 `caller` 决定整批权限！同事发恶意指令后 1.5s 内若主人发言，同事指令直接升为 `owner` 全权限执行！
4. **同事档 CLI 静默回退全权限（Spec §3.2）**：`select_cli_command`（`:125-143`）对 `mimocode`、未知工具或 `--cli-cmd` 静默返回 `owner_cmd`，标签却标为 `colleague:readonly`；`zcode -p` 和 `gemini -p` 无受限约束；`colleague_mode="full"` 允许同事跑全权限。
5. **只换 `cwd` / 只读工具挡不住绝对路径读盘（Spec §3.3）**：`claude` 同事档仍开放 `Read,Grep,Glob,LS,Bash(git log:*)` 且继承完整环境变量、本机 MCP 和网络，同事通过绝对路径即可读取任意私密文件；且同事可触发 `sandbox_prep` 打开真实仓库 `git worktree` 并拿到 `owner_cmd`（若创建失败还静默落回真实 `self.cwd`！）。
6. **6 个非模型出口泄漏与无条件建待办噪音（Spec §3.5, §5）**：
   - `:1463` 向群内发 `[Agent 异常] {exc}` 原文；`:822/:860/:995` 向群内发 CLI `stderr` 报错片段；
   - `:579` 在 `colleague` 模式下将 `stderr` 实时进度推给前端；
   - `:1435` 每次同事问答无条件建 `waiting_owner` 并把回复前 400 字塞入 `summary` 发往 Hub；
   - `:1480` `agent.audit` preview 未经硬规则与别名脱敏；
   - `:1508` 云端兜底摘要直接读取 `work_ledger`/`collector` 而非已确认公开沙盒；
   - `:239` 人设自称「个人数字替身」而非「工作助手」。
7. **处理失败仍推进游标导致消息永久丢失（Spec §6）**：`:1473-1486` 在 `finally:` 中无条件更新 `self.cursors[room_id]` 并发送 `message.ack`！

---

## 2. 双轴权限判定与防抖会话隔离（`daemon/agent_daemon.py`）

### 2.1 新增 `PermissionContext` 与 Fail-Closed 判定（替代原 `resolve_permission_tier` 裸逻辑）

```python
@dataclass(frozen=True)
class PermissionContext:
    execution_tier: str      # "owner" | "colleague" | "deny"
    disclosure_scope: str    # "owner_private" | "colleague_public"
    caller_id: str
    caller_kind: str         # "human" | "agent" | "unknown"
    deny_reason: str = ""
```

判定规则（`resolve_permission_context(caller, audience, agent_info, message)`）：
1. **身份完整性校验（Fail-Closed，Spec §3.1）**：
   - `caller` 必须是非空 `dict`（不再允许 `caller=None` 时仅凭 `message.sender_id` 猜测或默认放行 `"owner"`！）；
   - `owner_id = str(caller.get("owner_id") or (agent_info or {}).get("owner_id") or "").strip()`；
   - `sender_id = str(caller.get("sender_id") or "").strip()`；
   - `sender_kind = str(caller.get("sender_kind") or (message or {}).get("sender_kind") or "").strip()`；
   - 若 `not owner_id` 或 `not sender_id` 或 `"is_owner" not in caller` 或 `sender_kind not in ("human", "agent")`：
     **立即返回 `PermissionContext("deny", "colleague_public", sender_id, sender_kind or "unknown", "missing_or_unverified_caller")`**！
   - 若 `message` 中带有 `sender_id` 且与 `caller["sender_id"]` 不一致：返回 `"deny"`（`caller_message_mismatch`）。
2. **执行权限判定（Spec §2）**：
   - 若 `sender_kind == "agent"`（其他 Bot `@`）：**强制 `execution_tier = "colleague"`**（无论该 Bot 归谁所有）。
   - 若 `sender_kind == "human"` 且 `caller.get("is_owner") is True` 且 `sender_id == owner_id`：`execution_tier = "owner"`。
   - 否则：`execution_tier = "colleague"`。
3. **披露范围判定（Spec §2）**：
   - 仅当 `execution_tier == "owner"` **且** `isinstance(audience, dict)` **且** `audience.get("has_non_owner") is False` **且** `audience.get("disclosure_scope") == "owner_private"` 时，`disclosure_scope = "owner_private"`。
   - **其他一切情况（包括主人在多人群发言、或旧版服务端未传 `audience`）**：**强制 `disclosure_scope = "colleague_public"`**！
4. 向后兼容包装：若外部旧代码调用 `resolve_permission_tier(caller, agent_info, message)`，内部同样改为 fail-closed（身份不全返回 `"deny"`，绝不返回 `"owner"`）。

### 2.2 本人在多人群提问（`owner` + `colleague_public`）的披露保护策略（Spec §2, §7.5）
当 `execution_tier == "owner"` 但 `disclosure_scope == "colleague_public"` 时（即主人在有同事在场的群里 `@自己的Bot`）：
- **禁止**把私域账本（`scope="owner_private"`）注入上下文，强制只注入已确认的公开沙盒（`scope="colleague_public"`）；
- **禁止**在真实私域工作区以全权限读取私密文件并直接把内容回发公群！默认同样通过 `sandbox_runner` 受限环境基于 `public_sandbox/published/` 作答；若问题涉及未公开的工作区代码或私域账本，Bot 在群内简短回复：`「当前频道为多人公开群，为保护私域工作区与未公开记录，请切至仅你本人的私聊频道执行该操作，或先将相关摘要发布至公开沙盒。」`（严禁夹带任何私域详情）。

### 2.3 防抖缓冲区与原生会话存储按授权域物理拆分（Spec §3.1, §7.4）
1. **防抖拆分键**：
   - 定义 `BatchKey = Tuple[str, str, str, str]`，即 `(room_id, sender_id, execution_tier, disclosure_scope)`。
   - `self._room_buffers` 与 `self._room_timers` 改为按 `BatchKey` 独立缓冲和计时！房间并发互斥锁 `self._room_locks` 仍按 `room_id` 加锁保证同房间按序执行，但**不同发送者或不同权限档位的消息绝不合并进同一个 `batch`**！
2. **CLI 会话存储键升级（`RoomSessionStore`）**：
   - `make_key(room_id, execution_tier, disclosure_scope)` 生成 `f"{room_id}:{execution_tier}:{disclosure_scope}"`（例如 `general:owner:owner_private`、`general:owner:colleague_public`、`general:colleague:colleague_public` 三者完全物理隔离，且同事档默认禁用跨人共享会话或强制 `--no-session` 无状态执行，防止同事 B 恢复同事 A 的会话上下文）。

---

## 3. 四维受限沙箱执行器（新增 `daemon/sandbox_runner.py`）与命令白名单

对齐 Spec §3.2 & §3.3：*“把 cwd 设成 `~/.agenthub/public_sandbox/` 不能当作访问控制……受限执行必须同时限定：可读文件范围、环境变量、已有 MCP 或连接器、网络访问。做不到这种限制的 CLI，默认不开放同事自动调用。”*

### 3.1 同事档命令 Fail-Closed 白名单（`select_cli_command` 重构）
1. **废除 `colleague_mode == "full"`**：若配置写 `colleague_mode: "full"`，启动时打印安全警告并强制降级为 `"readonly_sandbox"`，绝不允许同事拿到 `owner_cmd`。
2. **禁止同事触发 `sandbox_prep` Worktree（Spec §3.3, §7.8）**：
   - `WorktreeManager` 预处理分支**仅允许在 `execution_tier == "owner"` 且 `disclosure_scope == "owner_private"` 且显式启用时触发**；同事（`execution_tier == "colleague"`）在任何情况下严禁触发 `create_worktree`！
   - 即便由主人触发 `create_worktree`，一旦创建抛异常，**必须立即中止返回错误，严禁如旧代码（`agent_daemon.py:901`）那样捕获异常后落回 `self.cwd` 继续跑**！
3. **自定义命令与未受限 CLI 一律拒绝（Spec §3.2, §7.2）**：
   - 若设置了 `custom_cmd`（`--cli-cmd`）：在 `colleague` 或 `colleague_public` 下**直接拒绝执行**（因为无法验证任意 shell 模板的工具/MCP/路径边界）。
   - `zcode`、`mimocode`、`gemini` 等无法同时满足「禁用工具读盘 + 禁用本机私域 MCP + 最小环境变量」的 CLI，默认不在同事自动响应白名单中，触发时直接返回安全拒绝说明，**绝不回退 `owner_cmd`**！

### 3.2 `SandboxRunner` 四维隔离实现（`daemon/sandbox_runner.py`）

针对 `colleague`（及 `colleague_public` 公开受众模式），`SandboxRunner` 通过 **「零工具纯上下文喂入 + OS 级文件/网络沙箱双保险」** 同时锁死四个维度：

1. **维度一：可读文件范围硬限制（阻断绝对路径读取，满足 §7.1）**
   - **第一重防线（CLI 零文件工具模式）**：因为同事唯一可读知识面是 `~/.agenthub/public_sandbox/published/` 下的已确认 Markdown 摘要，Daemon 在宿主侧只读加载 `published/` 内容拼入 Prompt，并将 CLI 锁死为**禁用一切文件读写与 Shell 工具的无状态纯推理模式**：
     - `claude`：`claude -p --tools "" --allowedTools "" --strict-mcp-config --mcp-config <empty_mcp.json> --setting-sources ""`（彻底剥夺 `Read`/`Grep`/`Glob`/`Bash`/`WebFetch` 及项目 `CLAUDE.md` 读取能力！）
     - `omp`：`omp -p --no-session --no-tools --no-extensions --no-skills --no-rules --no-context-files`
     - `codex`：仅当本机 OS 沙箱包裹生效时允许 `codex exec --sandbox read-only --ephemeral -c mcp_servers={} -`（否则拒绝，因裸 `codex --sandbox read-only` 仍可执行 `cat /abs/path` 读全盘！）。
     - `codebuddy`：`codebuddy -p --allowedTools ""` + OS 沙箱包裹。
   - **第二重防线（OS 内核级沙箱包裹，防 CLI 参数失效或子进程逃逸）**：
     - **macOS**：检测 `/usr/bin/sandbox-exec`，动态生成严格 SBPL Profile：
       - 默认允许系统运行库读取（`/System`, `/usr`, `/bin`, `/sbin`, `/Library`, `/opt/homebrew`, `/private/etc/ssl`, `/dev`）及当前 CLI 可执行文件与最小认证凭据文件、`~/.agenthub/public_sandbox/published`、临时空工作目录 `/tmp/agenthub_pub_exec_<id>`；
       - **显式 `(deny file-read* (subpath "<Users_Home>"))` 后仅 `(allow file-read* (subpath "<public_sandbox/published>"))` 与 CLI 必需二进制/认证文件**，并 `(deny file-write*)`（仅放行临时 scratch 目录）！任何对真实代码仓、`~/.ssh`、`~/.agenthub/ledger`、`~/.agenthub/collector` 的绝对路径读取在内核层直接返回 `Operation not permitted`！
     - **Linux**：检测 `bwrap`（bubblewrap），使用 `--ro-bind` 仅挂载系统目录与 `public_sandbox/published`，`--tmpfs $HOME` 遮蔽真实主目录！
     - **能力自检（Capability Self-Test，Fail-Closed）**：`SandboxRunner.verify_isolation()` 在允许某 CLI 响应同事前，先验证其配置在 `VERIFIED_COLLEAGUE_TOOLS` 白名单内（例如零工具模式已确认禁用全部工具，或 OS 沙箱探针验证通过）；若某工具既无法在 CLI 层彻底关闭本地文件读取工具、当前 OS 又无 `sandbox-exec`/`bwrap` 隔离，**强制返回 `SandboxUnavailableError` 并拒绝同事自动调用**！

2. **维度二：最小白名单环境变量清洗（`build_sanitized_env`）**
   - **严禁 `os.environ.copy()` 全量透传！**
   - 仅保留系统运行必需白名单键：`PATH`（仅系统与 CLI 所在目录）、`LANG`、`LC_ALL`、`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`TERM=dumb`、`TMPDIR=<isolated_tmp>`、`HOME=<isolated_sandbox_home 或受控最小目录>`，以及该 CLI 对应的单一认证环境变量（如 `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL`、`OPENAI_API_KEY` / `OPENAI_BASE_URL`，以及网络代理 `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` 若配置允许）。
   - 显式剔除一切 `SSH_AUTH_SOCK`、`AWS_*`、`GITHUB_TOKEN`、`GH_TOKEN`、`GITLAB_TOKEN`、`AGENTHUB_*`、`TEAM_TODO_*`、`FALLBACK_*`、`DATABASE_URL` 等私域凭证。

3. **维度三：禁用已有 MCP / 连接器 / 插件 / 项目规则**
   - 指向临时空目录 `cwd = <isolated_empty_dir>`（连 `public_sandbox/drafts/` 都不在其下！）；
   - 通过上述 `--strict-mcp-config <empty.json>` / `--no-extensions --no-skills --no-rules` / `-c mcp_servers={}` 硬隔离本机已配置的私域 MCP（如飞书、GitHub、数据库、NAS 连接器）。

4. **维度四：网络访问约束**
   - 在 CLI 层禁用 `WebFetch` / `WebSearch` / `Bash(curl:*)` 等主动外联工具；
   - 在支持自定义网关的场景下仅允许访问模型推理 API 域名，阻断对内网 IP 段（`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 除显式配置的本地网关外）的探测请求。

---

## 4. 统一出站网关（新增 `daemon/share_policy.py`）与 6 路非模型收口

对齐 Spec §3.5 & §5，新建 `daemon/share_policy.py`（**纯本地确定性规则，零 LLM 调用、零网络请求**）：

### 4.1 `SharePolicy` 核心接口
```python
@dataclass
class OutboundResult:
    text: str
    blocked: bool = False
    needs_owner: bool = False
    reasons: List[str] = field(default_factory=list)

class SharePolicy:
    def __init__(
        self,
        privacy_file: Optional[str] = None,   # 默认 ~/.agenthub/privacy.yaml
        inline_cfg: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def redact_hard(self, text: str) -> str:
        """执行：① 密钥/Token/私钥正则脱敏 → ② alias_map 内部术语替换 → ③ 本机绝对路径擦除（如 /Users/xxx/...、C:\\Users\\xxx\\... 替换为 [PATH_REDACTED]）→ ④ hard_block_patterns 敏感词句拦截"""

    def filter_channel(
        self,
        channel: str,  # "reply" | "task_summary" | "exception" | "progress" | "audit" | "cloud_summary"
        text: str,
        disclosure_scope: str,
        owner_name: str = "负责人",
    ) -> OutboundResult: ...
```

### 4.2 6 个出站通道强制挂载规则（`daemon/agent_daemon.py`）

| 通道编号 | 通道名称 | `colleague_public` 强制行为 | `owner_private` 行为 |
| :--- | :--- | :--- | :--- |
| **Ch-1** | `message.send` 最终回复 | 1. 若命中 `[NEEDS_OWNER]` 标记或触发 `hard_block_patterns` 拦截：不发原回复，统一回固定文案：`「这项需要跟 @{owner_name} 确认后再答复，已记录待确认事项。」`，并置 `needs_owner=True`；<br>2. 常规回复走 `redact_hard`（含密钥、绝对路径、`alias_map`）。 | 走基础密钥脱敏（若 `redact_secrets=True`）。 |
| **Ch-2** | `task.upsert` 待办上报 | **废除每条同事消息无条件建任务！** 仅当 `needs_owner=True` 时发送 `task.upsert(status="waiting_owner")`，且 `summary` **只写 `redact_hard(同事原问题)[:300]`，严禁包含任何回复草稿**！ | 不自动建同事越界待办。 |
| **Ch-3** | 异常与 CLI 错误消息 | **严禁发送 `[Agent 异常] {exc}`、`[CLI 执行失败] {err_text}`、`[CLI 未找到] {exe}` 原文！** 群内仅发固定文案：`「当前工作助手暂时无法处理该请求，请稍后重试或直接联系 @{owner_name}。」`；完整堆栈与 `stderr` 仅打印本机终端日志。 | 可显示脱敏后的简要错误类型。 |
| **Ch-4** | `agent.progress` 流式进度 | **严禁在 `_read_stderr_stream` 中向 `progress_cb` 转发 CLI `stderr` 原文！** 仅允许发送预定义常量阶段文案（`"正在查阅公开资料..."` / `"正在生成答复..."`）。 | 允许脱敏后的阶段提示。 |
| **Ch-5** | `agent.audit` 审计预览 | `prompt_preview` 与 `reply_preview` 入库前**全部经过 `redact_hard`**（擦除密钥、私域词、本机路径与内部代号）。 | 同样经过 `redact_hard`。 |
| **Ch-6** | `PUT /api/agents/{id}/summary` | `cloud_fallback.sync_summary` **默认 `False`**；显式设为 `True` 时，**禁止调用 `work_ledger` 或 `collector`**，仅允许读取 `<public_sandbox_dir>/published/` 下已确认文件，经 `redact_hard` 后附带 `{"summary": ..., "source": "confirmed_public_sandbox"}` 上传。 | 同左。 |

### 4.3 对外身份口径修正（Spec §3.5）
在 `_build_persona_and_guardrails`（`agent_daemon.py:239`）及 Prompt 模板中：
- 将 `你是「{owner_disp}」的个人数字替身` 全面改为 **`你是「{owner_disp}」的工作助手`**；
- 在 `colleague_public` 提示词中明确指示：*“你仅能基于下方提供的【已公开沙盒资料】如实回答客观进展。若问题超出公开资料范围、涉及主观决策/排期承诺/他人评价/未公开细节，请勿猜测或编造，直接输出标记 `[NEEDS_OWNER]`。”*

---

## 5. 游标可靠投递与客户端幂等去重（`daemon/agent_daemon.py`，对齐 Spec §6）

1. **失败严禁推进游标（修复 `:1473-1486` 致命 Bug）**：
   - 将 `self.cursors[room_id] = max(...)`、`self._save_cursors()` 以及 `await ws.send_json({"type": "message.ack", ...})` **从 `finally:` 块移入成功闭环分支**！
   - 何时算「可确认消费」？
     - 成功生成并成功通过 `ws.send_json({"type": "message.send", ...})` 发出回复（或成功发出越界转待办固定说明 + `task.upsert`，或因权限策略明确判定为永久性安全拒绝并已记录审计）；
     - **何时严禁推进游标**：WebSocket 发送中断、CLI 进程超时（`TIMEOUT`）、CLI 非零异常退出、网络波动、或未捕获异常！此时必须保留原游标，并在内存中从 `_in_flight_keys` 移除，以便重连或下次重试时补做（可对同一 `(room_id, seq)` 增加指数退避重试上限，如连续失败 3 次后转入本地 `failed_deadletter.jsonl` 告警并通知主人，避免无限高频死循环）。
2. **持久化幂等窗口防重复回复/建单（Spec §6）**：
   - 在 `cursor_file`（或伴生状态文件）中除记录每个房间的连续水位 `cursors[room_id]` 外，维护最近已成功处理的 `completed_seqs: Dict[str, List[int]]`（每个房间保留最近 500 个已完成的 `seq`，因为多发送者拆分防抖后，同一房间内两个不同发送者的批次完成顺序可能乱序：`seq=12` 先完成、`seq=11` 仍在执行！因此**连续游标 `cursors[room_id]` 只能推进到「所有 `<= seq` 的已接收触发消息均已完成」的最大连续前沿**，而已完成的高水位 `seq=12` 记入 `completed_seqs` 防重！）。
   - 每次发送 `message.send` 携带确定性 `"idempotency_key": f"reply:{agent_id}:{room_id}:{max_seq}"`；每次发送 `[NEEDS_OWNER]` 的 `task.upsert` 携带确定性 `"task_id": f"T-{agent_id}-{room_id}-{max_seq}"`。

---

## 6. 配置文件示例更新（`agent.example.yaml` & `privacy.example.yaml`）

1. 新增根目录 `privacy.example.yaml`（严格按总纲 §3.3 编写，不含任何真实个人关键词）。
2. 更新 `agent.example.yaml`：
   - 文案由「个人数字替身」更新为「个人工作助手」；
   - 新增 `public_sandbox` 与 `share_policy` 配置节：
     ```yaml
     public_sandbox:
       dir: "~/.agenthub/public_sandbox"

     share_policy:
       privacy_file: "~/.agenthub/privacy.yaml"
     ```
   - `permissions.colleague_mode` 注释更新为仅支持 `"readonly_sandbox"`（兼容旧值 `"readonly"` 自动映射为四维受限沙箱；明确标注同事不可使用 `"full"` 或 `"sandbox_prep"`）。

---

## 7. 存量测试修正与新增单测清单

### 7.1 需同步修正的存量单测
- `tests/test_phase1.py`：
  - 第 31~32 行 `resolve_permission_tier(None, ...)`：更新为测试缺失 `caller` 时返回 `"deny"`（Fail-Closed）！
  - 第 40~42 行 `select_cli_command("claude", None, "colleague", "full")`：更新为验证 `colleague_mode="full"` 被拒绝/强制降级为受限命令，绝不返回 `CLI_TOOL_PRESETS["claude"]`！
  - `test_cli_adapter_colleague_vs_owner_runtime`：适配 `audience` 参数（主人全权限测试传入单人私聊 `audience={"has_non_owner": False, "disclosure_scope": "owner_private"}`），同事档验证命中零工具受限参数（`--allowedTools ""`）。

### 7.2 新增 `tests/test_security_daemon.py` 必测用例
1. `test_fail_closed_permission_resolution`：`caller=None`、`caller={}`、`sender_id=""`、`owner_id=""`、`sender_kind="agent"` 全部拒绝主人档（前四者为 `"deny"`，Bot 触发为 `"colleague"`）。
2. `test_owner_in_group_room_enforces_public_disclosure`：`caller.is_owner=True` 但 `audience.has_non_owner=True`（或 `audience=None`）时，`disclosure_scope == "colleague_public"`，不读取私域账本、不暴露私密路径。
3. `test_debounce_never_merges_owner_and_colleague`：1.5s 窗口内先入队同事消息 `seq=1`、紧接着入队主人消息 `seq=2`，验证拆分为两个独立批次分别按 `colleague` 与 `owner` 执行，绝不合并。
4. `test_unverified_cli_and_custom_cmd_rejected_for_colleague`：`zcode`、`mimocode`、`gemini` 以及任何 `--cli-cmd` 在同事触发时直接拒绝，子进程调用次数为 `0`。
5. `test_colleague_cannot_trigger_worktree_and_owner_worktree_fail_closed`：同事发“请修复 bug”不会触发 `WorktreeManager.create_worktree`；主人私聊触发 Worktree 若 `create_worktree` 抛错，立即中止且不会在 `self.cwd` 执行命令。
6. `test_six_outbound_channels_no_leak`：模拟子进程抛包含 `/Users/alice/secret/.env` 的异常、输出含路径的 `stderr`、回复含 `sk-...` 与 `alias_map` 内部代号、以及 `[NEEDS_OWNER]` 响应——验证群消息、进度、审计、`task.upsert.summary`、云端摘要 6 条通道均无原文路径、无密钥、无内部代号、无敏感回复草稿。
7. `test_cursor_not_advanced_on_failure_and_out_of_order_completion`：模拟 `generate_reply` 抛异常或超时，验证 `cursors` 未推进且未发 `message.ack`；重试成功后正常推进且相同 `seq` 二次投递被 `completed_seqs` 幂等拦截。

### 7.3 交付前自检命令
```bash
uv run python -m py_compile daemon/share_policy.py daemon/sandbox_runner.py daemon/agent_daemon.py daemon/worktree_manager.py
uv run pytest tests/test_phase1.py tests/test_phase3.py tests/test_security_daemon.py -v
```
