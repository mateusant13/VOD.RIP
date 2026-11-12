/**
 * FACTS — every number with the instrument that produced it and the date.
 *
 * The failure this prevents (measured twice on 2026-10-23): a number quoted
 * from memory, or from a run whose tree no longer exists, then defended. This
 * repo has felt it before — the archive DB was read from a stale orphan and a
 * whole backlog plan was built on 1,161 videos that were not the live archive.
 *
 * So: no number is printed here without its source. Anything this box cannot
 * answer right now prints `unavailable` and a reason — never a guess, never a
 * remembered value. That is the whole point: an unavailable fact is honest, a
 * stale fact is not.
 *
 *   node scripts/facts.mjs
 *   node scripts/facts.mjs --json      (for another tool)
 *
 * Read-only. It opens no browser, writes no DB, and starts nothing.
 */
import { readFileSync, statSync, existsSync } from "node:fs";
import { hiddenExecFileSync } from "./lib/hidden-exec.mjs";

const asJson = process.argv.includes("--json");
const API = process.env.VODRIP_API || "http://127.0.0.1:7897";
const HERE = process.cwd();
const rows = [];
const now = new Date().toISOString();

/** @param {string} label @param {string|number|null} value @param {string} instrument @param {string} [note] */
function fact(label, value, instrument, note) {
  rows.push({ label, value: value === null || value === undefined ? "unavailable" : value, instrument, note: note || "", at: now });
}

async function get(url, timeoutMs) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { signal: ctl.signal });
    return { ok: r.ok, status: r.status, body: await r.text() };
  } finally {
    clearTimeout(t);
  }
}

// --- 1. the governor: the wall clock every latency number is relative to ----
try {
  const w = JSON.parse((await get("http://127.0.0.1:47891/status", 4000)).body);
  const v = (w.projects || []).find((p) => p.id === "vodrip");
  fact("governor.mood", w.mood, "GET :47891/status (Steady Watcher)");
  fact("governor.vodrip_rate", v ? v.rate : null, "GET :47891/status -> projects[vodrip].rate", "percent of one core the governor allows this project");
  fact("governor.advice", w.advice || "", "GET :47891/status");
} catch (e) {
  fact("governor.mood", null, "GET :47891/status", `unreachable: ${String(e.message || e).slice(0, 60)}`);
}

// --- 2. the API: answering latency, measured not remembered ----------------
try {
  const samples = [];
  for (let i = 0; i < 3; i++) {
    const t = Date.now();
    const r = await get(`${API}/api/health`, 15000);
    samples.push({ ms: Date.now() - t, status: r.status });
  }
  fact("api.health_latency_ms", samples.map((s) => s.ms).join(" / "), "3x GET /api/health, wall clock", "a healthy answer is a status line; a stalled 12s+ answer is the 2026-10-23 deaf state");
  fact("api.health_status", samples.map((s) => s.status).join(" / "), "3x GET /api/health");
} catch (e) {
  fact("api.health_latency_ms", null, "3x GET /api/health", `unreachable: ${String(e.message || e).slice(0, 60)}`);
}

// --- 3. the settings payload: the biggest single memory trip --------------
try {
  const r = await get(`${API}/api/settings`, 60000);
  const bytes = Buffer.byteLength(r.body);
  let top = "";
  try {
    const d = JSON.parse(r.body);
    const sizes = Object.entries(d)
      .map(([k, v]) => [Buffer.byteLength(JSON.stringify(v)), k])
      .sort((a, b) => b[0] - a[0]);
    const [n, k] = sizes[0] || [0, "?"];
    top = `${k} ${n} B of ${bytes} B (${((100 * n) / bytes).toFixed(0)}%)`;
  } catch { top = "not JSON"; }
  fact("api.settings_bytes", bytes, "1x GET /api/settings", top);
} catch (e) {
  fact("api.settings_bytes", null, "GET /api/settings", `unreachable: ${String(e.message || e).slice(0, 60)}`);
}

// --- 4. the archive: which file is live, by size and mtime (never by name) --
const candidates = [
  "H:\\VOD.RIP-data\\archive.db",
  `${process.env.APPDATA || ""}\\VOD.RIP\\archive.db`,
  "G:\\VOD.RIP-data\\archive.db",
];
const found = [];
for (const p of candidates) {
  if (p && existsSync(p)) {
    const s = statSync(p);
    found.push({ path: p, mb: +(s.size / 1048576).toFixed(1), mtime: s.mtime.toISOString() });
  }
}
if (found.length) {
  found.sort((a, b) => (a.mtime < b.mtime ? 1 : -1));
  fact("archive.db", `${found[0].mb} MB`, `stat(${found[0].path})`, `newest of ${found.length} candidate file(s); mtime ${found[0].mtime}`);
} else {
  fact("archive.db", null, "stat() of the known candidates", "no candidate exists on this box");
}

// --- 5. the last cold-click measurement, with its own provenance -----------
for (const f of ["tmp/click-settled.json", "tmp/cold-live-warm-transform.json"]) {
  if (!existsSync(f)) continue;
  try {
    const j = JSON.parse(readFileSync(f, "utf8"));
    fact(`click.${f.includes("settled") ? "idle_backend" : "cold_boot"}_ms`, j.click_to_playing_ms,
      `${f} (tmp/probe-cold-click.mjs)`, `label ${j.label}; parsed ${new Date(statSync(f).mtime).toISOString()}`);
  } catch { /* file mid-write */ }
}

// --- 6. the tree the numbers describe -------------------------------------
try {
  const head = hiddenExecFileSync("git", ["-C", HERE, "rev-parse", "--short", "HEAD"], { encoding: "utf8" }).trim();
  const dirty = hiddenExecFileSync("git", ["-C", HERE, "status", "--porcelain=v1"], { encoding: "utf8" }).split("\n").filter(Boolean).length;
  fact("tree.head", head, "git rev-parse --short HEAD", `${dirty} path(s) modified`);
} catch (e) {
  fact("tree.head", null, "git rev-parse", String(e.message || e).slice(0, 60));
}

if (asJson) {
  console.log(JSON.stringify({ at: now, rows }, null, 1));
} else {
  console.log(`FACTS @ ${now}\n`);
  for (const r of rows) {
    console.log(`  ${r.label.padEnd(30)} ${String(r.value).padEnd(28)} ${r.instrument}`);
    if (r.note) console.log(`${"".padEnd(33)}${r.note}`);
  }
  console.log("\n  every line names its instrument; `unavailable` is a fact too.");
}
