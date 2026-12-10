import { useEffect, useState } from "react";
import type { Participant } from "../types";
import { api } from "../utils/api";

interface AdminUsersModalProps {
  open: boolean;
  initialTab: "create" | "manage";
  focusUserId: string | null;
  participants: Participant[];
  currentUser: Participant | null;
  lanIp: string;
  onClose: () => void;
  onToast: (title: string, body: string) => void;
  onUsersChanged: (removedIds?: string[]) => Promise<void>;
}

export function AdminUsersModal({
  open,
  initialTab,
  focusUserId,
  participants,
  currentUser,
  lanIp,
  onClose,
  onToast,
  onUsersChanged,
}: AdminUsersModalProps) {
  const [tab, setTab] = useState<"create" | "manage" | "result">(initialTab);
  const [newHandle, setNewHandle] = useState("");
  const [newDisplayName, setNewDisplayName] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newIsAdmin, setNewIsAdmin] = useState(false);
  const [createError, setCreateError] = useState("");
  const [manageError, setManageError] = useState("");
  const [pwInputs, setPwInputs] = useState<Record<string, string>>({});
  const [resultTitle, setResultTitle] = useState("");
  const [resultSummary, setResultSummary] = useState("");

  useEffect(() => {
    if (open) {
      setTab(initialTab);
      setCreateError("");
      setManageError("");
      setNewHandle("");
      setNewDisplayName("");
      setNewPassword("");
      setNewIsAdmin(false);
    }
  }, [open, initialTab]);

  if (!open) return null;

  const humans = participants.filter((p) => p.kind === "human");

  const buildUrlHint = () => {
    const port = window.location.port || "8765";
    const isLocal =
      window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost";
    return isLocal && lanIp ? `http://${lanIp}:${port}` : window.location.origin;
  };

  const handleCreateUser = async () => {
    setCreateError("");
    if (!newHandle.trim() || !newPassword) {
      setCreateError("请填写账号 Handle 与初始密码");
      return;
    }
    try {
      const res = await api.adminCreateUser({
        handle: newHandle.trim(),
        display_name: newDisplayName.trim() || newHandle.trim(),
        password: newPassword,
        is_admin: newIsAdmin,
      });
      setResultTitle("账号已创建！可将以下登录信息发给同事：");
      setResultSummary(
        `访问地址: ${buildUrlHint()}\n账号 Handle: ${res.user.handle}\n显示名称: ${res.user.display_name}\n初始密码: ${newPassword}`,
      );
      setTab("result");
      await onUsersChanged();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "创建账号失败");
    }
  };

  const handleSetPassword = async (userId: string) => {
    setManageError("");
    const pw = pwInputs[userId] || "";
    if (pw.length < 4) {
      setManageError("密码长度至少为 4 位");
      return;
    }
    try {
      const res = await api.adminSetUserPassword(userId, pw);
      setResultTitle(`已为「${res.user.display_name}」设置密码！可将以下登录信息发给对方：`);
      setResultSummary(
        `访问地址: ${buildUrlHint()}\n账号 Handle: ${res.user.handle}\n显示名称: ${res.user.display_name}\n登录密码: ${pw}`,
      );
      setTab("result");
      await onUsersChanged();
    } catch (err) {
      setManageError(err instanceof Error ? err.message : "设置密码失败");
    }
  };

  const handleDeleteUser = async (u: Participant, botCount: number) => {
    const botTip =
      botCount > 0 ? `及其名下的 ${botCount} 个 Agent Bot` : "及其名下的所有 Agent Bot";
    if (
      !window.confirm(
        `确定要删除用户「${u.display_name}」吗？\n删除后将永久移除该账号${botTip}，并立即断开其连接。`,
      )
    ) {
      return;
    }
    setManageError("");
    try {
      const res = await api.adminDeleteUser(u.id);
      const removedIds = [u.id, ...(res.deleted_agents || [])];
      await onUsersChanged(removedIds);
      const delBots = (res.deleted_agents || []).length;
      onToast(
        "已删除用户",
        `已移除「${u.display_name}」${delBots > 0 ? `及 ${delBots} 个关联 Bot` : ""}`,
      );
    } catch (err) {
      setManageError(err instanceof Error ? err.message : "删除用户失败");
    }
  };

  const copySummary = async () => {
    if (!resultSummary) return;
    try {
      await navigator.clipboard.writeText(resultSummary);
      onToast("已复制账号登录信息", "可发送给同事直接登录使用");
    } catch {
      window.prompt("复制账号登录信息：", resultSummary);
    }
  };

  return (
    <div id="adminCreateUserModal" className="modal-backdrop open" style={{ zIndex: 85 }}>
      <div className="modal" style={{ width: "460px" }}>
        <h3>管理员账号管理</h3>
        <div className="tool-tabs">
          <button
            id="admTabCreate"
            type="button"
            className={`tool-tab ${tab === "create" ? "active" : ""}`}
            onClick={() => setTab("create")}
          >
            创建新账号
          </button>
          <button
            id="admTabManage"
            type="button"
            className={`tool-tab ${tab === "manage" ? "active" : ""}`}
            onClick={() => setTab("manage")}
          >
            已有账号管理
          </button>
        </div>

        {tab === "create" && (
          <div id="adminCreateFormWrap">
            {createError && <div className="auth-error">{createError}</div>}
            <div className="field">
              <label>账号 Handle（英文/数字，例如 bob）</label>
              <input
                value={newHandle}
                onChange={(e) => setNewHandle(e.target.value)}
                placeholder="bob"
              />
            </div>
            <div className="field">
              <label>显示名称（群聊中展示）</label>
              <input
                value={newDisplayName}
                onChange={(e) => setNewDisplayName(e.target.value)}
                placeholder="Bob"
              />
            </div>
            <div className="field">
              <label>初始密码（至少 4 位）</label>
              <input
                type="text"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                placeholder="例如 bob1234"
              />
            </div>
            <label
              style={{
                display: "flex",
                alignItems: "center",
                gap: "8px",
                fontSize: "12.5px",
                marginTop: "8px",
                cursor: "pointer",
              }}
            >
              <input
                type="checkbox"
                checked={newIsAdmin}
                onChange={(e) => setNewIsAdmin(e.target.checked)}
              />
              <span>授予管理员权限（允许切换身份及创建账号）</span>
            </label>
            <div className="modal-actions">
              <button
                type="button"
                className="pill-btn"
                style={{ padding: "8px 16px" }}
                onClick={onClose}
              >
                取消
              </button>
              <button type="button" className="btn-black" onClick={() => void handleCreateUser()}>
                创建账号
              </button>
            </div>
          </div>
        )}

        {tab === "manage" && (
          <div id="adminManageUsersWrap">
            {manageError && <div className="auth-error">{manageError}</div>}
            <div id="adminManageUsersList" style={{ maxHeight: "320px", overflowY: "auto" }}>
              {humans.map((h) => {
                const ownedCount = participants.filter(
                  (p) => p.kind === "agent" && p.owner_id === h.id,
                ).length;
                const canDelete = (!currentUser || h.id !== currentUser.id) && h.id !== "user-owner";
                return (
                  <div
                    key={h.id}
                    className="agent-row"
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      gap: "6px",
                      padding: "10px 0",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        gap: "6px",
                      }}
                    >
                      <div>
                        <strong>{h.display_name}</strong>{" "}
                        <span className="handle">@{h.handle}</span>
                        {h.is_admin && (
                          <span className="owner-tag" style={{ marginLeft: "4px" }}>
                            管理员
                          </span>
                        )}
                        {h.has_password === false ? (
                          <span
                            className="owner-tag"
                            style={{
                              color: "#b45309",
                              background: "#fef3c7",
                              marginLeft: "4px",
                            }}
                          >
                            未设密码
                          </span>
                        ) : (
                          <span
                            className="owner-tag"
                            style={{
                              color: "#15803d",
                              background: "#dcfce7",
                              marginLeft: "4px",
                            }}
                          >
                            已设密码
                          </span>
                        )}
                        <span className="owner-tag" style={{ marginLeft: "4px" }}>
                          {ownedCount} 个 Bot
                        </span>
                      </div>
                      {canDelete && (
                        <button
                          type="button"
                          className="pill-btn"
                          style={{
                            padding: "2px 8px",
                            fontSize: "11px",
                            color: "var(--red)",
                            borderColor: "#fecaca",
                          }}
                          onClick={() => void handleDeleteUser(h, ownedCount)}
                        >
                          删除用户
                        </button>
                      )}
                    </div>
                    <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                      <input
                        autoFocus={focusUserId === h.id}
                        type="text"
                        value={pwInputs[h.id] || ""}
                        onChange={(e) =>
                          setPwInputs((prev) => ({ ...prev, [h.id]: e.target.value }))
                        }
                        placeholder="输入新密码（至少 4 位）"
                        style={{
                          flex: 1,
                          padding: "6px 10px",
                          borderRadius: "10px",
                          border: "1px solid var(--border-strong)",
                          background: "var(--surface-soft)",
                          fontSize: "12.5px",
                        }}
                      />
                      <button
                        type="button"
                        className="btn-black"
                        style={{ padding: "6px 14px", fontSize: "12px" }}
                        onClick={() => void handleSetPassword(h.id)}
                      >
                        保存密码
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
            <div className="modal-actions">
              <button type="button" className="btn-black" onClick={onClose}>
                关闭
              </button>
            </div>
          </div>
        )}

        {tab === "result" && (
          <div id="adminCreateResultWrap">
            <p
              id="adminResultTitle"
              style={{
                fontSize: "13px",
                color: "var(--green)",
                fontWeight: 600,
                marginTop: 0,
              }}
            >
              {resultTitle}
            </p>
            <div id="adminCreateSummary" className="code-box">
              {resultSummary}
            </div>
            <div className="modal-actions">
              <button
                type="button"
                className="pill-btn"
                style={{ padding: "8px 14px" }}
                onClick={() => void copySummary()}
              >
                复制登录信息
              </button>
              <button type="button" className="btn-black" onClick={onClose}>
                完成
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
