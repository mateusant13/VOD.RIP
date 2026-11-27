#!/usr/bin/env node
/**
 * Reproduce the hover-warm -> click sequence for one Twitch VOD over HTTP.
 *
 *   node scripts/probe-vod-warm-miss.mjs [url]
 *
 * Defaults to the VOD row `scripts/verify-live-preview-3s.mjs` clicked in the
 * `vod` arm (kingsman265_twitch / 2934308457). Nothing is mocked: both calls
 * hit the running app (VODRIP_UI, default http://127.0.0.1:7897/).
 *
 * Prints, for the SAME url: the warm POST the row's hover makes, the warm
 * status the click probes (`session=1`), the click's session POST, then the
 * same status/POST pair again as the control (a warm that actually landed
 * makes the second POST cheap and the second status answer `session`).
 */
const BASE = (process.env.VODRIP_UI || 'http://127.0.0.1:7897/').trim().replace(/\/$/, '');
const URL = (process.argv[2] || process.env.VODRIP_PROBE_URL ||
  'https://www.twitch.tv/videos/2934308457').trim();
const BODY = { url: URL, crop_start: 0, crop_end: 0, prefer_height: 0 };
const statusUrl = `${BASE}/api/preview/warm/status?url=${encodeURIComponent(URL)}&session=1&prefer_height=0`;

const ms = (h) => Number(h).toFixed(1);
const now = () => Number(process.hrtime.bigint() / 1000000n);

async function post(path, body) {
  const t = now();
  const r = await fetch(BASE + path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(120000),
  });
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* printed raw below */ }
  return { wall: now() - t, status: r.status, json, text };
}

async function get(url) {
  const t = now();
  const r = await fetch(url, { signal: AbortSignal.timeout(30000) });
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* printed raw below */ }
  return { wall: now() - t, status: r.status, json, text };
}

async function session(tag) {
  const r = await post('/api/preview/session', BODY);
  const b = r.json || {};
  console.log(`${tag} POST /api/preview/session: wall=${ms(r.wall)}ms status=${r.status} ` +
    `server_resolve_ms=${ms(b.resolve_ms ?? -1)} session_id=${b.session_id || '-'} ` +
    `resolving=${b.resolving === true} master=${b.master_url || '-'}`);
  if (!r.json) console.log(`${tag} session raw: ${r.text.slice(0, 300)}`);
  return r;
}

async function status(tag) {
  const r = await get(statusUrl);
  const b = r.json || {};
  console.log(`${tag} GET warm/status?session=1: wall=${ms(r.wall)}ms status=${r.status} ` +
    `ready=${b.ready} head_mode=${b.head_mode ?? '-'} bytes=${b.bytes ?? 0} ` +
    `seconds=${b.seconds ?? 0} playlist_cached=${b.playlist_cached} ` +
    `session_available=${b.session_available} session=${b.session?.session_id || '-'} ` +
    `unavailable_reason=${b.unavailable_reason || '-'} session_error=${b.session_error || '-'}`);
  if (!r.json) console.log(`${tag} status raw: ${r.text.slice(0, 300)}`);
  return r;
}

console.log(`base=${BASE} url=${URL} body=${JSON.stringify(BODY)} at=${new Date().toISOString()}`);
const warm = await post('/api/preview/warm/vod', { url: URL, platform: 'twitch' });
console.log(`hover POST /api/preview/warm/vod: wall=${ms(warm.wall)}ms status=${warm.status} body=${warm.text.slice(0, 200)}`);
await status('before#1');
await session('click#1');
await status('after#1');
await session('control#2');
await status('after#2');
