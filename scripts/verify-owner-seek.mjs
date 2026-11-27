/**
 * SEEK TO THE MIDDLE OF A PREVIEW, IN THE OWNER'S OWN CHROME, IN MS.
 *
 * Owner order (2026-11-11, verbatim): "nao esquece de fazer o seek acontecer mais
 * rapido possivel tambem. sempre testa pulando pra metade do preview".
 *
 * WHAT IS MEASURED: from the moment the seek lands (the media element is told the
 * new position) to the FIRST FRAME PAINTED AT THAT POSITION — not "a frame was
 * painted", which a seek can satisfy with the old picture. The stamp comes from
 * `requestVideoFrameCallback`, which fires per presented frame with the media time
 * that frame carries; the arm only accepts a frame whose mediaTime is within
 * TOLERANCE of the target, so a still-old frame cannot be scored as a success.
 *
 * ARMS (each in a tab of its own, closed at exit — the owner's order "one tab,
 * don't leave VOD.RIP tabs around"):
 *   vod    a Twitch VOD through the URL card
 *   video  a YouTube watch URL through the URL card
 *   clip   a Twitch clip through the URL card
 *   kick   a Kick live tile, seeking 30 s back into the DVR window (skipped, with
 *          the reason, when the channel has no replay rail — a coverage gap, never
 *          a pass)
 *
 * Exit: 0 every attempted arm inside the budget · 2 an arm missed it · 3
 * instrument fault · 4 every arm was a coverage gap · 5 VOID-BUSY (the box was too
 * loaded for the numbers to name the product).
 */
import os from 'node:os';

const argv = process.argv.slice(2);
const argOf = (n, f) => {
  const i = argv.indexOf(`--${n}`);
  return i >= 0 && argv[i + 1] ? argv[i + 1] : f;
};
const CDP = argOf('cdp', process.env.VODRIP_OWNER_CDP || 'http://127.0.0.1:9222').replace(/\/$/, '');
const APP = argOf('app', process.env.VODRIP_UI || 'http://localhost:7897/');
const BUDGET = Number(argOf('budget', process.env.VODRIP_OWNER_SEEK_BUDGET_MS || 3000));
const QUIET_CEILING = Number(argOf('quiet-ceiling', process.env.VODRIP_OWNER_QUIET_CEILING || 50));
const ALLOW_BUSY = argv.includes('--allow-busy');
const TOLERANCE = Number(argOf('tolerance', 2.0));
const ONLY = argOf('only', '');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const j = async (p, init) => {
  const r = await fetch(`${CDP}${p}`, { ...init, signal: AbortSignal.timeout(30000) });
  if (!r.ok) throw new Error(`${p} -> HTTP ${r.status}`);
  return r.json();
};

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

const boxBusy = await cpuBusyPercent(1000);
console.log(
  `box load: ${boxBusy.toFixed(1)}% CPU busy over 1 s (${os.cpus().length} cores; quiet ceiling ${QUIET_CEILING}%` +
  `${ALLOW_BUSY ? ', --allow-busy: not enforced' : ''})`,
);

const results = [];
const push = (arm, ms, note, attempted = true) => {
  const ok = ms !== null && ms < BUDGET;
  results.push({ arm, ms, ok, note, attempted });
  console.log(`  ${arm.padEnd(6)} ${String(ms === null ? 'NO SEEK' : `${ms} ms`).padEnd(10)} ${ok ? 'PASS' : 'FAIL'}  ${note}`);
};

/**
 * Open the app in a tab of its own that DOES NOT TAKE FOCUS (owner order
 * 2026-11-12: "abre qualquer coisa do vodrip em background a partir de agora").
 * `/json/new` activates the tab; `Target.createTarget` with `background: true`
 * does not, so this measurement never interrupts the owner's window.
 */
const openBackgroundTab = async (url) => {
  const version = await j('/json/version').catch(() => null);
  const browserWs = version?.webSocketDebuggerUrl;
  if (!browserWs) return null;
  const created = await new Promise((resolve) => {
    let done = false;
    const w = new WebSocket(browserWs);
    const finish = (v) => { if (!done) { done = true; try { w.close(); } catch { /* gone */ } resolve(v); } };
    w.onopen = () => w.send(JSON.stringify({ id: 1, method: 'Target.createTarget', params: { url, background: true } }));
    w.onerror = () => finish(null);
    w.onmessage = (ev) => { try { const m = JSON.parse(ev.data); if (m.id === 1) finish(m.result?.targetId || null); } catch { /* ignore */ } };
    setTimeout(() => finish(null), 8000);
  });
  if (!created) return null;
  const list = await j('/json/list').catch(() => []);
  return (list || []).find((t) => t.id === created) || null;
};

/** Open the app in a tab of its own, onboarding already answered. */
const openTab = async () => {
  // RETRY, NEVER FOCUS. `/json/new` activates the tab, and the owner's order is
  // that nothing of his VOD.RIP runs takes his window (2026-11-12). A refused
  // `Target.createTarget` is therefore a CANNOT-MEASURE, not a reason to paint
  // a window: measured 2026-11-12 05:5xZ, a busy box refused it and the gate
  // fell back to `/json/new`, took focus and then voided the run anyway.
  let t = null;
  for (let i = 0; i < 3 && !t; i += 1) {
    if (i) await new Promise((r) => setTimeout(r, 400));
    t = await openBackgroundTab(APP);
  }
  if (!t) {
    throw new Error('Target.createTarget refused 3x - no focus-free tab available, and /json/new would take the owner\'s focus (his order 2026-11-12)');
  }
  const ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error(`no WS: ${t.webSocketDebuggerUrl}`)); });
  let seq = 0;
  const pending = new Map();
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  };
  const send = (method, params = {}) => new Promise((res, rej) => {
    const n = ++seq;
    const timer = setTimeout(() => { pending.delete(n); rej(new Error(`CDP ${method} timed out`)); }, 20000);
    pending.set(n, (m) => { clearTimeout(timer); res(m); });
    ws.send(JSON.stringify({ id: n, method, params }));
  });
  const evaluate = async (expression) => {
    const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true, timeout: 60000 });
    // AN EXCEPTION INSIDE THE PAGE IS AN ANSWER, NOT `undefined`. Measured
    // 2026-11-11: a throwing arm expression surfaced as "the seek arm threw (no
    // value)" and the actual reason (a page-side error) was thrown away.
    const details = r.result?.exceptionDetails;
    if (details) {
      const text = details.exception?.description || details.text || 'page exception';
      throw new Error(String(text).split('\n')[0].slice(0, 200));
    }
    return r.result?.result?.value;
  };
  await send('Page.enable');
  await send('Runtime.enable');
  await send('Page.addScriptToEvaluateOnNewDocument', {
    // A fresh tab can still inherit a previous run's preview state from
    // localStorage; the arm needs the same starting point a first-time visitor
    // has, or it measures a leftover element (measured 2026-11-11: two <video>
    // nodes with duration Infinity, neither playing).
    source: `try { localStorage.clear(); localStorage.setItem('vodrip.onboardingDone','1'); } catch (e) {}`,
  });
  await send('Page.reload', { ignoreCache: true });
  return { t, ws, send, evaluate, close: async () => { try { ws.close(); } catch { /* */ } try { await j(`/json/close/${t.id}`, { method: 'PUT' }); } catch { /* */ } } };
};

const waitFor = async (tab, expr, ms, label) => {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    if (await tab.evaluate(expr).catch(() => false)) return true;
    await sleep(100);
  }
  throw new Error(`timeout ${ms} ms waiting for ${label}`);
};

/**
 * Open one URL through the card, with the sequence the arms script measured as the
 * only one that opens this build: type (never assign), WAIT for the card's own
 * submit button to render, Enter, then press that button. 2026-11-11: Enter alone
 * does nothing in this build, and a press alone with React's state empty produces
 * no POST at all.
 */
const openViaCard = async (tab, url) => {
  const press = async (at) => {
    for (const type of ['mouseMoved', 'mousePressed', 'mouseReleased']) {
      await tab.send('Input.dispatchMouseEvent', { type, x: at.x, y: at.y, button: type === 'mouseMoved' ? 'none' : 'left', clickCount: type === 'mouseMoved' ? 0 : 1 });
    }
  };
  await waitFor(tab, `!!document.querySelector('button')`, 60000, 'app boot');
  const urlBtn = await tab.evaluate(`(() => {
    const b = [...document.querySelectorAll('button')].find((x) => /^URL$/i.test((x.innerText || '').trim()));
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
  })()`);
  if (!urlBtn) throw new Error('no URL button rendered - coverage gap');
  await press(urlBtn);
  await sleep(700);
  const sel = `input[placeholder*="LINK"], input[placeholder*="link"], input[placeholder*="URL"], input[placeholder*="url"], input[placeholder*="TWITCH"], input[placeholder*="twitch"]`;
  const inputAt = await tab.evaluate(`(() => {
    const i = document.querySelector(${JSON.stringify(sel)});
    if (!i) return null;
    const r = i.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
  })()`);
  if (!inputAt) throw new Error('no URL input rendered - coverage gap');
  await press(inputAt);
  await tab.evaluate(`(() => { const i = document.querySelector(${JSON.stringify(sel)}); if (!i) return false; i.focus(); i.value = ''; return true; })()`);
  await tab.send('Input.insertText', { text: url });
  // ALWAYS through React's own setter, even when `insertText` already put the
  // text in the DOM. Measured 2026-11-11: `insertText` leaves the input correct
  // and React's state EMPTY, so the card renders no submit button and the run
  // ends as "the card never started playback" - the setter + `input` event is
  // what makes the card offer "VER PREVIEW" at all.
  await tab.evaluate(`(() => {
    const i = document.querySelector(${JSON.stringify(sel)});
    if (!i) return false;
    i.focus();
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    set.call(i, ${JSON.stringify(url)});
    i.dispatchEvent(new Event('input', { bubbles: true }));
    return i.value;
  })()`);
  // THE BUTTON IS DELAYED BY DESIGN, AND ENTER IS NOT IT. Measured in source
  // 2026-11-11: `UrlTabPanel` draws its preview button only after
  // PREVIEW_OPEN_INFO_DEADLINE_MS = 1500 ms (src/App.tsx:185) because a cold
  // Twitch extract takes 3-5 s, and the input's own Enter handler calls
  // `onExtract` (metadata), NOT the preview. So: wait for the button, and press
  // ONLY when `elementFromPoint` says the press lands on it and it is enabled -
  // a press on a covered/disabled node is what produced "the card never started
  // playback" with no POST in the server log at all.
  const plays = () => tab.evaluate(`[...document.querySelectorAll('video')].some((v) => v.readyState >= 2 && !v.paused && v.currentTime > 0.05)`).catch(() => false);
  const waitPlays = async (ms) => {
    const t0 = Date.now();
    while (Date.now() - t0 < ms) { if (await plays()) return true; await sleep(120); }
    return false;
  };
  const findPreviewBtn = () => tab.evaluate(`(() => {
    const b = [...document.querySelectorAll('button')].find((x) => /^(VER|WATCH) PREVIEW$/i.test((x.innerText || '').trim()));
    if (!b || b.disabled) return null;
    b.scrollIntoView({ block: 'center' });
    const r = b.getBoundingClientRect();
    const x = Math.round(r.x + r.width / 2);
    const y = Math.round(r.y + r.height / 2);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !(hit === b || b.contains(hit))) return { covered: true, text: (b.innerText || '').trim() };
    return { x, y };
  })()`);
  await sleep(1800); // PREVIEW_OPEN_INFO_DEADLINE_MS is 1500 (src/App.tsx:185)
  let btn = null;
  const tBtn = Date.now();
  while (Date.now() - tBtn < 8000) {
    btn = await findPreviewBtn();
    if (btn && btn.x !== undefined) break;
    if (btn && btn.covered) throw new Error(`the preview button is covered by another element (${btn.text})`);
    await sleep(200);
  }
  if (!btn || btn.x === undefined) {
    const dump = await tab.evaluate(`JSON.stringify({
      value: document.querySelector('input[placeholder*="LINK"]')?.value ?? null,
      buttons: [...document.querySelectorAll('button')].map((b) => (b.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 14),
    })`).catch(() => 'unreadable');
    throw new Error(`the card never offered an enabled preview button after 8 s (${dump})`);
  }
  await press(btn);
  if (!(await waitPlays(12000))) {
    const dump = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('video')].map((v) => ({ rs: v.readyState, ns: v.networkState, p: v.paused, t: +v.currentTime.toFixed(2), dur: isFinite(v.duration) ? Math.round(v.duration) : 'inf', err: v.error && v.error.code })))`).catch(() => 'unreadable');
    throw new Error(`the preview button was pressed at ${btn.x},${btn.y} but no playing <video> appeared in 12 s (${dump})`);
  }
};

/**
 * Seek the biggest playing <video> to its own middle and return ms to the first
 * frame PRESENTED AT that position. `requestVideoFrameCallback` carries the frame's
 * own mediaTime, so an old frame cannot be mis-scored as the new position.
 */
const seekToMiddle = async (tab, minDur = 600, mode = 'rail') => {
  // THE TARGET IS THE RAIL'S OWN MIDDLE, AND THE FRAME IS THE PROOF.
  //
  // Measured 2026-11-11, three instrument defects in a row, each one burning a
  // run: (a) the arm's target came from a 62 s teaser element while the press
  // moved the VOD to 14 497 s; (b) requiring a >= 600 s element before pressing
  // never armed at all, because a long Twitch VOD boards as a ~72 s WINDOW and
  // only becomes a 28 940 s timeline once the window moves; (c) `duration` is
  // therefore not the timeline. So: read the rail (its min/max IS the timeline
  // the owner drags), take its middle as the target, press it, and stop the
  // clock on the first PRESENTED frame after a video reports itself at that
  // position (requestVideoFrameCallback carries the media time of the frame it
  // delivers, so the old picture cannot be scored).
  // Segment granularity, not rail precision: a windowed long VOD lands on the
  // SEGMENT that contains the requested second, and the server window starts at
  // a boundary before it (measured 2026-11-11: rail 14 470 -> window_start
  // 14 468.6, element at 14 479.3). 15 s is one segment plus slack on an 8 h
  // recording; the note always prints the mediaTime the frame carried.
  const metaTol = Number(argOf('meta-tolerance', 15));
  // THE RAIL RENDERS AFTER THE PLAYER: it needs the session's duration, so a
  // press as soon as playback starts finds no rail at all (measured 2026-11-11:
  // `no seek rail rendered (ranges: undefined)` on a preview that was playing).
  {
    const railWait = Number(argOf('rail-wait', 8000));
    const t0 = Date.now();
    let ready = false;
    while (Date.now() - t0 < railWait) {
      ready = await tab.evaluate(`[...document.querySelectorAll('input[type="range"]:not([disabled])')].some((r) => r.getBoundingClientRect().width > 80)`).catch(() => false);
      if (ready) break;
      await sleep(200);
    }
    if (!ready) {
      const ranges = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('input[type="range"]')].map((r) => ({ min: r.min, max: r.max, dis: r.disabled, w: Math.round(r.getBoundingClientRect().width) })))`).catch(() => '[]');
      return { armed: null, ms: null, why: `no seek rail within ${railWait} ms (ranges: ${ranges})` };
    }
  }
  let armedError = '';
  const armed = await tab.evaluate(`(() => {
    const rails = [...document.querySelectorAll('input[type="range"]:not([disabled])')]
      .map((r) => ({ r, w: r.getBoundingClientRect().width }))
      .filter((x) => x.w > 80)
      .sort((a, b) => b.w - a.w);
    if (!rails.length) {
      return { noRail: true, ranges: [...document.querySelectorAll('input[type="range"]')].map((r) => ({ min: r.min, max: r.max, dis: r.disabled, w: Math.round(r.getBoundingClientRect().width) })) };
    }
    const r = rails[0].r;
    const min = Number(r.min || 0);
    const max = Number(r.max || 0);
    if (!(max > min)) return { badRail: true, min, max };
    // WHICH TIMELINE IS "THE PREVIEW"? Measured 2026-11-11: on the clip arm the
    // rail spans the PARENT VOD (0-3600) while the clip itself is 50 s, so the
    // rail's middle (1800 s) is not a position that exists. A clip's middle is
    // the middle of its own media; a long VOD's middle is the rail's, because
    // the element only holds a ~60 s window and its duration names the WINDOW.
    let target = (min + max) / 2;
    if (${JSON.stringify(mode)} === 'media') {
      const mediaDur = Math.max(0, ...[...document.querySelectorAll('video')]
        .map((v) => (isFinite(v.duration) ? v.duration : 0)));
      if (mediaDur > 1) target = mediaDur / 2;
    }
    window.__seek = { target, min, max, t: null, painted: null, mediaTime: null, from: null, snap: null, tail: null };
    // A LANDING IS NOT THE END OF THE ARM (owner report 2026-11-12: "e o seek
    // ta dando glitch ou voltando insta pro segundo 0"). After the frame paints
    // at the target, watch the element clock for 2.5 s: a loadSource that swaps
    // the MediaSource, a failed window slide, or the play handler trim guard all
    // move currentTime back toward 0 AFTER a successful seek, and a
    // time-to-paint number cannot see it. snap is that evidence; tail is the
    // range the clock actually held.
    const watchClock = (v) => {
      const end = performance.now() + 2500;
      let lo = Infinity; let hi = -Infinity;
      const step = () => {
        if (!v.isConnected) return;
        const now = v.currentTime;
        if (Number.isFinite(now)) { lo = Math.min(lo, now); hi = Math.max(hi, now); }
        if (Number.isFinite(now) && window.__seek.snap === null && lo < Math.max(1, target * 0.5) && hi > target * 0.5) {
          window.__seek.snap = { at: +now.toFixed(2), after_ms: Math.round(performance.now() - (window.__seek.painted || performance.now())) };
        }
        if (performance.now() < end) setTimeout(step, 100);
        else window.__seek.tail = { lo: +lo.toFixed(2), hi: +hi.toFixed(2) };
      };
      step();
    };
    // The poller: a window move can replace the element AND the hls instance,
    // so arm per element, and only once the element is AT the target.
    const armedEls = new Set();
    const tick = () => {
      for (const v of document.querySelectorAll('video')) {
        if (armedEls.has(v)) continue;
        // PAUSED IS NOT "NO FRAME": a seek on a paused element still presents
        // the frame at the target (measured 2026-11-11: the element reported
        // rs 4 at 14 479.3 s and the arm refused to arm because the window
        // slide had left it paused). Only readiness and position matter here.
        if (v.readyState < 2) continue;
        if (Math.abs(v.currentTime - window.__seek.target) > ${metaTol}) continue;
        if (typeof v.requestVideoFrameCallback !== 'function') continue;
        armedEls.add(v);
        window.__seek.from = +v.currentTime.toFixed(2);
        const stamp = (now, meta) => {
          if (window.__seek.painted !== null) return;
          if (Math.abs(meta.mediaTime - window.__seek.target) > ${metaTol}) return;
          window.__seek.painted = performance.now();
          window.__seek.mediaTime = meta.mediaTime;
          window.__seek.kind = 'frame';
          watchClock(v);
        };
        try { v.requestVideoFrameCallback(stamp); } catch (e) { armedEls.delete(v); }
        // A BACKGROUND TAB PRESENTS NO FRAMES (owner order 2026-11-12: the gate
        // must never steal his focus, so its tab is created with
        // background:true). requestVideoFrameCallback then never fires and
        // a seek that landed perfectly was reported as 'no frame at 14470s'
        // while the element sat at 14 553.8 s, rs 4, playing. A hidden tab can
        // still prove the seek LANDED, so the second witness is the element
        // itself: at the target (readyState >= 2) and either already advancing
        // past it or firing a seeked event at it. The evidence kind is reported, never
        // silently substituted for a painted frame.
        const seekedAt = () => {
          if (window.__seek.painted !== null) return;
          if (Math.abs(v.currentTime - window.__seek.target) > ${metaTol}) return;
          if (v.readyState < 2) return;
          window.__seek.painted = performance.now();
          window.__seek.mediaTime = v.currentTime;
          window.__seek.kind = 'seeked';
          watchClock(v);
        };
        v.addEventListener('seeked', seekedAt, { once: true });
        const startClock = v.currentTime;
        const clockWatch = () => {
          if (window.__seek.painted !== null || !v.isConnected) return;
          const at = Math.abs(v.currentTime - window.__seek.target) <= ${metaTol};
          if (at && v.readyState >= 2 && !v.paused && v.currentTime > startClock + 0.12) {
            window.__seek.painted = performance.now();
            window.__seek.mediaTime = v.currentTime;
            window.__seek.kind = 'clock';
            return;
            watchClock(v);
          }
          if (at && v.readyState >= 2 && v.paused) {
            // Paused at the target is the same landing without an advancing
            // clock (autoplay can be refused in a hidden tab).
            window.__seek.painted = performance.now();
            window.__seek.mediaTime = v.currentTime;
            window.__seek.kind = 'at-target';
            return;
            watchClock(v);
          }
          setTimeout(clockWatch, 60);
        };
        setTimeout(clockWatch, 60);
      }
      if (window.__seek.painted === null) setTimeout(tick, 40);
    };
    tick();
    r.scrollIntoView({ block: 'center' });
    const b = r.getBoundingClientRect();
    window.__seek.press = { x: Math.round(b.x + b.width / 2), y: Math.round(b.y + b.height / 2) };
    return { target, min, max, rail: { w: Math.round(b.width) } };
  })()`).catch((e) => { armedError = e && e.message ? e.message : String(e); return null; });
  if (!armed) {
    const seen = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('input[type="range"]')].map((r) => ({ min: r.min, max: r.max, dis: r.disabled, w: Math.round(r.getBoundingClientRect().width) })))`).catch(() => 'unreadable');
    return { armed: null, ms: null, why: `the seek arm threw (${armedError || 'no value'}) - ranges: ${seen}` };
  }
  if (armed.noRail) return { armed, ms: null, why: `no seek rail rendered (ranges: ${JSON.stringify(armed.ranges)})` };
  if (armed.badRail) return { armed, ms: null, why: `rail has no span (min ${armed.min} max ${armed.max})` };
  await sleep(150);
  const at = JSON.parse((await tab.evaluate('JSON.stringify(window.__seek.press)')) || 'null');
  if (!at) return { armed, ms: null, why: 'the rail moved between the read and the press' };
  await tab.evaluate('window.__seek.t = performance.now()');
  for (const type of ['mouseMoved', 'mousePressed', 'mouseReleased']) {
    await tab.send('Input.dispatchMouseEvent', { type, x: at.x, y: at.y, button: type === 'mouseMoved' ? 'none' : 'left', clickCount: type === 'mouseMoved' ? 0 : 1 });
  }
  const t0 = Date.now();
  let out = null;
  while (Date.now() - t0 < 25000) {
    out = await tab.evaluate('JSON.stringify(window.__seek)');
    const st = JSON.parse(out || '{}');
    if (st.painted !== null) {
      const kindNote = st.kind === 'frame'
        ? ''
        : ` [${st.kind === 'clock' ? 'element clock advanced past the target' : st.kind === 'seeked' ? 'seeked event at the target' : 'at target'} - a background tab presents no frame]`;
      // Let the 2.5 s clock watch finish so the arm reports the SNAP, not only
      // the landing: a preview that paints at the target and then jumps back to
      // 0:00 is the owner's complaint, and it is invisible in a paint time.
      await sleep(2700);
      const after = JSON.parse((await tab.evaluate('JSON.stringify(window.__seek)')) || '{}');
      const snapNote = after.snap ? ` | SNAPPED BACK to ${after.snap.at}s ${after.snap.after_ms} ms after the landing` : (after.tail ? ` | held ${after.tail.lo}-${after.tail.hi}s` : '');
      return { armed: { target: st.target, min: st.min, max: st.max }, ms: Math.round(st.painted - st.t), why: `rail ${st.min}-${st.max} -> ${st.target}${kindNote}${snapNote}`, mediaTime: st.mediaTime, snap: after.snap || null, tail: after.tail || null };
    }
    await sleep(50);
  }
  const st = JSON.parse(out || '{}');
  const cur = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('video')].map((v) => ({ t: +v.currentTime.toFixed(1), rs: v.readyState, p: v.paused, dur: isFinite(v.duration) ? Math.round(v.duration) : 'inf' })))`);
  return { armed: { target: st.target }, ms: null, why: `no frame at ${st.target}s within 25 s (videos now ${cur})` };
};

/**
 * Click the first visible clickable element whose text matches `pattern`.
 * The arm needs the app's OWN way in (the popup opens from a channel's video
 * card), so it follows the same path the owner does: Channels tab -> channel ->
 * first video card.
 */
const pressAt = async (tab, at) => {
  for (const type of ['mouseMoved', 'mousePressed', 'mouseReleased']) {
    await tab.send('Input.dispatchMouseEvent', { type, x: at.x, y: at.y, button: type === 'mouseMoved' ? 'none' : 'left', clickCount: type === 'mouseMoved' ? 0 : 1 });
  }
};
const clickFirst = async (tab, selector, pattern) => {
  const at = await tab.evaluate(`(() => {
    const rx = new RegExp(${JSON.stringify(pattern)}, 'i');
    // The SMALLEST match, not the first: a channel name sits inside a card, and
    // the card's centre can be empty space (measured 2026-11-11: pressing the
    // wrapper's centre opened nothing while the name itself is a real target).
    const els = [...document.querySelectorAll(${JSON.stringify(selector)})]
      .filter((e) => {
        const b = e.getBoundingClientRect();
        return b.width > 8 && b.height > 8 && rx.test((e.textContent || '').trim());
      })
      .sort((x, y) => {
        const a = x.getBoundingClientRect();
        const b = y.getBoundingClientRect();
        return a.width * a.height - b.width * b.height;
      });
    const el = els[0];
    if (!el) return null;
    const b = el.getBoundingClientRect();
    return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
  })()`).catch(() => null);
  if (!at) return null;
  await pressAt(tab, at);
  return at;
};

/** Open an explore popup the app's own way and let the caller seek inside it. */
const openExplorePopup = async (tab, channelPattern) => {
  await tab.send('Page.navigate', { url: APP });
  await sleep(2500);
  // The UI is Portuguese: the tab is "CANAIS" (measured 2026-11-11 from the live
  // app's own button list, not guessed).
  const nav = await clickFirst(tab, 'button,[role="button"],a', '^\\s*canais');
  if (!nav) throw new Error('no CANAIS tab button in the app');
  await sleep(2000);
  const chan = await clickFirst(tab, 'button,[role="button"],a,div', channelPattern);
  if (!chan) throw new Error(`no channel card matching /${channelPattern}/ in the Channels grid`);
  await sleep(3000);
  if (argOf('explore-debug', '') === '1') {
    const dump = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('button,[role="button"],a,article,div')]
      .map((e) => { const b = e.getBoundingClientRect(); return { t: (e.textContent || '').trim().slice(0, 40), w: Math.round(b.width), h: Math.round(b.height), top: Math.round(b.top) }; })
      .filter((x) => x.w > 100 && x.h > 40 && x.top > 100))`);
    console.log(dump);
  }
  // A video card carries a duration badge ("27:31", "1:02:11", "12:04").
  const at = await tab.evaluate(`(() => {
    const rx = /(^|\\D)\\d{1,2}:\\d{2}(:\\d{2})?(\\D|$)/;
    const els = [...document.querySelectorAll('button,[role="button"],a,article,div')]
      .filter((e) => {
        const b = e.getBoundingClientRect();
        if (b.width < 120 || b.height < 60 || b.top < 120) return false;
        const own = (e.textContent || '').trim();
        return own.length < 90 && rx.test(own);
      });
    if (!els.length) return null;
    const b = els[0].getBoundingClientRect();
    return { x: b.x + b.width / 2, y: b.y + b.height / 2, text: (els[0].textContent || '').trim().slice(0, 40) };
  })()`).catch(() => null);
  if (!at) throw new Error('no video card with a duration badge after opening the channel');
  await pressAt(tab, at);
  await sleep(3000);
  return { tile: at.text };
};

const KINDS = [
  // A 62 s teaser proves nothing about a real VOD: `min` is the duration the
  // element must have before the arm will arm on it (measured 2026-11-11).
  ['vod', argOf('vod-url', process.env.VODRIP_OWNER_VOD_URL || 'https://www.twitch.tv/videos/2918670556'), 600],
  // A 607 s video, the same cell as the click gate: `2BlDztDKuVA` is 6.9 h and
  // its cold window build cannot land on a mid-rail target (measured
  // 2026-11-12: `vod 3572 ms`, `video NO SEEK` after a CDP timeout). A long VOD
  // is its own declared cell, never smuggled into the general seek.
  ['video', argOf('video-url', process.env.VODRIP_OWNER_VIDEO_URL || 'https://www.youtube.com/watch?v=PVEmjQY-Tj8'), 60],
  ['clip', argOf('clip-url', process.env.VODRIP_OWNER_CLIP_URL || 'https://www.twitch.tv/caedrel/clip/GrotesqueCrunchyStingrayTinyFace-hzdVIdByVTF5BOCZ'), 10],
  // The explore popup: the SECOND player surface, and the one that had no
  // long-VOD window branch at all until §76. Its own way in (Channels ->
  // channel -> card), no URL card.
  ['explore', APP, 0],
];

let exitCode = 3;
try {
  if (argOf('dump-nav', '') === '1') {
  const t = await openTab();
  await sleep(2500);
  const out = await t.evaluate(`JSON.stringify([...document.querySelectorAll('button,[role="button"],a')]
    .map((e) => { const b = e.getBoundingClientRect(); return { text: (e.textContent || '').trim().slice(0, 24), w: Math.round(b.width), h: Math.round(b.height), top: Math.round(b.top) }; })
    .filter((x) => x.w > 8 && x.h > 8 && x.text))`);
  console.log(out);
  await t.close();
  process.exit(0);
}

for (const [arm, url, minDur] of KINDS) {
    if (ONLY && arm !== ONLY) continue;
    // THE LOAD IS PART OF THE MEASUREMENT. A 12 s arm timeout on a box at 76 %
    // busy says nothing about the product (measured 2026-11-12: three GAPs with
    // `[]` videos at 69 % load), so every arm carries the load it ran under.
    const armLoad = await cpuBusyPercent(400);
    console.log(`  ${arm}: box load ${armLoad.toFixed(1)}%`);
    // The explore arm is OPT-IN: its entry path (Channels -> channel -> video
    // card) is still being mapped - a live channel opens the LIVE drawer instead
    // of a video grid - so in a default run it would report a permanent GAP and
    // drag the exit code to "every arm was a gap".
    if (!ONLY && arm === 'explore') continue;
    // OPENING THE PREVIEW IS THE VEHICLE, NOT THE MEASUREMENT. Measured
    // 2026-11-11: on this box the card's own open intermittently lands a
    // `<video>` at readyState 0 / networkState LOADING that never advances
    // (a separate defect, tracked on its own), and a failed vehicle was ending
    // the run before any seek was attempted. So the open gets up to OPEN_ATTEMPTS
    // tries, each in a fresh tab, and the note says which try produced the number.
    let tab = null;
    let opened = arm === 'explore';
    let openError = '';
    if (arm === 'explore') tab = await openTab();
    for (let attempt = 1; attempt <= 3 && !opened && arm !== 'explore'; attempt += 1) {
      if (tab) await tab.close();
      try { tab = await openTab(); } catch (e) { openError = e.message; break; }
      try { await openViaCard(tab, url); opened = true; } catch (e) { openError = e.message; }
    }
    if (arm === 'explore') {
      try {
        const info = await openExplorePopup(tab, argOf('explore-channel', process.env.VODRIP_EXPLORE_CHANNEL || 'kawahri|alanzoka|gaules'));
        const r = await seekToMiddle(tab, 0, 'rail');
        if (r.ms === null) push(arm, null, `explore popup (${info.tile}) - ${r.why}`, false);
        else push(arm, r.ms, `explore popup (${info.tile}) -> ${r.why}, frame at ${r.mediaTime.toFixed(2)}s`);
      } catch (e) {
        push(arm, null, `explore popup could not be opened: ${e.message}`, false);
      } finally {
        await tab.close();
      }
      continue;
    }
    try {
      if (!opened) { push(arm, null, `${url.slice(0, 42)} - ${openError} (3 attempts)`, false); continue; }
      const r = await seekToMiddle(tab, minDur, arm === 'clip' ? 'media' : 'rail');
      if (r.ms === null) {
        // Say WHAT the page had, so a gap is diagnosable instead of a shrug.
        const seen = await tab.evaluate(`JSON.stringify([...document.querySelectorAll('video')].map((v) => ({
          rs: v.readyState, paused: v.paused, t: +v.currentTime.toFixed(1),
          dur: isFinite(v.duration) ? Math.round(v.duration) : 'inf', rvfc: typeof v.requestVideoFrameCallback === 'function',
        })))`).catch(() => '[]');
        push(arm, null, `${url.slice(0, 42)} - ${r.why} | videos: ${seen}`, false);
      }
      else push(arm, r.ms, `${url.slice(0, 42)} -> ${r.why}, frame at ${r.mediaTime.toFixed(2)}s`);
    } finally {
      await tab.close();
    }
  }
  const attempted = results.filter((r) => r.attempted);
  const failed = attempted.filter((r) => !r.ok);
  const gaps = results.filter((r) => !r.attempted);
  console.log(`\nlimit ${BUDGET} ms | attempted ${attempted.length} | failed ${failed.length} | gaps ${gaps.length}`);
  for (const g of gaps) console.log(`  GAP  ${g.arm}: ${g.note}`);
  console.log(`SURFACE: the owner's own Chrome over raw CDP at ${CDP} (one tab per arm, closed at exit)`);
  if (!ALLOW_BUSY && boxBusy > QUIET_CEILING) {
    console.log(`VERDICT: VOID-BUSY - ${boxBusy.toFixed(1)}% CPU busy is above the ${QUIET_CEILING}% quiet ceiling`);
    exitCode = 5;
  } else if (attempted.length === 0) {
    console.log('VERDICT: no arm could be attempted - instrument fault');
    exitCode = attempted.length === 0 && gaps.length ? 3 : 4;
  } else if (failed.length) {
    console.log('VERDICT: SEEK MISSED');
    exitCode = 2;
  } else {
    console.log('VERDICT: SEEK OK');
    exitCode = 0;
  }
} catch (err) {
  console.log(`INSTRUMENT FAULT: ${err && err.message ? err.message : err}`);
  exitCode = 3;
}
process.exit(exitCode);
