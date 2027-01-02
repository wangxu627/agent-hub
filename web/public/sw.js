/*
 * AgentHub Service Worker — security-first static shell cache.
 *
 * Hard rule: API, auth and WebSocket traffic is NEVER intercepted, NEVER passed to
 * event.respondWith and NEVER written to (or read from) CacheStorage. Those requests
 * fall straight through to the browser's native network stack.
 */

const STATIC_CACHE = "agenthub-static-v1";
const NAV_CACHE = "agenthub-nav-v1";
const SHELL_KEY = "/";
const STATIC_PREFIXES = ["/assets/", "/icons/"];
const STATIC_EXACT = new Set(["/favicon.svg", "/manifest.webmanifest"]);

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(
        keys
          .filter((key) => key !== STATIC_CACHE && key !== NAV_CACHE)
          .map((key) => caches.delete(key))
      );
      await self.clients.claim();
    })()
  );
});

function isStaticAsset(pathname) {
  return (
    STATIC_PREFIXES.some((prefix) => pathname.startsWith(prefix)) ||
    STATIC_EXACT.has(pathname)
  );
}

async function cacheFirst(request) {
  const cache = await caches.open(STATIC_CACHE);
  const cached = await cache.match(request);
  if (cached) return cached;

  const response = await fetch(request);
  if (response && response.ok) {
    await cache.put(request, response.clone());
  }
  return response;
}

async function networkFirstShell(request) {
  try {
    const response = await fetch(request);
    if (response && response.ok) {
      const cache = await caches.open(NAV_CACHE);
      await cache.put(SHELL_KEY, response.clone());
    }
    return response;
  } catch (err) {
    const cache = await caches.open(NAV_CACHE);
    const cachedShell = await cache.match(SHELL_KEY);
    if (cachedShell) return cachedShell;
    return new Response(
      "<!DOCTYPE html><meta charset=\"utf-8\"><title>AgentHub 离线</title><body style=\"font-family:system-ui;padding:24px;text-align:center;color:#475569\"><h2>当前处于离线状态</h2><p>请检查网络连接后重试；已缓存的静态资源与页面壳仍可离线打开。</p></body>",
      { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
    );
  }
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;

  let url;
  try {
    url = new URL(request.url);
  } catch (err) {
    return;
  }

  if (url.origin !== self.location.origin) return;

  // Gate 12 red line: API, auth and WebSocket traffic must pass straight through
  // to the browser network stack — never event.respondWith, never CacheStorage.
  const pathname = url.pathname;
  if (
    pathname.startsWith("/api/") ||
    pathname.startsWith("/todo/api/") ||
    pathname.startsWith("/ws/") ||
    pathname === "/sw.js"
  ) {
    return;
  }

  if (isStaticAsset(pathname)) {
    event.respondWith(cacheFirst(request));
    return;
  }

  if (request.mode === "navigate" && !url.pathname.startsWith("/todo")) {
    event.respondWith(networkFirstShell(request));
  }
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "CLEAR_USER_STATE") {
    event.waitUntil(
      (async () => {
        try {
          await caches.delete(NAV_CACHE);
        } catch (err) {
          /* ignore cache deletion failures */
        }
        try {
          if (self.navigator && typeof self.navigator.clearAppBadge === "function") {
            await self.navigator.clearAppBadge();
          }
        } catch (err) {
          /* badge API unavailable or rejected */
        }
      })()
    );
  }
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const roomId = (event.notification && event.notification.data && event.notification.data.roomId) || "general";

  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const sameOrigin = windows.find((client) => {
        try {
          return new URL(client.url).origin === self.location.origin;
        } catch (err) {
          return false;
        }
      });
      if (sameOrigin) {
        await sameOrigin.focus();
        sameOrigin.postMessage({ type: "NAVIGATE_ROOM", roomId });
        return;
      }
      await self.clients.openWindow("/rooms/" + encodeURIComponent(roomId));
    })()
  );
});
