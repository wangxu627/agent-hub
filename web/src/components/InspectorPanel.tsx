import type { AuditLogItem, AuthMode, Participant, Room, TaskItem } from "../types";
import { avatarSvgFor, mascotSvg } from "../utils/avatars";

interface InspectorPanelProps {
  tab: "members" | "review";
  onSwitchTab: (tab: "members" | "review") => void;
  room: Room | undefined;
  roomMembers: Participant[];
  authMode: AuthMode;
  currentUser: Participant | null;
  currentSenderId: string;
  tasks: TaskItem[];
  auditLogs: AuditLogItem[];
  isDrawer?: boolean;
  onCloseDrawer?: () => void;
  onInsertMention: (name: string) => void;
  onOpenInviteMembers: () => void;
  onOpenAgentModal: () => void;
  onShowAgentCommand: (agentId: string) => void;
  onDeleteAgent: (agentId: string, name: string) => void;
  onUpdateTriggerMode: (agentId: string, mode: string) => void;
  onUpdateRoomHops: (hops: number) => void;
  onOpenAdminSetPassword: (userId: string) => void;
  onRefreshTasks: () => void;
  onDecideTask: (taskId: string, status: "accepted" | "rejected") => void;
  onLoadAuditLogs: () => void;
}

const TASK_STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  pre_processing: "预处理中",
  waiting_owner: "待我审阅",
  accepted: "已采纳",
  rejected: "已驳回",
};

export function InspectorPanel({
  tab,
  onSwitchTab,
  room,
  roomMembers,
  authMode,
  currentUser,
  currentSenderId,
  tasks,
  auditLogs,
  isDrawer = false,
  onCloseDrawer,
  onInsertMention,
  onOpenInviteMembers,
  onOpenAgentModal,
  onShowAgentCommand,
  onDeleteAgent,
  onUpdateTriggerMode,
  onUpdateRoomHops,
  onOpenAdminSetPassword,
  onRefreshTasks,
  onDecideTask,
  onLoadAuditLogs,
}: InspectorPanelProps) {
  const humans = roomMembers.filter((m) => m.kind === "human");
  const agents = roomMembers.filter((m) => m.kind === "agent");
  const isAdmin = authMode === "password" && Boolean(currentUser?.is_admin);
  const myTasks = tasks.filter((t) => t.owner_id === currentSenderId);
  const waitingCount = myTasks.filter((t) => t.status === "waiting_owner").length;

  return (
    <aside className={`panel inspector-panel ${isDrawer ? "inspector-drawer-panel" : ""}`}>
      <div className="brand">
        <h1 style={{ fontSize: "15px" }}>协作面板</h1>
        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span className="conn-pill">零轮询</span>
          {isDrawer && onCloseDrawer && (
            <button
              type="button"
              className="avatar-popup-close"
              onClick={onCloseDrawer}
              aria-label="关闭协作面板"
            >
              ×
            </button>
          )}
        </div>
      </div>

      <div className="inspector-tabs">
        <button
          type="button"
          id="tabMembersBtn"
          className={`inspector-tab ${tab === "members" ? "active" : ""}`}
          onClick={() => onSwitchTab("members")}
        >
          成员与 Bots
        </button>
        <button
          type="button"
          id="tabReviewBtn"
          className={`inspector-tab ${tab === "review" ? "active" : ""}`}
          onClick={() => onSwitchTab("review")}
        >
          <span>待我审阅</span>
          {waitingCount > 0 && (
            <span id="reviewBadge" className="tab-badge">
              {waitingCount}
            </span>
          )}
        </button>
      </div>

      {tab === "members" ? (
        <div id="membersPane" className="inspector-body">
          <div className="card">
            <div className="card-head">
              <h3>本群人类成员</h3>
              <button type="button" className="pill-btn" onClick={onOpenInviteMembers}>
                管理
              </button>
            </div>
            <div id="inspectorHumans">
              {humans.length === 0 ? (
                <div className="meta-small">暂无人类成员</div>
              ) : (
                humans.map((h) => (
                  <div
                    key={h.id}
                    className="agent-row"
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "6px",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: "8px",
                        cursor: "pointer",
                        minWidth: 0,
                      }}
                      onClick={() => onInsertMention(h.display_name)}
                    >
                      <div
                        className="mascot-wrap"
                        style={{ width: "26px", height: "26px", borderRadius: "8px" }}
                        dangerouslySetInnerHTML={{ __html: mascotSvg(h.handle, "human") }}
                      />
                      <div style={{ minWidth: 0 }}>
                        <strong
                          style={{
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {h.display_name}
                        </strong>
                        {isAdmin && h.has_password === false && (
                          <span className="owner-tag warn-tag" style={{ marginLeft: "4px" }}>
                            未设密码
                          </span>
                        )}
                      </div>
                    </div>
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: "4px",
                        flexShrink: 0,
                      }}
                    >
                      {isAdmin && (
                        <button
                          type="button"
                          className="pill-btn"
                          style={{ padding: "2px 7px", fontSize: "11px" }}
                          onClick={() => onOpenAdminSetPassword(h.id)}
                        >
                          {h.has_password === false ? "设密码" : "改密码"}
                        </button>
                      )}
                      <button
                        type="button"
                        className="pill-btn"
                        onClick={() => onInsertMention(h.display_name)}
                      >
                        @TA
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="card">
            <div className="card-head">
              <h3>本群 AI Agent Bots</h3>
              <button type="button" className="pill-btn" onClick={onOpenAgentModal}>
                + 注册 Bot
              </button>
            </div>
            <div className="meta-small" style={{ marginBottom: "6px" }}>
              支持 Claude / Codex / agy / omp / mcode / CodeBuddy，空闲{" "}
              <span className="marker">零 Token</span>。
            </div>
            <div id="inspectorAgents">
              {agents.length === 0 ? (
                <div className="meta-small">
                  本群还没有 Agent，点右上角「+ 注册 Bot」添加一个。
                </div>
              ) : (
                agents.map((a) => (
                  <div key={a.id} className="agent-row">
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        gap: "6px",
                      }}
                    >
                      <div
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: "7px",
                          cursor: "pointer",
                          minWidth: 0,
                        }}
                        title={`点击 @${a.display_name}`}
                        onClick={() => onInsertMention(a.display_name)}
                      >
                        <div
                          className="mascot-wrap"
                          style={{ width: "26px", height: "26px", borderRadius: "8px" }}
                          dangerouslySetInnerHTML={{
                            __html: avatarSvgFor(a, "agent", `${a.display_name} ${a.handle}`),
                          }}
                        />
                        <strong
                          style={{
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {a.display_name}
                        </strong>
                      </div>
                      <div
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: "4px",
                          flexShrink: 0,
                        }}
                      >
                        <span
                          style={{
                            color: a.online ? "var(--green)" : "var(--muted)",
                            fontSize: "11px",
                            fontWeight: 600,
                            marginRight: "2px",
                          }}
                        >
                          ● {a.status === "thinking" ? "思考中" : a.online ? "在线" : "离线"}
                        </span>
                        <button
                          type="button"
                          className="pill-btn"
                          style={{ padding: "2px 7px", fontSize: "11px" }}
                          onClick={() => onShowAgentCommand(a.id)}
                        >
                          命令
                        </button>
                        <button
                          type="button"
                          className="pill-btn danger-pill"
                          style={{ padding: "2px 7px", fontSize: "11px" }}
                          onClick={() => onDeleteAgent(a.id, a.display_name)}
                        >
                          删除
                        </button>
                      </div>
                    </div>
                    <div
                      className="meta-small"
                      style={{
                        marginTop: "4px",
                        display: "flex",
                        gap: "6px",
                        alignItems: "center",
                        flexWrap: "wrap",
                      }}
                    >
                      <span className="owner-tag">归属: {a.owner_name || "群主"}</span>
                    </div>
                    <select
                      value={a.trigger_mode || "mention"}
                      onChange={(e) => onUpdateTriggerMode(a.id, e.target.value)}
                    >
                      <option value="mention">唤醒策略：仅 @提及</option>
                      <option value="human_only">唤醒策略：仅人类消息</option>
                      <option value="all">唤醒策略：全部消息</option>
                    </select>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="card">
            <div className="card-head">
              <h3>防死循环设置</h3>
            </div>
            <div
              className="meta-small"
              style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}
            >
              <span>Agent 连续接力最大跳数</span>
              <select
                id="maxHopsSelect"
                value={String(room?.max_agent_hops || 4)}
                onChange={(e) => onUpdateRoomHops(Number(e.target.value))}
                style={{
                  padding: "3px 7px",
                  borderRadius: "8px",
                  border: "1px solid var(--border-strong)",
                  background: "var(--surface-soft)",
                  color: "var(--text)",
                }}
              >
                <option value="2">2</option>
                <option value="4">4</option>
                <option value="6">6</option>
                <option value="8">8</option>
              </select>
            </div>
          </div>
        </div>
      ) : (
        <div id="reviewPane" className="inspector-body">
          <div className="card">
            <div className="card-head">
              <h3>待我审阅的预处理任务</h3>
              <button type="button" className="pill-btn" onClick={onRefreshTasks}>
                刷新
              </button>
            </div>
            <div className="meta-small" style={{ marginBottom: "8px" }}>
              同事派单由数字替身预处理完成后汇总至此，待你一键拍板。
            </div>
            <div
              id="reviewTasksList"
              style={{ display: "flex", flexDirection: "column", gap: "10px" }}
            >
              {myTasks.length === 0 ? (
                <div className="meta-small">暂无待审阅或已处理的任务单。</div>
              ) : (
                myTasks.map((t) => (
                  <div key={t.id} className="task-card">
                    <div className="task-card-head">
                      <div className="task-title">{t.title}</div>
                      <span className={`task-status ${t.status}`}>
                        {TASK_STATUS_LABEL[t.status] || t.status}
                      </span>
                    </div>
                    <div className="meta-small">
                      发起人: <strong>{t.requester_name || t.requester_id || "同事"}</strong> ·
                      替身: {t.assignee_name || t.assignee_agent_id || "-"}
                    </div>
                    {t.summary && <div className="task-summary">{t.summary}</div>}
                    {t.artifact_ref && (
                      <div className="task-artifact">产物: {t.artifact_ref}</div>
                    )}
                    {t.status === "waiting_owner" && (
                      <div className="task-actions">
                        <button
                          type="button"
                          className="btn-reject"
                          onClick={() => onDecideTask(t.id, "rejected")}
                        >
                          驳回
                        </button>
                        <button
                          type="button"
                          className="btn-accept"
                          onClick={() => onDecideTask(t.id, "accepted")}
                        >
                          采纳
                        </button>
                      </div>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="card">
            <div className="card-head">
              <h3>近期替身审计记录</h3>
              <button type="button" className="pill-btn" onClick={onLoadAuditLogs}>
                查看
              </button>
            </div>
            <div id="auditLogsList" className="meta-small">
              {auditLogs.length === 0 ? (
                "点击「查看」加载最近交互记录（或暂无记录）。"
              ) : (
                auditLogs.slice(0, 10).map((l) => (
                  <div
                    key={l.id}
                    style={{ padding: "6px 0", borderTop: "1px solid var(--border)" }}
                  >
                    <div>
                      <strong>{l.caller_name || l.caller_id}</strong> →{" "}
                      {l.agent_name || l.agent_id}{" "}
                      <span className="owner-tag">{l.permission_tier}</span>
                    </div>
                    <div className="meta-small">
                      {(l.prompt_preview || "").slice(0, 80)} ({l.duration_ms || 0}ms)
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </aside>
  );
}
