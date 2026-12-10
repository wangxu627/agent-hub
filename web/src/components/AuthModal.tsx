import { useState } from "react";
import type { Participant } from "../types";
import { api } from "../utils/api";

interface AuthModalProps {
  open: boolean;
  onAuthenticated: (user: Participant) => Promise<void>;
}

export function AuthModal({ open, onAuthenticated }: AuthModalProps) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [handle, setHandle] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  if (!open) return null;

  const submit = async () => {
    setError("");
    if (!handle.trim() || !password) {
      setError("请填写账号与密码");
      return;
    }
    setSubmitting(true);
    try {
      const res =
        mode === "register"
          ? await api.register(handle.trim(), displayName.trim() || handle.trim(), password)
          : await api.login(handle.trim(), password);
      setPassword("");
      await onAuthenticated(res.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "认证失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div id="authModal" className="modal-backdrop open" style={{ zIndex: 90 }}>
      <div className="modal" style={{ width: "420px" }}>
        <h3 id="authModalTitle">登录 AgentHub 团队空间</h3>
        <div className="tool-tabs">
          <button
            id="authTabLogin"
            type="button"
            className={`tool-tab ${mode === "login" ? "active" : ""}`}
            onClick={() => {
              setMode("login");
              setError("");
            }}
          >
            登录
          </button>
          <button
            id="authTabRegister"
            type="button"
            className={`tool-tab ${mode === "register" ? "active" : ""}`}
            onClick={() => {
              setMode("register");
              setError("");
            }}
          >
            注册新账号
          </button>
        </div>

        {error && (
          <div id="authErrorBox" className="auth-error">
            {error}
          </div>
        )}

        <div className="field">
          <label>账号 Handle（英文/数字，例如 alice）</label>
          <input
            id="authHandle"
            value={handle}
            onChange={(e) => setHandle(e.target.value)}
            placeholder="alice"
          />
        </div>

        {mode === "register" && (
          <div id="authDisplayNameWrap" className="field">
            <label>显示名称（群聊中展示）</label>
            <input
              id="authDisplayName"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="Alice"
            />
          </div>
        )}

        <div className="field">
          <label>密码</label>
          <input
            id="authPassword"
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="至少 4 位密码"
            onKeyDown={(e) => {
              if (e.key === "Enter") void submit();
            }}
          />
        </div>

        <div id="authLoginHint" className="meta-small" style={{ marginBottom: "8px" }}>
          没有账号可点上方「注册新账号」，或由管理员创建后直接登录。默认管理员账号：<code>me</code>。
        </div>

        <div className="modal-actions">
          <button
            id="authSubmitBtn"
            type="button"
            className="btn-black"
            style={{ width: "100%" }}
            disabled={submitting}
            onClick={() => void submit()}
          >
            {mode === "register" ? "注册并登录" : "登录进入"}
          </button>
        </div>
      </div>
    </div>
  );
}
