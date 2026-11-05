import { describe, expect, it } from 'vitest';
import { createPlaybackStallWatchdog } from './playbackStallWatchdog';

function harness(startMs = 0) {
  let nowMs = startMs;
  let ct = 0;
  let paused = false;
  const wd = createPlaybackStallWatchdog({
    now: () => nowMs,
    getCurrentTime: () => ct,
    isPaused: () => paused,
  });
  return {
    wd,
    advanceClock(ms: number) {
      nowMs += ms;
    },
    setCurrentTime(sec: number) {
      ct = sec;
    },
    setPaused(v: boolean) {
      paused = v;
    },
  };
}

describe('playback stall watchdog', () => {
  it('stays silent while the clock advances', () => {
    const h = harness();
    for (let i = 1; i <= 30; i += 1) {
      h.setCurrentTime(i * 0.5);
      h.advanceClock(1000);
      expect(h.wd.sample()).toBe('none');
    }
    expect(h.wd.strikes()).toBe(0);
  });

  it('asks for one reload after the first silent window', () => {
    const h = harness();
    h.setCurrentTime(4);
    h.advanceClock(1000);
    expect(h.wd.sample()).toBe('none');
    // Frozen at 4 s for 8 s: exactly one reload, never a second while spent.
    for (let i = 0; i < 8; i += 1) {
      h.advanceClock(1000);
      const action = h.wd.sample();
      expect(action).toBe(i === 7 ? 'reload' : 'none');
    }
    expect(h.wd.strikes()).toBe(1);
    for (let i = 0; i < 5; i += 1) {
      h.advanceClock(1000);
      expect(h.wd.sample()).toBe('none');
    }
  });

  it('gives up only after the second window, and never returns reload again', () => {
    const h = harness();
    h.setCurrentTime(9);
    h.advanceClock(1000);
    h.wd.sample();
    const seen: string[] = [];
    for (let i = 0; i < 20; i += 1) {
      h.advanceClock(1000);
      seen.push(h.wd.sample());
    }
    expect(seen.filter((a) => a === 'reload')).toHaveLength(1);
    expect(seen.filter((a) => a === 'give_up')).toHaveLength(1);
    expect(seen.indexOf('reload')).toBeLessThan(seen.indexOf('give_up'));
    expect(h.wd.strikes()).toBe(2);
  });

  it('does not strike a paused element', () => {
    const h = harness();
    h.setCurrentTime(3);
    h.setPaused(true);
    for (let i = 0; i < 30; i += 1) {
      h.advanceClock(1000);
      expect(h.wd.sample()).toBe('none');
    }
    expect(h.wd.strikes()).toBe(0);
  });

  it('treats a backwards jump as a reload, not a stall', () => {
    const h = harness();
    h.setCurrentTime(20);
    h.advanceClock(1000);
    h.wd.sample();
    h.setCurrentTime(0);
    h.advanceClock(1000);
    expect(h.wd.sample()).toBe('none');
    expect(h.wd.strikes()).toBe(0);
  });

  it('reset() forgives a completed recovery', () => {
    const h = harness();
    h.setCurrentTime(1);
    h.advanceClock(1000);
    h.wd.sample();
    for (let i = 0; i < 8; i += 1) {
      h.advanceClock(1000);
      h.wd.sample();
    }
    expect(h.wd.strikes()).toBe(1);
    h.wd.reset();
    expect(h.wd.strikes()).toBe(0);
    h.setCurrentTime(5);
    h.advanceClock(1000);
    expect(h.wd.sample()).toBe('none');
  });
});
