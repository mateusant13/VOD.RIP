/**
 * Live content on the start view.
 *
 * Owner requirement: live streams must be visible **on startup, before the
 * Channels tab is opened**. Until now the only surface that rendered a live
 * entry was the Channels grid, so a fresh boot showed the URL card and nothing
 * else; the live badges were warm in state but had nowhere to paint.
 *
 * Deliberately presentational: it owns no fetching and no timers. App already
 * polls `GET /api/channels/live-status` on mount (one batch request, not gated
 * on the tab) and holds the result in `channelLiveStatuses`; this component
 * only renders what that state already contains, so adding it cannot change
 * the network shape the concurrency test pins.
 *
 * Renders nothing when no channel is live — an empty "LIVE NOW" header would be
 * the "Canais pausados" mistake again (a permanent banner describing a normal
 * state).
 */
import { useEffect, useRef, useState } from 'react';
import { ChannelAvatar } from './components/ChannelAvatar';
import PlatformVodIcon from './components/PlatformVodIcon';

/** Platforms in the order the owner reads them (Twitch, then Kick, then
 *  YouTube), so the "where it is live" line never shuffles. */
const PLATFORM_ORDER = ['twitch', 'kick', 'youtube'];

/** Where the channel is live, Twitch → Kick → YouTube, with per-platform
 *  viewers; the tile shows the sum. */
function placement(entries: LiveNowEntry[]) {
  const m = new Map<string, number>();
  for (const e of entries) {
    const p = (e.platform || '').toLowerCase();
    if (p) m.set(p, (m.get(p) ?? 0) + (e.viewers ?? 0));
  }
  return [...m.entries()]
    .sort((a, b) => {
      const ia = PLATFORM_ORDER.indexOf(a[0]);
      const ib = PLATFORM_ORDER.indexOf(b[0]);
      return (ia < 0 ? 9 : ia) - (ib < 0 ? 9 : ib);
    })
    .map(([platform, viewers]) => ({ platform, viewers }));
}
/** A live thumbnail is refreshed this often (owner: "a cada 30 segundos"). */
const THUMB_REFRESH_MS = 30_000;

export interface LiveNowEntry {
  platform: string;
  is_live: boolean;
  title: string;
  url: string;
  /** Live frame the backend now emits per platform (measured 2026-11-23: the
   *  payload carried NO image field, so every tile painted its platform name).
   *  Kick: `livestream.thumbnail`; Twitch: `previews-ttv/live_user_<login>`;
   *  YouTube: `i.ytimg.com/vi/<videoId>`. */
  thumbnail?: string;
  /** Older field name still present in cached payloads — read as a fallback. */
  thumbnail_url?: string;
  /** The API calls it `viewers` (backend/routers/live.py:536/547/564) — the strip
   *  read `viewer_count` and therefore never painted a count at all until
   *  2026-11-09, when the two names were reconciled here rather than in a
   *  second copy of the field. */
  viewers?: number;
  started_at?: string;
  /** The pre-resolved small rendition the popup should OPEN on.
   *
   *  The strip does not paint these, but it MUST forward them: `onOpen` and
   *  `onHover` hand the entry straight to the session request, and a tile whose
   *  entry has lost `preview_ladder` opens the planner's first rung — measured
   *  2026-11-15 on the owner's strip, where the Twitch tile took 7 108 ms while
   *  the YouTube one took 93 ms in the same wave. The backend had started
   *  supplying the ladder for all three platforms and this type was the only
   *  thing dropping it. */
  preview_url?: string;
  preview_height?: number;
  audio_url?: string;
  preview_ladder?: Array<{
    height: number;
    url: string;
    width?: number;
    tbr?: number;
    muxed?: boolean;
  }>;
}

export interface LiveNowChannel {
  channelId: string;
  channelName: string;
  entries: LiveNowEntry[];
}

interface LiveNowStripProps {
  channels: LiveNowChannel[];
  onOpen: (channel: LiveNowChannel, entry: LiveNowEntry) => void;
  /**
   * Fires when the pointer lands on a tile, BEFORE the click.
   *
   * The first frame of a live stream is a three-hop upstream chain (master ->
   * media playlist -> first fragment) and each hop is a separate Kick/Twitch
   * fetch that measured 500-1,150 ms on 2026-10-27: ~1.5 s on a healthy CDN and
   * 3 s+ when it is loaded. A click cannot shorten that chain, so the only
   * honest lever is to start it earlier — the same pre-warm the Channels grid
   * rows already fire on hover. Purely additive: the tile still works with no
   * hover, it just pays the chain itself.
   */
  onHover?: (channel: LiveNowChannel, entry: LiveNowEntry) => void;
  /** Open THIS channel's live chat without starting playback (owner order
   *  2026-11-23: "abrir o chat ao vivo nao necessariamente vai dar play"). */
  onOpenChat?: (channel: LiveNowChannel, entry: LiveNowEntry) => void;
}

function viewerLabel(count: number | undefined): string | null {
  if (typeof count !== 'number' || !Number.isFinite(count) || count <= 0) return null;
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}K`;
  return String(count);
}

/** Recent live frame for a tile, refreshed every 30 s (owner: "a cada 30
 *  segundos").
 *
 *  The platform thumbnail URL CANNOT refresh on that beat — measured
 *  2026-11-24: two fetches 32 s apart with different cache-busters returned
 *  byte-identical bodies, and both CDNs answer `max-age=300` with one
 *  `expires` — the query is not in their cache key. So the tile asks the
 *  backend for a frame from OUR OWN live rung (`preview_url`), whose newest
 *  segment is the last ~2 s of the broadcast, and only falls back to the
 *  platform image (then to the label) when that fails.
 *
 *  Requests are staggered by tile index: 14 decodes arrive at once otherwise,
 *  and each one costs ~1.6 s of upstream + one ffmpeg on the backend. */
function LiveThumb({ entry, index = 0 }: { entry: LiveNowEntry; index?: number }) {
  const [tick, setTick] = useState(0);
  const [frameOk, setFrameOk] = useState(false);
  const [thumbFailed, setThumbFailed] = useState(false);
  const [armed, setArmed] = useState(index === 0);
  /** Only a tile the owner can SEE pays for a decode. Measured 2026-11-24 with
   *  all nine armed: each decode is ~1.6 s of upstream plus one ffmpeg, four
   *  run at a time, and the strip's own refresh (plus the cache-only
   *  `/api/channels/live-status`, 36 ms idle) showed 11 s under that load. */
  const [visible, setVisible] = useState(index < 4);
  const rootRef = useRef<HTMLSpanElement | null>(null);
  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;
    if (typeof IntersectionObserver === 'undefined') {
      setVisible(true);
      return;
    }
    const io = new IntersectionObserver(
      (rows) => {
        if (rows.some((r) => r.isIntersecting)) setVisible(true);
      },
      { rootMargin: '200px' },
    );
    io.observe(el);
    return () => io.disconnect();
  }, []);
  /** One retry per 30 s beat. Measured 2026-11-24: a rung whose signed token
   *  rotated between the status poll and the decode answers 404, and the next
   *  beat carries a fresh token — so a single delayed retry heals it without
   *  turning a dead tile into a request loop. */
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    // Wider stagger than the first pass: 9 decodes inside 1.5 s queued three
    // waves on a 4-worker pool and the box answered nothing else meanwhile.
    const id = window.setTimeout(() => setArmed(true), Math.min(index * 400, 2_400));
    return () => window.clearTimeout(id);
  }, [index]);
  useEffect(() => {
    const id = window.setInterval(() => {
      setTick((t) => t + 1);
      setFrameOk(false);
      setThumbFailed(false);
      setRetry(0);
    }, THUMB_REFRESH_MS);
    return () => window.clearInterval(id);
  }, []);
  // One bucket per 30 s beat; `tick` re-renders the tile so this advances with
  // the wall clock and the <img> src changes even if the entry object does not.
  const bucket = Math.floor(Date.now() / THUMB_REFRESH_MS);
  const liveFrameSrc =
    armed && visible && entry.preview_url
      ? `/api/live/frame?src=${encodeURIComponent(entry.preview_url)}&b=${bucket}&r=${retry}`
      : null;
  const platformUrl = entry.thumbnail || entry.thumbnail_url || '';
  const platformSrc = platformUrl
    ? `${platformUrl}${platformUrl.includes('?') ? '&' : '?'}vodrip_t=${tick}`
    : null;
  return (
    <span ref={rootRef} className="block relative w-full aspect-video bg-black overflow-hidden">
      {/* Layer 1 — the platform image paints immediately, so a tile is never an
          empty black box while a frame decodes (measured 2026-11-24: the new
          segment decode costs ~2 s per tile on the first beat). Kick's CDN
          answers 403 to hotlinked requests, hence the label fallback. */}
      {platformSrc && !thumbFailed ? (
        <img
          src={platformSrc}
          alt=""
          loading="lazy"
          draggable={false}
          onError={() => setThumbFailed(true)}
          className="absolute inset-0 w-full h-full object-cover"
        />
      ) : (
        <span className="absolute inset-0 flex flex-col items-center justify-center gap-1 text-[10px] font-mono uppercase text-zinc-600">
          <PlatformVodIcon platform={entry.platform} className="w-4 h-4" />
          {entry.platform}
        </span>
      )}
      {/* Layer 2 — the LIVE frame, the last ~2 s of the broadcast, refreshed on
          the 30 s bucket. The platform URLs cannot do that: measured
          2026-11-24, byte-identical bodies 32 s apart with different
          cache-busters and `max-age=300` on both CDNs. Fades in only when the
          bytes actually decoded; a failed frame leaves layer 1 on screen. */}
      {liveFrameSrc && (
        <img
          src={liveFrameSrc}
          alt=""
          loading="lazy"
          draggable={false}
          onLoad={() => setFrameOk(true)}
          onError={() => {
            setFrameOk(false);
            if (retry < 1) window.setTimeout(() => setRetry((r) => r + 1), 2_500);
          }}
          className={`absolute inset-0 w-full h-full object-cover transition-opacity duration-300 ${
            frameOk ? 'opacity-100' : 'opacity-0'
          }`}
        />
      )}
    </span>
  );
}

export default function LiveNowStrip({ channels, onOpen, onHover, onOpenChat }: LiveNowStripProps) {
  if (!channels.length) return null;

  const liveCount = channels.reduce((n, c) => n + c.entries.length, 0);

  return (
    <section
      data-testid="live-now-strip"
      aria-label="Live now"
      className="flex flex-col gap-1.5 min-w-0"
    >
      <div className="flex items-baseline gap-2">
        <span className="text-[10px] font-black uppercase tracking-widest text-white">
          Live now
        </span>
        <span className="text-[10px] font-mono text-zinc-500">
          {liveCount} live
        </span>
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-1.5 pb-0.5">
        {channels.map((channel, idx) => {
          const entry = channel.entries[0];
          const where = placement(channel.entries);
          const total = where.reduce((n, p) => n + p.viewers, 0);
          const label = viewerLabel(total);
          return (
            <div
              key={channel.channelId}
              className="group relative bg-zinc-900 border-2 border-zinc-800 hover:border-white min-w-0"
            >
              <button
                type="button"
                onClick={() => onOpen(channel, entry)}
                onMouseEnter={onHover ? () => onHover(channel, entry) : undefined}
                onFocus={onHover ? () => onHover(channel, entry) : undefined}
                title={entry.title || channel.channelName}
                className="block w-full text-left focus:outline-none focus-visible:ring-1 focus-visible:ring-white"
              >
                <LiveThumb entry={entry} index={idx} />
                <span className="flex items-center gap-1.5 px-1.5 py-1 text-[10px] font-mono uppercase text-white min-w-0">
                  <ChannelAvatar channel={channel.channelName} size={14} />
                  <span className="w-1.5 h-1.5 rounded-full bg-red-500 shrink-0" aria-hidden="true" />
                  <span className="font-black truncate">{channel.channelName}</span>
                  {label && <span className="text-zinc-400 shrink-0">{label}</span>}
                </span>
                <span className="flex items-center gap-1.5 px-1.5 pb-1 text-[9px] font-mono uppercase text-zinc-500 min-w-0">
                  {where.map((p) => (
                    <span
                      key={p.platform}
                      className="inline-flex items-center gap-0.5 shrink-0"
                      title={p.platform}
                    >
                      <PlatformVodIcon platform={p.platform} className="w-2.5 h-2.5" />
                      {p.viewers > 0 && <span>{viewerLabel(p.viewers)}</span>}
                    </span>
                  ))}
                </span>
              </button>
              {onOpenChat && (
                <button
                  type="button"
                  onClick={(ev) => {
                    ev.stopPropagation();
                    onOpenChat(channel, entry);
                  }}
                  title="Open live chat"
                  aria-label={`Open live chat for ${channel.channelName}`}
                  className="absolute top-1 right-1 shrink-0 bg-black/80 border border-zinc-600 text-white px-1 py-0.5 text-[10px] font-black hover:bg-white hover:text-black"
                >
                  CHAT
                </button>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
