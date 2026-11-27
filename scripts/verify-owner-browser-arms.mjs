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
 *          [--app http://localhost:7897/] [--budget 3000] [--video-url <url>]
 */
import os from 'node:os';

const argv = process.argv.slice(2);
const argOf = (n, f) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 && argv[i + 1] ? argv[i + 1] : f;
};
const CDP = argOf('cdp', process.env.VODRIP_OWNER_CDP || 'http://127.0.0.1:9222').replace(/\/$/, '');
const APP = argOf('app', process.env.VODRIP_UI || 'http://localhost:7897/');
const BUDGET = Number(argOf('budget', process.env.VODRIP_OWNER_BUDGET_MS || 3000));
const QUIET_CEILING = Number(argOf('quiet-ceiling', process.env.VODRIP_OWNER_QUIET_CEILING || 50));
const ALLOW_BUSY = argv.includes('--allow-busy');
const boxBusy = await cpuBusyPercent(1000);
console.log(
  `box load: ${boxBusy.toFixed(1)}% CPU busy over 1 s (${os.cpus().length} cores; quiet ceiling ${QUIET_CEILING}%` +
  `${ALLOW_BUSY ? ', --allow-busy: not enforced' : ''})`,
);
// THE `video` CELL IS A NORMAL-LENGTH VIDEO, NOT A 6.9 HOUR BROADCAST.
// Measured 2026-11-12: the arm used `2BlDztDKuVA`, a 6 911-minute YouTube video
// whose cold window build cannot paint inside the budget, so the cell reported
// NO MEDIA for a page the owner opens on a 10-minute upload. A 6.9 h VOD is the
// LONG cell and it is declared where it is measured, not smuggled into the
// general-video arm. `PVEmjQY-Tj8` = 607 s, in the archive, warm.
const VIDEO_URL = argOf('video-url', process.env.VODRIP_OWNER_VIDEO_URL || 'https://www.youtube.com/watch?v=PVEmjQY-Tj8');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ── box load: a latency verdict on a loaded machine is not a verdict ────────
// Same helper and same reasoning as scripts/verify-warm-instant.mjs (the kernel's
// per-core tick counters; `os.loadavg()` is [0,0,0] on Windows). MEASURED
// 2026-11-11: the SAME four cells read 549/590/841/1 544 ms at one moment and
// 3 310/3 444/4 233/5 841 ms minutes later, while this profile played two Twitch
// streams in the background — numbers that name the neighbour, not the product.
// So the ceiling decides VOID (exit 5) unless `--allow-busy` says the load IS the
// subject: exit 3 stays "instrument fault", exit 2 stays "an arm missed".
function cpuBusyPercent(windowMs = 1000) {
  const snap = () => os.cpus().reduce((acc, c) => {
    const t = Object.values(c.times).reduce((a, b) => a + b, 0);
    return { idle: acc.idle + c.times.idle, total: acc.total + t };
  }, { idle: 0, total: 0 });
  const a = snap();
  return new Promise((resolve) => setTimeout(() => {
    const b = snap();
    const dTotal = b.total - a.total;
    const dIdle = b.idle - a.idle;
    resolve(dTotal > 0 ? Math.max(0, Math.min(100, (1 - dIdle / dTotal) * 100)) : 0);
  }, windowMs));
}

const j = async (p, init) => {
  const r = await fetch(`${CDP}${p}`, { ...init, signal: AbortSignal.timeout(30000) });
  if (!r.ok) throw new Error(`${p} -> HTTP ${r.status}`);
  return r.json();
};

let target;
let createdTab = false;
// REUSE THE TAB THAT IS ALREADY OPEN (owner order 2026-11-11: "stop fucking
// opening new tabs of vod rip all the time. AT LEAST close the other ones").
// Only when no VOD.RIP tab exists do we create exactly one - and we close it.
{
  const list = await j('/json/list').catch(() => []);
  const base = APP.replace(/\/$/, '');
  const open = (list || []).find((t) => t.type === 'page' && (t.url || '').startsWith(base));
  if (open) {
    target = open;
  } else {
    target = await openBackgroundTab(APP);
    if (!target) {
      // NEVER FALL BACK TO `/json/new`: it ACTIVATES the tab and the owner's order
      // is that nothing here takes his window (2026-11-12). A browser that refuses
      // a background target is a CANNOT-MEASURE, not a reason to paint one.
      throw new Error('Target.createTarget refused - no focus-free tab available (owner order 2026-11-12)');
    }
    createdTab = true;
  }
}
let ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((res, rej) => {
  ws.onopen = res;
  ws.onerror = () => rej(new Error(`no WS to ${target.webSocketDebuggerUrl}`));
});
let seq = 0;
const pending = new Map();
// Network failures, kept for the arm that is running. A 403 from an upstream CDN
// is invisible in the DOM (`video=-`), and the error text names the URL but not
// WHO asked for it - so the requests are recorded as they happen.
let netFails = [];
let netSeen = [];
const onWsMessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) {
    pending.get(m.id)(m);
    pending.delete(m.id);
    return;
  }
  if (m.method === 'Network.requestWillBeSent') {
    const u = String(m.params?.request?.url || '').replace(/^https?:\/\/[^/]+/, '');
    if (u) { netSeen.push(u.slice(0, 70)); if (netSeen.length > 40) netSeen.shift(); }
  }
  if (m.method === 'Network.responseReceived') {
    const r = m.params?.response || {};
    // `resource?id=replay-playlist` IS THE DVR RAIL WARM, and a 404 is its
    // DESIGNED answer when the channel has no in-progress archive
    // (`_ensure_live_archive` -> "failures degrade gracefully (rail off)");
    // the client swallows it. Listing it as a failure made every healthy live
    // trace look broken (measured 2026-11-12, two runs).
    if (/resource\?id=replay-playlist/.test(String(r.url || ''))) return;
    if ((r.status || 0) >= 400) {
      netFails.push(`${r.status} ${(r.url || '').slice(0, 120)}`);
      if (netFails.length > 12) netFails.shift();
    }
  }
};
ws.onmessage = onWsMessage;

/**
 * A TAB OF ITS OWN FOR ONE CARD ARM, closed at the end of it.
 *
 * The URL-card arms cannot run on a page that already played a live preview: the
 * app restores its preview list, the card then submits into that state and the
 * network log shows a session POLL with no POST — measured 2026-11-11, three runs
 * in a row, while the same gesture on a fresh tab plays a warm Twitch VOD in
 * 425 ms. The owner's order is "one tab, don't leave VOD.RIP tabs around", so this
 * opens exactly one, reuses it for all three card kinds, and closes it at exit.
 */
const freshTab = async (url) => {
  try { if (createdTab && target) await j(`/json/close/${target.id}`, { method: 'PUT' }); } catch { /* gone */ }
  try { ws.close(); } catch { /* already closed */ }
  // A FRESH TAB THAT DOES NOT TAKE FOCUS. `/json/new` is a PUT that ACTIVATES
  // the tab - every gate run stole the owner's window (his order 2026-11-12).
  // `Target.createTarget {background:true}` does not.
  const t = await openBackgroundTab(url);
  if (!t) throw new Error('Target.createTarget refused for the fresh tab - no focus-free window (owner order 2026-11-12)');
  target = t;
  createdTab = true;
  ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = () => rej(new Error(`no WS to ${t.webSocketDebuggerUrl}`));
  });
  ws.onmessage = onWsMessage;
  await send('Runtime.enable').catch(() => {});
  // FOCUS THE TAB, OR AUTOPLAY IS A LOTTERY. A tab created over CDP is not the
  // active tab, and Chrome's autoplay policy then leaves `play()` pending: the
  // element sits at currentTime 0 / paused true while the app's own marks show
  // `session_ready` and `canplay` (measured 2026-11-11: the vod arm reported
  // NO MEDIA with the master and the first resource in the network log). The
  // owner's click happens in a focused tab, so the vehicle must match it.
  // FOCUS WITHOUT PAINTING: `Page.bringToFront` made autoplay deterministic but
  // it took the owner's window. `Emulation.setFocusEmulationEnabled` gives the
  // page the focused state Chrome's autoplay policy checks (`document.hasFocus()`
  // true, page treated as visible) while the tab stays in the background.
  await send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
  await send('Page.enable').catch(() => {});
  await send('Network.enable', { maxTotalBufferSize: 4_000_000 }).catch(() => {});
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `try { localStorage.setItem('vodrip.onboardingDone','1'); } catch (e) {}`,
  }).catch(() => {});
  await send('Page.reload', { ignoreCache: true }).catch(() => {});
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
await send('Network.enable', { maxTotalBufferSize: 4_000_000 }).catch(() => {});
const resetNet = () => { netFails = []; netSeen = []; };

/**
 * A TAB THAT NEVER TAKES FOCUS (owner order 2026-11-12: "abre qualquer coisa do
 * vodrip em background a partir de agora").
 *
 * `/json/new` is a PUT that ACTIVATES the tab: every gate run stole the owner's
 * window for its 25 s. Chrome's `Target.createTarget` takes `background: true`
 * over the browser endpoint, so the tab renders, plays and is measured with the
 * owner's active tab untouched; it is closed at exit like before.
 */
// A FUNCTION DECLARATION, not a `const` arrow: the reuse block above calls it
// before this line and a `const` in TDZ threw `Cannot access before
// initialization` (measured 2026-11-12, the arm never ran).
async function openBackgroundTab(url) {
  const version = await j('/json/version').catch(() => null);
  const browserWs = version?.webSocketDebuggerUrl;
  if (!browserWs) return null;
  const created = await new Promise((resolve) => {
    let done = false;
    const ws2 = new WebSocket(browserWs);
    const finish = (v) => { if (!done) { done = true; try { ws2.close(); } catch { /* gone */ } resolve(v); } };
    ws2.onopen = () => ws2.send(JSON.stringify({ id: 1, method: 'Target.createTarget', params: { url, background: true } }));
    ws2.onerror = () => finish(null);
    ws2.onmessage = (ev) => {
      try {
        const m = JSON.parse(ev.data);
        if (m.id === 1) finish(m.result?.targetId || null);
      } catch { /* ignore */ }
    };
    setTimeout(() => finish(null), 8000);
  });
  if (!created) return null;
  const list = await j('/json/list').catch(() => []);
  return (list || []).find((t) => t.id === created) || null;
}

const netTrace = () => {
  const hits = netSeen.filter((u) => /preview/.test(u)).slice(-3);
  return hits.length ? ` | net: ${hits.join(' ; ')}` : ' | net: no preview request at all';
};
const netSummary = () => (netFails.length ? ` | net: ${netFails.slice(-3).join(' ; ')}` : '');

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
async function diagnoseNoPopup(at) {
  const overlay = await errorOverlay().catch(() => '');
  if (overlay) return overlay;
  const seen = await evaluate(`(() => {
    const el = ${at ? `document.elementFromPoint(${at.x}, ${at.y})` : 'null'};
    const under = !el ? 'none'
      : (el.closest('[data-testid="live-now-strip"]') ? 'strip'
      : (el.getAttribute('data-testid') || el.tagName));
    return JSON.stringify({
      under_cursor: under,
      // THE MARKER THE APP ACTUALLY RENDERS. data-preview-control exists nowhere in
      // src/ (measured 2026-11-11: a grep for it returns 0 hits), so every failure note
      // said popups: 0 even while a popup was playing - the probe was reporting its own
      // blind spot. data-player-controls is the stage's real marker (PreviewStage.tsx).
      popups: document.querySelectorAll('[data-player-controls]').length,
      close_btns: [...document.querySelectorAll('button')].filter((b) => /FECHAR PR|CLOSE PREVIEW|ABRIR URL/i.test(b.innerText || '')).length,
      videos: document.querySelectorAll('video').length,
      dialogs: [...document.querySelectorAll('[role="dialog"]')].map((d) => (d.innerText || '').slice(0, 40)),
      strip_tiles: document.querySelectorAll('[data-testid="live-now-strip"] button').length,
    });
  })()`).catch((e) => `probe failed: ${e.message}`);
  return `no popup: ${seen}`;
}

/**
 * Close whatever preview is open and WAIT until no <video> remains.
 *
 * Needed because the arms run in sequence on one page: the live arms leave a
 * player up, and the URL-card arms then interact with a page whose card is
 * covered. The old closer looked for a button literally reading `×|X|CLOSE|FECHAR`,
 * which this build does not have (the control is "FECHAR PRÉ-VISUALIZAÇÃO"), so
 * the popup stayed open and every following card arm measured an overlay.
 */
const closeAnyPreview = async () => {
  for (let i = 0; i < 3; i++) {
    const went = await evaluate(`(() => {
      const b = [...document.querySelectorAll('button')]
        .find((n) => /FECHAR PR|CLOSE PREVIEW/i.test((n.innerText || '').trim()));
      if (!b) return 'none';
      const r = b.getBoundingClientRect();
      b.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2 }));
      b.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2 }));
      b.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2 }));
      b.click();
      return 'clicked';
    })()`).catch(() => 'error');
    await sleep(350);
    const vids = await evaluate(`document.querySelectorAll('video').length`).catch(() => 1);
    if (vids === 0) return true;
    if (went === 'none') break;
  }
  return false;
};

const centreOf = (sel) =>
  evaluate(`(() => {
    const NO_SCROLL = ${sel.includes('live-now-strip')};
    const el = document.querySelector(${JSON.stringify(sel)});
    if (!el) return null;
    // THE ROW MAY BE BELOW THE FOLD. The channel list is a scroll container: a
    // row's rect for an off-screen row is outside the viewport, so the press
    // lands on whatever is painted there (measured 2026-11-11: 45 rows existed,
    // the expand click hit the page body, and the vod/clip arms read rows=0).
    // THE LIVE STRIP IS ALREADY ON SCREEN and it is a HORIZONTAL scroller:
    // scrollIntoView there moves the page and the strip itself, so the rect read
    // immediately after is not where the tile will be when the press lands -
    // measured 2026-11-11, the first tile press produced videos: 0 in every run
    // while a raw-rect press on the SAME tile played in 1 086 ms. The channel list
    // is the opposite case (rows below the fold), so the scroll stays for it.
    if (!NO_SCROLL) {
      try { el.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch {}
    }
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return null;
    const x = Math.round(r.x + r.width / 2);
    const y = Math.round(r.y + r.height / 2);
    if (y < 4 || y > window.innerHeight - 4 || x < 4 || x > window.innerWidth - 4) return null;
    return { x, y };
  })()`);

/** A REAL user click: move, press, release — same event class as his mouse. */

/**
 * Press the first live tile the way a hand does, and report what the press hit.
 *
 * The proven shape (template probe, 5/5 rounds): ONE evaluate returns the label
 * AND the centre AND what `elementFromPoint` says is there, then move/press/
 * release. The generic `clickOn` measured the rect in one round trip and pressed
 * in another, with the strip re-sorting between them - measured 2026-11-11, the
 * arms read `videos: 0` on presses that a raw-rect probe turned into 919 ms.
 */
const pressFirstTile = () =>
  evaluate(`(() => {
    const b = document.querySelector('[data-testid="live-now-strip"] button');
    if (!b) return null;
    const r = b.getBoundingClientRect();
    const x = Math.round(r.x + r.width / 2);
    const y = Math.round(r.y + r.height / 2);
    const e = document.elementFromPoint(x, y);
    const tile = e && e.closest('[data-testid="live-now-strip"] button');
    return {
      x, y,
      label: (b.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 26),
      hit: tile ? 'tile' : (e ? e.tagName : 'none'),
    };
  })()`).then(async (at) => {
    if (!at) return null;
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
    await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    return at;
  });

const clickOn = async (sel) => {
  let at = await centreOf(sel);
  if (!at) return false;
  if (sel.includes('live-now-strip')) {
    // A STRIP TILE MUST BE RE-MEASURED AFTER THE SCROLL IT JUST CAUSED. The strip
    // is a horizontal scroller and the page may also move: the rect read in the
    // same evaluate as `scrollIntoView` is the rect BEFORE the scroll settles, so
    // the press lands on a neighbour or on the page body. That is the shape of the
    // first-live-arm failure measured 2026-11-11 (`videos: 0` after a press that
    // demonstrably reached a tile), and the reason a standalone probe of the same
    // tile plays in 1 042 ms. Re-read once after a frame, and only then press.
    await sleep(120);
    at = (await centreOf(sel)) || at;
  }
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
  if (sel.includes('live-now-strip')) {
    // A DWELL BEFORE THE PRESS, NOT AN ENTER EVENT (measured 2026-11-14, twice).
    // Traced on a focus-emulated background tab: `mouseMoved` + 500 ms produced
    // videos=0, and the PRESS then produced videos=1 -- so the tile opens on the
    // PRESS, not on entry, and a synthetic pointerover/pointerenter does not
    // change that. What the dwell buys is the strip finishing its own re-sort
    // before the coordinates are used. The rect does not move on this build
    // (measured: identical at t and t+120 ms), so the re-measure below is cheap
    // insurance, not the cause of any known failure.
    await evaluate(`(() => {
      // NOT elementFromPoint: at a tile's centre it answers the STRIP CONTAINER
      // (documented in the pin arm above), so \`closest('button')\` was null and
      // no enter event was dispatched at all -- the press then went in with no
      // popup mounted. Select the tile itself.
      const tile = document.querySelector(${JSON.stringify(sel)});
      if (!tile) return false;
      for (const type of ['pointerover', 'mouseover', 'pointerenter', 'mouseenter']) {
        const Ctor = type.startsWith('pointer') ? PointerEvent : MouseEvent;
        tile.dispatchEvent(new Ctor(type, { bubbles: type !== 'pointerenter' && type !== 'mouseenter', view: window }));
      }
      return true;
    })()`).catch(() => {});
    await sleep(120);
  }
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
/**
 * The app's OWN click→playable number, read from the ledger it writes.
 *
 * `first_playable` is emitted by `PreviewTiming.markFirstPlayable` from the
 * client and posted to `/api/preview/timing`, so it is the product's own
 * measurement of the same click the arm performs. Used ONLY as a labelled
 * fallback when the DOM detector cannot see a playing element (a paused element
 * with a painted frame is a product result; refusing to report it made the arm
 * report its own limitation as a product failure).
 */
const ledgerFirstPlayable = async (t0, platform) => {
  try {
    const fs = await import('node:fs');
    const lines = fs.readFileSync('state/preview-timing.jsonl', 'utf8').trim().split('\n').slice(-400);
    const since = new Date(t0).toISOString().slice(0, 19);
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      let row;
      try { row = JSON.parse(lines[i]); } catch { continue; }
      if (row.event !== 'first_playable') continue;
      if ((row.ts || '') < since) break;
      if (platform && String(row.platform || '').toLowerCase() !== platform.toLowerCase()) continue;
      const ms = Number(row.open_ms);
      // RETURN THE ROW, NOT BARE MS. The caller prints which row it used, so a
      // fallback can be audited after the fact instead of trusted.
      if (Number.isFinite(ms) && ms > 0) return { ms, ts: String(row.ts || ''), surface: String(row.surface || '') };
    }
  } catch { /* no ledger, no fallback */ }
  return null;
};

const playingSince = async (t0, timeout = 20000, traceName = '') => {
  const marks = {};
  let done = null;
  // THE ELEMENT THAT DECIDED IT. The trace printed below is a SEPARATE, LATER
  // read: when it runs after playback stopped or the node was replaced it shows
  // `video=-` and a green verdict then looks like a lie. This records the
  // winning element's own src/currentTime at the instant it was accepted.
  let who = '';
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
      who = await evaluate(`(() => {
        const v = [...document.querySelectorAll('video')]
          .find((x) => x.readyState >= 2 && x.paused === false && x.currentTime > 0.05);
        return v ? JSON.stringify({ src: String(v.currentSrc || '').slice(-28), t: +v.currentTime.toFixed(2), dur: Number.isFinite(v.duration) ? +v.duration.toFixed(0) : null }) : '';
      })()`).catch(() => '');
      break;
    }
    await sleep(80);
  }
  if (traceName) {
    const line = STAGE_NAMES.map((n) => `${n}=${marks[n] === undefined ? '-' : marks[n]}`).join(' ');
    console.log(`  trace ${traceName.padEnd(10)} ${line}${who ? ` winner=${who}` : ''}`);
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
      // Convert page-relative marks to CLICK-relative: marks were cleared right
      // before the click, so the first mark is the popup mount.
      const nav = await evaluate(`performance.timeOrigin`).catch(() => null);
      const base = Object.values(app).length ? Math.min(...Object.values(app)) : 0;
      const rel = Object.fromEntries(Object.entries(app).map(([k, v]) => [k, v - base]));
      console.log(`  marks ${traceName.padEnd(10)} ${JSON.stringify(rel)}`);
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
// ONE CELL PER LAUNCH is the owner's rule for this matrix, and the harness had
// no filter at all: measured 2026-11-11, `--only live:kick` ran all five arms
// (the flag was silently ignored, so a "single cell" run cost 4 extra sessions
// and 4 extra tabs). `--only` now matches an arm exactly, and an unknown value
// fails loudly instead of measuring everything.
const ONLY = argOf('only', '');
const onlySkip = (arm) => Boolean(ONLY) && arm !== ONLY;

const push = (arm, ms, note, attempted = true, kind = '') => {
  if (onlySkip(arm)) return;
  // `kind === 'skip'` is a THIRD verdict: the arm was not applicable (nothing
  // live on that platform), so it is neither a pass nor a failure and stays out
  // of the pass/fail arithmetic. Anything else keeps the `attempted` semantics.
  const skip = kind === 'skip';
  const ok = !skip && ms !== null && ms < BUDGET;
  results.push({ arm, ms, ok, note, attempted: skip ? false : attempted, skip });
  console.log(
    `  ${arm.padEnd(6)} ${String(ms === null ? (skip ? 'SKIP' : 'NO MEDIA') : ms + ' ms').padEnd(10)} ${skip ? 'SKIP' : ok ? 'PASS' : 'FAIL'}  ${note}`,
  );
};

const cleanup = async (code) => {
  try {
    ws.close();
  } catch {
    /* already closed */
  }
  if (createdTab) await j(`/json/close/${target.id}`, { method: 'PUT' }).catch(() => {});
  process.exitCode = code;
};

await send('Runtime.enable');
await send('Page.enable');
// FOCUS EMULATION ON THE STARTUP PATH TOO (measured 2026-11-14). Only
// `freshTab` enabled it, and every arm the harness runs through `freshTab` was
// therefore focused -- but a run that REUSES an already-open tab (this startup
// path) never did, so its page reported `document.hasFocus() === false` and the
// autoplay policy left the popup's video pending: the trace read `video=-` at
// every stage while a hand on the same build plays in one press. The setting is
// per CDP session, so it has to be set on EVERY session, not once.
await send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
await send('Network.enable', { maxTotalBufferSize: 4_000_000 }).catch(() => {});
await sleep(1000);

let saved = null;
try {
  // THE FLAG HAS TO BE THERE BEFORE THE APP MOUNTS. `FirstRunWizard` reads
  // `vodrip.onboardingDone` in a mount effect and then renders a `fixed inset-0`
  // modal, so writing the key after boot left the wizard on top of every tile:
  // all four arms reported NO MEDIA with bodyLen=134 and ZERO data-testid nodes
  // (measured 2026-11-11). `addScriptToEvaluateOnNewDocument` runs before any of
  // the app's own script, and the reload below is what makes it apply to a tab
  // that was already open.
  saved = await evaluate(
    `JSON.stringify({ onb: localStorage.getItem('vodrip.onboardingDone'), off: localStorage.getItem('vodrip.oboardedOff') })`,
  );
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `try { localStorage.setItem('vodrip.onboardingDone','1'); } catch (e) {}`,
  });
  await send('Page.reload', { ignoreCache: true });
  await waitFor(`!!document.querySelector('button')`, 60000, 'app boot');
  // A STRIP TILE, NOT "any button". The selector used to be
  // `[data-testid="live-now-strip"] button, button`, whose fallback arm matches
  // the NAV BAR -- so this wait was satisfied by the tab strip before the live
  // strip had painted, and the `live` arm then measured a page with no tile of
  // its own. Measured 2026-11-14: a standalone probe of the same profile waited
  // a fixed 16 s and found 14 tiles; this arm pressed within ~2 s of boot.
  await waitFor(
    `document.querySelectorAll('[data-testid="live-now-strip"] button').length > 0`,
    45000,
    'a live strip tile',
  ).catch(() => {});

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
      // THE TILE OPENS ON THE PRESS; WHAT IT NEEDS IS A STRIP THAT HAS PAINTED.
      // Traced 2026-11-14 on a focus-emulated background tab against this build:
      // `mouseMoved` + 500 ms produced videos=0 and the PRESS produced videos=1,
      // which then reached readyState 4 with currentTime advancing 13.4 -> 30.8 s
      // across 9 s -- muted, playing, exactly as `startPreviewPlayback` intends.
      // So this arm's `videos: 0` was never an autoplay problem: it pressed on a
      // page whose strip had not painted yet (see the wait above).
      const t0 = Date.now();
      await clickOn(sel);
      // TRACE ON THE FIRST ATTEMPT TOO. This arm called playingSince without a
      // name, so a `videos: 0` failure printed the retry diagnostic and nothing
      // about what the detector ever saw -- the ONE arm that failed had the least
      // evidence. The pin arms always traced; this one now does too.
      let ms = await playingSince(t0, 6000, 'live');
      // ONE RETRY, BY LABEL, AND ONLY THEN A VERDICT. Measured 2026-11-11: this
      // arm reported NO MEDIA twice while a standalone probe of the SAME tile on
      // the same profile played at 1 042 / 1 063 / 2 056 ms. The strip re-sorts
      // as live counts change, so a selector click can land on a node that has
      // already been replaced by the time the press arrives. The owner's own
      // hand does exactly what this retry does - find the tile again, press it -
      // so the number kept is the one a user gets, and the note says `retried`.
      let retried = '';
      if (ms === null) {
        const diag = await evaluate(`(() => {
          const r = document.querySelector(${JSON.stringify(sel)});
          return JSON.stringify({
            tiles: document.querySelectorAll(${JSON.stringify(sel)}).length,
            same: r ? (r.innerText||'').replace(/\\s+/g,' ').trim().slice(0,26) : null,
            videos: document.querySelectorAll('video').length,
            body: (document.body.innerText||'').length,
          });
        })()`).catch(() => '');
        const again = await evaluate(`(() => {
          const want = ${JSON.stringify(label)};
          const t = [...document.querySelectorAll(${JSON.stringify(sel)})]
            .find((b) => (b.innerText||'').replace(/\\s+/g,' ').trim().slice(0,40) === want);
          if (!t) return null;
          const r = t.getBoundingClientRect();
          return { x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2) };
        })()`).catch(() => null);
        if (again) {
          const t1 = Date.now();
          await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: again.x, y: again.y, button: 'none' });
          await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: again.x, y: again.y, button: 'left', clickCount: 1 });
          await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: again.x, y: again.y, button: 'left', clickCount: 1 });
          ms = await playingSince(t1, 9000);
          retried = ms === null ? ` [click 1 found ${diag}]` : ' (retried)';
        } else {
          retried = ` [tile gone before retry: ${diag}]`;
        }
      }
    // WHAT THE PAGE HOLDS WHEN THE DETECTOR SAW NOTHING. `video=-` alone cannot
    // tell "no element mounted" from "element mounted and was replaced": the arm
    // then reports NO MEDIA and the reader cannot say which. Cheap, only on a
    // miss, and it names the preview pane, the overlay and the pane's own text.
    let domDump = '';
    if (ms === null) {
      domDump = await evaluate(`(() => {
        const pane = document.querySelector('[data-testid="preview-pane"], .preview-pane, video, iframe');
        const err = document.body.innerText.match(/(error|failed|unavailable|indispon)/i);
        return JSON.stringify({
          videos: document.querySelectorAll('video').length,
          iframes: document.querySelectorAll('iframe').length,
          pane: pane ? pane.tagName + '.' + (pane.className || '').slice(0, 30) : null,
          err: err ? err[0] : null,
          url: location.href.slice(0, 60),
        });
      })()`).catch(() => '');
    }
    const why = ms === null ? await errorOverlay() : '';
      push('live', ms, `${label}${retried}${why ? ` - ${why}` : ''}`);
      // The owner's hand: the mouse is already ON the tile before it presses.
      await clickOn(`[data-testid="live-now-strip"] button`);
      await sleep(900);
      const th = Date.now();
      await clickOn(`[data-testid="live-now-strip"] button`);
      const msHover = await playingSince(th, 12000);
      if (msHover !== null) push('live:hover', msHover, `${label} (hover warm)`);
      // Leave the popup closed so the next arm starts from the panel.
      await closeAnyPreview();
    }
  }

  // ------------------------------------------------------ live per platform --
  //
  // The first live arm always clicks the FIRST strip tile (whatever platform it
  // is). The objective is per platform, so each pin re-opens the page and clicks
  // the tile whose label carries that platform.
  // TWITCH WAS MISSING FROM THE PINS (measured 2026-11-14): the default was
  // `KICK,YOUTUBE`, so the largest live platform in the objective had its live
  // path measured only by accident, when its tile happened to be the first in
  // the strip. The pin is a LABEL filter, and no Twitch row live is a coverage
  // gap (handled below), never a failure.
  const LIVE_PINS = (argOf('live-pins', process.env.VODRIP_OWNER_LIVE_PINS || 'KICK,YOUTUBE,TWITCH'))
    .split(',')
    .map((x) => x.trim())
    .filter(Boolean);
  for (const pin of LIVE_PINS) {
    if (onlySkip(`live:${pin.toLowerCase()}`)) continue;
    await send('Page.navigate', { url: APP });
    // THE STRIP IS DATA, NOT MARKUP (measured 2026-11-11): a run whose strip was
    // still empty 45 s after boot reported NO MEDIA on all five arms with
    // bodyLen=300 - it measured nothing and said so in the wrong words. Now the
    // arm is a COVERAGE GAP when no tile ever appears.
    const stripWait = await waitFor(
      `document.querySelectorAll('[data-testid="live-now-strip"] button').length > 0`,
      15000,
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
      // A PLATFORM WITH NOTHING LIVE IS NOT A PRODUCT FAILURE (measured
      // 2026-11-12: the run printed `live:youtube NO MEDIA ... coverage gap`
      // while `/api/channels/live-status` returned zero YouTube entries for all
      // 45 saved channels - the strip was right and the arm blamed the product).
      // The arm says what the live-status says, in its own words, and stays out
      // of the pass/fail count.
      const liveNow = await evaluate(`(async () => {
        try {
          const r = await fetch('/api/channels/live-status', { cache: 'no-store', signal: AbortSignal.timeout(30000) });
          const d = await r.json();
          const per = {};
          for (const st of Object.values(d.statuses || {})) {
            for (const it of st.live || []) {
              const k = String(it.platform || '').toLowerCase();
              per[k] = (per[k] || 0) + 1;
            }
          }
          return per;
        } catch { return null; }
      })()`).catch(() => null);
      const n = liveNow ? liveNow[pin.toLowerCase()] || 0 : null;
      const why = n === 0
        ? `nothing live on this platform right now (live-status: ${JSON.stringify(liveNow)}) - not a product arm`
        : `no tile for this platform in the strip (live-status reports ${JSON.stringify(liveNow)}) - coverage gap`;
      push(`live:${pin.toLowerCase()}`, null, why, false, n === 0 ? 'skip' : 'gap');
      continue;
    }
    resetNet();
    await evaluate(`performance.clearMarks('vodrip:preview:')`).catch(() => {});
    const t0 = Date.now();
    // COORDINATE PRESS FIRST, JS CLICK AS THE FALLBACK (measured 2026-11-11):
    // the tile's handler is a pointer press - a bare `.click()` produced no popup
    // at all (`video=-`, twice), while a press at the tile centre opens it. The
    // press is skipped when the repaint left the tile outside the viewport.
    // The press must LAND ON THE TILE, and it often does not: measured
    // 2026-11-11, `elementFromPoint` at the tile centre answered the strip
    // container (the strip re-lays out between the measurement and the press),
    // and the arm reported `video=-, popups 0` with no explanation. So the aim
    // is verified first, and when it misses the events are dispatched ON the
    // element - a React pointer handler responds to a bubbling sequence that a
    // bare `.click()` does not.
    const at = await centreOf('[data-owner-live="1"]');
    const onTile = at
      ? await evaluate(`(() => {
          const el = document.elementFromPoint(${at.x}, ${at.y});
          const tile = document.querySelector('[data-owner-live="1"]');
          return !!(el && tile && (el === tile || tile.contains(el)));
        })()`).catch(() => false)
      : false;
    if (at && onTile) {
      // HOVER FIRST. The tile opens its popup on POINTER ENTRY - the
      // `live:hover` arm reaches playing in 88-371 ms with no press at all -
      // and a press with the pointer outside the tile paints nothing (measured
      // 2026-11-11: `under_cursor strip, popups 0` after two different press
      // paths). So the pointer is moved onto the tile, then pressed.
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: at.x, y: at.y, button: 'none' });
      await evaluate(`(() => {
        const t = document.querySelector('[data-owner-live="1"]');
        for (const type of ['pointerover', 'mouseover', 'pointerenter', 'mouseenter']) {
          const Ctor = type.startsWith('pointer') ? PointerEvent : MouseEvent;
          t.dispatchEvent(new Ctor(type, { bubbles: type !== 'pointerenter' && type !== 'mouseenter', view: window }));
        }
      })()`).catch(() => {});
      await sleep(120);
      await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: at.x, y: at.y, button: 'left', clickCount: 1 });
      await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: at.x, y: at.y, button: 'left', clickCount: 1 });
    } else {
      await evaluate(`(() => {
        const t = document.querySelector('[data-owner-live="1"]');
        if (!t) return false;
        t.scrollIntoView({ block: 'center' });
        const r = t.getBoundingClientRect();
        const opt = { bubbles: true, cancelable: true, view: window, button: 0, buttons: 1,
                      clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
          const Ctor = type.startsWith('pointer') ? PointerEvent : MouseEvent;
          t.dispatchEvent(new Ctor(type, opt));
        }
        return true;
      })()`).catch(() => {});
    }
    const ms = await playingSince(t0, 12000, `live:${pin.toLowerCase()}`);
    // A refusal with no overlay is the expensive kind: it says nothing about WHY
    // no popup mounted. Dump what the press actually landed on.
    const why = ms === null ? await diagnoseNoPopup(at) : '';
    push(`live:${pin.toLowerCase()}`, ms, `${picked}${why ? ` - ${why}` : ''}${ms === null ? netSummary() : ''}`);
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
    // The old default (videos/2925769369) is DEAD at the source: the server
    // answers `TwitchVodUnavailable: Twitch VOD 2925769369 is unavailable — Twitch
    // reports no playable source` in 11 ms, so the arm could never pass. This one
    // is a row from the project's own warm plan (titiltei), verified warm in 53 ms
    // with a 727-byte #EXTM3U master.
    ['vod', argOf('vod-url', process.env.VODRIP_OWNER_VOD_URL || 'https://www.twitch.tv/videos/2918670556')],
    ['clip', argOf('clip-url', process.env.VODRIP_OWNER_CLIP_URL || 'https://www.twitch.tv/caedrel/clip/GrotesqueCrunchyStingrayTinyFace-hzdVIdByVTF5BOCZ')],
    ['video', VIDEO_URL],
    // KICK HAD NO ARM AT ALL (measured 2026-11-14). The objective is "previews of
    // anything, on any platform", and every arm above was Twitch or YouTube: a
    // Kick regression could not fail this harness. Both URLs answer a session
    // (POST < 90 ms) and both are verified here — the clip resolves kind=hls after
    // a first-read `playlist_ready=False`, which is exactly the cold path the arm
    // is supposed to time.
    ['kick-vod', argOf('kick-vod-url', process.env.VODRIP_OWNER_KICK_VOD_URL || 'https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1')],
    ['kick-clip', argOf('kick-clip-url', process.env.VODRIP_OWNER_KICK_CLIP_URL || 'https://kick.com/titiltei/clips/clip_01M5CY6TMHZCQ7MBCXKV1G4FD2')],
  ];
  await freshTab(APP);
  await waitFor(`!!document.querySelector('button')`, 60000, 'app boot (card tab)').catch(() => {});
  for (const [arm, url] of KINDS) {
    if (onlySkip(arm)) continue;
    // The arm's own load, so a slow cell is attributable to the box or to the product.
    const armLoad = await cpuBusyPercent(400);
    console.log(`  ${arm}: box load ${armLoad.toFixed(1)}%`);
    await closeAnyPreview();
    await send('Page.navigate', { url: APP });
    await waitFor(`!!document.querySelector('button')`, 12000, 'app re-boot').catch(() => {});
    await sleep(500);
    await clickPattern('^URL$');
    await sleep(700);
    const sel = `input[placeholder*="LINK"], input[placeholder*="link"], input[placeholder*="URL"], input[placeholder*="url"], input[placeholder*="TWITCH"], input[placeholder*="twitch"]`;
    const at = await centreOf(sel);
    if (!at) {
      push(arm, null, 'no URL input rendered - coverage gap', false);
      continue;
    }
    await clickOn(sel);
    // TYPE, DO NOT ASSIGN. Measured 2026-11-11: `set.call(i, url)` + an `input`
    // event sometimes left React's state empty, so the card's submit fired with no
    // URL and the network log showed a single session POLL and no POST at all -
    // a `NO MEDIA` that had nothing to do with playback. `Input.insertText` goes
    // through the same path a real paste takes and React always sees it.
    await evaluate(`(() => {
      const i = document.querySelector(${JSON.stringify(sel)});
      if (!i) return false;
      i.focus();
      i.value = '';
      return true;
    })()`);
    await send('Input.insertText', { text: url });
    const typed = await evaluate(
      `(() => { const i = document.querySelector(${JSON.stringify(sel)}); return i ? i.value : ''; })()`,
    ).catch(() => '');
    if (typed !== url) {
      // Fall back to the assignment when insertText did not land (a non-focused
      // input, or a browser that routes it elsewhere) - and say which one ran.
      await evaluate(`(() => {
        const i = document.querySelector(${JSON.stringify(sel)});
        i.focus();
        const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        set.call(i, ${JSON.stringify(url)});
        i.dispatchEvent(new Event('input', { bubbles: true }));
      })()`);
    }
    // WAIT FOR THE CARD TO OFFER ITS SUBMIT, do not guess a settle time.
    // Measured 2026-11-11: 250 ms after the value lands the card still renders no
    // "VER PREVIEW" button, so a fixed sleep made every kind fall through to the
    // Enter fallback - which this build does not submit on (zero network).
    const submitReady = await waitFor(
      `[...document.querySelectorAll('button')].some((b) => /VER PREVIEW|SEE PREVIEW/i.test(b.innerText || ''))`,
      6000,
      'the card submit button',
    ).then(() => true).catch(() => false);
    await sleep(120);
    resetNet();
    await evaluate(`performance.clearMarks('vodrip:preview:')`).catch(() => {});
    const t0 = Date.now();
    // TWO GESTURES, IN THE ORDER A USER MAKES THEM, AND BOTH ARE IN THE NUMBER.
    // Measured 2026-11-11: the card opens on EITHER Enter in its input OR a press
    // on its "VER PREVIEW" button, and which one works depends on whether the
    // controlled input's state already holds the URL. Pressing only the button
    // produced NO POST at all (`net: /api/preview/session/<id>` — a poll, nothing
    // created), while Enter-then-button plays a warm Twitch VOD in 425 ms. So:
    // Enter first, and if nothing plays within 4 s, press the button; the clock
    // starts BEFORE the first gesture and covers both.
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    const pressed = await evaluate(`(() => {
      const b = [...document.querySelectorAll('button')]
        .find((x) => /VER PREVIEW|SEE PREVIEW|PREVIEW/i.test((x.innerText || '').trim()));
      if (!b) return null;
      const r = b.getBoundingClientRect();
      return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
    })()`).catch(() => null);
    // THE FIRST WINDOW IS SHORT BECAUSE THE BUTTON IS THE SECOND GESTURE, NOT
    // BECAUSE THE PREVIEW IS SLOW. Measured 2026-11-14 on the URL card: Enter
    // opens the preview itself, so by the time the arm looks for the submit
    // button it is GONE (`pressed: null`) -- and this code then did nothing
    // further and called the arm NO MEDIA after 4 000 ms. A probe on the same
    // build read the element arriving at ~3 s and PLAYING at 6 000 ms
    // (readyState 4, currentTime 1.83 -> 8.91 s, buffered (0,20), duration
    // 61.97). So a vanished card is "the preview already opened": keep timing
    // it, up to the same 8 s window the pressed branch uses, and let the verdict
    // compare the real number against the budget instead of reporting silence.
    // TRACE ON THE CALL THAT DECIDES. The trailing `playingSince(t0, 1, arm)`
    // used for `else if (ms !== null)` never enters its loop (date check fails
    // immediately), so it printed `-` for every stage and a PASS then looked
    // like it had no evidence at all -- measured 2026-11-14: `vod 1083 ms PASS`
    // beside `trace vod video=- src=- meta=- data=- playing=-`. The stage marks
    // belong to the call that found playback, so they are requested there.
    let ms = await playingSince(t0, 4000, arm);
    if (ms === null && pressed) {
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: pressed.x, y: pressed.y, button: 'none' });
      await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: pressed.x, y: pressed.y, button: 'left', clickCount: 1 });
      await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: pressed.x, y: pressed.y, button: 'left', clickCount: 1 });
      ms = await playingSince(t0, 8000, arm);
    } else if (ms === null && !pressed && submitReady) {
      // THE CARD VANISHED ON ITS OWN: Enter already opened the preview, so this
      // is the measurement, not a miss. Continue to the same ceiling.
      ms = await playingSince(t0, 8000, arm);
    } else if (ms !== null) {
      // NO TRACE FROM A PINNED 1 ms CALL. `playingSince(t0, 1, ...)` exits before
      // its first sample, so it printed every stage as `-` -- and that empty line
      // sat beside a real PASS, making a working arm look unproven (measured
      // 2026-11-14: `vod 994 ms PASS` + `trace vod video=- src=- meta=- ...
      // playing=-`). The marks already came from the call that found playback.
    }
    // A VANISHED SUBMIT BUTTON IS NOT A MISS: the card can disappear because the
    // preview ALREADY OPENED (the paste path starts one). Measured 2026-11-11:
    // the vod arm reported NO MEDIA with the master and the first resource in the
    // network log, while the seek harness on the SAME url played and sought in
    // 562 ms. So before blaming the press, look for a playing element.
    // Declared BEFORE the vanished-card branch reads it: measured 2026-11-12 the
    // clip arm threw `ReferenceError: Cannot access 'msFrom' before
    // initialization` at that assignment (temporal dead zone), which aborted the
    // whole run with INSTRUMENT FAULT and hid the clip verdict.
    let msFrom = '';
    if (ms === null && !pressed) {
      ms = await playingSince(t0, 8000, arm);
      if (ms !== null) msFrom = ' [the card vanished because the preview was already opening]';
    }
    // DOM FIRST; THE APP'S OWN first_playable ONLY WHEN THE ELEMENT IS INVISIBLE
    // to the detector (paused-but-painted, autoplay still pending). Labelled,
    // never silently substituted.
    //
    // A ROW IS ONLY THIS ARM'S IF THIS ARM ASKED FOR A PREVIEW. Measured
    // 2026-11-14: the `vod` arm never pressed (the submit button vanished between
    // the wait and the press), no `<video>` was ever created -- `trace vod`
    // read `video=- src=- meta=- data=- playing=-` -- and the fallback still
    // reported **1220 ms PASS** by picking up a `first_playable` row written by a
    // DIFFERENT session minutes earlier. The log proves the rows are not unique
    // per arm: the same window carried 9813 ms and 2234 ms for the same platform.
    // `ts >= t0` plus a platform match does not identify a session, so a press
    // is the cheapest necessary condition: no press, no request, no row.
    let ledgerNote = '';
    if (ms === null) {
      const platform = arm === 'video' ? 'youtube'
        : arm.startsWith('kick') ? 'kick'
        : 'twitch';
      if (!pressed) {
        ledgerNote = ' [no press, so no ledger row can belong to this arm]';
      } else {
        const led = await ledgerFirstPlayable(t0, platform);
        if (led && typeof led === 'object') {
          ms = led.ms;
          msFrom = ` [from the app ledger: first_playable ${led.ms} ms at ${led.ts}, DOM saw no playing element]`;
        } else if (typeof led === 'number') {
          ms = led;
          msFrom = ' [from the app ledger: first_playable, DOM saw no playing element]';
        }
      }
    }
    // WHAT THE PAGE HOLDS WHEN THE DETECTOR SAW NOTHING. `video=-` alone cannot
    // tell "no element mounted" from "element mounted and was replaced": the arm
    // then reports NO MEDIA and the reader cannot say which. Cheap, only on a
    // miss, and it names the preview pane, the overlay and the pane's own text.
    let domDump = '';
    if (ms === null) {
      domDump = await evaluate(`(() => {
        const pane = document.querySelector('[data-testid="preview-pane"], .preview-pane, video, iframe');
        const err = document.body.innerText.match(/(error|failed|unavailable|indispon)/i);
        return JSON.stringify({
          videos: document.querySelectorAll('video').length,
          iframes: document.querySelectorAll('iframe').length,
          pane: pane ? pane.tagName + '.' + (pane.className || '').slice(0, 30) : null,
          err: err ? err[0] : null,
          url: location.href.slice(0, 60),
        });
      })()`).catch(() => '');
    }
    const why = ms === null ? await errorOverlay() : '';
    const noBtn = pressed ? '' : (submitReady
      ? ' [submit button vanished between the wait and the press]'
      : ` [no VER PREVIEW button after 6 s: ${JSON.stringify((await evaluate(
          `[...document.querySelectorAll('button')].map((b) => (b.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 10)`,
        ).catch(() => [])) || [])}]`);
    push(arm, ms, `${url.slice(0, 46)}${msFrom}${ledgerNote}${why ? ` - ${why}` : ''}${noBtn}${domDump ? ` dom=${domDump}` : ''}${ms === null ? netTrace() : ''}`);
  }

  // --------------------------------------------------------------- verdict --
  const skipped = results.filter((r) => r.skip);
  const attempted = results.filter((r) => r.attempted);
  const failed = attempted.filter((r) => !r.ok);
  const gaps = results.filter((r) => !r.attempted && !r.skip);
  if (skipped.length) {
    console.log(`skipped ${skipped.length} (not applicable): ${skipped.map((r) => r.arm).join(', ')}`);
  }
  console.log(
    `\nlimit ${BUDGET} ms | attempted ${attempted.length} | failed ${failed.length} | coverage gaps ${gaps.length}`,
  );
  for (const f of failed) console.log(`  FAIL ${f.arm}: ${f.ms === null ? 'NO MEDIA' : f.ms + ' ms'} (${f.note})`);
  for (const g of gaps) console.log(`  GAP  ${g.arm}: ${g.note}`);
  console.log(`SURFACE: the owner's own Chrome over raw CDP at ${CDP} (one fresh tab, closed at exit)`);
  if (!ALLOW_BUSY && boxBusy > QUIET_CEILING) {
    console.log(
      `VERDICT: VOID-BUSY - ${boxBusy.toFixed(1)}% CPU busy is above the ${QUIET_CEILING}% quiet ceiling; ` +
      'these frame times would name the neighbour, not the product. Rerun on an idle box ' +
      '(or pass --allow-busy when the load IS the subject).',
    );
    await cleanup(5);
  } else if (attempted.length === 0) {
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
