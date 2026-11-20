/**
 * Pure helpers for the live player (LivePlayerPopup): quality-level filtering
 * (360p–1080p with original hls.js indices, 360p default), seek/time
 * decisions, and the DVR REPLAY archive context (entry-channel slug + newest
 * in-progress VOD). No DOM/hls.js imports so vitest can cover them without
 * mounting a player.
 */

import { buildVodUrl, isPublicVideo } from './channelUtils';
import { edgeAffectsNorth, edgeAffectsWest, widthDeltaFromEdge } from './layoutUtils';
import type { PanelSize, SavedChannel } from './types';
import type { ResizeEdge } from './explorePopupUtils';

export interface LiveLevelLike {
  index: number;
  height: number;
  bitrate?: number;
}

export interface FilteredLiveLevels {
  /** Filtered levels — `index` is the ORIGINAL hls.levels index. */
  levels: LiveLevelLike[];
  /** Original index of the default (360-preferred) level, or -1. */
  defaultIndex: number;
}

export interface FilterLiveLevelsOpts {
  /** Policy allow-list — when set, ONLY these heights may be offered
   *  (e.g. YouTube live: [360] anonymous, [360, 720, 1080] with cookies).
   *  Twitch/Kick live pass no allowHeights — everything ≥360p up to source
   *  (the highest manifest level, which may exceed 1080p) stays offered. */
  allowHeights?: number[];
}

const LIVE_LEVEL_MIN_HEIGHT = 360;
const LIVE_DEFAULT_HEIGHT = 360;

/**
 * DVR REPLAY archive context for the live player popup: the platform slug for
 * the open-channel link and the channel's newest public in-progress VOD
 * (replay source). Derived from the ENTRY's own channel — never the selected
 * channel, since the live button lives on every row and the clicked channel
 * may not be selected.
 */
export function liveArchiveContext(
  channel: SavedChannel | null | undefined,
  platform: string | undefined,
): { channelSlug: string | undefined; vodUrl: string | undefined } {
  const plat = (platform || '').toLowerCase();
  const slug = plat === 'twitch'
    ? channel?.twitchSlug
    : plat === 'kick' ? channel?.kickSlug : channel?.youtubeSlug;
  const newestVod = [...(channel?.vodVideos ?? [])]
    .filter((v) => (v.platform || '').toLowerCase() === plat
      && v.content_kind !== 'clip' && isPublicVideo(v))
    .sort((a, b) => (b.created_at ?? '').localeCompare(a.created_at ?? ''))[0];
  return { channelSlug: slug, vodUrl: newestVod ? buildVodUrl(newestVod) : undefined };
}

/**
 * Filter hls.levels to the policy-allowed set, keeping ORIGINAL indices so
 * hls.currentLevel / hls.loadLevel can be set with them.
 *
 * Default (no allowHeights): 360p up to source — the highest manifest level,
 * which for Twitch/Kick may exceed 1080p.
 *
 * With allowHeights: only the listed tiers are offered (YouTube live: 360/720/
 * 1080, or 360-only when anonymous). When no level matches (manifest lacks the
 * policy tiers, e.g. only 480p), fall back to the lowest level ≥360 so the
 * menu is never empty — the backend clamp still caps the served stream for
 * YouTube sessions.
 */
export function filterLiveLevels(
  levels: LiveLevelLike[],
  opts: FilterLiveLevelsOpts = {},
): FilteredLiveLevels {
  if (!levels.length) return { levels: [], defaultIndex: -1 };
  const allow = opts.allowHeights?.length ? new Set(opts.allowHeights) : null;
  const allowed = allow
    ? levels.filter((l) => l.height >= LIVE_LEVEL_MIN_HEIGHT && allow.has(l.height))
    : levels.filter((l) => l.height >= LIVE_LEVEL_MIN_HEIGHT);
  let source = allowed;
  if (allow && !allowed.length) {
    // Policy tiers absent from the manifest — offer the lowest in-range level
    // (never show anything above the policy set as a fallback).
    const minOk = levels
      .filter((l) => l.height >= LIVE_LEVEL_MIN_HEIGHT)
      .sort((a, b) => a.height - b.height);
    source = minOk.length ? [minOk[0]] : [levels[0]];
  } else if (!allowed.length) {
    source = levels;
  }

  // Default: closest to 360 (exact 360 wins), tie broken by index order.
  let defaultIndex = source[0].index;
  let bestDist = Number.POSITIVE_INFINITY;
  for (const l of source) {
    const dist = Math.abs(l.height - LIVE_DEFAULT_HEIGHT);
    if (dist < bestDist) {
      bestDist = dist;
      defaultIndex = l.index;
    }
  }
  return { levels: source, defaultIndex };
}

/** Minimal structural shape of an hls.js Level for the quality policy —
 *  no hls.js import keeps this module vitest-friendly (same rule as the rest
 *  of the file). */
export interface QualityPolicyLevel {
  height?: number;
  bitrate?: number;
}

/**
 * The owner's preview-size rule (2026-10-20): "o preview é sempre pequeno... pode
 * ser 480p. DE QUALQUER FORMA, assim que o preview de verdade começar, deve ser
 * 1080p" — the small docked player plays the ≤480p ladder and expanding it (or
 * going fullscreen) lands SOURCE.
 *
 * Measured on the VIDEO area, not the panel: the docked chat panel adds its own
 * width, and a 520px video next to a 320px chat must still count as small.
 * A non-positive width means "not measured yet", which is NOT small — an
 * unmeasured player must not be capped by accident.
 */
export const SMALL_PREVIEW_MAX_VIDEO_W = 720;

export function isSmallPreview(videoWidth: number, isFullscreen: boolean): boolean {
  if (isFullscreen) return false;
  if (!(videoWidth > 0)) return false;
  return videoWidth < SMALL_PREVIEW_MAX_VIDEO_W;
}

/**
 * Live quality policy — the FIXED level index for a popup, driven by how many
 * live players are open:
 *
 * single (multi=false) — SOURCE: the level with the highest bitrate (ties →
 * highest height); when no level carries bitrate info, the highest height;
 * when no height info either, index 0.
 *
 * multi (multi=true) — bandwidth cap: the highest level whose height is ≤480
 * (preferred), else the highest ≤360; when no level fits either cap (or no
 * height info exists), the LOWEST bitrate level (safest for bandwidth), with
 * index 0 as the final fallback.
 */
export function qualityLevelForPolicy(levels: QualityPolicyLevel[], multi: boolean): number {
  if (!levels.length) return -1;
  const hasBitrate = levels.some((l) => (l.bitrate ?? 0) > 0);
  const hasHeight = levels.some((l) => (l.height ?? 0) > 0);

  if (!multi) {
    let best = 0;
    for (let i = 1; i < levels.length; i++) {
      const cur = levels[best];
      const cand = levels[i];
      const cb = cand.bitrate ?? 0;
      const bb = cur.bitrate ?? 0;
      const ch = cand.height ?? 0;
      const bh = cur.height ?? 0;
      const better = hasBitrate
        ? cb > bb || (cb === bb && ch > bh)
        : hasHeight ? ch > bh : false;
      if (better) best = i;
    }
    return best;
  }

  for (const cap of [480, 360]) {
    let best = -1;
    let bestHeight = 0;
    for (let i = 0; i < levels.length; i++) {
      const h = levels[i].height ?? 0;
      if (h > 0 && h <= cap && h > bestHeight) {
        bestHeight = h;
        best = i;
      }
    }
    if (best >= 0) return best;
  }
  // No height info (or nothing fits the caps — e.g. a 1080-only manifest):
  // lowest bitrate is the safest multi-player pick.
  if (hasBitrate) {
    let best = 0;
    for (let i = 1; i < levels.length; i++) {
      if ((levels[i].bitrate ?? 0) < (levels[best].bitrate ?? 0)) best = i;
    }
    return best;
  }
  return 0;
}

export interface ReplaySeekDecision {
  /** True when the target is inside the current snapshot — native seek. */
  inSnapshot: boolean;
}

/**
 * Map the player's currentTime to broadcast-relative seconds for the live
 * timestamp display. The live HLS timeline is a moving window (or an
 * Infinity-duration remap), so its origin is not the broadcast start; the
 * archive duration is. Because the live edge corresponds to the archive edge,
 * `current ≈ total − (edge − currentTime)` regardless of the timeline origin:
 * at the edge it equals the archive duration and it ticks 1:1 with playback.
 * Falls back to the raw player time when either side is unknown.
 */
export function liveBroadcastPositionSec(
  archiveDurationSec: number,
  liveEdgeSec: number,
  currentTimeSec: number,
): number {
  if (!(archiveDurationSec > 0) || !(liveEdgeSec > 0)) {
    return Math.max(0, currentTimeSec);
  }
  return Math.max(0, archiveDurationSec - Math.max(0, liveEdgeSec - currentTimeSec));
}

/**
 * Decide how a REPLAY-mode rail drag should behave:
 * - inside the current ENDLIST snapshot (target < duration) → native seek;
 * - at/past the snapshot edge → re-snapshot (fresh cache-busted playlist that
 *   includes segments appended since the last snapshot) and startLoad there.
 */
/**
 * Sum EXTINF durations in a (replay snapshot) playlist — the archive's
 * current length in seconds. 0 when the text has no EXTINF lines.
 */
export function parsePlaylistTotalSec(m3u8: string): number {
  let total = 0;
  for (const m of m3u8.matchAll(/#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)/g)) {
    total += parseFloat(m[1]);
  }
  return total;
}

export function replaySeekTarget(
  targetSec: number,
  snapshotDurationSec: number,
): ReplaySeekDecision {
  const finite = Number.isFinite(snapshotDurationSec) && snapshotDurationSec > 0;
  return { inSnapshot: finite && targetSec <= snapshotDurationSec - 0.5 };
}

/**
 * Concurrent live-player cap: append *next* unless *items* already holds
 * *max* entries. With a *keyOf* extractor the same key is deduped FIRST —
 * the existing item is returned so the caller can focus it instead of
 * spawning a duplicate popup + backend session. Returns the new list (or the
 * unchanged one when blocked/deduped).
 */
export function appendLivePopup<T>(
  items: T[],
  next: T,
  max: number,
  keyOf?: (item: T) => string,
): { items: T[]; blocked: boolean; existing?: T } {
  if (keyOf) {
    const key = keyOf(next);
    const existing = items.find((it) => keyOf(it) === key);
    if (existing) return { items, blocked: false, existing };
  }
  if (items.length >= max) return { items, blocked: true };
  return { items: [...items, next], blocked: false };
}

// ---------------------------------------------------------------------------
// Aspect-locked popup resize
// ---------------------------------------------------------------------------

export interface LivePanelAspectClamp {
  minW: number;
  minH: number;
  maxW: number;
  maxH: number;
}

/**
 * Aspect-locked size for the live player popup during a resize drag.
 *
 * The popup is a flex column (fixed header + video area), and the live chat
 * panel may dock right of the video, shrinking its width. For the video to
 * fill its area with NO letterboxing the VIDEO AREA must keep the stream's
 * aspect: (h − headerH) = (w − chatW) / aspect. `startPanelResizeDrag`
 * hands us the raw (already edge-calc'd, generically clamped) size — we
 * reconstruct the pointer deltas from it, re-derive the width via
 * `widthDeltaFromEdge` (the same math the main preview uses), then derive
 * the height from the width. When the height hits a clamp the width is
 * re-derived from it (two-way lock), so growing the panel grows it exactly
 * like the video and shrinking behaves consistently.
 */
export function livePanelSizeFromAspect(
  edge: ResizeEdge,
  startSize: PanelSize,
  current: PanelSize,
  aspect: number,
  headerH: number,
  chatW: number,
  clamp: LivePanelAspectClamp,
): PanelSize {
  // `current` came from calcPanelSizeFromEdge, which INVERTS the pointer
  // delta on west/north edges (w = startW − dx, h = startH − dy). Recover
  // the raw pointer deltas so widthDeltaFromEdge sees the same sign
  // convention the main preview's resize path uses.
  const rawDx = edgeAffectsWest(edge) ? startSize.w - current.w : current.w - startSize.w;
  const rawDy = edgeAffectsNorth(edge) ? startSize.h - current.h : current.h - startSize.h;
  const deltaW = widthDeltaFromEdge(edge, rawDx, rawDy, Math.max(0.01, aspect));
  let w = startSize.w + deltaW;
  w = Math.min(clamp.maxW, Math.max(clamp.minW, w));

  let h = headerH + Math.max(0, w - chatW) / Math.max(0.01, aspect);
  h = Math.round(h);
  if (h > clamp.maxH) {
    h = clamp.maxH;
    w = Math.round(chatW + (clamp.maxH - headerH) * Math.max(0.01, aspect));
    w = Math.min(clamp.maxW, Math.max(clamp.minW, w));
  } else if (h < clamp.minH) {
    h = clamp.minH;
    w = Math.round(chatW + (clamp.minH - headerH) * Math.max(0.01, aspect));
    w = Math.min(clamp.maxW, Math.max(clamp.minW, w));
  }
  return { w, h };
}

/**
 * Live chat room slug from the entry URL (twitch.tv/<login>,
 * kick.com/<slug>, youtube.com/@handle) — falls back to the platform slug
 * the archive context resolved. Used to open the per-viewer chat stream.
 *
 * Live entries carry the playback HLS master (e.g.
 * usher.ttvnw.net/api/channel/hls/<login>.m3u8) instead of the channel page,
 * so path[0] would be junk ("api") — extract the <login> from the m3u8
 * filename for Twitch media hosts instead. Non-page, non-Twitch-master URLs
 * yield undefined so callers fall back to the archive-context slug.
 */
export function liveChatSlugFromUrl(url: string, platform: string | undefined): string | undefined {
  try {
    const u = new URL(url);
    const host = u.hostname.toLowerCase();
    const path = u.pathname.split('/').filter(Boolean);
    const plat = (platform || '').toLowerCase();

    // Twitch — channel page (twitch.tv/<login>) or HLS master
    // (usher/cdn.ttvnw.net/api/channel/hls/<login>.m3u8). The live entry URL
    // is the playback master, NOT the page — path[0] there is "api" junk.
    if (plat === 'twitch' || host.includes('twitch.tv') || host.includes('ttvnw.net')) {
      if (host.includes('ttvnw.net')) {
        const file = path[path.length - 1] ?? '';
        const login = file.replace(/\.m3u8(\.vtt)?$/i, '');
        // Generic segment/playlist names (index-dvr/chunked/…) are NOT logins —
        // return undefined so callers fall back to the archive-context slug.
        if (/^(index|chunked|master|playlist|media)(-|\.|$)/i.test(login)) return undefined;
        return login || undefined;
      }
      return path[0] || undefined;
    }
    if (plat === 'kick' || host.includes('kick.com')) {
      if (host.includes('kick.com')) return path[0] || undefined;
      return undefined; // Kick CDN playback master — no slug in the URL.
    }
    if (plat === 'youtube' || host.includes('youtube.com') || host === 'youtu.be') {
      if (host.includes('youtube.com') || host === 'youtu.be') return path[0] || undefined;
      return undefined; // googlevideo manifest — no handle in the URL.
    }
    return path[0] || undefined;
  } catch {
    return undefined;
  }
}

// ---------------------------------------------------------------------------
// LIVE LATENCY — how far behind the broadcast are we, in REAL seconds?
//
// Owner (2026-11-15): "the 'live' button to go in real time ... does not send me
// to real time. if i compare with twitch, its like 20 seconds or more behind"
// and "the 'buffering' of the livestreams should never delay the livestream for
// more then 5 seconds. we should know the exact time that is the real time, and
// how much we are behind. and we should know our acceptable limit."
//
// MEASURED (tmp/probe-live-latency.mjs, 60 s of real playback, 2026-11-15):
//
//   platform  TARGETDURATION  shipped targetLatency  true delay p50  playlist edgeAge p50
//   Twitch    6 s             18 s                  19.17 s         3.38 s
//   Kick      6 s (4.17 s seg) 18 s                 20.10 s         5.54 s
//   YouTube   2 s              6 s                  16.33 s         7.30 s
//
// WHY `liveSyncDurationCount: 3` IS THE BUG, NOT THE CUSHION: the count
// multiplies the PLAYLIST's TARGETDURATION, and Twitch/Kick publish 6 s target
// durations. Three of those is 18 s of delay before any catch-up logic runs —
// the owner's "20 seconds". A count can only ever land on 6/12/18 s there, so a
// 5 s ceiling CANNOT be expressed with it: the config has to be the DURATION
// form, and the playhead has to be MOVED rather than nudged by playbackRate
// (1.1x recovers ~0.1 s per second, i.e. 130 s to close 13 s of drift).
//
// IS 5 s REACHABLE? Yes, and the protocol floor says so: the raw Kick CDN
// playlist's newest segment was 0.70 s old when fetched directly, so the media
// exists; `edgeAge` through this proxy measured 3.4-7.3 s and `trueDelay` can
// never be smaller than it. 5 s therefore sits just above the floor for
// Twitch/Kick. YouTube's proxy `edgeAge` p50 was 7.3 s with p95 4.77 s of
// staleness variation, so 5 s is NOT reachable there without LL-HLS parts
// (`lowLatencyMode` is deliberately off — proxy + parts stalled playback), and
// the governor simply hits the floor it can and reports it.
// ---------------------------------------------------------------------------

/** The delay ceiling this player holds, in seconds of real broadcast time. */
export const LIVE_DELAY_CEILING_SEC = 5;

/** A correction costs a buffer refill (measured: 25 snaps in 60 s → 26
 *  `waiting` events, 9 235 ms of stalls). So correct only once the playhead is
 *  past the ceiling by this margin — a small overshoot is cheaper than a refill
 *  loop, and 1.1x catch-up absorbs the rest. */
export const LIVE_DELAY_CORRECT_MARGIN_SEC = 1.5;

/** Minimum spacing between corrections, so a jittery anchor cannot turn the
 *  governor into a seek loop. 1.5 s, not 10 s: a correction now moves at most
 *  one LIVE_DELAY_STEP_MAX_SEC and therefore does not drop the buffer, so the
 *  spacing that protected a refill is no longer needed — and at 10 s the delay
 *  had time to climb back between corrections. */
export const LIVE_DELAY_CORRECT_MIN_GAP_MS = 1_500;

/** How far the governor may jump forward PER CORRECTION.
 *
 *  MEASURED 2026-11-15, this is the difference between two designs:
 *  - big jumps (`currentTime + over`, 5 corrections in 45 s): 12-13 `waiting`
 *    events, 17.8-20.3 s of stalls, delayTrue p50 7.4 s;
 *  - small steps (the `--floor` arm, which nudged to the seekable end every
 *    400 ms): 0 stalls, delayTrue p50 4.8-5.7 s.
 *  A large forward seek drops the whole buffered range and pays a refill; a
 *  ~1 s step stays inside it. So the governor steps, and steps often. */
export const LIVE_DELAY_STEP_MAX_SEC = 1;

/**
 * FORWARD BUFFER the playhead must keep between itself and the live edge, in
 * seconds of media. A stall is strictly worse than 2 s of extra delay, and this
 * is the number that decides between them.
 *
 * MEASURED 2026-11-20 (owner's defect, 75 s, `tmp/probe-live-stall.mjs` against
 * :7897 on KAICENAT): 7 `waiting` events, 6 of them with a DRY playhead
 * (buffered-ahead 0.25 / 0.10 / 0.10 / 0.03 / 0.08 s), forward buffer p50
 * 1.99 s = exactly ONE 2 s segment, `fromEdge` p50 3.84 s, and `playbackRate`
 * pinned at 1.1 for the catch-up. The playhead sat on the last buffered
 * segment, so every segment boundary — and every fetch that took longer than
 * the ~2 s it had — painted the buffering overlay.
 *
 * 4 s is one full segment (2 s measured) plus the worst measured refill
 * (waiting → canplay 1.58 s / 1.92 s in the same trace) plus the ~0.5 s the
 * playlist refresh itself costs. Below that, a single slow segment ends on a
 * dry playhead; above it, the delay grows with nothing gained.
 */
export const LIVE_DELAY_BUFFER_RESERVE_SEC = 4;

/** HUD refresh cadence — the owner asked to SEE how far behind he is. */
export const LIVE_DELAY_HUD_MS = 1_000;

export interface LiveDelaySample {
  /** hls.js `latestLevelDetails.edge`: timeline position of the last segment end. */
  edge: number | null;
  /** hls.js `latestLevelDetails.age`: seconds since that playlist was fetched. */
  age: number | null;
  /** Frag `(start, programDateTime, duration)` anchors. `pdt - pos` is constant
   *  across a live session, so one anchor maps the whole timeline to wall time. */
  anchors: { pos: number; pdt: number; dur?: number }[];
  /** The media element's currentTime. */
  currentTime: number;
  /** `Date.now()` in ms. */
  nowMs: number;
}

export interface LiveDelay {
  /** Real seconds between the broadcast and the frame on screen — what the
   *  owner means by "how much we are behind". null without a PDT anchor. */
  trueDelaySec: number | null;
  /** `(edge + age) - currentTime`: the player-side distance from the projected
   *  edge. Defined even without PDT; this is the number hls.js optimises. */
  playerDelaySec: number | null;
  /** Wall-clock epoch (seconds) of the projected live edge — "the exact time
   *  that is the real time". */
  liveEdgeEpochSec: number | null;
  /** Wall-clock epoch (seconds) of the picture currently on screen. */
  playheadEpochSec: number | null;
  /** Wall-clock epoch (seconds) at which the NEWEST PUBLISHED segment ends.
   *  The protocol floor: no player can show anything younger. */
  newestPublishedEpochSec: number | null;
  /** `nowMs` minus `newestPublishedEpochSec` — how stale the playlist is. */
  edgeAgeSec: number | null;
}

const isFiniteNum = (v: number | null | undefined): v is number =>
  typeof v === 'number' && Number.isFinite(v);

/** Wall-clock epoch of a timeline position, from the nearest frag PDT anchor.
 *  A position past the newest anchor still maps correctly (`pdt - pos` is
 *  constant), which is what lets the projected edge be dated at all. */
export function playheadEpochSec(
  anchors: { pos: number; pdt: number }[],
  currentTime: number,
): number | null {
  if (!anchors.length || !Number.isFinite(currentTime)) return null;
  let best = anchors[0];
  let bestDist = Math.abs(best.pos - currentTime);
  for (const a of anchors) {
    const d = Math.abs(a.pos - currentTime);
    if (d < bestDist) { best = a; bestDist = d; }
  }
  return best.pdt + (currentTime - best.pos);
}

/** Every live-delay instrument in one place. */
export function liveDelay(sample: LiveDelaySample): LiveDelay {
  const { edge, age, anchors, currentTime, nowMs } = sample;
  const nowSec = nowMs / 1000;
  const playerDelaySec = isFiniteNum(edge) && isFiniteNum(age) && Number.isFinite(currentTime)
    ? Math.max(0, edge + age - currentTime)
    : null;
  const playheadEpoch = playheadEpochSec(anchors, currentTime);
  // The anchor map is linear, so the playhead's timeline distance from the
  // edge dates the edge in wall time.
  const liveEdgeEpochSec = playheadEpoch != null && playerDelaySec != null
    ? playheadEpoch + playerDelaySec
    : null;
  let newestPublishedEpochSec: number | null = null;
  for (const a of anchors) {
    if (!isFiniteNum(a.pdt)) continue;
    // Segment END when the anchor carries its duration, else its start.
    const end = a.pdt + (isFiniteNum(a.dur) ? a.dur : 0);
    if (newestPublishedEpochSec == null || end > newestPublishedEpochSec) {
      newestPublishedEpochSec = end;
    }
  }
  return {
    trueDelaySec: playheadEpoch != null ? Math.max(0, nowSec - playheadEpoch) : null,
    playerDelaySec,
    liveEdgeEpochSec,
    playheadEpochSec: playheadEpoch,
    newestPublishedEpochSec,
    edgeAgeSec: newestPublishedEpochSec != null
      ? Math.max(0, nowSec - newestPublishedEpochSec)
      : null,
  };
}

/** Where to seek a playhead of *currentTime* so its REAL delay becomes
 *  `ceilingSec`. Closed-loop on purpose: `trueDelay` is measured, not derived
 *  from the timeline, because the measured runs showed `trueDelay` and
 *  `playerDelay` disagree by several seconds (YouTube: 16.33 s vs 11.2 s).
 *  Clamped into what is actually seekable. */
export function liveCeilingSeekTarget(opts: {
  currentTime: number;
  trueDelaySec: number;
  ceilingSec: number;
  seekableEnd: number | null;
  headroomSec?: number;
  /** The protocol floor (measured `edgeAge`). Aiming below it is unattainable,
   *  so the target is clamped to it — see shouldCorrectLiveDelay. */
  edgeAgeSec?: number | null;
}): number {
  const { currentTime, trueDelaySec, ceilingSec, seekableEnd } = opts;
  const headroomSec = opts.headroomSec ?? 0.75;
  // `+1` matches shouldCorrectLiveDelay: aiming EXACTLY at the floor leaves no
  // room for the playlist's next-second staleness, so the governor would re-arm
  // on the very next tick.
  const floor = isFiniteNum(opts.edgeAgeSec) ? opts.edgeAgeSec + 1 : 0;
  const aim = Math.max(ceilingSec, floor);
  // Land `headroom` BELOW the aim so playback drift does not immediately
  // re-arm the governor.
  //
  // TWO-TIER, both tiers measured 2026-11-15:
  //  - steady-state drift: step at most LIVE_DELAY_STEP_MAX_SEC per call. A big
  //    jump drops the buffered range (5 jumps → 12-13 `waiting` events,
  //    17.8-20.3 s of stalls) while ~1 s steps cost zero.
  //  - a LONG way behind (initial catch-up after the playlist lands, or a long
  //    stall): step-by-step is the wrong tool — at 1 s per 1.5 s it takes
  //    minutes to close 60 s, and the p95 delay then sits at ~29 s for the whole
  //    measurement window. One jump is right there: `over > 10` moves directly
  //    inside the step band, and the next call is a cheap step again.
  let target = currentTime + (trueDelaySec - aim) + headroomSec;
  if (trueDelaySec - aim <= LIVE_DELAY_STEP_MAX_SEC * 10) {
    target = Math.min(target, currentTime + LIVE_DELAY_STEP_MAX_SEC);
  }
  if (isFiniteNum(seekableEnd)) target = Math.min(target, seekableEnd - 0.1);
  return Math.max(0, target);
}

/** Should the governor correct right now? Pure decision, so the policy is
 *  testable without a media element.
/** Media buffered AHEAD of the playhead: the end of the buffered range that
 *  contains it, minus `currentTime`. 0 when the playhead sits in a hole, which
 *  is exactly the "dry playhead" state the governor must refuse to catch up in.
 *  `null` when nothing is buffered at all (no measurement yet).
 *
 *  Meant to be fed straight from `HTMLMediaElement.buffered`, but kept pure so
 *  the rule is testable without a media element. */
export function forwardBufferAheadSec(
  ranges: { start: number; end: number }[] | null | undefined,
  currentTime: number,
): number | null {
  if (!ranges || !ranges.length || !Number.isFinite(currentTime)) return null;
  let end = -Infinity;
  for (const r of ranges) {
    if (!Number.isFinite(r.start) || !Number.isFinite(r.end)) continue;
    // A tenth of a second of slack: `currentTime` lands a hair outside a range
    // after a seek, and that is not a hole.
    if (r.start - 0.1 <= currentTime && currentTime <= r.end + 0.1) end = Math.max(end, r.end);
  }
  if (!Number.isFinite(end)) return 0;
  return Math.max(0, end - currentTime);
}

 *
 *  `edgeAgeSec` is the PROTOCOL FLOOR and is not optional in the decision:
 *  MEASURED 2026-11-15 with the playhead pinned at the seekable end
 *  (tmp/probe-live-latency.mjs —floor), the best achievable true delay equals
 *  how stale the newest published segment is: p50 5.35 s Kick, 4.54 s Twitch,
 *  6.61 s YouTube. A governor that compares trueDelay against a flat ceiling
 *  would seek to the end forever on Kick/YouTube and never satisfy it, turning
 *  the ceiling into a stall loop. So the effective target is
 *  `max(ceiling, edgeAge + 1)`: as close to 5 s as the pipeline physically
 *  allows, and no closer than it can honour. */
export function shouldCorrectLiveDelay(opts: {
  trueDelaySec: number | null;
  ceilingSec: number;
  marginSec: number;
  msSinceLastCorrection: number;
  minGapMs: number;
  edgeAgeSec?: number | null;
}): boolean {
  const { trueDelaySec, ceilingSec, marginSec, msSinceLastCorrection, minGapMs, edgeAgeSec } = opts;
  if (!isFiniteNum(trueDelaySec)) return false;
  if (msSinceLastCorrection < minGapMs) return false;
  const floor = isFiniteNum(edgeAgeSec) ? edgeAgeSec + 1 : 0;
  const target = Math.max(ceilingSec, floor);
  return trueDelaySec > target + marginSec;
}

/** The delay the governor can actually reach: the ceiling, raised to the
 *  protocol floor (`edgeAge` = how stale the playlist itself is) plus the
 *  forward buffer the player must hold to never land on a dry playhead.
 *
 *  MEASURED 2026-11-19 on a fresh JYNXZI open: `edgeAge 4.66 s`, playhead
 *  1.70 s behind the published edge → 6.36 s real delay. A HUD that called
 *  that a 5 s miss (amber) was blaming the player for the source's hold-back.
 *
 *  MEASURED 2026-11-20 (the owner's "in 1 second it started buffering"): aiming
 *  at `edgeAge + 1` put the playhead `fromEdge` 0.09-3.8 s with a p50 forward
 *  buffer of 1.99 s — one segment — so every segment boundary was a `waiting`
 *  with buffered-ahead ≈ 0. The reserve (LIVE_DELAY_BUFFER_RESERVE_SEC) is what
 *  makes steady-state playback stall-free; the `+1` that used to stand in for it
 *  only covered the next publish, not the next FETCH. */
export function liveDelayAimSec(
  ceilingSec: number,
  edgeAgeSec?: number | null,
  reserveSec: number = LIVE_DELAY_BUFFER_RESERVE_SEC,
): number {
  const floor = isFiniteNum(edgeAgeSec) ? edgeAgeSec + reserveSec : 0;
  return Math.max(ceilingSec, floor);
}

/** HUD label next to the live badge. The number IS the seconds behind the
 *  broadcast, and the label says so, so no reader has to infer it from a bare
 *  `7.9s (5s max)`: `6.3s behind`, and only when the reachable aim is actually
 *  missed does it append what we aim at: `12.4s behind (aim 6s)`. */
export function liveDelayLabel(
  delaySec: number | null,
  ceilingSec: number,
  edgeAgeSec?: number | null,
): string {
  if (!isFiniteNum(delaySec)) return '';
  const shown = `${delaySec.toFixed(1)}s behind`;
  const aim = liveDelayAimSec(ceilingSec, edgeAgeSec);
  return delaySec <= aim ? shown : `${shown} (aim ${Math.round(aim)}s)`;
}

