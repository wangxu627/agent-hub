import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ChatMessage, Participant, Room, WakeMode } from "../types";
import { avatarSvgFor } from "../utils/avatars";
import { getAgentStatusBadge } from "../utils/commands";
import { fmtTime, formatContent } from "../utils/markdown";

interface MentionCandidate {
  id?: string;
  handle: string;
  display_name: string;
  mention_target?: string;
  kind: "human" | "agent";
  avatar?: string;
  online?: boolean;
  status?: Participant["status"];
  wake_mode?: WakeMode;
  checkin_interval_min?: number;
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
  isMobile?: boolean;
  isTablet?: boolean;
  otherRoomsUnreadCount?: number;
  onMobileBack?: () => void;
  onOpenRoomInfo?: () => void;
  onOpenInspectorDrawer?: () => void;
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
  isMobile = false,
  isTablet = false,
  otherRoomsUnreadCount = 0,
  onMobileBack,
  onOpenRoomInfo,
  onOpenInspectorDrawer,
}: ChatPaneProps) {
  const [inputVal, setInputVal] = useState("");
  const [mentionQuery, setMentionQuery] = useState<string | null>(null);
  const [mentionActiveIdx, setMentionActiveIdx] = useState(0);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  const adjustTextareaHeight = useCallback(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    const maxHeight = isMobile ? 108 : 104;
    const nextHeight = Math.min(el.scrollHeight, maxHeight);
    el.style.height = `${Math.max(nextHeight, 24)}px`;
    el.style.overflowY = el.scrollHeight > maxHeight ? "auto" : "hidden";
  }, [isMobile]);

  useEffect(() => {
    adjustTextareaHeight();
  }, [inputVal, adjustTextareaHeight]);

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
    if (ok) {
      setInputVal("");
      if (inputRef.current) {
        inputRef.current.style.height = "auto";
      }
    }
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
    <main className={`panel chat-panel ${isMobile ? "mobile-chat-panel" : ""}`}>
      {isMobile ? (
        <header className="chat-header mobile-chat-header">
          <button
            type="button"
            className="mobile-back-btn"
            onClick={onMobileBack}
            aria-label="返回消息列表"
          >
            <svg
              width="20"
              height="20"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M15 18l-6-6 6-6" />
            </svg>
            {otherRoomsUnreadCount > 0 && (
              <span className="mobile-back-dot" title={`${otherRoomsUnreadCount} 条其他频道未读`} />
            )}
          </button>

          <div className="mobile-chat-title-wrap" onClick={onOpenRoomInfo}>
            <h2 id="roomTitle"># {room?.name || "综合协作群"}</h2>
            <p id="roomDesc" className={thinkingAgents.length > 0 ? "thinking-subtitle" : ""}>
              {thinkingAgents.length > 0
                ? `⚡ ${thinkingAgents[0].display_name} 正在思考...`
                : `${humanCount} 人 · ${agentCount} Agent`}
            </p>
          </div>

          <div className="mobile-header-actions">
            <button
              type="button"
              id="teamTodoBtn"
              className="icon-tool-btn"
              onClick={onOpenTodoBoard}
              title="Team Todo 协作看板"
              aria-label="Team Todo 协作看板"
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
                <span className="icon-tool-badge">
                  {todoUnclaimedCount > 99 ? "99+" : todoUnclaimedCount}
                </span>
              )}
            </button>
            <button
              type="button"
              className="icon-tool-btn"
              onClick={onOpenRoomInfo}
              title="群详情与成员"
              aria-label="群详情与成员"
            >
              <span style={{ fontSize: "18px", lineHeight: 1, fontWeight: 700 }}>⋯</span>
            </button>
          </div>
        </header>
      ) : (
        <header className="chat-header">
          <div style={{ minWidth: 0 }}>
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
            {isTablet && onOpenInspectorDrawer && (
              <button
                type="button"
                className="icon-tool-btn"
                onClick={onOpenInspectorDrawer}
                title="打开右侧协作面板"
                aria-label="打开右侧协作面板"
              >
                <span style={{ fontSize: "18px", lineHeight: 1, fontWeight: 700 }}>⋯</span>
              </button>
            )}
          </div>
        </header>
      )}

      <section id="messages" className="messages" onClick={handleMessageClick}>
        {!messages.length ? (
          <div className="empty-messages-state">
            <div className="empty-messages-title">欢迎来到当前群聊</div>
            输入 <span className="marker">@</span> 可快速提及群内成员或 AI Agent！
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
                    <div className="msg-meta-left">
                      <strong className="msg-sender-name">{m.sender_name}</strong>
                      <span className={`tag ${m.sender_kind}`}>
                        {m.sender_kind === "agent" ? "Agent" : "用户"}
                      </span>
                      {m.agent_hop > 0 && <span className="tag hop">接力 #{m.agent_hop}</span>}
                    </div>
                    <div className="msg-meta-right">
                      <button
                        type="button"
                        className="msg-task-btn"
                        title="转为待我审阅任务"
                        onClick={() => onCreateTaskFromMessage(m)}
                      >
                        {isMobile ? "转待审" : "转待审任务"}
                      </button>
                      <span className="handle">{fmtTime(m.created_at)}</span>
                    </div>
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
          ? `⚡ ${thinkingAgents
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
                    background: "var(--surface)",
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
                    {c.kind === "human"
                      ? "用户（弹出通知）"
                      : `AI Agent · ${getAgentStatusBadge(c).label}`}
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
              title={m.kind === "agent" ? getAgentStatusBadge(m).label : undefined}
              onClick={() => insertMention(m.display_name)}
            >
              @{m.display_name}
            </span>
          ))}
        </div>

        <div className="composer">
          <textarea
            ref={inputRef}
            id="msgInput"
            rows={1}
            value={inputVal}
            onChange={(e) => handleInputChange(e.target.value)}
            onFocus={() => {
              if (isMobile) {
                window.setTimeout(() => {
                  messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
                }, 150);
              }
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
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
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void handleSend();
              }
            }}
            placeholder={
              isMobile
                ? "发消息，输入 @ 可提及成员或 Agent..."
                : "输入消息（Enter 发送，Shift+Enter 换行，@ 提及成员或 Agent）"
            }
          />
          <button type="button" className="btn-black composer-send-btn" onClick={() => void handleSend()}>
            发送
          </button>
        </div>
      </div>
    </main>
  );
}
