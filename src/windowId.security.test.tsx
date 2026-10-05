/**
 * The randomUUID hypothesis, tested rather than asserted.
 *
 * THE CLAIM under test: `crypto.randomUUID()` is exposed only in a secure
 * context, so on plain http over a LAN address it is undefined; the call in
 * App's openExplorePlayer sits inside a `setState` UPDATER, so a TypeError there
 * is raised during React's render phase and, with no boundary above it, unmounts
 * the tree - which is the owner's blank screen.
 *
 * What this file can and cannot establish:
 *   - it CAN establish the mechanism: that an insecure context really does lack
 *     randomUUID, that the old call site threw, that a throw inside a setState
 *     updater is not caught by an event handler and does reach an error
 *     boundary, and that the boundary shows the error instead of a blank node.
 *   - it CANNOT establish that this is the owner's crash. It needs the app served
 *     from a non-secure origin to fire in production, and both entry points bind
 *     loopback by default (backend/run.py: VODRIP_BIND defaults to 127.0.0.1;
 *     vite.config.ts binds "localhost"), so it CANNOT fire on the default path.
 *     That is a security decision to expose the API to a LAN, not a test to run.
 *
 * So this converts the hypothesis into a demonstrated mechanism and leaves the
 * attribution to the owner, which is the honest limit of it.
 */
import { describe, it, expect, afterEach, vi, beforeEach } from 'vitest';
import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { render, screen, cleanup, act } from '@testing-library/react';
import ErrorBoundary from './components/ErrorBoundary';
import { readFrontendCrashLog } from './crashLog';
import { newWindowId } from './windowId';

const realCrypto = globalThis.crypto;

function setCrypto(value: unknown): void {
  Object.defineProperty(globalThis, 'crypto', { value, configurable: true, writable: true });
}

/** What a non-secure context actually looks like: getRandomValues, no randomUUID. */
function insecureContext(): { getRandomValues: (a: Uint8Array) => Uint8Array } {
  let seed = 0;
  return {
    getRandomValues: (a: Uint8Array) => {
      for (let i = 0; i < a.length; i += 1) a[i] = (seed + i) & 0xff;
      seed += 13;
      return a;
    },
  };
}

afterEach(() => {
  setCrypto(realCrypto);
  cleanup();
  vi.restoreAllMocks();
});

describe('the insecure-context premise', () => {
  it('crypto.randomUUID is genuinely absent when only getRandomValues exists', () => {
    // Not a mock of the API's behaviour - a stand-in for the real property
    // surface, which is the thing the old call site depended on.
    setCrypto(insecureContext());
    expect(typeof globalThis.crypto.randomUUID).toBe('undefined');
    expect(typeof globalThis.crypto.getRandomValues).toBe('function');
  });

  it('the old call site threw exactly the TypeError the hypothesis names', () => {
    setCrypto(insecureContext());
    // The pre-fix expression, verbatim from the salvage. If this stops throwing,
    // the premise of the whole change is wrong and the "fix" is cargo cult.
    expect(() => crypto.randomUUID()).toThrow(TypeError);
  });

  it('newWindowId does not throw on the same context, and yields a real UUID shape', () => {
    setCrypto(insecureContext());
    expect(() => newWindowId()).not.toThrow();
    expect(newWindowId()).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-a[0-9a-f]{3}-[0-9a-f]{12}$/,
    );
  });
});

describe('a throw inside a setState updater reaches the boundary, not an event handler', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  /** The shape of App's openExplorePlayer: the id is minted inside the updater. */
  function PlayerList() {
    const [items, setItems] = useState<string[]>([]);
    return (
      <button
        type="button"
        data-testid="open"
        onClick={() => setItems((prev) => [...prev, crypto.randomUUID()])}
      >
        {items.length}
      </button>
    );
  }

  it('WITHOUT a boundary, React tears the root down - the owner\'s blank screen', async () => {
    setCrypto(insecureContext());
    // jsdom reports the unhandled render error; the point of the test is what
    // happens to the TREE, not whether the environment complains.
    const onError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<PlayerList />);
    });

    const btn = container.querySelector('[data-testid="open"]') as HTMLButtonElement;
    expect(btn).not.toBeNull();

    // The CLICK does not throw: the id is minted inside the updater, which
    // React runs during the RENDER phase, so the TypeError escapes the event
    // handler. That is why a try/catch around the click never caught it.
    expect(() => btn.click()).not.toThrow();
    try {
      await act(async () => { btn.click(); });
    } catch {
      // React re-throws an uncaught render error out of act in some paths.
    }

    // With no boundary above it the root is unmounted and its container left
    // EMPTY - no button, no text. That is the blank screen, reproduced.
    expect(container.innerHTML).toBe('');
    expect(container.querySelector('[data-testid="open"]')).toBeNull();
    expect(onError).toHaveBeenCalled();
  });

  it('WITH the boundary, the same gesture shows the error and persists it', async () => {
    setCrypto(insecureContext());
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(
        <ErrorBoundary>
          <PlayerList />
        </ErrorBoundary>,
      );
    });
    // Without silencing console.error, React's own report of the caught error
    // floods the suite output. Nothing is hidden: the assertions below read the
    // rendered panel, and a separate assertion proves the error is still
    // reported rather than swallowed.
    const onError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const container = host;
    const btn = container.querySelector('[data-testid="open"]') as HTMLButtonElement;
    expect(btn).not.toBeNull();
    try {
      await act(async () => { btn.click(); });
    } catch {
      // Some React paths re-throw out of act even with a boundary present; the
      // assertions below read the rendered fallback either way.
    }

    // Same TypeError from the render phase - but the boundary is now above it,
    // so the tree is replaced by a readable report instead of nothing.
    const panel = container.querySelector('[data-crash-message]');
    expect(panel).not.toBeNull();
    expect(panel!.textContent).toContain('randomUUID');
    // A persisted report the owner can read after the reload the panel offers.
    const log = readFrontendCrashLog();
    expect(log).toHaveLength(1);
    expect(log[0].name).toBe('TypeError');
    // Not an invisible failure: the component stack is on screen too.
    const stack = container.querySelector('[data-crash-component-stack]')!;
    expect(stack.textContent!.trim().length).toBeGreaterThan(0);
    // The boundary reports rather than swallows: React still logs the error.
    expect(onError).toHaveBeenCalled();
  });
});