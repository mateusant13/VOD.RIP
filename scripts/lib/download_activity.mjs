/** Which download rows are still IN FLIGHT — shared by dev-all's reload gate.
 *
 * A DEV RELOAD MUST NOT RUN UNDER A DOWNLOAD. Measured 2026-11-09 (DM
 * dm-f0946df38bc56d2e511f, lane w1A:p1 pulling 4 h of Twitch audio through this
 * API): four API reloads in 45 s, each logging
 * `Shutdown: cancelling downloads and killing ffmpeg children`, cancelled a job
 * at 3 % AND deleted its partial file, and the four POSTs that were in flight
 * when the process died came back to that client as 0-byte bodies it could not
 * distinguish from a rejected submission.
 *
 * The classification lives here, apart from the supervisor, because "is this row
 * still working" is the one piece of that logic worth a test: the API answers
 * `/api/downloads` as a list or as `{downloads: [...]}`, and a status it grows
 * later must not be silently read as terminal (an in-flight row misread as done
 * would put the reload back under a running download).
 */

import { statSync } from "node:fs";

/** Statuses after which a row is NOT holding the queue. */
export const TERMINAL_STATUSES = new Set([
  "Completed",
  "Failed",
  "Error",
  "Cancelled",
  "Interrupted",
  "Paused",
]);

/** True when a queue row is done, dead or deliberately parked. */
export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(String(status ?? ""));
}

/** How many rows of an `/api/downloads` body are still working.
 *
 * Accepts either shape the endpoint has answered with (a bare array, or an
 * object with `downloads`), and returns -1 for anything unparseable so the
 * caller can tell "no downloads" from "could not ask". */
export function countActiveDownloads(body) {
  if (body === null || body === undefined) return -1;
  const rows = Array.isArray(body) ? body : body.downloads;
  if (!Array.isArray(rows)) return -1;
  return rows.filter((row) => !isTerminalStatus(row?.status)).length;
}

/** True when the transcribe child is mid-job, judged by its own log.
 *
 * A reload kills that child (`backend/worker_server.py:1408`), and the next one
 * re-reads ~1.5 GB of models before its first inference — measured
 * 2026-11-09 in the two stutter DMs naming the worker_server tree
 * (dm-55255b12d28d264f5849, dm-387edd8dd4e0c3d74d0f: io 24.4 and 32.4 MB/s).
 * The child writes its row/progress lines to this log, so a fresh mtime IS the
 * "a row is being worked" signal, and `stat` costs nothing.
 *
 * An unreadable log returns false: a missing log is not evidence of work, and
 * deferring forever on a stat error would freeze the reload behind nothing. */
export function transcribeBusy(logPath, nowMs = Date.now(), windowMs = 120_000) {
  try {
    const st = statSync(logPath);
    return nowMs - st.mtimeMs < windowMs;
  } catch {
    return false;
  }
}

/** The reload deferral budget, bounded.
 *
 * A deferral protects work in progress; without an upper bound it protects a
 * FAILURE loop. Measured 2026-11-10 09:5xZ: the transcribe child (pid 57648,
 * started 03:48) alternated `another attempt is already pulling kick/05a17e99`
 * with `prefix is gone ... restarting the pull from what is actually there`, so
 * its log never went quiet, `transcribeBusy` never released, and the two fixes
 * committed before it started (ba6b1e0e 00:56, 6703063c 02:52 — the very fixes
 * that reclaim the stale lock causing the loop) stayed DARK in the serving
 * child. `MAX_DEFER_MS` is therefore the age at which a pending change outranks
 * the work it has been waiting for.
 *
 * Returns `{ defer, waitedMs, startedMs }`; `startedMs` is the caller's own
 * clock, stamped on the first call of a chain and cleared when a reload runs. */
export const MAX_DEFER_MS = Number(process.env.VODRIP_DEVALL_MAX_DEFER_MS || 20 * 60 * 1000);

export function deferralBudget(startedMs, nowMs = Date.now(), capMs = MAX_DEFER_MS) {
  const started = startedMs ?? nowMs;
  const waitedMs = Math.max(0, nowMs - started);
  return { defer: waitedMs < capMs, waitedMs, startedMs: started };
}
