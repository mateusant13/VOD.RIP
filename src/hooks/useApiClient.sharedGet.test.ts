/**
 * `/api/settings` is 3.25 MB and a cold boot asked for it TWICE (measured
 * 2026-11-01 on the built UI: requests at +2.2 s and +4.1 s, one from the
 * channel hydration and one from the download-folder check), so ~6.5 MB of JSON
 * was parsed on the main thread while the start view was trying to paint.
 *
 * `apiGetShared` is the fix: concurrent callers share one transfer, and the
 * entry is dropped the moment it settles so the next caller still reads fresh
 * data. Both halves are asserted here — a cache that never expires would pass
 * the first assertion and serve stale settings forever.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiGetShared } from './useApiClient';

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('apiGetShared', () => {
  it('two concurrent callers share ONE request, and a later caller refetches', async () => {
    let calls = 0;
    let release: (() => void) | null = null;
    const gate = new Promise<void>((r) => {
      release = r;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        calls += 1;
        await gate;
        return new Response(JSON.stringify({ n: calls }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );

    const first = apiGetShared<{ n: number }>('/api/settings');
    const second = apiGetShared<{ n: number }>('/api/settings');
    release!();
    const [a, b] = await Promise.all([first, second]);

    expect(calls).toBe(1);
    expect(a).toEqual({ n: 1 });
    expect(b).toEqual({ n: 1 });

    // Settled → not cached: a later caller must see the server's new answer.
    const later = await apiGetShared<{ n: number }>('/api/settings');
    expect(calls).toBe(2);
    expect(later).toEqual({ n: 2 });
  });
});
