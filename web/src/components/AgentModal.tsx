import { useEffect, useState } from "react";
import type { Participant } from "../types";
import { api } from "../utils/api";
import { avatarSvg, BOT_AVATAR_MAP, BOT_AVATARS } from "../utils/avatars";
import { buildAgentCommands, detectDefaultToolKey, TOOL_LABELS } from "../utils/commands";

interface AgentModalProps {
  open: boolean;
  initialAgent: Participant | null;
  currentRoomId: string;
  currentUser: Participant | undefined;
  lanIp: string;
  onClose: () => void;
  onToast: (title: string, body: string) => void;
}

/** 注册 Bot 并展示单进程启动命令；可选追加 --no-collector。 */
export function AgentModal({
  open,
  initialAgent,
  currentRoomId,
  currentUser,
  lanIp,
  onClose,
  onToast,
}: AgentModalProps) {
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");
  const [mode, setMode] = useState("mention");
  const [selectedAvatar, setSelectedAvatar] = useState("robot-blue");
  const [avatarPickerOpen, setAvatarPickerOpen] = useState(false);
  const [resultAgent, setResultAgent] = useState<Participant | null>(null);
  const [selectedTool, setSelectedTool] = useState("claude");
  const [useLan, setUseLan] = useState(false);
  const [noCollector, setNoCollector] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    setError("");
    setAvatarPickerOpen(false);
    setUseLan(false);
    setNoCollector(false);
    if (initialAgent) {
      setResultAgent(initialAgent);
      setSelectedTool(
        detectDefaultToolKey(`${initialAgent.display_name} ${initialAgent.handle}`),
      );
    } else {
      setResultAgent(null);
      setName("");
      setDesc("");
      setMode("mention");
      setSelectedAvatar("robot-blue");
    }
  }, [open, initialAgent]);

  if (!open) return null;

  const isLocalhost =
    window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost";
  const cmds = resultAgent ? buildAgentCommands(resultAgent, useLan, lanIp, { noCollector }) : {};
  const activeAvatar = BOT_AVATAR_MAP[selectedAvatar] || BOT_AVATARS[0];

  const handleCreate = async () => {
    setError("");
    if (!name.trim()) {
      setError("请填写 Bot 名称");
      return;
    }
    try {
      const res = await api.createAgent({
        display_name: name.trim(),
        owner_id: currentUser?.id || "user-owner",
        role_desc: desc.trim(),
        trigger_mode: mode,
        avatar: selectedAvatar,
        room_ids: [currentRoomId],
      });
      setResultAgent(res.agent);
      setSelectedTool(detectDefaultToolKey(`${res.agent.display_name} ${res.agent.handle}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建失败");
    }
  };

  const copyCmd = async () => {
    const cmd = cmds[selectedTool] || "";
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      onToast(
        "已复制启动命令",
        noCollector
          ? "已追加 --no-collector，该 Bot 不会挂载个人工作台"
          : "在终端粘贴运行即可同时接入群聊与网页端个人工作台",
      );
    } catch {
      window.prompt("复制启动命令：", cmd);
    }
  };

  return (
    <>
      <div id="agentModal" className="modal-backdrop open">
        <div className="modal">
          <h3 id="agentModalTitle">
            {resultAgent
              ? initialAgent
                ? `${resultAgent.display_name} 接入命令`
                : `${resultAgent.display_name} 注册成功`
              : "在本群注册我的 Agent Bot"}
          </h3>

          {!resultAgent ? (
            <div id="agentFormWrap">
              {error && <div className="auth-error">{error}</div>}
              <div className="field">
                <label>归属用户（当前身份）</label>
                <input
                  disabled
                  value={
                    currentUser ? `${currentUser.display_name} (@${currentUser.handle})` : "我"
                  }
                />
              </div>
              <div className="field">
                <label>Bot 名称（群里 @ 时直接使用此名称，不可重名）</label>
                <input
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="例如：我的Claude、代码审查助手"
                />
              </div>
              <div className="field">
                <label>选择头像（内置卡通机器人 / 卡通动物）</label>
                <div className="avatar-dropdown">
                  <button
                    type="button"
                    className="avatar-trigger"
                    onClick={() => setAvatarPickerOpen(true)}
                  >
                    <span className="avatar-trigger-left">
                      <span
                        className="avatar-trigger-preview"
                        dangerouslySetInnerHTML={{ __html: avatarSvg(activeAvatar.id) }}
                      />
                      <span className="avatar-trigger-meta">
                        <span className="avatar-trigger-name">{activeAvatar.name}</span>
                        <span className="avatar-trigger-group">
                          {activeAvatar.group === "robot" ? "卡通机器人" : "卡通动物"} · 点击更换头像
                        </span>
                      </span>
                    </span>
                    <span className="avatar-trigger-caret">更换 ›</span>
                  </button>
                </div>
              </div>
              <div className="field">
                <label>职责分工</label>
                <input
                  value={desc}
                  onChange={(e) => setDesc(e.target.value)}
                  placeholder="负责写代码、排查 Bug 与架构评审"
                />
              </div>
              <div className="field">
                <label>唤醒策略</label>
                <select value={mode} onChange={(e) => setMode(e.target.value)}>
                  <option value="mention">仅被 @ 提及时唤醒（推荐，最省 Token）</option>
                  <option value="human_only">响应本群所有人类消息</option>
                  <option value="all">监听本群全部消息</option>
                </select>
              </div>
              <div className="modal-actions">
                <button
                  type="button"
                  className="pill-btn"
                  style={{ padding: "8px 16px" }}
                  onClick={onClose}
                >
                  取消
                </button>
                <button type="button" className="btn-black" onClick={() => void handleCreate()}>
                  注册到本群并生成接入命令
                </button>
              </div>
            </div>
          ) : (
            <div id="agentResultWrap">
              <p
                style={{
                  fontSize: "13px",
                  color: "var(--green)",
                  fontWeight: 600,
                  marginTop: 0,
                }}
              >
                {initialAgent
                  ? "PC 端只需运行这一条常驻命令，即可同时接入群聊协作与网页端「个人工作台」（工作记忆采集 + 公开沙盒发布），无需再单独启动采集器 GUI。已默认启用免审批自动执行与按频道会话保持。若为纯云端无状态 Bot，可勾选追加 --no-collector。"
                  : "注册成功！PC 端只需运行这一条常驻命令，即可同时接入群聊协作与网页端「个人工作台」（工作记忆采集 + 公开沙盒发布），无需再单独启动采集器 GUI。已默认启用免审批自动执行与按频道会话保持。若为纯云端无状态 Bot，可勾选追加 --no-collector。"}
              </p>

              {isLocalhost && lanIp && (
                <label
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: "7px",
                    fontSize: "12px",
                    color: "var(--muted)",
                    marginBottom: "9px",
                    cursor: "pointer",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={useLan}
                    onChange={(e) => setUseLan(e.target.checked)}
                  />
                  <span>
                    使用局域网地址 ({lanIp}) 生成命令（供局域网其他主机运行 Daemon）
                  </span>
                </label>
              )}

              {/* 纯云端 Bot 不需要本机采集与公开沙盒，勾选后命令追加 --no-collector。 */}
              <label
                style={{
                  display: "flex",
                  alignItems: "flex-start",
                  gap: "7px",
                  fontSize: "12px",
                  color: "var(--muted)",
                  marginBottom: "9px",
                  cursor: "pointer",
                }}
              >
                <input
                  type="checkbox"
                  checked={noCollector}
                  onChange={(e) => setNoCollector(e.target.checked)}
                />
                <span>
                  纯云端无状态 Bot：追加 --no-collector（不挂载个人工作台采集与公开沙盒）
                </span>
              </label>

              <div className="tool-tabs">
                {Object.keys(TOOL_LABELS).map((k) => (
                  <button
                    key={k}
                    type="button"
                    className={`tool-tab ${k === selectedTool ? "active" : ""}`}
                    onClick={() => setSelectedTool(k)}
                  >
                    {TOOL_LABELS[k]}
                  </button>
                ))}
              </div>
              <div className="code-box">{cmds[selectedTool] || ""}</div>
              <div className="modal-actions">
                <button
                  type="button"
                  className="pill-btn"
                  style={{ padding: "8px 14px" }}
                  onClick={() => void copyCmd()}
                >
                  复制命令
                </button>
                <button type="button" className="btn-black" onClick={onClose}>
                  完成
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {avatarPickerOpen && (
        <div
          id="avatarPickerModal"
          className="modal-backdrop avatar-popup-backdrop open"
          onClick={(e) => {
            if (e.target === e.currentTarget) setAvatarPickerOpen(false);
          }}
        >
          <div className="avatar-popup">
            <div className="avatar-popup-head">
              <h4>选择 Bot 头像</h4>
              <button
                type="button"
                className="avatar-popup-close"
                onClick={() => setAvatarPickerOpen(false)}
                title="关闭"
              >
                ×
              </button>
            </div>
            <div className="avatar-picker-groups">
              {(
                [
                  { key: "robot", title: "卡通机器人" },
                  { key: "animal", title: "卡通动物" },
                ] as const
              ).map((g) => (
                <div key={g.key} className="avatar-group">
                  <div className="avatar-group-title">{g.title}</div>
                  <div className="avatar-picker">
                    {BOT_AVATARS.filter((a) => a.group === g.key).map((a) => (
                      <button
                        key={a.id}
                        type="button"
                        className={`avatar-option ${selectedAvatar === a.id ? "selected" : ""}`}
                        title={a.name}
                        onClick={() => {
                          setSelectedAvatar(a.id);
                          setAvatarPickerOpen(false);
                        }}
                        dangerouslySetInnerHTML={{ __html: avatarSvg(a.id) }}
                      />
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
