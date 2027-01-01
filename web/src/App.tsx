import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AdminUsersModal } from "./components/AdminUsersModal";
import { AgentModal } from "./components/AgentModal";
import { AuthModal } from "./components/AuthModal";
import { ChatPane } from "./components/ChatPane";
import { InspectorPanel } from "./components/InspectorPanel";
import { InviteMembersModal, JoinModal, RoomModal } from "./components/RoomModals";
import { Sidebar } from "./components/Sidebar";
import { ToastStack } from "./components/ToastStack";
import type {
  AuditLogItem,
  AuthMode,
  ChatMessage,
  Participant,
  Room,
  ServerWsEvent,
  TaskItem,
  ToastItem,
} from "./types";
import { api } from "./utils/api";

function isTodoBoardUrl(): boolean {
  const path = window.location.pathname.replace(/\/+$/, "") || "/";
  return path === "/board" || path === "/team-todo" || window.location.hash === "#todo";
}

function playMentionChime(): void {
  try {
    const AudioCtx = window.AudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(880, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(1174.66, ctx.currentTime + 0.12);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.26);
  } catch {
    // Ignore audio errors when autoplay policy blocks WebAudio
  }
}


export function App() {
  const [rooms, setRooms] = useState<Room[]>([]);
  const [participants, setParticipants] = useState<Participant[]>([]);
  const [currentRoomId, setCurrentRoomId] = useState("general");
  const [currentSenderId, setCurrentSenderId] = useState(
    () => localStorage.getItem("agenthub_user_id") || "user-owner",
  );
  const [authMode, setAuthMode] = useState<AuthMode>("password");
  const [currentUser, setCurrentUser] = useState<Participant | null>(null);
  const [lanIp, setLanIp] = useState("");
  const [inspectorTab, setInspectorTab] = useState<"members" | "review">("members");
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [auditLogs, setAuditLogs] = useState<AuditLogItem[]>([]);
  const [messagesByRoom, setMessagesByRoom] = useState<Record<string, ChatMessage[]>>({});
  const [unreadMentions, setUnreadMentions] = useState<Record<string, number>>({});
  const [wsConnected, setWsConnected] = useState(false);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [notifyPermission, setNotifyPermission] = useState<
    NotificationPermission | "unsupported"
  >(() => ("Notification" in window ? Notification.permission : "unsupported"));

  const [agentModalState, setAgentModalState] = useState<{
    open: boolean;
    initialAgent: Participant | null;
  }>({ open: false, initialAgent: null });
  const [adminModalState, setAdminModalState] = useState<{
    open: boolean;
    tab: "create" | "manage";
    focusUserId: string | null;
  }>({ open: false, tab: "create", focusUserId: null });
  const [inviteOpen, setInviteOpen] = useState(false);
  const [joinOpen, setJoinOpen] = useState(false);
  const [roomModalOpen, setRoomModalOpen] = useState(false);
  const [todoOpen, setTodoOpen] = useState(() => isTodoBoardUrl());
  const [todoUnclaimedCount, setTodoUnclaimedCount] = useState(0);
  const [externalMention, setExternalMention] = useState<{ name: string; seq: number } | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const stateRef = useRef({
    currentRoomId,
    currentSenderId,
    rooms,
    participants,
    authMode,
    currentUser,
  });
  stateRef.current = {
    currentRoomId,
    currentSenderId,
    rooms,
    participants,
    authMode,
    currentUser,
  };

  const showToast = useCallback((title: string, body: string, roomId: string | null = null) => {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    setToasts((prev) => [...prev, { id, title, body, roomId }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 6000);
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const loadRoomMessages = useCallback(async (roomId: string) => {
    const data = await api.listMessages(roomId);
    setMessagesByRoom((prev) => ({ ...prev, [roomId]: data.messages }));
  }, []);

  const loadTasks = useCallback(async (ownerId: string) => {
    if (!ownerId) return;
    try {
      const data = await api.listTasks(ownerId);
      setTasks(data.tasks || []);
    } catch {
      // Ignore transient errors
    }
  }, []);

  const loadAuditLogs = useCallback(async () => {
    if (!currentSenderId) return;
    try {
      const data = await api.listAuditLogs(currentSenderId, 20);
      setAuditLogs(data.audit_logs || []);
    } catch {
      // Ignore
    }
  }, [currentSenderId]);

  const loadTodoSummary = useCallback(async () => {
    try {
      const resp = await fetch("/todo/api/health", { cache: "no-store" });
      if (!resp.ok) return;
      const data = (await resp.json()) as { counts?: { unclaimed?: number } };
      if (typeof data?.counts?.unclaimed === "number") {
        setTodoUnclaimedCount(data.counts.unclaimed);
      }
    } catch {
      // Ignore when standalone Vite or offline
    }
  }, []);

  const openTodoBoard = useCallback(() => {
    const { authMode: mode, currentUser: user } = stateRef.current;
    if (mode === "password" && !user) {
      showToast("请先登录", "登录 AgentHub 后才能打开团队看板");
      return;
    }
    if (!isTodoBoardUrl()) {
      window.history.pushState({ todoOpen: true }, "", "/board");
    }
    setTodoOpen(true);
  }, [showToast]);

  const closeTodoBoard = useCallback(() => {
    if (isTodoBoardUrl()) {
      window.history.pushState({ todoOpen: false }, "", "/");
    }
    setTodoOpen(false);
  }, []);

  const selectRoom = useCallback(
    (roomId: string) => {
      setCurrentRoomId(roomId);
      setUnreadMentions((prev) => {
        if (!(roomId in prev)) return prev;
        const copy = { ...prev };
        delete copy[roomId];
        return copy;
      });
      void loadRoomMessages(roomId);
    },
    [loadRoomMessages],
  );

  const upsertTask = useCallback((task: TaskItem) => {
    setTasks((prev) => {
      const idx = prev.findIndex((t) => t.id === task.id);
      if (idx >= 0) {
        const next = [...prev];
        next[idx] = task;
        return next;
      }
      return [task, ...prev];
    });
  }, []);

  const notifyIfMentioned = useCallback(
    (msg: ChatMessage, roomNameFromEvent?: string, mentionedHumanIds: string[] = []) => {
      const { participants: allP, currentSenderId: senderId, rooms: allR, currentRoomId: curRoom } =
        stateRef.current;
      const me =
        allP.find((p) => p.id === senderId) || allP.find((p) => p.kind === "human");
      if (!me || msg.sender_id === me.id) return;

      const mentions = (msg.mentions || []).map((x) => x.toLowerCase());
      const isMentioned =
        mentionedHumanIds.includes(me.id) ||
        mentions.includes((me.display_name || "").toLowerCase()) ||
        mentions.includes(me.handle.toLowerCase()) ||
        mentions.includes("all") ||
        mentions.includes("everyone");
      if (!isMentioned) return;

      const roomName =
        roomNameFromEvent || allR.find((r) => r.id === msg.room_id)?.name || msg.room_id;
      const title = `「#${roomName}」${msg.sender_name} @了你`;
      const body = msg.content.slice(0, 120);
      playMentionChime();
      showToast(title, body, msg.room_id);

      if (msg.room_id !== curRoom) {
        setUnreadMentions((prev) => ({
          ...prev,
          [msg.room_id]: (prev[msg.room_id] || 0) + 1,
        }));
      }

      if ("Notification" in window && Notification.permission === "granted") {
        const n = new Notification(title, { body, tag: `mention-${msg.id}` });
        n.onclick = () => {
          window.focus();
          selectRoom(msg.room_id);
          n.close();
        };
      }
    },
    [selectRoom, showToast],
  );

  const connectWS = useCallback(() => {
    const { authMode: mode, currentUser: user } = stateRef.current;
    if (mode === "password" && !user) return;
    if (
      wsRef.current &&
      (wsRef.current.readyState === WebSocket.OPEN ||
        wsRef.current.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/user`);
    wsRef.current = ws;

    ws.onopen = () => {
      setWsConnected(true);
    };

    ws.onclose = () => {
      setWsConnected(false);
      if (wsRef.current === ws) {
        wsRef.current = null;
      }
      const latest = stateRef.current;
      if (latest.authMode !== "password" || latest.currentUser) {
        if (reconnectTimerRef.current) window.clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = window.setTimeout(connectWS, 2000);
      }
    };

    ws.onmessage = (ev) => {
      if (typeof ev.data !== "string") return;
      const event = JSON.parse(ev.data) as ServerWsEvent;
      if (!event || typeof event !== "object" || typeof event.type !== "string") return;

      if (event.type === "presence.snapshot") {
        setParticipants(event.participants);
      } else if (event.type === "rooms.snapshot") {
        setRooms(event.rooms);
      } else if (event.type === "message.created") {
        const msg = event.message;
        setMessagesByRoom((prev) => {
          const list = prev[msg.room_id] || [];
          if (list.some((m) => m.id === msg.id)) return prev;
          return { ...prev, [msg.room_id]: [...list, msg] };
        });
        notifyIfMentioned(msg, event.room_name, event.mentioned_human_ids || []);
      } else if (event.type === "agent.offline_queued") {
        showToast(
          "对方电脑当前离线",
          `「${event.agent_name || "Bot"}」当前离线，消息已排队，上线后自动处理`,
          event.room_id || null,
        );
      } else if (event.type === "task.upsert") {
        upsertTask(event.task);
      } else if (event.type === "agent.progress") {
        setParticipants((prev) =>
          prev.map((p) =>
            p.id === event.agent_id
              ? {
                  ...p,
                  status: "thinking",
                  status_room_id: event.room_id,
                  status_detail: event.stage || "",
                }
              : p,
          ),
        );
      } else if (event.type === "error") {
        showToast("操作被拒绝", event.error || "权限不足");
      }
    };
  }, [notifyIfMentioned, showToast, upsertTask]);

  const bootstrap = useCallback(async () => {
    try {
      const data = await api.bootstrap();
      setRooms(data.rooms);
      setParticipants(data.participants);
      setAuthMode(data.auth_mode || "password");
      setCurrentUser(data.current_user || null);
      setLanIp(data.lan_ip || "");

      let nextSenderId = stateRef.current.currentSenderId;
      if (data.auth_mode === "password") {
        if (!data.current_user) {
          return;
        }
        if (
          !data.current_user.is_admin ||
          !data.participants.find((p) => p.id === nextSenderId && p.kind === "human")
        ) {
          nextSenderId = data.current_user.id;
        }
      } else if (!data.participants.find((p) => p.id === nextSenderId)) {
        const firstHuman = data.participants.find((p) => p.kind === "human");
        if (firstHuman) nextSenderId = firstHuman.id;
      }
      setCurrentSenderId(nextSenderId);

      let nextRoomId = stateRef.current.currentRoomId;
      if (data.rooms.length && !data.rooms.find((r) => r.id === nextRoomId)) {
        nextRoomId = data.rooms[0].id;
        setCurrentRoomId(nextRoomId);
      }

      stateRef.current.authMode = data.auth_mode || "password";
      stateRef.current.currentUser = data.current_user || null;
      await Promise.all([loadRoomMessages(nextRoomId), loadTasks(nextSenderId)]);
      connectWS();
    } catch (err) {
      console.error("[AgentHub] bootstrap failed:", err);
      const msg = err instanceof Error ? err.message : String(err);
      showToast(
        "无法连接服务端",
        `请确认 AgentHub Server 已启动并通过 ${window.location.origin} 访问（${msg}）`,
      );
    }
  }, [connectWS, loadRoomMessages, loadTasks, showToast]);

  useEffect(() => {
    void bootstrap();
    void loadTodoSummary();
    const todoTimer = window.setInterval(() => void loadTodoSummary(), 30000);
    return () => {
      window.clearInterval(todoTimer);
      if (reconnectTimerRef.current) window.clearTimeout(reconnectTimerRef.current);
      wsRef.current?.close();
    };
  }, [bootstrap, loadTodoSummary]);

  useEffect(() => {
    const syncFromUrl = () => {
      setTodoOpen(isTodoBoardUrl());
    };
    window.addEventListener("popstate", syncFromUrl);
    window.addEventListener("hashchange", syncFromUrl);
    return () => {
      window.removeEventListener("popstate", syncFromUrl);
      window.removeEventListener("hashchange", syncFromUrl);
    };
  }, []);

  useEffect(() => {
    if (!todoOpen) {
      void loadTodoSummary();
      return;
    }
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        closeTodoBoard();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [todoOpen, loadTodoSummary, closeTodoBoard]);

  const currentRoom = useMemo(
    () => rooms.find((r) => r.id === currentRoomId),
    [rooms, currentRoomId],
  );

  const roomMembers = useMemo(() => {
    if (!currentRoom?.member_ids) return participants;
    const set = new Set(currentRoom.member_ids);
    return participants.filter((p) => set.has(p.id));
  }, [currentRoom, participants]);

  const humans = useMemo(
    () => participants.filter((p) => p.kind === "human"),
    [participants],
  );

  const actingUser = useMemo(
    () =>
      participants.find((p) => p.id === currentSenderId) ||
      participants.find((p) => p.kind === "human"),
    [participants, currentSenderId],
  );

  const handleAuthenticated = async (user: Participant) => {
    setCurrentUser(user);
    setCurrentSenderId(user.id);
    await bootstrap();
  };

  const handleLogout = async () => {
    await api.logout();
    setCurrentUser(null);
    setCurrentSenderId("");
    localStorage.removeItem("agenthub_user_id");
    wsRef.current?.close();
    wsRef.current = null;
    setWsConnected(false);
  };

  const handleSendMessage = async (content: string): Promise<boolean> => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(
        JSON.stringify({
          type: "message.send",
          room_id: currentRoomId,
          sender_id: currentSenderId,
          content,
        }),
      );
      return true;
    }
    try {
      const data = await api.postMessage(currentRoomId, currentSenderId, content);
      setMessagesByRoom((prev) => {
        const list = prev[currentRoomId] || [];
        if (list.some((m) => m.id === data.message.id)) return prev;
        return { ...prev, [currentRoomId]: [...list, data.message] };
      });
      return true;
    } catch (err) {
      showToast("发送失败", err instanceof Error ? err.message : "无法连接到服务端");
      return false;
    }
  };

  const handleRequestNotify = async () => {
    if (typeof Notification === "undefined") {
      window.alert("当前浏览器不支持 Web Notification API");
      return;
    }
    const perm = await Notification.requestPermission();
    setNotifyPermission(perm);
    if (perm === "granted") {
      new Notification("AgentHub 桌面通知已就绪", {
        body: "当群里有用户或 AI Agent @你 时，会立刻弹出提醒。",
      });
    }
  };

  const handleCopyInviteCode = async () => {
    if (!currentRoom?.invite_code) return;
    try {
      await navigator.clipboard.writeText(currentRoom.invite_code);
      showToast(
        "已复制群组邀请码",
        `把 ${currentRoom.invite_code} 发给朋友，TA 可带自己的 Agent 一起加入「${currentRoom.name}」`,
        currentRoom.id,
      );
    } catch {
      window.prompt("复制邀请码：", currentRoom.invite_code);
    }
  };

  const handleShowAgentCommand = async (agentId: string) => {
    try {
      const res = await api.getAgentDetail(agentId);
      setAgentModalState({ open: true, initialAgent: res.agent });
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "获取接入命令失败");
    }
  };

  const handleDeleteAgent = async (agentId: string, displayName: string) => {
    if (
      !window.confirm(
        `确定要删除 Bot「${displayName}」吗？删除后其正在运行的 Daemon 连接会被断开。`,
      )
    ) {
      return;
    }
    try {
      await api.deleteAgent(agentId);
      showToast("已删除 Bot", `「${displayName}」已从系统中移除`);
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleCreateTaskFromMessage = async (msg: ChatMessage) => {
    try {
      const res = await api.createTask({
        room_id: currentRoomId,
        source_message_id: msg.id,
        title: (msg.content || "").trim().slice(0, 60) || "消息转待审任务",
        requester_id: msg.sender_id,
        assignee_agent_id: msg.sender_kind === "agent" ? msg.sender_id : "",
        owner_id: currentSenderId,
        status: "waiting_owner",
        summary: msg.content,
      });
      upsertTask(res.task);
      setInspectorTab("review");
    } catch (err) {
      showToast("操作失败", err instanceof Error ? err.message : "创建任务失败");
    }
  };

  const handleDecideTask = async (taskId: string, status: "accepted" | "rejected") => {
    try {
      const res = await api.updateTaskStatus(taskId, status);
      upsertTask(res.task);
      showToast(
        status === "accepted" ? "已采纳任务结果" : "已驳回任务结果",
        res.task.title,
        res.task.room_id,
      );
    } catch (err) {
      showToast("操作失败", err instanceof Error ? err.message : "操作失败");
    }
  };

  const handleAddHumanDev = async () => {
    const name = window.prompt("输入新用户昵称（例如：Bob）");
    if (!name) return;
    const handle =
      name.toLowerCase().replace(/[^a-z0-9_-]/g, "") || `user${Date.now() % 1000}`;
    try {
      const res = await api.createHumanDev({
        handle,
        display_name: name,
        room_ids: [currentRoomId],
      });
      setCurrentSenderId(res.user.id);
      localStorage.setItem("agenthub_user_id", res.user.id);
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "创建用户失败");
    }
  };

  return (
    <>
      <ToastStack toasts={toasts} onDismiss={dismissToast} onSelectRoom={selectRoom} />

      <Sidebar
        wsConnected={wsConnected}
        rooms={rooms}
        currentRoomId={currentRoomId}
        unreadMentions={unreadMentions}
        authMode={authMode}
        currentUser={currentUser}
        humans={humans}
        currentSenderId={currentSenderId}
        onSelectRoom={selectRoom}
        onOpenJoinModal={() => setJoinOpen(true)}
        onOpenRoomModal={() => setRoomModalOpen(true)}
        onAddHumanDev={() => void handleAddHumanDev()}
        onOpenAdminModal={() =>
          setAdminModalState({ open: true, tab: "create", focusUserId: null })
        }
        onLogout={() => void handleLogout()}
        onChangeSender={(sid) => {
          if (authMode === "password" && !currentUser?.is_admin) return;
          setCurrentSenderId(sid);
          localStorage.setItem("agenthub_user_id", sid);
          void loadTasks(sid);
        }}
      />

      <ChatPane
        room={currentRoom}
        roomMembers={roomMembers}
        allParticipants={participants}
        messages={messagesByRoom[currentRoomId] || []}
        currentSenderId={currentSenderId}
        currentUser={actingUser}
        notifyPermission={notifyPermission}
        onRequestNotify={() => void handleRequestNotify()}
        onCopyInviteCode={() => void handleCopyInviteCode()}
        onOpenInviteMembers={() => setInviteOpen(true)}
        onSendMessage={handleSendMessage}
        onCreateTaskFromMessage={(msg) => void handleCreateTaskFromMessage(msg)}
        onOpenTodoBoard={openTodoBoard}
        todoUnclaimedCount={todoUnclaimedCount}
        externalInsertMention={externalMention}
      />

      <InspectorPanel
        tab={inspectorTab}
        onSwitchTab={(t) => {
          setInspectorTab(t);
          if (t === "review") void loadTasks(currentSenderId);
        }}
        room={currentRoom}
        roomMembers={roomMembers}
        authMode={authMode}
        currentUser={currentUser}
        currentSenderId={currentSenderId}
        tasks={tasks}
        auditLogs={auditLogs}
        onInsertMention={(name) =>
          setExternalMention((prev) => ({ name, seq: (prev?.seq || 0) + 1 }))
        }
        onOpenInviteMembers={() => setInviteOpen(true)}
        onOpenAgentModal={() => setAgentModalState({ open: true, initialAgent: null })}
        onShowAgentCommand={(id) => void handleShowAgentCommand(id)}
        onDeleteAgent={(id, name) => void handleDeleteAgent(id, name)}
        onUpdateTriggerMode={(id, mode) => void api.updateAgentTriggerMode(id, mode)}
        onUpdateRoomHops={(hops) => void api.updateRoomHops(currentRoomId, hops)}
        onOpenAdminSetPassword={(uid) =>
          setAdminModalState({ open: true, tab: "manage", focusUserId: uid })
        }
        onRefreshTasks={() => void loadTasks(currentSenderId)}
        onDecideTask={(tid, st) => void handleDecideTask(tid, st)}
        onLoadAuditLogs={() => void loadAuditLogs()}
      />

      <AuthModal
        open={authMode === "password" && !currentUser}
        onAuthenticated={handleAuthenticated}
      />

      <AdminUsersModal
        open={adminModalState.open}
        initialTab={adminModalState.tab}
        focusUserId={adminModalState.focusUserId}
        participants={participants}
        currentUser={currentUser}
        lanIp={lanIp}
        onClose={() => setAdminModalState((s) => ({ ...s, open: false }))}
        onToast={(title, body) => showToast(title, body)}
        onUsersChanged={async (removedIds) => {
          if (removedIds && removedIds.length > 0) {
            const set = new Set(removedIds);
            setParticipants((prev) => prev.filter((p) => !set.has(p.id)));
            if (set.has(currentSenderId) && currentUser) {
              setCurrentSenderId(currentUser.id);
            }
          } else {
            const data = await api.bootstrap();
            setParticipants(data.participants);
          }
        }}
      />

      <AgentModal
        open={agentModalState.open}
        initialAgent={agentModalState.initialAgent}
        currentRoomId={currentRoomId}
        currentUser={actingUser}
        lanIp={lanIp}
        onClose={() => setAgentModalState({ open: false, initialAgent: null })}
        onToast={(title, body) => showToast(title, body)}
      />

      <InviteMembersModal
        open={inviteOpen}
        room={currentRoom}
        participants={participants}
        onClose={() => setInviteOpen(false)}
      />

      <JoinModal
        open={joinOpen}
        currentSenderId={currentSenderId}
        onClose={() => setJoinOpen(false)}
        onJoined={selectRoom}
      />

      <RoomModal
        open={roomModalOpen}
        currentSenderId={currentSenderId}
        onClose={() => setRoomModalOpen(false)}
        onCreated={selectRoom}
      />

      {todoOpen && (authMode !== "password" || currentUser) && (
        <div className="todo-overlay" role="dialog" aria-modal="true" aria-label="Team Todo 协作看板">
          <div className="todo-overlay-bar">
            <div className="todo-overlay-left">
              <button
                type="button"
                className="pill-btn"
                onClick={closeTodoBoard}
              >
                ← 返回群聊
              </button>
              <span className="todo-overlay-title">Team Todo · 团队与 Agent 任务看板</span>
            </div>
            <div className="todo-overlay-actions">
              <a
                className="pill-btn"
                href="/todo/"
                target="_blank"
                rel="noreferrer"
                style={{ textDecoration: "none" }}
              >
                新标签页打开 ↗
              </a>
              <button
                type="button"
                className="avatar-popup-close"
                onClick={closeTodoBoard}
                title="关闭看板 (Esc)"
                aria-label="关闭看板"
              >
                ×
              </button>
            </div>
          </div>
          <iframe
            src="/todo/"
            className="todo-iframe"
            title="Team Todo 协作看板"
          />
        </div>
      )}
    </>
  );
}
