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
    const out = execFileSync('netstat', ['-ano'], { encoding: 'utf8' });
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

let restarts = [];
let child = null;

async function launch() {
  const env = { ...process.env, KICK_SERVE_UI: '1' };
  child = spawn('py', ['-3', '-X', 'faulthandler', 'run.py'], {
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
  say(`spawned pid ${child.pid}; waiting for real health on :${PORT}`);

  if (await healthy(120_000)) {
    say(`READY pid ${listenerPid()} on :${PORT} (child ${child.pid})`);
  } else {
    say(`NOT READY after 120 s on :${PORT}; the child stays up for diagnosis`);
  }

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
