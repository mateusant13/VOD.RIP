/**
 * YouTube VOD captions on/off, using the SAME overlay as live transcription.
 *
 * The backend already has the caption track (`GET /api/subtitles`): manual
 * tracks preferred over auto, en/pt/es, cached and single-flighted. This
 * component maps those rows onto the preview video clock and hands the
 * revealed lines to CaptionOverlay — the component the live player paints —
 * so both surfaces have identical capture styling, reveal and drag behaviour.
 * No new endpoint, model or audio pass is involved.
 */
import { useEffect, useMemo, useState } from 'react';
import { Captions } from 'lucide-react';
import { apiGet } from '../hooks/useApiClient';
import { usePreviewTime } from '../hooks/usePreviewTime';
import { t } from '../i18n';
import CaptionOverlay from './CaptionOverlay';
import { captionCueOf, captionVisibleLines } from '../captionCues';

interface CaptionRow { offset_sec: number; text: string }
interface CaptionPayload {
  has_subtitles: boolean;
  lang?: string;
  source?: string;
  rows: CaptionRow[];
}

const CACHE_MAX = 8;
const cache = new Map<string, CaptionPayload>();
const inFlight = new Map<string, Promise<CaptionPayload | null>>();
const FONT_KEY = 'vodrip.live.captionFontSize';
const CC_ON = 'border-2 border-white bg-white text-black p-1.5 hover:bg-zinc-200 hover:text-black';
const CC_OFF = 'border-2 border-white bg-black text-white p-1.5 hover:bg-white hover:text-black disabled:opacity-40 opacity-40';

function loadFontSize(): number {
  try {
    const n = Number(localStorage.getItem(FONT_KEY));
    if (Number.isInteger(n) && n >= 14 && n <= 48) return n;
  } catch { /* storage blocked — keep the live default */ }
  return 14;
}

function fetchCaptions(videoId: string, signal: AbortSignal): Promise<CaptionPayload | null> {
  const key = 'youtube/' + videoId;
  const hit = cache.get(key);
  if (hit) return Promise.resolve(hit);
  const pending = inFlight.get(key);
  if (pending) return pending;
  const url = `https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`;
  const path = `/api/subtitles?url=${encodeURIComponent(url)}&langs=en,pt,es`;
  const job = apiGet<CaptionPayload>(path, { signal })
    .then((p) => {
      if (p && cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value as string);
      if (p) cache.set(key, p);
      return p ?? null;
    })
    .catch(() => null)
    .finally(() => inFlight.delete(key));
  inFlight.set(key, job);
  return job;
}

export default function VideoCaptionOverlay({
  platform,
  videoId,
}: {
  platform: string | null;
  videoId: string | null;
}) {
  const timeSec = usePreviewTime();
  const isYoutube = platform === 'youtube' && !!videoId;
  const [payload, setPayload] = useState<CaptionPayload | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [fontSize] = useState(loadFontSize);

  useEffect(() => {
    setEnabled(false);
    setPayload(null);
    if (!isYoutube || !videoId) return;
    const ctrl = new AbortController();
    void fetchCaptions(videoId, ctrl.signal).then((p) => {
      if (!ctrl.signal.aborted) setPayload(p);
    });
    return () => ctrl.abort();
  }, [isYoutube, videoId]);

  // Row `end` is the next row's start (the caption track has ends only in some
  // formats). Clamp short/long gaps so a sparse track never paints forever.
  const cues = useMemo(() => {
    const rows = payload?.rows ?? [];
    return rows
      .filter((r) => typeof r?.text === 'string' && r.text.trim() && Number.isFinite(r.offset_sec))
      .map((row, i) => {
        const start = Math.max(0, row.offset_sec);
        const next = rows[i + 1]?.offset_sec;
        const end = Number.isFinite(next) && next > start
          ? Math.min(start + 8, next)
          : start + 5;
        return captionCueOf({ text: row.text.trim(), start, end });
      });
  }, [payload]);

  const lines = enabled ? captionVisibleLines(cues, timeSec) : [];
  if (!isYoutube || !payload?.has_subtitles) return null;

  return (
    <>
      <button
        type="button"
        data-vod-captions-toggle
        onClick={(e) => { e.stopPropagation(); setEnabled((on) => !on); }}
        onPointerDown={(e) => e.stopPropagation()}
        aria-pressed={enabled}
        aria-label={t(enabled ? 'Hide captions' : 'YouTube captions')}
        title={t(enabled ? 'Hide captions' : 'YouTube captions')}
        className={`absolute left-2 top-2 z-[6] flex items-center gap-1 ${enabled ? CC_ON : CC_OFF}`}
      >
        <Captions size={15} />
        <span
          aria-hidden="true"
          data-caption-dot={enabled ? 'live' : 'off'}
          className={`h-1.5 w-1.5 rounded-full ${enabled ? 'bg-emerald-400' : 'bg-zinc-500'}`}
        />
      </button>
      <CaptionOverlay
        lines={lines}
        fontSize={fontSize}
        resetKey={videoId ?? ''}
        dataAttr="vod-captions-overlay"
      />
    </>
  );
}
