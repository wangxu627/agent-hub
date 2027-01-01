# WP-1 开发技术规格：Hub 服务端全链路鉴权、按归属/房间过滤与可靠投递

> **所属任务包**：WP-1（可与 WP-2、WP-3 并行开发）  
> **前置必读**：[00_MASTER_OVERVIEW_AND_CONTRACTS.md](./00_MASTER_OVERVIEW_AND_CONTRACTS.md) · [../AGENTHUB_SECURITY_DEV_SPEC.md](../AGENTHUB_SECURITY_DEV_SPEC.md)  
> **代码基线**：`main @ 2dbe12f`  
> **独占文件归属**：
> - 修改：`server/db.py`、`server/app.py`、`server/team_todo.py`、`server/todo_cli.py`、`web/src/**`（及构建产物 `web/dist/**`）
> - 测试：修改 `tests/test_phase2.py`、`tests/test_team_todo.py`；新增 `tests/test_security_server.py`
> - **禁改边界**：严禁修改 `daemon/**`。

---

## 1. 本任务包解决的安全问题（对齐 Spec §2, §3.1, §3.4, §3.5, §6）

核对 `main @ 2dbe12f` 源码，当前服务端存在以下严重安全与可靠性漏洞，必须在本任务包全部闭环：

1. **`dev` 模式任意冒充主人（Spec §3.1）**：`server/app.py:424, 553, 829, 938` 在 `auth_mode="dev"` 下允许未登录客户端自填任意 `sender_id`（如 `"user-owner"`），直接获取主人全权限。
2. **敏感查询与房间接口裸奔（Spec §3.4）**：
   - `GET /api/audit-logs`（`server/app.py:903`）无登录校验、无 `owner_id` 校验，任何人可读全站审计与 prompt/reply 预览。
   - `GET /api/tasks`（`server/app.py:834`）无登录校验、无 `owner_id` 校验。
   - `GET /api/bootstrap`（`server/app.py:447`）未登录即返回全量 `rooms` 与 `participants`。
   - `GET /api/rooms/{room_id}/messages`（`server/app.py:588`）、`PATCH /api/rooms/{room_id}`（`:623`）、`POST/DELETE /api/rooms/{room_id}/members`（`:634, 650`）无登录态与房间成员资格校验。
   - `POST /api/rooms/{room_id}/messages`（`:818`）与 `/ws/user` 的 `message.send`（`:922`）未校验发送者是否属于该 `room_id` 成员。
3. **WebSocket 全员无差别广播泄密（Spec §3.4）**：`ChatHub.user_sockets`（`server/app.py:50, 91`）仅保存裸 `WebSocketResponse`，将 `task.upsert`、`agent.progress`、`message.created` 推给所有在线浏览器。
4. **缺少房间受众 `audience` 元信息与 Bot 触发降级（Spec §2）**：`push_event_to_agent`（`server/app.py:203`）未告知 Daemon 当前房间是否有非主人成员，导致主人在多人群 `@Bot` 时无法做披露降级。
5. **Team Todo 免鉴权与身份可冒充（Spec §3.4）**：`server/team_todo.py` 默认不校验 AgentHub 登录会话或 Agent Token，任何人可读写全部任务、下载附件，且可自填 `actor="WX"` / `"Amoe"` 冒充他人认领或改单。
6. **权限撤销后残留执行（Spec §3.4, §7.10）**：用户被移出房间/删号/登出或 Agent 被移出群后，已建立的 WS 连接与重放队列未在执行/提交前二次校验权限。
7. **离线重放 50 条静默截断与重复投递无幂等（Spec §6）**：`replay_missed_messages`（`server/app.py:390`）写死 `limit=50`，超出部分永久漏掉；`messages` 表无 `idempotency_key` 防重。

---

## 2. 数据库层改造规格（`server/db.py`）

### 2.1 Schema 幂等迁移（`Database._init_schema`）
在保持旧库兼容（`PRAGMA table_info` 检查后 `ALTER TABLE` / `CREATE INDEX IF NOT EXISTS`）的前提下补充：
1. **`messages` 表新增幂等键列**：
   - `idempotency_key TEXT DEFAULT NULL`
   - 唯一索引：`CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency ON messages(sender_id, room_id, idempotency_key) WHERE idempotency_key IS NOT NULL;`
   - `append_message(..., idempotency_key: Optional[str] = None)`：若传入非空 `idempotency_key` 且已存在匹配的 `(sender_id, room_id, idempotency_key)` 记录，直接返回已有消息字典（附带 `"deduplicated": True` 标记供上层判断是否跳过重复广播），不递增 `seq`。
2. **`agent_summaries` 表新增来源字段（Spec §3.5）**：
   - `source TEXT DEFAULT ''`（仅接受 `'confirmed_public_sandbox'` 的摘要参与离线兜底）。

### 2.2 新增权限与范围查询方法
在 `Database` 类中新增以下方法：
- `is_room_member(room_id: str, participant_id: str) -> bool`：实时查询 `room_members` 表判断某用户或 Agent 当前是否在群内。
- `list_rooms_for_participant(participant_id: str) -> List[Dict[str, Any]]`：仅返回该成员已加入的房间列表（管理员除非加入该房间，常规列表也按成员关系返回，避免越权旁观私密小群）。
- `get_room_audience(room_id: str, owner_id: str) -> Dict[str, Any]`：
  - 查询该房间内所有 `participants`。
  - 计算 `has_non_owner: bool`：若房间成员为空（异常态）返回 `True`；若存在任何 `kind == 'human' and id != owner_id`，或存在任何 `kind == 'agent' and owner_id != owner_id`，返回 `True`；仅当房间内所有成员均为 `owner_id` 本人或其名下 Bot 时返回 `False`。
  - 返回 `{"room_id": room_id, "human_member_ids": [...], "has_non_owner": has_non_owner, "disclosure_scope": "colleague_public" if has_non_owner else "owner_private"}`。
- `delete_sessions_for_user(user_id: str) -> None`：用于删号、改密或强制登出时清理全部会话。

---

## 3. Hub 路由与鉴权改造规格（`server/app.py`）

### 3.1 身份认证与 `dev` 模式收敛（Spec §3.1）
1. 默认 `auth_mode` 保持 `"password"`。
2. **禁止裸 `dev` 任意冒充**：
   - 生产/团队部署通过环境变量 `AGENTHUB_ALLOW_DEV_AUTH=1` 显式门控才允许启用 `auth_mode="dev"`（若仅设 `AGENTHUB_AUTH_MODE=dev` 但未设 `AGENTHUB_ALLOW_DEV_AUTH=1` 且非单测显式传参，打印警告并强制使用 `"password"`；若单测通过 `create_app(..., auth_mode="dev")` 调用，也**必须绑定会话身份**，禁止客户端请求体通过自填 `sender_id` 切换为其他非绑定用户！）。
   - 具体规则：在 `_resolve_acting_human(user, requested_id)` 中：
     - 未认证请求（`user is None`）一律返回 `401 Unauthorized`（即使在 `dev` 模式下，也要求先调用登录或携带有效本地开发会话 Cookie，不再允许匿名请求自填 `"sender_id": "user-owner"` 直接发消息！）。
     - 已认证非管理员用户若传入 `requested_id != user["id"]`，一律返回 `403 Forbidden`。
     - **管理员说明**：管理员账号管理接口允许创建/重置密码/删号，但在群聊发言时也不应默认静默冒充其他成员触发他人 Bot 的 `owner` 档；若保留管理员代发测试能力，当 `authed_user.id != sender.id` 时，`push_event_to_agent` 计算 `caller.is_owner` 必须用**真实认证操作者 `authed_user.id == agent.owner_id`** 判定，防止任何人借 `sender_id` 拿他人本机 Daemon 的 `owner` 执行权限！

### 3.2 有状态的 WebSocket 用户连接池与定向推送（Spec §3.4）
将 `ChatHub.user_sockets: Set[web.WebSocketResponse]` 升级为：
```python
@dataclass
class UserSocketSession:
    ws: web.WebSocketResponse
    user_id: str
    session_token: str
    is_admin: bool = False
```
并实现三个精细化推送方法（每次发送前实时查库校验会话仍有效且仍在目标房间内）：
1. `send_to_user(user_id: str, payload: Dict[str, Any]) -> None`：
   - 校验该连接的 `session_token` 在 `db.get_user_session()` 中仍有效（若已登出或被删号，主动关闭该 WS 并移除）。
   - **用途**：`task.upsert` **只调用 `await hub.send_to_user(task["owner_id"], {"type": "task.upsert", "task": task})`**，严禁推给其他用户！
2. `broadcast_to_room(room_id: str, payload: Dict[str, Any]) -> None`：
   - 遍历 `user_sessions`，仅向当前 `db.is_room_member(room_id, sess.user_id) == True` 且会话未失效的连接发送。
   - **用途**：`message.created`、`agent.progress`、`agent.offline_queued` 全部改为调用 `broadcast_to_room(room_id, ...)`，严禁跨房间全站广播！
3. `broadcast_rooms_and_presence()`：
   - 对每个在线 `UserSocketSession`，按其 `db.list_rooms_for_participant(sess.user_id)` 下发其有权看到的 `rooms.snapshot`（且非成员房间隐藏 `invite_code`）。

### 3.3 HTTP 接口全量鉴权与归属校验表（Spec §3.4）

| 路由 | 改造要求 |
| :--- | :--- |
| `GET /api/bootstrap` | 未登录时返回 `{"auth_mode": resolved_auth_mode, "current_user": null, "rooms": [], "participants": [], "lan_ip": ...}`（HTTP 200，供前端弹出登录框，但**绝不泄露房间与成员列表**）；已登录时 `rooms` 仅返回 `db.list_rooms_for_participant(user["id"])`，`participants` 仅返回可见成员脱敏信息（不含 `token`、`password_hash`）。 |
| `GET /api/audit-logs` | **强制登录**（未登录 401）；若传入 `owner_id` 且 `owner_id != user["id"]` 返回 `403`；未传 `owner_id` 时强制限定 `owner_id = user["id"]`。 |
| `GET /api/tasks` | **强制登录**（未登录 401）；若传入 `owner_id` 且 `owner_id != user["id"]` 返回 `403`；强制限定 `owner_id = user["id"]`。 |
| `GET /api/rooms/{room_id}/messages` | **强制登录**（未登录 401）；校验 `db.is_room_member(room_id, user["id"])`，非本群成员返回 `403`（群不存在返回 `404`）。 |
| `POST /api/rooms/{room_id}/messages` & WS `message.send` | **强制登录**；校验 `db.is_room_member(room_id, sender["id"])`，非本群成员返回 `403` / WS `error` 事件。 |
| `PATCH /api/rooms/{room_id}`<br>`POST /api/rooms/{room_id}/members`<br>`DELETE /api/rooms/{room_id}/members/{pid}` | **强制登录**；校验操作者必须是该房间现有成员（或 `is_admin`），否则返回 `403`；移除成员后若该成员为在线 Agent 或人类，立即刷新其房间视图，后续该成员/Agent 对该房间的消息或提交一律拦截。 |
| `PUT /api/agents/{agent_id}/summary` | 校验 Agent Bearer Token 或归属人登录态；同时校验请求 JSON 中 `source == "confirmed_public_sandbox"`（若缺失或为旧版原始账本同步，返回 `400` 拒绝入库），且离线代答需显式开启环境变量 `AGENTHUB_ENABLE_OFFLINE_FALLBACK=1`（默认关闭）。 |

### 3.4 `push_event_to_agent` 受众计算、Bot 降级与撤销重验（Spec §2, §3.4）
1. 在 `push_event_to_agent(agent, message, is_replay)` 发送前，**二次查库校验**：
   - `fresh_agent = self.db.get_participant_by_id(agent["id"])` 仍存在；
   - `self.db.is_room_member(message["room_id"], agent["id"])` 仍为 `True`；
   - 触发者 `sender`（若为人类或 Agent）在消息产生及当前未处于被吊销越权状态。
2. 计算 `caller`：
   - **关键规则（Spec §2）**：只有当 `message["sender_kind"] == "human"` 且真实认证发送者 ID 等于 `fresh_agent["owner_id"]`（非空）时，`caller["is_owner"] = True`；若 `sender_kind == "agent"`（其他 Bot `@` 本 Bot），`caller["is_owner"]` **一律为 `False`**！
3. 计算并附带 `audience = self.db.get_room_audience(message["room_id"], fresh_agent["owner_id"])`（契约见总纲 §3.2）。
4. 在 `ws_agent_handler` 收到 Agent 上行的 `message.send`、`task.upsert`、`agent.progress` 时，**必须二次查库校验**：
   - `db.get_participant_by_id(agent["id"])` 仍存在（防删号/删 Bot 后长连接残留提交）；
   - `db.is_room_member(room_id, agent["id"])` 仍为 `True`（防 Bot 被踢出群后仍在队列中的任务把回复发回该群！不满足时丢弃并返回 `{"type": "error", "error": "agent no longer in room"}`）。

### 3.5 可靠重放与突破 50 条上限（Spec §6）
重写 `ChatHub.replay_missed_messages(agent, client_cursors)`（原 `server/app.py:380-401`）：
- 移除单次 `limit=50` 截断！改为 `while True` 分页循环（每批 `batch_size = 100`）：
  ```python
  cursor = max(server_cursor, client_cursor)
  while True:
      batch = self.db.get_messages(room_id, after_seq=cursor, limit=100)
      if not batch:
          break
      for msg in batch:
          cursor = int(msg["seq"])
          if self.should_trigger_agent(agent, msg, max_hops):
              ok = await self.push_event_to_agent(agent, msg, is_replay=True)
              if not ok:
                  return replayed  # 连接断开则停止，严禁跳过未成功推送的 seq！
              replayed += 1
          else:
              # 非触发消息仅当此前没有未确认的待处理触发消息时才可安全前移 server_cursor，
              # 或交由 Daemon 处理完触发消息后统一 message.ack 推进！
  ```
  > **注意陷阱**：旧代码在循环里对非触发消息直接调用 `self.db.set_agent_cursor(agent["id"], room_id, msg["seq"])`！如果 `seq=10` 是触发消息（正在异步执行尚未成功），而 `seq=11` 是非触发普通聊天，旧代码直接把 `server_cursor` 推到了 `11`——一旦 `seq=10` 执行失败重启，服务端认为游标已是 `11`，导致 `seq=10` 永久丢失！  
  > **正确实现**：仅在 `has_pending_trigger == False`（即本轮尚未遇到需推送的触发消息）时才前移前置非触发消息的 `server_cursor`；一旦遇到第一条 `should_trigger_agent == True` 的消息，后续 `server_cursor` 完全由 Daemon 处理成功后发送的 `message.ack` 推进！

---

## 4. Team Todo 真实身份绑定与项目/房间隔离（`server/team_todo.py` & `server/todo_cli.py`）

对齐 Spec §3.4：*“聊天历史、房间成员、任务板认领和附件，按实际身份与项目授权过滤。不能只靠前端隐藏，也不能共用一个可冒充的身份。”*

1. **统一鉴权解析器 `_authenticate_todo_actor(request)`**：
   在 `register_team_todo_routes` 中利用传入的 `hub`（及其 `hub.db`）校验请求身份，按优先级支持三种凭证：
   - **凭证 A（浏览器人类用户）**：读取 `agenthub_session` Cookie（或 `Authorization: Bearer sess_...`），通过 `hub.db.get_user_session(token)` 获取真实人类用户 `user`。绑定 `actor_id = user["id"]`、`actor_name = user["display_name"]`、`actor_handle = user["handle"]`、`actor_type = "human"`。
   - **凭证 B（已注册 Agent Bot）**：读取 `Authorization: Bearer agt_...`（或 `X-Todo-Token: agt_...`），通过 `hub.db.get_participant_by_token(token)` 获取真实 Agent。绑定 `actor_id = agent["id"]`、`actor_name = agent["display_name"]`、`actor_handle = agent["handle"]`、`actor_type = "agent"`。
   - **凭证 C（独立模式显式配置的静态 Token）**：若环境变量设置了非空 `TEAM_TODO_API_TOKEN` 且匹配，绑定为受信任 CLI Agent（仅当配置了该环境变量时生效）。
   - **未认证拒绝**：当挂载在 `password` 模式的 AgentHub 下时（`app["auth_mode"] == "password"`），除静态前端页面资源（`/todo/`, `/todo/app.js`, `/todo/styles.css` 供页面加载并提示未登录）及公开协议说明（`/todo/SKILL.md`, `/todo/llms.txt`）外，**所有 `/todo/api/*` 读写、SSE `/todo/api/events`、图片与附件下载接口均必须通过上述任一凭证认证，否则返回 `401 Unauthorized`**！
2. **禁止伪造 `actor` / `assignee`**：
   - 人类用户创建、编辑、评论、认领、完成任务时，`actor` 强制取服务端认证的 `user["display_name"]`（不再信任请求体自填的 `"WX"` 或 `"Amoe"` 字符串冒充他人；仅管理员或明确转交 `transfer` 时可指定目标成员）。
   - Agent 调用 `claim` / `claim-next` / `progress` / `complete` / `release` 时，`agentId` / `actor` 强制绑定认证 Agent 身份（若任务设置了 `targetAgent`，必须匹配认证 Agent 的 `handle` / `display_name` / `id` 才允许认领，否则返回 `403`）。
   - 非当前 `assignee` 的其他 Agent 或非授权用户尝试调用 `progress` / `complete` / `release` 修改他人已认领锁定的任务时，返回 `403` / `409`。
3. **按房间 / 项目可见性过滤（`roomId` 授权绑定）**：
   - 任务对象支持可选字段 `roomId`（默认为空表示全员公共看板任务；若指定了 `roomId`，如 `"dev-review"`，则查询列表 `/api/tasks`、`/api/state`、详情 `/api/tasks/{id}`、认领 `claim`/`claim-next`、SSE 推送及**图片/文件附件下载**均校验当前用户或 Agent（或其 `owner_id`）是否为该 `roomId` 成员，非成员过滤掉或返回 `403`！）。
4. **`server/todo_cli.py` 兼容增强**：
   - 支持环境变量 `AGENTHUB_TOKEN`（自动与 `TEAM_TODO_API_TOKEN` 等效作为 `Authorization: Bearer <token>` 发送），方便 Worker Agent 直接用自己的 `agt_xxx` Token 调用 `todo_cli`。

---

## 5. 前端最小适配规格（`web/src/`）

1. 检查 `web/src/App.tsx`：
   - 未登录态下 `api.bootstrap()` 返回空 `rooms`/`participants` 时，`AuthModal` 正常弹出；登录成功后 `handleAuthenticated` 重新调用 `bootstrap()` 加载该用户可见的房间、消息与待办。
   - 若用户点击打开 `/board`（Team Todo 浮层）时处于未登录态，先拦截提示登录。
2. 检查 `team-todo/app.js`：
   - 当 `/todo/api/state` 返回 `401` 时，在看板顶部友好提示「请先登录 AgentHub 后刷新访问看板」，并将当前操作人自动同步为 `/api/auth/me` 返回的真实登录用户名（替代写死的本地下拉伪造身份）。
3. 修改前端源码后执行：
   ```bash
   cd web && npm run build
   ```
   确保 `web/dist/` 构建通过且无 TypeScript 编译错误。

---

## 6. 存量测试更新与新增单测清单

### 6.1 需同步适配的存量单测
- `tests/test_phase2.py`：保留全部既有鉴权测试，补充验证未登录访问 `/api/audit-logs`、`/api/tasks`、`/api/rooms/general/messages` 均返回 `401`，且用户 A 访问用户 B 的 `/api/audit-logs?owner_id=...` 与 `/api/tasks?owner_id=...` 返回 `403`。
- `tests/test_team_todo.py`：若测试使用 `create_app(..., auth_mode="password")`，为客户端登录或显式设置测试 Token / 会话；同时保留独立测试覆盖认证通过后的全部看板流转。

### 6.2 新增 `tests/test_security_server.py` 必测用例
1. `test_unauth_endpoints_blocked`：未登录请求 `/api/tasks`、`/api/audit-logs`、`/api/rooms/general/messages`、`PATCH /api/rooms/general`、`/todo/api/tasks`、`/todo/api/state` 全部返回 `401`；`/api/bootstrap` 未登录时 `rooms == []` 且 `participants == []`。
2. `test_cross_user_isolation_and_room_scoping`：
   - 用户 A 创建私有房间 `secret-room`（未拉用户 B）；
   - 用户 B 请求 `GET /api/rooms/secret-room/messages` 或发消息返回 `403`；
   - 用户 B 的 WebSocket **收不到** `secret-room` 的 `message.created` 和 `agent.progress`；
   - 归属用户 A 的 `task.upsert` **只推给**用户 A 的 WebSocket，用户 B 的 WebSocket 收不到。
3. `test_audience_scope_and_bot_caller_downgrade`：
   - 单人私聊房间（仅主人 + 主人的 Bot）发言时，`push_event_to_agent` 载荷 `audience.has_non_owner is False`、`disclosure_scope == "owner_private"`；
   - 多人群（主人 + 同事 Alice + 主人的 Bot）主人本人发言时，`caller.is_owner is True`，但 `audience.has_non_owner is True`、`disclosure_scope == "colleague_public"`；
   - 另一个 Bot `@主人的Bot` 时，`caller.is_owner is False`。
4. `test_permission_revocation_recheck`：
   - 将某在线 Agent 移出 `secret-room` 后，该 Agent 通过既有 WS 发送 `message.send(room_id="secret-room")` 被拒绝且不落库；
   - 用户登出或被管理员删除后，其既有 `/ws/user` 连接不再收到消息且无法发消息。
5. `test_replay_over_50_messages_and_idempotency`：
   - Agent 离线期间连续产生 125 条 `@Agent` 消息，重连后 `replay_missed_messages` 完整重放全部 125 条（不丢第 51~125 条）；
   - 若中间第 10 条是触发消息、第 11~20 条是普通非触发消息，在 Daemon 发送 `seq>=10` 的 `message.ack` 前，`server_cursor` 不会越过 `10`；
   - Daemon 用相同 `idempotency_key` 发送两次 `message.send`，数据库只生成 1 条消息。
6. `test_team_todo_auth_and_attachment_access_control`：
   - 未登录下载 `/todo/api/tasks/{id}/attachments/{att}` 返回 `401`；
   - 登录用户 A 认领任务时即使 body 伪造 `"actor": "User B"`，服务端实际记录的 `createdBy`/`actor` 仍为 User A；
   - 绑定私有 `roomId` 的任务与附件对非房间成员返回 `403`。

### 6.3 交付前自检命令
```bash
uv run python -m py_compile server/db.py server/app.py server/team_todo.py server/todo_cli.py
cd web && npm run build && cd ..
uv run pytest tests/test_phase2.py tests/test_team_todo.py tests/test_side_service.py tests/test_security_server.py -v
```
