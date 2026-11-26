/**
 * THE ANSWER IS NOT SILENCE.
 *
 * Measured 2026-11-26 on this box: `https://www.twitch.tv/videos/1` answered
 * the create POST in 94 ms and the first poll came back `resolving=false` with
 * `resolve_error="TwitchVodUnavailable: Twitch VOD 1 is unavailable — Twitch
 * reports no playable source for it (removed, expired, or sub-only)"`. Kick
 * answers `"KickNotFound: ..."` the same way. The UI rendered BOTH as the
 * deadline key — "No response from server" — a sentence that claims the server
 * said nothing while its exact refusal was sitting in the response body.
 *
 * This test drives the REAL open path (URL box → the card's WATCH PREVIEW
 * button → `openPreview` → `waitForPreviewSessionReady`) and asserts:
 *
 *   answered  the mapped, human message is on screen, the raw reason reaches
 *             the diagnostic ring, and 'No response from server' is NOT shown.
 *   silent    nothing ever answers inside the 30 s poll budget — and only then
 *             does 'No response from server' appear.
 *
 * Mutation checks: deleting the `resolved.outcome === 'answered'` branch in
 * App.tsx makes arm 1 render the deadline key (and drops the diag entry);
 * reporting `answered` on the poll deadline makes arm 2 render the mapped
 * message instead of the silence key.
 *
 * The metadata extract is NOT part of this contract: `fetchVideoInfo` starts by
 * clearing `error`, so the test opens through the card button (which needs no
 * metadata) instead of pressing Enter (which fires the extract afterwards).
 *
 * TIMERS ARE REAL. Faking them made the App's zero-delay re-arming media
 * timers spin forever inside `advanceTimersByTimeAsync` (measured: one run
 * died at a 4 GB V8 heap limit after ~8 min). Arm 2 advances the poll's clock
 * instead — `Date.now` is a leaf, and the poll's budget is its only consumer
 * here.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import App from './App';
import { dumpDiag } from './previewDiag';

// jsdom has no ResizeObserver; the preview row pins its height through one
// (App.tsx) and an undefined global throws inside a passive effect, taking the
// whole tree down with it instead of failing an assertion.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
if (typeof globalThis.ResizeObserver === 'undefined') {
  (globalThis as { ResizeObserver?: unknown }).ResizeObserver = ResizeObserverStub;
}

const VOD_URL = 'https://www.twitch.tv/videos/1';
const RAW_REASON =
  'TwitchVodUnavailable: Twitch VOD 1 is unavailable — Twitch reports no playable source for it (removed, expired, or sub-only)';
const MAPPED =
  'This VOD is unavailable on Twitch — removed, expired, subscriber-only, or region-locked';
const SILENCE = 'No response from server';

/** The instant-create shell: `resolving=true`, placeholders everywhere. */
const SHELL = {
  session_id: 's1',
  kind: 'hls',
  resolving: true,
  duration_sec: 0,
  trim_timeline: false,
  variant_heights: [],
  playback_url: '',
};

/**
 * @param poll body the session snapshot answers with, on every poll.
 */
function installFetch(poll: Record<string, unknown>) {
  const tap = { polls: 0 };
  const json = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(typeof input === 'string' ? input : (input as URL).href ?? input);
    const path = url.split('?')[0];
    if (path === '/api/preview/session' && (init?.method ?? 'GET').toUpperCase() === 'POST') {
      return json(SHELL);
    }
    if (path === '/api/preview/session/s1') {
      tap.polls += 1;
      return json({ ...SHELL, ...poll });
    }
    // Everything else the app asks for on boot (settings, live status, warm,
    // event beacons): answer cheaply and at once.
    return json({});
  }));
  return tap;
}

/** Type the URL into the real card input (no Enter: that starts the extract). */
function enterUrl() {
  const input = screen.getByPlaceholderText('PASTE VOD OR CLIP LINK...');
  fireEvent.change(input, { target: { value: VOD_URL } });
}

/**
 * The card's own WATCH PREVIEW button appears once the metadata deadline
 * passes (1 500 ms) — it exists so a preview never waits on the extract.
 */
async function clickCardPreview() {
  const button = await screen.findByRole(
    'button',
    { name: /watch preview/i },
    { timeout: 4000 },
  );
  await act(async () => {
    button.click();
  });
}

beforeEach(() => {
  localStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a resolve failure the server ANSWERED with', () => {
  it('renders the mapped reason, keeps the raw one in diag, and never says "no response"', async () => {
    installFetch({ resolving: true, resolve_error: RAW_REASON });
    render(<App />);
    enterUrl();
    await clickCardPreview();

    expect(await screen.findByText(MAPPED)).toBeInTheDocument();
    expect(screen.queryByText(SILENCE)).toBeNull();
    // No internal jargon on screen: the class-name prefix is not user copy.
    expect(screen.queryByText(/TwitchVodUnavailable/)).toBeNull();
    // ...but the diagnostic ring carries it, which is what the timing ledger
    // serialises on failure.
    expect(dumpDiag(50)).toContain('TwitchVodUnavailable');
  });

  it("maps a Kick refusal to the Kick wording, not Twitch's", async () => {
    installFetch({ resolving: true, resolve_error: 'KickNotFound: video 42 not found' });
    render(<App />);
    enterUrl();
    await clickCardPreview();

    expect(await screen.findByText(
      'This VOD is unavailable on Kick — it does not exist or was removed',
    )).toBeInTheDocument();
    expect(screen.queryByText(SILENCE)).toBeNull();
  });
});

describe('a poll that receives nothing', () => {
  it('keeps "No response from server" for silence — and only after the budget', async () => {
    const tap = installFetch({ resolving: true }); // never answers, never errors
    // Once the poll has begun, the clock jumps past its 30 s budget. The next
    // `while (Date.now() < deadline)` finds the budget spent, which is exactly
    // what a server that never answered looks like to the poll.
    const realNow = Date.now;
    let pastBudget = false;
    vi.spyOn(Date, 'now').mockImplementation(() => realNow() + (pastBudget ? 40_000 : 0));
    render(<App />);
    enterUrl();
    // The card's button only exists after the 1 500 ms metadata deadline;
    // nothing polls before the click, so the clock is still real here.
    await clickCardPreview();

    // Wait for the poll to actually be running before spending its budget.
    await vi.waitFor(() => expect(tap.polls).toBeGreaterThan(0), { timeout: 4000 });
    expect(screen.queryByText(SILENCE)).toBeNull(); // nothing concluded yet
    pastBudget = true;

    expect(await screen.findByText(SILENCE, {}, { timeout: 6000 })).toBeInTheDocument();
    // Silence proves SILENCE, never a verdict it never received.
    expect(screen.queryByText(MAPPED)).toBeNull();
    expect(screen.queryByText(/TwitchVodUnavailable|KickNotFound/)).toBeNull();
  });
});
