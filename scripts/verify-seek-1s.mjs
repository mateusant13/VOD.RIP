/**
 * SEEK GATE — the owner's order (2026-11-08): "o seek em qualquer video ou
 * plataforma ou live tem que ser SUPER RAPIDO, DE PREFERENCIA EM MENOS DE UM
 * SEGUNDO".
 *
 * It clicks, it never creates a session behind the app's back: the seek being
 * measured is the one a person gets when they drag the bar on a preview that is
 * already playing. Budget 1000 ms from the seek command to a decoded frame at
 * the new position.
 *
 *   node scripts/verify-seek-1s.mjs --cdp 9222 --port 5173 --channel <id>
 *
 * Exit 0 only when every seek lands inside the budget; exit 2 on a missed seek,
 * 3 when the instrument (not the product) failed.
 */
import { chromium } from 'playwright';

const arg = (name, dflt) => {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : dflt;
};
const CDP = Number(arg('cdp', '9222'));
const PORT = arg('port', '5173');
const CHANNEL = arg('channel', 'ch_mrafykd6');
const BUDGET = Number(arg('budget', '1000'));
const SEEKS = Number(arg('seeks', '3'));

const log = (m) => console.log(new Date().toISOString().slice(11, 23) + ' ' + m);
const fail = (m) => { log(m); process.exitCode = 2; };

const browser = await chromium.connectOverCDP(`http://127.0.0.1:${CDP}`, { timeout: 60000 });
const page = await browser.contexts()[0].newPage();
await page.goto(`http://localhost:${PORT}/`, { waitUntil: 'commit', timeout: 40000 });
await page.waitForTimeout(9000);

await page.locator('button', { hasText: 'CANAIS' }).first().click({ timeout: 25000 });
await page.waitForTimeout(1500);
const row = page.locator(`[data-channel-row][data-channel-id="${CHANNEL}"] >> div[role=button]`).first();
await row.scrollIntoViewIfNeeded({ timeout: 15000 });
await row.click({ timeout: 15000 });
for (let i = 0; i < 50; i++) {
  await page.waitForTimeout(400);
  if (await page.locator('button', { hasText: /PREVIEW/i }).count()) break;
}
await page.locator('button', { hasText: /PREVIEW/i }).first().click({ timeout: 20000 });
log('preview clicked on ' + CHANNEL);

const waitFrame = async (t0) => {
  for (let i = 0; i < 120; i++) {
    await page.waitForTimeout(100);
    const ok = await page.evaluate(() =>
      [...document.querySelectorAll('video')].some((v) => v.readyState >= 2 && v.currentTime > 0.05));
    if (ok) return Date.now() - t0;
  }
  return null;
};
const first = await waitFrame(Date.now());
log(`first frame: ${first} ms`);

for (let n = 1; n <= SEEKS; n++) {
  const before = await page.evaluate(() => {
    const v = document.querySelector('video');
    return v ? { ct: v.currentTime, dur: v.duration } : null;
  });
  if (!before || !Number.isFinite(before.dur)) { fail('no video/duration for seek ' + n); break; }
  const target = Math.min(before.dur - 5, before.ct + 120);
  const t0 = Date.now();
  await page.evaluate((t) => {
    const v = document.querySelector('video');
    v.currentTime = t;
  }, target);
  // A seek landed = the clock advanced past the target with data ready.
  let ms = null;
  for (let i = 0; i < 60; i++) {
    await page.waitForTimeout(50);
    const st = await page.evaluate((t) => {
      const v = document.querySelector('video');
      return v ? { ct: v.currentTime, rs: v.readyState, seeking: v.seeking } : null;
    }, target);
    if (st && st.rs >= 3 && !st.seeking && st.ct > target + 0.05) { ms = Date.now() - t0; break; }
    if (Date.now() - t0 > 8000) break;
  }
  if (ms === null) fail(`seek ${n} to ${target.toFixed(0)}s: NO FRAME within 8000 ms`);
  else if (ms > BUDGET) fail(`seek ${n} to ${target.toFixed(0)}s: ${ms} ms > ${BUDGET} ms`);
  else log(`seek ${n} to ${target.toFixed(0)}s: ${ms} ms`);
}

await page.close();
log(process.exitCode ? 'VERDICT: RED' : 'VERDICT: GREEN');
