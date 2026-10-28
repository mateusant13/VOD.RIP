import { describe, expect, it } from 'vitest';
import { pickChannelRowVodToWarm } from './previewPlayerUtils';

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
