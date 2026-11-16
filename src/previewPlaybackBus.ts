/**
 * One AUDIBLE preview at a time. Every preview keeps PLAYING.
 *
 * The owner, 2026-11-15: "when i try multiple at the same time. if i click to
 * preview 3 videos, maybe the second one that plays only. or the third one. not
 * even the first one. so its inconsistent and should not be."
 *
 * This module used to be a PAUSE bus: opening a preview and every load-complete
 * called `pauseOtherPreviews()`, so the LAST pane to finish loading paused every
 * earlier one. Measured on his own Chrome tab, 3 rows clicked 150 ms apart:
 *
 *   rep1  pane0 rs=4 paused@0.0s  pane1 rs=4 paused@0.0s  pane2 rs=4 playing@1.4s
 *   rep2  pane0 rs=4 playing@0.0s pane1 rs=4 paused@0.0s  pane2 rs=4 paused@0.0s
 *
 * The pause stack in both reps was `autoPauseOtherPreviews` -> the registered
 * callback -> `HTMLVideoElement.pause`. Which pane owned the moving picture
 * depended on which resolve finished last - not on click order - which is
 * exactly the inconsistency he reported.
 *
 * A preview can no longer pause another preview. Each player registers a
 * SILENCE callback (mute; never stop) and audio focus has two owners:
 *
 *   - the preview the user OPENED last (`claimAudioFocus` on mount, and
 *     `claimAudioFocusIfNewest` from a load-complete), so focus follows CLICK
 *     ORDER, never resolve order;
 *   - an explicit user play/unmute (`claimAudioFocus` in the transport
 *     handlers), including a user action during a load.
 *
 * Players that do not own the sound keep playing, muted.
 */
type SilenceFn = () => void;

const listeners = new Set<SilenceFn>();

/** The preview that currently owns the sound. */
let focusOwner: SilenceFn | null = null;
/** When the focus last changed hands. */
let focusClaimedAt = 0;
/** Last user-initiated play/unmute. */
let lastUserUnpauseAt = 0;

/** Test-only reset of the module-level state. */
export function resetPreviewPlaybackBusForTests(): void {
  focusOwner = null;
  focusClaimedAt = 0;
  lastUserUnpauseAt = 0;
  listeners.clear();
}

export function registerPreviewPlayback(silence: SilenceFn): () => void {
  listeners.add(silence);
  return () => {
    listeners.delete(silence);
    if (focusOwner === silence) focusOwner = null;
  };
}

/** Silence every registered preview except `except`. Never pauses one. */
export function silenceOtherPreviews(except?: SilenceFn): void {
  for (const silence of listeners) {
    if (silence !== except) {
      try { silence(); } catch { /* ignore */ }
    }
  }
}

/**
 * Take the sound: this preview is the audible one, every other one goes quiet
 * (and keeps playing). Called when a preview opens and when the user plays or
 * unmutes one.
 */
export function claimAudioFocus(self: SilenceFn): void {
  focusOwner = self;
  focusClaimedAt = Date.now();
  silenceOtherPreviews(self);
}

/** True when `self` is the preview that owns the sound right now. */
export function ownsAudioFocus(self: SilenceFn | null | undefined): boolean {
  return self != null && focusOwner === self;
}

/** Record a user-initiated play/resume/unmute. */
export function noteUserUnpause(): void {
  lastUserUnpauseAt = Date.now();
}

/**
 * A load-complete taking the sound, but only if nothing claimed it later.
 *
 * `openedAt` is when THIS preview started loading. A preview opened after that
 * moment owns the sound; a slow load must never take it back. A user play or
 * unmute after that moment wins too.
 */
export function claimAudioFocusIfNewest(self: SilenceFn, openedAt: number): boolean {
  // `>=` and not `>`: a claim in the same millisecond as this load started IS
  // newer - three clicks 150 ms apart can share a tick, and a slow load must
  // never take the sound back. A load whose preview already owns the sound is
  // not blocked by its own claim either.
  if (focusOwner !== self) {
    if (focusClaimedAt >= openedAt) return false;
    if (lastUserUnpauseAt >= openedAt) return false;
  }
  claimAudioFocus(self);
  return true;
}
