import fs from "fs";
import http from "http";
import net from "net";
import path from "path";
import type { ServerResponse } from "http";
import { fileURLToPath } from "url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
/// <reference types="vitest" />
import { createLogger } from "vite";
import type { Plugin, ProxyOptions } from "vite";
import { defineConfig } from "vitest/config";
        // MEASURED 2026-11-16: a 4-hour-old dev server burned **123 % of one core with 0 B/s of
        // io and 0 requests in 60 s**, and a CDP profile of the live pid put 20 % of it in
        // `join`/`normalize` (node:path) plus `_throttle`/`handleEvent`/`_handleRead` — one path
        // normalization PER FILESYSTEM EVENT. A fresh server on the same config measured 8.7 % of
        // a core, so the events are what grows with uptime. These trees are written by the API and
        // the archive all day and NOTHING in them is ever imported by the app:
        "**/backend/logs/**",
        "**/data/**",
        "**/cache/**",
        "**/runs/**",
        "**/.steady-watcher.json",
        "**/*.json.tmp",

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const API_PORT = process.env.PORT || "7897";

/* --- a pooled proxy socket outlived the API it pointed at ------------------
 *
 * MEASURED 2026-11-01 09:3x, dev-all having restarted the API: EVERY lane that
 * proxies /api hung while the API itself answered in 6-14 ms directly
 * (`127.0.0.1:7897/api/health` x2 -> 14 ms, 6 ms; `localhost:5173/api/health`
 * x8 -> 8 000 ms proxyTimeout, `localhost:5173/api/live/status` x2 -> 30 000 ms).
 * `localhost:5173/` still served the page, so the dev server was healthy and
 * ONLY the upstream half was stuck: http-proxy's keep-alive agent kept reusing
 * sockets opened against the API process that dev-all had already replaced, and
 * a request written into a half-closed socket is answered by nobody - the proxy
 * waits out its timeout and the UI paints "API down" for an API that is fine.
 * That state does not heal by itself (8/8 hung), and it is exactly what the gate
 * reports as NO-VERDICT.
 *
 * So the proxy does not pool sockets at all. On loopback a fresh TCP connect
 * costs tenths of a millisecond, while a reused socket can cost a whole timeout,
 * and the long-lived lanes (preview SSE, chat streams) hold their own socket for
 * their lifetime either way. */
const proxyAgent = new http.Agent({ keepAlive: false });

/* --- proxy error reporting: one line at boot, never a stack-trace flood ----
 *
 * MEASURED 2026-10-25 in the owner's `npm run dev` terminal: the API binds a
 * few seconds after Vite (by design — dev-all exposes 5173 first so the loader
 * paints), the browser tab was already open, and its startup polls all raced
 * the unbound port. NINETEEN requests failed in the same second and Vite wrote
 * NINETEEN five-line stack traces — `/api/session/cookies/status` alone four
 * times, `/api/settings/features` three times — burying the API's own boot
 * banner. The screen reads as "everything is broken" for a window that is the
 * expected one.
 *
 * The `configure()` handler below already tried to fix this and could not: it
 * dedupes ITS OWN line, but vite adds its own `proxy.on("error")` AFTER calling
 * `configure` (node_modules/vite/dist/node/chunks/config.js:21997-22012), and
 * that listener logs `${red("http proxy error: <url>")}\n${err.stack}` for every
 * event. A user handler cannot remove a listener it did not add, so the only
 * seam is the logger vite writes through (`config.logger.error`).
 *
 * So: vite's transport-error lines are dropped for the proxy lanes and the
 * `configure()` handler below becomes the single reporter — one line for the
 * whole boot window, then deduped every 5s with the actionable hint. Codes are
 * preserved (`ECONNREFUSED`, `ECONNRESET`, …) and nothing else about the
 * failure is hidden; stacks for a refused connection have never carried
 * information a reader could act on.
 *
 * Set VODRIP_VITE_PROXY_VERBOSE=1 to get vite's raw handler back (stacks
 * included) — for chasing a proxy bug, not for daily use.
 */
const PROXY_BOOT_GRACE_MS = 15_000;
const proxyBootStartedAt = Date.now();
const proxyVerbose = process.env.VODRIP_VITE_PROXY_VERBOSE === "1";
// Shared by EVERY proxy lane: vite runs `configure` once per rule (three here),
// so per-closure state meant three "API ainda iniciando" lines per boot.
let proxyBootLinePrinted = false;
let proxyLastWarnAt = 0;

/** `http proxy error: /api/x` / `ws proxy error:` — ANSI-wrapped by picocolors. */
function isProxyTransportError(msg: unknown): boolean {
  if (typeof msg !== "string") return false;
  const plain = msg.replace(/\u001b\[[0-9;]*m/g, "").trimStart();
  return (
    plain.startsWith("http proxy error") ||
    plain.startsWith("ws proxy error") ||
    plain.startsWith("ws proxy socket error")
  );
}

/** The default logger, with one narrow filter in front of `error`. */
function createProxyQuietLogger() {
  const logger = createLogger();
  const originalError = logger.error.bind(logger);
  // createLogger returns an object literal, so replacing one method keeps
  // clearScreen()/hasWarned/hasErrorLogged behaving exactly as before.
  logger.error = (msg, options) => {
    if (!proxyVerbose && isProxyTransportError(msg)) return;
    originalError(msg, options);
  };
  return logger;
}

/* --- /api boot gate: never answer "Backend not running" for a booting API ---
 *
 * MEASURED 2026-10-25, from the owner's own `npm run dev` output plus the code
 * the browser runs. The chain that produced "sempre vejo que o backend nao ta
 * running":
 *
 *   1. dev-all exposes Vite FIRST on purpose (5163/5173 must answer so the
 *      inline #vodrip-loader paints) and starts FastAPI afterwards.
 *   2. The owner's tab is already open, so the app's first /api calls land in
 *      that window; the proxy gets ECONNREFUSED and vite's own error handler
 *      answers **500 text/plain**.
 *   3. `src/hooks/useApiClient.ts:45-52` maps every 500 to
 *      "Backend not running. Start the app with: npm run dev" — so the UI
 *      states, confidently, that a backend which is still importing is not
 *      running. Any caller that does not re-poll keeps that text on screen.
 *
 *   A 500 for "not listening yet" is the wrong answer, and a boot that takes
 *   2-10s is not a failure. So while the API has not been seen listening yet
 *   (and only inside a bounded boot window), /api requests are HELD until the
 *   port accepts, then handed to the normal proxy untouched: the first paint
 *   simply waits the couple of seconds FastAPI needs instead of failing. This
 *   costs nothing once the port answers — the gate switches off for the life
 *   of the process after the first successful probe.
 *
 *   If the API never comes up, the hold is bounded and the request is answered
 *   with an honest 503 (a JSON body, not text/plain), and the gate closes so
 *   later requests fail fast through the proxy as before.
 *
 * Prove it (both arms), with a vite on :5174 whose PORT points at a dead port:
 *   PORT=7899 node node_modules/vite/bin/vite.js --port 5174 --strictPort
 *   node tmp/verify-boot-gate.mjs 5174 7899 3000    # 6 held calls -> 200, silent
 *   node tmp/verify-boot-gate.mjs 5174 7899 never   # bounded hold -> honest 503
 */
const API_BOOT_WAIT_MS = 30_000; // a cold FastAPI import measured 5-10s; 30s is headroom, not a target
const API_BOOT_WINDOW_MS = 120_000; // the gate only exists around vite's own boot
const API_PROBE_TIMEOUT_MS = 700;

function probeApiListening(): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.connect({ port: Number(API_PORT), host: "127.0.0.1" });
    let settled = false;
    const finish = (listening: boolean) => {
      if (settled) return;
      settled = true;
      socket.removeAllListeners();
      try {
        socket.destroy();
      } catch {
        /* already gone */
      }
      resolve(listening);
    };
    socket.setTimeout(API_PROBE_TIMEOUT_MS);
    socket.once("connect", () => finish(true));
    socket.once("timeout", () => finish(false));
    socket.once("error", () => finish(false));
  });
}

function apiBootGate(): Plugin {
  return {
    name: "vodrip-api-boot-gate",
    // Dev only. `vite build` has no /api, and `vite preview` has no preview
    // proxy configured either — holding requests there would only add a hang.
    apply: (_config, env) => env.command === "serve" && !env.isPreview,
    // Pre-hooks run BEFORE vite installs its internal middlewares, so this
    // sees /api before the proxy does.
    configureServer(server) {
      // waiting → hold a first request until the port accepts (bounded).
      // open    → the API has answered once; the gate is out of the way for
      //           the life of the process (zero cost afterwards).
      // down    → the bounded wait expired: answer 503 fast and keep probing
      //           cheaply, so the app recovers by itself when the API appears
      //           and the terminal never gets a stack trace for it.
      let state: "waiting" | "open" | "down" = "waiting";
      const armedAt = Date.now();
      // ONE shared probe loop: the browser fires ~10-20 /api calls in the same
      // instant at boot, and each must not run its own poll.
      let waiter: Promise<boolean> | null = null;
      let giveUpLogged = false;
      // While down, do not pay a 700ms probe per request: a 20-call burst would
      // otherwise cost 700ms each in the failing state.
      let negativeProbeUntil = 0;
      const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

      const waitForApi = (deadline: number): Promise<boolean> => {
        if (!waiter) {
          waiter = (async () => {
            while (Date.now() < deadline) {
              if (await probeApiListening()) return true;
              await sleep(150);
            }
            return false;
          })();
        }
        return waiter;
      };

      const probeCached = async (): Promise<boolean> => {
        if (Date.now() < negativeProbeUntil) return false;
        const up = await probeApiListening();
        negativeProbeUntil = up ? 0 : Date.now() + 1000;
        return up;
      };

      const answerDown = (res: ServerResponse) => {
        res.statusCode = 503;
        res.setHeader("content-type", "application/json; charset=utf-8");
        res.setHeader("retry-after", "2");
        res.end(
          JSON.stringify({
            detail:
              `API em :${API_PORT} ainda nao esta ouvindo — o processo pode ter falhado ao iniciar. ` +
              `Veja o terminal do npm run dev.`,
          }),
        );
      };

      server.middlewares.use((req, res, next) => {
        const url = req.url ?? "";
        if (state === "open" || !url.startsWith("/api")) return next();
        if (Date.now() - armedAt > API_BOOT_WINDOW_MS) {
          // Two minutes in, a missing API is not a boot race any more: hand the
          // path back to the proxy so a genuine failure is reported normally.
          state = "open";
          return next();
        }
        void (async () => {
          if (state === "down") {
            if (await probeCached()) {
              state = "open";
              return next();
            }
            return answerDown(res);
          }
          // A tab that navigates away while we hold must not leak the wait.
          let aborted = false;
          const onClose = () => {
            aborted = true;
          };
          res.once("close", onClose);
          const up = await waitForApi(Date.now() + API_BOOT_WAIT_MS);
          res.off("close", onClose);
          if (aborted) return;
          if (up) {
            state = "open";
            return next();
          }
          state = "down";
          waiter = null;
          negativeProbeUntil = Date.now() + 1000;
          if (!giveUpLogged) {
            giveUpLogged = true;
            console.error(
              `[api proxy] API em :${API_PORT} nao ficou pronto em ${API_BOOT_WAIT_MS / 1000}s — ` +
                `respondendo 503 ate ela subir (veja o terminal do backend). Sem stack trace: ` +
                `o codigo de rede ja diz tudo.`,
            );
          }
          answerDown(res);
        })();
      });
    },
  };
}

/* --- a SECOND dev server from this root is a stutter, not a measurement ----
 *
 * MEASURED 2026-11-08 by the owner's stutter actuator, while he reported a
 * stutter: a lane started a duplicate stack (`PORT=8001 py -3 run.py` plus
 * `npx vite --port 5174`) beside the real one, and `bash.exe` running that
 * `npx vite --port 5174` was the top CPU producer on the box
 * (scheduler=393 ms late, interrupt=20.6% of its cpu time, 6.7 creations/s).
 * The duplicate bought nothing: the app is served on 5173, the API on 7897 and
 * the built copy on 7897 as well, so a second vite only added file-watcher
 * churn and a second transform cache on the same tree.
 *
 * So a dev server from THIS root refuses to boot while another one from THIS
 * root is listening. `VODRIP_ALLOW_SECOND_STACK=1` is the deliberate escape
 * hatch (a real isolation experiment), not a thing to pass by habit. */
const STACK_MARKER = path.join(__dirname, "node_modules", ".vite-dev-stack.json");

/* A vite that started BEFORE this guard existed wrote no marker, and on the day
 * the guard landed that was the running instance itself (pid 39096 on 5173). So
 * the marker is not the only witness: `/@vite/client` answers only on a vite dev
 * server, and a 200 there from a different port than mine is the same fact. */
/* `localhost`, and only `localhost`: vite binds `host: "localhost"`, which on
 * this box resolves to ::1 and NOT to 127.0.0.1 — measured 2026-11-08, the
 * probe on 127.0.0.1 answered ECONNREFUSED for a server that WAS listening. */
function viteAnswered(port: number, timeoutMs = 800): Promise<boolean> {
  return new Promise((resolve) => {
    const req = http.get(
      { host: "localhost", port, path: "/@vite/client", timeout: timeoutMs },
      (res) => {
        res.resume();
        resolve(res.statusCode === 200);
      },
    );
    req.on("timeout", () => req.destroy());
    req.on("error", () => resolve(false));
  });
}

/* The port a `--port 5184` on the command line asks for. The `config` hook runs
 * before vite merges the CLI flag into the config, so argv is the only witness
 * there — `configureServer` gets the merged answer from the server itself. */
function cliPort(): number {
  const i = process.argv.findIndex((a) => a === "--port" || a.startsWith("--port="));
  if (i >= 0) {
    const raw = process.argv[i].includes("=") ? process.argv[i].split("=")[1] : process.argv[i + 1];
    const n = Number(raw);
    if (Number.isFinite(n) && n > 0) return n;
  }
  const envPort = Number(process.env.VODRIP_PORT);
  return Number.isFinite(envPort) && envPort > 0 ? envPort : 5173;
}

function singleStackGuard(): Plugin {
  return {
    name: "vodrip-single-stack",
    apply: "serve",
    async config() {
      const port = cliPort();
      if (process.env.VODRIP_ALLOW_SECOND_STACK === "1") return;
      if (port !== 5173 && (await viteAnswered(5173))) {
        throw new Error(
          `[dev] ja existe um vite DESTE repo em :5173 (respondeu /@vite/client). ` +
            `Um segundo vite nesta arvore e' o stutter medido em 2026-11-08: use :5173, ` +
            `ou defina VODRIP_ALLOW_SECOND_STACK=1 se a isolacao for o ponto.`,
        );
      }
      return undefined;
    },
    configureServer(server) {
      const port = server.config.server.port ?? 5173;
      const allowSecond = process.env.VODRIP_ALLOW_SECOND_STACK === "1";
      let other: { root?: string; port?: number; pid?: number } | null = null;
      try {
        other = JSON.parse(fs.readFileSync(STACK_MARKER, "utf8"));
      } catch {
        other = null;
      }
      /* The escape hatch skips the REFUSAL, never the claim: an allow-mode
       * server still occupies a port, and a marker it never wrote is what made
       * the first version of this guard pass a second server on port 5183. */
      if (!allowSecond && other && other.root === __dirname && other.port !== port && other.pid) {
        let alive = false;
        try {
          process.kill(other.pid, 0);
          alive = true;
        } catch {
          alive = false;
        }
        if (alive) {
          throw new Error(
            `[dev] ja existe um dev server DESTE repo em :${other.port} (pid ${other.pid}). ` +
              `Um segundo vite nesta arvore e' o stutter medido em 2026-11-08, nao uma medicao: ` +
              `use :${other.port}, ou apague ${path.relative(__dirname, STACK_MARKER)} se aquele ` +
              `processo estiver morto, ou defina VODRIP_ALLOW_SECOND_STACK=1 se a isolacao for o ponto.`,
          );
        }
      }
      fs.mkdirSync(path.dirname(STACK_MARKER), { recursive: true });
      fs.writeFileSync(
        STACK_MARKER,
        JSON.stringify({ root: __dirname, port, pid: process.pid, at: new Date().toISOString() }),
      );
      const clear = () => {
        try {
          const cur = JSON.parse(fs.readFileSync(STACK_MARKER, "utf8"));
          if (cur.pid === process.pid) fs.unlinkSync(STACK_MARKER);
        } catch {
          /* marker already gone */
        }
      };
      process.once("exit", clear);
      process.once("SIGINT", clear);
      process.once("SIGTERM", clear);
    },
  };
}

// https://vite.dev/config/
export default defineConfig({
  customLogger: createProxyQuietLogger(),
  // NO viteSingleFile(). Every boot paid for it: the whole app was inlined into
  // index.html (measured 2026-11-01: 1 597 kB of HTML, ~1.6 MB of inline script
  // to parse and compile on the critical path), and the browser could not cache
  // the JS separately — a revalidation of a 1.6 MB document is what a warm open
  // paid. The API already serves this directory (`/assets` is mounted, and
  // `npm run build-copy` copies both), so the app ships as an HTML shell plus
  // hashed, immutable assets that a reload takes from cache.
  plugins: [apiBootGate(), singleStackGuard(), react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./src/test-setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    // The 5s vitest default is a deadline, not an assertion. On this box a
    // 67-file run in parallel makes correct tests cross it (a 600-row render, a
    // sweep that walks two full passes), and the failure then names a different
    // file on every run: measured across three full runs, the failing set was
    // {ArchiveSearchPopupAgeParked, PreviewChatPanel, PreviewChatPanelParked},
    // then {PreviewChatPanel x2, PreviewChatPanelParked}, then
    // {LivePlayerPopup, SettingsTab} - every one of them "Test timed out in
    // 5000ms" or a waitFor that ran out of its 1s budget. 20s keeps a genuinely
    // hung test a failure while removing the load-sensitivity.
    testTimeout: 20_000,
    hookTimeout: 20_000,
    // This box has 20 logical processors and is SHARED: the owner plays League
    // of Legends while the dev server runs. vitest's default is one worker per
    // core, so a full run oversubscribes a machine already at the governor's
    // limit - measured: three back-to-back full runs took 161-193s with
    // environment time ballooning to 1493s (vs 403s in the gate run), and the
    // pool gave up on its own worker ("[vitest-pool]: Timeout terminating forks
    // worker"). Four workers keep every test running while removing the
    // self-inflicted starvation that turned correct lookups into failures.
    maxWorkers: 4,
  },
  server: {
    host: "localhost",
    port: 5173,
    strictPort: true,
    // The watcher used to crawl the WHOLE project root, because nothing was
    // ignored: `tmp/` (5,211 files / 3.0 GB — including the two dev-all logs
    // that are appended to on every single request), `dist/` (6,883 files),
    // `build/` (4,294), `release/` (2.0 GB) and the archive DB copies. Every
    // line dev-all wrote became a chokidar event delivered to Vite's main
    // thread, so the server competed with its own log file.
    //
    // Measured 2026-10-22: Vite answered GET / in 471 ms right after boot, then
    // stopped answering at all while the API was busy (TCP accept in 7 ms, not
    // one response byte in 60 s, working set trimmed to 3 MB) — the owner's
    // "localhost demora pra caralho". Nothing under these paths is ever
    // imported by the app, so ignoring them removes the event storm without
    // changing what gets served.
    watch: {
      ignored: [
        "**/.git/**",
        "**/node_modules/**",
        "**/dist/**",
        "**/build/**",
        "**/release/**",
        "**/tmp/**",
        "**/screenshots/**",
        "**/.vite/**",
        "**/*.log",
        "**/*.db",
        "**/*.db-wal",
        "**/*.db-shm",
      ],
    },
    // No server.warmup here: Vite warms clientFiles SEQUENTIALLY (measured
    // ~10s/file under AV scan → 10-15min for this graph), blocking first
    // requests the whole time. dev-all.mjs prewarms source files with
    // parallel first-touch reads instead — transforms then cost 1-24ms.
    proxy: (() => {
      const base: ProxyOptions = {
        target: `http://127.0.0.1:${API_PORT}`,
        changeOrigin: true,
        agent: proxyAgent,
        configure(proxy) {
          // The API binds in ~2s warm (~5-10s on a cold page cache / first
          // boot of the day); the UI polls /api immediately on load, so a
          // transient ECONNREFUSED during that window is expected — not
          // "not running". ONE line for the whole boot window (state is
          // module-scoped, so the three lanes share it), then deduped
          // reporting (5s — the UI polls every few seconds). This is the ONLY
          // reporter for proxy transport errors: vite's own stack-trace
          // handler is filtered out in createProxyQuietLogger above.
          proxy.on("error", (err, req) => {
            const code = "code" in err ? (err as NodeJS.ErrnoException).code : "";
            const now = Date.now();
            if (now - proxyBootStartedAt < PROXY_BOOT_GRACE_MS) {
              if (proxyBootLinePrinted) return;
              proxyBootLinePrinted = true;
              console.error(
                `[api proxy] ${code || err.message} — API ainda iniciando em :${API_PORT}, ` +
                  `as primeiras chamadas /api vao repetir (silencio por ${PROXY_BOOT_GRACE_MS / 1000}s)`,
              );
              return;
            }
            if (now - proxyLastWarnAt < 5_000) return;
            proxyLastWarnAt = now;
            console.error(`[api proxy] ${code || err.message} — ${req?.url ?? "?"}`);
            console.error(
              `  → FastAPI on :${API_PORT} is not running. Start both with: npm run dev`,
            );
          });
        },
      };
      return {
        // Fail-fast lane — the endpoints first paint and idle pollers await.
        // A wedged backend (accepts but never answers — 2026-09-13 incident:
        // ~70 CLOSE_WAIT pile-up on :7897) left these proxied fetches pending
        // FOREVER, and the UI never painted. proxyTimeout bounds it: http-proxy
        // destroys the silent upstream req, vite's proxy "error" handler then
        // sends 500 (vite never writes headers before the response event).
        // 8s is ~160x the measured direct latency (~50ms) and far above any
        // legitimate settings/info poll. Matched BEFORE "/api" (insertion
        // order) so it wins for these URLs.
        "^/api/(?:settings(?:/(?:features|recommended|youtube-auth))?|features|info|health|presence|app/version|errors/latest)([?].*)?$": {
          ...base,
          proxyTimeout: 8_000,
        },
        // Preview/player control lane — the requests that OPEN a preview.
        //
        // Measured 2026-10-15: POST /api/preview/session answers in
        // 0.12-0.44s (6/6 direct, max 0.44s). The same POST through this
        // proxy was hanging until the 45s harness limit, reporting
        // session=null, because it fell into the no-timeout "/api" lane
        // below — the 2026-09-13 failure mode: an upstream that accepts but
        // never answers leaves these pending FOREVER and the UI never
        // paints.
        //
        // 2026-10-19: the 8s cap was measured to be INSIDE the normal cold
        // path, not above it. A cold YouTube resolve (no warm snapshot yet —
        // the state right after a restart, or for any video the warm batch
        // has not touched) took 9.75s on the server, which logged
        // session_created and answered 200 AFTER this proxy had already
        // destroyed the socket: the page saw 500 + `socket hang up` and a
        // console error for a preview the backend had successfully built.
        // Measured cold/warm the same day, direct against :7897:
        //   cold YouTube 5.26s · warm 12ms · warm (other vid) 0.21s
        //   Twitch 0.85s · Kick 1.59s
        // So cold resolves legitimately take seconds while the app's own
        // create budget is 45s (routers/preview.py `_PREVIEW_CREATE_HARD_TIMEOUT_SEC`).
        // 30s stays bounded (a wedged upstream still costs a 500, not a dead
        // tab) and sits above every measured cold resolve, so slowness is no
        // longer converted into an error. It must stay below the backend's
        // 45s budget so the client never outlives the server's own timeout.
        // Matched BEFORE "/api" (insertion order) so it wins for these URLs.
        "^/api/preview/(?:session|invalidate|warm(?:/batch)?|seek|quality)([?].*)?$": {
          ...base,
          proxyTimeout: 30_000,
        },
        // Everything else (SSE streams with 15s backend keepalives, HLS/MP4
        // proxies, yt-dlp extraction, folder pickers, scans) keeps the old
        // no-timeout behavior — a fixed cap would sever legitimate long calls.
        "/api": base,
      };
    })(),
  },
});
