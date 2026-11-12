/**
 * WHERE DOES THE WARM WAVE DIE?  (instrument, not a gate)
 *
 * Drives the real app headless and records every hop of the warm chain:
 *   1. planner: the module's own `[warm-scope]` console marker + `__vodripWarmScope`
 *   2. request: every POST the page sends to /api/preview/warm*
 *   3. server:   the response body of each POST (`warmed`/`skipped`)
 *   4. disk:     heads under H:/VOD.RIP-data/kd_preview/vod_head, before/after
 *
 * Usage: node scripts/probe-warm-wave-hops.mjs [--wait 60000]
 */
import fs from 'node:fs';
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';

const HEAD_DIR = 'H:/VOD.RIP-data/kd_preview/vod_head';
const argv = process.argv.slice(2);
const arg = (n, d) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 ? argv[i + 1] : d;
};
const waitMs = Number(arg('wait', 60000));

function heads() {
  const rows = fs.readdirSync(HEAD_DIR).filter((f) => f.endsWith('.bin'));
  const byPlat = {};
  for (const f of rows) {
    const p = f.split('_')[0];
    byPlat[p] = (byPlat[p] ?? 0) + 1;
  }
  return { total: rows.length, byPlat, ids: new Set(rows.map((f) => f.replace(/_\d+\.bin$/, ''))) };
}

const before = heads();
console.log('HOP0 disk before:', before.total, JSON.stringify(before.byPlat));

const { browser, page } = await launchAppBrowser({ port: '5173' });
const consoleLines = [];
const posted = [];
const responses = [];
page.on('console', (m) => {
  const t = m.text();
  if (t.includes('[warm-scope]')) consoleLines.push(t);
});
page.on('request', (r) => {
  if (r.url().includes('/api/preview/warm')) posted.push({ url: r.url(), method: r.method(), body: r.postData() });
});
page.on('response', async (r) => {
  if (!r.url().includes('/api/preview/warm')) return;
  let body = '';
  try { body = (await r.text()).slice(0, 3000); } catch { body = '<unreadable>'; }
  responses.push({ url: r.url(), status: r.status(), body });
});

await page.waitForTimeout(4000);
await dismissOverlays(page);
const tabBtn = page.getByRole('button', { name: /CANAIS|CHANNELS/i }).first();
const tabCount = await tabBtn.count();
if (tabCount) await tabBtn.click({ timeout: 8000 }).catch((e) => console.log('tab click failed', String(e).slice(0, 120)));
else console.log('tab button not found');
await page.waitForTimeout(waitMs);

const scope = await page.evaluate(() => globalThis.__vodripWarmScope ?? null);
const after = heads();

console.log('HOP1 planner marker lines:', consoleLines.length);
for (const l of consoleLines) console.log('  MARKER', l.slice(0, 1500));
console.log('HOP1b window.__vodripWarmScope:', JSON.stringify(scope));
console.log('HOP2 requests to /api/preview/warm*:', posted.length);
for (const p of posted) console.log('  REQ', p.method, p.url, (p.body ?? '').slice(0, 800));
console.log('HOP3 responses:', responses.length);
for (const r of responses) console.log('  RES', r.status, r.url, r.body.slice(0, 900));
console.log('HOP4 disk after:', after.total, JSON.stringify(after.byPlat));
const newIds = [...after.ids].filter((i) => !before.ids.has(i));
console.log('HOP4 new heads:', newIds.length, newIds.join(', ').slice(0, 2000));
await browser.close();
