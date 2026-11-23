/**
 * The whole broadcast, as chat activity.
 *
 * WHY a heatmap and not just the chat list: a chat list makes the viewer read
 * every message to find the two minutes they want. The peaks ARE the moments —
 * a conversation that suddenly triples its rate is a thing happening on screen —
 * so the curve is the fastest path from an 11 h VOD to its 20 interesting
 * minutes.
 *
 * The backend owns the threshold (`archive_db.chat_heatmap` draws the same
 * `median * 3` the detector uses), so the bumps the user clicks and the moments
 * the API reports can never disagree with each other.
 *
 * Rendered as a `div` of absolutely-positioned bars rather than a canvas:
 * 4 000 buckets as DOM is a few hundred KB and stays selectable/inspectable,
 * while a canvas would need a redraw loop, a device-pixel resize path and a
 * hit-test implementation to get the same click-a-peak behavior.
 */
import { useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { apiGet } from '../hooks/useApiClient';
import { formatHmsFull } from '../utils';

export interface HeatmapMoment {
  start_sec: number;
  end_sec: number;
  peak_sec: number;
  peak_per_min: number;
  peak_users: number;
}

export interface HeatmapPayload {
  platform: string;
  video_id: string;
  bucket_sec: number;
  total_rows: number;
  duration_sec: number;
  baseline_per_min: number;
  buckets: { t: number; n: number; u: number }[];
  curve: number[];
  moments: HeatmapMoment[];
  /** The panel's own backfill status. An empty heatmap is NOT proof that no
   *  chat exists: `running` means a fetch is in flight or owed, so the UI must
   *  say so instead of claiming the broadcast has no chat. */
  backfill?: 'idle' | 'running' | 'done';
  backfill_progress?: number;
}

interface VodHeatmapProps {
  platform: string | null;
  videoId: string | null;
  /** Total duration when the host already knows it (skips a second query). */
  durationSec?: number | null;
  /** The host's player. The playhead is read from it on animation frames
   *  instead of through a prop: `currentTime` on a 4 Hz update would re-render
   *  the whole preview column, and a heatmap cursor does not deserve that. */
  videoRef?: RefObject<HTMLVideoElement | null>;
  /** Click-a-moment: seek the host's player. Absent → the map is read-only. */
  onSeek?: (offsetSec: number) => void;
  height?: number;
}

const BAR_MIN_PX = 1;
const EMPTY: HeatmapPayload | null = null;

export default function VodHeatmap({
  platform,
  videoId,
  durationSec,
  videoRef,
  onSeek,
  height = 84,
}: VodHeatmapProps) {
  const [data, setData] = useState<HeatmapPayload | null>(EMPTY);
  const [err, setErr] = useState<string | null>(null);
  const [hover, setHover] = useState<{ x: number; bucket: number } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  // Playhead shown on the map. Polled on animation frames while mounted so it
  // tracks the video without making the parent re-render per timeupdate.
  const [playhead, setPlayhead] = useState(0);
  useEffect(() => {
    let raf = 0;
    let last = -1;
    const tick = () => {
      const t = videoRef?.current?.currentTime ?? 0;
      // 0.5 s granularity on an 11 h map: a repaint per frame would be waste.
      if (Math.abs(t - last) >= 0.5) { last = t; setPlayhead(t); }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [videoRef]);

  useEffect(() => {
    setData(EMPTY);
    setErr(null);
    if (!platform || !videoId) return;
    const ac = new AbortController();
    abortRef.current?.abort();
    abortRef.current = ac;
    const qs = new URLSearchParams({ bucket_sec: '10' });
    if (durationSec && durationSec > 0) qs.set('duration_sec', String(Math.round(durationSec)));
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
  }, [platform, videoId, durationSec]);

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
    const groups = Math.max(1, Math.min(n, Math.floor(window.innerWidth / BAR_MIN_PX)));
    const per = Math.ceil(n / groups);
    const out: { v: number; t: number }[] = [];
    for (let i = 0; i < n; i += per) {
      let m = 0;
      let mi = i;
      for (let j = i; j < Math.min(i + per, n); j++) {
        if (data.curve[j] > m) { m = data.curve[j]; mi = j; }
      }
      out.push({ v: m, t: mi * data.bucket_sec });
    }
    return out;
  }, [data]);

  if (!platform || !videoId) return null;
  if (err) {
    return <div className="px-2 py-1 text-[11px] text-muted">Heatmap unavailable: {err}</div>;
  }
  if (!data) {
    return <div className="px-2 py-1 text-[11px] text-muted">Loading chat activity…</div>;
  }
  if (!data.total_rows) {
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

  const pct = (t: number) => (total > 0 ? Math.max(0, Math.min(100, (t / total) * 100)) : 0);
  const playPct = pct(playhead);
  const hoverT = hover ? hover.bucket * data.bucket_sec : 0;
  const hoverBuckets = hover
    ? data.buckets.filter((b) => Math.abs(b.t - hoverT) <= data.bucket_sec * 3)
    : [];
  const hoverMin = hoverBuckets.reduce((a, b) => a + b.n, 0) * (60 / (data.bucket_sec * Math.max(1, hoverBuckets.length)));

  return (
    <div className="select-none" data-vod-heatmap="">
      <div className="flex items-baseline justify-between px-1 pb-1 text-[10px] text-muted">
        <span>
          {formatHmsFull(total)} · {data.total_rows.toLocaleString()} messages ·{' '}
          {data.baseline_per_min.toFixed(0)}/min baseline
        </span>
        <span>
          {data.moments.length} peak{data.moments.length === 1 ? '' : 's'}
        </span>
      </div>

      <div
        className="relative w-full cursor-crosshair rounded border border-border bg-surface"
        style={{ height }}
        onMouseLeave={() => setHover(null)}
        onMouseMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          const x = Math.max(0, Math.min(r.width, e.clientX - r.left));
          const t = total > 0 ? (x / r.width) * total : 0;
          setHover({ x, bucket: Math.round(t / data.bucket_sec) });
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
        {/* bars: one per downsample group, height = curve value */}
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

        {/* viral moment markers */}
        {(data.moments || []).map((m, i) => (
          <div
            key={`m${i}`}
            className="absolute top-0 h-full"
            style={{
              left: `${pct(m.start_sec)}%`,
              width: `${Math.max(0.15, pct(m.end_sec) - pct(m.start_sec))}%`,
              background: 'color-mix(in srgb, var(--warning, #e8a33d) 22%, transparent)',
              borderLeft: '1px solid var(--warning, #e8a33d)',
              pointerEvents: 'none',
            }}
            title={`${formatHmsFull(m.peak_sec)} · ${m.peak_per_min}/min`}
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

      <div className="h-4 px-1 pt-1 text-[10px] text-muted">
        {hover ? (
          <span>
            {formatHmsFull(hoverT)} · {Math.round(hoverMin)} msgs/min
            {onSeek ? ' · click to jump' : ''}
          </span>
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
