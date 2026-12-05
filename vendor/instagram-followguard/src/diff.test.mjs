// IG FollowGuard, unit tests for the follow-diff + event logic (pure, no chrome).
'use strict';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { diffAndRecord, mergeEvents, detectNewFollowers, applyManualUnfollow, applyFriendshipAction, HISTORY_MAX } from './diff.mjs';

const meta = (pk, name = '') => ({ pk: String(pk), username: 'u', full_name: name, is_private: false, is_verified: false, profile_pic_url: '' });
const map = (o) => new Map(Object.entries(o));

// 5 users remain in `next` with the oldest stamps (1), 29 candidates exercise
// the lastFollowedAt/firstFollowedAt/unfollowedAt fallback chain (stamps 10..38),
// then a lexicographic tie at stamp 39 sits on the eviction boundary.
const buildOverflow = () => {
  const present = ['keepA', 'keepB', 'keepC', 'keepD', 'keepE'];
  const history = {};
  for (const u of present) {
    history[u] = { pk: u, firstFollowedAt: 1, lastFollowedAt: 1, unfollowCount: 3 };
  }
  for (let i = 0; i < 29; i += 1) {
    const u = `old${String(i).padStart(2, '0')}`;
    const stamp = 10 + i;
    if (i % 3 === 0) history[u] = { lastFollowedAt: stamp };
    else if (i % 3 === 1) history[u] = { firstFollowedAt: stamp };
    else history[u] = { unfollowedAt: stamp };
  }
  history.aaaTie = { lastFollowedAt: 39 };
  history.zzzTie = { firstFollowedAt: 39 };
  const fillerCount = HISTORY_MAX + 30 - Object.keys(history).length; // 9994
  for (let i = 0; i < fillerCount; i += 1) {
    history[`fill${String(i).padStart(5, '0')}`] = { lastFollowedAt: 100 + i, firstFollowedAt: 1, unfollowCount: 7 };
  }
  const next = map(Object.fromEntries(present.map((u) => [u, meta(u)])));
  return { present, history, next };
};

test('first sync baseline: no events, history seeded', () => {
  const prev = {};
  const next = map({ a: meta(1), b: meta(2) });
  const { events, newHistory } = diffAndRecord(prev, next, map({ a: meta(1), b: meta(2) }), {}, 1000);
  assert.equal(events.length, 0);
  assert.equal(newHistory.a.firstFollowedAt, 1000);
  assert.equal(newHistory.a.unfollowedAt, null);
});

test('unfollow detected with stillFollowing flag', () => {
  const prev = { a: meta(1), b: meta(2), c: meta(3) };
  const next = map({ b: meta(2) });
  const following = map({ a: meta(1), b: meta(2) }); // user still follows a, unfollowed c
  const { events, newHistory } = diffAndRecord(prev, next, following, {}, 2000);
  assert.equal(events.length, 2);
  const a = events.find((e) => e.username === 'a');
  const c = events.find((e) => e.username === 'c');
  assert.equal(a.stillFollowing, true, 'we still follow a -> notifiable');
  assert.equal(c.stillFollowing, false, 'we no longer follow c -> not notified');
  assert.equal(a.detectedAt, 2000);
  assert.equal(newHistory.a.unfollowedAt, 2000);
  assert.equal(newHistory.a.unfollowCount, 1);
  assert.equal(newHistory.c.unfollowCount, 1);
});

test('idempotence: identical snapshots produce no events', () => {
  const prev = { a: meta(1), b: meta(2) };
  const next = map({ a: meta(1), b: meta(2) });
  const { events } = diffAndRecord(prev, next, map({ a: meta(1), b: meta(2) }), {}, 3000);
  assert.equal(events.length, 0);
});

test('re-follow after unfollow resets unfollowedAt, counts accumulate', () => {
  let history = {};
  const snap1 = { a: meta(1) };
  const r1 = diffAndRecord(snap1, map({}), map({ a: meta(1) }), history, 1000); // a leaves
  history = r1.newHistory;
  assert.equal(history.a.unfollowCount, 1);
  const r2 = diffAndRecord({}, map({ a: meta(1) }), map({ a: meta(1) }), history, 2000); // a returns
  history = r2.newHistory;
  assert.equal(history.a.unfollowedAt, null, 'unfollowedAt cleared on re-follow');
  assert.equal(history.a.unfollowCount, 1, 'count preserved, not reset');
  assert.equal(history.a.firstFollowedAt, 2000, 'first recorded follow is the re-follow');
  const r3 = diffAndRecord({ a: meta(1) }, map({}), map({ a: meta(1) }), history, 3000); // a leaves again
  assert.equal(r3.newHistory.a.unfollowCount, 2);
  assert.equal(r3.newHistory.a.unfollowedAt, 3000);
});

test('mergeEvents caps at 100, newest first', () => {
  const stored = Array.from({ length: 100 }, (_, i) => ({ username: `old${i}`, detectedAt: 99 - i }));
  const fresh = Array.from({ length: 12 }, (_, i) => ({ username: `new${i}`, detectedAt: 1000 + i }));
  const merged = mergeEvents(fresh, stored, 100);
  assert.equal(merged.length, 100);
  assert.equal(merged[0].username, 'new11', 'newest first');
  assert.equal(merged[99].username, 'old87', 'oldest kept is the 88th stored (12 oldest dropped)');
  assert.ok(fresh.every((f) => merged.some((m) => m.username === f.username)), 'all fresh events kept');
  assert.ok(merged.every((e, i) => i === 0 || merged[i - 1].detectedAt >= e.detectedAt), 'sorted desc');
});

test('mergeEvents empty stored keeps fresh', () => {
  const merged = mergeEvents([{ username: 'a' }], [], 100);
  assert.equal(merged.length, 1);
  assert.equal(merged[0].username, 'a');
});

test('detectNewFollowers empty prev snapshot returns none (baseline)', () => {
  const next = map({ a: meta(1), b: meta(2) });
  assert.equal(detectNewFollowers({}, next, 1000).length, 0);
});

test('detectNewFollowers finds accounts absent from previous snapshot', () => {
  const prev = { a: meta(1) };
  const next = map({ a: meta(1), b: meta(2), c: meta(3) });
  const found = detectNewFollowers(prev, next, 5000);
  assert.equal(found.length, 2);
  assert.deepEqual(found.map((e) => e.username).sort(), ['b', 'c']);
  assert.equal(found[0].detectedAt, 5000);
});


test('applyManualUnfollow removes by pk and recomputes not-following-back', () => {
  const following = { a: { pk: '1', username: 'a' }, b: { pk: '2', username: 'b' } };
  const followers = { c: { pk: '3', username: 'c' } };
  const r = applyManualUnfollow(following, followers, { pk: '2' });
  assert.equal(r.removedUsername, 'b');
  assert.equal(r.followingCount, 1);
  assert.equal(r.notFollowingBackCount, 1);
});

test('applyFriendshipAction follow with unknown pk (synthetic key) is skipped', () => {
  // pk 9 is in no store: the resolved key would be the synthetic `id9`,
  // creating a phantom row the dashboard can never reconcile. Must be null.
  const r = applyFriendshipAction('follow', {}, { c: { pk: '3', username: 'c' } }, {}, { pk: '9' }, 1000);
  assert.equal(r, null);
});

test('applyFriendshipAction follow with known username adds to following', () => {
  const r = applyFriendshipAction('follow', {}, { c: { pk: '3', username: 'c' } }, {}, { pk: '9', username: 'newfella' }, 1000);
  assert.ok(r);
  assert.equal(r.followingCount, 1);
  assert.equal(r.followingObj.newfella.pk, '9');
});

test('applyFriendshipAction remove_follower drops from followers', () => {
  const followers = { bob: { pk: '2', username: 'bob' } };
  const r = applyFriendshipAction('remove_follower', {}, followers, {}, { pk: '2' }, 2000);
  assert.ok(r);
  assert.equal(r.followersCount, 0);
  assert.equal(r.username, 'bob');
});

test('applyFriendshipAction approve with unknown pk (synthetic key) is skipped', () => {
  const r = applyFriendshipAction('approve', {}, {}, {}, { pk: '7' }, 3000);
  assert.equal(r, null);
});

test('applyFriendshipAction approve with known username adds new follower event', () => {
  const r = applyFriendshipAction('approve', {}, {}, {}, { pk: '7', username: 'fan7' }, 3000);
  assert.ok(r);
  assert.equal(r.followersCount, 1);
  assert.equal(r.newFollowers.length, 1);
  assert.equal(r.newFollowers[0].pk, '7');
});

test('applyFriendshipAction block removes from both lists', () => {
  const following = { ann: { pk: '1', username: 'ann' } };
  const followers = { ann: { pk: '1', username: 'ann' } };
  const r = applyFriendshipAction('block', following, followers, {}, { pk: '1' }, 4000);
  assert.ok(r);
  assert.equal(r.followingCount, 0);
  assert.equal(r.followersCount, 0);
});

test('diffAndRecord prunes over-cap history: oldest non-present evicted, next users kept', () => {
  const { present, history, next } = buildOverflow();
  const before = JSON.parse(JSON.stringify(history));
  assert.equal(Object.keys(history).length, HISTORY_MAX + 30, 'overflow input');
  const { newHistory } = diffAndRecord({}, next, new Map(), history, 2);
  assert.equal(Object.keys(history).length, HISTORY_MAX + 30, 'input length untouched');
  assert.deepEqual(history, before, 'input history untouched (pure)');
  assert.equal(Object.keys(newHistory).length, HISTORY_MAX, 'history capped at HISTORY_MAX');
  for (const u of present) {
    assert.ok(u in newHistory, `${u} survives even though its stamp is the oldest`);
    assert.equal(newHistory[u].unfollowCount, 3, 'survivor unfollowCount kept');
    assert.equal(newHistory[u].firstFollowedAt, 1, 'survivor firstFollowedAt kept');
  }
  for (let i = 0; i < 29; i += 1) {
    const u = `old${String(i).padStart(2, '0')}`;
    assert.ok(!(u in newHistory), `${u} evicted (stamp ${10 + i})`);
  }
  assert.ok(!('aaaTie' in newHistory), 'boundary tie broken by username: aaaTie evicted');
  assert.ok('zzzTie' in newHistory, 'boundary tie broken by username: zzzTie kept');
  assert.equal(newHistory.zzzTie.firstFollowedAt, 39, 'kept tie retains its data');
  assert.equal(newHistory.fill00000.unfollowCount, 7, 'newer survivor metadata preserved');
});

test('RED arm: removing the prune makes the cap assertion fail', async () => {
  const source = readFileSync(new URL('./diff.mjs', import.meta.url), 'utf8');
  const mutated = source.replace(/\/\* HISTORY_PRUNE_START \*\/[\s\S]*?\/\* HISTORY_PRUNE_END \*\//, '');
  assert.notEqual(mutated, source, 'prune block located in diff.mjs');
  const { diffAndRecord: unpruned, HISTORY_MAX: cap } = await import(
    `data:text/javascript;base64,${Buffer.from(mutated).toString('base64')}`
  );
  assert.equal(cap, 10000);
  const { history, next } = buildOverflow();
  const { newHistory } = unpruned({}, next, new Map(), history, 2);
  const size = Object.keys(newHistory).length;
  assert.equal(size, HISTORY_MAX + 30, 'unpruned keeps every entry');
  assert.ok(size > HISTORY_MAX, 'cap assertion from previous test fails without prune');
});
