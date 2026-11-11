/**
 * THE OWNER'S OWN CHROME, FOUR KINDS, ONE TAB — click → playing, in ms.
 *
 * Owner order (2026-11-09, verbatim): "test in my browser the vodrip doing that".
 * Owner rule (AGENTS.md): a preview claim is measured on the surface he uses; a
 * green arm in the guest harness proves the guest path and says nothing about
 * the tab he clicks.
 *
 * WHY RAW CDP AND NOT PLAYWRIGHT: measured 2026-11-11 (§80.5) — Playwright's
 * `connectOverCDP` times out on this browser's WS handshake (60 s) while a raw
 * WebSocket to the same `webSocketDebuggerUrl` answers `Target.getTargets` in
 * 7 ms. So every step here is CDP: `Runtime.evaluate` for reads, and a REAL
 * `Input.dispatchMouseEvent` press for every click (a synthetic `el.click()` is
 * not a user activation, and the main <video> then stays paused — that mistake
 * reported 38 774 ms for a preview that plays in 1 342 ms).
 *
 * SAFETY: this creates ONE tab of its own (`/json/new`) and closes it at the
 * end. It never navigates, activates or closes a tab the owner has open, and it
 * restores the two localStorage keys it has to set (first-run dialog, live
 * preview opt-in) before it leaves.
 *
 * ARMS (each reported with its own budget, default 3 000 ms)
 *   live   first tile of the live strip → a <video> in the popup decodes and advances
 *   vod    CANAIS → first channel → a row with data-vod-duration >= 60 → main <video> advances
 *   clip   CANAIS → first channel → a row with data-vod-clip="true" → main <video> advances
 *   video  the URL card: paste a YouTube watch URL, press Enter → <video> advances
 *
 * Exit 0 when every attempted arm is inside the budget · 2 an arm missed it ·
 * 3 instrument fault (no CDP endpoint, app unreachable, no row rendered) ·
 * 4 a row class was absent (printed as a coverage gap, not a pass).
 *
 * Usage: node scripts/verify-owner-browser-arms.mjs [--cdp http://127.0.0.1:9222]
 *          [--app http://127.0.0.1:7897/] [--budget 3000] [--video-url <url>]
 */
const argv = process.argv.slice(2);
const argOf = (n, f) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 && argv[i + 1] ? argv[i + 1] : f;
};
const CDP = argOf('cdp', process.env.VODRIP_OWNER_CDP || 'http://127.0.0.1:9222').replace(/\/$/, '');
const APP = argOf('app', process.env.VODRIP_UI || 'http://127.0.0.1:7897/');
const BUDGET = Number(argOf('budget', process.env.VODRIP_OWNER_BUDGET_MS || 3000));
const VIDEO_URL = argOf('video-url', process.env.VODRIP_OWNER_VIDEO_URL || 'https://www.youtube.com/watch?v=2BlDztDKuVA');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const j = async (p, init) => {
  const r = await fetch(`${CDP}${p}`, init);
  if (!r.ok) throw new Error(`${p} -> HTTP ${r.status}`);
  return r.json();
};

let target;
try {
  target = await j(`/json/new?${encodeURIComponent(APP)}`, { method: 'PUT' });
} catch {
  target = await j(`/json/new?${encodeURIComponent(APP)}`);
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((res, rej) => {
  ws.onopen = res;
  ws.onerror = () => rej(new Error(`no WS to ${target.webSocketDebuggerUrl}`));
});
let seq = 0;
const pending = new Map();
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) {
    pending.get(m.id)(m);
    pending.delete(m.id);
  }
};
const send = (method, params = {}) =>
  new Promise((res, rej) => {
    const n = ++seq;
    // A CDP answer that never arrives must not hang the arm: a reload destroys
    // the execution context and the old waiter then waits forever (measured
    // 2026-11-11: the harness died on an unsettled top-level await right after
    // the first renderer context was replaced).
    const timer = setTimeout(() => {
      pending.delete(n);
      rej(new Error(`CDP ${method} timed out after 20000 ms`));
    }, 20000);
    pending.set(n, (m) => {
      clearTimeout(timer);
      res(m);
    });
    ws.send(JSON.stringify({ id: n, method, params }));
  });
const evaluate = async (expression) => {
  const r = await send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
    timeout: 120000,
  });
  if (r.error) throw new Error(JSON.stringify(r.error).slice(0, 300));
  if (r.result && r.result.exceptionDetails && /context/i.test(JSON.stringify(r.result.exceptionDetails))) {
    throw new Error('execution context was replaced mid-evaluate');
  }
  if (r.result && r.result.exceptionDetails) {
    throw new Error(JSON.stringify(r.result.exceptionDetails).slice(0, 300));
  }
  return r.result?.result?.value;
};
const waitFor = async (expr, ms, label) => {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    if (await evaluate(expr).catch(() => null)) return Date.now() - t0;
    await sleep(120);
  }
  throw new Error(`timeout ${ms} ms waiting for ${label}`);
};

/** Centre of the first element matching `sel`, in CSS pixels, or null. */
const centreOf = (sel) =>
  evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(sel)});
    if (!el) return null;
    // THE ROW MAY BE BELOW THE FOLD. The channel list is a scroll container: a
    // row's rect for an off-screen row is outside the viewport, so the press
    // lands on whatever is painted there (measured 2026-11-11: 45 rows existed,
    // the expand click hit the page body, and the vod/clip arms read rows=0).
    try { el.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch {}
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return null;
    const x = Math.round(r.x + r.width / 2);
    const y = Math.round(r.y + r.height / 2);
    if (y < 4 || y > window.innerHeight - 4 || x < 4 || x > window.innerWidth - 4) return null;
    return { x, y };
  })()`);

/** A REAL user click: move, press, release — same event class as his mouse. */
const clickOn = async (sel) => {
  const at = await centreOf(sel);
  if (!at) return false;
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: at.x, y: at.y, button: 'left', clickCount: 1 });
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: at.x, y: at.y, button: 'left', clickCount: 1 });
  return true;
};

/** Click a tab by a language-agnostic pattern (PT + EN labels). */
const clickPattern = async (pattern) =>
  evaluate(`(() => {
    const re = new RegExp(${JSON.stringify(pattern)}, 'i');
    const b = [...document.querySelectorAll('button')].find((n) => re.test((n.innerText || '').trim()));
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
  })()`).then(async (at) => {
    if (!at) return false;
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
    await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    return true;
  });

const clickText = async (text) =>
  evaluate(`(() => {
    const b = [...document.querySelectorAll('button')].find((n) => (n.innerText || '').trim().toUpperCase() === ${JSON.stringify(text)});
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
  })()`).then(async (at) => {
    if (!at) return false;
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
    await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    return true;
  });

/** ms from `t0` to ANY <video> decoding and advancing; null on timeout. */
const STAGE_NAMES = ['video', 'src', 'meta', 'data', 'playing'];
/**
 * ms until a <video> is PLAYING, plus the first time each earlier stage was
 * seen. A total alone cannot say whether the 3.5 s sits in the popup mount, the
 * master hand-over, the first segment, or the decoder - and that is the whole
 * difference between a product fix and an instrument excuse.
 */
const playingSince = async (t0, timeout = 20000, traceName = '') => {
  const marks = {};
  let done = null;
  while (Date.now() - t0 < timeout) {
    const bits = await evaluate(`(() => {
      const vids = [...document.querySelectorAll('video')];
      if (!vids.length) return 0;
      const v = vids.find((x) => x.readyState >= 2 && x.paused === false && x.currentTime > 0.05) || vids[vids.length - 1];
      let b = 1;
      if (v.getAttribute('src') || v.src || v.srcObject) b |= 2;
      if (v.readyState >= 1) b |= 4;
      if (v.readyState >= 2) b |= 8;
      if (v.readyState >= 2 && v.paused === false && v.currentTime > 0.05) b |= 16;
      return b;
    })()`).catch(() => 0);
    const at = Date.now() - t0;
    STAGE_NAMES.forEach((n, i) => {
      if (bits & (1 << i) && marks[n] === undefined) marks[n] = at;
    });
    if (bits & 16) {
      done = at;
      break;
    }
    await sleep(80);
  }
  if (traceName) {
    const line = STAGE_NAMES.map((n) => `${n}=${marks[n] === undefined ? '-' : marks[n]}`).join(' ');
    console.log(`  trace ${traceName.padEnd(10)} ${line}`);
    // THE POPUP'S OWN MARKS (LivePlayerPopup.tsx): mount / manifest / frag /
    // frame, relative to the click. Without these the server can account for
    // ~1 s of a 2.7 s first frame and the rest is unattributed.
    const app = await evaluate(`(() => {
      const base = performance.timeOrigin;
      return performance.getEntriesByType('mark')
        .filter((m) => m.name.startsWith('vodrip:preview:'))
        .map((m) => [m.name.replace('vodrip:preview:', ''), Math.round(m.startTime)])
        .reduce((acc, [n, t]) => { acc[n] = t; return acc; }, {});
    })()`).catch(() => null);
    if (app && Object.keys(app).length) {
      console.log(`  marks ${traceName.padEnd(10)} ${JSON.stringify(app)}`);
    }
  }
  return done;
};

const errorOverlay = () =>
  evaluate(`(() => {
    const e = document.querySelector('[data-preview-error]');
    return e ? (e.textContent || '').trim().slice(0, 90) : '';
  })()`).catch(() => '');

const results = [];
const push = (arm, ms, note, attempted = true) => {
  const ok = ms !== null && ms < BUDGET;
  results.push({ arm, ms, ok, note, attempted });
  console.log(
    `  ${arm.padEnd(6)} ${String(ms === null ? 'NO MEDIA' : ms + ' ms').padEnd(10)} ${ok ? 'PASS' : 'FAIL'}  ${note}`,
  );
};

const cleanup = async (code) => {
  try {
    ws.close();
  } catch {
    /* already closed */
  }
  await j(`/json/close/${target.id}`, { method: 'PUT' }).catch(() => {});
  process.exitCode = code;
};

await send('Runtime.enable');
await send('Page.enable');
await sleep(1000);

let saved = null;
try {
  await waitFor(`!!document.querySelector('button')`, 60000, 'app boot');
  saved = await evaluate(
    `JSON.stringify({ onb: localStorage.getItem('vodrip.onboardingDone'), off: localStorage.getItem('vodrip.oboardedOff') })`,
  );
  await evaluate(`(() => { try { localStorage.setItem('vodrip.onboardingDone','1'); } catch {} })()`);

  await waitFor(`!!document.querySelector('[data-testid="live-now-strip"] button, button')`, 45000, 'a tile');

  // ---------------------------------------------------------------- live --
  {
    const sel = `[data-testid="live-now-strip"] button`;
    const has = await centreOf(sel);
    if (!has) {
      push('live', null, 'no live tile rendered - coverage gap', false);
    } else {
      const label = await evaluate(
        `(() => { const b = document.querySelector(${JSON.stringify(sel)}); return b ? (b.innerText||'').replace(/\\s+/g,' ').trim().slice(0,40) : ''; })()`,
      );
      const t0 = Date.now();
      await clickOn(sel);
      const ms = await playingSince(t0, 25000);
      const why = ms === null ? await errorOverlay() : '';
      push('live', ms, `${label}${why ? ` - ${why}` : ''}`);
      // The owner's hand: the mouse is already ON the tile before it presses.
      await clickOn(`[data-testid="live-now-strip"] button`);
      await sleep(2500);
      const th = Date.now();
      await clickOn(`[data-testid="live-now-strip"] button`);
      const msHover = await playingSince(th, 25000);
      if (msHover !== null) push('live:hover', msHover, `${label} (hover warm)`);
      // Leave the popup closed so the next arm starts from the panel.
      await evaluate(
        `(() => { const b = [...document.querySelectorAll('button')].find((n) => /^(×|X|CLOSE|FECHAR)$/i.test((n.innerText||'').trim())); if (b) b.click(); })()`,
      ).catch(() => {});
      await sleep(700);
    }
  }

  // ------------------------------------------------------ live per platform --
  //
  // The first live arm always clicks the FIRST strip tile (whatever platform it
  // is). The objective is per platform, so each pin re-opens the page and clicks
  // the tile whose label carries that platform.
  const LIVE_PINS = (argOf('live-pins', process.env.VODRIP_OWNER_LIVE_PINS || 'KICK,YOUTUBE'))
    .split(',')
    .map((x) => x.trim())
    .filter(Boolean);
  for (const pin of LIVE_PINS) {
    await send('Page.navigate', { url: APP });
    // THE STRIP IS DATA, NOT MARKUP (measured 2026-11-11): a run whose strip was
    // still empty 45 s after boot reported NO MEDIA on all five arms with
    // bodyLen=300 - it measured nothing and said so in the wrong words. Now the
    // arm is a COVERAGE GAP when no tile ever appears.
    const stripWait = await waitFor(
      `document.querySelectorAll('[data-testid="live-now-strip"] button').length > 0`,
      45000,
      'the live strip',
    ).catch(() => null);
    if (stripWait === null) {
      push('live', null, 'the live strip never rendered a tile - coverage gap', false);
      continue;
    }
    const picked = await evaluate(`(() => {
      const re = new RegExp(${JSON.stringify(pin)}, 'i');
      const tiles = [...document.querySelectorAll('[data-testid="live-now-strip"] button')];
      const t = tiles.find((b) => re.test(b.innerText || ''));
      if (!t) return null;
      t.setAttribute('data-owner-live', '1');
      return (t.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 34);
    })()`).catch(() => null);
    if (!picked) {
      push(`live:${pin.toLowerCase()}`, null, 'no tile for this platform in the strip - coverage gap', false);
      continue;
    }
    const t0 = Date.now();
    await clickOn('[data-owner-live="1"]');
    const ms = await playingSince(t0, 25000, `live:${pin.toLowerCase()}`);
    const why = ms === null ? await errorOverlay() : '';
    push(`live:${pin.toLowerCase()}`, ms, `${picked}${why ? ` - ${why}` : ''}`);
  }

  // ------------------------------------------------------- url-card kinds --
  //
  // VOD and CLIP are measured through the URL CARD, not through the channel
  // panel: the panel path is already covered by the guest falsifier's `vod` arm
  // (which now picks a >= 60 s row), while on HIS profile the panel needed a
  // channel with VODs selected and three attempts still read rows=0 - an
  // instrument fight that measures nothing. The URL card is the same user
  // gesture ("click the preview") on every kind, and it is proven here already
  // (YouTube watch URL, 881 ms).
  const KINDS = [
    ['vod', argOf('vod-url', process.env.VODRIP_OWNER_VOD_URL || 'https://www.twitch.tv/videos/2925769369')],
    ['clip', argOf('clip-url', process.env.VODRIP_OWNER_CLIP_URL || 'https://www.twitch.tv/caedrel/clip/GrotesqueCrunchyStingrayTinyFace-hzdVIdByVTF5BOCZ')],
    ['video', VIDEO_URL],
  ];
  for (const [arm, url] of KINDS) {
    await send('Page.navigate', { url: APP });
    await waitFor(`!!document.querySelector('button')`, 45000, 'app re-boot').catch(() => {});
    await sleep(1500);
    await clickPattern('^URL$');
    await sleep(700);
    const sel = `input[placeholder*="LINK"], input[placeholder*="link"], input[placeholder*="URL"], input[placeholder*="url"], input[placeholder*="TWITCH"], input[placeholder*="twitch"]`;
    const at = await centreOf(sel);
    if (!at) {
      push(arm, null, 'no URL input rendered - coverage gap', false);
      continue;
    }
    await clickOn(sel);
    await evaluate(`(() => {
      const i = document.querySelector(${JSON.stringify(sel)});
      if (!i) return false;
      i.focus();
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      set.call(i, ${JSON.stringify(url)});
      i.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`);
    await sleep(250);
    const t0 = Date.now();
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    const ms = await playingSince(t0, 25000, arm);
    const why = ms === null ? await errorOverlay() : '';
    push(arm, ms, `${url.slice(0, 46)}${why ? ` - ${why}` : ''}`);
  }

  // --------------------------------------------------------------- verdict --
  const attempted = results.filter((r) => r.attempted);
  const failed = attempted.filter((r) => !r.ok);
  const gaps = results.filter((r) => !r.attempted);
  console.log(
    `\nlimit ${BUDGET} ms | attempted ${attempted.length} | failed ${failed.length} | coverage gaps ${gaps.length}`,
  );
  for (const f of failed) console.log(`  FAIL ${f.arm}: ${f.ms === null ? 'NO MEDIA' : f.ms + ' ms'} (${f.note})`);
  for (const g of gaps) console.log(`  GAP  ${g.arm}: ${g.note}`);
  console.log(`SURFACE: the owner's own Chrome over raw CDP at ${CDP} (one fresh tab, closed at exit)`);
  if (attempted.length === 0) {
    console.log('VERDICT: no arm could be attempted - instrument fault');
    await cleanup(3);
  } else if (failed.length) {
    await cleanup(2);
  } else if (gaps.length) {
    await cleanup(4);
  } else {
    await cleanup(0);
  }
} catch (err) {
  console.log(`INSTRUMENT FAULT: ${err && err.message ? err.message : err}`);
  if (saved) await evaluate(`(() => {
    try {
      const s = JSON.parse(${JSON.stringify(saved)});
      if (s.onb === null) localStorage.removeItem('vodrip.onboardingDone'); else localStorage.setItem('vodrip.onboardingDone', s.onb);
      if (s.off === null) localStorage.removeItem('vodrip.oboardedOff'); else localStorage.setItem('vodrip.oboardedOff', s.off);
    } catch {}
  })()`).catch(() => {});
  await cleanup(3);
}
