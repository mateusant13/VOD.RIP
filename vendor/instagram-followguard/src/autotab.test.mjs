// IG FollowGuard, automatic vs manual tab-opening policy.
// Drives the real background module through sync(); no mock theater.
'use strict';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const BG_URL = pathToFileURL(join(HERE, 'background.js')).href;
const VERSION = '1.0.0';

function chromeStub(store = {}) {
  const calls = { create: [], alarms: [], tabMessages: [], onMessage: null };
  globalThis.chrome = {
    alarms: {
      clear: async () => {},
      create: async (name) => { calls.alarms.push(name); },
      onAlarm: { addListener() {} },
    },
    storage: {
      onChanged: { addListener() {} },
      local: {
        get: async (keys) => {
          if (keys == null) return { ...store };
          if (typeof keys === 'string') return { [keys]: store[keys] };
          const out = {};
          for (const k of keys) if (k in store) out[k] = store[k];
          return out;
        },
        set: async (obj) => { Object.assign(store, obj); },
        remove: async (keys) => {
          for (const k of (Array.isArray(keys) ? keys : [keys])) delete store[k];
        },
      },
    },
    runtime: {
      id: 'test-extension',
      getURL: (p) => `chrome-extension://test/${p}`,
      getManifest: () => ({ version: VERSION }),
      onInstalled: { addListener() {} },
      onStartup: { addListener() {} },
      onMessage: { addListener(fn) { calls.onMessage = fn; } },
    },
    cookies: { getAll: async () => [] }, // no session: sync stops before any IG request
    notifications: { create: async () => {}, clear: async () => {}, onClicked: { addListener() {} } },
    tabs: {
      create: async (info) => { calls.create.push(info); return { id: 101 + calls.create.length }; },
      query: async () => [], // no live proxy tab in both arms
      sendMessage: async (_tabId, msg) => {
        calls.tabMessages.push({ tabId: _tabId, msg });
        if (msg && msg.igf === 'ping') return { pong: true, version: VERSION };
        return { ok: false, error: 'timeout' };
      },
      update: async () => {},
      get: async () => { throw new Error('gone'); },
      remove: async () => {},
    },
  };
  globalThis.document = {
    getElementById: () => ({
      onclick: null,
      addEventListener() {},
      textContent: '',
      style: {},
      classList: { add() {}, remove() {}, toggle() {} },
    }),
    addEventListener() {},
    body: { classList: { contains: () => false } },
  };
  globalThis.parent = { postMessage() {} };
  return calls;
}

function requestSync(calls, triggerName) {
  return new Promise((resolve, reject) => {
    if (!calls.onMessage) return reject(new Error('background did not register onMessage'));
    const handled = calls.onMessage({ type: 'igf-sync', trigger: triggerName }, { id: 'test-extension' }, resolve);
    if (handled !== true) reject(new Error('igf-sync not handled'));
  });
}

const IG_API_URL = new URL('./ig_api.mjs', BG_URL).href;

function waitForState(store, predicate, timeoutMs = 1200) {
  const until = Date.now() + timeoutMs;
  return new Promise((resolve) => {
    const check = () => {
      const st = store['igf.state'];
      if ((st && predicate(st)) || Date.now() >= until) resolve(st);
      else setTimeout(check, 5);
    };
    check();
  });
}

function mutantSource({ pattern, replacement, arm }) {
  const dir = mkdtempSync(join(tmpdir(), 'igf-red-'));
  try {
    for (const file of ['background.js', 'ig_api.mjs', 'diff.mjs']) {
      writeFileSync(join(dir, file), readFileSync(join(HERE, file)));
    }
    const src = readFileSync(join(dir, 'background.js'), 'utf8');
    const mutated = src.replace(pattern, replacement);
    assert.notEqual(mutated, src, `RED mutation anchor missing for ${arm}`);
    writeFileSync(join(dir, 'background.js'), mutated);
    return {
      dir,
      bgUrl: `${pathToFileURL(join(dir, 'background.js')).href}?arm=${arm}`,
      apiUrl: pathToFileURL(join(dir, 'ig_api.mjs')).href,
    };
  } catch (err) {
    rmSync(dir, { recursive: true, force: true });
    throw err;
  }
}

function hungFetchStore() {
  return {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: 1, notificationsEnabled: false },
    'igf.state': { status: 'idle', freeManualRefresh: true },
  };
}

function stubHungFetch(store) {
  const calls = chromeStub(store);
  calls.tabs = globalThis.chrome.tabs;
  calls.tabs.query = async () => [{ id: 42, active: false }];
  calls.tabs.sendMessage = async (tabId, msg) => {
    if (msg && msg.igf === 'ping') {
      // Frozen pre-existing tab: never answers ping; our replacement tab does.
      return tabId === 42 ? new Promise(() => {}) : { pong: true, version: VERSION };
    }
    return new Promise(() => {}); // the fetch itself never answers either
  };
  calls.tabs.get = async (id) => ({ id });
  globalThis.chrome.cookies.getAll = async () => [
    { name: 'sessionid', value: 's', domain: '.instagram.com' },
    { name: 'ds_user_id', value: '1', domain: '.instagram.com' },
  ];
  return calls;
}

async function runHungFetchArm(bgUrl, apiUrl, calls, cutoffMs) {
  const api = await import(apiUrl);
  api.__setFetchTimeoutMsForTests(7000); // SW-side apiFetch race must NOT be the only deadline
  api.__setRetryBaseMsForTests(10); // keep resolveOwnUser's transient retries short
  const bg = await import(bgUrl);
  bg.__setTabMessageTimeoutMsForTests(60);
  bg.__setFetchMessageTimeoutMsForTests(60);
  return Promise.race([
    requestSync(calls, 'manual'),
    new Promise((resolve) => setTimeout(() => resolve('HUNG_ON_FETCH'), cutoffMs)),
  ]);
}

function silentOpenedTabStore() {
  return {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: null, notificationsEnabled: false },
    'igf.state': { status: 'idle', freeManualRefresh: true },
  };
}

function stubSilentOpenedTab(store) {
  const calls = chromeStub(store);
  calls.tabs = globalThis.chrome.tabs;
  calls.tabs.sendMessage = async (_tabId, msg) =>
    (msg && msg.igf === 'ping' ? new Promise(() => {}) : { ok: true });
  return calls;
}

async function runSilentTabArm(bgUrl, calls, cutoffMs = 1500) {
  const bg = await import(bgUrl);
  bg.__setTabMessageTimeoutMsForTests(40);
  bg.__setProxyWaitTimeoutMsForTests(120);
  return Promise.race([
    requestSync(calls, 'manual'),
    new Promise((resolve) => setTimeout(() => resolve('HUNG_ON_PROXY'), cutoffMs)),
  ]);
}

function staleSyncingStore() {
  return {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: null, notificationsEnabled: false },
    'igf.state': {
      status: 'syncing',
      trigger: 'manual',
      syncProgress: { phase: 'preparando' },
      followingCount: 0,
      followersCount: 0,
      error: null,
      lastAttemptAt: '2026-11-30T08:58:34.565Z',
    },
    'igf.resume.meta': { keys: ['igf.resume.following.1.0'] },
    'igf.resume.following.1.0': { maxId: '1', at: Date.now(), users: [] },
  };
}

async function runBootArm(bgUrl, store) {
  chromeStub(store); // no IG tab: boot must not auto-start a resume
  await import(bgUrl);
  return waitForState(store, (st) => st.status !== 'syncing');
}

test('automatic trigger with no live proxy tab skips and opens no tab', async () => {
  const store = {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: Date.now(), notificationsEnabled: false },
    'igf.state': { status: 'idle' },
  };
  const calls = chromeStub(store);
  // Fresh module instance per arm: syncTabId/openedTabId are module state.
  await import(`${BG_URL}?arm=auto-no-live-tab`);
  const res = await requestSync(calls, 'alarm');

  assert.equal(res.skipped, 'no-live-tab');
  assert.equal(calls.create.length, 0, 'automatic sync must never open instagram.com');
  assert.ok(!calls.alarms.includes('igf-sync-retry'), 'no-live-tab must not burn retry backoff');
  const st = store['igf.state'];
  assert.equal(st.errorCode, 'no-live-tab');
  assert.match(st.error, /aba do Instagram/);
});

test('manual trigger with no live tab opens exactly one inactive IG tab', async () => {
  const store = {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: null, notificationsEnabled: false },
    'igf.state': { status: 'idle', freeManualRefresh: true },
  };
  const calls = chromeStub(store);
  await import(`${BG_URL}?arm=manual-no-live-tab`);
  const res = await requestSync(calls, 'manual');

  // No session cookies in the stub: the sync stops after the tab is ensured.
  assert.equal(res.ok, false);
  assert.equal(calls.create.length, 1, 'manual gesture must open exactly one tab');
  assert.deepEqual(calls.create[0], { url: 'https://www.instagram.com/', active: false });
  const hints = calls.tabMessages
    .filter(({ msg }) => msg && msg.igf === 'sync-hint')
    .map(({ msg }) => msg.active);
  assert.deepEqual(hints, [true, false], 'sync banner must be shown after the tab is proven and hidden on release');
});

test('automatic no-live-tab skip does not consume the manual cooldown', async () => {
  const store = {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: Date.now(), notificationsEnabled: false },
    'igf.state': { status: 'idle' },
  };
  const calls = chromeStub(store);
  await import(`${BG_URL}?arm=no-live-skip-is-not-an-attempt`);
  const auto = await requestSync(calls, 'alarm');
  assert.equal(auto.skipped, 'no-live-tab');
  assert.equal(store['igf.state'].errorCode, 'no-live-tab');

  const manual = await requestSync(calls, 'manual');
  assert.notEqual(manual.skipped, 'cooldown', 'a no-op automatic tab probe never touched Instagram and must not lock out the user');
  assert.equal(calls.create.length, 1, 'the manual gesture still gets its one inactive tab');
});

test('an unresponsive proxy tab cannot freeze the spinner at preparando', async () => {
  const store = {
    'igf.settings': { refreshMinutes: 180, autoSync: false, consentAt: null, notificationsEnabled: false },
    'igf.state': { status: 'idle', freeManualRefresh: true },
  };
  const calls = chromeStub(store);
  calls.tabs = globalThis.chrome.tabs;
  calls.tabs.query = async () => [{ id: 42, active: false }];
  calls.tabs.sendMessage = async (tabId, msg) => {
    if (msg && msg.igf === 'ping') {
      if (tabId === 42) return new Promise(() => {}); // frozen tab, never answers
      return { pong: true, version: VERSION };
    }
    return {};
  };
  const bg = await import(`${BG_URL}?arm=hung-ping`);
  bg.__setTabMessageTimeoutMsForTests(80);

  const res = await Promise.race([
    requestSync(calls, 'manual'),
    new Promise((resolve) => setTimeout(() => resolve('HUNG_ON_PING'), 1500)),
  ]);

  assert.notEqual(res, 'HUNG_ON_PING', 'SYNC_HUNG_ON_PING: counters stay 0 forever');
  assert.equal(res.ok, false);
  assert.notEqual(store['igf.state'].status, 'syncing', 'SPINNER_STUCK_NO_ERROR');
  assert.equal(store['igf.state'].syncProgress, null);
  assert.equal(calls.create.length, 1, 'a dead proxy must be replaced by one fresh tab');
});

// RED arm: restore the OLD unconditional ensureIgTab() in a COPY of the module
// and prove the first arm then fails. The child is the mutated automatic arm;
// its assertion marker must appear on stderr.
const MUTANT_GUARD = /  if \(allowTabOpen !== true\) \{\r?\n    throw new IgApiError\('no-live-tab',[^\r\n]*\r?\n  \}\r?\n/;

const CHILD = `
import assert from 'node:assert/strict';
const calls = { create: [] };
globalThis.chrome = {
  alarms: { clear: async () => {}, create: async () => {}, onAlarm: { addListener() {} } },
  storage: {
    onChanged: { addListener() {} },
    local: {
      get: async (keys) => {
        const s = { 'igf.settings': { consentAt: 1 }, 'igf.state': { status: 'idle' } };
        if (keys == null) return { ...s };
        if (typeof keys === 'string') return { [keys]: s[keys] };
        const out = {};
        for (const k of keys) if (k in s) out[k] = s[k];
        return out;
      },
      set: async () => {},
      remove: async () => {},
    },
  },
  runtime: {
    id: 'test-extension',
    getURL: (p) => 'chrome-extension://test/' + p,
    getManifest: () => ({ version: '1.0.0' }),
    onInstalled: { addListener() {} },
    onStartup: { addListener() {} },
    onMessage: { addListener(fn) { globalThis.__igfOnMessage = fn; } },
  },
  cookies: { getAll: async () => [] },
  notifications: { create: async () => {}, clear: async () => {}, onClicked: { addListener() {} } },
  tabs: {
    create: async (info) => { calls.create.push(info); return { id: 77 }; },
    query: async () => [],
    sendMessage: async (_id, msg) => (msg && msg.igf === 'ping' ? { pong: true, version: '1.0.0' } : { ok: false, error: 'timeout' }),
    update: async () => {},
    get: async () => { throw new Error('gone'); },
    remove: async () => {},
  },
};
globalThis.document = { getElementById: () => ({ onclick: null, addEventListener() {}, textContent: '', style: {}, classList: { add() {}, remove() {}, toggle() {} } }), addEventListener() {}, body: { classList: { contains: () => false } } };
globalThis.parent = { postMessage() {} };
await import(process.env.IGF_MUTANT_URL);
const res = await new Promise((resolve, reject) => {
  const handled = globalThis.__igfOnMessage({ type: 'igf-sync', trigger: 'alarm' }, { id: 'test-extension' }, resolve);
  if (handled !== true) reject(new Error('igf-sync not handled'));
});
assert.equal(calls.create.length, 0, 'MUTANT_OPENED_TAB: automatic sync opened a tab');
assert.equal(res.skipped, 'no-live-tab', 'MUTANT_SKIPPED_WRONG: ' + JSON.stringify(res));
`;

test('RED mutation: old unconditional ensureIgTab fails the automatic arm', () => {
  const dir = mkdtempSync(join(tmpdir(), 'igf-autotab-'));
  try {
    for (const file of ['background.js', 'ig_api.mjs', 'diff.mjs']) {
      writeFileSync(join(dir, file), readFileSync(join(HERE, file)));
    }
    const original = readFileSync(join(dir, 'background.js'), 'utf8');
    assert.ok(MUTANT_GUARD.test(original), 'mutation anchor must exist in background.js');
    const mutant = original.replace(MUTANT_GUARD, '');
    assert.notEqual(mutant, original, 'mutation must actually remove the guard');
    writeFileSync(join(dir, 'background.js'), mutant);

    const run = spawnSync(process.execPath, ['--input-type=module', '-e', CHILD], {
      encoding: 'utf8',
      timeout: 15000,
      env: {
        ...process.env,
        OMP_NUM_THREADS: '1',
        IGF_MUTANT_URL: pathToFileURL(join(dir, 'background.js')).href,
      },
    });
    assert.notEqual(run.status, 0, 'mutation must be detected by the automatic arm');
    assert.match(run.stderr, /MUTANT_OPENED_TAB/, run.stderr || run.stdout);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('fetch message deadline: an unresponsive tab cannot keep syncing/preparando', async () => {
  const store = hungFetchStore();
  const calls = stubHungFetch(store);
  const res = await runHungFetchArm(`${BG_URL}?arm=hung-fetch`, IG_API_URL, calls, 4000);

  assert.notEqual(res, 'HUNG_ON_FETCH', 'FETCH_HUNG_PAST_DEADLINE: sendMessage has no deadline');
  assert.equal(res.ok, false, `unexpected sync result: ${JSON.stringify(res)}`);
  const st = store['igf.state'];
  assert.notEqual(st.status, 'syncing', 'SPINNER_STUCK_AFTER_UNRESPONSIVE_FETCH');
  assert.equal(st.syncProgress, null);
});

test('opened tab with a silent proxy yields typed no-live-tab instead of preparando', async () => {
  const store = silentOpenedTabStore();
  const calls = stubSilentOpenedTab(store);
  const res = await runSilentTabArm(`${BG_URL}?arm=silent-opened-proxy`, calls);

  assert.notEqual(res, 'HUNG_ON_PROXY', 'PROXY_WAIT_HUNG');
  assert.equal(res.skipped, 'no-live-tab', `unexpected sync result: ${JSON.stringify(res)}`);
  assert.equal(calls.create.length, 1, 'manual gesture opens exactly one tab');
  const st = store['igf.state'];
  assert.equal(st.status, 'error');
  assert.equal(st.errorCode, 'no-live-tab');
  assert.equal(st.syncProgress, null);
  assert.match(st.error, /aba do Instagram/);
});

test('boot clears stale syncing with partials and keeps checkpoints for resume', async () => {
  const store = staleSyncingStore();
  const st = await runBootArm(`${BG_URL}?arm=stale-boot-partials`, store);

  assert.equal(st.status, 'idle', 'STALE_SPINNER_SURVIVED_BOOT');
  assert.equal(st.syncProgress, null);
  assert.match(st.error || '', /interrompida/i, 'interruption must be named');
  assert.equal(st.errorCode, 'interrupted');
  assert.ok(store['igf.resume.meta'], 'partials must survive boot cleanup');
  assert.ok(store['igf.resume.following.1.0'], 'partial values must survive boot cleanup');
});

test('RED mutation: unbounded fetch sendMessage fails the deadline arm', async () => {
  const mutant = mutantSource({
    arm: 'red-unbounded-fetch',
    pattern: /const r = await withTabDeadline\(chrome\.tabs\.sendMessage\(syncTabId, \{ igf: 'fetch', path \}\), 'fetch', fetchMessageTimeoutMs\);/,
    replacement: "const r = await chrome.tabs.sendMessage(syncTabId, { igf: 'fetch', path });",
  });
  try {
    const store = hungFetchStore();
    const calls = stubHungFetch(store);
    const res = await runHungFetchArm(mutant.bgUrl, mutant.apiUrl, calls, 900);
    assert.equal(res, 'HUNG_ON_FETCH', 'RED_FETCH_FIX_NOT_REQUIRED: mutant returned early');
  } finally {
    rmSync(mutant.dir, { recursive: true, force: true });
  }
});

test('RED mutation: ignoring waitForProxy fails the typed no-live-tab arm', async () => {
  const mutant = mutantSource({
    arm: 'red-unproven-tab',
    pattern: /  if \(!\(await waitForProxy\(t\.id, proxyWaitTimeoutMs\)\)\) \{[\s\S]*?\r?\n  \}\r?\n  await pinSyncTab\(true\);/,
    replacement: '  await waitForProxy(t.id, proxyWaitTimeoutMs);\n  await pinSyncTab(true);',
  });
  try {
    const store = silentOpenedTabStore();
    const calls = stubSilentOpenedTab(store);
    const res = await runSilentTabArm(mutant.bgUrl, calls, 900);
    assert.notEqual(res, 'HUNG_ON_PROXY', 'RED_PROXY_WAIT_HUNG');
    assert.notEqual(res.skipped, 'no-live-tab', 'RED_NO_LIVE_TAB_FIX_NOT_REQUIRED');
    assert.notEqual(store['igf.state'].errorCode, 'no-live-tab');
  } finally {
    rmSync(mutant.dir, { recursive: true, force: true });
  }
});

test('RED mutation: old boot guard leaves stale syncing with partials', async () => {
  const mutant = mutantSource({
    arm: 'red-stale-boot',
    pattern: /    const st = await getState\(\);\r?\n    if \(st\.status === 'syncing'\) \{\r?\n      await setState\(\{[\s\S]*?\r?\n      \}\);\r?\n    \}\r?\n[\s\S]*?    const meta = \(await chrome\.storage\.local\.get\(PART_META\)\)\[PART_META\];/,
    replacement: '    const meta = (await chrome.storage.local.get(PART_META))[PART_META];',
  });
  try {
    const store = staleSyncingStore();
    const st = await runBootArm(mutant.bgUrl, store);
    assert.equal(st.status, 'syncing', 'RED_BOOT_FIX_NOT_REQUIRED: mutant cleared the stale state');
  } finally {
    rmSync(mutant.dir, { recursive: true, force: true });
  }
});
