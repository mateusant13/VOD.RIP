#!/usr/bin/env node
/**
 * PLATFORM MATRIX — run `verify-live-preview-3s.mjs` once per pinned target and
 * print one table of Enter→frame numbers across platforms.
 *
 * The owner's contract is "previews of ANYTHING, even livestreams, in under 3 s",
 * and the standing falsifier only exercises whatever the strip happens to put in
 * front of it. This runner is the coverage audit: each target is measured with
 * the SAME falsifier (same browser, same limit, same assertion), so a number in
 * this table is directly comparable to a number in the standing gate.
 *
 * The pins are ARGUMENTS, never baked in: a VOD URL rots and re-hardcoding one
 * after every rotation is how a matrix becomes decorative.
 *
 *   node scripts/verify-preview-platform-matrix.mjs \
 *     --live=lubu \
 *     --url=https://kick.com/<slug>/videos/<uuid> \
 *     --url=https://www.youtube.com/watch?v=<id>
 *
 * `--live=<channel>` pins the live strip tile (VODRIP_PIN_LIVE).
 * `--url=<url>` pastes that URL into the URL card (VODRIP_URL_PIN). One `--url`
 * is one launch; a comma-separated `--url=a,b,c` is ONE launch measuring three
 * pins (`url:card`, `url:card:2`, `url:card:3`), which is what keeps the matrix
 * from fanning out one Chrome per pin — measured as the STUTTER source, DM
 * a77dc140.
 *
 * Exit 0 only when every measured arm is under the limit; 1 otherwise.
 */
// `spawnSync` straight from node:child_process leaves `windowsHide` FALSE, so
// this runner's child (a console image) painted its own window for the whole
// matrix. `scripts/lib/hidden-exec.mjs` is the one place that sets the flag —
// measured 2026-11-09 by the audit that found this call site while every other
// spawn in `scripts/` already went through the helper.
import { hiddenSpawnSync } from './lib/hidden-exec.mjs';
import path from 'node:path';

const FALSIFIER = path.join('scripts', 'verify-live-preview-3s.mjs');
const LIMIT_MS = Number(process.env.VODRIP_PREVIEW_LIMIT_MS || 3000);

const targets = [];
for (const arg of process.argv.slice(2)) {
  const m = arg.match(/^--(live|url)=(.+)$/);
  if (!m) {
    console.error(`unrecognised argument: ${arg}`);
    console.error('usage: --live=<channel> | --url=<url>   (repeatable)');
    process.exit(2);
  }
  targets.push({ kind: m[1], target: m[2].trim() });
}
if (targets.length === 0) {
  console.error('usage: node scripts/verify-preview-platform-matrix.mjs --live=<channel> --url=<url> ...');
  process.exit(2);
}

/** Arms the falsifier prints as `<arm> <value> ms ...` in its summary block. */
const ARM_LINE = /^(startup|live#\d+(?::hold)?|vod|url:card(?::\d+)?)\s+(\d+)\s*ms\s+(.*)$/;

function parseArms(stdout) {
  const arms = [];
  for (const raw of stdout.split(/\r?\n/)) {
    const m = raw.trim().match(ARM_LINE);
    if (!m) continue;
    // `:hold` is an observation window, not a first-frame budget.
    if (m[1].endsWith(':hold')) continue;
    arms.push({ arm: m[1], value: Number(m[2]), note: m[3].trim() });
  }
  return arms;
}

const rows = [];
let overLimit = 0;

for (const { kind, target } of targets) {
  const env = { ...process.env };
  if (kind === 'live') env.VODRIP_PIN_LIVE = target;
  else env.VODRIP_URL_PIN = target;

  const label = kind === 'live' ? `live:${target}` : `url:${target.slice(0, 48)}`;
  process.stderr.write(`\n=== ${label} ===\n`);

  const run = hiddenSpawnSync(process.execPath, [FALSIFIER], {
    env,
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
  });
  const out = `${run.stdout || ''}${run.stderr || ''}`;
  const arms = parseArms(out);

  if (arms.length === 0) {
    // An arm that never printed is a MEASUREMENT failure, and reporting it as a
    // bare "NO ARM REPORTED" is what made three cells read `n/a FAIL` in one run
    // while each one passed when pinned alone (measured 2026-11-15: kick clip
    // 2255 ms PASS, alone). The reason lives in the child's own output and its
    // exit status; carrying it turns a mystery into a fact.
    const tail = out.trim().split(/\r?\n/).filter(Boolean).slice(-3).join(' | ');
    rows.push({
      label,
      arm: '—',
      value: null,
      note: `NO ARM REPORTED (child exit ${run.status ?? 'signal'}: ${(tail || 'no output').slice(0, 220)})`,
      ok: false,
    });
    overLimit += 1;
    continue;
  }

  // The arms this target is ABOUT: the pinned live tiles, or the pasted URL
  // card(s). A comma-separated pin list makes the falsifier print
  // `url:card`, `url:card:2`, ... in ONE launch — filtering for the bare
  // label dropped pins 2..N from the budget entirely (review 2026-11-08).
  const own = kind === 'live'
    ? arms.filter((a) => a.arm.startsWith('live#'))
    : arms.filter((a) => a.arm === 'url:card' || a.arm.startsWith('url:card:'));

  // DEDUPE. The falsifier prints every arm twice - once in its `<arm> <ms> ms
  // <note>` summary block and once in its verdict block - so the same
  // measurement was counted as two rows and "(N measured arm(s))" was double
  // the truth (measured 2026-11-09: 5 unique arms printed as 10).
  const unique = [];
  const seenArm = new Set();
  for (const a of own.length ? own : arms) {
    if (seenArm.has(a.arm)) continue;
    seenArm.add(a.arm);
    unique.push(a);
  }

  // A PIN THAT NEVER PRINTED AN ARM MUST FAIL THE RUN. Measured 2026-11-09:
  // `--url=twitch-vod,kick-vod,youtube-live,twitch-clip` printed `url:card`,
  // `url:card:2` and `url:card:4` and NO `url:card:3` - the YouTube live pin -
  // yet the run ended `VERDICT: PASS - every measured platform arm is under
  // 3000 ms`, because a missing arm was simply not in the list. One launch
  // carries all pins, so the expected count is the pin count.
  if (kind === 'url') {
    const pins = target.split(',').map((p) => p.trim()).filter(Boolean);
    const expected = pins.map((_, i) => (i === 0 ? 'url:card' : `url:card:${i + 1}`));
    const missing = expected.filter((a) => !unique.some((u) => u.arm === a));
    for (const a of missing) {
      const idx = expected.indexOf(a);
      rows.push({
        label,
        arm: a,
        value: null,
        note: `NO ARM REPORTED for pin ${idx + 1}: ${pins[idx]}`,
        ok: false,
      });
      overLimit += 1;
    }
  }

  const measured = unique;
  for (const a of measured) {
    const ok = a.value < LIMIT_MS;
    if (!ok) overLimit += 1;
    rows.push({ label, arm: a.arm, value: a.value, note: a.note, ok });
  }
}

const head = ['target', 'arm', 'ms', 'verdict', 'detail'];
const widths = head.map((h, i) => Math.max(h.length, ...rows.map((r) => String(rowCell(r, i)).length)));
function rowCell(r, i) {
  switch (i) {
    case 0: return r.label;
    case 1: return r.arm;
    case 2: return r.value === null ? 'n/a' : String(r.value);
    case 3: return r.ok ? 'PASS' : 'FAIL';
    default: return r.note;
  }
}
const line = (cells) => cells.map((c, i) => c.padEnd(widths[i])).join('  ').trimEnd();

console.log(`\nPLATFORM MATRIX  limit ${LIMIT_MS} ms  (${rows.length} measured arm(s))`);
console.log(line(head));
console.log(line(widths.map((w) => '-'.repeat(w))));
for (const r of rows) console.log(line(head.map((_, i) => rowCell(r, i))));

const failed = rows.filter((r) => !r.ok);
console.log(
  failed.length === 0
    ? `\nVERDICT: PASS - every measured platform arm is under ${LIMIT_MS} ms`
    : `\nVERDICT: FAIL - ${failed.length} arm(s) at or over ${LIMIT_MS} ms: ${failed.map((r) => `${r.label}/${r.arm}=${r.value}`).join(', ')}`,
);
process.exit(failed.length === 0 ? 0 : 1);
