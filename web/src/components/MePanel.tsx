import { useState } from "react";
import type { AuthMode, Participant } from "../types";
import { api } from "../utils/api";
import { mascotSvg } from "../utils/avatars";
import type { FontScale, ThemeMode } from "../utils/pwa";

interface MePanelProps {
  wsConnected: boolean;
  authMode: AuthMode;
  currentUser: Participant | null;
  actingUser: Participant | undefined;
  humans: Participant[];
  currentSenderId: string;
  notifyPermission: NotificationPermission | "unsupported";
  soundEnabled: boolean;
  themeMode: ThemeMode;
  fontScale: FontScale;
  isStandalone: boolean;
  canInstallPwa: boolean;
  isIosSafariBrowser: boolean;
  onRequestNotify: () => void;
  onToggleSound: (enabled: boolean) => void;
  onChangeTheme: (mode: ThemeMode) => void;
  onChangeFontScale: (scale: FontScale) => void;
  onInstallPwa: () => void;
  onOpenAdminModal: () => void;
  onAddHumanDev: () => void;
  onChangeSender: (senderId: string) => void;
  onLogout: () => void;
  onToast: (title: string, body: string) => void;
}

export function MePanel({
  wsConnected,
  authMode,
  currentUser,
  actingUser,
  humans,
  currentSenderId,
  notifyPermission,
  soundEnabled,
  themeMode,
  fontScale,
  isStandalone,
  canInstallPwa,
  isIosSafariBrowser,
  onRequestNotify,
  onToggleSound,
  onChangeTheme,
  onChangeFontScale,
  onInstallPwa,
  onOpenAdminModal,
  onAddHumanDev,
  onChangeSender,
  onLogout,
  onToast,
}: MePanelProps) {
  const [pwOpen, setPwOpen] = useState(false);
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [pwError, setPwError] = useState("");
  const [pwSaving, setPwSaving] = useState(false);

  const profileUser = currentUser || actingUser;
  const isAdmin = authMode === "password" && Boolean(currentUser?.is_admin);
  const canSwitchIdentity = authMode === "dev" || isAdmin;

  let notifyStatusLabel = "点击开启";
  if (notifyPermission === "granted") notifyStatusLabel = "已开启";
  else if (notifyPermission === "denied") notifyStatusLabel = "已被拦截";
  else if (notifyPermission === "unsupported") notifyStatusLabel = "不支持";

  const handleChangePassword = async () => {
    setPwError("");
    if (!oldPassword || !newPassword) {
      setPwError("请输入当前密码与新密码");
      return;
    }
    if (newPassword.length < 4) {
      setPwError("新密码长度至少为 4 位");
      return;
    }
    if (newPassword !== confirmPassword) {
      setPwError("两次输入的新密码不一致");
      return;
    }
    setPwSaving(true);
    try {
      await api.changePassword(oldPassword, newPassword);
      setOldPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setPwOpen(false);
      onToast("密码已修改", "下次登录请使用新密码");
    } catch (err) {
      setPwError(err instanceof Error ? err.message : "修改密码失败");
    } finally {
      setPwSaving(false);
    }
  };

  return (
    <section className="mobile-view-panel">
      <header className="mobile-top-bar">
        <div className="mobile-top-title-group">
          <h2 className="mobile-top-title">我的</h2>
        </div>
        <span className={`conn-pill ${wsConnected ? "" : "offline"}`}>
          {wsConnected ? "实时在线" : "重连中"}
        </span>
      </header>

      <div className="mobile-scroll-body">
        {/* Profile Card */}
        <div className="card me-profile-card">
          <div
            className="mascot-wrap me-avatar"
            dangerouslySetInnerHTML={{
              __html: mascotSvg(profileUser?.handle || "me", "human"),
            }}
          />
          <div className="me-profile-info">
            <div className="me-profile-name-row">
              <strong>{profileUser?.display_name || "未登录"}</strong>
              {isAdmin ? (
                <span className="tag">管理员</span>
              ) : authMode === "dev" ? (
                <span className="tag hop">开发模式</span>
              ) : (
                <span className="tag human">成员</span>
              )}
            </div>
            <div className="meta-small">@{profileUser?.handle || "-"}</div>
          </div>
        </div>

        {/* PWA Install Guide Card */}
        <div className="card">
          <div className="card-head">
            <h3>安装到主屏幕 (PWA)</h3>
            {isStandalone && <span className="conn-pill">独立 App 运行中</span>}
          </div>
          {isStandalone ? (
            <div className="meta-small">
              已作为独立 App 运行，支持全屏沉浸体验、主屏幕未读角标与消息通知直达群聊。
            </div>
          ) : canInstallPwa ? (
            <div className="me-stack">
              <div className="meta-small">
                将 AgentHub 安装到桌面/主屏幕，获得类原生全屏聊天与后台提醒体验。
              </div>
              <button
                type="button"
                className="btn-black"
                style={{ width: "100%" }}
                onClick={onInstallPwa}
              >
                一键安装 AgentHub App
              </button>
            </div>
          ) : isIosSafariBrowser ? (
            <div className="ios-guide-box">
              <div className="meta-small" style={{ marginBottom: "8px", fontWeight: 600 }}>
                iOS Safari 添加步骤：
              </div>
              <ol className="ios-guide-steps">
                <li>点击底部工具栏的「分享」图标（带向上箭头的方框）</li>
                <li>向上滑动菜单，选择「添加到主屏幕」</li>
                <li>点击右上角「添加」，即可从桌面独立全屏启动</li>
              </ol>
            </div>
          ) : (
            <div className="meta-small">
              在浏览器菜单中选择「安装应用」或「添加到主屏幕」，即可作为独立全屏 App 运行。
            </div>
          )}
        </div>

        {/* Appearance & Notification Card */}
        <div className="card me-stack">
          <div className="card-head" style={{ marginBottom: "2px" }}>
            <h3>外观与通知</h3>
          </div>

          <div className="me-setting-row">
            <span className="me-setting-label">外观主题</span>
            <div className="segmented-control compact">
              {(
                [
                  { id: "system", label: "跟随系统" },
                  { id: "light", label: "浅色" },
                  { id: "dark", label: "深色" },
                ] as const
              ).map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className={`segmented-btn ${themeMode === opt.id ? "active" : ""}`}
                  onClick={() => onChangeTheme(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>

          <div className="me-setting-row">
            <span className="me-setting-label">阅读字号</span>
            <div className="segmented-control compact">
              <button
                type="button"
                className={`segmented-btn ${fontScale === "normal" ? "active" : ""}`}
                onClick={() => onChangeFontScale("normal")}
              >
                标准
              </button>
              <button
                type="button"
                className={`segmented-btn ${fontScale === "large" ? "active" : ""}`}
                onClick={() => onChangeFontScale("large")}
              >
                大字号
              </button>
            </div>
          </div>

          <div className="me-setting-row">
            <div>
              <div className="me-setting-label">浏览器 @ 提醒通知</div>
              <div className="meta-small">群内有人或 Agent @你 时推送提醒</div>
            </div>
            <button
              type="button"
              className={`pill-btn ${notifyPermission === "granted" ? "active-notify" : ""}`}
              onClick={onRequestNotify}
            >
              {notifyStatusLabel}
            </button>
          </div>

          <div className="me-setting-row">
            <div>
              <div className="me-setting-label">提及提示音</div>
              <div className="meta-small">收到 @提及 时播放轻柔提示音</div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={soundEnabled}
              className={`toggle-switch ${soundEnabled ? "on" : ""}`}
              onClick={() => onToggleSound(!soundEnabled)}
            >
              <span className="toggle-knob" />
            </button>
          </div>
        </div>

        {/* Change Password Card */}
        {authMode === "password" && currentUser && (
          <div className="card">
            <div className="card-head" style={{ marginBottom: pwOpen ? "10px" : 0 }}>
              <h3>账号安全 · 修改密码</h3>
              <button
                type="button"
                className="pill-btn"
                onClick={() => {
                  setPwOpen((v) => !v);
                  setPwError("");
                }}
              >
                {pwOpen ? "收起" : "修改密码"}
              </button>
            </div>
            {pwOpen && (
              <div className="me-stack">
                {pwError && <div className="auth-error">{pwError}</div>}
                <div className="field" style={{ marginBottom: 0 }}>
                  <label>当前密码</label>
                  <input
                    type="password"
                    value={oldPassword}
                    onChange={(e) => setOldPassword(e.target.value)}
                    placeholder="输入当前登录密码"
                  />
                </div>
                <div className="field" style={{ marginBottom: 0 }}>
                  <label>新密码（至少 4 位）</label>
                  <input
                    type="password"
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    placeholder="输入新密码"
                  />
                </div>
                <div className="field" style={{ marginBottom: 0 }}>
                  <label>确认新密码</label>
                  <input
                    type="password"
                    value={confirmPassword}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    placeholder="再次输入新密码"
                  />
                </div>
                <button
                  type="button"
                  className="btn-black"
                  style={{ width: "100%" }}
                  disabled={pwSaving}
                  onClick={() => void handleChangePassword()}
                >
                  {pwSaving ? "正在保存..." : "确认修改密码"}
                </button>
              </div>
            )}
          </div>
        )}

        {/* Admin & Identity Switcher Card */}
        {canSwitchIdentity && (
          <div className="card me-stack">
            <div className="card-head" style={{ marginBottom: "2px" }}>
              <h3>{isAdmin ? "管理员工具" : "开发模式身份"}</h3>
              <div style={{ display: "flex", gap: "6px" }}>
                {authMode === "dev" && (
                  <button type="button" className="pill-btn" onClick={onAddHumanDev}>
                    + 新用户
                  </button>
                )}
                {isAdmin && (
                  <button type="button" className="pill-btn" onClick={onOpenAdminModal}>
                    账号管理
                  </button>
                )}
              </div>
            </div>
            <div className="field" style={{ marginBottom: 0 }}>
              <label>{isAdmin ? "管理员代发 / 切换发言身份" : "当前发言身份"}</label>
              <select
                value={currentSenderId}
                onChange={(e) => onChangeSender(e.target.value)}
              >
                {humans.map((h) => (
                  <option key={h.id} value={h.id}>
                    {h.display_name} (@{h.handle})
                  </option>
                ))}
              </select>
            </div>
          </div>
        )}

        {/* Logout */}
        {authMode === "password" && currentUser && (
          <button
            type="button"
            className="btn-danger-full"
            onClick={onLogout}
          >
            退出登录
          </button>
        )}
      </div>
    </section>
  );
}
