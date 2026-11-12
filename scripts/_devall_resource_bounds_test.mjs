#!/usr/bin/env node
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Writable } from "node:stream";
import {
  createBoundedLogWriter,
  tailLogFile,
  terminateActiveChildren,
  trackActiveChild,
} from "./devall_resources.mjs";

const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "vodrip-devall-resource-test-"));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

try {
  // An oversized write and later bursts must each leave the live file within
  // the cap without requiring another child start or supervisor restart.
  const boundedPath = path.join(tempDir, "bounded.log");
  const bounded = createBoundedLogWriter(boundedPath, 256);
  bounded.write(Buffer.alloc(2 * 1024 * 1024, 0x78));
  assert.ok(fs.statSync(boundedPath).size <= 256, "one giant chunk must fit the cap");
  assert.ok(fs.readFileSync(boundedPath).toString("latin1").endsWith("x".repeat(40)));
  for (let i = 0; i < 100; i += 1) {
    bounded.write(`burst-${i.toString().padStart(3, "0")}\n`);
    assert.ok(fs.statSync(boundedPath).size <= 256, "burst writes must remain capped");
  }
  assert.ok(fs.readFileSync(boundedPath, "utf8").endsWith("burst-099\n"));
  bounded.close();

  const sharedPath = path.join(tempDir, "overlapping.log");
  const writerA = createBoundedLogWriter(sharedPath, 512);
  const writerB = createBoundedLogWriter(sharedPath, 512);
  writerA.write("A-before-1\n");
  writerB.write("B-before-1\n");
  writerA.write("A-before-2\n");
  writerB.write("B-before-2\n");
  let shared = fs.readFileSync(sharedPath, "utf8");
  for (const marker of ["A-before-1", "B-before-1", "A-before-2", "B-before-2"]) {
    assert.ok(shared.includes(marker), `overlapping writers must retain ${marker}`);
  }
  writerA.write(Buffer.alloc(600, 0x7a));
  writerB.write("B-after-rotation\n");
  writerA.write("A-after-rotation\n");
  shared = fs.readFileSync(sharedPath, "utf8");
  assert.ok(fs.statSync(sharedPath).size <= 512, "overlapping writers must remain capped");
  assert.ok(shared.includes("B-after-rotation"));
  assert.ok(shared.includes("A-after-rotation"));
  writerA.close();
  writerB.close();

  // The tail detects truncate-and-regrow rotation even when the new file is
  // already larger than its previous byte offset. Reads are small and output
  // backpressure is exercised by a deliberately slow Writable.
  const tailPath = path.join(tempDir, "tail.log");
  const writer = createBoundedLogWriter(tailPath, 512);
  writer.write("before-tail\n");
  let captured = "";
  let writeCalls = 0;
  const output = new Writable({
    highWaterMark: 1,
    write(chunk, _encoding, callback) {
      writeCalls += 1;
      captured += chunk.toString("utf8");
      setTimeout(callback, 2);
    },
  });
  const originalWrite = output.write.bind(output);
  let largestQueuedWrite = 0;
  output.write = (chunk) => {
    const accepted = originalWrite(chunk);
    largestQueuedWrite = Math.max(largestQueuedWrite, output.writableLength);
    return accepted;
  };
  const controller = new AbortController();
  const tailDone = tailLogFile(tailPath, {
    output,
    pollMs: 5,
    chunkBytes: 16,
    signal: controller.signal,
  }).catch((error) => {
    if (error.name !== "AbortError") throw error;
  });
  await sleep(15); // tail establishes its initial EOF position
  writer.write(Buffer.alloc(600, 0x72)); // rotates; size is still above old position
  for (let i = 0; i < 100 && captured.length === 0; i += 1) await sleep(5);
  assert.ok(captured.length > 0, "tail must follow a truncate-and-regrow rotation");
  writer.write("rotated-final-marker\n");
  for (let i = 0; i < 100 && !captured.includes("rotated-final-marker"); i += 1) await sleep(5);
  assert.ok(captured.includes("rotated-final-marker"), "tail must deliver bytes after rotation");
  assert.ok(writeCalls > 1, "tail output should be delivered in bounded chunks");
  assert.ok(largestQueuedWrite <= 16, "tail must wait for output drain before queuing more");
  controller.abort();
  await tailDone;
  writer.close();

  // Finished and spawn-failed children leave the active roster; shutdown only
  // targets a still-live child, avoiding stale PID kills.
  const active = new Set();
  const finished = new EventEmitter();
  Object.assign(finished, { pid: 101, exitCode: null, signalCode: null });
  assert.equal(trackActiveChild(active, finished), true);
  finished.exitCode = 1;
  finished.emit("exit", 1, null);
  assert.equal(active.size, 0);

  const failedSpawn = new EventEmitter();
  Object.assign(failedSpawn, { pid: undefined, exitCode: null, signalCode: null });
  trackActiveChild(active, failedSpawn);
  failedSpawn.emit("error", new Error("spawn failed"));
  assert.equal(active.size, 0);

  const live = new EventEmitter();
  Object.assign(live, { pid: 202, exitCode: null, signalCode: null });
  trackActiveChild(active, live);
  let terminated = 0;
  terminateActiveChildren(active, () => { terminated += 1; });
  assert.equal(terminated, 1);
  live.exitCode = 0;
  live.emit("exit", 0, null);
  terminateActiveChildren(active, () => { terminated += 1; });
  assert.equal(terminated, 1, "an exited child must never be targeted again");

  console.log("dev-all resource bounds self-check OK");
} finally {
  fs.rmSync(tempDir, { recursive: true, force: true });
}
