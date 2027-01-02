export type ThemeMode = "system" | "light" | "dark";
export type FontScale = "normal" | "large";

export interface BeforeInstallPromptEvent extends Event {
  readonly platforms: string[];
  readonly userChoice: Promise<{ outcome: "accepted" | "dismissed"; platform: string }>;
  prompt: () => Promise<void>;
}

type NavigatorWithPwa = Navigator & {
  standalone?: boolean;
};

const THEME_STORAGE_KEY = "agenthub_theme_mode";
const FONT_SCALE_STORAGE_KEY = "agenthub_font_scale";
const SOUND_ENABLED_STORAGE_KEY = "agenthub_sound_enabled";

const LIGHT_THEME_COLOR = "#fbfbfd";
const DARK_THEME_COLOR = "#0f1218";

let deferredInstallPrompt: BeforeInstallPromptEvent | null = null;
const installListeners = new Set<(prompt: BeforeInstallPromptEvent | null) => void>();
let installEventsBound = false;

function ensureInstallEventsBound(): void {
  if (installEventsBound || typeof window === "undefined") return;
  installEventsBound = true;

  window.addEventListener("beforeinstallprompt", (ev) => {
    ev.preventDefault();
    deferredInstallPrompt = ev as BeforeInstallPromptEvent;
    installListeners.forEach((cb) => cb(deferredInstallPrompt));
  });

  window.addEventListener("appinstalled", () => {
    deferredInstallPrompt = null;
    installListeners.forEach((cb) => cb(null));
  });
}

export function subscribeInstallPrompt(
  listener: (prompt: BeforeInstallPromptEvent | null) => void,
): () => void {
  ensureInstallEventsBound();
  installListeners.add(listener);
  listener(deferredInstallPrompt);
  return () => {
    installListeners.delete(listener);
  };
}

export async function triggerInstallPrompt(): Promise<"accepted" | "dismissed" | "unavailable"> {
  const promptEv = deferredInstallPrompt;
  if (!promptEv) return "unavailable";
  try {
    await promptEv.prompt();
    const choice = await promptEv.userChoice;
    deferredInstallPrompt = null;
    installListeners.forEach((cb) => cb(null));
    return choice.outcome;
  } catch {
    return "unavailable";
  }
}

export function isStandaloneMode(): boolean {
  if (typeof window === "undefined") return false;
  const nav = window.navigator as NavigatorWithPwa;
  const mql = window.matchMedia?.("(display-mode: standalone)").matches;
  return Boolean(mql || nav.standalone);
}

export function isIosSafari(): boolean {
  if (typeof window === "undefined") return false;
  if (isStandaloneMode()) return false;
  const ua = window.navigator.userAgent || "";
  const isIos =
    /iphone|ipad|ipod/i.test(ua) ||
    (window.navigator.platform === "MacIntel" && window.navigator.maxTouchPoints > 1);
  if (!isIos) return false;
  const isOtherBrowser = /crios|fxios|edgios|opios|duckduckgo/i.test(ua);
  const isSafari = /safari/i.test(ua) && !isOtherBrowser;
  return isSafari;
}

export function getStoredTheme(): ThemeMode {
  try {
    const raw = localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === "light" || raw === "dark" || raw === "system") return raw;
  } catch {
    // Ignore storage access errors
  }
  return "system";
}

export function resolveEffectiveTheme(mode: ThemeMode): "light" | "dark" {
  if (mode === "light" || mode === "dark") return mode;
  if (typeof window !== "undefined" && window.matchMedia?.("(prefers-color-scheme: dark)").matches) {
    return "dark";
  }
  return "light";
}

export function applyTheme(mode: ThemeMode): "light" | "dark" {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, mode);
  } catch {
    // Ignore storage access errors
  }
  const effective = resolveEffectiveTheme(mode);
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = effective;
    const themeMeta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (themeMeta) {
      themeMeta.content = effective === "dark" ? DARK_THEME_COLOR : LIGHT_THEME_COLOR;
    }
    const statusBarMeta = document.querySelector<HTMLMetaElement>(
      'meta[name="apple-mobile-web-app-status-bar-style"]',
    );
    if (statusBarMeta) {
      statusBarMeta.content = effective === "dark" ? "black-translucent" : "default";
    }
  }
  return effective;
}

export function subscribeSystemTheme(onChange: () => void): () => void {
  if (typeof window === "undefined" || !window.matchMedia) return () => {};
  const mql = window.matchMedia("(prefers-color-scheme: dark)");
  const handler = () => onChange();
  if (typeof mql.addEventListener === "function") {
    mql.addEventListener("change", handler);
    return () => mql.removeEventListener("change", handler);
  }
  mql.addListener(handler);
  return () => mql.removeListener(handler);
}

export function getStoredFontScale(): FontScale {
  try {
    const raw = localStorage.getItem(FONT_SCALE_STORAGE_KEY);
    if (raw === "normal" || raw === "large") return raw;
  } catch {
    // Ignore
  }
  return "normal";
}

export function applyFontScale(scale: FontScale): void {
  try {
    localStorage.setItem(FONT_SCALE_STORAGE_KEY, scale);
  } catch {
    // Ignore
  }
  if (typeof document !== "undefined") {
    document.documentElement.dataset.fontScale = scale;
  }
}

export function getStoredSoundEnabled(): boolean {
  try {
    const raw = localStorage.getItem(SOUND_ENABLED_STORAGE_KEY);
    if (raw === "false") return false;
  } catch {
    // Ignore
  }
  return true;
}

export function setStoredSoundEnabled(enabled: boolean): void {
  try {
    localStorage.setItem(SOUND_ENABLED_STORAGE_KEY, enabled ? "true" : "false");
  } catch {
    // Ignore
  }
}

export function syncAppBadge(count: number): void {
  if (typeof navigator === "undefined") return;
  const nav = navigator as Partial<Pick<Navigator, "setAppBadge" | "clearAppBadge">>;
  const safeCount = Math.max(0, Math.floor(count));
  if (safeCount > 0) {
    if (typeof nav.setAppBadge === "function") {
      nav.setAppBadge(safeCount).catch(() => {});
    }
  } else if (typeof nav.clearAppBadge === "function") {
    nav.clearAppBadge().catch(() => {});
  }
}

export function clearPwaUserState(): void {
  if (typeof navigator === "undefined") return;
  const nav = navigator as Partial<Pick<Navigator, "clearAppBadge">>;
  if (typeof nav.clearAppBadge === "function") {
    nav.clearAppBadge().catch(() => {});
  }

  if ("serviceWorker" in navigator) {
    const msg = { type: "CLEAR_USER_STATE" };
    try {
      navigator.serviceWorker.controller?.postMessage(msg);
    } catch {
      // Ignore
    }
    navigator.serviceWorker.ready
      .then((reg) => {
        reg.active?.postMessage(msg);
      })
      .catch(() => {});
  }
}

export function registerServiceWorker(onNavigateRoom?: (roomId: string) => void): () => void {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) {
    return () => {};
  }

  navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
    // Ignore registration errors in unsupported/dev environments
  });

  const handleMessage = (ev: MessageEvent) => {
    const data = ev.data as { type?: string; roomId?: string } | null;
    if (data && data.type === "NAVIGATE_ROOM" && typeof data.roomId === "string" && data.roomId) {
      onNavigateRoom?.(data.roomId);
    }
  };

  navigator.serviceWorker.addEventListener("message", handleMessage);
  return () => {
    navigator.serviceWorker.removeEventListener("message", handleMessage);
  };
}
