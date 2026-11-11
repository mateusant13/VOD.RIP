/**
 * The channel list's LIST CACHES live in their own key, written on a timer.
 *
 * WHY (measured 2026-11-11 in the owner's own Chrome, 45 saved channels):
 * `vodrip_saved_channels` was 3 767 366 bytes, and `localStorage.setItem` of it
 * costs **328 ms of blocked main thread**; boot's `JSON.parse` of the same
 * payload costs 37 ms. `persistChannels` runs from a `useEffect` on every change
 * of the channel list, and every channel-list fetch writes its videos into that
 * list, so the whole 3.7 MB was rewritten repeatedly during startup.
 *
 * Contract this file pins:
 *   1. the boot key holds identity rows only (no `vodVideos` / `clipVideos`);
 *   2. the caches survive a restart through their own key;
 *   3. an unchanged cache is not written at all;
 *   4. a row's own list wins over the cached copy when both exist.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CHANNEL_VIDEO_CACHE_KEY,
  CHANNELS_STORAGE_KEY,
  flushChannelVideoCacheNow,
  loadSavedChannels,
  persistChannels,
} from './channelUtils';
import type { ChannelVideo, SavedChannel } from './types';

const video = (id: string, title = 'a stream title'): ChannelVideo => ({
  id,
  url: `https://www.twitch.tv/videos/${id}`,
  title,
  platform: 'Twitch',
} as unknown as ChannelVideo);

const channel = (id: string, vodVideos: ChannelVideo[] = [video(`${id}-1`)]): SavedChannel => ({
  id,
  displayName: `Channel ${id}`,
  kickSlug: '',
  twitchSlug: id,
  youtubeSlug: '',
  vodVideos,
  clipVideos: [],
  updatedAt: '2026-11-11T00:00:00Z',
} as unknown as SavedChannel);

describe('persistChannels: identity rows in the boot key, caches in their own', () => {
  beforeEach(() => {
    // module-level timer state survives between tests: drop any pending write
    // from the previous case BEFORE clearing storage, or the next timer never
    // arms (videoCacheTimer !== null) and a fake-timer advance writes nothing.
    flushChannelVideoCacheNow();
    localStorage.clear();
  });

  it('keeps the video lists OUT of the boot payload', () => {
    persistChannels([channel('a'), channel('b')]);
    const raw = localStorage.getItem(CHANNELS_STORAGE_KEY) || '';
    const rows = JSON.parse(raw);
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      expect(row).not.toHaveProperty('vodVideos');
      expect(row).not.toHaveProperty('clipVideos');
    }
    // and the payload is small enough that its write is not a stall
    expect(raw.length).toBeLessThan(2000);
  });

  it('writes the caches to their own key on the timer, and reload restores them', () => {
    vi.useFakeTimers();
    try {
      persistChannels([channel('a', [video('1', 'first')])]);
      expect(localStorage.getItem(CHANNEL_VIDEO_CACHE_KEY)).toBeNull();
      vi.advanceTimersByTime(2100);
    } finally {
      vi.useRealTimers();
    }
    const cacheRaw = localStorage.getItem(CHANNEL_VIDEO_CACHE_KEY) || '';
    expect(cacheRaw).toContain('first');
    const loaded = loadSavedChannels();
    expect(loaded).toHaveLength(1);
    expect(loaded[0].vodVideos.map((v) => v.title)).toEqual(['first']);
  });

  it('does not rewrite an unchanged cache (a tick that only moves updatedAt costs nothing)', () => {
    vi.useFakeTimers();
    try {
      persistChannels([channel('a', [video('1', 'first')])]);
      vi.advanceTimersByTime(2100);
      const key = CHANNEL_VIDEO_CACHE_KEY;
      const setItem = vi.spyOn(Storage.prototype, 'setItem');
      persistChannels([channel('a', [video('1', 'first')])]);
      vi.advanceTimersByTime(2100);
      const cacheWrites = setItem.mock.calls.filter(([k]) => k === key);
      expect(cacheWrites).toHaveLength(0);
      setItem.mockRestore();
    } finally {
      vi.useRealTimers();
    }
  });

  it("the row's own list wins over the cached copy", () => {
    vi.useFakeTimers();
    try {
      persistChannels([channel('a', [video('1', 'cached')])]);
      vi.advanceTimersByTime(2100);
    } finally {
      vi.useRealTimers();
    }
    // a stale boot row (no lists) + cache, then a row that already HAS a list
    localStorage.setItem(
      CHANNELS_STORAGE_KEY,
      JSON.stringify([
        { id: 'a', displayName: 'A', kickSlug: '', twitchSlug: 'a', youtubeSlug: '', updatedAt: 'x' },
        { id: 'b', displayName: 'B', kickSlug: '', twitchSlug: 'b', youtubeSlug: '', updatedAt: 'x',
          vodVideos: [video('fresh', 'fresh')] },
      ]),
    );
    const loaded = loadSavedChannels();
    const a = loaded.find((c) => c.id === 'a');
    const b = loaded.find((c) => c.id === 'b');
    expect(a?.vodVideos.map((v) => v.title)).toEqual(['cached']);
    expect(b?.vodVideos.map((v) => v.title)).toEqual(['fresh']);
  });

  it('flushChannelVideoCacheNow writes immediately (used when the tab is going away)', () => {
    persistChannels([channel('a', [video('1', 'now')])]);
    flushChannelVideoCacheNow();
    expect(localStorage.getItem(CHANNEL_VIDEO_CACHE_KEY) || '').toContain('now');
  });
});
