export type MobileTabId = "chats" | "todo" | "console" | "me";

interface MobileTabBarProps {
  activeTab: MobileTabId;
  unreadMentionsCount: number;
  todoBadgeCount: number;
  onlineConsoleCount: number;
  onSelectTab: (tab: MobileTabId) => void;
}

export function MobileTabBar({
  activeTab,
  unreadMentionsCount,
  todoBadgeCount,
  onlineConsoleCount,
  onSelectTab,
}: MobileTabBarProps) {
  return (
    <nav className="mobile-tab-bar" aria-label="移动端主导航">
      <button
        type="button"
        className={`mobile-tab-item ${activeTab === "chats" ? "active" : ""}`}
        aria-current={activeTab === "chats" ? "page" : undefined}
        onClick={() => onSelectTab("chats")}
      >
        <span className="mobile-tab-icon-wrap">
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z" />
          </svg>
          {unreadMentionsCount > 0 && (
            <span className="mobile-tab-badge">
              {unreadMentionsCount > 99 ? "99+" : unreadMentionsCount}
            </span>
          )}
        </span>
        <span className="mobile-tab-label">消息</span>
      </button>

      <button
        type="button"
        className={`mobile-tab-item ${activeTab === "todo" ? "active" : ""}`}
        aria-current={activeTab === "todo" ? "page" : undefined}
        onClick={() => onSelectTab("todo")}
      >
        <span className="mobile-tab-icon-wrap">
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <rect x="3" y="4" width="18" height="16" rx="3" />
            <path d="M8 9h8" />
            <path d="M8 13h5" />
            <path d="M16 15l2 2 3-3" />
          </svg>
          {todoBadgeCount > 0 && (
            <span className="mobile-tab-badge">
              {todoBadgeCount > 99 ? "99+" : todoBadgeCount}
            </span>
          )}
        </span>
        <span className="mobile-tab-label">助手待办</span>
      </button>

      <button
        type="button"
        className={`mobile-tab-item ${activeTab === "console" ? "active" : ""}`}
        aria-current={activeTab === "console" ? "page" : undefined}
        onClick={() => onSelectTab("console")}
      >
        <span className="mobile-tab-icon-wrap">
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <rect x="4" y="4" width="16" height="16" rx="3" />
            <path d="M9 9h6v6H9z" />
            <path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 15h3M1 9h3M1 15h3" />
          </svg>
          {onlineConsoleCount > 0 && (
            <span className="mobile-tab-dot" title={`${onlineConsoleCount} 个工作台在线`} />
          )}
        </span>
        <span className="mobile-tab-label">工作台</span>
      </button>

      <button
        type="button"
        className={`mobile-tab-item ${activeTab === "me" ? "active" : ""}`}
        aria-current={activeTab === "me" ? "page" : undefined}
        onClick={() => onSelectTab("me")}
      >
        <span className="mobile-tab-icon-wrap">
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <circle cx="12" cy="8" r="4" />
            <path d="M4 20c0-3.8 3.6-6 8-6s8 2.2 8 6" />
          </svg>
        </span>
        <span className="mobile-tab-label">我的</span>
      </button>
    </nav>
  );
}
