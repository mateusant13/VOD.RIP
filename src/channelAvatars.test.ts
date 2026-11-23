import { afterEach, describe, expect, it, vi } from 'vitest';
import { chunkChannelAvatars, fetchChannelAvatars } from './channelAvatars';

describe('channelAvatars API helper', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('chunks at 60 and drops duplicate or empty names', () => {
    const names = Array.from({ length: 130 }, (_, i) => `ch${i}`);
    expect(chunkChannelAvatars([...names, 'ch0', '  ', '']).map((c) => c.length)).toEqual([60, 60, 10]);
    expect(chunkChannelAvatars([])).toEqual([]);
  });

  it('calls the route with an encoded comma list and merges items', async () => {
    const urls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        urls.push(url);
        return {
          ok: true,
          json: async () => ({
            items: [{ channel: 'srdogg', avatars: { twitch: 'https://static-cdn.jtvnw.net/a.jpeg' } }],
          }),
        } as unknown as Response;
      }),
    );

    const items = await fetchChannelAvatars(['srdogg', 'xqc']);
    expect(urls).toHaveLength(1);
    expect(urls[0]).toContain('/api/archive/channel-avatars?channels=');
    expect(urls[0]).toContain('srdogg%2Cxqc');
    expect(items).toEqual([
      { channel: 'srdogg', avatars: { twitch: 'https://static-cdn.jtvnw.net/a.jpeg' } },
    ]);
  });
});
