/**
 * 生成 PC 端工作助手启动命令。
 * 默认一条 uv run python -m daemon.agent_daemon 同时承载群聊与个人工作台。
 */
import type { Participant } from "../types";

export const TOOL_LABELS: Record<string, string> = {
  claude: "Claude Code",
  codex: "Codex",
  agy: "Antigravity (agy)",
  omp: "OMP",
  mcode: "mcode",
  codebuddy: "CodeBuddy",
  gemini: "Gemini CLI",
  openai: "OpenAI API",
  demo: "Demo 测试",
};

/** 启动命令可选项。不传时保持旧签名行为，默认启用采集与公开沙盒。 */
export interface BuildAgentCommandOptions {
  /** 纯云端无状态 Bot：追加 --no-collector，不挂载个人工作台。 */
  noCollector?: boolean;
}

/**
 * 按工具生成单进程启动命令。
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
    codex: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codex --cursor-file "${cursor}"${collectorFlag}`,
    agy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool agy --cursor-file "${cursor}"${collectorFlag}`,
    omp: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool omp --cursor-file "${cursor}"${collectorFlag}`,
    mcode: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool mcode --cursor-file "${cursor}"${collectorFlag}`,
    codebuddy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codebuddy --cursor-file "${cursor}"${collectorFlag}`,
    gemini: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool gemini --cursor-file "${cursor}"${collectorFlag}`,
    openai: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter openai --model gpt-4o-mini --openai-api-key YOUR_KEY --cursor-file "${cursor}"${collectorFlag}`,
    demo: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter demo --persona assistant --cursor-file "${cursor}"${collectorFlag}`,
  };
}

/** 根据 Bot 名称或 handle 猜测默认 CLI，无法识别时回退 Claude。 */
export function detectDefaultToolKey(nameAndHandle: string): string {
  const h = (nameAndHandle || "").toLowerCase();
  if (h.includes("codex")) return "codex";
  if (h.includes("agy") || h.includes("antigravity")) return "agy";
  if (h.includes("omp")) return "omp";
  if (h.includes("mcode") || h.includes("mimo")) return "mcode";
  if (h.includes("codebuddy") || h.includes("buddy")) return "codebuddy";
  if (h.includes("gemini")) return "gemini";
  if (h.includes("architect") || h.includes("reviewer")) return "demo";
  return "claude";
}
