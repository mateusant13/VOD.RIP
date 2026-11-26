import { waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  channelAvatarKey,
  chunkChannelAvatars,
  fetchChannelAvatars,
  getChannelAvatarState,
  forgetChannelAvatars,
  invalidateChannelAvatars,
  requestChannelAvatar,
  resetChannelAvatarStore,
} from './channelAvatars';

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

  it('sends canonical keys for handles, display names and YouTube refs', () => {
    expect(channelAvatarKey('@CellbitLives')).toBe('cellbitlives');
    expect(channelAvatarKey('cellbit / cellbitlives')).toBe('cellbit');
    expect(channelAvatarKey('https://www.youtube.com/@CellbitLives/videos')).toBe('cellbitlives');
    expect(chunkChannelAvatars([
      '@CellbitLives', 'cellbitlives', 'https://www.youtube.com/@cellbitlives',
    ])).toEqual([['cellbitlives']]);
  });
});

describe('avatar invalidation on a slug edit', () => {
  const OLD_TW = 'https://static-cdn.jtvnw.net/old-necrosow.jpeg';
  const NEW_TW = 'https://static-cdn.jtvnw.net/new-necros.jpeg';

  beforeEach(() => resetChannelAvatarStore());
  afterEach(() => vi.unstubAllGlobals());

  it('drops the old handle key and re-fetches the new slug', async () => {
    let requests = 0;
    const fetchMock = vi.fn(async (_url: string) => {
      requests += 1;
      return {
        ok: true,
        json: async () => ({
          items: requests === 1
            ? [{ channel: 'necrosow', avatars: { twitch: OLD_TW } }]
            : [{ channel: 'necros', avatars: { twitch: NEW_TW } }],
        }),
      } as unknown as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    requestChannelAvatar('necrosow');
    await waitFor(() => expect(getChannelAvatarState('necrosow')?.avatars?.twitch).toBe(OLD_TW));

    invalidateChannelAvatars(['necrosow', 'necros']);
    expect(getChannelAvatarState('necrosow')).toBeUndefined();
    await waitFor(() => expect(getChannelAvatarState('necros')?.avatars?.twitch).toBe(NEW_TW));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toContain('necros');
    // The replaced photo is never served from the old key again.
    expect(getChannelAvatarState('necrosow')?.avatars ?? null).toBeNull();
  });

  it('an in-flight GET for the old slug cannot republish its URL', async () => {
    // Executor form — tsconfig lib predates ES2024 Promise.withResolvers.
    const resolvers: ((value: unknown) => void)[] = [];
    vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => { resolvers.push(resolve); })));

    requestChannelAvatar('necrosow');
    await waitFor(() => expect(resolvers.length).toBe(1));
    invalidateChannelAvatars(['necrosow']);
    await waitFor(() => expect(resolvers.length).toBe(2));

    resolvers[0]({
      ok: true,
      json: async () => ({ items: [{ channel: 'necrosow', avatars: { twitch: OLD_TW } }] }),
    });
    await Promise.resolve();
    await Promise.resolve();
    // The re-request is still pending; the stale answer must not settle it.
    expect(getChannelAvatarState('necrosow')).toEqual({ avatars: null, status: 'pending' });

    resolvers[1]({ ok: true, json: async () => ({ items: [] }) });
    await waitFor(() => expect(getChannelAvatarState('necrosow')?.status).toBe('settled'));
    expect(getChannelAvatarState('necrosow')?.avatars).toBeNull();
  });

  it('a slug edit drops the DB row and re-keys the client store', async () => {
    const calls: { method: string; url: string }[] = [];
    let deleted = false;
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      calls.push({ method, url: String(url) });
      if (method === 'DELETE') {
        deleted = true;
        return { ok: true, json: async () => ({ removed: 1 }) } as unknown as Response;
      }
      const items: { channel: string; avatars: Record<string, string> }[] = [];
      if (String(url).includes('necros')) items.push({ channel: 'necros', avatars: { twitch: NEW_TW } });
      if (!deleted && String(url).includes('necrosow')) items.push({ channel: 'necrosow', avatars: { twitch: OLD_TW } });
      return { ok: true, json: async () => ({ items }) } as unknown as Response;
    }));

    requestChannelAvatar('necrosow');
    await waitFor(() => expect(getChannelAvatarState('necrosow')?.avatars?.twitch).toBe(OLD_TW));

    await forgetChannelAvatars(['necrosow', 'necros'], 'twitch');
    expect(calls.filter((c) => c.method === 'DELETE')).toHaveLength(1);
    expect(calls[0].url).toContain('/api/archive/channel-avatars');
    await waitFor(() => expect(getChannelAvatarState('necros')?.avatars?.twitch).toBe(NEW_TW));
    expect(getChannelAvatarState('necrosow')?.avatars).toBeNull();
  });
});
