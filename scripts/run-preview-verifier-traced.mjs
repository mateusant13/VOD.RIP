import { spawn } from 'node:child_process';
import { createWriteStream, writeFileSync } from 'node:fs';
import { finished } from 'node:stream/promises';
import { StringDecoder } from 'node:string_decoder';
import path from 'node:path';

const repo = process.cwd();
const stdoutPath = process.env.VODRIP_PREVIEW_TRACE_STDOUT;
const stderrPath = process.env.VODRIP_PREVIEW_TRACE_STDERR;
const resultPath = process.env.VODRIP_PREVIEW_TRACE_RESULT;
if (!stdoutPath || !stderrPath || !resultPath) {
  console.error('preview trace helper missing output paths');
  process.exit(2);
}

const parsePositiveInt = (raw, fallback, maximum) => {
  const value = Number(raw || fallback);
  return Number.isSafeInteger(value) && value > 0 && value <= maximum ? value : fallback;
};
const childTimeoutMs = parsePositiveInt(process.env.VODRIP_TRACE_CHILD_TIMEOUT_MS, 150000, 600000);
const maxLogBytes = 8 * 1024 * 1024;
const stdoutLog = createWriteStream(stdoutPath, { flags: 'wx' });
const stderrLog = createWriteStream(stderrPath, { flags: 'wx' });
const child = spawn(
  process.execPath,
  [path.join(repo, 'scripts', 'verify-live-preview-3s.mjs'), '--url-only'],
  { cwd: repo, env: process.env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] },
);

let stdoutBytes = 0;
let stderrBytes = 0;
let stdoutCapped = false;
let stderrCapped = false;
let timedOut = false;
let spawnError = null;
let budgetJson = null;
let budgetLineCount = 0;
let budgetParseError = null;
let phaseCount = 0;
let lastPhase = null;
let stdoutPending = '';
const stdoutDecoder = new StringDecoder('utf8');

function appendBounded(stream, chunk, state) {
  const allowed = Math.max(0, maxLogBytes - state.bytes);
  if (allowed > 0) stream.write(chunk.subarray(0, allowed));
  state.bytes += chunk.length;
  if (chunk.length > allowed) state.capped = true;
}

function acceptStdoutLine(line) {
  const budgetMatch = /^BUDGET_JSON\s+(\{[^\r\n]*\})\s*$/.exec(line);
  if (budgetMatch) {
    budgetLineCount += 1;
    try { budgetJson = JSON.parse(budgetMatch[1]); }
    catch (error) { budgetParseError = `${error.name}: ${error.message}`; }
    return;
  }
  if (line.startsWith('PREVIEW_E2E_PHASE ')) {
    phaseCount += 1;
    try { lastPhase = JSON.parse(line.slice('PREVIEW_E2E_PHASE '.length)); }
    catch { lastPhase = { phase: 'unparseable-progress' }; }
    process.stdout.write(`${line.slice(0, 1000)}\n`);
  }
}

const stdoutState = { bytes: 0, get capped() { return stdoutCapped; }, set capped(v) { stdoutCapped = v; } };
const stderrState = { bytes: 0, get capped() { return stderrCapped; }, set capped(v) { stderrCapped = v; } };
child.stdout.on('data', (chunk) => {
  appendBounded(stdoutLog, chunk, stdoutState);
  stdoutBytes = stdoutState.bytes;
  stdoutPending += stdoutDecoder.write(chunk);
  let newline = stdoutPending.indexOf('\n');
  while (newline >= 0) {
    acceptStdoutLine(stdoutPending.slice(0, newline).replace(/\r$/, ''));
    stdoutPending = stdoutPending.slice(newline + 1);
    newline = stdoutPending.indexOf('\n');
  }
  if (stdoutPending.length > 1024 * 1024) {
    stdoutPending = '';
    budgetParseError ||= 'verifier stdout line exceeded 1 MiB';
  }
});
child.stderr.on('data', (chunk) => {
  appendBounded(stderrLog, chunk, stderrState);
  stderrBytes = stderrState.bytes;
});
child.on('error', (error) => { spawnError = `${error.name}: ${error.message}`; });

const startedAt = Date.now();
const heartbeat = setInterval(() => {
  const elapsedMs = Date.now() - startedAt;
  process.stdout.write(`PREVIEW_VERIFIER_HEARTBEAT ${JSON.stringify({ elapsed_ms: elapsedMs, last_phase: lastPhase })}\n`);
}, 15000);
const timeout = setTimeout(() => {
  timedOut = true;
  process.stdout.write(`PREVIEW_VERIFIER_TIMEOUT ${JSON.stringify({ timeout_ms: childTimeoutMs, last_phase: lastPhase })}\n`);
  child.kill();
}, childTimeoutMs);

const [exitCode, signal] = await new Promise((resolve) => {
  child.once('close', (code, signalName) => resolve([code, signalName]));
});
clearTimeout(timeout);
clearInterval(heartbeat);
stdoutPending += stdoutDecoder.end();
if (stdoutPending) acceptStdoutLine(stdoutPending.replace(/\r$/, ''));
const stdoutFinished = finished(stdoutLog);
const stderrFinished = finished(stderrLog);
stdoutLog.end();
stderrLog.end();
await Promise.all([stdoutFinished, stderrFinished]);

const result = {
  exit_code: timedOut ? null : exitCode,
  helper_exit_code: timedOut ? 124 : exitCode ?? 1,
  signal,
  budget_line_count: budgetLineCount,
  error: spawnError,
  stdout_bytes: stdoutBytes,
  stderr_bytes: stderrBytes,
  timed_out: timedOut,
  output_capped: stdoutCapped || stderrCapped,
  output_caps: { max_bytes_per_stream: maxLogBytes, stdout_capped: stdoutCapped, stderr_capped: stderrCapped },
  elapsed_ms: Date.now() - startedAt,
  phase_count: phaseCount,
  last_phase: lastPhase,
  budget_json: budgetJson,
  budget_parse_error: budgetParseError,
};
writeFileSync(resultPath, `${JSON.stringify(result, null, 2)}\n`, { encoding: 'utf8', flag: 'wx' });
process.exitCode = timedOut ? 124 : exitCode ?? 1;
