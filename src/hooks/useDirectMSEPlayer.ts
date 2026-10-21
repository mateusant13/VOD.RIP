/**
 * Direct MSE fMP4 push player for window-HLS preview.
 * 
 * Bypasses hls.js entirely — fetches init.mp4 + segment .m4s files
 * and pushes them directly to a MediaSource SourceBuffer.
 * 
 * Advantages:
 * - No hls.js Web Worker overhead
 * - No TS→fMP4 transmux step (segments are already fMP4/CMAF)
 * - Sub-100ms segment append latency
 * - Direct seek control via SourceBuffer.remove() + appendBuffer()
 * 
 * Trade-offs:
 * - Single quality only (window-HLS is fixed tier)
 * - No ABR (by design — preview is fixed quality)
 * - Requires browser MSE support (all modern browsers)
 * 
 * Usage:
 *   const { attach, seek, destroy } = useDirectMSEPlayer(sessionId, videoRef);
 *   await attach(); // loads init + first segments
 *   // on seek: await seek(newTime);
 */
import { useCallback, useRef, useState, useEffect } from 'react';

// Debug tracing for the attach/seek path. Scrubbing fires several lines per seek,
// so these are dev-only: in a production build import.meta.env.DEV is replaced
// with false and the branches are dead-code eliminated. Same convention as
// useApiClient.ts / App.tsx.
const IS_DEV_UI = import.meta.env.DEV;

interface DirectMSEPlayerState {
  ready: boolean;
  error: string | null;
  bufferedEnd: number;
}

interface DirectMSEPlayerActions {
  attach: (sessionId: string) => Promise<void>;
  seek: (time: number) => Promise<void>;
  destroy: () => void;
  getBufferedRange: () => { start: number; end: number } | null;
}

const SEGMENT_DURATION = 4; // seconds, matches WINDOW_HLS_SEGMENT_SEC
const INIT_SEGMENT_RESOURCE = 'window-init';
const SEGMENT_RESOURCE_PREFIX = 'window-seg-';
const MAX_BUFFER_BEHIND = 10; // seconds to keep behind playhead
const MAX_BUFFER_AHEAD = 30; // seconds to keep ahead of playhead
const MAX_QUOTA_RETRIES = 1;
const OPERATION_TIMEOUT_MS = 10000;
const MIME_TYPE = 'video/mp4; codecs="avc1.4d401e,mp4a.40.2"';

function abortError(): DOMException {
  return new DOMException('MSE operation was cancelled', 'AbortError');
}

function throwIfAborted(signal: AbortSignal) {
  if (signal.aborted) throw signal.reason instanceof Error ? signal.reason : abortError();
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

function isQuotaExceeded(error: unknown): boolean {
  return error instanceof DOMException
    ? error.name === 'QuotaExceededError'
    : error instanceof Error && error.name === 'QuotaExceededError';
}

function waitForMediaSourceOpen(ms: MediaSource, signal: AbortSignal): Promise<void> {
  if (ms.readyState === 'open') return Promise.resolve();
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      ms.removeEventListener('sourceopen', onOpen);
      ms.removeEventListener('sourceended', onEnded);
      signal.removeEventListener('abort', onAbort);
      window.clearTimeout(timeout);
    };
    const finish = (error?: unknown) => {
      cleanup();
      if (error) reject(error);
      else resolve();
    };
    const onOpen = () => finish();
    const onEnded = () => finish(new Error('MediaSource ended before opening'));
    const onAbort = () => finish(abortError());
    const timeout = window.setTimeout(
      () => finish(new Error('Timed out waiting for MediaSource to open')),
      OPERATION_TIMEOUT_MS,
    );
    ms.addEventListener('sourceopen', onOpen);
    ms.addEventListener('sourceended', onEnded);
    signal.addEventListener('abort', onAbort, { once: true });
    if (signal.aborted) onAbort();
  });
}

function waitForSourceBufferEvent(
  sb: SourceBuffer,
  signal: AbortSignal,
  start: () => void,
): Promise<void> {
  return new Promise((resolve, reject) => {
    let timeout = 0;
    const cleanup = () => {
      sb.removeEventListener('updateend', onUpdateEnd);
      sb.removeEventListener('error', onError);
      sb.removeEventListener('abort', onBufferAbort);
      signal.removeEventListener('abort', onAbort);
      if (timeout) window.clearTimeout(timeout);
    };
    const finish = (error?: unknown) => {
      cleanup();
      if (error) reject(error);
      else resolve();
    };
    const onUpdateEnd = () => finish();
    const onError = () => finish(new Error('SourceBuffer operation failed'));
    const onBufferAbort = () => finish(abortError());
    const onAbort = () => finish(abortError());
    timeout = window.setTimeout(
      () => finish(new Error('Timed out waiting for SourceBuffer')),
      OPERATION_TIMEOUT_MS,
    );
    sb.addEventListener('updateend', onUpdateEnd, { once: true });
    sb.addEventListener('error', onError, { once: true });
    sb.addEventListener('abort', onBufferAbort, { once: true });
    signal.addEventListener('abort', onAbort, { once: true });
    try {
      throwIfAborted(signal);
      start();
    } catch (error) {
      finish(error);
    }
  });
}

function waitForSourceBufferIdle(sb: SourceBuffer, signal: AbortSignal): Promise<void> {
  if (!sb.updating) return Promise.resolve();
  return waitForSourceBufferEvent(sb, signal, () => {});
}

function raceWithAbort<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    const cleanup = () => signal.removeEventListener('abort', onAbort);
    const onAbort = () => {
      cleanup();
      reject(abortError());
    };
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => { cleanup(); resolve(value); },
      (error: unknown) => { cleanup(); reject(error); },
    );
  });
}

function segmentIndexAtTime(time: number): number {
  return Math.floor(time / SEGMENT_DURATION);
}

function segmentTimeRange(index: number): { start: number; end: number } {
  return {
    start: index * SEGMENT_DURATION,
    end: (index + 1) * SEGMENT_DURATION,
  };
}

async function fetchSegment(
  sessionId: string,
  resourceId: string,
  signal: AbortSignal
): Promise<Uint8Array<ArrayBuffer>> {
  const request = (async () => {
    const res = await fetch(`/api/preview/hls/${sessionId}/resource?id=${resourceId}`, {
      signal,
      cache: 'no-cache',
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    return new Uint8Array(await res.arrayBuffer());
  })();
  return raceWithAbort(request, signal);
}

export function useDirectMSEPlayer(
  videoRef: React.RefObject<HTMLVideoElement | null>
): DirectMSEPlayerState & DirectMSEPlayerActions {
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [bufferedEnd, setBufferedEnd] = useState(0);

  const mediaSourceRef = useRef<MediaSource | null>(null);
  const sourceBufferRef = useRef<SourceBuffer | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const initSegmentRef = useRef<Uint8Array<ArrayBuffer> | null>(null);
  const appendedSegmentsRef = useRef<Set<number>>(new Set());
  const appendQueueRef = useRef<Array<{
    segmentIndex: number;
    data: Uint8Array<ArrayBuffer>;
    generation: number;
    seekSequence: number;
    completed: boolean;
  }>>([]);
  const drainPromiseRef = useRef<Promise<void> | null>(null);
  const pendingSeekRef = useRef<number | null>(null);
  const generationRef = useRef(0);
  const seekSequenceRef = useRef(0);
  const lifecycleAbortRef = useRef<AbortController | null>(null);
  const fetchAbortRef = useRef<AbortController | null>(null);
  const sourceBufferTailRef = useRef<Promise<void>>(Promise.resolve());
  const objectUrlRef = useRef<string | null>(null);
  const attachedVideoRef = useRef<HTMLVideoElement | null>(null);
  const bufferUpdateHandlerRef = useRef<(() => void) | null>(null);
  const bufferErrorHandlerRef = useRef<(() => void) | null>(null);

  const isCurrentGeneration = useCallback((generation: number) =>
    generationRef.current === generation &&
    lifecycleAbortRef.current != null &&
    !lifecycleAbortRef.current.signal.aborted,
  []);

  const runBufferOperation = useCallback(<T,>(
    generation: number,
    operation: (sb: SourceBuffer, signal: AbortSignal) => Promise<T>,
  ): Promise<T> => {
    const lifecycle = lifecycleAbortRef.current;
    if (!lifecycle || !isCurrentGeneration(generation)) return Promise.reject(abortError());
    const signal = lifecycle.signal;
    const task = sourceBufferTailRef.current.catch(() => {}).then(async () => {
      throwIfAborted(signal);
      if (!isCurrentGeneration(generation)) throw abortError();
      const sb = sourceBufferRef.current;
      if (!sb) throw new Error('SourceBuffer is not attached');
      await waitForSourceBufferIdle(sb, signal);
      throwIfAborted(signal);
      if (!isCurrentGeneration(generation)) throw abortError();
      return operation(sb, signal);
    });
    sourceBufferTailRef.current = task.then(() => undefined, () => undefined);
    return task;
  }, [isCurrentGeneration]);

  const waitForAppendedSegment = useCallback(async (
    index: number,
    generation: number,
    seekSequence: number,
    signal: AbortSignal,
  ) => {
    const start = Date.now();
    while (!appendedSegmentsRef.current.has(index)) {
      throwIfAborted(signal);
      if (!isCurrentGeneration(generation) || seekSequenceRef.current !== seekSequence) {
        throw abortError();
      }
      if (Date.now() - start >= 5000) throw new Error('Segment append timeout');
      await new Promise<void>((resolve, reject) => {
        const timer = window.setTimeout(() => {
          signal.removeEventListener('abort', onAbort);
          resolve();
        }, 25);
        const onAbort = () => {
          window.clearTimeout(timer);
          signal.removeEventListener('abort', onAbort);
          reject(abortError());
        };
        signal.addEventListener('abort', onAbort, { once: true });
      });
    }
  }, [isCurrentGeneration]);

  const appendOneSegment = useCallback(async (
    item: { segmentIndex: number; data: Uint8Array<ArrayBuffer>; generation: number; seekSequence: number; completed: boolean },
  ) => {
    const { segmentIndex, data, generation, seekSequence } = item;
    await runBufferOperation(generation, async (sb, signal) => {
      const isStillWanted = () => isCurrentGeneration(generation)
        && seekSequenceRef.current === seekSequence;
      if (!isStillWanted()) throw abortError();
      let retries = 0;
      while (true) {
        try {
          await waitForSourceBufferEvent(sb, signal, () => sb.appendBuffer(data));
          if (!isStillWanted()) throw abortError();
          appendedSegmentsRef.current.add(segmentIndex);
          item.completed = true;
          const playhead = pendingSeekRef.current ?? attachedVideoRef.current?.currentTime ?? 0;
          const evictAfter = playhead + MAX_BUFFER_AHEAD;
          for (const idx of [...appendedSegmentsRef.current]) {
            const { start, end } = segmentTimeRange(idx);
            if (start >= evictAfter) {
              await waitForSourceBufferEvent(sb, signal, () => sb.remove(start, end));
              appendedSegmentsRef.current.delete(idx);
            }
          }
          return;
        } catch (error) {
          if (!isQuotaExceeded(error) || retries >= MAX_QUOTA_RETRIES || !isStillWanted()) throw error;
          retries += 1;
          const playhead = attachedVideoRef.current?.currentTime ?? 0;
          const evictBefore = playhead - MAX_BUFFER_BEHIND;
          const eligible = [...appendedSegmentsRef.current]
            .map((idx) => ({ idx, ...segmentTimeRange(idx) }))
            .filter((segment) => segment.end <= evictBefore)
            .sort((a, b) => a.end - b.end);
          if (!eligible.length) {
            throw new Error('MSE buffer is full and no old segment can be evicted');
          }
          // Remove one or more complete old segments, waiting for each updateend.
          // A second quota failure is a bounded terminal error, never a spin.
          for (const segment of eligible) {
            if (!isStillWanted()) throw abortError();
            await waitForSourceBufferEvent(sb, signal, () => sb.remove(segment.start, segment.end));
            appendedSegmentsRef.current.delete(segment.idx);
          }
        }
      }
    });
  }, [isCurrentGeneration, runBufferOperation]);

  const processAppendQueue = useCallback((generation: number): Promise<void> => {
    if (drainPromiseRef.current) return drainPromiseRef.current;
    const drain = (async () => {
      while (appendQueueRef.current.length > 0 && isCurrentGeneration(generation)) {
        const item = appendQueueRef.current.shift()!;
        try {
          await appendOneSegment(item);
        } catch (error) {
          if (isAbortError(error) || !isCurrentGeneration(generation)) continue;
          console.error('[MSE] appendBuffer failed:', error);
          appendQueueRef.current = [];
          setError(error instanceof Error ? error.message : 'Segment append failed');
          throw error;
        }
      }
    })();
    let ownedDrain: Promise<void>;
    ownedDrain = drain.finally(() => {
      if (drainPromiseRef.current === ownedDrain) drainPromiseRef.current = null;
    });
    drainPromiseRef.current = ownedDrain;
    return ownedDrain;
  }, [appendOneSegment, isCurrentGeneration]);

  // Fetch and queue segment
  const fetchAndQueueSegment = useCallback(async (
    sessionId: string,
    segmentIndex: number,
    generation: number,
    seekSequence: number,
    signal: AbortSignal,
  ) => {
    if (!isCurrentGeneration(generation) || seekSequenceRef.current !== seekSequence) return;
    if (appendedSegmentsRef.current.has(segmentIndex)) return;
    if (appendQueueRef.current.some(q => q.segmentIndex === segmentIndex
      && q.generation === generation && q.seekSequence === seekSequence)) return;

    const resourceId = `${SEGMENT_RESOURCE_PREFIX}${segmentIndex.toString().padStart(3, '0')}`;
    const data = await fetchSegment(sessionId, resourceId, signal);
    if (!isCurrentGeneration(generation) || seekSequenceRef.current !== seekSequence) return;
    const item = { segmentIndex, data, generation, seekSequence, completed: false };
    appendQueueRef.current.push(item);
    appendQueueRef.current.sort((a, b) => a.segmentIndex - b.segmentIndex);
    await processAppendQueue(generation);
    if (isCurrentGeneration(generation) && seekSequenceRef.current === seekSequence && !item.completed) {
      // A fetch can finish at the edge of another drain's completion. Restart
      // once after that drain releases its lock, then fail instead of hanging.
      await processAppendQueue(generation);
      if (!item.completed) {
        throw new Error(`Segment ${segmentIndex} was not appended`);
      }
    }
  }, [isCurrentGeneration, processAppendQueue]);

  // Prefetch next N segments
  const prefetchSegments = useCallback(async (
    sessionId: string,
    fromIndex: number,
    generation: number,
    seekSequence: number,
    signal: AbortSignal,
    count: number = 3,
  ) => {
    await Promise.all(
      Array.from({ length: count }, (_, i) => fetchAndQueueSegment(
        sessionId,
        fromIndex + i,
        generation,
        seekSequence,
        signal,
      )),
    );
  }, [fetchAndQueueSegment]);

  const destroy = useCallback(() => {
    generationRef.current += 1;
    seekSequenceRef.current += 1;
    lifecycleAbortRef.current?.abort();
    lifecycleAbortRef.current = null;
    fetchAbortRef.current?.abort();
    fetchAbortRef.current = null;
    drainPromiseRef.current = null;
    sourceBufferTailRef.current = Promise.resolve();

    const sb = sourceBufferRef.current;
    if (sb) {
      if (bufferUpdateHandlerRef.current) sb.removeEventListener('updateend', bufferUpdateHandlerRef.current);
      if (bufferErrorHandlerRef.current) sb.removeEventListener('error', bufferErrorHandlerRef.current);
      try { sb.abort(); } catch { /* a buffer may already be idle or detached */ }
      sourceBufferRef.current = null;
    }
    bufferUpdateHandlerRef.current = null;
    bufferErrorHandlerRef.current = null;

    try { mediaSourceRef.current?.endOfStream(); } catch { /* not open or still updating */ }
    mediaSourceRef.current = null;

    const url = objectUrlRef.current;
    const attachedVideo = attachedVideoRef.current;
    objectUrlRef.current = null;
    attachedVideoRef.current = null;
    if (url) URL.revokeObjectURL(url);
    if (attachedVideo && url && attachedVideo.src === url) {
      attachedVideo.pause();
      attachedVideo.removeAttribute('src');
      attachedVideo.load();
    }

    initSegmentRef.current = null;
    appendedSegmentsRef.current.clear();
    appendQueueRef.current = [];
    pendingSeekRef.current = null;
    sessionIdRef.current = null;
    setReady(false);
    setBufferedEnd(0);
  }, []);

  // Main attach: init MediaSource, fetch init segment, start buffering
  const attach = useCallback(async (sessionId: string) => {
    const video = videoRef.current;
    if (!video) {
      setError('No video element');
      return;
    }

    // Clean up any previous session
    destroy();

    sessionIdRef.current = sessionId;
    const generation = generationRef.current;
    const lifecycle = new AbortController();
    const fetchController = new AbortController();
    lifecycleAbortRef.current = lifecycle;
    fetchAbortRef.current = fetchController;
    const signal = lifecycle.signal;
    const fetchSignal = fetchController.signal;

    try {
      setError(null);

      // 1. Create MediaSource
      const ms = new MediaSource();
      mediaSourceRef.current = ms;
      const objectUrl = URL.createObjectURL(ms);
      objectUrlRef.current = objectUrl;
      attachedVideoRef.current = video;
      video.src = objectUrl;
      await waitForMediaSourceOpen(ms, signal);
      if (!isCurrentGeneration(generation)) return;

      // 2. Add SourceBuffer
      const sb = ms.addSourceBuffer(MIME_TYPE);
      sourceBufferRef.current = sb;

      const onUpdateEnd = () => {
        if (!isCurrentGeneration(generation)) return;
        if (sb.buffered.length > 0) {
          setBufferedEnd(sb.buffered.end(sb.buffered.length - 1));
        }
      };
      const onBufferError = () => {
        if (!isCurrentGeneration(generation)) return;
        console.error('[MSE] SourceBuffer error');
        setError('SourceBuffer error');
      };
      bufferUpdateHandlerRef.current = onUpdateEnd;
      bufferErrorHandlerRef.current = onBufferError;
      sb.addEventListener('updateend', onUpdateEnd);
      sb.addEventListener('error', onBufferError);

      // 3. Fetch init segment
      const initData = await fetchSegment(sessionId, INIT_SEGMENT_RESOURCE, fetchSignal);
      if (!isCurrentGeneration(generation)) return;
      initSegmentRef.current = initData;

      // 4. Append init segment
      await runBufferOperation(generation, async (sourceBuffer, operationSignal) => {
        await waitForSourceBufferEvent(sourceBuffer, operationSignal, () => sourceBuffer.appendBuffer(initData));
      });

      // 5. Fetch and append first 3 segments (0, 1, 2)
      await prefetchSegments(sessionId, 0, generation, seekSequenceRef.current, fetchSignal, 3);

      if (!isCurrentGeneration(generation)) return;
      setReady(true);
      if (IS_DEV_UI) {
        console.log('[MSE] Player attached, init + first segments queued');
      }
    } catch (e) {
      if (!isCurrentGeneration(generation) || isAbortError(e)) return;
      const msg = e instanceof Error ? e.message : 'Attach failed';
      console.error('[MSE] attach failed:', e);
      setError(msg);
      destroy();
      throw e;
    }
  }, [videoRef, prefetchSegments, runBufferOperation, isCurrentGeneration, destroy]);

  // Seek to new time
  const seek = useCallback(async (time: number) => {
    const sb = sourceBufferRef.current;
    const ms = mediaSourceRef.current;
    const sessionId = sessionIdRef.current;
    if (!sb || !ms || !sessionId) {
      console.warn('[MSE] seek called but not attached');
      return;
    }

    // Clamp to valid range
    const targetTime = Math.max(0, time);
    const targetIndex = segmentIndexAtTime(targetTime);

    if (IS_DEV_UI) {
      console.log(`[MSE] seek to ${targetTime.toFixed(2)}s (segment ${targetIndex})`);
    }

    // If we already have this segment buffered, just let video seek natively
    if (sb.buffered.length > 0) {
      for (let i = 0; i < sb.buffered.length; i++) {
        const bufStart = sb.buffered.start(i);
        const bufEnd = sb.buffered.end(i);
        if (bufStart <= targetTime && targetTime < bufEnd) {
          // Already buffered — native seek will work
          if (IS_DEV_UI) {
            console.log('[MSE] target already buffered, native seek');
          }
          return;
        }
      }
    }

    // Need to load new segment(s)
    const generation = generationRef.current;
    const seekSequence = ++seekSequenceRef.current;
    pendingSeekRef.current = targetTime;

    try {
      // 1. Abort any in-flight fetches
      fetchAbortRef.current?.abort();
      const fetchController = new AbortController();
      fetchAbortRef.current = fetchController;
      const fetchSignal = fetchController.signal;
      appendQueueRef.current = [];

      // Serialize all removals before the init segment and new media appends.
      await runBufferOperation(generation, async (sourceBuffer, signal) => {
        const isCurrentSeek = () => isCurrentGeneration(generation)
          && seekSequenceRef.current === seekSequence;
        if (!isCurrentSeek()) throw abortError();
        let removals = 0;
        while (sourceBuffer.buffered.length > 0) {
          if (!isCurrentSeek()) throw abortError();
          const start = sourceBuffer.buffered.start(0);
          const end = sourceBuffer.buffered.end(0);
          if (!(end > start) || removals++ > 100) throw new Error('Could not clear old MSE ranges');
          await waitForSourceBufferEvent(sourceBuffer, signal, () => sourceBuffer.remove(start, end));
        }
        appendedSegmentsRef.current.clear();
        if (initSegmentRef.current) {
          if (!isCurrentSeek()) throw abortError();
          await waitForSourceBufferEvent(sourceBuffer, signal, () => sourceBuffer.appendBuffer(initSegmentRef.current!));
        }
      });

      // Fetch and append the target segment and two successors.
      await prefetchSegments(sessionId, targetIndex, generation, seekSequence, fetchSignal, 3);
      await waitForAppendedSegment(targetIndex, generation, seekSequence, fetchSignal);

      const attachedVideo = attachedVideoRef.current;
      if (attachedVideo && isCurrentGeneration(generation) && seekSequenceRef.current === seekSequence) {
        attachedVideo.currentTime = targetTime;
      }
      if (seekSequenceRef.current === seekSequence) pendingSeekRef.current = null;
      if (isCurrentGeneration(generation) && seekSequenceRef.current === seekSequence) setReady(true);
      if (IS_DEV_UI) {
        console.log('[MSE] seek complete');
      }
    } catch (e) {
      if (seekSequenceRef.current !== seekSequence || !isCurrentGeneration(generation) || isAbortError(e)) return;
      pendingSeekRef.current = null;
      console.error('[MSE] seek failed:', e);
      setError(e instanceof Error ? e.message : 'Seek failed');
      throw e;
    }
  }, [isCurrentGeneration, prefetchSegments, runBufferOperation, waitForAppendedSegment]);

  // Get buffered range
  const getBufferedRange = useCallback(() => {
    const sb = sourceBufferRef.current;
    if (!sb || sb.buffered.length === 0) return null;
    return {
      start: sb.buffered.start(0),
      end: sb.buffered.end(sb.buffered.length - 1),
    };
  }, []);

  // Cleanup on unmount
  useEffect(() => {
    return () => destroy();
  }, [destroy]);

  return {
    ready,
    error,
    bufferedEnd,
    attach,
    seek,
    destroy,
    getBufferedRange,
  };
}

export default useDirectMSEPlayer;
