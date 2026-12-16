import { useEffect, useMemo, useRef, useState } from "react";
import type { ChatMessage, Participant, Room } from "../types";
import { avatarSvgFor } from "../utils/avatars";
import { fmtTime, formatContent } from "../utils/markdown";

interface MentionCandidate {
  id?: string;
  handle: string;
  display_name: string;
  mention_target?: string;
  kind: "human" | "agent";
  avatar?: string;
}

interface ChatPaneProps {
  room: Room | undefined;
  roomMembers: Participant[];
  allParticipants: Participant[];
  messages: ChatMessage[];
  currentSenderId: string;
  currentUser: Participant | undefined;
  notifyPermission: NotificationPermission | "unsupported";
  onRequestNotify: () => void;
  onCopyInviteCode: () => void;
  onOpenInviteMembers: () => void;
  onSendMessage: (content: string) => Promise<boolean>;
  onCreateTaskFromMessage: (msg: ChatMessage) => void;
  onOpenTodoBoard: () => void;
  todoUnclaimedCount?: number;
  externalInsertMention?: { name: string; seq: number } | null;
}

export function ChatPane({
  room,
  roomMembers,
  allParticipants,
  messages,
  currentSenderId,
  currentUser,
  notifyPermission,
  onRequestNotify,
  onCopyInviteCode,
  onOpenInviteMembers,
  onSendMessage,
  onCreateTaskFromMessage,
  onOpenTodoBoard,
  todoUnclaimedCount = 0,
  externalInsertMention,
}: ChatPaneProps) {
  const [inputVal, setInputVal] = useState("");
  const [mentionQuery, setMentionQuery] = useState<string | null>(null);
  const [mentionActiveIdx, setMentionActiveIdx] = useState(0);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "auto" });
  }, [messages.length, room?.id]);

  useEffect(() => {
    if (!externalInsertMention) return;
    setInputVal((prev) => `${prev ? `${prev} ` : ""}@${externalInsertMention.name} `);
    setMentionQuery(null);
    setMentionActiveIdx(0);
    inputRef.current?.focus();
  }, [externalInsertMention]);
  const humanCount = roomMembers.filter((m) => m.kind === "human").length;
  const agentCount = roomMembers.filter((m) => m.kind === "agent").length;

  const thinkingAgents = roomMembers.filter(
    (p) =>
      p.kind === "agent" &&
      p.status === "thinking" &&
      (!p.status_room_id || p.status_room_id === room?.id),
  );

  const mentionCandidates: MentionCandidate[] = useMemo(() => {
    if (mentionQuery === null) return [];
    const kw = mentionQuery.toLowerCase();
    const allOption: MentionCandidate = {
      handle: "all",
      display_name: "全体成员",
      mention_target: "all",
      kind: "human",
    };
    const pool: MentionCandidate[] = [allOption, ...roomMembers];
    return pool.filter(
      (m) =>
        (m.display_name || "").toLowerCase().includes(kw) ||
        (m.handle || "").toLowerCase().includes(kw),
    );
  }, [mentionQuery, roomMembers]);

  const applyAutocomplete = (targetName: string) => {
    setInputVal((prev) => prev.replace(/@([^\s@]*)$/, `@${targetName} `));
    setMentionQuery(null);
    setMentionActiveIdx(0);
    inputRef.current?.focus();
  };

  const insertMention = (targetName: string) => {
    setInputVal((prev) => `${prev ? `${prev} ` : ""}@${targetName} `);
    setMentionQuery(null);
    setMentionActiveIdx(0);
    inputRef.current?.focus();
  };

  const handleInputChange = (val: string) => {
    setInputVal(val);
    const match = val.match(/(?:^|\s)@([^\s@]*)$/);
    if (!match) {
      setMentionQuery(null);
      setMentionActiveIdx(0);
    } else {
      setMentionQuery(match[1]);
      setMentionActiveIdx(0);
    }
  };

  const handleSend = async () => {
    const trimmed = inputVal.trim();
    if (!trimmed) return;
    setMentionQuery(null);
    const ok = await onSendMessage(trimmed);
    if (ok) setInputVal("");
  };

  const handleMessageClick = (e: React.MouseEvent<HTMLElement>) => {
    const target = e.target;
    if (!(target instanceof HTMLElement)) return;
    if (!target.classList.contains("md-copy-btn")) return;
    const codeEl = target.closest(".md-code-block")?.querySelector("pre code");
    if (!codeEl) return;
    const text = codeEl.textContent || "";
    navigator.clipboard
      ?.writeText(text)
      .then(() => {
        const prev = target.textContent;
        target.textContent = "已复制";
        setTimeout(() => {
          target.textContent = prev;
        }, 1400);
      })
      .catch(() => {});
  };

  let notifyBtnLabel = "🔔 开启 @通知";
  let notifyBtnClass = "pill-btn";
  if (notifyPermission === "unsupported") {
    notifyBtnLabel = "🔕 浏览器不支持通知";
  } else if (notifyPermission === "granted") {
    notifyBtnLabel = "🔔 @通知已开启";
    notifyBtnClass = "pill-btn active-notify";
  } else if (notifyPermission === "denied") {
    notifyBtnLabel = "🔕 通知已被拦截";
  }

  return (
    <main className="panel">
      <header className="chat-header">
        <div>
          <h2 id="roomTitle"># {room?.name || "综合协作群"}</h2>
          <p id="roomDesc">
            {room?.description || ""} · {humanCount} 位用户 · {agentCount} 个 Agent
          </p>
        </div>
        <div className="header-actions">
          <button
            type="button"
            id="teamTodoBtn"
            className="icon-tool-btn"
            onClick={onOpenTodoBoard}
            title="进入 Team Todo 协作看板"
            aria-label="进入 Team Todo 协作看板"
          >
            <svg
              width="17"
              height="17"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <rect x="3" y="3" width="18" height="18" rx="3" />
              <path d="M8 7v10" />
              <path d="M12 7v6" />
              <path d="M16 7v8" />
            </svg>
            {todoUnclaimedCount > 0 && (
              <span className="icon-tool-badge" title={`${todoUnclaimedCount} 条待认领任务`}>
                {todoUnclaimedCount > 99 ? "99+" : todoUnclaimedCount}
              </span>
            )}
          </button>
          <span
            id="inviteCodeBadge"
            className="invite-pill"
            onClick={onCopyInviteCode}
            title="点击复制群组邀请码"
          >
            邀请码: <strong>{room?.invite_code || "-"}</strong>
          </span>
          <button
            type="button"
            id="notifyBtn"
            className={notifyBtnClass}
            onClick={onRequestNotify}
          >
            {notifyBtnLabel}
          </button>
          <button type="button" className="pill-btn" onClick={onOpenInviteMembers}>
            + 拉人/Agent入群
          </button>
        </div>
      </header>

      <section id="messages" className="messages" onClick={handleMessageClick}>
        {!messages.length ? (
          <div
            style={{
              color: "var(--muted)",
              textAlign: "center",
              marginTop: "65px",
              fontSize: "14px",
            }}
          >
            <div
              style={{
                fontSize: "19px",
                fontWeight: 700,
                color: "var(--text)",
                marginBottom: "8px",
              }}
            >
              欢迎来到当前群聊
            </div>
            输入 <span className="marker">@</span> 可用方向键 ↑↓ 选择用户或 Agent，按 Enter 确认！
          </div>
        ) : (
          messages.map((m) => {
            const isMine = m.sender_id === currentSenderId;
            const sender = allParticipants.find((p) => p.id === m.sender_id);
            const mentions = (m.mentions || []).map((x) => x.toLowerCase());
            const mentionedMe =
              !isMine &&
              Boolean(currentUser) &&
              (mentions.includes((currentUser?.display_name || "").toLowerCase()) ||
                mentions.includes((currentUser?.handle || "").toLowerCase()) ||
                mentions.includes("all"));

            return (
              <div
                key={m.id}
                className={`msg ${m.sender_kind} ${isMine ? "mine" : ""} ${
                  mentionedMe ? "mentioned-me" : ""
                }`}
              >
                <div
                  className="mascot-wrap"
                  dangerouslySetInnerHTML={{
                    __html: avatarSvgFor(
                      sender,
                      m.sender_kind,
                      `${m.sender_name || ""} ${m.sender_handle || ""}`,
                    ),
                  }}
                />
                <div className="msg-bubble">
                  <div className="msg-meta">
                    <strong>{m.sender_name}</strong>
                    <span className={`tag ${m.sender_kind}`}>
                      {m.sender_kind === "agent" ? "Agent" : "用户"}
                    </span>
                    {m.agent_hop > 0 && <span className="tag hop">接力 #{m.agent_hop}</span>}
                    <button
                      type="button"
                      className="pill-btn"
                      style={{ padding: "1px 7px", fontSize: "10px", marginLeft: "4px" }}
                      onClick={() => onCreateTaskFromMessage(m)}
                    >
                      转待审任务
                    </button>
                    <span className="handle" style={{ marginLeft: "auto" }}>
                      {fmtTime(m.created_at)}
                    </span>
                  </div>
                  <div
                    className="msg-text"
                    dangerouslySetInnerHTML={{
                      __html: formatContent(m.content, allParticipants),
                    }}
                  />
                </div>
              </div>
            );
          })
        )}
        <div ref={messagesEndRef} />
      </section>

      <div id="thinkingBar" className="thinking-bar">
        {thinkingAgents.length > 0
          ? `● ${thinkingAgents
              .map((a) =>
                a.status_detail
                  ? `${a.display_name}: ${a.status_detail}`
                  : `${a.display_name} 正在思考并核对上下文...`,
              )
              .join(" · ")}`
          : ""}
      </div>

      <div className="composer-wrap">
        {mentionCandidates.length > 0 && (
          <div id="mentionPopup" className="mention-popup open">
            {mentionCandidates.map((c, idx) => (
              <div
                key={`${c.kind}-${c.handle}-${idx}`}
                className={`mention-option ${idx === mentionActiveIdx ? "active" : ""}`}
                onMouseEnter={() => setMentionActiveIdx(idx)}
                onMouseDown={(e) => {
                  e.preventDefault();
                  applyAutocomplete(c.mention_target || c.display_name);
                }}
              >
                <div
                  className="mascot-wrap"
                  style={{
                    width: "26px",
                    height: "26px",
                    borderRadius: "8px",
                    background: "#fff",
                  }}
                  dangerouslySetInnerHTML={{
                    __html: avatarSvgFor(
                      c,
                      c.kind,
                      `${c.display_name || ""} ${c.handle || ""}`,
                    ),
                  }}
                />
                <div>
                  <div style={{ fontWeight: 600 }}>{c.display_name}</div>
                  <div className="meta-small">
                    {c.kind === "human" ? "用户（弹出通知）" : "AI Agent"}
                  </div>
                </div>
              </div>
            ))}
            <div className="mention-hint">↑↓ 选择 · Enter / Tab 确认 · Esc 取消</div>
          </div>
        )}

        <div id="quickMentions" className="quick-mentions">
          <span className="chip" onClick={() => insertMention("all")}>
            @all 全体
          </span>
          {roomMembers.map((m) => (
            <span
              key={m.id}
              className={`chip ${m.kind === "human" ? "human-chip" : ""}`}
              onClick={() => insertMention(m.display_name)}
            >
              @{m.display_name}
            </span>
          ))}
        </div>

        <div className="composer">
          <input
            ref={inputRef}
            id="msgInput"
            type="text"
            value={inputVal}
            onChange={(e) => handleInputChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing) return;
              if (mentionCandidates.length > 0) {
                if (e.key === "ArrowDown") {
                  e.preventDefault();
                  setMentionActiveIdx((i) => (i + 1) % mentionCandidates.length);
                  return;
                }
                if (e.key === "ArrowUp") {
                  e.preventDefault();
                  setMentionActiveIdx(
                    (i) => (i - 1 + mentionCandidates.length) % mentionCandidates.length,
                  );
                  return;
                }
                if (e.key === "Enter" || e.key === "Tab") {
                  e.preventDefault();
                  const chosen = mentionCandidates[mentionActiveIdx];
                  if (chosen) applyAutocomplete(chosen.mention_target || chosen.display_name);
                  return;
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  setMentionQuery(null);
                  return;
                }
              }
              if (e.key === "Enter") {
                e.preventDefault();
                void handleSend();
              }
            }}
            placeholder="输入消息，键入 @ 后可用 ↑↓ 键选择用户或 Agent，Enter/Tab 确认"
          />
          <button type="button" className="btn-black" onClick={() => void handleSend()}>
            发送
          </button>
        </div>
      </div>
    </main>
  );
}
