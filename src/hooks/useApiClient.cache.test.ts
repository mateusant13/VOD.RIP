/**
 * Content-keyed GET de-duplication: one transfer per distinct answer.
 *
 * The negative arm matters as much as the positive one — a cache that ignores
 * the query string would answer `/api/channel/outcome-parks?platform=twitch`
 * with Kick's rows and silently drop a platform's entries.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiGet, apiPost, clearGetCache } from './useApiClient';

function mockJson(handler: (url: string, init?: RequestInit) => unknown) {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    return new Response(JSON.stringify(handler(url, init)), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }));
  return calls;
}

afterEach(() => {
  clearGetCache();
  vi.unstubAllGlobals();
});

describe('content-keyed GET cache', () => {
  it('coalesces concurrent callers and reuses the settled answer', async () => {
    const calls = mockJson((url) => ({ path: url, n: calls.length + 1 }));
    const [a, b] = await Promise.all([
      apiGet<{ n: number }>('/api/settings'),
      apiGet<{ n: number }>('/api/settings'),
    ]);
    expect(calls).toHaveLength(1);
    expect(a).toEqual(b);

    // Sequential caller inside the window reads the SAME settled answer.
    const c = await apiGet<{ n: number }>('/api/settings');
    expect(c).toEqual(a);
    expect(calls).toHaveLength(1);
  });

  it('changing an answer-changing input MISSES the cache', async () => {
    const calls = mockJson((url) => ({ path: url }));
    const kick = await apiGet<{ path: string }>('/api/channel/outcome-parks?platform=kick');
    const twitch = await apiGet<{ path: string }>('/api/channel/outcome-parks?platform=twitch');

    expect(kick.path).toContain('platform=kick');
    expect(twitch.path).toContain('platform=twitch');
    expect(calls).toHaveLength(2);

    // Same input again is a hit — the key is the full URL, not a prefix.
    const again = await apiGet<{ path: string }>('/api/channel/outcome-parks?platform=kick');
    expect(again).toEqual(kick);
    expect(calls).toHaveLength(2);
  });

  it('a successful mutation invalidates the answers it can change', async () => {
    let getCount = 0;
    const calls = mockJson((_url, init) => init?.method ? { ok: true } : { n: ++getCount });
    const before = await apiGet<{ n: number }>('/api/settings');
    await apiPost('/api/settings', { ui_language: 'en' });
    const after = await apiGet<{ n: number }>('/api/settings');

    expect(after.n).toBe(before.n + 1);
    expect(calls.map((c) => c.init?.method ?? 'GET')).toEqual(['GET', 'POST', 'GET']);
  });

  it('a caller-supplied signal never joins another caller’s transfer', async () => {
    const calls = mockJson(() => ({ ok: true }));
    const controller = new AbortController();
    const [a, b] = await Promise.all([
      apiGet('/api/downloads', { signal: controller.signal }),
      apiGet('/api/downloads'),
    ]);
    expect(a).toEqual({ ok: true });
    expect(b).toEqual({ ok: true });
    // A signal-bound request is intentionally independent: aborting it must
    // not be able to cancel the other caller's fetch.
    expect(calls).toHaveLength(2);
  });
});
