'use strict';
// Single-flight guard for the box's heaviest overlay suite. Pure stdlib: an
// atomic exclusive file create, with a bounded queue when WAIT_MS is set.
const fs = require('fs');
const os = require('os');
const path = require('path');

const DIR = path.join(os.tmpdir(), 'ko-heavy-lock');
const STALE_MS = 10 * 60 * 1000;

function alive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; }
}

function singleFlight(name, { waitMs = 0 } = {}) {
  const safeName = String(name).replace(/[^a-zA-Z0-9_.-]/g, '_');
  const file = path.join(DIR, `${safeName}.lock`);
  fs.mkdirSync(DIR, { recursive: true });
  const deadline = Date.now() + Math.max(0, Number(waitMs) || 0);
  const sleep = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);

  for (;;) {
    const since = Date.now();
    try {
      const fd = fs.openSync(file, 'wx');
      try { fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, since })); } finally { fs.closeSync(fd); }
      let released = false;
      return {
        ok: true, pid: process.pid, since,
        release() {
          if (released) return;
          released = true;
          try { fs.unlinkSync(file); } catch { /* another owner already took over */ }
        },
      };
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
      let holder = null;
      try { holder = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { /* torn write */ }
      if (!alive(holder && holder.pid) || Date.now() - Number(holder && holder.since || 0) > STALE_MS) {
        try { fs.unlinkSync(file); continue; } catch { /* lost the cleanup race */ }
      }
      const left = deadline - Date.now();
      if (left <= 0) {
        return { ok: false, pid: Number(holder && holder.pid) || 0, since: Number(holder && holder.since) || 0, release() {} };
      }
      sleep(Math.min(50, left));
    }
  }
}

module.exports = { singleFlight };
