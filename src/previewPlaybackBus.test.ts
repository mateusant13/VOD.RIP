/**
 * A preview can never pause another preview.
 *
 * The owner, 2026-11-15: "when i try multiple at the same time. if i click to
 * preview 3 videos, maybe the second one that plays only. or the third one. not
 * even the first one." Measured on his tab, 3 rows clicked 150 ms apart, the
 * LAST pane to finish loading paused the earlier two (`autoPauseOtherPreviews`
 * -> registered callback -> `HTMLVideoElement.pause`). These tests pin the
 * replacement contract: silence, never stop; audio focus follows the preview
 * the user opened or resumed last.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import {
  claimAudioFocus,
  claimAudioFocusIfNewest,
  noteUserUnpause,
  ownsAudioFocus,
  registerPreviewPlayback,
  resetPreviewPlaybackBusForTests,
  silenceOtherPreviews,
} from './previewPlaybackBus';

describe('previewPlaybackBus audio focus', () => {
  beforeEach(() => {
    resetPreviewPlaybackBusForTests();
  });

  const makePlayer = () => {
    const silence = vi.fn();
    const unregister = registerPreviewPlayback(silence);
    return { silence, unregister };
  };

  it('silences every OTHER preview and never throws', () => {
    const a = makePlayer();
    const b = makePlayer();
    const throwing = () => { throw new Error('boom'); };
    const unreg3 = registerPreviewPlayback(throwing);

    silenceOtherPreviews(a.silence);
    expect(a.silence).not.toHaveBeenCalled();
    expect(b.silence).toHaveBeenCalledTimes(1);

    unreg3();
    a.unregister();
    b.unregister();
  });

  it('gives audio focus to the preview claimed last, in claim order', () => {
    const first = makePlayer();
    const second = makePlayer();
    const third = makePlayer();

    // Three clicks 150 ms apart: each mount claims focus.
    claimAudioFocus(first.silence);
    claimAudioFocus(second.silence);
    claimAudioFocus(third.silence);

    expect(ownsAudioFocus(third.silence)).toBe(true);
    expect(ownsAudioFocus(first.silence)).toBe(false);
    // Each mount silenced the panes that came before it - that is the mute,
    // and none of them was paused. After the third claim the third is the only
    // audible pane.
    expect(first.silence).toHaveBeenCalled();
    expect(second.silence).toHaveBeenCalled();

    first.unregister();
    second.unregister();
    third.unregister();
  });

  it('releases focus when the owning preview unmounts', () => {
    const owner = makePlayer();
    claimAudioFocus(owner.silence);
    expect(ownsAudioFocus(owner.silence)).toBe(true);
    owner.unregister();
    expect(ownsAudioFocus(owner.silence)).toBe(false);
  });

  it('a slow load cannot take the sound back from a preview opened later', () => {
    const slow = makePlayer();
    const newer = makePlayer();

    const loadStartedAt = Date.now();
    // The user clicks a second row while the first is still loading (same tick
    // is the worst case for the ordering comparison).
    claimAudioFocus(newer.silence);
    // The first row finally reaches canplay.
    expect(claimAudioFocusIfNewest(slow.silence, loadStartedAt)).toBe(false);
    expect(ownsAudioFocus(newer.silence)).toBe(true);
    expect(ownsAudioFocus(slow.silence)).toBe(false);

    slow.unregister();
    newer.unregister();
  });

  it('a load-complete claims focus when nothing newer is on screen', () => {
    const only = makePlayer();
    const loadStartedAt = Date.now() - 5_000;
    expect(claimAudioFocusIfNewest(only.silence, loadStartedAt)).toBe(true);
    expect(ownsAudioFocus(only.silence)).toBe(true);
    only.unregister();
  });

  it('a user play while a preview is loading keeps the sound with the user', () => {
    const loading = makePlayer();
    const resumed = makePlayer();

    const loadStartedAt = Date.now() - 3_000;
    noteUserUnpause();
    claimAudioFocus(resumed.silence);
    expect(claimAudioFocusIfNewest(loading.silence, loadStartedAt)).toBe(false);
    expect(ownsAudioFocus(resumed.silence)).toBe(true);

    loading.unregister();
    resumed.unregister();
  });
});
