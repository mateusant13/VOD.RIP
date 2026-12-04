import { describe, expect, it } from 'vitest';
import {
  LIVE_DELAY_AIM_RESERVE_SEC,
  LIVE_DELAY_BUFFER_RESERVE_SEC,
  LIVE_DELAY_CATCHUP_RATE_MAX,
  LIVE_DELAY_CEILING_SEC,
  LIVE_DELAY_RATE_DEADBAND_SEC,
  LIVE_DELAY_SEEK_BAND_SEC,
  LIVE_DELAY_SEEK_MIN_GAP_MS,
  LIVE_START_CUSHION_SEC,
  LIVE_START_MAX_WAIT_MS,
  SMALL_PREVIEW_MAX_VIDEO_W,
  filterLiveLevels,
  forwardBufferAheadSec,
  isSmallPreview,
  liveArchiveContext,
  liveBroadcastPositionSec,
  liveChatSlugFromUrl,
  liveDelay,
  liveDelayAimSec,
  liveDelayCorrection,
  liveDelayHudSec,
  liveDelayLabel,
  LIVE_DELAY_HUD_WINDOW,
  LIVE_DELAY_SEEK_URGENT_MIN_GAP_MS,
  LIVE_DELAY_SEEK_URGENT_SEC,
  livePanelSizeFromAspect,
  liveChatDockFits,
  liveWatchPanelSizeFromChatOnly,
  liveStartPlacement,
  liveStartReady,
  liveStartSnap,
  parsePlaylistTotalSec,
  qualityLevelForPolicy,
  replaySeekTarget,
} from './livePlayerLevels';
import type { SavedChannel } from './types';

describe('filterLiveLevels', () => {
  const full = (heights: number[], bitrates = heights.map((h) => h * 1000)) =>
    heights.map((height, i) => ({ index: i, height, bitrate: bitrates[i] }));

  it('keeps every level ≥360 up to source (no 1080 cap, twitch/kick live)', () => {
    const { levels } = filterLiveLevels(full([160, 360, 480, 720, 1080, 2160]));
    expect(levels.map((l) => l.height)).toEqual([360, 480, 720, 1080, 2160]);
    expect(levels.map((l) => l.index)).toEqual([1, 2, 3, 4, 5]);
  });

  it('defaults to the level closest to 360', () => {
    const { defaultIndex } = filterLiveLevels(full([720, 1080]));
    expect(defaultIndex).toBe(0); // 720 (dist 360) < 1080 (dist 720)
  });

  it('prefers exact 360 over 480/720', () => {
    const { defaultIndex } = filterLiveLevels(full([360, 480, 720]));
    expect(defaultIndex).toBe(0);
  });

  it('falls back to the lowest in-range level when 360 is absent', () => {
    const { defaultIndex } = filterLiveLevels(full([480, 720, 1080]));
    expect(defaultIndex).toBe(0); // 480 (dist 120) < 720 (dist 360)
  });

  it('drops sub-360 levels even when no other level exists', () => {
    // 160 + 1440: 1440 (source) stays, 160 is below the 360 floor.
    const { levels, defaultIndex } = filterLiveLevels(full([160, 1440]));
    expect(levels.map((l) => l.height)).toEqual([1440]);
    expect(defaultIndex).toBe(1);
  });

  it('never shows an empty menu', () => {
    const { levels, defaultIndex } = filterLiveLevels(full([2160, 4320]));
    expect(levels.length).toBe(2);
    expect(defaultIndex).toBe(0);
  });

  it('handles empty input', () => {
    expect(filterLiveLevels([])).toEqual({ levels: [], defaultIndex: -1 });
  });

  it('labels carry bitrate (menu uses label downstream)', () => {
    const { levels } = filterLiveLevels(full([480, 1080], [2_500_000, 6_000_000]));
    expect(levels[0].bitrate).toBe(2_500_000);
    expect(levels[1].bitrate).toBe(6_000_000);
  });

  it('no allowHeights keeps source levels above 1080 (twitch/kick live)', () => {
    const { levels } = filterLiveLevels(full([360, 720, 1080, 1440, 2160]));
    expect(levels.map((l) => l.height)).toEqual([360, 720, 1080, 1440, 2160]);
    expect(levels.map((l) => l.index)).toEqual([0, 1, 2, 3, 4]);
  });

  it('allowHeights=[360] caps the menu to 360p (youtube live anonymous)', () => {
    const { levels, defaultIndex } = filterLiveLevels(full([360, 720, 1080]), { allowHeights: [360] });
    expect(levels.map((l) => l.height)).toEqual([360]);
    expect(levels.map((l) => l.index)).toEqual([0]);
    expect(defaultIndex).toBe(0);
  });

  it('allowHeights=[360,720,1080] drops in-between tiers like 480 (youtube live + cookies)', () => {
    const { levels, defaultIndex } = filterLiveLevels(
      full([360, 480, 720, 1080, 1440]),
      { allowHeights: [360, 720, 1080] },
    );
    expect(levels.map((l) => l.height)).toEqual([360, 720, 1080]);
    expect(levels.map((l) => l.index)).toEqual([0, 2, 3]);
    expect(defaultIndex).toBe(0);
  });

  it('allowHeights with no matching level falls back to the lowest in-range level (never empty, never over-policy)', () => {
    const { levels } = filterLiveLevels(full([480, 720]), { allowHeights: [360] });
    expect(levels.map((l) => l.height)).toEqual([480]);
  });

  it('allowHeights ignores sub-360 levels even when in the list', () => {
    const { levels } = filterLiveLevels(full([144, 360, 720]), { allowHeights: [144, 360] });
    expect(levels.map((l) => l.height)).toEqual([360]);
  });

  it('defaults to the level closest to 360 within the allowed set', () => {
    const { levels, defaultIndex } = filterLiveLevels(
      full([360, 480, 720, 1080]),
      { allowHeights: [360, 720, 1080] },
    );
    expect(levels.map((l) => l.height)).toEqual([360, 720, 1080]);
    expect(defaultIndex).toBe(0);
  });

  it('no allowHeights and no level ≥360 falls back to the full list (never empty)', () => {
    const { levels } = filterLiveLevels(full([160, 144]));
    expect(levels.map((l) => l.height)).toEqual([160, 144]);
  });
});

describe('parsePlaylistTotalSec', () => {
  const pl = (extinfs: string) => `#EXTM3U\n#EXT-X-TARGETDURATION:6\n${extinfs}#EXT-X-ENDLIST\n`;

  it('sums EXTINF durations (int + float)', () => {
    expect(parsePlaylistTotalSec(pl('#EXTINF:6.000,\nseg1.ts\n#EXTINF:6.0,\nseg2.ts\n#EXTINF:4.5,\nseg3.ts\n'))).toBe(16.5);
  });

  it('returns 0 for playlists without EXTINF', () => {
    expect(parsePlaylistTotalSec('#EXTM3U\n#EXT-X-ENDLIST\n')).toBe(0);
    expect(parsePlaylistTotalSec('')).toBe(0);
  });

  it('ignores non-duration EXT tags', () => {
    expect(parsePlaylistTotalSec(pl('#EXT-X-PROGRAM-DATE-TIME:2026-08-02T21:00:00Z\n#EXTINF:6.0,\ns.ts\n'))).toBe(6);
  });
});

describe('replaySeekTarget', () => {
  it('native-seeks inside the snapshot', () => {
    expect(replaySeekTarget(30, 120)).toEqual({ inSnapshot: true });
  });

  it('re-snapshots at the edge (grew since last snapshot)', () => {
    expect(replaySeekTarget(120, 120)).toEqual({ inSnapshot: false });
    expect(replaySeekTarget(200, 120)).toEqual({ inSnapshot: false });
  });

  it('re-snapshots when duration is unknown', () => {
    expect(replaySeekTarget(10, 0)).toEqual({ inSnapshot: false });
    expect(replaySeekTarget(10, Number.POSITIVE_INFINITY)).toEqual({ inSnapshot: false });
  });
});

describe('liveBroadcastPositionSec', () => {
  it('maps the player time to broadcast time via the live edge', () => {
    // 2h archive, edge 3s behind archive end, player at the edge
    expect(liveBroadcastPositionSec(7200, 7197, 7197)).toBe(7200);
    // 10 min back in the broadcast
    expect(liveBroadcastPositionSec(7200, 7197, 6597)).toBe(6600);
  });

  it('handles a window-based timeline (origin at window start)', () => {
    expect(liveBroadcastPositionSec(7200, 87, 87)).toBe(7200);
    expect(liveBroadcastPositionSec(7200, 87, 27)).toBe(7140);
  });

  it('falls back to raw player time when archive or edge is unknown', () => {
    expect(liveBroadcastPositionSec(0, 87, 42)).toBe(42);
    expect(liveBroadcastPositionSec(7200, 0, 42)).toBe(42);
    expect(liveBroadcastPositionSec(0, 0, 42)).toBe(42);
  });

  it('clamps negative results', () => {
    expect(liveBroadcastPositionSec(30, 90, 10)).toBe(0);
  });
});

describe('liveArchiveContext', () => {
  const vod = (platform: string, id: string, createdAt: string, opts: Partial<import('./types').ChannelVideo> = {}): import('./types').ChannelVideo => ({
    id,
    platform,
    title: `VOD ${id}`,
    duration: 3600,
    created_at: createdAt,
    views: 100,
    thumbnail_url: null,
    url: `https://example.com/${platform}/${id}`,
    channel: 'srdogg',
    content_kind: 'vod',
    ...opts,
  });

  const CHANNEL: SavedChannel = {
    id: 'ch-srdogg',
    displayName: 'srdogg / srdoglol',
    kickSlug: 'srdoglol',
    twitchSlug: 'srdogg',
    youtubeSlug: 'srdogyt',
    vodVideos: [
      // Members-only newest twitch VOD — must NOT be picked as replay source.
      vod('Twitch', 'v999', '2026-08-03T20:00:00Z', { availability: 'subscriber_only' }),
      vod('Twitch', 'v123', '2026-08-03T19:00:00Z'),
      vod('Twitch', 'clip_x', '2026-08-03T18:00:00Z', { content_kind: 'clip', url: 'https://clips.twitch.tv/foo' }),
      vod('Kick', 'k42', '2026-08-02T10:00:00Z'),
      vod('YouTube', 'yt1', '2026-08-01T10:00:00Z'),
    ],
    clipVideos: [],
    updatedAt: '2026-08-03T00:00:00Z',
  };

  it('resolves slug + newest public VOD for the entry platform (not the selected channel)', () => {
    const { channelSlug, vodUrl } = liveArchiveContext(CHANNEL, 'Twitch');
    expect(channelSlug).toBe('srdogg');
    // v999 is members-only and the clip is excluded — v123 wins.
    expect(vodUrl).toBe('https://example.com/Twitch/v123');
  });

  it('picks the per-platform slug (kick/youtube)', () => {
    expect(liveArchiveContext(CHANNEL, 'Kick').channelSlug).toBe('srdoglol');
    expect(liveArchiveContext(CHANNEL, 'Kick').vodUrl).toBe('https://example.com/Kick/k42');
    expect(liveArchiveContext(CHANNEL, 'YouTube').channelSlug).toBe('srdogyt');
    expect(liveArchiveContext(CHANNEL, 'YouTube').vodUrl).toBe('https://example.com/YouTube/yt1');
  });

  it('keeps the slug but drops vodUrl when the platform has no public VOD', () => {
    const onlyClips = { ...CHANNEL, vodVideos: [vod('Twitch', 'clip_x', '2026-08-03T18:00:00Z', { content_kind: 'clip', url: 'https://clips.twitch.tv/foo' })] };
    expect(liveArchiveContext(onlyClips, 'Twitch')).toEqual({ channelSlug: 'srdogg', vodUrl: undefined });
  });

  it('degrades gracefully without a channel (popup still plays from entry.url)', () => {
    expect(liveArchiveContext(undefined, 'Twitch')).toEqual({ channelSlug: undefined, vodUrl: undefined });
  });
});

describe('livePanelSizeFromAspect', () => {
  const CLAMP = { minW: 320, minH: 200, maxW: 1280, maxH: 800 };
  // 16:9 stream, 44px header, no chat docked.
  const start = { w: 480, h: 44 + 480 / (16 / 9) }; // aspect-locked start
  const aspect = 16 / 9;

  it('growing the south edge grows the width too (video keeps 16:9)', () => {
    const next = livePanelSizeFromAspect('s', start, { w: 480, h: start.h + 90 }, aspect, 44, 0, CLAMP);
    // Δw = Δh * aspect → video area stays exactly 16:9 (h is rounded).
    expect(next.w).toBe(480 + Math.round(90 * aspect));
    expect(Math.abs((next.h - 44) - next.w / aspect)).toBeLessThan(1.01);
  });

  it('growing the east edge grows the height to match', () => {
    const next = livePanelSizeFromAspect('e', start, { w: 640, h: start.h }, aspect, 44, 0, CLAMP);
    expect(next.w).toBe(640);
    expect(Math.abs((next.h - 44) - 640 / aspect)).toBeLessThan(1.01);
  });

  it('shrinking stays consistent (north edge)', () => {
    // Drag north by 60: panel shrinks but the video area keeps the aspect.
    const next = livePanelSizeFromAspect('n', start, { w: 480, h: start.h - 60 }, aspect, 44, 0, CLAMP);
    expect(next.h).toBe(start.h - 60);
    expect(Math.abs((next.h - 44) - (next.w / aspect))).toBeLessThan(1.01);
  });

  it('reserves the chat panel width from the video area', () => {
    // chatW=260: video area = w - 260 must keep 16:9.
    const next = livePanelSizeFromAspect('e', start, { w: 640, h: start.h }, aspect, 44, 260, CLAMP);
    expect(Math.abs((next.h - 44) - (640 - 260) / aspect)).toBeLessThan(1.01);
  });

  it('clamps to maxH and re-derives the width (two-way lock)', () => {
    // Portrait stream: at maxH the width (h−44)*aspect stays under maxW, so
    // the HEIGHT clamp binds and the width is re-derived from it.
    const tallAspect = 9 / 16;
    const tallStart = { w: 320, h: 44 + 320 / tallAspect };
    const next = livePanelSizeFromAspect('s', tallStart, { w: 320, h: 9999 }, tallAspect, 44, 0, CLAMP);
    expect(next.h).toBe(CLAMP.maxH);
    expect(Math.abs(next.w - (CLAMP.maxH - 44) * tallAspect)).toBeLessThan(1.01);
  });

  it('clamps to minW even when the pointer says smaller', () => {
    const next = livePanelSizeFromAspect('e', start, { w: 100, h: start.h }, aspect, 44, 0, CLAMP);
    expect(next.w).toBe(CLAMP.minW);
    // Height re-derived from the min width keeps the aspect.
    expect(Math.abs((next.h - 44) - CLAMP.minW / aspect)).toBeLessThan(1.01);
  });
});

describe('liveWatchPanelSizeFromChatOnly', () => {
  const CLAMP = { minW: 320, minH: 200, maxW: 1280, maxH: 800 };

  it('chat-only 380 → watch 740 (a real 480px video stage with chat docked)', () => {
    const next = liveWatchPanelSizeFromChatOnly(
      { w: 380, h: 640 }, { w: 1920, h: 1080 }, 16 / 9, 52, 260, CLAMP,
    );
    expect(next).toEqual({ w: 740, h: 322 });
    expect(next.w - 260).toBe(480);
    expect(Math.abs((next.h - 52) - (next.w - 260) / (16 / 9))).toBeLessThan(1);
  });

  it('never exceeds the viewport clamp', () => {
    const next = liveWatchPanelSizeFromChatOnly(
      { w: 380, h: 640 }, { w: 500, h: 400 }, 16 / 9, 52, 260, CLAMP,
    );
    expect(next.w).toBeLessThanOrEqual(468);
    expect(next.h).toBeLessThanOrEqual(368);
  });

  it('on a narrow viewport the height follows the stage the clamp left, not the 480px wish', () => {
    // 412 px viewport, no dock: the box stops at 380 and the video fills it.
    const next = liveWatchPanelSizeFromChatOnly(
      { w: 380, h: 640 }, { w: 412, h: 802 }, 16 / 9, 52, 0, CLAMP,
    );
    expect(next.w).toBe(380);
    expect(next.h).toBe(Math.round(52 + 380 / (16 / 9)));
  });
});

describe('liveChatDockFits', () => {
  const CLAMP = { minW: 320, minH: 200, maxW: 1280, maxH: 800 };

  it('docks when the viewport can leave the video its minimum stage', () => {
    expect(liveChatDockFits(1024, 260, CLAMP)).toBe(true);
    // 612 px is the exact boundary: 580 of content + 32 of margin.
    expect(liveChatDockFits(612, 260, CLAMP)).toBe(true);
  });

  it('refuses the dock in the narrow window that produced the 120px strip', () => {
    expect(liveChatDockFits(412, 260, CLAMP)).toBe(false);
    expect(liveChatDockFits(500, 260, CLAMP)).toBe(false); // 468 − 260 = 208 < 320
  });
});


describe('liveChatSlugFromUrl', () => {
  it('parses the room slug per platform', () => {
    expect(liveChatSlugFromUrl('https://www.twitch.tv/srdogg', 'twitch')).toBe('srdogg');
    expect(liveChatSlugFromUrl('https://kick.com/srdoglol', 'kick')).toBe('srdoglol');
    expect(liveChatSlugFromUrl('https://www.youtube.com/@srdogyt/live', 'youtube')).toBe('@srdogyt');
    // Platform tag wins over a mismatched host — first path segment IS the slug.
    expect(liveChatSlugFromUrl('https://example.com/whatever', 'twitch')).toBe('whatever');
  });

  it('extracts the login from Twitch HLS master URLs (live entries)', () => {
    expect(liveChatSlugFromUrl('https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?allow_source=true', 'twitch')).toBe('cellbit');
    expect(liveChatSlugFromUrl('https://usher.ttvnw.net/api/channel/hls/jynxzi.m3u8', 'Twitch')).toBe('jynxzi');
    expect(liveChatSlugFromUrl('https://cdn.ttvnw.net/chunked/hls/srdogg.m3u8', 'twitch')).toBe('srdogg');
  });

  it('falls back to the host when the platform tag is missing', () => {
    expect(liveChatSlugFromUrl('https://kick.com/srdoglol', undefined)).toBe('srdoglol');
    expect(liveChatSlugFromUrl('https://www.twitch.tv/srdogg', '')).toBe('srdogg');
  });

  it('returns undefined for garbage', () => {
    expect(liveChatSlugFromUrl('not-a-url', 'twitch')).toBeUndefined();
    expect(liveChatSlugFromUrl('', 'kick')).toBeUndefined();
  });
});

describe('qualityLevelForPolicy', () => {
  const withHeights = (heights: number[]) => heights.map((height) => ({ height }));
  const withBitrates = (bitrates: number[]) => bitrates.map((bitrate) => ({ bitrate }));
  const ladder = (heights: number[], bitrates = heights.map((h) => h * 1_000_000)) =>
    heights.map((height, i) => ({ height, bitrate: bitrates[i] }));

  it('single: picks the highest bitrate (SOURCE), ties broken by height', () => {
    expect(qualityLevelForPolicy(ladder([360, 720, 1080]), false)).toBe(2);
    // 720 vs 1080 at the same bitrate → higher height wins.
    expect(qualityLevelForPolicy([
      { height: 720, bitrate: 3_000_000 },
      { height: 1080, bitrate: 3_000_000 },
    ], false)).toBe(1);
    // Equal bitrate AND height → the first level wins (stable).
    expect(qualityLevelForPolicy([
      { height: 720, bitrate: 3_000_000 },
      { height: 720, bitrate: 3_000_000 },
    ], false)).toBe(0);
  });

  it('single: falls back to the highest height when bitrate info is absent', () => {
    expect(qualityLevelForPolicy(withHeights([360, 480, 1080]), false)).toBe(2);
  });

  it('single: falls back to level 0 when no info at all', () => {
    expect(qualityLevelForPolicy([{}, {}], false)).toBe(0);
  });

  it('single: bitrate-only manifests use bitrate directly', () => {
    expect(qualityLevelForPolicy(withBitrates([500_000, 6_000_000, 2_500_000]), false)).toBe(1);
  });

  it('multi: prefers the highest level ≤480, then ≤360', () => {
    expect(qualityLevelForPolicy(ladder([360, 480, 720, 1080]), true)).toBe(1); // 480
    expect(qualityLevelForPolicy(ladder([360, 720, 1080]), true)).toBe(0); // 360
    expect(qualityLevelForPolicy(ladder([160, 360, 480]), true)).toBe(2); // 480
  });

  it('multi: exactly 480 qualifies, exactly 360 is the second rung', () => {
    expect(qualityLevelForPolicy(ladder([480, 1080]), true)).toBe(0);
    expect(qualityLevelForPolicy(ladder([360]), true)).toBe(0);
    expect(qualityLevelForPolicy(ladder([360, 480]), true)).toBe(1);
  });

  it('multi: a 1080-only manifest (nothing fits the caps) falls to the lowest bitrate', () => {
    expect(qualityLevelForPolicy(ladder([1080]), true)).toBe(0);
    expect(qualityLevelForPolicy(ladder([1080, 1080], [6_000_000, 2_500_000]), true)).toBe(1);
  });

  it('multi: no height info at all → lowest bitrate (safest for bandwidth)', () => {
    expect(qualityLevelForPolicy(withBitrates([6_000_000, 1_000_000, 2_500_000]), true)).toBe(1);
  });

  it('multi: no height OR bitrate info → level 0', () => {
    expect(qualityLevelForPolicy([{}, {}, {}], true)).toBe(0);
  });

  it('multi: within one cap rung, the first level at the best height wins', () => {
    expect(qualityLevelForPolicy([
      { height: 360, bitrate: 1_000_000 },
      { height: 360, bitrate: 2_000_000 },
    ], true)).toBe(0);
  });

  it('handles empty input with -1', () => {
    expect(qualityLevelForPolicy([], false)).toBe(-1);
    expect(qualityLevelForPolicy([], true)).toBe(-1);
  });

  it('height-0 entries (source media playlist without RESOLUTION) count as no height info', () => {
    // Single: the only level is the pick. Multi: lowest bitrate among them.
    expect(qualityLevelForPolicy([{ height: 0, bitrate: 6_000_000 }], false)).toBe(0);
    expect(qualityLevelForPolicy([
      { height: 0, bitrate: 6_000_000 },
      { height: 0, bitrate: 1_000_000 },
    ], true)).toBe(1);
  });
});

describe('isSmallPreview — the 480p→1080p expansion rule', () => {
  const ladder = (heights: number[]) =>
    heights.map((height) => ({ height, bitrate: height * 1_000_000 }));

  it('a docked player narrower than the threshold is "the small preview"', () => {
    expect(isSmallPreview(320, false)).toBe(true);
    expect(isSmallPreview(SMALL_PREVIEW_MAX_VIDEO_W - 1, false)).toBe(true);
  });

  it('the threshold itself is already expanded (strictly-less, one switch not two)', () => {
    expect(isSmallPreview(SMALL_PREVIEW_MAX_VIDEO_W, false)).toBe(false);
    expect(isSmallPreview(SMALL_PREVIEW_MAX_VIDEO_W + 200, false)).toBe(false);
  });

  it('fullscreen is never small, even in a small window', () => {
    expect(isSmallPreview(320, true)).toBe(false);
  });

  it('an unmeasured/zero width is not small — never cap by accident', () => {
    expect(isSmallPreview(0, false)).toBe(false);
    expect(isSmallPreview(-1, false)).toBe(false);
    expect(isSmallPreview(Number.NaN, false)).toBe(false);
  });

  it('480p docked, 1080p expanded — the owner rule, composed exactly as the player composes it', () => {
    const levels = ladder([160, 360, 480, 720, 1080]);
    // docked small popup, single player open: the multi-shaped ladder → 480
    expect(qualityLevelForPolicy(levels, isSmallPreview(520, false))).toBe(2);
    // same popup after the user expands it: SOURCE
    expect(qualityLevelForPolicy(levels, isSmallPreview(1100, false))).toBe(4);
    // and fullscreen from a small window is still SOURCE
    expect(qualityLevelForPolicy(levels, isSmallPreview(520, true))).toBe(4);
  });
});

describe('liveDelay — the numbers the HUD and the governor act on', () => {
  // One PDT anchor is enough: `pdt - pos` is constant across a live session,
  // so the anchor maps the whole timeline to wall time. Anchors and everything
  // derived from hls.js fragments are in SECONDS-epoch (that is what
  // `parsePdtEpochSec` returns); only `nowMs` is milliseconds.
  const anchor = (pos: number, pdt: number, dur = 4) => [{ pos, pdt, dur }];
  const NOW = 1_700_000_000;

  it('trueDelay is measured against the broadcast clock, not the timeline', () => {
    // Playhead at timeline 100, whose wall time is NOW; the clock is NOW+7.5.
    const d = liveDelay({
      edge: 120, age: 3, anchors: anchor(100, NOW), currentTime: 100,
      nowMs: (NOW + 7.5) * 1000,
    });
    expect(d.trueDelaySec).toBeCloseTo(7.5, 3);
    expect(d.playheadEpochSec).toBeCloseTo(NOW, 3);
  });

  it('playerDelay is (edge + age) - currentTime — the number hls.js optimises', () => {
    const d = liveDelay({ edge: 120, age: 3, anchors: [], currentTime: 100, nowMs: 0 });
    expect(d.playerDelaySec).toBeCloseTo(23, 3);
    expect(d.trueDelaySec).toBeNull(); // no anchor -> no wall clock
  });

  it('anchors from a swapped timeline are ignored, so the HUD falls back to the media clock', () => {
    // MEASURED 2026-11-21: `LIVE 2839.8s behind` on a live at the edge, with
    // the desktop clock verified accurate. The anchor map belonged to the
    // PREVIOUS timeline (loadSource swaps the MediaSource and restarts the
    // element clock at 0 while the old anchors survive). 2839.8 s away from
    // the playhead is not a buffer distance, it is another broadcast.
    const d = liveDelay({
      edge: 20, age: 2, anchors: anchor(2840, NOW - 2850), currentTime: 5,
      nowMs: (NOW + 5) * 1000,
    });
    expect(d.trueDelaySec).toBeNull();
    expect(d.playerDelaySec).toBeCloseTo(17, 3); // (20 + 2) - 5
    expect(d.edgeAgeSec).toBeNull();
  });

  it('an anchor near the playhead still dates it (the guard is not a mute button)', () => {
    const d = liveDelay({
      edge: 20, age: 2, anchors: anchor(0, NOW - 5), currentTime: 5,
      nowMs: (NOW + 5) * 1000,
    });
    expect(d.trueDelaySec).toBeCloseTo(5, 3);
  });

  it('edgeAge is how stale the PLAYLIST is — the protocol floor', () => {
    // The newest published segment ends 2.5 s ago.
    const d = liveDelay({
      // newest segment: starts NOW-10, lasts 7.5 s -> ends NOW-2.5
      edge: 120, age: 0, anchors: anchor(100, NOW - 10, 7.5), currentTime: 100,
      nowMs: NOW * 1000,
    });
    expect(d.edgeAgeSec).toBeCloseTo(2.5, 3);
  });

  it('the identity that decided the design: trueDelay = edgeAge + (edge - current)', () => {
    // Playhead shows content 14 s old; the playlist is 4 s stale.
    const d = liveDelay({
      // newest segment: starts NOW-14, lasts 10 s -> ends NOW-4 (edgeAge 4)
      edge: 110, age: 0, anchors: anchor(100, NOW - 14, 10), currentTime: 100,
      nowMs: NOW * 1000,
    });
    expect(d.trueDelaySec).toBeCloseTo(14, 3);
    expect(d.playerDelaySec).toBeCloseTo(10, 3);
    expect(d.edgeAgeSec).toBeCloseTo(4, 3);
    // and the two assemble to the measured delay
    expect(d.edgeAgeSec! + d.playerDelaySec!).toBeCloseTo(14, 3);
  });

  it('clamps at 0 rather than reporting negative delay', () => {
    const d = liveDelay({
      edge: 120, age: 3, anchors: anchor(100, NOW), currentTime: 100,
      nowMs: (NOW - 5) * 1000,
    });
    expect(d.trueDelaySec).toBe(0);
  });
});

describe('liveDelayCorrection — the governor decision', () => {
  // MEASURED 2026-11-19 (Twitch live popup, 60 s, currentTime every 250 ms):
  // the old policy produced 8 forward `seeking` events of ~+1 s, 8 backward ones
  // of ~-1 s and 43 playbackRate writes with 36 distinct values. Every +1 s seek
  // drops the buffered range, so playback refills and the clock JUMPS — the
  // owner's "mini time skips, always ~half a second". These cases pin the rule
  // that replaced it: rate for drift, a rare seek for discontinuity only.
  const base = {
    ceilingSec: LIVE_DELAY_CEILING_SEC,
    currentTime: 100,
    seekableEnd: null as number | null,
    msSinceLastSeek: LIVE_DELAY_SEEK_MIN_GAP_MS * 10,
  };

  it('does nothing inside the deadband — a 0.2 s miss is not worth a pitch change', () => {
    expect(liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + LIVE_DELAY_RATE_DEADBAND_SEC / 2 }))
      .toEqual({ rate: 1, seekTo: null });
    expect(liveDelayCorrection({ ...base, trueDelaySec: 3 })).toEqual({ rate: 1, seekTo: null });
  });

  it('no measurement -> no correction', () => {
    expect(liveDelayCorrection({ ...base, trueDelaySec: null })).toEqual({ rate: 1, seekTo: null });
  });

  it('steady drift is closed by RATE, never by a seek', () => {
    // Past 3x the deadband (1.5 s) the catch-up rate is engaged...
    const small = liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + 2 });
    expect(small.seekTo).toBeNull();
    expect(small.rate).toBeGreaterThan(1);
    expect(small.rate).toBeLessThanOrEqual(LIVE_DELAY_CATCHUP_RATE_MAX);
    // ... and a miss just past the deadband holds 1x rather than start a rate
    // that the next sample would have to take back (the hysteresis).
    expect(liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + 0.8 }).rate).toBe(1);
    // ... and a bigger (but still continuous) miss just uses the full rate.
    const big = liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + 4 });
    expect(big).toEqual({ rate: LIVE_DELAY_CATCHUP_RATE_MAX, seekTo: null });
  });

  it('the rate is a STEP, so anchor jitter around a threshold cannot wobble it', () => {
    // Two calls 0.4 s apart of measurement noise must return the SAME rate.
    const a = liveDelayCorrection({ ...base, trueDelaySec: 6.6 });
    const b = liveDelayCorrection({ ...base, trueDelaySec: 7.0 });
    expect(a.rate).toBe(b.rate);
  });

  it('a real discontinuity earns ONE seek, landing inside the aim', () => {
    const c = liveDelayCorrection({ ...base, trueDelaySec: 40 });
    expect(c.seekTo).not.toBeNull();
    // 35 s of work, landed 0.75 s inside the aim.
    expect(c.seekTo! - base.currentTime).toBeCloseTo(40 - LIVE_DELAY_CEILING_SEC + 0.75, 6);
  });

  it('recovers 19 seconds of delay to five when the target has buffered runway', () => {
    const delayed = { ...base, trueDelaySec: 19, edgeAgeSec: 1, currentTime: 100 };
    expect(liveDelayCorrection({ ...delayed, buffered: [{ start: 100, end: 117 }] }))
      .toEqual({ rate: 1, seekTo: 114 });
    expect(liveDelayCorrection({ ...delayed, buffered: [{ start: 100, end: 115 }] }).seekTo)
      .toBe(113);
    expect(liveDelayCorrection({ ...delayed, buffered: [{ start: 115, end: 117 }] }).seekTo)
      .not.toBe(114);
  });

  it('never seeks twice inside the minimum gap', () => {
    const c = liveDelayCorrection({ ...base, trueDelaySec: 40, msSinceLastSeek: 1_000 });
    expect(c.seekTo).toBeNull();
    // ... but it still catches up at the rate that costs nothing.
    expect(c.rate).toBe(LIVE_DELAY_CATCHUP_RATE_MAX);
  });

  it('clamps the seek into what is actually seekable', () => {
    // A target past the seekable end stalls immediately — that clamp is what
    // turns an endless correction loop back into one landing.
    //
    // AND THE CLAMP IS THE CUSHION, NOT `- 0.1`. MEASURED 2026-11-26 (owner's
    // rebuffer ledger): `seekableEnd - 0.1` landed the playhead a tenth of a
    // second under the newest published second, `buffered` ahead 0.04 s, and the
    // governor then refused every correction for
    // LIVE_DELAY_SEEK_MIN_GAP_MS — a stall the correction itself created:
    //   #3 waiting at +4328 ms lasted 4418 ms ct 29.13->29.19 buffered 29.17->29.48
    const c = liveDelayCorrection({ ...base, trueDelaySec: 40, seekableEnd: 108 });
    expect(c.seekTo).toBeCloseTo(108 - LIVE_DELAY_AIM_RESERVE_SEC, 6);
    // Nothing to gain -> no seek at all, not a sideways jump.
    const near = liveDelayCorrection({ ...base, trueDelaySec: 40, seekableEnd: 100.5 });
    expect(near.seekTo).toBeNull();
  });

  it('a DEEP miss seeks without waiting the 20 s gap, and the gap still exists', () => {
    // MEASURED 2026-11-25 (headless Chrome, Kick, 500 ms samples): the HUD sat
    // between 10.7 s and 21.6 s behind for ~35 s because a previous seek stamped
    // the clock and the 20 s spacing refused the next one. The owner reads that
    // window as "16 s behind".
    const deep = {
      ...base,
      trueDelaySec: LIVE_DELAY_CEILING_SEC + LIVE_DELAY_SEEK_BAND_SEC + LIVE_DELAY_SEEK_URGENT_SEC + 0.6,
      msSinceLastSeek: LIVE_DELAY_SEEK_MIN_GAP_MS - 1_000,
    };
    expect(liveDelayCorrection(deep).seekTo).not.toBeNull();
    // ... but not on every tick: the shorter spacing still applies.
    expect(liveDelayCorrection({ ...deep, msSinceLastSeek: LIVE_DELAY_SEEK_URGENT_MIN_GAP_MS - 500 }).seekTo)
      .toBeNull();
    // A miss under band + urgent keeps the long spacing.
    const shallow = {
      ...base,
      trueDelaySec: LIVE_DELAY_CEILING_SEC + LIVE_DELAY_SEEK_BAND_SEC + 0.1,
      msSinceLastSeek: LIVE_DELAY_SEEK_MIN_GAP_MS - 1_000,
    };
    expect(liveDelayCorrection(shallow).seekTo).toBeNull();
  });

  it('the seek band is where drift stops being drift', () => {
    const inside = liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + LIVE_DELAY_SEEK_BAND_SEC });
    expect(inside.seekTo).toBeNull();
    const past = liveDelayCorrection({ ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + LIVE_DELAY_SEEK_BAND_SEC + 0.1 });
    // 8.1 s of miss: one seek may gain 8 s... but only when the seekable range
    // allows it (null end here) — the decision is the band, not the number.
    expect(past.seekTo).not.toBeNull();
  });

  it('HOLDS the rate: jitter around a threshold cannot toggle it (the warble)', () => {
    // MEASURED 2026-11-19 after the first rewrite: 30 ratechange events in 60 s
    // alternating 1 / 1.05 / 1.1. The miss hovers at the step edges, so each
    // tick asked for a different rate. The rate must now stay put for
    // LIVE_DELAY_RATE_HOLD_MS, and only come DOWN when the miss is clearly gone.
    const held = { currentRate: 1.05, msSinceLastRateChange: 500 };
    const wobble = [6.6, 6.2, 6.9, 7.4, 6.1].map((d) => liveDelayCorrection({ ...base, ...held, trueDelaySec: d }));
    expect(wobble.every((c) => c.rate === 1.05)).toBe(true);
    // ... and once the hold expires, the better rate is free to apply.
    expect(liveDelayCorrection({ ...base, ...held, trueDelaySec: 9, msSinceLastRateChange: 60_000 }).rate)
      .toBe(LIVE_DELAY_CATCHUP_RATE_MAX);
    // Coming back to 1x needs the miss to be GONE, not merely near the deadband.
    expect(liveDelayCorrection({ ...base, currentRate: 1.1, msSinceLastRateChange: 60_000, trueDelaySec: 5.1 }).rate).toBe(1);
    // Inside the middle of the band the rate does NOT step down to a middle
    // value — that middle step is what toggled. It holds until the miss is gone.
    expect(liveDelayCorrection({ ...base, currentRate: 1.1, msSinceLastRateChange: 60_000, trueDelaySec: 6.2 }).rate).toBe(1.1);
    expect(liveDelayCorrection({ ...base, currentRate: 1.05, msSinceLastRateChange: 60_000, trueDelaySec: 6.2 }).rate).toBe(1.05);
  });

  // The floor arms (--floor, 2026-11-15) measured the best achievable delay with
  // the playhead pinned to the seekable end: p50 5.35 s Kick, 4.54 Twitch,
  // 6.61 YouTube. A flat-5 s governor chased that and bought 20 s of stalls in
  // 45 s on Twitch. These two cases are that measurement as a rule.
  it('a stale playlist raises the aim instead of chasing an unreachable 5 s', () => {
    // MEASURED 2026-11-24, RE-RULED 2026-11-26: the aim carries the playlist's
    // own staleness plus the runway the next fetch needs. That runway was 2 s
    // until the owner's rebuffer ledger falsified it (`ct 24.95 / buffered
    // 25.0->25.1` — 0.05 s of runway, the aim MET while the runway was absent),
    // so it is now the SAME 6 s the buffer gate protects. The 6 s GATE still
    // applies before any catch-up — see the split in
    // LIVE_DELAY_AIM_RESERVE_SEC vs LIVE_DELAY_BUFFER_RESERVE_SEC.
    expect(LIVE_DELAY_AIM_RESERVE_SEC).toBe(6);
    expect(LIVE_DELAY_BUFFER_RESERVE_SEC).toBe(6);
    // edgeAge 8 -> aim 8 + 6 = 14, so a 20 s delay is 6 s of miss.
    expect(liveDelayCorrection({ ...base, trueDelaySec: 20, edgeAgeSec: 8 }))
      .toEqual({ rate: LIVE_DELAY_CATCHUP_RATE_MAX, seekTo: null });
    // ... and 24 s (past the seek band over that aim) is a discontinuity.
    expect(liveDelayCorrection({ ...base, trueDelaySec: 24, edgeAgeSec: 8 }).seekTo).not.toBeNull();
  });

  // The gate that came out of the same measurement: the trace held 1.1x on
  // 1.99 s of buffer (one 2 s segment), so every segment boundary was dry.
  it('refuses to catch up while the forward buffer is below the reserve', () => {
    const hungry = { ...base, trueDelaySec: LIVE_DELAY_CEILING_SEC + 4, currentRate: 1.1, msSinceLastRateChange: 60_000 };
    // 1.99 s measured, one segment: no catch-up, and the HOLD does not protect it.
    expect(liveDelayCorrection({ ...hungry, forwardBufferSec: 1.99 })).toEqual({ rate: 1, seekTo: null });
    expect(liveDelayCorrection({ ...hungry, forwardBufferSec: LIVE_DELAY_BUFFER_RESERVE_SEC })).toEqual({ rate: 1.1, seekTo: null });
    // Unknown buffer keeps the timeline-only callers working.
    expect(liveDelayCorrection({ ...hungry, forwardBufferSec: null }).rate).toBe(1.1);
    // ... but "the element reports NOTHING buffered" is a real 0, not unknown:
    // that is the startup window the owner reports, and the gate must bite.
    expect(liveDelayCorrection({ ...hungry, forwardBufferSec: forwardBufferAheadSec([], 25.79) }))
      .toEqual({ rate: 1, seekTo: null });
  });

  it('forwardBufferAheadSec reads the range that contains the playhead', () => {
    const ranges = [{ start: 0, end: 4 }, { start: 40, end: 44.5 }];
    // Inside a range: the distance to ITS end, not the last range's end.
    expect(forwardBufferAheadSec(ranges, 2)).toBe(2);
    expect(forwardBufferAheadSec(ranges, 42)).toBe(2.5);
    // In a hole: 0, which is the dry-playhead state.
    expect(forwardBufferAheadSec(ranges, 20)).toBe(0);
    // An EMPTY range list is a real 0: MEASURED 2026-11-20, the owner's
    // "in 1 second it started buffering" is `buffered.length === 0` right after
    // the placement seek, and mapping it to null let the rate hold 1.1x on
    // nothing (dry `waiting` at t=2 080 ms, ct 26.03, buf 0.04). Only a missing
    // list or a non-finite currentTime is "unknown".
    expect(forwardBufferAheadSec([], 2)).toBe(0);
    expect(forwardBufferAheadSec(null, 2)).toBeNull();
    expect(forwardBufferAheadSec(ranges, Number.NaN)).toBeNull();
  });
});

describe('liveDelayLabel — what the HUD prints', () => {
  // The measured fresh-open sample: playlist 4.66 s stale, playhead 1.70 s
  // behind the published edge → 6.36 s real delay, goal 5 s. The label must
  // say the number IS seconds behind, and must NOT blame the player for the
  // source's hold-back. The aim is `edgeAge + reserve` = 4.66 + 4 = 8.66 s
  // (the reserve is what keeps a segment from ending on a dry playhead —
  // MEASURED 2026-11-20, see LIVE_DELAY_BUFFER_RESERVE_SEC).
  it('inside the reachable aim prints the number and what it measures', () => {
    expect(liveDelayLabel(4.23, LIVE_DELAY_CEILING_SEC)).toBe('4.2s behind');
    // 5.4 s and the measured 6.36 s are both inside the 8.66 s reachable aim...
    expect(liveDelayLabel(5.4, LIVE_DELAY_CEILING_SEC, 4.66)).toBe('5.4s behind');
    expect(liveDelayLabel(6.36, LIVE_DELAY_CEILING_SEC, 4.66)).toBe('6.4s behind');
  });

  it('past the reachable aim names the aim, so the owner knows what we hold to', () => {
    expect(liveDelayLabel(7.94, LIVE_DELAY_CEILING_SEC)).toBe('7.9s behind (aim 5s)');
    // edgeAge 4.66 + the 6 s runway = 10.66 s, printed rounded.
    expect(liveDelayLabel(30.0, LIVE_DELAY_CEILING_SEC, 4.66)).toBe('30.0s behind (aim 11s)');
  });

  it('no measurement prints nothing', () => {
    expect(liveDelayLabel(null, LIVE_DELAY_CEILING_SEC)).toBe('');
  });

  it('the aim is the ceiling raised to the playlist floor plus the runway', () => {
    expect(liveDelayAimSec(5, null)).toBe(5);
    expect(liveDelayAimSec(5, 4.66)).toBeCloseTo(4.66 + LIVE_DELAY_AIM_RESERVE_SEC, 2);
    // With a 6 s runway the floor wins even for a 0.4 s playlist age:
    // max(5, 0.4 + 6) = 6.4. The 5 s ceiling is a FLOOR of the aim, not a cap.
    expect(liveDelayAimSec(5, 0.4)).toBeCloseTo(0.4 + LIVE_DELAY_AIM_RESERVE_SEC, 2);
    expect(liveDelayAimSec(5, 3.5)).toBeCloseTo(3.5 + LIVE_DELAY_AIM_RESERVE_SEC, 2);
    // ... and with no edgeAge measured at all the plain ceiling applies.
    expect(liveDelayAimSec(5, null, 2)).toBe(5);
  });
});

describe('liveStartPlacement — where a fresh live start puts the playhead', () => {
  it('leaves 6 s of REAL buffered media ahead, the depth hls.js itself starts at', () => {
    // hls.js started at the playlist edge minus TARGETDURATION (6 s) while the
    // buffer only had to reach the edge (2 s segments). MEASURED 2026-11-26:
    // the proxy's reload→append span is 2 715-5 421 ms, so a 2 s placement (the
    // old reserve) handed playback 0.04 s of runway by the time it arrived.
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: 10, seekableEnd: 32 })).toBe(26);
    // Not enough buffered media yet: leave the clock alone.
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: 2, seekableEnd: 24 })).toBeNull();
    // Unknown buffer is not permission to seek.
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: null })).toBeNull();
  });

  it('never seeks past the seekable end and skips a pointless jump', () => {
    // 22 + 9 - 6 = 25, inside the seekable end (26.4 - 0.25 = 26.15).
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: 9, seekableEnd: 26.4 })).toBe(25);
    // A thin buffer is not enough runway to spend on a seek.
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: 3.5, seekableEnd: 30 })).toBeNull();
    // A sub-minimum gain is not worth the seek either, whatever the runway.
    expect(liveStartPlacement({ currentTime: 22, forwardBufferSec: 10, seekableEnd: 30, minGainSec: 5 })).toBeNull();
    // A replay-style position (0) is not a live start.
    expect(liveStartPlacement({ currentTime: 0, forwardBufferSec: 10 })).toBeNull();
  });
});

describe('liveDelayHudSec — the number that must stop bouncing', () => {
  it('a single segment publish cannot move the printed value', () => {
    // The owner's report: the raw reading ratchets while a 2 s segment is
    // being fetched and drops in one step on publish. The median holds.
    expect(liveDelayHudSec([6.2, 6.3, 8.4, 6.1, 6.3])).toBe(6.3);
    expect(liveDelayHudSec([8.4, 6.2, 6.3, 6.3, 6.1])).toBe(6.3);
  });

  it('a real drift still moves it — the median is not a freeze', () => {
    // A genuine catch-up moves every sample, so the middle one moves too.
    expect(liveDelayHudSec([4.0, 3.8, 3.6, 3.5, 3.4])).toBe(3.6);
  });

  it('drops non-finite samples instead of poisoning the window', () => {
    expect(liveDelayHudSec([Number.NaN, 5.0, Infinity, 5.2])).toBe(5.0);
    expect(liveDelayHudSec([])).toBeNull();
    expect(liveDelayHudSec([Number.NaN])).toBeNull();
  });

  it('the window the component keeps matches the helper it feeds', () => {
    expect(LIVE_DELAY_HUD_WINDOW).toBeGreaterThanOrEqual(3);
  });
});

describe('liveStartReady — the startup cushion', () => {
  it('refuses to play on the dry runway that stalled the owner', () => {
    // The measured defect: 0.28 s and 0.09 s of forward buffer, rate 1.1,
    // then a dry `waiting`. None of these is a start.
    expect(liveStartReady({ forwardSec: 0, msSinceStart: 200 })).toBe(false);
    expect(liveStartReady({ forwardSec: 0.28, msSinceStart: 400 })).toBe(false);
    expect(liveStartReady({ forwardSec: 0.09, msSinceStart: 600 })).toBe(false);
  });

  it('plays as soon as the cushion is met, at any elapsed time', () => {
    expect(liveStartReady({ forwardSec: LIVE_START_CUSHION_SEC, msSinceStart: 0 })).toBe(true);
    expect(liveStartReady({ forwardSec: 6, msSinceStart: 0 })).toBe(true);
  });

  it('never waits past its ceiling — a spinner forever is worse than a stall', () => {
    expect(liveStartReady({ forwardSec: 0, msSinceStart: LIVE_START_MAX_WAIT_MS - 1 })).toBe(false);
    expect(liveStartReady({ forwardSec: 0, msSinceStart: LIVE_START_MAX_WAIT_MS })).toBe(true);
  });

  it('an unmeasured buffer keeps sampling rather than playing or blocking', () => {
    expect(liveStartReady({ forwardSec: null, msSinceStart: 500 })).toBe(false);
    expect(liveStartReady({ forwardSec: null, msSinceStart: LIVE_START_MAX_WAIT_MS })).toBe(true);
  });
});

describe('liveStartSnap — data buffered but no frame', () => {
  it('snaps into the nearest buffered range instead of idling to the 4 s ceiling', () => {
    // MEASURED 2026-11-26 (`live_no_frame_5s`): rs=1 net=2 paused=false
    // buf=4-8s — media is appended while the playhead sits BEFORE it.
    expect(liveStartSnap({ currentTime: 24.95, buffered: [{ start: 25, end: 25.1 }] })).toBe(25);
    // The nearest range wins, not the biggest one.
    expect(liveStartSnap({ currentTime: 10, buffered: [{ start: 16, end: 18 }, { start: 12, end: 14 }] })).toBe(12);
  });

  it('never snaps backward, into a hole, or into another session', () => {
    expect(liveStartSnap({ currentTime: 25, buffered: [{ start: 25, end: 30 }] })).toBeNull();
    expect(liveStartSnap({ currentTime: 25, buffered: [{ start: 25.0005, end: 30 }] })).toBeNull();
    expect(liveStartSnap({ currentTime: 25, buffered: [{ start: 60, end: 80 }] })).toBeNull();
    expect(liveStartSnap({ currentTime: Number.NaN, buffered: [{ start: 30, end: 40 }] })).toBeNull();
  });
});
