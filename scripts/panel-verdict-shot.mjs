#!/usr/bin/env node
/**
 * RENDERED PROOF of the per-span verdict control, on the real component.
 *
 *   node scripts/panel-verdict-shot.mjs   →   tmp/panel-verdict.png
 *
 * A vitest arm proves the DOM contract; it cannot prove the control is legible
 * inside the 280x140 panel the owner actually clicks, nor that the row still
 * fits cut + keep + reject at that width. This serves the REAL `VodHeatmap.tsx`
 * through a bare Vite (react + tailwind, no project config, so no API boot
 * gate) with `fetch` stubbed for every route the component reads — the
 * responses are the real envelopes, so the panel is painted by the component's
 * own effects, not by a mock component. Then it screenshots the
 * `[data-moment-panel]` element only.
 *
 * It also asserts the row has EXACTLY ONE `button[data-action]` and that it is
 * cut/restore: `scripts/verify-control-panel.mjs` resolves that selector as THE
 * cut control, so a second `data-action` in the row breaks that gate in
 * Playwright strict mode (measured 2026-11-27, VERDICT FAIL 2/9). The verdict
 * buttons therefore carry `data-verdict-action`.
 *
 * Verdicts are hydrated from `GET .../moments` (`verdicts`), so the shot covers
 * both the count and the per-row `data-verdict` state without a click.
 */
import { mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { launchAppBrowser } from './lib/launchAppBrowser.mjs';

const ROOT = process.cwd();
const FIXTURES = join(ROOT, 'tmp', 'panel-verdict-fixture');
const SHOT = join(ROOT, 'tmp', 'panel-verdict.png');
const PORT = 5391;

const SPANS = [
  { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'], title: '0:30 baleia' },
  { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'], title: '2:00 girafa' },
  { start_sec: 240, end_sec: 320, duration_sec: 80, score: 2.7, reasons: ['fear'], title: '4:00 meteoro' },
];
const VERDICTS = [
  { start_sec: 120, end_sec: 180, verdict: 'reject' },
  { start_sec: 240, end_sec: 320, verdict: 'reject' },
  { start_sec: 30, end_sec: 90, verdict: 'keep' },
];
/** The span whose reject the stub refuses (local-only fallback arm). It is
 *  the one carrying `keep`, so the arm also flips a verdict, not just a tone. */
const REFUSED_SEC = 30;

const HEATMAP = {
  platform: 'twitch', video_id: 'shot', bucket_sec: 10, total_rows: 900,
  duration_sec: 400, baseline_per_min: 12, backfill: 'done',
  curve: [5, 40, 90, 60, 30, 12], buckets: [
    { t: 0, n: 5, u: 4 }, { t: 10, n: 40, u: 30 }, { t: 20, n: 90, u: 70 },
    { t: 30, n: 60, u: 50 }, { t: 40, n: 30, u: 25 }, { t: 50, n: 12, u: 9 },
  ], moments: [],
  sources: [{ platform: 'twitch', video_id: 'shot' }], by_platform: { twitch: 900 },
};

const FIXTURE_HTML = `<!doctype html>
<html><head><meta charset="utf-8" /></head>
<body><div id="stage"></div><script type="module" src="./main.tsx"></script></body></html>
`;

const FIXTURE_TSX = `import '../../src/index.css';
import { createRoot } from 'react-dom/client';
import VodHeatmap from '../../src/components/VodHeatmap';

const ANSWERS: [string, unknown][] = [
  ['/verdict', {}],
  ['/dropped', { summary: { covered_pct: 62, dropped_sec: 742 } }],
  ['/api/preview/moments/', { spans: ${JSON.stringify(SPANS)}, verdicts: ${JSON.stringify(VERDICTS)} }],
  ['/chat?', { messages: [] }],
  ['/api/preview/heatmap/', ${JSON.stringify(HEATMAP)}],
];
window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = String(input);
  if (init?.method === 'POST' && url.includes('/verdict')) {
    // The failure arm: the route refuses a REJECT on the 240 s span, so that
    // label must read unsaved instead of looking stored. The follow-up
    // unset is accepted, which is how the panel gets back to a clean state.
    const body = JSON.parse(String(init.body || '{}'));
    if (body.start_sec === ${REFUSED_SEC} && body.verdict === 'reject') {
      return new Response('{"detail":"route unavailable"}', { status: 503 });
    }
  }
  const hit = ANSWERS.find(([needle]) => url.includes(needle));
  return new Response(JSON.stringify(hit ? hit[1] : {}), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}) as typeof window.fetch;

createRoot(document.getElementById('stage')!).render(
  <div style={{ position: 'relative', width: 900, height: 260 }}>
    <VodHeatmap platform="twitch" videoId="shot" durationSec={400} height={14} />
  </div>,
);
`;

mkdirSync(FIXTURES, { recursive: true });
mkdirSync(join(ROOT, 'tmp'), { recursive: true });
writeFileSync(join(FIXTURES, 'index.html'), FIXTURE_HTML);
writeFileSync(join(FIXTURES, 'main.tsx'), FIXTURE_TSX);

let server;
let browser;
let code = 1;
try {
  // Root IS the fixture directory: `launchAppBrowser` navigates to `/`, and
  // booting the real App there would need the API on :7897 for no gain. The
  // fixture still imports the real `src/` modules, hence `fs.allow`.
  server = await createServer({
    configFile: false,
    root: FIXTURES,
    plugins: [react(), tailwindcss()],
    server: { port: PORT, strictPort: true, host: '127.0.0.1', fs: { allow: [ROOT] } },
    logLevel: 'warn',
  });
  await server.listen();
  browser = await launchAppBrowser({ port: String(PORT) });
  const { page } = browser;
  const panel = page.locator('[data-moment-panel]');
  await panel.waitFor({ state: 'visible', timeout: 15000 });
  // The verdicts come from the GET answer; wait for the count to prove the
  // panel read them instead of racing the effect.
  await page.locator('[data-verdict-count]', { hasText: 'descartados 2' }).waitFor({ timeout: 10000 });
  const rows = await page.locator('[data-moment-span][data-verdict="reject"]').count();
  if (rows !== 2) throw new Error(`expected 2 rejected rows, saw ${rows}`);
  const actionCounts = await page.locator('[data-moment-span]').evaluateAll(
    (rows) => rows.map((row) => row.querySelectorAll('button[data-action]').length),
  );
  const multi = actionCounts.filter((n) => n !== 1).length;
  if (multi) throw new Error(`${multi} row(s) do not carry exactly one button[data-action]`);
  const firstAction = await page.locator('[data-moment-span] button[data-action]').first()
    .getAttribute('data-action');
  if (firstAction !== 'cut' && firstAction !== 'restore') {
    throw new Error(`row's data-action is "${firstAction}", verify-control-panel needs cut/restore`);
  }
  // The failure arm, through the real handler: a rejected label the route
  // refuses must stay visible as `descartado (não salvo)`. The screenshot is
  // taken HERE, so the png proves the fallback is not merely a test assertion.
  const refusedRow = page.locator(`[data-moment-span][data-start-sec="${REFUSED_SEC}"]`);
  await refusedRow.locator('button[data-verdict-action="reject"]').click();
  const unsaved = refusedRow.locator('[data-verdict-unsaved]');
  await unsaved.waitFor({ timeout: 10000 });
  const unsavedText = (await unsaved.textContent())?.trim();
  if (unsavedText !== 'descartado (não salvo)') throw new Error(`unsaved label reads "${unsavedText}"`);
  if (await refusedRow.getAttribute('data-verdict-saved') !== 'false') {
    throw new Error('refused reject is reported as saved');
  }
  // Geometry, not eyes: the png is 280 px wide and the vision read of a
  // 10 px glyph is not evidence. Every row's keep/reject must sit inside the
  // panel and on the row's control line, and the label must be BELOW them.
  const geom = await page.evaluate(() => {
    const panelEl = document.querySelector('[data-moment-panel]');
    const panelBox = panelEl.getBoundingClientRect();
    const toLocal = (el) => {
      const r = el.getBoundingClientRect();
      return {
        left: Math.round(r.left - panelBox.left), right: Math.round(r.right - panelBox.left),
        top: Math.round(r.top - panelBox.top), bottom: Math.round(r.bottom - panelBox.top),
      };
    };
    return {
      panel: { width: Math.round(panelBox.width), height: Math.round(panelBox.height) },
      rows: Array.from(document.querySelectorAll('[data-moment-span]')).map((row) => {
        const q = (sel) => row.querySelector(sel);
        const at = (sel) => (q(sel) ? toLocal(q(sel)) : null);
        return {
          start: row.getAttribute('data-start-sec'),
          cut: at('button[data-action="cut"], button[data-action="restore"]'),
          keep: at('button[data-verdict-action="keep"]'),
          reject: at('button[data-verdict-action="reject"]'),
          unsaved: at('[data-verdict-unsaved]'),
        };
      }),
    };
  });
  console.log(`LAYOUT ${JSON.stringify(geom)}`);
  const bad = [];
  for (const row of geom.rows) {
    const label = `row ${row.start}`;
    if (!row.keep || !row.reject || !row.cut) { bad.push(`${label}: a control is missing`); continue; }
    if (row.keep.right > geom.panel.width) bad.push(`${label}: keep overflows the panel (${row.keep.right} > ${geom.panel.width})`);
    if (row.reject.right > geom.panel.width) bad.push(`${label}: reject overflows the panel (${row.reject.right} > ${geom.panel.width})`);
    if (Math.abs(row.keep.top - row.cut.top) > 2) bad.push(`${label}: keep left the control line (${row.keep.top} vs ${row.cut.top})`);
    if (Math.abs(row.reject.top - row.cut.top) > 2) bad.push(`${label}: reject left the control line (${row.reject.top} vs ${row.cut.top})`);
    if (row.unsaved && row.unsaved.top < row.reject.bottom - 1) {
      bad.push(`${label}: unsaved label shares the control line`);
    }
  }
  if (bad.length) throw new Error(`layout: ${bad.join('; ')}`);
  await panel.screenshot({ path: SHOT });
  // Clearing it is accepted by the stub, and the row must go clean again.
  await refusedRow.locator('button[data-verdict-action="reject"]').click();
  await unsaved.waitFor({ state: 'detached', timeout: 10000 });
  await page.locator('[data-verdict-count]', { hasText: 'descartados 2' }).waitFor({ timeout: 10000 });
  console.log(
    `PASS panel-verdict: ${SHOT} (descartados 2, ${rows} rows data-verdict=reject, `
    + `first action cut, refused POST showed "${unsavedText}", cleared after unset)`,
  );
  code = 0;
} catch (err) {
  console.error(`FAIL panel-verdict: ${err && err.message ? err.message : err}`);
} finally {
  if (browser) await browser.browser.close();
  if (server) await server.close();
  rmSync(FIXTURES, { recursive: true, force: true });
}
process.exit(code);
