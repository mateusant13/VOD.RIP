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
