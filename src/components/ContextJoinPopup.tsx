/**
 * Context-join editor — the raw cut built from a search's moments.
 *
 * The archive search's CONTEXT button asks `POST /api/archive/context-join`
 * for a plan: every hit window, merged and capped, already resolved to a
 * playable VOD URL (the backend remaps synthetic live-capture ids to their
 * VOD sibling). This popup previews each window through the normal preview
 * session machinery, lets the user drop windows they do not want, and only
 * then queues ONE joined file through `POST /api/download/join`.
 *
 * Nothing is downloaded until the user presses the button: the raw cut is a
 * preview first, by owner order.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import Hls from 'hls.js';
import { Loader2, Trash2, Undo2, X } from 'lucide-react';
import { apiDelete, apiGet, apiPost } from '../hooks/useApiClient';
import {
  createPreviewSessionWithRetry,
  resolvePreviewPlayback,
  waitForPreviewSessionReady,
} from '../previewPlayerUtils';
import type { ContextJoinPlan, ContextJoinSegment } from '../archiveSearchUtils';
import { MODAL_Z } from '../layoutUtils';
import { formatHmsFull } from '../utils';
import { t } from '../i18n';
import { previewResolveErrorKey } from '../previewResolveError';
import { previewDeadlineVerdict } from '../previewRetry';

interface Row {
  seg: ContextJoinSegment;
  enabled: boolean;
}

interface JoinPlayback {
  url: string;
  kind: 'hls' | 'progressive';
  /** Absolute VOD second where this window starts (0 for trimmed sessions). */
  startAt: number;
  /** Absolute VOD second where the window ends (native `ended` may never fire
   *  on a full-VOD progressive session: it keeps playing past the window). */
  endAt: number;
}

export default function ContextJoinPopup({
  plan,
  onClose,
}: {
  plan: ContextJoinPlan;
  onClose: () => void;
}) {
  const [rows, setRows] = useState<Row[]>(() => plan.segments.map((seg) => ({ seg, enabled: true })));
  const [active, setActive] = useState(0);
  const [playback, setPlayback] = useState<JoinPlayback | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [queued, setQueued] = useState<{ id: string; segments: number; total: number } | null>(null);
  const [queueBusy, setQueueBusy] = useState(false);
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  const sidRef = useRef<string | null>(null);

  const enabledCount = useMemo(() => rows.filter((r) => r.enabled).length, [rows]);
  const enabledTotal = useMemo(
    () => rows.reduce((sum, r) => sum + (r.enabled ? r.seg.duration_sec : 0), 0),
    [rows],
  );

  const dropSession = useCallback(() => {
    const hls = hlsRef.current;
    if (hls) {
      try { hls.destroy(); } catch { /* already destroyed */ }
      hlsRef.current = null;
    }
    const sid = sidRef.current;
    sidRef.current = null;
    if (sid) void apiDelete(`/api/preview/session/${sid}`).catch(() => {});
    setPlayback(null);
  }, []);

  // Escape closes; the session and its disk cache are released on unmount.
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  useEffect(() => () => dropSession(), [dropSession]);

  const activeSeg = rows[active]?.enabled ? rows[active].seg : null;
  const activeKey = activeSeg
    ? `${activeSeg.url}|${activeSeg.start_sec}|${activeSeg.end_sec}`
    : '';

  // One preview session per active window, cropped to exactly that window.
  useEffect(() => {
    if (!activeSeg) return;
    let cancelled = false;
    dropSession();
    setLoading(true);
    setError(null);
    void (async () => {
      try {
        let res = await createPreviewSessionWithRetry({
          url: activeSeg.url,
          crop_start: activeSeg.start_sec,
          crop_end: activeSeg.end_sec,
          prefer_height: 360,
        });
        if (res.resolving === true) {
          const resolved = await waitForPreviewSessionReady(res.session_id, apiGet);
          if (cancelled) return;
          if (!resolved.ok || !resolved.session) {
            // An ANSWER is not silence — map the server reason; only a poll
            // that received nothing keeps the deadline wording.
            setError(t(resolved.outcome === 'answered' && resolved.error
              ? previewResolveErrorKey(resolved.error, activeSeg.url)
              : previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false }).messageKey));
            return;
          }
          res = resolved.session;
        }
        if (cancelled) {
          void apiDelete(`/api/preview/session/${res.session_id}`).catch(() => {});
          return;
        }
        sidRef.current = res.session_id;
        // `trim_timeline` sessions are 0-based from the crop window; every
        // other session serves the FULL VOD, so the video clock is absolute
        // VOD time and must be started at `start_sec` (measured 2026-11-24:
        // a YouTube segment opened at 0:00 / 7:13:25 instead of 8:45).
        const trimmed = res.trim_timeline === true;
        setPlayback({
          ...resolvePreviewPlayback(activeSeg.url, res),
          startAt: trimmed ? 0 : activeSeg.start_sec,
          endAt: trimmed ? activeSeg.duration_sec : activeSeg.end_sec,
        });
      } catch (err: unknown) {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Could not start preview');
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
      dropSession();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- activeKey is the identity
  }, [activeKey]);

  // Advance to the next enabled window when this one ends (either the native
  // `ended` or our own end-of-window guard on a full-VOD session).
  const advance = useCallback(() => {
    for (let i = active + 1; i < rows.length; i += 1) {
      if (rows[i].enabled) {
        setActive(i);
        return;
      }
    }
  }, [active, rows]);

  // Attach the resolved playback (hls.js for HLS master, native src otherwise)
  // and keep it inside the window: seek to the window start on metadata and
  // stop at the window end, because a full-VOD session would otherwise play
  // straight through the rest of the recording.
  useEffect(() => {
    const video = videoRef.current;
    if (!video || !playback) return;
    const { startAt, endAt } = playback;
    const seekStart = () => {
      if (startAt > 0.5 && Math.abs(video.currentTime - startAt) > 1.5) {
        try { video.currentTime = startAt; } catch { /* not seekable yet */ }
      }
    };
    const guardEnd = () => {
      if (endAt > 0 && video.currentTime >= endAt - 0.2) {
        video.pause();
        advance();
      }
    };
    video.addEventListener('loadedmetadata', seekStart);
    video.addEventListener('timeupdate', guardEnd);
    video.addEventListener('ended', advance);
    const detach = () => {
      video.removeEventListener('loadedmetadata', seekStart);
      video.removeEventListener('timeupdate', guardEnd);
      video.removeEventListener('ended', advance);
    };
    if (playback.kind === 'hls' && Hls.isSupported()) {
      const hls = new Hls({ enableWorker: true, lowLatencyMode: false });
      hlsRef.current = hls;
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        if (startAt > 0.5) {
          try { hls.startLoad(startAt); } catch { /* not ready */ }
        }
      });
      hls.loadSource(playback.url);
      hls.attachMedia(video);
      return () => {
        detach();
        try { hls.destroy(); } catch { /* already destroyed */ }
        if (hlsRef.current === hls) hlsRef.current = null;
      };
    }
    video.src = playback.url;
    if (video.readyState >= 1) seekStart();
    return () => {
      detach();
      video.removeAttribute('src');
      video.load();
    };
  }, [playback, advance]);

  const toggle = (index: number) => {
    const willDisable = rows[index]?.enabled === true;
    const next = rows.map((r, i) => (i === index ? { ...r, enabled: !r.enabled } : r));
    setRows(next);
    // Removing the window that is playing must not strand the player on an
    // empty box: pick the next enabled window (then the first one).
    if (willDisable && index === active) {
      let target = next.findIndex((r, i) => i > index && r.enabled);
      if (target === -1) target = next.findIndex((r) => r.enabled);
      if (target !== -1) setActive(target);
    }
  };

  const queueJoin = async () => {
    const enabled = rows.filter((r) => r.enabled);
    if (!enabled.length) return;
    setQueueBusy(true);
    setError(null);
    try {
      const res = await apiPost<{ download_id: string; segments: number; total_sec: number }>(
        '/api/download/join',
        {
          title: `${plan.query} contexto`,
          segments: enabled.map((r) => ({
            url: r.seg.url,
            start_sec: r.seg.start_sec,
            end_sec: r.seg.end_sec,
            title: r.seg.title,
          })),
        },
      );
      setQueued({ id: res.download_id, segments: res.segments, total: res.total_sec });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Could not queue the join');
    } finally {
      setQueueBusy(false);
    }
  };

  return createPortal(
    <div
      className="fixed inset-0 flex items-center justify-center bg-black/80"
      style={{ zIndex: MODAL_Z }}
      role="dialog"
      aria-modal="true"
      aria-label="Context join"
    >
      <div className="flex max-h-[90vh] w-[min(960px,94vw)] flex-col border-2 border-white bg-zinc-950 text-white">
        <header className="flex items-center gap-3 border-b-2 border-zinc-700 px-3 py-2">
          <span className="text-[10px] font-mono font-bold uppercase tracking-widest">
            Join context
          </span>
          <span className="min-w-0 flex-1 truncate text-[10px] font-mono text-zinc-400">
            “{plan.query}” · {plan.mode_requested} · {plan.hits} hits → {plan.segments.length} windows
            {plan.truncated ? ` · capped at ${formatHmsFull(plan.max_sec)}` : ''}
            {plan.note ? ` · ${plan.note}` : ''}
          </span>
          <button
            type="button"
            onClick={onClose}
            className="border-2 border-zinc-700 px-2 py-1 text-zinc-400 hover:border-white hover:text-white"
            title="Close"
          >
            <X size={14} />
          </button>
        </header>

        {plan.skipped_unplayable > 0 && (
          <p className="border-b border-zinc-800 px-3 py-1.5 text-[9px] font-mono text-yellow-300">
            {plan.skipped_unplayable} hit(s) had no playable recording (live capture without a VOD twin) and were left out.
          </p>
        )}

        <div className="flex min-h-0 flex-1">
          <ol className="w-[320px] shrink-0 overflow-y-auto border-r-2 border-zinc-700">
            {rows.map((row, index) => {
              const s = row.seg;
              return (
                <li
                  key={`${s.video_id}:${s.start_sec}`}
                  className={`border-b border-zinc-800 ${index === active ? 'bg-zinc-900' : ''} ${row.enabled ? '' : 'opacity-40'}`}
                >
                  <div className="flex items-start gap-2 px-2 py-1.5">
                    <button
                      type="button"
                      onClick={() => setActive(index)}
                      disabled={!row.enabled}
                      className="min-w-0 flex-1 text-left"
                    >
                      <div className="flex items-baseline gap-2 text-[9px] font-mono">
                        <span className="font-bold text-white">
                          {String(index + 1).padStart(2, '0')}
                        </span>
                        <span className="text-zinc-400">
                          {formatHmsFull(s.start_sec)}–{formatHmsFull(s.end_sec)}
                        </span>
                        <span className="text-zinc-500">{s.platform} · {s.hits} hit{s.hits === 1 ? '' : 's'}</span>
                      </div>
                      <div className={`mt-0.5 line-clamp-2 text-[10px] ${row.enabled ? 'text-zinc-300' : 'line-through'}`}>
                        {s.text || s.title}
                      </div>
                    </button>
                    <button
                      type="button"
                      onClick={() => toggle(index)}
                      className="mt-0.5 border border-zinc-700 p-1 text-zinc-400 hover:border-white hover:text-white"
                      title={row.enabled ? 'Remove this window' : 'Restore this window'}
                    >
                      {row.enabled ? <Trash2 size={12} /> : <Undo2 size={12} />}
                    </button>
                  </div>
                </li>
              );
            })}
          </ol>

          <div className="flex min-w-0 flex-1 flex-col">
            <div className="relative flex min-h-[220px] flex-1 items-center justify-center bg-black">
              {playback && (
                <video
                  ref={videoRef}
                  controls
                  playsInline
                  className="max-h-full w-full"
                />
              )}
              {!playback && !error && (
                <span className="text-[10px] font-mono text-zinc-500">
                  {loading ? 'Preparing preview…' : activeSeg ? 'Select a window' : 'No window enabled'}
                </span>
              )}
              {loading && playback && (
                <Loader2 size={20} className="absolute right-3 top-3 animate-spin text-white" />
              )}
              {error && (
                <span className="px-4 text-center text-[10px] font-mono text-red-400">{error}</span>
              )}
            </div>
            <div className="border-t-2 border-zinc-700 px-3 py-2 text-[9px] font-mono text-zinc-400">
              Window {rows.length ? active + 1 : 0}/{rows.length} · {activeSeg?.title || '—'}
            </div>
          </div>
        </div>

        <footer className="flex items-center gap-3 border-t-2 border-zinc-700 px-3 py-2">
          <span className="flex-1 text-[9px] font-mono text-zinc-400">
            {enabledCount} window{enabledCount === 1 ? '' : 's'} · {formatHmsFull(enabledTotal)} joined
          </span>
          {queued ? (
            <span className="text-[9px] font-mono text-green-400">
              Queued {queued.id.slice(0, 8)} · {queued.segments} windows · {formatHmsFull(queued.total)}
            </span>
          ) : (
            <button
              type="button"
              onClick={() => void queueJoin()}
              disabled={queueBusy || enabledCount === 0}
              className="flex items-center gap-1.5 border-2 border-white bg-white px-3 py-1 text-[10px] font-mono font-bold uppercase tracking-widest text-black disabled:cursor-not-allowed disabled:opacity-40"
            >
              {queueBusy && <Loader2 size={12} className="animate-spin" />}
              Download joined cut
            </button>
          )}
        </footer>
      </div>
    </div>,
    document.body,
  );
}
