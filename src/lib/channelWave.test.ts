import { describe, expect, it } from 'vitest';
import { createChannelWave, CHANNEL_WAVE_MIN_START_INTERVAL_MS, type ChannelWaveOptions } from './channelWave';

let now = 0;
const testClock = (): NonNullable<ChannelWaveOptions['clock']> => ({
  now: () => now,
  // The injected clock supplies the time; the timer only yields the microtask
  // queue, so no arm pays a real interval.
  set: ((fn: () => void, _ms: number) => window.setTimeout(fn, 0)) as unknown as (fn: () => void, ms: number) => number,
  clear: ((id: number) => window.clearTimeout(id)) as unknown as (id: number) => void,
});

// `Promise.withResolvers` is ES2024 and this project's lib target predates it.
const defer = () => {
  let resolve!: () => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  promise.catch(() => {}); // the abort arm rejects on purpose
  return { promise, resolve, reject };
};

describe('channel wave scheduler', () => {
  it('never starts faster than the declared interval, and keeps order', async () => {
    now = 0;
    const order: number[] = [];
    const wave = createChannelWave({ perChannelIntervalMs: 0, clock: testClock() });
    const tasks = Array.from({ length: 6 }, (_, i) => ({
      channelId: 'c' + i,
      run: async () => { order.push(i); },
    }));
    wave.start(tasks, 2);
    await Promise.resolve();
    for (let i = 0; i < 7; i += 1) {
      now += CHANNEL_WAVE_MIN_START_INTERVAL_MS;
      await new Promise((r) => setTimeout(r, 0));
    }
    expect(wave.dispatched()).toBe(6);
    expect(order).toEqual([0, 1, 2, 3, 4, 5]);
  });

  it('requeues an aborted task instead of losing it', async () => {
    now = 0;
    const runs: Array<ReturnType<typeof defer>> = [];
    const ran: string[] = [];
    const wave = createChannelWave({ perChannelIntervalMs: 0, clock: testClock() });
    wave.start([{
      channelId: 'c',
      run: (signal) => {
        ran.push('start');
        const d = defer();
        runs.push(d);
        signal.addEventListener('abort', () => d.reject(new DOMException('aborted', 'AbortError')));
        return d.promise;
      },
    }]);
    await Promise.resolve();
    expect(ran).toEqual(['start']);
    wave.abortInFlight();
    // The requeue rides a promise chain, so the queue is only observable after
    // the abort's rejection has settled: wait for it with a bounded poll instead
    // of guessing a tick count (the previous fixed 4-tick wait read `pending=0`
    // because the chain had not settled yet).
    for (let i = 0; i < 50 && wave.pending() === 0 && wave.inFlight() > 0; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    expect({ pending: wave.pending(), inFlight: wave.inFlight() }).toEqual({
      pending: 1,
      inFlight: 0,
    });
    now += CHANNEL_WAVE_MIN_START_INTERVAL_MS;
    await new Promise((r) => setTimeout(r, 0));
    expect(ran).toEqual(['start', 'start']);
    runs.at(-1)?.resolve();
  });

  it('hold parks the wave and resume completes it', async () => {
    now = 0;
    let held = false;
    const ran: number[] = [];
    const wave = createChannelWave({ held: () => held, perChannelIntervalMs: 0, clock: testClock() });
    wave.start(Array.from({ length: 3 }, (_, i) => ({ channelId: 'c' + i, run: async () => { ran.push(i); } })));
    await Promise.resolve();
    held = true;
    now += 3_000;
    await new Promise((r) => setTimeout(r, 0));
    expect(ran).toEqual([0]); // the first start happened before the hold
    held = false;
    for (let i = 0; i < 4; i += 1) {
      now += CHANNEL_WAVE_MIN_START_INTERVAL_MS;
      await new Promise((r) => setTimeout(r, 0));
    }
    expect(ran).toEqual([0, 1, 2]);
    expect(wave.pending()).toBe(0);
  });
});
