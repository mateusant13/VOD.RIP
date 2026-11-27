/**
 * The client half of "the log must be the whole answer".
 *
 * MEASURED DEFECT this exists for (2026-11-12): `state/preview-timing.jsonl`
 * recorded two real owner clicks as
 *
 *   preview_failed open_ms=60003 reason=start_timeout:playback
 *   preview_failed open_ms=60004 reason=start_timeout:playback
 *
 * and nothing else. The line proves the click hung for a minute; it does not
 * name ONE thing that went wrong — no HTTP status, no hls.js error, no media
 * error, no buffered range, no retry. The owner's own report was the same shape
 * ("sem resposta do servidor"): a verdict with no evidence under it, which
 * forces a reproduction attempt instead of a read.
 *
 * A terminal timing line therefore carries the events that LED to it. Those
 * events are already firing in the page (`waiting`, `stalled`, `error`,
 * hls.js `ERROR`, a failed fetch); nothing collected them in a bounded,
 * serialisable place, so the last minute of a broken preview left no trace.
 *
 * Bounded on purpose: a ring of MAX entries, each a short string, and the
 * serialised form is capped so one ledger line stays a line. A diagnostic that
 * can itself grow without bound on a broken stream is a second defect.
 */

export type DiagKind =
  | 'hls_error'
  | 'media_error'
  | 'http'
  | 'fetch_fail'
  | 'buffering'
  | 'buffering_clear'
  | 'stall'
  | 'reload'
  | 'attach'
  | 'seek'
  | 'live'
  | 'note';

type DiagEntry = { at: number; kind: string; detail: string };

/** Entries kept. 64 covers ~2 min of a stalling live stream at ~1 event/2 s. */
const MAX_ENTRIES = 64;
/** Serialised budget. The ledger detail field stays readable, greppable, one line. */
const MAX_SERIALIZED = 1200;

let _ring: DiagEntry[] = [];
let _originAt = 0;

/** Start a fresh trace — called when a preview open begins. */
export function resetDiag(): void {
  _ring = [];
  _originAt = typeof performance !== 'undefined' ? performance.now() : Date.now();
}

function nowMs(): number {
  return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

/**
 * Record one event. `detail` must be short and must never throw: every caller
 * is on a playback path where an exception is worse than a missing trace.
 */
export function noteDiag(kind: DiagKind, detail?: string): void {
  try {
    if (_originAt === 0) _originAt = nowMs();
    // `|` and newlines are the only characters that could break the wire
    // format; a URL is the field most likely to contain them.
    const clean = (detail ?? '').replace(/[|\r\n]+/g, ' ').slice(0, 220);
    _ring.push({ at: Math.round(nowMs() - _originAt), kind, detail: clean });
    if (_ring.length > MAX_ENTRIES) _ring.splice(0, _ring.length - MAX_ENTRIES);
  } catch {
    /* a measurement must never break a preview */
  }
}

/**
 * Serialise the tail of the ring for one log line.
 *
 * Newest-last, `+<ms>ms <kind> [detail]`, joined by ` ; `. Over budget, the
 * OLDEST entries are dropped: the events nearest the failure are the ones that
 * explain it, and truncating the far end of a hang keeps the cause.
 */
export function dumpDiag(limit = MAX_ENTRIES): string {
  try {
    const slice = _ring.slice(-limit);
    const parts: string[] = [];
    for (let i = slice.length - 1; i >= 0; i -= 1) {
      const e = slice[i];
      const one = `+${e.at}ms ${e.kind}${e.detail ? ` [${e.detail}]` : ''}`;
      // +4 for the " ; " joiner
      const projected = parts.reduce((n, p) => n + p.length + 3, 0) + one.length;
      if (projected > MAX_SERIALIZED) break;
      parts.unshift(one);
    }
    return parts.join(' ; ');
  } catch {
    return '';
  }
}

/** Entry count — a bounded-buffer assertion in tests, never a log field. */
export function diagSize(): number {
  return _ring.length;
}

/** Test-only: forget everything, including the origin. */
export function __resetDiagForTests(): void {
  _ring = [];
  _originAt = 0;
}

if (typeof window !== 'undefined') {
  // A preview never outlives its trace: dropping it on unload keeps a long
  // session from carrying one open's events into the next open's failure.
  window.addEventListener('pagehide', () => {
    _ring = [];
  });
}
