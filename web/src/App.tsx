import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AdminUsersModal } from "./components/AdminUsersModal";
import { AgentModal } from "./components/AgentModal";
import { AuthModal } from "./components/AuthModal";
import { ChatPane } from "./components/ChatPane";
import { InspectorPanel } from "./components/InspectorPanel";
import { MePanel } from "./components/MePanel";
import { MobileTabBar, type MobileTabId } from "./components/MobileTabBar";
import { RoomInfoSheet } from "./components/RoomInfoSheet";
import { InviteMembersModal, JoinModal, RoomModal } from "./components/RoomModals";
import { Sidebar } from "./components/Sidebar";
import { ToastStack } from "./components/ToastStack";
import type {
  AuditLogItem,
  AuthMode,
  ChatMessage,
  ConsoleWsEvent,
  Participant,
  Room,
  RoomLastMessage,
  ServerWsEvent,
  TaskItem,
  ToastItem,
} from "./types";
import { api } from "./utils/api";
import { avatarSvgFor } from "./utils/avatars";
import { fmtTime } from "./utils/markdown";
import {
  applyFontScale,
  applyTheme,
  clearPwaUserState,
  getStoredFontScale,
  getStoredSoundEnabled,
  getStoredTheme,
  isIosSafari,
  isStandaloneMode,
  registerServiceWorker,
  setStoredSoundEnabled,
  subscribeInstallPrompt,
  subscribeSystemTheme,
  syncAppBadge,
  triggerInstallPrompt,
  type BeforeInstallPromptEvent,
  type FontScale,
  type ThemeMode,
} from "./utils/pwa";

type ParsedRoute =
  | { view: "home" }
  | { view: "room"; roomId: string }
  | { view: "console" }
  | { view: "board" };

function parseLocationRoute(): ParsedRoute {
  const path = window.location.pathname.replace(/\/+$/, "") || "/";
  if (path === "/board" || path === "/team-todo" || window.location.hash === "#todo") {
    return { view: "board" };
  }
  if (path === "/console") {
    return { view: "console" };
  }
  const roomMatch = path.match(/^\/rooms\/([^/]+)$/);
  if (roomMatch) {
    try {
      return { view: "room", roomId: decodeURIComponent(roomMatch[1]) };
    } catch {
      return { view: "room", roomId: roomMatch[1] };
    }
  }
  return { view: "home" };
}

function pushPathIfNeeded(targetPath: string): void {
  const current = window.location.pathname + window.location.hash;
  if (current !== targetPath) {
    window.history.pushState(null, "", targetPath);
  }
}

function formatConversationTime(ts: number): string {
  const date = new Date(ts * 1000);
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (sameDay) {
    return fmtTime(ts);
  }
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${month}-${day}`;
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

const TASK_STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  pre_processing: "预处理中",
  waiting_owner: "待我审阅",
  accepted: "已采纳",
  rejected: "已驳回",
};

export function App() {
  const initialRoute = useMemo(() => parseLocationRoute(), []);

  const [rooms, setRooms] = useState<Room[]>([]);
  const [participants, setParticipants] = useState<Participant[]>([]);
  const [currentRoomId, setCurrentRoomId] = useState(() =>
    initialRoute.view === "room" ? initialRoute.roomId : "general",
  );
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
  const [consoleEvents, setConsoleEvents] = useState<ConsoleWsEvent[]>([]);
  const [wsConnected, setWsConnected] = useState(false);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [notifyPermission, setNotifyPermission] = useState<
    NotificationPermission | "unsupported"
  >(() => ("Notification" in window ? Notification.permission : "unsupported"));

  // Responsive breakpoints
  const [isMobile, setIsMobile] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches,
  );
  const [isTablet, setIsTablet] = useState(
    () =>
      typeof window !== "undefined" &&
      window.matchMedia("(min-width: 768px) and (max-width: 1179px)").matches,
  );

  // Navigation states
  const [desktopSection, setDesktopSection] = useState<"chat" | "console">(() =>
    initialRoute.view === "console" ? "console" : "chat",
  );
  const [mobileTab, setMobileTab] = useState<MobileTabId>(() =>
    initialRoute.view === "console" ? "console" : "chats",
  );
  const [mobileRoomOpen, setMobileRoomOpen] = useState(() => initialRoute.view === "room");
  const [mobileTodoSubTab, setMobileTodoSubTab] = useState<"review" | "bots" | "board">("review");
  const [chatSearchQuery, setChatSearchQuery] = useState("");
  const [mobilePlusMenuOpen, setMobilePlusMenuOpen] = useState(false);
  const [roomInfoOpen, setRoomInfoOpen] = useState(false);
  const [inspectorDrawerOpen, setInspectorDrawerOpen] = useState(false);

  // Appearance & PWA states
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => getStoredTheme());
  const [fontScale, setFontScale] = useState<FontScale>(() => getStoredFontScale());
  const [soundEnabled, setSoundEnabled] = useState<boolean>(() => getStoredSoundEnabled());
  const [installPrompt, setInstallPrompt] = useState<BeforeInstallPromptEvent | null>(null);
  const [standaloneApp, setStandaloneApp] = useState<boolean>(() => isStandaloneMode());
  const iosSafariBrowser = useMemo(() => isIosSafari(), []);

  // Modals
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
  const [todoOpen, setTodoOpen] = useState(() => initialRoute.view === "board");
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
    isMobile,
    mobileRoomOpen,
    soundEnabled,
  });
  stateRef.current = {
    currentRoomId,
    currentSenderId,
    rooms,
    participants,
    authMode,
    currentUser,
    isMobile,
    mobileRoomOpen,
    soundEnabled,
  };

  // Sync responsive matchMedia listeners
  useEffect(() => {
    const mobileMql = window.matchMedia("(max-width: 767px)");
    const tabletMql = window.matchMedia("(min-width: 768px) and (max-width: 1179px)");
    const update = () => {
      setIsMobile(mobileMql.matches);
      setIsTablet(tabletMql.matches);
      if (!tabletMql.matches) {
        setInspectorDrawerOpen(false);
      }
      if (!mobileMql.matches) {
        setRoomInfoOpen(false);
        setMobilePlusMenuOpen(false);
      }
    };
    update();
    mobileMql.addEventListener("change", update);
    tabletMql.addEventListener("change", update);
    return () => {
      mobileMql.removeEventListener("change", update);
      tabletMql.removeEventListener("change", update);
    };
  }, []);

  // Sync theme, system theme listener & font scale
  useEffect(() => {
    applyTheme(themeMode);
    if (themeMode !== "system") return;
    return subscribeSystemTheme(() => {
      applyTheme("system");
    });
  }, [themeMode]);

  useEffect(() => {
    applyFontScale(fontScale);
  }, [fontScale]);

  // Subscribe PWA beforeinstallprompt & display-mode changes
  useEffect(() => {
    const unsubPrompt = subscribeInstallPrompt((ev) => {
      setInstallPrompt(ev);
      if (!ev) setStandaloneApp(isStandaloneMode());
    });
    return unsubPrompt;
  }, []);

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
    try {
      const data = await api.listMessages(roomId);
      setMessagesByRoom((prev) => ({ ...prev, [roomId]: data.messages }));
    } catch {
      // Ignore transient load errors
    }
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

  const selectRoom = useCallback(
    (roomId: string, options?: { pushUrl?: boolean; openMobileChat?: boolean }) => {
      const shouldPush = options?.pushUrl ?? true;
      const shouldOpenMobile = options?.openMobileChat ?? true;
      setCurrentRoomId(roomId);
      setDesktopSection("chat");
      setTodoOpen(false);
      if (shouldOpenMobile) {
        setMobileTab("chats");
        setMobileRoomOpen(true);
      }
      setUnreadMentions((prev) => {
        if (!(roomId in prev)) return prev;
        const copy = { ...prev };
        delete copy[roomId];
        return copy;
      });
      if (shouldPush) {
        pushPathIfNeeded(`/rooms/${encodeURIComponent(roomId)}`);
      }
      void loadRoomMessages(roomId);
    },
    [loadRoomMessages],
  );

  // Register Service Worker & handle NAVIGATE_ROOM messages from SW notifications
  useEffect(() => {
    return registerServiceWorker((roomId) => {
      selectRoom(roomId, { pushUrl: true, openMobileChat: true });
    });
  }, [selectRoom]);

  const handleMobileBackToList = useCallback(() => {
    setMobileRoomOpen(false);
    setRoomInfoOpen(false);
    setMobileTab("chats");
    pushPathIfNeeded("/");
  }, []);

  const handleSwitchDesktopSection = useCallback((section: "chat" | "console") => {
    setDesktopSection(section);
    setTodoOpen(false);
    if (section === "console") {
      setInspectorDrawerOpen(false);
      pushPathIfNeeded("/console");
    } else {
      pushPathIfNeeded(`/rooms/${encodeURIComponent(stateRef.current.currentRoomId)}`);
    }
  }, []);

  const handleSelectMobileTab = useCallback(
    (tab: MobileTabId) => {
      setMobileTab(tab);
      setMobileRoomOpen(false);
      setRoomInfoOpen(false);
      setMobilePlusMenuOpen(false);
      setTodoOpen(false);
      if (tab === "console") {
        setDesktopSection("console");
        pushPathIfNeeded("/console");
      } else {
        setDesktopSection("chat");
        pushPathIfNeeded("/");
        if (tab === "todo") {
          void loadTasks(stateRef.current.currentSenderId);
          void loadTodoSummary();
        }
      }
    },
    [loadTasks, loadTodoSummary],
  );

  const openTodoBoard = useCallback(() => {
    const { authMode: mode, currentUser: user } = stateRef.current;
    if (mode === "password" && !user) {
      showToast("请先登录", "登录 AgentHub 后才能打开团队看板");
      return;
    }
    pushPathIfNeeded("/board");
    setTodoOpen(true);
  }, [showToast]);

  const closeTodoBoard = useCallback(() => {
    setTodoOpen(false);
    if (stateRef.current.isMobile) {
      if (stateRef.current.mobileRoomOpen) {
        pushPathIfNeeded(`/rooms/${encodeURIComponent(stateRef.current.currentRoomId)}`);
      } else {
        pushPathIfNeeded(mobileTab === "console" ? "/console" : "/");
      }
    } else if (desktopSection === "console") {
      pushPathIfNeeded("/console");
    } else {
      pushPathIfNeeded(`/rooms/${encodeURIComponent(stateRef.current.currentRoomId)}`);
    }
  }, [desktopSection, mobileTab]);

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
      const {
        participants: allP,
        currentSenderId: senderId,
        rooms: allR,
        currentRoomId: curRoom,
        isMobile: onMobile,
        mobileRoomOpen: roomVisibleOnMobile,
        soundEnabled: canPlaySound,
      } = stateRef.current;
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
      if (canPlaySound) playMentionChime();
      showToast(title, body, msg.room_id);

      const isViewingThisRoom =
        msg.room_id === curRoom && (!onMobile || roomVisibleOnMobile);
      if (!isViewingThisRoom) {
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
      } else if (event.type === "console.event") {
        setConsoleEvents((prev) => {
          const next = [...prev, event];
          return next.length > 200 ? next.slice(next.length - 200) : next;
        });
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

  // Browser back/forward URL synchronization
  useEffect(() => {
    const syncFromUrl = () => {
      const route = parseLocationRoute();
      if (route.view === "board") {
        setTodoOpen(true);
      } else if (route.view === "console") {
        setTodoOpen(false);
        setDesktopSection("console");
        setMobileTab("console");
        setMobileRoomOpen(false);
      } else if (route.view === "room") {
        setTodoOpen(false);
        setDesktopSection("chat");
        setMobileTab("chats");
        setMobileRoomOpen(true);
        setCurrentRoomId(route.roomId);
        void loadRoomMessages(route.roomId);
      } else {
        setTodoOpen(false);
        setDesktopSection("chat");
        setMobileRoomOpen(false);
        setRoomInfoOpen(false);
        setMobileTab((prev) => (prev === "console" ? "chats" : prev));
      }
    };
    window.addEventListener("popstate", syncFromUrl);
    window.addEventListener("hashchange", syncFromUrl);
    return () => {
      window.removeEventListener("popstate", syncFromUrl);
      window.removeEventListener("hashchange", syncFromUrl);
    };
  }, [loadRoomMessages]);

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

  const ownedAgents = useMemo(
    () => participants.filter((p) => p.kind === "agent" && p.owner_id === currentUser?.id),
    [participants, currentUser],
  );

  const senderOwnedAgents = useMemo(
    () => participants.filter((p) => p.kind === "agent" && p.owner_id === currentSenderId),
    [participants, currentSenderId],
  );

  const onlineConsoleAgentCount = useMemo(
    () =>
      ownedAgents.filter((a) => a.online && a.capabilities?.includes("collector_v1")).length,
    [ownedAgents],
  );

  const totalUnreadMentions = useMemo(
    () => Object.values(unreadMentions).reduce((acc, n) => acc + n, 0),
    [unreadMentions],
  );

  const otherRoomsUnreadCount = useMemo(
    () =>
      Object.entries(unreadMentions).reduce(
        (acc, [rid, count]) => (rid === currentRoomId ? acc : acc + count),
        0,
      ),
    [unreadMentions, currentRoomId],
  );

  const myTasks = useMemo(
    () => tasks.filter((t) => t.owner_id === currentSenderId),
    [tasks, currentSenderId],
  );

  const waitingOwnerTaskCount = useMemo(
    () => myTasks.filter((t) => t.status === "waiting_owner").length,
    [myTasks],
  );

  // Sync PWA App Badge whenever unread @ mentions or waiting_owner tasks change
  useEffect(() => {
    syncAppBadge(totalUnreadMentions + waitingOwnerTaskCount);
  }, [totalUnreadMentions, waitingOwnerTaskCount]);

  // Compute merged room previews (prefer in-memory latest message over server room.last_message)
  const roomSummaries = useMemo(() => {
    const kw = chatSearchQuery.trim().toLowerCase();
    return rooms
      .map((r) => {
        const memList = messagesByRoom[r.id];
        const latestMem = memList && memList.length > 0 ? memList[memList.length - 1] : null;
        let lastMsg: RoomLastMessage | null = r.last_message || null;
        if (latestMem && (!lastMsg || latestMem.seq >= lastMsg.seq)) {
          lastMsg = {
            seq: latestMem.seq,
            sender_name: latestMem.sender_name,
            sender_kind: latestMem.sender_kind,
            content_preview: (latestMem.content || "").replace(/\s+/g, " ").trim().slice(0, 80),
            created_at: latestMem.created_at,
          };
        }
        const memberSet = r.member_ids ? new Set(r.member_ids) : null;
        const thinkingAgent = participants.find(
          (p) =>
            p.kind === "agent" &&
            p.status === "thinking" &&
            (!memberSet || memberSet.has(p.id)) &&
            (!p.status_room_id || p.status_room_id === r.id),
        );
        return {
          room: r,
          lastMsg,
          thinkingAgent,
          unread: unreadMentions[r.id] || 0,
        };
      })
      .filter(({ room: r, lastMsg }) => {
        if (!kw) return true;
        return (
          r.name.toLowerCase().includes(kw) ||
          (r.description || "").toLowerCase().includes(kw) ||
          (lastMsg?.content_preview || "").toLowerCase().includes(kw) ||
          (lastMsg?.sender_name || "").toLowerCase().includes(kw)
        );
      });
  }, [rooms, messagesByRoom, participants, unreadMentions, chatSearchQuery]);

  const handleAuthenticated = async (user: Participant) => {
    setConsoleEvents([]);
    setCurrentUser(user);
    setCurrentSenderId(user.id);
    await bootstrap();
  };

  const handleLogout = async () => {
    await api.logout();
    clearPwaUserState();
    setCurrentUser(null);
    setCurrentSenderId("");
    setConsoleEvents([]);
    setUnreadMentions({});
    setTasks([]);
    setAuditLogs([]);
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
      if (isMobile) {
        showToast("已转为待审任务", "可在底部「助手待办 → 待我审阅」中查看并处理");
      } else {
        setInspectorTab("review");
        if (isTablet) setInspectorDrawerOpen(true);
      }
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
      setConsoleEvents([]);
      localStorage.setItem("agenthub_user_id", res.user.id);
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "创建用户失败");
    }
  };

  const handleChangeSender = (sid: string) => {
    if (authMode === "password" && !currentUser?.is_admin) return;
    setCurrentSenderId(sid);
    setConsoleEvents([]);
    localStorage.setItem("agenthub_user_id", sid);
    void loadTasks(sid);
  };

  const handleCycleTheme = () => {
    setThemeMode((prev) =>
      prev === "system" ? "light" : prev === "light" ? "dark" : "system",
    );
  };

  const handleToggleSound = (enabled: boolean) => {
    setSoundEnabled(enabled);
    setStoredSoundEnabled(enabled);
  };

  const handleInstallPwa = async () => {
    const outcome = await triggerInstallPrompt();
    if (outcome === "accepted") {
      setStandaloneApp(true);
      showToast("安装已启动", "AgentHub 正在添加到您的主屏幕 / 应用列表");
    }
  };

  const renderPersonalConsole = () => {
    // WP-D: replace placeholder with <PersonalConsole currentUser={currentUser} ownedAgents={ownedAgents} consoleEvents={consoleEvents} onOpenRegisterAgent={() => setAgentModalState({ open: true, initialAgent: null })} onToast={(title, body) => showToast(title, body)} isMobile={isMobile} />
    const onlineAgents = ownedAgents.filter((a) => a.online);
    const latestEvent = consoleEvents.length > 0 ? consoleEvents[consoleEvents.length - 1] : null;
    return (
      <main className={`panel console-placeholder-panel ${isMobile ? "mobile-view-panel" : ""}`}>
        <header className={isMobile ? "mobile-top-bar" : "chat-header"}>
          <div className={isMobile ? "mobile-top-title-group" : ""}>
            <h2 className={isMobile ? "mobile-top-title" : ""}>个人工作台</h2>
            {!isMobile && (
              <p>
                {currentUser ? `${currentUser.display_name} (@${currentUser.handle})` : "未登录"} ·
                本人在线工作助手 {onlineAgents.length} / {ownedAgents.length}
              </p>
            )}
          </div>
          <button
            type="button"
            className="pill-btn"
            onClick={() => setAgentModalState({ open: true, initialAgent: null })}
          >
            + 注册 Bot
          </button>
        </header>
        <div className={isMobile ? "mobile-scroll-body" : "inspector-body"}>
          <div className="card me-stack">
            <div className="card-head" style={{ marginBottom: 0 }}>
              <h3>单 Daemon 个人工作台已就绪</h3>
              <span className="conn-pill">
                在线 {onlineConsoleAgentCount} / {ownedAgents.length}
              </span>
            </div>
            <div className="meta-small">
              本视图为个人工作台挂载点（总装阶段接入完整 <code>PersonalConsole</code> 模块）。
              已监听实时 <code>console.event</code> 通道（当前缓存事件：{consoleEvents.length} 条）。
            </div>
            {latestEvent && (
              <div className="meta-small">
                最近事件：{latestEvent.action} · {latestEvent.event}
                {latestEvent.stage ? ` (${latestEvent.stage})` : ""}
              </div>
            )}
            {ownedAgents.length === 0 ? (
              <button
                type="button"
                className="btn-black"
                onClick={() => setAgentModalState({ open: true, initialAgent: null })}
              >
                + 注册我的第一个工作助手 Bot
              </button>
            ) : (
              <div className="me-stack">
                {ownedAgents.map((a) => (
                  <div key={a.id} className="agent-row" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <div>
                      <strong>{a.display_name}</strong>{" "}
                      <span className="meta-small">@{a.handle}</span>
                    </div>
                    <span
                      style={{
                        color: a.online ? "var(--green)" : "var(--muted)",
                        fontSize: "12px",
                        fontWeight: 600,
                      }}
                    >
                      ● {a.online ? "在线" : "离线"}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </main>
    );
  };

  const renderMobileChatsTab = () => (
    <section className="mobile-view-panel">
      <header className="mobile-top-bar">
        <div className="mobile-top-title-group">
          <div className="brand-logo" style={{ width: "26px", height: "26px", fontSize: "12.5px" }}>
            P
          </div>
          <h2 className="mobile-top-title">消息</h2>
          <span className={`conn-pill ${wsConnected ? "" : "offline"}`}>
            {wsConnected ? "在线" : "重连"}
          </span>
        </div>
        <div className="mobile-plus-wrap">
          <button
            type="button"
            className="icon-tool-btn"
            aria-label="新建群聊或输入邀请码"
            onClick={() => setMobilePlusMenuOpen((v) => !v)}
          >
            <span style={{ fontSize: "19px", lineHeight: 1, fontWeight: 600 }}>+</span>
          </button>
          {mobilePlusMenuOpen && (
            <div className="mobile-plus-menu">
              <button
                type="button"
                className="mobile-plus-menu-item"
                onClick={() => {
                  setMobilePlusMenuOpen(false);
                  setRoomModalOpen(true);
                }}
              >
                + 新建群聊频道
              </button>
              <button
                type="button"
                className="mobile-plus-menu-item"
                onClick={() => {
                  setMobilePlusMenuOpen(false);
                  setJoinOpen(true);
                }}
              >
                # 输入邀请码加群
              </button>
            </div>
          )}
        </div>
      </header>

      <div className="mobile-search-bar">
        <input
          type="search"
          value={chatSearchQuery}
          onChange={(e) => setChatSearchQuery(e.target.value)}
          placeholder="搜索频道或最近消息..."
          aria-label="搜索频道或最近消息"
        />
      </div>

      <div className="mobile-room-list">
        {roomSummaries.length === 0 ? (
          <div className="mobile-empty-box">
            {chatSearchQuery ? "没有匹配的频道" : "暂无群聊频道，点击右上角 + 创建或加入"}
          </div>
        ) : (
          roomSummaries.map(({ room: r, lastMsg, thinkingAgent, unread }) => (
            <button
              key={r.id}
              type="button"
              className="mobile-room-card"
              onClick={() => selectRoom(r.id, { pushUrl: true, openMobileChat: true })}
            >
              <div className="mobile-room-avatar">#</div>
              <div className="mobile-room-body">
                <div className="mobile-room-top-row">
                  <span className="mobile-room-name">{r.name}</span>
                  <span className="mobile-room-time">
                    {lastMsg ? formatConversationTime(lastMsg.created_at) : ""}
                  </span>
                </div>
                <div className="mobile-room-bottom-row">
                  {thinkingAgent ? (
                    <span className="mobile-room-preview thinking">
                      ⚡ {thinkingAgent.display_name} 正在思考...
                    </span>
                  ) : lastMsg ? (
                    <span className="mobile-room-preview">
                      {lastMsg.sender_name}: {lastMsg.content_preview}
                    </span>
                  ) : (
                    <span className="mobile-room-preview muted">
                      {r.description || "点击进入群聊"}
                    </span>
                  )}
                  {unread > 0 && (
                    <span className="unread-badge">@{unread > 99 ? "99+" : unread}</span>
                  )}
                </div>
              </div>
            </button>
          ))
        )}
      </div>
    </section>
  );

  const renderMobileTodoTab = () => (
    <section className="mobile-view-panel">
      <header className="mobile-top-bar">
        <div className="mobile-top-title-group">
          <h2 className="mobile-top-title">助手待办</h2>
        </div>
        {mobileTodoSubTab === "bots" ? (
          <button
            type="button"
            className="pill-btn"
            onClick={() => setAgentModalState({ open: true, initialAgent: null })}
          >
            + 注册 Bot
          </button>
        ) : mobileTodoSubTab === "review" ? (
          <button
            type="button"
            className="pill-btn"
            onClick={() => void loadTasks(currentSenderId)}
          >
            刷新
          </button>
        ) : (
          <a
            className="pill-btn"
            href="/todo/"
            target="_blank"
            rel="noreferrer"
            style={{ textDecoration: "none" }}
          >
            新窗口 ↗
          </a>
        )}
      </header>

      <div className="mobile-subtab-bar">
        <div className="segmented-control">
          <button
            type="button"
            className={`segmented-btn ${mobileTodoSubTab === "review" ? "active" : ""}`}
            onClick={() => setMobileTodoSubTab("review")}
          >
            待我审阅{waitingOwnerTaskCount > 0 ? ` (${waitingOwnerTaskCount})` : ""}
          </button>
          <button
            type="button"
            className={`segmented-btn ${mobileTodoSubTab === "bots" ? "active" : ""}`}
            onClick={() => setMobileTodoSubTab("bots")}
          >
            我的助手 ({senderOwnedAgents.length})
          </button>
          <button
            type="button"
            className={`segmented-btn ${mobileTodoSubTab === "board" ? "active" : ""}`}
            onClick={() => setMobileTodoSubTab("board")}
          >
            协作看板{todoUnclaimedCount > 0 ? ` (${todoUnclaimedCount})` : ""}
          </button>
        </div>
      </div>

      {mobileTodoSubTab === "review" && (
        <div className="mobile-scroll-body">
          <div className="card">
            <div className="card-head">
              <h3>待我审阅的预处理任务</h3>
              <button
                type="button"
                className="pill-btn"
                onClick={() => void loadTasks(currentSenderId)}
              >
                刷新
              </button>
            </div>
            <div className="me-stack">
              {myTasks.length === 0 ? (
                <div className="meta-small">暂无待审阅或已处理的任务单。</div>
              ) : (
                myTasks.map((t) => (
                  <div key={t.id} className="task-card">
                    <div className="task-card-head">
                      <div className="task-title">{t.title}</div>
                      <span className={`task-status ${t.status}`}>
                        {TASK_STATUS_LABEL[t.status] || t.status}
                      </span>
                    </div>
                    <div className="meta-small">
                      发起人: <strong>{t.requester_name || t.requester_id || "同事"}</strong> ·
                      替身: {t.assignee_name || t.assignee_agent_id || "-"}
                    </div>
                    {t.summary && <div className="task-summary">{t.summary}</div>}
                    {t.artifact_ref && (
                      <div className="task-artifact">产物: {t.artifact_ref}</div>
                    )}
                    {t.status === "waiting_owner" && (
                      <div className="task-actions">
                        <button
                          type="button"
                          className="btn-reject"
                          onClick={() => void handleDecideTask(t.id, "rejected")}
                        >
                          驳回
                        </button>
                        <button
                          type="button"
                          className="btn-accept"
                          onClick={() => void handleDecideTask(t.id, "accepted")}
                        >
                          采纳
                        </button>
                      </div>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="card">
            <div className="card-head">
              <h3>近期替身审计记录</h3>
              <button type="button" className="pill-btn" onClick={() => void loadAuditLogs()}>
                查看
              </button>
            </div>
            <div className="meta-small">
              {auditLogs.length === 0 ? (
                "点击「查看」加载最近交互记录（或暂无记录）。"
              ) : (
                auditLogs.slice(0, 10).map((l) => (
                  <div
                    key={l.id}
                    style={{ padding: "7px 0", borderTop: "1px solid var(--border)" }}
                  >
                    <div>
                      <strong>{l.caller_name || l.caller_id}</strong> →{" "}
                      {l.agent_name || l.agent_id}{" "}
                      <span className="owner-tag">{l.permission_tier}</span>
                    </div>
                    <div className="meta-small">
                      {(l.prompt_preview || "").slice(0, 80)} ({l.duration_ms || 0}ms)
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}

      {mobileTodoSubTab === "bots" && (
        <div className="mobile-scroll-body">
          <div className="card">
            <div className="card-head">
              <h3>我名下的 AI Agent Bots</h3>
              <button
                type="button"
                className="pill-btn"
                onClick={() => setAgentModalState({ open: true, initialAgent: null })}
              >
                + 注册新 Bot
              </button>
            </div>
            {senderOwnedAgents.length === 0 ? (
              <div className="me-stack">
                <div className="meta-small">
                  你名下还没有注册 Bot。注册后可在电脑端运行单条命令接入群聊与个人工作台。
                </div>
                <button
                  type="button"
                  className="btn-black"
                  onClick={() => setAgentModalState({ open: true, initialAgent: null })}
                >
                  + 立即注册 Bot
                </button>
              </div>
            ) : (
              senderOwnedAgents.map((a) => (
                <div key={a.id} className="agent-row">
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "8px",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: "8px", minWidth: 0 }}>
                      <div
                        className="mascot-wrap"
                        style={{ width: "30px", height: "30px", borderRadius: "9px" }}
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
                        <span className="meta-small">@{a.handle}</span>
                      </div>
                    </div>
                    <span
                      style={{
                        color: a.online ? "var(--green)" : "var(--muted)",
                        fontSize: "12px",
                        fontWeight: 600,
                        flexShrink: 0,
                      }}
                    >
                      ● {a.status === "thinking" ? "思考中" : a.online ? "在线" : "离线"}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: "6px", marginTop: "8px", alignItems: "center" }}>
                    <select
                      style={{ marginTop: 0, flex: 1 }}
                      value={a.trigger_mode || "mention"}
                      onChange={(e) => void api.updateAgentTriggerMode(a.id, e.target.value)}
                    >
                      <option value="mention">唤醒策略：仅 @提及</option>
                      <option value="human_only">唤醒策略：仅人类消息</option>
                      <option value="all">唤醒策略：全部消息</option>
                    </select>
                    <button
                      type="button"
                      className="pill-btn"
                      onClick={() => void handleShowAgentCommand(a.id)}
                    >
                      启动命令
                    </button>
                    <button
                      type="button"
                      className="pill-btn danger-pill"
                      onClick={() => void handleDeleteAgent(a.id, a.display_name)}
                    >
                      删除
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {mobileTodoSubTab === "board" && (
        <div className="mobile-board-embed">
          <iframe
            src="/todo/"
            className="todo-iframe"
            title="Team Todo 协作看板"
          />
        </div>
      )}
    </section>
  );

  const shellClassName = isMobile
    ? "app-shell mobile-layout"
    : desktopSection === "console"
      ? "app-shell console-layout"
      : "app-shell";

  return (
    <div className={shellClassName}>
      <ToastStack
        toasts={toasts}
        onDismiss={dismissToast}
        onSelectRoom={(rid) => selectRoom(rid, { pushUrl: true, openMobileChat: true })}
      />

      {isMobile ? (
        mobileRoomOpen ? (
          <ChatPane
            isMobile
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
            otherRoomsUnreadCount={otherRoomsUnreadCount}
            onMobileBack={handleMobileBackToList}
            onOpenRoomInfo={() => setRoomInfoOpen(true)}
          />
        ) : (
          <>
            <div className="mobile-tab-viewport">
              {mobileTab === "chats" && renderMobileChatsTab()}
              {mobileTab === "todo" && renderMobileTodoTab()}
              {mobileTab === "console" && renderPersonalConsole()}
              {mobileTab === "me" && (
                <MePanel
                  wsConnected={wsConnected}
                  authMode={authMode}
                  currentUser={currentUser}
                  actingUser={actingUser}
                  humans={humans}
                  currentSenderId={currentSenderId}
                  notifyPermission={notifyPermission}
                  soundEnabled={soundEnabled}
                  themeMode={themeMode}
                  fontScale={fontScale}
                  isStandalone={standaloneApp}
                  canInstallPwa={Boolean(installPrompt)}
                  isIosSafariBrowser={iosSafariBrowser}
                  onRequestNotify={() => void handleRequestNotify()}
                  onToggleSound={handleToggleSound}
                  onChangeTheme={setThemeMode}
                  onChangeFontScale={setFontScale}
                  onInstallPwa={() => void handleInstallPwa()}
                  onOpenAdminModal={() =>
                    setAdminModalState({ open: true, tab: "create", focusUserId: null })
                  }
                  onAddHumanDev={() => void handleAddHumanDev()}
                  onChangeSender={handleChangeSender}
                  onLogout={() => void handleLogout()}
                  onToast={(title, body) => showToast(title, body)}
                />
              )}
            </div>
            <MobileTabBar
              activeTab={mobileTab}
              unreadMentionsCount={totalUnreadMentions}
              todoBadgeCount={waitingOwnerTaskCount + todoUnclaimedCount}
              onlineConsoleCount={onlineConsoleAgentCount}
              onSelectTab={handleSelectMobileTab}
            />
          </>
        )
      ) : (
        <>
          <Sidebar
            wsConnected={wsConnected}
            rooms={rooms}
            currentRoomId={currentRoomId}
            unreadMentions={unreadMentions}
            authMode={authMode}
            currentUser={currentUser}
            humans={humans}
            currentSenderId={currentSenderId}
            activeSection={desktopSection}
            onlineConsoleAgentCount={onlineConsoleAgentCount}
            themeMode={themeMode}
            onSwitchSection={handleSwitchDesktopSection}
            onCycleTheme={handleCycleTheme}
            onSelectRoom={(rid) => selectRoom(rid, { pushUrl: true, openMobileChat: false })}
            onOpenJoinModal={() => setJoinOpen(true)}
            onOpenRoomModal={() => setRoomModalOpen(true)}
            onAddHumanDev={() => void handleAddHumanDev()}
            onOpenAdminModal={() =>
              setAdminModalState({ open: true, tab: "create", focusUserId: null })
            }
            onLogout={() => void handleLogout()}
            onChangeSender={handleChangeSender}
          />

          {desktopSection === "console" ? (
            renderPersonalConsole()
          ) : (
            <>
              <ChatPane
                isTablet={isTablet}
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
                onOpenInspectorDrawer={() => setInspectorDrawerOpen(true)}
              />

              {!isTablet && (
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
              )}
            </>
          )}
        </>
      )}

      {/* Tablet Slide-Over Inspector Drawer */}
      {isTablet && desktopSection === "chat" && inspectorDrawerOpen && (
        <div
          className="inspector-drawer-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget) setInspectorDrawerOpen(false);
          }}
        >
          <div className="inspector-drawer-container">
            <InspectorPanel
              isDrawer
              onCloseDrawer={() => setInspectorDrawerOpen(false)}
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
              onInsertMention={(name) => {
                setExternalMention((prev) => ({ name, seq: (prev?.seq || 0) + 1 }));
                setInspectorDrawerOpen(false);
              }}
              onOpenInviteMembers={() => {
                setInspectorDrawerOpen(false);
                setInviteOpen(true);
              }}
              onOpenAgentModal={() => {
                setInspectorDrawerOpen(false);
                setAgentModalState({ open: true, initialAgent: null });
              }}
              onShowAgentCommand={(id) => void handleShowAgentCommand(id)}
              onDeleteAgent={(id, name) => void handleDeleteAgent(id, name)}
              onUpdateTriggerMode={(id, mode) => void api.updateAgentTriggerMode(id, mode)}
              onUpdateRoomHops={(hops) => void api.updateRoomHops(currentRoomId, hops)}
              onOpenAdminSetPassword={(uid) => {
                setInspectorDrawerOpen(false);
                setAdminModalState({ open: true, tab: "manage", focusUserId: uid });
              }}
              onRefreshTasks={() => void loadTasks(currentSenderId)}
              onDecideTask={(tid, st) => void handleDecideTask(tid, st)}
              onLoadAuditLogs={() => void loadAuditLogs()}
            />
          </div>
        </div>
      )}

      {/* Mobile Room Info Bottom Sheet */}
      <RoomInfoSheet
        open={isMobile && roomInfoOpen}
        room={currentRoom}
        roomMembers={roomMembers}
        authMode={authMode}
        currentUser={currentUser}
        onClose={() => setRoomInfoOpen(false)}
        onInsertMention={(name) =>
          setExternalMention((prev) => ({ name, seq: (prev?.seq || 0) + 1 }))
        }
        onCopyInviteCode={() => void handleCopyInviteCode()}
        onOpenInviteMembers={() => setInviteOpen(true)}
        onOpenAgentModal={() => setAgentModalState({ open: true, initialAgent: null })}
        onShowAgentCommand={(id) => void handleShowAgentCommand(id)}
        onDeleteAgent={(id, name) => void handleDeleteAgent(id, name)}
        onUpdateTriggerMode={(id, mode) => void api.updateAgentTriggerMode(id, mode)}
        onUpdateRoomHops={(hops) => void api.updateRoomHops(currentRoomId, hops)}
        onOpenAdminSetPassword={(uid) =>
          setAdminModalState({ open: true, tab: "manage", focusUserId: uid })
        }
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
        onJoined={(rid) => selectRoom(rid, { pushUrl: true, openMobileChat: isMobile })}
      />

      <RoomModal
        open={roomModalOpen}
        currentSenderId={currentSenderId}
        onClose={() => setRoomModalOpen(false)}
        onCreated={(rid) => selectRoom(rid, { pushUrl: true, openMobileChat: isMobile })}
      />

      {todoOpen && (authMode !== "password" || currentUser) && (
        <div className="todo-overlay" role="dialog" aria-modal="true" aria-label="Team Todo 协作看板">
          <div className="todo-overlay-bar">
            <div className="todo-overlay-left">
              <button type="button" className="pill-btn" onClick={closeTodoBoard}>
                ← 返回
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
          <iframe src="/todo/" className="todo-iframe" title="Team Todo 协作看板" />
        </div>
      )}
    </div>
  );
}
