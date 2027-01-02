import type {
  AgentWakeConfig,
  AgentWakeTestResult,
  AuditLogItem,
  BootstrapPayload,
  ChatMessage,
  OnboardCodePayload,
  Participant,
  Room,
  TaskItem,
} from "../types";

async function jsonReq<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  const data: unknown = await res.json().catch(() => ({}));
  if (!res.ok) {
    const errMsg =
      data && typeof data === "object" && "error" in data && typeof data.error === "string"
        ? data.error
        : `HTTP ${res.status}`;
    throw new Error(errMsg);
  }
  return data as T;
}

export const api = {
  bootstrap: () => jsonReq<BootstrapPayload>("/api/bootstrap"),

  login: (handle: string, password: string) =>
    jsonReq<{ user: Participant }>("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ handle, password }),
    }),

  register: (handle: string, display_name: string, password: string) =>
    jsonReq<{ user: Participant }>("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ handle, display_name, password }),
    }),

  logout: () => jsonReq<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),

  changePassword: (old_password: string, new_password: string) =>
    jsonReq<{ ok: boolean }>("/api/auth/change-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old_password, new_password }),
    }),

  adminCreateUser: (payload: {
    handle: string;
    display_name: string;
    password: string;
    is_admin: boolean;
  }) =>
    jsonReq<{ user: Participant }>("/api/admin/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  adminSetUserPassword: (userId: string, password: string) =>
    jsonReq<{ ok: boolean; user: Participant }>(`/api/admin/users/${encodeURIComponent(userId)}/password`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password }),
    }),

  adminDeleteUser: (userId: string) =>
    jsonReq<{ deleted_user: string; deleted_agents: string[] }>(
      `/api/admin/users/${encodeURIComponent(userId)}`,
      { method: "DELETE" },
    ),

  createHumanDev: (payload: { handle: string; display_name: string; room_ids: string[] }) =>
    jsonReq<{ user: Participant }>("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  listMessages: (roomId: string) =>
    jsonReq<{ room_id: string; messages: ChatMessage[] }>(
      `/api/rooms/${encodeURIComponent(roomId)}/messages`,
    ),

  postMessage: (roomId: string, sender_id: string, content: string) =>
    jsonReq<{ message: ChatMessage }>(`/api/rooms/${encodeURIComponent(roomId)}/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sender_id, content }),
    }),

  createRoom: (payload: {
    name: string;
    description: string;
    creator_id: string;
    include_owned_agents: boolean;
  }) =>
    jsonReq<{ room: Room }>("/api/rooms", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  updateRoomHops: (roomId: string, max_agent_hops: number) =>
    jsonReq<{ room: Room }>(`/api/rooms/${encodeURIComponent(roomId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ max_agent_hops }),
    }),

  addRoomMembers: (roomId: string, participant_ids: string[], include_owned_agents: boolean) =>
    jsonReq<{ room: Room }>(`/api/rooms/${encodeURIComponent(roomId)}/members`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ participant_ids, include_owned_agents }),
    }),

  joinRoomByCode: (invite_code: string, participant_id: string, include_owned_agents: boolean) =>
    jsonReq<{ room: Room }>("/api/rooms/join", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ invite_code, participant_id, include_owned_agents }),
    }),

  createAgent: (payload: {
    display_name: string;
    owner_id: string;
    role_desc: string;
    trigger_mode: string;
    avatar: string;
    room_ids: string[];
  }) =>
    jsonReq<{ agent: Participant }>("/api/agents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  getAgentDetail: (agentId: string) =>
    jsonReq<{ agent: Participant }>(`/api/agents/${encodeURIComponent(agentId)}`),

  updateAgentTriggerMode: (agentId: string, trigger_mode: string) =>
    jsonReq<{ agent: Participant }>(`/api/agents/${encodeURIComponent(agentId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ trigger_mode }),
    }),

  deleteAgent: (agentId: string) =>
    jsonReq<{ deleted: string }>(`/api/agents/${encodeURIComponent(agentId)}`, { method: "DELETE" }),

  createAgentOnboardCode: async (
    agentId: string,
    opts?: {
      room_id?: string;
      cli_tool?: string;
      background_service?: boolean;
      no_collector?: boolean;
      interval_minutes?: number;
      preset?: string;
    },
  ): Promise<OnboardCodePayload> => {
    const res = await jsonReq<OnboardCodePayload | { onboard: OnboardCodePayload }>(
      `/api/agents/${encodeURIComponent(agentId)}/onboard-code`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(opts || {}),
      },
    );
    return "onboard" in res && res.onboard ? res.onboard : (res as OnboardCodePayload);
  },

  getAgentWake: async (agentId: string): Promise<AgentWakeConfig> => {
    const res = await jsonReq<AgentWakeConfig | { wake: AgentWakeConfig }>(
      `/api/agents/${encodeURIComponent(agentId)}/wake`,
    );
    return "wake" in res && res.wake ? res.wake : (res as AgentWakeConfig);
  },

  updateAgentWake: async (
    agentId: string,
    payload: {
      kind: string;
      url: string;
      secret?: string;
      signed?: boolean;
      enabled?: boolean;
    },
  ): Promise<AgentWakeConfig> => {
    const res = await jsonReq<AgentWakeConfig | { wake: AgentWakeConfig }>(
      `/api/agents/${encodeURIComponent(agentId)}/wake`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
    );
    return "wake" in res && res.wake ? res.wake : (res as AgentWakeConfig);
  },

  testAgentWake: (agentId: string) =>
    jsonReq<AgentWakeTestResult>(`/api/agents/${encodeURIComponent(agentId)}/wake/test`, {
      method: "POST",
    }),

  deleteAgentWake: (agentId: string) =>
    jsonReq<{ ok?: boolean; deleted?: boolean }>(
      `/api/agents/${encodeURIComponent(agentId)}/wake`,
      { method: "DELETE" },
    ),

  listTasks: (ownerId: string) =>
    jsonReq<{ tasks: TaskItem[] }>(`/api/tasks?owner_id=${encodeURIComponent(ownerId)}`),

  createTask: (payload: {
    room_id: string;
    source_message_id?: number;
    title: string;
    requester_id: string;
    assignee_agent_id: string;
    owner_id: string;
    status: string;
    summary: string;
  }) =>
    jsonReq<{ task: TaskItem }>("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  updateTaskStatus: (taskId: string, status: "accepted" | "rejected") =>
    jsonReq<{ task: TaskItem }>(`/api/tasks/${encodeURIComponent(taskId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
    }),

  listAuditLogs: (ownerId: string, limit = 20) =>
    jsonReq<{ audit_logs: AuditLogItem[] }>(
      `/api/audit-logs?owner_id=${encodeURIComponent(ownerId)}&limit=${limit}`,
    ),
};
