import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';
import { act, configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ArchiveSearchPopup, { deepPollIsTerminal } from './ArchiveSearchPopup';
import { ApiError } from '../hooks/useApiClient';
import { todayIso } from '../archiveSearchUtils';
import { setLanguage } from '../i18n';
import { resetChannelAvatarStore } from '../channelAvatars';
import type { SavedChannel } from '../types';

// Give-up ceiling, NOT a synchronization mechanism.
//
// Every wait in this file is condition-based (waitFor/findBy), so this number
// does not buy correctness — it only decides how long we keep polling before
// declaring failure. It is raised from RTL's 1000ms default because of a
// measured fact, not a hunch: ONE populated findByRole in this popup costs
// ~290ms of pure jsdom render even on an idle box, and this file has 73 of
// them. On a box running the backend suite alongside, or one the local CPU
// governor is throttling, a legitimate render can therefore exceed 1000ms
// and the test fails on a healthy component.
//
// Raising the ceiling does not paper over a real race: the debounce is ticked
// on a controlled clock below, the chip-refetch assertion is a single waitFor
// over its observable, and the negative assertions use a deterministic quiet
// window rather than a sleep. If a wait here is genuinely broken, it now
// takes up to 5s to fail instead of 1s — slower to notice, still failing.
configure({ asyncUtilTimeout: 5000 });

const ARCHIVE_VIDEOS = {
  videos: [
    { platform: 'twitch', video_id: 'v1', channel: 'srdogg', title: 'VOD A', canonical_key: 'srdogg-2026-08-03' },
    { platform: 'kick', video_id: 'k1', channel: 'srdoglol', title: 'VOD B' },
    { platform: 'youtube', video_id: 'yt1', channel: 'srdogg', title: 'VOD C', canonical_key: 'srdogg-2026-08-03' },
  ],
};

const SAVED: SavedChannel = {
  id: 'ch-srdogg',
  displayName: 'srdogg / srdoglol',
  kickSlug: 'srdoglol',
  twitchSlug: 'srdogg',
  youtubeSlug: '',
  vodVideos: [],
  clipVideos: [],
  updatedAt: '2026-08-01T00:00:00Z',
};

/**
 * Plugin store seeding. The search panel is gated by usePlugin('archive-search'),
 * which reads the 'vodrip.plugins' localStorage key and falls back to the
 * catalog's defaultOn (true). Seed it explicitly so a future default change
 * cannot silently empty this file.
 */
const PLUGINS_LS_KEY = 'vodrip.plugins';

function setPlugins(patch: Record<string, boolean>) {
  localStorage.setItem(PLUGINS_LS_KEY, JSON.stringify(patch));
}

function mockFetch(
  hits: unknown[] = [],
  extra: Record<string, unknown> = {},
  remote: unknown = undefined,
  deep: unknown = undefined,
  avatars: unknown = { items: [] },
  joinRoutes: {
    plan?: unknown;
    downloadStatus?: unknown;
  } = {},
) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === '/api/archive/context-join' && init?.method === 'POST') {
      return new Response(JSON.stringify(joinRoutes.plan ?? { segments: [] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url === '/api/download/join' && init?.method === 'POST') {
      return new Response(JSON.stringify({ download_id: 'join-download-1', segments: 1, total_sec: 30 }), {
        status: 202, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url === '/api/download/join-download-1') {
      return new Response(JSON.stringify(joinRoutes.downloadStatus ?? { status: 'Queued', progress: 0 }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url === '/api/preview/session' && init?.method === 'POST') {
      return new Response(JSON.stringify({
        session_id: 'search-join-preview',
        master_url: '/api/preview/hls/search-join-preview/master.m3u8',
        kind: 'progressive',
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (url.includes('/api/archive/search/deep')) {
      const body = typeof deep === 'function' ? (deep as (u: string) => unknown)(url) : deep ?? { job_id: 'job-1' };
      if (body instanceof Response) return body; // deep handlers may fake non-200 HTTP
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.includes('/api/archive/search/remote')) {
      return new Response(
        JSON.stringify(remote === undefined ? { hits: [], error: null } : remote),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }
    if (url.includes('/api/archive/search/stream')) {
      const lines = [JSON.stringify({ kind: 'meta', hits, ...extra })];
      if (url.includes('remote_channel')) {
        lines.push(JSON.stringify({
          kind: 'remote',
          ...(remote === undefined ? { hits: [], error: null } : remote as object),
        }));
      }
      return new Response(lines.join('\n') + '\n', {
        status: 200,
        headers: { 'Content-Type': 'application/x-ndjson' },
      });
    }
    if (url.includes('/api/archive/search')) {
      return new Response(JSON.stringify({ hits, ...extra }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.includes('/api/archive/channel-avatars')) {
      return new Response(JSON.stringify(avatars), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.includes('/api/archive/video')) {
      return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}

function searchUrls(fetchMock: ReturnType<typeof vi.fn>): string[] {
  return fetchMock.mock.calls
    .map((c) => String(c[0]))
    .filter((u) => u.includes('/api/archive/search'));
}

function searchUrlWith(fetchMock: ReturnType<typeof vi.fn>, needle: string): string | undefined {
  return searchUrls(fetchMock).find((u) => u.includes(needle));
}

/** Mirrors SEARCH_DEBOUNCE_MS in ArchiveSearchPopup.tsx. */
const SEARCH_DEBOUNCE_MS = 250;

/**
 * Ticks the popup's 250ms search debounce on a TEMPORARY fake clock, then
 * hands the real clock back.
 *
 * The debounce is a real setTimeout in the component (ArchiveSearchPopup.tsx,
 * the inputQuery -> query effect). A starved event loop can stretch that
 * timer arbitrarily, so every test that typed a query was betting on the
 * machine being idle inside a waitFor default. Ticking it on a controlled
 * clock removes the bet.
 *
 * NOTE this is a robustness fix, not a speed fix: measured on this file, the
 * conversion moved the total by ~0 (21166ms -> 21245ms over 73 tests). The
 * file's runtime is jsdom/RTL CPU (a single populated findByRole costs ~290ms
 * here), not timer waiting. Do not expect this to make the suite faster.
 *
 * The clock cannot simply stay faked: RTL's waitFor decides whether to drive
 * the clock itself via jestFakeTimersAreEnabled(), which returns false without
 * a global jest, so a vitest fake clock is invisible to it, its own interval
 * would never fire, and every waitFor/findBy would hang. Hence: fake, tick,
 * restore, and only then wait. The debounced search resolves over microtasks
 * (the fetch stub is async), so its rows are already committed by the time the
 * real-timer wait starts.
 *
 * The window is one debounce (~250ms), well under the 2s deep-search poll, so
 * no other component timer can be reached. If the component's debounce ever
 * grows past SEARCH_DEBOUNCE_MS the timer never fires and the following
 * waitFor times out - a loud failure, not a silent pass.
 */
async function flushDebounce() {
  vi.useFakeTimers();
  try {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS + 1);
    });
  } finally {
    vi.useRealTimers();
  }
}

/** Types into the debounced search box and settles the debounce. */
async function typeQuery(input: HTMLElement, value: string) {
  fireEvent.change(input, { target: { value } });
  await flushDebounce();
}

/**
 * Advances a quiet window on the temporary fake clock and asserts nothing fired
 * during it — the deterministic replacement for "sleep N ms and hope". Used for
 * negative assertions (no extra request fired), where a real sleep proves only
 * that the machine was not busy.
 */
async function expectQuiet(fn: () => void, ms = SEARCH_DEBOUNCE_MS - 1) {
  vi.useFakeTimers();
  try {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
    fn();
  } finally {
    vi.useRealTimers();
  }
}

beforeEach(() => {
  resetChannelAvatarStore();
  // The search panel is plugin-gated; ON by default so the pre-existing
  // assertions below run ungated. A gate test overrides it explicitly.
  setPlugins({ 'archive-search': true });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers(); // deep tests fake the clock — never leak it
  setLanguage('en'); // the i18n module state is global — never leak a language into the next test
  localStorage.removeItem(PLUGINS_LS_KEY); // never leak a plugin state into the next test
});

describe('ArchiveSearchPopup', () => {
  const HIT = {
    kind: 'transcript' as const,
    platform: 'twitch',
    video_id: 'v1',
    offset_sec: 42,
    text: 'zebra stripes',
    score: 1,
    channel: 'srdogg',
  };

  it('floating mode: fixed + zIndex + 8 resize handles + grab header; embedded: none of that', () => {
    mockFetch();
    const { container, unmount } = render(
      <ArchiveSearchPopup zIndex={7} onClose={() => {}} onOpenHit={() => {}} />,
    );
    const dialog = container.querySelector('[role="dialog"]')!;
    expect(dialog).toHaveStyle({ position: 'fixed', zIndex: '7' });
    expect(container.querySelectorAll('[data-panel-resize]')).toHaveLength(8);
    // Header is the drag handle.
    expect(dialog.querySelector('div')!.className).toContain('cursor-grab');
    unmount();

    const embedded = render(
      <ArchiveSearchPopup zIndex={7} embedded onClose={() => {}} onOpenHit={() => {}} />,
    );
    const embeddedDialog = embedded.container.querySelector('[role="dialog"]')!;
    expect(embeddedDialog.className).toContain('w-full');
    expect(embeddedDialog.className).toContain('h-full');
    expect(embeddedDialog).not.toHaveStyle({ position: 'fixed' });
    expect(embeddedDialog).not.toHaveStyle({ zIndex: '7' });
    expect(embedded.container.querySelectorAll('[data-panel-resize]')).toHaveLength(0);
    expect(embeddedDialog.querySelector('div')!.className).not.toContain('cursor-grab');
  });

  it('close button stacks above the resize handles (corner handle must not eat the click)', () => {
    // jsdom has no layout/hit-testing, so assert the CSS contract instead:
    // whatever size the corner resize blocks end up being (they overlap the
    // close button at any non-zero height, and that height is being tuned on
    // another branch), the header row hosting the button must paint above
    // every z-stamped handle — that z-order is the click-eating backstop.
    mockFetch();
    const { container } = render(
      <ArchiveSearchPopup zIndex={7} onClose={() => {}} onOpenHit={() => {}} />,
    );
    const dialog = container.querySelector('[role="dialog"]')!;
    const header = dialog.firstElementChild as HTMLElement;
    const closeBtn = [...header.querySelectorAll('button')].find(
      (b) => (b.title || '').toLowerCase().includes('close'),
    )!;
    expect(closeBtn).toBeTruthy();
    expect(closeBtn.closest('div')).toBe(header); // the button rides in the raised row
    const zClass = (cls: string): number => {
      const m = cls.match(/z-\[(\d+)\]/) ?? cls.match(/z-(\d+)/);
      return m ? Number(m[1]) : 0;
    };
    const headerZ = zClass(header.className);
    const handles = [...dialog.querySelectorAll('[data-panel-resize]')];
    expect(handles.length).toBeGreaterThan(0);
    for (const h of handles) {
      expect(headerZ).toBeGreaterThan(zClass(h.className));
    }
  });

  it('kind filter chips are VOD/clip/short/video only — no LIVE chip', () => {
    mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    expect(screen.getByRole('button', { name: 'VOD' })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: 'CLIP' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'SHORT' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'VIDEO' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'LIVE' })).toBeNull();
  });

  it('floating mode: initialPos seeds the dialog position (default top-right otherwise)', () => {
    mockFetch();
    const anchored = render(
      <ArchiveSearchPopup
        zIndex={7}
        initialPos={{ x: 123, y: 45 }}
        onClose={() => {}}
        onOpenHit={() => {}}
      />,
    );
    const dialog = anchored.container.querySelector('[role="dialog"]')!;
    expect(dialog).toHaveStyle({ left: '123px', top: '45px' });
    anchored.unmount();

    const fallback = render(<ArchiveSearchPopup zIndex={7} onClose={() => {}} onOpenHit={() => {}} />);
    const fbDialog = fallback.container.querySelector('[role="dialog"]')!;
    expect(fbDialog).toHaveStyle({ left: `${window.innerWidth - 24 - 460}px`, top: '80px' });
  });

  it('onSeekHit: row click seeks, per-row open affordance still opens', async () => {
    const fetchMock = mockFetch([HIT]);
    const onSeekHit = vi.fn();
    const onOpenHit = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={onOpenHit}
        onSeekHit={onSeekHit}
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });

    fireEvent.click(row);
    expect(onSeekHit).toHaveBeenCalledTimes(1);
    expect(onSeekHit).toHaveBeenCalledWith(expect.objectContaining({ video_id: 'v1', offset_sec: 42 }));
    expect(onOpenHit).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /open .* in player/i }));
    expect(onOpenHit).toHaveBeenCalledTimes(1);
    expect(onOpenHit.mock.calls[0][0]).toMatchObject({ video_id: 'v1', offset_sec: 42 });
    expect(onOpenHit.mock.calls[0][1]).toMatchObject({ title: 'VOD A' });
    expect(onSeekHit).toHaveBeenCalledTimes(1);
  });

  it('without onSeekHit a row click still opens the hit (unchanged), no open affordance', async () => {
    const fetchMock = mockFetch([HIT]);
    const onOpenHit = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={onOpenHit} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    fireEvent.click(row);
    expect(onOpenHit).toHaveBeenCalledTimes(1);
    expect(onOpenHit.mock.calls[0][0]).toMatchObject({ video_id: 'v1', offset_sec: 42 });
    expect(onOpenHit.mock.calls[0][1]).toMatchObject({ title: 'VOD A' });
    expect(screen.queryByRole('button', { name: /open .* in player/i })).toBeNull();
  });

  it('result count row renders; ArrowDown/Enter navigate + select hits, Escape closes', async () => {
    const fetchMock = mockFetch([
      HIT,
      { ...HIT, offset_sec: 43, text: 'zebra stripes two' },
    ]);
    const onClose = vi.fn();
    const onOpenHit = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={onClose} onOpenHit={onOpenHit} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    expect(await screen.findByText(/2 results/i)).toBeInTheDocument();

    const rows = await screen.findAllByRole('button', { name: /zebra stripes/i });
    expect(rows).toHaveLength(2);
    // Navigation only while typing in the search box.
    fireEvent.keyDown(document.body, { key: 'ArrowDown' });
    expect(rows[0]).not.toHaveAttribute('aria-current');
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(rows[0]).toHaveAttribute('aria-current', 'true');
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(rows[1]).toHaveAttribute('aria-current', 'true');
    fireEvent.keyDown(input, { key: 'ArrowUp' });
    expect(rows[0]).toHaveAttribute('aria-current', 'true');
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onOpenHit).toHaveBeenCalledTimes(1);
    expect(onOpenHit.mock.calls[0][0]).toMatchObject({ video_id: 'v1', offset_sec: 42 });
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('synthetic rows never seek either', async () => {
    const fetchMock = mockFetch([
      {
        kind: 'message',
        platform: 'youtube',
        video_id: 'youtube-live-lubumr-1785714293393',
        offset_sec: 12,
        text: 'zebra synth row',
        score: 1,
        channel: 'lubumr',
      },
    ]);
    const onSeekHit = vi.fn();
    const onOpenHit = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={onOpenHit}
        onSeekHit={onSeekHit}
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra synth row/i });
    fireEvent.click(row);
    expect(onSeekHit).not.toHaveBeenCalled();
    expect(onOpenHit).not.toHaveBeenCalled();
    // No open affordance for non-playable rows either.
    expect(screen.queryByRole('button', { name: /open .* in player/i })).toBeNull();
  });

  it('renders platform logos on the filter chips', () => {
    mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    expect(screen.getByLabelText('Twitch')).toBeInTheDocument();
    expect(screen.getByLabelText('Kick')).toBeInTheDocument();
    expect(screen.getByLabelText('YouTube')).toBeInTheDocument();
  });

  it('kind badges: transcript → transcription, message → chat; title stays as-is', async () => {
    const fetchMock = mockFetch([
      { ...HIT, kind: 'transcript' as const },
      { ...HIT, kind: 'message' as const, video_id: 'v2', text: 'zebra message row' },
      { ...HIT, kind: 'title' as const, video_id: 'v3', text: 'zebra title row' },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const transcriptionRow = await screen.findByRole('button', { name: /zebra stripes/i });
    expect(within(transcriptionRow).getByText('transcription')).toBeInTheDocument();
    const messageRow = await screen.findByRole('button', { name: /zebra message row/i });
    expect(within(messageRow).getByText('chat')).toBeInTheDocument();
    const titleRow = await screen.findByRole('button', { name: /zebra title row/i });
    expect(within(titleRow).getByText('title')).toBeInTheDocument();
  });

  it('result rows render a logo per platform in hit.platforms, primary first', async () => {
    const fetchMock = mockFetch([
      { ...HIT, platforms: ['twitch', 'youtube'] },
      { ...HIT, video_id: 'k2', platform: 'kick', text: 'zebra kick row', platforms: ['kick'] },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    const svgs = within(row).getAllByLabelText(/Twitch|YouTube/);
    expect(svgs).toHaveLength(2);
    expect(svgs[0].getAttribute('aria-label')).toBe('Twitch'); // primary first
    expect(svgs[1].getAttribute('aria-label')).toBe('YouTube');
    const kickRow = await screen.findByRole('button', { name: /zebra kick row/i });
    expect(within(kickRow).getAllByLabelText('Kick')).toHaveLength(1);
    expect(within(kickRow).queryByLabelText('Twitch')).toBeNull();
  });

  it('platform filter matches hit.platforms — mirrored hits stay visible', async () => {
    const fetchMock = mockFetch([
      { ...HIT, platforms: ['twitch', 'youtube'] },
      { ...HIT, video_id: 'k2', platform: 'kick', text: 'zebra kick row', platforms: ['kick'] },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    expect(await screen.findByRole('button', { name: /zebra stripes/i })).toBeInTheDocument();

    // youtube chip: the twitch-primary hit (mirrored on youtube) still shows;
    // the kick-only hit disappears and the count reflects the visible rows.
    fireEvent.click(screen.getByText('youtube'));
    await waitFor(() => expect(searchUrlWith(fetchMock, 'platform=youtube')).toBeTruthy());
    expect(screen.getByRole('button', { name: /zebra stripes/i })).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('button', { name: /zebra kick row/i })).toBeNull());
    expect(screen.getByText('1 result')).toBeInTheDocument();
  });

  it('hides the previous rows while a chip refetch is in flight', async () => {
    // The fetch window: the literal search asks for 100k rows, so a chip
    // click costs seconds. Old rows rendered under NEW chip state for that
    // whole window read as "the chips do nothing" — the list must blank (and
    // the spinner show) until the response lands.
    let calls = 0;
    let resolvePending: ((res: Response) => void) | null = null;
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/video')) return json(ARCHIVE_VIDEOS);
      if (url.includes('/api/archive/search')) {
        calls += 1;
        // First search resolves normally; the chip-triggered refetch stays
        // in flight until the test releases it.
        if (calls === 1) return json({ hits: [HIT], enriching: [] });
        return new Promise<Response>((resolve) => {
          resolvePending = resolve;
        });
      }
      return json({});
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    expect(row).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'VOD' }));
    // Wait on the DOM condition that IS the property, and on the refetch being
    // issued, inside the SAME wait. The old form waited on calls (a plain
    // variable the fetch stub increments BEFORE React commits the blanked list)
    // and then asserted the row synchronously, so it raced the commit and lost
    // whenever the event loop was slow. The refetch promise stays unresolved
    // across this whole wait, so the request is provably in flight while the
    // stale row is asserted gone.
    await waitFor(() => {
      expect(calls).toBe(2);
      expect(screen.queryByRole('button', { name: /zebra stripes/i })).toBeNull();
    });

    resolvePending!(json({ hits: [], enriching: [] }));
    await screen.findByText(/No results for "zebra"/);
  });

  it('onOpenHit receives resolvable per-platform targets (primary first)', async () => {
    const fetchMock = mockFetch([{ ...HIT, platforms: ['twitch', 'youtube'] }]);
    const onOpenHit = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={onOpenHit} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    expect(onOpenHit).toHaveBeenCalledTimes(1);
    const [hitArg, videoArg, targetsArg] = onOpenHit.mock.calls[0] as [unknown, unknown, Array<{ platform: string; video: { video_id: string; title: string } | undefined }>];
    expect(hitArg).toMatchObject({ video_id: 'v1', offset_sec: 42 });
    // arg[1] stays the primary platform's video row (existing App contract).
    expect(videoArg).toMatchObject({ title: 'VOD A' });
    // arg[2] = twitch (primary) then the youtube mirror, resolved via canonical_key.
    expect(targetsArg.map((t) => t.platform)).toEqual(['twitch', 'youtube']);
    expect(targetsArg[1].video).toMatchObject({ video_id: 'yt1', title: 'VOD C' });
  });

  it('open degrades to the primary platform when platforms is absent', async () => {
    const fetchMock = mockFetch([HIT]);
    const onOpenHit = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={onOpenHit} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    const targetsArg = onOpenHit.mock.calls[0][2] as Array<{ platform: string; video?: { video_id: string } | undefined }>;
    expect(targetsArg.map((t) => t.platform)).toEqual(['twitch']);
    expect(targetsArg[0].video).toMatchObject({ video_id: 'v1' });
  });

  it('source filter + kind badges translate (pt-BR transcrição, es transcripción)', async () => {
    const fetchMock = mockFetch([HIT]);
    setLanguage('pt-BR');
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    expect(screen.getByRole('button', { name: 'transcrição' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'chat' })).toBeInTheDocument();
    // No 'ambos'/'both' chip — every source is a real toggle. Title is the
    // third chip and starts ON by default (F7), like the other two.
    expect(screen.queryByRole('button', { name: 'ambos' })).toBeNull();
    expect(screen.getByRole('button', { name: 'título' })).toHaveAttribute('aria-pressed', 'true');
    const input = screen.getByPlaceholderText(/PESQUISAR/);
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    expect(within(row).getByText('transcrição')).toBeInTheDocument();
    // Live language switch re-renders the same popup.
    setLanguage('es');
    await waitFor(() => expect(screen.getByRole('button', { name: 'transcripción' })).toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'chat' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'título' })).toBeInTheDocument();
    expect(within(row).getByText('transcripción')).toBeInTheDocument();
  });

  it('source filter: title ON by default omits source (full triple = both); toggling exposes it', async () => {
    const fetchMock = mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    // The opening selection (transcripts + chat + video, titles ON — F7) is
    // the full triple = the backend's 'both', so the param is OMITTED:
    // omission is exactly 'both', which runs the title pass.
    expect(searchUrlWith(fetchMock, 'q=zebra')).not.toContain('source=');

    // Turning TITLE off reduces to transcript,chat → the param appears.
    fireEvent.click(screen.getByRole('button', { name: 'title' }));
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&source=transcript%2Cchat')).toBeTruthy(),
    );

    // Turning it back on restores the full triple → the param collapses away.
    fireEvent.click(screen.getByRole('button', { name: 'title' }));
    await waitFor(() => {
      const urls = searchUrls(fetchMock).filter((u) => u.includes('q=zebra'));
      expect(urls[urls.length - 1]).not.toContain('source=');
    });

    // Deselect transcription → chat+video (comma-joined, normalised order).
    fireEvent.click(screen.getByRole('button', { name: 'transcription' }));
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&source=chat%2Cvideo')).toBeTruthy(),
    );

    // Deselect chat too → only title remains (single value, nothing to join).
    fireEvent.click(screen.getByRole('button', { name: 'chat' }));
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&source=video')).toBeTruthy(),
    );
  });

  it('semantic toggle: off by default, on sends semantic=1, disabled without transcription', async () => {
    const fetchMock = mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    expect(searchUrlWith(fetchMock, 'q=zebra')).not.toContain('semantic=');

    const toggle = screen.getByRole('button', { name: 'CONTEXT' });
    expect(toggle).not.toBeDisabled();
    fireEvent.click(toggle);
    // The lang filter defaults to '' (all languages) — chips are opt-in.
    // URLSearchParams appends semantic before mode; assert the wire contract.
    // Default source (full triple, titles ON — F7) is omitted = backend 'both'.
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&semantic=1&mode=semantic')).toBeTruthy(),
    );

    // Concept search covers transcripts only — deselecting transcription disables it.
    fireEvent.click(screen.getByRole('button', { name: 'transcription' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'CONTEXT' })).toBeDisabled());
    expect(searchUrlWith(fetchMock, 'q=zebra&source=chat%2Cvideo')).not.toContain('semantic=');

    // Re-selecting transcription re-enables it (state preserved).
    fireEvent.click(screen.getByRole('button', { name: 'transcription' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'CONTEXT' })).not.toBeDisabled());
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&semantic=1&mode=semantic')).toBeTruthy(),
    );
  });

  it('a semantic refusal shows its own detail, never "nothing archived"', async () => {
    const detail =
      'Semantic search is unavailable: the archive holds no embedded transcript segments yet (model x). Index: 0/10 segments (0.0 %), head id 0.';
    const fetchMock = mockFetch([], {
      detail,
      semantic: { served: false, reason: 'empty_index', index: {} },
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'fantasma');
    await waitFor(() => expect(screen.getByText(detail)).toBeTruthy());
    expect(screen.queryByText(/nothing archived/i)).toBeNull();
    expect(searchUrlWith(fetchMock, 'q=fantasma')).toBeTruthy();
  });


  it('unions saved channels into the dropdown and sends comma-joined slugs', async () => {
    const fetchMock = mockFetch();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        savedChannels={[SAVED]}
      />,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const select = screen.getByLabelText('Channel') as HTMLSelectElement;
    const labels = [...select.options].map((o) => o.textContent);
    // Saved channel wins both archived slug groups (srdogg/srdoglol) — one
    // merged option, no bare duplicates (placeholder aside).
    expect(labels.slice(1)).toEqual(['srdogg / srdoglol']);
    const savedOpt = [...select.options].find((o) => o.value === 'srdogg,srdoglol');
    expect(savedOpt).toBeTruthy();

    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    fireEvent.change(select, { target: { value: 'srdogg,srdoglol' } });
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&channel=srdogg%2Csrdoglol')).toBeTruthy(),
    );
  });

  it('a NEW initialChannel retargets an already-open popup (magnifier click #2)', async () => {
    // Owner report 2026-11-23: clicking the magnifier on another channel while
    // the popup was already open did nothing. The seed must act on an update,
    // not only at mount, and the new scope must reach the wire.
    const first = mockFetch();
    const { rerender } = render(
      <ArchiveSearchPopup
        zIndex={10}
        initialChannel="gaveta"
        onClose={() => {}}
        onOpenHit={() => {}}
      />,
    );
    await waitFor(() => expect(first).toHaveBeenCalled());
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(first, 'channel=gaveta')).toBeTruthy());

    const second = mockFetch();
    vi.stubGlobal('fetch', second);
    rerender(
      <ArchiveSearchPopup
        zIndex={10}
        initialChannel="cellbit"
        onClose={() => {}}
        onOpenHit={() => {}}
      />,
    );
    await waitFor(() => expect(searchUrlWith(second, 'channel=cellbit')).toBeTruthy());
    expect(searchUrlWith(second, 'channel=gaveta')).toBeFalsy();
  });

  it('initialChannel seeds the channel filter; absent keeps the old behavior', async () => {
    const seeded = mockFetch();
    const first = render(
      <ArchiveSearchPopup
        zIndex={10}
        initialChannel="titiltei"
        onClose={() => {}}
        onOpenHit={() => {}}
      />,
    );
    await waitFor(() => expect(seeded).toHaveBeenCalled());
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(seeded, 'q=zebra&channel=titiltei')).toBeTruthy());
    first.unmount();

    // Absent prop → no channel param (old behavior).
    const plain = mockFetch();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
      />,
    );
    await waitFor(() => expect(plain).toHaveBeenCalled());
    const input2 = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input2, 'zebra');
    await waitFor(() => expect(searchUrlWith(plain, 'q=zebra')).toBeTruthy());
    const urls = searchUrls(plain).filter((u) => u.includes('q=zebra'));
    expect(urls[urls.length - 1]).not.toContain('channel=');
  });

  it('dedups archived channel casing variants into one canonical option', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => new Response('{}', { status: 404 }));
    vi.stubGlobal('fetch', fetchMock);
    const videos = {
      videos: [
        { platform: 'twitch', video_id: 'v1', channel: 'Titiltei', title: 'A' },
        { platform: 'kick', video_id: 'k1', channel: 'titiltei', title: 'B' },
        { platform: 'youtube', video_id: 'yt1', channel: 'TiTiltei', title: 'C' },
        { platform: 'youtube', video_id: 'yt2', channel: 'lubumr', title: 'D' },
      ],
    };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(videos), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const select = screen.getByLabelText('Channel') as HTMLSelectElement;
    // First option is the ALL CHANNELS placeholder.
    const labels = [...select.options].map((o) => o.textContent).slice(1);
    expect(labels).toEqual(['lubumr', 'Titiltei']);
    const opt = [...select.options].find((o) => o.value.startsWith('Titiltei'));
    expect(opt?.value).toBe('Titiltei,titiltei,TiTiltei');
  });

  it('every-day toggle: default on; date pick unchecks; re-check ignores dates; uncheck re-applies', async () => {
    const fetchMock = mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    // Default: EVERY DAY checked, no date params sent.
    const dayBtn = screen.getByRole('button', { name: 'EVERY DAY' });
    expect(dayBtn).toHaveAttribute('aria-pressed', 'true');
    expect(searchUrlWith(fetchMock, 'q=zebra')).not.toContain('date_from=');

    // Picking a date unchecks it and applies the range.
    fireEvent.change(screen.getByLabelText('From date'), { target: { value: '2026-07-30' } });
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&date_from=2026-07-30')).toBeTruthy(),
    );
    expect(screen.getByRole('button', { name: 'EVERY DAY' })).toHaveAttribute('aria-pressed', 'false');

    // Re-checking keeps the stored value but ignores it.
    fireEvent.click(screen.getByRole('button', { name: 'EVERY DAY' }));
    await waitFor(() => {
      const urls = searchUrls(fetchMock).filter((u) => u.includes('q=zebra'));
      expect(urls[urls.length - 1]).not.toContain('date_from=');
    });
    expect((screen.getByLabelText('From date') as HTMLInputElement).value).toBe('2026-07-30');

    // Unchecking re-applies the still-stored date.
    fireEvent.click(screen.getByRole('button', { name: 'EVERY DAY' }));
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'q=zebra&date_from=2026-07-30')).toBeTruthy(),
    );
  });

  it('every-day uncheck with no dates seeds today and sends a closed today→today range', async () => {
    const fetchMock = mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    const today = todayIso();
    fireEvent.click(screen.getByRole('button', { name: 'EVERY DAY' }));
    await waitFor(() =>
      expect(
        searchUrlWith(fetchMock, `q=zebra&date_from=${today}&date_to=${today}`),
      ).toBeTruthy(),
    );
    // The seeded date is visible in the input, and the toggle stays off.
    expect((screen.getByLabelText('From date') as HTMLInputElement).value).toBe(today);
    expect(screen.getByRole('button', { name: 'EVERY DAY' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('start date without end date closes the range at today; end-only stays open at the start', async () => {
    const fetchMock = mockFetch();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    // From only → date_to injected as today (open-ended would reach into
    // future-dated rows).
    fireEvent.change(screen.getByLabelText('From date'), { target: { value: '2026-07-30' } });
    await waitFor(() =>
      expect(
        searchUrlWith(fetchMock, `q=zebra&date_from=2026-07-30&date_to=${todayIso()}`),
      ).toBeTruthy(),
    );

    // Mirror: To only → no date_from injected.
    fireEvent.change(screen.getByLabelText('From date'), { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('To date'), { target: { value: '2026-07-30' } });
    await waitFor(() => {
      const urls = searchUrls(fetchMock).filter((u) => u.includes('q=zebra'));
      expect(urls[urls.length - 1]).toContain('date_to=2026-07-30');
      expect(urls[urls.length - 1]).not.toContain('date_from=');
    });
  });

  it('lang chips appear only when both languages exist and send lang param', async () => {
    const hits = [
      { kind: 'transcript' as const, platform: 'youtube', video_id: 'yt1', offset_sec: 1, text: 'ola mundo', score: 1, channel: 'titiltei', lang: 'pt' },
      { kind: 'transcript' as const, platform: 'youtube', video_id: 'yt2', offset_sec: 2, text: 'hello world', score: 1, channel: 'titiltei', lang: 'en' },
    ];
    const fetchMock = mockFetch(hits);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    // Both languages present → chips visible.
    const ptBtn = await screen.findByRole('button', { name: 'PT-BR' });
    expect(screen.getByRole('button', { name: 'EN' })).toBeInTheDocument();

    fireEvent.click(ptBtn);
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra&lang=pt')).toBeTruthy());
    expect(ptBtn).toHaveAttribute('aria-pressed', 'true');

    // Clicking again clears the filter.
    fireEvent.click(ptBtn);
    await waitFor(() => {
      const urls = searchUrls(fetchMock).filter((u) => u.includes('q=zebra'));
      expect(urls[urls.length - 1]).not.toContain('lang=');
    });
  });

  it('lang chips stay hidden when hits carry a single language', async () => {
    const fetchMock = mockFetch([
      { kind: 'transcript', platform: 'youtube', video_id: 'yt1', offset_sec: 1, text: 'ola mundo', score: 1, channel: 'titiltei', lang: 'pt' },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    await screen.findByRole('button', { name: /ola mundo/i });
    expect(screen.queryByRole('button', { name: 'PT-BR' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'EN' })).toBeNull();
  });

  it('scope: renders the chip, hides channel/platform filters, locks video_id', async () => {
    const fetchMock = mockFetch();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        scope={{ videoId: 'v1', title: 'VOD A', platform: 'twitch' }}
      />,
    );
    expect(screen.getByText(/Searching in this video: VOD A/i)).toBeInTheDocument();
    expect(screen.queryByLabelText('Channel')).toBeNull();
    expect(screen.queryByText('Platform')).toBeNull();
    // Orthogonal filters stay active.
    expect(screen.getByRole('button', { name: 'transcription' })).toBeInTheDocument();

    const input = screen.getByPlaceholderText('SEARCH THIS VIDEO...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const url = searchUrlWith(fetchMock, 'q=zebra')!;
    expect(url).toContain('video_id=v1');
    expect(url).not.toContain('channel=');
    // The controls are hidden in video scope, while the request keeps the
    // known platform to disambiguate the video id at the backend.
    expect(url).toContain('platform=twitch');
  });

  it('context join preserves platform when scoped to a video', async () => {
    const fetchMock = mockFetch([HIT], {});
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        scope={{ videoId: 'v1', title: 'VOD A', platform: 'twitch' }}
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH THIS VIDEO...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    fireEvent.click(screen.getByTitle(/Join every moment of this query into one raw cut/i));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([url]) => String(url) === '/api/archive/context-join',
      );
      expect(call).toBeTruthy();
      const body = JSON.parse(String((call?.[1] as RequestInit | undefined)?.body));
      expect(body).toMatchObject({ platform: 'twitch', video_id: 'v1' });
    });
  });

  it('context join forwards the active archive filters without widening them', async () => {
    const fetchMock = mockFetch([
      { ...HIT, lang: 'pt' },
      { ...HIT, platform: 'youtube', video_id: 'yt2', offset_sec: 90, lang: 'en' },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());

    fireEvent.click(screen.getByRole('button', { name: 'Filter platform twitch' }));
    fireEvent.click(screen.getByRole('button', { name: 'Filter platform kick' }));
    fireEvent.click(screen.getByRole('button', { name: 'VOD' }));
    fireEvent.click(screen.getByRole('button', { name: 'CLIP' }));
    fireEvent.change(screen.getByLabelText('From date'), { target: { value: '2026-11-01' } });
    fireEvent.change(screen.getByLabelText('To date'), { target: { value: '2026-11-30' } });
    fireEvent.click(screen.getByRole('button', { name: 'title' }));
    fireEvent.click(screen.getByRole('button', { name: 'EXACT' }));
    fireEvent.change(screen.getByLabelText('Chat author'), { target: { value: '@Alice,bob' } });
    fireEvent.click(await screen.findByRole('button', { name: 'PT-BR' }));

    fireEvent.click(screen.getByTitle(/Join every moment of this query into one raw cut/i));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([url]) => String(url) === '/api/archive/context-join',
      );
      expect(call).toBeTruthy();
      const body = JSON.parse(String((call?.[1] as RequestInit | undefined)?.body));
      expect(body).toMatchObject({
        query: 'zebra', platform: 'twitch,kick', kind: 'vod,clip',
        source: 'transcript,chat', date_from: '2026-11-01', date_to: '2026-11-30',
        lang: 'pt', username: 'Alice,bob', hint: true, semantic: false,
        remote_hit_count: 0, mode: 'exact', limit: 300,
      });
    });
  });

  it('context join forwards semantic mode and the semantic UI limit', async () => {
    const fetchMock = mockFetch([HIT]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'CONTEXT', exact: true }));
    fireEvent.click(screen.getByTitle(/Join every moment of this query into one raw cut/i));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([url]) => String(url) === '/api/archive/context-join',
      );
      expect(call).toBeTruthy();
      const body = JSON.parse(String((call?.[1] as RequestInit | undefined)?.body));
      expect(body).toMatchObject({ semantic: true, mode: 'semantic', limit: 30 });
    });
  });

  it('propagates a completed join through the Gallery review callback', async () => {
    const plan = {
      query: 'zebra', mode: 'broad', mode_requested: 'broad', source: 'transcription',
      hits: 1, window_sec: 150, max_sec: 3600, total_sec: 30, truncated: false,
      skipped_unplayable: 0, chronology: 'chronological', skipped_no_moment: 0,
      remote_hits_excluded: 0,
      segments: [{
        platform: 'twitch', video_id: 'v1', channel: 'srdogg', title: 'VOD A',
        url: 'https://www.twitch.tv/videos/v1', start_sec: 10, end_sec: 40,
        duration_sec: 30, hits: 1, texts: ['zebra stripes'], text: 'zebra stripes', score: 1,
      }],
    };
    const fetchMock = mockFetch([HIT], {}, undefined, undefined, undefined, {
      plan,
      downloadStatus: { download_id: 'join-download-1', status: 'Completed', progress: 100 },
    });
    const onReviewJoinInGallery = vi.fn();
    const onClose = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={onClose}
        onOpenHit={() => {}}
        onReviewJoinInGallery={onReviewJoinInGallery}
      />,
    );
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(screen.getByTitle(/Join every moment of this query into one raw cut/i));
    fireEvent.click(await screen.findByRole('button', { name: 'Download joined cut' }));

    fireEvent.click(await screen.findByRole('button', { name: 'Review in Gallery' }));
    expect(fetchMock.mock.calls.some(([url]) => String(url) === '/api/download/join-download-1')).toBe(true);
    expect(onClose).toHaveBeenCalled();
    expect(onReviewJoinInGallery).toHaveBeenCalledWith('join-download-1');
  });

  it('synthetic watchdog hits show nearby chat but never open the preview', async () => {
    const fetchMock = mockFetch([
      {
        kind: 'message',
        platform: 'youtube',
        video_id: 'youtube-live-lubumr-1785714293393',
        offset_sec: 12,
        text: 'zebra synth row',
        score: 1,
        channel: 'lubumr',
      },
    ]);
    const onOpenHit = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={onOpenHit} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: /zebra synth row/i }),
      ).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole('button', { name: /zebra synth row/i }));
    await waitFor(() => expect(onOpenHit).not.toHaveBeenCalled());
    // Nearby chat still loads for the selected hit.
    expect(
      fetchMock.mock.calls.some((c) =>
        String(c[0]).includes('/api/archive/videos/youtube/youtube-live-lubumr-1785714293393/chat'),
      ),
    ).toBe(true);
  });

  it('enriching status line shows when the backend kicked background work, clears when idle', async () => {
    const enrich = [
      { platform: 'twitch', video_id: 'v2', kind: 'chat', channel: 'srdogg', title: 'VOD B' },
    ];
    let current = enrich;
    const fetchMock = mockFetch([], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [], enriching: current }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() =>
      expect(screen.getByText(/Indexing 1 video.*chat backfill/i)).toBeInTheDocument(),
    );
    // Next response idle → the line clears.
    current = [];
    await typeQuery(input, 'zebra2');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra2')).toBeTruthy());
    await waitFor(() =>
      expect(screen.queryByText(/Indexing 1 video/i)).toBeNull(),
    );
  });

  it('channel_hint chip: renders from response, ✕ dismisses via hint=0, no re-fire loop', async () => {
    let hint: string | undefined = 'srdogg';
    const fetchMock = mockFetch([], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [], enriching: [], channel_hint: hint }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    const chip = await screen.findByLabelText('Channel scope hint');
    expect(chip.textContent).toContain('scoped to srdogg');

    // The hint is an implicit backend scope: the request must NOT echo it
    // as an explicit channel (that suppressed the hint and re-fired the
    // search forever in a request loop). The remote channel-search request
    // legitimately carries channel= — exclude it from this assertion.
    const localUrls = (list: string[]) =>
      list.filter((u) => u.includes('q=zebra') && !u.includes('remote_channel='));
    const urls = localUrls(searchUrls(fetchMock));
    expect(urls[urls.length - 1]).not.toContain('channel=');

    // ✕ dismisses: the next request opts out via hint=0 and the chip stays
    // gone — and no further requests fire (response carries no hint again).
    hint = undefined;
    fireEvent.click(screen.getByLabelText('Remove channel scope'));
    await waitFor(() => {
      const u = localUrls(searchUrls(fetchMock));
      expect(u[u.length - 1]).toContain('hint=0');
    });
    expect(screen.queryByLabelText('Channel scope hint')).toBeNull();
    const count = localUrls(searchUrls(fetchMock)).length;
    await expectQuiet(() => expect(localUrls(searchUrls(fetchMock)).length).toBe(count));
  });

  it('scope object identity changes (App re-renders) do not re-fire the search', async () => {
    // App passes the preview-search scope as an inline literal — a NEW
    // object on every render (the preview player re-renders App on time
    // sync). The search effect must depend on the scope's CONTENT, not its
    // identity, or every parent render re-issues the request (the observed
    // storm: GET /api/archive/search?q=...&video_id=... re-firing every
    // ~1-2s for 25+ minutes). The response also updates enriching +
    // channel_hint — those must not feed back into the search either.
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search/remote')) {
        return new Response(
          JSON.stringify({ hits: [], error: null }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/search')) {
        return new Response(
          JSON.stringify({
            hits: [HIT],
            enriching: [{ platform: 'twitch', video_id: 'v2', kind: 'chat', channel: 'srdogg', title: 'VOD B' }],
            channel_hint: 'srdogg',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    // Local search calls only — the remote channel-title request legitimately
    // fires when the hint arrives and would pollute a raw count.
    const localSearchCount = () =>
      searchUrls(fetchMock).filter(
        (u) => u.includes('q=maranguape') && !u.includes('remote_channel='),
      ).length;

    const { rerender } = render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        scope={{ videoId: 'v1', title: 'VOD A', platform: 'twitch' }}
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH THIS VIDEO...');
    await typeQuery(input, 'maranguape');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=maranguape')).toBeTruthy());
    // Response state settled: hits + enriching + channel_hint applied.
    await screen.findByLabelText('Channel scope hint');
    const countAfterSettle = localSearchCount();
    expect(countAfterSettle).toBeGreaterThan(0);

    // Simulate an App re-render: a fresh inline scope object with identical
    // content (identity changed, meaning did not).
    rerender(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        scope={{ videoId: 'v1', title: 'VOD A', platform: 'twitch' }}
      />,
    );
    await expectQuiet(() => expect(localSearchCount()).toBe(countAfterSettle));
  });

  it('chat hit opens the whole history from the hit (half=0), not a ±30s slice', async () => {
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(
          JSON.stringify({
            messages: [
              { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'at the hit' },
              { platform: 'twitch', video_id: 'v1', offset_sec: 500, username: 'bob', text: 'way past the old 60s window' },
              { platform: 'twitch', video_id: 'v1', offset_sec: 1000, username: 'carol', text: 'end of vod' },
            ],
            truncated: false,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    fireEvent.click(row);
    // From-offset mode: half=0, anchored at the hit.
    const chatUrl = fetchMock.mock.calls
      .map((c) => String(c[0]))
      .find((u) => u.includes('/chat?'));
    expect(chatUrl).toContain('half=0');
    expect(chatUrl).toContain('offset=42');
    // Rows far beyond ±30s render — the whole remaining history is fed in.
    await screen.findByText(/way past the old 60s window/i);
    expect(screen.getByText(/end of vod/i)).toBeInTheDocument();
    // Marker line preserved at the hit offset.
    expect(screen.getByText(/Hit moment 00:42/)).toBeInTheDocument();
  });

  it('multistream chat rows label each message platform and its own role badges', async () => {
    const messageHit = {
      ...HIT,
      kind: 'message' as const,
      author: 'alice',
      badges: '["moderator/1"]',
      platforms: ['twitch', 'kick'],
    };
    const fetchMock = mockFetch([messageHit], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [messageHit], enriching: [] }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(JSON.stringify({
          messages: [
            { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice',
              text: 'twitch message', badges: '["moderator/1"]' },
            { platform: 'kick', video_id: 'k1', offset_sec: 43, username: 'alice',
              text: 'kick message', badges: '[{"name":"subscriber"}]' },
          ],
          truncated: false,
          platforms: ['twitch', 'kick'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    const { container } = render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    // The HIT row itself names the platform the matched message came from.
    expect(row.querySelector('[data-platform-badge="twitch"]')).toBeTruthy();
    expect(row.querySelector('[data-role-badge="MOD"]')).toBeTruthy();
    await waitFor(() => {
      expect(row.querySelector('[data-channel-avatar="srdogg"]')).toBeTruthy();
      expect(container.querySelector('[data-hit-group] [data-channel-avatar="srdogg"]')).toBeTruthy();
    });
    fireEvent.click(row);
    await screen.findByText(/kick message/i);
    const chatRow = (text: string) =>
      Array.from(document.querySelectorAll('p'))
        .find((el) => el.textContent?.includes(text));
    const twitchChat = chatRow('twitch message');
    expect(twitchChat?.querySelector('[data-platform-badge="twitch"]')).toBeTruthy();
    expect(twitchChat?.querySelector('[data-role-badge="MOD"]')).toBeTruthy();
    expect(twitchChat?.querySelector('[data-channel-avatar]')).toBeTruthy();
    const kickChat = chatRow('kick message');
    expect(kickChat?.querySelector('[data-platform-badge="kick"]')).toBeTruthy();
    expect(kickChat?.querySelector('[data-role-badge="SUB"]')).toBeTruthy();
  });

  it('shows a per-channel total beside the global result count', async () => {
    const hits = [
      { ...HIT, video_id: 'v1', channel: 'srdogg' },
      { ...HIT, video_id: 'v2', channel: 'srdogg' },
      { ...HIT, video_id: 'k1', channel: 'srdoglol', platform: 'kick' },
    ];
    mockFetch(hits, {});
    const { container } = render(
      <ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />,
    );
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    await waitFor(() => expect(container.querySelector('[data-channel-totals]')).toBeTruthy());
    const scroll = container.querySelector('[data-a11y="search"]');
    expect(scroll?.querySelector('[data-platform-badge]')).toBeTruthy();
    const totals = container.querySelector('[data-channel-totals]');
    expect(totals?.textContent).toContain('@srdogg 2');
    expect(totals?.textContent).toContain('@srdoglol 1');
  });

  it('renders the channel\'s REAL captured avatar in the row, not only initials', async () => {
    const url = 'https://static-cdn.jtvnw.net/jtv_user_pictures/srdogg-300x300.png';
    mockFetch(
      [{ ...HIT, video_id: 'v1', channel: 'srdogg' }],
      {},
      undefined,
      undefined,
      { items: [{ channel: 'srdogg', avatars: { twitch: url } }] },
    );
    const { container } = render(
      <ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />,
    );
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    await waitFor(() => {
      const img = container.querySelector('img[alt="srdogg"]');
      expect(img?.getAttribute('src')).toBe(url);
    });
  });

  it('appends NDJSON batches as they arrive, then takes the canonical meta page', async () => {
    const first = { ...HIT, video_id: 'v1', text: 'first batch zebra' };
    const second = { ...HIT, video_id: 'v2', text: 'second batch zebra' };
    let push: (line: object | null) => void = () => {};
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(JSON.stringify({
          kind: 'hits', hits: [first],
        }) + '\n'));
        push = (line) => {
          if (!line) { controller.close(); return; }
          controller.enqueue(encoder.encode(JSON.stringify(line) + '\n'));
        };
      },
    });
    const fetchMock = mockFetch();
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search/stream')) {
        return new Response(body, {
          status: 200, headers: { 'Content-Type': 'application/x-ndjson' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    const { container } = render(
      <ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />,
    );
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    await waitFor(() => expect(container.textContent).toContain('first batch zebra'));
    expect(container.textContent).not.toContain('second batch zebra');

    push({ kind: 'hits', hits: [second, first] }); // `first` repeats across tiers
    await waitFor(() => expect(container.textContent).toContain('second batch zebra'));
    expect(container.textContent?.match(/first batch zebra/g)).toHaveLength(1);

    push({ kind: 'meta', hits: [first, second] });
    await waitFor(() => expect(container.textContent?.match(/second batch zebra/g)).toHaveLength(1));
    push(null);
  });

  it('loads a truncated chat history in continuation pages — append, no duplicates, note clears', async () => {
    const fetchMock = mockFetch([HIT], {});
    let chatCalls = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        chatCalls += 1;
        const page1 = [
          { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'first page' },
          { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'bob', text: 'same second row' },
          { platform: 'twitch', video_id: 'v1', offset_sec: 100, username: 'carol', text: 'boundary row' },
        ];
        const page2 = [
          // The backend re-includes the equal-offset boundary row — the
          // append must dedupe it, not render it twice.
          { platform: 'twitch', video_id: 'v1', offset_sec: 100, username: 'carol', text: 'boundary row' },
          { platform: 'twitch', video_id: 'v1', offset_sec: 200, username: 'dave', text: 'second page' },
        ];
        return new Response(
          JSON.stringify({
            messages: chatCalls === 1 ? page1 : page2,
            truncated: chatCalls === 1,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    // Page 1 lands from the hit offset; the tail note says more is coming.
    await screen.findByText('first page');
    expect(chatCalls).toBe(1);
    expect(screen.queryByText('second page')).toBeNull();
    expect(screen.getByText(/Chat history continues/)).toBeInTheDocument();

    // Scroll near the bottom of the mounted rows → continuation fetch
    // anchored at the last delivered row's offset_sec (100).
    const chatScroll = screen.getByText('first page').closest('.overflow-y-auto') as HTMLElement;
    Object.defineProperty(chatScroll, 'scrollTop', { value: 900, configurable: true });
    Object.defineProperty(chatScroll, 'clientHeight', { value: 100, configurable: true });
    Object.defineProperty(chatScroll, 'scrollHeight', { value: 1000, configurable: true });
    fireEvent.scroll(chatScroll);
    await screen.findByText('second page');
    expect(chatCalls).toBe(2);
    const contUrl = fetchMock.mock.calls
      .map((c) => String(c[0]))
      .find((u) => u.includes('/chat?') && u.includes('offset=100'));
    expect(contUrl).toBeTruthy();
    expect(contUrl).toContain('half=0');
    // Appended without duplicates: the re-fetched boundary row renders once,
    // every page's rows are present.
    expect(screen.getAllByText('boundary row')).toHaveLength(1);
    expect(screen.getByText('first page')).toBeInTheDocument();
    expect(screen.getByText('same second row')).toBeInTheDocument();
    expect(screen.getByText('second page')).toBeInTheDocument();
    // The archive is fully loaded — the continuation note clears.
    await waitFor(() => expect(screen.queryByText(/Chat history continues/)).toBeNull());
  });

  it('spam_count badge: ×N on collapsed rows, absent for single messages', async () => {
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(
          JSON.stringify({
            messages: [
              { platform: 'twitch', video_id: 'v1', offset_sec: 40, username: 'bob', text: 'KEKW', spam_count: 5 },
              { platform: 'twitch', video_id: 'v1', offset_sec: 44, username: 'bob', text: 'unique thought', spam_count: 1 },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    fireEvent.click(row);
    await waitFor(() => expect(screen.getByText(/KEKW/)).toBeInTheDocument());
    expect(screen.getByText('×5')).toBeInTheDocument();
    expect(screen.queryByText('×1')).toBeNull();
  });

  it('chat-history message click seeks via onSeekOffset (shared seekToTimestamp contract)', async () => {
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(
          JSON.stringify({
            messages: [
              { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'at the hit' },
              { platform: 'twitch', video_id: 'v1', offset_sec: 500, username: 'bob', text: 'way past the old 60s window' },
            ],
            truncated: false,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    const onSeekOffset = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={10}
        onClose={() => {}}
        onOpenHit={() => {}}
        onSeekOffset={onSeekOffset}
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    await screen.findByText(/way past the old 60s window/i);
    fireEvent.click(screen.getByText(/way past the old 60s window/i));
    expect(onSeekOffset).toHaveBeenCalledTimes(1);
    expect(onSeekOffset).toHaveBeenCalledWith(500);
  });

  it('remote YouTube search: fires for a saved channel scope, renders hits, opens on click', async () => {
    const REMOTE_HIT = {
      kind: 'youtube',
      platform: 'youtube',
      video_id: 'est1',
      offset_sec: 0,
      text: 'VALE DA ESTRANHEZA #5 — o deserto',
      score: 1,
      channel: 'gaveta',
      title: 'VALE DA ESTRANHEZA #5 — o deserto',
      duration_string: '12:34',
    };
    const SAVED_GAVETA: SavedChannel = {
      id: 'ch-gaveta',
      displayName: 'gaveta',
      kickSlug: '',
      twitchSlug: '',
      youtubeSlug: 'gaveta',
      vodVideos: [],
      clipVideos: [],
      updatedAt: '2026-08-01T00:00:00Z',
    };
    const fetchMock = mockFetch([], {}, { hits: [REMOTE_HIT], error: null });
    const onOpenHit = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={7}
        onClose={() => {}}
        onOpenHit={onOpenHit}
        savedChannels={[SAVED_GAVETA]}
        initialChannel="gaveta"
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'vale da estranheza');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'remote_channel=')).toBeTruthy());
    expect(searchUrlWith(fetchMock, 'remote_channel=')).toContain('remote_channel=gaveta');
    await screen.findByText('YouTube results · @gaveta');
    const row = await screen.findByRole('button', { name: /VALE DA ESTRANHEZA #5/i });
    fireEvent.click(row);
    expect(onOpenHit).toHaveBeenCalledTimes(1);
    expect(onOpenHit.mock.calls[0][0]).toMatchObject({
      kind: 'youtube',
      video_id: 'est1',
      channel: 'gaveta',
    });
  });

  it('remote search: fires for an archived-only channel (no savedChannels), backend resolves the slug', async () => {
    const REMOTE_HIT = {
      kind: 'youtube',
      platform: 'youtube',
      video_id: 'r2',
      offset_sec: 0,
      text: 'ARCHIVED ONLY HIT',
      score: 1,
      channel: 'srdogg',
      title: 'ARCHIVED ONLY HIT',
    };
    const fetchMock = mockFetch([], {}, { hits: [REMOTE_HIT], error: null });
    const onOpenHit = vi.fn();
    render(
      <ArchiveSearchPopup
        zIndex={7}
        onClose={() => {}}
        onOpenHit={onOpenHit}
        initialChannel="srdogg"
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'remote_channel=')).toBeTruthy());
    expect(searchUrlWith(fetchMock, 'remote_channel=')).toContain('remote_channel=srdogg');
    await screen.findByText('ARCHIVED ONLY HIT');
  });

  it('remote YouTube search: empty + error states render without breaking the local list', async () => {
    const SAVED_GAVETA: SavedChannel = {
      id: 'ch-gaveta',
      displayName: 'gaveta',
      kickSlug: '',
      twitchSlug: '',
      youtubeSlug: 'gaveta',
      vodVideos: [],
      clipVideos: [],
      updatedAt: '2026-08-01T00:00:00Z',
    };
    const fetchMock = mockFetch([HIT], {}, { hits: [], error: 'YouTube search timed out — try again' });
    render(
      <ArchiveSearchPopup
        zIndex={7}
        onClose={() => {}}
        onOpenHit={() => {}}
        savedChannels={[SAVED_GAVETA]}
        initialChannel="gaveta"
      />,
    );
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'remote_channel=')).toBeTruthy());
    await screen.findByText('YouTube search timed out — try again');
    // Local hit still renders alongside the remote error note.
    expect(await screen.findByRole('button', { name: /zebra stripes/i })).toBeInTheDocument();
  });

  it('renders a relative date on hit rows with the exact date in the tooltip', async () => {
    // Built from local components so the calendar-day gap is exact in any
    // timezone: the label reads '2 days ago' regardless of the real clock.
    const d = new Date();
    const hitDate = new Date(d.getFullYear(), d.getMonth(), d.getDate() - 2, 12).toISOString();
    const fetchMock = mockFetch([{ ...HIT, date: hitDate }]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const query = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(query, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    // Target the DATE label, not "the first element with a title" — the
    // platform badge carries its own tooltip and comes first in the row.
    const dateLabel = within(row).getByText('2 days ago');
    expect(dateLabel).toHaveAttribute('title', new Date(hitDate).toLocaleString());
  });

  it('renders no date label when the hit carries no date', async () => {
    const fetchMock = mockFetch([HIT]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const query = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(query, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    const row = await screen.findByRole('button', { name: /zebra stripes/i });
    expect(row).not.toHaveTextContent(/today|yesterday|\d+ (day|week|month|year)s? ago/);
  });
});

describe('ArchiveSearchPopup USER filter', () => {
  const HIT = {
    kind: 'transcript' as const,
    platform: 'twitch',
    video_id: 'v1',
    offset_sec: 42,
    text: 'zebra stripes',
    score: 1,
    channel: 'srdogg',
  };

  it('types an author and sends it as the username param', async () => {
    const fetchMock = mockFetch([HIT]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const query = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(query, 'zebra');
    const user = screen.getByLabelText('Chat author');
    fireEvent.change(user, { target: { value: '@Scriptingkata' } });
    await waitFor(() => expect(searchUrlWith(fetchMock, 'username=Scriptingkata')).toBeTruthy());
    // The @ is stripped client-side before it hits the wire.
    expect(searchUrlWith(fetchMock, 'username=@Scriptingkata')).toBeUndefined();
  });

  it('clears the user filter with the ✕ button', async () => {
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const user = screen.getByLabelText('Chat author');
    fireEvent.change(user, { target: { value: 'scriptingkata' } });
    fireEvent.click(screen.getByTitle('Clear user filter'));
    await waitFor(() => expect(screen.getByLabelText('Chat author')).toHaveValue(''));
  });

  it('renders the author on message hit rows', async () => {
    const fetchMock = mockFetch([{ ...HIT, kind: 'message', author: '@Scriptingkata' }]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const query = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(query, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    expect(await screen.findByText('@Scriptingkata:')).toBeInTheDocument();
  });

  it('placeholder advertises comma-separated users; comma list passes through', async () => {
    const fetchMock = mockFetch([HIT]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const user = screen.getByPlaceholderText('user1,user2…');
    fireEvent.change(user, { target: { value: 'Scriptingkata,AlguemAe' } });
    await waitFor(() =>
      expect(searchUrlWith(fetchMock, 'username=Scriptingkata%2CAlguemAe')).toBeTruthy(),
    );
  });

  it('empty query + user filter fires the author-history search and renders hits', async () => {
    const fetchMock = mockFetch([
      {
        kind: 'message', platform: 'twitch', video_id: 'v1', offset_sec: 1801,
        text: 'olha a raposa', author: 'Scriptingkata', channel: 'srdogg',
        title: 'VOD A', date: '2026-08-03T17:24:00Z', video_kind: 'live',
        channel_language: null,
      },
    ]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const user = screen.getByLabelText('Chat author');
    fireEvent.change(user, { target: { value: 'Scriptingkata' } });
    await waitFor(() => expect(searchUrlWith(fetchMock, 'username=Scriptingkata')).toBeTruthy());
    expect(searchUrlWith(fetchMock, 'q=')).toBeTruthy();
    expect(await screen.findByText('Scriptingkata:')).toBeInTheDocument();
  });

  it('author filter disables the source chips (backend coerces chat-only)', async () => {
    mockFetch([]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const user = screen.getByLabelText('Chat author');
    fireEvent.change(user, { target: { value: 'Scriptingkata' } });
    for (const name of ['transcription', 'chat', 'title']) {
      expect(screen.getByRole('button', { name })).toBeDisabled();
      expect(screen.getByRole('button', { name })).toHaveAttribute(
        'title',
        'Source filters are off: searching by author returns chat messages only',
      );
    }
    // Clearing the author re-enables the chips.
    fireEvent.click(screen.getByTitle('Clear user filter'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'transcription' })).not.toBeDisabled());
  });

  it('empty query + user filter shows the author-only empty state', async () => {
    mockFetch([]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const user = screen.getByLabelText('Chat author');
    fireEvent.change(user, { target: { value: 'Scriptingkata,AlguemAe' } });
    expect(
      await screen.findByText('No archived messages from @Scriptingkata, @AlguemAe.'),
    ).toBeInTheDocument();
  });
});

describe('ArchiveSearchPopup batch-3', () => {
  // The first describe's HIT is scoped to that block — batch-3 needs its own.
  const HIT = {
    kind: 'transcript' as const,
    platform: 'twitch',
    video_id: 'v1',
    offset_sec: 42,
    text: 'zebra stripes',
    score: 1,
    channel: 'srdogg',
  };

  it('source chips: 3 chips, all ON by default (titles included), deselecting transcription leaves chat+video and disables CONTEXT', async () => {
    const fetchMock = mockFetch([]);
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    // All three chips are ON by default (F7: titles on the default surface).
    for (const name of ['transcription', 'chat', 'title']) {
      expect(screen.getByRole('button', { name })).toHaveAttribute('aria-pressed', 'true');
    }
    // The chip is labelled by what the rows ARE (titles), not by the backend
    // token ('video') — which would collide with the VIDEO *kind* chip.
    expect(screen.queryByRole('button', { name: 'video' })).toBeNull();
    // Deselect transcription → chat+video subset (no transcript for CONTEXT).
    fireEvent.click(screen.getByRole('button', { name: 'transcription' }));
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra&source=chat%2Cvideo')).toBeTruthy());
    expect(screen.getByRole('button', { name: 'CONTEXT' })).toBeDisabled();
    // Semantic never reaches the wire for non-transcript filters.
    expect(searchUrls(fetchMock).every((u) => !u.includes('semantic='))).toBe(true);
  });

  it('Indexando line dedupes kinds: "chat backfill (2), transcription" each once', async () => {
    const enrich = [
      { platform: 'twitch', video_id: 'v1', kind: 'chat', channel: 'srdogg', title: 'VOD A' },
      { platform: 'kick', video_id: 'k1', kind: 'chat', channel: 'srdoglol', title: 'VOD B' },
      { platform: 'youtube', video_id: 'yt1', kind: 'transcribe', channel: 'srdogg', title: 'VOD C' },
    ];
    const fetchMock = mockFetch([], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [], enriching: enrich }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() =>
      expect(
        screen.getByText(/Indexing 3 videos \(chat backfill \(2\), transcription\)/),
      ).toBeInTheDocument(),
    );
    // One label per kind — the 2 chat entries collapse into one "(2)".
    expect(screen.getAllByText(/Indexing 3 videos/)).toHaveLength(1);
  });

  it('refresh button re-runs the search with the current filters', async () => {
    let searchCalls = 0;
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        searchCalls += 1;
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await screen.findByRole('button', { name: /zebra stripes/i });
    const afterFirst = searchCalls;
    fireEvent.click(screen.getByRole('button', { name: 'Refresh search' }));
    await waitFor(() => expect(searchCalls).toBeGreaterThan(afterFirst));
  });

  it('Enter with no arrow-selected hit re-runs the search', async () => {
    let searchCalls = 0;
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        searchCalls += 1;
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await screen.findByRole('button', { name: /zebra stripes/i });
    const afterFirst = searchCalls;
    // No ArrowDown happened → activeIdx is -1 → Enter re-runs instead of selecting.
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(searchCalls).toBeGreaterThan(afterFirst));
  });

  it('chat group: platform chips render, hide/show filters rows, last visible chip locks', async () => {
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(
          JSON.stringify({
            messages: [
              { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'twitch row' },
              { platform: 'youtube', video_id: 'yt1', offset_sec: 100, username: 'bob', text: 'youtube row' },
            ],
            truncated: false,
            platforms: ['twitch', 'youtube'],
            next_offsets: { twitch: 42, youtube: 100 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    await screen.findByText('twitch row');
    expect(screen.getByText('youtube row')).toBeInTheDocument();

    // Both chips render, ALL on by default.
    const twChip = screen.getByTitle('Show/hide twitch chat');
    const ytChip = screen.getByTitle('Show/hide youtube chat');
    expect(twChip).toHaveAttribute('aria-pressed', 'true');
    expect(ytChip).toHaveAttribute('aria-pressed', 'true');

    // Hide youtube → its rows disappear, twitch stays, and the last visible
    // chip locks (min one platform).
    fireEvent.click(ytChip);
    expect(screen.queryByText('youtube row')).toBeNull();
    expect(screen.getByText('twitch row')).toBeInTheDocument();
    expect(ytChip).toHaveAttribute('aria-pressed', 'false');
    expect(twChip).toBeDisabled();

    // Re-show it.
    fireEvent.click(ytChip);
    expect(screen.getByText('youtube row')).toBeInTheDocument();
  });

  it('chat group continuation: page 2 echoes per-platform offsets, platform-aware dedupe', async () => {
    const fetchMock = mockFetch([HIT], {});
    let chatCalls = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        chatCalls += 1;
        const page1 = [
          { platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'first page' },
          { platform: 'youtube', video_id: 'yt1', offset_sec: 100, username: 'bob', text: 'boundary row' },
        ];
        const page2 = [
          // twitch@100 mirrors the boundary row from another platform — the
          // dedupe key carries the platform, so it renders separately.
          { platform: 'twitch', video_id: 'v1', offset_sec: 100, username: 'bob', text: 'boundary row' },
          // youtube@100 is the equal-offset re-include of page1's last row → dropped.
          { platform: 'youtube', video_id: 'yt1', offset_sec: 100, username: 'bob', text: 'boundary row' },
          { platform: 'youtube', video_id: 'yt1', offset_sec: 200, username: 'dave', text: 'second page' },
        ];
        return new Response(
          JSON.stringify({
            messages: chatCalls === 1 ? page1 : page2,
            truncated: chatCalls === 1,
            platforms: ['twitch', 'youtube'],
            next_offsets: chatCalls === 1 ? { twitch: 42, youtube: 100 } : { twitch: 100, youtube: 200 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    await screen.findByText('first page');
    expect(chatCalls).toBe(1);

    const chatScroll = screen.getByText('first page').closest('.overflow-y-auto') as HTMLElement;
    Object.defineProperty(chatScroll, 'scrollTop', { value: 900, configurable: true });
    Object.defineProperty(chatScroll, 'clientHeight', { value: 100, configurable: true });
    Object.defineProperty(chatScroll, 'scrollHeight', { value: 1000, configurable: true });
    fireEvent.scroll(chatScroll);
    await screen.findByText('second page');
    expect(chatCalls).toBe(2);

    // Continuation keeps the global offset AND echoes the per-member keyset.
    const contUrl = fetchMock.mock.calls
      .map((c) => String(c[0]))
      .find((u) => u.includes('/chat?') && u.includes('offsets='));
    expect(contUrl).toBeTruthy();
    expect(contUrl).toContain('offset=100');
    expect(contUrl).toContain('half=0');
    expect(contUrl).toContain('offsets=twitch:42');
    // Only the first member carries the 'offsets=' prefix — the rest are
    // comma-joined mid-list.
    expect(contUrl).toContain('twitch:42,youtube:100');
    // Platform-aware dedupe: youtube's equal-offset re-include dropped, the
    // twitch mirror kept — exactly 2 boundary rows + page rows.
    expect(screen.getAllByText('boundary row')).toHaveLength(2);
    expect(screen.getByText('first page')).toBeInTheDocument();
    expect(screen.getByText('second page')).toBeInTheDocument();
  });

  it('chat X button closes the chat section (selected cleared), search stays open', async () => {
    const fetchMock = mockFetch([HIT], {});
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/archive/search')) {
        return new Response(JSON.stringify({ hits: [HIT], enriching: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/chat')) {
        return new Response(
          JSON.stringify({
            messages: [{ platform: 'twitch', video_id: 'v1', offset_sec: 42, username: 'alice', text: 'twitch row' }],
            truncated: false,
            platforms: ['twitch'],
            next_offsets: { twitch: 42 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/archive/video')) {
        return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    const onClose = vi.fn();
    render(<ArchiveSearchPopup zIndex={10} onClose={onClose} onOpenHit={() => {}} />);
    const input = screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...');
    await typeQuery(input, 'zebra');
    await waitFor(() => expect(searchUrlWith(fetchMock, 'q=zebra')).toBeTruthy());
    fireEvent.click(await screen.findByRole('button', { name: /zebra stripes/i }));
    await screen.findByText('twitch row');
    // The chat header X clears only the chat section — the popup survives.
    fireEvent.click(screen.getByTitle('Close'));
    expect(screen.queryByText('Chat from hit')).toBeNull();
    expect(screen.queryByText('twitch row')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Archive search')).toBeInTheDocument();
  });
});

describe('ArchiveSearchPopup deep transcript search', () => {
  const SAVED_GAVETA: SavedChannel = {
    id: 'ch-gaveta',
    displayName: 'gaveta',
    kickSlug: '',
    twitchSlug: '',
    youtubeSlug: 'gaveta',
    vodVideos: [],
    clipVideos: [],
    updatedAt: '2026-08-01T00:00:00Z',
  };

  /** Open the popup scoped to @gaveta with a query typed (the deep panel's
   *  render gate: remote handle resolved + query >= 2 chars). */
  async function openWithQuery(fetchMock: Mock) {
    render(
      <ArchiveSearchPopup
        zIndex={7}
        onClose={() => {}}
        onOpenHit={() => {}}
        savedChannels={[SAVED_GAVETA]}
        initialChannel="gaveta"
      />,
    );
    await typeQuery(
      screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'),
      'vale da estranheza',
    );
    await waitFor(() => expect(searchUrlWith(fetchMock, 'remote_channel=gaveta')).toBeTruthy());
  }

  const startBtn = () =>
    screen.getByRole('button', { name: /Start deep search/i }) as HTMLButtonElement;

  it('stays locked until the literal word confirmar is typed, then launches and renders the job', async () => {
    let statusPolls = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        statusPolls += 1;
        return statusPolls === 1
          ? { status: 'running', scanned: 0, total: 3, no_transcript: 0, truncated: false, results: [] }
          : {
              status: 'done',
              scanned: 3,
              total: 3,
              no_transcript: 1,
              truncated: false,
              results: [
                { id: 'est1', title: 'SOTAQUE', url: 'https://youtu.be/est1', date: '2018-05-25', ts: 7,
                  snippet: '…dar a césar o que é de…' },
              ],
            };
      }
      return { job_id: 'job-1' };
    });
    // Setup + gate checks run on real timers (RTL waitFor polls with timers —
    // it can't advance under fake ones, cf. the repo's QueueTab precedent).
    await openWithQuery(fetchMock);
    expect(startBtn()).toBeInTheDocument();
    expect(startBtn().disabled).toBe(true);
    const confirmInput = screen.getByRole('textbox', { name: /Type confirmar to enable/i });
    fireEvent.change(confirmInput, { target: { value: '  CONFIRMAR  ' } });
    await waitFor(() => expect(startBtn().disabled).toBe(false));
    // Near-misses must NOT arm the gate.
    fireEvent.change(confirmInput, { target: { value: 'confirm' } });
    expect(startBtn().disabled).toBe(true);
    fireEvent.change(confirmInput, { target: { value: 'confirmar' } });
    await waitFor(() => expect(startBtn().disabled).toBe(false));

    // From here the 2s poll interval is a fake-clock advance, not a sleep (L10).
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST resolves -> poll effect -> running
    });
    expect(screen.getByText(/Scanning 0 \/ 3/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Start deep search/i })).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // next tick -> done + results
    });
    expect(screen.getByText(/dar a césar/)).toBeInTheDocument();
    expect(
      screen.getByText(/1 transcript matches · 3 scanned · 1 without captions/),
    ).toBeInTheDocument();
    expect(screen.getByText('00:07')).toBeInTheDocument();
    const post = fetchMock.mock.calls
      .map((c) => c as unknown as [RequestInfo | URL, RequestInit | undefined])
      .find((c) => String(c[0]).includes('/api/archive/search/deep') && c[1]?.method === 'POST')!;
    expect(JSON.parse(String(post[1]?.body))).toEqual({ channel: 'gaveta', query: 'vale da estranheza' });
    vi.useRealTimers();
  });

  it('double-click posts exactly once; cancel posts the cancel route, stops polling, keeps the snapshot', async () => {
    let polls = 0;
    let deepPosts = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        polls += 1;
        return { status: 'running', scanned: 1, total: 3, no_transcript: 0, truncated: false, results: [] };
      }
      deepPosts += 1;
      return { job_id: 'job-1' };
    });
    await openWithQuery(fetchMock);
    fireEvent.change(screen.getByRole('textbox', { name: /Type confirmar to enable/i }), {
      target: { value: 'confirmar' },
    });
    await waitFor(() => expect(startBtn().disabled).toBe(false));

    vi.useFakeTimers();
    // D2b: two synchronous clicks while the first POST is still in flight —
    // the in-flight latch collapses them into ONE request.
    await act(async () => {
      fireEvent.click(startBtn());
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(deepPosts).toBe(1);
    expect(screen.getByText(/Scanning 1 \/ 3/)).toBeInTheDocument();

    // L9: cancel keeps a terminal snapshot (summary branch visible) + Start returns.
    const cancel = screen.getByRole('button', { name: /^Cancel$/i });
    await act(async () => {
      fireEvent.click(cancel);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(
      fetchMock.mock.calls.some((c) => String(c[0]).endsWith('/api/archive/search/deep/job-1/cancel')),
    ).toBe(true);
    expect(screen.getByTestId('deep-summary')).toHaveTextContent(/Deep search cancelled/);
    expect(screen.getByRole('button', { name: /Start deep search/i })).toBeInTheDocument();
    // Polling stopped: advancing the clock fires no further status GETs.
    const pollsAfterCancel = polls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2200);
    });
    expect(polls).toBe(pollsAfterCancel);
    vi.useRealTimers();
  });

  it('transient poll failure (500) keeps the job: banner shows, next healthy poll clears it and progress advances', async () => {
    let statusPolls = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        statusPolls += 1;
        if (statusPolls === 2) {
          return new Response(JSON.stringify({ detail: 'internal error' }), {
            status: 500,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return {
          status: 'running',
          scanned: Math.min(statusPolls, 2),
          total: 3,
          no_transcript: 0,
          truncated: false,
          results: [],
        };
      }
      return { job_id: 'job-1' };
    });
    await openWithQuery(fetchMock);
    fireEvent.change(screen.getByRole('textbox', { name: /Type confirmar to enable/i }), {
      target: { value: 'confirmar' },
    });
    await waitFor(() => expect(startBtn().disabled).toBe(false));

    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST -> poll 1 (running 1/3)
    });
    expect(screen.getByText(/Scanning 1 \/ 3/)).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll 2 -> HTTP 500
    });
    // Honest cause surfaces: a JSON 500 is the BACKEND's own error, so its
    // detail is shown instead of the "backend not running" hint (which is for
    // a 5xx that did not come from FastAPI). The job survives either way.
    expect(screen.getByText(/internal error/)).toBeInTheDocument();
    expect(screen.queryByText(/Backend not running/)).toBeNull();
    expect(screen.getByText(/Scanning 1 \/ 3/)).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll 3 healthy -> banner retires
    });
    expect(screen.getByText(/Scanning 2 \/ 3/)).toBeInTheDocument();
    expect(screen.queryByText(/internal error/)).toBeNull();
    vi.useRealTimers();
  });

  it('404 (job gone after backend restart) is terminal: banner shows the backend detail and polling stops', async () => {
    let statusPolls = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        statusPolls += 1;
        if (statusPolls === 2) {
          return new Response(JSON.stringify({ detail: 'unknown deep search job' }), {
            status: 404,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return { status: 'running', scanned: 1, total: 3, no_transcript: 0, truncated: false, results: [] };
      }
      return { job_id: 'job-1' };
    });
    await openWithQuery(fetchMock);
    fireEvent.change(screen.getByRole('textbox', { name: /Type confirmar to enable/i }), {
      target: { value: 'confirmar' },
    });
    await waitFor(() => expect(startBtn().disabled).toBe(false));

    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST -> poll 1 (running)
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll 2 -> 404: job gone
    });
    expect(screen.getByText('unknown deep search job')).toBeInTheDocument();
    // No zombie polling: the id was cleared, so the interval is gone.
    const pollsAfterGone = statusPolls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6000);
    });
    expect(statusPolls).toBe(pollsAfterGone);
    vi.useRealTimers();
  });

  /** A finished sweep carrying three rows: an excluded kind, an included kind,
   *  and one with no video_kind at all (the backend does not emit the field
   *  yet — see the assertion below). */
  const DEEP_ROWS = [
    { id: 's1', title: 'STREAM ROW', url: 'https://youtu.be/s1', date: null, ts: 1,
      snippet: 'stream snippet', video_kind: 'stream' },
    { id: 'v1', title: 'VOD ROW', url: 'https://youtu.be/v1', date: null, ts: 2,
      snippet: 'vod snippet', video_kind: 'vod' },
    { id: 'u1', title: 'UNKNOWN ROW', url: 'https://youtu.be/u1', date: null, ts: 3,
      snippet: 'unknown snippet' },
  ];

  function doneSweep(deep: unknown) {
    return (url: string) => {
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) return deep;
      return { job_id: 'job-1' };
    };
  }

  /** Launch the sweep and let it finish; returns after the rows render. */
  async function runToDone() {
    fireEvent.change(screen.getByRole('textbox', { name: /Type confirmar to enable/i }), {
      target: { value: 'confirmar' },
    });
    await waitFor(() => expect(startBtn().disabled).toBe(false));
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST resolves -> first poll -> done
    });
  }

  it('deep sweep rows obey the kind chip (VIDEO excludes streams, keeps unknown kinds)', async () => {
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, doneSweep({
      status: 'done', scanned: 3, total: 3, no_transcript: 1, truncated: false, results: DEEP_ROWS,
    }));
    await openWithQuery(fetchMock);
    await runToDone();

    // No kind chip: every row is visible.
    expect(screen.getByText('STREAM ROW')).toBeInTheDocument();
    expect(screen.getByText('VOD ROW')).toBeInTheDocument();
    expect(screen.getByText('UNKNOWN ROW')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'VIDEO' }));

    // 'stream' is in the virtual token's exclusion set (the same NOT IN list
    // the backend applies), so the row disappears with the chip.
    expect(screen.queryByText('STREAM ROW')).toBeNull();
    expect(screen.getByText('VOD ROW')).toBeInTheDocument();
    // WHY the unknown-kind row stays: the deep payload has no video_kind yet,
    // and "not sent" is not "does not match" — hiding it would make the chip
    // look like it deleted results, exactly the bug being fixed.
    expect(screen.getByText('UNKNOWN ROW')).toBeInTheDocument();
    // The header count is the FILTERED length, so the summary can no longer
    // claim three matches above a two-row list.
    expect(
      screen.getByText(/2 transcript matches · 3 scanned · 1 without captions/),
    ).toBeInTheDocument();
    vi.useRealTimers();
  });

  it('deep sweep section empties when the transcription source chip is off', async () => {
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, doneSweep({
      status: 'done', scanned: 3, total: 3, no_transcript: 1, truncated: false, results: DEEP_ROWS,
    }));
    await openWithQuery(fetchMock);
    await runToDone();
    expect(screen.getByText('VOD ROW')).toBeInTheDocument();

    // The sweep is transcript-only traffic — it never runs a chat or title
    // pass, so excluding transcripts must empty this section, not leave it up.
    fireEvent.click(screen.getByRole('button', { name: 'transcription' }));
    expect(screen.queryByText('VOD ROW')).toBeNull();
    expect(screen.queryByText('UNKNOWN ROW')).toBeNull();
    expect(
      screen.getByText(/No transcript matches in 3 scanned videos/),
    ).toBeInTheDocument();
    vi.useRealTimers();
  });

  it('remote YouTube section is gated on transcript+chat, never on the title chip', async () => {
    const fetchMock = mockFetch([], {}, { hits: [], error: null });
    const remoteCalls = () =>
      fetchMock.mock.calls.filter((c) => String(c[0]).includes('remote_channel=')).length;
    await openWithQuery(fetchMock);
    // Title OFF (the default) does NOT suppress the remote pass.
    expect(remoteCalls()).toBe(1);

    fireEvent.click(screen.getByRole('button', { name: 'title' }));
    await waitFor(() => expect(remoteCalls()).toBe(2));

    // Dropping chat does — the remote rows are not source-scoped, so showing
    // them under a narrowed selection would contradict the chips.
    fireEvent.click(screen.getByRole('button', { name: 'chat' }));
    await waitFor(() => expect(screen.queryByText(/YouTube results/)).toBeNull());
    expect(remoteCalls()).toBe(2);
  });

  /** Poll snapshots for the pause tests: one mutable `paused` mirrors the
   *  server's park flag — pause/resume POSTs flip it, the 2s status GET
   *  carries it back (status stays 'running' while parked). `pauseStatus`
   *  fakes a rejected pause POST (409 = sweep already terminal);
   *  `goneAfterPolls` 404s the status GET from that poll onward (backend
   *  restart / job prune). */
  function pausableSweep(opts: { pauseStatus?: number; goneAfterPolls?: number } = {}) {
    const state = { paused: false, posts: [] as string[], polls: 0 };
    const deep = (url: string) => {
      if (url.includes('/pause')) {
        state.posts.push('pause');
        if (opts.pauseStatus) {
          return new Response(JSON.stringify({ detail: 'deep search job is done — nothing to pause' }), {
            status: opts.pauseStatus,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        state.paused = true;
        return { ok: true };
      }
      if (url.includes('/resume')) {
        state.posts.push('resume');
        state.paused = false;
        return { ok: true };
      }
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        state.polls += 1;
        if (opts.goneAfterPolls && state.polls > opts.goneAfterPolls) {
          return new Response(JSON.stringify({ detail: 'unknown deep search job' }), {
            status: 404,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return {
          status: 'running',
          paused: state.paused,
          scanned: 1,
          total: 3,
          no_transcript: 0,
          truncated: false,
          results: [],
        };
      }
      return { job_id: 'job-1' };
    };
    return { deep, state };
  }

  /** Arm the confirm gate and launch the sweep (fake timers from here). */
  async function launchSweep() {
    fireEvent.change(screen.getByRole('textbox', { name: /Type confirmar to enable/i }), {
      target: { value: 'confirmar' },
    });
    await waitFor(() => expect(startBtn().disabled).toBe(false));
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST resolves -> first poll
    });
  }

  it('renders deep hits INCREMENTALLY while the sweep still runs (no done-gate on rows)', async () => {
    let polls = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/cancel') || url.includes('/pause') || url.includes('/resume')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        polls += 1;
        // Two polls arrive BEFORE done: first carries 2 rows, second 3.
        const results = polls === 1 ? DEEP_ROWS.slice(0, 2) : DEEP_ROWS.slice(0, 3);
        return {
          status: 'running',
          scanned: polls,
          total: 3,
          no_transcript: 0,
          truncated: false,
          results,
        };
      }
      return { job_id: 'job-1' };
    });
    await openWithQuery(fetchMock);
    await launchSweep();

    // Poll 1: the two rows are already on screen, the sweep is NOT done.
    expect(screen.getByText('STREAM ROW')).toBeInTheDocument();
    expect(screen.getByText('VOD ROW')).toBeInTheDocument();
    expect(screen.queryByText('UNKNOWN ROW')).toBeNull();
    // Honest live header: filtered count while running (never "no results").
    expect(screen.getByTestId('deep-live')).toHaveTextContent(/2 transcript matches · 1 scanned/);
    expect(screen.queryByTestId('deep-summary')).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll 2 -> third row appears
    });
    expect(screen.getByText('UNKNOWN ROW')).toBeInTheDocument();
    expect(screen.getByTestId('deep-live')).toHaveTextContent(/3 transcript matches · 2 scanned/);
    vi.useRealTimers();
  });

  it('empty-while-running shows a searching indicator, not "no results"', async () => {
    const { deep } = pausableSweep();
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, deep);
    await openWithQuery(fetchMock);
    await launchSweep();
    expect(screen.getByTestId('deep-live')).toHaveTextContent(/Searching transcripts…/);
    expect(screen.queryByText(/No transcript matches/)).toBeNull();
    vi.useRealTimers();
  });

  it('Pause posts /pause, the label flips to Resume, the confirming poll shows the paused badge', async () => {
    const { deep, state } = pausableSweep();
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, deep);
    await openWithQuery(fetchMock);
    await launchSweep();

    const pauseBtn = screen.getByRole('button', { name: /^Pause$/i });
    await act(async () => {
      fireEvent.click(pauseBtn);
      await vi.advanceTimersByTimeAsync(0); // POST resolves -> optimistic flip
    });
    expect(
      fetchMock.mock.calls.some(
        (c) =>
          String(c[0]).endsWith('/api/archive/search/deep/job-1/pause') &&
          (c as unknown as [unknown, RequestInit?])[1]?.method === 'POST',
      ),
    ).toBe(true);
    expect(state.posts).toEqual(['pause']);
    // The 200 already swapped the control (no wait for the next tick).
    expect(screen.getByRole('button', { name: /^Resume$/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Pause$/i })).toBeNull();

    // The next poll confirms parked:true — the badge appears beside the
    // (frozen) progress numbers, which keep rendering honestly.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(screen.getByTestId('deep-paused-badge')).toHaveTextContent(/Paused/);
    expect(screen.getByTestId('deep-progress')).toHaveTextContent(/Scanning 1 \/ 3/);
    vi.useRealTimers();
  });

  it('Resume posts /resume; paused badge renders in pt-BR as "Pausada"', async () => {
    const { deep, state } = pausableSweep();
    state.paused = true; // the sweep is parked before the component starts polling
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, deep);
    await openWithQuery(fetchMock);
    await launchSweep();

    // Poll reported paused: Resume label + badge. The store-driven
    // re-render is flushed inside act (fake timers are running — no
    // advance, so no extra poll fires).
    expect(screen.getByTestId('deep-paused-badge')).toHaveTextContent(/Paused/);
    act(() => setLanguage('pt-BR'));
    expect(screen.getByTestId('deep-paused-badge')).toHaveTextContent(/Pausada/);
    const resumeBtn = screen.getByRole('button', { name: /Retomar/i });

    await act(async () => {
      fireEvent.click(resumeBtn);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(
      fetchMock.mock.calls.some(
        (c) =>
          String(c[0]).endsWith('/api/archive/search/deep/job-1/resume') &&
          (c as unknown as [unknown, RequestInit?])[1]?.method === 'POST',
      ),
    ).toBe(true);
    expect(state.posts).toEqual(['resume']);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll confirms unparked
    });
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();
    vi.useRealTimers();
  });

  it('no Pause control once the sweep is done', async () => {
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, doneSweep({
      status: 'done', scanned: 3, total: 3, no_transcript: 1, truncated: false, results: DEEP_ROWS,
    }));
    await openWithQuery(fetchMock);
    await runToDone();
    expect(screen.queryByRole('button', { name: /^Pause$/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Resume$/i })).toBeNull();
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();
    vi.useRealTimers();
  });

  it('pause POST 409: the backend detail surfaces, the optimistic flip does NOT happen, next healthy poll clears the banner', async () => {
    const { deep, state } = pausableSweep({ pauseStatus: 409 });
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, deep);
    await openWithQuery(fetchMock);
    await launchSweep();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Pause$/i }));
      await vi.advanceTimersByTimeAsync(0); // POST rejects with 409
    });
    expect(state.posts).toEqual(['pause']);
    // 409 carries no special status mapping in apiErrorMessage — the raw
    // detail is what the user sees.
    expect(screen.getByText(/nothing to pause/)).toBeInTheDocument();
    // The flip only happens on 200: the sweep never parked, so no Resume
    // label and no badge.
    expect(screen.getByRole('button', { name: /^Pause$/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Resume$/i })).toBeNull();
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // healthy poll retires the banner
    });
    expect(screen.queryByText(/nothing to pause/)).toBeNull();
    expect(screen.getByTestId('deep-live')).toBeInTheDocument();
    vi.useRealTimers();
  });

  it('pause succeeds but the job 404s on the NEXT poll: no zombie — controls unmount, badge gone, cause stays on the banner', async () => {
    const { deep, state } = pausableSweep({ goneAfterPolls: 1 });
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, deep);
    await openWithQuery(fetchMock);
    await launchSweep(); // poll 1: running, unparked

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Pause$/i }));
      await vi.advanceTimersByTimeAsync(0); // POST ok -> optimistic parked flip
    });
    expect(screen.getByTestId('deep-paused-badge')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Resume$/i })).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // poll 2 -> 404: job gone
    });
    // P2-1: the tick retired the snapshot — badge and Pause/Resume are gone
    // (pre-fix they stayed mounted forever, clicks no-op'ing on !jobId).
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();
    expect(screen.queryByTestId('deep-progress')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Resume$/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Pause$/i })).toBeNull();
    // The cause is the banner's last word (cleared when the next sweep starts).
    expect(screen.getByText('unknown deep search job')).toBeInTheDocument();
    const pollsAfterGone = state.polls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6000);
    });
    expect(state.polls).toBe(pollsAfterGone); // and no zombie polling
    vi.useRealTimers();
  });

  it('in-flight pause POST latches the button (disabled + aria-busy) and a double-click sends exactly one POST', async () => {
    // A Response whose json() never settles keeps apiPost pending forever,
    // so the deepPausing window is deterministic under fake timers.
    // executor form — tsconfig lib predates ES2024 Promise.withResolvers
    const hang = new Promise<unknown>(() => {
      /* never settles on purpose */
    });
    class HangResponse extends Response {
      json(): Promise<unknown> {
        return hang;
      }
    }
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/pause')) return new HangResponse();
      if (url.includes('/api/archive/search/deep/job-1')) {
        return { status: 'running', paused: false, scanned: 1, total: 3, no_transcript: 0, truncated: false, results: [] };
      }
      return { job_id: 'job-1' };
    });
    await openWithQuery(fetchMock);
    await launchSweep();

    const pauseBtn = screen.getByRole('button', { name: /^Pause$/i });
    await act(async () => {
      fireEvent.click(pauseBtn);
      fireEvent.click(pauseBtn); // second click lands while the POST is in flight
      await vi.advanceTimersByTimeAsync(0);
    });
    const btn = screen.getByRole('button', { name: /^Pause$/i });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute('aria-busy', 'true');
    expect(
      fetchMock.mock.calls.filter((c) => String(c[0]).endsWith('/api/archive/search/deep/job-1/pause')),
    ).toHaveLength(1);
    vi.useRealTimers();
  });

  it('a slow job-1 pause POST resolving after cancel+relaunch cannot stamp job-2 (identity guard)', async () => {
    // executor form — tsconfig lib predates ES2024 Promise.withResolvers
    let settlePause!: (body: unknown) => void;
    const pauseJson = new Promise<unknown>((resolve) => {
      settlePause = resolve;
    });
    class HangResponse extends Response {
      json(): Promise<unknown> {
        return pauseJson;
      }
    }
    let starts = 0;
    const fetchMock = mockFetch([], {}, { hits: [], error: null }, (url: string) => {
      if (url.includes('/pause')) return new HangResponse();
      if (url.includes('/cancel')) return { ok: true };
      if (url.includes('/api/archive/search/deep/job-1')) {
        return { status: 'running', paused: false, scanned: 1, total: 3, no_transcript: 0, truncated: false, results: [] };
      }
      if (url.includes('/api/archive/search/deep/job-2')) {
        return { status: 'running', paused: false, scanned: 2, total: 3, no_transcript: 0, truncated: false, results: [] };
      }
      starts += 1; // the two launch POSTs: first job-1, then the relaunch job-2
      return { job_id: starts === 1 ? 'job-1' : 'job-2' };
    });
    await openWithQuery(fetchMock);
    await launchSweep(); // job-1 polls 'Scanning 1 / 3'

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Pause$/i }));
      await vi.advanceTimersByTimeAsync(0); // POST sent, json() hangs in flight
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000); // job-1 poll 2 (still running)
    });

    // Cancel retires the snapshot; the typed 'confirmar' survives, so the
    // relaunch is a single click — new job id job-2.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Cancel$/i }));
      await vi.advanceTimersByTimeAsync(0); // cancel POST resolves
    });
    await act(async () => {
      fireEvent.click(startBtn());
      await vi.advanceTimersByTimeAsync(0); // POST job-2 -> its first poll lands
    });
    expect(screen.getByTestId('deep-progress')).toHaveTextContent(/Scanning 2 \/ 3/);
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();

    // The stale job-1 POST finally "succeeds". Without the identity guard
    // (deepJobIdRef.current === jobId in the success block) this stamps
    // paused:true onto JOB-2 — badge + wrong Resume label on a live sweep.
    await act(async () => {
      settlePause({ ok: true });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.queryByTestId('deep-paused-badge')).toBeNull();
    expect(screen.getByRole('button', { name: /^Pause$/i })).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some((c) => String(c[0]).endsWith('/api/archive/search/deep/job-2/pause')),
    ).toBe(false);
    vi.useRealTimers();
  });
});

describe('deepPollIsTerminal', () => {
  it('404/410 (job gone — backend restart or prune) is terminal: stop polling', () => {
    expect(deepPollIsTerminal(new ApiError('Deep search job not found', 404))).toBe(true);
    expect(deepPollIsTerminal(new ApiError('Gone', 410))).toBe(true);
  });
  it('other HTTP statuses are transient: keep deepJobId for the interval retry', () => {
    expect(deepPollIsTerminal(new ApiError('boom', 500))).toBe(false);
    expect(deepPollIsTerminal(new ApiError('rate limited', 429))).toBe(false);
  });
  it('plain Error (network/timeout hint from apiFetch) is transient', () => {
    expect(deepPollIsTerminal(new Error('API not reachable. Quit VOD.RIP from the tray and reopen the app.'))).toBe(false);
    expect(deepPollIsTerminal('not even an error')).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// ALWAYS_ON rule — 'archive-search' is NOT a plugin any more (only the four
// heavy tools are). usePlugin('archive-search') answers TRUE for an id outside
// the catalogue, so storing it false cannot remove the panel on ANY path that
// mounts it (App's two variants, ChannelExplorePopup, LivePlayerPopup and
// LocalFilePopup).
//
// RED ARM: reintroduce a gate in ArchiveSearchPopup.tsx that reads the stored
// value for 'archive-search' and the case below fails — the dialog disappears
// on both variants.
// ---------------------------------------------------------------------------
describe('ArchiveSearchPopup plugin gate', () => {
  it('renders a dialog (floating AND embedded) even while archive-search is stored as false, because it is ALWAYS ON', () => {
    mockFetch();
    setPlugins({ 'archive-search': false });

    const floating = render(
      <ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />,
    );
    const embedded = render(
      <ArchiveSearchPopup zIndex={0} embedded onClose={() => {}} onOpenHit={() => {}} />,
    );

    expect(floating.container.querySelector('[role="dialog"]')).toBeTruthy();
    expect(embedded.container.querySelector('[role="dialog"]')).toBeTruthy();
    // The body is mounted, not gated away: the resize handles are back.
    expect(floating.container.querySelectorAll('[data-panel-resize]').length).toBeGreaterThan(0);
  });

  it('archive-search ON still renders (the gate is not always-on)', () => {
    mockFetch();
    setPlugins({ 'archive-search': true });
    const { container } = render(
      <ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />,
    );
    expect(container.querySelector('[role="dialog"]')).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// Semantic (CTX) honesty.
//
// MEASURED 2026-11-10 on the live archive: `mode=semantic` answered 200 with
// 30 lexical rows, none flagged `semantic`, every one score=1.5 (the flat
// phrase-tier label) — a lexical answer under a semantic label — and the
// vector index covered 1 961 817 of 5 864 926 transcript segments (33.5 %).
// The API now REFUSES with 503 + the reason sentence and reports the coverage
// it can see; these arms pin what the UI does with both shapes.
//
// RED ARM: drop the `data-semantic-coverage` block and the first case fails;
// let a 503 fall through the generic "backend not running" hint and the third
// fails.
// ---------------------------------------------------------------------------
describe('ArchiveSearchPopup semantic honesty', () => {
  const CTX_HIT = {
    kind: 'transcript' as const,
    platform: 'twitch',
    video_id: 'v1',
    offset_sec: 42,
    text: 'zebra stripes',
    score: 0.71,
    channel: 'srdogg',
    semantic: true,
  };

  const INDEX = {
    indexed: 1961817,
    transcripts: 5864926,
    coverage_fraction: 0.3345,
    head_id: 2113135,
    as_of: '2026-08-17T13:26:31+00:00',
    backfill: { state: 'disabled_by_feature', detail: 'backfill disabled by feature transcribe-vod' },
  };

  it('a served CTX answer prints the index coverage instead of implying the whole archive', async () => {
    mockFetch([CTX_HIT], {
      semantic: {
        served: true,
        reason: null,
        matches: 1,
        model: 'e5-small-int8',
        model_available: true,
        index: INDEX,
      },
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'CONTEXT' }));
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');

    const note = await screen.findByText('CTX index covers 33.5 % of transcript segments');
    expect(note).toHaveAttribute('data-semantic-coverage');
    // The WHY rides in the tooltip: the 33.5 % is not a mystery number.
    expect(note.getAttribute('title')).toContain('1961817 / 5864926');
    expect(note.getAttribute('title')).toContain('transcribe-vod');
  });

  it('a caught-up index hides the note (nothing to disclaim)', async () => {
    mockFetch([CTX_HIT], {
      semantic: {
        served: true,
        reason: null,
        matches: 1,
        index: { ...INDEX, indexed: 5864926, coverage_fraction: 1 },
      },
    });
    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'CONTEXT' }));
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /zebra stripes/i })).toBeInTheDocument(),
    );
    expect(screen.queryByText(/CTX index covers/)).toBeNull();
  });

  it('a refused CTX request shows the reason sentence, never the dead-backend hint', async () => {
    const REFUSAL = {
      detail:
        'Semantic search is unavailable: the embedder model is not installed (e5-small-int8). '
        + 'Index: 1961817/5864926 segments (33.5 %), head id 2113135, vectors frozen 2026-08-17T13:26:31+00:00; '
        + 'backfill disabled by feature transcribe-vod.',
      semantic: {
        served: false,
        reason: 'embedder_missing',
        matches: 0,
        model: 'e5-small-int8',
        model_available: false,
        index: INDEX,
      },
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/archive/video')) {
          return new Response(JSON.stringify(ARCHIVE_VIDEOS), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.includes('/api/archive/search')) {
          return new Response(JSON.stringify(REFUSAL), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      }),
    );

    render(<ArchiveSearchPopup zIndex={10} onClose={() => {}} onOpenHit={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'CONTEXT' }));
    await typeQuery(screen.getByPlaceholderText('SEARCH TRANSCRIPTS + CHAT...'), 'zebra');

    expect(
      await screen.findByText(/Semantic search is unavailable: the embedder model is not installed/),
    ).toBeInTheDocument();
    // The historical lie this closes: a 503 used to read as "backend down".
    expect(screen.queryByText(/Backend not running/)).toBeNull();
    expect(screen.queryByText(/API not reachable/)).toBeNull();
    // A refusal carries no hit list, so nothing is dressed as a CTX row.
    expect(screen.queryByText('CTX')).toBeNull();
  });
});
