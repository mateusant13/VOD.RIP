/**
 * The page's single live stream (src/lib/liveEvents.ts).
 *
 * The regression this guards is socket count, not frames: measured
 * 2026-11-19, per-popup EventSources (chat per platform + captions) filled
 * Chrome's six HTTP/1.1 sockets for localhost:7897, so a 70 ms preview POST
 * took 12.7 s client-side, /api/health hung 120 s and the new popup's <video>
 * never left readyState=0. These tests assert the arithmetic directly:
 * N subscribers → ONE EventSource; zero subscribers → no socket at all.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  liveSubsLog,
  liveSubsNow,
  resetLiveEventsForTests,
  subscribeLive,
  subscribeLiveStatus,
} from './liveEvents';

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  onopen: (() => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 0;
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
  fire(type: string, payload: unknown) {
    this.fireRaw(type, JSON.stringify(payload));
  }
  /** Deliver an arbitrary raw data string (malformed-frame arm). */
  fireRaw(type: string, data: string) {
    const ev = { data } as MessageEvent; // DOM event stub: jsdom has no constructor for this
    for (const cb of [...(this.listeners.get(type) ?? [])]) cb(ev);
  }
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.();
  }
  fail() {
    this.readyState = FakeEventSource.CLOSED;
    this.onerror?.();
  }
  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }
}

/** Let the mux's coalesced microtask and its POSTs settle. */
const settle = async () => {
  for (let i = 0; i < 5; i++) await Promise.resolve();
};

let posts: string[] = [];

beforeEach(() => {
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      posts.push(`${String(input)} ${String(init?.body ?? '')}`);
      return new Response(JSON.stringify({ ok: true, active: 1 }), { status: 200 });
    }),
  );
  FakeEventSource.instances = [];
  posts = [];
  resetLiveEventsForTests();
});

afterEach(() => {
  resetLiveEventsForTests();
  vi.unstubAllGlobals();
});

describe('subscribeLive', () => {
  it('holds ONE socket for many chat + caption subscriptions', async () => {
    const offs = [
      subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, () => {}),
      subscribeLive({ kind: 'chat', platform: 'kick', channel: 'a' }, () => {}),
      subscribeLive({ kind: 'chat', platform: 'youtube', channel: 'a' }, () => {}),
      subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'a' }, () => {}),
      subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'b' }, () => {}),
    ];
    await settle();
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(FakeEventSource.instances[0].url).toContain('/api/live/stream');
    expect(liveSubsNow()).toHaveLength(5);

    FakeEventSource.instances[0].open();
    await settle();
    // The declared set is what the server adds/removes; one POST per change.
    expect(posts.filter((p) => p.includes('/api/live/subs'))).toHaveLength(1);
    expect(posts[0]).toContain('"channel":"b"');
    offs.forEach((off) => off());
  });

  it('closes the socket when the last subscription goes, and reopens on demand', async () => {
    const offA = subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, () => {});
    const offB = subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    const es = FakeEventSource.instances[0];
    expect(es).toBeTruthy();

    offA();
    await settle();
    // One subscriber left — the socket stays (no reconnect churn).
    expect(es.closed).toBe(false);
    expect(liveSubsNow()).toHaveLength(1);

    offB();
    await settle();
    expect(es.closed).toBe(true);

    subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    expect(FakeEventSource.instances).toHaveLength(2);
  });

  it('coalesces a burst of subscribe/unsubscribe into one socket', async () => {
    const offs = ['a', 'b', 'c', 'd'].map((c) =>
      subscribeLive({ kind: 'chat', platform: 'twitch', channel: c }, () => {}),
    );
    offs.forEach((off) => off());
    await settle();
    // Everything cancelled before the microtask ran: never opened a socket.
    expect(FakeEventSource.instances).toHaveLength(0);
  });

  it('keeps the same topic when a listener is replaced (no captioner restart)', async () => {
    const off1 = subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    const off2 = subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    expect(liveSubsNow()).toHaveLength(1);
    off1();
    off2();
  });
});

describe('frames', () => {
  it('routes chat rows and caption blocks to the matching topic listener', async () => {
    const chat: unknown[] = [];
    const caption: unknown[] = [];
    const offs = [
      subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, (_e, f) => chat.push(f)),
      subscribeLive({ kind: 'caption', platform: 'twitch', channel: 'a' }, (_e, f) => caption.push(f)),
    ];
    await settle();
    const es = FakeEventSource.instances[0];
    es.open();
    await settle();

    es.fire('chat', { platform: 'twitch', channel: 'a', rows: [{ username: 'u', text: 'hi' }] });
    es.fire('chat', { platform: 'kick', channel: 'a', rows: [{ username: 'x', text: 'other' }] });
    es.fire('caption', { platform: 'twitch', channel: 'a', block: { text: 'olá', start: 1, end: 2 } });

    expect(chat).toHaveLength(1); // the kick frame belongs to no subscription here
    expect(caption).toHaveLength(1);
    expect((caption[0] as { block: { text: string } }).block.text).toBe('olá');
    offs.forEach((off) => off());
  });

  it('survives a malformed frame without dropping the stream', async () => {
    const got: unknown[] = [];
    const off = subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, (_e, f) => got.push(f));
    await settle();
    const es = FakeEventSource.instances[0];
    es.open();
    await settle();

    // A frame that is not JSON at all — the client must swallow it.
    es.fireRaw('chat', 'not json');
    es.fire('chat', { platform: 'twitch', channel: 'a', rows: [{ username: 'u', text: 'ok' }] });
    expect(got).toHaveLength(1);
    off();
  });
});

describe('status', () => {
  it('reports open/error/closed so a panel can label the connection', async () => {
    const states: string[] = [];
    const offStatus = subscribeLiveStatus((s) => states.push(s));
    const off = subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    const es = FakeEventSource.instances[0];
    es.open();
    es.fail();
    off();
    await settle();
    expect(states).toEqual(['open', 'error', 'closed']);
    offStatus();
  });

  it('rebuilds a closed socket and re-declares the set on the new one', async () => {
    const off = subscribeLive({ kind: 'chat', platform: 'twitch', channel: 'a' }, () => {});
    await settle();
    FakeEventSource.instances[0].open();
    await settle();
    expect(posts.filter((p) => p.includes('/api/live/subs'))).toHaveLength(1);

    // The server dropped the connection (restart / 4xx): native retry cannot
    // recover a CLOSED socket, so the client rebuilds it.
    FakeEventSource.instances[0].fail();
    await settle();
    expect(FakeEventSource.instances).toHaveLength(2);

    FakeEventSource.instances[1].open();
    await settle();
    // The new socket gets the same set — its server session is brand new, so
    // a re-declare is required, not a resend of stale state.
    const subPosts = posts.filter((p) => p.includes('/api/live/subs'));
    expect(subPosts).toHaveLength(2);
    expect(liveSubsLog[0]).toEqual(liveSubsLog[1]);
    off();
  });
});
