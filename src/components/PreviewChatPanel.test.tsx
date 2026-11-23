import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render as rtlRender, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import PreviewChatPanel, { type PreviewPanelPayload } from './PreviewChatPanel';
import { A11Y_CHANGED_EVENT } from '../a11yPrefs';

const PAYLOAD: PreviewPanelPayload = {
  transcript: [
    { offset_sec: 0, text: 'hello world' },
    { offset_sec: 5, text: 'second line' },
    { offset_sec: 10, text: 'third line' },
    { offset_sec: 15, text: 'fourth line' },
  ],
  chat: [
    { offset_sec: 1, text: 'gg', username: 'alice', spam_count: 1 },
    { offset_sec: 3, text: 'LETS GO', username: 'bob', spam_count: 12 },
    { offset_sec: 8, text: 'hi', username: 'carol', spam_count: 1 },
    { offset_sec: 20, text: 'pog', username: 'dave', spam_count: 1 },
  ],
  events: [
    { offset_sec: 3, end_sec: 3.6, event: 'Laughter', score: 0.93 },
    { offset_sec: 12.5, end_sec: 13.2, event: 'Clapping', score: 0.81 },
  ],
  has_transcript: true,
  has_chat: true,
};

const EMPTY_PAYLOAD: PreviewPanelPayload = {
  transcript: [],
  chat: [],
  events: [],
  has_transcript: false,
  has_chat: false,
};

/** jsdom has no scrollIntoView; the panel calls it for active-row sync. */
const origScrollIntoView = Element.prototype.scrollIntoView;

const SUBTITLES_PAYLOAD = {
  url: 'https://www.youtube.com/watch?v=yt1',
  lang: 'pt',
  source: 'manual',
  has_subtitles: true,
  rows: [
    { offset_sec: 1, text: 'primeira legenda' },
    { offset_sec: 6, text: 'segunda legenda' },
  ],
};

/** A Twitch/Kick preview-captions body: local ASR over the head of the VOD.
 *  Same shape as the YouTube one on purpose — see PreviewSubtitlesPayload. */
const ASR_SUBTITLES_PAYLOAD = {
  url: 'https://www.twitch.tv/videos/2892722496',
  lang: null,
  source: 'asr',
  has_subtitles: true,
  rows: [
    { offset_sec: 0, text: 'asr fala um' },
    { offset_sec: 7, text: 'asr fala dois' },
  ],
  covered_sec: 300,
  partial: true,
};

function mockPanelFetch(
  payload: PreviewPanelPayload | null,
  status = 200,
  failFor: (url: string) => boolean = () => false,
  subtitlesPayload: object | null = SUBTITLES_PAYLOAD,
  subtitlesDelayMs = 0,
  /** Twitch/Kick ASR body; null = 200 with `null` rows (as the backend's
   *  "nothing to show" answer would be shaped, minus the payload). */
  asrPayload: object | null = ASR_SUBTITLES_PAYLOAD,
  /** Non-200 for the ASR endpoint — the unreachable-audio 502. */
  asrStatus = 200,
) {
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/preview/panel/')) {
      if (failFor(url)) return new Response(JSON.stringify({ detail: 'boom' }), { status: 500 });
      return new Response(JSON.stringify(payload), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    // Twitch/Kick preview captions. Matched before /api/subtitles for
    // readability only — '/api/preview/subtitles/' does not contain
    // '/api/subtitles', so the two cannot collide.
    if (url.includes('/api/preview/subtitles/')) {
      if (asrStatus !== 200) {
        return new Response(JSON.stringify({ detail: 'Could not build preview subtitles' }), {
          status: asrStatus,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (subtitlesDelayMs > 0)
        await new Promise<void>((resolve) => { setTimeout(resolve, subtitlesDelayMs); });
      return new Response(JSON.stringify(asrPayload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.includes('/api/subtitles')) {
      if (failFor(url)) return new Response(JSON.stringify({ detail: 'boom' }), { status: 500 });
      // executor form — tsconfig lib predates ES2024 Promise.withResolvers
      if (subtitlesDelayMs > 0)
        await new Promise<void>((resolve) => { setTimeout(resolve, subtitlesDelayMs); });
      return new Response(JSON.stringify(subtitlesPayload), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}
/** Existing panel tests target chat; explicitly opt those fixtures into it
 * while the product default remains the transcription tab. */
function render(...args: Parameters<typeof rtlRender>) {
  const result = rtlRender(...args);
  const chat = screen.queryByRole('tab', { name: 'Chat' });
  if (chat?.getAttribute('aria-selected') === 'false') fireEvent.click(chat);
  return result;
}

function activeRowText(): string {
  const el = document.querySelector('[data-panel-row][aria-current="true"]');
  return el ? (el.textContent ?? '') : '';
}

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});
afterAll(() => {
  Element.prototype.scrollIntoView = origScrollIntoView;
});
beforeEach(() => {
  // Flush rAF synchronously so the resize handler's direct style writes land.
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    cb(0);
    return 0;
  });
  vi.stubGlobal('cancelAnimationFrame', () => {});
  localStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('PreviewChatPanel', () => {
  it('fetches the panel payload and renders chat rows with a ×N spam badge', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/preview/panel/twitch/v1?limit=');

    await waitFor(() => {
      expect(screen.getByText('LETS GO')).toBeTruthy();
    });
    expect(screen.getByText('alice:')).toBeTruthy();
    // spam_count > 1 → ×N badge (reuses the archive-search pattern).
    const badge = screen.getByText('×12');
    expect(badge).toBeTruthy();
    expect(badge.getAttribute('title')).toContain('identical messages collapsed');
    // spam_count === 1 rows carry no badge.
    expect(screen.queryByText('×1')).toBeNull();
  });

  it('labels each chat row with its own platform and stored role badges', async () => {
    mockPanelFetch({
      ...PAYLOAD,
      chat: [
        { offset_sec: 1, text: 'gg', username: 'alice', spam_count: 1, platform: 'kick',
          badges: '[{"name":"moderator"}]' },
        { offset_sec: 3, text: 'LETS GO', username: 'bob', spam_count: 1, platform: 'twitch',
          badges: '["lead_moderator/1","subscriber/12","vip/1"]' },
        { offset_sec: 8, text: 'hi', username: 'carol', spam_count: 1, platform: 'youtube',
          badges: '["Moderador"]' },
      ],
    });
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('alice:')).toBeTruthy());
    const rowFor = (name: string) =>
      Array.from(document.querySelectorAll('[data-panel-row]'))
        .find((el) => el.textContent?.includes(name));
    const kick = rowFor('alice:');
    expect(kick?.querySelector('[data-platform-badge="kick"]')).toBeTruthy();
    expect(kick?.querySelector('[data-role-badge="MOD"]')).toBeTruthy();
    const twitch = rowFor('bob:');
    expect(twitch?.querySelector('[data-platform-badge="twitch"]')).toBeTruthy();
    expect(twitch?.querySelector('[data-role-badge="SUB"]')).toBeTruthy();
    expect(twitch?.querySelector('[data-role-badge="MOD"]')).toBeTruthy();
    const youtube = rowFor('carol:');
    expect(youtube?.querySelector('[data-platform-badge="youtube"]')).toBeTruthy();
    expect(youtube?.querySelector('[data-role-badge="MOD"]')).toBeTruthy();
  });

  it('chat and transcript rows carry a11y hooks and multiply their real row height', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    const cue = document.querySelector('[data-a11y="transcript"][data-panel-cue-row]') as HTMLElement;
    expect(cue).toBeTruthy();
    const cueH = parseFloat(cue.style.height);
    expect(cueH).toBeGreaterThan(0);
    act(() => {
      document.documentElement.style.setProperty('--a11y-transcript', '1.5');
      window.dispatchEvent(new Event(A11Y_CHANGED_EVENT));
    });
    expect(parseFloat(cue.style.height)).toBeCloseTo(cueH * 1.5);
    document.documentElement.style.removeProperty('--a11y-transcript');

    fireEvent.click(screen.getByRole('tab', { name: 'Chat' }));
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    const chat = document.querySelector('[data-a11y="chat"][data-panel-row]') as HTMLElement;
    expect(chat).toBeTruthy();
    const chatH = parseFloat(chat.style.height);
    expect(chatH).toBe(24);
    act(() => {
      document.documentElement.style.setProperty('--a11y-chat', '1.5');
      window.dispatchEvent(new Event(A11Y_CHANGED_EVENT));
    });
    expect(parseFloat(chat.style.height)).toBeCloseTo(chatH * 1.5);
    document.documentElement.style.removeProperty('--a11y-chat');
    act(() => window.dispatchEvent(new Event(A11Y_CHANGED_EVENT)));
  });

  it('opens on transcription tab by default and preserves an explicit chat selection', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    expect(screen.getByRole('tab', { name: 'Transcript' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.click(screen.getByRole('tab', { name: 'Chat' }));
    expect(screen.getByRole('tab', { name: 'Chat' })).toHaveAttribute('aria-selected', 'true');
  });
  it('fetches the panel payload at session-create, before the video starts', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    // Session created → the archive payload fetches immediately; nothing the
    // panel fetches waits for canplay (the Twitch chat backfill must kick
    // off before playback starts). The fetch goes through the concurrency
    // lane, so wait for it rather than asserting synchronously.
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/preview/panel/twitch/v1?limit=');
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
  });

  it('fetches YouTube subtitles at preview open, in parallel with video loading (no play gate)', async () => {
    const fetchMock = mockPanelFetch(EMPTY_PAYLOAD);
    const { rerender } = render(
      <PreviewChatPanel platform="youtube" videoId="yt1" currentTime={1.5} />,
    );
    // The live captions fetch starts as soon as the URL-only state is known
    // (session-create), NOT on canplay — subtitles load alongside the video.
    const urls = () => fetchMock.mock.calls.map((c) => String(c[0]));
    await waitFor(() => expect(urls().some((u) => u.includes('/api/subtitles'))).toBe(true));
    expect(urls().some((u) => u.includes('/api/preview/panel/'))).toBe(true);
    await waitFor(() => expect(screen.getByText('primeira legenda')).toBeTruthy());
    // Playback advancing must not re-trigger the fetch (deduped by videoId).
    rerender(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={12} />);
    expect(urls().filter((u) => u.includes('/api/subtitles')).length).toBe(1);
  });

  it('bounds the subtitles cache: >8 distinct videos prune the oldest (a pruned video re-fetches)', async () => {
    const fetchMock = mockPanelFetch(EMPTY_PAYLOAD);
    const { rerender } = render(
      <PreviewChatPanel platform="youtube" videoId="yt1" currentTime={0} />,
    );
    const subsCalls = () =>
      fetchMock.mock.calls.filter((c) => String(c[0]).includes('/api/subtitles')).length;
    await waitFor(() => expect(subsCalls()).toBe(1));

    // 8 more distinct videos fill the cache past 8 → the OLDEST (yt1) is pruned.
    for (let i = 2; i <= 9; i++) {
      rerender(<PreviewChatPanel platform="youtube" videoId={`yt${i}`} currentTime={0} />);
      await waitFor(() => expect(subsCalls()).toBe(i));
    }

    // Revisit yt1: pruned → fetched again instead of served from the cache
    // (an unbounded cache would have kept it and skipped the network).
    rerender(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={0} />);
    await waitFor(() => expect(subsCalls()).toBe(10));
  });

  it('renders subtitles that arrive late, after the panel opened', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, () => false, SUBTITLES_PAYLOAD, 60);
    render(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={1.5} />);
    // The fetch is already in flight from preview open; the caption appears
    // the moment the response lands — no playback signal involved.
    await waitFor(() => expect(screen.getByText('primeira legenda')).toBeTruthy());
  });

  it('colors usernames: platform color wins, palette fallback otherwise', async () => {
    const colored: PreviewPanelPayload = {
      ...PAYLOAD,
      chat: [
        // Platform-provided color (YouTube authorNameTextColor).
        { offset_sec: 1, text: 'oi', username: 'alice', spam_count: 1, color: '#FF0033' },
        // No stored color → deterministic palette by (username, platform).
        { offset_sec: 3, text: 'olá', username: 'bob', spam_count: 1 },
      ],
    };
    mockPanelFetch(colored);
    render(<PreviewChatPanel platform="youtube" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('oi')).toBeTruthy());
    const alice = screen.getByText('alice:');
    const bob = screen.getByText('bob:');
    // jsdom normalizes hex to rgb().
    expect(alice.getAttribute('style')).toContain('rgb(255, 0, 51)');
    expect(bob.getAttribute('style')).toMatch(/color:\s*rgb\(/);
    // The same user renders the same fallback color across renders.
    expect(bob.getAttribute('style')).toBe(screen.getByText('bob:').getAttribute('style'));
  });

  it('switches tabs: transcript rows and chat empty state', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="youtube" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());

    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    // ONE transcript tab: the old "Subtitles" sibling is gone (owner order
    // 2026-11-23), and the cue list is the thing it used to show one line at a
    // time.
    expect(screen.queryByRole('tab', { name: 'Subtitles' })).toBeNull();
    expect(document.querySelector('[data-subtitle-line]')).toBeNull();
  });

  // REPLACES "offers the Subtitles tab for Twitch/Kick previews". Both tabs
  // listed timestamped words, so the panel now has ONE ("Transcrição"): the
  // archived transcript when there is one, captions/ASR otherwise.
  it('offers exactly one Transcript tab on every platform, fed by the archive first', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    const { rerender } = render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    expect(screen.getByRole('tab', { name: 'Transcript' })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Subtitles' })).toBeNull();
    // The archive rows are already here, so ASR is never paid for.
    expect(fetchMock.mock.calls.some((c) => String(c[0]).includes('/api/preview/subtitles/'))).toBe(
      false,
    );

    // Kick gets the same single tab.
    rerender(<PreviewChatPanel platform="kick" videoId="kick-uuid-1" currentTime={0} />);
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Transcript' })).toBeTruthy());
    expect(screen.queryByRole('tab', { name: 'Subtitles' })).toBeNull();
  });

  it('interleaves acoustic events into the transcript timeline in offset order', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());

    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => {
      // Events must sit between the transcript segments at their offsets:
      // Laughter@3 between hello world@0 and second line@5; Clapping@12.5
      // between third line@10 and fourth line@15 (NOT appended at the end).
      const rows = Array.from(document.querySelectorAll('[data-panel-row]')).map(
        (el) => el.textContent ?? '',
      );
      expect(rows[0]).toContain('hello world');
      expect(rows[1]).toContain('Laughter');
      expect(rows[2]).toContain('second line');
      expect(rows[3]).toContain('third line');
      expect(rows[4]).toContain('Clapping');
      expect(rows[5]).toContain('fourth line');
    });

    // Tooltip carries the exact range + confidence.
    const laugh = document.querySelector('[data-event-row="Laughter"]') as HTMLElement;
    expect(laugh).toBeTruthy();
    expect(laugh.title).toContain('93%');
    expect(laugh.title).toContain('0.6s');
    expect(laugh.textContent).toContain('(0.6s)');
  });

  it('empty payload shows per-tab empty states; the Transcript tab falls back to ASR rows', async () => {
    mockPanelFetch(EMPTY_PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => {
      expect(screen.getByText('No archived chat for this video.')).toBeTruthy();
    });
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    // With no archived transcript the SAME tab lists the ASR rows instead of
    // withholding them behind a second tab.
    await waitFor(() => {
      expect(screen.getByText('asr fala um')).toBeTruthy();
    });
    expect(screen.queryByText('No transcript for this video.')).toBeNull();
  });

  it('null platform/videoId (clip/live/channel previews) shows an explanatory message instead of a blank panel', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    const { rerender } = render(<PreviewChatPanel platform={null} videoId={null} currentTime={0} />);
    const MSG = "Chat and transcript history aren't available for this kind of preview.";
    await waitFor(() => {
      expect(screen.getByText(MSG)).toBeTruthy();
    });
    expect(fetchMock).not.toHaveBeenCalled(); // nothing to fetch without a key
    // The message is per-panel, not per-tab — switching tabs must not blank it.
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText(MSG)).toBeTruthy());
    // Once a key resolves (e.g. an archived VOD URL pasted in), the panel
    // fetches and renders normally instead of showing the message.
    rerender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Chat' }));
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    expect(screen.queryByText(MSG)).toBeNull();
  });

  it('opens on the transcription tab when chat is unavailable', async () => {
    mockPanelFetch({ ...PAYLOAD, chat: [], has_chat: false });
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    expect(screen.getByRole('tab', { name: 'Transcript' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByText('No archived chat for this video.')).toBeNull();
  });

  it('highlights the active chat/transcript row and follows the playhead', async () => {
    mockPanelFetch(PAYLOAD);
    const { rerender } = render(
      <PreviewChatPanel platform="youtube" videoId="v1" currentTime={6} />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    // chat offsets [1,3,8,20]: t=6 → last offset ≤ 6 is index 1 (LETS GO).
    expect(activeRowText()).toContain('LETS GO');

    // transcript offsets [0,5,10,15]: t=6 → index 1 (second line).
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(activeRowText()).toContain('second line'));

    // Seek to t=12: transcript active row moves to index 2.
    rerender(<PreviewChatPanel platform="youtube" videoId="v1" currentTime={12} />);
    await waitFor(() => expect(activeRowText()).toContain('third line'));
  });

  it('collapses and expands without losing data', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.click(screen.getByTitle('Collapse panel'));
    expect(document.querySelector('[data-preview-chat-panel-collapsed]')).toBeTruthy();
    expect(screen.queryByText('LETS GO')).toBeNull(); // unmounted from DOM
    fireEvent.click(document.querySelector('[data-preview-chat-panel-collapsed]')!);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy()); // cached, no refetch
  });

  it('controlled mode: host owns open state, no collapsed strip, collapse reports out', async () => {
    mockPanelFetch(PAYLOAD);
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} open={false} onOpenChange={onOpenChange} />,
    );
    // Host-owned open: the collapsed side strip never renders (the explore
    // mini preview opens chat from its own button next to 'Search this video').
    expect(document.querySelector('[data-preview-chat-panel-collapsed]')).toBeNull();
    // Host flips the prop → panel renders without internal state.
    rerender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} open onOpenChange={onOpenChange} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Chat' }));
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    // Collapse button reports the close intent to the host instead of
    // closing itself.
    fireEvent.click(screen.getByTitle('Collapse panel'));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('retries after a fetch error', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD, 200, () => true); // always fail
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => {
      expect(screen.getByText("Couldn't load panel data.")).toBeTruthy();
    });
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/preview/panel/')) {
        return new Response(JSON.stringify(PAYLOAD), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
  });

  it('render boundary: panel-internal state changes never re-render the player sibling', async () => {
    let playerRenders = 0;
    function PlayerStub() {
      playerRenders += 1;
      return <div data-testid="player-stub" />;
    }
    function Harness() {
      const [t] = useState(5);
      return (
        <div style={{ display: 'flex' }}>
          <PlayerStub />
          <PreviewChatPanel platform="twitch" videoId="v1" currentTime={t} />
        </div>
      );
    }
    mockPanelFetch(PAYLOAD);
    render(<Harness />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    const rendersAfterMount = playerRenders;

    // Tab switch (panel-internal state) → parent/player untouched.
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    expect(playerRenders).toBe(rendersAfterMount);

    // Collapse + re-expand (panel-internal state) → untouched.
    fireEvent.click(screen.getByTitle('Collapse panel'));
    fireEvent.click(document.querySelector('[data-preview-chat-panel-collapsed]')!);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    expect(playerRenders).toBe(rendersAfterMount);

    // Resize drag (rAF + direct style writes) → untouched during AND after.
    const panelEl = document.querySelector('[data-preview-chat-panel]') as HTMLElement;
    panelEl.style.width = '320px';
    fireEvent.pointerDown(document.querySelector('[data-panel-resize-handle]')!, {
      pointerId: 1,
      clientX: 400,
    });
    fireEvent.pointerMove(panelEl, { pointerId: 1, clientX: 350 });
    expect(panelEl.style.width).toBe('370px'); // 320 + (400-350), direct write
    expect(playerRenders).toBe(rendersAfterMount);
    fireEvent.pointerUp(panelEl, { pointerId: 1, clientX: 350 });
    expect(playerRenders).toBe(rendersAfterMount);
    expect(panelEl.style.width).toBe('370px'); // committed state matches

    // Note: playback-time changes flow through the parent's pre-existing
    // previewTimeUi throttle (~4 Hz, not per frame) and re-render the whole
    // surface by design — that path exists before this panel. The contract
    // here is that PANEL-internal state never touches the parent/player.
  });

  it('hidden mode unmounts nothing and preserves state', async () => {
    mockPanelFetch(PAYLOAD);
    const { rerender } = render(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} hidden />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    const panel = document.querySelector('[data-preview-chat-panel]') as HTMLElement;
    expect(panel.className).toContain('hidden');
    rerender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} hidden={false} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy()); // cached, still there
  });

  it('fetches and renders live subtitles for a URL-only YouTube preview', async () => {
    const fetchMock = mockPanelFetch(EMPTY_PAYLOAD);
    render(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={1.5} />);
    await waitFor(() => expect(screen.getByText('primeira legenda')).toBeTruthy());
    // Subtitles-only: no chat to offer, and the one Transcript tab carries
    // the captions.
    expect(screen.queryByRole('tab', { name: 'Chat' })).toBeNull();
    expect(screen.getByRole('tab', { name: 'Transcript' })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Subtitles' })).toBeNull();
    const subsUrl = String(
      fetchMock.mock.calls.map((c) => String(c[0])).find((u) => u.includes('/api/subtitles')) ?? '',
    );
    expect(subsUrl).toContain(
      '/api/subtitles?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dyt1&langs=en,pt,es',
    );
  });

  it('shows an explicit empty state when a URL-only YouTube video has no captions', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, () => false, {
      ...SUBTITLES_PAYLOAD,
      has_subtitles: false,
      lang: null,
      source: null,
      rows: [],
    });
    render(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={0} />);
    await waitFor(() =>
      expect(screen.getByText('No subtitles available for this video.')).toBeTruthy(),
    );
  });

  it('shows an error state when the live subtitles fetch fails', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, (u) => u.includes('/api/subtitles'));
    render(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText("Couldn't load subtitles.")).toBeTruthy());
  });

  it('keeps the DB-driven subtitles path for archived YouTube videos', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="youtube" videoId="yt1" currentTime={11} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('third line')).toBeTruthy());
    // Archived videos never call the live-subtitles endpoint.
    const calls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(calls.some((u) => u.includes('/api/subtitles'))).toBe(false);
  });

  // ── Twitch/Kick preview captions (local ASR) ────────────────────────────
  // Neither platform publishes a caption track, so the only way such a
  // preview can show words is /api/preview/subtitles/{platform}/{video_id}.
  // The rows come back in the YouTube shape, so the rendering path above is
  // shared — only the producer differs.

  it('fetches ASR preview captions for a Twitch VOD with no archived transcript', async () => {
    const fetchMock = mockPanelFetch(EMPTY_PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="2892722496" currentTime={0} />);
    const urls = () => fetchMock.mock.calls.map((c) => String(c[0]));
    await waitFor(() =>
      expect(urls().some((u) => u.includes('/api/preview/subtitles/twitch/2892722496'))).toBe(true),
    );
    // The YouTube caption endpoint is never touched for a Twitch VOD.
    expect(urls().some((u) => u.includes('/api/subtitles?url='))).toBe(false);

    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('asr fala um')).toBeTruthy());
  });

  it('requests only the current platform’s ASR URL, and caches per platform', async () => {
    const fetchMock = mockPanelFetch(EMPTY_PAYLOAD);
    const asrUrls = () =>
      fetchMock.mock.calls
        .map((c) => String(c[0]))
        .filter((u) => u.includes('/api/preview/subtitles/'));
    const { rerender } = render(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />,
    );
    await waitFor(() =>
      expect(asrUrls().some((u) => u.includes('/api/preview/subtitles/twitch/v1'))).toBe(true),
    );

    // Same id on the other platform: the id alone must not be a cache key, or
    // Kick would be handed Twitch's rows and never ask for its own.
    rerender(<PreviewChatPanel platform="kick" videoId="v1" currentTime={0} />);
    await waitFor(() =>
      expect(asrUrls().some((u) => u.includes('/api/preview/subtitles/kick/v1'))).toBe(true),
    );
    expect(asrUrls()).toContain('/api/preview/subtitles/twitch/v1');
    expect(asrUrls()).toContain('/api/preview/subtitles/kick/v1');
    // No URL ever names a platform the preview is not on.
    expect(asrUrls().filter((u) => u.includes('/api/preview/subtitles/twitch/')).length).toBe(1);
    expect(asrUrls().filter((u) => u.includes('/api/preview/subtitles/kick/')).length).toBe(1);
    expect(asrUrls()).not.toContain('/api/preview/subtitles/twitch/kick-uuid-1');
    expect(asrUrls()).not.toContain('/api/preview/subtitles/kick/kick-uuid-1');
  });

  it('shows a loading state while the first ASR call runs (it pays a model load)', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, () => false, SUBTITLES_PAYLOAD, 250);
    render(<PreviewChatPanel platform="twitch" videoId="2892722496" currentTime={0} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('Loading subtitles…')).toBeTruthy());
    await waitFor(() => expect(screen.getByText('asr fala um')).toBeTruthy());
  });

  it('explains an ASR answer of has_subtitles:false instead of a blank Transcript tab', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, () => false, SUBTITLES_PAYLOAD, 0, {
      ...ASR_SUBTITLES_PAYLOAD,
      has_subtitles: false,
      rows: [],
      covered_sec: 300,
    });
    render(<PreviewChatPanel platform="kick" videoId="kick-uuid-1" currentTime={0} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() =>
      expect(screen.getByText('No subtitles available for this video.')).toBeTruthy(),
    );
    // One verdict, not two: the archived-video line must not stack under the
    // live one.
    expect(screen.queryByText('No transcript for this video.')).toBeNull();
  });

  it('surfaces a retry state when ASR cannot reach the audio (502), without crashing', async () => {
    mockPanelFetch(EMPTY_PAYLOAD, 200, () => false, SUBTITLES_PAYLOAD, 0, null, 502);
    render(<PreviewChatPanel platform="twitch" videoId="2892722496" currentTime={0} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText("Couldn't load subtitles.")).toBeTruthy());
    expect(screen.getByRole('button', { name: /retry/i })).toBeTruthy();
    // The panel is still a working panel — the failure is scoped to captions.
    expect(screen.getByRole('tab', { name: 'Transcript' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Chat' })).toBeTruthy();
  });

  it('never runs ASR when the archive already holds a transcript (either platform)', async () => {
    const fetchMock = mockPanelFetch(PAYLOAD);
    const { rerender } = render(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    rerender(<PreviewChatPanel platform="kick" videoId="kick-uuid-1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    // The Transcript tab already carries these words; a ~7 s ASR pass to
    // reproduce them would be pure cost.
    const urls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(urls.some((u) => u.includes('/api/preview/subtitles/'))).toBe(false);
  });

  it('searches chat inline: filters rows, counts matches, navigates with Enter', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());

    const input = screen.getByRole('textbox', { name: 'Search chat history' });
    // 'g' matches alice 'gg', bob 'LETS GO', dave 'pog' → 3 matches.
    fireEvent.change(input, { target: { value: 'g' } });
    await waitFor(() => {
      expect(screen.getByText('1/3')).toBeTruthy();
    });
    // Unmatched rows are filtered out of the DOM.
    expect(screen.queryByText('hi')).toBeNull();
    expect(screen.getByText('gg')).toBeTruthy();
    expect(screen.getByText('LETS GO')).toBeTruthy();
    expect(screen.getByText('pog')).toBeTruthy();

    // Enter cycles next; Shift+Enter goes back; wraps at the ends.
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(screen.getByText('2/3')).toBeTruthy());
    fireEvent.keyDown(input, { key: 'Enter' });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(screen.getByText('1/3')).toBeTruthy()); // wrapped
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    await waitFor(() => expect(screen.getByText('3/3')).toBeTruthy());

    // Esc clears the query and restores the full list.
    fireEvent.keyDown(input, { key: 'Escape' });
    await waitFor(() => expect(screen.getByText('hi')).toBeTruthy());
    expect(screen.queryByText('1/3')).toBeNull();
  });

  it('shows an empty state when the chat search matches nothing', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.change(screen.getByRole('textbox', { name: 'Search chat history' }), {
      target: { value: 'xyzzy' },
    });
    await waitFor(() =>
      expect(screen.getByText('No chat messages match “xyzzy”.')).toBeTruthy(),
    );
  });

  it('matches usernames too, not just message text', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.change(screen.getByRole('textbox', { name: 'Search chat history' }), {
      target: { value: 'carol' },
    });
    // The filter is debounced (200ms), so wait for the SETTLED match set — the
    // pre-debounce DOM still shows every row, including carol's own message.
    await waitFor(() => expect(screen.getByText('1/1')).toBeTruthy());
    expect(screen.queryByText('LETS GO')).toBeNull();
    expect(screen.getByText('hi')).toBeTruthy();
  });

  it('polls while the Twitch backfill runs and refreshes once after done', async () => {
    vi.useFakeTimers();
    try {
      let call = 0;
      const fn = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/preview/panel/')) {
          call += 1;
          const p: PreviewPanelPayload =
            call === 1
              ? { ...PAYLOAD, chat: [PAYLOAD.chat[0]], backfill: 'running', backfill_progress: 0.25, total_rows: 1 }
              : call === 2
                ? { ...PAYLOAD, chat: PAYLOAD.chat.slice(0, 2), backfill: 'running', backfill_progress: 0.5, total_rows: 2 }
                : { ...PAYLOAD, backfill: 'done', backfill_progress: 1, total_rows: 4 };
          return new Response(JSON.stringify(p), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({}), { status: 404 });
      });
      vi.stubGlobal('fetch', fn);
      render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
      // Initial fetch fires at session-create (no playback gate).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fn.mock.calls.length).toBe(1);
      // Poll 1 (still running): chat grows.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500); // PANEL_POLL_MS
      });
      expect(fn.mock.calls.length).toBe(2);
      expect(screen.getByText('LETS GO')).toBeTruthy();
      // Poll 2 returns done → exactly one transition refresh after it.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(fn.mock.calls.length).toBe(4);
      // Loop stopped: no further requests while the archive is complete.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500 * 3);
      });
      expect(fn.mock.calls.length).toBe(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows a loading indicator + backfill progress while the backfill is running, not a terminal empty state', async () => {
    mockPanelFetch({
      ...EMPTY_PAYLOAD,
      backfill: 'running',
      backfill_progress: 0.05,
      total_rows: 0,
    });
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('Loading chat…')).toBeTruthy());
    expect(screen.queryByText('No archived chat for this video.')).toBeNull();
    // Thin progress bar renders the received backfill_progress (0.05 → 5%).
    const bar = screen.getByRole('progressbar');
    expect(bar.getAttribute('aria-valuenow')).toBe('5');
    expect(bar.getAttribute('aria-label')).toBe('Backfill progress');
    expect(screen.getByText('5%')).toBeTruthy();
  });

  it('seeks the player when a chat row is clicked (onSeek), rows show the pointer affordance', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} onSeek={onSeek} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    expect(document.querySelector('[data-panel-row]')?.className).toContain('cursor-pointer');
    fireEvent.click(screen.getByText('LETS GO'));
    expect(onSeek).toHaveBeenCalledTimes(1);
    expect(onSeek).toHaveBeenCalledWith(3);
  });

  it('seeks the player when a transcript row or acoustic-event row is clicked', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} onSeek={onSeek} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('second line')).toBeTruthy());
    fireEvent.click(screen.getByText('second line'));
    expect(onSeek).toHaveBeenCalledWith(5);
    fireEvent.click(screen.getByText('Laughter'));
    expect(onSeek).toHaveBeenCalledWith(3);
  });

  it('seeks the player when a caption row is clicked (one transcript tab)', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    render(<PreviewChatPanel platform="youtube" videoId="v1" currentTime={6} onSeek={onSeek} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    await waitFor(() => expect(screen.getByText('second line')).toBeTruthy());
    fireEvent.click(screen.getByText('second line'));
    expect(onSeek).toHaveBeenCalledTimes(1);
    expect(onSeek).toHaveBeenCalledWith(5);
  });

  it('keeps rows scroll-only (no pointer affordance, no seek) without onSeek', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    const rows = Array.from(document.querySelectorAll('[data-panel-row]'));
    expect(rows.length).toBeGreaterThan(0);
    expect(rows.every((r) => !r.className.includes('cursor-pointer'))).toBe(true);
    fireEvent.click(screen.getByText('LETS GO'));
    expect(onSeek).not.toHaveBeenCalled();
  });

  it('scrolling moves the render window through the whole list (no blank-spacer regions)', async () => {
    const bigChat = Array.from({ length: 600 }, (_, i) => ({
      offset_sec: i,
      text: `msg ${i}`,
      username: `u${i}`,
      spam_count: 1,
    }));
    mockPanelFetch({ ...PAYLOAD, chat: bigChat });
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('msg 0')).toBeTruthy());
    // Scrolling far past the playhead row (0) must reveal rows far beyond
    // the ±WINDOW render window: the window rides the scroll position once
    // the user stops following (the old code pinned it to the playhead and
    // showed blank spacers out here).
    const listEl = document.querySelector('[data-panel-rows]') as HTMLElement;
    // CHAT_ROW_H = 24 → row 500 sits at scrollTop 12000.
    Object.defineProperty(listEl, 'scrollTop', { value: 12000, configurable: true });
    Object.defineProperty(listEl, 'clientHeight', { value: 300, configurable: true });
    // First event only consumes the stale programmatic-scroll flag (jsdom's
    // scrollIntoView stub fires no scroll event); the second is the user's.
    fireEvent.scroll(listEl);
    fireEvent.scroll(listEl);
    expect(screen.getByText('msg 500')).toBeTruthy();
    // The far head of the list is unmounted — the window truly moved.
    expect(screen.queryByText('msg 0')).toBeNull();
    // 600 rows through jsdom is the slowest test in this file (~4s alone); the
    // 5s default is a load-sensitive deadline, not a claim about the component.
  }, 20_000);

  it('shows a note when the backend returned a bounded chat slice (chat_truncated)', async () => {
    mockPanelFetch({ ...PAYLOAD, chat_truncated: true, total_rows: 1200 });
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    // Retried, not asserted once: the note lands in a render pass behind the
    // chat text, and a single getByText raced it under parallel load.
    await waitFor(() =>
      expect(
        screen.getByText('Chat history is incomplete — 4 of 1200 messages shown.'),
      ).toBeTruthy(),
    );
    expect(document.querySelector('[data-chat-truncated]')).toBeTruthy();
  });

  it('renders no truncated note when the payload is complete', async () => {
    mockPanelFetch(PAYLOAD);
    render(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    expect(document.querySelector('[data-chat-truncated]')).toBeNull();
  });

  it('start/end markers: hover-revealed S/E set the boundary, chips show + clear it, lifted to the host', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    const onMarkersChange = vi.fn();
    render(
      <PreviewChatPanel
        platform="twitch"
        videoId="v1"
        currentTime={0}
        onSeek={onSeek}
        onMarkersChange={onMarkersChange}
      />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());

    // Every rendered chat row carries the hover-revealed green S / red E
    // affordances (pure CSS reveal — present in the DOM regardless).
    expect(document.querySelectorAll('[data-marker-set="start"]').length).toBeGreaterThan(0);
    expect(document.querySelectorAll('[data-marker-set="end"]').length).toBeGreaterThan(0);

    // Click the green START on the row at offset 3 (LETS GO): boundary set,
    // no seek, chip + row badge show the filled state.
    const row3 = screen.getByText('LETS GO').closest('[data-panel-row]') as HTMLElement;
    fireEvent.click(row3.querySelector('[data-marker-set="start"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: 3, end: null });
    });
    expect(onSeek).not.toHaveBeenCalled(); // marker click must not seek
    expect(
      (document.querySelector('[data-marker-chip="start"]') as HTMLElement).textContent,
    ).toContain('0:03');
    // The filled marker carries the semantic start token (--color-mark-start),
    // not a hard-coded brand hex.
    expect((row3.querySelector('[data-marker-set="start"]') as HTMLElement).className).toContain(
      'bg-mark-start',
    );

    // Red END on the row at offset 8 (hi): range is now [3, 8].
    const row8 = screen.getByText('hi').closest('[data-panel-row]') as HTMLElement;
    fireEvent.click(row8.querySelector('[data-marker-set="end"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: 3, end: 8 });
    });
    expect(
      (document.querySelector('[data-marker-chip="end"]') as HTMLElement).textContent,
    ).toContain('0:08');

    // Clamp: setting END before the START pulls START down (never inverted).
    const row1 = screen.getByText('gg').closest('[data-panel-row]') as HTMLElement;
    fireEvent.click(row1.querySelector('[data-marker-set="end"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: 1, end: 1 });
    });

    // Chips clear each boundary.
    fireEvent.click(document.querySelector('[data-marker-chip="end"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: 1, end: null });
    });
    fireEvent.click(document.querySelector('[data-marker-chip="start"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: null, end: null });
    });
  });

  it('clears markers when the panel switches to another video', async () => {
    mockPanelFetch(PAYLOAD);
    const onMarkersChange = vi.fn();
    const { rerender } = render(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} onMarkersChange={onMarkersChange} />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    const row3 = screen.getByText('LETS GO').closest('[data-panel-row]') as HTMLElement;
    fireEvent.click(row3.querySelector('[data-marker-set="start"]') as HTMLElement);
    await waitFor(() => {
      expect(onMarkersChange).toHaveBeenLastCalledWith({ start: 3, end: null });
    });

    // Same panel instance, new video: the pair resets and the host learns
    // about the clear (a stale range must not ride onto the next download).
    rerender(
      <PreviewChatPanel platform="twitch" videoId="v2" currentTime={0} onMarkersChange={onMarkersChange} />,
    );
    await waitFor(() => expect(screen.getByText('LETS GO')).toBeTruthy());
    expect(onMarkersChange).toHaveBeenLastCalledWith({ start: null, end: null });
    expect(
      (document.querySelector('[data-marker-chip="start"]') as HTMLElement).textContent,
    ).not.toContain('0:03');
  });

  // ── Transcript UX (the panel's DEFAULT view) ───────────────────────────────
  it('renders cue text at full size, wrapped, with no ellipsis-clipped fragment', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());

    const cue = document.querySelector('[data-panel-cue-row="0"]') as HTMLElement;
    expect(cue).toBeTruthy();
    const text = cue.querySelector('span + span') as HTMLElement;
    // 13px body step (--text-ui-sm), never the 10px + truncate one-liner.
    expect(text.className).toContain('text-ui-sm');
    expect(cue.className).toContain('overflow-hidden');
    // Wrapping, not truncation: a short cue fits one line, and the clamp is a
    // LINE clamp driven by the measured height (the "truncate" one-liner that
    // cut every ASR fragment to an ellipsis is gone).
    expect(text.className).not.toContain('truncate');
    expect(Number(text.style.webkitLineClamp)).toBeGreaterThanOrEqual(1);
    // The full text is in the DOM verbatim.
    expect(text.textContent).toBe('hello world');
  });

  it('grows a long cue instead of clipping it, and collapses it again', async () => {
    // ~230 chars → ~7 lines at 13px in a 320px panel, well past the 4-line
    // collapsed clamp.
    const long = `${'this is a very long transcript cue that will certainly need more than a couple of lines to render properly in the panel '.repeat(2)}end`;
    mockPanelFetch({
      ...PAYLOAD,
      transcript: [{ offset_sec: 0, text: long }],
      events: [],
    });
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText(long)).toBeTruthy());

    const row = () => document.querySelector('[data-panel-cue-row="0"]') as HTMLElement;
    const rowH = () => parseFloat(row().style.height);
    const collapsedH = rowH();
    // The old fixed 22px row cut this to an ellipsis; the clamp is 4 lines.
    expect(collapsedH).toBe(4 * 19 + 12);
    const clamped = Number(
      (row().querySelector('span + span') as HTMLElement).style.webkitLineClamp,
    );
    expect(clamped).toBe(4);

    const toggle = document.querySelector('[data-panel-cue-expand="0"]') as HTMLElement;
    expect(toggle).toBeTruthy();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    await waitFor(() => expect(rowH()).toBeGreaterThan(collapsedH));
    expect(
      (document.querySelector('[data-panel-cue-expand="0"]') as HTMLElement).getAttribute(
        'aria-expanded',
      ),
    ).toBe('true');

    // Collapsing returns the row to its modelled height.
    fireEvent.click(document.querySelector('[data-panel-cue-expand="0"]') as HTMLElement);
    await waitFor(() => expect(rowH()).toBe(collapsedH));
  });

  it('gives a short cue no expand toggle (nothing to reveal)', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    expect(document.querySelector('[data-panel-cue-expand="0"]')).toBeNull();
  });

  it('cue rows are real buttons: Enter seeks, and the seek is the row action', async () => {
    mockPanelFetch(PAYLOAD);
    const onSeek = vi.fn();
    rtlRender(
      <PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} onSeek={onSeek} />,
    );
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    const cue = screen.getByRole('button', { name: /hello world/ });
    fireEvent.keyDown(cue, { key: 'Enter' });
    // jsdom does not translate keydown into a click on a button; the contract
    // under test is that the cue IS a button (role + native activation), not a
    // mouse-only div.
    expect(cue.tagName).toBe('BUTTON');
    expect(cue.getAttribute('type')).toBe('button');
    fireEvent.click(cue);
    expect(onSeek).toHaveBeenCalledWith(0);
  });

  it('keeps the transcript virtualised: a long transcript mounts a bounded window', async () => {
    const big = Array.from({ length: 4000 }, (_, i) => ({
      offset_sec: i,
      text: `cue number ${i}`,
    }));
    mockPanelFetch({ ...PAYLOAD, transcript: big, events: [] });
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('cue number 0')).toBeTruthy());
    const mounted = document.querySelectorAll('[data-panel-row]').length;
    expect(mounted).toBeGreaterThan(0);
    expect(mounted).toBeLessThanOrEqual(2 * 20 + 1 + 4); // TIMELINE_WINDOW
  });

  it('searches the TRANSCRIPT tab: filters cues, counts matches, steps with Enter', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());

    // The search box exists on the transcript tab — it used to render only
    // under `tab === 'chat'`, i.e. never on the panel's default view.
    const input = screen.getByRole('textbox', { name: 'Search transcript' });
    expect((document.querySelector('[data-chat-search]') as HTMLElement).getAttribute('data-search-tab')).toBe(
      'transcript',
    );
    fireEvent.change(input, { target: { value: 'line' } });
    // 'second line', 'third line', 'fourth line' → 3 matches.
    await waitFor(() => expect(screen.getByText('1/3')).toBeTruthy());
    expect(screen.queryByText('hello world')).toBeNull();

    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(screen.getByText('2/3')).toBeTruthy());
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    await waitFor(() => expect(screen.getByText('1/3')).toBeTruthy());

    fireEvent.keyDown(input, { key: 'Escape' });
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
  });

  it('searches the transcript tab against ASR caption rows too', async () => {
    // A video with no archived transcript: the same tab's rows are ASR
    // captions, and the search must see them (there is no second tab to
    // search any more).
    mockPanelFetch(EMPTY_PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="2892722496" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('asr fala um')).toBeTruthy());
    const input = await screen.findByRole('textbox', { name: 'Search transcript' });
    fireEvent.change(input, { target: { value: 'asr' } });
    await waitFor(() => expect(screen.getByText('1/2')).toBeTruthy());
    expect(document.querySelector('[data-panel-row]')?.textContent).toContain('asr fala um');
  });

  it('tells the user the transcript filter only covers the loaded slice', async () => {
    const big = Array.from({ length: 20_000 }, (_, i) => ({
      offset_sec: i,
      text: `cue ${i}`,
    }));
    mockPanelFetch({ ...PAYLOAD, transcript: big, events: [] });
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('cue 0')).toBeTruthy());
    fireEvent.change(screen.getByRole('textbox', { name: 'Search transcript' }), {
      target: { value: 'zzz' },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-chat-search-partial]')).toBeTruthy(),
    );
    // And the empty state says WHY it is empty instead of implying the word
    // was never said.
    await waitFor(() =>
      expect(screen.getByText(/No match in the 20000 loaded segments/)).toBeTruthy(),
    );
  });

  it('tabs are a real tablist: roving tabindex + arrow-key navigation', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="youtube" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    const list = screen.getByRole('tablist', { name: 'Preview panel sources' });
    expect(list).toBeTruthy();
    const transcript = screen.getByRole('tab', { name: 'Transcript' });
    expect(transcript.getAttribute('aria-selected')).toBe('true');
    expect(transcript.getAttribute('tabindex')).toBe('0');
    expect(screen.getByRole('tab', { name: 'Chat' }).getAttribute('tabindex')).toBe('-1');

    // Two tabs now: Transcript is selected, so ArrowRight WRAPS to Chat.
    fireEvent.keyDown(list, { key: 'ArrowRight' });
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: 'Chat' }).getAttribute('aria-selected')).toBe('true'),
    );
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: 'Chat' }));
    fireEvent.keyDown(list, { key: 'End' });
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: 'Transcript' }).getAttribute('aria-selected')).toBe(
        'true',
      ),
    );
  });

  it('debounces the filter: typing does not filter per keystroke', async () => {
    mockPanelFetch(PAYLOAD);
    rtlRender(<PreviewChatPanel platform="twitch" videoId="v1" currentTime={0} />);
    await waitFor(() => expect(screen.getByText('hello world')).toBeTruthy());
    const input = screen.getByRole('textbox', { name: 'Search transcript' });
    // Driven off a fake clock on purpose: this asserts the DEBOUNCE BOUNDARY,
    // so a wall-clock 200ms wait against waitFor's 1s budget is a flake
    // waiting for a busy machine (it failed once at ~5x headroom).
    vi.useFakeTimers();
    try {
      fireEvent.change(input, { target: { value: 'second' } });
      // The input echoes immediately, the list does not: nothing is filtered
      // until the debounce elapses.
      expect((input as HTMLInputElement).value).toBe('second');
      expect(screen.queryByText('1/1')).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(250); // > SEARCH_DEBOUNCE_MS
      });
      expect(screen.getByText('1/1')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});
