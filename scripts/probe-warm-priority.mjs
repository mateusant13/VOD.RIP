/**
 * Does OPENING a channel (no hover) put THAT channel's last-8-per-platform tail
 * at the front of the wave?  Drives the real app, clicks the channel row
 * (`[data-channel-id]`), and labels every warm batch the page then sends with
 * how many of its URLs belong to the opened channel's plan.
 *
 * Usage: node scripts/probe-warm-priority.mjs --channel ch_mse35f71 --wait 60000
 */
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';

const argv = process.argv.slice(2);
const arg = (n, d) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 ? argv[i + 1] : d;
};
const channelId = arg('channel', 'ch_mse35f71');
const waitMs = Number(arg('wait', 60000));

const { browser, page } = await launchAppBrowser({ port: '5173' });
const marks = [];
const batches = [];
page.on('console', (m) => {
  const t = m.text();
  if (t.includes('[warm-scope]')) marks.push(t);
});
page.on('request', (r) => {
  if (!r.url().includes('/api/preview/warm')) return;
  batches.push({ at: Date.now(), url: r.url(), body: r.postData() ?? '' });
});

await page.waitForTimeout(4000);
await dismissOverlays(page);
const tab = page.getByRole('button', { name: /CANAIS|CHANNELS/i }).first();
await tab.click({ timeout: 8000 }).catch((e) => console.log('tab click failed:', String(e).slice(0, 100)));
await page.waitForTimeout(4000);

// The opened channel's own plan, computed by the SAME module the app uses.
const plan = await page.evaluate(async (id) => {
  const mod = await import('/src/previewPlayerUtils.ts');
  const read = async () => {
    const raw = localStorage.getItem('vodrip_saved_channels');
    if (raw) {
      try {
        const v = JSON.parse(raw);
        if (Array.isArray(v) && v.length) return v;
      } catch { /* fall through to the API */ }
    }
    for (let i = 0; i < 6; i++) {
      const r = await fetch('/api/settings', { signal: AbortSignal.timeout(5000) }).catch(() => null);
      const text = r && r.ok ? await r.text().catch(() => '') : '';
      if (text) {
        try {
          return JSON.parse(text).saved_channels ?? [];
        } catch { /* retry */ }
      }
      await new Promise((res) => setTimeout(res, 1500));
    }
    return [];
  };
  const chans = await read();
  const ch = chans.find((c) => c.id === id);
  if (!ch) return { missing: true, n: chans.length };
  const p = mod.planChannelWarmUrls(ch);
  return { name: ch.displayName, urls: p.urls, perPlatform: p.perPlatform.map((x) => ({ platform: x.platform, rows: x.rows.length, urls: x.urls.length })) };
}, channelId);
console.log('opened channel plan:', JSON.stringify(plan?.perPlatform), 'urls=', plan?.urls.length, 'name=', plan?.name);

const beforeClick = batches.length;
const row = page.locator(`[data-channel-id="${channelId}"]`).first();
const rowCount = await row.count();
if (!rowCount) {
  console.log('CHANNEL ROW NOT FOUND in the list');
} else {
  // A real open: the click that reveals the channel's VOD list.
  await row.click({ timeout: 8000 });
  console.log('clicked channel row', channelId);
}
await page.waitForTimeout(waitMs);

const owned = new Set(plan?.urls ?? []);
const after = batches.slice(beforeClick);
console.log(`batches before the click: ${beforeClick}, after: ${after.length}`);
after.slice(0, 10).forEach((b, i) => {
  let urls = [];
  try { urls = JSON.parse(b.body).urls ?? []; } catch { /* not json */ }
  const mine = urls.filter((u) => owned.has(u)).length;
  const kinds = urls.map((u) => (u.includes('kick.com') ? 'kick' : u.includes('twitch.tv') ? 'twitch' : u.includes('youtube') ? 'yt' : '?'));
  console.log(`  batch#${i} url=${b.url.split('/api')[1]} n=${urls.length} ofOpenedChannel=${mine} kinds=${kinds.join(',')}`);
});
const scope = await page.evaluate(() => globalThis.__vodripWarmScope ?? null);
console.log('scope:', JSON.stringify(scope && { ...scope, sample: undefined }));
console.log('markers:', marks.length, marks.length ? marks[marks.length - 1].slice(0, 300) : '');
await browser.close();
