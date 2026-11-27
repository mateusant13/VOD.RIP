#!/usr/bin/env node
/**
 * heavy-lock.mjs — one heavy check at a time, fleet-wide.
 *
 * WHY (measured 2026-11-26, dm-c596ccce78d319a41244): thirteen parallel lanes plus the
 * archive worker plus a Rust build turned `tsc --noEmit` into `node.exe(42752)` — the
 * watcher's top measured pressure at an interactive stutter episode (`tick-gap`,
 * `not-scheduled`, so its own number was a queue position, not a rate). The same window
 * showed 5.3 s and 3.3 s governor tick stalls. The defect is the CONCURRENCY of the
 * checks, not any single one: each lane is cheap, ten at once is the freeze.
 *
 * USAGE
 *   node scripts/heavy-lock.mjs -- npx tsc --noEmit
 *   node scripts/heavy-lock.mjs --timeout 600 -- node node_modules/vitest/vitest.mjs run src/x.test.tsx
 *
 * BEHAVIOUR
 *   - Acquires an exclusive lock directory (atomic `mkdir`) next to the OS temp root,
 *     keyed per machine, so every worktree and every lane shares it.
 *   - Waits for the current holder, printing `queued` once and a progress line every 10 s
 *     with the holder's pid and the wait in seconds. It never waits forever: `--timeout`
 *     (default 900 s) ends the wait with the child's exit code absent and a typed refusal.
 *   - A lock whose holder is gone (pid not alive) is broken after 30 s of age; a lock
 *     younger than that with a live pid is respected. Nothing here kills anything.
 *   - The child inherits the caller's stdio and its exit code is this process's exit code.
 *
 * LIBRARY FORM (a heavy instrument, not a wrapper)
 *   import { acquireHeavyLock } from './heavy-lock.mjs';
 *   const release = await acquireHeavyLock('verify-live-preview-3s');
 *   `scripts/verify-live-preview-3s.mjs` uses this: it launches a browser tree and decodes video
 *   against the app, and on 2026-11-27 it ran OUTSIDE this lock while a family run queued behind it,
 *   which is what put the app at the top of the watcher's pressure list. An instrument that must be
 *   serialised takes the lock itself instead of trusting every caller to wrap it. The token in the
 *   environment keeps it re-entrant, so being launched from inside `heavy-lock` costs nothing.
 *
 * EXIT CODES
 *   the child's own exit code; 2 usage / lock dir unusable; 3 wait timed out (nothing ran);
 *   4 could not spawn the child.
 */
import { spawn } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync, rmSync, existsSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const argv = process.argv.slice(2);
let timeoutSec = 900;
const cmd = [];
for (let i = 0; i < argv.length; i += 1) {
  const a = argv[i];
  if (a === '--') { cmd.push(...argv.slice(i + 1)); break; }
  if (a === '--timeout') { timeoutSec = Number(argv[++i]); continue; }
  if (a === '--help' || a === '-h') {
    console.log('usage: node scripts/heavy-lock.mjs [--timeout SEC] -- <command...>');
    process.exit(0);
  }
  cmd.push(a);
}
if (!cmd.length) { console.error('heavy-lock: no command after --'); process.exit(2); }

const LOCK = join(tmpdir(), process.env.VODRIP_HEAVY_LOCK_NAME || 'vodrip-heavy-check.lock');
const OWNER = join(LOCK, 'owner.json');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function holder() {
  try { return JSON.parse(readFileSync(OWNER, 'utf8')); } catch { return null; }
}
function alive(pid) {
  if (!pid) return false;
  try { process.kill(pid, 0); return true; } catch { return false; }
}

export async function acquireHeavyLock(label = '') {
  const started = Date.now();
  let announced = false;
  let lastLog = 0;
  for (;;) {
    try {
      mkdirSync(LOCK);
      const token = `${process.pid}:${Date.now()}`;
      writeFileSync(OWNER, JSON.stringify({
        pid: process.pid, since: Date.now(), cmd: cmd.length ? cmd.join(' ') : label, token,
      }));
      process.env.VODRIP_HEAVY_LOCK_TOKEN = token;
      return releaseHeavyLock;
    } catch (err) {
      if (err.code !== 'EEXIST') { console.error(`heavy-lock: cannot create ${LOCK}: ${err.message}`); process.exit(2); }
    }
    const h = holder();
    /* RE-ENTRANT: a job that already holds the machine through an ANCESTOR is not a
     * second job. MEASURED 2026-11-26: 38 rows of harness/angles.tsv wrap their pytest in
     * this same lock, so a table run under `heavy-lock` deadlocked on the first of them --
     * one row ate the whole 900 s budget and the other 334 never ran (the rail greened it).
     * The token travels in the environment of every descendant, so an outer holder grants
     * instantly and an unrelated process still queues.
     */
    if (h?.token && process.env.VODRIP_HEAVY_LOCK_TOKEN === h.token) {
      console.log(`heavy-lock: re-entrant (pid ${h.pid} already holds it) -- proceeding`);
      // The OUTER holder owns the lock dir, so this frame's release must be a no-op.
      return () => {};
    }
    const ageMs = existsSync(LOCK) ? (Date.now() - statSync(LOCK).mtimeMs) : 0;
    if (!alive(h?.pid) && ageMs > 30_000) {
      console.error(`heavy-lock: breaking a stale lock (pid ${h?.pid ?? 'unknown'}, ${Math.round(ageMs / 1000)}s old)`);
      try { rmSync(LOCK, { recursive: true, force: true }); } catch {}
      continue;
    }
    if (!announced) {
      console.log(`heavy-lock: queued behind pid ${h?.pid ?? '?'} (${h?.cmd ?? 'unknown'})`);
      announced = true;
      lastLog = Date.now();
    }
    const waited = (Date.now() - started) / 1000;
    if (waited > timeoutSec) {
      console.error(`heavy-lock: REFUSED after ${timeoutSec}s waiting for pid ${h?.pid ?? '?'} — nothing ran`);
      process.exit(3);
    }
    if (Date.now() - lastLog > 10_000) {
      console.error(`heavy-lock: still waiting ${Math.round(waited)}s for pid ${h?.pid ?? '?'}`);
      lastLog = Date.now();
    }
    await sleep(500);
  }
}

export function releaseHeavyLock() {
  const h = holder();
  if (h && h.pid === process.pid) { try { rmSync(LOCK, { recursive: true, force: true }); } catch {} }
}

const IS_MAIN = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (!IS_MAIN) {
  process.env.VODRIP_HEAVY_LOCK_NAME = process.env.VODRIP_HEAVY_LOCK_NAME || 'vodrip-heavy-check.lock';
} else {
for (const sig of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
  process.on(sig, () => { releaseHeavyLock(); process.exit(130); });
}

const release = await acquireHeavyLock();
const started = Date.now();
/* Spawn DIRECTLY: `shell: true` concatenates argv on Windows and destroys quoting, so a
 * `node -e "…"` child arrived truncated (measured). A direct spawn keeps argv byte-exact;
 * only a command the OS cannot execute (npm/npx .cmd shims) is retried through the shell. */
function runDirect() {
  return spawn(cmd[0], cmd.slice(1), { stdio: 'inherit' });
}
function runViaShell() {
  return spawn(cmd[0], cmd.slice(1), { stdio: 'inherit', shell: process.platform === 'win32' });
}
let child = runDirect();
child.on('error', () => { /* handled by the ENOENT retry below */ });

const code = await new Promise((resolve) => {
  let retried = false;
  child.on('error', (err) => {
    if (!retried && err.code === 'ENOENT') {
      retried = true;
      child = runViaShell();
      child.on('error', (e2) => {
        console.error(`heavy-lock: could not spawn ${cmd[0]}: ${e2.message}`);
        release();
        process.exit(4);
      });
      child.on('close', (c, s) => resolve(c ?? (s ? 1 : 0)));
      return;
    }
    console.error(`heavy-lock: could not spawn ${cmd[0]}: ${err.message}`);
    release();
    process.exit(4);
  });
  child.on('close', (c, s) => { if (!retried) resolve(c ?? (s ? 1 : 0)); });
});
release();
console.log(`heavy-lock: released after ${((Date.now() - started) / 1000).toFixed(1)}s (exit ${code})`);
process.exit(code);
}
