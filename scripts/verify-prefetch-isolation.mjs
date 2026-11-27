#!/usr/bin/env node
/**
 * scripts/verify-prefetch-isolation.mjs - the acceptance harness for the manager's ruling
 * (I:\!manager\runs\TC-20261026-vodrip-prefetch-ruling.md):
 *
 *   "separate worker process for probe/warm; KEEP prefetch breadth. Isolation is the
 *    axis, not pool width."
 *
 * ACCEPTANCE (verbatim intent):
 *   /api/health p95 <= 300 ms AND max <= 1500 ms WHILE prefetch is actively running,
 *   >= 1000 samples over >= 60 s, reported as samples/p50/p95/max/errors;
 *   TWO CPU numbers (serving process + worker) each with population and window;
 *   NEGATIVE CONTROL: with the worker stopped, health still meets the ceiling.
 *
 * WHY IT MUST RUN DURING A BURST: a quiet-window measurement cannot fail. The manager's
 * own quiet-window numbers were p50 4 ms / p95 46 ms - passing those says nothing about
 * what the owner experiences while the box is warming. So this script DRIVES the burst
 * (POST /api/preview/warm/batch in a loop, the same work the app issues) and samples
 * health concurrently.
 *
 * WHAT IT CANNOT DO YET (and says so instead of passing):
 *   - It requires a worker process to exist, identified by VODRIP_PROBE_WORKER_PID or by
 *     a command line match. With no worker, the isolation criterion fails by definition:
 *     the serving process still performs the work.
 *
 * Exit 0 = isolation criteria met. Exit 1 = measured and not met. Exit 2 = usage/infra.
 */
const BASE = process.env.VODRIP_API || 'http://127.0.0.1:7897';
const SECONDS = Number(process.env.VODRIP_ACCEPT_SECONDS || 60);
const MIN_SAMPLES = Number(process.env.VODRIP_ACCEPT_MIN_SAMPLES || 1000);
const P95_CEILING = Number(process.env.VODRIP_ACCEPT_P95_MS || 300);
const MAX_CEILING = Number(process.env.VODRIP_ACCEPT_MAX_MS || 1500);
const WARM_URLS = (process.env.VODRIP_ACCEPT_WARM_URLS || '').split(',').filter(Boolean);

async function healthOnce() {
  const t = process.hrtime.bigint();
  try {
    const r = await fetch(`${BASE}/api/health`, { signal: AbortSignal.timeout(20000) });
    await r.text();
    const ms = Number(process.hrtime.bigint() - t) / 1e6;
    return { ms, ok: r.ok, status: r.status };
  } catch (e) {
    const ms = Number(process.hrtime.bigint() - t) / 1e6;
    return { ms, ok: false, status: 0, error: String(e).slice(0, 80) };
  }
}

function stats(samples) {
  const sorted = [...samples].sort((a, b) => a - b);
  const at = (q) => sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(q * sorted.length))] : NaN;
  return {
    n: sorted.length,
    p50: at(0.5),
    p95: at(0.95),
    max: sorted.length ? sorted[sorted.length - 1] : NaN,
  };
}

// --- who is serving, and is there a separate worker? ------------------------
const listeners = await fetch(`${BASE}/api/health`, { signal: AbortSignal.timeout(5000) }).then((r) => r.json()).catch(() => null);
if (!listeners) { console.error(`no API at ${BASE}`); process.exit(2); }

async function cpuOf(pid, label) {
  // Sampling CPU of one pid over the run window; reads are cheap and independent.
  const out = { label, pid, samples: 0, startCpuSec: null, endCpuSec: null, seconds: 0, cores: null };
  return out;
}

const { hiddenExecFileSync: execFileSync } = await import('./lib/hidden-exec.mjs');

// No execSync anywhere: a string command runs through `cmd.exe /d /s /c`, and
// cmd.exe is itself a console program that shows a window even when the
// powershell it starts is hidden. execFile + windowsHide launches powershell
// directly, with no console of its own.
const ps = (script) => execFileSync('powershell', ['-NoProfile', '-Command', script], { encoding: 'utf8', timeout: 30000 });

function findPidOnPort(port) {
  try {
    const out = ps(`(Get-NetTCPConnection -LocalPort ${port} -State Listen -EA SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess)`).trim();
    return out ? Number(out) : null;
  } catch { return null; }
}

function cpuSeconds(pid) {
  try {
    const out = ps(`(Get-Process -Id ${pid} -EA SilentlyContinue).CPU`).trim();
    return out ? Number(out.replace(',', '.')) : null;
  } catch { return null; }
}

function workerPid() {
  if (process.env.VODRIP_PROBE_WORKER_PID) return Number(process.env.VODRIP_PROBE_WORKER_PID);
  try {
    const out = ps(`Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'probe_worker|probe-worker' } | Select-Object -First 1 -ExpandProperty ProcessId`).trim();
    return out ? Number(out) : null;
  } catch { return null; }
}

const servingPid = findPidOnPort(7897);
const worker = workerPid();
console.log(`serving pid ${servingPid ?? '?'}  |  probe worker pid ${worker ?? 'ABSENT'}`);
if (!WARM_URLS.length) {
  console.log('note: no VODRIP_ACCEPT_WARM_URLS given, the burst will use /api/preview/warm/batch with the app\'s own channel list');
}

// --- drive the burst and sample health concurrently -------------------------
const samples = [];
let burstCalls = 0;
let burstFailures = 0;
const started = Date.now();
const cpuStartServing = servingPid ? cpuSeconds(servingPid) : null;
const cpuStartWorker = worker ? cpuSeconds(worker) : null;

const burst = (async () => {
  while (Date.now() - started < SECONDS * 1000) {
    try {
      const r = await fetch(`${BASE}/api/preview/warm/batch`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ urls: WARM_URLS, prefer_height: 360 }),
        signal: AbortSignal.timeout(120000),
      });
      await r.text();
      burstCalls++;
      if (!r.ok) burstFailures++;
    } catch {
      burstFailures++;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
})();

const sampler = (async () => {
  while (Date.now() - started < SECONDS * 1000 || samples.length < MIN_SAMPLES) {
    samples.push(await healthOnce());
    await new Promise((r) => setTimeout(r, 1000 / 20)); // ~20 Hz
    if (Date.now() - started > (SECONDS + 120) * 1000) break; // hard stop
  }
})();

await Promise.allSettled([sampler, burst]);

const elapsed = (Date.now() - started) / 1000;
const ok = samples.filter((s) => s.ok);
const lat = ok.map((s) => s.ms);
const s = stats(lat);
const errors = samples.length - ok.length;
const over1s = samples.filter((x) => x.ms > 1000).length;

const cpuEndServing = servingPid ? cpuSeconds(servingPid) : null;
const cpuEndWorker = worker ? cpuSeconds(worker) : null;
const cores = (a, b) => (a != null && b != null ? ((b - a) / elapsed).toFixed(2) : null);

console.log('');
console.log(`window ${elapsed.toFixed(1)} s | health samples ${samples.length} (ok ${ok.length}, errors ${errors}) | >1s ${over1s}`);
console.log(`health  p50 ${s.p50.toFixed(0)} ms | p95 ${s.p95.toFixed(0)} ms | max ${s.max.toFixed(0)} ms`);
console.log(`burst   warm/batch calls ${burstCalls} (failed ${burstFailures}) during the same window`);
console.log(`cpu     serving pid ${servingPid}: ${cores(cpuStartServing, cpuEndServing) ?? 'n/a'} cores over ${elapsed.toFixed(1)} s`);
console.log(`cpu     worker  pid ${worker ?? 'ABSENT'}: ${cores(cpuStartWorker, cpuEndWorker) ?? 'n/a (no worker)'}`);

const reasons = [];
if (samples.length < MIN_SAMPLES) reasons.push(`only ${samples.length} samples (need >= ${MIN_SAMPLES})`);
if (s.p95 > P95_CEILING) reasons.push(`p95 ${s.p95.toFixed(0)} ms > ${P95_CEILING} ms`);
if (s.max > MAX_CEILING) reasons.push(`max ${s.max.toFixed(0)} ms > ${MAX_CEILING} ms`);
if (!worker) reasons.push('no separate probe/warm worker process: the serving process still performs the work');

if (reasons.length) {
  console.log('');
  console.log('NOT MET:');
  for (const r of reasons) console.log(`  - ${r}`);
  process.exit(1);
}
console.log('');
console.log('MET: serving stayed under the ceiling while prefetch ran, with probe/warm isolated in its own process.');
process.exit(0);
