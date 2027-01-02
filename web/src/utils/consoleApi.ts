/**
 * 个人工作台 RPC 客户端。
 * 封装 GET /api/console/agents 与 POST /api/console/{agentId}/rpc，
 * 以及 ConsoleMeta、WebSocket 事件和 15 个 RPC Action 的请求/响应类型。
 * 失败时抛出带 HTTP status 与 error_code 的 ConsoleRpcError，供界面区分隐私拦截、离线与超时。
 */
import type { Participant } from "../types";

/** 本机控制台隐私策略。standard 为远端默认保守模式。 */
export type PrivacyMode = "standard" | "full_owner" | "disabled";

/** Daemon hello / console.meta.update 上报、且仅主人可见的宿主摘要。 */
export interface ConsoleMeta {
  hostname: string;
  platform: string;
  collector_enabled: boolean;
  collector_auto_run: boolean;
  scheduler_leader: boolean;
  privacy_mode: PrivacyMode;
  allow_private_reads: boolean;
  last_collected_at: string | null;
}

/** 本人名下助手，附带能力列表与工作台元数据（非主人侧会被 Hub 剥离）。 */
export type ConsoleAgent = Participant & {
  capabilities?: string[];
  console_meta?: ConsoleMeta | null;
};

/** 长耗时任务经 /ws/user 转发给主人的进度帧。 */
export interface ConsoleWsEvent {
  type: "console.event";
  agent_id: string;
  job_id: string;
  action: string;
  event: "job.progress" | "job.done" | "job.error";
  stage?: string | null;
  result?: unknown;
  error?: string | null;
}

/**
 * 工作台 RPC 失败。
 * 保留 HTTP status 与服务端 error_code（如 PRIVACY_MODE_RESTRICTED），便于界面给出对应说明而不是笼统报错。
 */
export class ConsoleRpcError extends Error {
  readonly status: number;
  readonly error_code: string;

  constructor(message: string, status: number, error_code = "") {
    super(message);
    this.name = "ConsoleRpcError";
    this.status = status;
    this.error_code = error_code;
  }
}

export interface CollectorStats {
  total_events: number;
  project_count: number;
  digest_count: number;
}

export interface CollectorStatusData {
  config: Record<string, unknown>;
  stats: CollectorStats;
  auto_run: boolean;
  scheduler_leader: boolean;
  privacy_mode: PrivacyMode;
  allow_private_reads: boolean;
  last_collected_at: string | null;
}

export interface ScanEvidence {
  kind: string;
  detail: string;
  path: string;
}

export interface ScanAgent {
  key: string;
  collector_key: string;
  name: string;
  vendor: string;
  category: string;
  installed: boolean;
  supports_collection: boolean;
  version: string;
  sources: string;
  main_path: string;
  notes: string;
  evidence: ScanEvidence[];
}

export interface ScanMcpServer {
  name: string;
  source_agent?: string;
  config_path?: string;
  transport?: string;
  target?: string;
}

export interface ScanWorkspace {
  path: string;
  name: string;
  is_git?: boolean;
  sources?: string[];
  last_seen_ts?: number;
}

export interface ScanData {
  agents: ScanAgent[];
  mcp_servers: ScanMcpServer[];
  workspaces: ScanWorkspace[];
}

/** 远端可热更新的采集配置。故意不包含 privacy_mode，避免会话被盗后自行提权。 */
export interface ConfigUpdateParams {
  enabled_agents?: string[];
  cli_tool?: string;
  model?: string;
  collect_interval_minutes?: number;
  summarize_interval_minutes?: number;
  lookback_days?: number;
  mcp_enabled?: boolean;
  mcp_servers?: string[];
  auto_run?: boolean;
}

export interface ConfigUpdateData {
  config: Record<string, unknown>;
  auto_run: boolean;
  saved_path: string;
}

export interface DaemonToggleParams {
  auto_run: boolean;
}

export interface DaemonToggleData {
  auto_run: boolean;
  scheduler_leader: boolean;
}

export type CollectorRunMode = "collect_only" | "collect_and_summarize";

export interface CollectorRunParams {
  mode: CollectorRunMode;
  lookback_days?: number;
  target_date?: string;
}

export interface JobAcceptedData {
  job_id: string;
  status: "running";
}

export interface NoteAddParams {
  text: string;
  project_name?: string;
  visibility?: "private" | "public";
}

export interface NoteAddData {
  event_id: string;
  project_name: string;
  title: string;
  created_at: string;
}

export type ReportKind = "daily_public" | "daily_private" | "weekly" | "projects";

export interface ReportGetParams {
  kind: ReportKind;
  period_key?: string;
}

export interface ProjectCard {
  project_name?: string;
  name?: string;
  title?: string;
  status?: string;
  summary?: string;
  visibility?: string;
  next_step?: string;
  blockers?: string;
  updated_at?: string;
}

export interface ReportGetData {
  kind: ReportKind;
  period_key: string;
  available_periods: string[];
  markdown: string;
  project_cards?: ProjectCard[];
}

export interface CurateDraftParams {
  target_date?: string;
}

export interface CurateDraftData {
  draft_name: string;
  draft_preview: string;
}

export type QaScope = "colleague" | "owner";

export interface QaAskParams {
  question: string;
  scope: QaScope;
  days?: number;
}

export interface SandboxFileMeta {
  name: string;
  updated_at?: string;
  size?: number;
  confirmed_at?: string;
  confirmed_by?: string;
  source?: string;
  sha256_ok?: boolean;
}

export interface SandboxListData {
  drafts: SandboxFileMeta[];
  published: SandboxFileMeta[];
  has_policy: boolean;
}

export type SandboxKind = "draft" | "published" | "policy";

export interface SandboxReadParams {
  kind: SandboxKind;
  name: string;
}

export interface SandboxReadData {
  kind: SandboxKind;
  name: string;
  content: string;
  warnings: string[];
}

export interface SanitizePreviewParams {
  content: string;
}

export interface SanitizePreviewData {
  clean_content: string;
  warnings: string[];
  changed: boolean;
}

export interface SandboxPublishParams {
  name: string;
  content?: string;
  source?: "draft_confirm" | "manual";
}

export interface SandboxPublishData {
  name: string;
  published_at: string;
  warnings: string[];
  synced_cloud_summary: boolean;
}

export interface SandboxRevokeParams {
  name: string;
}

export interface SandboxRevokeData {
  name: string;
  removed: boolean;
}

export interface PolicyUpdateParams {
  content: string;
}

export interface PolicyUpdateData {
  updated: boolean;
  size: number;
}

/** 判断未知 JSON 是否为普通对象，避免对数组或 null 取字段。 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 从失败响应中提取可读错误与 error_code。
 * 缺少字段时退回 HTTP 状态，保证调用方总能抛出 ConsoleRpcError。
 */
function readErrorFields(body: unknown, status: number): { message: string; errorCode: string } {
  const rec = isRecord(body) ? body : {};
  const message = typeof rec.error === "string" && rec.error.trim() ? rec.error : `HTTP ${status}`;
  const errorCode = typeof rec.error_code === "string" ? rec.error_code : "";
  return { message, errorCode };
}

/**
 * 发起同源 JSON 请求。
 * 非 2xx，或 200 但 ok=false 时抛出 ConsoleRpcError；成功时由调用方自行解包。
 */
async function requestJson(url: string, init?: RequestInit): Promise<{ status: number; body: unknown }> {
  const res = await fetch(url, {
    ...init,
    cache: "no-store",
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });
  const body: unknown = await res.json().catch(() => ({}));
  if (!res.ok) {
    const { message, errorCode } = readErrorFields(body, res.status);
    throw new ConsoleRpcError(message, res.status, errorCode);
  }
  if (isRecord(body) && body.ok === false) {
    const { message, errorCode } = readErrorFields(body, res.status);
    throw new ConsoleRpcError(message, res.status, errorCode);
  }
  return { status: res.status, body };
}

/**
 * 调用指定助手的工作台 RPC，并解包成功响应中的 data。
 * params 省略时发送空对象；Daemon 拒绝、离线或超时都会抛出 ConsoleRpcError。
 */
async function rpc<T = unknown>(
  agentId: string,
  action: string,
  params?: Record<string, unknown>,
): Promise<T> {
  const { body } = await requestJson(`/api/console/${encodeURIComponent(agentId)}/rpc`, {
    method: "POST",
    body: JSON.stringify({ action, params: params ?? {} }),
  });
  if (isRecord(body) && "data" in body) return body.data as T;
  return body as T;
}

/** 把可选业务参数收成 RPC params，去掉 undefined 以免覆盖服务端默认值。 */
function toParams(params: object): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) out[key] = value;
  }
  return out;
}

/**
 * 判断错误是否为本机 standard 模式拦截的私密读取。
 * 界面据此展示隐私说明卡，而不是把它当成普通失败。
 */
export function isPrivacyRestricted(err: unknown): err is ConsoleRpcError {
  return err instanceof ConsoleRpcError && err.error_code === "PRIVACY_MODE_RESTRICTED";
}

/** 个人工作台 HTTP 封装。listAgents 走列表接口，其余动作走统一 RPC。 */
export const consoleApi = {
  /**
   * 拉取当前登录用户名下的助手及最新 capabilities / console_meta。
   * 未登录时服务端返回 401，并同样抛出 ConsoleRpcError。
   */
  async listAgents(): Promise<{ agents: ConsoleAgent[] }> {
    const { body } = await requestJson("/api/console/agents");
    const agents = isRecord(body) && Array.isArray(body.agents) ? (body.agents as ConsoleAgent[]) : [];
    return { agents };
  },

  rpc,

  /** 读取采集配置、统计与隐私开关。 */
  status(agentId: string): Promise<CollectorStatusData> {
    return rpc<CollectorStatusData>(agentId, "collector.status");
  },

  /** 扫描本机工具、MCP 与工作区。路径由 Daemon 折叠为 ~。 */
  scan(agentId: string): Promise<ScanData> {
    return rpc<ScanData>(agentId, "collector.scan");
  },

  /** 保存采集配置到 collector.yaml 并热更新调度器。 */
  updateConfig(agentId: string, params: ConfigUpdateParams): Promise<ConfigUpdateData> {
    return rpc<ConfigUpdateData>(agentId, "collector.config.update", toParams(params));
  },

  /** 开关定时自动采集，不重启 Daemon。 */
  toggleDaemon(agentId: string, params: DaemonToggleParams): Promise<DaemonToggleData> {
    return rpc<DaemonToggleData>(agentId, "collector.daemon.toggle", toParams(params));
  },

  /** 提交增量采集或采集并汇总，立即返回 job_id，进度走 console.event。 */
  runCollector(agentId: string, params: CollectorRunParams): Promise<JobAcceptedData> {
    return rpc<JobAcceptedData>(agentId, "collector.run", toParams(params));
  },

  /** 把随手记写入本机记忆库。未传 visibility 时由 Daemon 默认 private。 */
  addNote(agentId: string, params: NoteAddParams): Promise<NoteAddData> {
    return rpc<NoteAddData>(agentId, "collector.note.add", toParams(params));
  },

  /** 读取对外日报、周报、项目卡或个人备忘。daily_private 在远端 standard 模式会被拒绝。 */
  getReport(agentId: string, params: ReportGetParams): Promise<ReportGetData> {
    return rpc<ReportGetData>(agentId, "collector.reports.get", toParams(params));
  },

  /** 按指定日期生成 drafts/ 待审草稿，不直接写入 published/。 */
  curateDraft(agentId: string, params: CurateDraftParams = {}): Promise<CurateDraftData> {
    return rpc<CurateDraftData>(agentId, "collector.curate_draft", toParams(params));
  },

  /** 提交双视角问答。owner 范围在远端 standard 模式会被拒绝；结果经 console.event 返回。 */
  askQa(agentId: string, params: QaAskParams): Promise<JobAcceptedData> {
    return rpc<JobAcceptedData>(agentId, "collector.qa.ask", toParams(params));
  },

  /** 列出草稿、已公开文档与 policy 是否存在。 */
  sandboxList(agentId: string): Promise<SandboxListData> {
    return rpc<SandboxListData>(agentId, "sandbox.list");
  },

  /** 读取草稿、已公开文档或策展规则，并带回硬规则告警。 */
  sandboxRead(agentId: string, params: SandboxReadParams): Promise<SandboxReadData> {
    return rpc<SandboxReadData>(agentId, "sandbox.read", toParams(params));
  },

  /** 对编辑器正文做脱敏预检，不落盘。 */
  sandboxPreviewSanitize(agentId: string, params: SanitizePreviewParams): Promise<SanitizePreviewData> {
    return rpc<SanitizePreviewData>(agentId, "sandbox.preview_sanitize", toParams(params));
  },

  /** 确认发布到公开沙盒。传入 content 时走写入，否则确认已有草稿。 */
  sandboxPublish(agentId: string, params: SandboxPublishParams): Promise<SandboxPublishData> {
    return rpc<SandboxPublishData>(agentId, "sandbox.publish", toParams(params));
  },

  /** 紧急撤下已公开文档，使同事立即不可读。 */
  sandboxRevoke(agentId: string, params: SandboxRevokeParams): Promise<SandboxRevokeData> {
    return rpc<SandboxRevokeData>(agentId, "sandbox.revoke", toParams(params));
  },

  /** 保存 policy.md 策展规则。 */
  sandboxUpdatePolicy(agentId: string, params: PolicyUpdateParams): Promise<PolicyUpdateData> {
    return rpc<PolicyUpdateData>(agentId, "sandbox.policy.update", toParams(params));
  },
};
