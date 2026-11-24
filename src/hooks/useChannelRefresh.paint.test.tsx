/** A fast platform's rows must paint while a slow platform is still pending.
 *
 * Regression 2026-11-24 (`cellbitlives`): the VOD branch used to await
 * Promise.all of Kick/Twitch/YouTube before its single state merge, so the
 * newest row from a warm source waited for the slowest crawl.
 */
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChannelVideo, SavedChannel } from '../types';
import { useChannelRefresh } from './useChannelRefresh';

vi.mock('./useApiClient', () => ({ apiGet: vi.fn() }));
import { apiGet } from './useApiClient';

const mockedGet = vi.mocked(apiGet);

function video(id: string, platform: string, created_at: string): ChannelVideo {
  return {
    id, platform, created_at, title: id,
    duration: null, views: null, thumbnail_url: null,
    url: `https://example.test/${id}`, channel: 'cellbitlives',
  };
}

const channel: SavedChannel = {
  id: 'ch1',
  displayName: 'cellbitlives',
  kickSlug: 'cellbitlives',
  twitchSlug: '',
  youtubeSlug: 'cellbitlives',
  vodVideos: [],
  clipVideos: [],
  updatedAt: '',
};

function response(videos: ChannelVideo[]) {
  return {
    videos,
    channel: 'cellbitlives',
    platforms: [],
    content: 'vods' as const,
    days: 0,
    per_platform_errors: {},
    refreshing: false,
    has_more: false,
    page: 1,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('progressive VOD paint', () => {
  it('paints a fast platform before the slow one settles', async () => {
    let releaseSlow!: (value: unknown) => void;
    const slowAnswer = new Promise((resolve) => { releaseSlow = resolve; });
    const kickRow = video('kick-new', 'Kick', '2026-11-20T00:00:00Z');
    const youtubeRow = video('youtube-new', 'YouTube', '2026-11-24T00:00:00Z');

    mockedGet.mockImplementation(async (url: string) => {
      if (url.includes('platforms=Kick')) return response([kickRow]) as never;
      if (url.includes('platforms=YouTube')) return slowAnswer as never;
      throw new Error(`unexpected url ${url}`);
    });

    let saved: SavedChannel[] = [{ ...channel }];
    const savedChannelsRef = { current: saved };
    const updateChannel = (id: string, patch: Partial<SavedChannel>) => {
      saved = saved.map((c) => (c.id === id ? { ...c, ...patch } : c));
      savedChannelsRef.current = saved;
    };
    const { result } = renderHook(() => useChannelRefresh({
      savedChannelsRef,
      updateChannel,
      channelContentFilter: 'vods',
      clipRangeDays: 0,
      clipSort: 'date',
      resetChannelListPaging: vi.fn(),
    }));

    let settled = false;
    const task = result.current.refreshChannel('ch1', channel, 'vods').then(() => { settled = true; });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    // The fast source is on screen, but the flight is still open: no loading:false.
    expect(savedChannelsRef.current[0].vodVideos?.map((v) => v.id)).toEqual(['kick-new']);
    expect(savedChannelsRef.current[0].loading).toBe(true);
    expect(result.current.isChannelRefreshInFlight('ch1', 'vods')).toBe(true);
    expect(settled).toBe(false);

    await act(async () => {
      releaseSlow(response([youtubeRow]));
      await task;
    });

    expect(savedChannelsRef.current[0].vodVideos?.map((v) => v.id)).toEqual(['youtube-new', 'kick-new']);
    expect(savedChannelsRef.current[0].loading).toBe(false);
    expect(settled).toBe(true);
    expect(result.current.isChannelRefreshInFlight('ch1', 'vods')).toBe(false);
  });
});
