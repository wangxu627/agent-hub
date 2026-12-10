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

export function buildAgentCommands(
  agent: Participant,
  useLan = false,
  lanIp = "",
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
  return {
    claude: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool claude --cursor-file "${cursor}"`,
    codex: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codex --cursor-file "${cursor}"`,
    agy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool agy --cursor-file "${cursor}"`,
    omp: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool omp --cursor-file "${cursor}"`,
    mcode: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool mcode --cursor-file "${cursor}"`,
    codebuddy: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool codebuddy --cursor-file "${cursor}"`,
    gemini: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter cli --cli-tool gemini --cursor-file "${cursor}"`,
    openai: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter openai --model gpt-4o-mini --openai-api-key YOUR_KEY --cursor-file "${cursor}"`,
    demo: `${pyCmd} -m daemon.agent_daemon --hub "${wsUrl}" --token "${tok}" --adapter demo --persona assistant --cursor-file "${cursor}"`,
  };
}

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
