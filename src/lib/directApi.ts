/**
 * Preview media talks to the API directly, bypassing the Vite dev proxy.
 *
 * WHY THIS EXISTS (measured 2026-10-24, same box, governor rate 16.52 %):
 *
 *   request            through the dev proxy   direct to 127.0.0.1:7897
 *   master.m3u8        119 ms                  43 ms
 *   variant playlist   1,812 ms                828 ms
 *   first segment      4,792 ms for 75 KB      2,100 ms for 1,949 KB
 *
 * 15 KB/s through the proxy is not a bandwidth limit: the dev server and the
 * API share one CPU clamp, and the proxy is a second process in the critical
 * path of every segment. The frozen app has no proxy at all (one origin), which
 * is why the same click measures 795-942 ms there.
 *
 * WHAT THIS IS NOT:
 *  - not a production change: `import.meta.env.DEV` is false in a build, so this
 *    function is the identity there;
 *  - not active under the test runner: `MODE === 'test'` keeps URL assertions in
 *    the 1,200-odd existing tests exactly as they were. Tests that want the
 *    transform pass an explicit env (see directApi.test.ts);
 *  - not a rewrite of the API base: only paths beginning `/api/` are touched, so
 *    blob:, data:, http(s): and app-asset URLs pass through untouched.
 *
 * WHY ONLY THE MASTER URL NEEDS IT: the playlists our backend serves carry
 * absolute *paths* (`/api/preview/hls/<sid>/resource?...`). hls.js resolves them
 * against the master's own origin, so rewriting the master once moves the whole
 * media path - variants, segments, key requests - off the proxy.
 *
 * Kill switch / A-B arm: `VITE_DIRECT_API_ORIGIN=0` disables the transform
 * entirely, and any other value overrides the origin (e.g. a second API port).
 */

/** The dev API. 7897 is the port `vite.config.ts` proxies to. */
const DEFAULT_DEV_API_ORIGIN = "http://127.0.0.1:7897";

export type DirectApiEnv = {
  DEV?: boolean;
  MODE?: string;
  VITE_DIRECT_API_ORIGIN?: string;
};

function readEnv(): DirectApiEnv {
  // Literal `import.meta.env.*` access on purpose: Vite replaces these at
  // transform time. An `as unknown as {...}` cast hides them from that
  // transform, so `env` came back empty in the browser and the rewrite
  // silently did nothing (measured: directApiEnabled() === false in dev).
  return {
    DEV: import.meta.env?.DEV,
    MODE: import.meta.env?.MODE,
    VITE_DIRECT_API_ORIGIN: import.meta.env?.VITE_DIRECT_API_ORIGIN as string | undefined,
  };
}

/** True when preview media should address the API origin directly. */
export function directApiEnabled(env: DirectApiEnv = readEnv()): boolean {
  if (!env.DEV) return false;
  if (env.MODE === "test") return false;
  const raw = (env.VITE_DIRECT_API_ORIGIN ?? "").trim();
  return raw !== "0";
}

/** The origin direct media goes to, with any trailing slash removed. */
export function directApiOrigin(env: DirectApiEnv = readEnv()): string {
  const raw = (env.VITE_DIRECT_API_ORIGIN ?? "").trim();
  if (!raw || raw === "0") return DEFAULT_DEV_API_ORIGIN;
  return raw.replace(/\/+$/, "");
}

/**
 * Rewrite a backend path (`/api/...`) onto the API origin in dev.
 * Everything else - absolute URLs, blob:, data:, assets - is returned unchanged,
 * and so is every URL in a production build.
 */
export function directApiUrl(
  url: string | null | undefined,
  env: DirectApiEnv = readEnv(),
): string {
  if (!url) return url ?? "";
  if (!directApiEnabled(env)) return url;
  // An absolute or protocol-relative URL already names its origin.
  if (/^[a-z][a-z0-9+.-]*:/i.test(url) || url.startsWith("//")) return url;
  if (!url.startsWith("/api/")) return url;
  return directApiOrigin(env) + url;
}
