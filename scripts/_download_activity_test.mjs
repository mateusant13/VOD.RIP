#!/usr/bin/env node
/** The reload gate's predicate: which download rows still hold the queue.
 *
 * A misread here is expensive in ONE direction only: a row that is still
 * working classified as terminal puts the API reload (and its
 * `Shutdown: cancelling downloads`) back on top of a running pull, which is
 * the measured incident this predicate exists to prevent
 * (DM dm-f0946df38bc56d2e511f: 4 reloads in 45 s cancelled a 4 h audio job at
 * 3 % and deleted its partial file). So the assertions below pin non-terminal
 * for every live status the manager actually emits, and terminal only for the
 * six that park or end a row.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  TERMINAL_STATUSES,
  countActiveDownloads,
  isTerminalStatus,
  transcribeBusy,
} from "./lib/download_activity.mjs";

// Live statuses (DownloadManager sets these while a worker thread is running).
for (const live of [
  "Starting...",
  "Downloading",
  "Downloading 3%",
  "Processing",
  "Merging",
  "Converting",
  "",
  undefined,
  "SomethingNewInAFutureRelease",
]) {
  assert.equal(isTerminalStatus(live), false, `${String(live)} must read as in flight`);
}

for (const done of ["Completed", "Failed", "Error", "Cancelled", "Interrupted", "Paused"]) {
  assert.equal(isTerminalStatus(done), true, `${done} must read as terminal`);
  assert.ok(TERMINAL_STATUSES.has(done));
}

// Both shapes the endpoint has answered with.
assert.equal(countActiveDownloads([{ status: "Downloading" }, { status: "Completed" }]), 1);
assert.equal(countActiveDownloads({ downloads: [{ status: "Downloading" }, { status: "Paused" }] }), 1);
assert.equal(countActiveDownloads([]), 0);
assert.equal(countActiveDownloads({ downloads: [] }), 0);
// Unparseable answers are NOT "idle": -1 makes the caller tell them apart.
assert.equal(countActiveDownloads(null), -1);
assert.equal(countActiveDownloads({ nope: true }), -1);
assert.equal(countActiveDownloads("Downloading"), -1);

// A row with no status field at all is still working (the manager writes
// "Starting..." first, but a schema change must fail SAFE, i.e. keep the gate).
assert.equal(countActiveDownloads([{}]), 1);

// The transcribe half of the reload gate: a fresh worker log means a row is
// being worked, and a reload there re-reads ~1.5 GB of models.
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "vodrip-transcribe-busy-"));
try {
  const log = path.join(tmp, "worker.log");
  assert.equal(transcribeBusy(log), false, "a missing log must not defer forever");

  fs.writeFileSync(log, "starting\n");
  assert.equal(transcribeBusy(log, Date.now(), 120_000), true, "a fresh log means working");
  assert.equal(
    transcribeBusy(log, Date.now() + 121_000, 120_000),
    false,
    "silence past the window means the worker is idle",
  );
  // Exactly at the edge is still inside the window.
  const st = fs.statSync(log);
  assert.equal(transcribeBusy(log, st.mtimeMs + 120_000, 120_000), false);
  assert.equal(transcribeBusy(log, st.mtimeMs + 119_999, 120_000), true);
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}

console.log("download-activity: all assertions passed");
