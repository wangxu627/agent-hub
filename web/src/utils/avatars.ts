import type { Participant } from "../types";

export interface BotAvatarDef {
  id: string;
  name: string;
  group: "robot" | "animal";
  body: string;
}

export const BOT_AVATARS: BotAvatarDef[] = [
  {
    id: "robot-blue",
    name: "经典蓝",
    group: "robot",
    body: `
      <rect x="13" y="18" width="38" height="32" rx="9" fill="#60a5fa"/>
      <rect x="18" y="24" width="28" height="16" rx="8" fill="#0f172a"/>
      <circle cx="26" cy="32" r="4" fill="#7dd3fc"/><circle cx="38" cy="32" r="4" fill="#7dd3fc"/>
      <circle cx="26" cy="32" r="1.6" fill="#0f172a"/><circle cx="38" cy="32" r="1.6" fill="#0f172a"/>
      <path d="M25 44h14" stroke="#1e3a8a" stroke-width="3" stroke-linecap="round"/>
      <path d="M32 18V9" stroke="#94a3b8" stroke-width="3" stroke-linecap="round"/>
      <circle cx="32" cy="8" r="4" fill="#f87171"/>`,
  },
  {
    id: "robot-orange",
    name: "元气橙",
    group: "robot",
    body: `
      <rect x="14" y="16" width="36" height="34" rx="8" fill="#fb923c"/>
      <rect x="20" y="24" width="24" height="14" rx="7" fill="#fff7ed"/>
      <circle cx="27" cy="31" r="3.5" fill="#0f172a"/><circle cx="37" cy="31" r="3.5" fill="#0f172a"/>
      <circle cx="28" cy="30" r="1.2" fill="#fff"/><circle cx="38" cy="30" r="1.2" fill="#fff"/>
      <path d="M26 44q6 5 12 0" stroke="#9a3412" stroke-width="3" fill="none" stroke-linecap="round"/>
      <circle cx="20" cy="12" r="3" fill="#fcd34d"/><circle cx="44" cy="12" r="3" fill="#fcd34d"/>`,
  },
  {
    id: "robot-green",
    name: "薄荷绿",
    group: "robot",
    body: `
      <rect x="12" y="20" width="40" height="30" rx="12" fill="#34d399"/>
      <rect x="19" y="27" width="26" height="14" rx="7" fill="#064e3b"/>
      <circle cx="27" cy="34" r="3.8" fill="#a7f3d0"/><circle cx="37" cy="34" r="3.8" fill="#a7f3d0"/>
      <circle cx="27" cy="34" r="1.5" fill="#064e3b"/><circle cx="37" cy="34" r="1.5" fill="#064e3b"/>
      <path d="M28 46h8" stroke="#065f46" stroke-width="3" stroke-linecap="round"/>
      <path d="M32 20v-7" stroke="#6ee7b7" stroke-width="3" stroke-linecap="round"/><circle cx="32" cy="11" r="3.5" fill="#fbbf24"/>`,
  },
  {
    id: "robot-pink",
    name: "樱花粉",
    group: "robot",
    body: `
      <rect x="15" y="18" width="34" height="32" rx="14" fill="#f472b6"/>
      <path d="M20 30q12-8 24 0" stroke="#9d174d" stroke-width="2" fill="none"/>
      <circle cx="26" cy="34" r="4" fill="#fff"/><circle cx="38" cy="34" r="4" fill="#fff"/>
      <circle cx="27" cy="35" r="2" fill="#831843"/><circle cx="39" cy="35" r="2" fill="#831843"/>
      <path d="M29 44q3 3 6 0" stroke="#9d174d" stroke-width="2.5" fill="none" stroke-linecap="round"/>
      <path d="M32 18v-6" stroke="#f9a8d4" stroke-width="3" stroke-linecap="round"/><circle cx="32" cy="10" r="3" fill="#fff"/>`,
  },
  {
    id: "robot-purple",
    name: "幻紫",
    group: "robot",
    body: `
      <rect x="13" y="17" width="38" height="33" rx="7" fill="#a78bfa"/>
      <rect x="17" y="21" width="30" height="18" rx="4" fill="#2e1065"/>
      <rect x="21" y="26" width="9" height="8" rx="2" fill="#c4b5fd"/><rect x="34" y="26" width="9" height="8" rx="2" fill="#c4b5fd"/>
      <rect x="24" y="28" width="3" height="4" fill="#2e1065"/><rect x="37" y="28" width="3" height="4" fill="#2e1065"/>
      <path d="M26 46h12" stroke="#5b21b6" stroke-width="3" stroke-linecap="round"/>
      <path d="M32 17v-8" stroke="#c4b5fd" stroke-width="3"/><circle cx="32" cy="8" r="3.5" fill="#f472b6"/>`,
  },
  {
    id: "robot-round",
    name: "圆滚滚",
    group: "robot",
    body: `
      <circle cx="32" cy="34" r="20" fill="#38bdf8"/>
      <circle cx="32" cy="34" r="15" fill="#e0f2fe"/>
      <circle cx="26" cy="32" r="4" fill="#0369a1"/><circle cx="38" cy="32" r="4" fill="#0369a1"/>
      <circle cx="27" cy="31" r="1.4" fill="#fff"/><circle cx="39" cy="31" r="1.4" fill="#fff"/>
      <path d="M27 41q5 4 10 0" stroke="#0369a1" stroke-width="2.5" fill="none" stroke-linecap="round"/>
      <path d="M32 14V8" stroke="#7dd3fc" stroke-width="3" stroke-linecap="round"/><circle cx="32" cy="7" r="3.5" fill="#fb7185"/>`,
  },
  {
    id: "robot-visor",
    name: "面罩侠",
    group: "robot",
    body: `
      <rect x="12" y="18" width="40" height="32" rx="10" fill="#475569"/>
      <rect x="17" y="25" width="30" height="13" rx="6.5" fill="#0f172a"/>
      <rect x="20" y="28" width="24" height="7" rx="3.5" fill="#22d3ee"/>
      <path d="M23 31.5h5M36 31.5h5" stroke="#083344" stroke-width="2.5" stroke-linecap="round"/>
      <path d="M26 46h12" stroke="#1e293b" stroke-width="3" stroke-linecap="round"/>
      <rect x="28" y="11" width="8" height="7" rx="2" fill="#94a3b8"/>`,
  },
  {
    id: "robot-cube",
    name: "方块头",
    group: "robot",
    body: `
      <rect x="14" y="14" width="36" height="36" rx="6" fill="#facc15"/>
      <rect x="20" y="23" width="24" height="14" rx="3" fill="#422006"/>
      <circle cx="27" cy="30" r="3.5" fill="#fde68a"/><circle cx="37" cy="30" r="3.5" fill="#fde68a"/>
      <circle cx="27" cy="30" r="1.4" fill="#422006"/><circle cx="37" cy="30" r="1.4" fill="#422006"/>
      <path d="M27 44l5 3 5-3" stroke="#854d0e" stroke-width="2.5" fill="none" stroke-linejoin="round"/>
      <rect x="22" y="8" width="6" height="6" rx="2" fill="#a3a3a3"/><rect x="36" y="8" width="6" height="6" rx="2" fill="#a3a3a3"/>`,
  },
  {
    id: "robot-teal",
    name: "青柠",
    group: "robot",
    body: `
      <rect x="14" y="20" width="36" height="30" rx="9" fill="#2dd4bf"/>
      <circle cx="26" cy="34" r="4.5" fill="#fff"/><circle cx="38" cy="34" r="4.5" fill="#fff"/>
      <circle cx="27" cy="35" r="2" fill="#0f766e"/><circle cx="39" cy="35" r="2" fill="#0f766e"/>
      <path d="M28 45q4 3 8 0" stroke="#115e59" stroke-width="2.5" fill="none" stroke-linecap="round"/>
      <path d="M32 20v-8" stroke="#5eead4" stroke-width="3"/><circle cx="32" cy="10" r="4" fill="#fb923c"/>`,
  },
  {
    id: "robot-red",
    name: "小红",
    group: "robot",
    body: `
      <rect x="13" y="17" width="38" height="33" rx="11" fill="#f87171"/>
      <rect x="19" y="25" width="26" height="14" rx="7" fill="#450a0a"/>
      <path d="M23 32h6M35 32h6" stroke="#fecaca" stroke-width="3" stroke-linecap="round"/>
      <circle cx="26" cy="32" r="2" fill="#fff"/><circle cx="38" cy="32" r="2" fill="#fff"/>
      <path d="M28 45h8" stroke="#7f1d1d" stroke-width="3" stroke-linecap="round"/>
      <path d="M25 17l-4-7M39 17l4-7" stroke="#fca5a5" stroke-width="3" stroke-linecap="round"/>`,
  },
  {
    id: "animal-cat",
    name: "橘猫",
    group: "animal",
    body: `
      <path d="M16 26l-2-14 12 8M48 26l2-14-12 8" fill="#fb923c"/>
      <circle cx="32" cy="35" r="19" fill="#fb923c"/>
      <ellipse cx="26" cy="34" rx="3.5" ry="4.5" fill="#fff"/><ellipse cx="38" cy="34" rx="3.5" ry="4.5" fill="#fff"/>
      <ellipse cx="26" cy="34" rx="1.6" ry="2.8" fill="#1f2937"/><ellipse cx="38" cy="34" rx="1.6" ry="2.8" fill="#1f2937"/>
      <path d="M29 41q3 3 6 0" stroke="#7c2d12" stroke-width="2.5" fill="none" stroke-linecap="round"/>
      <path d="M20 39l-8-2M20 42l-8 2M44 39l8-2M44 42l8 2" stroke="#fb923c" stroke-width="2" stroke-linecap="round"/>`,
  },
  {
    id: "animal-dog",
    name: "小狗",
    group: "animal",
    body: `
      <ellipse cx="17" cy="32" rx="8" ry="14" fill="#a16207" transform="rotate(-15 17 32)"/>
      <ellipse cx="47" cy="32" rx="8" ry="14" fill="#a16207" transform="rotate(15 47 32)"/>
      <circle cx="32" cy="34" r="18" fill="#d97706"/>
      <ellipse cx="32" cy="42" rx="9" ry="7" fill="#fde68a"/>
      <circle cx="26" cy="32" r="3" fill="#1f2937"/><circle cx="38" cy="32" r="3" fill="#1f2937"/>
      <circle cx="27" cy="31" r="1" fill="#fff"/><circle cx="39" cy="31" r="1" fill="#fff"/>
      <ellipse cx="32" cy="39" rx="3" ry="2.2" fill="#1f2937"/>
      <path d="M32 41v3M28 46q4 3 8 0" stroke="#78350f" stroke-width="2" fill="none" stroke-linecap="round"/>`,
  },
  {
    id: "animal-fox",
    name: "小狐狸",
    group: "animal",
    body: `
      <path d="M14 20l6 16-8-2zM50 20l-6 16 8-2z" fill="#ea580c"/>
      <path d="M32 16c12 0 20 9 20 20 0 12-9 18-20 18s-20-6-20-18c0-11 8-20 20-20z" fill="#f97316"/>
      <path d="M32 30c-7 0-12 5-13 11 4 6 9 9 13 9s9-3 13-9c-1-6-6-11-13-11z" fill="#fff7ed"/>
      <circle cx="25" cy="32" r="2.6" fill="#1f2937"/><circle cx="39" cy="32" r="2.6" fill="#1f2937"/>
      <ellipse cx="32" cy="43" rx="3" ry="2.3" fill="#1f2937"/>`,
  },
  {
    id: "animal-panda",
    name: "熊猫",
    group: "animal",
    body: `
      <circle cx="15" cy="19" r="9" fill="#1f2937"/><circle cx="49" cy="19" r="9" fill="#1f2937"/>
      <circle cx="32" cy="35" r="19" fill="#fff"/>
      <ellipse cx="24" cy="31" rx="6" ry="7" fill="#1f2937" transform="rotate(-15 24 31)"/>
      <ellipse cx="40" cy="31" rx="6" ry="7" fill="#1f2937" transform="rotate(15 40 31)"/>
      <circle cx="24" cy="31" r="2.6" fill="#fff"/><circle cx="40" cy="31" r="2.6" fill="#fff"/>
      <circle cx="24" cy="31" r="1.3" fill="#111"/><circle cx="40" cy="31" r="1.3" fill="#111"/>
      <ellipse cx="32" cy="42" rx="3" ry="2.3" fill="#111"/>`,
  },
  {
    id: "animal-bear",
    name: "小熊",
    group: "animal",
    body: `
      <circle cx="16" cy="20" r="9" fill="#92400e"/><circle cx="48" cy="20" r="9" fill="#92400e"/>
      <circle cx="32" cy="35" r="19" fill="#b45309"/>
      <circle cx="32" cy="42" r="9" fill="#fde68a"/>
      <circle cx="25" cy="32" r="2.6" fill="#1f2937"/><circle cx="39" cy="32" r="2.6" fill="#1f2937"/>
      <ellipse cx="32" cy="39" rx="3.4" ry="2.6" fill="#1f2937"/>
      <path d="M32 42v3M29 47q3 2 6 0" stroke="#78350f" stroke-width="2" fill="none" stroke-linecap="round"/>`,
  },
  {
    id: "animal-bunny",
    name: "兔子",
    group: "animal",
    body: `
      <ellipse cx="23" cy="15" rx="6" ry="14" fill="#fff" stroke="#e5e7eb" stroke-width="1.5" transform="rotate(-8 23 15)"/>
      <ellipse cx="41" cy="15" rx="6" ry="14" fill="#fff" stroke="#e5e7eb" stroke-width="1.5" transform="rotate(8 41 15)"/>
      <ellipse cx="23" cy="15" rx="2.6" ry="9" fill="#fbcfe8"/><ellipse cx="41" cy="15" rx="2.6" ry="9" fill="#fbcfe8"/>
      <circle cx="32" cy="38" r="17" fill="#fff" stroke="#e5e7eb" stroke-width="1.5"/>
      <circle cx="26" cy="36" r="2.6" fill="#1f2937"/><circle cx="38" cy="36" r="2.6" fill="#1f2937"/>
      <path d="M29 43l3 2 3-2" stroke="#db2777" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>
      <circle cx="32" cy="42" r="2" fill="#f472b6"/>`,
  },
  {
    id: "animal-owl",
    name: "猫头鹰",
    group: "animal",
    body: `
      <path d="M16 22l4-10 8 7M48 22l-4-10-8 7" fill="#7c3aed"/>
      <ellipse cx="32" cy="36" rx="20" ry="18" fill="#8b5cf6"/>
      <ellipse cx="32" cy="41" rx="12" ry="11" fill="#ede9fe"/>
      <circle cx="24" cy="33" r="7" fill="#fff"/><circle cx="40" cy="33" r="7" fill="#fff"/>
      <circle cx="24" cy="33" r="3.2" fill="#1f2937"/><circle cx="40" cy="33" r="3.2" fill="#1f2937"/>
      <circle cx="25" cy="32" r="1" fill="#fff"/><circle cx="41" cy="32" r="1" fill="#fff"/>
      <path d="M32 37l-3 4h6z" fill="#f59e0b"/>`,
  },
  {
    id: "animal-penguin",
    name: "企鹅",
    group: "animal",
    body: `
      <ellipse cx="32" cy="36" rx="18" ry="21" fill="#1f2937"/>
      <ellipse cx="32" cy="39" rx="12" ry="16" fill="#fff"/>
      <circle cx="26" cy="30" r="3.4" fill="#fff"/><circle cx="38" cy="30" r="3.4" fill="#fff"/>
      <circle cx="26" cy="30" r="1.6" fill="#111"/><circle cx="38" cy="30" r="1.6" fill="#111"/>
      <path d="M32 34l-4 4h8z" fill="#fbbf24"/>
      <path d="M18 46q-6 4-10 0M46 46q6 4 10 0" stroke="#1f2937" stroke-width="3" fill="none" stroke-linecap="round"/>`,
  },
  {
    id: "animal-frog",
    name: "青蛙",
    group: "animal",
    body: `
      <circle cx="18" cy="22" r="8" fill="#4ade80"/><circle cx="46" cy="22" r="8" fill="#4ade80"/>
      <circle cx="18" cy="22" r="3.5" fill="#fff"/><circle cx="46" cy="22" r="3.5" fill="#fff"/>
      <circle cx="18" cy="22" r="1.7" fill="#14532d"/><circle cx="46" cy="22" r="1.7" fill="#14532d"/>
      <ellipse cx="32" cy="38" rx="19" ry="16" fill="#22c55e"/>
      <path d="M22 36q4-5 8 0M34 36q4-5 8 0" stroke="#14532d" stroke-width="2" fill="none"/>
      <circle cx="26" cy="37" r="2.6" fill="#fff"/><circle cx="38" cy="37" r="2.6" fill="#fff"/>
      <circle cx="26" cy="37" r="1.3" fill="#14532d"/><circle cx="38" cy="37" r="1.3" fill="#14532d"/>
      <path d="M24 45q8 6 16 0" stroke="#14532d" stroke-width="2.5" fill="none" stroke-linecap="round"/>`,
  },
  {
    id: "animal-lion",
    name: "狮子",
    group: "animal",
    body: `
      <circle cx="32" cy="34" r="22" fill="#f59e0b"/>
      <circle cx="32" cy="34" r="17" fill="#fbbf24"/>
      <circle cx="32" cy="40" r="10" fill="#fde68a"/>
      <circle cx="25" cy="31" r="2.8" fill="#78350f"/><circle cx="39" cy="31" r="2.8" fill="#78350f"/>
      <ellipse cx="32" cy="37" rx="3.2" ry="2.4" fill="#78350f"/>
      <path d="M32 39v3M28 44q4 3 8 0" stroke="#78350f" stroke-width="2" fill="none" stroke-linecap="round"/>`,
  },
];

export const BOT_AVATAR_MAP: Record<string, BotAvatarDef> = Object.fromEntries(
  BOT_AVATARS.map((a) => [a.id, a]),
);

export function avatarSvg(id: string): string {
  const a = BOT_AVATAR_MAP[id];
  return a
    ? `<svg width="100%" height="100%" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">${a.body}</svg>`
    : "";
}

export function mascotSvg(handle: string, kind: "human" | "agent"): string {
  const h = (handle || "").toLowerCase();
  if (kind === "human") {
    return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none">
      <circle cx="12" cy="8" r="4" fill="#14161a"/>
      <path d="M5 20c0-3.8 3.1-6 7-6s7 2.2 7 6" stroke="#14161a" stroke-width="2.2" stroke-linecap="round"/>
    </svg>`;
  }
  if (h.includes("claude") || h.includes("architect")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <rect x="4" y="6" width="16" height="10" rx="2" fill="#e07a5f"/>
      <rect x="6" y="16" width="2.5" height="3.5" fill="#e07a5f"/>
      <rect x="10.8" y="16" width="2.5" height="3.5" fill="#e07a5f"/>
      <rect x="15.5" y="16" width="2.5" height="3.5" fill="#e07a5f"/>
      <rect x="8" y="9.5" width="2" height="2.4" fill="#111"/>
      <rect x="14" y="9.5" width="2" height="2.4" fill="#111"/>
    </svg>`;
  }
  if (h.includes("review") || h.includes("gpt") || h.includes("codex")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <path d="M12 3L21 20H3L12 3Z" fill="#facc15" stroke="#eab308" stroke-width="1.2" stroke-linejoin="round"/>
      <circle cx="9.6" cy="13" r="2.1" fill="#fff" stroke="#111" stroke-width="1.2"/>
      <circle cx="14.4" cy="13" r="2.1" fill="#fff" stroke="#111" stroke-width="1.2"/>
      <circle cx="9.6" cy="13" r="0.8" fill="#111"/>
      <circle cx="14.4" cy="13" r="0.8" fill="#111"/>
      <path d="M9.5 17.5L12 16.5L14.5 17.5V19L12 18L9.5 19Z" fill="#111"/>
    </svg>`;
  }
  if (h.includes("agy") || h.includes("antigravity")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <rect x="4" y="4" width="16" height="16" rx="6" fill="#8b5cf6"/>
      <circle cx="9.5" cy="11.5" r="2" fill="#fff"/>
      <circle cx="14.5" cy="11.5" r="2" fill="#fff"/>
      <circle cx="9.8" cy="11.5" r="0.9" fill="#111"/>
      <circle cx="14.8" cy="11.5" r="0.9" fill="#111"/>
      <path d="M9.5 15.8c1.4 1.1 3.6 1.1 5 0" stroke="#fff" stroke-width="1.6" stroke-linecap="round" fill="none"/>
    </svg>`;
  }
  if (h.includes("omp") || h.includes("pi")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <circle cx="12" cy="12" r="9" fill="#10b981"/>
      <circle cx="9.3" cy="11" r="1.9" fill="#fff"/>
      <circle cx="14.7" cy="11" r="1.9" fill="#fff"/>
      <circle cx="9.5" cy="11" r="0.9" fill="#111"/>
      <circle cx="14.9" cy="11" r="0.9" fill="#111"/>
      <rect x="9.5" y="15" width="5" height="1.8" rx="0.9" fill="#fff"/>
    </svg>`;
  }
  if (h.includes("codebuddy") || h.includes("buddy") || h.includes("cbc")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <rect x="3.5" y="5" width="17" height="14" rx="7" fill="#06b6d4"/>
      <circle cx="9.5" cy="11.8" r="1.9" fill="#fff"/>
      <circle cx="14.5" cy="11.8" r="1.9" fill="#fff"/>
      <circle cx="9.5" cy="11.8" r="0.9" fill="#111"/>
      <circle cx="14.5" cy="11.8" r="0.9" fill="#111"/>
    </svg>`;
  }
  if (h.includes("gemini") || h.includes("mimo") || h.includes("mcode")) {
    return `<svg width="24" height="24" viewBox="0 0 24 24">
      <path d="M12 3c2 0 3.2 1.2 4 2.2 1.6-.2 3.2.8 3.6 2.4 1.2 1 1.6 2.8.8 4.4.8 1.6.4 3.4-.8 4.4-.4 1.6-2 2.6-3.6 2.4-.8 1-2 2.2-4 2.2s-3.2-1.2-4-2.2c-1.6.2-3.2-.8-3.6-2.4-1.2-1-1.6-2.8-.8-4.4-.8-1.6-.4-3.4.8-4.4.4-1.6 2-2.6 3.6-2.4.8-1 2-2.2 4-2.2z" fill="#60a5fa"/>
      <circle cx="9.8" cy="11.5" r="1.8" fill="#fff"/>
      <circle cx="14.2" cy="11.5" r="1.8" fill="#fff"/>
      <circle cx="10.2" cy="11.5" r="0.9" fill="#111"/>
      <circle cx="14.6" cy="11.5" r="0.9" fill="#111"/>
    </svg>`;
  }
  return `<svg width="24" height="24" viewBox="0 0 24 24">
    <circle cx="12" cy="12" r="9" fill="#18181b"/>
    <rect x="8.5" y="9.5" width="2.2" height="5" rx="1.1" fill="#fff"/>
    <rect x="13.3" y="9.5" width="2.2" height="5" rx="1.1" fill="#fff"/>
  </svg>`;
}

export function avatarSvgFor(
  participant: Partial<Participant> | undefined,
  kind: "human" | "agent",
  label?: string,
): string {
  const id = participant?.avatar;
  if (id && BOT_AVATAR_MAP[id]) return avatarSvg(id);
  return mascotSvg(label || participant?.handle || "", kind);
}
