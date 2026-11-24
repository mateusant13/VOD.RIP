/** Pre-warmed live sessions, keyed by the master URL a tile carries.
 *
 * The strip warms the first tiles on render and the channel rows warm on hover;
 * a click consumes the entry instead of issuing a second create. Measured
 * 2026-11-23 on the owner's dev app: four concurrent creates cost 5.7-6.4 s
 * each in the browser, and the click was one of them for the same work.
 *
 * A promise value means the create is still on the wire, so the click joins it
 * (the popup awaits it); a session value means it already resolved.
 *
 * WHY THE TTL: live master URLs are signed and short-lived, and a session
 * whose upstream went stale is attached by hls.js and then never paints — no
 * error, no data. Measured 2026-11-23 on the built UI: a click that consumed a
 * warm created minutes earlier sat at `readyState 0`, `networkState 2`,
 * `Loading live stream…` for 16 s with nothing to report. Whether the token or
 * the upstream playlist was the expired part is not distinguishable from the
 * client, so the TTL bounds the exposure instead of guessing: past this age the
 * entry is DROPPED and the click creates fresh — a warm that cannot play is
 * worse than no warm.
 */
import type { PreviewSessionResponse } from './types';

export const LIVE_PREFETCH_TTL_MS = 60_000;

export type LivePrefetchValue = PreviewSessionResponse | Promise<PreviewSessionResponse | null>;

export type LivePrefetchEntry = { value: LivePrefetchValue; at: number };
export type LivePrefetchMap = Map<string, LivePrefetchEntry>;

/** True when an entry is still safe to hand to a click. */
export function livePrefetchUsable(
  entry: LivePrefetchEntry | undefined,
  now: number = Date.now(),
): boolean {
  return Boolean(entry) && now - (entry as LivePrefetchEntry).at <= LIVE_PREFETCH_TTL_MS;
}

/** Token-independent identity of a live master URL.
 *
 *  Kick/Twitch/YouTube live masters carry short-lived signed tokens in the
 *  QUERY (`?token=…`, `&expire=…`) that rotate on every live-status poll. Keying
 *  warms by the raw URL therefore missed every warm the previous poll created:
 *  measured 2026-11-23 on the built UI, the strip issued **50 creates in ~90 s
 *  idle** (cap 6 meant each new one evicted and released another), and a click
 *  warmed seconds earlier still paid a fresh 16 s create because its URL had a
 *  new token. Identity lives in host + path; the token is not identity. */
export function livePrefetchKey(url: string): string {
  try {
    const u = new URL(url);
    return `${u.host}${u.pathname}`;
  } catch {
    return url;
  }
}
