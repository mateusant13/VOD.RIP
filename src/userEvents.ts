/**
 * What the USER did — the client half of the trail.
 *
 * WHY (owner order, 2026-11-15, verbatim): *"you should develop a type of logging
 * that also logs what events happen that the USER did and caused by the user. i
 * just tried myself the app, and stuff broke or did not work. this is more
 * valuable then your isolated tests. you should know when its me testing as a
 * real user and when its YOU simulating a user."*
 *
 * The API log records what the server received. It cannot record a click that
 * produced NO request — and that is precisely the shape of the owner's worst
 * reports ("i click to preview 3 videos ... not even the first one"). A click
 * with no follow-up request is invisible server-side and obvious here.
 *
 * THE SOURCE COLUMN IS THE POINT. A probe tab and the owner's tab produce
 * identical requests. Every probe in this repo must call `markAsAgent()` (or set
 * `VODRIP_EVENT_SOURCE=agent` before loading the page) so its noise never lands
 * in the owner's session; the server defaults an unidentified browser to
 * `owner`, and a headless/playwright UA to `agent`.
 *
 * COST: one `navigator.sendBeacon` per event (or a fire-and-forget fetch), so a
 * logging call cannot delay the click it is observing. Never awaited, never
 * retried, never throws.
 */

export type UserEventName =
  | 'click'
  | 'preview_open'
  | 'preview_painted'
  | 'preview_failed'
  | 'filter_change'
  | 'section_view'
  | 'tab_change'
  | 'live_action'
  | 'error_seen';

type Detail = Record<string, string | number | boolean | null | undefined>;

const ENDPOINT = '/api/user-events';

/** Set once by a probe; survives for the page's lifetime. */
let agentMarked = false;

/**
 * Declare this tab a PROBE, not the owner.
 *
 * Every playwright probe in this repo must call this immediately after the page
 * loads, before any interaction — otherwise its clicks are filed as the owner's
 * and a later analysis (or the owner himself) reads my automation as his report.
 */
export function markAsAgent(reason = 'probe'): void {
  agentMarked = true;
  try {
    sessionStorage.setItem('vodrip.eventSource', 'agent');
    sessionStorage.setItem('vodrip.eventSourceReason', reason);
  } catch {
    /* private mode: the module flag still covers this page's events */
  }
}

function currentSource(): 'agent' | 'owner' {
  if (agentMarked) return 'agent';
  try {
    if (sessionStorage.getItem('vodrip.eventSource') === 'agent') return 'agent';
    // A probe may also be launched with the env var and no explicit call: the
    // built app forwards it once at boot (see `readBootSource`).
    if (sessionStorage.getItem('vodrip.bootSource') === 'agent') return 'agent';
  } catch {
    /* no sessionStorage: assume the owner */
  }
  return 'owner';
}

/** Read the probe marker the harness injects, once, at app boot. */
export function readBootSource(): void {
  try {
    const fromEnv = (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_EVENT_SOURCE;
    if (fromEnv === 'agent') sessionStorage.setItem('vodrip.bootSource', 'agent');
  } catch {
    /* no import.meta.env: nothing to read */
  }
}

/**
 * Record one user-caused event. Fire-and-forget by contract.
 *
 * `sendBeacon` is used when available because it survives a navigation (the
 * owner clicks a channel and the panel re-renders) — a plain fetch can be
 * cancelled by the unload that follows the very action being recorded.
 */
export function recordUserEvent(
  event: UserEventName,
  opts: {
    action?: string;
    target?: string;
    surface?: string;
    ok?: boolean;
    ms?: number;
    detail?: Detail;
  } = {},
): void {
  try {
    const payload = JSON.stringify({
      event,
      action: (opts.action || '').slice(0, 80),
      target: (opts.target || '').slice(0, 300),
      surface: (opts.surface || '').slice(0, 80),
      ok: opts.ok,
      ms: typeof opts.ms === 'number' ? Math.round(opts.ms) : undefined,
      source: currentSource(),
      detail: opts.detail,
    });
    if (navigator.sendBeacon) {
      // text/plain keeps it a "simple request": no preflight, so the beacon is
      // still one packet while the page is being torn down.
      navigator.sendBeacon(ENDPOINT, new Blob([payload], { type: 'text/plain' }));
      return;
    }
    void fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: payload,
      keepalive: true,
    }).catch(() => {});
  } catch {
    /* a trail must never break the UI */
  }
}

/**
 * Time a user action and record it, however it ends.
 *
 * Used for the click path: the returned `done` records `preview_painted` or
 * `preview_failed` with the elapsed milliseconds, so the trail answers "how long
 * did HIS click take" without the caller threading timers.
 */
export function timeUserAction(
  event: UserEventName,
  opts: { action?: string; target?: string; surface?: string; detail?: Detail } = {},
): (ok: boolean, extra?: Detail) => void {
  const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
  return (ok: boolean, extra?: Detail) => {
    const t1 = typeof performance !== 'undefined' ? performance.now() : Date.now();
    recordUserEvent(ok ? `${event}` : 'preview_failed', {
      ...opts,
      ok,
      ms: t1 - t0,
      detail: { ...(opts.detail || {}), ...(extra || {}) },
    });
  };
}
