import fs from "node:fs";
import path from "node:path";
import { randomBytes } from "node:crypto";
import { format } from "node:util";

export const DEVALL_LOG_MAX_BYTES = 10 * 1024 * 1024;
export const DEVALL_TAIL_CHUNK_BYTES = 64 * 1024;

/** Console objects already mirrored, so a second install cannot double-write. */
const mirroredConsoles = new WeakSet();

function generationMarker() {
  return Buffer.from(
    `[dev] log generation ${Date.now()}-${randomBytes(6).toString("hex")}\n`,
  );
}

function writeAll(fd, buffer, position) {
  let offset = 0;
  while (offset < buffer.length) {
    offset += fs.writeSync(fd, buffer, offset, buffer.length - offset, position + offset);
  }
}

function readGeneration(fd) {
  const buf = Buffer.alloc(160);
  const n = fs.readSync(fd, buf, 0, buf.length, 0);
  const end = buf.indexOf(10, 0);
  return buf.subarray(0, end >= 0 ? end + 1 : n).toString("utf8");
}

/** Append to one live log while keeping its file size at or below maxBytes. */
export function createBoundedLogWriter(filePath, maxBytes = DEVALL_LOG_MAX_BYTES) {
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 64) {
    throw new RangeError("maxBytes must be an integer of at least 64");
  }
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  let fd;
  try {
    fd = fs.openSync(filePath, "r+");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    fd = fs.openSync(filePath, "w+");
  }
  let size;
  let generation;
  try {
    size = fs.fstatSync(fd).size;
    if (size > maxBytes || size === 0) {
      fs.ftruncateSync(fd, 0);
      generation = generationMarker();
      writeAll(fd, generation, 0);
      size = generation.length;
    } else {
      generation = readGeneration(fd);
    }
  } catch (error) {
    try { fs.closeSync(fd); } catch { /* preserve the initialization error */ }
    throw error;
  }

  function rotate() {
    fs.ftruncateSync(fd, 0);
    generation = generationMarker();
    writeAll(fd, generation, 0);
    size = generation.length;
  }

  return {
    get generation() {
      return generation.toString("utf8");
    },
    write(value) {
      const buffer = Buffer.isBuffer(value) ? value : Buffer.from(value);
      if (buffer.length === 0) return;
      const actualSize = fs.fstatSync(fd).size;
      if (actualSize > maxBytes) {
        rotate();
      } else if (actualSize < size) {
        const currentGeneration = readGeneration(fd);
        if (currentGeneration.startsWith("[dev] log generation ")) {
          // Another overlapping writer rotated the shared log.
          generation = Buffer.from(currentGeneration);
          size = actualSize;
        } else {
          // The file was externally truncated (for example by --kill-logs).
          rotate();
        }
      } else {
        size = actualSize;
      }
      const available = maxBytes - size;
      if (buffer.length > available) rotate();
      const room = maxBytes - size;
      const suffix = buffer.length > room ? buffer.subarray(buffer.length - room) : buffer;
      writeAll(fd, suffix, size);
      size += suffix.length;
    },
    close() {
      fs.closeSync(fd);
    },
  };
}

/**
 * Mirror every console channel into a bounded log file.
 *
 * Why: a supervisor's own lines - restart reasons, port reclaims, reloads - are
 * the most important events it produces and they are the ones with no sink.
 * attachChildLogger captures the CHILDREN; the parent's `[dev] ...` output went
 * only to whatever terminal launched it. Measured 2026-10-24: ten API startups
 * between 09:25 and 09:42, zero restart reasons on disk, so a restart loop was
 * indistinguishable from an API that crashed by itself.
 *
 * Idempotent per console object (a second call returns null rather than
 * double-wrapping and writing every line twice). Fail-open by construction: a
 * locked, full or unwritable log must never take the supervisor down, so every
 * write path is guarded and the passthrough always runs first.
 *
 * @param {string} filePath bounded log file to append to
 * @param {{consoleObject?: Console, maxBytes?: number, now?: () => Date}} [options]
 * @returns {{write: (v: string|Buffer) => void, close: () => void} | null}
 */
export function mirrorConsoleToLog(
  filePath,
  { consoleObject = console, maxBytes, now = () => new Date() } = {},
) {
  if (mirroredConsoles.has(consoleObject)) return null;
  let writer;
  try {
    writer = createBoundedLogWriter(filePath, maxBytes);
  } catch (error) {
    consoleObject.error(`[dev] could not open supervisor log: ${error.message}`);
    return null;
  }
  mirroredConsoles.add(consoleObject);
  for (const method of ["log", "info", "warn", "error"]) {
    if (typeof consoleObject[method] !== "function") continue;
    const passthrough = consoleObject[method].bind(consoleObject);
    consoleObject[method] = (...args) => {
      passthrough(...args);
      try {
        writer.write(`${now().toISOString()} [dev] ${format(...args)}\n`);
      } catch {
        // Never let the mirror break the supervisor.
      }
    };
  }
  return writer;
}

function abortError() {
  const error = new Error("tail aborted");
  error.name = "AbortError";
  return error;
}

function wait(ms, signal) {
  if (signal?.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    const timer = setTimeout(done, ms);
    function done() {
      signal?.removeEventListener("abort", abort);
      resolve();
    }
    function abort() {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      reject(abortError());
    }
    signal?.addEventListener("abort", abort, { once: true });
  });
}

function waitForDrain(output, signal) {
  if (signal?.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      output.removeListener("drain", drain);
      output.removeListener("error", error);
      signal?.removeEventListener("abort", abort);
    };
    const drain = () => { cleanup(); resolve(); };
    const error = (err) => { cleanup(); reject(err); };
    const abort = () => { cleanup(); reject(abortError()); };
    output.once("drain", drain);
    output.once("error", error);
    signal?.addEventListener("abort", abort, { once: true });
  });
}

async function writeOutput(output, buffer, signal) {
  if (!output.write(buffer)) await waitForDrain(output, signal);
}

/** Tail new bytes with bounded reads; starts at EOF and follows truncation/rotation. */
export async function tailLogFile(
  filePath,
  { output = process.stdout, pollMs = 400, signal, chunkBytes = DEVALL_TAIL_CHUNK_BYTES } = {},
) {
  const readChunkBytes = Math.max(1, Math.min(chunkBytes, DEVALL_TAIL_CHUNK_BYTES));
  let position = 0;
  let generation = null;
  try {
    const fd = fs.openSync(filePath, "r");
    try {
      position = fs.fstatSync(fd).size;
      generation = readGeneration(fd);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    // File may not exist until a child starts.
  }

  while (!signal?.aborted) {
    await wait(pollMs, signal);
    let fd;
    try {
      fd = fs.openSync(filePath, "r");
      const stat = fs.fstatSync(fd);
      const nextGeneration = readGeneration(fd);
      if (nextGeneration !== generation || stat.size < position) {
        generation = nextGeneration;
        position = Buffer.byteLength(nextGeneration);
      }
      while (position < stat.size) {
        const buffer = Buffer.allocUnsafe(Math.min(readChunkBytes, stat.size - position));
        const count = fs.readSync(fd, buffer, 0, buffer.length, position);
        if (!count) break;
        position += count;
        await writeOutput(output, buffer.subarray(0, count), signal);
      }
    } catch (error) {
      if (error?.name === "AbortError") return;
      // Missing files and short-lived replacement races are retried next poll.
    } finally {
      if (fd !== undefined) fs.closeSync(fd);
    }
  }
}

/* How many supervisor restarts happened inside [t0, t1]?
 *
 * A rep is only evidence about the product when the API was not replaced
 * underneath it. Measured 2026-10-26: the dev supervisor restarted the API
 * 35x/hour ("- restarting in Ns (attempt N, never giving up)"), and a rep that
 * straddles one of those measures a cold boot instead of a preview. Pure
 * function so it can be proven without a browser: the caller reads the file.
 *
 * Returns null when the text is unreadable/absent - unknown is NOT zero, and a
 * caller that certifies a rep needs to say so.
 */
export function countSupervisorRestarts(text, t0, t1) {
  if (typeof text !== "string") return null;
  let n = 0;
  for (const raw of text.split(/\r?\n/)) {
    // The separator in the real log is an EM DASH ("for 60s — restarting in"),
    // not a hyphen. A hyphen-only pattern counted 0 of 105 real restarts and
    // would have certified every corrupted rep; tmp/prove-supervisor-restarts.mjs
    // is the check that caught it.
    const m = raw.match(/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z).*?(?:—|–|-)\s*restarting in /);
    if (!m) continue;
    const ts = Date.parse(m[1]);
    if (Number.isFinite(ts) && ts >= t0 && ts <= t1) n += 1;
  }
  return n;
}

export function supervisorRestartsBetween(logPath, t0, t1) {
  let text;
  try {
    text = fs.readFileSync(logPath, "utf8");
  } catch {
    return null;
  }
  return countSupervisorRestarts(text, t0, t1);
}

export function trackActiveChild(children, child) {
  if (child.exitCode !== null || child.signalCode !== null) return false;
  children.add(child);
  const remove = () => children.delete(child);
  child.once("exit", remove);
  child.once("error", remove);
  child.once("close", remove);
  return true;
}

export function terminateActiveChildren(children, terminate) {
  for (const child of children) {
    // exitCode is set before the `exit` event; this guards PID reuse even if
    // shutdown races the registry's event callback.
    if (child.exitCode === null && child.signalCode === null && child.pid) {
      try {
        terminate(child);
      } catch {
        // Shutdown continues if one child has already disappeared.
      }
    }
  }
}
