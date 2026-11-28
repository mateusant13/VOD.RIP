import { beforeEach, describe, expect, it, vi } from 'vitest';

// The miss is reported through the SAME coalesced telemetry lane as every other
// preview milestone (§58.3), so these tests assert on what `apiPost` received —
// a console line is not evidence a server can read.
const apiPost = vi.fn().mockResolvedValue({ ok: true, accepted: 1 });
vi.mock('./hooks/useApiClient', () => ({
  apiPost: (...a: unknown[]) => apiPost(...a),
  ApiError: class ApiError extends Error {},
}));

import {
  __resetWarmChannelRowVodMisses,
  pickChannelRowVodToWarm,
  pickClickableVodRowIndices,
  warmChannelRowVod,
} from './previewPlayerUtils';
import { warmChannelRowVodMisses } from './previewPlayerUtils';
import {
  __flushTimingForTests,
  __resetTimingBufferForTests,
  __setTimingLaneForTests,
} from './previewTiming';

type Emitted = { event: string; detail?: string };
/** Flatten the coalesced payloads into the events that were emitted. */
const emitted = (): Emitted[] =>
  apiPost.mock.calls.flatMap((c) => {
    const body = c[1] as Emitted & { events?: Emitted[] };
    return Array.isArray(body?.events) ? body.events : [body];
  });

const channel = (vodVideos: { platform?: string; url?: string; content_kind?: string }[]) =>
  ({ vodVideos });

describe('pickChannelRowVodToWarm', () => {
  it('picks exactly one url: the newest Twitch VOD', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'twitch', url: 'https://www.twitch.tv/videos/1' },
      { platform: 'twitch', url: 'https://www.twitch.tv/videos/2' },
    ]))).toBe('https://www.twitch.tv/videos/1');
  });

  it('skips a leading clip instead of warming it', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'twitch', url: 'https://clips.twitch.tv/x', content_kind: 'clip' },
      { platform: 'twitch', url: 'https://www.twitch.tv/videos/3' },
    ]))).toBe('https://www.twitch.tv/videos/3');
  });

  it('skips a row with no url and a non-Twitch channel', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'twitch', url: '' },
      { platform: 'youtube', url: 'https://youtu.be/x' },
    ]))).toBeNull();
    expect(pickChannelRowVodToWarm(channel([]))).toBeNull();
    expect(pickChannelRowVodToWarm({})).toBeNull();
  });
});

describe('warmChannelRowVod miss line (§58.3)', () => {
  beforeEach(() => {
    __resetWarmChannelRowVodMisses();
    vi.restoreAllMocks();
  });

  it('says WHY a warm did not go out, once per gesture', () => {
    const info = vi.spyOn(console, 'info').mockImplementation(() => {});
    warmChannelRowVod({ id: 'row-no-vods', vodVideos: [] });
    expect(info).toHaveBeenCalledTimes(1);
    expect(String(info.mock.calls[0][0])).toContain('no warmable vod entry');
    expect(warmChannelRowVodMisses).toBe(1);
  });

  it('stays silent when it does warm something', () => {
    const info = vi.spyOn(console, 'info').mockImplementation(() => {});
    warmChannelRowVod({ vodVideos: [{ platform: 'twitch', url: 'https://www.twitch.tv/videos/9' }] });
    expect(info).not.toHaveBeenCalled();
    expect(warmChannelRowVodMisses).toBe(0);
  });
});

// §58.3: a MISS has to reach the wire, not only a console log.
//
// The expand that finds no warmable VOD is the case that keeps the click cold
// (`session_created` 313-328 ms instead of ~200 ms). Before this, "how often" was
// only answerable by a probe that already knew the module variable existed; the
// backend now counts these into `/api/health` as `vod_warm_misses`.
describe('a missed channel-row warm is reported, not just logged', () => {
  const row = (vodVideos: unknown) => ({ id: 'chan-1', vodVideos } as never);

  beforeEach(() => {
    __setTimingLaneForTests({
      run: <T>(fn: () => Promise<T>): Promise<T> => fn(),
      limit: 1,
      inFlight: () => 0,
      peakInFlight: () => 0,
      resetPeak: () => {},
    });
    __resetTimingBufferForTests();
    apiPost.mockClear();
  });

  it('emits vod_warm_miss for a row with no VOD list yet', async () => {
    warmChannelRowVod(row(undefined));
    await __flushTimingForTests();
    const sent = emitted();
    expect(sent).toHaveLength(1);
    expect(sent[0].event).toBe('vod_warm_miss');
    expect(sent[0].detail).toContain('vod_videos=0');
    expect(sent[0].detail).toContain('channel=chan-1');
  });

  it('emits vod_warm_miss when the row carries only clips', async () => {
    warmChannelRowVod(row([
      { platform: 'twitch', url: 'https://twitch.tv/x/clip/a', content_kind: 'clip' },
    ]));
    await __flushTimingForTests();
    const sent = emitted();
    expect(sent).toHaveLength(1);
    expect(sent[0].event).toBe('vod_warm_miss');
    expect(sent[0].detail).toContain('vod_videos=1');
  });

  it('does NOT emit a miss when a warm actually went out', async () => {
    warmChannelRowVod(row([
      { platform: 'twitch', url: 'https://twitch.tv/videos/123', content_kind: 'vod' },
    ]));
    await __flushTimingForTests();
    const missEvents = emitted().filter((e) => e.event === 'vod_warm_miss');
    expect(missEvents).toHaveLength(0);
  });
});

// The WIRE shape, verbatim: `backend/routers/channels.py:703` sends
// `"platform": "Twitch"`, and every other reader in src/ compares that label.
// The first version of this file used lowercase `'twitch'` fixtures, which is
// why the picker could return null for every real row and stay GREEN (§60.2).
describe('pickChannelRowVodToWarm accepts the platform label the API sends', () => {
  it('picks a Twitch-label row (the wire spelling)', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'Twitch', url: 'https://www.twitch.tv/videos/77', content_kind: 'vod' },
    ]))).toBe('https://www.twitch.tv/videos/77');
  });

  it('still skips YouTube/Kick rows ahead of it', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'YouTube', url: 'https://youtube.com/watch?v=1', content_kind: 'vod' },
      { platform: 'Kick', url: 'https://kick.com/x/videos/2', content_kind: 'vod' },
      { platform: 'Twitch', url: 'https://www.twitch.tv/videos/78', content_kind: 'vod' },
    ]))).toBe('https://www.twitch.tv/videos/78');
  });

  it('reports a miss only when no Twitch VOD exists at all', () => {
    expect(pickChannelRowVodToWarm(channel([
      { platform: 'YouTube', url: 'https://youtube.com/watch?v=1', content_kind: 'vod' },
    ]))).toBeNull();
  });
});

// The click resolves a row of the VISIBLE grid, not the head of the list.
// The gate picks the 9th newest row per platform (0-based index 8). Warming
// only the first VODs left that row cold while rows nobody touches were warm
// (open finding: revival/live-preview-20261127.md:69).
describe('visible VOD row warm selection', () => {
  const rows = Array.from({ length: 12 }, (_, i) => ({
    id: `vod-${i + 1}`,
    content_kind: 'vod',
  }));
  const CLICK_INDEX = 8; // row 9, as the verifier addresses it
  const clickable = (v: { content_kind?: string }) => v.content_kind !== 'clip';

  it('includes the row index the click resolves and excludes nothing a click can reach', () => {
    const picked = pickClickableVodRowIndices(rows, clickable);
    const warmed = picked.map((i) => rows[i]!.id);
    const clicked = [rows[CLICK_INDEX]!.id];
    expect(
      warmed,
      `warmed=${JSON.stringify(warmed)} clicked=${JSON.stringify(clicked)}`,
    ).toEqual(rows.map((r) => r.id));
    expect(picked).toContain(CLICK_INDEX);
  });

  it('drops only rows a click cannot start a preview for', () => {
    const mixed = [
      { id: 'vod-1', content_kind: 'vod' },
      { id: 'clip-1', content_kind: 'clip' },
      { id: 'vod-9', content_kind: 'vod' },
      { id: 'clip-2', content_kind: 'clip' },
    ];
    expect(pickClickableVodRowIndices(mixed, clickable)).toEqual([0, 2]);
  });
});
