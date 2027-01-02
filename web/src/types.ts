export type AuthMode = "dev" | "password";

export type WakeMode = "ws_daemon" | "webhook" | "cron_poll" | "offline";

export interface OnboardCodePayload {
  code: string;
  expires_at: number;
  ttl_seconds: number;
  hub_url: string;
  urls: {
    daemon_setup_md: string;
    daemon_sh: string;
    daemon_ps1: string;
    webhook_skill_md: string;
    cron_skill_md: string;
  };
}

export interface AgentWakeConfig {
  configured: boolean;
  kind: string;
  url: string;
  enabled: boolean;
  signed: boolean;
  has_secret?: boolean;
  checkin_interval_min: number;
  last_polled_at?: number | null;
  last_wake_at?: number | null;
  last_wake_ok?: boolean;
  last_wake_detail?: string;
}

export interface AgentWakeTestResult {
  ok: boolean;
  status?: number;
  detail?: string;
  error?: string;
  reply?: string;
}

export interface RoomLastMessage {
  seq: number;
  sender_name: string;
  sender_kind: "human" | "agent";
  content_preview: string;
  created_at: number;
}

export interface Room {
  id: string;
  name: string;
  description: string;
  invite_code?: string;
  max_agent_hops?: number;
  member_ids?: string[];
  message_count?: number;
  latest_seq?: number;
  last_message?: RoomLastMessage | null;
}

export interface ConsoleMeta {
  hostname?: string;
  platform?: string;
  collector_enabled?: boolean;
  collector_auto_run?: boolean;
  scheduler_leader?: boolean;
  privacy_mode?: "standard" | "full_owner" | "disabled" | string;
  allow_private_reads?: boolean;
  last_collected_at?: string | null;
}

export interface ConsoleWsEvent {
  type: "console.event";
  agent_id: string;
  job_id: string;
  action: string;
  event: "job.progress" | "job.done" | "job.error" | string;
  stage?: string | null;
  result?: unknown;
  error?: string | null;
}

export interface Participant {
  id: string;
  handle: string;
  display_name: string;
  kind: "human" | "agent";
  avatar_color?: string;
  avatar?: string;
  owner_id?: string;
  owner_name?: string;
  role_desc?: string;
  token?: string;
  trigger_mode?: "mention" | "all" | "human_only";
  is_admin?: boolean;
  has_password?: boolean;
  online?: boolean;
  status?: "online" | "thinking" | "offline";
  status_room_id?: string | null;
  status_detail?: string;
  wake_mode?: WakeMode;
  checkin_interval_min?: number;
  last_polled_at?: number | null;
  capabilities?: string[];
  console_meta?: ConsoleMeta | null;
}

export interface ChatMessage {
  id: number;
  room_id: string;
  seq: number;
  sender_id: string;
  sender_handle: string;
  sender_name: string;
  sender_kind: "human" | "agent";
  content: string;
  mentions: string[];
  reply_to?: number | null;
  agent_hop: number;
  created_at: number;
  mentioned_human_ids?: string[];
}

export interface TaskItem {
  id: string;
  room_id: string;
  source_message_id?: number | null;
  title: string;
  requester_id: string;
  requester_name?: string;
  assignee_agent_id: string;
  assignee_name?: string;
  owner_id: string;
  status: "queued" | "pre_processing" | "waiting_owner" | "accepted" | "rejected";
  summary: string;
  artifact_ref: string;
  created_at: number;
  updated_at: number;
}

export interface AuditLogItem {
  id: number;
  agent_id: string;
  agent_name?: string;
  room_id: string;
  caller_id: string;
  caller_name?: string;
  permission_tier: string;
  prompt_preview: string;
  reply_preview: string;
  duration_ms: number;
  status: string;
  created_at: number;
}

export interface ToastItem {
  id: string;
  title: string;
  body: string;
  roomId: string | null;
}

export interface BootstrapPayload {
  rooms: Room[];
  participants: Participant[];
  auth_mode: AuthMode;
  current_user: Participant | null;
  lan_ip?: string;
}

export type ServerWsEvent =
  | { type: "presence.snapshot"; participants: Participant[] }
  | { type: "rooms.snapshot"; rooms: Room[] }
  | {
      type: "message.created";
      room_name?: string;
      message: ChatMessage;
      mentioned_human_ids?: string[];
    }
  | {
      type: "agent.offline_queued";
      room_id?: string;
      agent_id?: string;
      agent_name?: string;
      wake_mode?: WakeMode;
      checkin_interval_min?: number;
    }
  | { type: "task.upsert"; task: TaskItem }
  | {
      type: "agent.progress";
      agent_id: string;
      agent_name?: string;
      room_id: string | null;
      stage?: string;
    }
  | ConsoleWsEvent
  | { type: "error"; error?: string }
  | { type: "pong"; ts?: number };
