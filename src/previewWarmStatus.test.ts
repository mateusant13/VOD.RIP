import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  WARM_STATUS_MAX_POLLS,
  WARM_STATUS_MISS_TTL_MS,
  WARM_STATUS_WINDOW_MS,
  __resetWarmStatusGuard,
  prefetchWarmStatusBatch,
  requestWarmStatus,
} from './previewWarmStatus';

/**
 * The 2026-11-26 storm: 2 628 `GET /api/preview/warm/status` in 32 s from one
 * client, immediately before the API's event loop went silent for 160.9 s. The
 * route reads the disk ON the loop, so the client's contract is a bound, not a
 * best effort. These pin the bound, the single-flight property and the stop.
 */
describe('requestWarmStatus — one bounded poll per row', () => {
  const URL_A = 'https://www.youtube.com/watch?v=stormarm01';
  let realFetch: typeof global.fetch;

  beforeEach(() => {
    realFetch = global.fetch;
    __resetWarmStatusGuard();
  });
  afterEach(() => {
    global.fetch = realFetch;
    __resetWarmStatusGuard();
  });

  it('a burst of 50 callers in one tick makes ONE request and never overlaps', async () => {
    let open = 0;
    let maxOpen = 0;
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      open += 1;
      maxOpen = Math.max(maxOpen, open);
      await Promise.resolve();
      open -= 1;
      return new Response(JSON.stringify({ ready: false, session_available: false }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const answers = await Promise.all(
      Array.from({ length: 50 }, () => requestWarmStatus(URL_A, 480)),
    );

    expect(calls).toBe(1);
    expect(maxOpen).toBe(1);
    expect(answers).toHaveLength(50);
    expect(answers.every((a) => a?.ready === false)).toBe(true);
  });

  it('a caller that keeps asking stays under the declared ceiling', async () => {
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      return new Response(JSON.stringify({ ready: false, session_available: false }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    // 50 sequential asks, each awaited: the miss TTL is 2 s, so nothing here is
    // a cache hit — the ceiling is the only thing standing between the client
    // and 50 disk reads.
    for (let i = 0; i < 50; i += 1) await requestWarmStatus(URL_A, 480);

    expect(calls).toBeLessThanOrEqual(WARM_STATUS_MAX_POLLS);
    expect(calls).toBeGreaterThan(0);
  });

  it('the ceiling rolls over with its window', async () => {
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      return new Response(JSON.stringify({ ready: false }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date('2026-11-26T17:16:00.000Z'));
      // Each ask past the miss TTL, so the answer cache never masks the
      // ceiling: 16 asks in ~34 s of the 60 s window cost 8 requests.
      for (let i = 0; i < WARM_STATUS_MAX_POLLS * 2; i += 1) {
        await requestWarmStatus(URL_A, 480);
        vi.setSystemTime(Date.now() + WARM_STATUS_MISS_TTL_MS + 100);
      }
      expect(calls).toBe(WARM_STATUS_MAX_POLLS);
      vi.setSystemTime(Date.now() + WARM_STATUS_WINDOW_MS + 1);
      for (let i = 0; i < WARM_STATUS_MAX_POLLS * 2; i += 1) {
        await requestWarmStatus(URL_A, 480);
        vi.setSystemTime(Date.now() + WARM_STATUS_MISS_TTL_MS + 100);
      }
      expect(calls).toBe(WARM_STATUS_MAX_POLLS * 2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a failure backs off instead of being retried on the next event', async () => {
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      throw new Error('offline');
    }) as typeof global.fetch;

    expect(await requestWarmStatus(URL_A, 480)).toBeNull();
    expect(calls).toBe(1);
    // Inside the failure backoff: no second socket.
    expect(await requestWarmStatus(URL_A, 480)).toBeNull();
    expect(calls).toBe(1);
  });

  it('two heights are two keys, and neither sees a socket storm', async () => {
    const seen: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      seen.push(String(input));
      return new Response(JSON.stringify({ ready: false }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    await Promise.all([
      ...Array.from({ length: 25 }, () => requestWarmStatus(URL_A, 480)),
      ...Array.from({ length: 25 }, () => requestWarmStatus(URL_A, 720)),
    ]);
    expect(seen).toHaveLength(2);
    expect(seen.some((u) => u.includes('prefer_height=480'))).toBe(true);
    expect(seen.some((u) => u.includes('prefer_height=720'))).toBe(true);
  });

  it('a live session is handed to ONE caller; a joiner gets it stripped', async () => {
    const SESSION = { session_id: 's1', master_url: '/api/preview/hls/s1/master.m3u8' };
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      await Promise.resolve();
      return new Response(JSON.stringify({ ready: true, session_available: true, session: SESSION }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const [first, second] = await Promise.all([
      requestWarmStatus(URL_A, 480),
      requestWarmStatus(URL_A, 480),
    ]);
    expect(calls).toBe(1);
    expect(first?.session?.session_id).toBe('s1');
    // Two owners of one server session would make the prefetch's orphan timer
    // delete the session the popup is holding — the joiner takes the POST lane.
    expect(second?.session ?? null).toBeNull();

    // A HIT IS NOT CACHED AS AN ANSWER: the session it carried already has an
    // owner, so the next ask makes its own (bounded) request instead of handing
    // a later click a session-less body that would push it onto the POST lane.
    const later = await requestWarmStatus(URL_A, 480);
    expect(calls).toBe(2);
    expect(later?.session?.session_id).toBe('s1');
  });
});

describe('prefetchWarmStatusBatch — one request for a whole wave', () => {
  let realFetch: typeof global.fetch;
  beforeEach(() => { realFetch = global.fetch; __resetWarmStatusGuard(); });
  afterEach(() => { global.fetch = realFetch; __resetWarmStatusGuard(); });

  it('answers every distinct row from ONE POST, minting nothing', async () => {
    const calls: Array<{ url: string; body: { urls: string[]; prefer_height: number } }> = [];
    global.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), body: JSON.parse(String(init?.body)) });
      return new Response(JSON.stringify({
        rows: [
          { url: 'https://www.youtube.com/watch?v=b1', status: { ready: true, session_available: true } },
          { url: 'https://www.youtube.com/watch?v=b2', status: { ready: false, session_available: false } },
        ],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof global.fetch;

    const answers = await prefetchWarmStatusBatch(
      ['https://www.youtube.com/watch?v=b1', 'https://www.youtube.com/watch?v=b1', ' https://www.youtube.com/watch?v=b2 '],
      480,
    );

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/api/preview/warm/status/batch');
    expect(calls[0].body.urls).toEqual([
      'https://www.youtube.com/watch?v=b1',
      'https://www.youtube.com/watch?v=b2',
    ]);
    expect(answers.size).toBe(2);
    expect(answers.get('https://www.youtube.com/watch?v=b1')?.session_available).toBe(true);
  });

  it('two identical batches in one tick share ONE request', async () => {
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      await Promise.resolve();
      return new Response(JSON.stringify({ rows: [] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof global.fetch;

    const rows = ['https://www.youtube.com/watch?v=d1', 'https://www.youtube.com/watch?v=d2'];
    const [a, b] = await Promise.all([
      prefetchWarmStatusBatch(rows, 480),
      prefetchWarmStatusBatch([...rows].reverse(), 480),
    ]);
    expect(calls).toBe(1);
    expect(a.size).toBe(0);
    expect(b.size).toBe(0);
  });

  it('a repeated panel selection reuses the completed status batch', async () => {
    let calls = 0;
    global.fetch = (async () => {
      calls += 1;
      return new Response(JSON.stringify({ rows: [
        { url: 'https://www.twitch.tv/videos/9', status: { session_available: false } },
      ] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof global.fetch;
    const rows = ['https://www.twitch.tv/videos/9'];
    await prefetchWarmStatusBatch(rows, 360);
    await prefetchWarmStatusBatch(rows, 360);
    expect(calls).toBe(1);
  });

  it('an empty list costs no request at all', async () => {
    let calls = 0;
    global.fetch = (async () => { calls += 1; return new Response('{}'); }) as typeof global.fetch;
    expect((await prefetchWarmStatusBatch([], 480)).size).toBe(0);
    expect(calls).toBe(0);
  });
});
