import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  __resetWarmChannelRowVodMisses,
  pickChannelRowVodToWarm,
  warmChannelRowVod,
} from './previewPlayerUtils';
import { warmChannelRowVodMisses } from './previewPlayerUtils';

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
