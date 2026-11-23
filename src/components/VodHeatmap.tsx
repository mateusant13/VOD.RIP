/**
 * The whole broadcast, as chat activity.
 *
 * WHY a heatmap and not just the chat list: a chat list makes the viewer read
 * every message to find the two minutes they want. The peaks ARE the moments —
 * a conversation that suddenly triples its rate is a thing happening on screen —
 * so the curve is the fastest path from an 11 h VOD to its 20 interesting
 * minutes.
 *
 * TWO PLACES, ONE MEASUREMENT (owner orders 2026-11-23):
 *  - `variant="panel"` is the separate window (header, moments, hover text).
 *  - `variant="inline"` is the YouTube-style bump strip drawn UNDER the
 *    player's own slider, so the whole bar is the map. It is reversible: the
 *    panel stays the default surface, and the inline strip is only mounted where
 *    the host asks for it — the owner explicitly kept the right to go back
 *    ("be prepared to revert this idea at any time").
 * Both read ONE payload from one endpoint (`/api/preview/heatmap/...`), and
 * both normalize height against the PEAK of the curve (`peak`), never against a
 * raw count: a huge stream's bumps must be a shape, not a rocket ("for a super
 * huge stream with huge chat, the bump should not fly rocket across the screen").
 *
 * The backend owns the threshold (`archive_db.chat_heatmap` draws the same
 * `median * 3` the detector uses), so the bumps the user clicks and the moments
 * the API reports can never disagree with each other. It also sums the SAME
 * broadcast's chat on its other platforms (`canonical_key` siblings) and lets
 * the viewer filter back to one platform — a Twitch/Kick/YouTube simulcast has
 * ONE heat.
 *
 * Rendered as a `div` of absolutely-positioned bars rather than a canvas: a few
 * hundred containers stay selectable/inspectable and need no redraw loop.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { apiGet } from '../hooks/useApiClient';
import { formatHmsFull } from '../utils';
import { useI18n } from '../i18n';

export interface HeatmapMoment {
  start_sec: number;
  end_sec: number;
  peak_sec: number;
  peak_per_min: number;
  peak_users: number;
}

export interface HeatmapBucket {
  t: number;
  n: number;
  u: number;
}

export interface HeatmapPayload {
  platform: string;
  video_id: string;
  bucket_sec: number;
  total_rows: number;
  duration_sec: number;
  baseline_per_min: number;
  buckets: HeatmapBucket[];
  curve: number[];
  moments: HeatmapMoment[];
  /** Every (platform, video_id) whose chat this curve sums: the broadcast's
   *  own row first, then its `canonical_key` siblings. */
  sources?: { platform: string; video_id: string }[];
  /** Messages contributed by each platform, so a filter chip can say how much
   *  it would add or remove. */
  by_platform?: Record<string, number>;
  /** The panel's own backfill status. An empty heatmap is NOT proof that no
   *  chat exists: `running` means a fetch is in flight or owed, so the UI must
   *  say so instead of claiming the broadcast has no chat. */
  backfill?: 'idle' | 'running' | 'done';
  backfill_progress?: number;
}

export interface HeatmapMessage {
  platform: string;
  username: string;
  text: string;
  offset_sec: number;
}

interface VodHeatmapProps {
  platform: string | null;
  videoId: string | null;
  /** Total duration when the host already knows it (skips a second query). */
  durationSec?: number | null;
  /** The host's player. The playhead is read from it on animation frames
   *  instead of through a prop: `currentTime` on a 4 Hz update would re-render
   *  the whole preview column, and a heatmap cursor does not deserve that. */
  videoRef?: React.RefObject<HTMLVideoElement | null>;
  /** Click-a-moment: seek the host's player. Absent → the map is read-only. */
  onSeek?: (offsetSec: number) => void;
  height?: number;
  /** `panel` = the separate window; `inline` = the strip under the slider. */
  variant?: 'panel' | 'inline';
  /** Inline only: the second the host's slider is hovered at. The panel reads
   *  its own pointer position. */
  hoverSec?: number | null;
  /** Restrict the sum to these platforms (inline mirrors the panel's chips). */
  platforms?: string[];
}

const BAR_MIN_PX = 1;
const EMPTY: HeatmapPayload | null = null;
const PLATFORM_ORDER = ['twitch', 'kick', 'youtube'] as const;
const PLATFORM_LABEL: Record<string, string> = {
  twitch: 'Twitch',
  kick: 'Kick',
  youtube: 'YouTube',
};

export default function VodHeatmap({
  platform,
  videoId,
  durationSec,
  videoRef,
  onSeek,
  height = 84,
  variant = 'panel',
  hoverSec,
  platforms,
}: VodHeatmapProps) {
  const { t } = useI18n();
  const [data, setData] = useState<HeatmapPayload | null>(EMPTY);
  const [err, setErr] = useState<string | null>(null);
  const [hover, setHover] = useState<{ x: number; bucket: number } | null>(null);
  /** Platforms the viewer kept; empty = every platform (the default). */
  const [activePlatforms, setActivePlatforms] = useState<string[]>(platforms ?? []);
  const abortRef = useRef<AbortController | null>(null);
  // Playhead shown on the map. Polled on animation frames while mounted so it
  // tracks the video without making the parent re-render per timeupdate.
  const [playhead, setPlayhead] = useState(0);
  useEffect(() => {
    if (variant === 'inline') return;
    let raf = 0;
    let last = -1;
    const tick = () => {
      let sec = 0;
      try {
        sec = videoRef?.current?.currentTime ?? 0;
      } catch {
        sec = 0;
      }
      // 0.5 s granularity on an 11 h map: a repaint per frame would be waste.
      if (Math.abs(sec - last) >= 0.5) {
        last = sec;
        setPlayhead(sec);
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [videoRef, variant]);

  const filterKey = activePlatforms.join(',');
  useEffect(() => {
    setData(EMPTY);
    setErr(null);
    if (!platform || !videoId) return;
    const ac = new AbortController();
    abortRef.current?.abort();
    abortRef.current = ac;
    const qs = new URLSearchParams({ bucket_sec: '10' });
    if (durationSec && durationSec > 0) qs.set('duration_sec', String(Math.round(durationSec)));
    if (filterKey) qs.set('platforms', filterKey);
    apiGet<HeatmapPayload>(
      `/api/preview/heatmap/${platform}/${encodeURIComponent(videoId)}?${qs}`,
      { signal: ac.signal },
    )
      .then((p) => {
        if (!ac.signal.aborted) setData(p);
      })
      .catch((e: unknown) => {
        if (ac.signal.aborted) return;
        setErr(e instanceof Error ? e.message : 'heatmap failed');
      });
    return () => ac.abort();
  }, [platform, videoId, durationSec, filterKey]);

  // ── Hover text: WHAT the chat was saying at that second ──────────────────
  // Debounced and abortable: dragging the cursor along the map must not fire a
  // request per pixel, and the answer for an abandoned second is worthless.
  const [messages, setMessages] = useState<HeatmapMessage[]>([]);
  const [msgLoading, setMsgLoading] = useState(false);
  const hoverBucket = hover?.bucket ?? (hoverSec != null && data ? Math.round(hoverSec / data.bucket_sec) : null);
  useEffect(() => {
    if (hoverBucket == null || !platform || !videoId || !data?.total_rows) {
      setMessages([]);
      return;
    }
    const at = hoverBucket * data.bucket_sec;
    const ac = new AbortController();
    let timer: number | null = window.setTimeout(() => {
      timer = null;
      setMsgLoading(true);
      const qs = new URLSearchParams({
        at: String(at),
        window: String(data.bucket_sec * 3),
        limit: '12',
      });
      if (filterKey) qs.set('platforms', filterKey);
      apiGet<{ messages: HeatmapMessage[] }>(
        `/api/preview/heatmap/${platform}/${encodeURIComponent(videoId)}/chat?${qs}`,
        { signal: ac.signal },
      )
        .then((r) => {
          if (!ac.signal.aborted) setMessages(r.messages ?? []);
        })
        .catch(() => {
          if (!ac.signal.aborted) setMessages([]);
        })
        .finally(() => {
          if (!ac.signal.aborted) setMsgLoading(false);
        });
    }, 220);
    return () => {
      if (timer != null) window.clearTimeout(timer);
      ac.abort();
      setMsgLoading(false);
    };
  }, [hoverBucket, platform, videoId, data?.bucket_sec, data?.total_rows, filterKey]);

  const peak = useMemo(() => {
    if (!data?.curve.length) return 1;
    return Math.max(1, ...data.curve);
  }, [data]);

  const total = data?.duration_sec || durationSec || 0;
  const shown = useMemo(() => {
    if (!data) return [];
    // Downsample so the DOM stays honest at any zoom: never more bars than
    // pixels allow, taking the MAX of each group so a spike survives.
    const n = data.curve.length;
    if (!n) return [];
    const width = typeof window !== 'undefined' ? window.innerWidth : 1200;
    const groups = Math.max(1, Math.min(n, Math.floor(width / BAR_MIN_PX)));
    const per = Math.ceil(n / groups);
    const out: { v: number; t: number }[] = [];
    for (let i = 0; i < n; i += per) {
      let m = 0;
      let mi = i;
      for (let j = i; j < Math.min(i + per, n); j++) {
        if (data.curve[j] > m) {
          m = data.curve[j];
          mi = j;
        }
      }
      out.push({ v: m, t: mi * data.bucket_sec });
    }
    return out;
  }, [data]);

  if (!platform || !videoId) return null;
  if (err) {
    return variant === 'inline' ? null : (
      <div className="px-2 py-1 text-[11px] text-muted">{t('Heatmap unavailable: {err}', { err })}</div>
    );
  }
  if (!data) {
    return variant === 'inline' ? null : (
      <div className="px-2 py-1 text-[11px] text-muted flex items-center gap-1">
        <Loader2 size={11} className="animate-spin" /> {t('Loading chat activity…')}
      </div>
    );
  }
  if (!data.total_rows) {
    if (variant === 'inline') return null;
    // NEVER SAY "NO CHAT" WHEN THE TRUTH IS "NOT FETCHED YET". Measured
    // 2026-11-23: this exact branch rendered "No chat recorded for this
    // broadcast yet" for twitch/2935500902 while /api/preview/panel answered
    // `backfill: "running"` — the chat was being fetched at that second, and
    // 30 minutes of it arrived moments later.
    const running = data.backfill === 'running';
    return (
      <div className="px-2 py-1 text-[11px] text-muted">
        {running
          ? "Fetching this broadcast's chat… the heatmap fills in as it arrives."
          : data.backfill === 'done'
            ? 'This broadcast has no chat on the platform — nothing to plot.'
            : 'No chat recorded for this broadcast yet — the heatmap fills in as chat is captured.'}
      </div>
    );
  }

  const pct = (sec: number) => (total > 0 ? Math.max(0, Math.min(100, (sec / total) * 100)) : 0);
  const hoverT = hover != null ? hover.bucket * (data.bucket_sec ?? 10) : (hoverSec ?? 0);
  const hoverBuckets = hoverBucket != null
    ? data.buckets.filter((b) => Math.abs(b.t - hoverBucket * data.bucket_sec) <= data.bucket_sec * 3)
    : [];
  const hoverMin =
    hoverBuckets.reduce((a, b) => a + b.n, 0) *
    (60 / (data.bucket_sec * Math.max(1, hoverBuckets.length)));

  const togglePlatform = (p: string) => {
    setActivePlatforms((prev) => {
      const next = prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p];
      // "all off" would be an empty curve nobody asked for: an empty set means
      // EVERY platform (the default), so the last chip cannot black the map.
      return next.length === PLATFORM_ORDER.length ? [] : next;
    });
  };

  const presentPlatforms = PLATFORM_ORDER.filter(
    (p) => (data.by_platform?.[p] ?? 0) > 0 || data.sources?.some((s) => s.platform === p),
  );

  // ── Inline: the strip under the player's slider ──────────────────────────
  if (variant === 'inline') {
    return (
      <div
        data-vod-heatmap="inline"
        className="pointer-events-none absolute inset-x-0 bottom-0"
        style={{ height }}
        aria-hidden="true"
      >
        <div className="absolute inset-0 flex items-end gap-px overflow-hidden">
          {shown.map((b, i) => {
            // HEIGHT IS A SHARE OF THE PEAK (0..1) and the floor is a hairline:
            // a 400k-message stream and a 400-message one draw the same shape.
            const h = Math.max(1, (b.v / peak) * (height - 2));
            const hot = b.v >= peak * 0.55;
            return (
              <div
                key={i}
                style={{
                  height: h,
                  flex: '1 1 0',
                  minWidth: 0,
                  background: hot
                    ? 'color-mix(in srgb, var(--warning, #e8a33d) 80%, transparent)'
                    : 'color-mix(in srgb, var(--accent, #4a9eff) 60%, transparent)',
                }}
              />
            );
          })}
        </div>
        {hoverSec != null && (
          <div
            className="absolute bottom-full mb-1 -translate-x-1/2 z-30 max-w-[280px] rounded border border-border bg-surface px-2 py-1 text-[10px] font-mono shadow-lg"
            style={{ left: `${pct(hoverT)}%` }}
          >
            <div className="text-zinc-300 mb-0.5">
              {formatHmsFull(hoverT)} · {Math.round(hoverMin)}/min
              {onSeek ? ` · ${t('click to jump')}` : ''}
            </div>
            {msgLoading && <div className="text-zinc-500">{t('loading messages…')}</div>}
            {!msgLoading && messages.length === 0 && (
              <div className="text-zinc-500">{t('no messages right here')}</div>
            )}
            {messages.slice(0, 6).map((m, i) => (
              <div key={i} className="truncate">
                <span className="text-zinc-500">{m.username}:</span>{' '}
                <span className="text-zinc-100">{m.text}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  // ── Panel: the separate window ───────────────────────────────────────────
  const playPct = pct(playhead);
  return (
    <div className="select-none" data-vod-heatmap="">
      <div className="flex items-baseline justify-between px-1 pb-1 text-[10px] text-muted">
        <span>
          {formatHmsFull(total)} · {data.total_rows.toLocaleString()} messages ·{' '}
          {data.baseline_per_min.toFixed(0)}/min baseline
          {presentPlatforms.length > 1 && (
            <span className="text-zinc-600">
              {' '}
              · {presentPlatforms.map((p) => PLATFORM_LABEL[p] ?? p).join(' + ')}
            </span>
          )}
        </span>
        <span>
          {data.moments.length} peak{data.moments.length === 1 ? '' : 's'}
        </span>
      </div>

      {/* Platform filter: the SAME broadcast's chat from each platform, so a
          simulcast's heat can be read one site at a time. */}
      {presentPlatforms.length > 1 && (
        <div className="flex items-center gap-1 px-1 pb-1" data-heatmap-platforms>
          <span className="text-[9px] font-mono uppercase tracking-widest text-zinc-600">
            {t('Chat from')}:
          </span>
          {presentPlatforms.map((p) => {
            const active = activePlatforms.length === 0 || activePlatforms.includes(p);
            const n = data.by_platform?.[p] ?? 0;
            return (
              <button
                key={p}
                type="button"
                aria-pressed={active}
                onClick={() => togglePlatform(p)}
                title={t('{n} messages on {platform}', { n, platform: PLATFORM_LABEL[p] ?? p })}
                className={`px-1.5 py-0.5 border font-mono text-[9px] uppercase tracking-wider ${
                  active
                    ? 'border-white text-white bg-zinc-900'
                    : 'border-zinc-800 text-zinc-500 hover:text-white'
                }`}
              >
                {PLATFORM_LABEL[p] ?? p}
                <span className="ml-1 text-zinc-500">{n}</span>
              </button>
            );
          })}
        </div>
      )}

      <div
        className="relative w-full cursor-crosshair rounded border border-border bg-surface"
        style={{ height }}
        onMouseLeave={() => setHover(null)}
        onMouseMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          const x = Math.max(0, Math.min(r.width, e.clientX - r.left));
          const at = total > 0 ? (x / r.width) * total : 0;
          setHover({ x, bucket: Math.round(at / data.bucket_sec) });
        }}
        onClick={() => {
          if (!hover || !onSeek || total <= 0) return;
          onSeek(hoverT);
        }}
        role={onSeek ? 'button' : undefined}
        tabIndex={onSeek ? 0 : undefined}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && onSeek) onSeek(playhead);
        }}
        aria-label={`Chat activity over ${formatHmsFull(total)}`}
      >
        {/* bars: one per downsample group, height = curve value vs the PEAK */}
        <div className="absolute inset-0 flex items-end gap-px overflow-hidden px-0.5">
          {shown.map((b, i) => {
            const h = Math.max(2, (b.v / peak) * (height - 6));
            const hot = b.v >= peak * 0.55;
            return (
              <div
                key={i}
                style={{
                  height: h,
                  flex: '1 1 0',
                  minWidth: 0,
                  background: hot
                    ? 'var(--warning, #e8a33d)'
                    : 'color-mix(in srgb, var(--accent, #4a9eff) 55%, transparent)',
                }}
              />
            );
          })}
        </div>

        {/* viral moment markers — a translucent band the full height, so the
            CLICK TARGET is the peak's whole stretch, not a 1px line */}
        {(data.moments || []).map((m, i) => (
          <button
            key={`m${i}`}
            type="button"
            tabIndex={-1}
            onClick={() => onSeek?.(m.peak_sec)}
            className="absolute top-0 h-full border-0 p-0 cursor-pointer"
            style={{
              left: `${pct(m.start_sec)}%`,
              width: `${Math.max(0.15, pct(m.end_sec) - pct(m.start_sec))}%`,
              minWidth: 6,
              background: 'color-mix(in srgb, var(--warning, #e8a33d) 22%, transparent)',
              borderLeft: '1px solid var(--warning, #e8a33d)',
            }}
            title={`${formatHmsFull(m.peak_sec)} · ${m.peak_per_min}/min`}
            aria-label={t('Jump to peak at {time}', { time: formatHmsFull(m.peak_sec) })}
          />
        ))}

        {/* playhead */}
        {playhead > 0 && (
          <div
            className="absolute top-0 h-full w-px"
            style={{ left: `${playPct}%`, background: 'var(--fg, #fff)', opacity: 0.85 }}
          />
        )}

        {/* hover cursor */}
        {hover && (
          <div
            className="absolute top-0 h-full w-px"
            style={{ left: hover.x, background: 'var(--fg, #fff)', opacity: 0.4 }}
          />
        )}
      </div>

      <div className="px-1 pt-1 text-[10px] text-muted" data-heatmap-hover>
        {hover ? (
          <div className="flex flex-col gap-0.5 max-h-24 overflow-y-auto custom-scrollbar">
            <span>
              {formatHmsFull(hoverT)} · {Math.round(hoverMin)} msgs/min
              {onSeek ? ` · ${t('click to jump')}` : ''}
            </span>
            {msgLoading && <span className="text-zinc-500">{t('loading messages…')}</span>}
            {!msgLoading && messages.length === 0 && (
              <span className="text-zinc-500">{t('no messages right here')}</span>
            )}
            {messages.map((m, i) => (
              <span key={i} className="truncate">
                <span className="text-zinc-500">{PLATFORM_LABEL[m.platform] ?? m.platform}</span>{' '}
                <span className="text-zinc-400">{m.username}:</span>{' '}
                <span className="text-zinc-200">{m.text}</span>
              </span>
            ))}
          </div>
        ) : (
          <span>
            {data.moments[0]
              ? `biggest peak ${formatHmsFull(data.moments[0].peak_sec)} (${Math.round(
                  Math.max(...data.moments.map((m) => m.peak_per_min)),
                )}/min)`
              : 'no peaks detected'}
          </span>
        )}
      </div>
    </div>
  );
}
