import { useState } from "react";
import type { AuthMode, Participant, Room } from "../types";
import { avatarSvgFor, mascotSvg } from "../utils/avatars";
import { getAgentStatusBadge } from "../utils/commands";

interface RoomInfoSheetProps {
  open: boolean;
  room: Room | undefined;
  roomMembers: Participant[];
  authMode: AuthMode;
  currentUser: Participant | null;
  onClose: () => void;
  onInsertMention: (name: string) => void;
  onCopyInviteCode: () => void;
  onOpenInviteMembers: () => void;
  onOpenAgentModal: () => void;
  onShowAgentCommand: (agentId: string) => void;
  onDeleteAgent: (agentId: string, name: string) => void;
  onUpdateTriggerMode: (agentId: string, mode: string) => void;
  onUpdateRoomHops: (hops: number) => void;
  onOpenAdminSetPassword: (userId: string) => void;
}

export function RoomInfoSheet({
  open,
  room,
  roomMembers,
  authMode,
  currentUser,
  onClose,
  onInsertMention,
  onCopyInviteCode,
  onOpenInviteMembers,
  onOpenAgentModal,
  onShowAgentCommand,
  onDeleteAgent,
  onUpdateTriggerMode,
  onUpdateRoomHops,
  onOpenAdminSetPassword,
}: RoomInfoSheetProps) {
  const [tab, setTab] = useState<"members" | "settings">("members");

  if (!open) return null;

  const humans = roomMembers.filter((m) => m.kind === "human");
  const agents = roomMembers.filter((m) => m.kind === "agent");
  const isAdmin = authMode === "password" && Boolean(currentUser?.is_admin);

  const handleMentionAndClose = (name: string) => {
    onInsertMention(name);
    onClose();
  };

  return (
    <div
      className="modal-backdrop open"
      style={{ zIndex: 70 }}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="modal room-info-sheet" role="dialog" aria-modal="true" aria-label="群详情">
        <div className="sheet-handle" />
        <div className="avatar-popup-head" style={{ marginBottom: "10px" }}>
          <div style={{ minWidth: 0 }}>
            <h4 style={{ margin: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              # {room?.name || "群聊详情"}
            </h4>
            <div className="meta-small">
              {humans.length} 位用户 · {agents.length} 个 Agent
            </div>
          </div>
          <button
            type="button"
            className="avatar-popup-close"
            onClick={onClose}
            aria-label="关闭群详情"
          >
            ×
          </button>
        </div>

        <div className="segmented-control" style={{ marginBottom: "12px" }}>
          <button
            type="button"
            className={`segmented-btn ${tab === "members" ? "active" : ""}`}
            onClick={() => setTab("members")}
          >
            成员与 Bots
          </button>
          <button
            type="button"
            className={`segmented-btn ${tab === "settings" ? "active" : ""}`}
            onClick={() => setTab("settings")}
          >
            群设置
          </button>
        </div>

        {tab === "members" ? (
          <div className="sheet-scroll-content">
            <div className="card" style={{ marginBottom: "10px" }}>
              <div className="card-head">
                <h3>本群人类成员 ({humans.length})</h3>
                <button
                  type="button"
                  className="pill-btn"
                  onClick={() => {
                    onClose();
                    onOpenInviteMembers();
                  }}
                >
                  + 拉人入群
                </button>
              </div>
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
                      gap: "8px",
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
                      onClick={() => handleMentionAndClose(h.display_name)}
                    >
                      <div
                        className="mascot-wrap"
                        style={{ width: "28px", height: "28px", borderRadius: "8px" }}
                        dangerouslySetInnerHTML={{ __html: mascotSvg(h.handle, "human") }}
                      />
                      <div style={{ minWidth: 0 }}>
                        <strong
                          style={{
                            display: "block",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {h.display_name}
                        </strong>
                        <span className="meta-small">@{h.handle}</span>
                      </div>
                    </div>
                    <div style={{ display: "flex", gap: "6px", flexShrink: 0 }}>
                      {isAdmin && (
                        <button
                          type="button"
                          className="pill-btn"
                          onClick={() => {
                            onClose();
                            onOpenAdminSetPassword(h.id);
                          }}
                        >
                          {h.has_password === false ? "设密码" : "改密码"}
                        </button>
                      )}
                      <button
                        type="button"
                        className="pill-btn"
                        onClick={() => handleMentionAndClose(h.display_name)}
                      >
                        @TA
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>

            <div className="card">
              <div className="card-head">
                <h3>本群 AI Agent Bots ({agents.length})</h3>
                <button
                  type="button"
                  className="pill-btn"
                  onClick={() => {
                    onClose();
                    onOpenAgentModal();
                  }}
                >
                  + 注册 Bot
                </button>
              </div>
              {agents.length === 0 ? (
                <div className="meta-small">本群还没有 Agent，点击上方「+ 注册 Bot」添加。</div>
              ) : (
                agents.map((a) => {
                  const badge = getAgentStatusBadge(a);
                  return (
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
                            gap: "8px",
                            cursor: "pointer",
                            minWidth: 0,
                          }}
                          onClick={() => handleMentionAndClose(a.display_name)}
                        >
                          <div
                            className="mascot-wrap"
                            style={{ width: "28px", height: "28px", borderRadius: "8px" }}
                            dangerouslySetInnerHTML={{
                              __html: avatarSvgFor(a, "agent", `${a.display_name} ${a.handle}`),
                            }}
                          />
                          <div style={{ minWidth: 0 }}>
                            <strong
                              style={{
                                display: "block",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {a.display_name}
                            </strong>
                            <div
                              style={{
                                display: "flex",
                                alignItems: "center",
                                gap: "6px",
                                flexWrap: "wrap",
                                marginTop: "2px",
                              }}
                            >
                              <span className={`agent-status-badge ${badge.state}`}>
                                {badge.label}
                              </span>
                              <span className="meta-small">归属 {a.owner_name || "群主"}</span>
                            </div>
                          </div>
                        </div>
                        <button
                          type="button"
                          className="pill-btn"
                          onClick={() => handleMentionAndClose(a.display_name)}
                        >
                          @TA
                        </button>
                      </div>
                      <div
                        style={{
                          display: "flex",
                          gap: "6px",
                          marginTop: "8px",
                          alignItems: "center",
                        }}
                      >
                        <select
                          style={{ marginTop: 0, flex: 1 }}
                          value={a.trigger_mode || "mention"}
                          onChange={(e) => onUpdateTriggerMode(a.id, e.target.value)}
                        >
                          <option value="mention">仅 @提及唤醒</option>
                          <option value="human_only">仅人类消息唤醒</option>
                          <option value="all">全部消息唤醒</option>
                        </select>
                        <button
                          type="button"
                          className="pill-btn"
                          onClick={() => {
                            onClose();
                            onShowAgentCommand(a.id);
                          }}
                        >
                          接入
                        </button>
                        <button
                          type="button"
                          className="pill-btn danger-pill"
                          onClick={() => onDeleteAgent(a.id, a.display_name)}
                        >
                          删除
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        ) : (
          <div className="sheet-scroll-content me-stack">
            <div className="card me-stack">
              <div className="card-head" style={{ marginBottom: 0 }}>
                <h3>群组邀请码</h3>
                <button type="button" className="pill-btn" onClick={onCopyInviteCode}>
                  一键复制
                </button>
              </div>
              <div className="invite-code-box">
                <span>{room?.invite_code || "-"}</span>
              </div>
              {room?.description && (
                <div className="meta-small">群简介：{room.description}</div>
              )}
              <button
                type="button"
                className="btn-black"
                style={{ width: "100%" }}
                onClick={() => {
                  onClose();
                  onOpenInviteMembers();
                }}
              >
                + 邀请成员或 Bot 入群
              </button>
            </div>

            <div className="card me-stack">
              <div className="card-head" style={{ marginBottom: 0 }}>
                <h3>防死循环设置</h3>
              </div>
              <div className="field" style={{ marginBottom: 0 }}>
                <label>Agent 连续接力最大跳数 (max_agent_hops)</label>
                <select
                  value={String(room?.max_agent_hops || 4)}
                  onChange={(e) => onUpdateRoomHops(Number(e.target.value))}
                >
                  <option value="2">2 跳</option>
                  <option value="4">4 跳（默认）</option>
                  <option value="6">6 跳</option>
                  <option value="8">8 跳</option>
                </select>
              </div>
            </div>

            <div className="card me-stack">
              <div className="card-head" style={{ marginBottom: 0 }}>
                <h3>我的 Bot 快捷管理</h3>
              </div>
              <div className="meta-small">
                快速注册新的 AI Agent（Claude / CodeBuddy / Codex / agy / Grok / Muse 或 Webhook 在线 Bot）并加入当前群聊。
              </div>
              <button
                type="button"
                className="pill-btn"
                style={{ width: "100%", padding: "9px 14px" }}
                onClick={() => {
                  onClose();
                  onOpenAgentModal();
                }}
              >
                + 注册新 Bot
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
