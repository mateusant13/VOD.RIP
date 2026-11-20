/**
 * ONE EventSource for every live chat + caption subscription of the page.
 *
 * WHY (measured 2026-11-19, owner: "cliquei em livestreams e ta carregando
 * pra sempre"): Chrome allows SIX HTTP/1.1 sockets per origin, and the app,
 * the API and all media share one. Each popup used to hold one permanent
 * EventSource per live-chat platform plus one for captions, so three popups
 * starved the origin: probes arrived 2 minutes late at a server that answered
 * in <1 ms, `/api/health` (0.004 s idle) hung for 120 s in the page, and
 * `POST /api/preview/live` took 12.7 s client-side for a session the server
 * built in 70 ms — the popup's <video> never got a byte (`readyState=0`).
 *
 * Contract (backend: `services/live_events.py`):
 *   POST /api/live/subs?mux=<id>   {subs:[{kind,platform,channel,lang?}]}
 *   GET  /api/live/stream?mux=<id> SSE
 *     event: chat      {platform, channel, rows: [{username, text, ...}]}
 *     event: caption   {platform, channel, block: {text, start, end, ...}}
 *     event: offline   {platform, channel}   -- caption worker ended
 *     event: sub-error {platform, channel, detail}  -- caption refused
 *
 * The set is sent whole and the server applies only the difference, so a
 * re-render costs nothing and an EventSource reconnect never restarts a chat
 * sink or the ASR pipeline. With no live subscriber the socket is closed —
 * unlike before, an idle page holds ZERO permanent streams.
 */

export type LiveSubKind = 'chat' | 'caption';

export interface LiveSub {
  kind: LiveSubKind;
  platform: string;
  channel: string;
  /** Caption translate target (pt | en | es). Ignored for chat. */
  lang?: string | null;
}

export interface LiveFrame {
  platform: string;
  channel: string;
  rows?: Record<string, unknown>[];
  block?: Record<string, unknown>;
  detail?: string;
}

export type LiveHandler = (event: 'chat' | 'caption' | 'offline' | 'sub-error', frame: LiveFrame) => void;

/** 'open' = streaming, 'error' = the socket failed (auto-retrying),
 *  'closed' = no subscribers, so no socket is held. */
export type LiveStreamState = 'open' | 'error' | 'closed';
type StatusHandler = (state: LiveStreamState) => void;

const keyOf = (t: LiveSub) => `${t.kind}\u0000${t.platform}\u0000${t.channel}`;

const handlers = new Map<string, { sub: LiveSub; listeners: Set<LiveHandler> }>();
const statusListeners = new Set<StatusHandler>();

let muxId: string = makeId();
let es: EventSource | null = null;
let streamState: LiveStreamState = 'closed';
let syncScheduled = false;

function makeId(): string {
  const c = globalThis.crypto as Crypto | undefined;
  if (c && typeof c.randomUUID === 'function') return c.randomUUID().replace(/-/g, '');
  return Math.random().toString(36).slice(2) + Date.now().toString(36);
}

function notifyStatus(next: LiveStreamState) {
  if (streamState === next) return;
  streamState = next;
  for (const fn of statusListeners) {
    try {
      fn(next);
    } catch {
      /* a status listener must never break the stream */
    }
  }
}

/** Post the current subscription set. Phrased as a promise so a caller can
 *  await the round-trip; failures are silent by design (the stream's own
 *  auto-reconnect re-sends, and a caption probe reports availability). */
async function pushSubs(): Promise<void> {
  if (typeof fetch === 'undefined') return;
  const subs = [...handlers.values()].map(({ sub }) => ({
    kind: sub.kind,
    platform: sub.platform,
    channel: sub.channel,
    ...(sub.kind === 'caption' ? { lang: sub.lang ?? null } : {}),
  }));
  liveSubsLog.push(subs as LiveSub[]);
  try {
    await fetch(`/api/live/subs?${new URLSearchParams({ mux: muxId }).toString()}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ subs }),
    });
  } catch {
    /* offline / server restart — GET reconnect re-sends */
  }
}

function dispatch(kind: 'chat' | 'caption' | 'offline' | 'sub-error', ev: MessageEvent) {
  let frame: LiveFrame;
  try {
    frame = JSON.parse(ev.data) as LiveFrame;
  } catch {
    return; // malformed frame — keep the stream alive
  }
  if (!frame || typeof frame.platform !== 'string') return;
  const lookupKind: LiveSubKind = kind === 'chat' ? 'chat' : 'caption';
  const bucket = handlers.get(keyOf({ kind: lookupKind, platform: frame.platform, channel: frame.channel }));
  if (!bucket) return;
  for (const fn of bucket.listeners) {
    try {
      fn(kind, frame);
    } catch {
      /* a panel listener must never break the stream */
    }
  }
}

function ensureStream(): void {
  if (typeof EventSource === 'undefined') return; // jsdom
  if (es) return;
  es = new EventSource(`/api/live/stream?${new URLSearchParams({ mux: muxId }).toString()}`);
  es.onopen = () => {
    notifyStatus('open');
    // A reload or a server-side grace expiry gives the same mux id a fresh,
    // empty session — re-declare the set on every open.
    void pushSubs();
  };
  es.addEventListener('chat', (ev) => dispatch('chat', ev as MessageEvent));
  es.addEventListener('caption', (ev) => dispatch('caption', ev as MessageEvent));
  es.addEventListener('offline', (ev) => dispatch('offline', ev as MessageEvent));
  // NOT "error": EventSource reserves that name for its own connection error.
  es.addEventListener('sub-error', (ev) => dispatch('sub-error', ev as MessageEvent));
  es.onerror = () => {
    // 'error' (not 'closed'): the panel shows a retrying state, which a page
    // with no subscribers never sees.
    notifyStatus('error');
    // Native auth/reconnect handles the retry; on the next `open` the set is
    // re-sent. A CLOSED socket (server gone, 4xx) is rebuilt here so the page
    // recovers without a reload.
    if (es && es.readyState === EventSource.CLOSED) {
      es.close();
      es = null;
      scheduleSync();
    }
  };
}

function teardownStream(): void {
  // 'closed' describes "this page holds no socket", which is also true when
  // the previous socket had already dropped (error -> auto-retry -> last
  // subscriber leaves). Returning early on `!es` would leave a panel stuck
  // on 'error' for a stream that no longer exists.
  if (es) {
    es.close();
    es = null;
  }
  notifyStatus('closed');
}

function sync(): void {
  syncScheduled = false;
  if (handlers.size === 0) {
    teardownStream();
    return;
  }
  ensureStream();
  if (streamState === 'open') void pushSubs();
  // If not open yet, onopen pushes — but a brand-new session also needs the
  // subs before any frame can arrive, and the server creates it on the GET.
}

function scheduleSync(): void {
  if (syncScheduled) return;
  syncScheduled = true;
  queueMicrotask(sync);
}

/**
 * Subscribe to live chat rows or caption blocks for one channel.
 * Returns the unsubscribe function; the stream closes itself when the last
 * subscription of the page goes away.
 */
export function subscribeLive(sub: LiveSub, handler: LiveHandler): () => void {
  const key = keyOf(sub);
  const bucket = handlers.get(key);
  if (bucket) {
    bucket.sub = sub; // a lang change rides the next pushSubs
    bucket.listeners.add(handler);
  } else {
    handlers.set(key, { sub, listeners: new Set([handler]) });
  }
  scheduleSync();
  return () => {
    const current = handlers.get(key);
    if (!current) return;
    current.listeners.delete(handler);
    if (current.listeners.size === 0) handlers.delete(key);
    scheduleSync();
  };
}

/** Connection state of the page's live stream (chat panel's status label). */
export function subscribeLiveStatus(handler: StatusHandler): () => void {
  statusListeners.add(handler);
  if (streamState !== 'closed') handler(streamState);
  return () => {
    statusListeners.delete(handler);
  };
}

// -- test seams ------------------------------------------------------------

/** Every subscription set this page has declared, in order (the exact body
 *  the server received). One entry = one handshake for those topics. */
export const liveSubsLog: LiveSub[][] = [];

/** The subscription set the page holds right now. */
export function liveSubsNow(): LiveSub[] {
  return [...handlers.values()].map(({ sub }) => sub);
}

/** Test seam: forget every subscription and the socket. */
export function resetLiveEventsForTests(): void {
  handlers.clear();
  statusListeners.clear();
  liveSubsLog.length = 0;
  teardownStream();
  muxId = makeId();
}
