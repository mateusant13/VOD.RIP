/**
 * Pure helpers for the live player (LivePlayerPopup): quality-level filtering
 * (360p–1080p with original hls.js indices, 360p default), seek/time
 * decisions, and the DVR REPLAY archive context (entry-channel slug + newest
 * in-progress VOD). No DOM/hls.js imports so vitest can cover them without
 * mounting a player.
 */

import { buildVodUrl, isPublicVideo } from './channelUtils';
import { LIVE_PANEL_MIN_W, edgeAffectsNorth, edgeAffectsWest, widthDeltaFromEdge } from './layoutUtils';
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
 * Chat-only → watching re-fit (owner report 2026-11-24): a chat-only popup
 * opens portrait (its whole body is chat). Arming playback must GIVE THE VIDEO
 * A STAGE — keep the chat-only width and the transport buttons wrap into a
 * vertical stack at the bottom-left of a narrow column. The docked chat panel
 * takes its own width, so the box grows by that plus a real video width, and
 * the height comes back from the aspect lock (header + video/aspect).
 *
 * Pure: the popup passes the current geometry, viewport-derived clamp and the
 * measured header/aspect, so the decision is testable without mounting a
 * player. `watchVideoW` is the video width a started stream gets (480 in the
 * popup); on a small viewport the clamp wins and the transport switches to
 * compact instead of stacking.
 */
export function liveWatchPanelSizeFromChatOnly(
  chatOnlySize: PanelSize,
  viewport: { w: number; h: number },
  aspect: number,
  headerH: number,
  chatW: number,
  clamp: LivePanelAspectClamp,
  watchVideoW = 480,
): PanelSize {
  const maxW = Math.max(clamp.minW, Math.min(clamp.maxW, viewport.w - 32));
  const maxH = Math.max(clamp.minH, Math.min(clamp.maxH, viewport.h - 32));
  // A chat-only window that has already been manually resized starts from its
  // own width, but NEVER below a usable video stage.
  const videoW = Math.max(watchVideoW, Math.min(maxW - chatW, chatOnlySize.w - chatW));
  const w = Math.round(Math.min(maxW, Math.max(clamp.minW, videoW + chatW)));
  // Height comes from the STAGE the clamp actually left (`w - chatW`), never
  // from the pre-clamp `videoW`: on a narrow viewport the box stops at maxW
  // and a height derived from the 480px wish left a letterboxed strip.
  const stageW = Math.max(0, w - chatW);
  const h = Math.round(Math.min(maxH, Math.max(clamp.minH, headerH + stageW / Math.max(0.01, aspect))));
  return { w, h };
}

/**
 * Can the chat DOCK beside the video instead of covering it?
 *
 * Owner report 2026-11-24 (485x802 screenshot): a narrow window armed from a
 * chat-only popup kept the 260 px dock, so a 380 px box gave the video a
 * 120 px column with the loading label wrapped across it. The dock is a
 * COLUMN only while the viewport can still leave the video a usable stage
 * (`LIVE_PANEL_MIN_W`); below that the chat is an overlay over the stage,
 * exactly like the main preview's chat panel, and the popup never widens for
 * it.
 *
 * Pure so the popup, its tests and the e2e arm agree on one number.
 */
export function liveChatDockFits(
  viewportW: number,
  chatW: number,
  clamp: LivePanelAspectClamp,
  minVideoW = LIVE_PANEL_MIN_W,
): boolean {
  const maxW = Math.max(clamp.minW, Math.min(clamp.maxW, viewportW - 32));
  return maxW - chatW >= minVideoW;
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

/**
 * THE GOVERNOR — owner report 2026-11-19: "a livestream da stutter/mini time
 * skips. talvez ela sempre avanca meio segundo."
 *
 * MEASURED before this rewrite (Twitch live, popup open 60 s, `currentTime`
 * sampled every 250 ms): 240 samples, 8 forward `seeking` events of ~+1 s and
 * 8 backward ones of ~-1 s, and 43 `playbackRate` writes with 36 DISTINCT
 * values. Each +1 s seek is a dropped buffer and a refill, i.e. exactly the
 * "mini time skip" he sees; the rate oscillating on measurement noise is the
 * stutter. The old policy sought every 1.5 s in ~1 s steps and nudged the rate
 * by `1 + over * 0.05`, so a jittery anchor moved it continuously.
 *
 * The policy now, in ONE pure function (`liveDelayCorrection`):
 *  - RATE closes small drift. It is a STEP function of the miss (3 values), not
 *    a line, so ±0.2 s of anchor jitter cannot move it at all.
 *  - A SEEK only for a real discontinuity (a stall, a tab that was frozen, the
 *    initial catch-up): never for steady-state drift, and never more often than
 *    LIVE_DELAY_SEEK_MIN_GAP_MS.
 *  - The seek is clamped to what is actually seekable — a target past the
 *    seekable end is a guaranteed stall, which is how a "correction" became a
 *    stall loop.
 */
/** Drift the rate nudge can close. Below this, touch nothing: the rate is the
 *  only thing a viewer notices, and a 0.2 s miss is not worth a pitch change. */
export const LIVE_DELAY_RATE_DEADBAND_SEC = 0.5;

/** Fastest catch-up rate. 1.1x recovers 0.1 s per second and is inaudible; the
 *  old 1.15x was on the edge and, combined with a line-shaped rate, wobbled. */
export const LIVE_DELAY_CATCHUP_RATE_MAX = 1.1;

/** Past this miss it is a DISCONTINUITY, not drift (a stall, a frozen tab, the
 *  initial catch-up after the playlist lands) — one seek is right there. */
export const LIVE_DELAY_SEEK_BAND_SEC = 8;

/** Minimum spacing between seeks, so a bad anchor cannot turn the governor into
 *  the seek loop that produced the owner's time skips. */
export const LIVE_DELAY_SEEK_MIN_GAP_MS = 20_000;

/** The miss at which the spacing above stops protecting anything.
 *
 *  MEASURED 2026-11-25 in a headless Chrome on Kick (60 s trace, 500 ms
 *  samples): the popup sat between 10.7 s and 21.6 s behind for ~35 s because a
 *  previous seek had stamped the clock and the next one was refused until the
 *  full 20 s elapsed — the owner's "16 seconds behind" reading is that wait, not
 *  the aim. Above the band by this much, waiting buys nothing: the delay is
 *  already a visible lag, and one seek that lands at the aim is cheaper than
 *  20 s of it. The shorter spacing keeps a pathological anchor from seeking
 *  every tick. */
export const LIVE_DELAY_SEEK_URGENT_SEC = 2;
export const LIVE_DELAY_SEEK_URGENT_MIN_GAP_MS = 3_000;

/** Minimum spacing between RATE changes.
 *
 *  MEASURED 2026-11-19, after the first rewrite: 30 `ratechange` events in 60 s
 *  alternating 1 / 1.05 / 1.1, because the measured miss hovers around the step
 *  thresholds and the anchor jitters ±0.3 s. A rate that moves that often is
 *  audible as a warble. The rate is slow-acting by nature (1.1x recovers 0.1 s
 *  per second), so holding it for 8 s costs nothing and removes the thrash. */
export const LIVE_DELAY_RATE_HOLD_MS = 8_000;

/**
 * hls.js's own "the playhead is too far from the edge, force it there" ceiling
 * (`liveMaxLatencyDuration`). MEASURED 2026-11-19: hls's `liveSyncPosition` is
 * `edge - targetduration` on every platform, so the force-seek inside
 * `synchronizeToLiveEdge` lands ~6 s back and reads as a backward jump. Above
 * our own seek band it stays out of the way of the governor, which closes the
 * same drift smoothly instead.
 */
export const LIVE_DELAY_MAX_LATENCY_SEC = 30;

/** How far BELOW the aim a seek lands, so the next tick does not re-arm. */
export const LIVE_DELAY_SEEK_HEADROOM_SEC = 0.75;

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
 * THE FORWARD BUFFER CAN NEVER EXCEED `fromEdge`, and `fromEdge` at steady
 * state IS this reserve: at the aim, `trueDelay = edgeAge + fromEdge` and
 * `aim = edgeAge + reserve`, so the playhead sits exactly `reserve` seconds
 * behind the last published segment end and hls.js has exactly that much media
 * to append into. The reserve is therefore the ENTIRE stall margin — there is
 * no `maxBufferLength` cushion behind it to fall back on.
 *
 * MEASURED 2026-11-20 (100 ms instrument, `tmp/probe-live-stall4.mjs`, 100 s
 * on KAICENAT, buffer reserve 4 as the "after" arm): 6 `waiting`, ALL SIX with
 * a dry playhead (buffered-ahead 0.05 / 0.05 / 0.04 / 0.04 / 0 / 0), overlay ON
 * 26.6 s of 100 s. The stalls are not rate-driven any more — the buffer gate
 * held the rate at 1.00 for 789 of 999 samples — they are the reload→append
 * gap: fragment load p50 310 ms / p90 1 397 ms / max 2 662 ms, and the span
 * from "playhead enters the last buffered segment" to "next segment appended"
 * measured 2 715 ms (t=4 784 → 7 500) and 5 421 ms (t=4 784 → 10 199).
 *
 * 6 s = one full `TARGETDURATION` (the playlists advertise 6 s, segments are
 * 2 s) = three segments. It covers the p90 reload (2 066 ms) + p90 fetch
 * (1 397 ms) + the worst measured append span (2 715 ms) with margin, and it
 * is EXACTLY the clamp hls.js already applies to its own sync position
 * (`edge - targetduration`, latency-controller.ts), so the start placement and
 * the steady state land in the same place instead of pulling against each
 * other. Below that a single slow reload ends on a dry playhead; above it the
 * delay grows with nothing measured left to buy.
 *
 * The 4 s arm above is the honest comparison for THIS constant (same
 * instrument, same fixed governor): 6 dry `waiting` and 26.6 s of overlay in
 * 100 s. It was not enough because `fromEdge` settles at the reserve, and the
 * reload→append span on this proxy measured 2 715-5 421 ms against a 2 s
 * segment — i.e. the margin has to hold MULTIPLE segments, not one.
 *
 * AT 6 s, same instrument, same tile, same governor (100 s, `tmp/after-stall6.json`):
 * 3 `waiting` / 8.5 s of overlay — and the attribution of all three says the
 * reserve is no longer the binding constraint:
 *  - t=2 080, ct 26.03, buf 0.04 — the STARTUP one the owner reports ("in 1
 *    second it started buffering"): placement seek lands at the aim, `buffered`
 *    is still EMPTY, so `forwardBufferAheadSec` returns null, the gate stands
 *    down, and the rate is 1.1x from t=1 601 to t=2 032 on a 0.28→0.09 s buffer.
 *  - t=34 763, ct 58.04, buf 0.02 — one fragment took 3 334 ms (p90 870 ms) and
 *    the playlist gap hit 7 585 ms, i.e. a stall in the network, not in the
 *    reserve: 6 s of media cannot cover a 7.6 s publish gap.
 *  - t=95 260 — `levelLoadError` ×7 at t=86.9 s, then `nextLevel` null: the
 *    session ended mid-run. Not a playback stall.
 */
export const LIVE_DELAY_BUFFER_RESERVE_SEC = 6;

/**
 * THE AIM'S OWN RESERVE — how deep below the newest published segment the
 * governor lets the playhead sit at steady state, in seconds of media.
 *
 * MEASURED 2026-11-24 (owner: "as lives tao falando 16 seconds behind inves de
 * 5"), same instrument on a live Kick tile through this proxy:
 *  - the playlists ADVERTISE `#EXT-X-TARGETDURATION:6` on BOTH platforms while
 *    every `#EXTINF` is `2.0` (checked on IVS and on Twitch's usher playlist) —
 *    hls.js therefore clamps its own start to `edge - 6`, 4 s of placement the
 *    protocol does not need;
 *  - hls.js prefetches FAR beyond the aim: the popup sat `13.8 s behind` with
 *    `bufferedAhead 11.29 s`, so the forward buffer is not the constraint the
 *    6 s reserve assumed — the reserve was only deciding how deep we sit;
 *  - a fragment costs ~200 ms and a playlist ~100-300 ms on this proxy, and the
 *    media playlist TTL is 2 s (one real segment), so a 2 s reserve still has a
 *    full segment of runway plus hls.js's own prefetch behind it.
 *
 * The gate (`LIVE_DELAY_BUFFER_RESERVE_SEC`, 6 s) is unchanged: a rate catch-up
 * never eats a buffer thinner than that. Only the TARGET moved, because the
 * probe above falsified the old invariant ("at the aim, forward buffer =
 * reserve") — 8.6 s behind with 11.3 s buffered.
 *
 * RESTORED 2 → 6 on 2026-11-26. The 2 s target assumed hls.js always prefetches
 * far past the aim; the owner's own rebuffer ledger on the built bundle
 * (`scripts/verify-live-preview-3s.mjs`, guest surface, 30 s from first frame)
 * falsified it — the playhead sat ON the buffered end at every stall:
 *
 *   #1 waiting at +820 ms  lasted 1438 ms  ct 24.95->25  buffered 25.0->25.1
 *   #3 waiting at +4328 ms lasted 4418 ms ct 29.13->29.19 buffered 29.17->29.48
 *
 * 0.05 s and 0.04 s of runway: the aim was being MET while the runway the next
 * fetch needs was absent, so every append latency (reload→append measured
 * 2 715-5 421 ms on this proxy) became a visible freeze. This is the number the
 * falsified arm in `LIVE_DELAY_BUFFER_RESERVE_SEC` already named (4 s → 6 dry
 * `waiting` / 26.6 s overlay per 100 s), and the aim reserve cannot be smaller
 * than the gate it is supposed to satisfy: at steady state the playhead sits
 * `reserve` seconds under the published edge, so the runway IS this number.
 *
 * 6 s = one advertised `TARGETDURATION` = three 2 s segments, the same depth
 * hls.js clamps its own sync to. A bigger aim reserve is not free (delay grows
 * with it), so this is the measured minimum that covers the worst append.
 */
export const LIVE_DELAY_AIM_RESERVE_SEC = 6;

/** Forward buffer a fresh live start must already hold before its one-shot
 *  edge placement runs, so the seek never lands on a dry playhead: the reserve
 *  it keeps plus the minimum gain that makes the seek worth its dropped buffer. */
export const LIVE_START_PLACE_MIN_BUFFER_SEC = 8;

/** Runway kept AHEAD of the playhead by that placement.
 *
 *  MEASURED 2026-11-26 (rebuffer ledger above): a placement that left 2 s of
 *  runway produced `waiting` at +820 / +4328 ms with 0.04 s of buffer ahead by
 *  the time playback reached it — the proxy's reload→append span is 2 715-5 421
 *  ms, so 2 s of media cannot cover one append. hls.js's own start (`edge -
 *  TARGETDURATION` = 6 s) is the depth that works; this placement may trim
 *  excess prefetch (a 13.8 s-behind start) but must never go below that depth. */
export const LIVE_START_PLACE_RESERVE_SEC = 6;

/** A placement smaller than this is not worth the seek. */
export const LIVE_START_PLACE_MIN_GAIN_SEC = 1.5;

/**
 * WHERE A FRESH LIVE START SHOULD PUT THE PLAYHEAD.
 *
 * `null` = leave the clock alone. Otherwise a media-time position that keeps
 * `reserveSec` of already-buffered media ahead of it.
 *
 * WHY THIS EXISTS: hls.js computes its own start from the playlist's
 * `TARGETDURATION`, and every live playlist here advertises 6 s while its
 * segments are 2 s (MEASURED 2026-11-24, IVS + Twitch), so hls.js starts 6 s
 * back when 2 s of runway is what playback actually needs. Waiting for the
 * forward buffer instead of trusting that number is free: the placement only
 * fires once `minBufferSec` of media is REALLY buffered, and it never moves
 * past the seekable end.
 */
export function liveStartPlacement(opts: {
  currentTime: number;
  forwardBufferSec: number | null;
  seekableEnd?: number | null;
  reserveSec?: number;
  minBufferSec?: number;
  minGainSec?: number;
}): number | null {
  const { currentTime } = opts;
  if (!isFiniteNum(currentTime) || currentTime <= 0) return null;
  const ahead = opts.forwardBufferSec;
  if (!isFiniteNum(ahead)) return null;
  const minBuffer = isFiniteNum(opts.minBufferSec) ? opts.minBufferSec : LIVE_START_PLACE_MIN_BUFFER_SEC;
  if (ahead < minBuffer) return null;
  const reserve = isFiniteNum(opts.reserveSec) ? opts.reserveSec : LIVE_START_PLACE_RESERVE_SEC;
  const minGain = isFiniteNum(opts.minGainSec) ? opts.minGainSec : LIVE_START_PLACE_MIN_GAIN_SEC;
  let target = currentTime + ahead - reserve;
  if (isFiniteNum(opts.seekableEnd)) target = Math.min(target, opts.seekableEnd - 0.25);
  if (target - currentTime < minGain) return null;
  return Math.max(0, target);
}

/** Below this a seek is not worth the buffer it drops. */
export const LIVE_DELAY_SEEK_MIN_GAIN_SEC = 2;

/** STARTUP CUSHION. Measured 2026-11-20 (LiveStallCycle's own 100 ms probe on
 *  KAICENAT, two reserve-6 arms): at t=1 601-2 032 ms the player held
 *  `playbackRate 1.1` while forward buffer was 0 -> 0.28 -> 0.09 s, then a dry
 *  `waiting` at ct 26.00 / buf 0.04. hls.js had placed the playhead 0.28 s
 *  inside the LAST buffered fragment, so the first fetch (841 ms) drained it.
 *  That is the owner's "in 1 second it started buffering": not a network
 *  problem and not the governor — the START has no runway.
 *
 *  The cushion is the one number that decides when a live start is allowed to
 *  play. It is expressed as the same forward-buffer measurement the governor
 *  gate uses, so the two cannot disagree about what "buffered enough" means.
 *
 *  LOWERED 2.5 → 1.0 s on 2026-11-24, with the numbers that made 2.5 s wrong:
 *  every live playlist here publishes 2 s segments, so requiring 2.5 s meant
 *  waiting for a SECOND fragment even when the first one had already been
 *  appended and decoded. MEASURED in a real browser on a cold Kick tile
 *  (headless Chromium, dev UI): manifest +1 577 ms, first FRAG_BUFFERED
 *  +2 076 ms, first painted frame +3 807 ms — i.e. 1 731 ms between the media
 *  being ready and `play()` being called, on a backend whose slowest stage was
 *  666 ms. One 2 s fragment IS a runway, and since the same change places the
 *  fresh start at `bufferedEnd - 2`, the playhead starts with that whole
 *  fragment ahead of it instead of 0.28 s inside it. */
export const LIVE_START_CUSHION_SEC = 1.0;

/** May a live start be shown to the user yet?
 *
 *  `forwardSec` is `forwardBufferAheadSec()` — 0 means "the element has nothing
 *  ahead of the playhead", which on a fresh start is normal for the first
 *  ~1 s, and playing on it is exactly the 0.28 s runway that stalled.
 *
 *  Returns `true` (play now) when the cushion is met, and also when the wait
 *  has run past `maxWaitMs`. The wait must never be unbounded: a stream whose
 *  CDN never delivers a second fragment would otherwise show a spinner
 *  forever, which is strictly worse than a stall the user can see. */
export function liveStartReady(opts: {
  forwardSec: number | null;
  msSinceStart: number;
  maxWaitMs?: number;
  cushionSec?: number;
}): boolean {
  const cushion = isFiniteNum(opts.cushionSec) ? (opts.cushionSec as number) : LIVE_START_CUSHION_SEC;
  const maxWait = isFiniteNum(opts.maxWaitMs) ? (opts.maxWaitMs as number) : LIVE_START_MAX_WAIT_MS;
  // Unknown buffer is not permission to wait forever nor to play: it is one
  // sample without a measurement, so keep sampling until the deadline.
  if (isFiniteNum(opts.forwardSec) && (opts.forwardSec as number) >= cushion) return true;
  return opts.msSinceStart >= maxWait;
}

/** The startup cushion's own ceiling: how long a start may wait for its runway
 *  before playing anyway. Measured 2026-11-20 — the first fragment took 841 ms
 *  on the same session, so 4 s is ~4.8x that budget and still well inside the
 *  owner's 3 s preview requirement once the manifest is up. */
export const LIVE_START_MAX_WAIT_MS = 4_000;

/**
 * WHERE A STUCK LIVE START SHOULD SNAP, OR `null` TO KEEP WAITING.
 *
 * The other startup failure shape — MEASURED 2026-11-26 (`live_no_frame_5s`):
 * `rs=1 net=2 paused=false buf=4-8s`. There are four to eight seconds of media
 * appended, the element has metadata, and it has no frame: the playhead is
 * parked in the gap BEFORE the first buffered range (the same geometry as every
 * row of the rebuffer ledger, `ct 24.95 / buffered 25.0->25.1`). `waiting` for
 * a cushion it already HAS is the 4 s idle; the media is there, one seek away,
 * and appends cost nothing.
 *
 * So: the start of the first buffered range that begins after the playhead.
 * Bounded by `maxAheadSec` so a stale range minutes ahead is not a "start"
 * (that is a dead session, not a playhead in a hole).
 */
export function liveStartSnap(opts: {
  currentTime: number;
  buffered?: readonly { start: number; end: number }[] | null;
  maxAheadSec?: number;
}): number | null {
  const ct = opts.currentTime;
  if (!Number.isFinite(ct) || ct < 0) return null;
  const maxAhead = isFiniteNum(opts.maxAheadSec) ? opts.maxAheadSec : LIVE_START_SNAP_MAX_AHEAD_SEC;
  let best: number | null = null;
  for (const r of opts.buffered ?? []) {
    if (!Number.isFinite(r.start) || !Number.isFinite(r.end) || r.end <= r.start) continue;
    if (r.start <= ct + 0.001) continue;
    if (r.start - ct > maxAhead) continue;
    if (best === null || r.start < best) best = r.start;
  }
  return best;
}

/** How far ahead of a stuck playhead a buffered range may start and still be a
 *  start snap: three 2 s segments, well inside one playlist window. Past it the
 *  ranges belong to a session the element is not playing, and snapping there
 *  would skip real content. */
export const LIVE_START_SNAP_MAX_AHEAD_SEC = 6;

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
/**
 * How far an anchor may sit from the playhead and still describe THIS timeline.
 *
 * `loadSource()` swaps the MediaSource and restarts the element clock at 0, and
 * the Twitch ad rotation does that WITHOUT `destroyHls()`, so the PDT anchors of
 * the previous timeline outlive it. The nearest-anchor lookup then dates
 * `currentTime ~ 0` to the old timeline's zero and reports the broadcast's whole
 * age as our delay.
 *
 * MEASURED 2026-11-21: `LIVE 2839.8s behind` (47 min) on a live playing at the
 * edge, with the desktop clock verified accurate to -0.4 s against
 * `www.google.com`'s Date header — so it was not clock skew, it was a foreign
 * anchor map. A stale map is hundreds to thousands of seconds away; a real
 * playhead is within a couple of buffers of its anchor.
 */
export const PDT_ANCHOR_MAX_DISTANCE_SEC = 60;

/** The anchors that belong to the timeline `currentTime` lives on. */
export type PdtAnchor = { pos: number; pdt: number; dur?: number };

export function anchorsNearPlayhead(
  anchors: PdtAnchor[],
  currentTime: number,
): PdtAnchor[] {
  if (!anchors.length || !Number.isFinite(currentTime)) return anchors;
  return anchors.filter((a) => Math.abs(a.pos - currentTime) <= PDT_ANCHOR_MAX_DISTANCE_SEC);
}

export function liveDelay(sample: LiveDelaySample): LiveDelay {
  const { edge, age, currentTime, nowMs } = sample;
  const anchors = anchorsNearPlayhead(sample.anchors, currentTime);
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

export interface LiveDelayCorrection {
  /** Playback rate to hold. 1 means "leave it alone". */
  rate: number;
  /** Absolute media time to jump to, or null for "no seek". */
  seekTo: number | null;
}

/** Media buffered AHEAD of the playhead: the end of the buffered range that
 *  contains it, minus `currentTime`. 0 when the playhead sits in a hole, which
 *  is exactly the "dry playhead" state the governor must refuse to catch up in.
 *  `null` only when there is nothing to measure — no range list at all, or no
 *  finite `currentTime`.
 *
 *  AN EMPTY RANGE LIST IS A REAL ZERO, NOT "UNKNOWN". MEASURED 2026-11-20
 *  (`tmp/after-stall6.json`, 100 ms samples): the stall the owner reports ("in
 *  1 second it started buffering") is `buffered.length === 0` for ~700 ms after
 *  the placement seek — the element exists and reports nothing buffered. That
 *  was mapped to `null`, the buffer gate stood down, and the governor held
 *  `playbackRate` 1.1 from t=1 601 to t=2 032 ms on a 0.28 → 0.09 s buffer,
 *  landing the dry `waiting` at t=2 080 ms (ct 26.03, buf 0.04). Treating
 *  "empty" as 0 makes the gate refuse catch-up in exactly that window.
 *
 *  Meant to be fed straight from `HTMLMediaElement.buffered`, but kept pure so
 *  the rule is testable without a media element. */
export function forwardBufferAheadSec(
  ranges: { start: number; end: number }[] | null | undefined,
  currentTime: number,
): number | null {
  if (!ranges || !Number.isFinite(currentTime)) return null;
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

/** THE ONE DECISION the live governor makes, pure so it is testable without a
 *  media element. Called on every tick; the caller only applies the diff.
 *
 *  Closed-loop on `trueDelaySec` (measured against wall time) because the
 *  measured runs show `trueDelay` and `playerDelay` disagree by seconds
 *  (YouTube: 16.33 vs 11.2). The aim is `max(ceiling, edgeAge + reserve)`: the
 *  playlist's own staleness is a floor no player can beat (MEASURED
 *  2026-11-15 — p50 5.35 s Kick / 4.54 Twitch / 6.61 YouTube), and a flat 5 s
 *  target chased it into 20 s of stalls in 45 s.
 *
 *  Two sizes, and nothing else:
 *   - small miss  -> a STEP of playback rate (1.05 / 1.1). Step, not a line:
 *                    a jittery anchor must not move the rate every tick, which
 *                    is the stutter the owner reports;
 *   - big miss    -> one seek, rate-limited, clamped to the seekable end. A
 *                    target past the seekable end stalls immediately, which is
 *                    how a "correction" turns into a loop.
 *
 *  AND ONE HARD REFUSAL: `forwardBufferSec` below the reserve forbids ANY
 *  catch-up, whatever the miss says. MEASURED 2026-11-20: the playhead was
 *  pinned at 1.1x while holding 1.99 s of buffer, so the appends (one 2 s
 *  segment per fetch) could never get ahead of consumption and every segment
 *  boundary was a dry `waiting`. Consuming faster than the producer can
 *  deliver is not a correction, it is a guaranteed stall — so below the
 *  reserve the rate comes DOWN to 1 immediately (no hold: a stall is already
 *  happening) and the delay is paid instead. */
export function liveDelayCorrection(opts: {
  trueDelaySec: number | null;
  ceilingSec: number;
  currentTime: number;
  seekableEnd: number | null;
  msSinceLastSeek: number;
  edgeAgeSec?: number | null;
  /** The rate playback is holding now (1 when unknown). */
  currentRate?: number;
  /** How long that rate has been held; a change inside the hold is refused. */
  msSinceLastRateChange?: number;
  /** Media buffered AHEAD of the playhead, in seconds. Omitted = unknown, which
   *  keeps the pure decision usable without a media element (tests, callers
   *  that only own the timeline). */
  forwardBufferSec?: number | null;
  /** Forward buffer required before any catch-up is allowed. */
  bufferReserveSec?: number;
  buffered?: readonly { start: number; end: number }[];
}): LiveDelayCorrection {
  const idle: LiveDelayCorrection = { rate: 1, seekTo: null };
  const { trueDelaySec, ceilingSec, currentTime, seekableEnd, msSinceLastSeek } = opts;
  if (!isFiniteNum(trueDelaySec)) return idle;
  // Prefer a forward seek within buffered media to a cold seek near the edge.
  // A stale playlist can keep the exact target outside the available runway.
  const desired = currentTime + trueDelaySec - ceilingSec;
  if (desired - currentTime >= 3 && msSinceLastSeek >= LIVE_DELAY_SEEK_URGENT_MIN_GAP_MS) {
    const runway = 2;
    let bufferedTarget = currentTime;
    for (const { start, end } of opts.buffered ?? []) {
      const target = Math.min(desired, end - runway, seekableEnd ?? Infinity);
      if (target >= start && target > bufferedTarget) bufferedTarget = target;
    }
    if (bufferedTarget - currentTime >= 3) return { rate: 1, seekTo: bufferedTarget };
  }
  const aim = liveDelayAimSec(ceilingSec, opts.edgeAgeSec);
  const miss = trueDelaySec - aim;
  const currentRate = isFiniteNum(opts.currentRate) ? opts.currentRate : 1;
  const heldMs = isFiniteNum(opts.msSinceLastRateChange) ? opts.msSinceLastRateChange : Infinity;
  const reserve = isFiniteNum(opts.bufferReserveSec) ? opts.bufferReserveSec : LIVE_DELAY_BUFFER_RESERVE_SEC;
  // STICKY LADDER. Going UP may happen as soon as the miss is real; coming DOWN
  // needs the miss to be clearly gone, so jitter at a threshold cannot toggle
  // the rate. And a change inside LIVE_DELAY_RATE_HOLD_MS is refused outright:
  // the rate acts over seconds, so holding it is free and the warble is not.
  // Two moves only — UP when the miss is real, DOWN when it is clearly gone —
  // and NOTHING in between (that is where a toggling rate lives).
  const wanted = miss <= LIVE_DELAY_RATE_DEADBAND_SEC * 0.4
    ? 1
    : miss > 3 * LIVE_DELAY_RATE_DEADBAND_SEC
      ? LIVE_DELAY_CATCHUP_RATE_MAX
      : currentRate;
  const held = wanted === currentRate || heldMs >= LIVE_DELAY_RATE_HOLD_MS ? wanted : currentRate;
  // THE BUFFER GATE. Thin buffer = no catch-up at all, and it overrides the
  // hold: a rate ABOVE 1 is eating the only margin that exists, so it is
  // released on the spot rather than 8 s later.
  const thin = isFiniteNum(opts.forwardBufferSec) && opts.forwardBufferSec < reserve;
  const rate = thin ? 1 : held;
  if (miss <= LIVE_DELAY_SEEK_BAND_SEC) return { rate, seekTo: null };
  // A miss this deep is already the owner-visible lag; the normal spacing would
  // hold it there for up to 20 s (measured 2026-11-25: 10.7–21.6 s behind while
  // the clock ran down).
  const minGap = miss > LIVE_DELAY_SEEK_BAND_SEC + LIVE_DELAY_SEEK_URGENT_SEC
    ? LIVE_DELAY_SEEK_URGENT_MIN_GAP_MS
    : LIVE_DELAY_SEEK_MIN_GAP_MS;
  if (msSinceLastSeek < minGap) return { rate, seekTo: null };
  // Land `headroom` INSIDE the aim (delay = aim - headroom) so the next tick
  // does not immediately re-arm, and never inside the cushion the next fetch
  // needs.
  //
  // MEASURED 2026-11-26 (owner's rebuffer ledger): the clamp used to be
  // `seekableEnd - 0.1`, which lands the playhead a tenth of a second under the
  // last published second — a DRY playhead produced by the correction itself:
  //   #3 waiting at +4328 ms lasted 4418 ms ct 29.13->29.19 buffered 29.17->29.48
  // The governor then stamped `lastSeekMsRef` and refused the next correction for
  // LIVE_DELAY_SEEK_MIN_GAP_MS, so the self-inflicted stall had no way out. A
  // catch-up seek must not consume the runway the gate below protects: it lands
  // at most `LIVE_DELAY_AIM_RESERVE_SEC` inside the seekable end.
  let target = currentTime + miss + LIVE_DELAY_SEEK_HEADROOM_SEC;
  if (isFiniteNum(seekableEnd)) target = Math.min(target, seekableEnd - LIVE_DELAY_AIM_RESERVE_SEC);
  if (target - currentTime < LIVE_DELAY_SEEK_MIN_GAIN_SEC) return { rate, seekTo: null };
  return { rate, seekTo: Math.max(0, target) };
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
  reserveSec: number = LIVE_DELAY_AIM_RESERVE_SEC,
): number {
  const floor = isFiniteNum(edgeAgeSec) ? edgeAgeSec + reserveSec : 0;
  return Math.max(ceilingSec, floor);
}

/** HUD smoothing window: how many 500 ms samples the median covers. */
export const LIVE_DELAY_HUD_WINDOW = 5;

/**
 * The number the HUD prints, from the recent raw samples.
 *
 * WHY a median and not the instantaneous reading: the raw delay is a
 * subtraction of two independently-moving clocks (the playhead's PDT mapping
 * and the playlist edge). It legitimately wobbles a few tenths of a second per
 * segment — the edge only advances when a 2 s segment publishes, so the
 * instantaneous value ratchets up and then drops in one step. Owner report
 * 2026-11-23: "the seconds behind keep changing the number up and down. does
 * not make sense to me."
 *
 * A median over ~2.5 s keeps a genuine drift visible (a real catch-up moves
 * every sample) while a single segment publish cannot move it, and it is
 * immune to a lone spike, which an average would smear over the whole window.
 * Samples that are not finite are dropped rather than poisoning the window.
 */
export function liveDelayHudSec(recent: readonly number[]): number | null {
  const finite = recent.filter((v) => Number.isFinite(v));
  if (!finite.length) return null;
  const sorted = [...finite].sort((a, b) => a - b);
  return sorted[Math.floor((sorted.length - 1) / 2)];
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

