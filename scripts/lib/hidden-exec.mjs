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

/** `spawn`, with a private console that is never shown. */
export function hiddenSpawn(command, args = [], options = {}) {
  return spawn(command, args, { ...HIDDEN, ...options });
}

/** `spawnSync`, with a private console that is never shown. */
export function hiddenSpawnSync(command, args = [], options = {}) {
  return spawnSync(command, args, { ...HIDDEN, ...options });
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
  return execFileSync(command, args, { ...HIDDEN, ...options });
}
