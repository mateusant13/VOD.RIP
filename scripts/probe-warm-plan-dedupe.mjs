/**
 * Does the warm-scope planner collapse a cross-platform duplicate BEFORE any
 * request?  Reads the REAL planner out of the dev server (`/src/previewPlayerUtils.ts`
 * is served as a module by vite), plans every saved channel, and prints the
 * per-channel dedupe counts plus the concrete URL sets.
 *
 * Usage: node scripts/probe-warm-plan-dedupe.mjs [--channel <id>]
 */
import { launchAppBrowser } from './lib/launchAppBrowser.mjs';

const argv = process.argv.slice(2);
const arg = (n, d) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 ? argv[i + 1] : d;
};
const only = arg('channel', '');

const { browser, page } = await launchAppBrowser({ port: '5173' });
await page.waitForTimeout(1500);

const out = await page.evaluate(async (onlyId) => {
  const mod = await import('/src/previewPlayerUtils.ts');
  const readLocal = () => {
    try {
      const raw = localStorage.getItem('vodrip_saved_channels');
      const v = raw ? JSON.parse(raw) : null;
      return Array.isArray(v) && v.length ? v : null;
    } catch {
      return null;
    }
  };
  let chans = readLocal();
  for (let i = 0; !chans && i < 8; i++) {
    const r = await fetch('/api/settings', { signal: AbortSignal.timeout(5000) }).catch(() => null);
    const text = r && r.ok ? await r.text().catch(() => '') : '';
    try {
      const parsed = JSON.parse(text);
      if (Array.isArray(parsed.saved_channels)) chans = parsed.saved_channels;
    } catch { /* retry */ }
    if (!chans) await new Promise((res) => setTimeout(res, 1500));
  }
  chans = (chans ?? []).filter((c) => !onlyId || c.id === onlyId);
  return chans.map((ch) => {
    const plan = mod.planChannelWarmUrls(ch);
    return {
      id: ch.id,
      name: ch.displayName,
      rows: (ch.vodVideos ?? []).length,
      perPlatform: plan.perPlatform.map((p) => ({ platform: p.platform, rows: p.rows.length, urls: p.urls.length })),
      urls: plan.urls,
      deduped: plan.deduped,
      skipped: plan.skipped,
      unsupported: plan.unsupported,
      keptTitles: plan.perPlatform.flatMap((p) => p.rows.map((r) => `${p.platform}: ${r.title} (${r.duration}s)`)),
    };
  });
}, only);

let totalUrls = 0;
let totalDeduped = 0;
for (const c of out) {
  totalUrls += c.urls.length;
  totalDeduped += c.deduped;
  console.log(
    `${c.id} ${String(c.name).slice(0, 22).padEnd(22)} rows=${String(c.rows).padStart(4)} urls=${String(c.urls.length).padStart(3)} deduped=${c.deduped} skipped=${c.skipped} unsupported=${c.unsupported} ` +
      JSON.stringify(c.perPlatform),
  );
}
console.log(`TOTAL urls=${totalUrls} deduped=${totalDeduped} channels=${out.length}`);
const interesting = out.filter((c) => c.deduped > 0).slice(0, 3);
for (const c of interesting) {
  console.log(`--- DEDUPE SAMPLE ${c.id} ${c.name} deduped=${c.deduped}`);
  for (const u of c.urls) console.log('   KEPT', u);
  for (const t of c.keptTitles) console.log('   ROW ', t);
}
await browser.close();
