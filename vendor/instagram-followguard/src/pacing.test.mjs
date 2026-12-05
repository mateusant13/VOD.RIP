// IG FollowGuard, human-paced scrolling and list-cap guards.
'use strict';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  MIN_PAGE_DELAY_MS,
  IgApiError,
  fetchAllUsers,
  __setPageDelayMsForTests,
  __setMaxPagesForTests,
  __setFetchTimeoutMsForTests,
  __setTransport,
} from './ig_api.mjs';

test('SLOW floor: inter-page delay stays at or above 2 s', () => {
  assert.ok(
    MIN_PAGE_DELAY_MS >= 2000,
    `MIN_PAGE_DELAY_MS=${MIN_PAGE_DELAY_MS} is below the 2 s anti-bot floor`,
  );
});

test('SLOW floor is behavioral: the fastest randomized inter-page sleep never dips below it', async () => {
  const delays = [];
  const realSetTimeout = globalThis.setTimeout;
  const realRandom = Math.random;
  // Force the worst case deterministically: short-pause branch, minimum factor,
  // zero extra jitter. Before the fix this produced 0.6 * 2500 = 1500 ms.
  const rolls = [0.1, 0, 0];
  // apiFetch also arms one setTimeout per REQUEST (the 20 s fetch deadline).
  // Those timers are not pacing: move the seam to a sentinel and never fire
  // them (a fast response clears them in production too), so `delays` records
  // only real sleeps, the inter-page pacing this test contracts on.
  const FETCH_SENTINEL = 987654;
  __setFetchTimeoutMsForTests(FETCH_SENTINEL);
  globalThis.setTimeout = (fn, ms, ...args) => {
    if (ms !== FETCH_SENTINEL) {
      delays.push(ms);
      fn(...args);
    }
    return 0;
  };
  Math.random = () => (rolls.length ? rolls.shift() : 0);
  let responseN = 0;
  __setTransport(async () => {
    const first = responseN++ === 0;
    return {
      status: 200,
      text: JSON.stringify({
        status: 'ok',
        users: first ? [{ pk: '1', username: 'u1' }] : [],
        ...(first ? { next_max_id: 'next' } : {}),
      }),
    };
  });
  try {
    const out = await fetchAllUsers('followers', '1', { cookieHeader: '', csrftoken: '' });
    assert.equal(out.size, 1);
  } finally {
    globalThis.setTimeout = realSetTimeout;
    Math.random = realRandom;
    __setTransport(null);
  }
  assert.equal(delays.length, 1, 'a two-page walk must pace exactly the page boundary');
  assert.ok(
    delays[0] >= MIN_PAGE_DELAY_MS,
    `fastest randomized gap was ${delays[0]} ms, below the ${MIN_PAGE_DELAY_MS} ms floor`,
  );
});

test('PAGE size cap: 24 users/page, 500 pages maximum', async () => {
  // PAGE_SIZE/MAX_PAGES are module-private. Pin the observable contract:
  // a page asks for 24 users and the hard cap reports cap * 24 accounts.
  const paths = [];
  __setPageDelayMsForTests(0); // keep this test in milliseconds
  __setMaxPagesForTests(2); // drive the cap with a small bound
  __setTransport(async (path) => {
    const seq = paths.push(path);
    return {
      status: 200,
      text: JSON.stringify({
        status: 'ok',
        users: [{ pk: String(seq), username: `u${seq}` }],
        next_max_id: `cursor-${seq}`,
      }),
    };
  });
  let failure;
  try {
    await fetchAllUsers('followers', '1', { cookieHeader: '', csrftoken: '' });
  } catch (err) {
    failure = err;
  } finally {
    __setMaxPagesForTests(null);
    __setPageDelayMsForTests(null);
    __setTransport(null);
  }
  assert.ok(failure instanceof IgApiError, 'exhausting the cap must throw IgApiError');
  assert.equal(failure.code, 'limit');
  assert.match(failure.message, /48 contas/, 'cap message is 2 pages * 24 users');
  assert.match(paths[0], /[?&]count=24(?:&|$)/, 'first request asks for 24 users');

  // MAX_PAGES has no public export; pin the source constant without editing it.
  const source = readFileSync(new URL('./ig_api.mjs', import.meta.url), 'utf8');
  assert.match(source, /const MAX_PAGES = 500\b/);
});
