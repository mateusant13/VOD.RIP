import { describe, expect, it } from 'vitest';
import { LIVE_PREFETCH_TTL_MS, livePrefetchKey, livePrefetchUsable } from './livePrefetch';

/**
 * The warm map's key decides whether a click JOINS a warm or pays a fresh
 * create. Measured 2026-11-23 on the built UI: the strip issued 50 creates in
 * 90 s idle because every live-status poll rotated the signed token in the
 * master URL, and a click on a tile warmed seconds earlier still paid a 16 s
 * create for the same channel.
 */
describe('livePrefetchKey', () => {
  it('is identical across a token rotation', () => {
    const a = 'https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?token=abc&expire=1&sig=zz';
    const b = 'https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?token=def&expire=2&sig=yy';
    expect(livePrefetchKey(a)).toBe(livePrefetchKey(b));
  });

  it('separates two channels on the same host and two platforms for one name', () => {
    expect(livePrefetchKey('https://usher.ttvnw.net/api/channel/hls/a.m3u8?token=1')).not.toBe(
      livePrefetchKey('https://usher.ttvnw.net/api/channel/hls/b.m3u8?token=1'),
    );
    expect(livePrefetchKey('https://kick.com/cellbit')).not.toBe(
      livePrefetchKey('https://www.youtube.com/watch?v=cellbit'),
    );
  });

  it('keeps the YouTube manifest video id in the key', () => {
    const a = 'https://manifest.googlevideo.com/api/manifest/hls_variant/id/ABC123.1/itag/0/lsparams/x?expire=1';
    const b = 'https://manifest.googlevideo.com/api/manifest/hls_variant/id/ABC123.1/itag/0/lsparams/x?expire=2';
    const c = 'https://manifest.googlevideo.com/api/manifest/hls_variant/id/ZZZ999.1/itag/0/lsparams/x?expire=1';
    expect(livePrefetchKey(a)).toBe(livePrefetchKey(b));
    expect(livePrefetchKey(a)).not.toBe(livePrefetchKey(c));
  });

  it('passes a non-URL fallback through unchanged', () => {
    expect(livePrefetchKey('not a url')).toBe('not a url');
  });
});

describe('livePrefetchUsable', () => {
  const now = 1_000_000;

  it('accepts a young entry and rejects one past the TTL', () => {
    expect(livePrefetchUsable({ value: null as never, at: now - 1_000 }, now)).toBe(true);
    expect(livePrefetchUsable({ value: null as never, at: now - LIVE_PREFETCH_TTL_MS - 1 }, now)).toBe(false);
    expect(livePrefetchUsable(undefined, now)).toBe(false);
  });
});
