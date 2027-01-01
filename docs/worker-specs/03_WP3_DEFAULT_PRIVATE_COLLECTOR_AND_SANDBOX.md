# WP-3 开发技术规格：默认私密采集器、硬编码词剥离与公开沙盒确认发布流水线

> **所属任务包**：WP-3（可与 WP-1、WP-2 并行开发）  
> **前置必读**：[00_MASTER_OVERVIEW_AND_CONTRACTS.md](./00_MASTER_OVERVIEW_AND_CONTRACTS.md) · [../AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md)  
> **代码基线**：`main @ 2dbe12f`  
> **独占文件归属**：
> - 新增：`daemon/public_sandbox.py`
> - 修改：`daemon/work_ledger.py`、`daemon/collector/privacy.py`、`daemon/collector/config.py`、`daemon/collector/summarizer.py`、`daemon/collector/daemon_loop.py`、`daemon/collector/gui.py`
> - 测试：修改 `tests/test_collector.py`；新增 `tests/test_public_sandbox.py`
> - **禁改边界**：严禁修改 `server/**`、`web/**`、`daemon/agent_daemon.py`、`daemon/worktree_manager.py`。

---

## 1. 本任务包解决的安全问题（对齐 Spec §3.5, §3.6, §4）

核对 `main @ 2dbe12f` 中 `daemon/collector/` 与 `daemon/work_ledger.py`，当前存在以下源头数据泄漏问题，必须在本任务包彻底根治：

1. **仓库源码写死个人项目私有关键词（Spec §3.5）**：`daemon/collector/privacy.py:85-110` 的 `_PRIVATE_KEYWORDS` 硬编码了具体个人关注项目词（如 `mini4k`、`电影更新`、`portfolio-monitor`、`nas-holdings` 等），把私密排除项反过来暴露在了共享代码仓库里。
2. **采集初始可见性默认 `public`（Spec §3.6）**：`classify_initial_visibility()`（`daemon/collector/privacy.py:200-214`）未命中黑名单即默认返回 `"public"`，违背「默认私密、白名单公开」原则。
3. **同事模式直查未脱敏 L0 原始 `events` 与完整 `work_ledger`（Spec §3.6）**：
   - `CollectorSummarizer.build_context_bundle(..., scope="colleague")`（`daemon/collector/summarizer.py:282-322`）直接检索 SQLite `events` 表（L0）和自动生成的 `digests`/`project_cards`；
   - `load_recent_ledger_context`（`daemon/work_ledger.py:204-245`）甚至无视 `scope="colleague"`，把包含完整 `git status` 本地路径和 `active_tasks.md` 的 `daily_sections` 无差别拼进同事上下文！
4. **缺少 `~/.agenthub/public_sandbox/` 与「草稿 → 本人确认 → 公开」闸门（Spec §4）**：自动 LLM 摘要可能把主人的主观判断、吐槽或未定决策写进日报，未经本人确认绝不能直接进入同事可读范围；同时非 CLI 重度成员（PM/运营/策划）缺少轻量化手动编辑公开沙盒的入口。

---

## 2. 剥离硬编码关键词与默认私密重构（`daemon/collector/privacy.py` & `config.py`）

### 2.1 清理源码硬编码并接入 `~/.agenthub/privacy.yaml`（Spec §3.5）
1. 在 `daemon/collector/privacy.py` 中：
   - **彻底删除** `mini4k`、`电影更新`、`定期存款`、`portfolio-monitor`、`nas-holdings` 等一切个人特定词条！
   - 源码中仅保留极简通用敏感类别词（如 `password`, `credential`, `private key`, `secret`）与通用凭据正则 `_SENSITIVE_PATTERNS`，外加本机绝对路径脱敏函数 `redact_local_paths(text)` 与 `alias_map` 替换函数 `apply_alias_map(text, alias_map)`。
   - 新增 `load_user_privacy_rules(privacy_file: Optional[str | Path] = None) -> Dict[str, Any]`：自动加载 `~/.agenthub/privacy.yaml`（契约见总纲 §3.3；文件不存在时优雅返回默认通用规则，不报错）。
2. 在 `CollectorConfig`（`daemon/collector/config.py`）中新增字段：
   - `privacy_file: str = "~/.agenthub/privacy.yaml"`
   - `public_sandbox_dir: str = "~/.agenthub/public_sandbox"`

### 2.2 反转 `classify_initial_visibility()` 为默认 `"private"`（Spec §3.6）
修改 `daemon/collector/privacy.py` 中的 `classify_initial_visibility(...)`：
- **新契约**：所有自动采集的 L0 原始事件（AI 会话 Turn、Git Commit/Status、文件监听、MCP 拉取）以及默认随手记，**初始 `visibility` 一律返回 `"private"`**！
- `CollectorSummarizer.summarize_date()` 生成在 `~/.agenthub/collector/` 下的 `memory.db`、`daily/*.md`、`weekly/*.md`、`projects/*.md` 全部定位为**仅主人本机自用的私域记忆库（L0/L1/L2）**，不再直接向 `colleague` 暴露。

---

## 3. 公开沙盒与本人确认发布模块（新增 `daemon/public_sandbox.py`）

对齐 Spec §4，新建独立模块 `daemon/public_sandbox.py`，管理 `~/.agenthub/public_sandbox/` 生命周期。

### 3.1 标准目录结构与默认三分法 `policy.md`
初始化 `PublicSandboxManager(sandbox_dir="~/.agenthub/public_sandbox")` 时自动创建：
- `policy.md`（若不存在则写入默认三分法模板，供主人随时按个人意愿修改）：
  - **允许进入草稿的【事实层】**：可公开验证的模块进展、已完成事项、公开接口变更、明确的阻塞依赖。
  - **默认剥离的【判断层】**：对方案优劣的私下评价、未定排期倾向、对他人或跨团队的主观评价（除非主人在确认草稿时主动保留）。
  - **绝对禁止的【私域层】**：密钥凭据、本机路径、薪资绩效、人事变动、私人事务与内部代号。
- `drafts/`（权限 `0o700`，存放自动策展或外部导入的待审草稿，**同事绝不可见**）。
- `published/`（存放经本人显式确认发布的 Markdown 文件，**同事唯一可读目录**）。
- `manifest.json`：记录已确认文件的元数据：
  ```json
  {
    "version": 1,
    "files": {
      "overview.md": {
        "sha256": "...",
        "confirmed_at": "2026-12-28T18:00:00Z",
        "source": "manual | draft_confirm | external_import"
      }
    }
  }
  ```

### 3.2 三种沙盒内容生成与确认入口（Spec §4）

1. **方式一：内置 Collector 自动生成待审草稿（只进 `drafts/`，绝不直写 `published/`！）**
   - `PublicSandboxManager.create_draft_from_markdown(name, content, privacy_rules)`：先对 `content` 执行硬规则脱敏（凭据正则 + `alias_map` + 本机路径擦除 + `hard_block_patterns` 告警标注），写入 `drafts/<name>.md`。
   - 在 `daemon/collector/daemon_loop.py` 新增 CLI 参数：
     - `--curate-draft [--date YYYY-MM-DD]`：基于当日 `DigestReport.public_markdown` 与 `policy.md` 生成 `public_sandbox/drafts/YYYY-MM-DD.md`，并在终端提示主人审阅后执行确认命令。
     - 即使开启 `--daemon` 后台守护采集，自动任务也**只允许更新 `drafts/`，严禁自动覆盖或写入 `published/`**！

2. **方式二：外部个人 L1 脱敏汇报导入**
   - `PublicSandboxManager.import_external_file(src_path, target_name, confirm=False)`：
   - 默认导入到 `drafts/`；仅当本人在交互式命令行显式加 `--confirm-publish` 参数执行时，经硬脱敏校验后发布至 `published/` 并写入 `manifest.json`。

3. **方式三：手动编辑与确认发布（CLI + 桌面 GUI 双入口，照顾非命令行成员）**
   - **CLI 入口（`uv run python -m daemon.public_sandbox <subcmd>`）**：
     - `init`：初始化 `~/.agenthub/public_sandbox/` 与 `policy.md`。
     - `list`：列出 `drafts/` 待确认草稿与 `published/` 已生效公开文档。
     - `show-draft <name>`：查看草稿内容及硬规则扫描提示。
     - `publish <draft_name>`：本人确认将 `drafts/<name>` 发布到 `published/<name>` 并签名写入 `manifest.json`。
     - `write-public --name overview.md --file <path> / --text "..."`：本人直接写入/更新公开文档并登记 `manifest.json`。
     - `revoke <name>`：立即从 `published/` 撤下某份公开文档并更新 `manifest.json`。
   - **桌面 GUI 入口（`daemon/collector/gui.py` 扩展第 4 个标签页「4. 公开沙盒发布」）**：
     - 左侧列表切换查看：`待确认草稿 (drafts/)` 与 `已公开内容 (published/)` 及 `策展规则 (policy.md)`；
     - 右侧提供纯文本 Markdown 编辑器：非 CLI 成员（如 PM、运营、策划）无需开自动采集，直接粘贴周报或项目 FAQ，点击 **「脱敏检查并确认发布到公开沙盒」** 即可一键写入 `published/`，或点击 **「撤下此公开文档」** 即时停止对外可见。

### 3.3 只读公开内容加载器（严校验 `manifest.json`）
```python
def read_published_sandbox_context(
    sandbox_dir: Optional[str | Path] = None,
    max_chars: int = 4000,
) -> str:
```
- 仅遍历 `<sandbox_dir>/published/*.md`；
- 校验文件位于 `published/` 真实解析路径内（`resolve()` 防符号链接逃逸指向主工作区或 `~/.ssh`！）且登记在 `manifest.json` 中（且内容 `sha256` 与确认时一致，防止未确认文件混入）；
- 按更新时间倒序拼接并截断至 `max_chars`，返回前再次过一遍 `redact_sensitive_text` + 路径脱敏。

---

## 4. 锁死 `work_ledger.py` 与 `summarizer.py` 的同事读取边界（Spec §3.6）

### 4.1 `daemon/work_ledger.py`：`load_recent_ledger_context` 重构
严格实现总纲 §3.4 契约：
- 归一化 `scope`：
  - 当 `scope in ("owner", "owner_private")` 时：保持主人本人读取 `ledger_dir` + `collector_dir`（全量 L2/L1/L0）的能力。
  - **当 `scope not in ("owner", "owner_private")`（即 `"colleague"`、`"colleague_public"` 或任何未知值，Fail-Closed）时**：
    - **立即短路，完全不访问 `ledger_dir`（不读 `active_tasks.md`、不读 `ledger/daily/*.md`），也完全不访问 `collector_dir/memory.db`！**
    - 唯一行为：调用 `read_published_sandbox_context(public_sandbox_dir, max_chars=max_chars)` 返回经本人确认的公开沙盒内容！

### 4.2 `daemon/collector/summarizer.py`：`build_context_bundle` 与 `answer_question` 重构
- 当用户在本地执行 `python -m daemon.collector --ask "..." --scope colleague`（或 GUI 切换「同事视角测试」）时：
  - `build_context_bundle(..., scope="colleague")` **严禁查询 `self.store.search_events` / `query_events`（L0 `events` 表）、严禁读取未发布的 `digests` 与 `project_cards`**！
  - 改为直接读取 `read_published_sandbox_context(self.config.public_sandbox_dir, max_chars=max_chars)`！
  - 若 `published/` 为空，`answer_question(..., scope="colleague")` 直接返回：`"当前公开沙盒（~/.agenthub/public_sandbox/published/）尚无本人确认发布的公开资料，同事视角无法读取任何本地未确认记录。"`——让主人在本地测试「同事视角」时能直观验证「未确认内容对同事 100% 不可见」！

---

## 5. 存量测试修正与新增单测清单

### 5.1 需同步修正的存量单测（`tests/test_collector.py`）
1. `tests/test_collector.py:183`：
   - 旧断言：`assert classify_initial_visibility(cwd=r"C:\app\repo", user_text="重构 collector 模块") == "public"`
   - 新断言：改为 `== "private"`（验证 Spec §3.6 默认全部 `private`）。
2. `tests/test_collector.py:567-572` & `:595-680`（`test_summarizer_...` 与 `test_agenthub_work_ledger_and_cli_adapter_integration`）：
   - 旧逻辑直接往 `memory.db` 插入 `visibility="public"` 的 L0 `ActivityEvent`，并断言 `scope="colleague"` 能查出 `OrderService`；
   - 新逻辑更新为：
     1. 验证即使 `memory.db` 与 `ledger/daily/` 有数据，在未确认发布到 `public_sandbox/published/` 前，`scope="colleague"` 返回空 / 读不到任何 L0 事件；
     2. 调用 `PublicSandboxManager` 将 `OrderService` 进展草稿确认发布至 `tmp_path / "public_sandbox"` 后，`load_recent_ledger_context(..., scope="colleague", public_sandbox_dir=...)` 能准确读出已确认公开内容，且依然读不到 `drafts/` 与私域 `memory.db` 内容！

### 5.2 新增 `tests/test_public_sandbox.py` 必测用例
1. `test_no_personal_keywords_in_source_code`：静态扫描 `daemon/` 下全部 `.py` 源码，断言不包含历史遗留的个人私有项目关键词。
2. `test_default_private_l0_and_colleague_zero_l0_access`：验证全部 10 类 Agent 采集器与 Git 采集器产出的 `ActivityEvent.visibility` 默认均为 `"private"`；`scope="colleague"` 时 `memory.db` 的 L0 查询结果为零暴露。
3. `test_draft_never_visible_until_owner_publishes`：自动策展生成 `drafts/2026-12-28.md` 后，`read_published_sandbox_context` 返回 `""`；执行 `publish("2026-12-28.md")` 后才可读；执行 `revoke("2026-12-28.md")` 后立即恢复不可读。
4. `test_symlink_and_unverified_file_blocked_in_published`：在 `published/` 内创建一个指向外部私密文件（如 `tmp_path / "secret.env"`）的符号链接，或直接塞入未登记 `manifest.json`（或篡改了哈希）的文件，验证 `read_published_sandbox_context` 严格跳过不读取！
5. `test_privacy_yaml_loading_and_hard_redaction`：配置自定义 `privacy.yaml`（含 `alias_map` 与 `hard_block_patterns`），验证生成草稿与直接手动发布时均自动完成代号替换、密钥擦除与本机路径脱敏。

### 5.3 交付前自检命令
```bash
uv run python -m py_compile daemon/public_sandbox.py daemon/work_ledger.py daemon/collector/privacy.py daemon/collector/config.py daemon/collector/summarizer.py daemon/collector/daemon_loop.py daemon/collector/gui.py
uv run pytest tests/test_collector.py tests/test_public_sandbox.py -v
```
