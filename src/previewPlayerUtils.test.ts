import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  applyPolicyHeights,
  previewAttachStartPosition,
  hlsLevelExistsForHeight,
  longVodWindowOwnsTimeline,
  resolveHlsPreviewLevels,
  resolvePreviewPlayback,
  resolveProgressivePreviewLevels,
  postWarmBatch,
  previewSeekNeedsServerWindow,
  shouldWaitForPreviewMux,
  snapHeightToTier,
  startEarlyPreviewSession,
  prefetchWarmSessionBody,
  startPreviewPlayback,
  takeEarlyPreviewSession,
  waitForPreviewMuxReady,
  waitForPreviewMuxVerdict,
  waitForPreviewSessionReady,
  youtubePreviewAllowHeights,
  attachPreviewBufferingListeners,
  DEFAULT_BUFFERING_PAINT_MS,
  LIVE_BUFFERING_PAINT_MS,
  __resetBufferingShieldForTests,
  bufferingPaintMsFor,
  warmBatchGapMs,
  WARM_BATCH_GAP_MAX_MS,
} from './previewPlayerUtils';

describe('youtubePreviewAllowHeights (quality policy)', () => {
  it('VOD previews with cookies expose the two tiers: 480 head, 1080 engaged', () => {
    expect(youtubePreviewAllowHeights({ isLive: false, anonymous: false })).toEqual([480, 1080]);
  });

  it('VOD anonymous stays 360p (the ladder collapses without cookies)', () => {
    expect(youtubePreviewAllowHeights({ isLive: false, anonymous: true })).toEqual([360]);
  });

  it('live + anonymous session stays 360p only', () => {
    expect(youtubePreviewAllowHeights({ isLive: true, anonymous: true })).toEqual([360]);
  });

  it('live + user cookies allows up to 1080p', () => {
    expect(youtubePreviewAllowHeights({ isLive: true, anonymous: false })).toEqual([360, 720, 1080]);
  });
});

/**
 * The dual-tier master is what makes the fullscreen jump instant. These
 * pin the decision that keeps it a local level change instead of a
 * POST /quality + loadSource (which re-muxed the window and stalled).
 */
describe('hlsLevelExistsForHeight (switch in place vs ask the API)', () => {
  it('the engaged tier exists in the master, so no API switch is needed', () => {
    expect(hlsLevelExistsForHeight([480, 1080], 1080)).toBe(true);
  });

  it('the head tier is likewise a local change', () => {
    expect(hlsLevelExistsForHeight([480, 1080], 480)).toBe(true);
  });

  it('a height the master does not carry still needs the API', () => {
    expect(hlsLevelExistsForHeight([480, 1080], 720)).toBe(false);
  });

  it('ignores junk heights instead of matching them', () => {
    expect(hlsLevelExistsForHeight([0, -1, 1080], 0)).toBe(false);
    expect(hlsLevelExistsForHeight([], 1080)).toBe(false);
  });
});

describe('snapHeightToTier (engaged tier selection)', () => {
  it('fullscreen picks the highest tier under the 1080 ceiling', () => {
    expect(snapHeightToTier([480, 1080], 1080)).toBe(1080);
  });

  it('without a 1080 rung it takes the best available, never overshoots', () => {
    expect(snapHeightToTier([480, 720], 1080)).toBe(720);
  });

  it('a single-tier ladder keeps that tier', () => {
    expect(snapHeightToTier([360], 1080)).toBe(360);
  });
});

describe('applyPolicyHeights', () => {
  it('keeps only the allowed heights', () => {
    expect(applyPolicyHeights([360, 720, 1080], [360])).toEqual([360]);
  });

  it('falls back to the lowest tier when nothing matches', () => {
    expect(applyPolicyHeights([480, 720], [360])).toEqual([480]);
  });

  it('passes through without allowHeights', () => {
    expect(applyPolicyHeights([360, 720], undefined)).toEqual([360, 720]);
  });
});

describe('resolveProgressivePreviewLevels policy cap', () => {
  it('youtube VOD: 360p-only even when API lists higher tiers', () => {
    const { mapped } = resolveProgressivePreviewLevels({
      variantHeights: [360, 720, 1080],
      qualityLabels: ['360p', '720p', '1080p'],
      initialHeight: 360,
      allowHeights: [360],
    });
    expect(mapped.map((m) => m.height)).toEqual([360]);
  });

  it('youtube live + cookies: full 360/720/1080 ladder offered', () => {
    const { mapped } = resolveProgressivePreviewLevels({
      variantHeights: [360, 720, 1080],
      initialHeight: 360,
      allowHeights: [360, 720, 1080],
    });
    expect(mapped.map((m) => m.height)).toEqual([360, 720, 1080]);
  });

  it('non-youtube previews keep every variant (no allowHeights)', () => {
    const { mapped } = resolveProgressivePreviewLevels({
      variantHeights: [360, 720, 1080],
      initialHeight: 720,
    });
    expect(mapped.map((m) => m.height)).toEqual([360, 720, 1080]);
  });

  it('policy cap with no API data still offers 360', () => {
    const { mapped } = resolveProgressivePreviewLevels({
      initialHeight: 360,
      allowHeights: [360],
    });
    expect(mapped.map((m) => m.height)).toEqual([360]);
  });
});

describe('resolveHlsPreviewLevels policy cap', () => {
  const levels = [
    { height: 360, bitrate: 500_000 },
    { height: 720, bitrate: 2_000_000 },
    { height: 1080, bitrate: 5_000_000 },
  ];

  it('caps the menu to 360p while keeping ORIGINAL hls.levels indices', () => {
    const { mapped, defaultIndex } = resolveHlsPreviewLevels(levels, {
      initialHeight: 360,
      allowHeights: [360],
    });
    expect(mapped.map((m) => m.height)).toEqual([360]);
    expect(mapped.map((m) => m.index)).toEqual([0]);
    expect(defaultIndex).toBe(0);
  });

  it('allows the full ladder for youtube live + cookies', () => {
    const { mapped } = resolveHlsPreviewLevels(levels, {
      initialHeight: 360,
      allowHeights: [360, 720, 1080],
    });
    expect(mapped.map((m) => m.height)).toEqual([360, 720, 1080]);
  });

  it('keeps higher tiers when no policy cap is passed', () => {
    const { mapped } = resolveHlsPreviewLevels(levels, { initialHeight: 720 });
    expect(mapped.map((m) => m.height)).toEqual([360, 720, 1080]);
  });

  it('index stays valid when 720 is filtered out (360→1080 jump)', () => {
    const { mapped } = resolveHlsPreviewLevels(
      [{ height: 360, bitrate: 1 }, { height: 1080, bitrate: 9 }],
      { initialHeight: 360, allowHeights: [360, 1080] },
    );
    expect(mapped.map((m) => ({ h: m.height, i: m.index }))).toEqual([
      { h: 360, i: 0 },
      { h: 1080, i: 1 },
    ]);
  });

  it('policy filter with nothing matching offers only the lowest tier', () => {
    const { mapped } = resolveHlsPreviewLevels(
      [{ height: 480, bitrate: 1 }, { height: 720, bitrate: 9 }],
      { initialHeight: 360, allowHeights: [360] },
    );
    expect(mapped.map((m) => m.height)).toEqual([480]);
    expect(mapped[0].index).toBe(0);
  });

  it('fallback heights are capped too', () => {
    const { mapped } = resolveHlsPreviewLevels(
      [{ height: 0, bitrate: 1 }],
      { initialHeight: 360, fallbackHeights: [360, 720, 1080], allowHeights: [360] },
    );
    expect(mapped.map((m) => m.height)).toEqual([360]);
  });
});

describe('shouldWaitForPreviewMux (attach vs mux-wait gate)', () => {
  it('cold window-HLS (short ≥60s: trim_timeline=false, empty playlist) MUST wait', () => {
    expect(shouldWaitForPreviewMux(
      { playlist_ready: false, segment_buffer_ready: false, trim_timeline: false, mux_ready: false },
      'hls',
    )).toBe(true);
  });

  it('trim-window window-HLS waits for seg0', () => {
    expect(shouldWaitForPreviewMux(
      { playlist_ready: false, segment_buffer_ready: false, trim_timeline: true, mux_ready: false },
      'hls',
    )).toBe(true);
  });

  it('muxed CDN HLS with a live playlist attaches immediately', () => {
    expect(shouldWaitForPreviewMux(
      { playlist_ready: true, segment_buffer_ready: false, trim_timeline: false, mux_ready: false },
      'hls',
    )).toBe(false);
  });

  it('a session whose playlist/seg0 already landed never waits', () => {
    expect(shouldWaitForPreviewMux(
      { playlist_ready: true, segment_buffer_ready: true, trim_timeline: true, mux_ready: false },
      'hls',
    )).toBe(false);
    expect(shouldWaitForPreviewMux(
      { playlist_ready: false, segment_buffer_ready: false, trim_timeline: false, mux_ready: true },
      'hls',
    )).toBe(false);
  });
});

describe('waitForPreviewMuxReady (window-HLS readiness poll)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('returns true as soon as the backend reports playlist_ready', async () => {
    const apiGet = vi.fn()
      .mockResolvedValueOnce({ playlist_ready: false, segment_buffer_ready: false, mux_ready: false })
      .mockResolvedValueOnce({ playlist_ready: true, segment_buffer_ready: true, mux_ready: false });
    const done = waitForPreviewMuxReady('s1', apiGet, undefined, 15_000);
    await vi.advanceTimersByTimeAsync(150);
    await expect(done).resolves.toBe(true);
    expect(apiGet).toHaveBeenCalledWith('/api/preview/session/s1/status');
  });

  it('returns false when the session never becomes playable before the deadline', async () => {
    const apiGet = vi.fn().mockResolvedValue({ playlist_ready: false, segment_buffer_ready: false, mux_ready: false });
    const done = waitForPreviewMuxReady('s1', apiGet, undefined, 15_000);
    await vi.advanceTimersByTimeAsync(15_000);
    await expect(done).resolves.toBe(false);
  });

  it('aborts early when the open was superseded (signal gen mismatch)', async () => {
    const apiGet = vi.fn().mockResolvedValue({ playlist_ready: false, segment_buffer_ready: false, mux_ready: false });
    const signal = { gen: 1, current: 1 };
    const done = waitForPreviewMuxReady('s1', apiGet, signal, 15_000);
    signal.current = 2; // newer open superseded this wait
    await vi.advanceTimersByTimeAsync(150);
    await expect(done).resolves.toBe(false);
    expect(apiGet).toHaveBeenCalledTimes(1);
  });

  it('stops on the server reason: a dead live upstream is an answer, not a timeout', async () => {
    // Measured 2026-11-01 in the gate: the live#1 arm sat at "NO MEDIA within
    // 30 s" on a channel whose stream had ended, while /status had been saying
    // so from the first second. The poll must hand back the reason.
    const apiGet = vi.fn().mockResolvedValue({
      playlist_ready: false, segment_buffer_ready: false, mux_ready: false,
      live_upstream_error: 'upstream master 403 (stream ended)',
    });
    const done = waitForPreviewMuxVerdict('s1', apiGet, undefined, 30_000);
    await vi.advanceTimersByTimeAsync(0);
    const verdict = await done;
    expect(verdict.ready).toBe(false);
    expect(verdict.upstreamError).toContain('403');
    expect(apiGet).toHaveBeenCalledTimes(1); // one read, not the whole 30 s budget
  });

  it('reports the kind the session has NOW, not the one it was created with', async () => {
    // A YouTube session is registered as window-HLS before the extract lands
    // and flips to progressive afterwards. The create body says 'hls', so a
    // caller that trusts it binds hls.js to a window master that 409s forever
    // while the same session is already serving a playable MP4. The poll the
    // caller makes anyway carries the flip.
    const apiGet = vi.fn().mockResolvedValueOnce({
      mux_ready: true,
      playlist_ready: false,
      segment_buffer_ready: false,
      kind: 'progressive',
    });
    const verdict = await waitForPreviewMuxVerdict('s1', apiGet, undefined, 15000);
    expect(verdict.ready).toBe(true);
    expect(verdict.kind).toBe('progressive');
    expect(apiGet).toHaveBeenCalledTimes(1);
  });

  it('survives transient status errors and keeps polling', async () => {
    const apiGet = vi.fn()
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce({ playlist_ready: true, segment_buffer_ready: false, mux_ready: false });
    const done = waitForPreviewMuxReady('s1', apiGet, undefined, 15_000);
    await vi.advanceTimersByTimeAsync(150);
    await expect(done).resolves.toBe(true);
  });
});

/**
 * The instant-create poll must hand the caller the RESOLVED BODY.
 *
 * It used to return only `{ok}` and the caller paid a second GET for the
 * snapshot — one extra round trip between "the resolve landed" and "the player
 * attaches". `PreviewSessionResponse` already carries `resolving`, so the poll
 * can read the snapshot itself and the body that ends the wait IS the body the
 * player attaches with.
 */
describe('waitForPreviewSessionReady (instant-create resolve poll)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const resolvedBody = {
    session_id: 's1',
    master_url: '/api/preview/hls/s1/master.m3u8',
    playback_url: '/api/preview/hls/s1/master.m3u8',
    kind: 'hls',
    variant_heights: [360, 720],
    trim_timeline: true,
    resolving: false,
  };

  it('returns the resolved body and reads the SNAPSHOT endpoint, never /status', async () => {
    const apiGet = vi.fn()
      .mockResolvedValueOnce({ ...resolvedBody, variant_heights: [], resolving: true })
      .mockResolvedValueOnce(resolvedBody);
    const done = waitForPreviewSessionReady('s1', apiGet);
    await vi.advanceTimersByTimeAsync(40);
    await expect(done).resolves.toEqual({ ok: true, session: resolvedBody });
    expect(apiGet).toHaveBeenCalledTimes(2);
    for (const [path] of apiGet.mock.calls) {
      expect(path).toBe('/api/preview/session/s1');
    }
  });

  it('fails fast on a terminal resolve_error instead of burning the poll budget', async () => {
    const apiGet = vi.fn().mockResolvedValue({ ...resolvedBody, resolving: true, resolve_error: 'video unavailable' });
    await expect(waitForPreviewSessionReady('s1', apiGet)).resolves.toEqual({
      ok: false,
      error: 'video unavailable',
      outcome: 'answered',
    });
    expect(apiGet).toHaveBeenCalledTimes(1);
  });

  it('returns the session only when the wait ends with a non-resolving body', async () => {
    const apiGet = vi.fn().mockResolvedValue({ ...resolvedBody, resolving: true });
    const done = waitForPreviewSessionReady('s1', apiGet, 100);
    await vi.advanceTimersByTimeAsync(200);
    await expect(done).resolves.toEqual({
      ok: false,
      error: 'preview resolve did not finish',
      outcome: 'silent',
    });
  });
});

describe('previewSeekNeedsServerWindow (progressive far seek)', () => {
  const ranges = (spans: Array<[number, number]>) => ({
    length: spans.length,
    start: (i: number) => spans[i][0],
    end: (i: number) => spans[i][1],
  });

  it('a full-file progressive seeks its own byte range (no server window)', () => {
    // Measured shape of a real YouTube progressive VOD: one resource, the whole
    // timeline seekable, `PQAsERaqRs4` 4399 s.
    expect(previewSeekNeedsServerWindow(ranges([[0, 4398.8]]), 120)).toBe(false);
    expect(previewSeekNeedsServerWindow(ranges([[0, 4398.8]]), 240)).toBe(false);
  });

  it('a windowed encode needs the server once the target is past its span', () => {
    expect(previewSeekNeedsServerWindow(ranges([[0, 60]]), 600)).toBe(true);
  });

  it('an element with nothing loaded yet asks the server (old behaviour)', () => {
    expect(previewSeekNeedsServerWindow(ranges([]), 90)).toBe(true);
  });

  it('tolerates half a second past the span end', () => {
    expect(previewSeekNeedsServerWindow(ranges([[0, 60]]), 60.2)).toBe(false);
    expect(previewSeekNeedsServerWindow(ranges([[0, 60]]), 60.6)).toBe(true);
  });

  it('accepts a target inside any of several seekable spans', () => {
    expect(previewSeekNeedsServerWindow(ranges([[0, 10], [100, 200]]), 150)).toBe(false);
    expect(previewSeekNeedsServerWindow(ranges([[0, 10], [100, 200]]), 60)).toBe(true);
  });
});

describe('postWarmBatch (the channel-open wave flag)', () => {
  // `wave` is the ONLY thing telling the server "a person is looking at these
  // rows". The backend prices Kick by it (`routers/preview.py
  // _kick_wave_admit`) and now refuses an unknown key, so a client that stops
  // sending it is a silent loss of priority - this pins the wire shape.
  it('puts wave: true on a channel-open batch and false otherwise', async () => {
    const bodies: Array<Record<string, unknown>> = [];
    const realFetch = global.fetch;
    global.fetch = (async (_url: string, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body ?? '{}')));
      return { ok: true, json: async () => ({ sent: 1, skipped: [] }) } as unknown as Response;
    }) as typeof fetch;
    try {
      await postWarmBatch(['https://kick.com/titiltei/videos/aaaaaaaa-1111-2222-3333-444444444444'], { wave: true });
      await postWarmBatch(['https://kick.com/titiltei/videos/bbbbbbbb-1111-2222-3333-444444444444']);
    } finally {
      global.fetch = realFetch;
    }
    expect(bodies[0].wave).toBe(true);
    expect(bodies[1].wave).toBe(false);
    expect(bodies[0].urls).toEqual([
      'https://kick.com/titiltei/videos/aaaaaaaa-1111-2222-3333-444444444444',
    ]);
  });
});

describe('resolvePreviewPlayback (the session body decides the kind)', () => {
  // Measured 2026-11-09 on the URL card: a Kick clip's session answers
  // `kind: "hls"`, but the clip-URL heuristic forced the native <video> branch.
  // Chromium has no native HLS, so the element held the m3u8 as `src` and
  // stayed at readyState 0 forever with `video.error === null` while the master
  // and the first fragment both answered 200. The clip shape is not a promise
  // of a progressive MP4 — only the body's kind is.
  const KICK_CLIP = 'https://kick.com/gaules/clips/clip_01M7032FBATS8TN2JWW9Z30P7C';
  const TWITCH_CLIP = 'https://clips.twitch.tv/SomeClipSlug';

  it('a Kick clip whose body says kind=hls stays HLS', () => {
    const playback = resolvePreviewPlayback(KICK_CLIP, {
      master_url: '/api/preview/hls/s1/master.m3u8',
      playback_url: '/api/preview/hls/s1/master.m3u8',
      kind: 'hls',
    });
    expect(playback.kind).toBe('hls');
    expect(playback.url).toBe('/api/preview/hls/s1/master.m3u8');
  });

  it('a Twitch clip keeps playing as progressive MP4', () => {
    const playback = resolvePreviewPlayback(TWITCH_CLIP, {
      master_url: '/api/preview/hls/s2/master.m3u8',
      playback_url: '/api/preview/hls/s2/master.m3u8',
      kind: 'progressive',
    });
    expect(playback.kind).toBe('progressive');
  });

  it('a body with no kind falls back to the clip shape', () => {
    expect(resolvePreviewPlayback(TWITCH_CLIP, {
      master_url: '/api/preview/hls/s3/master.m3u8',
    }).kind).toBe('progressive');
    expect(resolvePreviewPlayback('https://www.twitch.tv/videos/123', {
      master_url: '/api/preview/hls/s4/master.m3u8',
    }).kind).toBe('hls');
  });
});

/**
 * THE CLICK'S FIRST REQUEST LEAVES AT POINTERDOWN.
 *
 * Measured 2026-11-09 (`verify-warm-instant.mjs --phase`): the warm click's
 * session request started 94-483 ms AFTER the click because it waited for the
 * popup to mount (state update → render → effect → layout measure), while the
 * best arms finished the whole click in 322-330 ms. These pin the two halves of
 * the fix: the early request exists before the popup, and the popup CLAIMS it
 * (one session per click, no duplicate POST).
 */
describe('startEarlyPreviewSession / takeEarlyPreviewSession', () => {
  const SESSION_BODY = {
    session_id: 'early1',
    master_url: '/api/preview/hls/early1/master.m3u8',
    playback_url: '/api/preview/hls/early1/master.m3u8',
    kind: 'progressive',
  };

  let realFetch: typeof global.fetch;
  beforeEach(() => { realFetch = global.fetch; });
  afterEach(() => { global.fetch = realFetch; });

  it('a hover-prefetched body makes the click cost ZERO requests', async () => {
    // MEASURED 2026-11-10 (`--phase`): the probe GET was 219-256 ms on 3 of 6
    // warm arms even though the row answered `ready` — the request was the cost.
    // The hover now fetches the body, so the click must issue nothing at all.
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/session')) {
        calls.push('/api/preview/session');
        return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      calls.push(url.split('?')[0]);
      return new Response(JSON.stringify({ ready: true, session: SESSION_BODY }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const url = 'https://www.twitch.tv/videos/earlyhover1';
    const prefetched = await prefetchWarmSessionBody(url, 480);
    expect(prefetched?.session_id).toBe('early1');
    const afterHover = calls.length;
    expect(afterHover).toBe(1); // the hover's own GET

    startEarlyPreviewSession({ url, durationSec: 120, preferHeight: 480 });
    const claimed = takeEarlyPreviewSession(url);
    expect(claimed).not.toBeNull();
    expect((await claimed!)?.session_id).toBe('early1');
    expect(calls.length).toBe(afterHover); // the click asked for NOTHING
  });

  it('a warm row answers from the disk route: no POST, and the popup claims that body', async () => {
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(`${url.split('?')[0]}`);
      if (url.includes('/api/preview/warm/status')) {
        return new Response(JSON.stringify({ ready: true, session: SESSION_BODY }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof global.fetch;

    const url = 'https://www.youtube.com/watch?v=earlywarm1';
    startEarlyPreviewSession({ url, durationSec: 120, preferHeight: 480, sessionAvailable: true });
    // A second gesture for the same row (pointerdown + focus) must not open a
    // second session.
    startEarlyPreviewSession({ url, durationSec: 120, preferHeight: 480, sessionAvailable: true });

    const claimed = takeEarlyPreviewSession(url);
    expect(claimed).not.toBeNull();
    const body = await claimed!;
    expect(body.session_id).toBe('early1');
    expect(calls.filter((c) => c === '/api/preview/session')).toHaveLength(0);
    expect(calls.filter((c) => c === '/api/preview/warm/status')).toHaveLength(1);
    // One owner: the popup that opened took it.
    expect(takeEarlyPreviewSession(url)).toBeNull();
  });

  it('a row the backend says cannot serve from disk pays ONE request', async () => {
    // Measured 2026-11-09 (main seat, warm-gate-after-clicklane.log): asking the
    // disk lane blindly put the status GET (50-130 ms) in front of the POST on
    // every row whose snapshot cannot serve a session, and warm sessions went
    // 48-80 ms -> 84-320 ms. `sessionAvailable: false` must skip the probe.
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(`${url.split('?')[0]}`);
      return new Response(JSON.stringify({ ...SESSION_BODY, session_id: 'one1' }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const url = 'https://www.youtube.com/watch?v=onedisk0';
    startEarlyPreviewSession({ url, durationSec: 30, preferHeight: 480, sessionAvailable: false });
    const body = await takeEarlyPreviewSession(url)!;
    expect(body.session_id).toBe('one1');
    expect(calls).toEqual(['/api/preview/session']);
  });

  it('an unknown lane on a YouTube row still takes the disk GET (it is the cheap request)', async () => {
    // The backend may predate `session_available` (a running server not yet
    // restarted), so the flag is often unknown on the first click. The GET
    // answers a whole session from disk in 8-15 ms; the POST costs 48-80 ms
    // even warm. Unknown on YouTube must therefore probe, not POST.
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url.split('?')[0]);
      if (url.includes('/api/preview/warm/status')) {
        return new Response(JSON.stringify({ ready: true, session: SESSION_BODY }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify(SESSION_BODY), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const url = 'https://www.youtube.com/watch?v=unknown0000';
    startEarlyPreviewSession({ url, durationSec: 30, preferHeight: 480 });
    const body = await takeEarlyPreviewSession(url)!;
    expect(body.session_id).toBe('early1');
    expect(calls).toEqual(['/api/preview/warm/status']);
  });

  it('an unknown lane on a Twitch/Kick row probes too — the head can serve it', async () => {
    // The predicate is no longer platform-gated: a warm head answers the disk
    // GET with a whole session, and the POST was measured at 240-3 996 ms of
    // BROWSER QUEUE on a busy page for a row the disk already had.
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url.split('?')[0]);
      if (url.includes('/api/preview/warm/status')) {
        return new Response(JSON.stringify({ ready: true, session: { ...SESSION_BODY, session_id: 'kickwarm' } }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify(SESSION_BODY), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const url = 'https://kick.com/somechannel?video=abc';
    startEarlyPreviewSession({ url, durationSec: 30, preferHeight: 480 });
    const body = await takeEarlyPreviewSession(url)!;
    expect(body.session_id).toBe('kickwarm');
    expect(calls).toEqual(['/api/preview/warm/status']);
  });

  it('an unknown lane whose probe misses falls back to the one POST', async () => {
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url.split('?')[0]);
      if (url.includes('/api/preview/warm/status')) {
        return new Response(JSON.stringify({ ready: false, session_available: false }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ ...SESSION_BODY, session_id: 'miss1' }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const url = 'https://www.twitch.tv/videos/111111111';
    startEarlyPreviewSession({ url, durationSec: 30, preferHeight: 480 });
    const body = await takeEarlyPreviewSession(url)!;
    expect(body.session_id).toBe('miss1');
    expect(calls).toEqual(['/api/preview/warm/status', '/api/preview/session']);
  });

  it('a cold row (the backend says no disk lane) keeps the unchanged POST body', async () => {
    const posts: unknown[] = [];
    const calls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push(url.split('?')[0]);
      if (url === '/api/preview/session' && init?.method === 'POST') {
        posts.push(JSON.parse(String(init.body)));
        return new Response(JSON.stringify({ ...SESSION_BODY, session_id: 'cold1' }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof global.fetch;

    const url = 'https://www.twitch.tv/videos/987654321';
    startEarlyPreviewSession({ url, durationSec: 60, preferHeight: 720, sessionAvailable: false });
    const body = await takeEarlyPreviewSession(url)!;
    expect(body.session_id).toBe('cold1');
    expect(posts).toHaveLength(1);
    expect(posts[0]).toEqual({
      url, crop_start: 0, crop_end: 60, prefer_height: 720,
    });
    // `sessionAvailable: false` is the hover warm's answer that THIS row has no
    // servable warm — the click must not spend a probe on it.
    expect(calls).toEqual(['/api/preview/session']);
  });
});

/**
 * The frame first, the sound second (measured 2026-11-09, warm Twitch row
 * 2918670556): `playPreviewWithAudio` unmuted BEFORE `play()`, so the promise
 * that resolves on the first presented frame waited on the audio pipeline —
 * bytes off disk in 39-120 ms, `canplay` 378 ms, frame 785 ms, against a 400 ms
 * budget for the whole click. These pin the ORDER, which is the whole point.
 */
describe('startPreviewPlayback (muted first, audio on the next tick)', () => {
  const fakeVideo = (muted: boolean) => {
    const order: string[] = [];
    const video = {
      muted,
      play: vi.fn(async () => { order.push(video.muted ? 'play:muted' : 'play:with-audio'); }),
    } as unknown as HTMLVideoElement;
    return { video, order };
  };

  it('the FIRST play is muted, so the frame never waits on the audio path', async () => {
    const { video, order } = fakeVideo(false);
    const setMuted = vi.fn();
    await startPreviewPlayback(video, setMuted);
    // A second play is legitimate: it is playPreviewWithAudio bringing the
    // sound up AFTER the frame is on screen. What must never happen is the
    // first play carrying audio (that is the 407 ms measured on row 2918670556).
    expect(order[0]).toBe('play:muted');
    expect(order.slice(1).every((step) => step === 'play:with-audio')).toBe(true);
  });

  it('an already-muted element is played as-is and never unmuted by this call', async () => {
    const { video, order } = fakeVideo(true);
    const setMuted = vi.fn();
    await startPreviewPlayback(video, setMuted);
    expect(order).toEqual(['play:muted']);
    expect(setMuted).toHaveBeenCalledWith(true);
  });
});

describe('longVodWindowOwnsTimeline (rail spans the VOD, not the served window)', () => {
  it('an 8 h VOD served as a 60 s window rails the whole VOD', () => {
    // The measured pair: POST /api/preview/session duration_sec and the level's
    // totalduration on `twitch.tv/videos/2918670556`.
    expect(longVodWindowOwnsTimeline(28940.483, 60)).toBe(true);
    expect(longVodWindowOwnsTimeline(28940.483, 62)).toBe(true);
  });

  it('a short video keeps its own duration', () => {
    expect(longVodWindowOwnsTimeline(62, 60)).toBe(false);
    expect(longVodWindowOwnsTimeline(180, 60)).toBe(false); // 180 < 240
  });

  it('an unknown window or span never claims the VOD timeline', () => {
    expect(longVodWindowOwnsTimeline(28940, 0)).toBe(false);
    expect(longVodWindowOwnsTimeline(0, 60)).toBe(false);
  });
});

describe('slideLongVodWindowHls (a failed slide restores, never dies at 0)', () => {
  /** Minimal stand-in: the function only needs levels, on/off/stopLoad/loadSource/startLoad. */
  const makeFakeHls = () => {
    const handlers = new Map<string, Array<(e: string, d: unknown) => void>>();
    const calls: string[] = [];
    const hls = {
      calls,
      levels: [{ url: ['/api/preview/hls/aaaa/master.m3u8?level=0'] }] as Array<{ url: string[] }>,
      on(event: string, cb: (e: string, d: unknown) => void) {
        const list = handlers.get(event) ?? [];
        list.push(cb);
        handlers.set(event, list);
      },
      off(event: string, cb: (e: string, d: unknown) => void) {
        handlers.set(event, (handlers.get(event) ?? []).filter((h) => h !== cb));
      },
      emit(event: string, data: unknown) {
        for (const cb of handlers.get(event) ?? []) cb(event, data);
      },
      stopLoad() { calls.push('stopLoad'); },
      loadSource(url: string) { calls.push(`loadSource:${url}`); },
      startLoad(pos?: number) { calls.push(`startLoad:${pos ?? ''}`); },
    };
    return hls;
  };

  it('reloads the previous playlist at the previous second when the window has no anchor', async () => {
    const { slideLongVodWindowHls } = await import('./previewPlayerUtils');
    const hls = makeFakeHls();
    const video = { currentTime: 640, pause: () => {}, buffered: { length: 0 } } as unknown as HTMLVideoElement;
    const pending = slideLongVodWindowHls(
      hls as unknown as import('hls.js').default,
      '',
      video,
      14_470,
      28_940,
    );
    // The new window arrives WITHOUT `#EXT-X-VODRIP-WINDOW-START`: it cannot be
    // placed on the VOD timeline, so the slide must refuse - and put the old
    // source back where the user was (owner report: "volta insta pro segundo 0").
    await Promise.resolve();
    hls.emit('hlsLevelLoaded', { level: 0, details: { totalduration: 60, fragments: [] } });
    await expect(pending).rejects.toThrow(/VODRIP-WINDOW-START/);
    const loads = hls.calls.filter((c) => c.startsWith('loadSource:'));
    expect(loads.length).toBe(2);
    expect(loads[1]).toContain('level=0');
    expect(hls.calls).toContain('startLoad:640');
  });
});

describe('previewAttachStartPosition (the element clock, not the VOD clock)', () => {
  it('passes the absolute second only when the element plays VOD seconds', () => {
    expect(previewAttachStartPosition(5000, false, 0)).toBe(5000);
    expect(previewAttachStartPosition(42.5, false, 4990)).toBe(42.5);
  });

  it('translates to chunk-local seconds on the mux window', () => {
    // A 60 s chunk that starts at 823.5 s: the VOD's 868 s is the element's 44.5 s.
    expect(previewAttachStartPosition(868, true, 823.5)).toBe(44.5);
    // An absolute second handed over untranslated is clamped to the chunk edge,
    // which is the player landing somewhere else than where it was asked to go.
    expect(previewAttachStartPosition(5000, true, 823.5)).toBe(4176.5);
    expect(previewAttachStartPosition(0, true, 823.5)).toBe(0);
  });

  it('keeps hls.js live semantics and refuses garbage', () => {
    expect(previewAttachStartPosition(120, false, 0, true)).toBe(-1);
    expect(previewAttachStartPosition(Number.NaN, false, 0)).toBe(0);
    expect(previewAttachStartPosition(-30, false, 0)).toBe(0);
  });
});

describe('attachPreviewBufferingListeners paint threshold', () => {
  /**
   * The owner's complaint ("fix buffering for ANY livestream — it should never
   * appear") had one measurable cause: every surface attached this listener
   * with the 180 ms default, INCLUDING live.
   *
   * A live stream emits `waiting` from its own live-edge cadence — a playlist
   * refresh, a level switch, an hls.js live-sync nudge — and recovers inside
   * one segment without the picture ever stopping. Painting "Buffering…" at
   * 180 ms is therefore a false report on a healthy stream.
   *
   * Measured 2026-11-12 in the owner's Chrome: several `waiting` events per
   * minute on a live arm whose frames never froze. The three surfaces
   * (App.tsx, ChannelExplorePopup.tsx, LivePlayerPopup.tsx) now pass the live
   * threshold; this pins both halves so a future edit cannot collapse them
   * back into one number.
   */
  const makeVideo = () => {
    const listeners = new Map<string, Array<() => void>>();
    const video = {
      readyState: 4,
      networkState: 2,
      currentTime: 10,
      paused: false,
      buffered: { length: 0, start: () => 0, end: () => 0 },
      error: null,
      addEventListener: (ev: string, fn: () => void) => {
        listeners.set(ev, [...(listeners.get(ev) ?? []), fn]);
      },
      removeEventListener: () => {},
    } as unknown as HTMLVideoElement;
    const fire = (ev: string) => (listeners.get(ev) ?? []).forEach((fn) => fn());
    return { video, fire };
  };

  it('a VOD gap paints after 180 ms, and a live START uses the same budget', () => {
    // The shield is module state keyed to wall clock; an earlier case that
    // seeked armed one and would make this `waiting` paint nothing.
    __resetBufferingShieldForTests();
    vi.useFakeTimers();
    try {
      // VOD: 180 ms of silence IS a stall worth reporting.
      const vod = makeVideo();
      const vodStates: boolean[] = [];
      attachPreviewBufferingListeners(vod.video, (b) => vodStates.push(b));
      vod.fire('waiting');
      vi.advanceTimersByTime(179);
      expect(vodStates).toEqual([]);
      vi.advanceTimersByTime(2);
      expect(vodStates).toEqual([true]);

      // LIVE, BEFORE ITS FIRST `playing`: this is the start, not edge churn —
      // MEASURED 2026-11-26, the live open painted `painted_after=1200ms` on a
      // start already at `open_ms=7093`. It must paint on the VOD budget.
      const live = makeVideo();
      const liveStates: boolean[] = [];
      attachPreviewBufferingListeners(live.video, (b) => liveStates.push(b), LIVE_BUFFERING_PAINT_MS);
      live.fire('waiting');
      vi.advanceTimersByTime(179);
      expect(liveStates).toEqual([]);
      vi.advanceTimersByTime(2);
      expect(liveStates).toEqual([true]);
      live.fire('playing');
      expect(liveStates).toEqual([true, false]);

      // ... AND AFTER IT IS PLAYING the same 180 ms is the edge's own churn:
      // silent until the live budget elapses.
      const churnStates: boolean[] = [];
      const churn = makeVideo();
      attachPreviewBufferingListeners(churn.video, (b) => churnStates.push(b), LIVE_BUFFERING_PAINT_MS);
      churn.fire('playing');
      // `playing` legitimately emits one `false` (clear any pending spinner).
      churnStates.length = 0;
      churn.fire('waiting');
      vi.advanceTimersByTime(DEFAULT_BUFFERING_PAINT_MS + 1);
      expect(churnStates).toEqual([]);
      // A real freeze still paints, one segment later.
      vi.advanceTimersByTime(LIVE_BUFFERING_PAINT_MS);
      expect(churnStates).toEqual([true]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('the live threshold is larger than the VOD one and under the 8 s watchdog', () => {
    expect(LIVE_BUFFERING_PAINT_MS).toBeGreaterThan(DEFAULT_BUFFERING_PAINT_MS);
    expect(LIVE_BUFFERING_PAINT_MS).toBeLessThan(8000);
  });

  it('every surface gets the live budget from the ONE helper', () => {
    // App.tsx, ChannelExplorePopup.tsx and LivePlayerPopup.tsx all route here;
    // before 2026-11-12 two of them passed no argument at all and a live
    // stream painted "Buffering…" at 180 ms.
    expect(bufferingPaintMsFor(true)).toBe(LIVE_BUFFERING_PAINT_MS);
    expect(bufferingPaintMsFor(false)).toBe(DEFAULT_BUFFERING_PAINT_MS);
  });
});

describe('warmBatchGapMs — the batch rests a duty cycle of what it cost', () => {
  // MEASURED 2026-11-15: an 8-URL batch answers in 15 ms, so the old flat
  // 400 ms made a 40-row wave pay 2 000 ms of sleep for 75 ms of work. The
  // gap now follows the batch's own cost. Both directions matter: it must
  // shrink for a fast batch (the optimization) and stay generous for a slow
  // one (the protection the constant existed for).
  it('a fast batch no longer pays the full 400 ms', () => {
    expect(warmBatchGapMs(15)).toBe(60);
  });

  it('a slow batch still rests the full ceiling', () => {
    expect(warmBatchGapMs(100)).toBe(400);
    expect(warmBatchGapMs(5_000)).toBe(400);
  });

  it('linear in between, and never negative', () => {
    expect(warmBatchGapMs(50)).toBe(200);
    expect(warmBatchGapMs(0)).toBe(0);
    expect(warmBatchGapMs(-5)).toBe(WARM_BATCH_GAP_MAX_MS);
    expect(warmBatchGapMs(Number.NaN)).toBe(WARM_BATCH_GAP_MAX_MS);
  });
});
