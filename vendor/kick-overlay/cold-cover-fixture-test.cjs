// Cold-preroll fixture: a real ad-only live playlist, served locally, driven
// through the real worker and the real page module.
//
// Why this exists: KO-20261023-01 ("cold preroll native ad stays visible too
// long") could not be measured in the owner Chrome on 2026-10-26 — Twitch served
// 5 ad-net requests and painted no ad in 150 s, so there was no preroll window to
// time. A live pod cannot be manufactured. This fixture manufactures the *input*
// instead: the m3u8 bytes Twitch would serve, with the markers the extension
// keys on, plus the real worker consuming them and the real page module acting
// on the resulting message.
//
// Chain proved here:
//   fixtures/cold-preroll/*.m3u8  (real bytes, real HTTP, 127.0.0.1)
//     -> workerMain()  (real code, stubbed transport) -> digest + `ad-hold` on
//        the real BroadcastChannel contract
//     -> twitch-adblock.js page module (real code, stubbed DOM) -> cold-cover,
//        then overlay-reveal once the clean frame is healthy.
//
// Arms:
//   GREEN  real source: cold-cover fires ON the ad-hold tick, the native player
//          is PAUSED and NOT hidden (a hold freezes the last live frame instead
//          of replacing the screen with black), the notice is a small panel and
//          not a full-screen rectangle, and overlay-reveal lands inside the
//          bound, at which point the native IS hidden and the frame IS opaque.
//   SPARSE a throttled tab (one healthy sample after a >1.5s gap) still
//          reveals: a background tab's heartbeat cannot starve the health gate.
//   RED    pre-fix mutation (`if (overlay.frame && ...)` -> `if (false)`,
//          i.e. no cold cover): no cold-cover event. The detector must catch
//          this or it measures nothing.
//   RED-2  the 2026-11-07 defect mutation: paint the frame and hide the native
//          on the hold tick again. The GREEN assertion must fail on it, or the
//          "no black screen" property is not being measured.
//   FREEZE-REFUSALS  both pause helpers are driven through a real user resume
//          and a live hand-back wait (each with a RED control), and a DOM read
//          that throws in a guard must write `guard-threw`; restoring the
//          unguarded read must lose that row and abort the call.
//
// `node cold-cover-fixture-test.cjs` (no frameworks, no browser).
'use strict';
const fs = require('fs');
const http = require('http');
const path = require('path');
const { makePage, settle, healthySt } = require('./mute-decision-test.cjs');
const clock = require('../_tools/test-clock.cjs');

// The checkout is CRLF; every mutation below is written LF-only.
const SOURCE = fs.readFileSync(path.join(__dirname, 'twitch-adblock.js'), 'utf8').replace(/\r\n/g, '\n');
const FIXTURES = path.join(__dirname, 'fixtures', 'cold-preroll');
// The hold no longer waits for the frame (0.8.93: `ad-hold` is posted BEFORE the
// clean source is minted, and waiting for the frame is what let the ad play for
// four seconds), so the pre-fix mutation targets the branch that still exists.
const PRE_FIX_MUTATION = [
  'if (!overlay.revealed && !overlay.playing) {',
  'if (false) { // pre-fix: no cold cover',
];
// The black-screen defect the owner photographed on 2026-11-08: the hold hid
// the native video, so with the clean frame still hidden there was nothing on
// screen but the panel. The mutant restores the hide and the GREEN assertion on
// "the native is not hidden" must catch it.
const PAINT_MUTATION = [
  ['try { pausedByUs = pauseNativeForHold(v); } catch { /* ignore */ }', 'try { hideNativeVideos(); } catch { /* ignore */ }'],
];
const LIVE_HOST = 'https://video-edge-a.playlist.ttvnw.net';
const CHANNEL = 'rodil';

// ---- 1. serve the fixture playlists over real HTTP -------------------------
const ROUTES = {
  '/channel/hls/rodil.m3u8': 'master.m3u8',
  '/v1/playlist/ad.m3u8': 'media-ad.m3u8',
  '/v1/playlist/clean.m3u8': 'media-clean.m3u8',
};

function startServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const file = ROUTES[(req.url || '').split('?')[0]];
      if (!file) {
        res.writeHead(404, { 'content-type': 'text/plain' });
        res.end('not found');
        return;
      }
      const body = fs.readFileSync(path.join(FIXTURES, file));
      res.writeHead(200, { 'content-type': 'application/vnd.apple.mpegurl', 'content-length': body.length });
      res.end(body);
    });
    server.listen(0, '127.0.0.1', () => resolve({ server, base: `http://127.0.0.1:${server.address().port}` }));
  });
}

// Twitch-shaped URL -> the local file that stands in for it. Anything else (GQL,
// ad creatives) gets a fast 404 so the real code takes its failure path instead
// of hanging.
function makeTransport(base) {
  return async function transport(input) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    let pathname = null;
    if (url.startsWith(LIVE_HOST)) pathname = url.slice(LIVE_HOST.length);
    if (pathname && ROUTES[pathname.split('?')[0]]) {
      const r = await fetch(base + pathname, { signal: AbortSignal.timeout(5000) });
      const text = await r.text();
      return new Response(text, {
        status: 200,
        headers: { 'content-type': 'application/vnd.apple.mpegurl' },
      });
    }
    return new Response('{}', { status: 404, headers: { 'content-type': 'application/json' } });
  };
}

// ---- 2. run the real workerMain against that transport ---------------------
function runWorker(source, transport) {
  const debug = [];
  const bypass = [];
  class BroadcastChannelStub {
    constructor(name) {
      this.name = name;
      this.onmessage = null;
      this.sink = name === 'ko-adblock-bypass' ? bypass : debug;
    }
    postMessage(msg) { this.sink.push(msg); }
  }
  const self = {
    fetch: transport,
    addEventListener(type, fn) { if (type === 'message') self._onMessage = fn; },
    postMessage() {},
    location: { href: 'https://www.twitch.tv/rodil' },
  };

  // The module's own prelude, verbatim in shape (see twitch-adblock.js:2628).
  const prelude = [
    'const __KO_CLIENT_ID="fixture";',
    'const __KO_GQL_HASH="fixture";',
    'const __KO_GQL_URL="https://gql.example/gql";',
    'const __KO_PLAYER_TYPE="popout";',
    'const __KO_PLATFORM="web";',
    'const __KO_PAGE_ID="fixture-page";',
  ].join('');

  const workerMainSrc = locateWorkerMain(source);
  const factory = new Function(
    'self', 'BroadcastChannel', 'performance', 'console',
    `${prelude}(${workerMainSrc})();`,
  );
  factory(self, BroadcastChannelStub, { now: () => Date.now() }, console);
  return { self, debug, bypass };
}

// ---- 3. text extraction of workerMain (brace-matched, string aware) --------
function locateWorkerMain(source) {
  const start = source.indexOf('function workerMain()');
  if (start < 0) throw new Error('workerMain not found in the module source');
  let i = source.indexOf('{', start);
  let depth = 0;
  let quote = null;
  let prev = '';
  for (; i < source.length; i++) {
    const ch = source[i];
    if (quote) {
      if (ch === '\\') { i++; continue; }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === '`') { quote = ch; continue; }
    if (ch === '/' && source[i + 1] === '/') { i = source.indexOf('\n', i); if (i < 0) break; continue; }
    if (ch === '/' && source[i + 1] === '*') { i = source.indexOf('*/', i); if (i < 0) break; i++; continue; }
    if (ch === '{') depth++;
    if (ch === '}') {
      depth--;
      if (depth === 0) return source.slice(start, i + 1);
    }
    prev += ch;
  }
  throw new Error('workerMain braces did not balance');
}

async function main() {
  const { server, base } = await startServer();
  const transport = makeTransport(base);
  const worker = runWorker(SOURCE, transport);

  const checks = [];
  const check = (name, fn) => {
    try {
      fn();
      checks.push({ name, status: 'PASS' });
      console.log(`PASS ${name}`);
    } catch (error) {
      checks.push({ name, status: 'FAIL', detail: error.message });
      console.log(`FAIL ${name}  ${error.message}`);
    }
  };
  const assert = (cond, msg) => { if (!cond) throw new Error(msg); };

  // The worker learns the channel from the master URL, exactly as on Twitch.
  await worker.self.fetch(`${LIVE_HOST}/channel/hls/${CHANNEL}.m3u8`, { signal: AbortSignal.timeout(5000) });
  await settle(30);

  // The cold preroll: every segment is an ad, wrapped in the stitched-ad
  // DATERANGE the extension keys on.
  const adRes = await worker.self.fetch(`${LIVE_HOST}/v1/playlist/ad.m3u8`, { signal: AbortSignal.timeout(5000) });
  const adText = await adRes.text();
  await settle(80);

  check('fixture served: ad-only playlist carries stitched-ad markers', () => {
    assert(/twitch-stitched-ad/.test(adText), 'no twitch-stitched-ad marker in the served bytes');
    assert(/X-TV-TWITCH-AD-URL/.test(adText), 'no X-TV-TWITCH-AD-URL marker in the served bytes');
    assert(!/#EXTINF:\d+\.\d+,live/.test(adText), 'the ad playlist contains live-suffixed content segments');
  });

  const adDigest = worker.debug.filter((m) => m.type === 'playlist' && /ad\.m3u8/.test(m.url || '')).pop();
  check('worker digest: the ad playlist reads as ad-only + stitched', () => {
    assert(adDigest, `no playlist digest for the ad url; got ${JSON.stringify(worker.debug.map((m) => m.type))}`);
    assert(adDigest.adOnly === true, `adOnly=${adDigest.adOnly}`);
    assert(adDigest.adExtinf === adDigest.extinf, `adExtinf=${adDigest.adExtinf} extinf=${adDigest.extinf}`);
    assert(adDigest.hasStitched === true, `hasStitched=${adDigest.hasStitched}`);
  });

  const cleanRes = await worker.self.fetch(`${LIVE_HOST}/v1/playlist/clean.m3u8`, { signal: AbortSignal.timeout(5000) });
  await cleanRes.text();
  await settle(80);
  const cleanDigest = worker.debug.filter((m) => m.type === 'playlist' && /clean\.m3u8/.test(m.url || '')).pop();
  check('worker digest: a clean playlist is NOT an ad (negative control)', () => {
    assert(cleanDigest, 'no digest for the clean url');
    assert(cleanDigest.adOnly === false, `adOnly=${cleanDigest.adOnly}`);
    assert(cleanDigest.adExtinf === 0, `adExtinf=${cleanDigest.adExtinf}`);
  });

  const adHold = worker.bypass.filter((m) => m.type === 'ad-hold').pop();
  check('worker posts a real ad-hold on the bypass channel', () => {
    assert(adHold, `no ad-hold; bypass types=${JSON.stringify(worker.bypass.map((m) => m.type))}`);
    assert(adHold.channel === CHANNEL, `channel=${adHold.channel}`);
  });

  // ---- page arms -----------------------------------------------------------
  // A prewarmed standby frame exists before the pod, which is what the cold
  // cover path needs (twitch-adblock.js:1468).
  async function arm(source, label, opts) {
    const page = makePage(source);
    const events = [];
    page.document.dispatchEvent = (e) => {
      if (e && e.type === 'ko-adlog') {
        try { events.push(JSON.parse(e.detail)); } catch { /* ignore */ }
      }
    };
    const at = (name) => events.filter((e) => e.ev === name);
    page.video.style = {};
    page.video.muted = true;
    page.bypass({ type: 'standby-start', url: 'https://clean.example/live.m3u8', channel: CHANNEL });
    await settle(20);
    page.frameMsg({ t: 'ready' });
    page.frameMsg(healthySt()); // standby healthy but still hidden (not adopted)
    await settle(20);

    const t0 = Date.now();
    // In production the worker's prelude carries the page's own id
    // (__KO_PAGE_ID), and the bypass handler drops anything else. Re-stamp it
    // here so the message is the one the real page would accept.
    const pageId = page.stats() && page.stats().pageId;
    page.bypass({ ...adHold, page: pageId });
    await settle(30);
    const coverEvents = at('cold-cover');
    const coveredAt = coverEvents.length ? Date.now() - t0 : null;
    const nativeHiddenAtHold = page.video.style.visibility === 'hidden';
    const pausedAtHold = page.video.paused === true;
    const frameOpacityAtHold = page.frame ? page.frame.style.opacity : null;
    const coverAtHold = page.cover ? page.cover.style.display : null;
    const coverText = page.cover ? page.cover.textContent : null;
    const coverCss = page.cover ? page.cover.style.cssText : '';

    if (opts && opts.sparse) {
      // A background tab: the frame's timer is throttled to one sample every
      // 10-30s. The gate must reveal on that single healthy sample instead of
      // counting to three and letting the bound stop a healthy player.
      // THE GAP IS MEASURED, NOT ASSUMED. A real throttled frame keeps DECODING
      // between the two reports it gets: its playhead advances by the wall-clock
      // gap, and a sample that repeats the same `pos` after >2 s is exactly what
      // the product's pos-frozen guard refuses (`playing-not-healthy
      // {why:'pos-frozen'}`). A fixture that hardcoded `pos: 31.7` after a
      // `settle(1700)` therefore measured the GUARD instead of the sparse gate
      // whenever the box stalled (measured 2026-11-24 and again 2026-11-27: the
      // same tree printed `FAIL ... checks=18 failed=1` inside one gate run at
      // 8 pinned cores and `PASS` 3/3 alone). The playhead now advances by the gap
      // that actually elapsed, so an overshoot keeps the sample healthy - and the
      // arm's verdict stops depending on the box. `sparseGapMs` lets the caller
      // force an overshoot and require the SAME verdict.
      // `settle()` advances the VIRTUAL clock (`_tools/test-clock.cjs`), which is also
      // the `Date` the product runs on, so the gap a throttled frame would see is
      // `clock.now()` - reading the real `Date.now()` here measured ~0 ms and sent
      // `pos: 30.05`, which the product correctly refused as `why:'advancing'`.
      const gapFrom = clock.now();
      await settle(opts && opts.sparseGapMs ? opts.sparseGapMs : 1700);
      const gapS = Math.max(0.05, (clock.now() - gapFrom) / 1000);
      page.frameMsg(healthySt({ pos: Number((30 + gapS).toFixed(3)) }));
      await settle(60);
    } else {
      for (let i = 0; i < 3; i++) page.frameMsg(healthySt());
      await settle(30);
    }
    const revealEvents = at('overlay-reveal');
    const revealedAt = revealEvents.length ? Date.now() - t0 : null;
    const nativeHiddenAfterReveal = page.video.style.visibility === 'hidden';
    const frameOpacityAfterReveal = page.frame ? page.frame.style.opacity : null;
    const coverAfterReveal = page.cover ? page.cover.style.display : null;

    return {
      label,
      coveredAt,
      revealedAt,
      nativeHiddenAtHold,
      pausedAtHold,
      frameOpacityAtHold,
      coverAtHold,
      coverText,
      coverCss,
      coverAfterReveal,
      nativeHiddenAfterReveal,
      frameOpacityAfterReveal,
      coverEvents,
      revealEvents,
      events,
    };
  }

  // ---- the panel must never outlive the hold (owner report 2026-11-09) -----
  // "sem anuncio carregando a live" stayed on the NORMAL stream for the whole
  // session and only fullscreen hid it: a painted node with no owner. Two
  // invariants answer it, and both are checked here.
  //   (1) the paint is DERIVED from state by syncCover(), never set by a flag;
  //   (2) one node per id, so a rebuild cannot orphan a painted panel.
  const syncCoverSource = (() => {
    const grab = (name) => {
      const at = SOURCE.indexOf(`function ${name}(`);
      if (at < 0) throw new Error(`${name}() is missing from the shipped source`);
      let depth = 0;
      for (let i = SOURCE.indexOf('{', at); i < SOURCE.length; i++) {
        if (SOURCE[i] === '{') depth++;
        else if (SOURCE[i] === '}') {
          depth--;
          if (depth === 0) return SOURCE.slice(at, i + 1);
        }
      }
      throw new Error(`unbalanced ${name}()`);
    };
    // The shipped pair: the sizing helper and the state-driven painter.
    return [grab('sizeCover'), grab('syncCover')].join('\n');
  })();
  check('the panel paint follows state (shipped syncCover, driven directly)', () => {
    const run = (state) => {
      const cover = { isConnected: true, style: { display: 'flex' } };
      const overlay = Object.assign({ cover, video: null }, state);
      // eslint-disable-next-line no-new-func
      const mainVideo = () => null;
      // eslint-disable-next-line no-new-func
      new Function('overlay', 'mainVideo', `${syncCoverSource}; syncCover();`)(overlay, mainVideo);
      return cover.style.display;
    };
    assert(run({ coldCover: true, revealed: false, adActive: true }) === 'flex', 'a live hold must paint');
    assert(run({ coldCover: false, revealed: false, adActive: true }) === 'none', 'a cleared hold must un-paint');
    assert(run({ coldCover: true, revealed: true, adActive: true }) === 'none', 'a revealed player must win over a stale hold');
    assert(run({ coldCover: true, revealed: false, adActive: false }) === 'none', 'a pod that ended must un-paint');
    const hidden = { isConnected: true, style: { display: 'none' } };
    // eslint-disable-next-line no-new-func
    new Function('overlay', 'mainVideo', `${syncCoverSource}; syncCover();`)({ cover: hidden, video: null, coldCover: true, revealed: false, adActive: true }, () => null);
    assert(hidden.style.display === 'flex', 'and it re-paints a fresh hold');
  });
  check('the paint is enforced on the position tick, and the panel is deduped', () => {
    const tick = SOURCE.slice(SOURCE.indexOf('function positionOverlay()'), SOURCE.indexOf('function positionOverlay()') + 200);
    assert(/syncCover\(\);/.test(tick), 'positionOverlay no longer enforces the panel state');
    assert(SOURCE.includes("for (const staleId of ['ko-adfix-badge', 'ko-adfix-cover'])"), 'a rebuild can orphan a painted panel');
    const mutated = SOURCE.replace('  function positionOverlay() {\n    syncCover();', '  function positionOverlay() {\n    void 0;');
    assert(mutated !== SOURCE && !/syncCover\(\);/.test(mutated.slice(mutated.indexOf('function positionOverlay()'), mutated.indexOf('function positionOverlay()') + 200)), 'the enforcement mutation did not apply');
  });
  // The pod-end path must leave nothing painted either (it removes the node).
  const cleared = await (async () => {
    const page = makePage(SOURCE);
    page.video.style = {};
    page.video.muted = true;
    page.bypass({ type: 'standby-start', url: 'https://clean.example/live.m3u8', channel: CHANNEL });
    await settle(20);
    page.frameMsg({ t: 'ready' });
    page.frameMsg(healthySt());
    await settle(20);
    const pageId = page.stats() && page.stats().pageId;
    page.bypass({ type: 'ad-hold', channel: CHANNEL, page: pageId });
    await settle(30);
    const shownAtHold = page.cover ? page.cover.style.display : null;
    page.bypass({ type: 'ad-end', page: pageId });
    await settle(200);
    const after = page.cover && page.cover.isConnected !== false ? page.cover.style.display : 'removed';
    return { shownAtHold, after };
  })();
  check('a pod that ends leaves no panel painted', () => {
    assert(cleared.shownAtHold === 'flex', `cover at hold=${cleared.shownAtHold}`);
    assert(cleared.after === 'none' || cleared.after === 'removed', `panel still painted: ${cleared.after}`);
  });

  const green = await arm(SOURCE, 'green');
  check('GREEN: cold-cover fires on the ad-hold tick', () => {
    assert(green.coverEvents.length >= 1, `no cold-cover; adlog=${JSON.stringify(green.events.map((e) => e.ev))}`);
    assert(green.coveredAt !== null && green.coveredAt <= 2000, `cover took ${green.coveredAt} ms, bound is 2000`);
    assert(green.coverEvents[0].d.reason === 'ad-hold', `reason=${green.coverEvents[0].d.reason}`);
  });
  check('GREEN: the hold freezes the picture instead of hiding it (no black screen)', () => {
    assert(green.nativeHiddenAtHold !== true, 'the native video was hidden on the hold tick — with the frame still hidden that is the black screen the owner photographed');
    assert(green.pausedAtHold === true, 'the native was not paused on the hold tick — the ad keeps playing under the notice');
    assert(green.frameOpacityAtHold !== '1', `frame was raised to opacity ${green.frameOpacityAtHold} before the source played — that is the second half of the black screen`);
  });
  check('GREEN: the hold paints black over the player, never a full-viewport rectangle', () => {
    assert(green.coverAtHold === 'flex', `cover panel display=${green.coverAtHold}`);
    assert(/carregando/.test(String(green.coverText)), `cover says: ${green.coverText}`);
    // Owner order 2026-11-11: the ad's first frames reach the screen GREEN, so
    // the hold paints them black - but only the player's own rect. `inset:0`
    // (the whole viewport) is still the defect this arm exists for.
    assert(!/inset:\s*0/.test(green.coverCss), `the cover is painted full-viewport (inset:0): ${green.coverCss}`);
    assert(/background:\s*#000/.test(green.coverCss) || /background-color:\s*#000/.test(green.coverCss),
      `the cover is not opaque black, so an ad's green frame shows through: ${green.coverCss}`);
  });
  check('GREEN: overlay-reveal lands inside the cold-cover window and swaps the surfaces', () => {
    assert(green.revealEvents.length >= 1, `no overlay-reveal; adlog=${JSON.stringify(green.events.map((e) => e.ev))}`);
    assert(green.revealedAt !== null && green.revealedAt < 3000, `reveal at ${green.revealedAt} ms, the hold bound is 3000`);
    assert(green.revealedAt > green.coveredAt, 'reveal happened before the cover');
    assert(green.nativeHiddenAfterReveal === true, 'the native player stayed visible after the reveal');
    assert(green.frameOpacityAfterReveal === '1', `frame opacity after reveal = ${green.frameOpacityAfterReveal}`);
    assert(green.coverAfterReveal === 'none', `the cover panel stayed up over the clean picture: ${green.coverAfterReveal}`);
  });

  // ---- why was the freeze refused, and who parked the element? -------------
  // `cold-cover {paused:true}` used to be the same row whether our hold paused
  // the native or the page had already parked it, and every refusal in the two
  // native pause helpers was a bare return. The ring could not answer either
  // question. These arms run BOTH helpers through the real makePage world; no
  // second stub world is introduced here.
  const REFUSAL_CALLS = [
    // user-resumed and handback-wait were string-asserted here; they are now
    // driven states below (stateProbe), so text alone cannot pass them.
    ["nativePauseRefuse('pauseNativeForHold', 'no-video-or-paused')", "if (!v || v.paused) return false;"],
    ["nativePauseRefuse('pauseNativeForHold', 'user-parked')", 'if (pauseRefusedByUser()) return false;'],
    ["nativePauseRefuse('pauseNativeForHold', 'pause-threw')", 'return false;'],
    ["nativePauseRefuse('freezeNativeForPod', 'no-video')", 'if (!v || !v.isConnected) return null;'],
    ["nativePauseRefuse('freezeNativeForPod', 'already-paused')", 'if (v.paused) return null;'],
    ["nativePauseRefuse('freezeNativeForPod', 'user-parked')", 'if (pauseRefusedByUser()) return null;'],
    ["nativePauseRefuse('freezeNativeForPod', 'pause-threw')", 'return null;'],
  ];
  check('FREEZE-REFUSALS WIRING: every refusal exit names its reason with its own ordinal', () => {
    assert(SOURCE.includes('const KO_NATIVE_PAUSE_REFUSED = new Map();'), 'no counted refusal map');
    assert(SOURCE.includes("adLog('native-pause-refused', { where, why, n })"), 'the refusal helper writes no counted ko.adlog row');
    for (const [call, guard] of REFUSAL_CALLS) {
      assert(SOURCE.includes(call), `missing refusal call: ${call}`);
      assert(SOURCE.includes(guard), `the guard it explains moved: ${guard}`);
    }
    assert(green.coverEvents[0].d.pausedByUs === true, 'when our hold made the pause, the cold-cover row must say pausedByUs:true');
  });

  async function refusalProbe(source, prePaused) {
    // The cover half: a pod opened over an element the PAGE parked itself.
    const covered = makePage(source);
    covered.video.style = {};
    covered.video.muted = true;
    covered.video.paused = prePaused;
    covered.bypass({ type: 'standby-start', url: 'https://clean.example/live.m3u8', channel: CHANNEL });
    await settle(20);
    covered.frameMsg({ t: 'ready' });
    covered.frameMsg(healthySt());
    await settle(20);
    covered.bypass({ type: 'ad-hold', channel: CHANNEL });
    await settle(30);
    const cover = (covered.logsOf('cold-cover')[0] || {}).d;

    // The direct half: fresh makePage world, so a hold's own `pauseBeforeAd`
    // cannot mask a later guard. Both doors are real product seams.
    const page = makePage(source);
    const st = page.stats();
    const v = page.video;
    const results = {
      nullHold: st.pauseNativeForHold(null),
      parkedHold: st.pauseNativeForHold({ paused: true, isConnected: true }),
      okHold: st.pauseNativeForHold({ paused: false, isConnected: true, pause() { this.paused = true; } }),
      threwHold: st.pauseNativeForHold({ paused: false, isConnected: true, pause() { throw new Error('stub pause'); } }),
    };
    page.document.visibilityState = 'hidden';
    results.hiddenHold = st.pauseNativeForHold({ paused: false, isConnected: true, pause() { this.paused = true; } });
    page.document.visibilityState = 'visible';
    v.isConnected = false;
    results.noVideoFreeze = st.freezeNativeForPod();
    results.noVideoFreezeAgain = st.freezeNativeForPod(); // dedupe, not a second row
    v.isConnected = true;
    v.paused = true;
    results.pausedFreeze = st.freezeNativeForPod();
    v.paused = false;
    page.document.visibilityState = 'hidden';
    results.hiddenFreeze = st.freezeNativeForPod();
    page.document.visibilityState = 'visible';
    v.paused = false; // the hidden freeze above legitimately paused it; reset before the throw arm
    const realPause = v.pause;
    v.pause = () => { throw new Error('stub pause'); };
    results.threwFreeze = st.freezeNativeForPod();
    v.pause = realPause;
    return {
      cover,
      rows: page.logsOf('native-pause-refused').map((l) => l.d),
      results,
    };
  }
  const expectRefusals = (probe) => {
    const seen = probe.rows.map((r) => `${r.where}|${r.why}|${r.n}`);
    const want = [
      'pauseNativeForHold|no-video-or-paused|1', 'pauseNativeForHold|no-video-or-paused|2',
      'pauseNativeForHold|pause-threw|1',
      'freezeNativeForPod|no-video|1', 'freezeNativeForPod|no-video|2',
      'freezeNativeForPod|already-paused|1',
      'freezeNativeForPod|pause-threw|1',
    ];
    assert(seen.length === want.length, `refusal rows=${JSON.stringify(seen)}, expected exactly ${want.length}`);
    for (const key of want) assert(seen.filter((s) => s === key).length === 1, `refusal ${key} not written exactly once: ${JSON.stringify(seen)}`);
    assert(probe.results.okHold === true, 'a successful hold pause was changed');
    assert(probe.results.nullHold === false && probe.results.parkedHold === false
      && probe.results.threwHold === false, 'a refusal changed its return value');
    assert(probe.results.hiddenHold === true, 'a hidden tab still lets the hold pause an already-playing ad');
    assert(probe.results.noVideoFreeze === null && probe.results.noVideoFreezeAgain === null
      && probe.results.pausedFreeze === null && probe.results.threwFreeze === null, 'a pod-freeze refusal changed its return value');
    assert(!!probe.results.hiddenFreeze,
      'a hidden tab still lets the pod freeze an already-playing ad');
    assert(probe.cover && probe.cover.paused === true && probe.cover.pausedByUs === false,
      `a page-parked element must not be credited to us: ${JSON.stringify(probe.cover)}`);
  };
  const refusalGreen = await refusalProbe(SOURCE, true);
  check('FREEZE-REFUSALS GREEN: every refusal event writes its own counted row; a page park is not credited to us', () => {
    expectRefusals(refusalGreen);
  });

  // RED: restore the page-load dedupe. Every repeated no-video refusal vanishes,
  // so a later episode is silent or wears the first event's reason. The GREEN
  // expectation must fail on behaviour, not on text.
  const noRepeat = SOURCE.split(
    '    try { adLog(\'native-pause-refused\', { where, why, n }); } catch { /* logging never decides */ }',
  ).join(
    '    if (n > 1) return; // RED: every later refusal goes silent\n'
      + '    try { adLog(\'native-pause-refused\', { where, why, n }); } catch { /* logging never decides */ }',
  );
  check('the refusal-dedupe mutation applied', () => {
    assert(noRepeat !== SOURCE, 'the dedupe mutation did not apply — the RED arm would be vacuous');
  });
  const refusalDeduped = await refusalProbe(noRepeat, true);
  check('FREEZE-REFUSALS RED: a page-load dedupe hides later refusals and their ordinals', () => {
    assert(refusalDeduped.rows.length === 5,
      `deduped rows=${JSON.stringify(refusalDeduped.rows.map((r) => `${r.where}|${r.why}|${r.n}`))}, expected 5`);
    let failed = false;
    try { expectRefusals(refusalDeduped); } catch { failed = true; }
    assert(failed, 'the GREEN arm passed with every repeated refusal removed — it measures nothing');
  });

  // The same arm against a source with every helper CALL removed (the helper
  // itself stays): if it still passed, the GREEN arm would be vacuous.
  const noRefusalCalls = SOURCE.split('\n')
    .filter((line) => !line.includes("nativePauseRefuse('") && !line.includes('pausedByUs, //'))
    .join('\n')
    .replace(
      '          let pausedByUs = false;\n          try { pausedByUs = pauseNativeForHold(v); } catch { /* ignore */ }',
      '          try { pauseNativeForHold(v); } catch { /* ignore */ }',
    );
  check('the refusal-call removal applied', () => {
    const codeLines = noRefusalCalls.split('\n').filter((line) => !line.trim().startsWith('//'));
    assert(noRefusalCalls !== SOURCE, 'the refusal-call mutation did not apply — the RED arm would be vacuous');
    assert(!noRefusalCalls.includes("nativePauseRefuse('"), 'a refusal call survived the mutation');
    assert(!codeLines.some((line) => line.includes('pausedByUs')), 'the cold-cover attribution survived the mutation');
  });
  const refusalRed = await refusalProbe(noRefusalCalls, true);
  check('FREEZE-REFUSALS RED: without the helper calls the GREEN arm fails', () => {
    assert(refusalRed.rows.length === 0, `helper-free source still wrote refusal rows: ${JSON.stringify(refusalRed.rows)}`);
    let failed = false;
    try { expectRefusals(refusalRed); } catch { failed = true; }
    assert(failed, 'the GREEN arm still passed with every refusal call removed — it measures nothing');
    assert(refusalRed.cover && refusalRed.cover.paused === true && !('pausedByUs' in refusalRed.cover),
      'the helper-free source should have no attribution field on the cold-cover row');
  });

  // The four reasons that used to be string assertions are now DRIVEN states.
  // `user-resumed`: a real keydown + media play event reaches the page's own
  // listener and stamps adUiUserResumeAt (twitch-adblock.js:2413).
  // `handback-wait`: a full revealed pod ending on an element at rs:2 arms the
  // real wait (twitch-adblock.js:3498). Both then call the real exported helpers.
  async function stateProbe(source, state) {
    const page = makePage(source);
    page.video.style = {};
    page.video.muted = true;
    page.bypass({ type: 'standby-start', url: 'https://clean.example/live.m3u8', channel: CHANNEL });
    await settle(20);
    page.frameMsg({ t: 'ready' });
    page.frameMsg(healthySt());
    await settle(20);
    if (state === 'user-resumed') {
      page.bypass({ type: 'ad-hold', channel: CHANNEL });
      await settle(30);
      page.document.fire({ type: 'keydown', key: ' ', target: page.video });
      page.document.fire({ type: 'play', target: page.video });
      await settle(10);
    } else {
      page.video.readyState = 2;
      page.bypass({ type: 'ad-hold', channel: CHANNEL });
      page.bypass({ type: 'ad-start', url: 'https://clean.example/live.m3u8', channel: CHANNEL });
      await settle(20);
      page.frameMsg({ t: 'ready' });
      for (let i = 0; i < 3; i += 1) page.frameMsg(healthySt({ pos: 100 + i * 0.28, lat: 3 }));
      await settle(10);
      page.bypass({ type: 'ad-end', channel: CHANNEL });
      await settle(60);
    }
    const liveWait = !!page.stats().handbackWait();
    const resumes = page.logsOf('ad-ui-hold').filter((l) => l.d.act === 'user-resume');
    const waits = page.logsOf('handback-wait');
    const v = { paused: false, isConnected: true, pause() { this.paused = true; } };
    const results = { hold: page.stats().pauseNativeForHold(v), freeze: page.stats().freezeNativeForPod() };
    return { liveWait, resumes, waits, results, rows: page.logsOf('native-pause-refused').map((l) => l.d) };
  }
  const expectState = (probe, state) => {
    if (state === 'user-resumed') {
      assert(probe.resumes.length === 1, `the gesture never produced a user-resume row: ${JSON.stringify(probe.resumes)}`);
    } else {
      assert(probe.liveWait && probe.waits.length >= 1,
        `no live hand-back wait: live=${probe.liveWait} rows=${JSON.stringify(probe.waits.map((w) => w.d))}`);
    }
    for (const where of ['pauseNativeForHold', 'freezeNativeForPod']) {
      const rows = probe.rows.filter((r) => r.why === state && r.where === where);
      assert(rows.length === 1, `${where} wrote ${rows.length} ${state} rows: ${JSON.stringify(probe.rows)}`);
    }
    assert(probe.results.hold === false && probe.results.freeze === null,
      `a ${state} guard changed its return value: ${JSON.stringify(probe.results)}`);
  };
  const userResumeGreen = await stateProbe(SOURCE, 'user-resumed');
  check('FREEZE-REFUSALS BEHAVIORAL: a real user resume is named by both helpers', () => {
    expectState(userResumeGreen, 'user-resumed');
  });
  const userResumeRed = await stateProbe(noRefusalCalls, 'user-resumed');
  check('FREEZE-REFUSALS BEHAVIORAL RED: the user-resume arm fails without its refusal calls', () => {
    assert(userResumeRed.rows.length === 0, `helper-free source still wrote rows: ${JSON.stringify(userResumeRed.rows)}`);
    let failed = false;
    try { expectState(userResumeRed, 'user-resumed'); } catch { failed = true; }
    assert(failed, 'the user-resume arm passed with every refusal call removed — it measures nothing');
  });
  const handbackGreen = await stateProbe(SOURCE, 'handback-wait');
  check('FREEZE-REFUSALS BEHAVIORAL: a live hand-back wait is named by both helpers', () => {
    expectState(handbackGreen, 'handback-wait');
  });
  const handbackRed = await stateProbe(noRefusalCalls, 'handback-wait');
  check('FREEZE-REFUSALS BEHAVIORAL RED: the hand-back arm fails without its refusal calls', () => {
    assert(handbackRed.rows.length === 0, `helper-free source still wrote rows: ${JSON.stringify(handbackRed.rows)}`);
    let failed = false;
    try { expectState(handbackRed, 'handback-wait'); } catch { failed = true; }
    assert(failed, 'the hand-back arm passed with every refusal call removed — it measures nothing');
  });

  // A DOM read in a guard used to abort the tick with no native-pause-refused
  // row. Drive that exception through mainVideo()'s real querySelectorAll read
  // and require the typed guard-threw row and the original null return.
  const UNGUARDED_READ = [
    '    // own reason. Logging never decides the outcome.\n    try {\n      const v = mainVideo();',
    '    // own reason. Logging never decides the outcome.\n    const v = mainVideo();\n    try {',
  ];
  function guardThrewProbe(source) {
    const page = makePage(source);
    page.video.style = {};
    page.video.muted = true;
    const realQuery = page.document.querySelectorAll;
    page.document.querySelectorAll = () => { throw new Error('DOM read'); };
    let result = 'NOT-CALLED';
    let threw = null;
    try { result = page.stats().freezeNativeForPod(); } catch (e) { threw = e.message; }
    page.document.querySelectorAll = realQuery;
    return { rows: page.logsOf('native-pause-refused').map((l) => l.d), result, threw };
  }
  const expectGuardThrew = (probe) => {
    assert(probe.threw === null, `the freeze call threw instead of refusing: ${probe.threw}`);
    assert(probe.result === null, `guard-threw changed the freeze return: ${probe.result}`);
    const rows = probe.rows.filter((r) => r.where === 'freezeNativeForPod' && r.why === 'guard-threw');
    assert(rows.length === 1, `guard-threw rows=${JSON.stringify(probe.rows)}`);
  };
  check('FREEZE-GUARD GREEN: a DOM read that throws in a guard writes one guard-threw row', () => {
    expectGuardThrew(guardThrewProbe(SOURCE));
  });
  // RED: put the unguarded DOM read back before the try. The exception must
  // escape with no row, and the GREEN expectation must fail on it.
  const unguardedRead = SOURCE.split(UNGUARDED_READ[0]).join(UNGUARDED_READ[1]);
  check('the unguarded-read mutation applied', () => {
    assert(unguardedRead !== SOURCE, 'the unguarded-read mutation did not apply — the RED arm would be vacuous');
    assert(!unguardedRead.includes(UNGUARDED_READ[0]), 'the guarded anchor survived the mutation');
  });
  const guardRed = guardThrewProbe(unguardedRead);
  check('FREEZE-GUARD RED: restoring the unguarded DOM read loses the row and aborts the tick', () => {
    assert(guardRed.threw === 'DOM read', `the mutant did not throw from the unguarded read: ${guardRed.threw}`);
    let failed = false;
    try { expectGuardThrew(guardRed); } catch { failed = true; }
    assert(failed, 'the GREEN arm passed with the unguarded read — it measures nothing');
    assert(guardRed.rows.length === 0, `the unguarded read still wrote rows: ${JSON.stringify(guardRed.rows)}`);
  });

  const mutated = SOURCE.split(PRE_FIX_MUTATION[0]).join(PRE_FIX_MUTATION[1]);
  check('pre-fix mutation applied', () => {
    assert(mutated !== SOURCE, 'the cold-cover mutation did not apply — the negative arm would be vacuous');
  });
  const red = await arm(mutated, 'red');
  check('RED (pre-fix): no cold-cover event at all', () => {
    assert(red.coverEvents.length === 0, `pre-fix arm still emitted cold-cover: ${JSON.stringify(red.coverEvents)}`);
  });

  let painted = SOURCE;
  for (const [from, to] of PAINT_MUTATION) painted = painted.split(from).join(to);
  check('the paint mutation applied', () => {
    assert(painted !== SOURCE, 'the black-screen mutation did not apply — the guard would be vacuous');
  });
  const black = await arm(painted, 'black');
  check('RED-2 (2026-11-08 defect): a hold that hides the native is caught by the GREEN arm', () => {
    assert(black.coverEvents.length >= 1, 'the mutant did not reach the hold branch');
    assert(black.nativeHiddenAtHold === true, 'the mutant did not hide the native — it is not the reported defect');
    assert(black.coverAtHold === 'flex', `the mutant also lost the panel (${black.coverAtHold}); it must differ ONLY in hiding the native`);
  });

  // A background tab throttles the frame's heartbeat to one sample every
  // 10-30s (measured: `playing-not-healthy` 32s apart in the owner's
  // ko.adlog). The gate used to count three consecutive samples, so a healthy
  // clean player could never qualify there and the bound stopped it — the
  // black panel he photographed with the tab in the background.
  const sparse = await arm(SOURCE, 'sparse', { sparse: true });
  check('SPARSE: a throttled tab reveals on the single healthy sample it gets', () => {
    assert(sparse.revealEvents.length >= 1, `no overlay-reveal after one healthy sample; adlog=${JSON.stringify(sparse.events.map((e) => e.ev))}`);
    assert(sparse.frameOpacityAfterReveal === '1', `frame opacity after the sparse reveal = ${sparse.frameOpacityAfterReveal}`);
    assert(sparse.nativeHiddenAfterReveal === true, 'the native stayed over the revealed clean player');
  });

  // The sparse arm must FAIL with the old count-based gate, or it measures
  // nothing: put the three-tick requirement back and re-run it. The anchor is
  // the whole `need = …;` line, not its old text: the gate gained a term
  // (`|| progressed`, 0.8.117) and a literal-string anchor then silently stopped
  // applying, which is a vacuous arm rather than a red one.
  const needLine = 'const need = [^;\n]*;';
  const counted = new RegExp(needLine).test(SOURCE)
    ? SOURCE.replace(new RegExp(needLine), 'const need = 3; // pre-fix: count ticks')
    : SOURCE;
  check('the count-based mutation applied', () => {
    assert(counted !== SOURCE, 'the tick-count mutation did not apply');
  });
  const sparseRed = await arm(counted, 'sparse-red', { sparse: true });
  check('SPARSE-RED (pre-fix): a count-based gate never reveals on a throttled tab', () => {
    assert(sparseRed.revealEvents.length === 0, `the count-based gate still revealed: ${JSON.stringify(sparseRed.revealEvents)}`);
  });

  // THE SAME TWO ARMS ACROSS A FORCED OVERSHOOT (KO-20261127-07). The gate's own
  // run went red once at 8 pinned cores and green 3/3 alone on the same tree, which
  // is an arm racing the box rather than a product verdict. A 2 600 ms gap is past
  // the product's 2 s pos-frozen bound, so a fixture that assumed the gap would
  // fail here; measuring it must leave both verdicts unchanged.
  const sparseLong = await arm(SOURCE, 'sparse-long', { sparse: true, sparseGapMs: 2600 });
  check('a 2.6 s throttled gap still reveals (the playhead advanced by the measured gap)', () => {
    assert(
      sparseLong.revealEvents.length >= 1,
      `no overlay-reveal across a long throttled gap; refusals=${JSON.stringify(
        sparseLong.events.filter((e) => /refus|not-healthy|stall/.test(e.ev)).map((e) => [e.ev, e.d]),
      )}`,
    );
  });
  const sparseRedLong = await arm(counted, 'sparse-red-long', { sparse: true, sparseGapMs: 2600 });
  check('SPARSE-RED (pre-fix) across a long gap: a count-based gate still never reveals', () => {
    assert(
      sparseRedLong.revealEvents.length === 0,
      `the count-based gate revealed across a long gap: ${JSON.stringify(sparseRedLong.revealEvents)}`,
    );
  });

  server.close();
  const failed = checks.filter((c) => c.status === 'FAIL');
  console.log('');
// ANTI-VACUITY: a suite that silently loses an arm reads as a quieter green.
function antiVacuity(actual, expected) {
  if (actual !== expected) {
    console.error(`\nANTI-VACUITY FAIL suite=cold-cover-fixture checks=${actual} expected=${expected}: an arm stopped running`);
    process.exit(1);
  }
  console.log(`ANTI-VACUITY suite=cold-cover-fixture checks=${actual} expected=${expected}`);
}
antiVacuity(checks.length, 33);
  console.log(`ARMS ${checks.length}/${checks.length} present`);
  console.log(`RESULT ${failed.length ? 'FAIL' : 'PASS'} cold-cover-fixture checks=${checks.length} failed=${failed.length}`);
  process.exit(failed.length ? 1 : 0);
}

if (require.main === module) {
  main().catch((error) => {
    console.error('\nRESULT FAIL', error && error.stack ? error.stack : error);
    process.exit(1);
  });
}
