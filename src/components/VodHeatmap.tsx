/**
 * The whole broadcast, as chat activity — drawn ON the player's own slider.
 *
 * WHY (owner orders 2026-11-23 and 2026-11-24): a chat list makes the viewer
 * read every message to find the two minutes they want; the peaks ARE the
 * moments. The first version put that map in a separate window with a HEATMAP
 * button, and the owner rejected the window twice:
 *
 *   "on the heat map, you did the UI instead of making the heatmap/waves in the
 *    actual slider/seek ... this is what i mean. should be there."
 *   "por causa de fazer o heatmap/waves no slider/seek, nao precisaria nem de
 *    botao chamado heatmap"
 *
 * So there is exactly ONE surface: a strip that the host lays on its slider
 * track. The host owns the pointer (it is the slider, dragging must keep
 * working) and passes `hover = { x, sec }`; the messages under that second
 * appear in a small popup that follows the cursor — also the owner's words:
 * "it should not open a new ui for the msgs, should be a panel that follows my
 * mouse/like a pop up".
 *
 * Height is a share of the curve's PEAK, never a raw count: a 400k-message
 * stream and a 400-message one draw the same shape ("for a super huge stream
 * with huge chat, the bump should not fly rocket across the screen").
 *
 * The backend owns the threshold (`archive_db.chat_heatmap` draws the same
 * `median * 3` the detector uses), so the bumps the user clicks and the
 * moments the API reports can never disagree. It also sums the SAME
 * broadcast's chat on its other platforms (`canonical_key` siblings) — a
 * Twitch/Kick/YouTube simulcast has ONE heat.
 *
 * Rendered as a `div` of absolutely-positioned bars rather than a canvas: a few
 * hundred containers stay inspectable and need no redraw loop.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, apiPost } from '../hooks/useApiClient';
import PlatformVodIcon from './PlatformVodIcon';
import { formatHmsFull } from '../utils';
import { useI18n } from '../i18n';

export interface HeatmapMoment {
  start_sec: number;
  end_sec: number;
  peak_sec: number;
  peak_per_min: number;
  peak_users: number;
}

/** One kept moment from GET /api/preview/moments/{platform}/{video_id}. */
export interface MomentSpan {
  start_sec: number;
  end_sec: number;
  duration_sec: number;
  score: number;
  reasons: string[];
  evidence?: Record<string, unknown>;
  bridged?: unknown[];
  /** Detector labels: `m:ss` + strongest evidence, and its link to the next span. */
  title?: string;
  continuity?: number;
  continues?: boolean;
}

/** One per-span verdict as it travels in GET .../moments (`verdicts`): the
 *  owner's own labelled signal, a span the detector kept that he calls
 *  worthless (`reject`) or explicitly worth keeping (`keep`). `unset` never
 *  travels — a missing row IS unset. */
interface WireVerdict {
  start_sec: number;
  end_sec: number;
  verdict: 'keep' | 'reject';
}

/** A verdict plus whether the server confirmed it. `saved: false` is the
 *  local-only fallback: the control already flipped, the route did not take
 *  it, and the row must say `não salvo` instead of looking stored.
 *
 *  `'unset'` exists ONLY here, while a removal is in flight: the server never
 *  stores it. Painting the row as unlabelled the instant the owner clicks made
 *  "the delete landed" indistinguishable from "the delete is queued" - measured
 *  2026-11-27, the served gate read the route before the DELETE and saw the row
 *  still there. A pending removal is a state, so the row carries it. */
interface StoredVerdict {
  verdict: 'keep' | 'reject' | 'unset';
  saved: boolean;
}

/** One bounded arc of the broadcast, from the same moments payload. Long-range
 *  continuity (the same rare thread at hour 1 and hour 7) is grouped into these
 *  by `MAX_EVENT_SEC`, and each carries the reason its adjacent spans agree on.
 *  Without this the arcs existed only in the JSON: measured 2026-11-27, the
 *  panel rendered 65 spans and zero of the 11 events. */
export interface MomentEvent {
  event_id: number;
  start_sec: number;
  end_sec: number;
  theme: string;
  reasons?: string[];
  spans?: unknown[];
}

/** A region the detector left out, from GET .../dropped. Sorted by how close
 *  it came to the seed floor (1.0 would have been a moment). */
export interface DroppedGap {
  start_sec: number;
  end_sec: number;
  why: string;
  score_vs_seed_floor: number;
  growth_vs_end_floor: number;
  reasons: string[];
  evidence?: Record<string, unknown>;
}

/** A seed a detector rule refused; `decision` names that rule. */
export interface DroppedSeed {
  start_sec: number;
  end_sec: number;
  decision: string;
  reasons: string[];
  score_vs_seed_floor: number;
  evidence?: Record<string, unknown>;
}

export interface DroppedReport {
  platform: string;
  video_id: string;
  duration_sec: number;
  counts: Record<string, number>;
  kept: unknown[];
  refused_seeds: DroppedSeed[];
  gaps: DroppedGap[];
  thresholds: { seed_floor: number; end_floor: number };
  summary: {
    bins: number;
    kept_spans: number;
    refused_seeds: number;
    gap_regions: number;
    covered_sec: number;
    dropped_sec: number;
    covered_pct: number;
  };
}

/** The exported selection: spans the owner has not cut. */
export type KeptSpan = MomentSpan;

function spanKey(span: MomentSpan): string {
  return `${span.start_sec}:${span.end_sec}`;
}

/** m:ss for the dropped report. `formatHmsFull` renders HH:MM:SS. */
function mmss(sec: number): string {
  const whole = Math.max(0, Math.floor(Number(sec) || 0));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
}

export interface HeatmapBucket {
  t: number;
  n: number;
  u: number;
}

export interface HeatmapMessage {
  username: string;
  text: string;
  platform: string;
  at_sec: number;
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
  /** Messages contributed by each platform. */
  by_platform?: Record<string, number>;
  /** Backfill status. An empty heatmap is NOT proof that no chat exists:
   *  `running` means a fetch is in flight or owed. */
  backfill?: 'running' | 'done' | 'idle' | string;
  backfill_progress?: number;
}

interface VodHeatmapProps {
  platform: string | null;
  videoId: string | null;
  /** Total duration when the host already knows it (skips a second query). */
  durationSec?: number | null;
  /** Click-a-moment: seek the host's player. Absent → the map is read-only. */
  onSeek?: (offsetSec: number) => void;
  height?: number;
  /** The host's pointer over its slider: px from the strip's left edge and the
   *  second under it. The strip never listens to the mouse itself so the
   *  slider keeps its drag/click behaviour. */
  hover?: { x: number; sec: number } | null;
  /** Current kept spans, reported on load and after every cut/restore. */
  onKeptSpansChange?: (spans: KeptSpan[]) => void;
}

const BAR_MIN_PX = 1;

/** Positive buckets never disappear into a flat line; a ZERO bucket is flat.
 *  Owner 2026-11-26: "even when there's low traffic of chat messages, because
 *  those waves are important as well" — a linear share makes 3 of 60 messages
 *  a 5 % sliver, so the low-traffic shape is invisible on a 44 px strip. */
export const WAVE_FLOOR_SHARE = 0.25;
export const HOT_SHARE = 0.55;

/** Height as a share of strip height. log1p lifts the low end (3 vs 60
 *  messages clears the floor) while keeping the busiest bucket full height. */
export function waveHeightShare(value: number, peak: number): number {
  if (!(value > 0) || !(peak > 0)) return 0;
  return Math.max(
    WAVE_FLOOR_SHARE,
    Math.min(1, Math.log1p(value) / Math.log1p(peak)),
  );
}

/** Rows in every bucket that intersects a hover window. The server emits one
 *  bucket per `bucket_sec` starting at a multiple of it; a 30 s window spans
 *  3-4 of them, so reading one bucket (or averaging over a wider band) can
 *  answer 0 while the displayed window is full of messages. */
export function hoverWindowCount(
  buckets: HeatmapBucket[],
  bucketSec: number,
  hoverSec: number,
  windowSec = 30,
): number {
  const step = bucketSec > 0 ? bucketSec : 10;
  const from = hoverSec - windowSec / 2;
  const to = hoverSec + windowSec / 2;
  let sum = 0;
  for (const b of buckets) {
    // A bucket owns [t, t + step): compare the SPANS, not just their starts.
    if (b.t < to && b.t + step > from) sum += b.n;
  }
  return sum;
}

/** Messages the popup must report for a hovered second, and the window that
 *  number was summed over (so "N/min" divides by the window actually used).
 *
 *  WHY the widening exists (owner, 2026-11-24: *"nao e pra aparecer 'no
 *  messages here' se tiver mensagem"*): the waves are drawn from `curve`,
 *  which `archive_db.chat_heatmap` smooths with a 60 s triangular kernel —
 *  at 10 s buckets `curve[i]` sums `counts[i-3..i+3]`, i.e. the support spans
 *  `60 + bucketSec` seconds. A bucket can therefore paint a raised wave while
 *  every bucket in the LOCAL 30 s window has `n = 0`; printing "0 messages"
 *  there contradicts the wave under the cursor. So: keep the 30 s sum while
 *  it has rows, and only when it is empty AND the hovered bucket's curve is
 *  positive, widen once to the kernel's own support. The window is derived
 *  from the same payload the waves are drawn from (and matches the chat
 *  query's `bucketSec * 12` fallback at 10 s buckets, ~120 s is the ASK; this
 *  is the SUM, which must stay inside the kernel). */
export function hoverCountForHover(
  buckets: HeatmapBucket[],
  curve: number[],
  bucketSec: number,
  hoverSec: number,
  localWindowSec = 30,
): { count: number; windowSec: number } {
  const step = bucketSec > 0 ? bucketSec : 10;
  const local = hoverWindowCount(buckets, step, hoverSec, localWindowSec);
  if (local > 0) return { count: local, windowSec: localWindowSec };
  // The widened window is the kernel support, centred on the hovered BUCKET
  // (the curve is indexed by bucket): [t - 30, t + 40) at a 10 s step.
  const index = Math.max(0, Math.floor(hoverSec / step));
  // `!(x > 0)` also refuses NaN and an index past the curve's end.
  if (!(curve[index] > 0)) return { count: 0, windowSec: localWindowSec };
  const windowSec = 60 + step;
  const center = index * step + step / 2;
  const count = hoverWindowCount(buckets, step, center, windowSec);
  return { count, windowSec };
}

export default function VodHeatmap({
  platform,
  videoId,
  durationSec,
  onSeek,
  height = 14,
  hover,
  onKeptSpansChange,
}: VodHeatmapProps) {
  const { t } = useI18n();
  const [data, setData] = useState<HeatmapPayload | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setData(null);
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
        if (ac.signal.aborted) return;
        // A HALF payload must not throw where a curve is read. Measured
        // 2026-11-24: a `{}` response (proxy error path in the popup tests)
        // made `data.curve.length` throw during render, which unmounted the
        // whole explore popup — heatmap, transport and plugin gates gone.
        setData({
          ...p,
          curve: Array.isArray(p?.curve) ? p.curve : [],
          buckets: Array.isArray(p?.buckets) ? p.buckets : [],
          moments: Array.isArray(p?.moments) ? p.moments : [],
          total_rows: Number(p?.total_rows) || 0,
          bucket_sec: Number(p?.bucket_sec) || 10,
        });
      })
      .catch(() => {
        if (!ac.signal.aborted) setData(null);
      });
    return () => ac.abort();
  }, [platform, videoId, durationSec]);

  // ── Detector spans: cut/restore selection ────────────────────────────────
  // The heatmap's own `moments` are peak bumps, not spans, so the detector
  // gets its own request and its own state. A malformed answer leaves the
  // panel empty instead of throwing during render (same rule as `data`).
  const [detected, setDetected] = useState<MomentSpan[]>([]);
  const [events, setEvents] = useState<MomentEvent[]>([]);
  const [cutKeys, setCutKeys] = useState<Set<string>>(() => new Set());
  // A detector that RAISED is not a broadcast with no moments. The route tags
  // the failure (`detail.degraded = {stage, reason}`), so the panel prints the
  // stage instead of an empty list the owner would read as "nothing here".
  const [degraded, setDegraded] = useState<string | null>(null);
  // Per-span verdicts: the owner's own label on a span the detector kept.
  // `saved` is the only thing separating "the server has this" from the
  // local-only fallback the UI paints as `não salvo` — a failed POST must
  // never read as a stored label (the tuning loop would learn from a write
  // that never happened).
  const [verdicts, setVerdicts] = useState<Map<string, StoredVerdict>>(() => new Map());
  useEffect(() => {
    setDetected([]);
    setEvents([]);
    setCutKeys(new Set());
    setVerdicts(new Map());
    setDegraded(null);
    if (!platform || !videoId) return;
    const ac = new AbortController();
    apiGet<{ spans?: MomentSpan[]; events?: MomentEvent[]; verdicts?: WireVerdict[] }>(
      `/api/preview/moments/${platform}/${encodeURIComponent(videoId)}`,
      { signal: ac.signal },
    )
      .then((p) => {
        if (ac.signal.aborted) return;
        const stored = new Map<string, StoredVerdict>();
        for (const v of Array.isArray(p?.verdicts) ? p.verdicts : []) {
          if (v?.verdict !== 'keep' && v?.verdict !== 'reject') continue;
          stored.set(`${Number(v.start_sec) || 0}:${Number(v.end_sec) || 0}`, {
            verdict: v.verdict,
            saved: true,
          });
        }
        setVerdicts(stored);
        const rows = Array.isArray(p?.spans) ? p.spans : [];
        setDetected(rows.map((s) => ({
          start_sec: Number(s?.start_sec) || 0,
          end_sec: Number(s?.end_sec) || 0,
          duration_sec: Number(s?.duration_sec) || 0,
          title: typeof s?.title === 'string' ? s.title : '',
          continuity: Number(s?.continuity) || 0,
          continues: Boolean(s?.continues),
          score: Number(s?.score) || 0,
          reasons: Array.isArray(s?.reasons) ? s.reasons : [],
          evidence: s?.evidence ?? {},
          bridged: Array.isArray(s?.bridged) ? s.bridged : [],
        })));
        const arcs = Array.isArray(p?.events) ? p.events : [];
        setEvents(arcs.map((e, i) => ({
          event_id: Number(e?.event_id) || i + 1,
          start_sec: Number(e?.start_sec) || 0,
          end_sec: Number(e?.end_sec) || 0,
          theme: typeof e?.theme === 'string' ? e.theme : '',
          reasons: Array.isArray(e?.reasons) ? e.reasons : [],
          spans: Array.isArray(e?.spans) ? e.spans : [],
        })));
      })
      .catch((err: unknown) => {
        if (ac.signal.aborted) return;
        setDetected([]);
        const marker = (err as { detail?: { degraded?: { stage?: unknown; reason?: unknown } } })
          ?.detail?.degraded;
        const stage = typeof marker?.stage === 'string' ? marker.stage : null;
        const reason = typeof marker?.reason === 'string' ? marker.reason : null;
        setDegraded([stage, reason].filter(Boolean).join(' — ') || 'momentos indisponíveis');
      });
    return () => ac.abort();
  }, [platform, videoId]);

  // ── "deixado de fora": what the detector left out ──────────────────────
  // Its own state and request: a failed report only disables this section,
  // never the kept spans the owner cuts/restores in the panel above.
  const [dropped, setDropped] = useState<DroppedReport | null>(null);
  const [droppedUnavailable, setDroppedUnavailable] = useState(false);
  // The dropped route carries the same `degraded` marker as the kept one; a
  // report that raised must name its stage here too, not read as "indisponível"
  // (the sibling of the panel chip, same 500 body).
  const [droppedDegraded, setDroppedDegraded] = useState<string | null>(null);
  useEffect(() => {
    setDropped(null);
    setDroppedUnavailable(false);
    setDroppedDegraded(null);
    if (!platform || !videoId) return;
    const ac = new AbortController();
    apiGet<DroppedReport>(
      `/api/preview/moments/${platform}/${encodeURIComponent(videoId)}/dropped`,
      { signal: ac.signal },
    )
      .then((p) => {
        if (ac.signal.aborted) return;
        if (typeof p?.summary?.covered_pct !== 'number') {
          setDroppedUnavailable(true);
          return;
        }
        setDropped({
          ...p,
          gaps: Array.isArray(p.gaps) ? p.gaps : [],
          refused_seeds: Array.isArray(p.refused_seeds) ? p.refused_seeds : [],
          summary: {
            ...p.summary,
            covered_pct: Number(p.summary.covered_pct) || 0,
            dropped_sec: Number(p.summary.dropped_sec) || 0,
          },
        });
      })
      .catch((err: unknown) => {
        if (ac.signal.aborted) return;
        setDroppedUnavailable(true);
        const marker = (err as { detail?: { degraded?: { stage?: unknown; reason?: unknown } } })
          ?.detail?.degraded;
        const stage = typeof marker?.stage === 'string' ? marker.stage : null;
        const reason = typeof marker?.reason === 'string' ? marker.reason : null;
        setDroppedDegraded([stage, reason].filter(Boolean).join(' — ') || null);
      });
    return () => ac.abort();
  }, [platform, videoId]);

  const kept = useMemo(
    () => detected.filter((s) => !cutKeys.has(spanKey(s))),
    [detected, cutKeys],
  );
  const onKeptRef = useRef(onKeptSpansChange);
  onKeptRef.current = onKeptSpansChange;
  // Report the selection upward when a host asked for it. The EXPORT control
  // does not depend on this callback: measured in a real browser 2026-11-27,
  // the owner's page wires no `onKeptSpansChange`, so gating the button on
  // "a host consumed a selection" hid the payoff on the only surface he uses.
  useEffect(() => {
    onKeptRef.current?.(kept);
  }, [kept]);

  // An arc is a control, not a label: cutting "hour 7" must be one click, and
  // the membership is resolved by TIME (a span belongs to the arc that covers
  // it), so the panel never depends on an index shape the route could change.
  const eventSpans = (ev: MomentEvent) =>
    detected.filter((s) => s.start_sec >= ev.start_sec - 0.5 && s.end_sec <= ev.end_sec + 0.5);
  const toggleEvent = (ev: MomentEvent) => {
    const members = eventSpans(ev);
    if (members.length === 0) return;
    const allKept = members.every((s) => !cutKeys.has(spanKey(s)));
    setCutKeys((prev) => {
      const next = new Set(prev);
      for (const s of members) {
        if (allKept) next.add(spanKey(s));
        else next.delete(spanKey(s));
      }
      return next;
    });
  };

  // Per-span verdicts. The control flips at once and only a route answer
  // makes it `saved`: the tuning loop must never read a label the server does
  // not hold, so a failed POST leaves `não salvo` on the row.
  const verdictSeq = useRef<Map<string, number>>(new Map());
  const setSpanVerdict = (span: MomentSpan, next: 'keep' | 'reject' | 'unset') => {
    if (!platform || !videoId) return;
    const key = spanKey(span);
    const seq = (verdictSeq.current.get(key) ?? 0) + 1;
    verdictSeq.current.set(key, seq);
    const before = verdicts.get(key) ?? null;
    const shown: StoredVerdict = { verdict: next, saved: false };
    const put = (value: StoredVerdict | null) => {
      setVerdicts((cur) => {
        const map = new Map(cur);
        if (value) map.set(key, value);
        else map.delete(key);
        return map;
      });
    };
    put(shown);
    apiPost(
      `/api/preview/moments/${platform}/${encodeURIComponent(videoId)}/verdict`,
      { start_sec: span.start_sec, end_sec: span.end_sec, verdict: next },
    )
      .then(() => {
        // A newer click owns this row's state; its answer is the truth.
        if (verdictSeq.current.get(key) !== seq) return;
        put(next === 'unset' ? null : { verdict: next, saved: true });
      })
      .catch(() => {
        if (verdictSeq.current.get(key) !== seq) return;
        // The click stays on screen (the owner must see what he asked for),
        // marked unsaved. A failed REMOVAL restores the stored label, because
        // "unset" that never reached the server is still in the table.
        put(next === 'unset' ? before : shown);
      });
  };

  const verdictCounts = useMemo(() => {
    let rejected = 0;
    let unsaved = 0;
    // Only spans the panel is showing: a verdict left in the table for a span
    // the detector no longer emits is not a `descartado` the owner can see.
    for (const s of detected) {
      const v = verdicts.get(spanKey(s));
      if (!v) continue;
      if (v.verdict === 'reject') rejected += 1;
      if (!v.saved) unsaved += 1;
    }
    return { rejected, unsaved };
  }, [detected, verdicts]);

  const exportSelection = () => {
    const payload = {
      video_id: videoId,
      platform,
      spans: kept,
      total_sec: (durationSec && durationSec > 0 ? durationSec : data?.duration_sec) || 0,
      generated_at: new Date().toISOString(),
    };
    const blob = new Blob([JSON.stringify(payload)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `moments-${videoId}-selecao.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    // Revoking on the same tick can cancel a download the browser has not
    // even started: measured 2026-11-27, the real Chrome emitted no download
    // event at all until this moved off the click's own task.
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const topGaps = useMemo(
    () => dropped
      ? [...dropped.gaps]
          .sort((a, b) => (Number(b?.score_vs_seed_floor) || 0) - (Number(a?.score_vs_seed_floor) || 0))
          .slice(0, 8)
      : [],
    [dropped],
  );
  const refusedCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const seed of dropped?.refused_seeds ?? []) {
      const decision = String(seed?.decision ?? 'unknown');
      counts.set(decision, (counts.get(decision) ?? 0) + 1);
    }
    return [...counts.entries()];
  }, [dropped]);

  // ── Hover text: WHAT the chat was saying at that second ──────────────────
  // Debounced and abortable: dragging the cursor along the slider must not fire
  // a request per pixel, and the answer for an abandoned second is worthless.
  const [messages, setMessages] = useState<HeatmapMessage[]>([]);
  const [msgLoading, setMsgLoading] = useState(false);
  const hoverSec = hover?.sec ?? null;
  // The server buckets with CAST(offset_sec / step AS INTEGER), so a hover at
  // 25 s belongs to the bucket starting at 20 s. Math.round asked for the
  // NEXT bucket's centre and moved the 30 s window off the hovered second.
  const hoverBucket = hoverSec != null && data ? Math.floor(hoverSec / data.bucket_sec) : null;
  // WHICH BUCKET THE LOADED ROWS BELONG TO. Owner, 2026-11-24: *"nao é pra
  // aparecer 'no messages here' se tiver mensagem. se tem mensagem, é pra dar
  // display na hora"*. `messages` is replaced per bucket, so the empty state
  // must only speak for the bucket it actually answered — otherwise every
  // pointer move painted "no messages right here" during the 220 ms debounce.
  const [msgFor, setMsgFor] = useState<number | null>(null);
  useEffect(() => {
    if (hoverBucket == null || !platform || !videoId || !data?.total_rows) {
      setMessages([]);
      setMsgFor(null);
      setMsgLoading(false);
      return;
    }
    const bucketSec = data.bucket_sec;
    const at = hoverBucket * bucketSec;
    // MEASURED 2026-11-26 on the real archive (xqc VODs, 3 454 sampled
    // hover seconds): 28 seconds had ZERO raw rows and ZERO smoothed curve in
    // their bucket, yet 8 messages sat in the 120 s window. The old `hasHeat`
    // gate printed "no messages right here" for every one of them. A 60 s
    // smoothing kernel can neither prove nor disprove words at a second, so
    // only the chat query may decide — always widen once before empty.
    // Loading starts with the question, not with the debounce, and stays on
    // through the retry so `msgFor` only marks a bucket whose last answer was
    // empty.
    setMsgLoading(true);
    const ac = new AbortController();
    const timer = window.setTimeout(() => {
      const ask = (windowSec: number) => {
        const qs = new URLSearchParams({
          at: String(at),
          window: String(windowSec),
          limit: '8',
        });
        return apiGet<{ messages: HeatmapMessage[] }>(
          `/api/preview/heatmap/${platform}/${encodeURIComponent(videoId)}/chat?${qs}`,
          { signal: ac.signal },
        );
      };
      void (async () => {
        try {
          let found = (await ask(bucketSec * 3)).messages ?? [];
          if (!found.length && !ac.signal.aborted) {
            found = (await ask(bucketSec * 12)).messages ?? [];
          }
          if (!ac.signal.aborted) {
            setMessages(found);
            setMsgFor(hoverBucket);
            setMsgLoading(false);
          }
        } catch {
          if (!ac.signal.aborted) {
            setMessages([]);
            setMsgFor(hoverBucket);
            setMsgLoading(false);
          }
        }
      })();
    }, 120);
    return () => {
      window.clearTimeout(timer);
      ac.abort();
    };
  }, [hoverBucket, platform, videoId, data?.bucket_sec, data?.total_rows]);

  const peak = useMemo(() => {
    const curve = data?.curve;
    if (!curve || !curve.length) return 1;
    // MEASURED 2026-11-24 on :7905 (X40Q4Ip-WNo): the REAL curve peaks at 0.81,
    // so a divisor clamped to 1 made the tallest wave 19.44 px in a 24 px strip.
    // The share is against the curve's ACTUAL peak, whatever its scale.
    return Math.max(...curve);
  }, [data]);

  // The strip's OWN width, not `window.innerWidth`. MEASURED 2026-11-24 on the
  // explore popup: the host row is 114 px wide while the viewport is 1349, so
  // the viewport-based downsample asked for 182 bars in 114 px, every one of
  // them measured 0 px wide, and the waves never painted (`h:1.5px, w:0`).
  const hostRef = useRef<HTMLDivElement>(null);
  const [hostW, setHostW] = useState(0);
  const [hostH, setHostH] = useState(0);
  useEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    const read = () => {
      const box = el.getBoundingClientRect();
      setHostW(box.width);
      setHostH(box.height);
    };
    read();
    if (typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const shown = useMemo(() => {
    if (!data) return [];
    // Downsample so the DOM stays honest at ANY width: never more bars than
    // pixels allow, taking the MAX of each group so a spike survives.
    const n = data.curve.length;
    if (!n) return [];
    const width = hostW > 0 ? hostW : 320;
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
  }, [data, hostW]);

  // No broadcast id → nothing. The container stays mounted (it is the width
  // probe) but paints no map until a curve with rows exists, so a slider is
  // never decorated with an empty frame.
  if (!platform || !videoId) return null;
  const drawable = !!data && !!data.total_rows && shown.length > 0;
  const hoverT = hoverSec ?? 0;
  const bucketSec = data?.bucket_sec ?? 10;
  // The hovered window is the SAME 30 s window the chat query asks about.
  // Sum every bucket it intersects; averaging over a ±3-bucket band diluted
  // a full window and printed 0/min for a quiet one. When that local window
  // is empty but the drawn wave is raised, widen once to the kernel's own
  // support (see `hoverCountForHover`) — a raised wave must never print
  // "0 messages", and "N/min" divides by the window actually summed.
  const hoverLocalWindowSec = bucketSec * 3;
  const hovered = data && hoverSec != null
    ? hoverCountForHover(data.buckets, data.curve, bucketSec, hoverSec, hoverLocalWindowSec)
    : { count: 0, windowSec: hoverLocalWindowSec };
  const hoverCount = hovered.count;
  const hoverMin = hoverCount * (60 / hovered.windowSec);

  return (
    <div
      ref={hostRef}
      data-vod-heatmap="inline"
      className="pointer-events-none absolute inset-x-0 bottom-0"
      style={{ height }}
    >
      {drawable && (
      // No `gap-px`: measured on a 114 px host, 114 one-pixel bars plus 114
      // pixel gaps cannot fit, so flex shrank every bar to 0 and the strip
      // painted nothing.
      <div aria-hidden="true" className="absolute inset-0 flex items-end overflow-hidden">
        {shown.map((b, i) => {
          // HEIGHT IS A PERCEPTUAL SHARE OF THE BUSIEST BUCKET, drawn across
          // the strip's OWN measured height. Owner, 2026-11-24 → 2026-11-26:
          // "as waves tem que ser bem faceis de ver/spottar... mesmo que a
          // QUANTIDADE de chat seja baixa" and "as waves do heatmap estao
          // minusculas, deviam ser bem maiores". A log scale plus a 25 %
          // floor keeps a 3-message bucket readable beside 60 messages; a
          // ZERO bucket stays flat so an empty second never looks busy.
          const strip = hostH > 0 ? hostH : height;
          const share = peak > 0 ? Math.min(1, b.v / peak) : 0;
          const h = waveHeightShare(b.v, peak) * strip;
          const hot = share >= HOT_SHARE;
          return (
            <div
              key={i}
              style={{
                height: h,
                flex: '1 1 0',
                minWidth: 0,
                background: hot
                  ? 'color-mix(in srgb, var(--warning, #e8a33d) 90%, transparent)'
                  : 'color-mix(in srgb, var(--accent, #4a9eff) 75%, transparent)',
              }}
            />
          );
        })}
      </div>
      )}
      {drawable && events.length > 0 && (() => {
        const total = (durationSec && durationSec > 0 ? durationSec : data?.duration_sec) || 0;
        if (!(total > 0)) return null;
        return (
          <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 top-0 h-[3px]">
            {events.map((ev, i) => {
              const left = Math.max(0, Math.min(100, (ev.start_sec / total) * 100));
              const width = Math.max(0.4, Math.min(100, (ev.end_sec / total) * 100) - left);
              return (
                <div
                  key={ev.event_id}
                  data-event-band={ev.event_id}
                  title={`${ev.theme || 'event'} · ${formatHmsFull(ev.start_sec)}–${formatHmsFull(ev.end_sec)}`}
                  className="absolute top-0 h-full"
                  style={{ left: `${left}%`, width: `${width}%`, background: `var(--c${(i % 6) + 1})` }}
                />
              );
            })}
          </div>
        );
      })()}
      {drawable && kept.length > 0 && (
        <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 bottom-0 h-full">
          {kept.map((s) => {
            const total = (durationSec && durationSec > 0 ? durationSec : data?.duration_sec) || 0;
            if (!(total > 0)) return null;
            const left = Math.max(0, Math.min(100, (s.start_sec / total) * 100));
            const width = Math.max(0, Math.min(100, (s.end_sec / total) * 100) - left);
            return (
              <div
                key={spanKey(s)}
                data-moment-marker
                title={s.title || formatHmsFull(s.start_sec)}
                className="absolute top-0 h-full"
                style={{
                  left: `${left}%`,
                  width: `${width}%`,
                  borderLeft: '1px solid var(--warning, #e8a33d)',
                  borderRight: '1px solid var(--warning, #e8a33d)',
                  background: 'color-mix(in srgb, var(--warning, #e8a33d) 18%, transparent)',
                }}
              />
            );
          })}
        </div>
      )}
      {hover && drawable && (
        <div
          aria-hidden="true"
          data-heatmap-popup
          // Follows the pointer: pinned to the hovered px and clamped inside the
          // host so a popup at either end still reads.
          className="absolute bottom-full mb-1 z-40 w-[250px] -translate-x-1/2 border border-zinc-600 bg-zinc-950/95 px-2 py-1 text-[10px] font-mono shadow-lg"
          style={{ left: `clamp(130px, ${hover.x}px, calc(100% - 130px))` }}
        >
          <div className="flex items-center gap-1 text-zinc-300 pb-0.5">
            <span>{formatHmsFull(hoverT)}</span>
            <span className="text-zinc-500">·</span>
            <span>{t('{n} messages', { n: hoverCount })}</span>
            <span className="text-zinc-500">·</span>
            <span>{Math.round(hoverMin)}/min</span>
            {onSeek ? <span className="text-zinc-500">· {t('click to jump')}</span> : null}
          </div>
          {/* One line per row, auto height, flex column: the previous fixed
              max-height list drew rows on top of each other once a stream had
              many messages (owner: "when theres many msgs, the msgs bugs/renders
              bad"). */}
          {msgLoading && <div className="text-zinc-500 py-0.5">{t('loading messages…')}</div>}
          {!msgLoading && msgFor === hoverBucket && hoverCount === 0 && messages.length === 0 && (
            <div className="text-zinc-500 py-0.5">{t('no messages right here')}</div>
          )}
          {messages.slice(0, 8).map((m, i) => (
            <div key={i} className="flex items-center gap-1 py-0.5 leading-tight min-w-0">
              {/* Logo, never the platform's name: owner, 2026-11-24 — the row
                  said "twitch" where the icon belongs. */}
              <PlatformVodIcon platform={m.platform} className="w-2.5 h-2.5" />
              <span className="text-zinc-400 shrink-0 max-w-[90px] truncate">{m.username}:</span>
              <span className="text-zinc-100 truncate">{m.text}</span>
            </div>
          ))}
        </div>
      )}
      {/* A detector that raised produces ZERO spans, so a marker inside the
          panel above would never render — the panel is gated on spans. The
          chip therefore stands on its own: no panel, but not silence either. */}
      {degraded && (
        <div
          data-moments-degraded
          className="pointer-events-none absolute bottom-full right-0 z-50 w-[280px] border border-amber-700 bg-zinc-950/95 p-1 text-[10px] font-mono text-amber-400"
        >
          detector falhou: {degraded}
        </div>
      )}
      {detected.length > 0 && (
        <div
          data-moment-panel
          className="pointer-events-auto absolute bottom-full right-0 z-50 h-[140px] w-[280px] overflow-y-auto border border-zinc-700 bg-zinc-950/95 p-1 text-[10px] font-mono shadow-lg"
        >
          <div className="flex flex-wrap items-center gap-x-2 pb-0.5 text-zinc-400">
            <span>{t('moments')} · {kept.length}/{detected.length}</span>
            {kept.length > 0 && (
              <button
                type="button"
                data-action="export"
                onClick={exportSelection}
                className="border border-zinc-600 px-1 text-zinc-200 hover:border-zinc-300"
              >
                exportar seleção ({kept.length})
              </button>
            )}
            {/* The label the tuning loop reads: how many kept moments the
                owner marked worthless. A value that never reached the server
                says so, because a rejected span the tuning ignored is worse
                than no label at all. */}
            <span data-verdict-count className="text-zinc-400">
              descartados {verdictCounts.rejected}
            </span>
            {verdictCounts.unsaved > 0 && (
              <span data-verdict-unsaved-count className="text-amber-400">
                {verdictCounts.unsaved} {verdictCounts.unsaved === 1 ? 'não salvo' : 'não salvos'}
              </span>
            )}
          </div>
          {events.length > 0 && (
            <div className="flex flex-wrap gap-1 border-t border-zinc-800 py-0.5">
              {events.map((ev, i) => {
                const members = eventSpans(ev);
                const allKept = members.length > 0 && members.every((s) => !cutKeys.has(spanKey(s)));
                return (
                  <button
                    key={ev.event_id}
                    type="button"
                    data-event-chip={ev.event_id}
                    data-event-kept={allKept}
                    title={ev.reasons?.join(', ') || ev.theme}
                    onClick={() => toggleEvent(ev)}
                    className="flex items-center gap-1 border border-zinc-700 px-1 text-[9px] text-zinc-200 hover:border-zinc-300"
                  >
                    <span aria-hidden="true" className="inline-block h-1.5 w-1.5" style={{ background: `var(--c${(i % 6) + 1})` }} />
                    <span>{ev.theme || `evento ${ev.event_id}`}</span>
                    <span className="text-zinc-500">{formatHmsFull(ev.start_sec)}</span>
                  </button>
                );
              })}
            </div>
          )}
          {detected.map((s) => {
            const isKept = !cutKeys.has(spanKey(s));
            const verdict = verdicts.get(spanKey(s));
            return (
              <div
                key={spanKey(s)}
                data-moment-span
                data-kept={isKept}
                data-start-sec={s.start_sec}
                data-verdict={verdict?.verdict}
                data-verdict-saved={verdict ? String(verdict.saved) : undefined}
                className="flex flex-wrap items-center gap-1 border-t border-zinc-800 py-0.5"
              >
                <span className="shrink-0 text-zinc-200">
                  {formatHmsFull(s.start_sec)}–{formatHmsFull(s.end_sec)}
                </span>
                <span data-moment-title className="min-w-0 flex-1 basis-0 truncate text-zinc-100">
                  {s.title || formatHmsFull(s.start_sec)}
                </span>
                {s.continues ? (
                  <span
                    data-moment-chevron
                    aria-hidden="true"
                    title={t('continues to next moment')}
                    className="shrink-0"
                    style={{ color: 'var(--warning, #e8a33d)' }}
                  >
                    →
                  </span>
                ) : null}
                <span className="shrink-0 text-zinc-500">{s.score.toFixed(2)}</span>
                {/* `min-w-0` is what lets a long reason set SHRINK. Without
                    it the span holds its full text width in the 280 px panel
                    and pushes cut/keep/reject off the row — measured
                    2026-11-27 on the unsaved arm: the label fit, the buttons
                    did not (`cut` was the last thing visible). */}
                <span className="min-w-0 flex-1 basis-0 truncate text-zinc-500">
                  {s.reasons.length ? s.reasons.join(', ') : t('no reasons')}
                </span>
                {/* Cut/restore is the ONLY `data-action` in the row. The
                    verdict buttons use `data-verdict-action` because
                    scripts/verify-control-panel.mjs resolves
                    `button[data-action]` as THE cut control: three matches
                    turned that gate into a Playwright strict-mode violation
                    (measured 2026-11-27, VERDICT FAIL 2/9). One attribute,
                    one meaning. */}
                <button
                  type="button"
                  data-action={isKept ? 'cut' : 'restore'}
                  aria-label={`${isKept ? t('cut') : t('restore')} ${formatHmsFull(s.start_sec)}`}
                  onClick={() => {
                    const key = spanKey(s);
                    setCutKeys((prev) => {
                      const next = new Set(prev);
                      if (next.has(key)) next.delete(key);
                      else next.add(key);
                      return next;
                    });
                  }}
                  className="ml-auto shrink-0 border border-zinc-600 px-1 text-zinc-200 hover:border-zinc-300"
                >
                  {isKept ? t('cut') : t('restore')}
                </button>
                <button
                  type="button"
                  data-verdict-action="keep"
                  aria-label={`${t('keep moment')} ${formatHmsFull(s.start_sec)}`}
                  aria-pressed={verdict?.verdict === 'keep'}
                  onClick={() => setSpanVerdict(s, verdict?.verdict === 'keep' ? 'unset' : 'keep')}
                  className={`shrink-0 border px-1 hover:border-emerald-400 ${
                    verdict?.verdict === 'keep'
                      ? 'border-emerald-500 text-emerald-300'
                      : 'border-zinc-600 text-zinc-200'
                  }`}
                >
                  ✓
                </button>
                <button
                  type="button"
                  data-verdict-action="reject"
                  aria-label={`${t('reject moment')} ${formatHmsFull(s.start_sec)}`}
                  aria-pressed={verdict?.verdict === 'reject'}
                  onClick={() => setSpanVerdict(s, verdict?.verdict === 'reject' ? 'unset' : 'reject')}
                  className={`shrink-0 border px-1 hover:border-amber-400 ${
                    verdict?.verdict === 'reject'
                      ? 'border-amber-500 text-amber-300'
                      : 'border-zinc-600 text-zinc-200'
                  }`}
                >
                  ✕
                </button>
                {/* `basis-full` puts the label on its OWN line AFTER the
                    controls: measured 2026-11-27 in the 280 px panel, sharing
                    the line with keep/reject pushed them out of the row (and
                    a plain wrap moved only the ✕), so the one state the
                    tuning loop must never mistake for stored would have been
                    the state whose controls vanished. */}
                {verdict && !verdict.saved && (
                  <span data-verdict-unsaved className="basis-full text-amber-400">
                    {verdict.verdict === 'reject' ? 'descartado (não salvo)' : 'não salvo'}
                  </span>
                )}
              </div>
            );
          })}
        {(dropped || droppedUnavailable) && (
          <div data-dropped-panel className="border-t border-zinc-700 pt-0.5">
            <div className="pb-0.5 text-zinc-400">deixado de fora</div>
            {droppedUnavailable ? (
              <div data-dropped-unavailable className="text-zinc-500">
                {droppedDegraded
                  ? `deixado de fora: detector falhou — ${droppedDegraded}`
                  : 'deixado de fora: indisponível'}
              </div>
            ) : dropped ? (
              <>
                <div data-dropped-summary className="text-zinc-300">
                  {Math.round(dropped.summary.covered_pct)}% coberto · {Math.round(dropped.summary.dropped_sec)} s deixado de fora
                </div>
                {topGaps.map((g, i) => (
                  <div key={`${g.start_sec}:${g.end_sec}:${i}`} data-dropped-gap className="py-0.5 text-zinc-300">
                    {mmss(g.start_sec)}–{mmss(g.end_sec)} · {g.why} · {(Number(g.score_vs_seed_floor) || 0).toFixed(2)}× do piso · {(Array.isArray(g.evidence?.distinctive_tokens) ? g.evidence.distinctive_tokens : []).slice(0, 3).join(', ')}
                  </div>
                ))}
                {dropped.gaps.length > topGaps.length && (
                  <div data-dropped-overflow className="text-zinc-500">+{dropped.gaps.length - topGaps.length}</div>
                )}
                {refusedCounts.map(([decision, count]) => (
                  <div key={decision} data-dropped-refused className="text-zinc-400">
                    {decision}: {count}
                  </div>
                ))}
              </>
            ) : null}
          </div>
        )}
        </div>
      )}
    </div>
  );
}
