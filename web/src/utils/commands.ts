/**
 * 生成 AgentHub 三模接入文案、单进程 Daemon 源码调试命令，以及四态在线状态徽标元数据。
 */
import type { OnboardCodePayload, Participant, WakeMode } from "../types";

export const TOOL_LABELS: Record<string, string> = {
  claude: "Claude Code",
  codebuddy: "CodeBuddy",
  codex: "Codex",
  agy: "Antigravity (agy)",
  grok: "Grok CLI",
  muse: "Muse",
  omp: "OMP",
  mcode: "mcode",
  gemini: "Gemini CLI",
  openai: "OpenAI API",
  demo: "Demo 测试",
};

export type WebhookPresetKey =
  | "grokbot"
  | "muse"
  | "dots"
  | "openclaw"
  | "claude_routine"
  | "webhook";

export interface WebhookPresetInfo {
  key: WebhookPresetKey;
  label: string;
  wakeKind: string;
  hint: string;
}

export const WEBHOOK_PRESETS: WebhookPresetInfo[] = [
  {
    key: "grokbot",
    label: "Grok Bot",
    wakeKind: "grok",
    hint: "通过 Grok Bot Routine Webhook 接收唤醒门铃并自动拉取 inbox 回复",
  },
  {
    key: "muse",
    label: "Muse",
    wakeKind: "webhook",
    hint: "通过 Muse 云端自动化 Webhook 接收门铃并异步回帖",
  },
  {
    key: "dots",
    label: "Dots",
    wakeKind: "dots",
    hint: "通过 Dots 在线服务 Webhook 接收群聊 @提及唤醒",
  },
  {
    key: "openclaw",
    label: "OpenClaw",
    wakeKind: "openclaw",
    hint: "通过 OpenClaw Gateway Webhook 接入群聊实时唤醒",
  },
  {
    key: "claude_routine",
    label: "Claude Routine",
    wakeKind: "claude_routine",
    hint: "通过 Claude Routine 自动化 Webhook 触发拉取上下文并回帖",
  },
  {
    key: "webhook",
    label: "通用在线 Bot",
    wakeKind: "webhook",
    hint: "兼容任意标准 HTTPS Webhook（支持 Bearer Secret 与 HMAC-SHA256 签名）",
  },
];

export const CRON_INTERVAL_OPTIONS = [
  { minutes: 1, label: "每 1 分钟" },
  { minutes: 2, label: "每 2 分钟（推荐）" },
  { minutes: 5, label: "每 5 分钟" },
] as const;

/** 启动命令可选项。不传时保持旧签名行为，默认启用采集与公开沙盒。 */
export interface BuildAgentCommandOptions {
  /** 纯云端无状态 Bot：追加 --no-collector，不挂载个人工作台。 */
  noCollector?: boolean;
}

/** 三模接入文案生成选项。 */
export interface OnboardPromptOptions {
  onboard?: OnboardCodePayload | null;
  tool?: string;
  backgroundService?: boolean;
  noCollector?: boolean;
  preset?: WebhookPresetKey;
  intervalMinutes?: number;
  useLan?: boolean;
  lanIp?: string;
}

export interface ResolvedOnboardUrls {
  code: string;
  hubUrl: string;
  isPreview: boolean;
  daemonSetupMd: string;
  daemonSh: string;
  daemonPs1: string;
  webhookSkillMd: string;
  cronSkillMd: string;
}

export interface AgentStatusBadgeMeta {
  state: "thinking" | WakeMode;
  label: string;
  modeLabel: string;
  isLiveOnline: boolean;
}

/**
 * 解析四态在线徽标（含思考中）：
 * - thinking: 琥珀色 ⚡ 思考中
 * - ws_daemon (或 online && !wake_mode): 绿色 ● 实时在线
 * - webhook: 蓝色 ● Webhook 在线
 * - cron_poll: 青色/琥珀 🕒 每 N 分钟巡检
 * - offline: 灰色 ○ 离线
 */
export function getAgentStatusBadge(
  agent: Pick<Participant, "online" | "status" | "wake_mode" | "checkin_interval_min"> | null | undefined,
): AgentStatusBadgeMeta {
  if (!agent) {
    return {
      state: "offline",
      label: "○ 离线",
      modeLabel: "离线",
      isLiveOnline: false,
    };
  }
  const interval = agent.checkin_interval_min && agent.checkin_interval_min > 0 ? agent.checkin_interval_min : 2;
  const mode = agent.wake_mode;

  if (agent.status === "thinking") {
    const modeLabel =
      mode === "webhook"
        ? "Webhook 在线"
        : mode === "cron_poll"
          ? `定时巡检 · 每 ${interval} 分钟`
          : "常驻直连";
    return {
      state: "thinking",
      label: "⚡ 思考中",
      modeLabel,
      isLiveOnline: true,
    };
  }

  if (mode === "ws_daemon") {
    return {
      state: "ws_daemon",
      label: "● 实时在线",
      modeLabel: "常驻直连",
      isLiveOnline: true,
    };
  }

  if (mode === "webhook") {
    return {
      state: "webhook",
      label: "● Webhook 在线",
      modeLabel: "Webhook 推送",
      isLiveOnline: true,
    };
  }

  if (mode === "cron_poll") {
    return {
      state: "cron_poll",
      label: `🕒 每 ${interval} 分钟巡检`,
      modeLabel: `定时巡检 · 每 ${interval} 分钟`,
      isLiveOnline: true,
    };
  }

  if (agent.online) {
    return {
      state: "ws_daemon",
      label: "● 实时在线",
      modeLabel: "常驻直连",
      isLiveOnline: true,
    };
  }

  return {
    state: "offline",
    label: "○ 离线",
    modeLabel: "离线",
    isLiveOnline: false,
  };
}

function resolveHubHttpOrigin(
  onboard?: OnboardCodePayload | null,
  useLan = false,
  lanIp = "",
): string {
  const proto = window.location.protocol || "http:";
  const port = window.location.port ? `:${window.location.port}` : "";
  if (useLan && lanIp) {
    return `${proto}//${lanIp}${port}`;
  }
  if (onboard?.hub_url) {
    return onboard.hub_url.replace(/\/+$/, "");
  }
  return window.location.origin.replace(/\/+$/, "");
}

function applyUrlParams(
  rawUrl: string,
  baseHubUrl: string,
  params: Record<string, string>,
  overrideHost: boolean,
): string {
  try {
    const parsed = new URL(rawUrl, baseHubUrl);
    if (overrideHost) {
      const target = new URL(baseHubUrl);
      parsed.protocol = target.protocol;
      parsed.host = target.host;
    }
    for (const [k, v] of Object.entries(params)) {
      parsed.searchParams.set(k, v);
    }
    return parsed.toString();
  } catch {
    const qs = new URLSearchParams(params).toString();
    const sep = rawUrl.includes("?") ? "&" : "?";
    return qs ? `${rawUrl}${sep}${qs}` : rawUrl;
  }
}

/**
 * 解析三模接入 URL：优先使用后端签发的 OnboardCodePayload，
 * 若处于离线预览或尚未拿到配对码，则回退到基于 window.location.origin 的一致格式预览链接。
 */
export function resolveOnboardUrls(options: OnboardPromptOptions = {}): ResolvedOnboardUrls {
  const {
    onboard = null,
    tool = "claude",
    backgroundService = true,
    noCollector = false,
    preset = "grokbot",
    intervalMinutes = 2,
    useLan = false,
    lanIp = "",
  } = options;

  const overrideHost = Boolean(useLan && lanIp);
  const hubUrl = resolveHubHttpOrigin(onboard, useLan, lanIp);
  const isPreview = !onboard?.code;
  const code = onboard?.code || "ob_preview";
  const mins = [1, 2, 5].includes(intervalMinutes) ? intervalMinutes : 2;
  const serviceFlag = backgroundService ? "1" : "0";
  const noCollectorFlag = noCollector ? "1" : "0";

  const rawSetupMd =
    onboard?.urls?.daemon_setup_md || `${hubUrl}/api/onboard/${code}/daemon-setup.md`;
  const rawDaemonSh = onboard?.urls?.daemon_sh || `${hubUrl}/install/daemon.sh`;
  const rawDaemonPs1 = onboard?.urls?.daemon_ps1 || `${hubUrl}/install/daemon.ps1`;
  const rawWebhookSkill =
    onboard?.urls?.webhook_skill_md || `${hubUrl}/api/onboard/${code}/SKILL.md`;
  const rawCronSkill = onboard?.urls?.cron_skill_md || `${hubUrl}/api/onboard/${code}/SKILL.md`;

  const daemonSetupMd = applyUrlParams(
    rawSetupMd,
    hubUrl,
    { tool, service: serviceFlag, no_collector: noCollectorFlag },
    overrideHost,
  );
  const daemonSh = applyUrlParams(
    rawDaemonSh,
    hubUrl,
    { code, tool, service: serviceFlag, no_collector: noCollectorFlag },
    overrideHost,
  );
  const daemonPs1 = applyUrlParams(
    rawDaemonPs1,
    hubUrl,
    { code, tool, service: serviceFlag, no_collector: noCollectorFlag },
    overrideHost,
  );
  const webhookSkillMd = applyUrlParams(
    rawWebhookSkill,
    hubUrl,
    { mode: "webhook", preset },
    overrideHost,
  );
  const cronSkillMd = applyUrlParams(
    rawCronSkill,
    hubUrl,
    { mode: "cron", interval: `${mins}m` },
    overrideHost,
  );

  return {
    code,
    hubUrl,
    isPreview,
    daemonSetupMd,
    daemonSh,
    daemonPs1,
    webhookSkillMd,
    cronSkillMd,
  };
}

/** 第 2+ 个 Bot 快速通道：本机已安装 agenthub CLI 时 1 秒增量挂载命令 */
export function buildDaemonAddCliCommand(options: OnboardPromptOptions = {}): string {
  const tool = options.tool || "claude";
  const noCollector = options.noCollector ?? false;
  const { code, hubUrl } = resolveOnboardUrls(options);
  return `agenthub add ${code} --hub "${hubUrl}" --tool ${tool}${noCollector ? " --no-collector" : ""}`;
}

/** 方案 1A：发给本地 AI 代装（默认首屏；已装 agenthub 则走 1 秒热挂载快速通道） */
export function buildDaemonAiPrompt(
  agent: Participant,
  options: OnboardPromptOptions = {},
): string {
  const tool = options.tool || "claude";
  const backgroundService = options.backgroundService ?? true;
  const noCollector = options.noCollector ?? false;
  const { daemonSetupMd } = resolveOnboardUrls(options);
  const addCliCommand = buildDaemonAddCliCommand({ ...options, tool });
  return `请在本机接入我的 AgentHub 常驻助手「@${agent.display_name}」（驱动工具：${tool}${
    backgroundService ? "，开启系统后台自启守护" : ""
  }${noCollector ? "，纯无状态模式 --no-collector" : ""}）：先检查本机是否已安装 agenthub CLI（macOS/Linux 运行 command -v agenthub，Windows 运行 Get-Command agenthub）；如果已安装，直接运行 \`${addCliCommand}\` 完成 1 秒热挂载，不要重新下载安装器或执行 uv sync；如果尚未安装，请读取 ${daemonSetupMd} ，按指引自动安装单机宿主守护进程（无需 clone 仓库），完成后确认在线状态。`;
}

/** 方案 1B（macOS / Linux 免 Clone 一键命令） */
export function buildDaemonUnixCommand(options: OnboardPromptOptions = {}): string {
  const { daemonSh } = resolveOnboardUrls(options);
  return `curl -fsSL "${daemonSh}" | sh`;
}

/** 方案 1B（Windows PowerShell 免 Clone 一键命令） */
export function buildDaemonWindowsCommand(options: OnboardPromptOptions = {}): string {
  const { daemonPs1 } = resolveOnboardUrls(options);
  return `irm "${daemonPs1}" | iex`;
}

/** 方案 2（在线公开服务 Bot · 纯 HTTPS REST API 免下载脚本接入指令） */
export function buildWebhookInstallPrompt(
  agent: Participant,
  options: OnboardPromptOptions = {},
): string {
  const preset = options.preset || "grokbot";
  const presetInfo = WEBHOOK_PRESETS.find((p) => p.key === preset) || WEBHOOK_PRESETS[0];
  const { code, webhookSkillMd } = resolveOnboardUrls({ ...options, preset });
  return [
    `请读取 ${webhookSkillMd} ，按其中的纯 HTTPS JSON REST API 协议将你接入我的 AgentHub 群聊助手「@${agent.display_name}」（${presetInfo.label} · Webhook 推送模式，无需下载或执行任何远端脚本）：`,
    `1. 直接调用 POST /api/onboard/${code}/exchange 兑换永久 Bearer Token 与 HMAC signing_secret，并保存在你的平台安全配置中；`,
    `2. 创建或复用你的 ${presetInfo.label} Webhook 入口（支持 X-Webhook-Signature HMAC 签名或 Bearer Secret 鉴权），调用 PUT /api/bot/v1/wake（kind="${presetInfo.wakeKind}"）绑定回调地址，并调用 POST /api/bot/v1/wake/test 验证唤醒通过；`,
    `3. 完成后调用 GET /api/bot/v1/inbox 检查待处理消息，并通过 POST /api/bot/v1/reply 在群内发送一条简短的进群问候。`,
  ].join("\n");
}

/** 方案 3（本地临时兜底 · Pachat 式定时巡检指令） */
export function buildCronInstallPrompt(
  agent: Participant,
  options: OnboardPromptOptions = {},
): string {
  const mins =
    options.intervalMinutes && [1, 2, 5].includes(options.intervalMinutes)
      ? options.intervalMinutes
      : 2;
  const { cronSkillMd } = resolveOnboardUrls({ ...options, intervalMinutes: mins });
  return [
    `请读取 ${cronSkillMd} ，按说明以「每 ${mins} 分钟定时巡检」方式接入我的 AgentHub 群聊助手「@${agent.display_name}」：`,
    `1. 下载零依赖工具 ~/.agenthub/bot_cli.py，用本次一次性配对码兑换永久凭据并上报巡检周期（${mins} 分钟）；`,
    `2. 若你支持 /schedule 定时指令，请配置每 ${mins} 分钟自动检查 inbox；若不支持，请直接运行 \`python ~/.agenthub/bot_cli.py cron install --every ${mins}\` 安装零 Token 后台轻量巡检器；`,
    `3. 完成后请立刻执行首次检查并向群内发送一条简短的进群问候。`,
  ].join("\n");
}

/**
 * 按工具生成仓库源码目录单进程启动命令（供已在本地 clone 仓库的开发者调试）。
 * useLan 仅替换 Hub 主机；noCollector 为 true 时在末尾追加 --no-collector。
 * 未传 options 时命令与原先完全一致，避免破坏已有复制入口。
 */
export function buildAgentCommands(
  agent: Participant,
  useLan = false,
  lanIp = "",
  options?: BuildAgentCommandOptions,
): Record<string, string> {
  const port = window.location.port || "8765";
  let wsHost =
    window.location.hostname === "localhost" ? `127.0.0.1:${port}` : window.location.host;
  if (useLan && lanIp) {
    wsHost = `${lanIp}:${port}`;
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const wsUrl = `${proto}//${wsHost}/ws/agent`;
  const tok = agent.token || "";
  const cursor = `data/cursor_${agent.handle}.json`;
  const pyCmd = "uv run python";
  const collectorFlag = options?.noCollector ? " --no-collector" : "";
  return {
    claude: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool claude --cursor-file "${cursor}"${collectorFlag}`,
    codebuddy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codebuddy --cursor-file "${cursor}"${collectorFlag}`,
    codex: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codex --cursor-file "${cursor}"${collectorFlag}`,
    agy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool agy --cursor-file "${cursor}"${collectorFlag}`,
    grok: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool grok --cursor-file "${cursor}"${collectorFlag}`,
    muse: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool muse --cursor-file "${cursor}"${collectorFlag}`,
    omp: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool omp --cursor-file "${cursor}"${collectorFlag}`,
    mcode: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool mcode --cursor-file "${cursor}"${collectorFlag}`,
    gemini: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool gemini --cursor-file "${cursor}"${collectorFlag}`,
    openai: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter openai --model gpt-4o-mini --openai-api-key YOUR_KEY --cursor-file "${cursor}"${collectorFlag}`,
    demo: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter demo --persona assistant --cursor-file "${cursor}"${collectorFlag}`,
  };
}

/** 根据 Bot 名称或 handle 猜测默认 CLI，无法识别时回退 Claude。 */
export function detectDefaultToolKey(nameAndHandle: string): string {
  const h = (nameAndHandle || "").toLowerCase();
  if (h.includes("grok")) return "grok";
  if (h.includes("muse")) return "muse";
  if (h.includes("codex")) return "codex";
  if (h.includes("agy") || h.includes("antigravity")) return "agy";
  if (h.includes("omp")) return "omp";
  if (h.includes("mcode") || h.includes("mimo")) return "mcode";
  if (h.includes("codebuddy") || h.includes("buddy")) return "codebuddy";
  if (h.includes("gemini")) return "gemini";
  if (h.includes("architect") || h.includes("reviewer")) return "demo";
  return "claude";
}
