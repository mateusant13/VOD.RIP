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
export interface LiveNowEntry {
  platform: string;
  is_live: boolean;
  title: string;
  url: string;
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
}

function viewerLabel(count: number | undefined): string | null {
  if (typeof count !== 'number' || !Number.isFinite(count) || count <= 0) return null;
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}K`;
  return String(count);
}

export default function LiveNowStrip({ channels, onOpen, onHover }: LiveNowStripProps) {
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
      <div className="flex gap-1.5 overflow-x-auto pb-0.5">
        {channels.map((channel) => {
          const entry = channel.entries[0];
          const viewers = viewerLabel(entry.viewers);
          return (
            <button
              key={channel.channelId}
              type="button"
              onClick={() => onOpen(channel, entry)}
              onMouseEnter={onHover ? () => onHover(channel, entry) : undefined}
              onFocus={onHover ? () => onHover(channel, entry) : undefined}
              title={entry.title || channel.channelName}
              className="shrink-0 flex items-center gap-1.5 bg-zinc-900 border-2 border-zinc-800 hover:border-white focus:outline-none focus:border-white px-2 py-1 text-[10px] font-mono uppercase text-white min-h-0"
            >
              <span className="w-1.5 h-1.5 rounded-full bg-red-500" aria-hidden="true" />
              <span className="font-black">{channel.channelName}</span>
              <span className="text-zinc-500">{entry.platform}</span>
              {viewers && <span className="text-zinc-400">{viewers}</span>}
            </button>
          );
        })}
      </div>
    </section>
  );
}
