import { describe, expect, it } from 'vitest';
import {
  LIVE_STALL_RECOVERY_CUSHION_SEC,
  attachLiveStallRecovery,
  liveStallRecoveryTarget,
  type LiveStallEmitter,
  type LiveStallMedia,
} from './liveStallRecovery';
import { LIVE_DELAY_AIM_RESERVE_SEC } from './livePlayerLevels';

describe('liveStallRecoveryTarget — forward only, nearest first', () => {
  it('snaps 0.04 s into an already-buffered range (the measured ledger shape)', () => {
    // MEASURED 2026-11-26: ct 24.95, buffered 25.0->25.1; ct 29.13,
    // buffered 29.17->29.48. The old 1 s minimum gain refused exactly this
    // free move and left the stall to drain into a 4.4 s freeze.
    expect(liveStallRecoveryTarget({
      currentTime: 24.95,
      buffered: [{ start: 25, end: 25.1 }],
      seekableEnd: 31,
    })).toBe(25);
    expect(liveStallRecoveryTarget({
      currentTime: 29.13,
      buffered: [{ start: 29.17, end: 29.48 }],
      seekableEnd: 35,
    })).toBe(29.17);
  });

  it('lands a cushion inside the seekable end, never ON the dry edge', () => {
    // The edge candidate still needs a real gain: a 0.7 s hop is not worth the
    // buffer it drops. From ct 32 the 6 s cushion lands at 34 (2 s of gain).
    expect(liveStallRecoveryTarget({ currentTime: 32, seekableEnd: 40 }))
      .toBeCloseTo(40 - LIVE_STALL_RECOVERY_CUSHION_SEC, 6);
    expect(LIVE_STALL_RECOVERY_CUSHION_SEC).toBe(LIVE_DELAY_AIM_RESERVE_SEC);
    expect(LIVE_STALL_RECOVERY_CUSHION_SEC).toBeGreaterThanOrEqual(6);
  });

  it('never goes backward and never hops a pointless distance', () => {
    expect(liveStallRecoveryTarget({ currentTime: 40, seekableEnd: 45 })).toBeNull();
    expect(liveStallRecoveryTarget({ currentTime: 24.9, seekableEnd: 25 })).toBeNull();
    expect(liveStallRecoveryTarget({ currentTime: 10, buffered: [{ start: 4, end: 8 }] })).toBeNull();
  });
});

describe('attachLiveStallRecovery — one handler, one forward move', () => {
  const makeEmitter = () => {
    // The listener is registered as (event, data) — hls.js calls it with both.
    const listeners = new Map<string, (event: string, data: { fatal?: boolean; details?: string }) => void>();
    const emitter: LiveStallEmitter = {
      on: (ev, fn) => { listeners.set(ev, fn); },
      off: (ev) => { listeners.delete(ev); },
    };
    return {
      emitter,
      fire: (d: { fatal?: boolean; details?: string }) => listeners.get('hlsError')?.('hlsError', d),
      count: () => listeners.size,
    };
  };

  it('recovers on the NON-fatal stall signal and keeps the cushion', () => {
    const hls = makeEmitter();
    let clock = 1_000;
    // A named, typed boundary for the test double: no inline-cast member read.
    const mediaDouble: { paused: boolean; currentTime: number } & LiveStallMedia = {
      currentTime: 24.95,
      paused: false,
      seekable: { length: 1, end: () => 31 },
      buffered: { length: 1, start: () => 25, end: () => 25.1 },
      play: () => Promise.resolve(),
    };
    const media: LiveStallMedia = mediaDouble;
    const seen: string[] = [];
    const handle = attachLiveStallRecovery(hls.emitter, {
      getMedia: () => media,
      now: () => clock,
      onRecovered: (info) => seen.push(`${info.detail}:${info.fromSec}->${info.toSec}`),
    });
    hls.fire({ fatal: false, details: 'bufferStalledError' });
    expect(media.currentTime).toBe(25);
    expect(seen).toEqual(['bufferStalledError:24.95->25']);
    // Rate-limited: a second stall inside the gap cannot turn this into a seek loop.
    clock += 100;
    mediaDouble.currentTime = 25;
    hls.fire({ fatal: false, details: 'bufferSeekOverHole' });
    expect(media.currentTime).toBe(25);
    expect(seen).toHaveLength(1);
    // A user pause is not a stall. Put a real forward target in the seekable
    // range so the guard is observable: without it this would seek.
    clock += 4_000;
    mediaDouble.currentTime = 32;
    mediaDouble.paused = true;
    hls.fire({ fatal: true, details: 'bufferStalledError' });
    expect(media.currentTime).toBe(32);
    expect(seen).toHaveLength(1);
    handle.detach();
    expect(hls.count()).toBe(0);
  });
});
