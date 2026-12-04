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

export const JOIN_STATUS_POLL_MS = 5_000;

interface JoinDownloadStatus {
  download_id: string;
  status: string;
  progress?: number;
  error?: string | null;
}

interface QueuedJoin {
  id: string;
  segments: number;
  total: number;
  status: string;
  progress: number;
  error: string | null;
  statusUnavailable: boolean;
}

interface Row {
  seg: ContextJoinSegment;
  enabled: boolean;
  startSec: number;
  endSec: number;
}

interface JoinPlayback {
  url: string;
  kind: 'hls' | 'progressive';
  /** Stable identity of the original preview window; cut edits do not mint sessions. */
  windowKey: string;
  /** The preview response's timeline is rebased to the original window when true. */
  trimmed: boolean;
  /** Media time corresponding to the edited IN point (window-relative if trimmed). */
  startAt: number;
  /** Media time corresponding to the edited OUT point. */
  endAt: number;
}

export default function ContextJoinPopup({
  plan,
  onClose,
  onReviewInGallery,
}: {
  plan: ContextJoinPlan;
  onClose: () => void;
  onReviewInGallery?: (downloadId: string) => void;
}) {
  const [rows, setRows] = useState<Row[]>(() => plan.segments.map((seg) => ({
    seg,
    enabled: true,
    startSec: seg.start_sec,
    endSec: seg.end_sec,
  })));
  const [active, setActive] = useState(0);
  const [playback, setPlayback] = useState<JoinPlayback | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [queued, setQueued] = useState<QueuedJoin | null>(null);
  const [queueBusy, setQueueBusy] = useState(false);
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  const sidRef = useRef<string | null>(null);

  // The POST only acknowledges that the download was accepted. Observe the
  // existing download resource until it reaches a terminal state; the work
  // remains queued/running on the backend if this popup is closed. A slow job
  // never expires in the UI, and the one outstanding status request is
  // aborted when this popup unmounts.
  useEffect(() => {
    if (!queued?.id) return;
    const id = queued.id;
    let cancelled = false;
    let timer: number | null = null;
    let controller: AbortController | null = null;

    const poll = async () => {
      controller = new AbortController();
      let terminal = false;
      try {
        const snapshot = await apiGet<JoinDownloadStatus>(
          `/api/download/${encodeURIComponent(id)}`,
          { signal: controller.signal },
        );
        if (cancelled) return;
        const status = String(snapshot.status || 'Queued');
        const normalized = status.trim().toLowerCase();
        terminal = ['completed', 'failed', 'cancelled', 'interrupted'].includes(normalized);
        setQueued((current) => current?.id === id ? {
          ...current,
          status,
          progress: Number.isFinite(Number(snapshot.progress)) ? Number(snapshot.progress) : current.progress,
          error: snapshot.error || null,
          statusUnavailable: false,
        } : current);
      } catch (err: unknown) {
        if (cancelled || (err instanceof Error && err.name === 'AbortError')) return;
        setQueued((current) => current?.id === id
          ? { ...current, statusUnavailable: true }
          : current);
      } finally {
        controller = null;
      }
      if (!cancelled && !terminal) {
        timer = window.setTimeout(() => void poll(), JOIN_STATUS_POLL_MS);
      }
    };

    void poll();
    return () => {
      cancelled = true;
      if (timer !== null) window.clearTimeout(timer);
      controller?.abort();
    };
  }, [queued?.id]);

  const enabledCount = useMemo(() => rows.filter((r) => r.enabled).length, [rows]);
  const enabledTotal = useMemo(
    () => rows.reduce((sum, r) => sum + (r.enabled ? r.endSec - r.startSec : 0), 0),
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
  const activeRow = rows[active]?.enabled ? rows[active] : null;
  const activeKey = activeSeg
    ? `${activeSeg.url}|${activeSeg.start_sec}|${activeSeg.end_sec}`
    : '';
  const advance = useCallback(() => {
    for (let i = active + 1; i < rows.length; i += 1) {
      if (rows[i].enabled) {
        setActive(i);
        return;
      }
    }
  }, [active, rows]);
  const advanceRef = useRef(advance);
  advanceRef.current = advance;
  const advancedWindowRef = useRef<string | null>(null);
  const boundsRef = useRef({ startAt: 0, endAt: 0 });
  boundsRef.current = playback
    ? { startAt: playback.startAt, endAt: playback.endAt }
    : { startAt: 0, endAt: 0 };

  // One preview session per active window, cropped to exactly that window.
  useEffect(() => {
    advancedWindowRef.current = null;
    if (!activeSeg || !activeRow) return;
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
        const sourceOffset = trimmed ? activeSeg.start_sec : 0;
        setPlayback({
          ...resolvePreviewPlayback(activeSeg.url, res),
          windowKey: activeKey,
          trimmed,
          startAt: activeRow.startSec - sourceOffset,
          endAt: activeRow.endSec - sourceOffset,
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

  // The preview session covers the original result window. Editing IN/OUT
  // changes the local playback bounds and the eventual join request without
  // recreating the network session for every slider movement.
  useEffect(() => {
    if (!playback || playback.windowKey !== activeKey || !activeRow || !activeSeg) return;
    const sourceOffset = playback.trimmed ? activeSeg.start_sec : 0;
    const startAt = activeRow.startSec - sourceOffset;
    const endAt = activeRow.endSec - sourceOffset;
    setPlayback((current) => {
      if (
        !current || current.windowKey !== activeKey
        || (current.startAt === startAt && current.endAt === endAt)
      ) return current;
      return { ...current, startAt, endAt };
    });
  }, [
    activeKey,
    activeRow?.startSec,
    activeRow?.endSec,
    activeSeg?.start_sec,
    playback?.windowKey,
    playback?.trimmed,
  ]);

  // Advance to the next enabled window when this one ends (either the native
  // `ended` or our own end-of-window guard on a full-VOD session).
  // Attach the resolved playback (hls.js for HLS master, native src otherwise)
  // and keep it inside the window: seek to the window start on metadata and
  // stop at the window end, because a full-VOD session would otherwise play
  // straight through the rest of the recording.
  useEffect(() => {
    const video = videoRef.current;
    const currentPlayback = playback;
    if (!video || !currentPlayback) return;
    const seekStart = () => {
      const { startAt } = boundsRef.current;
      if (startAt > 0.5 && Math.abs(video.currentTime - startAt) > 1.5) {
        try { video.currentTime = startAt; } catch { /* not seekable yet */ }
      }
    };
    const guardEnd = () => {
      const { endAt } = boundsRef.current;
      if (
        endAt > 0 && video.currentTime >= endAt - 0.2
        && advancedWindowRef.current !== currentPlayback.windowKey
      ) {
        advancedWindowRef.current = currentPlayback.windowKey;
        video.pause();
        advanceRef.current();
      }
    };
    const onEnded = () => {
      // A source can end before our requested OUT point (for example a VOD
      // whose actual media duration is shorter than its archive metadata).
      // The native `ended` event is authoritative; the timeupdate guard is
      // only needed for full-VOD sessions that keep playing past the window.
      if (advancedWindowRef.current === currentPlayback.windowKey) return;
      advancedWindowRef.current = currentPlayback.windowKey;
      advanceRef.current();
    };
    video.addEventListener('loadedmetadata', seekStart);
    video.addEventListener('timeupdate', guardEnd);
    video.addEventListener('ended', onEnded);
    const detach = () => {
      video.removeEventListener('loadedmetadata', seekStart);
      video.removeEventListener('timeupdate', guardEnd);
      video.removeEventListener('ended', onEnded);
    };
    if (currentPlayback.kind === 'hls' && Hls.isSupported()) {
      const hls = new Hls({ enableWorker: true, lowLatencyMode: false });
      hlsRef.current = hls;
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        const { startAt } = boundsRef.current;
        if (startAt > 0.5) {
          try { hls.startLoad(startAt); } catch { /* not ready */ }
        }
      });
      hls.loadSource(currentPlayback.url);
      hls.attachMedia(video);
      return () => {
        detach();
        try { hls.destroy(); } catch { /* already destroyed */ }
        if (hlsRef.current === hls) hlsRef.current = null;
      };
    }
    video.src = currentPlayback.url;
    if (video.readyState >= 1) seekStart();
    return () => {
      detach();
      video.removeAttribute('src');
      video.load();
    };
    // The source lifetime follows URL/kind only; slider edits update boundsRef
    // and must not detach/recreate the HLS instance.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playback?.url, playback?.kind]);

  // Keep the visible preview inside the edited interval. If an edit moves the
  // current playhead outside the new cut, jump back to the selected IN point.
  useEffect(() => {
    const video = videoRef.current;
    if (!video || !playback || playback.windowKey !== activeKey || video.readyState < 1) return;
    const { startAt, endAt } = boundsRef.current;
    if (video.currentTime < startAt - 0.2 || video.currentTime > endAt - 0.2) {
      try { video.currentTime = startAt; } catch { /* not seekable yet */ }
    }
  }, [activeKey, playback?.windowKey, playback?.startAt, playback?.endAt]);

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

  const adjustCut = (index: number, edge: 'in' | 'out', raw: number) => {
    if (!Number.isFinite(raw)) return;
    setRows((current) => current.map((row, i) => {
      if (i !== index) return row;
      const minSpan = Math.min(0.5, row.seg.duration_sec);
      if (edge === 'in') {
        return { ...row, startSec: Math.max(row.seg.start_sec, Math.min(raw, row.endSec - minSpan)) };
      }
      return { ...row, endSec: Math.min(row.seg.end_sec, Math.max(raw, row.startSec + minSpan)) };
    }));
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
            start_sec: r.startSec,
            end_sec: r.endSec,
            title: r.seg.title,
            platform: r.seg.platform,
            video_id: r.seg.video_id,
            channel: r.seg.channel,
            source_title: r.seg.title,
          })),
        },
      );
      setQueued({
        id: res.download_id,
        segments: res.segments,
        total: res.total_sec,
        status: 'Queued',
        progress: 0,
        error: null,
        statusUnavailable: false,
      });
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
            {plan.chronology === 'chronological' ? ' · ordered by event time' : ''}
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
        {plan.chronology === 'unknown' && (
          <p
            role="note"
            data-testid="context-join-chronology"
            className="border-b border-zinc-800 px-3 py-1.5 text-[9px] font-mono text-yellow-300"
          >
            {t('Chronology unknown: at least one window lacks a proven source start. Window order is not a verified timeline.')}
          </p>
        )}
        {plan.skipped_no_moment > 0 && (
          <p className="border-b border-zinc-800 px-3 py-1.5 text-[9px] font-mono text-yellow-300">
            {plan.skipped_no_moment} local result(s) had no usable moment offset and were left out.
          </p>
        )}
        {plan.remote_hits_excluded > 0 && (
          <p className="border-b border-zinc-800 px-3 py-1.5 text-[9px] font-mono text-yellow-300">
            {plan.remote_hits_excluded} remote title result(s) are outside the archived moment search and were left out.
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
                          {formatHmsFull(row.startSec)}–{formatHmsFull(row.endSec)}
                        </span>
                        <span className="text-zinc-500">{s.platform} · {s.hits} hit{s.hits === 1 ? '' : 's'}</span>
                      </div>
                      <div className={`mt-0.5 line-clamp-2 text-[10px] ${row.enabled ? 'text-zinc-300' : 'line-through'}`}>
                        {s.text || s.title}
                      </div>
                      {s.event_at && (
                        <div className="mt-0.5 text-[8px] font-mono text-zinc-500">{s.event_at}</div>
                      )}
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
                  data-testid="context-join-preview"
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
            {activeRow && (
              <div className="grid grid-cols-[auto_1fr_auto] items-center gap-x-2 gap-y-1 border-t border-zinc-800 px-3 py-2 text-[9px] font-mono">
                <label htmlFor="context-cut-in" className="text-zinc-400">IN</label>
                <input
                  id="context-cut-in"
                  aria-label="Cut in point"
                  type="range"
                  min={activeRow.seg.start_sec}
                  max={Math.max(activeRow.seg.start_sec, activeRow.endSec - Math.min(0.5, activeRow.seg.duration_sec))}
                  step={0.25}
                  value={activeRow.startSec}
                  onChange={(event) => adjustCut(active, 'in', Number(event.target.value))}
                  className="w-full accent-white"
                />
                <span className="min-w-[4rem] text-right text-zinc-300">{formatHmsFull(activeRow.startSec)}</span>
                <label htmlFor="context-cut-out" className="text-zinc-400">OUT</label>
                <input
                  id="context-cut-out"
                  aria-label="Cut out point"
                  type="range"
                  min={Math.min(activeRow.seg.end_sec, activeRow.startSec + Math.min(0.5, activeRow.seg.duration_sec))}
                  max={activeRow.seg.end_sec}
                  step={0.25}
                  value={activeRow.endSec}
                  onChange={(event) => adjustCut(active, 'out', Number(event.target.value))}
                  className="w-full accent-white"
                />
                <span className="min-w-[4rem] text-right text-zinc-300">{formatHmsFull(activeRow.endSec)}</span>
              </div>
            )}
          </div>
        </div>

        <footer className="flex items-center gap-3 border-t-2 border-zinc-700 px-3 py-2">
          <span className="flex-1 text-[9px] font-mono text-zinc-400">
            {enabledCount} window{enabledCount === 1 ? '' : 's'} · {formatHmsFull(enabledTotal)} joined
          </span>
          {queued ? (
            <div className="flex items-center gap-2 text-[9px] font-mono">
              <span
                role={['failed', 'cancelled', 'interrupted'].includes(queued.status.toLowerCase()) ? 'alert' : 'status'}
                className={queued.status.toLowerCase() === 'completed' ? 'text-green-400' : ['failed', 'cancelled', 'interrupted'].includes(queued.status.toLowerCase()) ? 'text-red-400' : 'text-zinc-400'}
              >
                {queued.status.toLowerCase() === 'completed'
                  ? `Joined cut ready · ${queued.segments} windows · ${formatHmsFull(queued.total)}`
                  : ['failed', 'cancelled', 'interrupted'].includes(queued.status.toLowerCase())
                    ? `Join ${queued.status.toLowerCase()}: ${queued.error || 'download did not complete'}`
                    : queued.statusUnavailable
                      ? `Status unavailable; checking again · ${queued.id.slice(0, 8)}`
                      : `${queued.status}${queued.progress > 0 && queued.status.toLowerCase() !== 'completed' ? ` ${queued.progress}%` : ''} · ${queued.id.slice(0, 8)}`}
              </span>
              {queued.status.toLowerCase() === 'completed' && onReviewInGallery ? (
                <button
                  type="button"
                  className="border-2 border-white bg-white px-2 py-1 font-bold uppercase tracking-widest text-black"
                  onClick={() => {
                    onClose();
                    onReviewInGallery(queued.id);
                  }}
                >
                  Review in Gallery
                </button>
              ) : null}
            </div>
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
