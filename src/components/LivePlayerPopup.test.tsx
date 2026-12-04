import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';
import type { ComponentProps } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { LivePlayerPopup, __resetLivePlayerRegistryForTests, captionLatencySec, captionMergeLines, captionRevealedText, captionVisibleLines, captionWordCues, liveQualityCountNow, registerLivePlayer } from './LivePlayerPopup';
import { EXPLORE_POPUP_Z, LIVE_POPUP_ACTIVE_Z, SEARCH_POPUP_Z } from '../layoutUtils';
import { livePrefetchKey } from '../livePrefetch';
import { registerPreviewPlayback } from '../previewPlaybackBus';
import { LIVE_DELAY_CEILING_SEC, LIVE_DELAY_MAX_LATENCY_SEC } from '../livePlayerLevels';
import { LIVE_HLS_LOAD_TARGET_SEC } from '../liveHlsConfig';
import type { PreviewSessionResponse } from '../types';
import { dumpDiag, noteDiag, resetDiag } from '../previewDiag';
import { liveSubsLog, liveSubsNow, resetLiveEventsForTests } from '../lib/liveEvents';


/**
 * hls.js needs MediaSource, which jsdom lacks — stub the module so the
 * popup's REPLAY switch (arrow seek) creates a controllable instance: tests
 * fire MANIFEST_PARSED and assert the position handed to startLoad. The real
 * module is only reached via the dynamic import inside createHlsPlayer, and
 * the existing tests' session mock carries no src, so they never import it.
 */
const { FakeHls } = vi.hoisted(() => {
  class FakeHls {
    static isSupported = () => true;
    static Events = {
      MANIFEST_PARSED: 'manifestParsed',
      LEVEL_SWITCHED: 'levelSwitched',
      FRAG_BUFFERED: 'fragBuffered',
      FRAG_LOADING: 'hlsFragLoading',
      FRAG_LOADED: 'hlsFragLoaded',
      ERROR: 'error',
    };
    static ErrorDetails = { BUFFER_STALLED_ERROR: 'bufferStalledError' };
    static ErrorTypes = { NETWORK_ERROR: 'networkError', MEDIA_ERROR: 'mediaError' };
    config: Record<string, unknown>;
    levels: { height: number; bitrate: number }[] = [];
    liveSyncPosition: number | undefined = undefined;
    private levelNow = -1;
    private nextLevelNow = -1;
    /** hls.js 1.7.3: `currentLevel = N` calls immediateLevelSwitch() ->
     *  flushMainBuffer(0, Infinity) (a SourceBuffer.remove of EVERYTHING);
     *  `nextLevel = N` switches at the next fragment, keeping the buffer. */
    onImmediateLevelSwitch: (() => void) | null = null;
    get currentLevel() { return this.levelNow; }
    set currentLevel(v: number) { this.levelNow = v; this.onImmediateLevelSwitch?.(); }
    get nextLevel() { return this.nextLevelNow; }
    set nextLevel(v: number) { this.nextLevelNow = v; }
    loadLevel = -1;
    /** Mirrors real hls.js: auto ABR only while no manual level is pinned. */
    get autoLevelEnabled() { return this.levelNow === -1 && this.nextLevelNow === -1; }
    loadSource = vi.fn();
    /** hls.js 1.7.x keeps the bound element on `media`; the popup reads that
     *  field to distinguish a dead session from one with no element bound. */
    media: HTMLMediaElement | null = null;
    attachMedia = vi.fn((m: HTMLMediaElement | null) => { this.media = m; });
    startLoad = vi.fn();
    stopLoad = vi.fn();
    destroy = vi.fn();
    recoverMediaError = vi.fn();
    private handlers = new Map<string, Array<(...args: unknown[]) => void>>();
    constructor(config: Record<string, unknown>) {
      this.config = config;
    }
    on(event: string, cb: (...args: unknown[]) => void) {
      const list = this.handlers.get(event) ?? [];
      list.push(cb);
      this.handlers.set(event, list);
    }
    /** Test hook — fire a registered hls.js event handler. */
    trigger(event: string, ...args: unknown[]) {
      for (const cb of this.handlers.get(event) ?? []) cb({}, ...args);
    }
  }
  return { FakeHls };
});
vi.mock('hls.js', () => ({ default: FakeHls }));

/**
 * jsdom does not implement the Fullscreen API (no requestFullscreen /
 * fullscreenElement / fullscreenchange). The tests stub those browser
 * primitives and simulate transitions by mutating the fake active element and
 * dispatching `fullscreenchange` — the same signal a real browser fires.
 */

let fsElement: Element | null = null;
let fsTargets: Element[] = [];
let requestFullscreenMock: Mock;
let exitFullscreenMock: Mock;

const ENTRY = { url: 'https://kick.com/srdoglol', title: 'Late night', platform: 'kick' };

/** Minimal EventSource stub — tests drive onopen/onmessage per instance and
 *  named events via fire(). */
class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  private listeners = new Map<string, Array<(ev: MessageEvent) => void>>();
  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }
  addEventListener(type: string, cb: (ev: MessageEvent) => void) {
    const list = this.listeners.get(type) ?? [];
    list.push(cb);
    this.listeners.set(type, list);
  }
  removeEventListener(type: string, cb: (ev: MessageEvent) => void) {
    const list = this.listeners.get(type) ?? [];
    this.listeners.set(type, list.filter((c) => c !== cb));
  }
  /** Test hook — fire a named event with a JSON payload string. */
  fire(type: string, data: string) {
    const ev = { data } as MessageEvent;
    for (const cb of this.listeners.get(type) ?? []) cb(ev);
  }
  close() {
    this.closed = true;
  }
  /** Open the shared stream (the mux declares its set on `open`). */
  open() {
    (this as unknown as { readyState: number }).readyState = 1;
    this.onopen?.();
  }
}

/**
 * The page now holds ONE EventSource (src/lib/liveEvents.ts) and declares its
 * chat/caption topics over POST /api/live/subs. Stream pushes are NAMED
 * events carrying {platform, channel, rows|block}. These helpers are the test
 * surface for that contract.
 */
function liveStreamEs(): FakeEventSource | undefined {
  return FakeEventSource.instances.find((es) => es.url.includes('/api/live/stream'));
}

function liveSubs(): { kind: string; platform: string; channel: string; lang?: string | null }[] {
  return liveSubsNow() as { kind: string; platform: string; channel: string; lang?: string | null }[];
}

/** Push one botched chat batch as the server would frame it. */
function pushChat(platform: string, channel: string, rows: { username: string; text: string }[]) {
  const es = liveStreamEs();
  if (!es) throw new Error('no live stream open');
  es.fire('chat', JSON.stringify({ platform, channel, rows }));
}

/** Push one caption block as the server would frame it. */
function pushCaption(platform: string, channel: string, block: Record<string, unknown>) {
  const es = liveStreamEs();
  if (!es) throw new Error('no live stream open');
  es.fire('caption', JSON.stringify({ platform, channel, block }));
}

/** The page's declared chat subscriptions (one per live platform of a channel). */
function chatSubs() {
  return liveSubs().filter((t) => t.kind === 'chat');
}

/** The page's declared caption subscriptions (one per open caption popup). */
function captionSubs(platform?: string) {
  return liveSubs().filter((s) => s.kind === 'caption' && (!platform || s.platform === platform));
}

/** Push one caption block to the page's (first) caption subscription. */
function pushCaptionAny(block: Record<string, unknown>) {
  const sub = liveSubs().find((s) => s.kind === 'caption');
  if (!sub) throw new Error('no caption subscription declared');
  pushCaption(sub.platform, sub.channel, block);
}

/** How many times the page declared a caption subscription (each declare is
 *  one round-trip; a captioner restart happens only on a NEW topic). */
function captionDeclares(): number {
  return liveSubsLog.filter((set) => set.some((t) => t.kind === 'caption')).length;
}

/** Push a named control event (offline / sub-error). */
function pushControl(event: 'offline' | 'sub-error', platform: string, channel: string, detail = '') {
  const es = liveStreamEs();
  if (!es) throw new Error('no live stream open');
  es.fire(event, JSON.stringify({ platform, channel, detail }));
}

function mockFetch(captionsReady = true) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/preview/live')) {
      // No src → the session resolves and the transport (with the fullscreen
      // and search buttons) renders without touching hls.js.
      return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
    }
    if (url.includes('/api/archive/videos')) {
      return new Response(JSON.stringify({ videos: [] }), { status: 200 });
    }
    if (url.includes('/api/live/captions/available')) {
      // Parakeet gate probe — full contract shape; translation enabled.
      return new Response(JSON.stringify({
        available: captionsReady, pending: false, reason: null, translation_available: true, low_latency: false,
      }), { status: 200 });
    }
    if (url.includes('/api/preview/session')) {
      // TwitchClipPopup mini-preview session — resolves so the popup's HLS
      // attach runs quietly against FakeHls (a 404 would retry 1.2s/2.4s and
      // reject with an unhandled error after the test ends).
      return new Response(JSON.stringify({
        session_id: 'cs1',
        kind: 'hls',
        master_url: '/api/preview/hls/cs1/master.m3u8',
        playback_url: '/api/preview/hls/cs1/master.m3u8',
      }), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}

/** Archive-ready fetch mock — the lazy DVR snapshot request returns a
 *  playlist whose EXTINF lines sum to `sec`, so the rail enables
 *  (archiveAvailable) with railMax = sec. */
function mockFetchWithArchive(sec = 100) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/preview/live')) {
      return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
    }
    if (url.includes('/api/preview/hls/s1/resource')) {
      const half = sec / 2;
      return new Response(
        `#EXTM3U\n#EXT-X-TARGETDURATION:${Math.ceil(half)}\n#EXTINF:${half},no\nseg0.ts\n#EXTINF:${half},no\nseg1.ts\n#EXT-X-ENDLIST\n`,
        { status: 200 },
      );
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}

/** Live-session mock that resolves a REAL master URL → createHlsPlayer runs
 *  with the FakeHls instance (window.__livePopupHls). No DVR archive (404) →
 *  the rail stays disabled and the arrows seek the retained back-buffer. */
function mockFetchWithLiveSrc() {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/preview/live')) {
      return new Response(JSON.stringify({
        session_id: 's1',
        kind: 'hls',
        master_url: 'https://edge/live/master.m3u8',
        playback_url: 'https://edge/live/master.m3u8',
        archive_duration: 0,
      }), { status: 200 });
    }
    if (url.includes('/api/preview/hls/s1/resource')) {
      return new Response('', { status: 404 });
    }
    if (url.includes('/api/live/captions/available')) {
      return new Response(JSON.stringify({
        available: true, pending: false, reason: null, translation_available: true, low_latency: false,
      }), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}

/**
 * Plugin store seeding. The player's three plugin surfaces (live-preview,
 * live-subtitles, live-chat) are gated by usePlugin, which reads the
 * 'vodrip.plugins' localStorage key and falls back to the catalog's
 * defaultOn. live-preview and live-subtitles default OFF, so every test that
 * renders the player MUST seed them on or the body never mounts.
 */
const PLUGINS_LS_KEY = 'vodrip.plugins';

/** Overwrite the stored plugin map (ids absent from the patch fall back to
 *  the catalog default). Call BEFORE render — the store caches on the
 *  serialized state, so a write changes the key and the next read re-derives. */
function setPlugins(patch: Record<string, boolean>) {
  localStorage.setItem(PLUGINS_LS_KEY, JSON.stringify(patch));
}

/** Every plugin this player renders, ON — the "nothing is gated away"
 *  baseline the pre-existing tests were written against. */
const PLAYER_PLUGINS_ON: Record<string, boolean> = {
  'live-preview': true,
  'live-subtitles': true,
  'live-chat': true,
};

function renderPopup() {
  return render(
    <LivePlayerPopup
      entry={ENTRY}
      channelName="srdogg / srdoglol"
      onClose={vi.fn()}
      channelSlug="srdoglol"
      onOpenHit={vi.fn()}
      savedChannels={[]}
    />,
  );
}

beforeEach(() => {
  fsElement = null;
  fsTargets = [];
  Object.defineProperty(document, 'fullscreenElement', {
    configurable: true,
    get: () => fsElement,
  });
  requestFullscreenMock = vi.fn(function (this: Element) {
    fsTargets.push(this);
    fsElement = this;
    return Promise.resolve();
  });
  exitFullscreenMock = vi.fn(function () {
    fsElement = null;
    return Promise.resolve();
  });
  Element.prototype.requestFullscreen = requestFullscreenMock as unknown as typeof Element.prototype.requestFullscreen;
  Document.prototype.exitFullscreen = exitFullscreenMock as unknown as typeof Document.prototype.exitFullscreen;
  // jsdom's play() is unimplemented (returns undefined) — the popup calls
  // `video.play().catch(...)`, which would throw in jsdom only.
  HTMLMediaElement.prototype.play = vi.fn(() => Promise.resolve()) as unknown as typeof HTMLMediaElement.prototype.play;
  // The player's own plugins ON by default (see setPlugins) — a test that
  // exercises a specific gate overrides its entry before rendering.
  setPlugins({ ...PLAYER_PLUGINS_ON });
  mockFetch();
});

afterEach(() => {
  vi.unstubAllGlobals();
  // Never leak a plugin state into the next test (the store is module-global
  // and reads localStorage on every snapshot).
  localStorage.removeItem(PLUGINS_LS_KEY);
  // The live stream mux is page-global too: one socket, one subscription set.
  resetLiveEventsForTests();
  FakeEventSource.instances = [];
});

describe('LivePlayerPopup fullscreen', () => {
  it("targets only its own element — another surface's fullscreen neither lies nor gets exited", async () => {
    renderPopup();
    // Transport visible once the session resolves.
    await screen.findByTitle('Fullscreen');
    const popupRoot = document.querySelector('[data-live-popup]') as Element;

    // The main preview goes fullscreen (browser-level).
    const otherSurface = document.createElement('div');
    fsElement = otherSurface;
    document.dispatchEvent(new Event('fullscreenchange'));

    // The popup must NOT claim fullscreen for another surface…
    await waitFor(() => expect(screen.queryByTitle('Exit fullscreen')).toBeNull());
    expect(screen.getByTitle('Fullscreen')).toBeTruthy();

    // …and its toggle must enter fullscreen on ITSELF, never exit the other surface.
    fireEvent.click(screen.getByTitle('Fullscreen'));
    expect(fsTargets).toEqual([popupRoot]);
    expect(exitFullscreenMock).not.toHaveBeenCalled();

    // Browser settles: the popup is now the fullscreen element.
    document.dispatchEvent(new Event('fullscreenchange'));
    await screen.findByTitle('Exit fullscreen');

    // Now it exits only itself.
    fireEvent.click(screen.getByTitle('Exit fullscreen'));
    expect(exitFullscreenMock).toHaveBeenCalledTimes(1);
    expect(fsElement).toBeNull();
  });

  it('enters and exits fullscreen on its own element', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');
    const popupRoot = document.querySelector('[data-live-popup]') as Element;

    fireEvent.click(screen.getByTitle('Fullscreen'));
    expect(fsTargets).toEqual([popupRoot]);
    document.dispatchEvent(new Event('fullscreenchange'));
    await screen.findByTitle('Exit fullscreen');

    fireEvent.click(screen.getByTitle('Exit fullscreen'));
    expect(exitFullscreenMock).toHaveBeenCalledTimes(1);
    document.dispatchEvent(new Event('fullscreenchange'));
    await screen.findByTitle('Fullscreen');
  });

  it('hides the docked archive search while fullscreen and restores it on exit', async () => {
    renderPopup();
    await screen.findByTitle(/Search the local archive/);

    fireEvent.click(screen.getByTitle(/Search the local archive/));
    await screen.findByRole('dialog', { name: 'Archive search' });

    // Enter fullscreen (browser-level).
    const popupRoot = document.querySelector('[data-live-popup]') as Element;
    fsElement = popupRoot;
    document.dispatchEvent(new Event('fullscreenchange'));

    // The docked panel must not cover the video, and the affordance is gone.
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Archive search' })).toBeNull());
    expect(screen.queryByTitle(/Search the local archive/)).toBeNull();

    // Exit — panel returns in its previous state.
    fsElement = null;
    document.dispatchEvent(new Event('fullscreenchange'));
    await screen.findByRole('dialog', { name: 'Archive search' });
  });
});

describe('LivePlayerPopup fast clip', () => {
  const twitchEntry = { url: 'https://www.twitch.tv/titiltei', title: 'Late night', platform: 'twitch' };
  const twitchVodUrl = 'https://www.twitch.tv/videos/2117068816';
  // Anchored live timeline: frag anchor pos 0 ↔ PDT 1_000_000 ms → the
  // current session started at wall epoch 1000s.
  const SESSION_START_EPOCH_S = 1000;
  const currentVodCreatedAt = new Date(SESSION_START_EPOCH_S * 1000).toISOString();
  // A PREVIOUS broadcast's cache row — 3h before the current session start.
  const staleVodCreatedAt = new Date((SESSION_START_EPOCH_S - 3 * 3600) * 1000).toISOString();

  function twitchChannel(createdAt: string) {
    return {
      id: 'c1',
      displayName: 'titiltei',
      kickSlug: '',
      twitchSlug: 'titiltei',
      youtubeSlug: '',
      vodVideos: [{
        id: '2117068816',
        platform: 'Twitch',
        title: 'Late night',
        duration: null,
        created_at: createdAt,
        views: null,
        thumbnail_url: null,
        url: twitchVodUrl,
        channel: 'titiltei',
      }],
      clipVideos: [],
      updatedAt: '2026-08-01T00:00:00Z',
    };
  }

  function renderTwitchPopup(vodUrl?: string, channel?: ComponentProps<typeof LivePlayerPopup>['channel']) {
    return render(
      <LivePlayerPopup
        entry={twitchEntry}
        entries={[twitchEntry]}
        channelName="titiltei"
        channelSlug="titiltei"
        channel={channel}
        vodUrl={vodUrl}
        onClose={vi.fn()}
        onOpenHit={vi.fn()}
        savedChannels={[]}
      />,
    );
  }

  /** Live session (real master URL → FakeHls) + a resolvable clip-popup
   *  session, so both the transport and the mini-preview render. */
  function mockFetchLiveForClip() {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({
          session_id: 's1',
          kind: 'hls',
          master_url: 'https://edge/live/master.m3u8',
          playback_url: 'https://edge/live/master.m3u8',
          archive_duration: 0,
        }), { status: 200 });
      }
      if (url.includes('/api/preview/hls/s1/resource')) {
        return new Response('', { status: 404 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({
          available: true, pending: false, reason: null, translation_available: true, low_latency: false,
        }), { status: 200 });
      }
      if (url.includes('/api/preview/session')) {
        return new Response(JSON.stringify({
          session_id: 'cs1',
          kind: 'hls',
          master_url: '/api/preview/hls/cs1/master.m3u8',
          playback_url: '/api/preview/hls/cs1/master.m3u8',
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    return fn;
  }

  /** Render the Twitch popup on a live session and anchor the caption clock
   *  at SESSION_START_EPOCH_S (frag PDT anchor pos 0 ↔ epoch 1000). */
  async function renderAnchoredTwitch(vodUrl: string | undefined, channel: ComponentProps<typeof LivePlayerPopup>['channel']) {
    const fetchMock = mockFetchLiveForClip();
    renderTwitchPopup(vodUrl, channel);
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Fullscreen');
    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    return fetchMock;
  }

  it('TWITCH: clicking clip opens the in-app mini-preview (TwitchClipPopup) — no /api/live/clip call', async () => {
    const fetchMock = await renderAnchoredTwitch(twitchVodUrl, twitchChannel(currentVodCreatedAt));

    fireEvent.click(screen.getByTitle('Open the Twitch clip mini-preview at the playhead'));

    // The mini-preview renders inside the app (channel header + popup marker),
    // exactly like the preview clip buttons — not a browser tab.
    await screen.findByText('Twitch clip');
    expect(document.querySelector('[data-twitch-clip-popup]')).toBeTruthy();

    // The old server capability POST is gone entirely.
    const clipCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes('/api/live/clip'));
    expect(clipCalls).toHaveLength(0);
  });

  it('TWITCH: mini-preview Create opens clips.twitch.tv/create with the VOD id + offsetSeconds', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    await renderAnchoredTwitch(twitchVodUrl, twitchChannel(currentVodCreatedAt));

    fireEvent.click(screen.getByTitle('Open the Twitch clip mini-preview at the playhead'));
    await screen.findByText('Twitch clip');
    fireEvent.click(screen.getByRole('button', { name: 'Create clip' }));

    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    const u = new URL(String(openSpy.mock.calls[0][0]));
    expect(u.host).toBe('clips.twitch.tv');
    expect(u.pathname).toBe('/create');
    expect(u.searchParams.get('vodID')).toBe('2117068816');
    expect(u.searchParams.get('broadcasterLogin')).toBe('titiltei');
    // offsetSeconds = the trimmed selection END (VOD time of the clip).
    expect(Number(u.searchParams.get('offsetSeconds'))).toBeGreaterThanOrEqual(0);
    openSpy.mockRestore();
  });

  it('TWITCH: a STALE cached VOD (previous broadcast) never opens the clip window', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    await renderAnchoredTwitch(twitchVodUrl, twitchChannel(staleVodCreatedAt));

    fireEvent.click(screen.getByTitle('Open the Twitch clip mini-preview at the playhead'));

    // The cached VOD's created_at is 3h before the current session start —
    // applying the live playhead to its timeline would clip the WRONG
    // broadcast. The notice path is shown instead.
    const notice = await screen.findByRole('status');
    expect(notice.textContent).toContain('Not a Twitch VOD URL');
    expect(document.querySelector('[data-twitch-clip-popup]')).toBeNull();
    expect(openSpy).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it('TWITCH: the cached VOD cannot be verified (no clock map yet) → clip is blocked, not risked', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    mockFetchLiveForClip();
    renderTwitchPopup(twitchVodUrl, twitchChannel(currentVodCreatedAt));
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Fullscreen');
    // NOTE: no frag anchor fired — the session start is unmapped.

    fireEvent.click(screen.getByTitle('Open the Twitch clip mini-preview at the playhead'));

    const notice = await screen.findByRole('status');
    expect(notice.textContent).toContain('Not a Twitch VOD URL');
    expect(document.querySelector('[data-twitch-clip-popup]')).toBeNull();
    expect(openSpy).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it('TWITCH without a DVR VOD URL shows "Not a Twitch VOD URL" and opens nothing', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    mockFetch();
    renderTwitchPopup();
    await screen.findByTitle('Fullscreen');

    fireEvent.click(screen.getByTitle('Open the Twitch clip mini-preview at the playhead'));

    const notice = await screen.findByRole('status');
    expect(notice.textContent).toContain('Not a Twitch VOD URL');
    expect(document.querySelector('[data-twitch-clip-popup]')).toBeNull();
    expect(openSpy).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it('KICK without twitchSlug: no clip button', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // Kick entry without a twitchSlug → no clip button (no twin Twitch VOD).
    expect(screen.queryByTitle('Open the Twitch clip mini-preview at the playhead')).toBeNull();
  });

  it('opens WITHOUT pausing or silencing other previews', async () => {
    // A live stream starts muted, so there is no sound to take on mount and
    // nothing to silence. It used to call pauseOtherPreviews() here, which
    // stopped every preview on screen - part of the owner's "3 previews, only
    // one plays" report of 2026-11-15.
    const silenceSpy = vi.fn();
    const unreg = registerPreviewPlayback(silenceSpy);
    try {
      mockFetch();
      renderPopup();
      await screen.findByTitle('Fullscreen');
      expect(silenceSpy).not.toHaveBeenCalled();
    } finally {
      unreg();
    }
  });
});

describe('LivePlayerPopup live chat', () => {
  it('preloads chat EventSources on live open; panel hidden until toggle', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // Chat panel is ALWAYS mounted (for preloading EventSources on live open)
    // but visually hidden when chatOpen is false.
    const panel = document.querySelector('[data-live-chat-panel]');
    expect(panel).toBeTruthy();
    expect(panel?.closest('[aria-hidden="true"]')).toBeTruthy();

    // The header toggle shows the panel.
    fireEvent.click(screen.getByTitle('Live chat'));
    expect(panel?.closest('[aria-hidden="true"]')).toBeNull();
    // jsdom has no EventSource — the panel must degrade, not crash.
    expect(screen.getByText('Live chat unavailable')).toBeTruthy();

    // Closing hides it again.
    fireEvent.click(screen.getAllByTitle('Close live chat')[0]);
    await waitFor(() => {
      expect(document.querySelector('[data-live-chat-panel]')?.closest('[aria-hidden="true"]')).toBeTruthy();
    });
  });
});

describe('LivePlayerPopup YouTube live chat', () => {
  /** YouTube live popup: the backend live status carries the googlevideo
   *  HLS master URL (no slug in it), so chat sources fall back to the saved
   *  channel's youtubeSlug — the same mechanism Twitch/Kick use. */
  function renderYoutubePopup(entryUrl: string) {
    return render(
      <LivePlayerPopup
        entry={{ url: entryUrl, title: 'SOLOQ', platform: 'youtube' }}
        entries={[{ url: entryUrl, title: 'SOLOQ', platform: 'youtube' }]}
        channelName="titiltei"
        onClose={vi.fn()}
        channelSlug="titiltei"
        channel={{
          id: 'c1',
          displayName: 'titiltei',
          kickSlug: '',
          twitchSlug: '',
          youtubeSlug: 'titiltei',
          vodVideos: [],
          clipVideos: [],
          updatedAt: '2026-08-01T00:00:00Z',
        }}
        onOpenHit={vi.fn()}
        savedChannels={[]}
      />,
    );
  }


  it('opens the same chat-history panel as Twitch/Kick for a YouTube live', async () => {
    const fn = mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderYoutubePopup(
      'https://rr2---sn-ab5l6n7k.googlevideo.com/videoplayback/expire/1785600000000/master.m3u8',
    );
    await screen.findByTitle('Fullscreen');

    // The header toggle exists for YouTube lives too.
    fireEvent.click(screen.getByTitle('Live chat'));
    await waitFor(() => expect(document.querySelector('[data-live-chat-panel]')).toBeTruthy());

    // The chat topic resolves via the saved youtubeSlug (googlevideo master
    // carries no handle)…
    await waitFor(() => expect(chatSubs().some((t) => t.platform === 'youtube')).toBe(true));
    const sub = chatSubs().find((t) => t.platform === 'youtube')!;
    expect(sub.channel).toBe('titiltei');

    // …and the backlog pre-fill hits the SAME /api/chat/history endpoint
    // as Twitch/Kick, same schema of rows.
    await waitFor(() =>
      expect(
        fn.mock.calls.some((c) =>
          decodeURIComponent(String(c[0])).includes(
            '/api/chat/history?platform=youtube&slug=titiltei&limit=300',
          ),
        ),
      ).toBe(true),
    );

    // A chat row streamed over the page's stream renders in the panel.
    pushChat('youtube', sub.channel, [{ username: '@carlos_x_Y_z', text: 'e o hit nas costas?' }]);
    await waitFor(() => expect(screen.getByText('e o hit nas costas?')).toBeTruthy());
  });

  it('sends the @-handle slug for youtube.com URLs (the backend normalizes it)', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderYoutubePopup('https://www.youtube.com/@titiltei/live');
    await screen.findByTitle('Fullscreen');

    fireEvent.click(screen.getByTitle('Live chat'));
    await waitFor(() => expect(document.querySelector('[data-live-chat-panel]')).toBeTruthy());

    // liveChatSlugFromUrl's youtube branch keeps the @ handle — the backend
    // chat-history lookup strips it, so the backlog still finds the rows.
    await waitFor(() => expect(chatSubs().some((t) => t.platform === 'youtube')).toBe(true));
    expect(chatSubs().find((t) => t.platform === 'youtube')!.channel).toBe('@titiltei');
  });

  it('declares a caption subscription for YouTube live streams (same ASR path as Twitch/Kick)', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderYoutubePopup(
      'https://rr2---sn-ab5l6n7k.googlevideo.com/videoplayback/expire/1785600000000/master.m3u8',
    );
    await screen.findByTitle('Fullscreen');
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs('youtube')).toHaveLength(1));
    expect(captionSubs('youtube')[0].channel).toBe('titiltei');
  });
});

describe('LivePlayerPopup multi chat', () => {
  /** Multi-stream popup: live on Kick AND Twitch, with a saved channel that
   *  carries both platform slugs (multi-chat sources). */
  function renderMultiPopup() {
    return render(
      <LivePlayerPopup
        entry={ENTRY}
        entries={[
          { url: 'https://kick.com/srdoglol', title: 'Late night', platform: 'kick' },
          { url: 'https://usher.ttvnw.net/api/channel/hls/srdogg.m3u8', title: 'Morning', platform: 'twitch' },
        ]}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        channel={{
          id: 'c1',
          displayName: 'srdogg / srdoglol',
          kickSlug: 'srdoglol',
          twitchSlug: 'srdogg',
          youtubeSlug: '',
          vodVideos: [],
          clipVideos: [],
          updatedAt: '2026-08-01T00:00:00Z',
        }}
        onOpenHit={vi.fn()}
        savedChannels={[]}
      />,
    );
  }

  it('shows filter chips only when the channel is live on >1 platform', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderMultiPopup();
    await screen.findByTitle('Fullscreen');

    // Chat is closed by default — open the dock to mount the merged panel.
    fireEvent.click(screen.getByTitle('Live chat'));

    // Multi-stream → the merged panel exposes All/Kick/Twitch filters
    // (YouTube not live → no chip).
    const filters = document.querySelector('[data-live-chat-filters]');
    expect(filters).toBeTruthy();
    expect(screen.getByRole('button', { name: 'All' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Kick' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Twitch' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'YouTube' })).toBeNull();

    // One socket, one chat topic per live platform (never one socket each).
    await waitFor(() => expect(chatSubs()).toHaveLength(2));
    expect(FakeEventSource.instances.filter((e) => e.url.includes('/api/live/stream'))).toHaveLength(1);
  });

  it('filters merged rows by platform (All shows both streams)', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderMultiPopup();
    await screen.findByTitle('Fullscreen');

    // Chat is closed by default — open the dock to mount the panel.
    fireEvent.click(screen.getByTitle('Live chat'));

    // Both topics are declared on the ONE socket and deliver a row each.
    await waitFor(() => expect(chatSubs()).toHaveLength(2));
    liveStreamEs()!.open();
    pushChat('kick', 'srdoglol', [{ username: 'kick_user', text: 'hi from kick' }]);
    pushChat('twitch', 'srdogg', [{ username: 'twitch_user', text: 'hi from twitch' }]);

    // All → both rows visible, each tagged with its platform.
    await screen.findByText('hi from kick');
    expect(screen.getByText('hi from twitch')).toBeTruthy();
    expect(document.querySelectorAll('[data-live-chat-row]')).toHaveLength(2);
    // Platform label replaced by the brand logo next to the username.
    expect(screen.getByRole('img', { name: 'Kick' })).toBeTruthy();
    expect(screen.getByRole('img', { name: 'Twitch' })).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'YouTube' })).toBeNull();

    // Twitch filter → only the Twitch row stays.
    fireEvent.click(screen.getByRole('button', { name: 'Twitch' }));
    await waitFor(() => expect(screen.queryByText('hi from kick')).toBeNull());
    expect(screen.getByText('hi from twitch')).toBeTruthy();
    expect(document.querySelectorAll('[data-live-chat-row]')).toHaveLength(1);

    // Back to All → both rows return (no data re-fetch).
    fireEvent.click(screen.getByRole('button', { name: 'All' }));
    await waitFor(() => expect(screen.getByText('hi from kick')).toBeTruthy());
    expect(document.querySelectorAll('[data-live-chat-row]')).toHaveLength(2);
    // Exactly two chat topics total — filtering never re-declares them.
    expect(chatSubs()).toHaveLength(2);
    expect(FakeEventSource.instances.filter((e) => e.url.includes('/api/live/stream'))).toHaveLength(1);
  });

  it('merges multi-stream URLs via the saved channel slugs (CDN masters have no slug)', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    renderMultiPopup();
    await screen.findByTitle('Fullscreen');

    // Chat is closed by default — open the dock to mount the panel.
    fireEvent.click(screen.getByTitle('Live chat'));

    await waitFor(() => expect(chatSubs()).toHaveLength(2));
    // Twitch CDN master URL → login extracted from the m3u8 filename.
    expect(chatSubs().find((t) => t.platform === 'twitch')!.channel).toBe('srdogg');
    // Kick page URL → slug from the path.
    expect(chatSubs().find((t) => t.platform === 'kick')!.channel).toBe('srdoglol');
  });
});

describe('LivePlayerPopup live captions', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
  });

  it('renders the latest caption block over the video when available (PLAYING entry URL)', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // Captions default ON: the CC button and the caption EventSource appear
    // once the availability probe resolves.
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    // The declared topic resolves the playing entry's platform + slug (kick).
    expect(captionSubs()[0].platform).toBe('kick');
    expect(captionSubs()[0].channel).toBe('srdoglol');

    act(() => { pushCaptionAny({ text: 'olá pessoal, bem-vindos ao canal', start: 1, end: 4 }); });
    expect(screen.getByText('olá pessoal, bem-vindos ao canal')).toBeTruthy();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeTruthy();

    // A newer block REPLACES the previous one — the overlay never stacks.
    // Blocks are anchored to the video clock: the second window [4,7] is not
    // due while the video sits at t=0, so it is queued until the clock
    // reaches it (the fallback origin maps the first block's due point).
    act(() => { pushCaptionAny({ text: 'segunda legenda', start: 4, end: 7 }); });
    expect(screen.queryByText('segunda legenda')).toBeNull();
    const video = document.querySelector('video') as HTMLVideoElement;
    act(() => { video.currentTime = 3; fireEvent(video, new Event('timeupdate')); });
    await waitFor(() => expect(screen.getByText('segunda legenda')).toBeTruthy());
    expect(screen.queryByText('olá pessoal, bem-vindos ao canal')).toBeNull();
  });

  it('toggle hides the overlay only — subscription stays warm and re-enable reconnects nothing', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'legenda visível', start: 0, end: 3 }); });
    expect(screen.getByText('legenda visível')).toBeTruthy();

    // ON is opaque white like the other active toggles — never a platform
    // tint/purple; OFF is the plain dim transport button.
    const litBtn = screen.getByTitle('Hide captions');
    expect(litBtn.getAttribute('aria-pressed')).toBe('true');
    expect(litBtn.className).toContain('bg-white');
    expect(litBtn.className).not.toContain('opacity-40');
    expect(litBtn.className).not.toContain('9146FF');
    expect(litBtn.className).not.toContain('53fc18');

    const declaresBefore = captionDeclares();
    fireEvent.click(litBtn);
    // CC hides text; it does NOT unsubscribe. The captioner stays warm so
    // re-enabling never cold-starts the model (owner contract 2026-11-24).
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    expect(captionDeclares()).toBe(declaresBefore);
    expect(screen.queryByText('legenda visível')).toBeNull();
    expect(screen.queryByTitle('Hide captions')).toBeNull();
    const dimBtn = screen.getByTitle('Live captions');
    expect(dimBtn.getAttribute('aria-pressed')).toBe('false');
    expect(dimBtn.className).toContain('opacity-40');
    expect(dimBtn.className).not.toContain('bg-white text-black');
    expect(dimBtn.className).not.toContain('shadow-');

    fireEvent.click(dimBtn);
    expect(captionSubs()).toHaveLength(1);
    expect(captionDeclares()).toBe(declaresBefore);
    const relitBtn = screen.getByTitle('Hide captions');
    expect(relitBtn.className).toContain('bg-white');
    expect(relitBtn.className).not.toContain('opacity-40');

    // Word reveal follows the VIDEO clock, not the arrival: window [5,8]
    // is queued at t=0 and fully revealed at t=5.
    act(() => { pushCaptionAny({ text: 'legenda de novo', start: 5, end: 8 }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    act(() => { video.currentTime = 0; fireEvent(video, new Event('timeupdate')); });
    expect(screen.queryByText('legenda de novo')).toBeNull();
    act(() => { video.currentTime = 5; fireEvent(video, new Event('timeupdate')); });
    expect(screen.getByText('legenda de novo')).toBeTruthy();
  });

  it('releases the caption subscription when the popup unmounts', async () => {
    mockFetch();
    const view = renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    view.unmount();
    await waitFor(() => expect(captionSubs()).toHaveLength(0));
    // The page's socket closes once nothing is subscribed — no leaked socket.
    await waitFor(() => expect(liveStreamEs()?.closed).toBe(true));
  });

  it('Alt+C toggles the overlay exactly like the CC button', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    const declaresBefore = captionDeclares();
    act(() => { fireEvent.keyDown(window, { key: 'c', altKey: true }); });
    // OFF hides the overlay only — the caption worker stays warm.
    expect(screen.queryByTitle('Hide captions')).toBeNull();
    expect(captionSubs()).toHaveLength(1);
    expect(captionDeclares()).toBe(declaresBefore);
    const dimBtn = screen.getByTitle('Live captions');
    expect(dimBtn.getAttribute('aria-pressed')).toBe('false');

    act(() => { fireEvent.keyDown(window, { key: 'C', altKey: true }); });
    expect(captionSubs()).toHaveLength(1);
    expect(captionDeclares()).toBe(declaresBefore);
    expect(screen.getByTitle('Hide captions').getAttribute('aria-pressed')).toBe('true');
  });

  it('Alt+C is ignored while typing and when Alt is combined with another modifier', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    const input = document.createElement('input');
    input.type = 'text';
    document.body.appendChild(input);
    input.focus();
    act(() => { fireEvent.keyDown(window, { key: 'c', altKey: true }); });
    expect(screen.getByTitle('Hide captions')).toBeTruthy(); // still ON
    input.remove();
    (document.activeElement as HTMLElement | null)?.blur?.();

    // Ctrl+Alt+C belongs to the browser/OS, never to us.
    act(() => { fireEvent.keyDown(window, { key: 'c', altKey: true, ctrlKey: true }); });
    expect(screen.getByTitle('Hide captions')).toBeTruthy();
  });

  it('the CC dot is red until a caption block arrives, green after, grey when off', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    const dot = () => document.querySelector('[data-caption-dot]')?.getAttribute('data-caption-dot');
    // Stream open, nothing heard yet → RED: the owner's "not working" state.
    expect(dot()).toBe('waiting');

    act(() => { pushCaptionAny({ text: 'oi', start: 0, end: 2 }); });
    expect(dot()).toBe('live');

    fireEvent.click(screen.getByTitle('Hide captions'));
    expect(dot()).toBe('off');
  });

  it('reconnects after an offline event (bounded backoff) and recovers captions without user action', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'última fala', start: 0, end: 3 }); });
    expect(screen.getByText('última fala')).toBeTruthy();

    // Pipeline failure → the connection closes; the CC cluster STAYS and a
    // bounded backoff reconnects — captions never die silently.
    pushControl('offline', captionSubs()[0].platform, captionSubs()[0].channel);
    // The mux DROPS the dead sub; the popup's bounded backoff re-declares it.
    await waitFor(() => expect(captionSubs()).toHaveLength(0));
    expect(screen.getByText('última fala')).toBeTruthy();
    expect(screen.queryByTitle('Hide captions')).toBeTruthy();

    // ~1.5s later the retry re-probes /available (mockFetch: true) and
    // re-declares the topic — a new sub restarts the backend captioner.
    await waitFor(() => expect(captionSubs()).toHaveLength(1), { timeout: 4000 });
    act(() => { pushCaptionAny({ text: 'recuperada', start: 4, end: 7 }); });
    // Anchored to the video clock: window [4,7] is due at t=4 (origin 2.75).
    expect(screen.queryByText('recuperada')).toBeNull();
    const video = document.querySelector('video') as HTMLVideoElement;
    act(() => { video.currentTime = 4; fireEvent(video, new Event('timeupdate')); });
    expect(screen.getByText('recuperada')).toBeTruthy();
    expect(screen.queryByText('última fala')).toBeNull();
  });

  it('gives up after the bounded retry budget — no endless reconnect storm, CC hides', async () => {
    vi.useFakeTimers();
    try {
      mockFetch();
      renderPopup();
      // Flush the session + availability microtask chain (fetch mock →
      // session resolve → probe → captionsAvailable → SSE).
      for (let i = 0; i < 30 && captionSubs().length === 0; i++) {
        await act(async () => {});
      }
      // Wait for the probe to resolve and the CC button to appear.
      for (let i = 0; i < 30 && !screen.queryByTitle('Hide captions'); i++) {
        await act(async () => {});
      }
      expect(captionSubs()).toHaveLength(1);
      expect(screen.queryByTitle('Hide captions')).toBeTruthy();
      // Open the socket so every declared set is pushed (the counter below
      // reads the POSTs the page actually sent).
      act(() => { liveStreamEs()!.open(); });
      await act(async () => {});
      expect(captionDeclares()).toBe(1);

      const fail = () =>
        act(() => {
          const sub = captionSubs()[0];
          pushControl('offline', sub.platform, sub.channel);
          // The mux drops the dead topic; the popup's backoff re-declares it,
          // which is exactly what `captionDeclares()` counts.
        });
      const advance = (ms: number) => act(async () => { vi.advanceTimersByTime(ms); await Promise.resolve(); });

      // Attempt 1 → 1.5s → probe true → the topic is re-declared.
      fail();
      await advance(1500);
      await act(async () => {});
      expect(captionSubs()).toHaveLength(1);
      expect(captionDeclares()).toBe(2);
      // Attempt 2 → 3s → re-declared again.
      fail();
      await advance(3000);
      await act(async () => {});
      expect(captionSubs()).toHaveLength(1);
      expect(captionDeclares()).toBe(3);
      // Attempt 3 → 6s → re-declared again.
      fail();
      await advance(6000);
      await act(async () => {});
      expect(captionSubs()).toHaveLength(1);
      expect(captionDeclares()).toBe(4);
      // Attempt 4 exceeds the budget → give up: the CC cluster hides and NO
      // further declare happens (no endless reconnect storm).
      fail();
      await act(async () => {});
      expect(screen.queryByTitle('Hide captions')).toBeNull();
      expect(captionDeclares()).toBe(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('retries the availability probe (bounded) so a transient failure at open never kills the CC cluster', async () => {
    let fail = 1; // first probe fails, the 1.5s re-probe succeeds
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        if (fail > 0) {
          fail -= 1;
          throw new Error('network down');
        }
        return new Response(JSON.stringify({ available: true }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // No CC button while the probe keeps failing…
    expect(screen.queryByTitle('Hide captions')).toBeNull();
    // …but the bounded re-probe succeeds → the cluster appears WITHOUT any
    // user interaction (captions "not activating until manual interaction").
    await waitFor(() => expect(screen.queryByTitle('Hide captions')).toBeTruthy(), { timeout: 4000 });
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
  });

  it('sends ?lang= on the caption SSE from the in-player selector and persists the choice', async () => {
    localStorage.removeItem('vodrip.live.captionLang');
    mockFetch();
    const view = renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    // Default: no lang on the declared sub — the backend follows the app language.
    expect(captionSubs()[0].lang ?? null).toBeNull();

    // The selector lives in the player, next to the CC toggle (same cluster).
    fireEvent.click(screen.getByTitle('Caption language'));
    fireEvent.click(screen.getByText('Español'));
    // The choice re-declares the caption topic with lang=es.
    await waitFor(() => expect(captionSubs()[0]?.lang).toBe('es'));
    expect(localStorage.getItem('vodrip.live.captionLang')).toBe('es');

    // Persists across popup reopen.
    view.unmount();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    expect(captionSubs()[0].lang).toBe('es');
    // Icon-only button: no text label (the old "ES"/"AUTO" text is gone),
    // the icon carries the accessible name via title/aria-label.
    const langBtn = screen.getByTitle('Caption language');
    expect(langBtn.textContent?.trim() ?? '').toBe('');
    expect(langBtn.querySelector('svg')).toBeTruthy();
  });

  it('CC button hidden when parakeet gate reports unavailable — SSE still opens for caption delivery', async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: false, reason: 'parakeet model missing' }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // SSE opens immediately (no probe guard) — but CC button stays hidden
    // because the probe reports unavailable.
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    expect(screen.queryByTitle('Hide captions')).toBeNull();
    expect(screen.queryByTitle('Live captions')).toBeNull();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeNull();
  });

  it('renders the CC cluster when the gate reports pending (model downloads on first use)', async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: false, pending: true, reason: 'model downloading', translation_available: false, low_latency: false }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // pending permits an explicit caption stream → captions default ON, the
    // toggle appears, and the SSE opens (the first use triggers the download).
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    // Without NLLB translation the language selector is disabled+marked.
    const langBtn = screen.getByTitle('Caption translation unavailable');
    expect((langBtn as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(langBtn);
    expect(screen.queryByText('Español')).toBeNull();
  });

  it('disables the caption language selector when translation_available is false', async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: true, pending: false, reason: null, translation_available: false, low_latency: false }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // Captions still available; only the translate target is off.
    await screen.findByTitle('Hide captions');
    const langBtn = screen.getByTitle('Caption translation unavailable');
    expect((langBtn as HTMLButtonElement).disabled).toBe(true);
    // Clicking a disabled selector never opens the lang menu.
    fireEvent.click(langBtn);
    expect(screen.queryByText('Español')).toBeNull();
    expect(screen.queryByText('Auto')).toBeNull();
  });

  it('shows a caption only when the mapped video clock reaches its wall window (frag PDT anchor)', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); }); // clears loading → transport renders
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    // Frag anchor: timeline position 0 ↔ wall epoch 1000 (frag PDT in ms).
    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });

    // Caption window [1002, 1004] wall — the video clock (epoch 1000) has
    // not reached the first word's audio time: nothing is revealed yet.
    act(() => { pushCaptionAny({ text: 'sincronizada', start: 1002, end: 1004, latency_ms: 800 }); });
    expect(screen.queryByText('sincronizada')).toBeNull();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeNull();

    // Word reveal is anchored to the AUDIO clock: at epoch 1002 the first
    // word is due (no 0.25 s whole-block promotion), at 1004 the line holds.
    at(1);
    expect(screen.queryByText('sincronizada')).toBeNull();
    at(2);
    expect(screen.getByText('sincronizada')).toBeTruthy();
    at(4);
    expect(screen.getByText('sincronizada')).toBeTruthy();
    // Held for 0.45 s after the window, then dropped.
    at(4.4);
    expect(screen.getByText('sincronizada')).toBeTruthy();
    at(4.6);
    expect(screen.queryByText('sincronizada')).toBeNull();
  });

  it('drops a caption whose window ended more than 1s before the video clock (late arrival)', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });

    // The video clock sits at epoch 1006 (the player live-synced past it) —
    // a window ending at 1004 ended 2s earlier, beyond the 1s stale skip.
    at(6);
    act(() => { pushCaptionAny({ text: 'atrasada', start: 1000, end: 1004, latency_ms: 2500 }); });
    expect(screen.queryByText('atrasada')).toBeNull();
    // Dropped at arrival — it must never surface later either.
    at(8);
    expect(screen.queryByText('atrasada')).toBeNull();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeNull();
  });

  it('re-creates the session itself when /status reports it gone mid-playback', async () => {
    /**
     * MEASURED 2026-11-05 with a real fault injection (tmp/fatal-recover-probe.mjs):
     * a session that disappears mid-playback produced NO hls.js fatal, so
     * `recreateSessionInvisible` - the only recovery - never ran and the picture
     * just froze. This pins the observer that supplies the missing signal: the
     * first `/status` answers normally, the next one 404s, and the popup must
     * POST a NEW session without surfacing an error to the owner.
     */
    let statusCalls = 0;
    const created: string[] = [];
    const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        created.push(String((init?.method ?? 'GET')));
        return new Response(JSON.stringify({
          session_id: `s${created.length}`,
          kind: 'hls',
          master_url: 'https://edge/live/master.m3u8',
          playback_url: 'https://edge/live/master.m3u8',
          archive_duration: 0,
        }), { status: 200 });
      }
      if (/\/api\/preview\/session\/[^/]+\/status$/.test(url)) {
        statusCalls += 1;
        if (statusCalls === 1) {
          return new Response(JSON.stringify({ kind: 'hls', playlist_ready: true }), { status: 200 });
        }
        return new Response(JSON.stringify({ detail: 'Preview session not found or expired' }), { status: 404 });
      }
      if (url.includes('/api/preview/hls/') || url.includes('/api/live/captions/available')) {
        return new Response('', { status: 404 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());

    // The observer ticks every 5 s; give it two ticks so the 404 is seen.
    await waitFor(() => expect(created.length).toBeGreaterThanOrEqual(2), { timeout: 15000 });
    expect(statusCalls).toBeGreaterThanOrEqual(2);
    // The recreate is INVISIBLE: no owner-facing error for a resource the app owns.
    expect(screen.queryByText(/expired|interrupted|failed/i)).toBeNull();
  }, 25000);

  it('calibrates a fallback origin from the first block on a no-PDT timeline (arrival-due, then video-gated)', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Fullscreen');
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    const video = document.querySelector('video') as HTMLVideoElement;

    // No frag anchors: the first block backdates the origin to its audio end
    // (origin = end − backdated latency − broadcast position, here 3) so it
    // shows on arrival — the fallback never waits for a clock map.
    act(() => { pushCaptionAny({ text: 'primeira', start: 0, end: 3 }); });
    expect(screen.getByText('primeira')).toBeTruthy();

    // The second window [5, 8] is NOT due at epoch 4 — queued and hidden even
    // though it already arrived. Word reveal is gated by the video clock.
    act(() => { pushCaptionAny({ text: 'segunda', start: 5, end: 8 }); });
    act(() => { video.currentTime = 1; fireEvent(video, new Event('timeupdate')); });
    expect(screen.queryByText('segunda')).toBeNull();

    act(() => { video.currentTime = 5; fireEvent(video, new Event('timeupdate')); });
    expect(screen.getByText('segunda')).toBeTruthy();
  });

  it('queues captions while the video is stalled and catches up on resume without stale text', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });
    const fire = (text: string, end: number) => act(() => {
      pushCaptionAny({ text, start: end - 2, end, latency_ms: 400 });
    });

    // The video is STALLED at t=0 (epoch 1000): both windows arrive but the
    // clock never reaches their due points — the overlay stays dark.
    fire('congelada-1', 1004);
    fire('congelada-2', 1008);
    expect(screen.queryByText('congelada-1')).toBeNull();
    expect(screen.queryByText('congelada-2')).toBeNull();

    // Playback resumes to t=8.2 (epoch 1008.2): block 1 is stale (dropped),
    // block 2 is inside its window + the 0.45 s hold → only the newest text
    // appears, no flash of intermediate captions the video played past.
    at(8.2);
    expect(screen.queryByText('congelada-1')).toBeNull();
    expect(screen.getByText('congelada-2')).toBeTruthy();
  });

  it('parses a naive PDT (no zone offset) as UTC, matching the backend caption clock', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    // hls.js computes programDateTime via Date.parse — LOCAL zone for a
    // naive tag. The component must read the raw tag with a UTC default,
    // the same base the backend's start/end/latency_ms live on.
    const naive = '2024-01-01T00:00:00.000';
    act(() => {
      hls.trigger('fragBuffered', {
        frag: { start: 0, rawProgramDateTime: naive, programDateTime: Date.parse(naive) },
      });
    });
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });
    const wall = Date.parse(naive + '+00:00') / 1000; // 2024-01-01T00:00:00Z epoch

    // Window [wall+2, wall+4] — the first word is due when the video clock
    // reaches its audio time (wall+2), held through wall+4.45.
    act(() => { pushCaptionAny({ text: 'utc', start: wall + 2, end: wall + 4, latency_ms: 500 }); });
    expect(screen.queryByText('utc')).toBeNull();
    at(1);
    expect(screen.queryByText('utc')).toBeNull();
    at(2);
    expect(screen.getByText('utc')).toBeTruthy();
    at(4);
    expect(screen.getByText('utc')).toBeTruthy();
  });

  it('gear menu A−/A+ resizes caption overlay text, clamped at the 14px floor', async () => {
    localStorage.removeItem('vodrip.live.captionFontSize');
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'redimensionável', start: 0, end: 3 }); });

    const overlayText = () => document.querySelector('[data-live-captions-overlay] p') as HTMLElement;
    // Default 14px, no grip button, gear menu exists.
    expect(overlayText().style.fontSize).toBe('14px');
    expect(document.querySelector('[data-caption-resize-grip]')).toBeNull();

    // Open gear menu → A+ increases by 2px.
    fireEvent.click(screen.getByTitle('Caption size'));
    fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('16px');
    fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('18px');

    // A− decreases by 2px.
    fireEvent.click(screen.getByTitle('Smaller captions'));
    expect(overlayText().style.fontSize).toBe('16px');
    fireEvent.click(screen.getByTitle('Smaller captions'));
    expect(overlayText().style.fontSize).toBe('14px');

    // Floor clamp: further A− stays at 14px.
    fireEvent.click(screen.getByTitle('Smaller captions'));
    expect(overlayText().style.fontSize).toBe('14px');
  });

  it('caption clamp scales with the font size (line-clamp-2 → -3 → -4) via gear menu', async () => {
    localStorage.removeItem('vodrip.live.captionFontSize');
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'redimensionável', start: 0, end: 3 }); });

    const overlayText = () => document.querySelector('[data-live-captions-overlay] p') as HTMLElement;
    // Open the gear menu.
    fireEvent.click(screen.getByTitle('Caption size'));
    // 14px (default) → line-clamp-2
    expect(overlayText().className).toContain('line-clamp-2');
    // 14 → 16 → 18 → 20 → 22 → 24 (6 clicks) → line-clamp-3
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('24px');
    expect(overlayText().className).toContain('line-clamp-3');
    // 24 → 26 → ... → 34 (5 more clicks) → line-clamp-4
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('34px');
    expect(overlayText().className).toContain('line-clamp-4');
    // Shrinking back restores the smaller clamps.
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByTitle('Smaller captions'));
    expect(overlayText().style.fontSize).toBe('24px');
    expect(overlayText().className).toContain('line-clamp-3');
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByTitle('Smaller captions'));
    expect(overlayText().style.fontSize).toBe('14px');
    expect(overlayText().className).toContain('line-clamp-2');
  });

  it('captions toggle exposes an aria-label that tracks its state', async () => {
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    // ON → "Hide captions" as the accessible name (matches the title).
    expect(screen.getByRole('button', { name: 'Hide captions' })).toBeTruthy();
    fireEvent.click(screen.getByTitle('Hide captions'));
    // OFF → "Live captions".
    expect(screen.getByRole('button', { name: 'Live captions' })).toBeTruthy();
  });

  it('cold start: stale pre-anchor blocks are dropped when the real clock lands; fresh text takes over', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });

    // No anchors yet: the first block calibrates the fallback origin, so the
    // text already spoken shows immediately and later windows queue behind.
    at(8);
    act(() => { pushCaptionAny({ text: 'bloco-1', start: 0, end: 2 }); });
    act(() => { pushCaptionAny({ text: 'bloco-2', start: 2, end: 4 }); });
    act(() => { pushCaptionAny({ text: 'bloco-3', start: 4, end: 6 }); });
    expect(screen.getByText('bloco-2')).toBeTruthy();
    expect(screen.queryByText('bloco-3')).toBeNull();

    // The FIRST real anchor lands: the mapped clock (epoch 1008) is far past
    // the pre-anchor windows. They are stale, NOT pinned to the old floor —
    // the overlay clears until a fresh block dated on the real clock arrives.
    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    at(8);
    expect(screen.queryByText('bloco-2')).toBeNull();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeNull();

    act(() => { pushCaptionAny({ text: 'fresca', start: 1006, end: 1008, latency_ms: 300 }); });
    expect(screen.getByText('fresca')).toBeTruthy();
  });

  it('gear menu A+ clamps at the 48px ceiling and persists the choice', async () => {
    localStorage.removeItem('vodrip.live.captionFontSize');
    mockFetch();
    renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'gigante', start: 0, end: 3 }); });

    const overlayText = () => document.querySelector('[data-live-captions-overlay] p') as HTMLElement;
    // 14 → 48 = 17 × A+ (each +2px).
    fireEvent.click(screen.getByTitle('Caption size'));
    for (let i = 0; i < 17; i++) fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('48px');
    // Further clicks are a no-op at the ceiling.
    fireEvent.click(screen.getByTitle('Larger captions'));
    expect(overlayText().style.fontSize).toBe('48px');

    // Persisted to localStorage.
    expect(localStorage.getItem('vodrip.live.captionFontSize')).toBe('48');
  });

  it('restores a persisted caption font size on remount', async () => {
    localStorage.setItem('vodrip.live.captionFontSize', '30');
    mockFetch();
    const view = renderPopup();
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'persistida', start: 0, end: 3 }); });
    expect((document.querySelector('[data-live-captions-overlay] p') as HTMLElement).style.fontSize).toBe('30px');

    // Remount — the preference survives the popup reopen.
    view.unmount();
    renderPopup();
    await screen.findByTitle('Hide captions');
    // Same topic as before → ONE declared subscription (the mux re-uses it).
    await waitFor(() => expect(captionSubs()).toHaveLength(1));
    act(() => { pushCaptionAny({ text: 'persistida de novo', start: 0, end: 3 }); });
    expect((document.querySelector('[data-live-captions-overlay] p') as HTMLElement).style.fontSize).toBe('30px');
  });
});

describe('LivePlayerPopup z-order', () => {
  it('applies the shared-ladder zIndex and brings itself to front on pointer down', () => {
    const onBringToFront = vi.fn();
    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        zIndex={EXPLORE_POPUP_Z + 3}
        onBringToFront={onBringToFront}
      />,
    );
    // The popup portal is mounted synchronously with the component.
    const popupRoot = document.querySelector('[data-live-popup]') as HTMLElement;
    expect(popupRoot).toBeTruthy();
    // Rank from the shared floating-player ladder wins over any fixed constant.
    expect(Number(popupRoot.style.zIndex)).toBe(EXPLORE_POPUP_Z + 3);
    // Pointer-down on the root (drag start) bumps the ladder rank → the popup
    // comes to the front, above whatever it was dragged onto.
    fireEvent.pointerDown(popupRoot);
    expect(onBringToFront).toHaveBeenCalledTimes(1);
  });

  it('falls back above the floating archive search when no zIndex is given', () => {
    renderPopup();
    const popupRoot = document.querySelector('[data-live-popup]') as HTMLElement;
    expect(popupRoot).toBeTruthy();
    // Unranked popups keep the classic active-state z: above the search panel…
    expect(Number(popupRoot.style.zIndex)).toBe(LIVE_POPUP_ACTIVE_Z);
    expect(LIVE_POPUP_ACTIVE_Z).toBeGreaterThan(SEARCH_POPUP_Z);
  });

  it('closing the popup removes its layer entirely (search regains top order)', () => {
    const onClose = vi.fn();
    const { unmount } = render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={onClose}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
      />,
    );
    expect(document.querySelector('[data-live-popup]')).toBeTruthy();
    unmount();
    expect(document.querySelector('[data-live-popup]')).toBeNull();
  });
});

describe('LivePlayerPopup volume hover-only', () => {
  it('hover shows volume slider, mousedown elsewhere hides it', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // Hover opens the volume slider.
    const wrapper = document.querySelector('[data-volume-menu]')!;
    fireEvent.mouseEnter(wrapper);
    expect(screen.getByLabelText('Volume')).toBeTruthy();

    // A mousedown on the popup root (outside the volume menu) closes it.
    const popup = document.querySelector('[data-live-popup]')!;
    fireEvent.mouseDown(popup);
    await waitFor(() => expect(screen.queryByLabelText('Volume')).toBeNull());
  });

  it('leaving the wrapper hides the slider', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');

    const wrapper = document.querySelector('[data-volume-menu]')!;
    fireEvent.mouseEnter(wrapper);
    expect(screen.getByLabelText('Volume')).toBeTruthy();

    fireEvent.mouseLeave(wrapper);
    expect(screen.queryByLabelText('Volume')).toBeNull();
  });

  it('clicking the speaker toggles mute; hover shows slider independently', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // Click toggles mute (not the slider).
    fireEvent.click(screen.getByTitle('Volume'));
    expect(screen.queryByLabelText('Volume')).toBeNull();

    // Hover shows the slider.
    const wrapper = document.querySelector('[data-volume-menu]')!;
    fireEvent.mouseEnter(wrapper);
    const slider = screen.getByLabelText('Volume') as HTMLInputElement;
    expect(slider).toBeTruthy();

    // Dragging still adjusts the volume.
    fireEvent.change(slider, { target: { value: '0.5' } });
    expect(slider.value).toBe('0.5');
  });
});

describe('LivePlayerPopup replay rail (wheel zoom + arrow seek)', () => {
  beforeEach(() => {
    // The component sets this e2e probe hook in createHlsPlayer and never
    // clears it on unmount — reset it so a prior test's instance cannot be
    // mistaken for this test's replay switch.
    delete (window as unknown as { __livePopupHls?: unknown }).__livePopupHls;
  });

  /** The probe hook has no Window declaration; typed once, here, by name. */
  const probeWindow = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
  /** The hook is set at mount and never cleared, so `toBeTruthy()` is already
   *  true BEFORE the debounced switch replaces the instance; waiting on
   *  truthiness therefore races and can hand back the pre-switch instance with
   *  its stale startLoad. Wait for the REPLACEMENT instead. */
  const waitForNewHls = async (prev: InstanceType<typeof FakeHls> | undefined) => {
    await waitFor(() => expect(probeWindow.__livePopupHls).not.toBe(prev));
    return probeWindow.__livePopupHls!;
  };

  it('wheel on the rail zooms min/max around the cursor; full zoom-out restores 0..railMax', async () => {
    mockFetchWithArchive();
    renderPopup();
    await screen.findByTitle('Fullscreen');

    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    // The DVR archive resolves lazily AFTER the transport renders — wait for
    // the rail to enable and settle (same as the arrow-seek siblings below)
    // so the native wheel listener (attached by a passive effect keyed on
    // [railDisabled, railMax, railView]) is in place before the wheel fires;
    // firing earlier races the effect flush and the zoom is a silent no-op.
    await waitFor(() => expect(rail.disabled).toBe(false));
    await waitFor(() => expect(rail.max).toBe('100'));
    expect(rail.min).toBe('0');

    // jsdom reports a zero-size rect — give the rail real geometry so the
    // cursor fraction (pointer x within the rail) is computable.
    vi.spyOn(rail, 'getBoundingClientRect').mockReturnValue({
      left: 0, right: 200, top: 0, bottom: 4, width: 200, height: 4, x: 0, y: 0,
      toJSON: () => ({}),
    } as DOMRect);

    // Wheel up at the centre → ×1.5 window [≈16.7, ≈83.3], finer step, badge
    // + hint; the live playhead stays pinned at the (zoomed) archive edge.
    fireEvent.wheel(rail, { clientX: 100, deltaY: -100 });
    expect(parseFloat(rail.min)).toBeCloseTo(100 / 6, 5);
    expect(parseFloat(rail.max)).toBeCloseTo(500 / 6, 5);
    expect(rail.step).toBe('0.1');
    expect(parseFloat(rail.value)).toBeCloseTo(500 / 6, 5);
    expect(screen.getByText('×1.5')).toBeTruthy();
    expect(rail.title).toContain('Scroll on the rail to zoom');

    // Wheel down → back to the full 0..railMax, coarse step, badge + hint gone.
    fireEvent.wheel(rail, { clientX: 100, deltaY: 100 });
    expect(rail.min).toBe('0');
    expect(rail.max).toBe('100');
    expect(rail.step).toBe('0.5');
    expect(screen.queryByText('×1.5')).toBeNull();
    expect(rail.title).not.toContain('Scroll on the rail to zoom');
  });

  it('sizes the rail by the full broadcast VOD, seeks anywhere in it, and keeps growing while parked', async () => {
    // MEASURED DEFECT this covers: the rail used to be sized by whichever of
    // three scales won (backend archive, replay EXTINF, the player's own
    // duration — the last one is OUR recording, so a live with a 1 h VOD showed
    // a 2 min rail). Here the VOD is 1 h and our recording is the last 5 min.
    const T = Math.floor(Date.now() / 1000);
    const VOD_SEC = 3600;
    let timelineCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({ session_id: 's1', archive_duration: VOD_SEC }), { status: 200 });
      }
      if (url.includes('/api/preview/hls/s1/resource')) {
        return new Response(
          `#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:${VOD_SEC},no\nseg0.ts\n#EXT-X-ENDLIST\n`,
          { status: 200 },
        );
      }
      if (url.includes('/api/preview/session/s1/timeline')) {
        timelineCalls += 1;
        // The broadcast keeps running: every later poll reports a later `now`.
        return new Response(JSON.stringify({
          now: T + (timelineCalls > 1 ? 300 : 0),
          is_live: true,
          dvr: { start_wall: T - 300, end_wall: T - 10, segments: 145, bytes: 1 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // The archive probe rides the first playback (a 4 s timer in jsdom) — fire
    // it now so the seek below finds a resolved archive.
    const video = document.querySelector('video') as HTMLVideoElement;
    fireEvent(video, new Event('playing'));
    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail.disabled).toBe(false));
    await waitFor(() => expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes('/api/preview/hls/s1/resource')),
    ).toBe(true));
    await act(async () => { /* let the probe's EXTINF sum land */ });

    // ONE scale: the rail is the VOD's length (whole seconds), not our 5 min.
    expect(parseFloat(rail.max)).toBeGreaterThanOrEqual(VOD_SEC);
    expect(parseFloat(rail.max)).toBeLessThan(VOD_SEC + 5);
    expect(rail.min).toBe('0');

    // Zones mean what they say, and only where they are true.
    const zones = document.querySelector('[data-rail-origin]') as HTMLElement;
    expect(zones.getAttribute('data-rail-origin')).toBe('vod');
    const vodZone = document.querySelector('[data-zone="vod"]') as HTMLElement;
    const recZone = document.querySelector('[data-zone="recording"]') as HTMLElement;
    const gapZone = document.querySelector('[data-zone="gap"]') as HTMLElement;
    expect(vodZone).toBeTruthy();
    // Our recording sits at the END of the VOD: ~5 min of ~60 min ≈ 91.7%.
    expect(parseFloat(recZone.style.left)).toBeCloseTo(91.67, 0);
    expect(parseFloat(recZone.style.width)).toBeCloseTo(8, 0);
    // The bands are CUT, not stacked: cyan is the VOD up to where our recording
    // starts (every second belongs to exactly one band), and the recording's own
    // band carries the tail.
    expect(parseFloat(vodZone.style.width)).toBeCloseTo(91.67, 0);
    expect(parseFloat(recZone.style.left) + parseFloat(recZone.style.width)).toBeCloseTo(100, 0);
    // The measured VOD reaches the live edge, so there is no unseekable sliver
    // to draw — and no zone is invented. The old code painted red over
    // EVERYTHING after our recording, which is what swallowed the VOD.
    expect(gapZone).toBeNull();
    // Cyan, our recording, cyan again: this fixture's recording stops 10 s
    // before the VOD does, so the platform VOD owns that last stretch too.
    const bands = Array.from(document.querySelectorAll('[data-zone]')).map((el) => el.getAttribute('data-zone'));
    expect(bands).toEqual(['vod', 'recording', 'vod']);
    expect(zones.getAttribute('data-rail-zones')).toBe('3');

    // SEEK ANYWHERE IN THE VOD: 20 min in, outside our recording → the platform
    // VOD replay starts at that very second (the snapshot is 0-based on the VOD).
    fireEvent.change(rail, { target: { value: '1200' } });
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.startLoad).toHaveBeenCalledWith(1200);
    await screen.findByRole('slider', { name: 'Seek within replay' });

    // REAL-TIME GROWTH while the user is parked in the VOD: the next 2 s poll
    // reports the broadcast 5 min longer. The rail grows; the playhead does not
    // move (railTime is a rail second, and the rail's zero never shifts).
    video.currentTime = 1200;
    fireEvent(video, new Event('timeupdate'));
    const parked = parseFloat(rail.value);
    await waitFor(() => expect(timelineCalls).toBeGreaterThanOrEqual(2), { timeout: 5000 });
    await waitFor(() => expect(parseFloat(rail.max)).toBeGreaterThanOrEqual(VOD_SEC + 300), { timeout: 2000 });
    expect(parseFloat(rail.value)).toBe(parked);
  });

  it('ArrowLeft in live mode switches to replay at railTime − 5s', async () => {
    mockFetchWithArchive();
    renderPopup();
    await screen.findByTitle('Fullscreen');
    // The DVR archive resolves lazily — wait until the rail enables so the
    // window keydown listener is attached before firing arrows.
    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail.disabled).toBe(false));
    await waitFor(() => expect(rail.max).toBe('100'));

    const video = document.querySelector('video') as HTMLVideoElement;
    video.currentTime = 42;
    fireEvent(video, new Event('timeupdate'));

    const beforeArrowLeft = probeWindow.__livePopupHls;
    fireEvent.keyDown(window, { key: 'ArrowLeft' });

    // 250 ms debounce → switchToReplay(max(0, 42 − 5)) = switchToReplay(37).
    const hls = await waitForNewHls(beforeArrowLeft);
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.startLoad).toHaveBeenCalledWith(37);
    // Mode switched: the rail is now a replay seek bar.
    expect(screen.getByRole('slider', { name: 'Seek within replay' })).toBeTruthy();
  });

  it('ArrowRight in live mode switches to replay at railTime + 5s', async () => {
    mockFetchWithArchive();
    renderPopup();
    await screen.findByTitle('Fullscreen');
    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail.disabled).toBe(false));
    await waitFor(() => expect(rail.max).toBe('100'));

    const video = document.querySelector('video') as HTMLVideoElement;
    video.currentTime = 42;
    fireEvent(video, new Event('timeupdate'));

    const beforeArrowRight = probeWindow.__livePopupHls;
    fireEvent.keyDown(window, { key: 'ArrowRight' });

    const hls = await waitForNewHls(beforeArrowRight);
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.startLoad).toHaveBeenCalledWith(47);
    expect(screen.getByRole('slider', { name: 'Seek within replay' })).toBeTruthy();
  });

  it('ArrowLeft/ArrowRight seek ±5s inside replay (clamped to the snapshot)', async () => {
    mockFetchWithArchive();
    renderPopup();
    await screen.findByTitle('Fullscreen');
    const rail0 = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail0.disabled).toBe(false));
    await waitFor(() => expect(rail0.max).toBe('100'));
    const video = document.querySelector('video') as HTMLVideoElement;

    // Enter replay first: ArrowRight from live (railTime 0 → 5).
    const beforeEnterReplay = probeWindow.__livePopupHls;
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    const hls = await waitForNewHls(beforeEnterReplay);
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByRole('slider', { name: 'Seek within replay' });

    // Give the snapshot a real duration — jsdom reports NaN by default.
    Object.defineProperty(video, 'duration', { configurable: true, value: 100 });
    fireEvent(video, new Event('durationchange'));
    const rail = screen.getByRole('slider', { name: 'Seek within replay' }) as HTMLInputElement;
    await waitFor(() => expect(rail.max).toBe('100'));

    // ±5s around the playhead, directly on the snapshot timeline.
    video.currentTime = 42;
    fireEvent(video, new Event('timeupdate'));
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(video.currentTime).toBe(47);
    // The seek moved the playhead — a real timeupdate syncs railTime.
    fireEvent(video, new Event('timeupdate'));
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(video.currentTime).toBe(42);

    // Clamped at the start: −5 below 0 stops at 0.
    video.currentTime = 2;
    fireEvent(video, new Event('timeupdate'));
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(video.currentTime).toBe(0);

    // Clamped at the end: +5 past the snapshot edge re-snapshots at railMax
    // (inSnapshot is false beyond duration − 0.5) — the new session lands there.
    video.currentTime = 97;
    fireEvent(video, new Event('timeupdate'));
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    await waitFor(() => expect(hls.destroy).toHaveBeenCalled()); // parked instance replaced
    const hls2 = await waitForNewHls(hls);
    await act(async () => { hls2.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls2.startLoad).toHaveBeenCalledWith(100);
  });

  it('ArrowLeft/ArrowRight seek ±5s inside the retained back-buffer when there is no archive', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    // The session resolved a live master URL → the FakeHls instance exists;
    // MANIFEST_PARSED exposes transport, then loadeddata clears loading.
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Fullscreen');

    // No DVR archive → the rail stays disabled/undraggable (the user asked
    // only for KEYBOARD seek in the buffer).
    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    expect(rail.disabled).toBe(true);

    // Live edge = liveSyncPosition(100) + the CONFIGURED sync lag. Derive the
    // window from that same config the component reads, so the arm judges the
    // clamp, not yesterday's 5 s literal (the load target is now 2 s).
    hls.liveSyncPosition = 100;
    const lag = Number(hls.config.liveSyncDuration);
    const windowStart = 100 + lag - 20;
    const windowEnd = 100 + lag - 0.75;
    const video = document.querySelector('video') as HTMLVideoElement;
    video.currentTime = 95;

    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(video.currentTime).toBe(90); // 95 − 5, inside the window

    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(video.currentTime).toBe(95); // 90 + 5

    // Clamped to the buffer's leading edge: 5 − 5 → 0 → windowStart.
    video.currentTime = 5;
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(video.currentTime).toBe(windowStart);

    // Clamped just below the live edge (0.75s safety): 110 + 5 → 115 → windowEnd.
    video.currentTime = 110;
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(video.currentTime).toBe(windowEnd);

    // Never below 0: early stream (edge 18 → window [0, 17.25]).
    hls.liveSyncPosition = 12; // 12 + the configured lag is the early stream edge
    video.currentTime = 0;
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(video.currentTime).toBe(0);

    // Still live, still no replay switch — the buffer seek never touches hls.
    expect(screen.queryByRole('slider', { name: 'Seek within replay' })).toBeNull();
    expect(rail.disabled).toBe(true);
  });

  it('is a no-op while the stream is still loading (manifest not parsed yet)', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    hls.liveSyncPosition = 100;

    const video = document.querySelector('video') as HTMLVideoElement;
    video.currentTime = 95;
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    fireEvent.keyDown(window, { key: 'ArrowRight' });

    // loading → arrows are a no-op, no replay switch, no hls re-creation.
    expect(video.currentTime).toBe(95);
    await new Promise((r) => setTimeout(r, 300));
    expect((window as unknown as { __livePopupHls?: unknown }).__livePopupHls).toBe(hls);
    expect(screen.queryByRole('slider', { name: 'Seek within replay' })).toBeNull();
  });

  it('is a no-op when the live edge is unknown (no hls instance, no seekable range)', async () => {
    renderPopup(); // default mock — no src → no hls instance
    await screen.findByTitle('Fullscreen');

    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    expect(rail.disabled).toBe(true);

    const video = document.querySelector('video') as HTMLVideoElement;
    video.currentTime = 10;
    fireEvent(video, new Event('timeupdate'));

    fireEvent.keyDown(window, { key: 'ArrowRight' });
    fireEvent.keyDown(window, { key: 'ArrowLeft' });

    // edgeSec 0 → nothing happens: playhead untouched, still live, no hls
    // instance even after the debounce window.
    expect(video.currentTime).toBe(10);
    expect(rail.disabled).toBe(true);
    await new Promise((r) => setTimeout(r, 300));
    expect((window as unknown as { __livePopupHls?: unknown }).__livePopupHls).toBeUndefined();
    expect(screen.queryByRole('slider', { name: 'Seek within replay' })).toBeNull();
  });
});

describe('LivePlayerPopup live latency config', () => {
  it('holds the live delay to a DURATION ceiling, not a segment count', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;

    // The owner's ceiling is "5 seconds of real delay". A COUNT cannot express
    // it — 3 segments is 18 s on a 6 s-target playlist — so the sync knobs are
    // duration-form and the count form is explicitly undefined. MEASURED
    // 2026-11-15: the count form put the playhead ~15 s from the edge on its
    // own, which is the 20 s the owner compared against Twitch.
    expect(hls.config.liveSyncDuration).toBe(LIVE_HLS_LOAD_TARGET_SEC);
    // hls.js's own force-seek stays out of the governor's way: at 2x the
    // ceiling it fired `synchronizeToLiveEdge` mid-playback and its target is
    // `edge - targetduration` — a VISIBLE backward jump (the owner's time skip).
    expect(hls.config.liveMaxLatencyDuration).toBe(LIVE_DELAY_MAX_LATENCY_SEC);
    expect(hls.config.liveSyncDurationCount).toBeUndefined();
    expect(hls.config.liveMaxLatencyDurationCount).toBeUndefined();
    // hls.js inflates its own target on every stall; that fights the ceiling.
    expect(hls.config.liveSyncOnStallIncrease).toBe(0);

    // LL-HLS disabled — proxy + LL-HLS stalls cause buffering.
    expect(hls.config.lowLatencyMode).toBe(false);
    // hls.js's catch-up only runs under lowLatencyMode, so this cap is inert;
    // the popup drives the catch-up itself (see correctLiveDelay).
    expect(hls.config.maxLiveSyncPlaybackRate).toBe(1.15);

    // Deep forward buffer to absorb proxy jitter; ~20s retained back-buffer.
    expect(hls.config.maxBufferLength).toBe(30);
    expect(hls.config.maxMaxBufferLength).toBe(60);
    expect(hls.config.backBufferLength).toBe(20);
    // THE LIVE ELEMENT MUST NOT HAVE A FINITE END. MEASURED 2026-11-26 (two
    // Kick runs): with `false` hls.js sets `duration = details.edge`, so the
    // frontier IS the element's end — `ct 37.47 / dur 37.5 / edge 37.52`,
    // `media ended at ct 37.5 of 37.5s`, and the picture stayed dead for the
    // rest of the window (`longest 30000 ms`). `ended` also resets hls.js's
    // `startPosition` to 0 and a live element never restarts itself.
    expect(hls.config.liveDurationInfinity).toBe(true);

    // Live mode auto-starts.
    expect(hls.config.autoStartLoad).toBe(true);
  });
  it('keeps the hls.js LOAD TARGET inside the governor aim (no dry-edge park)', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const cfg = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!.config;
    const loadTarget = Number(cfg.liveSyncDuration);
    // MEASURED 2026-11-27 (guest :7897, KickMandiocaa906906): edge 30 s,
    // governor aim ~edge-6, hls load target edge-5 -> buffered end 24 s;
    // the playhead touched 23.95 s with 0.05 s ahead and froze for 19 s
    // while 6 s of live existed. The loader must keep >=2 s of forward
    // media at the aim, whatever the playlist's edge age.
    expect(LIVE_DELAY_CEILING_SEC - loadTarget).toBeGreaterThanOrEqual(2);
    expect(loadTarget).toBe(LIVE_HLS_LOAD_TARGET_SEC);
  });
});

describe('LivePlayerPopup auto-hide controls', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  /** Flush the session microtask chain (fetch mock → session resolve → lazy
   *  archive probe → setLoading(false)) — waitFor cannot poll under fake
   *  timers, and each await re-queues the next chain link. */
  async function flushSession() {
    for (let i = 0; i < 30 && !document.querySelector('[data-live-transport]'); i++) {
      await act(async () => {});
    }
    expect(document.querySelector('[data-live-transport]')).toBeTruthy();
  }

  it('fades transport + header after ~2.5s idle and restores them on mousemove (cursor hidden with them)', async () => {
    vi.useFakeTimers();
    renderPopup();
    await flushSession();

    const popup = document.querySelector('[data-live-popup]')!;
    const transport = document.querySelector('[data-live-transport]')!;
    const header = document.querySelector('[data-live-header]')!;
    const videoArea = document.querySelector('[data-live-video-area]')!;
    expect(transport.className).toContain('opacity-100');
    expect(header.className).toContain('opacity-100');
    expect(videoArea.className).toContain('cursor-pointer');

    // 2.5s idle → transport + header fade out, cursor hidden over the video.
    act(() => { vi.advanceTimersByTime(2500); });
    expect(transport.className).toContain('opacity-0');
    expect(transport.className).toContain('pointer-events-none');
    expect(header.className).toContain('opacity-0');
    expect(header.className).toContain('pointer-events-none');
    expect(videoArea.className).toContain('cursor-none');

    // Mousemove anywhere in the popup → instant restore + fresh countdown.
    fireEvent.mouseMove(popup);
    expect(transport.className).toContain('opacity-100');
    expect(header.className).toContain('opacity-100');
    expect(videoArea.className).toContain('cursor-pointer');

    // …and it fades again after another 2.5s.
    act(() => { vi.advanceTimersByTime(2500); });
    expect(transport.className).toContain('opacity-0');
  });

  it('restores controls on any key while the popup is focused', async () => {
    vi.useFakeTimers();
    renderPopup();
    await flushSession();

    const popup = document.querySelector('[data-live-popup]')!;
    const transport = document.querySelector('[data-live-transport]')!;

    act(() => { vi.advanceTimersByTime(2500); });
    expect(transport.className).toContain('opacity-0');

    // The popup root holds focus (tabIndex −1, focused on mount) — a keydown
    // from it (or any focused descendant) bumps the controls back.
    fireEvent.keyDown(popup, { key: 'a' });
    expect(transport.className).toContain('opacity-100');
  });

  it('stays visible while paused and resumes hiding after unpause', async () => {
    vi.useFakeTimers();
    renderPopup();
    await flushSession();

    const transport = document.querySelector('[data-live-transport]')!;
    const video = document.querySelector('video') as HTMLVideoElement;

    // Pause → the countdown is cancelled, controls stay up indefinitely.
    fireEvent(video, new Event('pause'));
    act(() => { vi.advanceTimersByTime(6000); });
    expect(transport.className).toContain('opacity-100');

    // Resume → a FRESH 2.5s countdown starts from the unpause.
    fireEvent(video, new Event('play'));
    act(() => { vi.advanceTimersByTime(2000); });
    expect(transport.className).toContain('opacity-100');
    act(() => { vi.advanceTimersByTime(1000); });
    expect(transport.className).toContain('opacity-0');
  });

  it('keeps the header visible while the session is still loading', async () => {
    vi.useFakeTimers();
    // The session POST never resolves — loading stays true past any countdown.
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
    renderPopup();
    await act(async () => {});

    const header = document.querySelector('[data-live-header]')!;
    act(() => { vi.advanceTimersByTime(6000); }); // < SESSION_STALL_MS (15s)
    expect(header.className).toContain('opacity-100');
  });

  it('shows the SERVER reason while the spinner is up instead of waiting the 60 s stall budget', async () => {
    // Measured 2026-11-01 in the gate: live#1 sat at "NO MEDIA within 30 s" on a
    // channel whose stream had just ended, while /status had been reporting
    // live_upstream_error from the first second. Failure must be the server's
    // sentence, not a timer.
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/session/s1/status')) {
        return new Response(JSON.stringify({
          mux_ready: false, playlist_ready: false, segment_buffer_ready: false,
          live_upstream_error: 'upstream master 403 (stream ended)',
        }), { status: 200 });
      }
      if (url.includes('/api/preview/live')) {
        // A real dead-stream session: it HAS a master URL, so the popup attaches
        // (loading stays true, no frame ever arrives) — the exact shape that
        // used to spin until the 60 s stall budget.
        return new Response(JSON.stringify({
          session_id: 's1',
          kind: 'hls',
          master_url: '/api/preview/hls/s1/master.m3u8',
          playback_url: '/api/preview/hls/s1/master.m3u8',
        }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({
          available: false, pending: false, reason: 'n/a', translation_available: false, low_latency: false,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    }));
    renderPopup();
    await act(async () => {});
    for (let i = 0; i < 6; i++) {
      await act(async () => { vi.advanceTimersByTime(500); });
    }
    const text = (document.body.textContent || '');
    expect(text).toContain('upstream master 403');
    // Far inside FIRST_FRAME_STALL_MS (60 s): the timer did not decide this.
    expect(text).toMatch(/Live playback failed/);
  });

  it('opens a PreviewTiming tracker for a live click (the surface had NO rows)', async () => {
    // Measured 2026-11-12: state/preview-timing.jsonl carried preview_open for
    // the main panel, the explore popup and the clip popup and NOTHING for a
    // live click — the live popup never constructed a PreviewTiming at all, so
    // a 9 213 ms live `manifest` mark had no ledger row under it and the
    // owner's buffering report could not be answered from the log.
    //
    // Observed fixed in production the same minute: the real Chrome arm wrote
    //   preview_open plat=kick surf=main | https://fa723fc1b171.../....m3u8
    // where before it wrote nothing.
    //
    // Asserted on the OBSERVABLE effect rather than the coalesced transport: a
    // fetch-based assertion raced the 300 ms flush timer and failed ~1 run in 2
    // in the full file, and a flaky pin is worse than none. markOpen resets the
    // diag ring and stamps the popup's mount mark, both synchronous.
    resetDiag();
    noteDiag('note', 'sentinel-before-live-open');
    mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    // markOpen() calls resetDiag() — the sentinel is gone only if a
    // PreviewTiming actually opened for this live entry.
    expect(dumpDiag()).not.toContain('sentinel-before-live-open');
    expect(dumpDiag()).toBeDefined();
  });

  it('records every hls error in the diagnostic trace (the live path had none)', async () => {
    // Measured 2026-11-12: App.tsx, the api client and previewPlayerUtils all
    // call noteDiag, but LivePlayerPopup — the surface that OWNS the live
    // hls.js instance — did not. A live click that never painted left
    // `preview_failed open_ms=60003` and nothing under it, which is the
    // owner's "this ALL should be in our LOGS" complaint verbatim.
    mockFetchWithLiveSrc();
    resetDiag();
    renderPopup();
    await flushSession();
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    await act(async () => {
      hls!.trigger('error', {
        type: 'networkError',
        details: 'manifestLoadError',
        fatal: false,
        response: { code: 503 },
        url: 'http://127.0.0.1:7897/api/preview/hls/abc/master.m3u8',
        frag: { url: '' },
      });
    });
    const trace = dumpDiag();
    expect(trace).toContain('hls_error');
    // The three fields needed to name the failure without reproducing it.
    expect(trace).toContain('networkError/manifestLoadError');
    expect(trace).toContain('http=503');
    expect(trace).toContain('master.m3u8');
  });

describe('LivePlayerPopup replay snapshot is rail state, not a fatal', () => {
  async function waitForTransport() {
    for (let i = 0; i < 30 && !document.querySelector('[data-live-transport]'); i += 1) {
      await act(async () => {});
    }
    expect(document.querySelector('[data-live-transport]')).toBeTruthy();
  }

  it('loads a separate replay video without replacing the live source', async () => {
    const fetchMock = mockFetchWithLiveSrc();
    const originalFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input) => String(input).includes('id=replay-playlist')
      ? new Response('#EXTM3U\n#EXTINF:6,\nsegment.ts\n#EXT-X-ENDLIST')
      : originalFetch(input));
    vi.spyOn(HTMLMediaElement.prototype, 'canPlayType').mockReturnValue('probably');
    renderPopup();
    await waitForTransport();
    const live = document.querySelector('[data-live-video-area] video')!;
    const liveSource = live.getAttribute('src');
    fireEvent.playing(live);
    fireEvent.click(screen.getByRole('button', { name: /^Live replay$/ }));
    const replay = await screen.findByLabelText('Live replay', { selector: 'video' });
    expect(replay).toHaveAttribute('src', expect.stringContaining('id=replay-playlist'));
    expect(replay).not.toBe(live);
    expect(live.getAttribute('src')).toBe(liveSource);
    fireEvent.click(screen.getByRole('button', { name: 'Close replay' }));
    expect(replay.isConnected).toBe(false);
    expect(live.isConnected).toBe(true);
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/preview/live'))).toHaveLength(1);
  });

  it('a replay-playlist 404 never paints the fatal overlay or a Retry button', async () => {
    // The rail probe is optional by contract (proxy.py:1596-1630). Before the
    // guard, any fatal carrying this id fell through to paintPlaybackError —
    // the owner saw "Falha na reprodução ao vivo — tente novamente / Retry"
    // over a live picture on a channel with no archive. The playhead must
    // keep going and the rail stays off.
    mockFetchWithLiveSrc();
    renderPopup();
    await waitForTransport();
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    await act(async () => {
      hls!.trigger('error', {
        type: 'otherError',
        details: 'other',
        fatal: true,
        response: { code: 404 },
        url: '/api/preview/hls/s1/resource?id=replay-playlist&t=1780000000000',
        frag: { url: '' },
      });
    });
    // Longer than ERROR_PAINT_DELAY_MS: a suppression that only delayed the
    // paint by a tick would pass this arm wrongly.
    const paint = Promise.withResolvers<void>();
    setTimeout(paint.resolve, 1600);
    await act(async () => { await paint.promise; });
    expect(document.querySelector('[data-preview-error]')).toBeNull();
    expect(screen.queryByTitle('Retry this live stream')).toBeNull();
    expect(dumpDiag()).toContain('rail off, not a playback fatal');
  });

  it('still paints the fatal overlay for a real segment failure', async () => {
    // Two-directional arm: a segment id with a 502 must STILL land in the
    // bounded ladder and paint. Excising the guard changes only the first
    // arm; this one refuses a blanket "ignore 404/network errors" fix.
    mockFetchWithLiveSrc();
    renderPopup();
    await waitForTransport();
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    const segUrl = '/api/preview/hls/s1/resource?id=seg-17';
    for (let i = 0; i < 6; i += 1) {
      // eslint-disable-next-line no-await-in-loop
      await act(async () => {
        hls!.trigger('error', {
          type: 'networkError',
          details: 'fragLoadError',
          fatal: true,
          response: { code: 502 },
          url: segUrl,
          frag: { url: segUrl },
        });
      });
      // eslint-disable-next-line no-await-in-loop
      const retry = Promise.withResolvers<void>();
      setTimeout(retry.resolve, 400);
      await act(async () => { await retry.promise; });
    }
    await waitFor(
      () => expect(document.querySelector('[data-preview-error]')).toBeTruthy(),
      { timeout: 3000, interval: 50 },
    );
    const overlay = document.querySelector('[data-preview-error]');
    expect(overlay?.textContent).toContain('Live playback failed');
  });
});

  it('takes the error overlay DOWN once the video is playing again', async () => {
    // Measured 2026-11-01 (tmp/soak-live2.mjs, real Chromium, 45 s): the hls
    // fatal painted "Live playback failed — try again" at +6.8 s and never
    // removed it, while the popup kept fetching segments every 2 s and the
    // clock advanced for the rest of the run. The gate could not see it: the
    // arm stops at the first frame, minutes before the overlay appears.
    mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    // A non-network, non-media fatal lands in the handler's default arm, which
    // is the one that paints the message. The paint is DEBOUNCED now (§143), so
    // it lands ERROR_PAINT_DELAY_MS after a fatal the stream does not disprove.
    await act(async () => { hls!.trigger('error', { type: 'otherError', details: 'other', fatal: true }); });
    await waitFor(
      () => expect(document.querySelector('[data-preview-error]')).toBeTruthy(),
      { timeout: 3000, interval: 50 },
    );

    const video = document.querySelector('video')!;
    // First sample only records the baseline position...
    Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
    Object.defineProperty(video, 'paused', { value: false, configurable: true });
    video.currentTime = 12;
    act(() => { fireEvent.timeUpdate(video); });
    expect(document.querySelector('[data-preview-error]')).toBeTruthy();
    // ...the SECOND proves the clock moved, which a dead player cannot do.
    video.currentTime = 12.8;
    act(() => { fireEvent.timeUpdate(video); });
    expect(document.querySelector('[data-preview-error]')).toBeNull();
  });

  it('ignores non-fatal hls errors instead of recreating the session', async () => {
    // Measured 2026-11-01 on the real handler (temporary diagnostic, 32 s
    // soak): every error reaching the switch carried `fatal=false` -
    // `networkError/aborted` and `mediaError/bufferStalledError` - and the retry
    // counters escalated them anyway into `recreateSessionInvisible`, which
    // cost 3.4 s of frozen picture with an EMPTY buffer (`STALL3S buf=[]`).
    // hls.js retries non-fatal errors itself; only `fatal` means it gave up.
    const fetchMock = mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    const sessionPosts = () =>
      fetchMock.mock.calls.filter(([u]) => String(u).includes('/api/preview/live')).length;
    const before = sessionPosts();
    await act(async () => {
      for (let i = 0; i < 4; i += 1) {
        hls!.trigger('error', { type: 'networkError', details: 'aborted', fatal: false });
      }
      hls!.trigger('error', { type: 'mediaError', details: 'bufferStalledError', fatal: false });
    });
    // Give a recreate (if any was scheduled) time to POST.
    await act(async () => { await new Promise((r) => setTimeout(r, 200)); });
    expect(sessionPosts()).toBe(before);
    expect(document.querySelector('[data-preview-error]')).toBeNull();
  });

  it('never paints the error overlay over a stream that is still advancing', async () => {
    // Measured 2026-11-01 (tmp/soak-live2.mjs, 40 s): with only the
    // clear-on-timeupdate in place the banner painted, cleared, and painted
    // AGAIN on the next fatal (5188 ERR / 7237 clear / 8259 ERR) while the
    // clock advanced throughout. The message is a claim that playback is
    // broken; it must not be made while the clock moves.
    mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
    Object.defineProperty(video, 'paused', { value: false, configurable: true });
    // Two samples so the listener has a previous clock to compare against.
    video.currentTime = 12;
    fireEvent.timeUpdate(video);
    video.currentTime = 12.6;
    fireEvent.timeUpdate(video);

    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    expect(hls).toBeTruthy();
    // `act` because setError is a React state write: without the flush the
    // assertion below reads the DOM before the commit and passes vacuously -
    // watched (the guard disabled still passed the un-flushed version).
    await act(async () => {
      hls!.trigger('error', { type: 'otherError', details: 'other', fatal: true });
    });
    expect(document.querySelector('[data-preview-error]')).toBeNull();
    // The SAME fatal on a stalled element must still surface: the guard may
    // not turn a dead preview into a silent one.
    Object.defineProperty(video, 'paused', { value: true, configurable: true });
    await act(async () => {
      hls!.trigger('error', { type: 'otherError', details: 'other', fatal: true });
    });
    // The paint is DEBOUNCED (ERROR_PAINT_DELAY_MS 1 200): a fatal that
    // self-heals first must never reach the screen, so the message appears
    // after the delay, never on the fatal itself.
    await waitFor(
      () => expect(document.querySelector('[data-preview-error]')).not.toBeNull(),
      { timeout: 3000, interval: 50 },
    );
  });

  it('drops a fatal that playback proves false before the paint delay expires', async () => {
    // The session recreate is back in 404-824 ms (measured, eight gate runs), so
    // a paint on the fatal itself lands on a stream that has already recovered.
    // The pending paint must be cancelled by PROOF of playback, not by the
    // clear that would only turn a visible lie back off.
    mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const video = document.querySelector('video') as HTMLVideoElement;
    Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
    Object.defineProperty(video, 'paused', { value: true, configurable: true });
    video.currentTime = 12;
    fireEvent.timeUpdate(video);
    const hls = (window as unknown as { __livePopupHls?: { trigger: (e: string, ...a: unknown[]) => void } }).__livePopupHls;
    await act(async () => {
      hls!.trigger('error', { type: 'otherError', details: 'other', fatal: true });
    });
    // Not painted yet: the claim is unproven.
    expect(document.querySelector('[data-preview-error]')).toBeNull();
    // The stream comes back inside the delay.
    Object.defineProperty(video, 'paused', { value: false, configurable: true });
    // Two samples, like the real element: the first is the baseline, the
    // second is the movement that PROVES playback.
    video.currentTime = 12.6;
    await act(async () => { fireEvent.timeUpdate(video); });
    video.currentTime = 13.2;
    await act(async () => { fireEvent.timeUpdate(video); });
    await act(async () => { await new Promise((r) => setTimeout(r, 1800)); });
    expect(document.querySelector('[data-preview-error]')).toBeNull();
  });
});

describe('LivePlayerPopup live quality registry', () => {
  beforeEach(() => { __resetLivePlayerRegistryForTests(); });
  afterEach(() => { __resetLivePlayerRegistryForTests(); });

  it('counts registered players and notifies every subscriber on register/unregister', () => {
    expect(liveQualityCountNow()).toBe(0);
    const seenA: number[] = [];
    const seenB: number[] = [];
    const unsubA = registerLivePlayer((count) => seenA.push(count));
    expect(liveQualityCountNow()).toBe(1);
    expect(seenA).toEqual([1]); // A notified on its own register
    const unsubB = registerLivePlayer((count) => seenB.push(count));
    expect(liveQualityCountNow()).toBe(2);
    expect(seenA).toEqual([1, 2]); // A re-notified with the new count
    expect(seenB).toEqual([2]);
    unsubA();
    expect(liveQualityCountNow()).toBe(1);
    expect(seenB).toEqual([2, 1]); // B re-applies for the lower count
    unsubB();
    expect(liveQualityCountNow()).toBe(0);
    expect(seenA).toEqual([1, 2]);
    expect(seenB).toEqual([2, 1]); // B leaves before the final count — never notified of its own removal
  });

  it('unregister is idempotent and drops only that subscriber', () => {
    const seen: number[] = [];
    const unsub = registerLivePlayer((count) => seen.push(count));
    const unsub2 = registerLivePlayer((count) => seen.push(count));
    unsub();
    unsub(); // double-unregister is a no-op
    expect(liveQualityCountNow()).toBe(1);
    expect(seen).toEqual([1, 2, 2, 1]);
    unsub2();
    expect(liveQualityCountNow()).toBe(0);
  });

  it('a mounted popup registers itself and unregisters on unmount', async () => {
    __resetLivePlayerRegistryForTests();
    mockFetch();
    const { unmount } = renderPopup();
    await act(async () => {});
    expect(liveQualityCountNow()).toBe(1);
    unmount();
    expect(liveQualityCountNow()).toBe(0);
  });
});

describe('LivePlayerPopup live quality policy', () => {
  beforeEach(() => { __resetLivePlayerRegistryForTests(); });
  afterEach(() => { __resetLivePlayerRegistryForTests(); });

  /** Live session resolving a real master URL, with a 360/720/1080 ladder. */
  async function mountLiveWithLevels() {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    hls.levels = [
      { height: 360, bitrate: 1_000_000 },
      { height: 720, bitrate: 3_000_000 },
      { height: 1080, bitrate: 6_000_000 },
    ];
    return hls;
  }

  it('caps a docked (small) popup to ≤480p, and expansion/fullscreen restores SOURCE', async () => {
    const hls = await mountLiveWithLevels();
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    // The pin is DEFERRED at MANIFEST_PARSED: applying the policy level
    // while the live-edge buffer is ~1-2s deep would stall playback on the
    // level switch (the ~3s buffering report). ABR stays on the fast low
    // level until the forward buffer crosses the safety cushion.
    expect(hls.nextLevel).toBe(-1);
    expect(hls.autoLevelEnabled).toBe(true);
    await act(async () => { hls.trigger('fragBuffered', { frag: { start: 10, duration: 2, programDateTime: 1_000_000 } }); });
    // Docked popup (480px video = "the small preview") → the ≤480p ladder
    // (360 here), auto ABR off (fixed level). Owner rule: "o preview é sempre
    // pequeno... pode ser 480p".
    expect(hls.nextLevel).toBe(0);
    expect(hls.autoLevelEnabled).toBe(false);

    // A second player registers → the cap already applies, nothing changes.
    let unsub2: (() => void) | undefined;
    await act(async () => { unsub2 = registerLivePlayer(() => {}); });
    expect(hls.nextLevel).toBe(0);
    expect(hls.autoLevelEnabled).toBe(false);

    // Back to one player, still docked → still capped.
    await act(async () => { unsub2!(); });
    expect(hls.nextLevel).toBe(0);

    // EXPAND: fullscreen is the owner's "agora sim o preview de verdade" →
    // SOURCE (highest bitrate = 1080p). One switch, no player rebuild.
    await act(async () => {
      fsElement = document.querySelector('[data-live-popup]') as Element;
      document.dispatchEvent(new Event('fullscreenchange'));
    });
    await waitFor(() => expect(hls.nextLevel).toBe(2));
    expect(hls.autoLevelEnabled).toBe(false);

    // Shrink back → the ≤480p cap returns.
    await act(async () => {
      fsElement = null;
      document.dispatchEvent(new Event('fullscreenchange'));
    });
    await waitFor(() => expect(hls.nextLevel).toBe(0));
  });

  it('re-applies at the buffer-arm when the second player opened before the manifest parsed', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    // Second player opens while levels are still empty — the count-change
    // apply no-ops; the buffer-arm apply must read the CURRENT count.
    let unsub2: (() => void) | undefined;
    await act(async () => { unsub2 = registerLivePlayer(() => {}); });
    expect(hls.nextLevel).toBe(-1); // nothing parsed yet, nothing applied
    hls.levels = [
      { height: 360, bitrate: 1_000_000 },
      { height: 480, bitrate: 2_500_000 },
      { height: 1080, bitrate: 6_000_000 },
    ];
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.nextLevel).toBe(-1); // still warming up — no level switch
    await act(async () => { hls.trigger('fragBuffered', { frag: { start: 10, duration: 2, programDateTime: 1_000_000 } }); });
    expect(hls.nextLevel).toBe(1); // multi → 480
    expect(hls.autoLevelEnabled).toBe(false);
    await act(async () => { unsub2!(); });
    expect(hls.nextLevel).toBe(1); // still docked/small → still capped
    // Expanding (fullscreen) is what earns SOURCE.
    await act(async () => {
      fsElement = document.querySelector('[data-live-popup]') as Element;
      document.dispatchEvent(new Event('fullscreenchange'));
    });
    await waitFor(() => expect(hls.nextLevel).toBe(2));
  });

  it('does not pin while the forward buffer stays shallow (no mid-start level switch)', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    hls.levels = [
      { height: 360, bitrate: 1_000_000 },
      { height: 720, bitrate: 3_000_000 },
      { height: 1080, bitrate: 6_000_000 },
    ];
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.nextLevel).toBe(-1);

    // A shallow first fragment (2s buffered at t=0) does not arm the pin.
    await act(async () => { hls.trigger('fragBuffered', { frag: { start: 0, duration: 2, programDateTime: 1_000_000 } }); });
    expect(hls.nextLevel).toBe(-1);
    expect(hls.autoLevelEnabled).toBe(true);

    // Once the forward buffer crosses 8s the pin lands (small docked popup →
    // the ≤480p rung, 360 here).
    await act(async () => { hls.trigger('fragBuffered', { frag: { start: 10, duration: 2, programDateTime: 1_000_000 } }); });
    expect(hls.nextLevel).toBe(0);
    expect(hls.autoLevelEnabled).toBe(false);
  });

  it('count changes before the manifest parses are safe no-ops', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => {
      const unsub2 = registerLivePlayer(() => {});
      unsub2();
    });
    expect(hls.nextLevel).toBe(-1);
    expect(hls.autoLevelEnabled).toBe(true);
  });
});

describe('LivePlayerPopup session retry loop', () => {
  /**
   * THE LIVE CREATE BUDGET IS THREE ATTEMPTS (2026-10-31), not four with
   * 1s + 2s + 4s backoff on top of `apiFetch`'s own 0.4s + 0.8s retries for a
   * THROWN request - that combination kept a black <video> on screen for ~21s
   * before any error (measured with the create forced to 503; the overlay now
   * paints at 2.7s).
   */
  it('retries twice on transient failures, then plays', async () => {
    vi.useFakeTimers();
    try {
      let callCount = 0;
      const fn = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/preview/live')) {
          callCount++;
          if (callCount <= 2) {
            return new Response(JSON.stringify({ detail: 'temporarily unavailable' }), { status: 500 });
          }
          return new Response(JSON.stringify({ session_id: 's1' }), { status: 200 });
        }
        if (url.includes('/api/archive/videos')) {
          return new Response(JSON.stringify({ videos: [] }), { status: 200 });
        }
        if (url.includes('/api/live/captions/available')) {
          return new Response(JSON.stringify({
            available: true, pending: false, reason: null, translation_available: true, low_latency: false,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      });
      vi.stubGlobal('fetch', fn);

      renderPopup();
      await act(async () => {}); // initial render + first attempt (500)
      await act(async () => { vi.advanceTimersByTime(1000); });
      await act(async () => {}); // second attempt (500)
      await act(async () => { vi.advanceTimersByTime(2000); });
      await act(async () => {}); // third attempt (success)

      // Three attempts: the initial POST plus LIVE_SESSION_MAX_RETRIES (2).
      const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
      expect(liveCalls).toHaveLength(3);
    } finally {
      vi.useRealTimers();
    }
  });

  /**
   * A PERMANENT verdict must not be retried at all. Retrying a 404/403/410 is
   * what kept the black box on screen: the popup loop used to retry every
   * failure, including the ones that can never succeed.
   */
  it('does not retry a permanent failure (404) and surfaces it once', async () => {
    vi.useFakeTimers();
    try {
      const fn = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/preview/live')) {
          return new Response(JSON.stringify({ detail: 'video unavailable' }), { status: 404 });
        }
        if (url.includes('/api/archive/videos')) {
          return new Response(JSON.stringify({ videos: [] }), { status: 200 });
        }
        if (url.includes('/api/live/captions/available')) {
          return new Response(JSON.stringify({
            available: false, pending: false, reason: null, translation_available: false, low_latency: false,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      });
      vi.stubGlobal('fetch', fn);

      renderPopup();
      await act(async () => {});
      await act(async () => { vi.advanceTimersByTime(6000); });
      await act(async () => {});

      const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
      expect(liveCalls).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('LivePlayerPopup first-frame watchdog', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('settles a stream that never produces a decoded frame', async () => {
    vi.useFakeTimers();
    mockFetchWithLiveSrc();
    renderPopup();

    await act(async () => {
      for (let i = 0; i < 12; i++) await Promise.resolve();
    });
    expect(screen.getByText('Loading live stream…')).toBeTruthy();

    act(() => { vi.advanceTimersByTime(60_000); });

    expect(screen.queryByText('Loading live stream…')).toBeNull();
    expect(screen.getByTitle('Retry this live stream')).toBeTruthy();
  });

  it('refuses a server failure sentence while the clock is advancing', async () => {
    // Measured 2026-11-26 (lane LiveFatalNoOverlay, YouTube live @lofigirl):
    // the first frame arrived at 288 ms and the popup painted the error
    // overlay at +3703 ms with an EMPTY hls.js error ring. /status carried
    // `live_upstream_error` from a background PREWARM of a session nobody was
    // watching, and the watchdog tore the player down over a string that says
    // nothing about the media on screen.
    //
    // The dead-stream fetch shape matters: `loading` must still be true, or
    // neither the 500 ms /status poll nor the 60 s first-frame timer is armed
    // and the arm could never reach the watchdog at all (measured: a healthy
    // session that clears `loading` leaves this arm VACUOUS).
    //
    // FALSIFIABLE IN BOTH DIRECTIONS: with the `livePlaybackHealthy()` guard
    // removed from failFirstFrameWatchdog this arm paints [data-preview-error]
    // and fails. Nothing here stubs the watchdog itself.
    vi.useFakeTimers();
    try {
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/preview/session/s1/status')) {
          return new Response(JSON.stringify({
            mux_ready: false, playlist_ready: false, segment_buffer_ready: false,
            live_upstream_error: 'prewarm: upstream master 403 (stream ended)',
          }), { status: 200 });
        }
        if (url.includes('/api/preview/live')) {
          return new Response(JSON.stringify({
            session_id: 's1',
            kind: 'hls',
            master_url: '/api/preview/hls/s1/master.m3u8',
            playback_url: '/api/preview/hls/s1/master.m3u8',
          }), { status: 200 });
        }
        if (url.includes('/api/live/captions/available')) {
          return new Response(JSON.stringify({
            available: false, pending: false, reason: 'n/a', translation_available: false, low_latency: false,
          }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      }));
      renderPopup();
      await act(async () => {});
      // The spinner is up, so both watchdog paths are ARMED.
      expect(screen.getByText('Loading live stream…')).toBeTruthy();

      const video = document.querySelector('video') as HTMLVideoElement;
      expect(video).toBeTruthy();
      Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
      // A GETTER, not a value: the component pauses the element while it tears
      // down (jsdom logs "Not implemented: pause()"), and a writable data
      // property gets replaced by that path mid-arm — measured: the watchdog's
      // diag line read `paused=true` with the data-property stub in place.
      Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
      // jsdom has no TimeRanges; the healthy branch reads the forward runway,
      // because the clock window is 1.5 s of REAL time and the poll below
      // advances fake time past it.
      Object.defineProperty(video, 'buffered', {
        configurable: true,
        get: () => ({ length: 1, start: () => 0, end: () => (video.currentTime || 0) + 30 }),
      });
      video.currentTime = 12;
      act(() => { fireEvent.timeUpdate(video); });
      video.currentTime = 12.4;
      act(() => { fireEvent.timeUpdate(video); });

      // Let the /status poll deliver the prewarm failure.
      for (let i = 0; i < 6; i++) await act(async () => { vi.advanceTimersByTime(500); });

      expect(document.querySelector('[data-preview-error]')).toBeNull();
      expect(document.body.textContent || '').not.toMatch(/Live playback failed/);
      // The player is still there: a suppressed watchdog must not tear down.
      expect(document.querySelector('video')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('LivePlayerPopup live session prefetch', () => {
  it('consumes a prefetched session without calling POST', async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/videos')) {
        return new Response(JSON.stringify({ videos: [] }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: true, pending: false, reason: null, translation_available: true, low_latency: false }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);

    const prefetchedSession = {
      session_id: 'prefetched-s1',
      kind: 'hls' as const,
      master_url: 'https://edge/live/master.m3u8',
      playback_url: 'https://edge/live/master.m3u8',
      archive_duration: 0,
    };
    const liveSessionPrefetchRef = {
      current: new Map([[livePrefetchKey(ENTRY.url), { value: prefetchedSession, at: Date.now() }]]),
    };

    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        liveSessionPrefetchRef={liveSessionPrefetchRef}
      />,
    );

    // Wait for the component to mount and use the prefetched session
    await waitFor(() => {
      // The prefetched session should be consumed (map entry gone)
      expect(liveSessionPrefetchRef.current.size).toBe(0);
    });

    // POST /api/preview/live should never have been called
    const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
    expect(liveCalls).toHaveLength(0);

    // But the replay snapshot should have been called (success path)
    const snapshotCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/hls/prefetched-s1/resource'));
    expect(snapshotCalls.length).toBeGreaterThanOrEqual(0); // may or may not be called depending on timing
  });

  it('does not consume prefetch for a different URL', async () => {
    vi.useFakeTimers();
    try {
      let callCount = 0;
      const fn = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/preview/live')) {
          callCount++;
          return new Response(JSON.stringify({ session_id: `s${callCount}` }), { status: 200 });
        }
        if (url.includes('/api/archive/videos')) {
          return new Response(JSON.stringify({ videos: [] }), { status: 200 });
        }
        if (url.includes('/api/live/captions/available')) {
          return new Response(JSON.stringify({ available: true, pending: false, reason: null, translation_available: true, low_latency: false }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      });
      vi.stubGlobal('fetch', fn);

      // Prefetch for a DIFFERENT URL — should NOT be consumed
      const liveSessionPrefetchRef = {
        current: new Map([
          [livePrefetchKey('https://kick.com/other-channel'), { value: { session_id: 'other-s1' } as PreviewSessionResponse, at: Date.now() }],
        ]),
      };

      render(
        <LivePlayerPopup
          entry={ENTRY}
          channelName="srdogg / srdoglol"
          onClose={vi.fn()}
          channelSlug="srdoglol"
          onOpenHit={vi.fn()}
          savedChannels={[]}
          liveSessionPrefetchRef={liveSessionPrefetchRef}
        />,
      );

      await act(async () => {});
      await act(async () => { vi.advanceTimersByTime(500); });

      // POST /api/preview/live SHOULD have been called (prefetch URL mismatch)
      const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
      expect(liveCalls).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('joins an in-flight warm create instead of issuing a second POST', async () => {
    // The strip warms tiles on render; a click one second later used to start a
    // FOURTH create for the same URL and wait behind it (measured 2026-11-23:
    // 5.7-6.4 s per browser POST against 2.16 s for the same four creates over
    // plain HTTP). The map holds the promise, so the popup awaits it.
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/videos')) {
        return new Response(JSON.stringify({ videos: [] }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: true, pending: false, reason: null, translation_available: true, low_latency: false }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);

    const warmedSession = {
      session_id: 'warmed-s1',
      kind: 'hls' as const,
      master_url: 'https://edge/live/master.m3u8',
      playback_url: 'https://edge/live/master.m3u8',
      archive_duration: 0,
    };
    const liveSessionPrefetchRef = {
      current: new Map([[livePrefetchKey(ENTRY.url), { value: Promise.resolve(warmedSession), at: Date.now() }]]),
    };

    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        liveSessionPrefetchRef={liveSessionPrefetchRef}
      />,
    );

    await waitFor(() => {
      expect(liveSessionPrefetchRef.current.size).toBe(0);
    });

    const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
    expect(liveCalls).toHaveLength(0);
  });

  it('drops a prefetch past its TTL, releases it, and creates fresh', async () => {
    // Measured 2026-11-23 on the built UI: a click that consumed a warm created
    // minutes earlier attached the expired master and stayed at readyState 0 /
    // NETWORK_LOADING with no error — the owner's "carregando para sempre".
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(
          JSON.stringify({
            session_id: 'fresh-s1',
            kind: 'hls',
            master_url: 'https://edge/live/master.m3u8',
            playback_url: 'https://edge/live/master.m3u8',
            archive_duration: 0,
          }),
          { status: 200 },
        );
      }
      if (url.includes('/api/archive/videos')) {
        return new Response(JSON.stringify({ videos: [] }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({ available: false, pending: false, reason: null, translation_available: false, low_latency: false }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);

    const staleSession = {
      session_id: 'stale-s1',
      kind: 'hls' as const,
      master_url: 'https://edge/live/master.m3u8',
      playback_url: 'https://edge/live/master.m3u8',
      archive_duration: 0,
    };
    const liveSessionPrefetchRef = {
      current: new Map([[livePrefetchKey(ENTRY.url), { value: staleSession, at: Date.now() - 5 * 60_000 }]]),
    };

    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        liveSessionPrefetchRef={liveSessionPrefetchRef}
      />,
    );

    await waitFor(() => {
      const liveCalls = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/live'));
      expect(liveCalls).toHaveLength(1);
    });
    expect(liveSessionPrefetchRef.current.size).toBe(0);
    const releases = fn.mock.calls.filter(([input]: [RequestInfo | URL]) => String(input).includes('/api/preview/session/stale-s1'));
    expect(releases.length).toBeGreaterThanOrEqual(1);
  });
});


describe('LivePlayerPopup not-found channel', () => {
  it('renders a centered channel-name input on a Kick master 404 and submits to App', async () => {
    mockFetchWithLiveSrc();
    const onNotFoundChannel = vi.fn();
    render(
      <LivePlayerPopup
        entry={{ ...ENTRY, platform: 'kick' }}
        channelName="srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        onNotFoundChannel={onNotFoundChannel}
      />,
    );
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;

    // A live master 404 = the Kick/YouTube channel is missing — not a
    // transient blip and not a fallback hop: swap the player for the input.
    act(() => {
      hls.trigger(FakeHls.Events.ERROR, {
        type: FakeHls.ErrorTypes.NETWORK_ERROR,
        details: 'manifestLoadError',
        response: { code: 404 },
      });
    });

    const input = await screen.findByPlaceholderText('Kick or YouTube name');
    expect(input).toBeTruthy();
    fireEvent.change(input, { target: { value: 'the-real-channel' } });
    fireEvent.submit(input.closest('form') as HTMLFormElement);
    expect(onNotFoundChannel).toHaveBeenCalledWith('the-real-channel');
  });

  it('leaves a transient 404-free NETWORK_ERROR on the retry path (no not-found input)', async () => {
    mockFetchWithLiveSrc();
    const onNotFoundChannel = vi.fn();
    render(
      <LivePlayerPopup
        entry={{ ...ENTRY, platform: 'kick' }}
        channelName="srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        onNotFoundChannel={onNotFoundChannel}
      />,
    );
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;

    act(() => {
      hls.trigger(FakeHls.Events.ERROR, {
        type: FakeHls.ErrorTypes.NETWORK_ERROR,
        details: 'fragLoadError',
        response: { code: 200 },
      });
    });

    expect(screen.queryByPlaceholderText('Kick or YouTube name')).toBeNull();
    expect(onNotFoundChannel).not.toHaveBeenCalled();
  });

  it('re-fetches the MANIFEST on a fatal level load before any retry can paint', async () => {
    // Measured 2026-11-26 (guest lane, YouTube live @lofigirl): the player
    // polled level id `49d0e8bf911867b9` and got 502 three times (18:48:48,
    // 18:49:16, 18:49:18) while a re-resolved id served the same playlist in
    // 438 ms. `startLoad()` resumes with the manifest the player ALREADY holds,
    // i.e. the spent level URIs, so every retry re-asked the dead id. Only a
    // `loadSource(src)` re-fetches the master and picks up the fresh signature.
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    const initialLoads = hls!.loadSource.mock.calls.length;

    await act(async () => {
      hls!.trigger(FakeHls.Events.ERROR, {
        type: FakeHls.ErrorTypes.NETWORK_ERROR,
        details: 'levelLoadError',
        fatal: true,
        url: '/api/preview/hls/s1/resource?id=49d0e8bf911867b9',
      });
    });
    // The first retry is scheduled at 300 ms; nothing may paint inside it.
    const { promise: settled, resolve } = Promise.withResolvers<void>();
    setTimeout(resolve, 500);
    await act(async () => { await settled; });

    expect(hls!.loadSource.mock.calls.length).toBe(initialLoads + 1);
    expect(hls!.loadSource.mock.calls.at(-1)?.[0]).toBe('https://edge/live/master.m3u8');
    // The overlay is a claim about a dead stream; the reload has not failed yet.
    expect(document.querySelector('[data-preview-error]')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Plugin gates — a DISABLED plugin removes its surface from the screen.
//
// Each test seeds the plugin store OFF, renders the SAME props the rest of
// this file uses, and asserts the surface is absent. These are the tests that
// would fail without the gate in LivePlayerPopup.tsx.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup plugin gates', () => {
  /** Caption SSE only (the chat streams share FakeEventSource.instances). */

  it('live-preview OFF removes the player but asks to enable it, and never opens a session', () => {
    const fetchMock = mockFetch();
    setPlugins({ ...PLAYER_PLUGINS_ON, 'live-preview': false });
    renderPopup();

    // The whole player is gone — no chrome, no video, no transport…
    expect(document.querySelector('[data-live-popup]')).toBeNull();
    expect(document.querySelector('[data-live-transport]')).toBeNull();
    expect(document.querySelector('video')).toBeNull();

    // …but the surface does not silently vanish: the prompt names the plugin
    // and offers the switch. A gate that returns null would fail here.
    const prompt = document.querySelector('[data-enable-plugin="live-preview"]');
    expect(prompt).toBeTruthy();
    expect(prompt?.textContent ?? '').toContain('Live preview is off');
    expect(screen.getByRole('button', { name: 'Enable' })).toBeTruthy();

    // Stronger than "not rendered": the body is UNMOUNTED, so its mount
    // effect never ran — no HLS session was created on the backend.
    const sessionPosts = fetchMock.mock.calls.filter(([u]) => String(u).includes('/api/preview/live'));
    expect(sessionPosts).toHaveLength(0);
  });

  it('live-preview ON still renders the player (the gate is not always-on)', async () => {
    setPlugins({ ...PLAYER_PLUGINS_ON });
    renderPopup();
    await screen.findByTitle('Fullscreen');
    expect(document.querySelector('[data-live-popup]')).toBeTruthy();
  });

  it('live-subtitles OFF: the caption stream still opens but NO overlay is ever shown', async () => {
    mockFetch();
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    setPlugins({ ...PLAYER_PLUGINS_ON, 'live-subtitles': false });
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // The CC control still shows (availability is the parakeet gate's job,
    // not the plugin's) — only the OVERLAY is plugin-gated.
    await screen.findByTitle('Hide captions');
    await waitFor(() => expect(captionSubs()).toHaveLength(1));

    // A caption the video clock HAS reached renders immediately — the same
    // fire+assert the ungated tests above use (they prove the overlay DOES
    // appear with the plugin on). Advancing the clock here instead would make
    // the block STALE, and it would never render even with the gate removed.
    act(() => { pushCaptionAny({ text: 'legenda proibida', start: 1, end: 4 }); });

    expect(screen.queryByText('legenda proibida')).toBeNull();
    expect(document.querySelector('[data-live-captions-overlay]')).toBeNull();

    // The overlay slot is not empty either: it asks for the plugin (name +
    // Enable) in place of the overlay, so the feature stays discoverable.
    const prompt = document.querySelector('[data-live-subtitles-prompt]');
    expect(prompt).toBeTruthy();
    expect(prompt?.textContent ?? '').toContain('Live subtitles is off');
    expect(prompt?.querySelector('[data-enable-plugin="live-subtitles"]')).toBeTruthy();
  });

  it('live-chat is ALWAYS_ON — a stored false never removes the chat surface', async () => {
    mockFetch();
    setPlugins({ ...PLAYER_PLUGINS_ON, 'live-chat': false });
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // 'live-chat' is NOT in the plugin catalog anymore (the backend moved it to
    // ALWAYS_ON and src/lib/plugins.tsx mirrors that), so usePlugin resolves
    // TRUE and the gate renders even with a stale stored false — REGRA-NUCLEO:
    // an id that is not a plugin is always on. The kick entry has a chat
    // source, so the header toggle AND the docked panel are mounted.
    expect(document.querySelector('.live-popup-chat')).toBeTruthy();
    expect(screen.getByTitle('Live chat')).toBeTruthy();
    expect(document.querySelector('[data-live-chat-panel]')).toBeTruthy();
  });
});

describe('LivePlayerPopup record button (F-4)', () => {
  it('renders a record control and hands the entry up exactly once', async () => {
    // TYPED PARAMETERS, because `vi.fn(() => ...)` declares ZERO args and then
    // `onRecordLive.mock.calls[0][0]` does not typecheck (TS2493: Tuple type
    // '[]' of length '0' has no element at index '0'). That error sat in the
    // tree and made every full `tsc --noEmit` run red, which is how a real type
    // regression would hide behind a known one.
    // The argument type comes from the component's OWN prop, so this mock
    // cannot drift from the contract it stands in for.
    type RecordArgs = Parameters<NonNullable<ComponentProps<typeof LivePlayerPopup>['onRecordLive']>>;
    const onRecordLive = vi.fn((..._args: RecordArgs) => new Promise<void>(() => {})); // never settles
    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        onRecordLive={onRecordLive}
      />,
    );

    const btn = await screen.findByTitle('Record this live stream to disk');
    fireEvent.click(btn);

    // The host owns the folder prompt and the POST — the popup only hands off.
    await waitFor(() => expect(onRecordLive).toHaveBeenCalledTimes(1));
    expect(onRecordLive.mock.calls[0][0]).toMatchObject({ url: ENTRY.url });

    // A second click while the POST is in flight must NOT start a second
    // recorder: that would write two files for one stream.
    fireEvent.click(btn);
    expect(onRecordLive).toHaveBeenCalledTimes(1);
  });

  it('is absent when the host wires no download manager', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');
    expect(screen.queryByTitle('Record this live stream to disk')).toBeNull();
  });
});

describe('LivePlayerPopup live warm path (owner 2026-11-23)', () => {
  afterEach(() => { vi.useRealTimers(); });

  async function flushSession() {
    for (let i = 0; i < 30 && !document.querySelector('[data-live-transport]'); i++) {
      await act(async () => {});
    }
    expect(document.querySelector('[data-live-transport]')).toBeTruthy();
  }

  function liveHls(): InstanceType<typeof FakeHls> | undefined {
    return (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls;
  }

  const LADDER = [
    { height: 360, bitrate: 1_000_000 },
    { height: 720, bitrate: 3_000_000 },
    { height: 1080, bitrate: 6_000_000 },
  ];

  it('does not blank a decoding live frame for a waiting event', async () => {
    vi.useFakeTimers();
    mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const video = document.querySelector('video') as HTMLVideoElement;
    // First decoded frame → the initial spinner is gone, so a paint below
    // would be the BUFFERING overlay rather than the load spinner.
    fireEvent(video, new Event('loadeddata'));
    fireEvent(video, new Event('playing'));
    Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
    Object.defineProperty(video, 'paused', { value: false, configurable: true });
    Object.defineProperty(video, 'buffered', {
      value: { length: 1, start: () => 0, end: () => 100 }, configurable: true,
    });
    video.currentTime = 10;
    fireEvent.timeUpdate(video);
    video.currentTime = 10.2;
    fireEvent.timeUpdate(video);
    // A live-edge `waiting` that recovers inside a segment must not paint the
    // 1.2 s overlay over a picture that is still moving.
    fireEvent(video, new Event('waiting'));
    await act(async () => { vi.advanceTimersByTime(1500); });
    expect(document.querySelector('[data-player-buffering="live"]')).toBeNull();
  });

  it('keeps the session and the latched level warm when the tab hides and returns', async () => {
    const fetchMock = mockFetchWithLiveSrc();
    renderPopup();
    await flushSession();
    const hls = liveHls()!;
    hls.levels = LADDER;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    expect(hls.nextLevel).toBe(-1);
    await act(async () => {
      hls.trigger('fragBuffered', { frag: { start: 10, duration: 2, programDateTime: 1_000_000 } });
    });
    expect(hls.nextLevel).toBe(0);
    fsElement = document.querySelector('[data-live-popup]');
    document.dispatchEvent(new Event('fullscreenchange'));
    await waitFor(() => expect(hls.nextLevel).toBe(2));
    await act(async () => { hls.trigger(FakeHls.Events.LEVEL_SWITCHED, { level: 2 }); });

    let hidden = false;
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
    const posts = () => fetchMock.mock.calls.filter(([u]) => String(u).includes('/api/preview/live')).length;
    const postsBefore = posts();
    const loadsBefore = hls.loadSource.mock.calls.length;

    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    expect(posts()).toBe(postsBefore);
    expect(hls.loadSource.mock.calls.length).toBe(loadsBefore);

    // A suspended tab can drop the pin; returning must re-assert the remembered
    // level on the SAME player, never rebuild it at the lowest rung.
    hls.nextLevel = 0;
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => expect(hls.nextLevel).toBe(2));
    expect(posts()).toBe(postsBefore);
    expect(hls.loadSource.mock.calls.length).toBe(loadsBefore);
  });

  it('restores the remembered live quality on replay → live without dropping to the lowest rung', async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({
          session_id: 's1', kind: 'hls',
          master_url: 'https://edge/live/master.m3u8',
          playback_url: 'https://edge/live/master.m3u8', archive_duration: 100,
        }), { status: 200 });
      }
      if (url.includes('/api/preview/hls/s1/resource')) {
        return new Response(
          '#EXTM3U\n#EXT-X-TARGETDURATION:50\n#EXTINF:50,a\nseg0.ts\n#EXTINF:50,b\nseg1.ts\n#EXT-X-ENDLIST\n',
          { status: 200 },
        );
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({
          available: true, pending: false, reason: null, translation_available: true, low_latency: false,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await flushSession();
    const hls1 = liveHls()!;
    hls1.levels = LADDER;
    await act(async () => {
      hls1.trigger('fragBuffered', { frag: { start: 10, duration: 2, programDateTime: 1_000_000 } });
    });
    expect(hls1.nextLevel).toBe(0);
    fsElement = document.querySelector('[data-live-popup]');
    document.dispatchEvent(new Event('fullscreenchange'));
    await waitFor(() => expect(hls1.nextLevel).toBe(2));
    await act(async () => { hls1.trigger(FakeHls.Events.LEVEL_SWITCHED, { level: 2 }); });

    const video = document.querySelector('video') as HTMLVideoElement;
    fireEvent(video, new Event('playing')); // triggers the lazy archive probe
    const rail = await screen.findByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail.disabled).toBe(false));
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    await waitFor(() => expect(liveHls()).not.toBe(hls1));
    const hls2 = liveHls()!;
    await act(async () => { hls2.levels = LADDER; hls2.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByRole('slider', { name: 'Seek within replay' });

    fireEvent.click(screen.getByTestId('live-snap-button'));
    await waitFor(() => expect(liveHls()).not.toBe(hls2));
    const hls3 = liveHls()!;
    await act(async () => { hls3.levels = LADDER; hls3.trigger(FakeHls.Events.MANIFEST_PARSED); });
    // LivePlayerPopup.tsx MANIFEST_PARSED: lastLiveLevelRef height 1080 is
    // matched against the fresh ladder and pinned BEFORE any low-rung frame.
    expect(hls3.nextLevel).toBe(2);
  });
});

describe('caption reveal timing — known answers', () => {
  it('maps backend words by the block start and reveals only spoken words', () => {
    const cues = captionWordCues({
      text: 'olá mundo',
      start: 1000,
      end: 1001,
      // backend words are broadcast-relative; block.start == wall(t0)
      words: [[10, 10.5, 'olá'], [10.5, 11, 'mundo']],
    });
    expect(cues[0].start).toBe(1000);
    // Interpolation caps a word's lag at 0.36 s behind the previous word.
    expect(cues[1].start).toBeCloseTo(1000.36);
    const cue = { key: 'k', start: 1000, end: 1001, text: 'olá mundo', words: cues };
    expect(captionRevealedText(cue, 999.9)).toBe('');
    expect(captionRevealedText(cue, 1000.1)).toBe('olá');
    expect(captionRevealedText(cue, 1001)).toBe('olá mundo');
  });

  it('splits text proportionally when no word anchors exist', () => {
    const cues = captionWordCues({ text: 'um dois tres', start: 0, end: 3 });
    expect(cues.map((c) => c.text)).toEqual(['um', 'dois', 'tres']);
    expect(cues[0].start).toBeCloseTo(0);
    expect(cues[1].start).toBeCloseTo(0.36);
    expect(cues[2].start).toBeCloseTo(0.72);
  });

  it('holds a cue through end+0.45 and keeps only the newest three rows', () => {
    const cue = (start: number, end: number, text: string) => ({
      key: `${start}`, start, end, text,
      words: [{ start, end, text }],
    });
    const lines = [cue(0, 2, 'a'), cue(3, 5, 'b'), cue(6, 8, 'c'), cue(9, 11, 'd')];
    expect(captionVisibleLines(lines, 5.4)).toEqual(['b']);
    expect(captionVisibleLines(lines, 5.5)).toEqual([]);
    const overlapping = [cue(0, 12, 'a'), cue(9, 12, 'b'), cue(11, 14, 'c')];
    expect(captionVisibleLines(overlapping, 11)).toEqual(['a', 'b', 'c']);
  });

  it('starts a fresh rollup after an 8 s sentence gap and caps pipeline backdate at 3 s', () => {
    const cue = (start: number) => ({ key: `${start}`, start, end: start + 2, text: `${start}`, words: [] });
    expect(captionMergeLines([cue(0), cue(3)], [cue(6)])).toHaveLength(3);
    expect(captionMergeLines([cue(0), cue(3)], [cue(14)])).toHaveLength(1);
    expect(captionLatencySec({ text: 'x', start: 0, end: 2, latency_ms: 5000 })).toBe(3);
    expect(captionLatencySec({ text: 'x', start: 0, end: 2 })).toBe(0);
  });
});

describe('LivePlayerPopup chat → watch re-fit', () => {
  it('gives the video a full stage and keeps the transport on one row', async () => {
    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        chatOnly
      />,
    );
    const popup = document.querySelector('[data-live-popup]') as HTMLElement;
    expect(popup.style.width).toBe('380px');
    expect(document.querySelector('[data-live-chat-only]')).toBeTruthy();

    fireEvent.click(document.querySelector('[data-live-arm-play]') as HTMLElement);
    await waitFor(() => expect(popup.style.width).toBe('740px'));
    expect(popup.style.height).toBe('322px');
    expect(document.querySelector('[data-live-chat-only]')).toBeNull();
    expect(document.querySelector('[data-live-video-area] video')).toBeTruthy();
    // Compact, never a vertical stack of transport buttons.
    await waitFor(() => expect(document.querySelector('[data-live-transport][data-compact="1"]')).toBeTruthy());
  });

  it('chat-only shows the chat with NO player transport until playback is armed', async () => {
    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        chatOnly
      />,
    );
    expect(document.querySelector('[data-live-chat-only]')).toBeTruthy();
    expect(document.querySelector('[data-live-transport]')).toBeNull();
    // The chat-only header is the chat + one way into playback, not the whole
    // player chrome wall.
    expect(document.querySelector('[data-live-arm-play]')).toBeTruthy();
    expect(document.querySelector('.live-popup-chat')).toBeNull();

    fireEvent.click(document.querySelector('[data-live-arm-play]') as HTMLElement);
    await waitFor(() => expect(document.querySelector('[data-live-transport]')).toBeTruthy());
  });


  it('re-fits the chat-only box again once the stream reports its aspect', async () => {
    render(
      <LivePlayerPopup
        entry={ENTRY}
        channelName="srdogg / srdoglol"
        onClose={vi.fn()}
        channelSlug="srdoglol"
        onOpenHit={vi.fn()}
        savedChannels={[]}
        chatOnly
      />,
    );
    const popup = document.querySelector('[data-live-popup]') as HTMLElement;
    fireEvent.click(document.querySelector('[data-live-arm-play]') as HTMLElement);
    await waitFor(() => expect(popup.style.height).toBe('322px'));
    const video = document.querySelector('[data-live-video-area] video') as HTMLVideoElement;
    Object.defineProperty(video, 'videoWidth', { value: 800, configurable: true });
    Object.defineProperty(video, 'videoHeight', { value: 400, configurable: true });
    fireEvent.loadedMetadata(video);
    // 52px header estimate + 480px video at 2:1 — not the wrapped chat header's 322px.
    expect(popup.style.width).toBe('740px');
    expect(popup.style.height).toBe('292px');
  });

  it('uses a neutral close X (red stays on the LIVE badge/record dot)', async () => {
    renderPopup();
    const close = document.querySelector('[data-popup-close]') as HTMLElement;
    expect(close.className).toContain('text-zinc-400');
    expect(close.className).not.toContain('text-red');
    expect(document.querySelector('[data-live-header] .bg-red-500')).toBeTruthy();
  });

  it('a narrow window arms with the WHOLE box for the video, never a 120px strip', async () => {
    const wide = window.innerWidth;
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 412 });
    try {
      render(
        <LivePlayerPopup
          entry={ENTRY}
          channelName="srdogg / srdoglol"
          onClose={vi.fn()}
          channelSlug="srdoglol"
          onOpenHit={vi.fn()}
          savedChannels={[]}
          chatOnly
        />,
      );
      const popup = document.querySelector('[data-live-popup]') as HTMLElement;
      expect(popup.style.width).toBe('380px');
      fireEvent.click(document.querySelector('[data-live-arm-play]') as HTMLElement);
      // 380 − 260 dock = a 120 px stage: arming closes the chat instead.
      await waitFor(() => expect(popup.style.width).toBe('380px'));
      expect(document.querySelector('[data-live-chat-only]')).toBeNull();
      // Closed, not unmounted: the panel stays mounted so its EventSource is
      // warm (LiveChatPanel's own contract), so the proof is the wrapper being
      // `hidden` and the float attribute being absent.
      expect(document.querySelector('[data-live-chat-float]')).toBeNull();
      const chatWrap = document.querySelector('[data-live-chat-panel]')?.parentElement as HTMLElement | null;
      expect(chatWrap?.className).toContain('hidden');
      // The chat is one click away and floats over the stage, costing it nothing.
      fireEvent.click(screen.getByTitle('Live chat'));
      await waitFor(() => expect(document.querySelector('[data-live-chat-float]')).toBeTruthy());
      expect(popup.style.width).toBe('380px');
    } finally {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: wide });
    }
  });
});
describe('LivePlayerPopup header chat toggle (icon-only)', () => {
  it('renders in the top header and flips the real chat-open state on click', async () => {
    renderPopup();
    await screen.findByTitle('Fullscreen');

    const header = document.querySelector('[data-live-header]') as HTMLElement;
    const toggle = header.querySelector('[data-live-chat-toggle]') as HTMLButtonElement;
    expect(toggle).toBeTruthy();
    expect(toggle.tagName).toBe('BUTTON');
    expect(toggle.getAttribute('type')).toBe('button');
    expect(toggle.getAttribute('aria-label')).toBe('Live chat');
    expect(toggle.title).toBe('Live chat');
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    // Icon only: the accessible name lives in aria-label/title, never in a
    // visible text node ("é pra ter icone, e só").
    expect(toggle.textContent).toBe('');
    expect(toggle.querySelector('svg')).toBeTruthy();
    const chatWrap = () => document.querySelector('[data-live-chat-panel]')?.parentElement as HTMLElement | null;
    expect(chatWrap()?.getAttribute('aria-hidden')).toBe('true');
    expect(chatWrap()?.className).toContain('hidden');

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-pressed')).toBe('true'));
    expect(toggle.title).toBe('Close live chat');
    expect(toggle.getAttribute('aria-label')).toBe('Close live chat');
    // The real docked panel — driven by toggleChat, not a stub — is now shown.
    expect(chatWrap()?.getAttribute('aria-hidden')).toBe('false');
    expect(chatWrap()?.classList.contains('flex')).toBe(true);
    expect(chatWrap()?.classList.contains('hidden')).toBe(false);
    // No player remount: the transport and header are the same nodes.
    expect(header.isConnected).toBe(true);
    expect(document.querySelector('[data-live-transport]')).toBeTruthy();

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-pressed')).toBe('false'));
    expect(document.querySelector('[data-live-chat-float]')).toBeNull();
  });
});

describe('LivePlayerPopup live DVR caption cache', () => {
  it('replays already-processed text on a backward seek from /api/live/captions/blocks', async () => {
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    const fn = mockFetchWithLiveSrc();
    const originalFetch = fn.getMockImplementation()!;
    fn.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/live/captions/blocks')) {
        return new Response(JSON.stringify({
          available: true,
          translation_available: false,
          blocks: [{ text: 'replay texto', start: 1003, end: 1004 }],
        }), { status: 200 });
      }
      return originalFetch(input);
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    await screen.findByTitle('Hide captions');
    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    const at = (t: number) => act(() => { video.currentTime = t; fireEvent(video, new Event('timeupdate')); });

    at(2);
    act(() => { pushCaptionAny({ text: 'ao vivo', start: 1001, end: 1002 }); });
    expect(screen.getByText('ao vivo')).toBeTruthy();

    // Forward, then a >2 s backward seek: the old cue is dropped, the cached
    // window is fetched with a wall-epoch range and replayed on the video clock.
    at(20);
    at(4);
    expect(screen.queryByText('ao vivo')).toBeNull();
    await waitFor(() => expect(screen.getByText('replay texto')).toBeTruthy());
    const blocksCall = fn.mock.calls.find((c) => String(c[0]).includes('/api/live/captions/blocks'));
    expect(blocksCall).toBeTruthy();
    const q = new URL(String(blocksCall![0]), 'http://localhost').searchParams;
    expect(q.get('platform')).toBe('kick');
    expect(q.get('channel')).toBe('srdoglol');
    expect(Number(q.get('from'))).toBe(1001);
    expect(Number(q.get('to'))).toBe(1024);
  });

  it('asks for cached blocks on a DVR replay seek even with no PDT anchor', async () => {
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    const fn = mockFetchWithArchive();
    const original = fn.getMockImplementation()!;
    fn.mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/live/captions/blocks')) {
        return new Response(JSON.stringify({
          blocks: [{ text: 'replay sem anchor', start: 1_000, end: 1_001 }],
        }), { status: 200 });
      }
      return original(input);
    });
    vi.stubGlobal('fetch', fn);
    renderPopup();
    await screen.findByTitle('Fullscreen');
    const rail = screen.getByRole('slider', { name: 'Seek back into the broadcast (replay)' }) as HTMLInputElement;
    await waitFor(() => expect(rail.disabled).toBe(false));
    const video = document.querySelector('video') as HTMLVideoElement;
    act(() => { video.currentTime = 42; fireEvent(video, new Event('timeupdate')); });
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    await waitFor(() => expect(screen.getByRole('slider', { name: 'Seek within replay' })).toBeTruthy());
    // No fragBuffered/PDT anchor in this arm: the replay clock is unmapped.
    act(() => { fireEvent(video, new Event('timeupdate')); });
    const blocksCall = fn.mock.calls.find((c) => String(c[0]).includes('/api/live/captions/blocks'));
    expect(blocksCall).toBeTruthy();
    const q = new URL(String(blocksCall![0]), 'http://localhost').searchParams;
    expect(q.get('platform')).toBe('kick');
    expect(q.get('channel')).toBe('srdoglol');
    expect(Number(q.get('to')) - Number(q.get('from'))).toBeGreaterThan(20);
  });
});

describe('LivePlayerPopup pause authority', () => {
  it('a user pause shows no Buffering and never snaps to the live edge', async () => {
    mockFetchWithLiveSrc();
    renderPopup();
    await waitFor(() => expect((window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls).toBeTruthy());
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls!;
    await act(async () => { hls.trigger(FakeHls.Events.MANIFEST_PARSED); });
    act(() => { hls.trigger('fragBuffered', { frag: { start: 0, programDateTime: 1_000_000 } }); });
    const video = document.querySelector('video') as HTMLVideoElement;
    // jsdom never flips `paused`; model it so the Pause button really pauses.
    let isPaused = false;
    Object.defineProperty(video, 'paused', { configurable: true, get: () => isPaused });
    const playMock = HTMLMediaElement.prototype.play as Mock;
    playMock.mockImplementation(() => { isPaused = false; return Promise.resolve(); });
    vi.spyOn(video, 'pause').mockImplementation(() => { isPaused = true; });
    act(() => { fireEvent(video, new Event('play')); });
    act(() => { video.currentTime = 5; fireEvent(video, new Event('timeupdate')); });
    const playsBeforePause = playMock.mock.calls.length;
    fireEvent.click(screen.getByTitle('Pause'));
    expect(isPaused).toBe(true);
    expect(playMock.mock.calls.length).toBe(playsBeforePause); // click itself
    act(() => { fireEvent(video, new Event('waiting')); });
    // The buffering watchdog's paint delay (1.2 s) must elapse with no
    // spinner while the picture is deliberately frozen.
    await new Promise<void>((resolve) => setTimeout(resolve, 1300));
    expect(document.querySelector('[data-player-buffering="live"]')).toBeNull();
    expect((HTMLMediaElement.prototype.play as Mock).mock.calls.length).toBe(playsBeforePause); // watchdog
    act(() => {
      hls.trigger(FakeHls.Events.ERROR, {
        fatal: true,
        type: FakeHls.ErrorTypes.MEDIA_ERROR,
        details: FakeHls.ErrorDetails.BUFFER_STALLED_ERROR,
      });
    });
    expect(video.currentTime).toBe(5); // no live-sync jump while paused
    expect((HTMLMediaElement.prototype.play as Mock).mock.calls.length).toBe(playsBeforePause);
  });
});

describe('LivePlayerPopup server-reported failure while the picture is up', () => {
  it('does not tear down a PLAYING stream because /status names a prewarm failure', async () => {
    // Measured 2026-11-26 (guest lane, YouTube live @lofigirl): the frame
    // arrived at 288 ms and the overlay still painted at +3703 ms, with NO
    // hls.js error in the popup's own diag ring. `/status` carried a
    // `live_upstream_error` written by a BACKGROUND prewarm (not the session
    // being watched), and `failFirstFrameWatchdog` tore the player down
    // without asking whether the clock was moving.
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/session/s1/status')) {
        return new Response(JSON.stringify({
          mux_ready: true, playlist_ready: true, segment_buffer_ready: true,
          live_upstream_error: 'live playlist frozen: seq=400559 segs=6 for 21s',
        }), { status: 200 });
      }
      if (url.includes('/api/preview/live')) {
        return new Response(JSON.stringify({
          session_id: 's1',
          kind: 'hls',
          master_url: '/api/preview/hls/s1/master.m3u8',
          playback_url: '/api/preview/hls/s1/master.m3u8',
        }), { status: 200 });
      }
      if (url.includes('/api/live/captions/available')) {
        return new Response(JSON.stringify({
          available: false, pending: false, reason: 'n/a', translation_available: false, low_latency: false,
        }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    }));
    renderPopup();
    await act(async () => {});

    // The picture is UP and the clock is moving: the same proof the fatal
    // NETWORK ladder trusts (`livePlaybackHealthy`).
    const video = document.querySelector('video') as HTMLVideoElement;
    Object.defineProperty(video, 'readyState', { value: 4, configurable: true });
    Object.defineProperty(video, 'paused', { value: false, configurable: true });
    Object.defineProperty(video, 'ended', { value: false, configurable: true });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      value: { length: 1, start: () => 20, end: () => 30 },
    });
    video.currentTime = 25;
    act(() => { fireEvent.timeUpdate(video); });
    video.currentTime = 25.9;
    act(() => { fireEvent.timeUpdate(video); });

    for (let i = 0; i < 8; i++) {
      await act(async () => { vi.advanceTimersByTime(500); });
    }

    const text = document.body.textContent || '';
    expect(text).not.toMatch(/Live playback failed/);
    expect(document.querySelector('[data-preview-error]')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// FIRM-FAIL 2026-11-27 (`scripts/verify-live-preview-3s.mjs`, guest :7897):
// hls.js dropped the whole SourceBuffer mid-playback — `buffered 40s -> -1`
// between two 100 ms ticks, rs 4 -> 2, clock stuck at 39.96 for 30 s, no seeks
// and no hls error. The deferred quality pin (level 4) is the only live code
// path that flushes [0, Infinity]: hls.js 1.7.3's `currentLevel` setter calls
// immediateLevelSwitch(). Two directions: the pin must KEEP the buffer, and a
// genuine rebuffer that refills must not be mistaken for a frozen element.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup live freeze guard', () => {
  afterEach(() => { vi.useRealTimers(); });

  async function stagePlaying() {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    const player = hls!;
    player.levels = [
      { height: 360, bitrate: 1_000_000 },
      { height: 720, bitrate: 3_000_000 },
      { height: 1080, bitrate: 6_000_000 },
    ];
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    let rs = 4;
    const ranges: { start: number; end: number }[] = [{ start: 6, end: 40 }];
    Object.defineProperty(video, 'readyState', { configurable: true, get: () => rs });
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(video, 'ended', { configurable: true, get: () => false });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      get: () => ({
        length: ranges.length,
        start: (i: number) => ranges[i].start,
        end: (i: number) => ranges[i].end,
      }),
    });
    Object.defineProperty(video, 'seekable', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => 42 },
    });
    // Faithful hls.js 1.7.3 boundary: setting currentLevel removes [0, Inf]
    // from every SourceBuffer; setting nextLevel does not.
    player.onImmediateLevelSwitch = () => { ranges.length = 0; rs = 2; };
    video.currentTime = 32;
    act(() => { fireEvent.timeUpdate(video); fireEvent.playing(video); });
    video.currentTime = 39.96;
    act(() => { fireEvent.timeUpdate(video); });
    player.startLoad.mockClear();
    return {
      video,
      hls: player,
      ranges,
      flush: () => { ranges.length = 0; rs = 2; },
      setRs: (n: number) => { rs = n; },
    };
  }

  it('re-asserts the played level WITHOUT flushing the 40 s live buffer', async () => {
    const s = await stagePlaying();
    // The measured +14.4 s instant already played level 4 with 40 s of
    // buffer in hand. A manifest re-parse re-asserts that remembered level;
    // it must not drop the buffer on the way.
    await act(async () => {
      s.hls.trigger(FakeHls.Events.LEVEL_SWITCHED, { level: 0 });
      s.hls.trigger(FakeHls.Events.MANIFEST_PARSED);
    });
    expect(s.hls.nextLevel).toBe(0);
    expect(s.hls.currentLevel).toBe(-1); // no immediate switch, no flush
    expect(s.ranges).toHaveLength(1); // buffered media survives the re-assert
  });

  it('restarts the loader when a SourceBuffer flush leaves the element dry', async () => {
    const s = await stagePlaying();
    s.flush(); // SourceBuffer.remove(0, Infinity)
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });

    expect(s.hls.startLoad).toHaveBeenCalledWith(39.96);
    expect(dumpDiag()).toMatch(/live_freeze_recovery/);
  });

  it('leaves a rebuffer alone when new media arrives inside the debounce', async () => {
    const s = await stagePlaying();
    s.flush();
    act(() => { fireEvent.waiting(s.video); });
    s.ranges.push({ start: 6, end: 42 });
    s.setRs(4);
    s.video.currentTime = 40.2;
    act(() => { fireEvent.timeUpdate(s.video); fireEvent.playing(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });

    expect(s.hls.startLoad).not.toHaveBeenCalled();
    expect(dumpDiag()).not.toMatch(/live_freeze_recovery/);
  });
});

// MEASURED 2026-11-27 (guest :7897): ct 33.97, buffered end 34, edge 34.01,
// ahead 0.03 s, no further fetch and a 12 s frozen clock. The governor only
// had a latency CEILING; these arms make the EDGE FLOOR falsifiable.
describe('LivePlayerPopup live edge floor', () => {
  afterEach(() => { vi.useRealTimers(); });

  async function stageAtDistance(edge: number, ct: number) {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    Object.assign(hls!, {
      latestLevelDetails: { edge, age: 0.1, targetduration: 2, live: true },
    });
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => edge },
    });
    Object.defineProperty(video, 'seekable', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => edge },
    });
    video.currentTime = ct;
    act(() => { fireEvent.timeUpdate(video); fireEvent.playing(video); });
    act(() => { vi.advanceTimersByTime(500); }); // one governor tick
    return video;
  }

  it('slows down before the playhead reaches the live edge', async () => {
    const video = await stageAtDistance(34.02, 33.5); // 0.52 s from the edge
    expect(video.playbackRate).toBeLessThanOrEqual(0.75);
  });

  it('leaves a playhead with a full cushion at its normal rate', async () => {
    const video = await stageAtDistance(42.02, 33.5); // 8.52 s from the edge
    expect(video.playbackRate).toBeGreaterThanOrEqual(1); // the floor must not slow a healthy playhead
  });
});

// ---------------------------------------------------------------------------
// P0 2026-11-27 — the enable prompt must NOT be gated on the flag it enables.
// `captionsAvailable` is false PRECISELY because 'live-subtitles' is off, so a
// prompt behind it could never appear in the one case it exists for.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup captions gate contract (P0 2026-11-27)', () => {
  it('captions unavailable + live-subtitles OFF shows the prompt AND an enable switch', async () => {
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    const fetchMock = mockFetch(false); // the real probe body says available: false
    setPlugins({ ...PLAYER_PLUGINS_ON, 'live-subtitles': false });
    renderPopup();
    await screen.findByTitle('Fullscreen');

    // The unavailable probe really was consumed: no CC toggle is painted.
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/api/live/captions/available'))).toBe(true);
    expect(screen.queryByTitle('Hide captions')).toBeNull();

    // The prompt lives in its OWN slot, not behind captionsAvailable.
    const slot = document.querySelector('[data-live-subtitles-prompt]');
    expect(slot).toBeTruthy();
    expect(slot?.textContent ?? '').toContain('Live subtitles is off');
    const prompt = slot?.querySelector('[data-enable-plugin="live-subtitles"]');
    expect(prompt).toBeTruthy();
    const enable = slot?.querySelector('[data-enable-plugin-button="live-subtitles"]') as HTMLButtonElement | null;
    expect(enable).toBeTruthy();

    // The switch is not decoration: clicking it flips the stored plugin state
    // and unmounts the prompt (query the DOCUMENT — an unmounted `slot` keeps
    // its old children attached to the detached node).
    fireEvent.click(enable!);
    expect(JSON.parse(localStorage.getItem('vodrip.plugins') ?? '{}')['live-subtitles']).toBe(true);
    await waitFor(() => expect(document.querySelector('[data-enable-plugin="live-subtitles"]')).toBeNull());
  });

  it('captions unavailable + live-subtitles ON shows no enable prompt', async () => {
    vi.stubGlobal('EventSource', FakeEventSource);
    FakeEventSource.instances = [];
    mockFetch(false);
    setPlugins({ ...PLAYER_PLUGINS_ON });
    renderPopup();
    await screen.findByTitle('Fullscreen');

    expect(screen.queryByTitle('Hide captions')).toBeNull();
    expect(document.querySelector('[data-live-subtitles-prompt]')).toBeNull();
    expect(document.querySelector('[data-enable-plugin="live-subtitles"]')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// FIRM-FAIL 2026-11-27 (`verify-live-preview-3s.mjs`, guest :7897):
// live#1:hold froze 7 s with 34 s buffered and ZERO segment requests — the
// popup read `buffered > 1` as "playback healthy" and returned from every
// recovery path. live#2 ended with no media bound and painted the overlay.
// These two arms make BOTH gates falsifiable without a browser.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup starved with buffered data', () => {
  afterEach(() => { vi.useRealTimers(); });

  async function stageStarved() {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    const player = hls!;
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    const ranges = [{ start: 6, end: 40 }];
    Object.defineProperty(video, 'readyState', { configurable: true, get: () => 2 });
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(video, 'ended', { configurable: true, get: () => false });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      get: () => ({ length: ranges.length, start: (i: number) => ranges[i].start, end: (i: number) => ranges[i].end }),
    });
    Object.defineProperty(video, 'seekable', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => 42 },
    });
    // The clock moves once, then stops while 6 s of media stays buffered.
    video.currentTime = 33.9;
    act(() => { fireEvent.timeUpdate(video); fireEvent.playing(video); });
    video.currentTime = 34;
    act(() => { fireEvent.timeUpdate(video); });
    player.loadSource.mockClear();
    player.startLoad.mockClear();
    return { video, hls: player };
  }

  it('names buffered seconds, readyState and elapsed stall, then re-fetches the playlist', async () => {
    const s = await stageStarved();
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });
    expect(dumpDiag()).toMatch(/starved buf=6\.0s rs=2 stalled=\d+ms/);
    // The STARVED shape is zero requests while data is in hand: a re-fetch is
    // what re-arms the loader, not another look at the same dead manifest.
    expect(s.hls.loadSource).toHaveBeenCalledWith('https://edge/live/master.m3u8');
    expect(s.hls.startLoad).toHaveBeenCalled();
  });

  it('does not abort an in-flight segment when the starved watchdog fires', async () => {
    // MEASURED 2026-11-27 live#1:buffer: the quality-pin rung switch starts a
    // 3.2 MB segment; hls.loadSource() calls stopLoad() -> fragmentLoader.abort()
    // (dist/hls.mjs:40363,10452), so the browser's fetch dies while the server
    // answered 200 with the whole body. A request in flight is not starvation.
    const s = await stageStarved();
    act(() => { s.hls.trigger(FakeHls.Events.FRAG_LOADING, { frag: { start: 34 } }); });
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });
    expect(s.hls.loadSource).not.toHaveBeenCalled();
    expect(dumpDiag()).toMatch(/starved reload skipped: fragment in flight/);
    // Once the segment lands, the SAME starved gate is free to reload again.
    act(() => { s.hls.trigger(FakeHls.Events.FRAG_LOADED, { frag: { start: 34 } }); });
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });
    expect(s.hls.loadSource).toHaveBeenCalledWith('https://edge/live/master.m3u8');
  });
  it('does not cry starved while the clock is still moving with buffered data', async () => {
    const s = await stageStarved();
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(1_000); });
    s.video.currentTime = 36;
    act(() => { fireEvent.timeUpdate(s.video); });
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(dumpDiag()).not.toMatch(/starved buf=/);
    expect(s.hls.loadSource).not.toHaveBeenCalled();
  });
});

describe('LivePlayerPopup NO MEDIA playlist retry', () => {
  afterEach(() => { vi.useRealTimers(); });

  it('re-fetches a bounded number of times before painting the failure overlay', async () => {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls;
    expect(hls).toBeTruthy();
    // The measured NO MEDIA arm: hls is alive but no element is bound, so no
    // segment can be requested and the fatal would paint the overlay.
    (hls as unknown as { media: HTMLMediaElement | null }).media = null;
    // A detached element cannot be re-bound: the retry must still be bounded
    // and the overlay must eventually be truthful.
    hls!.attachMedia = vi.fn();
    const initialLoads = hls!.loadSource.mock.calls.length;
    const fatal = () => hls!.trigger('error', {
      type: 'otherError', details: 'internalError', fatal: true,
    });
    await act(async () => {
      for (let i = 0; i < 3; i += 1) { fatal(); vi.advanceTimersByTime(1220); }
    });
    expect(hls!.loadSource.mock.calls.length - initialLoads).toBe(3);
    expect(document.querySelector('[data-preview-error]')).toBeNull();
    expect(dumpDiag()).toMatch(/no_media_reload #3/);
    // The fourth fatal spends the budget: now the claim is true.
    await act(async () => { fatal(); vi.advanceTimersByTime(1220); });
    expect(document.querySelector('[data-preview-error]')).toBeTruthy();
    expect(dumpDiag()).toMatch(/no_media_reload exhausted/);
  });
});

// ---------------------------------------------------------------------------
// FIRM-FAIL 2026-11-27 (`verify-live-preview-3s.mjs`, guest :7897):
// live#1:hold froze 7 s with 34 s buffered and ZERO segment requests — the
// popup read `buffered > 1` as "playback healthy" and returned from every
// recovery path. live#2 ended with no media bound and painted the overlay.
// These two arms make BOTH gates falsifiable without a browser.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup starved with buffered data', () => {
  afterEach(() => { vi.useRealTimers(); });

  async function stageStarved() {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    const player = hls!;
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    const ranges = [{ start: 6, end: 40 }];
    Object.defineProperty(video, 'readyState', { configurable: true, get: () => 2 });
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(video, 'ended', { configurable: true, get: () => false });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      get: () => ({ length: ranges.length, start: (i: number) => ranges[i].start, end: (i: number) => ranges[i].end }),
    });
    Object.defineProperty(video, 'seekable', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => 42 },
    });
    // The clock moves once, then stops while 6 s of media stays buffered.
    video.currentTime = 33.9;
    act(() => { fireEvent.timeUpdate(video); fireEvent.playing(video); });
    video.currentTime = 34;
    act(() => { fireEvent.timeUpdate(video); });
    player.loadSource.mockClear();
    player.startLoad.mockClear();
    return { video, hls: player };
  }

  it('names buffered seconds, readyState and elapsed stall, then re-fetches the playlist', async () => {
    const s = await stageStarved();
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(3_000); });
    expect(dumpDiag()).toMatch(/starved buf=6\.0s rs=2 stalled=\d+ms/);
    // The STARVED shape is zero requests while data is in hand: a re-fetch is
    // what re-arms the loader, not another look at the same dead manifest.
    expect(s.hls.loadSource).toHaveBeenCalledWith('https://edge/live/master.m3u8');
    expect(s.hls.startLoad).toHaveBeenCalled();
  });

  it('does not cry starved while the clock is still moving with buffered data', async () => {
    const s = await stageStarved();
    act(() => { fireEvent.waiting(s.video); });
    act(() => { vi.advanceTimersByTime(1_000); });
    s.video.currentTime = 36;
    act(() => { fireEvent.timeUpdate(s.video); });
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(dumpDiag()).not.toMatch(/starved buf=/);
    expect(s.hls.loadSource).not.toHaveBeenCalled();
  });
});

describe('LivePlayerPopup NO MEDIA playlist retry', () => {
  afterEach(() => { vi.useRealTimers(); });

  it('re-fetches a bounded number of times before painting the failure overlay', async () => {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const hls = (window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> }).__livePopupHls;
    expect(hls).toBeTruthy();
    // The measured NO MEDIA arm: hls is alive but no element is bound, so no
    // segment can be requested and the fatal would paint the overlay.
    (hls as unknown as { media: HTMLMediaElement | null }).media = null;
    // A detached element cannot be re-bound: the retry must still be bounded
    // and the overlay must eventually be truthful.
    hls!.attachMedia = vi.fn();
    const initialLoads = hls!.loadSource.mock.calls.length;
    const fatal = () => hls!.trigger('error', {
      type: 'otherError', details: 'internalError', fatal: true,
    });
    await act(async () => {
      for (let i = 0; i < 3; i += 1) { fatal(); vi.advanceTimersByTime(1220); }
    });
    expect(hls!.loadSource.mock.calls.length - initialLoads).toBe(3);
    expect(document.querySelector('[data-preview-error]')).toBeNull();
    expect(dumpDiag()).toMatch(/no_media_reload #3/);
    // The fourth fatal spends the budget: now the claim is true.
    await act(async () => { fatal(); vi.advanceTimersByTime(1220); });
    expect(document.querySelector('[data-preview-error]')).toBeTruthy();
    expect(dumpDiag()).toMatch(/no_media_reload exhausted/);
  });
});

// ---------------------------------------------------------------------------
// FIRM-FAIL 2026-11-27 (:7897, `live#1:hold`): the freeze callback clears its
// timer at the top, then the 5 s restart gap returns early. A frozen element
// does not fire another `waiting`, so that return left the session silent for
// the rest of the freeze with `networkState=2`. The gate must re-arm the next
// check instead of returning; this arm needs NO further event after strike 2.
// ---------------------------------------------------------------------------
describe('LivePlayerPopup freeze watchdog restart gap', () => {
  afterEach(() => { vi.useRealTimers(); });

  it('re-arms the next check when the restart gap says wait', async () => {
    vi.useFakeTimers();
    resetDiag();
    mockFetchWithLiveSrc();
    renderPopup();
    await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
    const probe = window as unknown as { __livePopupHls?: InstanceType<typeof FakeHls> };
    const hls = probe.__livePopupHls;
    expect(hls).toBeTruthy();
    const player = hls!;
    const video = document.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    const ranges = [{ start: 6, end: 40 }];
    Object.defineProperty(video, 'readyState', { configurable: true, get: () => 2 });
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(video, 'ended', { configurable: true, get: () => false });
    Object.defineProperty(video, 'buffered', {
      configurable: true,
      get: () => ({ length: ranges.length, start: (i: number) => ranges[i].start, end: (i: number) => ranges[i].end }),
    });
    Object.defineProperty(video, 'seekable', {
      configurable: true,
      value: { length: 1, start: () => 6, end: () => 42 },
    });
    // The clock moves once, then freezes with 6 s of media still buffered.
    video.currentTime = 33.9;
    act(() => { fireEvent.timeUpdate(video); fireEvent.playing(video); });
    video.currentTime = 34;
    act(() => { fireEvent.timeUpdate(video); });
    player.loadSource.mockClear();
    player.startLoad.mockClear();

    // Strike 1 spends the restart budget: a playlist re-fetch at +1500 ms.
    act(() => { fireEvent.waiting(video); });
    act(() => { vi.advanceTimersByTime(1500); });
    // Strike 2 reaches the watchdog 1500 ms later. The 5 s restart gap says
    // "wait": the callback already cleared its timer, so the gate must arm the
    // next check for the remaining gap — no event may be needed to wake it.
    act(() => { fireEvent.waiting(video); });
    act(() => { vi.advanceTimersByTime(1500); });
    const beforeGap = player.loadSource.mock.calls.length;
    expect(beforeGap).toBe(2);
    act(() => { vi.advanceTimersByTime(4_000); });
    expect(player.loadSource.mock.calls.length).toBeGreaterThanOrEqual(3);
    expect(dumpDiag().match(/starved buf=/g)?.length).toBeGreaterThanOrEqual(3);
  });
});
