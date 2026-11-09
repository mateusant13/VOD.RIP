import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  applyPolicyHeights,
  hlsLevelExistsForHeight,
  resolveHlsPreviewLevels,
  resolvePreviewPlayback,
  resolveProgressivePreviewLevels,
  postWarmBatch,
  previewSeekNeedsServerWindow,
  shouldWaitForPreviewMux,
  snapHeightToTier,
  startPreviewPlayback,
  waitForPreviewMuxReady,
  waitForPreviewMuxVerdict,
  waitForPreviewSessionReady,
  youtubePreviewAllowHeights,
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
    });
    expect(apiGet).toHaveBeenCalledTimes(1);
  });

  it('returns the session only when the wait ends with a non-resolving body', async () => {
    const apiGet = vi.fn().mockResolvedValue({ ...resolvedBody, resolving: true });
    const done = waitForPreviewSessionReady('s1', apiGet, 100);
    await vi.advanceTimersByTimeAsync(200);
    await expect(done).resolves.toEqual({ ok: false, error: 'preview resolve did not finish' });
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
