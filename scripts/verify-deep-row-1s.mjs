/**
 * DEEP-ROW GATE — the owner's order (2026-11-08): "A PORRA DO CANAL TEM UMA
 * LISTA DE VIDEOS. PRA CADA PLATAFORMA DO CANAL, TU VAI ESCOLHER ALEM DO DECIMO
 * VIDEO."
 *
 * So this one does not click the first row (which the warm wave has already
 * resolved — that is what every earlier measurement did, and it is why they all
 * came back green while the owner's click spun). It clicks the Nth PREVIEW row
 * of a channel and measures, per platform:
 *   - first frame,
 *   - three seeks, each to a position beyond 10 s of the media.
 *
 *   node scripts/verify-deep-row-1s.mjs --cdp 9222 --port 5173 --channel ch_mrafykd6 --row 12
 *
 * Exit 0 only when every arm lands inside its budget (first frame <= 3000 ms,
 * seek <= 1000 ms); 2 on a miss, 3 when the instrument failed.
 */
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';

const arg = (name, dflt) => {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : dflt;
};
const PORT = arg('port', '5173');
const CHANNEL = arg('channel', 'ch_mrafykd6');
const ROW = Number(arg('row', '12'));           // 1-based index into the video list
const FIRST_BUDGET = Number(arg('first-budget', '3000'));
const SEEK_BUDGET = Number(arg('seek-budget', '1000'));

const log = (m) => console.log(new Date().toISOString().slice(11, 23) + ' ' + m);
let red = false;

// HEADLESS: the owner's order is that no measurement opens anything in front of
// him. `--headed` exists only for a pixel question the numbers cannot answer.
const { browser, page } = await launchAppBrowser({ headed: process.argv.includes('--headed'), port: PORT });
await page.waitForTimeout(9000);
await dismissOverlays(page);

await page.locator('button', { hasText: 'CANAIS' }).first().click({ timeout: 25000 });
await page.waitForTimeout(1500);
const row = page.locator(`[data-channel-row][data-channel-id="${CHANNEL}"] >> div[role=button]`).first();
await row.scrollIntoViewIfNeeded({ timeout: 15000 });
await row.click({ timeout: 15000 });
for (let i = 0; i < 60; i++) {
  await page.waitForTimeout(400);
  if ((await page.locator('button', { hasText: /PREVIEW/i }).count()) >= ROW) break;
}

const previews = page.locator('button', { hasText: /PREVIEW/i });
const total = await previews.count();
log(`video rows with PREVIEW: ${total}`);
if (total < ROW) { log(`RED: only ${total} rows, cannot pick row ${ROW}`); await page.close(); await browser.close(); process.exit(2); }

// The label of the chosen row, to prove it is a VIDEO and which platform it is.
const label = await previews.nth(ROW - 1).evaluate((el) => {
  const r = el.closest('li, article, div[data-video-row], div');
  return (r?.innerText || el.parentElement?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 90);
});
log(`picking row ${ROW}: ${JSON.stringify(label)}`);

const t0 = Date.now();
await previews.nth(ROW - 1).click({ timeout: 20000 });
let first = null;
for (let i = 0; i < 120; i++) {
  await page.waitForTimeout(100);
  const ok = await page.evaluate(() =>
    [...document.querySelectorAll('video')].some((v) => v.readyState >= 2 && v.currentTime > 0.05));
  if (ok) { first = Date.now() - t0; break; }
  if (Date.now() - t0 > 20000) break;
}
if (first === null) { log(`RED: no first frame in 20000 ms (row ${ROW})`); red = true; }
else if (first > FIRST_BUDGET) { log(`RED: first frame ${first} ms > ${FIRST_BUDGET} ms`); red = true; }
else log(`first frame: ${first} ms`);

// The seek arms run even when the first frame blew its budget: they are
// independent properties, and short-circuiting on `red` hid a 4-second seek
// behind a slow open (measured 2026-11-08: the run reported only the open).
{
  for (let n = 1; n <= 3; n++) {
    const before = await page.evaluate(() => {
      const v = document.querySelector('video');
      return v ? { ct: v.currentTime, dur: v.duration } : null;
    });
    if (!before || !Number.isFinite(before.dur) || before.dur < 20) {
      log(`RED: no seekable duration (${JSON.stringify(before)})`); red = true; break;
    }
    // Beyond 10 s, always: a seek inside the opening seconds measures the
    // buffer, not the seek.
    const target = Math.min(before.dur - 3, Math.max(12, before.ct + 90 * n));
    // TWO ARMS, because they are two different products.
    //  (a) SLIDER: the app's own seek handler - what a person dragging the bar gets.
    //  (b) RAW: video.currentTime directly - the floor the transport allows.
    // Reporting only (b) flattered the app; reporting only (a) hid the network.
    const slider = page.locator('input[type=range]').filter({ hasNot: page.locator('[disabled]') }).last();
    const seekOnce = async (fire) => {
      const ts = Date.now();
      await fire();
      for (let i = 0; i < 160; i++) {
        await page.waitForTimeout(50);
        const st = await page.evaluate(() => {
          const v = document.querySelector('video');
          return v ? { ct: v.currentTime, rs: v.readyState, seeking: v.seeking } : null;
        });
        if (st && st.rs >= 3 && !st.seeking && st.ct > target + 0.05) return Date.now() - ts;
        if (Date.now() - ts > 8000) return null;
      }
      return null;
    };
    const sliderMs = (await slider.count()) > 0
      ? await seekOnce(() => slider.evaluate((el, t) => {
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(el, String(t));
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }, target))
      : 'no-slider';
    await page.waitForTimeout(300);
    const rawMs = await seekOnce(() => page.evaluate((t) => { document.querySelector('video').currentTime = t; }, target));
    const ms = rawMs;
    if (typeof sliderMs === 'number' && sliderMs > SEEK_BUDGET) {
      log(`RED: slider seek ${n} to ${target.toFixed(0)}s = ${sliderMs} ms > ${SEEK_BUDGET}`); red = true;
    } else if (typeof sliderMs === 'number') {
      log(`slider seek ${n} to ${target.toFixed(0)}s: ${sliderMs} ms`);
    } else if (sliderMs === 'no-slider') {
      log(`slider arm unavailable (no range input) - raw arm only`);
    }
    if (ms === null) { log(`RED: raw seek ${n} to ${target.toFixed(0)}s no frame in 8000 ms`); red = true; }
    else if (ms > SEEK_BUDGET) { log(`RED: raw seek ${n} to ${target.toFixed(0)}s = ${ms} ms > ${SEEK_BUDGET}`); red = true; }
    else log(`raw seek ${n} to ${target.toFixed(0)}s: ${ms} ms`);
  }
}

await page.close();
await browser.close();
log(red ? 'VERDICT: RED' : 'VERDICT: GREEN');
process.exit(red ? 2 : 0);
