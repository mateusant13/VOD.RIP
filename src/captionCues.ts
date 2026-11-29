/**
 * Pure caption timing/reveal helpers, shared by the live player and the
 * YouTube VOD preview. No React, no wall-clock, no platform state: callers
 * supply a clock epoch (live PDT-anchored wall time or video.currentTime).
 * Extracted from LivePlayerPopup with its behaviour byte-for-byte.
 */

/** One live-caption block: the wall-clock window in epoch seconds (PDT-
 *  anchored from the media playlist) + the backend's pipeline latency (wall
 *  ms since the window's audio completed; absent without a PDT anchor).
 *  `words` (broadcast-relative seconds) is an optional cue refinement from
 *  the server's in-memory ring; a cached/replayed block may omit it. */
export interface CaptionBlock {
  text: string;
  start: number;
  end: number;
  latencyMs?: number;
  /** Backend may use the snake_case wire name. */
  latency_ms?: number;
  words?: [number, number, string][];
}

/** A revealed cue: wall-epoch window + word-level anchors for the overlay. */
export interface CaptionWordCue { start: number; end: number; text: string }
export interface CaptionCue {
  key: string;
  start: number;
  end: number;
  text: string;
  words: CaptionWordCue[];
}

/**
 * Nemotron-style reveal (owner brief 2026-11-24): the ASR text is backdated
 * to when the audio was spoken — `late_s = clamp(now − tap_time, 0..3s)` —
 * and the reveal clock is the VIDEO clock, never the arrival time. Backend
 * windows already date the AUDIO, so the latency only shifts the no-PDT
 * fallback calibration; it is capped at 3 s so a slow pipeline cannot
 * paint text the viewer has not heard yet.
 */
export const CAPTION_BACKDATE_MAX_SEC = 3;
/** A shown cue is held briefly past its window before it disappears. */
export const CAPTION_EXIT_SEC = 0.45;
/** Interpolated word spacing (Sotto/Nemotron): min gap, max drift, 8 s
 *  sentence boundary, newest three rows (two + one rollup). */
export const CAPTION_WORD_GAP_SEC = 0.24;
export const CAPTION_WORD_MAX_LAG_SEC = 0.36;
export const CAPTION_SENTENCE_GAP_SEC = 8;
export const CAPTION_MAX_LINES = 3;

export function captionLatencySec(block: CaptionBlock): number {
  const raw = block.latencyMs ?? block.latency_ms;
  return typeof raw === 'number' && Number.isFinite(raw) ? Math.min(CAPTION_BACKDATE_MAX_SEC, Math.max(0, raw / 1000)) : 0;
}

/**
 * Word anchors for one block. The backend's `words` are broadcast-relative
 * seconds with `block.start == wall(first word t0)`, so the mapping is a pure
 * shift by the first word's t0. Without words (older/cached blocks) the text
 * is split proportionally across the window — same shape, no invented model
 * token timings. Word starts are kept monotonic with the 0.24 s gap and the
 * 0.36 s max lag of the interpolation used when no word times exist.
 */
export function captionWordCues(block: CaptionBlock): CaptionWordCue[] {
  const span = Math.max(0, block.end - block.start);
  const raw = Array.isArray(block.words)
    ? block.words.filter((w) => Array.isArray(w) && w.length >= 3
      && Number.isFinite(w[0]) && Number.isFinite(w[1]) && typeof w[2] === 'string')
    : [];
  const first = raw.length > 0 ? raw[0][0] : 0;
  const items = raw.length > 0
    ? raw.map((w) => ({ start: block.start + (w[0] - first), end: block.start + (w[1] - first), text: w[2] }))
    : block.text.trim().split(/\s+/).filter(Boolean).map((word, i, all) => ({
      start: block.start + span * i / all.length,
      end: block.start + span * (i + 1) / all.length,
      text: word,
    }));
  const out: CaptionWordCue[] = [];
  let prev = Number.NaN;
  const cap = block.end + CAPTION_EXIT_SEC;
  for (const it of items) {
    let start = it.start;
    if (Number.isFinite(prev)) {
      start = Math.max(start, prev + CAPTION_WORD_GAP_SEC);
      start = Math.min(start, prev + CAPTION_WORD_MAX_LAG_SEC);
    }
    start = Math.min(start, cap);
    const end = Math.min(Math.max(it.end, start + 0.01), cap);
    out.push({ start, end, text: it.text });
    prev = start;
  }
  return out;
}

export function captionCueOf(block: CaptionBlock): CaptionCue {
  return {
    key: `${block.start}:${block.end}`,
    start: block.start,
    end: block.end,
    text: block.text,
    words: captionWordCues(block),
  };
}

/** Reveal only the words whose audio time the video clock has reached. */
export function captionRevealedText(cue: CaptionCue, epoch: number): string {
  if (cue.words.length === 0) return cue.text;
  const shown = cue.words.filter((w) => w.start <= epoch);
  if (shown.length === cue.words.length) return cue.text;
  return shown.map((w) => w.text).join(' ');
}

/** Hold a cue through `end + EXIT_S`; never show a future cue. */
export function captionVisibleLines(lines: CaptionCue[], epoch: number): string[] {
  const visible = lines.filter((l) => l.start <= epoch && l.end + CAPTION_EXIT_SEC >= epoch);
  const newest = visible.length - 1;
  return visible.slice(-CAPTION_MAX_LINES).map((l, i) => (
    i + Math.max(0, visible.length - CAPTION_MAX_LINES) === newest
      ? captionRevealedText(l, epoch)
      : l.text
  ));
}

/** Append due cues, dropping the old rollup at a sentence gap. */
export function captionMergeLines(prev: CaptionCue[], due: CaptionCue[]): CaptionCue[] {
  let lines = prev;
  for (const cue of due) {
    const last = lines[lines.length - 1];
    if (last && cue.start - last.end > CAPTION_SENTENCE_GAP_SEC) lines = [];
    if (lines.some((l) => l.key === cue.key)) continue;
    lines = [...lines, cue].slice(-CAPTION_MAX_LINES);
  }
  return lines;
}
