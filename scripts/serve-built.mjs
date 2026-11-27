#!/usr/bin/env node
/**
 * scripts/serve-built.mjs — supervise the BUILT surface (`backend/static`) on one port.
 *
 * WHY A SUPERVISOR AND NOT `python run.py` (measured 2026-11-26): the seat launched
 * the API with a bare `Popen`, the Windows proactor accept loop died at 05:02:10
 * (`OSError: [WinError 64] ... finish_accept`, then `ERROR asyncio: Accept failed on
 * a socket ... laddr=('127.0.0.1', 7897)`), and `backend/run.py`'s listener watchdog
 * did exactly its job — three refused probes with the bound socket gone, then
 * `os._exit(1)` so the process would not linger as a DB-holding zombie. With no
 * supervisor to catch that exit, the built surface stayed down for the rest of the
 * run and every browser arm came back `NO VERDICT`. `scripts/dev-all.mjs` already
 * supervises the dev stack; this is the same 1-API process shape for the built
 * bundle, so a measurement lane can rely on the port answering.
 *
 * Behaviour
 *   - `KICK_SERVE_UI=1` in the child env, so `:PORT/` serves `backend/static`.
 *   - Windows-hidden child (no console flash), stdout+stderr appended to the log.
 *   - Respawns after a 2 s pause; a fresh budget of 5 restarts per 10 min, then
 *     exit 2 with the reason. A restart budget exists so a genuinely broken build
 *     reports instead of flapping forever.
 *   - Prints one line per lifecycle event plus a `READY` line with the pid that
 *     OWNS the port, resolved from the OS table (never from the child pid).
 *
 *   node scripts/serve-built.mjs [--port 7897] [--log backend/logs/api-seat.log]
 */
import { spawn, execFileSync } from 'node:child_process';
import { appendFileSync, mkdirSync, renameSync, statSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const BACKEND = join(ROOT, 'backend');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(name);
  return i > 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
};
const PORT = Number(arg('--port', '7897'));
/* A NON-DEFAULT PORT IS A LANE SURFACE, AND A LANE MUST NOT SHARE THE OWNER'S
 * DATA DIR. MEASURED 2026-11-27: a lane asked for `--port 7961`, its child bound
 * 7961 correctly, and the OWNER's app still could not boot -- both resolved the
 * same `data_dir()` (services/disk_hygiene.py: VODRIP_DATA_DIR -> settings.data_dir
 * -> fastest drive), so the lane took the `api.pid` single-instance claim and the
 * owner's child exited 75 five times into `REFUSED: 5 restarts inside 10 min`.
 * A separate port is not isolation; refusing here makes the missing env a startup
 * verdict instead of a silent ownership takeover.
 */
if (PORT !== 7897 && !(process.env.VODRIP_DATA_DIR || '').trim()) {
  console.error(
    `serve-built: refusing --port ${PORT} without VODRIP_DATA_DIR. A non-default port is a\n` +
    `lane surface, and the default data dir belongs to the primary app (api.pid single-instance\n` +
    `claim). Set VODRIP_DATA_DIR=<your worktree>/tmp/lane-data (plus VODRIP_ARCHIVE_DB and\n` +
    `VODRIP_COOKIE_DB under it) and start again.`,
  );
  process.exit(2);
}
const LOG = resolve(ROOT, arg('--log', 'backend/logs/api-seat.log'));
const MAX_RESTARTS = 5;
// The durable log had no rotation at all (measured 2026-11-26: 3.2 MB and
// climbing while every sibling log rolls at 5 MB x 3). One generation is
// enough for a supervisor log; the stat runs at most once a minute, because a
// log write is on the path of every restart line and caching that check is
// cheaper than 8 MB of dead bytes on a volume the owner's work waits behind.
const LOG_MAX_BYTES = 8 * 1024 * 1024;
const LOG_ROTATE_CHECK_MS = 60_000;
let logRotateCheckedAt = 0;
function rotateLogIfBig() {
  const now = Date.now();
  if (now - logRotateCheckedAt < LOG_ROTATE_CHECK_MS) return;
  logRotateCheckedAt = now;
  try {
    if (statSync(LOG).size <= LOG_MAX_BYTES) return;
    renameSync(LOG, LOG + '.1');
  } catch {
    /* a missing log or a held handle is not a reason to fail a restart line */
  }
}
const BUDGET_MS = 10 * 60 * 1000;

/* A live-but-not-serving child is invisible to an `exit` listener: MEASURED
 * 2026-11-26, this supervisor printed READY at 22:48:44 and the surface then
 * accepted TCP connections for an hour while every route timed out — process
 * alive, MainThread idle in asyncio's select(), 0 % CPU, no loop-stall entry
 * (the loop was not busy, it was not accepting). The watchdog is what turns
 * that silent wedge into a restart.
 *
 * A slow answer is NOT a wedge: under a saturated box /api/health answered in
 * 1.4 s cold and ~750 ms warm, so one 20 s probe separates "busy" from "dead".
 */
const WATCH_MS = Number(arg('--watch-ms', process.env.VODRIP_WATCH_MS || '15000'));
const WATCH_FAILS = Number(arg('--watch-fails', process.env.VODRIP_WATCH_FAILS || '3'));
/* 300 s, not 20 and not 90. The app's own loop can be legitimately silent for minutes:
 * MEASURED 2026-11-27 01:14-01:17Z, a discovery sweep plus yt-dlp extractions held
 * every HTTP answer for more than 45 s (a 10 s and a 45 s probe both timed out), and
 * the same pid answered /api/health 200 in 17 ms once the sweep ended. A silent probe
 * therefore proves nothing until it has outlived the worst measured sweep; the real
 * wedge (2026-11-26, loop idle in _poll, accept path gone) lasted an HOUR, so 300 s
 * still turns that outage into five minutes without ever killing working work. */
const WATCH_SLOW_MS = 300_000;

mkdirSync(dirname(LOG), { recursive: true });
// A supervisor that dies from its own log line is not supervising anything
// (measured 2026-11-26): the harness's pipe reader went away, the child exited,
// the write to the dead stdout emitted an unhandled 'error' (EPIPE), node exited
// 1 and never respawned — the surface sat dead for five minutes until someone
// probed /api/health. The durable log is the record; stdout is a convenience and
// may not be able to fail. The stream handlers stop the uncaught 'error'; the
// try/catch covers a synchronous throw (closed in a different way).
process.stdout.on('error', () => {});
process.stderr.on('error', () => {});
const say = (line) => {
  const stamped = `${new Date().toISOString()} [serve-built] ${line}`;
  try {
    rotateLogIfBig();
    appendFileSync(LOG, stamped + '\n');
  } catch {
    /* the log is a convenience; never fail the supervisor over it */
  }
  try {
    console.log(stamped);
  } catch {
    /* nobody is reading this pipe; the file above already has the line */
  }
};

/** The pid LISTENING on the port, from the OS table, or null. */
function listenerPid() {
  try {
    const out = execFileSync('netstat', ['-ano'], { encoding: 'utf8', timeout: 15000 });
    for (const line of out.split(/\r?\n/)) {
      const parts = line.trim().split(/\s+/);
      if (parts.length < 5 || parts[0] !== 'TCP' || parts[3] !== 'LISTENING') continue;
      if (parts[1].endsWith(`:${PORT}`) && /^\d+$/.test(parts[4])) return Number(parts[4]);
    }
  } catch {
    /* netstat missing: report no listener rather than throw */
  }
  return null;
}

async function healthy(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${PORT}/api/health`, {
        signal: AbortSignal.timeout(2500),
      });
      const body = await res.json();
      if (body?.ok === true && body?.executors) return true;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

/* One decision, pure enough to test: a fast miss twice over is only a wedge if a
 * 20 s wait cannot get an answer either. Returns 'restart' | 'slow' | null. */
function verdict(fast_ok, slow_ok) {
  if (fast_ok) return null;
  return slow_ok ? 'slow' : 'restart';
}

let watch = null;
let misses = 0;

function start_watchdog() {
  if (watch) clearInterval(watch);
  misses = 0;
  watch = setInterval(async () => {
    // ONE tick at a time: the 20 s slow probe outlives the 15 s interval,
    // and MEASURED 2026-11-26 a second tick logged `health miss 4/3` and
    // could have issued a second kill for a restart already in flight.
    if (ticking) return;
    ticking = true;
    try {
      await tick();
    } finally {
      ticking = false;
    }
  }, WATCH_MS);
}

let ticking = false;

async function tick() {
    if (!child || child.exitCode !== null) return;
    const fast = await healthy(2500);
    if (fast) {
      if (misses) say(`health recovered after ${misses} miss(es)`);
      misses = 0;
      return;
    }
    misses += 1;
    say(`health miss ${misses}/${WATCH_FAILS} on :${PORT}`);
    if (misses < WATCH_FAILS) return;
    const slow = await healthy(WATCH_SLOW_MS);
    const what = verdict(false, slow);
    misses = 0;
    if (what !== 'restart') {
      say(`slow but serving (no answer at 2.5 s, ${WATCH_SLOW_MS / 1000} s wait OK): not a wedge`);
      return;
    }
    say(`WEDGED: no answer in ${WATCH_SLOW_MS / 1000} s on :${PORT}; killing child ${child.pid} to restart it`);
    try {
      child.kill();
    } catch {
      /* already gone: the exit listener still fires the restart */
    }
}

let restarts = [];
let child = null;

async function launch() {
  // `PORT` MUST ride in the child env. MEASURED 2026-11-27: this supervisor was
  // asked for `--port 7961` and its child bound the DEFAULT :7897 instead
  // (backend/run.py:1160 reads `os.environ['PORT']`), so a lane's private surface
  // took the owner's port and a second app refused to start with "another
  // VOD.RIP API owns this data dir: pid ... (port 7897)". The flag parsed, the
  // readiness probe dialled 7961, and nothing in between connected the two -- a
  // supervisor warning about a port its child never bound.
  const env = { ...process.env, KICK_SERVE_UI: '1', PORT: String(PORT) };
  child = // `-u`: a piped child block-buffers, so the durable log stayed EMPTY for
  // 120 s while a booting app printed its banner — measured 2026-11-26, the
  // supervisor's own record had no line to diagnose a NOT READY from.
  spawn('py', ['-3', '-u', '-X', 'faulthandler', 'run.py'], {
    cwd: BACKEND,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
    detached: false,
  });
  const sink = (buf) => {
    try {
      appendFileSync(LOG, buf);
    } catch {
      /* ignore */
    }
  };
  child.stdout.on('data', sink);
  child.stderr.on('data', sink);
  if (watch) { clearInterval(watch); watch = null; }
  // (no kill here: launch() is only called when the previous child has exited)
  // The exit listener goes on BEFORE the readiness wait: MEASURED 2026-11-26,
  // a child that died during boot was invisible — no `child exited` line, no
  // restart, and the supervisor then reported "the child stays up for diagnosis"
  // about a process that was already gone, for 120 s.
  child.on('exit', (code, signal) => {
    const now = Date.now();
    restarts = restarts.filter((t) => now - t < BUDGET_MS);
    say(`child ${child.pid} exited code=${code} signal=${signal}`);
    if (restarts.length >= MAX_RESTARTS) {
      say(`REFUSED: ${MAX_RESTARTS} restarts inside ${BUDGET_MS / 60000} min — exiting 2`);
      process.exit(2);
    }
    restarts.push(now);
    say(`restarting in 2 s (${restarts.length}/${MAX_RESTARTS} in this window)`);
    setTimeout(launch, 2000);
  });

  if (await healthy(120_000)) {
    say(`READY pid ${listenerPid()} on :${PORT} (child ${child.pid})`);
    start_watchdog();
  } else {
    say(`NOT READY after 120 s on :${PORT}; the child stays up for diagnosis`);
  }

}

/* A supervisor must not die from its own bookkeeping: an exception in a data
 * handler took the surface down once already (MEASURED 2026-11-27: the harness
 * recorded `exit=1` with no line in the durable log, and the app child died with
 * it). Log it and keep supervising. */
for (const ev of ['uncaughtException', 'unhandledRejection']) {
  process.on(ev, (err) => {
    say(`SUPERVISOR ${ev}: ${(err && (err.stack || err.message)) || String(err)} (continuing)`);
  });
}

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => {
    say(`received ${sig}; stopping the child`);
    try {
      child?.kill();
    } catch {
      /* already gone */
    }
    process.exit(0);
  });
}

await launch();
