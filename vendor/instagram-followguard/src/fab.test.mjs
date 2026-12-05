// IG FollowGuard, the profile FAB must be reachable before the first sync.
// Drives the real content.js IIFE against a minimal DOM/XPath stub; the RED arm
// restores the identity-only gate and proves the assertion depends on the fix.
'use strict';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const SOURCE = readFileSync(join(HERE, 'content.js'), 'utf8');

function node(tag = 'div') {
  const n = {
    tagName: String(tag).toUpperCase(),
    id: '',
    children: [],
    listeners: {},
    style: {},
    attributes: {},
    parentElement: null,
    shadowRoot: null,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    insertBefore(c, ref) {
      c.parentElement = this;
      const i = ref ? this.children.indexOf(ref) : -1;
      if (i >= 0) this.children.splice(i, 0, c); else this.children.push(c);
      return c;
    },
    remove() {
      if (!this.parentElement) return;
      const i = this.parentElement.children.indexOf(this);
      if (i >= 0) this.parentElement.children.splice(i, 1);
      this.parentElement = null;
    },
    attachShadow() { this.shadowRoot = node('shadow'); return this.shadowRoot; },
    addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); },
    querySelector(sel) {
      return this.children.find((c) => (sel === 'button' ? c.tagName === 'BUTTON' : false)) || null;
    },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { width: 40, height: 40, left: 10, top: 10, right: 50, bottom: 50 }; },
  };
  return n;
}

function findDescendant(root, predicate) {
  if (!root) return null;
  if (predicate(root)) return root;
  for (const child of root.children || []) {
    const found = findDescendant(child, predicate);
    if (found) return found;
  }
  return null;
}

async function runFab(source, { ownProfile, ownText, gearLabels, identity, pathname, stored = {} }) {
  const gear = node('div');
  const gearParent = node('div');
  gearParent.appendChild(gear);
  const body = node('body');
  body.appendChild(gearParent);
  body.innerText = ownText ? 'mateus.antonio19\nEditar perfil\nVer Itens Arquivados' : '';
  const optionGear = node('div');
  optionGear.setAttribute('aria-label', 'Opções');
  body.appendChild(optionGear);
  const location = { pathname };
  const ownPath = '/mateus.antonio19/';
  const normalizedPath = () => location.pathname.replace(/\/+$/, '') || '/';
  const document = {
    body,
    documentElement: body,
    evaluate(_xpath) {
      const strictGearHere = ownProfile && normalizedPath() === ownPath.replace(/\/+$/, '');
      return { singleNodeValue: strictGearHere ? gear : null };
    },
    createElement(tag) { return node(tag); },
    querySelectorAll() { return gearLabels ? [optionGear] : []; },
    getElementById(id) { return findDescendant(body, (n) => n.id === id); },
  };
  const intervals = [];
  const ctx = {
    window: { addEventListener() {} },
    document,
    location,
    chrome: {
      runtime: {
        id: 'test-extension',
        getURL: (p) => `chrome-extension://test/${p}`,
        sendMessage: async () => (identity ? { ok: true, ...identity } : { ok: false }),
        onMessage: { addListener() {} },
      },
      storage: { local: { get: async () => ({ 'igf.state': stored }) }, onChanged: { addListener() {} } },
    },
    XPathResult: { FIRST_ORDERED_NODE_TYPE: 9 },
    setInterval(fn) { intervals.push(fn); return intervals.length; },
    setTimeout() { return 0; },
    clearTimeout() {},
    innerWidth: 1280,
    innerHeight: 800,
  };
  vm.runInNewContext(source, ctx, { filename: 'content.js' });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  if (intervals[0]) intervals[0]();
  const inspect = () => {
    const built = document.getElementById('igf-root');
    const button = built && built.shadowRoot && built.shadowRoot.querySelector('button');
    const span = button && button.children.find((c) => c.tagName === 'SPAN');
    const chip = built && built.shadowRoot && built.shadowRoot.children.find((c) => c.id === 'igf-live-progress');
    return {
      built: !!built,
      domHost: !!built,
      button: !!button,
      fabLabel: span ? span.textContent : null,
      ariaLabel: button ? button.getAttribute('aria-label') : null,
      title: button ? button.title : null,
      liveText: chip ? chip.textContent : null,
      liveHidden: chip ? chip.style.display === 'none' : null,
    };
  };
  return {
    ...inspect(),
    inspect,
    document,
    location,
    tick() { if (intervals[0]) intervals[0](); },
  };
}

test('own profile with no synced identity still mounts the FAB', async () => {
  const r = await runFab(SOURCE, { ownProfile: true, identity: null, pathname: '/mateus.antonio19/' });
  assert.equal(r.built, true, 'FAB not built on own profile before first sync');
  assert.equal(r.domHost, true, 'FAB built but never anchored in the DOM');
  assert.equal(r.button, true, 'FAB shadow button missing');
  assert.equal(r.fabLabel, 'Sincronizar', 'first sync must be written Sincronizar on the FAB');
  assert.equal(r.ariaLabel, 'Sincronizar, ver quem não te segue de volta', 'accessible name must carry the full action, not just the short label');
});

test('another profile with no own-profile gear mounts nothing', async () => {
  const r = await runFab(SOURCE, { ownProfile: false, identity: null, pathname: '/someone.else/' });
  assert.equal(r.built, false, 'FAB built on a profile the page does not own');
});

test('identity-only path still works when the header gear is absent', async () => {
  const r = await runFab(SOURCE, { ownProfile: false, identity: { username: 'mateus.antonio19' }, pathname: '/mateus.antonio19/' });
  assert.equal(r.built, true, 'identity-resolved own profile lost its FAB');
  assert.equal(r.domHost, true, 'gear-less fallback must still anchor the FAB in the DOM');
});
test('own-profile text with no XPath gear still mounts the FAB', async () => {
  const r = await runFab(SOURCE, { ownProfile: false, ownText: true, gearLabels: true, identity: null, pathname: '/mateus.antonio19/' });
  assert.equal(r.built, true, 'FAB not built when the page shows Editar perfil but the XPath drifted');
  assert.equal(r.domHost, true, 'FAB built but not anchored to the Opções gear');
});


test('RED mutation: old identity-only gate leaves the FAB absent', async () => {
  const anchor = 'if (isOwnProfilePath(p) || findStrictOwnGear() || hasOwnProfileText()) {';
  const mutant = SOURCE.replace(anchor, 'if (isOwnProfilePath(p)) {');
  assert.notEqual(mutant, SOURCE, 'mutation anchor must exist in content.js');
  const r = await runFab(mutant, { ownProfile: true, ownText: true, gearLabels: true, identity: null, pathname: '/mateus.antonio19/' });
  assert.equal(r.built, false, 'MUTANT_STILL_SHOWED_FAB');
});

test('a synced profile shows Resincronizar on the FAB', async () => {
  const r = await runFab(SOURCE, {
    ownProfile: true,
    identity: { username: 'mateus.antonio19' },
    pathname: '/mateus.antonio19/',
    stored: { lastSyncAt: '2026-01-01T12:00:00.000Z', notFollowingBackCount: 7 },
  });
  assert.equal(r.built, true);
  assert.equal(r.fabLabel, 'Resincronizar', 're-sync must be written Resincronizar on the FAB');
  assert.equal(r.ariaLabel, 'Resincronizar, 7 não seguem de volta', 'accessible name must keep the live result count');
});

test('RED mutation: no label refresh leaves Resincronizar absent after a sync', async () => {
  const mutant = SOURCE.replace('if (fabLabel) fabLabel.textContent = label;', '/* label refresh removed */');
  assert.notEqual(mutant, SOURCE, 'mutation anchor must exist in content.js');
  const r = await runFab(mutant, {
    ownProfile: true,
    identity: { username: 'mateus.antonio19' },
    pathname: '/mateus.antonio19/',
    stored: { lastSyncAt: '2026-01-01T12:00:00.000Z', notFollowingBackCount: 7 },
  });
  assert.equal(r.fabLabel, 'Sincronizar', 'mutant must keep the stale first-sync label');
});

test('a sync in progress shows live processed counts on the profile FAB', async () => {
  const r = await runFab(SOURCE, {
    ownProfile: true,
    identity: { username: 'mateus.antonio19' },
    pathname: '/mateus.antonio19/',
    stored: {
      status: 'syncing',
      lastSyncAt: '2026-01-01T12:00:00.000Z',
      syncProgress: {
        phase: 'following',
        followingFetched: 120,
        followersFetched: 0,
        expected: { following: 1000, followers: 2000 },
      },
    },
  });
  assert.equal(r.fabLabel, 'Resincronizar', 'live progress must not replace the sync button label');
  assert.match(r.liveText || '', /seguindo 120 de 1\.000/, 'live chip must show processed/total following');
  assert.match(r.liveText || '', /seguidores 0 de 2\.000/, 'live chip must show processed/total followers');
  assert.equal(r.liveHidden, false, 'live chip must be visible while syncing');
});

test('live progress chip remounts after SPA navigation removes and recreates the FAB', async () => {
  const stored = {
    status: 'syncing',
    lastSyncAt: '2026-01-01T12:00:00.000Z',
    syncProgress: { phase: 'following', followingFetched: 120, followersFetched: 0, expected: { following: 1000, followers: 2000 } },
  };
  const r = await runFab(SOURCE, {
    ownProfile: true,
    identity: null,
    pathname: '/mateus.antonio19/',
    stored,
  });
  assert.equal(r.liveHidden, false, 'initial live chip must be visible');

  r.location.pathname = '/someone.else/';
  r.tick();
  assert.equal(r.document.getElementById('igf-root'), null, 'foreign profile must remove the FAB');

  r.location.pathname = '/mateus.antonio19/';
  r.tick();
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));
  const again = r.inspect();
  assert.equal(again.built, true, 'own-profile return must rebuild the FAB');
  assert.equal(again.liveHidden, false, 'rebuilt FAB must receive a fresh live chip, not reuse the detached one');
  assert.match(again.liveText || '', /seguindo 120 de 1\.000/);
});

test('live progress disappears once the sync ends', async () => {
  const r = await runFab(SOURCE, {
    ownProfile: true,
    identity: { username: 'mateus.antonio19' },
    pathname: '/mateus.antonio19/',
    stored: { status: 'ok', lastSyncAt: '2026-01-01T12:00:00.000Z', notFollowingBackCount: 7 },
  });
  assert.ok(r.liveText === null || r.liveHidden === true, 'stale progress must not survive a finished sync');
});

test('RED mutation: no live update leaves the profile FAB blind during sync', async () => {
  const mutant = SOURCE.replace('applyLiveProgress(st);', '/* live update removed */');
  assert.notEqual(mutant, SOURCE, 'mutation anchor must exist in content.js');
  const r = await runFab(mutant, {
    ownProfile: true,
    identity: { username: 'mateus.antonio19' },
    pathname: '/mateus.antonio19/',
    stored: {
      status: 'syncing',
      lastSyncAt: '2026-01-01T12:00:00.000Z',
      syncProgress: { phase: 'following', followingFetched: 120, followersFetched: 0, expected: { following: 1000, followers: 2000 } },
    },
  });
  assert.equal(r.liveText, null, 'MUTANT_STILL_SHOWED_LIVE_PROGRESS');
});
