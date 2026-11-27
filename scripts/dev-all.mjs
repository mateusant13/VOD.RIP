#!/usr/bin/env node
/** Start FastAPI (7897) + Vite dev server (5173) together. */
// Every child process in this supervisor is launched through the one hidden
// launcher (scripts/lib/hidden-exec.mjs): Node's windowsHide default is FALSE,
// and a console program started that way gets a console — i.e. a window on the
// owner's desktop. Keeping the flag at the call sites let it drift (the two
// execSync probes in this repo had no flag at all).
import { hiddenSpawn as spawn, hiddenSpawnSync as spawnSync } from "./lib/hidden-exec.mjs";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import { pathToFileURL, fileURLToPath } from "node:url";
import path from "node:path";
import {
  countActiveDownloads,
  transcribeBusy,
  deferralBudget,
  MAX_DEFER_MS,
} from "./lib/download_activity.mjs";
import {
  createBoundedLogWriter,
  mirrorConsoleToLog,
  tailLogFile,
  terminateActiveChildren,
  trackActiveChild,
} from "./devall_resources.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const pyDir = path.join(root, "backend");
const apiPort = Number(process.env.PORT || "7897");
const vitePort = Number(process.env.VITE_PORT || "5173");
const builtUi = path.join(pyDir, "static", "index.html");
const serveBuiltUi = fs.existsSync(builtUi);
/** Windows: prefer py -3.11 so a stale 3.10 on PATH does not run the API. */
const pyCmd = process.env.VODRIP_PYTHON || (process.platform === "win32" ? "py" : "python");
const pyArgsPrefix = process.env.VODRIP_PYTHON ? [] : process.platform === "win32" ? ["-3.11"] : [];

const fastPreview =
  process.argv.includes("--fast-preview") ||
  process.argv.includes("2") ||
  process.env.VODRIP_PREVIEW_FAST_ONLY === "1";
const previewFastEnv = fastPreview ? { VODRIP_PREVIEW_FAST_ONLY: "1" } : {};

// Owner-authorised JS challenge solver (AGENTS.md, 2026-10-05), and the reason
// it is a DEV DEFAULT rather than a documented switch nobody sets.
//
// MEASURED 2026-10-20 on this box, not taken from the doc: yt-dlp logged
//
//   [jsc] Remote components challenge solver script (bun, deno, node) and NPM
//   package ... were skipped. These may be required to solve JS challenges.
//   Edvjekz4lgs: n challenge solving failed: Some formats may be missing.
//
// and the same minute the format ladder came back degenerate and every YouTube
// preview answered 503 ("YouTube preview is temporarily restricted") after
// 28 s. node 22 and deno are both installed here, so the only missing half is
// the ejs script the grant fetches. yt-dlp verifies it against a sha3-512 hash
// vendored inside the installed package before executing it.
//
// Still one variable to turn off: VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER=0
// (or unset it in the environment) restores the previous behaviour exactly -
// the guard overwrites remote_components with [] and purges the cached script.
if (!("VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER" in process.env)) {
  process.env.VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER = "1";
}

const activeChildren = new Set();
let apiProcess = null; // current API child — health monitor + graceful exit target
let apiSpec = null; // last API launch spec — hot-reload respawn source
let reloading = false; // hot reload in flight: exit handler delegates to reloadApi
let healthMonitorStop = null; // anti-hang watchdog cleanup (paused during reload)
// The WEB child has its own watchdog because the API watchdog cannot see it:
// measured 2026-10-26, a Vite that held :5173 and refused every connection sat
// dead for >30 min while "[dev] :7897 missed a probe" was the only log line.
let webProcess = null; // current Vite child — watchdog restart target
let webSpec = null; // last web launch spec — watchdog respawn source
let webMonitorStop = null; // web watchdog cleanup
let webRestartAttempts = 0; // restart budget, reset after sustained health
let webHealthySince = 0; // first ok probe after a restart (same budget reset as the API)
let webRespawning = false; // watchdog owns the respawn: the exit handler must not shut down
let webMaxRestarts = 3; // budget, set by startWebWatchdog
let webLastRestartAt = 0; // last restart or crash, for the slow-retry floor
let webBudgetNoticeAt = 0; // the degradation notice is worth one line, not one per probe

/* THE BUDGET IS NOT A DEATH SENTENCE. Measured 2026-11-01 12:1x: Vite hit the
 * 3-restart budget (`crashed (code 15)`), the supervisor stopped restarting it,
 * and :5173 then refused every connection on BOTH families for the rest of the
 * episode - so the gate could not reach the app and every run was NO-VERDICT,
 * and the owner had no UI at all until a manual `npm run dev -- --kill`.
 * A spent budget must degrade the cadence, not amputate the app: past the
 * budget a restart is allowed once per SLOW_RETRY window (5 min by default).
 * Kept pure so the decision is testable without a supervisor. */
export function webRestartVerdict({ attempts, max, lastRestartAt, now, slowRetryMs }) {
  if (attempts < max) return { allow: true, slow: false, attempts };
  if (now - lastRestartAt < slowRetryMs) return { allow: false, slow: true, attempts };
  // A fresh budget per window keeps the cap at `max` restarts per SLOW_RETRY.
  return { allow: true, slow: true, attempts: 0 };
}
const WEB_SLOW_RETRY_MS = Number(process.env.VODRIP_DEVALL_WEB_SLOW_RETRY_MS || "300000");

/** One budget check for every path that wants to restart Vite (watchdog, code-0
 * exit, crash). Without it the code-0 path added for W-16 could loop forever. */
function webRestartBudgetSpent() {
  const verdict = webRestartVerdict({
    attempts: webRestartAttempts,
    max: webMaxRestarts,
    lastRestartAt: webLastRestartAt,
    now: Date.now(),
    slowRetryMs: WEB_SLOW_RETRY_MS,
  });
  if (!verdict.slow) return false;
  if (!verdict.allow) {
    const waitS = Math.max(0, Math.round((WEB_SLOW_RETRY_MS - (Date.now() - webLastRestartAt)) / 1000));
    if (Date.now() - webBudgetNoticeAt > 60000) {
      webBudgetNoticeAt = Date.now();
      console.error(
        `[dev] web restart budget (${webMaxRestarts}) is spent — next restart in ~${waitS}s ` +
          `(slow retry, ${Math.round(WEB_SLOW_RETRY_MS / 1000)}s window)`,
      );
    }
    return true;
  }
  webRestartAttempts = verdict.attempts;
  console.error(
    `[dev] web restart budget was spent — slow retry now (${webMaxRestarts} more per ` +
      `${Math.round(WEB_SLOW_RETRY_MS / 1000)}s window)`,
  );
  return false;
}
let watcherTimer = null; // backend poll interval
let pendingAfterReload = null; // change detected mid-reload — re-applied when the reload settles
let pendingChange = null; // edit a DEFERRED reload still owes (e.g. while a download runs)
let deferStartedMs = null; // when the CURRENT deferral chain began (see MAX_DEFER_MS)
let scheduleReload = null; // armed by startBackendWatcher; used by the deferral path
let reloadMinGapMs = 8000; // set from VODRIP_DEVALL_RELOAD_MIN_GAP_MS by the watcher

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isPortListeningOn(host, port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ port, host });
    const done = (listening) => {
      socket.removeAllListeners();
      try { socket.destroy(); } catch { /* ignore */ }
      resolve(listening);
    };
    socket.setTimeout(600);
    socket.once("connect", () => done(true));
    socket.once("timeout", () => done(false));
    socket.once("error", () => done(false));
  });
}

async function isPortListening(port) {
  // Vite may bind [::1] only on Windows while API checks used 127.0.0.1
  for (const host of ["127.0.0.1", "::1"]) {
    if (await isPortListeningOn(host, port)) return true;
  }
  return false;
}

/** First host in `hosts` that is actually LISTENING on `port` (null if none). */
async function firstListeningHost(hosts, port) {
  for (const host of hosts) {
    if (await isPortListeningOn(host, port)) return host;
  }
  return null;
}

async function waitPortFree(port, timeoutMs = 12000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!(await isPortListening(port))) return true;
    await sleep(200);
  }
  return false;
}

function getWinPortPids(port) {
  // fail-fast-ok: timeout= 8000 is in the options object below; the rule reads the call line only
  const result = spawnSync(
    "powershell",
    [
      "-NoProfile",
      "-Command",
      `(Get-NetTCPConnection -LocalPort ${port} -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique) -join ' '`,
    ],
    { encoding: "utf8", windowsHide: true, timeout: 8000 },
  );
  const out = (result.stdout || "").trim();
  return [...new Set(out.split(/\s+/).filter((x) => /^\d+$/.test(x)).map(Number))];
}

function killWinPid(pid) {
  if (!pid || pid === process.pid) return;
  for (const [cmd, args] of [
    // Kill the whole tree first; killing the parent first loses the handle
    // needed to terminate orphaned Vite/API children.
    ["taskkill", ["/F", "/T", "/PID", String(pid)]],
    ["taskkill", ["/F", "/PID", String(pid)]],
    ["powershell", ["-NoProfile", "-Command", `Stop-Process -Id ${pid} -Force -ErrorAction SilentlyContinue`]],
  ]) {
    spawnSync(cmd, args, { stdio: "ignore", windowsHide: true, timeout: 5000 });
  }
}

function releasePort(port) {
  // Force-kill only. We deliberately do NOT call `release_api_port` here —
  // that helper POSTs `/api/exit` which can race-kill a freshly-spawned VOD.RIP
  // API if a sibling dev-all session is starting. taskkill on the PIDs we
  // observed is sufficient for the dev workflow.
  if (process.platform === "win32") {
    for (const pid of getWinPortPids(port)) {
      killWinPid(pid);
    }
  }
}

/* A ZOMBIE LISTENER IS NOT A BUSY PORT.
 *
 * `isPortListening` connects, and the kernel completes a TCP handshake from the
 * LISTEN backlog of a process that is already gone - so a zombie that nobody
 * reaps reads as "busy" for as long as any handle keeps it alive. Measured
 * 2026-11-01: `npm run dev -- --kill` aborted with
 *   [dev] Vite :5173 still busy after kill attempts: [51708] - aborting
 * while a plain bind of :5173 on 127.0.0.1 and ::1 BOTH SUCCEEDED in the same
 * second, and `taskkill /PID 51708` reported "no running instance of the task".
 * The stack then never started, which is indistinguishable from a broken dev
 * script and cost several restarts.
 *
 * The question is not "does a connect succeed" but "can I listen here", so that
 * is the question asked: bind both loopback families, close, report. Vite binds
 * localhost (::1 + 127.0.0.1) and the API binds 127.0.0.1, so a port is free
 * only when NEITHER family is held - anything else and the real bind will say so. */
export function canBindPort(port, host) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.once("error", () => resolve(false));
    server.listen({ port, host, exclusive: true }, () => {
      server.close(() => resolve(true));
    });
  });
}

export async function portIsBindable(port) {
  const [v4, v6] = await Promise.all([canBindPort(port, "127.0.0.1"), canBindPort(port, "::1")]);
  return v4 && v6;
}

async function ensurePortFree(port, label) {
  for (let attempt = 1; attempt <= 8; attempt++) {
    if (!(await isPortListening(port))) {
      if (attempt > 1) console.log(`[dev] ${label} :${port} is free`);
      return;
    }
    if (attempt === 1) {
      console.log(`[dev] ${label} :${port} busy — killing listener(s)...`);
    }
    releasePort(port);
    if (await waitPortFree(port, 4000)) {
      console.log(`[dev] ${label} :${port} is free`);
      return;
    }
  }
  if (await portIsBindable(port)) {
    // Accepts connections, owns no listener: a zombie. Take the port.
    console.error(
      `[dev] ${label} :${port} still ACCEPTS but cannot be bound by anyone, so it is a ` +
        `zombie, not a live server — taking the port`,
    );
    return;
  }
  const pids = process.platform === "win32" ? getWinPortPids(port) : [];
  console.error(
    `[dev] ${label} :${port} still busy after kill attempts${pids.length ? `: [${pids.join(", ")}]` : ""} — aborting`,
  );
  process.exit(1);
}

/* THE BUSY-vs-DEAD CONDITION: does the listening socket ACCEPT a TCP
 * connection?
 *
 * Measured 2026-10-26 (tmp/vodrip-devall-supervisor.log): 35 restarts/hour,
 * ~79 s apart, every one of them "API silent on :7897 for 60s" - a 2.5 s /
 * 2 s HTTP probe that timed out. The API process was alive in all of them
 * (the archive chat watchdog held 5-7 live captures and re-ran yt-dlp
 * extractions a minute; the same pid kept logging after the restart that
 * "fixed" it). An HTTP timeout is NOT evidence of death: it is what a busy
 * event loop looks like from outside.
 *
 * The one condition this monitor uses: the kernel ACCEPTS the TCP connection
 * (SYN -> SYN/ACK) within the probe timeout.
 *
 *   ok    - accepted AND answered 200 on /api/health
 *   busy  - accepted, no usable HTTP answer (timeout, EOF, non-200). ALIVE:
 *           something still owns the listener and the process was not
 *           replaced. Never a strike, never a restart.
 *   dead  - the connect itself failed (ECONNREFUSED / unreachable). Nothing
 *           is listening. This is the only state that justifies a restart.
 *
 * A refused connect is not "slow", and an accepted one is not "gone"; that is
 * the whole distinction, and it is made by the OS, not by a timeout budget.
 *
 * `wedged` is a separate escalation, not part of this test: a process that
 * accepts for API_BUSY_CEILING_MS of continuous probes and never answers 200
 * is treated as hung (the anti-hang purpose survives) - see the monitor.
 */
export function probeApi(port, timeoutMs = 2500) {
  return new Promise((resolve) => {
    // Probe the DEDICATED liveness endpoint, never app work. /api/settings is
    // app work: on 2026-10-11 a 9-way parallel multi-platform preview burst
    // starved it past this 2.5s timeout for three consecutive 15s probes and
    // this watchdog force-killed a LIVE API mid-request - six in-flight POST
    // /api/preview/session sockets died with ECONNRESET and the app came back
    // at 22:47:26. /api/health is answered by the 4-worker LIVENESS_EXECUTOR
    // and exists for exactly this reason (deps.py: a burst of app work must
    // "never queue the health probe behind app work and fake a dead app -
    // the old watchdog-restart failure class").
    let accepted = false;
    let settled = false;
    const finish = (state) => {
      if (settled) return;
      settled = true;
      resolve({ state, accepted });
    };
    const req = http.get(
      // agent:false - one socket per probe. With the default keep-alive agent
      // a probe can be handed a socket to a server that has since gone away,
      // which reads as "accepted" for a process that no longer exists.
      { host: "127.0.0.1", port, path: "/api/health", agent: false },
      (res) => {
        res.resume();
        res.on("end", () => finish(res.statusCode === 200 ? "ok" : "busy"));
        // A reset mid-body after a successful accept is still a live listener.
        res.on("error", () => finish("busy"));
      },
    );
    req.on("socket", (socket) => {
      if (!socket.connecting) {
        accepted = true;
        return;
      }
      socket.once("connect", () => {
        accepted = true;
      });
    });
    req.on("error", () => finish(accepted ? "busy" : "dead"));
    req.setTimeout(timeoutMs, () => {
      req.destroy();
      finish(accepted ? "busy" : "dead");
    });
  });
}

/** Same three-state classifier, for the WEB child (Vite).
 *
 * Measured 2026-10-26 06:53-07:05: pid 58208 held :5173 in `Listen` with 12
 * sockets in CloseWait, 240 s of CPU, and REFUSED every connection ("a máquina
 * de destino recusou ativamente") while two gate runs died on `page.goto`
 * timeout 60 000 ms. Nothing restarted it, because `viteHealthy()` was called
 * only from `waitForDevAllHealthy()` (startup/attach): the API was watched, the
 * web child was not. A live-but-refusing Vite is therefore invisible, and every
 * browser instrument returns NO-VERDICT instead of a product verdict.
 *
 * Vite is stateless, so unlike the API a `busy` (accepted, no answer) web child
 * may be replaced - there is no in-flight work to destroy. `ok` still requires
 * a real HTTP answer, so a listener that accepts and never speaks cannot fake
 * health. */
export async function probeVite(port, timeoutMs = 2500) {
  // BOTH loopback families, because this box's Vite listens on ::1 ONLY.
  //
  // Measured 2026-10-26 17:08 on a freshly started dev stack:
  //   Get-NetTCPConnection -State Listen -LocalPort 5173 -> LocalAddress ::1
  //   TcpClient 127.0.0.1:5173 -> refused ("a máquina de destino recusou")
  //   TcpClient [::1]:5173     -> CONNECTED          (cpu 2s, 16 threads: fine)
  // A single-family probe therefore reports a perfectly healthy dev server as
  // DEAD, and a watchdog built on that restarts it forever. The first version of
  // this function did exactly that and killed a working Vite 90 s after boot.
  //
  // Best answer wins: ok if either family answers 200, busy if either accepted
  // without answering, dead only when BOTH refused.
  const hosts = ["127.0.0.1", "::1"];
  const answers = await Promise.all(hosts.map((h) => probeViteOn(h, port, timeoutMs)));
  const ok = answers.find((a) => a.state === "ok");
  if (ok) return { state: "ok", accepted: true, host: ok.host };
  const busy = answers.find((a) => a.state === "busy");
  if (busy) return { state: "busy", accepted: true, host: busy.host };
  return { state: "dead", accepted: false, host: null };
}

async function probeViteOn(host, port, timeoutMs) {
  return new Promise((resolve) => {
    let accepted = false;
    let settled = false;
    const finish = (state) => {
      if (settled) return;
      settled = true;
      resolve({ state, accepted, host });
    };
    const req = http.get(
      // agent:false - one socket per probe, same reason as probeApi: a
      // keep-alive socket to a server that has since gone away reads as
      // "accepted" for a process that no longer exists.
      { host, port, path: "/", agent: false },
      (res) => {
        res.resume();
        res.on("end", () => finish(res.statusCode === 200 ? "ok" : "busy"));
        res.on("error", () => finish("busy"));
      },
    );
    req.on("socket", (socket) => {
      if (!socket.connecting) {
        accepted = true;
        return;
      }
      socket.once("connect", () => {
        accepted = true;
      });
    });
    req.on("error", () => finish(accepted ? "busy" : "dead"));
    req.setTimeout(timeoutMs, () => {
      req.destroy();
      finish(accepted ? "busy" : "dead");
    });
  });
}

/** Boolean liveness for call sites that only need "is it serving". */
async function apiHealthy(port, timeoutMs = 2500) {
  return (await probeApi(port, timeoutMs)).state === "ok";
}

/** True when something still owns the listening socket (ok OR busy). */
async function apiListening(port, timeoutMs = 2500) {
  return (await probeApi(port, timeoutMs)).state !== "dead";
}

/** Poll /api/health until the app reports it is not serving a person.
 *
 * A backend file save is the editor's business, never the owner's: POSTing
 * /api/exit while a preview click is in flight kills that click (measured
 * 2026-10-20 - the cold create needed seconds and every save restarted the
 * API under it). The app reports `busy` from services/user_activity; wait for
 * it to clear, bounded, then reload anyway. */
function waitForApiIdle(maxWaitMs = 8000) {
  const deadline = Date.now() + maxWaitMs;
  return new Promise((resolve) => {
    const tick = () => {
      const req = http.get(`http://127.0.0.1:${apiPort}/api/health`, (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => {
          let busy = false;
          try {
            busy = JSON.parse(data).busy === true;
          } catch {
            /* unparseable health: treat as idle and let the reload proceed */
          }
          if (!busy || Date.now() >= deadline) return resolve(!busy);
          setTimeout(tick, 250);
        });
      });
      req.on("error", () => resolve(false));
      req.setTimeout(2000, () => {
        req.destroy();
        resolve(false);
      });
    };
    tick();
  });
}

/** How many downloads are in flight right now?
 *
 * A DEV RELOAD MUST NOT RUN UNDER ONE. Measured 2026-11-09 (DM
 * dm-f0946df38bc56d2e511f from lane w1A:p1, pulling 4 h of Twitch audio through
 * this API): four reloads in 45 s, each logging
 * `Shutdown: cancelling downloads and killing ffmpeg children`, cancelled a
 * running job at 3 % and threw away its partial file, and requests in flight
 * when the process died came back to the client as 0-byte bodies that the other
 * side could not distinguish from a dropped submission. `waitForApiIdle` only
 * knows about a person's click.
 *
 * Resolves the count of non-terminal rows, or -1 when the list cannot be read
 * (a dead API must never block a reload, and its downloads died with it). */
function activeDownloadCount(timeoutMs = 2000) {
  return new Promise((resolve) => {
    const req = http.get(
      `http://127.0.0.1:${apiPort}/api/downloads`,
      { timeout: timeoutMs },
      (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => {
          try {
            resolve(countActiveDownloads(JSON.parse(data)));
          } catch {
            resolve(-1);
          }
        });
      },
    );
    req.on("error", () => resolve(-1));
    req.on("timeout", () => {
      req.destroy();
      resolve(-1);
    });
  });
}

/** POST /api/exit - the app's own graceful shutdown (flush watchdog sinks,
 * cancel downloads cleanly). Resolves true when the app confirmed. */
function gracefulApiExit(timeoutMs = 5000) {
  return new Promise((resolve) => {
    const body = "";
    const req = http.request(
      {
        host: "127.0.0.1",
        port: apiPort,
        path: "/api/exit",
        method: "POST",
        timeout: timeoutMs,
      },
      (res) => {
        res.resume();
        res.on("end", () => resolve(res.statusCode === 200));
      },
    );
    req.on("error", () => resolve(false));
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
    req.end(body);
  });
}

/** Print the app's aggregate health (queue, detached workers) to the dev
 * terminal — boot and shutdown visibility into what keeps running. */
async function reportHealth(label) {
  try {
    const body = await new Promise((resolve, reject) => {
      const req = http.get(`http://127.0.0.1:${apiPort}/api/health`, (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => resolve(data));
      });
      req.on("error", reject);
      req.setTimeout(3000, () => {
        req.destroy();
        reject(new Error("timeout"));
      });
    });
    const h = JSON.parse(body);
    console.log(
      `[dev] ${label}: queue_pending=${h.queue_pending} worker_alive=${h.worker_alive} ` +
        `background_alive=${h.background_alive} app_activity_age=${h.app_activity_age_s}s`,
    );
  } catch {
    /* health endpoint is optional — boot/exit must not fail on it */
  }
}

/** Anti-hang watchdog: poll the API; N consecutive missed probes while the
 * process is alive = hung (deadlocked sqlite, stuck thread) → onUnhealthy.
 * Exported so scripts/_health_monitor_test.mjs can exercise the real code
 * against a fake server. */
export function startHealthMonitor({
  port = apiPort,
  healthIntervalMs = 15000,
  maxStrikes = 3,
  healthTimeoutMs = 2500,
  graceMs = 0,
  busyCeilingMs = API_BUSY_CEILING_MS,
  // The classifier is injectable so the WEB child can be watched by the same
  // proven loop instead of a second, drifting copy of it.
  probe = probeApi,
  onUnhealthy,
  onHealthy,
}) {
  let strikes = 0;
  const startedAt = Date.now();
  // Measured, not computed. The old call site printed the constant "~45s"
  // (maxStrikes x healthIntervalMs), so a monitor whose clock predated a
  // restart announced "unresponsive for ~45s" about an API that had been
  // alive for four seconds. The number was a claim the code never made.
  let lastOkAt = Date.now();
  let busySince = 0;
  let wedgedFired = false;
  const timer = setInterval(async () => {
    if (Date.now() - startedAt < graceMs) return;
    const verdict = await probe(port, healthTimeoutMs);
    if (verdict.state === "ok") {
      strikes = 0;
      busySince = 0;
      wedgedFired = false;
      lastOkAt = Date.now();
      try {
        onHealthy?.();
      } catch {
        /* the watchdog must never throw into the interval */
      }
      return;
    }
    if (verdict.state === "busy") {
      // ACCEPTED but not answering: a live listener under load. Strikes reset
      // because "slow" must never accumulate into "dead" - that accumulation
      // is what killed a working API every ~79 s.
      strikes = 0;
      busySince = busySince || Date.now();
      const busyMs = Date.now() - busySince;
      // One verdict per continuous busy episode: a restart is already scheduled
      // and firing again on every probe would taskkill the replacement while it
      // boots (the 2026-10-12 murder loop, in its wedged form).
      if (busyMs < busyCeilingMs || wedgedFired) return;
      wedgedFired = true;
      try {
        onUnhealthy(maxStrikes, busyMs, "wedged");
      } catch {
        /* watchdog must never throw into the interval */
      }
      return;
    }
    busySince = 0;
    strikes += 1;
    if (strikes === maxStrikes) {
      try {
        onUnhealthy(strikes, Date.now() - lastOkAt, "refused");
      } catch {
        /* watchdog must never throw into the interval */
      }
    }
  }, healthIntervalMs);
  return () => clearInterval(timer);
}

async function viteHealthy(port) {
  // ONE classifier for Vite, not two. This function used to open its own
  // `http://localhost:` request with a comment warning that "probing 127.0.0.1
  // falsely reports a live Vite as down" — and then the watchdog added next to
  // it probed 127.0.0.1 and did exactly that (measured 2026-10-26 17:08: a
  // healthy ::1-only Vite was classified dead and restarted by the new
  // watchdog, 90 s after boot). probeVite now tries both loopback families, so
  // both call sites share the correct answer instead of the same bug twice.
  return (await probeVite(port, 2500)).state === "ok";
}
async function waitForDevAllHealthy(timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const [apiOk, viteOk] = await Promise.all([apiHealthy(apiPort), viteHealthy(vitePort)]);
    if (apiOk && viteOk) return true;
    await sleep(1000);
  }
  return false;
}
function devAllStartupWaitMs(lock) {
  const startedAt = Date.parse(lock.startedAt || "");
  if (!Number.isFinite(startedAt)) return 15000;
  // A lock written during a cold API boot is valid even while one child is
  // still starting. Give recent owners the same 120s budget as main boot;
  // stale owners older than that are checked quickly and replaced.
  return Math.max(15000, 120000 - Math.max(0, Date.now() - startedAt));
}

// --- single-instance lock + attach mode ------------------------------------
// A second `npm run dev` must NOT kill the running dev-all (its
// ensurePortFree would taskkill the live API, the old supervisor counts that
// as a crash, and the loser of the bind race ends up with no API at all —
// exit-0 "won" is not retried). Instead the new session ATTACHES to the
// owner's log files (tmp/vodrip-devall-{api,web}.log — always written by
// attachChildLogger) and prints them until Ctrl+C. `--kill` forces a real
// takeover: stop the owner's whole tree, then boot everything fresh.
const lockPath = path.join(root, "tmp", "dev-all.lock");
let ownsLock = false;

function readLock() {
  try {
    const raw = fs.readFileSync(lockPath, "utf8");
    const lock = JSON.parse(raw);
    if (typeof lock?.pid !== "number") return null;
    try {
      process.kill(lock.pid, 0); // throws when the pid is gone
    } catch {
      return null; // stale lock — owner died
    }
    return lock;
  } catch {
    return null;
  }
}

function tryWriteLock() {
  try {
    fs.mkdirSync(path.join(root, "tmp"), { recursive: true });
    const fd = fs.openSync(lockPath, "wx"); // atomic — EEXIST when racing
    fs.writeSync(
      fd,
      JSON.stringify({ pid: process.pid, startedAt: new Date().toISOString(), apiPort }),
    );
    fs.closeSync(fd);
    return true;
  } catch {
    return false; // another dev-all won the race
  }
}

function removeLock() {
  try {
    fs.unlinkSync(lockPath);
  } catch {
    /* missing — nothing to remove */
  }
}

async function tailLog(name) {
  const p = path.join(root, "tmp", `vodrip-devall-${name}.log`);
  await tailLogFile(p);
}

async function attachToDevAll(lock) {
  if (await waitForDevAllHealthy(devAllStartupWaitMs(lock))) {
    console.log(`[dev] dev-all already running (pid ${lock.pid}) — attaching to its logs.`);
    console.log(`[dev] Ctrl+C detaches. Run \`npm run dev -- --kill\` to stop it and take over.\n`);
    // Attach has no children and no lock — a plain exit, never shutdown().
    process.on("SIGINT", () => process.exit(0));
    process.on("SIGTERM", () => process.exit(0));
    await Promise.all([tailLog("api"), tailLog("web")]);
    return true;
  }

  console.warn(
    `[dev] existing dev-all (pid ${lock.pid}) is unhealthy — replacing its stale lock and children`,
  );
  await gracefulApiExit(3000);
  if (process.platform === "win32") {
    killWinPid(lock.pid);
  } else {
    try { process.kill(lock.pid, "SIGTERM"); } catch { /* owner already gone */ }
  }
  removeLock();
  await waitPortFree(apiPort, 15000);
  await waitPortFree(vitePort, 15000);
  return false;
}

/**
 * Touch every app source file once (parallel). A cold first-touch costs up to
 * ~13s/file (cold OS page cache + AV scan-on-open); reading each file here
 * while Vite/API boot warms the OS cache AND the AV scanner's per-file cache,
 * so the browser's first module requests hit warm files (measured 1-24ms
 * transforms). The reads are throwaway — Vite's transform pass is unchanged.
 * parallelism is capped implicitly by Defender's scan queue; if a
 * future machine still shows cold first-touches, pre-transform via Vite's
 * `server.warmup` instead (already configured in vite.config.ts).
 */
async function prewarmSourceFiles() {
  const srcDir = path.join(root, "src");
  const files = [];
  const walk = (dir) => {
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const p = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(p);
      else if (/\.(ts|tsx|css)$/.test(entry.name)) files.push(p);
    }
  };
  walk(srcDir);
  if (files.length === 0) return;
  const t0 = Date.now();
  await Promise.all(files.map((f) => fs.promises.readFile(f).catch(() => null)));
  console.log(`[dev] prewarmed ${files.length} source files in ${Date.now() - t0}ms`);
}

function attachChildLogger(label, child) {
  const logDir = path.join(root, "tmp");
  try {
    fs.mkdirSync(logDir, { recursive: true });
  } catch {
    // fall back to terminal-only
  }
  const logPath = path.join(logDir, `vodrip-devall-${label}.log`);
  let log = null;
  try {
    log = createBoundedLogWriter(logPath);
  } catch (err) {
    console.error(`[dev] could not open ${label} log: ${err.message}`);
  }

  const tag = () => {
    const ts = new Date().toISOString().replace(/Z$/, ""); // YYYY-MM-DDTHH:MM:SS.fff
    return `${ts} [${label}] `;
  };

  const fwd = (source, dest) => {
    let sourceClosed = false;
    let pendingDrain = null;
    const cleanup = () => {
      sourceClosed = true;
      if (pendingDrain) {
        dest.removeListener("drain", pendingDrain);
        pendingDrain = null;
      }
      dest.removeListener("close", cleanup);
    };
    source.once("close", cleanup);
    source.once("end", cleanup);
    dest.once("close", cleanup);
    child.once("close", cleanup);
    source.on("data", (data) => {
      const lines = data.toString().split(/\r?\n/);
      let blocked = false;
      for (const line of lines) {
        if (!line) continue;
        const ring = child.__logRing;
        if (ring) {
          ring.push(line);
          if (ring.length > 15) ring.shift();
        }
        const t = tag();
        try {
          log?.write(t + line + "\n");
        } catch (err) {
          try { log?.close(); } catch { /* disk may already be unavailable */ }
          log = null;
          console.error(`[dev] could not write ${label} log: ${err.message}`);
        }
        if (!dest.write(line + "\n")) blocked = true;
      }
      if (blocked && !sourceClosed && !pendingDrain) {
        source.pause();
        pendingDrain = () => {
          pendingDrain = null;
          if (!sourceClosed) source.resume();
        };
        dest.once("drain", pendingDrain);
      }
    });
  };

  fwd(child.stdout, process.stdout);
  fwd(child.stderr, process.stderr);

  child.on("close", () => {
    try { log?.close(); } catch { /* already closed */ }
    log = null;
  });
}

let restartAttempts = 0;

/* The API must never be left down.
 *
 * Measured 2026-10-12: restartAttempts was reset ONLY inside reloadApi(), so
 * after three crashes — or three hang-kills, which arrive as an exit CODE on
 * Windows rather than a signal — every branch fell through to shutdown(1) and
 * the whole dev supervisor exited. The API then stayed down until a human
 * noticed, which is the "o backend sempre cai, nunca ta on" the owner
 * reported. A supervisor that dies because its child crashed is strictly worse
 * than one that keeps retrying, so there is no give-up path here any more: the
 * backoff is capped and the retry continues for as long as the supervisor
 * lives. A crash after a minute of continuous health is a NEW incident, not a
 * continuation of the old one, and resets the budget (see onHealthy below).
 */
const API_RESTART_MAX_DELAY_S = 30;
const API_HEALTHY_RESET_MS = 60_000;
/* How long :apiPort must stay silent before "busy" becomes "hung".
 *
 * Measured 2026-10-13: the API was killed repeatedly while it was demonstrably
 * WORKING - the log shows extract-ok lines right up to each verdict. The probe
 * used a 2 s timeout, but the app sqlite busy_timeout is 10 s
 * (archive_db.py:515) and /api/health runs its DB probe on a 2-worker pool
 * (deps.py:88 HEALTH_EXECUTOR), so two WAL-busy probes queue the third for ~20 s.
 * A two-second probe therefore cannot distinguish a hung API from a busy one,
 * and treating "no answer in 2 s" as proof of a hang is what kept killing it.
 * Silence must be SUSTAINED before it counts. */
const API_HUNG_GRACE_MS = 60_000;
/* A listener that ACCEPTS but never answers for this long is wedged, not busy:
 * it is the anti-hang backstop (deadlocked sqlite / stuck thread) and it is
 * deliberately far above any load burst this box has produced. Measured
 * 2026-10-26: the longest burst that kept a live listener answering nothing
 * but TCP was ~45 s; the 60 s HTTP-silence rule fired 35x/hour on it. */
const API_BUSY_CEILING_MS = Number(process.env.VODRIP_DEVALL_BUSY_CEILING_MS || 300_000);
let apiHealthySince = 0;

/* Reclaim :apiPort before a restart — the missing half of the handshake.
 *
 * Measured 2026-10-12 21:06 in tmp/devall11.log. This is the whole of "o
 * backend sempre cai, nunca ta on":
 *
 *   run.py re-executes itself, so the process that actually HOLDS :7897 is a
 *   GRANDCHILD of this supervisor (observed: 604 -> 12548, 34436 -> 40040).
 *   The exit handler kills the child it spawned; the grandchild survives and
 *   keeps LISTENing with six sockets in CLOSE_WAIT — the signature of an event
 *   loop that stopped servicing its accept queue. Every respawn then dies with
 *   [Errno 10048] "only one usage of each socket address is permitted". With
 *   the old three-strikes budget that ended the supervisor; with the
 *   never-give-up budget it became an infinite loop ("attempt 25") because
 *   NOTHING in the restart path freed the port. ensurePortFree already did the
 *   work and was called from the startup path only (dev-all.mjs:919-993).
 *
 * run.py:84 asserts "dev-all.mjs releases the port before spawning us" and
 * dev-all.mjs:98 says "We deliberately do NOT call release_api_port here".
 * Each half waited for the other, and VODRIP_SKIP_PORT_RELEASE=1 (line 969)
 * made sure run.py would not do it either. This is that missing half.
 *
 * Two deliberate differences from ensurePortFree:
 *
 *  1. It NEVER calls process.exit. ensurePortFree aborts the whole supervisor
 *     when the port stays busy (dev-all.mjs:128), which is the opposite of
 *     always-on — a failure here must leave the watchdog free to try again.
 *  2. It refuses to kill a port that ANSWERS. A hung API holds the port and
 *     does not reply; a healthy sibling dev-all session does reply, and killing
 *     that is the murder loop the single-instance lock exists to prevent
 *     (dev-all.mjs:292-299).
 */
async function reclaimApiPort(port) {
  if (!(await isPortListening(port))) return true;
  // A listener that ACCEPTS is not ours to kill, even when it is too busy to
  // answer HTTP (see probeApi). Only a refused connect means the port holder is
  // gone; a live-but-slow API left alone here is what the busy/dead split means.
  if (await apiListening(port, 2000)) {
    console.log(`[dev] :${port} answers — leaving it alone`);
    return true;
  }
  for (let attempt = 1; attempt <= 8; attempt++) {
    releasePort(port);
    if (await waitPortFree(port, 4000)) {
      console.log(`[dev] reclaimed :${port} from an unresponsive listener`);
      return true;
    }
  }
  console.error(
    `[dev] could not reclaim :${port} — the next watchdog tick will try again`,
  );
  return false;
}
let apiRestartScheduled = false;
// True while a live owner IS serving :apiPort and our own spawns exit 75
// ("another API owns this data dir"). Standing by here is what stops a
// respawn loop that can never succeed.
let apiStoodBy = false;

function scheduleApiRestart(reason) {
  if (shuttingDown || reloading || apiRestartScheduled) return;
  apiRestartScheduled = true;
  restartAttempts += 1;
  const delaySec = Math.min(API_RESTART_MAX_DELAY_S, restartAttempts * 3);
  console.error(
    `[dev] API ${reason} — restarting in ${delaySec}s (attempt ${restartAttempts}, never giving up)`,
  );
  setTimeout(async () => {
    if (shuttingDown || reloading || !apiSpec) {
      apiRestartScheduled = false;
      return;
    }
    // Reclaim the PORT, not just our child. Without this the respawn cannot
    // bind and the loop never ends — see reclaimApiPort above.
    await reclaimApiPort(apiPort);
    apiRestartScheduled = false;
    if (shuttingDown || reloading || !apiSpec) return;
    start("api", apiSpec.command, apiSpec.args, apiSpec.cwd, apiSpec.extraEnv);
    startApiHealthMonitor();
  }, delaySec * 1000);
}

/* The authoritative always-on watchdog.
 *
 * Measured 2026-10-12: after four forced kills the supervisor correctly
 * restarted every time, then the API died once more and NOTHING brought it
 * back - no restart line, no exit handler, an unserved port. The two existing
 * mechanisms both have holes: the crash/exit handler only fires for a child it
 * is watching, and the health monitor is armed with a 300 s grace that is
 * re-applied on every start, so it is blind for five minutes at a time and was
 * not re-armed at all after a crash restart.
 *
 * This loop does not care how the API went down. Every 10 s it asks the only
 * question that matters - does :apiPort answer? - and if not, and no restart is
 * already pending, it schedules one. It runs for the life of the supervisor and
 * has no grace period after boot, because a dead API is not a warm-up.
 */
let alwaysOnTimer = null;
let apiUnresponsiveSince = 0;
let apiBusySince = 0;
function startAlwaysOnWatchdog() {
  if (alwaysOnTimer) return;
  alwaysOnTimer = setInterval(async () => {
    if (shuttingDown || reloading) return;
    const verdict = await probeApi(apiPort, 2000);
    if (verdict.state === "ok") {
      apiHealthySince = apiHealthySince || Date.now();
      apiUnresponsiveSince = 0;
      apiBusySince = 0;
      return;
    }
    if (verdict.state === "busy") {
      // The port still ACCEPTS: the process owns its listener. This is load,
      // not death - the 2026-10-26 loop restarted on exactly this state every
      // ~79 s ("silent on :7897 for 60s") while the same pid kept working.
      apiHealthySince = 0;
      apiUnresponsiveSince = 0;
      apiBusySince = apiBusySince || Date.now();
      const busyMs = Date.now() - apiBusySince;
      if (busyMs < API_BUSY_CEILING_MS) return;
      scheduleApiRestart(
        `wedged on :${apiPort}: accepting connections but no HTTP answer for ${Math.round(busyMs / 1000)}s`,
      );
      apiBusySince = 0;
      return;
    }
    // DEAD: the connect was refused, so nothing is listening. Silence is still
    // SUSTAINED before it counts - a restart in progress and a killed child both
    // look refused for a moment.
    apiHealthySince = 0;
    apiBusySince = 0;
    // Silence is not a hang until it is SUSTAINED. A single missed 2 s probe is
    // what a 10 s sqlite busy_timeout looks like from the outside, and the old
    // code restarted on exactly that - killing the app mid-extract, over and
    // over, which the owner experienced as previews that never load. Retry
    // first; restart only after API_HUNG_GRACE_MS of continuous refusal.
    if (!apiUnresponsiveSince) {
      apiUnresponsiveSince = Date.now();
      console.log(
        `[dev] :${apiPort} refused a probe — watching for ${API_HUNG_GRACE_MS / 1000}s of refusal before treating it as dead`,
      );
      return;
    }
    const silentMs = Date.now() - apiUnresponsiveSince;
    if (silentMs < API_HUNG_GRACE_MS) return;
    scheduleApiRestart(`dead on :${apiPort} for ${Math.round(silentMs / 1000)}s (connection refused)`);
  }, 10_000);
}

function start(label, command, args, cwd, extraEnv = {}) {
  const disableLog = process.env.VODRIP_DEVALL_DISABLE_LOG === "1";
  const stdio = disableLog ? "inherit" : ["ignore", "pipe", "pipe"];
  const child = spawn(command, args, {
    cwd,
    stdio,
    shell: false,
    // windowsHide:true is NOT cosmetic. Node's default on Windows is false,
    // which allocates a console for the child — and a console means a window
    // on the owner's desktop. Measured 2026-10-28: `py -3.11 run.py` and
    // `python.exe run.py` each carried a conhost.exe child, i.e. a console was
    // created, and the owner reported terminals flashing while he was gaming.
    // The taskkill spawns below already had this flag; the children that keep
    // the app running did not.
    windowsHide: true,
    env: { ...process.env, PORT: String(apiPort), ...extraEnv },
  });
  trackActiveChild(activeChildren, child);
  child.__startedAt = Date.now(); // uptime in the exit log (W-31)
  // Last words of this child, kept in memory so an exit can be explained by what
  // the process itself printed (W-31: Vite 7.3.6 never calls process.exit(0) and
  // never reads stdin, so a clean exit means its event loop drained - only the
  // child's own tail can name which handle closed).
  child.__logRing = [];
  if (!disableLog) {
    attachChildLogger(label, child);
  }
  if (label === "api") {
    apiProcess = child;
    apiSpec = { command, args, cwd, extraEnv };
  }
  if (label === "web") {
    webProcess = child;
    webSpec = { command, args, cwd, extraEnv };
  }
  child.on("exit", async (code, signal) => {
    if (shuttingDown) return;
    if (label === "api" && reloading) {
      // Hot reload: reloadApi() owns the respawn (single point — avoids a
      // double-start race with the wait loop below). Just acknowledge.
      return;
    }
    if (label === "web" && webRespawning) {
      // The web watchdog owns this death. Without this branch the generic
      // `code !== 0` handler below would call shutdown(1) and take the API and
      // the whole supervisor down with Vite — a watchdog that kills the app it
      // is protecting.
      webRespawning = false;
      console.error("[dev] web child stopped by the watchdog — respawning");
      setTimeout(() => {
        if (!shuttingDown && webSpec) {
          start("web", webSpec.command, webSpec.args, webSpec.cwd, webSpec.extraEnv);
        }
      }, 500);
      return;
    }
    if (signal) {
      // POSIX: the anti-hang watchdog kills with SIGKILL → exit event has
      // signal set (Windows taskkill produces a code instead). The API must
      // still respawn, never idle dead.
      if (label === "api") scheduleApiRestart(`killed by signal ${signal}`);
      return;
    }
    if (label === "api" && code === 0) {
      // Exit 0 is the "another healthy API won" race - but if nothing
      // answers :apiPort the API vanished cleanly (graceful /api/exit)
      // and the dev server must stay up. Re-spawn instead of idling.
      // "Answers" means the port still ACCEPTS: a busy winner owns the port.
      if (await apiListening(apiPort)) return;
      scheduleApiRestart(`exited with code 0 but :${apiPort} is unserved`);
      return;
    }
    // W-16 — the web child died SILENTLY every ~60-90 s. It printed
    // "VITE ready", then the socket was gone (refused on BOTH loopback families,
    // so the process exited rather than hung) with no error output at all, and a
    // code-0 exit matched no branch below: nothing was logged, nothing was
    // restarted, and the outage lasted until the watchdog accumulated 3 strikes
    // (~47 s). So: log every exit with the facts that name a cause, and treat a
    // clean web exit as a death, the same way the API's code-0 branch already is.
    console.error(
      `[dev] ${label} exited: code=${code === null ? "null" : code} signal=${signal || "none"} ` +
        `pid=${child.pid} uptime=${Math.round((Date.now() - (child.__startedAt || Date.now())) / 1000)}s ` +
        `(full output: tmp/vodrip-devall-${label}.log)`,
    );
    if (child.__logRing?.length) {
      // The child's own last words, in memory: the death explains itself even when
      // the bounded log file has already rotated past it (W-31).
      console.error(`[dev] ${label} last ${child.__logRing.length} line(s) before exit:`);
      for (const line of child.__logRing) console.error(`    ${line.replace(/\u001b\[[0-9;]*m/g, "")}`);
    }
    if (label === "web" && (code === 0 || code === null)) {
      if (await viteHealthy(vitePort)) return; // another Vite owns the port
      if (!webRestartBudgetSpent()) {
        scheduleWebRestart(`exited with code ${code} but :${vitePort} is unserved`);
      }
      return;
    }
    if (label === "api" && code === 75) {
      // 75 is run.py's "I am not the owner" exit. MEASURED 2026-11-20: a live
      // owner served :7897 while this supervisor respawned every 30 s —
      // `attempt 20, never giving up` — and every attempt imported the whole
      // backend on a box the governor had clamped to 5.5 % CPU. When the port
      // answers, the owner is real: stand by once, and let the always-on
      // watchdog re-arm recovery the moment :apiPort stops answering. run.py's
      // claim then takes the dir, because an exited or listener-less owner is
      // stale and only a SERVING one is a duplicate.
      if (await apiListening(apiPort)) {
        if (!apiStoodBy) {
          apiStoodBy = true;
          console.error(
            `[dev] another VOD.RIP API owns :${apiPort} — standing by (not respawning)`,
          );
        }
        return;
      }
      scheduleApiRestart(`could not claim the data dir (code 75) and :${apiPort} is unserved`);
      return;
    }
    if (code !== 0 && code !== null) {
      if (label === "api") {
        scheduleApiRestart(`crashed (code ${code})`);
      } else if (label === "web") {
        // A crashing Vite used to call shutdown(1) and take the API and the
        // whole supervisor down with it — a browser-tool failure became a total
        // outage. Vite is stateless; restart it, bounded.
        if (!webRestartBudgetSpent()) scheduleWebRestart(`crashed (code ${code})`);
      } else {
        shutdown(1);
      }
    }
  });
  child.on("error", (err) => {
    console.error(`[${label}] failed to spawn: ${err.message}`);
    if (shuttingDown) return;
    if (label === "api") {
      scheduleApiRestart(`spawn failed (${err.code || err.message})`);
    } else {
      shutdown(1);
    }
  });
  return child;
}

let shuttingDown = false;

async function shutdown(code = 0) {
  if (shuttingDown) return; // SIGINT during a graceful exit
  shuttingDown = true;
  if (watcherTimer) {
    clearInterval(watcherTimer);
    watcherTimer = null;
  }
  if (healthMonitorStop) {
    healthMonitorStop();
    healthMonitorStop = null;
  }
  if (webMonitorStop) {
    webMonitorStop();
    webMonitorStop = null;
  }
  await reportHealth("stopping");
  // Graceful first: POST /api/exit lets the app flush watchdog sinks and
  // cancel downloads cleanly; force-kill is only the fallback.
  if (process.platform === "win32") {
    const ok = await gracefulApiExit();
    if (ok) {
      console.log("[dev] API graceful exit requested — waiting for it to stop");
      for (let i = 0; i < 16; i++) {
        await sleep(500);
        if (!(await isPortListening(apiPort))) break;
      }
    }
  }
  terminateActiveChildren(activeChildren, (child) => {
    if (process.platform === "win32") {
      spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      });
    } else {
      child.kill("SIGTERM");
    }
  });
  if (ownsLock) removeLock();
  setTimeout(() => process.exit(code), 300);
}

process.on("SIGINT", () => shutdown(0));
process.on("SIGTERM", () => shutdown(0));
try {
  // SIGHUP = terminal detached / tmux pane closed; clean up children
  process.on("SIGHUP", () => shutdown(0));
} catch {
  // unsupported on Windows — no-op
}

// --- backend hot reload ----------------------------------------------------
// Poll mtimes (NOT fs.watch): Windows fs.watch can drop events under bursts
// (AV scan, git merge/checkout touching many files at once), and polling is
// deterministic. A ~1s scan of the backend tree (only *.py, tests/tmp/
// __pycache__/venvs excluded) is negligible. Bursts collapse to ONE reload
// via the debounce; a minimum 1s gap between reloads rate-limits edit loops.
// if sub-second reload latency is ever needed, upgrade to fs.watch
// recursive with a hash fallback — polling keeps this bomb-proof instead.
const reloadPollMs = Number(process.env.VODRIP_DEVALL_RELOAD_POLL_MS || "1000");

/* A BACKEND RELOAD COSTS 1.65 GB OF READS, SO IT IS NOT FREE.
 *
 * MEASURED 2026-11-09 (stutter DMs dm-e3522e7f7ae5f8ae191e / dm-7aec7e8545f04240e29e,
 * both naming the tree of `backend/worker_server.py`): a reload restarts the API,
 * the lifespan respawns `archive_transcribe --once`, and that child pays
 * `archive_transcribe.CHILD_FIRST_INFERENCE_READ_MB = 1653.6` of process reads before
 * its first inference (torch + panns + parakeet weights). 44 reloads in one session
 * were ~72 GB of model re-reads; the watcher's own I/O evidence (29.5 -> 140.6 MB/s
 * bursts over a 2-process tree) is that bill, not a download.
 *
 * The old 400 ms debounce / 1 s floor collapsed a burst only when every save landed
 * inside 400 ms of the previous one — which a lane editing three files never does.
 * A QUIET WINDOW plus a real floor is what makes one edit session cost ONE reload:
 * the debounce re-arms on every further change (it used to DROP the late edit, so a
 * burst both reloaded repeatedly and lost the last save), and the floor keeps the
 * cost off the machine while somebody is typing.
 */
const reloadDebounceMs = Number(process.env.VODRIP_DEVALL_RELOAD_DEBOUNCE_MS || "4000");

/* THE QUIET WINDOW GROWS WHILE A RELOAD JUST HAPPENED, SO AN EDIT SESSION COSTS
 * FEW BOOTS — MEASURED 2026-11-19 (stutter dm-f9588c6156d0388b3b2f: python.exe(33408),
 * the tree's carrier, at io 29.0 MB/s / 7 091 ops/s sustained 60 s = ~1.7 GB of ~4 KB
 * reads). The supervisor log names the producer: nine saves of
 * `backend/services/chat_sinks/kick_pusher.py` (now `kick_realtime.py`) between 04:28 and 04:33, 10-25 s apart,
 * each clearing the 4 s quiet window and buying its own full API boot (which re-reads
 * the 16.2 GB archive's pages). A fixed 4 s window coalesces only saves closer than
 * 4 s, which is not what a lane editing a file does.
 *
 * The window doubles per boot still inside the minute (4, 8, 16, 30 s cap) and falls
 * back to base as soon as a minute passes with no boot. Escalating is NOT a throttle
 * on the owner: the reload still fires that many seconds after the LAST save, so the
 * feedback a human feels is unchanged; what disappears is the boot *between* two
 * saves of one session. */
export function reloadQuietMs(nowMs, lastReloadStartMs, priorBoots, base = 4000) {
  const warm = lastReloadStartMs > 0 && nowMs - lastReloadStartMs <= 60000;
  if (!warm) return base;
  return Math.min(base * 2 ** Math.max(1, priorBoots), 30000);
}
const reloadMinGapMsConst = Number(
  process.env.VODRIP_DEVALL_RELOAD_MIN_GAP_MS || "8000",
);
const backendRoot = path.join(root, "backend");

function backendWatchFiles() {
  const out = [];
  const walk = (dir) => {
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const p = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (
          entry.name === "tmp" ||
          entry.name === "tests" ||
          entry.name === "__pycache__" ||
          entry.name === "venv" ||
          entry.name === ".venv"
        ) {
          continue;
        }
        walk(p);
      } else if (entry.name.endsWith(".py")) {
        try {
          const st = fs.statSync(p);
          out.push({ p, m: st.mtimeMs, s: st.size });
        } catch {
          /* vanished mid-scan */
        }
      }
    }
  };
  walk(backendRoot);
  return out;
}

function startBackendWatcher() {
  if (
    process.argv.includes("--no-reload") ||
    process.env.VODRIP_DEVALL_NO_RELOAD === "1"
  ) {
    console.log("[dev] backend hot reload disabled (--no-reload)");
    return;
  }
  let snapshot = backendWatchFiles();
  let pendingTimer = null;
  let lastTrigger = 0;
  const bootTimes = []; // reload starts inside the last minute, for the quiet ladder
  // The edit a deferred reload still owes: set by the watcher, cleared when the
  // reload actually runs. Without it a deferral would silently drop the change.
  reloadMinGapMs = reloadMinGapMsConst;
  scheduleReload = () => {
    if (pendingTimer) clearTimeout(pendingTimer);
    if (pendingChange === null) pendingChange = { p: "(pending change)" };
    const fire = () => {
      pendingTimer = null;
      if (shuttingDown || reloading) return;
      const since = Date.now() - lastTrigger;
      if (since < reloadMinGapMs) {
        // The floor re-arms with the REMAINDER instead of dropping the change.
        pendingTimer = setTimeout(fire, reloadMinGapMs - since);
        return;
      }
      lastTrigger = Date.now();
      bootTimes.push(lastTrigger);
      while (bootTimes.length && lastTrigger - bootTimes[0] > 60000) bootTimes.shift();
      const changed = pendingChange || { p: "(unknown)" };
      pendingChange = null;
      void reloadApi(changed.p);
    };
    // Re-arm with the laddered window: a save that lands while the machine is still
    // warm from the last boot waits longer, so a multi-file edit session does not pay
    // one boot per file (see reloadQuietMs).
    pendingTimer = setTimeout(
      fire,
      reloadQuietMs(Date.now(), lastTrigger, Math.max(0, bootTimes.length - 1), reloadDebounceMs),
    );
  };
  watcherTimer = setInterval(() => {
    const next = backendWatchFiles();
    // Path-keyed diff — readdirSync ordering is not guaranteed, so index
    // pairing would occasionally spuriously reload or mask a real change.
    const snapshotByPath = new Map(snapshot.map((f) => [f.p, f]));
    const nextByPath = new Map(next.map((f) => [f.p, f]));
    let changed = null;
    for (const f of snapshot) {
      const nf = nextByPath.get(f.p);
      if (!nf || nf.m !== f.m || nf.s !== f.s) {
        changed = nf ?? f;
        break;
      }
    }
    if (!changed) {
      for (const f of next) {
        if (!snapshotByPath.has(f.p)) {
          changed = f;
          break;
        }
      }
    }
    snapshot = next;
    if (!changed) return;
    if (reloading) {
      // Change saved while a reload is in flight: stash and re-apply once
      // the reload settles — otherwise the edit is silently dropped.
      pendingAfterReload = changed;
      return;
    }
    if (shuttingDown) return;
    // A change while the quiet window is open RE-ARMS it: dropping the edit was
    // how a multi-file save reloaded twice AND lost its last file.
    pendingChange = changed;
    scheduleReload();
  }, reloadPollMs);
  console.log(
    `[dev] watching backend/ for changes (poll ${reloadPollMs}ms) — edit a .py to hot-reload the API`,
  );
}

/** Restart the API with the new code. The exit handler delegates to this
 * function (single respawn point) while `reloading` is set. The anti-hang
 * watchdog is paused so the down-time during reload never counts strikes. */
async function reloadApi(changedFile) {
  if (shuttingDown || !apiSpec) return;
  if (!apiProcess || apiProcess.exitCode !== null) {
    // Our own child lost the data-dir claim (exit 75) or was never ours, yet
    // :apiPort still answers — the serving process is this repo's API and
    // /api/exit is addressed to the PORT, not to a child handle. Returning
    // here instead (the old behaviour) made the dev server serve PRE-FIX code
    // forever: MEASURED 2026-11-20 — child 42884 exited 75 at 12:43Z, orphan
    // 5096 kept the dir, and touches to backend/run.py produced no reload for
    // the rest of the session while "[dev] API healthy for 60s" kept printing.
    if (!(await apiHealthy(apiPort))) return;
    console.log(
      `[dev] reload with no owned child: :${apiPort} answers — asking it to exit`,
    );
  }
  console.log(
    `[dev] backend changed: ${path.relative(root, changedFile)} — reloading API`,
  );
  reloading = true;
  // DO NOT clear `deferStartedMs` here. A deferred reload re-enters THIS
  // function through `scheduleReload().fire()` → `reloadApi(changed.p)`, so a
  // reset on entry stamped a fresh clock on every attempt and `deferralBudget`
  // read 0 s every time: the cap could never be reached and the deferral
  // protected a failure loop forever — the exact defect the cap exists to
  // bound. MEASURED by review 2026-11-10 (finding 1). The chain is cleared
  // where it ends: when the new API is HEALTHY (below), or when this attempt
  // proves the reload happened by another route.
  restartAttempts = 0;
  const killTree = () => {
    if (!apiProcess || apiProcess.exitCode !== null) return;
    if (process.platform === "win32") {
      spawn("taskkill", ["/PID", String(apiProcess.pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      });
    } else {
      try {
        apiProcess.kill("SIGKILL");
      } catch {
        /* already gone */
      }
    }
  };
  let healthy = false;
  try {
    if (healthMonitorStop) {
      healthMonitorStop();
      healthMonitorStop = null;
    }
    // Never interrupt the owner: wait for the click/seek in flight to finish.
    await waitForApiIdle(8000);
    // ...and never interrupt a DOWNLOAD. Deferring is the whole point: the edit
    // is kept (pendingChange) and re-armed, so a 40-minute audio pull costs a
    // delay in picking up new code, never the work itself.
    //
    // A DEFERRAL NEEDS AN UPPER BOUND. Measured 2026-11-10 09:5xZ: the transcribe
    // child (pid 57648, started 03:48) was looping — `another attempt is already
    // pulling kick/05a17e99` (a recycled pid holding a stale `.fetch.lock`),
    // then `prefix is gone ... restarting the pull from what is actually there`
    // — so its log stayed fresh for HOURS. The deferral predicate reads "fresh
    // mtime = working" and therefore never released, the fixes committed at
    // 00:56 (ba6b1e0e) and 02:52 (6703063c) stayed DARK in the serving child,
    // and the stale lock that caused the loop was exactly what those fixes
    // reclaim. A worker that keeps failing is not work worth protecting.
    const defer = (why) => {
      const budget = deferralBudget(deferStartedMs);
      deferStartedMs = budget.startedMs;
      const waitedMs = budget.waitedMs;
      if (budget.defer) {
        reloading = false;
        pendingChange = { p: changedFile };
        console.log(
          `[dev] reload deferred: ${why} — the file change is kept and re-applied when it ends (${Math.round(waitedMs / 1000)}s of ${Math.round(MAX_DEFER_MS / 1000)}s)`,
        );
        scheduleReload();
        return true;
      }
      console.log(
        `[dev] reload deferral CAP reached after ${Math.round(waitedMs / 1000)}s of ${why}: reloading anyway — a change older than the work it waits for is how the fix never lands`,
      );
      return false;
    };
    const busy = await activeDownloadCount();
    if (busy > 0 && defer(`${busy} download(s) in flight`)) return;
    // ...and never interrupt a TRANSCRIBE ROW either. A reload kills the child
    // (backend/worker_server.py:1408), the next one re-reads ~1.5 GB of models
    // before its first inference, and a row that was 30 minutes in restarts at
    // zero. The child's own log is the liveness signal: it writes a line per
    // row/progress step, so a fresh mtime means "working". Measured 2026-11-09
    // in the two stutter DMs naming this tree (io 24.4 / 32.4 MB/s).
    if (transcribeBusy(path.join(root, "backend", "logs", "worker.log"))) {
      if (defer("a transcribe row is in flight")) return;
    }
    const ok = await gracefulApiExit();
    if (!ok && apiProcess && apiProcess.exitCode === null) {
      // API unresponsive — force-kill its tree so the port frees.
      killTree();
    }
    let portFreed = await waitPortFree(apiPort, 15000);
    if (!portFreed && apiProcess && apiProcess.exitCode === null) {
      // Graceful teardown stalled past 15s (long flush/downloads): the old
      // process would keep serving OLD code. Force-kill and re-check.
      console.error("[dev] API teardown stalled — force-killing to free the port");
      killTree();
      portFreed = await waitPortFree(apiPort, 10000);
    }
    if (!portFreed) {
      console.error("[dev] API port did not free — aborting reload, scheduling crash restart");
      restartAttempts += 1;
      setTimeout(
        () => start("api", apiSpec.command, apiSpec.args, apiSpec.cwd, apiSpec.extraEnv),
        restartAttempts * 3000,
      );
      return;
    }
    start("api", apiSpec.command, apiSpec.args, apiSpec.cwd, apiSpec.extraEnv);
    for (let i = 0; i < 240 && !shuttingDown; i++) {
      await sleep(500);
      // Broken code (syntax error/bad import) exits within ~1s: detect the
      // death instead of probing a dead port for 120s.
      if (apiProcess.exitCode !== null) break;
      if (await apiHealthy(apiPort)) {
        healthy = true;
        break;
      }
    }
    if (!shuttingDown && !healthy && apiProcess.exitCode !== null) {
      // The fresh API died — standard crash restart (the exit handler
      // delegates while reloading, so this is the single respawn point).
      console.error(
        `[dev] API exited during reload (code ${apiProcess.exitCode}) — scheduling crash restart`,
      );
      restartAttempts += 1;
      setTimeout(
        () => start("api", apiSpec.command, apiSpec.args, apiSpec.cwd, apiSpec.extraEnv),
        restartAttempts * 3000,
      );
      return;
    }
    if (!shuttingDown && healthy) {
      startApiHealthMonitor();
      startAlwaysOnWatchdog();
      // The chain this reload waited on is DONE: a later deferral starts a
      // fresh clock. Clearing it on entry instead made the cap unreachable.
      deferStartedMs = null;
      console.log(`[dev] API reloaded (${path.relative(root, changedFile)})`);
    }
  } finally {
    reloading = false;
  }
  if (!shuttingDown && pendingAfterReload) {
    // Edit saved mid-reload — apply it now that the reload settled.
    const p = pendingAfterReload.p;
    pendingAfterReload = null;
    setTimeout(() => void reloadApi(p), 100);
  }
}
function startApiHealthMonitor() {
  const graceMs = Number(process.env.VODRIP_DEVALL_HEALTH_GRACE_MS || "300000");
  // ONE monitor, always. This used to overwrite healthMonitorStop WITHOUT
  // calling it, so every restart leaked a live setInterval that nothing could
  // ever clear. Measured 2026-10-12 21:29: with four leaked monitors, four
  // "unresponsive" verdicts arrived per window and each one taskkilled the API
  // - an API that had been listening for four seconds and was mid-extract.
  // That is the murder loop behind "o backend sempre cai": the app was killed
  // by its own watchdog faster than it could serve a single preview, forever.
  if (healthMonitorStop) {
    healthMonitorStop();
    healthMonitorStop = null;
  }
  healthMonitorStop = startHealthMonitor({
    graceMs,
    onHealthy: () => {
      // A crash after a minute of continuous health is a NEW incident, not a
      // continuation of the old one. Without this the budget was consumed for
      // the whole life of the supervisor and the fourth crash was fatal.
      const now = Date.now();
      if (!apiHealthySince) apiHealthySince = now;
      if (now - apiHealthySince >= API_HEALTHY_RESET_MS && restartAttempts > 0) {
        console.error(
          `[dev] API healthy for ${API_HEALTHY_RESET_MS / 1000}s — restart budget reset`,
        );
        restartAttempts = 0;
      }
    },
    onUnhealthy: (_strikes, unresponsiveMs, reason = "refused") => {
      if (shuttingDown || reloading) return;
      if (!apiProcess || apiProcess.exitCode !== null) {
        // The child is already dead and no exit handler is going to fire for
        // it again: this is the always-on guarantee, independent of every
        // crash counter. Without it a dead API stayed dead.
        scheduleApiRestart(`dead and :${apiPort} unserved`);
        return;
      }
      apiHealthySince = 0;
      console.error(
        `[dev] API on :${apiPort} ${reason === "wedged" ? "accepting but not answering" : "refused"} for ~${Math.round((unresponsiveMs || 0) / 1000)}s — treating as hung, restarting`,
      );
      if (process.platform === "win32") {
        spawn("taskkill", ["/PID", String(apiProcess.pid), "/T", "/F"], {
          stdio: "ignore",
          windowsHide: true,
        });
      } else {
        apiProcess.kill("SIGKILL");
      }
    },
  });
  if (graceMs > 0) {
    console.log(
      `[dev] health monitor armed in ${Math.round(graceMs / 1000)}s (startup warm grace)`,
    );
  }
}

/* The WEB child was watched by nothing.
 *
 * Measured 2026-10-26 06:53-07:05: pid 58208 held :5173 in `Listen` with 12
 * sockets in CloseWait and refused every connection while two gate runs died on
 * `page.goto` timeout 60 000 ms. `viteHealthy()` existed but was called only
 * from `waitForDevAllHealthy()` (startup/attach) and two warm-up paths, so a
 * Vite that hung AFTER boot was invisible; the only log line was
 * "[dev] :7897 missed a probe" about the API. The API monitor cannot substitute
 * because it probes apiPort and deliberately treats `busy` as healthy.
 *
 * Deliberate difference from the API monitor: for Vite BOTH non-ok states
 * accumulate strikes (busy is folded into dead here). The API's "busy is
 * healthy" rule exists to protect in-flight requests; Vite holds no such state,
 * and the measured hang is an ACCEPTING server that never answers — the state
 * the API monitor is built to spare. Strikes (3 x 15 s ≈ 45 s of continuous
 * non-200) are still required so a cold transform cannot be killed: a cold Vite
 * measured 10.7 s to DCL tonight, well under the window.
 */
function startWebWatchdog() {
  if (webMonitorStop) {
    webMonitorStop();
    webMonitorStop = null;
  }
  const graceMs = Number(process.env.VODRIP_DEVALL_WEB_GRACE_MS || "60000");
  const maxRestarts = Number(process.env.VODRIP_DEVALL_WEB_MAX_RESTARTS || "3");
  webMaxRestarts = maxRestarts;
  webMonitorStop = startHealthMonitor({
    port: vitePort,
    graceMs,
    // A COLD Vite "/" transform was measured at 5,124 ms DOM on 2026-10-26
    // (run3 of the arm-2 gate), so the 2,500 ms default would classify a
    // working server as unanswered, restart it, reset its transform cache and
    // keep it cold forever - a murder loop made of timeouts. 6 s covers the
    // measured cold path while still bounding a genuinely hung one.
    healthTimeoutMs: Number(process.env.VODRIP_DEVALL_WEB_PROBE_MS || "6000"),
    probe: async (port, timeoutMs) => {
      const r = await probeVite(port, timeoutMs);
      return { state: r.state === "ok" ? "ok" : "dead", accepted: r.accepted };
    },
    onHealthy: () => {
      const now = Date.now();
      if (!webHealthySince) webHealthySince = now;
      if (now - webHealthySince >= API_HEALTHY_RESET_MS && webRestartAttempts > 0) {
        console.error(
          `[dev] web healthy for ${API_HEALTHY_RESET_MS / 1000}s — Vite restart budget reset`,
        );
        webRestartAttempts = 0;
        webLastRestartAt = 0; // no slow-retry floor once the app has proven itself
      }
    },
    onUnhealthy: (_strikes, unresponsiveMs, reason = "refused") => {
      if (shuttingDown || !webSpec) return;
      if (!webProcess || webProcess.exitCode !== null) {
        scheduleWebRestart(`dead and the web child is gone`);
        return;
      }
      if (webRestartBudgetSpent()) return;
      webHealthySince = 0;
      console.error(
        `[dev] web on :${vitePort} ${reason === "wedged" ? "accepting but not answering" : "refused"} ` +
          `for ~${Math.round((unresponsiveMs || 0) / 1000)}s — restarting Vite`,
      );
      scheduleWebRestart(`unresponsive (${reason})`);
    },
  });
  if (graceMs > 0) {
    console.log(`[dev] web watchdog armed in ${Math.round(graceMs / 1000)}s`);
  }
}

/** Kill the Vite child and respawn it from the captured spec.
 *
 * `webRespawning` is set BEFORE the kill so the child's exit event is claimed by
 * the respawn branch instead of falling into `shutdown(1)`. */
function scheduleWebRestart(reason) {
  if (shuttingDown || !webSpec) return;
  webRestartAttempts += 1;
  webLastRestartAt = Date.now(); // the slow-retry window is measured from here
  console.error(`[dev] web restart #${webRestartAttempts} — ${reason}`);
  const spec = webSpec;
  const old = webProcess;
  if (!old || old.exitCode !== null) {
    start("web", spec.command, spec.args, spec.cwd, spec.extraEnv);
    return;
  }
  webRespawning = true;
  try {
    if (process.platform === "win32") {
      spawn("taskkill", ["/PID", String(old.pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      });
    } else {
      old.kill("SIGKILL");
    }
  } catch {
    webRespawning = false;
    start("web", spec.command, spec.args, spec.cwd, spec.extraEnv);
  }
}

/* Supervisor decisions were the only important events with no instrument.
 *
 * attachChildLogger captures each child's stdout/stderr, but dev-all's OWN
 * `[dev] ...` lines - every restart reason, every port reclaim, every reload -
 * went only to whatever terminal launched it. Measured 2026-10-24: the API
 * logged TEN `Started server process` lines between 09:25 and 09:42 while
 * tmp/vodrip-devall-api.log held ZERO restart reasons. The consequence was on
 * disk and the cause was not, so the one question worth asking ("why did it
 * restart?") had no instrument - a restart loop was indistinguishable from an
 * API that crashed by itself.
 *
 * The mirror lives in devall_resources.mjs next to createBoundedLogWriter so it
 * can be exercised without booting a server (tmp/prove-supervisor-log.mjs).
 */
const supervisorLogPath = path.join(root, "tmp", "vodrip-devall-supervisor.log");
function installSupervisorLog() {
  if (process.env.VODRIP_DEVALL_DISABLE_LOG === "1") return null;
  return mirrorConsoleToLog(supervisorLogPath);
}

async function main() {
  /** --kill-logs: empty all devall log files and exit (no server start). */
  if (process.argv.includes("--kill-logs")) {
    const logDir = path.join(root, "tmp");
    try {
      for (const name of fs.readdirSync(logDir)) {
        if (name.startsWith("vodrip-devall-") && name.endsWith(".log")) {
          fs.writeFileSync(path.join(logDir, name), "");
          console.log(`[dev] cleared ${name}`);
        }
      }
    } catch {
      // directory missing or no files — nothing to clear
    }
    process.exit(0);
  }

  // Before any decision is made: persist it. Everything below this line can
  // log a reason that survives the process (see installSupervisorLog).
  installSupervisorLog();

  // Single-instance protocol: attach to a live dev-all by default; only
  // `--kill` takes over (stop the owner's tree, then boot everything fresh).
  const forceTakeover = process.argv.includes("--kill");
  let lock = readLock();
  if (forceTakeover) {
    if (lock) {
      console.log(`[dev] --kill: stopping existing dev-all (pid ${lock.pid}) and taking over`);
      // Graceful first: the owner's API flushes watchdog sinks / cancels
      // downloads; force-kill of the owner's tree is the fallback.
      await gracefulApiExit();
      await waitPortFree(apiPort, 8000);
      killWinPid(lock.pid); // tree-first kill prevents orphaned Vite/API children
      await waitPortFree(apiPort, 15000);
    }
    removeLock(); // stale or just-killed owner
    await ensurePortFree(apiPort, "API");
  } else if (lock) {
    const attached = await attachToDevAll(lock);
    if (attached) return;
    await ensurePortFree(apiPort, "API");
    await ensurePortFree(vitePort, "Vite");
  } else {
    removeLock(); // stale lock (owner died without cleanup)
    // A live, healthy API on apiPort with no lock is an orphaned server from
    // a crashed supervisor (lock lost, child survived). Do NOT raw-taskkill
    // it (defect A) - reuse it instead of spawning a duplicate daemon. Only
    // when nothing ACCEPTS on the port do we go on to ensure the port is free.
    if (await apiListening(apiPort)) {
      console.log(`[dev] live API already on :${apiPort} (orphan, no lock) — reusing its logs.`);
      console.log(`[dev] Ctrl+C detaches. Run \`npm run dev -- --kill\` to stop it and take over.`);
      process.on("SIGINT", () => process.exit(0));
      process.on("SIGTERM", () => process.exit(0));
      await Promise.all([tailLog("api"), tailLog("web")]);
      return;
    }
    await ensurePortFree(apiPort, "API");
  }
  if (!tryWriteLock()) {
    // Lost a boot race with another dev-all — attach to the winner instead
    // of fighting over the port.
    const winner = readLock();
    if (winner) {
      const attached = await attachToDevAll(winner);
      if (attached) return;
    }
    await ensurePortFree(apiPort, "API");
    await ensurePortFree(vitePort, "Vite");
  }
  ownsLock = true;

  if (fastPreview) {
    console.log(
      "[dev:2] VODRIP_PREVIEW_FAST_ONLY=1 — innertube race only (~8s), no cookies/POT/browser/slow fallback",
    );
    console.log("        Best for shorts/simple VODs; 6h titiltei streams need npm run dev\n");
  }
  // Vite's cold source reads must NOT overlap Vite's own cold boot.
  //
  // Measured 2026-10-22 (tmp/coldboot.json, this box): with the prewarm started
  // here, Vite logged "ready in 450ms" and then needed 3.0s before GET / got a
  // response; the SAME request answers in 182ms once the tree is warm. The only
  // thing running in that window was prewarmSourceFiles reading ~700 files in
  // parallel on a machine with a real-time AV scanner, so the first HTML
  // request was competing with a disk sweep for the loader the owner is waiting
  // for. Start it after Vite is listening instead: the HTML (and the inline
  // #vodrip-loader in it) is served first, and the prewarm still finishes long
  // before the browser asks for a single module.
  let prewarm = Promise.resolve();
  const startSourcePrewarm = () => {
    prewarm = prewarmSourceFiles();
    return prewarm;
  };

  // EXPOSE VITE FIRST — this is the whole "localhost demora pra responder" fix.
  //
  // The old order started FastAPI, WAITED for /api/health, and only then bound
  // port 5173. So for the entire API boot the browser had nothing to connect
  // to: `localhost:5173` hung, and the inline #vodrip-loader in index.html
  // (dark screen, brand, rip bar — already written for exactly this) could not
  // paint because the HTML was never served. The delay was ordering, not speed.
  //
  // Vite's HTML is a static file that needs no API. Binding it first makes the
  // loading screen reachable in ~1s while FastAPI is still importing. The dev
  // proxy's boot grace and the UI's own retry absorb the window where /api is
  // not listening yet — a refused /api during boot is survivable, a dead 5173
  // is not.
  if (await viteHealthy(vitePort)) {
    console.log(`[dev] Vite already running on :${vitePort} — reusing\n`);
    console.log("(Ctrl+C stops API only; existing Vite keeps running)\n");
  } else {
    await ensurePortFree(vitePort, "Vite");
    console.log("(Ctrl+C stops both)\n");

    const viteBin = path.join(root, "node_modules", "vite", "bin", "vite.js");
    if (!fs.existsSync(viteBin)) {
      console.error("[web] vite not installed — run npm install first");
      shutdown(1);
      return;
    }
    start("web", process.execPath, [viteBin, "--port", String(vitePort), "--strictPort"], root);
    startWebWatchdog();
  }

  console.log(`Starting API  -> http://localhost:${apiPort}  (/api only)`);
  start("api", pyCmd, [...pyArgsPrefix, "run.py"], pyDir, {
    VODRIP_SKIP_PORT_RELEASE: "1",
    ...previewFastEnv,
    ...(serveBuiltUi ? { KICK_SERVE_UI: "1" } : {}),
  });

  // Warm the first-load HTTP paths (HTML pipeline + entry + the one-time
  // Tailwind CSS compile, ~10s+ cold) so the browser's first requests hit
  // Vite's in-memory transform cache instead of paying cold costs. Run
  // SEQUENTIALLY in browser order (html → entry → css): parallel first
  // requests can race Vite's import analysis and leave a module stuck
  // "loading" in the graph, hanging every later request for it. The rest of
  // the graph transforms fast because prewarmSourceFiles already touched
  // every source file (measured 1-24ms transforms once OS-warm).
  //
  // This runs CONCURRENTLY with the API health wait: the HTML/entry/css warm
  // does not touch /api, so the browser's first paint no longer waits for
  // FastAPI to finish importing.
  const viteWarm = (async () => {
    for (let i = 0; i < 240 && !(await viteHealthy(vitePort)); i++) {
      await sleep(250);
    }
    // Vite is listening: the disk is free for the HTML transform now.
    startSourcePrewarm();
    // Vite may bind [::1] only on Windows (host:"localhost" resolves to ::1, so
    // 127.0.0.1:5173 is REFUSED while localhost:5173 answers). A hardcoded IPv4
    // target then fails every request and this warmup silently no-ops — and the
    // browser pays the cold transform cost it exists to absorb. Ask which host
    // Vite is actually on (same probe viteHealthy uses) and warm THAT one.
    const warmHost =
      (await firstListeningHost(["localhost", "127.0.0.1", "::1"], vitePort)) ||
      "127.0.0.1";
    // An IPv6 literal is NOT a valid URL host un-bracketed: `http://::1:5173/`
    // throws ERR_INVALID_URL and killed the whole dev supervisor at startup
    // (measured 2026-11-23: Vite answered on ::1, the warm-up crashed right
    // after "prewarmed 232 source files", and no API came up at all).
    const hostForUrl = warmHost.includes(":") ? `[${warmHost}]` : warmHost;
    const warmTargets = [
      `http://${hostForUrl}:${vitePort}/`,
      `http://${hostForUrl}:${vitePort}/src/main.tsx`,
      `http://${hostForUrl}:${vitePort}/src/index.css`,
    ];
    console.log(`[dev] warming first-load modules (host ${warmHost})\u2026`);
    for (const u of warmTargets) {
      await new Promise((resolve) => {
        const req = http.get(u, (res) => {
          res.resume();
          res.on("end", resolve);
        });
        req.on("error", () => resolve());
        req.setTimeout(180000, () => {
          req.destroy();
          resolve();
        });
      });
    }
  })();

  let apiReady = false;
  for (let i = 0; i < 240 && !shuttingDown; i++) {
    if (await apiHealthy(apiPort)) {
      apiReady = true;
      break;
    }
    if (apiProcess && apiProcess.exitCode !== null) break;
    await sleep(500);
  }
  if (!apiReady) {
    console.error(`[dev] API did not become ready on :${apiPort}; refusing to expose the UI`);
    await shutdown(1);
    return;
  }

  await prewarm;
  await viteWarm;
  console.log(`Open UI at    -> http://localhost:${vitePort}`);

  if (serveBuiltUi) {
    console.log(`Fast UI at   -> http://localhost:${apiPort}  (built bundle, instant — npm run build-copy to refresh)`);
  }

  await reportHealth("health");

  startApiHealthMonitor();
  startAlwaysOnWatchdog();
  startBackendWatcher();
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
