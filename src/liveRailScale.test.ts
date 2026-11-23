import { describe, expect, it } from 'vitest';
import { LIVE_RAIL_GAP_MIN_SEC, liveRailScale } from './liveRailScale';

/**
 * The live rail's ONE scale (owner order 2026-11-19): seconds from the VOD's
 * first second, the live edge at the right. These are the four data shapes the
 * popup can actually be in.
 */

const T = 1_700_000_000; // an arbitrary wall instant

describe('liveRailScale', () => {
  it('sizes the rail by the VOD, not by our recording (VOD longer than the recording)', () => {
    // 1 h broadcast, we watched the last 5 min, the platform published up to now.
    const scale = liveRailScale({
      vodStartWall: T - 3600,
      vodEndWall: T,
      liveEdgeWall: T,
      recStartWall: T - 300,
      recEndWall: T,
      now: T,
    });
    expect(scale.durationSec).toBe(3600);
    expect(scale.origin).toBe('vod');
    expect(scale.originWall).toBe(T - 3600);
    expect(scale.vod).toEqual({ startSec: 0, endSec: 3600 });
    // Our recording is drawn where it actually is — the tail of the VOD.
    expect(scale.green).toEqual({ startSec: 3300, endSec: 3600 });
    expect(scale.seekableStartSec).toBe(0);
    expect(scale.seekableEndSec).toBe(3600);
    expect(scale.red).toBeNull();
  });

  it('draws the red sliver only between the newest published VOD second and the live edge', () => {
    // The platform is 20 s behind the broadcast: seekable ends at T − 20.
    const scale = liveRailScale({
      vodStartWall: T - 3600,
      vodEndWall: T - 20,
      liveEdgeWall: T,
      recStartWall: T - 300,
      recEndWall: T - 15,
      now: T,
    });
    expect(scale.durationSec).toBe(3600);
    // Our recording reaches 5 s past the VOD's newest second, so IT is the
    // newest seekable point — the red sliver starts there, not at the VOD end.
    expect(scale.red).toEqual({ startSec: 3585, endSec: 3600 });
  });

  it('falls back to our own recording when the channel has no VOD, and says so', () => {
    const scale = liveRailScale({
      vodStartWall: null,
      vodEndWall: null,
      liveEdgeWall: T,
      recStartWall: T - 600,
      recEndWall: T - 5,
      now: T,
    });
    expect(scale.origin).toBe('recording');
    expect(scale.originWall).toBe(T - 600);
    expect(scale.durationSec).toBe(600);
    expect(scale.vod).toBeNull();
    expect(scale.green).toEqual({ startSec: 0, endSec: 595 });
    expect(scale.seekableStartSec).toBe(0);
    expect(scale.seekableEndSec).toBe(595);
    // The 5 s the recorder has not caught up with yet — small, and real.
    expect(scale.red).toEqual({ startSec: 595, endSec: 600 });
  });

  it('covers only the part of the VOD we recorded, and nothing when it recorded nothing', () => {
    const scale = liveRailScale({
      vodStartWall: T - 7200,
      vodEndWall: T,
      liveEdgeWall: T,
      recStartWall: T - 120,
      recEndWall: T - 60,
      now: T,
    });
    // A 2 h VOD with a 1 min recording somewhere in the middle of its tail.
    expect(scale.durationSec).toBe(7200);
    expect(scale.green).toEqual({ startSec: 7080, endSec: 7140 });
    expect(scale.vod).toEqual({ startSec: 0, endSec: 7200 });

    const none = liveRailScale({
      vodStartWall: null,
      vodEndWall: null,
      liveEdgeWall: T,
      recStartWall: null,
      recEndWall: null,
      now: T,
    });
    expect(none).toEqual({
      durationSec: 0, originWall: null, origin: 'none',
      seekableStartSec: 0, seekableEndSec: 0, vod: null, green: null, red: null,
      segments: [],
    });
  });

  it('never invents a gap narrower than a rounding error', () => {
    const scale = liveRailScale({
      vodStartWall: T - 100,
      vodEndWall: T - LIVE_RAIL_GAP_MIN_SEC / 2,
      liveEdgeWall: T,
      recStartWall: null,
      recEndWall: null,
      now: T,
    });
    expect(scale.red).toBeNull();
  });

  it('falls back to the clock when the player has no live-edge anchor yet', () => {
    const scale = liveRailScale({
      vodStartWall: T - 100,
      vodEndWall: T,
      liveEdgeWall: null,
      recStartWall: null,
      recEndWall: null,
      now: T,
    });
    expect(scale.durationSec).toBe(100);
    expect(scale.origin).toBe('vod');
  });
});

describe('liveRailSegments — what the rail paints', () => {
  // Owner order 2026-11-19: "se a live não tem VOD, o slider não deve
  // diferenciar essas 3 cores — um rail liso. Se tem VOD: RED = só o buraco
  // onde assistir ao vivo NÃO é possível; clicar no vermelho vai pra o
  // verde/azul mais próximo."
  const seg = (durationSec: number, vod: [number, number] | null,
    green: [number, number] | null) =>
    liveRailScale({
      // Wall instants chosen only to produce the zones asked for: the rail's
      // origin is the VOD start when there is one, else the recording start.
      vodStartWall: vod ? T - durationSec : null,
      vodEndWall: vod ? T - durationSec + vod[1] : null,
      liveEdgeWall: T,
      recStartWall: green ? T - durationSec + green[0] : null,
      recEndWall: green ? T - durationSec + green[1] : null,
      now: T,
    }).segments;

  it('NO VOD -> exactly one plain band covering the rail, no red/green/cyan', () => {
    const scale = liveRailScale({
      vodStartWall: null, vodEndWall: null, liveEdgeWall: T,
      recStartWall: T - 600, recEndWall: T - 5, now: T,
    });
    expect(scale.origin).toBe('recording');
    expect(scale.segments).toEqual([{ kind: 'plain', startSec: 0, endSec: 600 }]);
    // Not one of the three owner colours may be painted.
    expect(scale.segments.some((s) => s.kind === 'gap' || s.kind === 'recording' || s.kind === 'vod')).toBe(false);
  });

  it('VOD lagging the live edge -> red is EXACTLY the lag, and the two covered bands tile the rest', () => {
    // 1 h broadcast, the platform published up to T-20, we recorded the tail.
    const segs = seg(3600, [0, 3580], [3300, 3585]);
    expect(segs).toEqual([
      { kind: 'vod', startSec: 0, endSec: 3300 },
      { kind: 'recording', startSec: 3300, endSec: 3585 },
      { kind: 'gap', startSec: 3585, endSec: 3600 },
    ]);
    // Red is the lag: the edge (3600) minus the newest playable second (3585).
    const gap = segs.find((s) => s.kind === 'gap')!;
    expect(gap.endSec - gap.startSec).toBe(3600 - 3585);
    // No overlap, no hole: every second belongs to exactly one band.
    for (let i = 1; i < segs.length; i += 1) expect(segs[i].startSec).toBe(segs[i - 1].endSec);
    expect(segs[0].startSec).toBe(0);
    expect(segs[segs.length - 1].endSec).toBe(3600);
  });

  it('both covered bands GROW with the broadcast and the red lag stays constant', () => {
    const before = seg(3600, [0, 3580], [3300, 3585]);
    // Two hours later: the VOD caught up the same 20 s and our recording too.
    const after = seg(7200, [0, 7180], [6900, 7185]);
    expect(after.find((s) => s.kind === 'vod')!.endSec).toBeGreaterThan(before.find((s) => s.kind === 'vod')!.endSec);
    expect(after.find((s) => s.kind === 'recording')!.endSec).toBeGreaterThan(
      before.find((s) => s.kind === 'recording')!.endSec,
    );
    // The publish lag is the platform's, not ours: it does not grow.
    const lag = (s: typeof after) => s.find((x) => x.kind === 'gap')!;
    expect(lag(after).endSec - lag(after).startSec).toBe(lag(before).endSec - lag(before).startSec);
  });

  it('a VOD AT the live edge paints no red at all', () => {
    const segs = seg(3600, [0, 3600], [3300, 3600]);
    expect(segs.map((s) => s.kind)).toEqual(['vod', 'recording']);
    expect(segs.some((s) => s.kind === 'gap')).toBe(false);
  });

  it('cuts the cyan band around our recording when it starts mid-VOD and ends early', () => {
    // The VOD is 2 h, we recorded one minute in the middle of its tail: cyan,
    // green, cyan — three bands, in rail order.
    const segs = seg(7200, [0, 7200], [7080, 7140]);
    expect(segs).toEqual([
      { kind: 'vod', startSec: 0, endSec: 7080 },
      { kind: 'recording', startSec: 7080, endSec: 7140 },
      { kind: 'vod', startSec: 7140, endSec: 7200 },
    ]);
  });
});
