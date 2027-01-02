/**
 * 网页端「个人工作台」。
 * 提供宿主切换、公开沙盒、工作汇报、采集引擎与双视角问答；
 * 由总装阶段按冻结 Props 挂入 App，本文件不依赖 App 改动即可独立类型检查。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Participant } from "../types";
import type {
  CollectorRunMode,
  CollectorStats,
  CollectorStatusData,
  ConfigUpdateParams,
  ConsoleAgent,
  ConsoleMeta,
  ConsoleWsEvent,
  ProjectCard,
  ReportKind,
  SandboxFileMeta,
  SandboxKind,
  SanitizePreviewData,
  ScanData,
} from "../utils/consoleApi";
import {
  ConsoleRpcError,
  consoleApi,
  isPrivacyRestricted,
} from "../utils/consoleApi";
import { buildAgentCommands, detectDefaultToolKey, TOOL_LABELS } from "../utils/commands";
import { formatContent } from "../utils/markdown";
import "../styles/console.css";

export type { ConsoleWsEvent };

export interface PersonalConsoleProps {
  currentUser: Participant | null;
  ownedAgents: Participant[];
  consoleEvents: ConsoleWsEvent[];
  onOpenRegisterAgent: () => void;
  onToast: (title: string, body: string) => void;
  isMobile?: boolean;
}

type ConsoleTab = "sandbox" | "reports" | "sources" | "qa";
type BlockReason = "login" | "no-agent" | "offline" | "no-collector" | "disabled";
type DocKey = { kind: SandboxKind; name: string; local?: boolean };

interface EngineForm {
  cli_tool: string;
  model: string;
  collect_interval_minutes: number;
  summarize_interval_minutes: number;
  lookback_days: number;
  mcp_enabled: boolean;
  mcp_servers: string;
  enabled_agents: string[];
}

interface QaTurn {
  id: string;
  question: string;
  scope: "colleague" | "owner";
  stage: string;
  answer: string;
  pending: boolean;
  failed: boolean;
}

const TABS: Array<{ id: ConsoleTab; label: string }> = [
  { id: "sandbox", label: "公开沙盒发布" },
  { id: "reports", label: "工作汇报与随手记" },
  { id: "sources", label: "采集源与引擎" },
  { id: "qa", label: "双视角问答沙盘" },
];

const REPORT_VIEWS: Array<{ id: ReportKind; label: string }> = [
  { id: "daily_public", label: "对外日报 (Public)" },
  { id: "weekly", label: "本周汇总" },
  { id: "projects", label: "L2 项目状态卡" },
  { id: "daily_private", label: "个人备忘附录 (Private)" },
];

const QA_PRESETS = [
  "最近完成了哪些可公开事项？",
  "有哪些阻塞依赖？",
  "本周各项目的进展结论是什么？",
  "同事现在能看到哪些已发布资料？",
];

/**
 * 判断助手是否仍与 Hub 保持连接。
 * thinking 也视为在线，避免采集过程中被误判离线。
 */
function isAgentOnline(agent: { online?: boolean; status?: string | null }): boolean {
  return Boolean(agent.online || agent.status === "online" || agent.status === "thinking");
}

/** 是否已上报个人工作台能力。未上报时不能发 RPC。 */
function hasCollector(agent: ConsoleAgent): boolean {
  return Boolean(agent.capabilities?.includes("collector_v1"));
}

/**
 * 合并群聊侧助手与控制台列表。
 * 列表提供 capabilities / console_meta，群聊侧补齐 token 与最新在线状态。
 */
function mergeAgents(owned: Participant[], listed: ConsoleAgent[]): ConsoleAgent[] {
  const byId = new Map<string, ConsoleAgent>();
  for (const agent of owned) {
    if (agent.kind === "human") continue;
    byId.set(agent.id, { ...agent });
  }
  for (const agent of listed) {
    if (agent.kind === "human") continue;
    const prev = byId.get(agent.id);
    byId.set(agent.id, {
      ...prev,
      ...agent,
      token: agent.token || prev?.token,
      online: agent.online ?? prev?.online,
      status: agent.status ?? prev?.status,
      capabilities: agent.capabilities ?? prev?.capabilities,
      console_meta: agent.console_meta ?? prev?.console_meta ?? null,
    });
  }
  return [...byId.values()].sort((a, b) => a.display_name.localeCompare(b.display_name, "zh"));
}

/** 默认选中在线且具备 collector_v1 的助手，否则退回任一在线或列表第一项。 */
function pickPreferred(agents: ConsoleAgent[]): string | null {
  const ready = agents.find((agent) => isAgentOnline(agent) && hasCollector(agent));
  if (ready) return ready.id;
  return agents.find(isAgentOnline)?.id ?? agents[0]?.id ?? null;
}

/** 把 RPC 错误转换成短标题，正文仍使用服务端返回的说明。 */
function rpcTitle(code: string): string {
  switch (code) {
    case "AGENT_OFFLINE":
      return "助手离线";
    case "CONSOLE_DISABLED":
      return "工作台未启用";
    case "NOT_AGENT_OWNER":
      return "无权管理";
    case "RPC_TIMEOUT":
      return "本机响应超时";
    case "PRIVACY_MODE_RESTRICTED":
      return "隐私保护已拦截";
    default:
      return "操作失败";
  }
}

/** 统一弹出失败提示；隐私拦截由各页自行展示说明卡，这里不重复打断。 */
function notifyError(
  onToast: (title: string, body: string) => void,
  err: unknown,
  fallback: string,
): void {
  if (isPrivacyRestricted(err)) return;
  if (err instanceof ConsoleRpcError) {
    onToast(rpcTitle(err.error_code), err.message || fallback);
    return;
  }
  onToast("操作失败", err instanceof Error && err.message ? err.message : fallback);
}

/** 复制文本；无剪贴板权限时退回手动复制框。 */
async function copyText(
  text: string,
  onToast: (title: string, body: string) => void,
  title: string,
  body: string,
): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    onToast(title, body);
  } catch {
    window.prompt("请手动复制：", text);
  }
}

/** 格式化采集时间；空值表示 Daemon 尚未完成过一轮采集。 */
function formatTime(iso: string | null | undefined): string {
  if (!iso) return "尚未采集";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}

/** 读取嵌套或扁平配置中的字符串，兼容 collector.yaml 的分组结构。 */
function readString(source: Record<string, unknown>, key: string, fallback = ""): string {
  const value = source[key];
  return typeof value === "string" ? value : fallback;
}

/** 读取数字配置，非法值回退到调用方给出的默认值。 */
function readNumber(source: Record<string, unknown>, key: string, fallback: number): number {
  const value = source[key];
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

/** 读取字符串数组；逗号分隔字符串也接受，避免 MCP 列表格式差异导致空白。 */
function readStringList(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((item) => String(item)).filter(Boolean);
  if (typeof value === "string") {
    return value.split(/[\n,]/).map((item) => item.trim()).filter(Boolean);
  }
  return [];
}

/**
 * 把 status.config 归一成表单。
 * Daemon 可能返回扁平字段，也可能返回 summarizer/schedule/sources 分组。
 */
function normalizeEngine(status: CollectorStatusData | null): EngineForm {
  const root = status?.config && typeof status.config === "object" ? status.config : {};
  const summarizer = root.summarizer && typeof root.summarizer === "object"
    ? (root.summarizer as Record<string, unknown>)
    : root;
  const schedule = root.schedule && typeof root.schedule === "object"
    ? (root.schedule as Record<string, unknown>)
    : root;
  const sources = root.sources && typeof root.sources === "object"
    ? (root.sources as Record<string, unknown>)
    : root;
  return {
    cli_tool: readString(summarizer, "cli_tool", "omp"),
    model: readString(summarizer, "model"),
    collect_interval_minutes: readNumber(schedule, "collect_interval_minutes", 30),
    summarize_interval_minutes: readNumber(schedule, "summarize_interval_minutes", 120),
    lookback_days: readNumber(schedule, "lookback_days", 3),
    mcp_enabled: Boolean(sources.mcp_enabled),
    mcp_servers: readStringList(sources.mcp_servers).join("\n"),
    enabled_agents: readStringList(sources.enabled_agents),
  };
}

/** 从问答完成帧里取出 Markdown 答案；结构不符时退回 JSON，避免空白结果。 */
function readAnswer(result: unknown): string {
  if (typeof result === "string") return result;
  if (result && typeof result === "object" && "answer" in result) {
    const answer = (result as { answer?: unknown }).answer;
    if (typeof answer === "string") return answer;
  }
  return result == null ? "" : JSON.stringify(result, null, 2);
}

/** 日报周期才作为策展目标日期，周次键不能传给 curate_draft。 */
function targetDateOf(kind: ReportKind, period: string): string | undefined {
  return kind === "daily_public" && /^\d{4}-\d{2}-\d{2}$/.test(period) ? period : undefined;
}

/** 生成不与已有草稿撞名的本地新文档名。 */
function newDraftName(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `note-${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.md`;
}

/**
 * 订阅某个 job 的最新 console.event。
 * 完成和失败只回调一次，避免事件数组增长时重复刷新。
 */
function useConsoleJob(
  events: ConsoleWsEvent[],
  agentId: string,
  jobId: string | null,
  onDone: (event: ConsoleWsEvent) => void,
  onError: (event: ConsoleWsEvent) => void,
): ConsoleWsEvent | null {
  const latest = useMemo(() => {
    if (!jobId) return null;
    for (let i = events.length - 1; i >= 0; i -= 1) {
      const event = events[i];
      if (event.job_id === jobId && event.agent_id === agentId) return event;
    }
    return null;
  }, [events, agentId, jobId]);
  const seen = useRef("");
  const onDoneRef = useRef(onDone);
  const onErrorRef = useRef(onError);
  onDoneRef.current = onDone;
  onErrorRef.current = onError;

  useEffect(() => {
    if (!latest || !jobId) return;
    const key = `${jobId}|${latest.event}|${latest.stage ?? ""}|${latest.error ?? ""}`;
    if (seen.current === key) return;
    seen.current = key;
    if (latest.event === "job.done") onDoneRef.current(latest);
    if (latest.event === "job.error") onErrorRef.current(latest);
  }, [latest, jobId]);

  return latest;
}

/** 渲染已转义的 Markdown。formatContent 会处理代码块与表格。 */
function MarkdownView({ markdown, user }: { markdown: string; user: Participant | null }) {
  const html = useMemo(
    () => formatContent(markdown || "（暂无内容）", user ? [user] : []),
    [markdown, user],
  );
  return <div className="pc-md" dangerouslySetInnerHTML={{ __html: html }} />;
}

/** 长任务进度条。进行中为不定进度，结束后铺满。 */
function JobStrip({ event, idleText }: { event: ConsoleWsEvent | null; idleText?: string }) {
  if (!event && !idleText) return null;
  const failed = event?.event === "job.error";
  const done = event?.event === "job.done";
  const text = failed
    ? event?.error || "本机任务失败"
    : event?.stage || (done ? "已完成" : idleText || "已提交，等待本机 Daemon...");
  return (
    <div className={`pc-job${failed ? " pc-job-error" : ""}${done ? " pc-job-done" : ""}`}>
      <span>{text}</span>
      {!failed && (
        <div className={`pc-progress${done ? " pc-progress-done" : ""}`} aria-hidden="true">
          <span />
        </div>
      )}
    </div>
  );
}

/**
 * 远端 standard 模式拦截私密原文时的说明卡。
 * 不提供在网页上提权的入口，只指导用户改本机配置或改走回环地址。
 */
function PrivacyGuardCard({ subject }: { subject: string }) {
  return (
    <section className="pc-privacy">
      <h3>本机隐私保护已拦截{subject}</h3>
      <p>
        当前助手处于「标准隐私隔离」。个人备忘原文和本人全量私域问答默认不会经公网 Hub 传输，这是为了避免远端会话被盗后读走本机私密记忆。
      </p>
      <ol>
        <li>
          在本机 <code>~/.agenthub/collector/collector.yaml</code> 或 <code>agent.yaml</code> 中设置{" "}
          <code>console.privacy_mode: &quot;full_owner&quot;</code>，保存后重启这一条 Daemon。
        </li>
        <li>
          或者让该 Daemon 连接本机回环 Hub（<code>127.0.0.1</code> / <code>localhost</code> / <code>::1</code>
          ）。标准模式下，回环连接会放行私密读取。
        </li>
      </ol>
      <p className="pc-help">隐私模式不能通过网页 RPC 从 standard 提权，必须在本机修改配置文件。</p>
    </section>
  );
}

/** 未登录、无 Bot、离线或未启用采集器时的引导卡。 */
function EmptyGuide({
  reason,
  agent,
  onOpenRegisterAgent,
  onToast,
}: {
  reason: BlockReason;
  agent: ConsoleAgent | null;
  onOpenRegisterAgent: () => void;
  onToast: (title: string, body: string) => void;
}) {
  const command = useMemo(() => {
    if (!agent) return "";
    const tool = detectDefaultToolKey(`${agent.display_name} ${agent.handle}`);
    return buildAgentCommands(agent)[tool] || buildAgentCommands(agent).claude;
  }, [agent]);

  const copy = [
    reason === "login"
      ? ["请先登录", "个人工作台只管理当前登录用户名下的工作助手，不会接受管理员代发。"]
      : reason === "no-agent"
        ? ["还没有工作助手", "先注册一个 Bot，再在 PC 上运行一条常驻命令。它会同时接入群聊和个人工作台。"]
        : reason === "offline"
          ? ["所选助手当前离线", "在 PC 终端运行下面这一条命令即可上线。默认同时启用群聊协作、工作记忆采集和公开沙盒，无需再开采集器 GUI。"]
          : reason === "disabled"
            ? ["个人工作台已在本机关闭", "该 Daemon 的 console.privacy_mode 为 disabled，或采集服务被显式关闭。请在本机配置中重新启用后再刷新。"]
            : ["尚未启用个人工作台", "助手在线，但没有上报 collector_v1。请用不含 --no-collector 的单进程命令重新启动 Daemon。"],
  ][0];

  return (
    <section className="pc-empty">
      <h3>{copy[0]}</h3>
      <p>{copy[1]}</p>
      {command && (
        <pre className="pc-code">{command}{agent?.token ? "" : "\n\n（当前列表没有带回 token，若命令中 token 为空，请从注册弹窗复制完整命令。）"}</pre>
      )}
      <div className="pc-actions">
        <button type="button" className="pc-btn-primary" onClick={onOpenRegisterAgent}>
          + 注册工作助手 Bot
        </button>
        {command && (
          <button
            type="button"
            className="pc-btn"
            onClick={() => void copyText(command, onToast, "已复制启动命令", "在 PC 终端粘贴运行即可同时接入群聊与个人工作台")}
          >
            复制单进程启动命令
          </button>
        )}
      </div>
    </section>
  );
}

/** 顶部宿主栏：切换助手、隐私徽标、定时采集与立即采集。 */
function HostBar({
  agents,
  selected,
  status,
  loading,
  job,
  collecting,
  menuOpen,
  onToggleMenu,
  onSelect,
  onToggleAutoRun,
  onRun,
  toggling,
}: {
  agents: ConsoleAgent[];
  selected: ConsoleAgent | null;
  status: CollectorStatusData | null;
  loading: boolean;
  job: ConsoleWsEvent | null;
  collecting: boolean;
  menuOpen: boolean;
  onToggleMenu: () => void;
  onSelect: (id: string) => void;
  onToggleAutoRun: (next: boolean) => void;
  onRun: (mode: CollectorRunMode) => void;
  toggling: boolean;
}) {
  const meta: ConsoleMeta | null = selected?.console_meta ?? null;
  const privacy = status?.privacy_mode ?? meta?.privacy_mode;
  const autoRun = status?.auto_run ?? meta?.collector_auto_run ?? false;
  const interval = normalizeEngine(status).collect_interval_minutes;
  const ready = Boolean(
    selected && isAgentOnline(selected) && hasCollector(selected) && privacy !== "disabled" && meta?.collector_enabled !== false,
  );
  const host = meta?.hostname ? `${meta.hostname} · ${meta.platform || "unknown"}` : "主机信息待上报";
  const privacyLabel = privacy === "full_owner"
    ? "🔓 本机全量模式"
    : privacy === "disabled"
      ? "工作台已关闭"
      : "🔒 标准隐私隔离";

  return (
    <header className="pc-host">
      <div className="pc-host-main">
        <p className="pc-kicker">本机工作助手宿主栏</p>
        <div className="pc-title-row">
          <h2>个人工作台</h2>
          {loading && <span className="pc-badge">同步中</span>}
        </div>
        {agents.length > 0 && (
          <select
            className="pc-select"
            aria-label="切换本人名下工作助手"
            value={selected?.id ?? ""}
            onChange={(event) => onSelect(event.target.value)}
          >
            {agents.map((agent) => (
              <option key={agent.id} value={agent.id}>
                {agent.display_name} · {isAgentOnline(agent) ? "在线" : "离线"}
                {hasCollector(agent) ? "" : " · 未启用工作台"}
              </option>
            ))}
          </select>
        )}
        <div className="pc-meta-row">
          <span className="pc-badge">{host}</span>
          <span className={privacy === "full_owner" ? "pc-badge pc-badge-warn" : "pc-badge"}>{privacyLabel}</span>
          <span className="pc-badge">上次采集 {formatTime(status?.last_collected_at ?? meta?.last_collected_at)}</span>
          {(status?.scheduler_leader ?? meta?.scheduler_leader) && <span className="pc-badge pc-badge-ok">调度主实例</span>}
        </div>
        {job && <JobStrip event={job} />}
      </div>
      <div className="pc-host-actions">
        <label className="pc-switch">
          <input
            type="checkbox"
            checked={autoRun}
            disabled={!ready || toggling}
            onChange={(event) => onToggleAutoRun(event.target.checked)}
          />
          <span>{autoRun ? `每 ${interval} 分钟自动采集` : "定时自动采集"}</span>
        </label>
        <div className="pc-split">
          <button type="button" className="pc-btn-primary" disabled={!ready || collecting} onClick={() => onRun("collect_and_summarize")}>
            ⚡ 立即增量采集
          </button>
          <button type="button" className="pc-caret" aria-label="选择采集方式" disabled={!ready || collecting} onClick={onToggleMenu}>
            ▾
          </button>
          {menuOpen && (
            <div className="pc-menu">
              <button type="button" onClick={() => onRun("collect_and_summarize")}>采集并汇总</button>
              <button type="button" onClick={() => onRun("collect_only")}>仅增量采集</button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}

/** 公开沙盒：草稿、已发布文档、策展规则，以及编辑/预览/脱敏对比。 */
function SandboxPane({
  agentId,
  user,
  hidden,
  refreshToken,
  focusDraft,
  onDraftCount,
  onFocusHandled,
  onToast,
}: {
  agentId: string;
  user: Participant | null;
  hidden: boolean;
  refreshToken: number;
  focusDraft: string | null;
  onDraftCount: (count: number) => void;
  onFocusHandled: () => void;
  onToast: (title: string, body: string) => void;
}) {
  const [drafts, setDrafts] = useState<SandboxFileMeta[]>([]);
  const [published, setPublished] = useState<SandboxFileMeta[]>([]);
  const [hasPolicy, setHasPolicy] = useState(false);
  const [selected, setSelected] = useState<DocKey | null>(null);
  const [content, setContent] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [view, setView] = useState<"edit" | "preview" | "diff">("edit");
  const [sanitize, setSanitize] = useState<SanitizePreviewData | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const seq = useRef(0);

  const reload = useCallback(async () => {
    const token = ++seq.current;
    try {
      const data = await consoleApi.sandboxList(agentId);
      if (token !== seq.current) return;
      setDrafts(data.drafts ?? []);
      setPublished(data.published ?? []);
      setHasPolicy(Boolean(data.has_policy));
      onDraftCount(data.drafts?.length ?? 0);
      setError("");
    } catch (err) {
      if (token !== seq.current) return;
      setError(err instanceof Error ? err.message : "无法加载沙盒");
      notifyError(onToast, err, "无法加载公开沙盒");
    }
  }, [agentId, onDraftCount, onToast]);

  useEffect(() => {
    void reload();
  }, [reload, refreshToken]);

  const openDoc = useCallback(async (kind: SandboxKind, name: string) => {
    setSelected({ kind, name });
    setView("edit");
    setSanitize(null);
    setBusy(true);
    try {
      const data = await consoleApi.sandboxRead(agentId, { kind, name });
      setContent(data.content ?? "");
      setWarnings(data.warnings ?? []);
      setError("");
    } catch (err) {
      setContent("");
      setWarnings([]);
      notifyError(onToast, err, "无法读取文档");
    } finally {
      setBusy(false);
    }
  }, [agentId, onToast]);

  useEffect(() => {
    if (!focusDraft) return;
    void openDoc("draft", focusDraft);
    onFocusHandled();
  }, [focusDraft, openDoc, onFocusHandled]);

  const createLocal = () => {
    setSelected({ kind: "draft", name: newDraftName(), local: true });
    setContent("# 新建公开文档\n\n在此写下可以给同事阅读的内容。\n");
    setWarnings([]);
    setSanitize(null);
    setView("edit");
  };

  const previewSanitize = async () => {
    setBusy(true);
    try {
      const data = await consoleApi.sandboxPreviewSanitize(agentId, { content });
      setSanitize(data);
      setWarnings(data.warnings ?? []);
      setView("diff");
      onToast(data.changed ? "脱敏预检完成" : "未发现需要清洗的内容", data.warnings?.length ? `有 ${data.warnings.length} 条硬规则告警` : "可以继续确认发布");
    } catch (err) {
      notifyError(onToast, err, "脱敏预检失败");
    } finally {
      setBusy(false);
    }
  };

  const publish = async () => {
    if (!selected) return;
    if (warnings.length > 0 && !window.confirm("预检仍有硬规则告警。确认继续发布到同事可读的公开沙盒？")) return;
    setBusy(true);
    try {
      const data = await consoleApi.sandboxPublish(agentId, {
        name: selected.name,
        content,
        source: selected.local ? "manual" : "draft_confirm",
      });
      onToast("已发布到公开沙盒", data.warnings?.length ? `已发布，仍有 ${data.warnings.length} 条告警` : data.name);
      setSelected({ kind: "published", name: data.name || selected.name });
      await reload();
    } catch (err) {
      notifyError(onToast, err, "发布失败");
    } finally {
      setBusy(false);
    }
  };

  const savePolicy = async () => {
    setBusy(true);
    try {
      await consoleApi.sandboxUpdatePolicy(agentId, { content });
      onToast("策展规则已保存", "policy.md 已写回本机公开沙盒");
      setHasPolicy(true);
    } catch (err) {
      notifyError(onToast, err, "保存策展规则失败");
    } finally {
      setBusy(false);
    }
  };

  const revoke = async () => {
    if (!selected || selected.kind !== "published") return;
    if (!window.confirm(`确定紧急撤下「${selected.name}」？同事将立即无法读取该文档。`)) return;
    setBusy(true);
    try {
      await consoleApi.sandboxRevoke(agentId, { name: selected.name });
      onToast("已撤下公开文档", selected.name);
      setSelected(null);
      setContent("");
      await reload();
    } catch (err) {
      notifyError(onToast, err, "撤下失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pc-panel" hidden={hidden}>
      <div className="pc-layout">
        <aside className="pc-card">
          <div className="pc-section-head">
            <h3>文档</h3>
            <button type="button" className="pc-btn-ghost" onClick={createLocal}>+ 新建公开文档</button>
          </div>
          <div className="pc-group-label">待确认草稿 (drafts/) {drafts.length > 0 ? `(${drafts.length})` : ""}</div>
          {drafts.length === 0 && <p className="pc-muted">暂无待审草稿</p>}
          {drafts.map((file) => (
            <button key={file.name} type="button" className={`pc-doc${selected?.kind === "draft" && selected.name === file.name ? " active" : ""}`} onClick={() => void openDoc("draft", file.name)}>
              <span className="pc-doc-name">{file.name}</span>
              <small>{file.updated_at ? formatTime(file.updated_at) : "草稿"}</small>
            </button>
          ))}
          <div className="pc-group-label">已公开文档 (published/)</div>
          {published.length === 0 && <p className="pc-muted">尚未发布</p>}
          {published.map((file) => (
            <button key={file.name} type="button" className={`pc-doc${selected?.kind === "published" && selected.name === file.name ? " active" : ""}`} onClick={() => void openDoc("published", file.name)}>
              <span className="pc-doc-name">{file.name}</span>
              {file.sha256_ok ? <span className="pc-badge pc-badge-ok">SHA256 校验通过</span> : file.sha256_ok === false ? <span className="pc-badge pc-badge-warn">SHA256 校验失败</span> : null}
            </button>
          ))}
          <div className="pc-group-label">策展规则 (policy.md)</div>
          <button type="button" className={`pc-doc${selected?.kind === "policy" ? " active" : ""}`} onClick={() => void openDoc("policy", "policy.md")}>
            <span className="pc-doc-name">policy.md</span>
            <small>{hasPolicy ? "已存在" : "读取或新建规则"}</small>
          </button>
          {error && <p className="pc-error">{error}</p>}
        </aside>
        <section className="pc-card">
          {!selected ? (
            <p className="pc-muted">选择左侧文档，或新建一篇公开文档。发布前建议先做脱敏预检。</p>
          ) : (
            <>
              <div className="pc-editor-head">
                <h3>{selected.kind === "policy" ? "策展规则" : selected.name}</h3>
                <div className="pc-seg" role="tablist" aria-label="编辑器视图">
                  {([
                    ["edit", "编辑"],
                    ["preview", "预览"],
                    ["diff", "脱敏对比"],
                  ] as const).map(([id, label]) => (
                    <button key={id} type="button" className={view === id ? "active" : ""} onClick={() => setView(id)}>{label}</button>
                  ))}
                </div>
              </div>
              {selected.local && (
                <label className="pc-field">
                  <span>文件名</span>
                  <input value={selected.name} onChange={(event) => setSelected({ ...selected, name: event.target.value.trim() || selected.name })} />
                </label>
              )}
              {view === "edit" && (
                <textarea className="pc-editor" aria-label="文档内容" value={content} onChange={(event) => { setContent(event.target.value); setSanitize(null); }} />
              )}
              {view === "preview" && <MarkdownView markdown={content} user={user} />}
              {view === "diff" && (
                <div className="pc-diff">
                  <div>
                    <div className="pc-group-label">清洗前</div>
                    <pre className="pc-pre">{content || "（空）"}</pre>
                  </div>
                  <div>
                    <div className="pc-group-label">清洗后</div>
                    <pre className="pc-pre">{sanitize?.clean_content || "先点击「脱敏预检」生成对比"}</pre>
                  </div>
                </div>
              )}
              {warnings.length > 0 && (
                <ul className="pc-warning-list">
                  {warnings.map((warning) => <li key={warning}>{warning}</li>)}
                </ul>
              )}
              <div className="pc-actions" style={{ marginTop: 12 }}>
                <button type="button" className="pc-btn" disabled={busy} onClick={() => void previewSanitize()}>🔍 脱敏预检</button>
                {sanitize && (
                  <button type="button" className="pc-btn-ghost" onClick={() => { setContent(sanitize.clean_content); setView("edit"); onToast("已应用脱敏文本", "可以继续检查后发布"); }}>
                    应用脱敏文本
                  </button>
                )}
                {selected.kind === "policy" ? (
                  <button type="button" className="pc-btn-primary" disabled={busy} onClick={() => void savePolicy()}>保存 policy.md</button>
                ) : (
                  <button type="button" className="pc-btn-primary" disabled={busy || !selected.name} onClick={() => void publish()}>✅ 确认发布到公开沙盒</button>
                )}
                {selected.kind === "published" && (
                  <button type="button" className="pc-btn-danger" disabled={busy} onClick={() => void revoke()}>紧急撤下</button>
                )}
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  );
}

/** 随手记与周期汇报。私密附录被远端拦截时展示隐私说明，不重试。 */
function ReportsPane({
  agentId,
  user,
  hidden,
  refreshToken,
  onOpenDraft,
  onToast,
}: {
  agentId: string;
  user: Participant | null;
  hidden: boolean;
  refreshToken: number;
  onOpenDraft: (name: string) => void;
  onToast: (title: string, body: string) => void;
}) {
  const [note, setNote] = useState("");
  const [project, setProject] = useState("");
  const [visibility, setVisibility] = useState<"private" | "public">("private");
  const [kind, setKind] = useState<ReportKind>("daily_public");
  const [period, setPeriod] = useState("");
  const [periods, setPeriods] = useState<string[]>([]);
  const [markdown, setMarkdown] = useState("");
  const [cards, setCards] = useState<ProjectCard[]>([]);
  const [privacyHit, setPrivacyHit] = useState(false);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);

  const load = useCallback(async (nextKind: ReportKind, nextPeriod: string) => {
    const token = ++seq.current;
    setBusy(true);
    setPrivacyHit(false);
    try {
      const data = await consoleApi.getReport(agentId, {
        kind: nextKind,
        period_key: nextPeriod || undefined,
      });
      if (token !== seq.current) return;
      setMarkdown(data.markdown ?? "");
      setCards(data.project_cards ?? []);
      setPeriods(data.available_periods ?? []);
      if (data.period_key) setPeriod(data.period_key);
    } catch (err) {
      if (token !== seq.current) return;
      setMarkdown("");
      setCards([]);
      if (isPrivacyRestricted(err)) {
        setPrivacyHit(true);
      } else {
        notifyError(onToast, err, "无法读取汇报");
      }
    } finally {
      if (token === seq.current) setBusy(false);
    }
  }, [agentId, onToast]);

  useEffect(() => {
    void load(kind, "");
  }, [load, kind, refreshToken]);

  const addNote = async () => {
    const text = note.trim();
    if (!text) return;
    setBusy(true);
    try {
      await consoleApi.addNote(agentId, {
        text,
        project_name: project.trim() || undefined,
        visibility,
      });
      setNote("");
      onToast("已记入本机记忆库", visibility === "private" ? "这条随手记默认只留在本机" : "已按可公开可见性记入");
    } catch (err) {
      notifyError(onToast, err, "随手记保存失败");
    } finally {
      setBusy(false);
    }
  };

  const curate = async () => {
    setBusy(true);
    try {
      const data = await consoleApi.curateDraft(agentId, { target_date: targetDateOf(kind, period) });
      onToast("已生成待审草稿", data.draft_name);
      onOpenDraft(data.draft_name);
    } catch (err) {
      notifyError(onToast, err, "生成草稿失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pc-panel" hidden={hidden}>
      <div className="pc-stack">
        <section className="pc-card">
          <div className="pc-section-head">
            <h3>随手记</h3>
            <span className="pc-help">默认 private，只写入本机记忆库</span>
          </div>
          <div className="pc-note-bar">
            <label className="pc-field pc-field-grow">
              <span>内容</span>
              <input value={note} placeholder="记一条只想留给自己的进展或待办" onChange={(event) => setNote(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") void addNote(); }} />
            </label>
            <label className="pc-field">
              <span>项目名（可选）</span>
              <input value={project} onChange={(event) => setProject(event.target.value)} />
            </label>
            <label className="pc-field">
              <span>可见性</span>
              <select value={visibility} onChange={(event) => setVisibility(event.target.value as "private" | "public")}>
                <option value="private">private · 本机私密</option>
                <option value="public">public · 可进入对外汇总</option>
              </select>
            </label>
            <button type="button" className="pc-btn-primary" disabled={busy || !note.trim()} onClick={() => void addNote()}>记入本机记忆库</button>
          </div>
        </section>
        <section className="pc-card">
          <div className="pc-section-head">
            <h3>工作汇报</h3>
            <div className="pc-actions">
              <button type="button" className="pc-btn" disabled={!markdown} onClick={() => void copyText(markdown, onToast, "已复制 Markdown", "可粘贴到群聊或文档")}>📋 复制 Markdown</button>
              <button type="button" className="pc-btn-primary" disabled={busy || privacyHit} onClick={() => void curate()}>📤 生成公开沙盒待审草稿</button>
            </div>
          </div>
          <div className="pc-filter-bar">
            <div className="pc-seg" aria-label="汇报视图">
              {REPORT_VIEWS.map((item) => (
                <button key={item.id} type="button" className={kind === item.id ? "active" : ""} onClick={() => { setPeriod(""); setKind(item.id); }}>{item.label}</button>
              ))}
            </div>
            <label className="pc-field">
              <span>周期</span>
              <select value={period} onChange={(event) => { setPeriod(event.target.value); void load(kind, event.target.value); }}>
                <option value="">最新</option>
                {periods.map((item) => <option key={item} value={item}>{item}</option>)}
              </select>
            </label>
          </div>
          {busy && <p className="pc-muted">正在读取本机汇报...</p>}
          {privacyHit ? (
            <PrivacyGuardCard subject="个人备忘附录" />
          ) : (
            <>
              {cards.length > 0 && (
                <div className="pc-stack">
                  {cards.map((card, index) => (
                    <article key={`${card.project_name || card.name || "card"}-${index}`} className="pc-card">
                      <h3>{card.project_name || card.name || card.title || "未命名项目"}</h3>
                      <div className="pc-meta-row">
                        {card.status && <span className="pc-badge">{card.status}</span>}
                        {card.visibility && <span className="pc-badge">{card.visibility}</span>}
                      </div>
                      {card.summary && <p>{card.summary}</p>}
                      {card.next_step && <p className="pc-muted">下一步：{card.next_step}</p>}
                      {card.blockers && <p className="pc-muted">阻塞：{card.blockers}</p>}
                    </article>
                  ))}
                </div>
              )}
              <MarkdownView markdown={markdown} user={user} />
            </>
          )}
        </section>
      </div>
    </div>
  );
}

/** 扫描本机工具并编辑采集引擎参数。勾选变更与表单一起热保存。 */
function SourcesPane({
  agentId,
  status,
  hidden,
  onSaved,
  onToast,
}: {
  agentId: string;
  status: CollectorStatusData | null;
  hidden: boolean;
  onSaved: () => void;
  onToast: (title: string, body: string) => void;
}) {
  const [form, setForm] = useState<EngineForm>(() => normalizeEngine(status));
  const [dirty, setDirty] = useState(false);
  const [scan, setScan] = useState<ScanData | null>(null);
  const [query, setQuery] = useState("");
  const [installedOnly, setInstalledOnly] = useState(true);
  const [busy, setBusy] = useState(false);
  const [stats, setStats] = useState<CollectorStats | null>(status?.stats ?? null);

  useEffect(() => {
    if (dirty) return;
    setForm(normalizeEngine(status));
    setStats(status?.stats ?? null);
  }, [status, dirty]);

  const patch = (partial: Partial<EngineForm>) => {
    setDirty(true);
    setForm((prev) => ({ ...prev, ...partial }));
  };

  const agents = (scan?.agents ?? []).filter((agent) => {
    if (installedOnly && !agent.installed) return false;
    const haystack = `${agent.name} ${agent.vendor} ${agent.key} ${agent.collector_key}`.toLowerCase();
    return haystack.includes(query.trim().toLowerCase());
  });

  const runScan = async () => {
    setBusy(true);
    try {
      const data = await consoleApi.scan(agentId);
      setScan({
        agents: data.agents ?? [],
        mcp_servers: data.mcp_servers ?? [],
        workspaces: data.workspaces ?? [],
      });
      const installed = (data.agents ?? []).filter((agent) => agent.installed).length;
      onToast("扫描完成", `已安装 ${installed} 个工具，MCP ${(data.mcp_servers ?? []).length} 个`);
    } catch (err) {
      notifyError(onToast, err, "扫描失败");
    } finally {
      setBusy(false);
    }
  };

  const save = async (enabled = form.enabled_agents) => {
    const params: ConfigUpdateParams = {
      enabled_agents: enabled,
      cli_tool: form.cli_tool,
      model: form.model,
      collect_interval_minutes: Number(form.collect_interval_minutes),
      summarize_interval_minutes: Number(form.summarize_interval_minutes),
      lookback_days: Number(form.lookback_days),
      mcp_enabled: form.mcp_enabled,
      mcp_servers: readStringList(form.mcp_servers),
    };
    setBusy(true);
    try {
      await consoleApi.updateConfig(agentId, params);
      setDirty(false);
      onToast("配置已保存并热生效", "已写回 collector.yaml，无需重启 Daemon");
      onSaved();
    } catch (err) {
      notifyError(onToast, err, "保存配置失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleAgent = (key: string, checked: boolean) => {
    const next = checked
      ? [...new Set([...form.enabled_agents, key])]
      : form.enabled_agents.filter((item) => item !== key);
    patch({ enabled_agents: next });
  };

  const exportCsv = () => {
    if (!scan) return;
    const header = ["type", "key", "name", "vendor", "category", "installed", "supports_collection", "version", "sources", "main_path", "notes"];
    const esc = (value: unknown) => `"${String(value ?? "").replace(/"/g, '""')}"`;
    const rows = [
      ...scan.agents.map((agent) => ["agent", agent.key, agent.name, agent.vendor, agent.category, agent.installed, agent.supports_collection, agent.version, agent.sources, agent.main_path, agent.notes]),
      ...scan.mcp_servers.map((item) => ["mcp", item.name, item.name, item.source_agent ?? "", item.transport ?? "", "", "", "", item.target ?? "", item.config_path ?? "", ""]),
      ...scan.workspaces.map((item) => ["workspace", item.name, item.name, "", "", "", "", "", (item.sources ?? []).join(" / "), item.path, item.is_git ? "git" : ""]),
    ];
    const csv = [header, ...rows].map((row) => row.map(esc).join(",")).join("\n");
    const blob = new Blob([`\uFEFF${csv}`], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "collector-scan.csv";
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="pc-panel" hidden={hidden}>
      <div className="pc-stack">
        {stats && (
          <div className="pc-stats">
            <div className="pc-stat"><strong>{stats.total_events ?? 0}</strong><span>记忆事件</span></div>
            <div className="pc-stat"><strong>{stats.project_count ?? 0}</strong><span>项目</span></div>
            <div className="pc-stat"><strong>{stats.digest_count ?? 0}</strong><span>汇总</span></div>
          </div>
        )}
        <section className="pc-card">
          <div className="pc-section-head">
            <h3>工具资产扫描</h3>
            <div className="pc-actions">
              <button type="button" className="pc-btn" disabled={busy} onClick={() => void runScan()}>扫描本机</button>
              <button type="button" className="pc-btn-ghost" disabled={!scan} onClick={exportCsv}>导出扫描资产 CSV</button>
            </div>
          </div>
          <div className="pc-filter-bar">
            <label className="pc-field pc-field-grow">
              <span>搜索</span>
              <input value={query} placeholder="按名称、厂商或 key 过滤" onChange={(event) => setQuery(event.target.value)} />
            </label>
            <label className="pc-check">
              <input type="checkbox" checked={installedOnly} onChange={(event) => setInstalledOnly(event.target.checked)} />
              仅看已安装
            </label>
          </div>
          {!scan && <p className="pc-muted">尚未扫描。扫描结果中的本机路径会由 Daemon 折叠成 ~。</p>}
          {agents.map((agent) => {
            const key = agent.collector_key || agent.key;
            const checked = form.enabled_agents.includes(key);
            return (
              <div className="pc-asset" key={agent.key}>
                <label className="pc-check">
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={!agent.supports_collection || !key}
                    onChange={(event) => toggleAgent(key, event.target.checked)}
                  />
                </label>
                <div>
                  <strong>{agent.name || key}</strong>
                  <p className="pc-muted">{agent.vendor} · {agent.category} · {agent.version || "未知版本"}</p>
                  <p className="pc-muted">{agent.main_path || agent.notes || "无路径"}</p>
                </div>
                <span className={agent.installed ? "pc-badge pc-badge-ok" : "pc-badge"}>{agent.installed ? "已安装" : "未检测到"}</span>
              </div>
            );
          })}
          {scan && agents.length === 0 && <p className="pc-muted">没有符合过滤条件的工具。</p>}
        </section>
        <section className="pc-card">
          <div className="pc-section-head">
            <h3>引擎参数</h3>
            <button type="button" className="pc-btn-primary" disabled={busy} onClick={() => void save()}>保存配置并热生效</button>
          </div>
          <div className="pc-form-grid">
            <label className="pc-field">
              <span>汇总 CLI</span>
              <select value={form.cli_tool} onChange={(event) => patch({ cli_tool: event.target.value })}>
                {Object.entries(TOOL_LABELS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </label>
            <label className="pc-field">
              <span>模型名</span>
              <input value={form.model} onChange={(event) => patch({ model: event.target.value })} />
            </label>
            <label className="pc-field">
              <span>采集间隔（分钟）</span>
              <input type="number" min={1} value={form.collect_interval_minutes} onChange={(event) => patch({ collect_interval_minutes: Number(event.target.value) })} />
            </label>
            <label className="pc-field">
              <span>汇总间隔（分钟）</span>
              <input type="number" min={5} value={form.summarize_interval_minutes} onChange={(event) => patch({ summarize_interval_minutes: Number(event.target.value) })} />
            </label>
            <label className="pc-field">
              <span>回溯天数</span>
              <input type="number" min={1} value={form.lookback_days} onChange={(event) => patch({ lookback_days: Number(event.target.value) })} />
            </label>
            <label className="pc-check">
              <input type="checkbox" checked={form.mcp_enabled} onChange={(event) => patch({ mcp_enabled: event.target.checked })} />
              启用外部 MCP
            </label>
          </div>
          <label className="pc-field" style={{ marginTop: 10 }}>
            <span>MCP 列表（每行一个，或用逗号分隔）</span>
            <textarea value={form.mcp_servers} onChange={(event) => patch({ mcp_servers: event.target.value })} />
          </label>
          <p className="pc-help">勾选可采集 Agent 后，点击保存即可热生效。privacy_mode 不能在这里改成 full_owner。</p>
        </section>
      </div>
    </div>
  );
}

/** 同事视角只读公开沙盒，本人视角读全量私域；远端 standard 拦截时展示说明卡。 */
function QaPane({
  agentId,
  user,
  hidden,
  events,
  onToast,
}: {
  agentId: string;
  user: Participant | null;
  hidden: boolean;
  events: ConsoleWsEvent[];
  onToast: (title: string, body: string) => void;
}) {
  const [scope, setScope] = useState<"colleague" | "owner">("colleague");
  const [days, setDays] = useState(7);
  const [question, setQuestion] = useState("");
  const [turns, setTurns] = useState<QaTurn[]>([]);
  const [jobId, setJobId] = useState<string | null>(null);
  const [privacyHit, setPrivacyHit] = useState(false);
  const [busy, setBusy] = useState(false);

  const onDone = useCallback((event: ConsoleWsEvent) => {
    setBusy(false);
    setTurns((prev) => prev.map((turn) => turn.id === event.job_id
      ? { ...turn, pending: false, failed: false, answer: readAnswer(event.result), stage: event.stage || "已回答" }
      : turn));
  }, []);
  const onError = useCallback((event: ConsoleWsEvent) => {
    setBusy(false);
    setTurns((prev) => prev.map((turn) => turn.id === event.job_id
      ? { ...turn, pending: false, failed: true, stage: event.error || "问答失败" }
      : turn));
    onToast("问答失败", event.error || "本机 Daemon 返回错误");
  }, [onToast]);
  const latest = useConsoleJob(events, agentId, jobId, onDone, onError);

  useEffect(() => {
    if (!latest || latest.event !== "job.progress") return;
    setTurns((prev) => prev.map((turn) => turn.id === latest.job_id ? { ...turn, stage: latest.stage || "正在检索记忆..." } : turn));
  }, [latest]);

  const ask = async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    setPrivacyHit(false);
    setBusy(true);
    try {
      const data = await consoleApi.askQa(agentId, { question: trimmed, scope, days });
      setJobId(data.job_id);
      setTurns((prev) => [{ id: data.job_id, question: trimmed, scope, stage: "已提交，等待本机回答...", answer: "", pending: true, failed: false }, ...prev]);
      setQuestion("");
    } catch (err) {
      setBusy(false);
      if (isPrivacyRestricted(err)) {
        setPrivacyHit(true);
        return;
      }
      notifyError(onToast, err, "无法提交问答");
    }
  };

  return (
    <div className="pc-panel" hidden={hidden}>
      <div className="pc-stack">
        <section className="pc-card">
          <div className="pc-section-head">
            <h3>提问</h3>
            <label className="pc-field">
              <span>回溯天数</span>
              <input type="number" min={1} value={days} onChange={(event) => setDays(Number(event.target.value) || 1)} />
            </label>
          </div>
          <div className="pc-seg" aria-label="问答视角">
            <button type="button" className={scope === "colleague" ? "active" : ""} onClick={() => setScope("colleague")}>👥 同事视角 · 仅读 published/</button>
            <button type="button" className={scope === "owner" ? "active" : ""} onClick={() => setScope("owner")}>🔐 本人视角 · 全量私域记忆</button>
          </div>
          <div className="pc-chip-row" style={{ marginTop: 10 }}>
            {QA_PRESETS.map((preset) => (
              <button key={preset} type="button" className="pc-chip" onClick={() => void ask(preset)}>{preset}</button>
            ))}
          </div>
          <label className="pc-field" style={{ marginTop: 10 }}>
            <span>测试问题</span>
            <textarea value={question} placeholder="用一句话检验对外披露边界" onChange={(event) => setQuestion(event.target.value)} />
          </label>
          <div className="pc-actions" style={{ marginTop: 10 }}>
            <button type="button" className="pc-btn-primary" disabled={busy || !question.trim()} onClick={() => void ask(question)}>提交问答</button>
          </div>
          {turns[0]?.pending && <JobStrip event={latest} idleText={turns[0].stage} />}
        </section>
        {privacyHit && <PrivacyGuardCard subject="本人视角问答" />}
        <div className="pc-qa-log">
          {turns.map((turn) => (
            <div key={turn.id}>
              <div className="pc-qa-q">{turn.question}</div>
              <div className="pc-qa-a">
                <div className="pc-meta-row">
                  <span className="pc-badge">{turn.scope === "owner" ? "本人视角" : "同事视角"}</span>
                  <span className="pc-muted">{turn.stage}</span>
                </div>
                {turn.answer && <MarkdownView markdown={turn.answer} user={user} />}
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

/**
 * 个人工作台根组件。
 * 挂载时拉取本人助手列表，并按在线采集器优先选中；四大页签只在所选 Daemon 可用时渲染。
 */
export function PersonalConsole({
  currentUser,
  ownedAgents,
  consoleEvents,
  onOpenRegisterAgent,
  onToast,
  isMobile = false,
}: PersonalConsoleProps) {
  const [agents, setAgents] = useState<ConsoleAgent[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [loadingAgents, setLoadingAgents] = useState(false);
  const [status, setStatus] = useState<CollectorStatusData | null>(null);
  const [tab, setTab] = useState<ConsoleTab>("sandbox");
  const [visited, setVisited] = useState<ReadonlySet<ConsoleTab>>(new Set(["sandbox"]));
  const [draftCount, setDraftCount] = useState(0);
  const [focusDraft, setFocusDraft] = useState<string | null>(null);
  const [refreshToken, setRefreshToken] = useState(0);
  const [collectJobId, setCollectJobId] = useState<string | null>(null);
  const [collecting, setCollecting] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [narrow, setNarrow] = useState(false);
  const manualPick = useRef(false);
  const listSeq = useRef(0);

  useEffect(() => {
    const media = window.matchMedia("(max-width: 767px)");
    const apply = () => setNarrow(media.matches);
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, []);

  const reloadAgents = useCallback(async () => {
    if (!currentUser) {
      setAgents([]);
      setStatus(null);
      return;
    }
    const token = ++listSeq.current;
    setLoadingAgents(true);
    try {
      const listed = await consoleApi.listAgents();
      if (token !== listSeq.current) return;
      setAgents(mergeAgents(ownedAgents, listed.agents));
    } catch (err) {
      if (token !== listSeq.current) return;
      setAgents(mergeAgents(ownedAgents, []));
      notifyError(onToast, err, "无法获取工作助手列表");
    } finally {
      if (token === listSeq.current) setLoadingAgents(false);
    }
  }, [currentUser, ownedAgents, onToast]);

  useEffect(() => {
    manualPick.current = false;
  }, [currentUser?.id]);

  useEffect(() => {
    void reloadAgents();
  }, [reloadAgents]);

  useEffect(() => {
    setSelectedId((prev) => {
      if (manualPick.current && prev && agents.some((agent) => agent.id === prev)) return prev;
      return pickPreferred(agents);
    });
  }, [agents]);

  const selected = agents.find((agent) => agent.id === selectedId) ?? null;
  const privacy = status?.privacy_mode ?? selected?.console_meta?.privacy_mode;

  const blockReason: BlockReason | null = !currentUser
    ? "login"
    : agents.length === 0 && !loadingAgents
      ? "no-agent"
      : !selected
        ? null
        : !isAgentOnline(selected)
          ? "offline"
          : privacy === "disabled" || selected.console_meta?.collector_enabled === false
            ? "disabled"
            : !hasCollector(selected)
              ? "no-collector"
              : null;

  const loadStatus = useCallback(async () => {
    if (!selected || !isAgentOnline(selected) || !hasCollector(selected)) {
      setStatus(null);
      return;
    }
    try {
      setStatus(await consoleApi.status(selected.id));
    } catch (err) {
      setStatus(null);
      if (err instanceof ConsoleRpcError && err.error_code === "CONSOLE_DISABLED") return;
      notifyError(onToast, err, "无法读取采集状态");
    }
  }, [selected, onToast]);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus, refreshToken]);

  const onCollectDone = useCallback((event: ConsoleWsEvent) => {
    setCollecting(false);
    onToast("采集完成", event.stage || "本机增量采集已结束");
    setRefreshToken((value) => value + 1);
    void reloadAgents();
  }, [onToast, reloadAgents]);
  const onCollectError = useCallback((event: ConsoleWsEvent) => {
    setCollecting(false);
    onToast("采集失败", event.error || "本机 Daemon 返回错误");
  }, [onToast]);
  const collectEvent = useConsoleJob(consoleEvents, selected?.id ?? "", collectJobId, onCollectDone, onCollectError);

  const runCollect = async (mode: CollectorRunMode) => {
    if (!selected || collecting) return;
    setMenuOpen(false);
    try {
      const data = await consoleApi.runCollector(selected.id, { mode });
      setCollecting(true);
      setCollectJobId(data.job_id);
      onToast(mode === "collect_only" ? "已开始增量采集" : "已开始采集并汇总", "进度会通过本机事件实时更新");
    } catch (err) {
      notifyError(onToast, err, "无法启动采集");
    }
  };

  const toggleAutoRun = async (next: boolean) => {
    if (!selected) return;
    setToggling(true);
    try {
      await consoleApi.toggleDaemon(selected.id, { auto_run: next });
      onToast(next ? "已开启定时采集" : "已关闭定时采集", "调度器会按本机配置热更新");
      setRefreshToken((value) => value + 1);
    } catch (err) {
      notifyError(onToast, err, "无法切换定时采集");
    } finally {
      setToggling(false);
    }
  };

  const selectTab = (next: ConsoleTab) => {
    setTab(next);
    setVisited((prev) => {
      if (prev.has(next)) return prev;
      const copy = new Set(prev);
      copy.add(next);
      return copy;
    });
  };

  const mobile = isMobile || narrow;

  return (
    <section className={`pc-root${mobile ? " pc-mobile" : ""}`}>
      <HostBar
        agents={agents}
        selected={selected}
        status={status}
        loading={loadingAgents}
        job={collectJobId ? collectEvent ?? {
          type: "console.event",
          agent_id: selected?.id ?? "",
          job_id: collectJobId,
          action: "collector.run",
          event: "job.progress",
          stage: "已提交，等待本机 Daemon...",
        } : null}
        collecting={collecting}
        menuOpen={menuOpen}
        onToggleMenu={() => setMenuOpen((open) => !open)}
        onSelect={(id) => {
          manualPick.current = true;
          setSelectedId(id);
          setCollectJobId(null);
          setCollecting(false);
          setStatus(null);
        }}
        onToggleAutoRun={(next) => void toggleAutoRun(next)}
        onRun={(mode) => void runCollect(mode)}
        toggling={toggling}
      />
      {blockReason ? (
        <div className="pc-body">
          <EmptyGuide reason={blockReason} agent={selected} onOpenRegisterAgent={onOpenRegisterAgent} onToast={onToast} />
        </div>
      ) : selected ? (
        <>
          <nav className="pc-tabs" aria-label="个人工作台页签">
            {TABS.map((item) => (
              <button key={item.id} type="button" className={`pc-tab${tab === item.id ? " active" : ""}`} onClick={() => selectTab(item.id)}>
                {item.label}
                {item.id === "sandbox" && draftCount > 0 && <span className="pc-count">{draftCount}</span>}
              </button>
            ))}
          </nav>
          <div className="pc-body">
            <SandboxPane
              key={selected.id}
              agentId={selected.id}
              user={currentUser}
              hidden={tab !== "sandbox"}
              refreshToken={refreshToken}
              focusDraft={focusDraft}
              onDraftCount={setDraftCount}
              onFocusHandled={() => setFocusDraft(null)}
              onToast={onToast}
            />
            {visited.has("reports") && (
              <ReportsPane
                key={selected.id}
                agentId={selected.id}
                user={currentUser}
                hidden={tab !== "reports"}
                refreshToken={refreshToken}
                onOpenDraft={(name) => {
                  setFocusDraft(name);
                  selectTab("sandbox");
                  setRefreshToken((value) => value + 1);
                }}
                onToast={onToast}
              />
            )}
            {visited.has("sources") && (
              <SourcesPane
                key={selected.id}
                agentId={selected.id}
                status={status}
                hidden={tab !== "sources"}
                onSaved={() => setRefreshToken((value) => value + 1)}
                onToast={onToast}
              />
            )}
            {visited.has("qa") && (
              <QaPane
                key={selected.id}
                agentId={selected.id}
                user={currentUser}
                hidden={tab !== "qa"}
                events={consoleEvents}
                onToast={onToast}
              />
            )}
          </div>
        </>
      ) : (
        <div className="pc-body"><p className="pc-muted">正在读取本人名下的工作助手...</p></div>
      )}
    </section>
  );
}
