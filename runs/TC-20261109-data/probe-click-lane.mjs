/**
 * WHICH REQUEST DOES THE CLICK ACTUALLY MAKE, AND HOW LATE?
 *
 * Settles two open items in one pass, without a gate run:
 *   1. does the element the gate clicks reach `startEarlyPreviewSession`
 *      (`performance.mark('preview-early-session')` + `window.__previewEarlyTiming`)?
 *   2. is the popup's claim key the same string the row stored
 *      (`_earlySessions` is keyed on `url.trim()`; the popup asks `vod.url`)?
 *
 * Also prints the pointerdown -> first `/api/preview/` request gap, which the
 * gate cannot show (its clock starts before Playwright's own click dispatch).
 *
 *   pythonw.exe scripts/hidden-node.py runs/TC-20261109-data/probe-click-lane.mjs
 */
import { launchAppBrowser, dismissOverlays } from '../../scripts/lib/launchAppBrowser.mjs';

const CHANNEL = process.env.VODRIP_CHANNEL || 'ch_mrafykd6';

const { browser, page } = await launchAppBrowser();
const requests = [];
page.on('request', (req) => {
  const url = req.url();
  if (url.includes('/api/preview/')) {
    requests.push({ at: Date.now(), method: req.method(), path: url.replace(/^https?:\/\/[^/]+/, '') });
  }
});

try {
  // The onboarding modal renders AFTER the settings fetch, so dismissing at
  // `commit` finds nothing and the dialog then blocks CANAIS for 25 s.
  await page.waitForTimeout(2500);
  for (let i = 0; i < 8; i++) {
    await dismissOverlays(page);
    const overlay = page.locator('div.fixed.inset-0').first();
    if ((await overlay.count()) === 0) break;
    const save = overlay.locator('button').filter({
      hasText: /salvar|continuar|save|continue|tudo|essencial|começar|comecar|iniciar/i,
    }).first();
    if ((await save.count()) > 0) await save.click({ timeout: 3000 }).catch(() => {});
    else await page.keyboard.press('Escape').catch(() => {});
    await page.waitForTimeout(400);
  }
  console.log('modal cleared:', (await page.locator('div.fixed.inset-0').count()) === 0);
  await page.locator('button', { hasText: /CANAIS/i }).first().click({ timeout: 25000 });
  await page.waitForTimeout(1500);
  const channelRow = page.locator(`[data-channel-row][data-channel-id="${CHANNEL}"] >> div[role=button]`).first();
  await channelRow.scrollIntoViewIfNeeded({ timeout: 15000 });
  await channelRow.click({ timeout: 15000 });
  const rows = page.locator('[data-vod-row]');
  for (let i = 0; i < 90; i++) {
    if ((await rows.count()) > 0) break;
    await page.waitForTimeout(400);
  }

  const candidates = await page.evaluate(() => [...document.querySelectorAll('[data-vod-row]')]
    .map((row, i) => ({
      i,
      platform: (row.getAttribute('data-vod-platform') || '').toLowerCase(),
      warm: row.getAttribute('data-youtube-warm') || '',
      buttons: [...row.querySelectorAll('button')].map((b) => (b.textContent || '').trim().slice(0, 24)),
    }))
    .filter((r) => r.platform === 'youtube' && r.warm));
  console.log('youtube warm rows:', JSON.stringify(candidates.slice(0, 4), null, 1));

  const target = candidates.find((r) => r.warm.includes(process.env.VODRIP_VIDEO || 'wqjecNJPAnU'))
    || candidates[0];
  if (!target) throw new Error('no YouTube warm row on this channel');
  const row = rows.nth(target.i);
  const previewBtn = row.locator('button', { hasText: /preview/i }).first();
  console.log('button count on row:', await row.locator('button').count(),
    '| first preview text:', JSON.stringify(await previewBtn.textContent()));

  // The gate's own judged number: click clock -> the preview element paints
  // (readyState >= 2 and time actually moving). Polled in-page every 20 ms.
  await page.evaluate(() => {
    window.__frameT = null;
    const t0 = performance.now();
    const iv = setInterval(() => {
      const vids = [...document.querySelectorAll('video')];
      const v = vids.find((x) => x.readyState >= 2 && x.currentTime > 0.05);
      if (v) { window.__frameT = Math.round(performance.now() - t0); clearInterval(iv); }
    }, 20);
    setTimeout(() => clearInterval(iv), 8000);
  });

  requests.length = 0;
  await previewBtn.hover({ timeout: 10000 });
  await page.waitForTimeout(400);
  const beforeClick = requests.map((r) => `${r.method} ${r.path.split('?')[0]}`);
  console.log('requests on HOVER only:', JSON.stringify(beforeClick));

  requests.length = 0;
  await previewBtn.click({ timeout: 20000 });
  await page.waitForTimeout(2500);

  const timing = await page.evaluate(() => window.__previewEarlyTiming ?? null);
  const frameMs = await page.evaluate(() => window.__frameT ?? null);
  const marks = await page.evaluate(() => performance.getEntriesByName('preview-early-session')
    .map((m) => Math.round(m.startTime)));
  const resources = await page.evaluate(() => performance.getEntriesByType('resource')
    .filter((e) => e.name.includes('/api/preview/'))
    .map((e) => ({
      path: e.name.replace(location.origin, '').split('?')[0],
      start: Math.round(e.startTime),
      dur: Math.round(e.duration),
      status: e.responseStatus ?? 0,
    })));

  console.log('\n--- RESULT ---');
  console.log('mark count:', marks.length, marks);
  console.log('__previewEarlyTiming:', JSON.stringify(timing));
  console.log('requests after click:', JSON.stringify(requests.map((r) => `${r.method} ${r.path.split('?')[0]}`)));
  console.log('resource entries:', JSON.stringify(resources));
  const sessionPost = resources.find((r) => r.path === '/api/preview/session');
  const warmGet = resources.find((r) => r.path === '/api/preview/warm/status');
  console.log('\nVERDICT:');
  console.log('  reached startEarlyPreviewSession :', marks.length > 0 ? 'YES' : 'NO');
  console.log('  lane                             :', timing?.lane ?? 'unknown');
  console.log('  pointerdown->first request (ms)  :', timing?.gap ?? 'n/a', timing?.name ?? '');
  console.log('  FRAME (click->paint, ms)         :', frameMs ?? 'none');
  console.log('  warm GET made                    :', warmGet ? `yes @${warmGet.start} ${warmGet.dur}ms` : 'no');
  console.log('  session POST made                :', sessionPost ? `yes @${sessionPost.start} ${sessionPost.dur}ms` : 'no');
} finally {
  await browser.close();
}
