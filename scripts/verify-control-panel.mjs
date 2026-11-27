#!/usr/bin/env node
/**
 * CONTROL-PANEL PROOF — real rendered evidence, on the BUILT app the owner
 * clicks, that the moments/heatmap panel is wired to the live detector route.
 *
 *   node scripts/verify-control-panel.mjs
 *
 * The five claims below are read from the DOM, never from source or a fixture:
 * the panel mounts, a span title matches /^\d+:\d{2}/, cut/restore is clickable,
 * clicking it flips the row's rendered state both ways, and a rendered title
 * appears verbatim in GET /api/preview/moments/twitch/twitch-live-cellbit-1795289737000.
 *
 * The built UI's Twitch URL parser accepts digits only, so a synthetic watchdog
 * id cannot be typed into the URL box. This gate overrides exactly TWO fields
 * of the REAL /api/info/video answer (`id` -> the live capture id, `platform`
 * -> twitch) via a Playwright route; playback uses a real Kick VOD so the
 * preview stays open. Every panel row still comes from the unmodified moments
 * route and is read from the rendered DOM.
 * Exit 1 if any claim fails. Screenshot: tmp/panel-proof.png.
 */
import { mkdirSync, statSync } from 'node:fs';
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';

const APP_PORT = '7897';
const APP = `http://127.0.0.1:${APP_PORT}`;
const PLATFORM = 'twitch';
const VIDEO_ID = 'twitch-live-cellbit-1795289737000';
/** Playable host VOD: the panel's own data comes from the target live capture. */
const HOST_URL = 'https://kick.com/titiltei/videos/5a6b95ea-c9f1-4162-99ef-751aaeaf6ee7';
const MOMENTS_URL = `${APP}/api/preview/moments/${PLATFORM}/${VIDEO_ID}`;
const TITLE_RE = /^\d+:\d{2}/;
const SHOT = 'tmp/panel-proof.png';
mkdirSync('tmp', { recursive: true });

const ARMS = [
  'panel-mounts',
  'span-title-m:ss',
  'cut-restore-clickable',
  'cut-restore-toggles-row',
  'title-verbatim-in-route-payload',
];
const results = [];
function emit(arm, ok, observed) {
  const line = `${ok ? 'PASS' : 'FAIL'} ${arm}: ${String(observed).replace(/\s+/g, ' ').trim()}`;
  results.push(ok);
  console.log(line);
}
function failAll(reason) {
  for (const arm of ARMS.slice(results.length)) emit(arm, false, reason);
}
const ellipsis = (s, n = 160) => String(s ?? '').replace(/\s+/g, ' ').trim().slice(0, n);

let browser;
let page;
let payload = null;
let pageState = null;
let shotBytes = 0;

try {
  const res = await fetch(MOMENTS_URL, { signal: AbortSignal.timeout(90000) });
  if (!res.ok) throw new Error(`moments route HTTP ${res.status}`);
  payload = await res.json();
  if (!Array.isArray(payload?.spans) || payload.spans.length === 0) {
    throw new Error(`moments route returned ${payload?.spans?.length ?? 'no'} span(s)`);
  }
  console.log(`route: ${MOMENTS_URL} -> ${payload.spans.length} span(s)`);

  const launched = await launchAppBrowser({ port: APP_PORT });
  browser = launched.browser;
  page = launched.page;
  page.setDefaultTimeout(15000);

  // METADATA-ONLY override: `id` and `platform` address the real live capture;
  // everything else is the API's real answer. The moments/heatmap routes are
  // never stubbed — the DOM below is fed by the live backend.
  const infoRes = await fetch(
    `${APP}/api/info/video?id=${encodeURIComponent(HOST_URL)}`,
    { signal: AbortSignal.timeout(90000) },
  );
  if (!infoRes.ok) throw new Error(`host info HTTP ${infoRes.status}`);
  const hostInfo = await infoRes.json();
  await page.route('**/api/info/video*', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ ...hostInfo, id: VIDEO_ID, platform: PLATFORM }),
  }));

  await page.waitForFunction(
    () => /LIVE NOW|EXTRAIR INFORMAÇÕES/i.test(document.body.innerText || ''),
    null,
    { timeout: 30000 },
  );
  await dismissOverlays(page);

  // Same navigation affordance the other built-bundle gates drive: the URL
  // box, not a synthetic in-page state injection.
  const input = page.locator('input[placeholder*="LINK" i], input[placeholder*="VOD" i]').first();
  await input.waitFor({ state: 'visible', timeout: 30000 });
  await input.fill(HOST_URL);
  await input.press('Enter');

  // Wait for the DETECTOR rows, not just the heatmap bars: the panel mounts
  // only after the moments request answers.
  await page.waitForFunction(
    () => document.querySelectorAll('[data-moment-panel] [data-moment-span]').length > 0,
    null,
    { timeout: 90000 },
  );

  const readRows = () =>
    page.evaluate(() => {
      const panel = document.querySelector('[data-moment-panel]');
      const heat = document.querySelector('[data-vod-heatmap]');
      const pr = panel?.getBoundingClientRect();
      return {
        panel: !!panel,
        panelVisible: !!panel && pr.width > 0 && pr.height > 0,
        panelText: (panel?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 200),
        heatmap: !!heat,
        rows: [...document.querySelectorAll('[data-moment-panel] [data-moment-span]')].map((row) => {
          const btn = row.querySelector('button[data-action]');
          const b = btn?.getBoundingClientRect();
          return {
            startSec: row.getAttribute('data-start-sec'),
            kept: row.getAttribute('data-kept'),
            title: (row.querySelector('[data-moment-title]')?.textContent || '').trim(),
            action: btn?.getAttribute('data-action') || null,
            label: btn?.getAttribute('aria-label') || null,
            btnText: (btn?.textContent || '').trim(),
            btnBox: b ? { x: +b.x.toFixed(1), y: +b.y.toFixed(1), w: +b.width.toFixed(1), h: +b.height.toFixed(1) } : null,
          };
        }),
      };
    });

  pageState = await readRows();

  // 1 — panel mounts (both the heatmap host and the detector panel).
  emit('panel-mounts', pageState.panel && pageState.panelVisible && pageState.heatmap,
    `heatmap=${pageState.heatmap} panel=${pageState.panel} visible=${pageState.panelVisible} rows=${pageState.rows.length} text="${ellipsis(pageState.panelText)}"`);

  // 2 — a span row paints a detector title in the "m:ss" shape.
  const titled = pageState.rows.find((r) => TITLE_RE.test(r.title));
  emit('span-title-m:ss', !!titled,
    titled ? `title="${ellipsis(titled.title, 80)}" start_sec=${titled.startSec}` : `titles=${JSON.stringify(pageState.rows.slice(0, 5).map((r) => r.title))}`);

  // 3 — the control is a real, visible button with a painted box; the click
  // below is a Playwright click (hit-testing), not a synthetic DOM event.
  const first = page.locator('[data-moment-panel] [data-moment-span]').first();
  const button = first.locator('button[data-action]');
  const clickable = (await button.count()) > 0 && await button.isVisible() && await button.isEnabled()
    && !!pageState.rows[0]?.btnBox && pageState.rows[0].btnBox.w > 0 && pageState.rows[0].btnBox.h > 0;
  emit('cut-restore-clickable', clickable,
    `action=${pageState.rows[0]?.action} label="${ellipsis(pageState.rows[0]?.label, 80)}" text="${ellipsis(pageState.rows[0]?.btnText, 40)}" box=${JSON.stringify(pageState.rows[0]?.btnBox)}`);

  // 4 — toggling the control flips the RENDERED row state, cut and restore.
  const before = pageState.rows[0]?.kept;
  let afterCut = null;
  let afterRestore = null;
  let toggleError = null;
  if (clickable) {
    try {
      await button.click({ timeout: 8000 });
      afterCut = (await readRows()).rows[0];
      await button.click({ timeout: 8000 });
      afterRestore = (await readRows()).rows[0];
    } catch (err) {
      toggleError = err.message.split('\n')[0];
    }
  }
  const toggled = !toggleError && before === 'true' && afterCut?.kept === 'false'
    && afterCut?.action === 'restore' && afterRestore?.kept === 'true'
    && afterRestore?.action === 'cut';
  emit('cut-restore-toggles-row', toggled,
    toggleError
      ? `click error: ${toggleError}`
      : `data-kept ${before} -> ${afterCut?.kept} -> ${afterRestore?.kept}; button ${pageState.rows[0]?.action} -> ${afterCut?.action} -> ${afterRestore?.action}`);

  // 5 — a title painted in the DOM is a STRING FROM THE LIVE ROUTE, not a
  // fixture: compare against the payload fetched independently above.
  const routeTitles = payload.spans.map((s) => String(s?.title ?? '')).filter(Boolean);
  const domTitles = pageState.rows.map((r) => r.title).filter(Boolean);
  const matched = domTitles.find((title) => routeTitles.includes(title));
  emit('title-verbatim-in-route-payload', !!matched,
    matched
      ? `DOM title="${ellipsis(matched, 80)}" appears verbatim in ${routeTitles.length} route title(s)`
      : `DOM titles=${JSON.stringify(domTitles.slice(0, 3))} route titles=${JSON.stringify(routeTitles.slice(0, 3))}`);

  // Capture the restored, live panel before closing the browser.
  await page.screenshot({ path: SHOT });
  shotBytes = statSync(SHOT).size;
} catch (err) {
  const why = `${err.name}: ${err.message.split('\n')[0]}`;
  console.log(`SETUP ERROR: ${why}`);
  failAll(`setup error: ${why}`);
} finally {
  if (browser) {
    try {
      await browser.close();
    } catch {
      /* a dead browser must not mask the verdicts already printed */
    }
  }
}

console.log(`${shotBytes > 0 ? 'PASS' : 'FAIL'} screenshot: ${SHOT}${shotBytes > 0 ? ` (${shotBytes} bytes)` : ' not saved'}`);
const allPass = results.length === ARMS.length && results.every(Boolean) && shotBytes > 0;
console.log(`VERDICT: ${allPass ? 'PASS' : 'FAIL'} (${results.filter(Boolean).length}/${ARMS.length} assertions)`);
process.exit(allPass ? 0 : 1);
