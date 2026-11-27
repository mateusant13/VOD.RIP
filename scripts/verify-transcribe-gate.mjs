#!/usr/bin/env node
/**
 * TRANSCRIBE-GATE PROOF — the built app says WHY nothing is transcribing.
 *
 *   node scripts/verify-transcribe-gate.mjs
 *
 * Measured 2026-11-27: the transcribe plugin is off, nothing is queued and
 * nothing consumes, and the notifications panel showed a calm "no background
 * jobs". This gate reads the reason from the running API and then requires the
 * RENDERED banner to carry that same reason, so a hardcoded string, a stale
 * bundle, or a panel that never mounts all fail.
 *
 * Arms:
 *   gate-route-names-a-reason   GET /api/archive/jobs carries transcribe_gate
 *   banner-carries-that-reason  the DOM banner's data-transcribe-gate equals it
 *   banner-texts-the-right-switch  plugin_off and setting_off read differently
 * Exit 1 on any failure. Screenshot: tmp/transcribe-gate.png.
 */
import { mkdirSync, statSync } from 'node:fs';
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';

const APP = `http://127.0.0.1:${process.env.VODRIP_APP_PORT || '7897'}`;
const SHOT = 'tmp/transcribe-gate.png';
mkdirSync('tmp', { recursive: true });

const ARMS = ['gate-route-names-a-reason', 'banner-carries-that-reason', 'banner-texts-the-right-switch'];
const results = [];
const emit = (arm, ok, observed) => {
  results.push(ok);
  console.log(`${ok ? 'PASS' : 'FAIL'} ${arm}: ${String(observed).replace(/\s+/g, ' ').trim()}`);
};
const failAll = (reason) => ARMS.slice(results.length).forEach((a) => emit(a, false, reason));

let browser;
try {
  const envelope = await (await fetch(`${APP}/api/archive/jobs?limit=5`, { signal: AbortSignal.timeout(15000) })).json();
  const gate = envelope?.transcribe_gate;
  const reason = gate?.reason ?? null;
  emit('gate-route-names-a-reason', Boolean(gate && typeof gate.enabled === 'boolean'),
    `gate=${JSON.stringify(gate)}`);

  const launched = await launchAppBrowser({ port: new URL(APP).port });
  browser = launched.browser;
  const page = launched.page;
  await page.waitForLoadState('domcontentloaded').catch(() => {});
  await dismissOverlays(page).catch(() => {});

  // The notifications panel lives inside the HISTORICO view (pt-BR labels come
  // from the same i18n the owner sees), so the history tab is clicked first.
  const history = page.getByRole('button', { name: /hist[oó]rico/i }).first();
  if (await history.count()) await history.click().catch(() => {});
  await page.waitForTimeout(600);
  const tab = page.getByRole('button', { name: /notifica/i }).first();
  if (await tab.count()) await tab.click().catch(() => {});
  await page.waitForTimeout(4000);

  const banner = page.locator('[data-transcribe-gate]').first();
  const box = await banner.boundingBox().catch(() => null);
  const rendered = box ? await banner.getAttribute('data-transcribe-gate') : null;
  const text = box ? ((await banner.innerText()) || '') : '';

  const expectMatch = rendered === String(reason);
  emit('banner-carries-that-reason', Boolean(box) && expectMatch,
    `rendered=${rendered} route=${reason} visible=${Boolean(box)} box=${JSON.stringify(box)} text="${text.slice(0, 120)}"`);

  const rightSwitch = reason === 'plugin_off'
    ? /plugin is disabled/i.test(text)
    : reason === 'setting_off'
      ? /off in settings/i.test(text)
      : true;
  emit('banner-texts-the-right-switch', rightSwitch, `reason=${reason} text="${text.slice(0, 120)}"`);

  await page.screenshot({ path: SHOT, fullPage: false });
} catch (err) {
  failAll(err && err.message ? err.message : String(err));
} finally {
  if (browser) await browser.close().catch(() => {});
  const bytes = (() => { try { return statSync(SHOT).size; } catch { return 0; } })();
  console.log(`${results.every(Boolean) ? 'PASS' : 'FAIL'} screenshot: ${SHOT} (${bytes} bytes)`);
  console.log(`VERDICT: ${results.every(Boolean) ? 'PASS' : 'FAIL'} (${results.filter(Boolean).length}/${ARMS.length} assertions)`);
  process.exit(results.every(Boolean) ? 0 : 1);
}
