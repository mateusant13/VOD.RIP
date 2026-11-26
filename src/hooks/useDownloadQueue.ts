import { useCallback, useEffect, useMemo, useRef, type Dispatch, type SetStateAction } from 'react';
import { useI18n } from '../i18n';
import type { DownloadState, DownloadsResponse, Tab } from '../types';
import { apiGet, apiPost } from './useApiClient';
import { applyDownloadSseEvent, useDownloadStreams } from './useDownloadStreams';

export type UseDownloadQueueArgs = {
  tab: Tab;
  queueDownloads: DownloadState[];
  setQueueDownloads: Dispatch<SetStateAction<DownloadState[]>>;
  setRecentDownloads: Dispatch<SetStateAction<DownloadState[]>>;
  setHistoryDownloads: Dispatch<SetStateAction<DownloadState[]>>;
  selectedQueueIds: Set<string>;
  setSelectedQueueIds: Dispatch<SetStateAction<Set<string>>>;
  selectedRecentIds: Set<string>;
  setSelectedRecentIds: Dispatch<SetStateAction<Set<string>>>;
  selectedHistoryIds: Set<string>;
  setSelectedHistoryIds: Dispatch<SetStateAction<Set<string>>>;
  onError: (message: string) => void;
};

export type DownloadQueueActions = {
  refreshDownloads: () => Promise<void>;
  requestDownloadRemoval: (id: string) => void;
  handleCancel: (id: string) => Promise<void>;
  handlePause: (id: string) => Promise<void>;
  handleResume: (id: string) => Promise<void>;
  handleDeleteHistory: (id: string) => void;
  handleRemoveFromQueue: (id: string) => void;
  toggleQueueSelection: (id: string) => void;
  toggleHistorySelection: (id: string) => void;
  toggleRecentSelection: (id: string) => void;
  handleBulkDeleteRecent: () => void;
  handleBulkDeleteQueue: () => void;
  handleBulkDeleteHistory: () => void;
  activeDownloadIds: string[];
};

const errorText = (err: unknown, fallback: string) =>
  err instanceof Error && err.message ? err.message : fallback;

/**
 * Download queue/history row actions: fetch, SSE wiring, row removal, pause /
 * resume / cancel and bulk selection deletes. Extracted from App.tsx unchanged —
 * same calls, same order, same optimistic updates.
 */
export function useDownloadQueue({
  tab,
  queueDownloads,
  setQueueDownloads,
  setRecentDownloads,
  setHistoryDownloads,
  selectedQueueIds,
  setSelectedQueueIds,
  selectedRecentIds,
  setSelectedRecentIds,
  selectedHistoryIds,
  setSelectedHistoryIds,
  onError,
}: UseDownloadQueueArgs): DownloadQueueActions {
  const { t } = useI18n();
  const pendingRemovalIdsRef = useRef<Set<string>>(new Set());
  // One refresh per REASON: initial mount, or a transition into the queue tab.
  // The two old effects both fired at boot (measured 2026-11-26: two identical
  // /api/downloads requests in the first 20 s). The ref also stops a stable
  // tab from refetching when an unrelated callback identity changes.
  const loadedForTabRef = useRef<string | null>(null);

  const refreshDownloads = useCallback(async () => {
    try {
      const data = await apiGet<DownloadsResponse>('/api/downloads');
      const pending = pendingRemovalIdsRef.current;
      const withoutPending = (list: DownloadState[] | undefined) =>
        (list || []).filter((d) => !pending.has(d.download_id));
      setQueueDownloads(withoutPending(data.queue));
      setRecentDownloads(withoutPending(data.recent));
      setHistoryDownloads(withoutPending(data.history));
    } catch {}
  }, [setQueueDownloads, setRecentDownloads, setHistoryDownloads]);

  const hideDownloadOptimistic = useCallback((id: string) => {
    pendingRemovalIdsRef.current.add(id);
    setHistoryDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setRecentDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setQueueDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setSelectedHistoryIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    setSelectedRecentIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    setSelectedQueueIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, [setQueueDownloads, setRecentDownloads, setHistoryDownloads, setSelectedHistoryIds, setSelectedRecentIds, setSelectedQueueIds]);

  const finishDownloadRemoval = useCallback((id: string, ok: boolean) => {
    pendingRemovalIdsRef.current.delete(id);
    if (!ok) void refreshDownloads();
  }, [refreshDownloads]);

  const requestDownloadRemoval = useCallback((id: string) => {
    hideDownloadOptimistic(id);
    void apiPost(`/api/download/${id}/remove`, {})
      .then(() => finishDownloadRemoval(id, true))
      .catch((err: unknown) => {
        onError(errorText(err, t('Failed to remove download')));
        finishDownloadRemoval(id, false);
      });
  }, [hideDownloadOptimistic, finishDownloadRemoval, onError, t]);

  const activeDownloadIds = useMemo(
    () => queueDownloads
      .filter((d) => !d.download_id.startsWith('pending_'))
      .filter((d) => !['Paused', 'Failed', 'Cancelled', 'Interrupted'].includes(d.status))
      .map((d) => d.download_id),
    [queueDownloads],
  );

  const handleDownloadSseEvent = useCallback((id: string, event: { type: string; data: unknown }) => {
    setQueueDownloads((prev) =>
      prev.map((dl) => (dl.download_id === id ? applyDownloadSseEvent(dl, event) : dl)),
    );
  }, [setQueueDownloads]);

  const handleDownloadTerminal = useCallback(() => {
    void refreshDownloads();
  }, [refreshDownloads]);

  useDownloadStreams(activeDownloadIds, handleDownloadSseEvent, handleDownloadTerminal);

  useEffect(() => {
    if (activeDownloadIds.length === 0) return;
    // Per-download SSE already carries every progress and terminal event
    // (`handleDownloadSseEvent` / `handleDownloadTerminal`), so this is a
    // RECONCILE for a missed event, not the live feed. At 2.5 s it refetched
    // the whole /api/downloads list and re-rendered the queue with fresh array
    // identities while the SSE was delivering the same rows (audit
    // 2026-11-01, P2). Slow it down and stop it while the tab is hidden.
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      void refreshDownloads();
    }, 10000);
    return () => window.clearInterval(timer);
  }, [activeDownloadIds.length, refreshDownloads]);

  useEffect(() => {
    const previous = loadedForTabRef.current;
    loadedForTabRef.current = tab;
    if (previous === null) {
      void refreshDownloads();
      return;
    }
    if (tab === 'queue' && previous !== 'queue') void refreshDownloads();
  }, [tab, refreshDownloads]);

  // ── Row actions ──

  const handleCancel = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/cancel`, {});
    } catch (err: unknown) {
      onError(errorText(err, t('Failed to cancel download')));
    }
    refreshDownloads();
  }, [refreshDownloads, onError, t]);

  const handlePause = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/pause`, {});
    } catch (err: unknown) {
      onError(errorText(err, t('Failed to pause download')));
    }
    refreshDownloads();
  }, [refreshDownloads, onError, t]);

  const handleResume = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/resume`, {});
    } catch (err: unknown) {
      onError(errorText(err, t('Failed to resume download')));
    }
    refreshDownloads();
  }, [refreshDownloads, onError, t]);

  const handleDeleteHistory = useCallback((id: string) => {
    if (!window.confirm(t('Remove this download from history? The file on disk will also be deleted.'))) return;
    requestDownloadRemoval(id);
  }, [requestDownloadRemoval, t]);

  const handleRemoveFromQueue = useCallback((id: string) => {
    if (!window.confirm(t('Remove this download from the queue? Any partial file on disk will also be deleted.'))) return;
    requestDownloadRemoval(id);
  }, [requestDownloadRemoval, t]);

  const toggleQueueSelection = useCallback((id: string) => {
    setSelectedQueueIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, [setSelectedQueueIds]);

  const toggleHistorySelection = useCallback((id: string) => {
    setSelectedHistoryIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, [setSelectedHistoryIds]);

  const toggleRecentSelection = useCallback((id: string) => {
    setSelectedRecentIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, [setSelectedRecentIds]);

  const handleBulkDeleteRecent = useCallback(() => {
    if (selectedRecentIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from recent? Files on disk will also be deleted.', { count: selectedRecentIds.size }))) return;
    const ids = [...selectedRecentIds];
    setSelectedRecentIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedRecentIds, setSelectedRecentIds, requestDownloadRemoval, t]);

  const handleBulkDeleteQueue = useCallback(() => {
    if (selectedQueueIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from the queue? Partial files on disk will also be deleted.', { count: selectedQueueIds.size }))) return;
    const ids = [...selectedQueueIds];
    setSelectedQueueIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedQueueIds, setSelectedQueueIds, requestDownloadRemoval, t]);

  const handleBulkDeleteHistory = useCallback(() => {
    if (selectedHistoryIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from history? Files on disk will also be deleted.', { count: selectedHistoryIds.size }))) return;
    const ids = [...selectedHistoryIds];
    setSelectedHistoryIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedHistoryIds, setSelectedHistoryIds, requestDownloadRemoval, t]);

  return {
    refreshDownloads,
    requestDownloadRemoval,
    handleCancel,
    handlePause,
    handleResume,
    handleDeleteHistory,
    handleRemoveFromQueue,
    toggleQueueSelection,
    toggleHistorySelection,
    toggleRecentSelection,
    handleBulkDeleteRecent,
    handleBulkDeleteQueue,
    handleBulkDeleteHistory,
    activeDownloadIds,
  };
}
