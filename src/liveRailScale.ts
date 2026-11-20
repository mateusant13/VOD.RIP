/**
 * ONE scale for the live popup's seek rail (owner order 2026-11-19):
 *
 *   "se uma live existe, um vod pode existir. devo ser capaz de dar seek no vod,
 *    e o slider ter o tamanho do vod. com update em tempo real."
 *
 * So the rail's second 0 is the FIRST second of the broadcast's platform VOD and
 * its right edge is the live edge: the slider is as long as the broadcast, and a
 * rail second is a VOD second — the same number the archive replay snapshot is
 * 0-based on, which is what makes a drag to any point play that point.
 *
 * Before this, three scales competed (backend `archive_duration`, the summed
 * EXTINF of the replay snapshot, and the player's own `video.duration` — the
 * last one is OUR recording's length, so the rail collapsed to a sliver), and
 * every zone was derived by walking BACK from the live edge on whichever scale
 * had won. That is why the colours read as nonsense: the red "gap" started where
 * our recording ended and swallowed the whole VOD.
 *
 * The zones, and only where they are true:
 *   - cyan  = the platform VOD: exactly the range a seek may target;
 *   - green = the sub-range WE recorded (our own temporary recording), when it
 *             exists — it is replayable too (dvr.m3u8);
 *   - red   = the sliver between the newest seekable second and the live edge.
 *             No VOD data (or a VOD that reaches the edge) draws no red at all —
 *             the zone is never invented.
 *
 * NO VOD AT ALL means ONE plain band (owner order 2026-11-19: "se a live não
 * tem VOD, o slider não deve diferenciar as cores"). Our recording is all we
 * have, so splitting it into "recorded" and "gap" colours would claim a
 * distinction the rail cannot back with data.
 *
 * `segments` is what the render paints: the same three zones as NON-OVERLAPPING
 * bands in rail order, so the drawn colour under a pixel is the answer to "what
 * is at this second" — not whichever absolutely-positioned div happened to be
 * painted last.
 *
 * Pure on purpose: every input is a wall-clock epoch second, so the mapping is
 * unit-testable without a DOM or a player.
 */

/** A half-open [startSec, endSec) span on the rail. */
export interface LiveRailZone {
  startSec: number;
  endSec: number;
}

export interface LiveRailScaleInput {
  /** Wall epoch of the VOD's first second; null when the channel has no VOD. */
  vodStartWall: number | null;
  /** Wall epoch of the VOD's newest published second; null when unknown. */
  vodEndWall: number | null;
  /** Wall epoch of the live edge (newest aired instant). */
  liveEdgeWall: number | null;
  /** Our own recording's coverage, wall epoch. */
  recStartWall: number | null;
  recEndWall: number | null;
  /** Wall clock now (epoch seconds) — the edge when the player has no clock. */
  now: number;
}

export interface LiveRailScale {
  /** Rail length: seconds from the rail origin to the live edge (0 = no rail). */
  durationSec: number;
  /** Wall instant rail second 0 maps to; null when there is nothing to size. */
  originWall: number | null;
  /** What sized the rail — 'recording' means "no VOD, our recording is all we have". */
  origin: 'vod' | 'recording' | 'none';
  /** The range a drag/seek may target (rail seconds). */
  seekableStartSec: number;
  seekableEndSec: number;
  /** The platform VOD, when it exists. */
  vod: LiveRailZone | null;
  /** Our own recording, when it exists. */
  green: LiveRailZone | null;
  /** The genuinely unseekable sliver, when it is wider than a rounding error. */
  red: LiveRailZone | null;
  /** What to PAINT: contiguous, non-overlapping bands covering the whole rail. */
  segments: LiveRailSegment[];
}

/** A painted band of the rail. `plain` is the no-VOD rail: one colour, no split. */
export type LiveRailKind = 'plain' | 'vod' | 'recording' | 'gap';

export interface LiveRailSegment {
  kind: LiveRailKind;
  startSec: number;
  endSec: number;
}

/** Below this the "gap" is a rounding error, not a zone — draw nothing. */
export const LIVE_RAIL_GAP_MIN_SEC = 0.5;

const EMPTY: LiveRailScale = {
  durationSec: 0,
  originWall: null,
  origin: 'none',
  seekableStartSec: 0,
  seekableEndSec: 0,
  vod: null,
  green: null,
  red: null,
  segments: [],
};

function finite(n: number | null | undefined): n is number {
  return typeof n === 'number' && Number.isFinite(n);
}

/** The rail's painted bands, derived from the zones — pure, and the ONLY place
 *  that decides what colour a second carries.
 *
 *  No VOD: one `plain` band covering the whole rail (owner order — the slider
 *  must not pretend our recording is a colour-coded history it cannot back).
 *  With a VOD: VOD up to our recording, the recording itself, the VOD after it
 *  (when the recording ends before the published edge), and the red gap last.
 *  Bands are cut at each other's edges and zero-width ones are dropped, so the
 *  set always tiles [0, durationSec) with no overlap. */
export function liveRailSegments(opts: {
  durationSec: number;
  vod: LiveRailZone | null;
  green: LiveRailZone | null;
  red: LiveRailZone | null;
}): LiveRailSegment[] {
  const { durationSec, vod, green, red } = opts;
  if (!(durationSec > 0)) return [];
  if (!vod) return [{ kind: 'plain', startSec: 0, endSec: durationSec }];
  const out: LiveRailSegment[] = [];
  const push = (kind: LiveRailKind, startSec: number, endSec: number) => {
    const s = Math.max(0, Math.min(durationSec, startSec));
    const e = Math.max(0, Math.min(durationSec, endSec));
    if (e - s > 0) out.push({ kind, startSec: s, endSec: e });
  };
  // Our recording is INSIDE the VOD's timeline when it covers the tail, so its
  // edges cut the cyan band rather than painting over it.
  const rec = green && green.endSec > 0 ? green : null;
  push('vod', vod.startSec, rec ? Math.min(rec.startSec, vod.endSec) : vod.endSec);
  if (rec) {
    push('recording', rec.startSec, rec.endSec);
    push('vod', Math.max(rec.endSec, vod.startSec), vod.endSec);
  }
  // Red is whatever NEITHER of the two can play: the published edge lagging the
  // live edge. It is the last band by construction, so a click there clamps to
  // the newest playable second immediately to its left.
  if (red) push('gap', Math.max(red.startSec, 0), red.endSec);
  return out;
}

export function liveRailScale(input: LiveRailScaleInput): LiveRailScale {
  const vod = finite(input.vodStartWall) && finite(input.vodEndWall)
    && input.vodEndWall > input.vodStartWall
    ? { start: input.vodStartWall, end: input.vodEndWall }
    : null;
  const rec = finite(input.recStartWall) && finite(input.recEndWall)
    && input.recEndWall > input.recStartWall
    ? { start: input.recStartWall, end: input.recEndWall }
    : null;
  // The rail has no scale of its own: it starts where the history we can offer
  // starts — the VOD when the channel has one, our recording when it does not.
  const originWall = vod?.start ?? rec?.start ?? null;
  const edgeWall = finite(input.liveEdgeWall)
    ? input.liveEdgeWall
    : (finite(input.now) ? input.now : null);
  if (originWall == null || edgeWall == null) return EMPTY;

  // The live edge can sit past the newest data (it usually does by the
  // platform's publish delay); the rail must still cover it, so the duration is
  // the farthest of the three.
  const endWall = Math.max(edgeWall, vod?.end ?? -Infinity, rec?.end ?? -Infinity);
  const durationSec = endWall - originWall;
  if (!(durationSec > 0)) return EMPTY;

  const toSec = (wall: number): number => Math.max(0, Math.min(durationSec, wall - originWall));
  const vodZone = vod ? { startSec: toSec(vod.start), endSec: toSec(vod.end) } : null;
  const green = rec ? { startSec: toSec(rec.start), endSec: toSec(rec.end) } : null;

  // Both the VOD and our recording are replayable, so "seekable" is their
  // union: cyan from the VOD's first second, and green may reach past it when
  // the recording is newer than the last published VOD second.
  const seekableStartSec = Math.min(vodZone?.startSec ?? Infinity, green?.startSec ?? Infinity);
  const seekableEndSec = Math.max(vodZone?.endSec ?? 0, green?.endSec ?? 0);
  const redStartSec = Math.min(durationSec, seekableEndSec);
  const red = durationSec - redStartSec > LIVE_RAIL_GAP_MIN_SEC
    ? { startSec: redStartSec, endSec: durationSec }
    : null;

  return {
    durationSec,
    originWall,
    origin: vod ? 'vod' : 'recording',
    seekableStartSec,
    seekableEndSec,
    vod: vodZone,
    green,
    red,
    segments: liveRailSegments({ durationSec, vod: vodZone, green, red }),
  };
}
