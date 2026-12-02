// Raw CDP over the PAGE websocket. Promoted from tmp/ on 2026-11-15: it is the
// probe that survives a Playwright/CDP version drift (runs §101.2/§101.3).
// Playwright's connectOverCDP stalled against Chrome 157.0.8103.79 on 1.63.0
// (ws connects, target list never arrives) -- three attempts, 150 s each, while
// the page endpoint answered in milliseconds. 1.65.1 connects in 334 ms, and
// this file needs no client library at all: Node 24 ships WebSocket.


const APP_URL = process.env.VODRIP_PROBE_URL || 'http://127.0.0.1:7897/';
const CDP_PORT = Number(process.env.VODRIP_CDP_PORT || 9222);

if (process.argv.includes('--print-launch-options')) {
  console.log(JSON.stringify({
    script: 'probe-preview-matrix.mjs',
    surface: 'background-tab',
    target: 'Target.createTarget',
    background: true,
    activation: 'none',
    closesTarget: true,
    appUrl: APP_URL,
  }));
  process.exit(0);
}

// OWNER ORDER 2026-11-08: "agora tu vai parar de testar o vodrip NA MINHA CARA. tu
// vai testar ele EM BACKGROUND SEM EU VER." The old probe took the owner's own
// :7897 tab and activated it, which steals focus from whatever he is doing. This
// one creates its OWN target in the same browser with `background: true` (never
// activated, never focused), measures inside it, and closes it at the end -- the
// owner's tabs are never selected and never touched.
const ver = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/version`, { signal: AbortSignal.timeout(5000) })).json();
const bw = new WebSocket(ver.webSocketDebuggerUrl);
await new Promise((res, rej) => { bw.addEventListener('open', res); bw.addEventListener('error', rej); });
let bId = 0; const bPending = new Map();
bw.addEventListener('message', (ev) => {
  const d = JSON.parse(ev.data);
  if (d.id && bPending.has(d.id)) { bPending.get(d.id)(d); bPending.delete(d.id); }
});
const bsend = (method, params = {}, timeoutMs = 10000) => new Promise((res) => {
  const myId = ++bId;
  const done = (d) => { if (bPending.delete(myId)) res(d); };
  bPending.set(myId, done);
  bw.send(JSON.stringify({ id: myId, method, params }));
  setTimeout(() => done({}), timeoutMs);
});

const created = await bsend('Target.createTarget', { url: APP_URL, background: true });
const targetId = created?.result?.targetId;
if (!targetId) { console.log('NO-VERDICT: could not create a background tab'); bw.close(); process.exit(3); }

async function closeBackgroundTab() {
  try { await bsend('Target.closeTarget', { targetId }, 5000); } catch {}
  bw.close();
}

// The fresh target starts on about:blank; wait until it is on the app origin so the
// relative /api fetches below hit the app, not an error page.
const appOrigin = new URL(APP_URL).origin;
let tab = null;
const targetDeadline = Date.now() + 15000;
while (Date.now() < targetDeadline) {
  const list = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`, { signal: AbortSignal.timeout(5000) })).json().catch(() => []);
  tab = list.find(t => t.id === targetId);
  if (tab && (tab.url || '').startsWith(appOrigin)) break;
  await new Promise((r) => setTimeout(r, 100));
}
if (!tab || !(tab.url || '').startsWith(appOrigin)) {
  console.log('NO-VERDICT: background tab did not load the app');
  await closeBackgroundTab();
  process.exit(3);
}
console.log('SURFACE: background tab (never activated)', tab.url);

let ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.addEventListener('open', res); ws.addEventListener('error', rej); });
let id = 0; const pending = new Map();
ws.addEventListener('message', (ev) => {
  const d = JSON.parse(ev.data);
  if (d.id && pending.has(d.id)) { pending.get(d.id)(d); pending.delete(d.id); }
});
const send = (method, params = {}) => new Promise((res) => {
  const myId = ++id; pending.set(myId, res);
  ws.send(JSON.stringify({ id: myId, method, params }));
});
// Evaluate in the page and return the JSON result. `awaitPromise` lets the
// expression be an async IIFE that fetches.
async function evalInPage(expr) {
  const r = await send('Runtime.evaluate', {
    expression: expr, awaitPromise: true, returnByValue: true, timeout: 60000,
  });
  if (r.result?.exceptionDetails) return { error: r.result.exceptionDetails.text || 'exception' };
  return r.result?.result?.value;
}

// The background tab is ours and is ALWAYS closed, pass or fail: an abandoned tab
// is exactly the "a monte de aba" the owner complained about.
let exitCode = 0;
try {

const N = 5;
const shapeExpr = (url) => `(async () => {
  try {
    const r = await fetch(${JSON.stringify(url)}, { signal: AbortSignal.timeout(25000) });
    const reader = r.body.getReader(); const c = []; let got = 0;
    while (got < 512) { const { value, done } = await reader.read(); if (done) break; c.push(value); got += value.length; }
    await reader.cancel().catch(()=>{});
    const total = c.reduce((n,x)=>n+x.length,0);
    const buf = new Uint8Array(Math.min(total,512)); let off=0;
    for (const ch of c) { if(off>=buf.length)break; const t=Math.min(ch.length,buf.length-off); buf.set(ch.subarray(0,t),off); off+=t; }
    const txt = new TextDecoder().decode(buf.slice(0,300)).replace(/\\u0000/g,'');
    const ftyp = [...buf].some((_,i)=> i<32 && String.fromCharCode(...buf.slice(i,i+4))==='ftyp');
    // The PREFIX names what actually arrived. Measured 2026-11-16: a clip cell
    // reported SOME with no way to say why; without the bytes the only honest
    // word was "unplayable", which is the classification the instrument exists
    // to replace. Falsy bodies print as '' so a pass still reads clean.
    return { status: r.status, hls: txt.startsWith('#EXTM3U'), ftyp,
             head: txt.slice(0, 60).replace(/[^\x20-\x7e]/g, '.') };
  } catch (e) { return { error: String(e).slice(0,60) }; }
})()`;

const items = await evalInPage(`(async () => {
  const get = async (u) => { try { const j = await fetch(u,{signal:AbortSignal.timeout(40000)}).then(r=>r.json());
    return (j.videos||j.items||j.clips||[]).map(v=>({u:v.url,p:v.platform,k:v.content_kind})); } catch(e){ return []; } };
  return {
    twv: await get('/api/channel/videos?url=https://www.twitch.tv/gaules&twitch_login=gaules&content=vods&platforms=Twitch&limit=8'),
    twc: await get('/api/channel/clips?twitch_login=gaules&platforms=Twitch&limit=8'),
    kkv: await get('/api/channel/videos?url=https://kick.com/titiltei&kick_slug=titiltei&content=vods&platforms=Kick&limit=8'),
    kkc: await get('/api/channel/clips?kick_slug=titiltei&platforms=Kick&limit=8'),
    ytv: await get('/api/channel/videos?url=https://www.youtube.com/@caedrel&youtube_slug=caedrel&content=videos&platforms=YouTube&limit=8'),
    ytw: await get('/api/channel/videos?url=https://www.youtube.com/@caedrel&youtube_slug=caedrel&content=vods&platforms=YouTube&limit=8'),
  };
})()`);
const pick = (a,p) => (a||[]).find(x=>x.u && p(x));
const targets = {
  'twitch/vod':    pick(items.twv, x=>String(x.p).toLowerCase()==='twitch'),
  'twitch/clip':   pick(items.twc, x=>String(x.p).toLowerCase()==='twitch'),
  'kick/vod':      pick(items.kkv, x=>String(x.p).toLowerCase()==='kick'),
  'kick/clip':     pick(items.kkc, x=>String(x.p).toLowerCase()==='kick'),
  'youtube/vod':   pick(items.ytw, x=>String(x.p).toLowerCase()==='youtube'),
  'youtube/video': pick(items.ytv, x=>String(x.p).toLowerCase()==='youtube'),
};

const stat = (xs) => { const s=[...xs].sort((a,b)=>a-b); const q=p=>s[Math.min(s.length-1,Math.floor(p*s.length))];
  return { n:s.length, p50:q(0.5), p95:q(0.95), max:s[s.length-1], min:s[0] }; };
const rows = [];

for (const [cell, item] of Object.entries(targets)) {
  if (!item) { rows.push({ cell, unreachable: 'no row in the channel payload' }); continue; }
  const samples = [];
  for (let i=0;i<N;i++) {
    const s = await evalInPage(`(async () => {
      const t = performance.now();
      const r = await fetch('/api/preview/session',{method:'POST',headers:{'Content-Type':'application/json'},
        signal:AbortSignal.timeout(30000),body:JSON.stringify({url:${JSON.stringify(item.u)},prefer_height:360})}).then(x=>x.json());
      return { ms: Math.round(performance.now()-t), sid: r.session_id, err: r.detail };
    })()`);
    if (!s || !s.sid) { samples.push({ ms: s?.ms ?? 0, error: s?.err || 'no session' }); continue; }
    let m = await evalInPage(shapeExpr(`/api/preview/hls/${s.sid}/master.m3u8`));
    let playable = !!(m.hls||m.ftyp);
    if (m.status === 409) { m = await evalInPage(shapeExpr(`/api/preview/hls/${s.sid}/stream.mp4`)); playable = !!m.ftyp; }
    samples.push(m.error ? { ms: s.ms, error: m.error } : { ms: s.ms, playable });
  }
  const judged = samples.filter(x=>!x.error), errored = samples.length - judged.length;
  const bad = judged.filter(x=>!x.playable).map(x=>`${x.status}:${x.head||''}`);
  rows.push({ cell, ...stat(samples.map(x=>x.ms)), allPlayable: judged.length>0 && judged.every(x=>x.playable),
              errored, judged: judged.length, bad: bad.slice(0,2) });
}

// LIVE: warm the tile first, as the strip does, then sample the click.
// THE SLUG IS DISCOVERED, NOT HARDCODED. Measured 2026-11-16: a fixed
// `kick/titiltei` reported `kick/live` UNREACHABLE all day while `gaules` and
// `trainwreckstv` were live on Kick -- a hardcoded name turns "the channel I
// picked is offline" into "the platform has no live arm", which is the wrong
// finding. The app's own live-status map answers which channel to use.
const discovered = await evalInPage(`(async () => {
  const d = await fetch('/api/channels/live-status',{signal:AbortSignal.timeout(60000)}).then(r=>r.json()).catch(()=>null);
  const out = {twitch:null, kick:null, youtube:null};
  if (!d) return out;
  const norm = p => String(p||'').toLowerCase();
  for (const [cid, r] of Object.entries(d)) {
    for (const e of (r && r.live) || []) {
      if (!e || !e.is_live) continue;
      const p = norm(e.platform);
      const slug = e.channel || e.login || e.slug || (e.name || '').toLowerCase();
      if (!slug) continue;
      if (p==='twitch' && !out.twitch) out.twitch = slug;
      if (p==='kick' && !out.kick) out.kick = slug;
      if (p==='youtube' && !out.youtube) out.youtube = slug;
    }
  }
  return out;
})()`) || {};
const liveTargets = [
  ['twitch/live','twitch',discovered.twitch || 'gaules'],
  ['youtube/live','youtube',discovered.youtube || 'lofigirl'],
  ['kick/live','kick',discovered.kick || 'gaules'],
].filter(t => t[2]);
console.log('live targets: ' + liveTargets.map(t=>t[0]+'='+t[2]).join(', '));
for (const [, plat, slug] of liveTargets) {
  const q = plat==='kick'?`slug=${slug}`:plat==='twitch'?`login=${slug}`:`handle=${slug}`;
  await evalInPage(`fetch('/api/live/${plat}?${q}',{signal:AbortSignal.timeout(30000)}).then(r=>r.json()).catch(()=>null)`);
}
for (const [cell, plat, slug] of liveTargets) {
  const q = plat==='kick'?`slug=${slug}`:plat==='twitch'?`login=${slug}`:`handle=${slug}`;
  const samples = [];
  for (let i=0;i<N;i++) {
    const r = await evalInPage(`(async () => {
      const t0 = performance.now();
      const d = await fetch('/api/live/${plat}?${q}',{signal:AbortSignal.timeout(30000)}).then(x=>x.json());
      const resolve = Math.round(performance.now()-t0);
      if (!d.is_live || !d.url) return { resolve, notLive: true };
      const t1 = performance.now();
      const s = await fetch('/api/preview/live',{method:'POST',headers:{'Content-Type':'application/json'},
        signal:AbortSignal.timeout(30000),body:JSON.stringify({url:d.url,platform:${JSON.stringify(plat)},headers:d.headers||{}})}).then(x=>x.json());
      return { resolve, create: Math.round(performance.now()-t1), sid: s.session_id };
    })()`);
    if (!r || r.notLive) { samples.push({ notLive: true }); continue; }
    if (!r.sid) continue;
    const m = await evalInPage(shapeExpr(`/api/preview/hls/${r.sid}/master.m3u8`));
    samples.push({ ms: (r.resolve||0)+(r.create||0), playable: !!(m.hls||m.ftyp) });
  }
  const live = samples.filter(s=>!s.notLive);
  if (!live.length) { rows.push({ cell, unreachable: 'channel not live at measurement time' }); continue; }
  rows.push({ cell, ...stat(live.map(s=>s.ms)), allPlayable: live.every(s=>s.playable), errored: 0, judged: live.length });
}

const pad=(v,n)=>String(v).padEnd(n);
console.log('\n=== MATRIX, n='+N+' per cell (owner tab, raw CDP) ===');
console.log(pad('cell',15)+pad('n',4)+pad('p50',9)+pad('p95',9)+pad('max',9)+pad('min',9)+'playable  verdict');
let fails=0, measured=0;
for (const r of rows) {
  if (r.unreachable) { console.log(pad(r.cell,15)+'-   -        -        -        -        -         UNREACHABLE: '+r.unreachable); continue; }
  measured++;
  const ok = r.allPlayable && r.max <= 3000;
  if (!ok) fails++;
  console.log(pad(r.cell,15)+pad(r.n,4)+pad(r.p50,9)+pad(r.p95,9)+pad(r.max,9)+pad(r.min,9)+
              pad(r.allPlayable?'all':'SOME',10)+(ok?'PASS':'FAIL')+
              (r.bad && r.bad.length ? '   body: '+r.bad.join(' | ') : ''));
}
console.log(`\nMEASURED ${measured} cells | FAIL ${fails} | budget 3000 ms`);
ws.close();
exitCode = fails ? 1 : 0;
} finally {
  try { ws.close(); } catch {}
  await closeBackgroundTab();
}
process.exit(exitCode);
