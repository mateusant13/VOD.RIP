#!/usr/bin/env node
/**
 * CONTROL-PANEL PROOF — real rendered evidence, on the BUILT app the owner
 * clicks, that the moments/heatmap panel is wired to the live detector route.
 *
 *   node scripts/verify-control-panel.mjs
 *
 * The claims below are read from the DOM, never from source or a fixture:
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
  'verdict-reject-round-trip',
  'title-verbatim-in-route-payload',
  'export-control-appears',
  'export-emits-the-kept-selection-json',
  'arc-bands-render',
  'arc-chip-cuts-its-spans',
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
  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(String(err && err.message ? err.message : err).slice(0, 160)));
  // The export path is a Blob + anchor click. Headless Chrome on this box does
  // not surface that as a Playwright `download` event (measured: none in 20 s
  // after a real mouse click), so the proof captures the Blob the component
  // builds and reads its BYTES. Observation only: the factory still returns a
  // working URL and the click is still a mouse click on the painted control.
  // The hook must exist before the bundle runs, hence the reload below.
  await launched.context.addInitScript(() => {
    window.__vodripExports = [];
    const realCreate = URL.createObjectURL.bind(URL);
    URL.createObjectURL = (blob) => {
      const url = realCreate(blob);
      window.__vodripExports.push({ url, blob });
      return url;
    };
  });
  await page.goto(`${APP}/`, { waitUntil: 'commit', timeout: 60000 });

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

  // 4b — a verdict written from the panel must reach the route and come back.
  // This arm WRITES to the archive and then removes what it wrote; it refuses
  // to pass unless the row reads clean again, so the gate leaves no residue.
  const spanStart = Number(pageState.rows[0]?.startSec);
  const verdictBtn = first.locator('button[data-verdict-action="reject"]');
  let verdictObserved = null;
  let verdictError = null;
  if (clickable && Number.isFinite(spanStart)) {
    try {
      const readVerdicts = async () => {
        const r = await fetch(MOMENTS_URL, { cache: 'no-store' });
        if (!r.ok) throw new Error(`GET moments -> ${r.status}`);
        return (await r.json()).verdicts || [];
      };
      const beforeV = await readVerdicts();
      await verdictBtn.click({ timeout: 8000 });
      await page.waitForFunction(
        (s) => {
          const row = document.querySelector(`[data-moment-panel] [data-moment-span][data-start-sec="${s}"]`);
          return row?.getAttribute('data-verdict') === 'reject'
            && row?.getAttribute('data-verdict-saved') === 'true';
        },
        spanStart, { timeout: 15000 },
      );
      const storedV = (await readVerdicts()).filter((v) => Number(v.start_sec) === spanStart);
      const refused = storedV.length === 1 && storedV[0].verdict === 'reject';
      await verdictBtn.click({ timeout: 8000 });
      await page.waitForFunction(
        (s) => {
          const row = document.querySelector(`[data-moment-panel] [data-moment-span][data-start-sec="${s}"]`);
          return !row?.getAttribute('data-verdict');
        },
        spanStart, { timeout: 15000 },
      );
      const afterV = (await readVerdicts()).filter((v) => Number(v.start_sec) === spanStart);
      verdictObserved = { before: beforeV.length, stored: storedV.length, after: afterV.length, refused };
      if (!refused) throw new Error(`the route does not carry the reject (stored=${JSON.stringify(storedV)})`);
      if (afterV.length !== 0) throw new Error(`unset left ${afterV.length} verdict row(s) behind`);
    } catch (err) {
      verdictError = err.message.split('\n')[0];
    }
  }
  emit('verdict-reject-round-trip', !verdictError && verdictObserved?.refused === true,
    verdictError
      ? `error: ${verdictError}`
      : `span ${spanStart}: route verdicts ${verdictObserved?.before} -> ${verdictObserved?.stored} reject -> ${verdictObserved?.after} after unset`);

  // 5 — a title painted in the DOM is a STRING FROM THE LIVE ROUTE, not a
  // fixture: compare against the payload fetched independently above.
  const routeTitles = payload.spans.map((s) => String(s?.title ?? '')).filter(Boolean);
  const domTitles = pageState.rows.map((r) => r.title).filter(Boolean);
  const matched = domTitles.find((title) => routeTitles.includes(title));
  emit('title-verbatim-in-route-payload', !!matched,
    matched
      ? `DOM title="${ellipsis(matched, 80)}" appears verbatim in ${routeTitles.length} route title(s)`
      : `DOM titles=${JSON.stringify(domTitles.slice(0, 3))} route titles=${JSON.stringify(routeTitles.slice(0, 3))}`);

  // 6 — the kept selection becomes an ARTIFACT. Cutting a span must make the
  // export control appear, and its count must be the number of rows still kept.
  let exportBtn = null;
  let exportText = null;
  let keptNow = null;
  try {
    await button.click({ timeout: 8000 });
    keptNow = (await readRows()).rows.filter((r) => r.kept === 'true').length;
    exportBtn = page.getByRole('button', { name: /exportar sele[c\u00e7][a\u00e3]o/i }).first();
    exportText = (await exportBtn.count()) ? (await exportBtn.innerText()).trim() : null;
  } catch (err) {
    exportText = `error: ${err.message.split('\n')[0]}`;
  }
  const shownCount = exportText ? (exportText.match(/\((\d+)\)/) || [])[1] : null;
  emit('export-control-appears', Boolean(exportText) && String(keptNow) === shownCount,
    `text="${ellipsis(exportText, 60)}" kept=${keptNow}`);

  // 7 — clicking it downloads JSON over the real browser download path, and the
  // file's span count is the selection, not a fixture.
  let exported = null;
  let exportError = null;
  if (exportBtn && exportText && !exportText.startsWith('error')) {
    try {
      // The panel scrolls (max-h-40), so the control is brought into view and
      // clicked by COORDINATE: a real mouse event at the painted box, not a
      // synthetic dispatchEvent.
      await exportBtn.scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
      if (!(await exportBtn.boundingBox())) throw new Error('export control has no painted box');
      // Playwright's own hit-tested click; `force` only after the normal path
      // refuses, and the refusal is reported rather than hidden.
      let via = 'mouse';
      try {
        await exportBtn.click({ timeout: 8000 });
      } catch (first) {
        const box = await exportBtn.boundingBox().catch(() => null);
        const diag = box ? await page.evaluate(({ x, y }) => {
          const el = document.elementFromPoint(x, y);
          const btn = document.querySelector('[data-action="export"]');
          const panel = document.querySelector('[data-moment-panel]');
          const r = (n) => (n ? [Math.round(n.getBoundingClientRect().x), Math.round(n.getBoundingClientRect().y), Math.round(n.getBoundingClientRect().width), Math.round(n.getBoundingClientRect().height)] : null);
          const stack = (document.elementsFromPoint(x, y) || []).slice(0, 5).map((n) =>
            `${n.tagName.toLowerCase()}.${String(n.className || '').split(' ').slice(0, 2).join('.')}[pe=${getComputedStyle(n).pointerEvents},z=${getComputedStyle(n).zIndex}]`);
          const btnPe = btn ? getComputedStyle(btn).pointerEvents : null;
          return {
            stack, buttonPointerEvents: btnPe,
            hit: el ? `${el.tagName.toLowerCase()}.${String(el.className || '').split(' ').slice(0, 2).join('.')}` : 'none',
            button: r(btn), panel: r(panel),
            panelScroll: panel ? `${panel.scrollTop}/${panel.scrollHeight}/${panel.clientHeight}` : null,
            viewport: [window.innerWidth, window.innerHeight],
          };
        }, { x: box.x + box.width / 2, y: box.y + box.height / 2 }).catch((e) => ({ error: String(e).slice(0, 80) })) : { error: 'no-box' };
        console.log(`NOTE export click refused (${first.message.split('\n')[0]}); diag=${JSON.stringify(diag)}`);
        via = 'element-click';
        await page.evaluate(() => {
          const el = document.querySelector('[data-action="export"]');
          if (el) el.click();
        });
      }
      await page.waitForTimeout(600);
      const produced = await page.evaluate(() => (window.__vodripExports || []).length);
      if (produced === 0) throw new Error(`no Blob via ${via}; errors on page: ${pageErrors.join(' | ') || 'none'}`);
      // A DOM .click() is not a person's click: the arm only counts the
      // hit-tested mouse path, because the defect it guards is an overlay that
      // swallows the control (measured 2026-11-27: div.preview-fs-host at the
      // button's centre while the panel sat at z-30).
      if (via !== 'mouse') throw new Error(`the control was not reachable by a real click (${via})`);
      const captured = await page.evaluate(async () => {
        // The video pipeline also hands MediaSource objects to this factory,
        // and a MediaSource has no text(); only the JSON download is readable.
        const list = (window.__vodripExports || []).filter((e) =>
          e.blob && typeof e.blob.text === 'function' && String(e.blob.type).includes('json'));
        const last = list[list.length - 1];
        if (!last) return null;
        return { text: await last.blob.text(), type: last.blob.type, size: last.blob.size };
      });
      if (!captured) throw new Error('the click produced no Blob at all');
      const body = JSON.parse(captured.text);
      exported = {
        name: `moments-${body.video_id}-selecao.json`,
        type: captured.type,
        spans: Array.isArray(body.spans) ? body.spans.length : -1,
        video: body.video_id,
        total: body.total_sec,
      };
    } catch (err) {
      exportError = err.message.split('\n')[0];
    }
  }
  const exportOk = !exportError && exported && exported.spans === keptNow
    && exported.name === `moments-${VIDEO_ID}-selecao.json` && exported.video === VIDEO_ID;
  emit('export-emits-the-kept-selection-json', Boolean(exportOk),
    exportError ? `error: ${exportError}` : `blob=${exported?.type} spans=${exported?.spans} kept=${keptNow} video=${exported?.video} total_sec=${exported?.total}`);

  // ARC ARMS. The long-range groups were a payload field with no surface until
  // 2026-11-27: the route returned 11 arcs for this broadcast and the panel
  // drew none of them. These read the rendered bands and then USE the control.
  // The heatmap curve and the moments payload arrive on two routes and the
  // panel paints as soon as the second one does, so the bands are polled: an
  // arm that reads once measures whichever route lost the race, not the UI.
  let arcs = { bands: 0, chips: 0, waitedMs: 0, err: '' };
  try {
    const t0 = Date.now();
    while (Date.now() - t0 < 25000) {
      arcs = await page.evaluate(() => ({
        bands: document.querySelectorAll('[data-event-band]').length,
        chips: document.querySelectorAll('[data-event-chip]').length,
        waitedMs: 0,
        err: '',
      }));
      if (arcs.bands > 0) break;
      await page.waitForTimeout(250);
    }
    arcs.waitedMs = Date.now() - t0;
  } catch (err) {
    arcs.err = err.message.split('\n')[0];
  }
  emit('arc-bands-render', arcs.bands > 0 && arcs.chips > 0,
    arcs.err ? `error: ${arcs.err}`
      : `bands=${arcs.bands} chips=${arcs.chips} waited=${arcs.waitedMs}ms`);

  // A chip is a control, so it is clicked twice. Its label says "kept", which
  // is only true when EVERY span of the arc is kept, so the invariant is not a
  // count direction: after the first click the arc is uniformly one way, after
  // the second it is uniformly the other, and the all-kept reading must equal
  // the number of rendered spans. That holds whatever the export arm left cut.
  let chipProof = { total: -1, kept1: -1, kept2: -1, attr1: null, attr2: null, err: '' };
  try {
    const read = () => ({
      total: document.querySelectorAll('[data-moment-span]').length,
      kept: document.querySelectorAll('[data-moment-span][data-kept="true"]').length,
      attr: document.querySelector('[data-event-chip]')?.getAttribute('data-event-kept'),
    });
    const clickChip = async () => {
      const box = await page.locator('[data-event-chip]').first().boundingBox();
      if (!box) throw new Error('no chip has a box');
      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
      await page.waitForTimeout(400);
    };
    await clickChip();
    const a = await page.evaluate(read);
    chipProof.total = a.total; chipProof.kept1 = a.kept; chipProof.attr1 = a.attr;
    await clickChip();
    const b = await page.evaluate(read);
    chipProof.kept2 = b.kept; chipProof.attr2 = b.attr;
  } catch (err) {
    chipProof.err = err.message.split('\n')[0];
  }
  const uniform = (kept, attr, total) => (attr === 'true' ? kept === total : kept < total);
  const chipOk = !chipProof.err && chipProof.attr1 !== chipProof.attr2
    && uniform(chipProof.kept1, chipProof.attr1, chipProof.total)
    && uniform(chipProof.kept2, chipProof.attr2, chipProof.total)
    && (chipProof.attr1 === 'true' ? chipProof.kept2 < chipProof.kept1 : chipProof.kept2 > chipProof.kept1);
  emit('arc-chip-cuts-its-spans', chipOk,
    chipProof.err ? `error: ${chipProof.err}`
      : `click1 kept=${chipProof.kept1}/${chipProof.total} chip=${chipProof.attr1};`
        + ` click2 kept=${chipProof.kept2}/${chipProof.total} chip=${chipProof.attr2}`);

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
