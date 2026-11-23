/**
 * A click owns the sockets until its FIRST FRAME.
 *
 * MEASURED 2026-11-22 (five-channel sweep, 5 explore popups alive): the server
 * answered every `POST /api/preview/session` in 16-125 ms, while the client
 * paid 2 945-10 693 ms and the worst trace read
 *
 *   open→playable=10693ms trace=+5430ms fetch_fail [network ... /api/preview/session]
 *
 * — a browser-side fetch failure 5.4 s in, long after the fixed 2 500 ms
 * window had handed the origin's sockets back to the background waves.
 * The queue, not the server, is the 10 s.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  beginPreviewPriorityWindow,
  previewPriorityActive,
  previewPriorityHeld,
  releasePreviewPriority,
} from './backgroundBudget';

describe('the preview priority window', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // Drain anything a previous test left held.
    while (previewPriorityHeld() > 0) releasePreviewPriority();
  });
  afterEach(() => {
    vi.useRealTimers();
    while (previewPriorityHeld() > 0) releasePreviewPriority();
  });

  it('outlives the 2 500 ms timer while the player has no frame', () => {
    beginPreviewPriorityWindow(2500, { holdUntilReady: true });
    expect(previewPriorityActive()).toBe(true);
    vi.advanceTimersByTime(6000);
    expect(
      previewPriorityActive(),
      'the window expired before the player painted — the segment then queued '
      + 'behind the background waves, which is the 10 s the owner sees',
    ).toBe(true);
  });

  it('gives the sockets back the moment the player paints', () => {
    beginPreviewPriorityWindow(2500, { holdUntilReady: true });
    vi.advanceTimersByTime(6000);
    releasePreviewPriority();
    expect(previewPriorityActive()).toBe(false);
  });

  it('never starves the app when a click never paints', () => {
    beginPreviewPriorityWindow(2500, { holdUntilReady: true });
    vi.advanceTimersByTime(25000);
    expect(
      previewPriorityActive(),
      'a dead URL must not silence the background lanes forever',
    ).toBe(false);
  });
});
