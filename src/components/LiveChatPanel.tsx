/**
 * LIVE chat panel for the livestream player popup — real-time messages from
 * the stream's chat, docked to the right of the video (same visual language
 * as PreviewChatPanel rows). On open it pre-fills a Chatterino-style backlog
 * from GET /api/chat/history (chat captured BEFORE this session by the
 * archive watchdog), then rows stream in live over the page's single
 * multiplexed SSE stream (src/lib/liveEvents.ts), which reuses the app's
 * existing chat sinks (Twitch anon IRC / Kick Pusher / yt-dlp live_chat)
 * with a flush callback that forwards rows instead of archiving. The
 * backlog fetch is best-effort: async, silent on failure (no backlog ≠ no
 * chat), and never blocks the live stream.
 *
 * Multi-stream support: when the channel is live on >1 platform the panel
 * opens ONE merged stream per platform (each row tagged with its platform)
 * and shows filter chips (All / Kick / Twitch / YouTube) in the header —
 * the chips only render when `sources.length > 1`. Single-platform channels
 * keep the original single-stream behavior, no chips.
 *
 * Connection is the shared live stream (auto-reconnects); jsdom lacks
 * EventSource, so the panel degrades to an "unavailable" status there (tests).
 */
import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { X } from 'lucide-react';
import { useI18n } from '../i18n';
import { resolveChatColor } from '../chatColors';
import { KICK_COLOR, NEUTRAL_COLOR, TWITCH_COLOR, YOUTUBE_COLOR } from '../platformColors';
import { ChatEmoteText, useChatEmotes, type EmoteMap } from '../chatEmotes';
import { subscribeLive, subscribeLiveStatus } from '../lib/liveEvents';
import { TWITCH_GLYPH_PATH } from './TwitchLogoIcon';

export interface LiveChatRow {
  username: string;
  text: string;
  ts?: string | null;
  color?: string | null;
  user_id?: string | number | null;
  badges?: string[];
  emotes?: string[];
}

/** One chat room to merge into the panel (per live platform). */
export interface LiveChatSource {
  /** Lowercase platform (kick/twitch/youtube). */
  platform: string;
  /** Chat room slug for that platform (login / slug / @handle). */
  slug: string;
}

/** Rows kept in the live window — drop the oldest past this (keeps the DOM
 *  bounded on long streams; the archive owns persistence). */
const MAX_ROWS = 300;
/** Panel width — the popup's aspect-lock reserves this from the video area. */
export const LIVE_CHAT_PANEL_W = 260;

function platformColor(platform: string): string {
  if (platform === 'kick') return KICK_COLOR;
  if (platform === 'twitch') return TWITCH_COLOR;
  if (platform === 'youtube') return YOUTUBE_COLOR;
  return NEUTRAL_COLOR;
}

function platformLabel(platform: string): string {
  if (platform === 'kick') return 'Kick';
  if (platform === 'twitch') return 'Twitch';
  if (platform === 'youtube') return 'YouTube';
  return platform;
}

/** Inline brand logos (simple-icons paths, viewBox 24x24) — no asset fetch,
 * offline-safe, inherits the platform accent via currentColor. */
const PLATFORM_LOGOS: Record<string, string> = {
  kick: 'M1.333 0h8v5.333H12V2.667h2.667V0h8v8H20v2.667h-2.667v2.666H20V16h2.667v8h-8v-2.667H12v-2.666H9.333V24h-8Z',
  twitch: TWITCH_GLYPH_PATH,
  youtube: 'M23.498 6.186a3.016 3.016 0 0 0-2.122-2.136C19.505 3.545 12 3.545 12 3.545s-7.505 0-9.377.505A3.017 3.017 0 0 0 .502 6.186C0 8.07 0 12 0 12s0 3.93.502 5.814a3.016 3.016 0 0 0 2.122 2.136c1.871.505 9.376.505 9.376.505s7.505 0 9.377-.505a3.015 3.015 0 0 0 2.122-2.136C24 15.93 24 12 24 12s0-3.93-.502-5.814zM9.545 15.568V8.432L15.818 12l-6.273 3.568z',
};

const PlatformLogo = memo(function PlatformLogo({ platform }: { platform: string }) {
  const key = platform.toLowerCase();
  const d = PLATFORM_LOGOS[key];
  if (!d) return null;
  return (
    <svg
      viewBox="0 0 24 24"
      width={11}
      height={11}
      fill="currentColor"
      className="shrink-0 self-center"
      style={{ color: platformColor(key) }}
      role="img"
      aria-label={platformLabel(key)}
    >
      <path d={d} />
    </svg>
  );
});

const ChatRow = memo(function ChatRow({
  row,
  showPlatform,
  emotes,
}: {
  row: LiveChatRow & { platform: string };
  showPlatform: boolean;
  emotes: EmoteMap;
}) {
  return (
    <div
      data-live-chat-row
      className="flex items-baseline gap-1 px-2 py-0.5 overflow-hidden border-l-2 border-transparent whitespace-nowrap text-zinc-200 hover:bg-zinc-900/70"
      title={row.text}
    >
      {showPlatform ? <PlatformLogo platform={row.platform} /> : null}
      <span
        className="font-bold text-[10px] shrink-0"
        style={{ color: resolveChatColor(row.color, row.username, row.platform) }}
      >
        {row.username}:
      </span>
      <span className="text-[10px] leading-snug truncate" title={row.text}>
        <ChatEmoteText text={row.text} emotes={emotes} />
      </span>
    </div>
  );
});

type ChatStatus = 'connecting' | 'live' | 'reconnecting' | 'unsupported' | 'offline';

interface LiveChatPanelProps {
  /** Chat rooms to merge — one subscription per source on the shared stream. */
  sources: LiveChatSource[];
  /** Close (collapse) the docked panel. */
  onClose: () => void;
  /** Occupy the whole host instead of the 260 px dock. A tile's CHAT button
   *  opens this popup as a chat window (owner order 2026-11-23: "abrir SÓ o
   *  chat ao vivo"), and a fixed-width column inside a wide stage left the rest
   *  of the popup a dead black rectangle — measured 2026-11-23 on the built UI. */
  fill?: boolean;
}

export default function LiveChatPanel({ sources, onClose, fill = false }: LiveChatPanelProps) {
  const { t } = useI18n();
  const [rows, setRows] = useState<(LiveChatRow & { platform: string })[]>([]);
  const [status, setStatus] = useState<ChatStatus>('connecting');
  const [filter, setFilter] = useState('all');
  const scrollRef = useRef<HTMLDivElement>(null);
  // Armed while the panel should sit at the live edge: starts true (the panel
  // opens on the newest messages once the backlog prefill lands), and is
  // disarmed by any user scroll away from the bottom so a late prefill never
  // yanks them back down.
  const stickRef = useRef(true);

  const multi = sources.length > 1;
  // Stable chip order: kick, twitch, youtube (deduped).
  const platforms = useMemo(() => {
    const order = { kick: 0, twitch: 1, youtube: 2 } as Record<string, number>;
    return [...new Set(sources.map((s) => s.platform))].sort(
      (a, b) => (order[a] ?? 9) - (order[b] ?? 9),
    );
  }, [sources]);

  useEffect(() => {
    if (sources.length === 0) {
      setStatus('offline');
      return;
    }
    if (typeof EventSource === 'undefined') {
      // jsdom has no EventSource — tests render the panel in this state.
      setStatus('unsupported');
      return;
    }
    setRows([]);
    setStatus('connecting');

    // Chips can filter by platform inside one merged stream; a chat frame
    // names its own platform, so no per-source connection is needed.
    const offs = sources.map((src) =>
      subscribeLive({ kind: 'chat', platform: src.platform, channel: src.slug }, (event, frame) => {
        if (event !== 'chat' || !frame.rows) return;
        const tagged: (LiveChatRow & { platform: string })[] = [];
        for (const raw of frame.rows) {
          const row = raw as unknown as LiveChatRow;
          if (!row || typeof row.username !== 'string') continue;
          tagged.push({ ...row, platform: frame.platform });
        }
        if (tagged.length === 0) return;
        setRows((prev) => {
          const next = [...prev, ...tagged];
          return next.length > MAX_ROWS ? next.slice(next.length - MAX_ROWS) : next;
        });
      }),
    );
    const offStatus = subscribeLiveStatus((state) => {
      setStatus((prev) => {
        if (state === 'open') return 'live';
        if (state === 'error') return 'reconnecting';
        // 'closed' only happens with no subscribers, which this panel is not.
        return prev;
      });
    });
    return () => {
      offs.forEach((off) => off());
      offStatus();
    };
  }, [sources]);

  // Chatterino-style backlog: pre-fill the panel with chat captured BEFORE
  // this session (the archive watchdog archives 24/7) — a channel added now
  // still shows its earlier chat. One fetch per source; merged oldest→newest
  // and truncated to MAX_ROWS. Best-effort by design: async + silent failure
  // (network/API errors just mean no backlog); the fetch never throws.
  useEffect(() => {
    if (sources.length === 0) return;
    let cancelled = false;
    (async () => {
      try {
        const batches = await Promise.all(
          sources.map(async (src) => {
            const q = new URLSearchParams({
              platform: src.platform,
              slug: src.slug,
              limit: String(MAX_ROWS),
            });
            const res = await fetch(`/api/chat/history?${q.toString()}`);
            if (!res.ok) return [];
            const data = (await res.json()) as { messages?: LiveChatRow[] };
            return (data.messages ?? [])
              .filter((m) => m && typeof m.username === 'string' && typeof m.text === 'string')
              .map((m) => ({ ...m, platform: src.platform }));
          }),
        );
        if (cancelled) return;
        const backlog = batches.flat();
        // Merge recency across platforms (ISO ts sorts lexicographically);
        // untimed rows count as oldest. Keep only the newest MAX_ROWS.
        backlog.sort((a, b) => {
          const at = a.ts ?? '\u0000';
          const bt = b.ts ?? '\u0000';
          return at < bt ? -1 : at > bt ? 1 : 0;
        });
        const kept = backlog.slice(-MAX_ROWS);
        setRows((prev) => {
          // Prepend the backlog under any live rows already streaming and
          // drop rows the live stream already delivered (both sinks capture
          // the same IRC — the boundary would otherwise duplicate).
          const seen = new Set(prev.map((r) => `${r.platform}\u0000${r.username}\u0000${r.text}`));
          const fresh = kept.filter(
            (r) => !seen.has(`${r.platform}\u0000${r.username}\u0000${r.text}`),
          );
          const merged = [...fresh, ...prev];
          return merged.length > MAX_ROWS ? merged.slice(merged.length - MAX_ROWS) : merged;
        });
      } catch {
        // Silent — no backlog; live chat below is unaffected.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [sources]);

  // Channel emotes: first twitch source, then first kick source (youtube has
  // no custom emotes). One merged map for the whole panel — twitch wins name
  // collisions, kick fills the rest. Map references are stable (cache), so
  // memoized ChatRows only re-render once when the fetches resolve.
  const twitchSlug = useMemo(
    () => sources.find((s) => s.platform === 'twitch')?.slug?.trim() || null,
    [sources],
  );
  const kickSlug = useMemo(
    () => sources.find((s) => s.platform === 'kick')?.slug?.trim() || null,
    [sources],
  );
  const twitchEmotes = useChatEmotes(twitchSlug ? 'twitch' : null, twitchSlug ?? undefined);
  const kickEmotes = useChatEmotes(kickSlug ? 'kick' : null, kickSlug ?? undefined);
  const emotes = useMemo(() => {
    const merged = new Map(twitchEmotes);
    for (const [name, url] of kickEmotes) {
      if (!merged.has(name)) merged.set(name, url);
    }
    return merged;
  }, [twitchEmotes, kickEmotes]);

  // Rows visible under the active filter (all → every platform).
  const visibleRows = useMemo(
    () => (filter === 'all' ? rows : rows.filter((r) => r.platform === filter)),
    [rows, filter],
  );

  // Follow the live edge (only when the user is already at the bottom, or
  // when the panel is still armed — the initial backlog land must open at
  // the newest messages, not the top of the prefill).
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !visibleRows.length) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    if (stickRef.current || atBottom) {
      el.scrollTop = el.scrollHeight;
      stickRef.current = true;
    }
  }, [visibleRows]);

  const statusLine = status === 'live'
    ? t('Live chat connected')
    : status === 'connecting' ? t('Connecting…')
    : status === 'reconnecting' ? t('Reconnecting…')
    : status === 'unsupported' ? t('Live chat unavailable')
    : t('Live chat offline');

  return (
    <div
      data-live-chat-panel
      className={`flex flex-col bg-zinc-950 shrink-0 h-full min-h-0 overflow-hidden ${
        fill ? 'w-full' : 'border-l-2 border-zinc-800'
      }`}
      style={fill ? undefined : { width: LIVE_CHAT_PANEL_W }}
    >
      <div className="flex items-center justify-between gap-1 px-2 py-1 bg-zinc-900 border-b border-zinc-800 shrink-0">
        <span className="flex items-center gap-1 text-[8px] font-mono uppercase tracking-widest text-zinc-400">
          <span className={`h-1.5 w-1.5 rounded-full ${status === 'live' ? 'bg-emerald-500 animate-pulse' : status === 'reconnecting' ? 'bg-amber-500' : 'bg-zinc-600'}`} />
          {t('Live chat')}
        </span>
        <button
          type="button"
          onClick={onClose}
          title={t('Close live chat')}
          className="text-zinc-400 hover:text-white p-0.5 shrink-0"
        >
          <X size={12} />
        </button>
      </div>
      {multi ? (
        <div className="flex items-center gap-0.5 px-1 py-0.5 bg-zinc-900 border-b border-zinc-800 shrink-0" data-live-chat-filters>
          {['all', ...platforms].map((p) => (
            <button
              key={p}
              type="button"
              onClick={() => setFilter(p)}
              data-chat-filter={p}
              className={`px-1 py-0.5 text-[8px] font-mono uppercase tracking-wider border transition-colors ${
                filter === p
                  ? 'bg-white text-black border-white'
                  : 'text-zinc-400 border-zinc-800 hover:text-white hover:border-zinc-500'
              }`}
            >
              {p === 'all' ? t('All') : platformLabel(p)}
            </button>
          ))}
        </div>
      ) : null}
      <div
        ref={scrollRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          if (el.scrollHeight - el.scrollTop - el.clientHeight >= 24) {
            stickRef.current = false;
          }
        }}
        className="flex-1 overflow-y-auto min-h-0"
        data-live-chat-scroll
      >
        {visibleRows.length === 0 ? (
          <div className="px-2 py-2 text-[10px] font-mono text-zinc-500">
            {status === 'live' ? t('Waiting for chat…') : statusLine}
          </div>
        ) : (
          visibleRows.map((row, i) => (
            <ChatRow key={`${row.platform}-${row.user_id ?? ''}-${i}`} row={row} showPlatform={multi} emotes={emotes} />
          ))
        )}
      </div>
    </div>
  );
}
