import { describe, expect, it } from 'vitest';
import {
  LIVE_STALL_RECOVERY_CUSHION_SEC,
  attachLiveStallRecovery,
  liveIsStarvedWithBuffer,
  liveNoMediaRetryAllowed,
  LIVE_NO_MEDIA_MAX_RETRIES,
  liveRecoveryAllowed,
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
  // RED arm for the 2026-11-27 freeze on :7961. Geometry copied from the
  // ledger at the second waiting: ct 29.98, buffered [20.1, 30.07],
  // seekableEnd 32.07, hls edge sn 581 loaded and never appended. Every
  // pre-fix candidate was forward-only; the correct move is INTO the buffer.
  it('recovers backward when the playhead is dry and no forward media exists', () => {
    const target = liveStallRecoveryTarget({
      currentTime: 29.98,
      buffered: [{ start: 20.1, end: 30.07 }],
      seekableEnd: 32.07,
      recoverBackwardWhenDry: true,
    });
    expect(target).toBe(28.07);
    // The FIXED-run freeze, :7961 2026-11-27: only one 2 s segment behind the
    // playhead (ct 30.00, buffered 28.07->30.07, edge 30.08). The old target
    // fell just outside the range and refused to move at all.
    expect(liveStallRecoveryTarget({
      currentTime: 30.00,
      buffered: [{ start: 28.07, end: 30.07 }],
      seekableEnd: 30.08,
      recoverBackwardWhenDry: true,
    })).toBe(28.07);
  });

  // A dry playhead with less than the runway to give up must stay put: a
  // 0.2 s backward hop from a 0.6 s buffer would replace a freeze with another.
  it('does not rewind a buffer too short to leave a runway', () => {
    const target = liveStallRecoveryTarget({
      currentTime: 29.5,
      buffered: [{ start: 29.0, end: 30.0 }],
      seekableEnd: 32.0,
      recoverBackwardWhenDry: true,
    });
    expect(target).toBeNull();
  });

  // Forward candidates still win when they exist — recovery is a last resort,
  // not a general rewind. Pre-fix callers pass no opt-in and see no change.
  it('keeps a forward snap when the playhead is dry but media follows', () => {
    const target = liveStallRecoveryTarget({
      currentTime: 29.98,
      buffered: [{ start: 20.1, end: 30.07 }, { start: 30.2, end: 32.07 }],
      seekableEnd: 32.07,
      recoverBackwardWhenDry: true,
    });
    expect(target).toBe(30.2);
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

  // A recovery move that did not end the freeze must be retried on a short gap.
  // MEASURED 2026-11-27 on :7897: three `waiting` strikes 2.7 s apart with zero
  // media fetch; the first seek spent the 4 s window, so strike #2 held the
  // picture 1 342 ms with `seeks-in-episode 0` while the remedy was known.
  it('retries a failed recovery on the short gap, but a moving playhead keeps the full limit', () => {
    // Strike began BEFORE the last move: that move is untested, full limit.
    expect(liveRecoveryAllowed({ now: 5_000, movedAt: 4_000, strikeAt: 1_000 })).toBe(false);
    expect(liveRecoveryAllowed({ now: 8_000, movedAt: 4_000, strikeAt: 1_000 })).toBe(true);
    // Strike began AFTER the last move: the move failed, retry on the short gap.
    expect(liveRecoveryAllowed({ now: 4_900, movedAt: 4_000, strikeAt: 4_500 })).toBe(false);
    expect(liveRecoveryAllowed({ now: 5_600, movedAt: 4_000, strikeAt: 4_500 })).toBe(true);
    // The retry gap can never be LOOSER than the normal one: a caller asking for
    // 9 s must not be able to move the playhead sooner than the 4 s limit allows.
    expect(liveRecoveryAllowed({ now: 5_600, movedAt: 4_000, strikeAt: 4_500, retryGapMs: 9_000 })).toBe(false);
    // ...and a stricter retry gap is honoured.
    expect(liveRecoveryAllowed({ now: 4_600, movedAt: 4_000, strikeAt: 4_500, retryGapMs: 500 })).toBe(true);
    // Never moved at all: the first recovery is always allowed.
    expect(liveRecoveryAllowed({ now: 1, movedAt: 0, strikeAt: null })).toBe(true);
    // Not frozen: the full limit still governs ordinary edge snapping.
    expect(liveRecoveryAllowed({ now: 3_000, movedAt: 1_000, strikeAt: null })).toBe(false);
  });
});

describe('starved-with-buffer gate and bounded no-media retries', () => {
  it('a frozen clock with buffered media is starved; a moving or dry one is not', () => {
    // MEASURED 2026-11-27 live#1:hold on guest :7897: 7 s frozen with 34 s
    // buffered and zero segment requests — `ahead > 1` had been read as health.
    expect(liveIsStarvedWithBuffer({ bufferSec: 34, frozenMs: 7_000 })).toBe(true);
    expect(liveIsStarvedWithBuffer({ bufferSec: 34, frozenMs: 200 })).toBe(false);
    expect(liveIsStarvedWithBuffer({ bufferSec: 0.2, frozenMs: 7_000 })).toBe(false);
    expect(liveIsStarvedWithBuffer({ bufferSec: null, frozenMs: 7_000 })).toBe(false);
    expect(liveIsStarvedWithBuffer({ bufferSec: Number.NaN, frozenMs: 7_000 })).toBe(false);
  });

  it('spends at most LIVE_NO_MEDIA_MAX_RETRIES playlist reloads', () => {
    for (let i = 0; i < LIVE_NO_MEDIA_MAX_RETRIES; i += 1) {
      expect(liveNoMediaRetryAllowed(i)).toBe(true);
    }
    expect(liveNoMediaRetryAllowed(LIVE_NO_MEDIA_MAX_RETRIES)).toBe(false);
    expect(liveNoMediaRetryAllowed(-1)).toBe(false);
    expect(liveNoMediaRetryAllowed(Number.NaN)).toBe(false);
  });
});
