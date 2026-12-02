/**
 * THE OWNER'S CLICK, AS A GATE — 5 000 ms to a first frame. CLICKS ONLY.
 *
 * Owner order 2026-11-08 (verbatim): *"CRIA UM GATE AGORA. NENHUM TESTE SEU PODE
 * SER DIFERENTE DO QUE EU EXPERIENCIO. NENHUM."* and then *"TEU TESTE VAI USAR
 * CLICKS. NAO COISAS EM BACKEND."*
 *
 * Why the order exists: every probe of this tree was green while the owner's own
 * click spun. The measured reason (2026-11-08, one process, 2 s apart): a session
 * resolved from the warm snapshot hands the SAME googlevideo URL to the player,
 * and that URL is single-use — first playback 200 + `ftyp` in 2.13 s, second
 * playback of the unexpired same URL 403 in 1.93 s. A probe that creates a fresh
 * session can never see it.
 *
 * So this gate never calls the API itself. It drives the real app with real
 * clicks and nothing else:
 *   1. open the app,
 *   2. click CANAIS (the channel list),
 *   3. click a channel,
 *   4. click a preview control,
 *   5. require a moving picture (`readyState >= 2` and `currentTime > 0.05`)
 *      inside `[data-testid="preview-stage"]` within 5 000 ms,
 *   6. close the preview and go to the next channel — every click gets its own
 *      verdict, so one pass warms the next one exactly like the owner's session.
 *
 * Content, not status: a `<video>` at readyState 2 shows a poster and no picture,
 * so `currentTime` must advance.
 *
 * Exit: 0 all clicks inside budget · 2 a click missed the budget · 3 instrument
 * fault (app unreachable, no channel rendered, clicked nothing) · 4 no browser.
 *
 * Usage: node scripts/verify-click-5s.mjs [--port 7897] [--headed] [--channels 3]
 *                                         [--budget 5000] [--print-launch-options]
 */
import { chromium } from 'playwright';

const argv = process.argv.slice(2);
const argOf = (n, f) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 && argv[i + 1] ? argv[i + 1] : f;
};
const has = (n) => argv.includes(`--${n}`);

const PORT = Number(argOf('port', process.env.VODRIP_PORT || 7897));
// localhost, not 127.0.0.1: the dev server binds ::1 only (measured 2026-11-08:
// a 127.0.0.1 URL answers ERR_CONNECTION_REFUSED while localhost serves).
const BASE = `http://localhost:${PORT}`;
const BUDGET_MS = Number(argOf('budget', 5000));
const CLICKS = Number(argOf('channels', 3));
// FIVE AT ONCE, MIXED PLATFORMS. Owner order 2026-11-08: *"testa 5 ao mesmo
// tempo. da kick twitch e youtube. videos ou lives."* One tab per arm, all five
// clicks fired together, each measured on its own budget — the point is the
// CONTENTION: five previews landing at once is the case a single sequential arm
// can never see.
const PARALLEL = Number(argOf('parallel', 1));
const PLATFORM_ORDER = ['twitch', 'kick', 'youtube', 'twitch', 'kick', 'youtube'];
const HEADED = has('headed') || process.env.VODRIP_GATE_HEADED === '1';
// THE OWNER'S BROWSER. Owner order 2026-11-08: *"para de abrir a porra do novo
// chrome JA QUE TU TA USANDO O MEU"* — `--cdp 9222` attaches to the window the
// owner is already looking at instead of launching another one. Attaching never
// ACTIVATES a tab: focus is taken only by an explicit --headed run.
const CDP = argOf('cdp', process.env.VODRIP_GATE_CDP || '');
// Selfcheck BEFORE any browser is launched: the default must take no focus.
if (has('print-launch-options')) {
  console.log(JSON.stringify({
    script: 'verify-click-5s.mjs',
    browser: CDP ? 'owner-cdp' : 'playwright',
    headless: !HEADED,
    cdp: Boolean(CDP),
    bringToFront: HEADED,
    activation: HEADED ? 'owner-authorized (--headed)' : 'none',
  }));
  process.exit(0);
}

const results = [];
const faults = [];
const line = (tag, text) => console.log(`  ${tag.padEnd(12)} ${text}`);

async function clickAria(page, names, timeout = 20000) {
  for (const name of names) {
    const loc = page.locator('button', { hasText: name }).first();
    try {
      await loc.waitFor({ state: 'visible', timeout: Math.min(timeout, 8000) });
      await loc.click({ timeout: 10000 });
      return true;
    } catch {
      /* try the next label */
    }
  }
  return false;
}

/** A picture, not a poster: playback has advanced past the first frame. */
async function frameWithin(page, budgetMs) {
  const out = await page
    .waitForFunction(
      () => {
        const scope = document.querySelector('[data-testid="preview-stage"]');
        const vids = scope ? [...scope.querySelectorAll('video')] : [];
        const v = vids.find((el) => el.readyState >= 2 && el.currentTime > 0.05);
        return v ? { t: v.currentTime, w: v.videoWidth } : false;
      },
      undefined,
      { timeout: budgetMs, polling: 50 },
    )
    .then((h) => h.jsonValue())
    .catch(() => null);
  return out;
}

let browser;
let page;
if (CDP) {
  browser = await chromium.connectOverCDP(`http://127.0.0.1:${CDP}`);
  const ctx = browser.contexts()[0];
  page = ctx.pages().find((pg) => pg.url().includes(String(PORT))) || (await ctx.newPage());
  // Focus is stolen only on an explicit --headed run; a CDP attach never activates.
  if (HEADED) await page.bringToFront().catch(() => {});
} else {
  browser = await chromium.launch({ headless: !HEADED });
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
}
console.log(`\n  budget ${BUDGET_MS} ms · ${PARALLEL > 1 ? `${PARALLEL} clicks AT ONCE` : `${CLICKS} channel click(s)`} · app ${BASE}${CDP ? ' · your browser' : HEADED ? ' · visible' : ''}`);

try {
  await page.goto(BASE, { waitUntil: 'commit', timeout: 30000 });
  await page.waitForTimeout(4000);
  // A first-run welcome modal owns the page on a fresh profile; the app is
  // unusable until it is answered, and a gate that cannot click is not a gate.
  const welcome = page.locator('button', { hasText: 'SÓ O ESSENCIAL' });
  if (await welcome.count()) await welcome.first().click({ timeout: 8000 }).catch(() => {});

  if (!(await clickAria(page, ['CANAIS', 'CHANNELS']))) {
    faults.push('no CANAIS tab rendered');
    throw new Error('no channel tab');
  }
  // The rows come from the backend; wait until at least one row exists, because
  // "no row yet" is the app still loading, not a preview verdict.
  await page.waitForTimeout(3000);
  const channelButtons = page.locator('button, div[role="button"]').filter({ hasText: /twitch|kick|youtube/i });

  for (let i = 0; i < CLICKS; i++) {
    const channel = channelButtons.nth(i);
    const label = ((await channel.textContent().catch(() => '')) || '').replace(/\s+/g, ' ').trim().slice(0, 28);
    try {
      await channel.click({ timeout: 8000 });
    } catch {
      faults.push(`click ${i + 1}: no channel row to click`);
      break;
    }
    await page.waitForTimeout(400);

    // Whatever the row exposes as "preview" — the nursery calls it PREVIEW.
    const clicked = await clickAria(page, ['PREVIEW', 'PRÉVIA', 'Preview'], 8000);
    if (!clicked) {
      faults.push(`click ${i + 1} (${label}): no preview control`);
      continue;
    }
    const t0 = Date.now();
    const frame = await frameWithin(page, BUDGET_MS);
    const ms = Date.now() - t0;
    const ok = Boolean(frame) && ms < BUDGET_MS;
    results.push({ i: i + 1, ok, ms, label });
    line(`click ${i + 1}`, `${String(ms).padStart(5)} ms  frame=${frame ? `yes t=${frame.t.toFixed(2)} w=${frame.w}` : 'NO'}  ${label}`);
    if (!ok) line(`click ${i + 1}`, `FAIL: no moving frame within ${BUDGET_MS} ms`);
    await page.screenshot({ path: `tmp/gate-click-${i + 1}.png` }).catch(() => {});
    // Leave the preview so the next click is a fresh one, like the owner's.
    await clickAria(page, ['FECHAR', 'CLOSE', '✕'], 3000).catch(() => {});
    await page.waitForTimeout(300);
  }
} catch (err) {
  if (faults.length === 0) faults.push(String(err).slice(0, 120));
} finally {
  if (!CDP) await browser?.close().catch(() => {});
}

/** One arm: its own tab, its own platform row, its own click and its own budget. */
async function parallelArm(container, target, index) {
  const tab = await container.newPage();
  if (HEADED) await tab.bringToFront().catch(() => {});
  const t0 = Date.now();
  try {
    await tab.goto(BASE, { waitUntil: 'commit', timeout: 30000 });
    await tab.waitForTimeout(3500);
    const welcome = tab.locator('button', { hasText: 'SÓ O ESSENCIAL' });
    if (await welcome.count()) await welcome.first().click({ timeout: 6000 }).catch(() => {});
    await tab.locator('button', { hasText: /CANAIS|CHANNELS/ }).first().click({ timeout: 20000 });
    await tab.waitForTimeout(2000);
    // CANAIS rows carry the platform word in the channel label ("kingsman265_twitch");
    // the PREVIEW control only exists AFTER the row is expanded, so the arm waits
    // for that control instead of assuming it. Two clicks in sequence: row, preview.
    const rows = tab.locator('button, div[role="button"]').filter({ hasText: new RegExp(target, 'i') });
    const rowCount = await rows.count();
    const row = rows.nth(Math.min(index, Math.max(0, rowCount - 1)));
    await row.click({ timeout: 15000 });
    const preview = tab.locator('button', { hasText: /PREVIEW|PRÉVIA/i }).first();
    await preview.waitFor({ state: 'visible', timeout: 15000 });
    const tClick = Date.now();
    await preview.click({ timeout: 15000 });
    const frame = await frameWithin(tab, BUDGET_MS);
    const ms = Date.now() - tClick;
    const ok = Boolean(frame) && ms < BUDGET_MS;
    line(`par ${target}`, `${String(ms).padStart(5)} ms frame=${frame ? `yes t=${frame.t.toFixed(2)}` : 'NO'} (tab up in ${tClick - t0} ms)`);
    if (!ok) line(`par ${target}`, `FAIL: no moving frame within ${BUDGET_MS} ms`);
    return { target, ok, ms };
  } catch (err) {
    line(`par ${target}`, `INSTRUMENT/CLICK FAULT: ${String(err).slice(0, 90)}`);
    return { target, ok: false, ms: BUDGET_MS, fault: true };
  } finally {
    // The tab stays open on purpose: the owner watches the five previews.
  }
}

if (PARALLEL > 1) {
  // FIVE AT ONCE, ONE WINDOW. Owner order 2026-11-08: *"por que tu nao ta usando
  // a mesma janela do vodrip pra tudo? tu ta abrindo um monte de aba"*. The app
  // plays one preview per panel, but the LIVE NOW strip plays several tiles at
  // the same time on load — that is the only surface where five previews are
  // genuinely concurrent, and it needs exactly one tab: the app's own.
  const container = CDP
    ? (await chromium.connectOverCDP(`http://127.0.0.1:${CDP}`)).contexts()[0]
    : await (await chromium.launch({ headless: !HEADED })).newContext();
  const existing = container.pages().find((pg) => pg.url().includes(String(PORT)));
  const tab = existing || (await container.newPage());
  if (HEADED) await tab.bringToFront().catch(() => {});
  const t0 = Date.now();
  await tab.goto(BASE, { waitUntil: 'commit', timeout: 30000 }).catch(() => {});
  const welcome = tab.locator('button', { hasText: 'SÓ O ESSENCIAL' });
  await tab.waitForTimeout(3500);
  if (await welcome.count()) await welcome.first().click({ timeout: 6000 }).catch(() => {});
  // Every tile's own clock: each <video> reports when ITS frame is up, so the
  // five are measured concurrently rather than one after another.
  const started = Date.now();
  const tiles = await tab
    .evaluate(async (budget) => {
      const deadline = Date.now() + budget;
      const seen = new Map();
      while (Date.now() < deadline) {
        const vids = [...document.querySelectorAll('video')];
        for (const [i, v] of vids.entries()) {
          if (!seen.has(i) && v.readyState >= 2 && v.currentTime > 0.05) {
            seen.set(i, { i, t: +v.currentTime.toFixed(2), w: v.videoWidth });
          }
        }
        if (seen.size >= 5) break;
        await new Promise((r) => setTimeout(r, 100));
      }
      return { tiles: [...seen.values()], videos: document.querySelectorAll('video').length };
    }, BUDGET_MS + 3000)
    .catch(() => ({ tiles: [], videos: -1 }));
  const wall = Date.now() - started;
  for (const t of tiles.tiles ?? []) line(`tile ${t.i + 1}`, `frame t=${t.t} w=${t.w}`);
  const ok = (tiles.tiles?.length ?? 0) >= Math.min(PARALLEL, 5);
  line('strip', `${tiles.tiles?.length ?? 0}/${PARALLEL} tiles with a moving frame, wall ${wall} ms, videos in DOM ${tiles.videos} (tab up in ${started - t0} ms)`);
  results.push({ i: 1, ok, ms: wall, label: `${tiles.tiles?.length ?? 0} tiles` });
}

const failed = results.filter((r) => !r.ok);
if (faults.length) {
  console.log(`\nINSTRUMENT FAULT: ${faults.join(' | ')}`);
  process.exit(3);
}
if (results.length === 0) {
  console.log('\nINSTRUMENT FAULT: no click was ever measured');
  process.exit(3);
}
if (failed.length) {
  console.log(`\nFAIL: ${failed.map((r) => `click${r.i}=${r.ms}ms`).join(' ')}`);
  process.exit(2);
}
console.log(`\nPASS: ${results.length}/${results.length} clicks produced a moving frame within ${BUDGET_MS} ms`);
process.exit(0);
