import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import CookieBridgeSection from './CookieBridgeSection';
import { detectCookieExtensionInstallState } from '../lib/cookieAutoInstall';

// Not-yet-paired state: the install-flow tests exercise the waiting overlay,
// so the fixture must never satisfy the success condition (paired + count>0).
const STATUS = {
  paired: false,
  enabled: true,
  platforms: {
    youtube: { count: 0, lastGrabAt: null, expiredCount: 0 },
    kick: { count: 0, lastGrabAt: null, expiredCount: 0 },
  },
};

const SOURCE = {
  extension_dir: 'C:/AppData/VOD.RIP/cookie-extension/VOD.RIP-cookies',
  ready: true,
  version: '0.7.2',
};

function mockFetch(overrides: Record<string, unknown> = {}) {
  const calls: string[] = [];
  let installStarted = false;
  const fn = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    if (url.includes('/api/session/cookies/auto-install')) {
      const body = overrides.autoInstall ?? { ok: true, started: true };
      if ((body as { ok?: boolean }).ok) installStarted = true;
      return new Response(JSON.stringify(body), { status: 200 });
    }
    if (url.includes('/api/session/cookies/status')) {
      const auto = overrides.autoInstallStatus as Record<string, unknown> | undefined;
      const auto_install = auto ?? (installStarted
        ? { state: 'done', installed: true, error: null }
        : undefined);
      return new Response(JSON.stringify({ ...STATUS, auto_install }), { status: 200 });
    }
    if (url.includes('/api/session/cookies/token')) {
      // /token is extension-origin only: this panel is a web page, so it gets 403.
      return new Response(JSON.stringify({ detail: 'extension origin required' }), { status: 403 });
    }
    if (url.includes('/api/session/cookies/extension/source')) {
      return new Response(JSON.stringify(SOURCE), { status: 200 });
    }
    if (url.includes('/api/session/cookies/extension/open')) {
      return new Response(
        JSON.stringify(overrides.open ?? { launched: true, browser: 'chrome', url: 'chrome://extensions/' }),
        { status: 200 },
      );
    }
    if (url.includes('/api/session/cookies/extension/reveal')) {
      return new Response(JSON.stringify({ ok: true }), { status: (overrides.revealStatus as number | undefined) ?? 200 });
    }
    if (url.includes('/api/session/cookies/clear')) {
      return new Response(JSON.stringify({ cleared: 2 }), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });
  vi.stubGlobal('fetch', fn);
  return { fn, calls };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('cookie extension install-state detector', () => {
  it('reads a real signal and says unknown when there is none', () => {
    // The extension's own token push is the handshake — no timer involved.
    expect(detectCookieExtensionInstallState({ paired: true })).toBe('installed');
    expect(
      detectCookieExtensionInstallState({
        paired: false,
        auto_install: { state: 'done', installed: false, error: null },
      }),
    ).toBe('not_installed');
    expect(detectCookieExtensionInstallState({ paired: false })).toBe('unknown');
  });
});

describe('CookieBridgeSection age gate copy', () => {
  it('drops the alarmist age-restriction procedure', async () => {
    mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText(/A signed-in session is for private or members-only videos/);
    for (const panic of [
      /throwaway account/i,
      /risks a YouTube ban/i,
      /age-restricted videos will work/i,
      /Capture the YouTube session/i,
    ]) {
      expect(screen.queryByText(panic)).toBeNull();
    }
  });

  it('shows the install state from the backend handshake', async () => {
    mockFetch();
    render(<CookieBridgeSection />);
    const state = await screen.findByText(/unknown \(no signal from the extension\)/);
    expect(state).toBeTruthy();
    expect(screen.getByText('Install now')).toBeTruthy();
  });

  it('reports installed from a verified install fact', async () => {
    mockFetch({
      autoInstallStatus: { state: 'done', installed: true, error: null },
    });
    render(<CookieBridgeSection />);
    expect(await screen.findByText(/Extension: installed/)).toBeTruthy();
  });
});

describe('CookieBridgeSection extension install flow', () => {
  it('renders silent + manual install buttons once the source is ready', async () => {
    mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Install now');
    await screen.findByText('Manual install (open extensions)');
    expect(screen.getByText(SOURCE.extension_dir)).toBeTruthy();
    expect(screen.getByText('Show folder')).toBeTruthy();
    expect(screen.getByText('v0.7.2')).toBeTruthy();
  });

  it('opening the manager shows the dev-mode drag-drop checklist', async () => {
    const { calls } = mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await waitFor(() => expect(calls.some((c) => c.includes('/extension/open'))).toBe(true));
    await screen.findByText(/Drop the VOD.RIP-cookies folder onto the page/);
    // "Developer mode" renders inside a styled span within the list item
    expect(screen.getByText('Developer mode')).toBeTruthy();
    expect(screen.getByText(/Open the extension popup on Kick or YouTube once/)).toBeTruthy();
    // fresh-tab launch: no "reused" hint
    expect(screen.queryByText(/no new tab opened/)).not.toBeInTheDocument();
  });

  it('ignores a stale reused hint from an old backend response', async () => {
    // Backend now ALWAYS opens a new tab — this test guards that the hint
    // never appears even if a stale response carries `reused: true`.
    mockFetch({ open: { launched: true, browser: null, url: null, reused: true } });
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await screen.findByText(/Drop the VOD.RIP-cookies folder onto the page/);
    expect(screen.queryByText(/no new tab opened/)).not.toBeInTheDocument();
  });

  it('blocked drive surfaces the could-not-focus manual hint', async () => {
    const { calls } = mockFetch({ open: { launched: false, browser: null, url: null, blocked: true } });
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await waitFor(() => expect(calls.some((c) => c.includes('/extension/open'))).toBe(true));
    await screen.findByText(/Browser window could not be focused/);
    expect(screen.queryByText(/No Chromium browser found/)).not.toBeInTheDocument();
  });

  it('one click opens extensions AND reveals the folder', async () => {
    const { calls } = mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await waitFor(() => {
      expect(calls.some((c) => c.includes('/extension/open'))).toBe(true);
      expect(calls.some((c) => c.includes('/extension/reveal'))).toBe(true);
    });
    await screen.findByText(/Drop the VOD.RIP-cookies folder onto the page/);
  });

  it('reveal failure still shows the checklist', async () => {
    const { calls } = mockFetch({ revealStatus: 500 });
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await waitFor(() => expect(calls.some((c) => c.includes('/extension/reveal'))).toBe(true));
    await screen.findByText(/Drop the VOD.RIP-cookies folder onto the page/);
    expect(screen.queryByText(/No Chromium browser found/)).not.toBeInTheDocument();
  });

  it('open failure surfaces a manual-install hint', async () => {
    const { calls } = mockFetch({ open: { launched: false, browser: null, url: null } });
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await waitFor(() => expect(calls.some((c) => c.includes('/extension/open'))).toBe(true));
    await screen.findByText(/No Chromium browser found/);
  });

  it('Show folder posts the reveal request', async () => {
    const { calls } = mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Show folder');
    fireEvent.click(screen.getByText('Show folder'));
    await waitFor(() => expect(calls.some((c) => c.includes('/extension/reveal'))).toBe(true));
  });


  it('clear stored cookies confirms then posts clear route', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const { calls } = mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Apagar cookies armazenados');
    fireEvent.click(screen.getByText('Apagar cookies armazenados'));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    await waitFor(() => expect(calls.some((c) => c.includes('/api/session/cookies/clear'))).toBe(true));
    confirm.mockRestore();
  });

  it('open click shows the waiting overlay and Close dismisses it', async () => {
    mockFetch();
    render(<CookieBridgeSection />);
    await screen.findByText('Manual install (open extensions)');
    fireEvent.click(screen.getByText('Manual install (open extensions)'));
    await screen.findByText('Waiting for cookies');
    expect(screen.getByText(/Drop the VOD.RIP-cookies folder onto the page/)).toBeTruthy();
    fireEvent.click(screen.getByText('Close'));
    await waitFor(() => expect(screen.queryByText('Waiting for cookies')).not.toBeInTheDocument());
  });
});
