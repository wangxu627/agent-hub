import type { AuthMode, Participant, Room } from "../types";
import type { ThemeMode } from "../utils/pwa";

interface SidebarProps {
  wsConnected: boolean;
  rooms: Room[];
  currentRoomId: string;
  unreadMentions: Record<string, number>;
  authMode: AuthMode;
  currentUser: Participant | null;
  humans: Participant[];
  currentSenderId: string;
  activeSection: "chat" | "console";
  onlineConsoleAgentCount: number;
  themeMode: ThemeMode;
  onSwitchSection: (section: "chat" | "console") => void;
  onCycleTheme: () => void;
  onSelectRoom: (roomId: string) => void;
  onOpenJoinModal: () => void;
  onOpenRoomModal: () => void;
  onAddHumanDev: () => void;
  onOpenAdminModal: () => void;
  onLogout: () => void;
  onChangeSender: (senderId: string) => void;
}

const THEME_LABELS: Record<ThemeMode, string> = {
  system: "◐ 自动",
  light: "☀ 浅色",
  dark: "☾ 深色",
};

export function Sidebar({
  wsConnected,
  rooms,
  currentRoomId,
  unreadMentions,
  authMode,
  currentUser,
  humans,
  currentSenderId,
  activeSection,
  onlineConsoleAgentCount,
  themeMode,
  onSwitchSection,
  onCycleTheme,
  onSelectRoom,
  onOpenJoinModal,
  onOpenRoomModal,
  onAddHumanDev,
  onOpenAdminModal,
  onLogout,
  onChangeSender,
}: SidebarProps) {
  const isAdmin = authMode === "password" && Boolean(currentUser?.is_admin);
  const canSwitchIdentity = authMode === "dev" || isAdmin;

  return (
    <aside className="panel sidebar-panel">
      <div className="brand">
        <div className="brand-left">
          <div className="brand-logo">P</div>
          <h1>AgentHub</h1>
        </div>
        <span id="wsState" className={`conn-pill ${wsConnected ? "" : "offline"}`}>
          {wsConnected ? "实时在线" : "重连中"}
        </span>
      </div>

      <div className="sidebar-nav-pills" role="tablist" aria-label="主功能切换">
        <button
          type="button"
          role="tab"
          aria-selected={activeSection === "chat"}
          className={`sidebar-nav-pill ${activeSection === "chat" ? "active" : ""}`}
          onClick={() => onSwitchSection("chat")}
        >
          <span>💬 群聊协作</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeSection === "console"}
          className={`sidebar-nav-pill ${activeSection === "console" ? "active" : ""}`}
          onClick={() => onSwitchSection("console")}
        >
          <span>🧠 个人工作台</span>
          {onlineConsoleAgentCount > 0 && (
            <span className="nav-online-badge" title={`${onlineConsoleAgentCount} 个在线工作台助手`}>
              {onlineConsoleAgentCount}
            </span>
          )}
        </button>
      </div>

      <div className="section-header">
        <span>群聊频道</span>
        <div style={{ display: "flex", gap: "4px" }}>
          <button type="button" className="pill-btn" onClick={onOpenJoinModal}>
            邀请码
          </button>
          <button type="button" className="pill-btn" onClick={onOpenRoomModal}>
            + 新建
          </button>
        </div>
      </div>

      <div id="roomList" className="list" style={{ flex: 1 }}>
        {rooms.map((r) => {
          const unread = unreadMentions[r.id] || 0;
          const isActive = activeSection === "chat" && r.id === currentRoomId;
          return (
            <div
              key={r.id}
              className={`room-item ${isActive ? "active" : ""}`}
              onClick={() => onSelectRoom(r.id)}
            >
              <span className="room-hash">#</span>
              <span
                style={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {r.name}
              </span>
              {unread > 0 && <span className="unread-badge">@{unread}</span>}
            </div>
          );
        })}
      </div>

      <div className="sender-switcher">
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: "4px",
            flexWrap: "wrap",
          }}
        >
          <span id="identityHeaderLabel" style={{ color: "var(--muted)", fontWeight: 600 }}>
            当前登录身份
          </span>
          <div style={{ display: "flex", gap: "4px", alignItems: "center" }}>
            <button
              type="button"
              className="pill-btn"
              onClick={onCycleTheme}
              title="切换浅色 / 深色 / 跟随系统主题"
            >
              {THEME_LABELS[themeMode]}
            </button>
            {authMode === "dev" && (
              <button
                type="button"
                id="addHumanBtn"
                className="pill-btn"
                onClick={onAddHumanDev}
              >
                + 新用户
              </button>
            )}
            {isAdmin && (
              <button
                type="button"
                id="adminCreateUserBtn"
                className="pill-btn"
                onClick={onOpenAdminModal}
              >
                账号管理
              </button>
            )}
            {authMode === "password" && currentUser && (
              <button type="button" id="logoutBtn" className="pill-btn" onClick={onLogout}>
                退出
              </button>
            )}
          </div>
        </div>

        {authMode === "password" && currentUser && (
          <div id="authedUserBox" className="authed-user-box">
            {isAdmin
              ? `管理员: ${currentUser.display_name} (@${currentUser.handle})`
              : `${currentUser.display_name} (@${currentUser.handle})`}
          </div>
        )}

        {isAdmin && (
          <div
            id="adminSwitchLabel"
            style={{ marginTop: "7px", fontSize: "11px", color: "var(--muted)" }}
          >
            管理员代发 / 切换身份：
          </div>
        )}

        {canSwitchIdentity && (
          <select
            id="senderSelect"
            value={currentSenderId}
            onChange={(e) => onChangeSender(e.target.value)}
          >
            {humans.map((h) => (
              <option key={h.id} value={h.id}>
                {h.display_name} (@{h.handle})
              </option>
            ))}
          </select>
        )}
      </div>
    </aside>
  );
}
