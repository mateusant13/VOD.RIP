/**
 * Preview-window ids on an insecure context.
 *
 * `crypto.randomUUID` is only exposed in a secure context. This test pins the
 * failure it replaces: the bare call THREW, at a call site that sits inside a
 * `setState` updater, so React surfaced it as a render-phase error - which with
 * no boundary above it unmounted the whole app (blank screen). The gesture that
 * reaches it is dragging a preview into a frame cell.
 */
import { describe, it, expect, afterEach } from 'vitest';
import { newWindowId } from './windowId';

const realCrypto = globalThis.crypto;

function setCrypto(value: unknown): void {
  Object.defineProperty(globalThis, 'crypto', { value, configurable: true, writable: true });
}

/**
 * A stand-in for an insecure context: `getRandomValues` exists, `randomUUID`
 * does not. It FILLS the buffer the way the real one does, and it differs from
 * call to call — a mock that returned the array untouched made every call
 * produce the same all-zero id, so the uniqueness assertion below could not
 * test uniqueness at all.
 */
function insecureCrypto(): { getRandomValues: (a: Uint8Array) => Uint8Array } {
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
});

describe('newWindowId', () => {
  it('uses crypto.randomUUID when the context is secure', () => {
    setCrypto({ randomUUID: () => 'from-random-uuid', getRandomValues: undefined });
    expect(newWindowId()).toBe('from-random-uuid');
  });

  it('does not throw when randomUUID is missing (insecure context)', () => {
    // The regression itself: this is what the app used to do.
    setCrypto(insecureCrypto());
    expect(() => newWindowId()).not.toThrow();
  });

  it('still produces a distinct id per call without randomUUID', () => {
    // The stub VARIES per call. The salvage's mock was `(a) => a`, which never
    // wrote to the buffer, so all 50 ids were the same zero string and this
    // assertion was unsatisfiable rather than informative. The assertion below
    // is unchanged; it now actually exercises the getRandomValues path it
    // claims to cover.
    setCrypto(insecureCrypto());
    const ids = new Set(Array.from({ length: 50 }, () => newWindowId()));
    expect(ids.size).toBe(50);
  });

  it('the fallback is UUID-shaped so logs are not ambiguous', () => {
    setCrypto(insecureCrypto());
    expect(newWindowId()).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-a[0-9a-f]{3}-[0-9a-f]{12}$/,
    );
  });

  it('falls back to a unique id when crypto is absent entirely', () => {
    setCrypto(undefined);
    expect(() => newWindowId()).not.toThrow();
    expect(newWindowId()).not.toBe(newWindowId());
  });

  it('is unique in a secure context too', () => {
    expect(new Set(Array.from({ length: 50 }, () => newWindowId())).size).toBe(50);
  });
});
