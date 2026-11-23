import { describe, expect, it } from 'vitest';
import { liveRailRatio, liveRailSeekTarget } from './LivePlayerPopup';
import { liveRailScale, type LiveRailScale } from '../liveRailScale';

/**
 * The live rail's seek mapping (owner order 2026-11-19): "se uma live existe, um
 * vod pode existir. devo ser capaz de dar seek no vod, e o slider ter o tamanho
 * do vod. com update em tempo real."
 *
 * The scale is the broadcast's platform VOD (`liveRailScale`); these tests pin
 * the mapping FROM a rail position TO the second playback is handed, and back,
 * at every boundary the drawn zones put on that rail: the start, the live edge,
 * the end, and one point inside each coloured zone.
 */

const T = 1_700_000_000; // an arbitrary wall instant

/** 1 h broadcast, the platform VOD published up to the live edge, and our own
 *  recording covering the last 5 min — the shape the popup is in when it opens
 *  on a live channel that has a VOD. Zones: cyan 0..3600, green 3300..3600,
 *  no red (the VOD reaches the edge). */
const FULL: LiveRailScale = liveRailScale({
  vodStartWall: T - 3600,
  vodEndWall: T,
  liveEdgeWall: T,
  recStartWall: T - 300,
  recEndWall: T,
  now: T,
});

/** The same broadcast, but the platform is 20 s behind the live edge: the VOD
 *  ends at T−20, our recording reaches T−15. Zones: cyan 0..3580, green
 *  3300..3585, red 3585..3600 (the seconds nobody can play yet). */
const BEHIND: LiveRailScale = liveRailScale({
  vodStartWall: T - 3600,
  vodEndWall: T - 20,
  liveEdgeWall: T,
  recStartWall: T - 300,
  recEndWall: T - 15,
  now: T,
});

/** A channel with no platform VOD at all: our recording is the whole rail. */
const NO_VOD: LiveRailScale = liveRailScale({
  vodStartWall: null,
  vodEndWall: null,
  liveEdgeWall: T,
  recStartWall: T - 600,
  recEndWall: T - 5,
  now: T,
});

describe('live rail scale → the shapes these tests assume', () => {
  it('reports the zones the mapping is pinned to', () => {
    expect(FULL.durationSec).toBe(3600);
    expect(FULL.vod).toEqual({ startSec: 0, endSec: 3600 });
    expect(FULL.green).toEqual({ startSec: 3300, endSec: 3600 });
    expect(FULL.red).toBeNull();
    expect(FULL.seekableEndSec).toBe(3600);

    // The VOD's newest published second (3580) is 5 s behind our recording's
    // (3585), so the red sliver starts where the NEWEST data ends.
    expect(BEHIND.durationSec).toBe(3600);
    expect(BEHIND.vod).toEqual({ startSec: 0, endSec: 3580 });
    expect(BEHIND.green).toEqual({ startSec: 3300, endSec: 3585 });
    expect(BEHIND.seekableEndSec).toBe(3585);
    expect(BEHIND.red).toEqual({ startSec: 3585, endSec: 3600 });

    expect(NO_VOD.origin).toBe('recording');
    expect(NO_VOD.vod).toBeNull();
    expect(NO_VOD.green).toEqual({ startSec: 0, endSec: 595 });
  });
});

describe('liveRailSeekTarget — ratio → the second playback plays', () => {
  it('maps the rail start to VOD second 0 on the platform VOD', () => {
    expect(liveRailSeekTarget(FULL, 0)).toEqual({
      sec: 0, source: 'archive', playSec: 0, clamped: false,
    });
  });

  it('maps a point inside the cyan zone to that VOD second, unshifted', () => {
    // 20 min into a 1 h broadcast — the archive snapshot is 0-based on the VOD,
    // so the rail second IS the snapshot second.
    const t = liveRailSeekTarget(FULL, 1200 / 3600);
    expect(t.sec).toBe(1200);
    expect(t.source).toBe('archive');
    expect(t.playSec).toBe(1200);
    expect(t.clamped).toBe(false);
  });

  it('maps the green zone to our own recording, shifted to its 0-based snapshot', () => {
    // Green starts at 3300 s of the broadcast → the recording's own second 0.
    const start = liveRailSeekTarget(FULL, 3300 / 3600);
    expect(start).toEqual({ sec: 3300, source: 'dvr', playSec: 0, clamped: false });
    // A minute into the recording.
    const inside = liveRailSeekTarget(FULL, 3360 / 3600);
    expect(inside.source).toBe('dvr');
    expect(inside.sec).toBe(3360);
    expect(inside.playSec).toBe(60);
  });

  it('maps the live edge and the rail end to the newest second the VOD has', () => {
    const edge = liveRailSeekTarget(FULL, 3599 / 3600);
    expect(edge).toEqual({ sec: 3599, source: 'dvr', playSec: 299, clamped: false });
    const end = liveRailSeekTarget(FULL, 1);
    expect(end.sec).toBe(3600);
    expect(end.clamped).toBe(false);
    expect(end.source).toBe('dvr'); // the recording covers the last second
    expect(end.playSec).toBe(300);
  });

  it('clamps a drag into the unseekable sliver to the newest real second', () => {
    // BEHIND: the VOD stops at 3580, our recording at 3585, the edge at 3600.
    const insideRed = liveRailSeekTarget(BEHIND, 3590 / 3600);
    expect(insideRed.clamped).toBe(true);
    // Landing just under the newest seekable second (3585), never on it.
    expect(insideRed.sec).toBe(3584.5);
    // ...and that second is real data: our recording, at its own 284.5 s.
    expect(insideRed.source).toBe('dvr');
    expect(insideRed.playSec).toBeCloseTo(284.5, 5);

    // The end of the rail is the same clamp, not a dead end.
    expect(liveRailSeekTarget(BEHIND, 1).sec).toBe(3584.5);
    expect(liveRailSeekTarget(BEHIND, 1).clamped).toBe(true);
  });

  it('never clamps at or below the newest seekable second', () => {
    const lastReal = liveRailSeekTarget(BEHIND, 3585 / 3600);
    expect(lastReal.clamped).toBe(false);
    expect(lastReal.sec).toBe(3585);
  });

  it('seeks our recording on a channel with no platform VOD', () => {
    expect(liveRailSeekTarget(NO_VOD, 0)).toEqual({
      sec: 0, source: 'dvr', playSec: 0, clamped: false,
    });
    // 595 s is the newest second our recorder finished; 600 is the edge.
    const inside = liveRailSeekTarget(NO_VOD, 300 / 600);
    expect(inside).toEqual({ sec: 300, source: 'dvr', playSec: 300, clamped: false });
    const edge = liveRailSeekTarget(NO_VOD, 1);
    expect(edge.clamped).toBe(true);
    expect(edge.sec).toBe(594.5);
    expect(edge.source).toBe('dvr');
  });

  it('treats an out-of-range or empty ratio as the rail start', () => {
    expect(liveRailSeekTarget(FULL, -0.5).sec).toBe(0);
    expect(liveRailSeekTarget(FULL, 4).sec).toBe(3600);
    expect(liveRailSeekTarget(FULL, Number.NaN).sec).toBe(0);
    // No scale at all (no VOD, no recording): a drag plays second 0 rather than
    // throwing or seeking somewhere invented.
    const empty = liveRailScale({
      vodStartWall: null, vodEndWall: null, liveEdgeWall: null,
      recStartWall: null, recEndWall: null, now: T,
    });
    expect(liveRailSeekTarget(empty, 0.5)).toEqual({
      sec: 0, source: 'archive', playSec: 0, clamped: false,
    });
  });
});

describe('a click inside the red gap lands in a covered band', () => {
  // Owner order 2026-11-19: "clicar no vermelho tem que pular/redirecionar para
  // o verde ou ciano mais próximo." The rail is the same number line the paint
  // reads, so "nearest covered second" is a property of the two together.
  const covered = (scale: LiveRailScale, sec: number) => scale.segments
    .some((z) => z.kind !== 'gap' && sec >= z.startSec && sec <= z.endSec);

  it('clamps every position inside the gap into the band immediately to its left', () => {
    const gap = BEHIND.segments.find((z) => z.kind === 'gap')!;
    expect(gap).toEqual({ kind: 'gap', startSec: 3585, endSec: 3600 });
    for (const sec of [3585.5, 3590, 3599.5, 3600]) {
      const t = liveRailSeekTarget(BEHIND, liveRailRatio(BEHIND, sec));
      expect(t.clamped).toBe(true);
      expect(t.sec).toBeLessThanOrEqual(gap.startSec);
      expect(t.sec).toBeGreaterThanOrEqual(BEHIND.seekableStartSec);
      // ... and the second it lands on IS painted as playable.
      expect(covered(BEHIND, t.sec)).toBe(true);
    }
  });

  it('never clamps a click in a covered band', () => {
    for (const z of BEHIND.segments.filter((g) => g.kind !== 'gap')) {
      const mid = (z.startSec + z.endSec) / 2;
      expect(liveRailSeekTarget(BEHIND, liveRailRatio(BEHIND, mid)).clamped).toBe(false);
    }
  });

  it('the no-VOD rail has no gap to clamp into, so every click is playable', () => {
    expect(NO_VOD.segments).toEqual([{ kind: 'plain', startSec: 0, endSec: 600 }]);
    const t = liveRailSeekTarget(NO_VOD, 0.5);
    expect(t.clamped).toBe(false);
    expect(t.source).toBe('dvr');
    // A drag at the very end clamps the 5 s the recorder has not written yet —
    // the rail never claims a second it cannot play.
    expect(liveRailSeekTarget(NO_VOD, 1).clamped).toBe(true);
  });
});

describe('liveRailRatio — the inverse', () => {
  it('puts the zone boundaries where the drawn zones put them', () => {
    expect(liveRailRatio(FULL, 0)).toBe(0);
    expect(liveRailRatio(FULL, 1200)).toBeCloseTo(1 / 3, 10);
    expect(liveRailRatio(FULL, 3300)).toBeCloseTo(3300 / 3600, 12);
    expect(liveRailRatio(FULL, 3600)).toBe(1);
  });

  it('clamps outside the rail and survives a scale with no length', () => {
    expect(liveRailRatio(FULL, -10)).toBe(0);
    expect(liveRailRatio(FULL, 99999)).toBe(1);
    expect(liveRailRatio(FULL, Number.NaN)).toBe(0);
    const empty = liveRailScale({
      vodStartWall: null, vodEndWall: null, liveEdgeWall: null,
      recStartWall: null, recEndWall: null, now: T,
    });
    expect(liveRailRatio(empty, 100)).toBe(0);
  });

  it('round-trips every seekable second through ratio and back', () => {
    for (const scale of [FULL, BEHIND, NO_VOD]) {
      for (const sec of [
        scale.seekableStartSec,
        scale.seekableStartSec + 1,
        (scale.vod?.endSec ?? 0) || scale.seekableEndSec / 2,
        scale.green?.startSec ?? 0,
        scale.seekableEndSec,
      ]) {
        if (!(sec <= scale.seekableEndSec)) continue;
        const back = liveRailSeekTarget(scale, liveRailRatio(scale, sec));
        expect(back.sec).toBeCloseTo(sec, 5);
        expect(back.clamped).toBe(false);
      }
    }
  });

  it('round-trips a clamped drag to the same clamped second', () => {
    const target = liveRailSeekTarget(BEHIND, 1);
    const again = liveRailSeekTarget(BEHIND, liveRailRatio(BEHIND, target.sec));
    expect(again.sec).toBe(target.sec);
    expect(again.source).toBe(target.source);
  });

  it('grows the rail without moving the mapping under a parked playhead', () => {
    // The broadcast runs 5 more minutes: the VOD is 3900 s and the edge moved
    // with it, while our recording still covers the last 5 min.
    const grown = liveRailScale({
      vodStartWall: T - 3600,
      vodEndWall: T + 300,
      liveEdgeWall: T + 300,
      recStartWall: T - 300,
      recEndWall: T - 15,
      now: T + 300,
    });
    expect(grown.durationSec).toBe(3900);
    // The parked playhead at rail second 1200 is STILL second 1200...
    expect(liveRailSeekTarget(grown, liveRailRatio(grown, 1200)).sec).toBe(1200);
    // ...and the second the old rail called the live edge now has 5 min of VOD
    // after it.
    expect(grown.vod?.endSec).toBe(3900);
    expect(liveRailSeekTarget(grown, liveRailRatio(grown, 3600)).clamped).toBe(false);
  });
});
