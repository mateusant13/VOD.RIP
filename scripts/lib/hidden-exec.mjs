/**
 * ONE place that launches a child process in this repo.
 *
 * Why this file exists (owner complaint 2026-11-07, third of the day): Node's
 * `windowsHide` option defaults to FALSE for spawn / spawnSync / exec / execSync
 * / execFile / execFileSync. On Windows a console program started that way gets
 * its own console, and a console is a WINDOW on the owner's desktop - measured
 * as a 4 s `Xaml_WindowedPopupClass` flash from
 * `cmd /c G:\Temp\rht-*.cmd` under a `pythonw.exe` host that has no console at
 * all. Nothing about a probe, a kill or a `git status` needs to be visible, so
 * every call site goes through here and the flag is set ONCE.
 *
 * `windowsHide` is ignored off Windows, so the same call is correct everywhere.
 *
 * There is deliberately NO string-command helper. `exec`/`execSync` with a
 * string go through `cmd.exe /d /s /c`, which is itself a console program that
 * shows a window on the way in - the exact thing this module prevents. Callers
 * that need a shell pipeline build it explicitly (usually they do not).
 */
import { spawn, spawnSync, execFile, execFileSync } from "node:child_process";

const HIDDEN = Object.freeze({ windowsHide: true });

/**
 * Children this process started that must not outlive it.
 *
 * Same defect as `scripts/lib/orphan_guard.py`, measured on the other side:
 * `detached: true` (used by the async probes) plus a parent that dies leaves a live
 * child with no supervisor — invisible to any tree-kill, because a tree-kill walks
 * the tree that no longer contains it. Node runs the `exit` handler synchronously,
 * so the kill has to be synchronous too: `hiddenSpawnSync`-style `taskkill` on
 * Windows, `SIGKILL` elsewhere.
 */
const GUARDED = new Set();
let guardInstalled = false;

function killSync(pid) {
  try {
    if (process.platform === "win32") {
      spawnSync("taskkill", ["/PID", String(pid), "/T", "/F"], { timeout: 15000, ...HIDDEN, stdio: "ignore" });
    } else {
      process.kill(pid, "SIGKILL");
    }
    return true;
  } catch {
    return false;
  }
}

function installGuard() {
  if (guardInstalled) return;
  guardInstalled = true;
  process.on("exit", () => {
    for (const child of GUARDED) {
      if (child.exitCode === null && child.signalCode === null) killSync(child.pid);
    }
    GUARDED.clear();
  });
}

/** `spawn`, with a private console that is never shown AND a kill on our exit. */
export function hiddenSpawn(command, args = [], options = {}) {
  const child = spawn(command, args, { ...HIDDEN, ...options });
  // Only long-lived children are guarded: a `spawn` the caller awaits is already
  // bound to us, while a detached probe is exactly the one that can be orphaned.
  if (child.pid && options.detached) {
    installGuard();
    GUARDED.add(child);
    child.once("exit", () => GUARDED.delete(child));
    child.once("error", () => GUARDED.delete(child));
    // A live `exit` listener keeps a handle referenced, so a detached probe would
    // hold OUR event loop open and the process would hang instead of exiting (found
    // by running it: `node` never returned). unref() drops it from the loop; the
    // `process.on("exit")` sweep still runs, because that fires regardless.
    child.unref();
  }
  return child;
}

/** Forget a guarded child (e.g. after handing it to a supervisor that owns it now). */
export function releaseHiddenChild(child) {
  GUARDED.delete(child);
}

/** `spawnSync`, with a private console that is never shown. */
export function hiddenSpawnSync(command, args = [], options = {}) {
  return spawnSync(command, args, { timeout: 30000, ...HIDDEN, ...options });
}

/** `execFile`, promisified, with a private console that is never shown. */
export function hiddenExecFile(command, args = [], options = {}) {
  return new Promise((resolve, reject) => {
    execFile(command, args, { ...HIDDEN, ...options }, (err, stdout, stderr) => {
      if (err) {
        err.stdout = stdout;
        err.stderr = stderr;
        reject(err);
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

/** `execFileSync`, with a private console that is never shown. */
export function hiddenExecFileSync(command, args = [], options = {}) {
  return execFileSync(command, args, { timeout: 30000, ...HIDDEN, ...options });
}
