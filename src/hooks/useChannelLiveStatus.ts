import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiGet } from './useApiClient';
import { backgroundSignal } from '../lib/backgroundBudget';
import type { ChannelLiveStatus } from '../panels/ChannelList';
import {
  loadStoredChannelLiveStatuses,
  persistChannelLiveStatuses,
  preferReplayLiveEntries,
  type StoredChannelLiveStatus,
} from '../channelUtils';

export type UseChannelLiveStatusArgs = {
  /** Selected channel id — drives the two derived live-entry selectors. */
  selectedChannelId: string | null;
  /** `savedChannels.length` — the poll effect re-arms per saved-channel wave. */
  savedChannelsLength: number;
  /** While the preview is open the poll is paused entirely. */
  previewOpen: boolean;
};

export type UseChannelLiveStatusResult = {
  channelLiveStatuses: Record<string, ChannelLiveStatus>;
  selectedChannelFirstLiveEntry: ChannelLiveStatus['live'][number] | null;
  selectedChannelLiveEntries: ChannelLiveStatus['live'];
  kickChannelLiveStatus: (channelId: string) => void;
};

function liveStartedAt(entry: { started_at?: string }): number {
  const ts = entry.started_at ? Date.parse(entry.started_at) : NaN;
  return Number.isFinite(ts) ? ts : 0;
}

/** Newest broadcast first; undated entries keep the platform's own order. */
function newestLiveFirst<T extends { started_at?: string }>(entries: T[]): T[] {
  return entries.sort((a, b) => liveStartedAt(b) - liveStartedAt(a));
}

export function useChannelLiveStatus({
  selectedChannelId,
  savedChannelsLength,
  previewOpen,
}: UseChannelLiveStatusArgs): UseChannelLiveStatusResult {
  const [channelLiveStatuses, setChannelLiveStatuses] = useState<Record<string, ChannelLiveStatus>>(
    () => loadStoredChannelLiveStatuses() as unknown as Record<string, ChannelLiveStatus>,
  );

  // Live-status poll cadence, shared across effect re-creations: `savedChannels`
  // lands in waves, and a per-effect counter restarted the fast window (and fired
  // an immediate request) on every wave. See the poll effect's note.
  const livePollCountRef = useRef(0);
  const lastLivePollAtRef = useRef(0);

  const selectedChannelFirstLiveEntry = useMemo(() => {
    if (!selectedChannelId) return null;
    const liveStatus = channelLiveStatuses[selectedChannelId];
    if (!liveStatus) return null;
    const live = preferReplayLiveEntries(newestLiveFirst(liveStatus.live.filter((e) => e.is_live === true && e.url)));
    return live[0] ?? null;
  }, [channelLiveStatuses, selectedChannelId]);

  /** Full live-entry list for the selected channel (fallback chain source). */
  const selectedChannelLiveEntries = useMemo(() => {
    if (!selectedChannelId) return [];
    const liveStatus = channelLiveStatuses[selectedChannelId];
    if (!liveStatus) return [];
    return preferReplayLiveEntries(newestLiveFirst(liveStatus.live.filter((e) => e.is_live === true && e.url)));
  }, [channelLiveStatuses, selectedChannelId]);

  // Shared success path for live-status fetches (poll tick + add-channel
  // kick): writes state AND localStorage in one place so the two paths can
  // never diverge.
  const applyLiveStatus = useCallback((channelId: string, status: ChannelLiveStatus) => {
    setChannelLiveStatuses((prev) => {
      const next = { ...prev, [channelId]: status };
      // write last-known live status to localStorage so the next
      // app open paints the LIVE badge immediately (before the first poll
      // round-trip). Server-side warm already keeps the API hot, but
      // local cache means we never paint an empty list.
      persistChannelLiveStatuses(
        Object.fromEntries(
          Object.entries(next).map(([cid, s]) => [cid, { ...s, fetched_at: Date.now() }]),
        ) as unknown as Record<string, StoredChannelLiveStatus>,
      );
      return next;
    });
  }, []);

  // Batch variant of applyLiveStatus: ONE state update and ONE localStorage
  // write for the whole grid. The per-channel path rewrote the full map once
  // per channel, i.e. 39 synchronous localStorage serialisations on the frame
  // the grid paints.
  const applyLiveStatuses = useCallback((statuses: Record<string, ChannelLiveStatus>) => {
    const ids = Object.keys(statuses);
    if (!ids.length) return;
    setChannelLiveStatuses((prev) => {
      const next = { ...prev };
      for (const cid of ids) next[cid] = statuses[cid];
      persistChannelLiveStatuses(
        Object.fromEntries(
          Object.entries(next).map(([cid, s]) => [cid, { ...s, fetched_at: Date.now() }]),
        ) as unknown as Record<string, StoredChannelLiveStatus>,
      );
      return next;
    });
  }, []);

  // Kick an immediate live-status fetch for a freshly added channel. The
  // backend doesn't know the channel until the 2s-debounced settings POST
  // lands, so the first attempt 404s by design; retry once ~2.5s later,
  // which lands after the POST. Covers the case where the poll effect is
  // paused (preview open / other tab). Non-404 errors give up immediately —
  // the poll effect (or the next add) will retry.
  const kickChannelLiveStatus = useCallback((channelId: string) => {
    void (async () => {
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          const status = await apiGet<ChannelLiveStatus>(`/api/channels/${channelId}/live`);
          applyLiveStatus(channelId, status);
          return;
        } catch (err) {
          const notFound = err instanceof Error && /not found/i.test(err.message);
          if (!notFound || attempt === 1) return;
          // executor form — tsconfig lib predates ES2024 Promise.withResolvers
          await new Promise<void>((resolve) => { window.setTimeout(resolve, 2500); });
        }
      }
    })();
  }, [applyLiveStatus]);

  // Poll live status for every saved channel while the Channels tab is open —
  // ONE batch request for the whole grid.
  //
  // The first poll fires immediately (no setTimeout) so the LIVE badge paints
  // on the same render the Channels tab opens. The backend answers from its
  // disk-persisted live-status cache and never waits on a platform fetch, so
  // this is a single in-memory read: the grid paints all badges at once instead
  // of filling at one badge per ~2.5s (the old per-channel wave).
  useEffect(() => {
    // WARM, not lazy. This used to be gated on `tab === 'channels'`, so the
    // first request only left the browser after the owner clicked Canais - and
    // on a cold `npm run dev` that request hit a backend which was still
    // booting, so the grid waited out the boot AND the fetch. Warming here means
    // the badges are already in state before the click. There is no `tab` in the
    // dependency list on purpose: switching tabs must not restart the cadence.
    //
    // It is ALSO no longer gated on `savedChannels.length` (removed 2026-10-26).
    // The endpoint is a batch read for EVERY saved channel on the server, so this
    // client needs no channel list to call it, and waiting for one serialized the
    // start view behind /api/settings: measured, `savedChannels` lands only after
    // the 3.2 MB settings payload (4-12 s), and the live strip appeared at 13.2 s
    // after the DOM was already ready at 0.98 s. The first tick now fires on
    // mount and the strip paints from this 20 KB response alone.
    if (previewOpen) return;
    let cancelled = false;
    let timeout: number | null = null;
    // Shared ACROSS effect re-creations. `savedChannels` arrives in waves during
    // the startup sync, and every wave changes this effect's dependency list -
    // and the old body called tick() immediately on each re-creation. Measured
    // 2026-10-26: /api/channels/live-status was leaving the browser every
    // ~1.39 s during startup, i.e. one batch request per sync wave, each one
    // competing with the live-probe and preview-resolve traffic that the 3 s
    // preview budget depends on. The counter and the last-poll stamp now live
    // OUTSIDE the effect, so a re-creation resumes the cadence instead of
    // restarting the fast window, and the immediate-start rule only applies
    // when we are genuinely due.
    const FAST_POLL_MS = 1_000;
    // 2026-11-24 owner report: a stream that just went live took ages to show
    // up. The backend now probes offline channels every ~8 s with native
    // status reads; a 30 s visible poll added up to 30 s of pure CLIENT lag on
    // top of that, so no backend change could make the strip appear quickly.
    // Hidden tabs keep the quiet 30 s cadence — a hidden strip paints nothing.
    const SLOW_POLL_MS = 3_000;
    const HIDDEN_POLL_MS = 30_000;
    // Detection must be FINER than the budget it certifies: 1 s for the first
    // 10 ticks keeps the startup window inside the 3 s preview budget, and one
    // steady 3 s visible poll keeps client-side detection lag bounded.
    const FAST_POLLS = 10;
    // Preload the hls.js chunk while the Channels tab renders - the popup's
    // dynamic import then resolves from the module cache instead of pulling
    // the ~900KB chunk on the live-click critical path.
    void import('hls.js').catch(() => {});
    const tick = async () => {
      // A hidden tab still pays for the badge paint it cannot show, so the
      // steady-state cadence stays quiet (audit 2026-11-01, P3) — but the BOOT
      // fetch is the one tick the skip is wrong. Measured 2026-11-01: a page
      // loaded in a background tab never sent /api/channels/live-status at all,
      // so the live strip rendered from whatever the previous session had
      // persisted and a fresh profile rendered NOTHING. Headless Chromium is
      // always `document.hidden` (`scripts/verify-live-preview-3s.mjs`), which
      // is exactly how the startup arm got "no live surface at all" while the
      // server was answering three live channels in 13 ms.
      if (document.hidden && livePollCountRef.current > 0) {
        lastLivePollAtRef.current = Date.now();
        timeout = window.setTimeout(tick, HIDDEN_POLL_MS);
        return;
      }
      livePollCountRef.current++;
      const pollCount = livePollCountRef.current;
      lastLivePollAtRef.current = Date.now();
      let failed = false;
      try {
        const res = await apiGet<{ statuses: Record<string, ChannelLiveStatus> }>(
          '/api/channels/live-status',
          // A poll nobody is waiting on: the click must be able to free it.
          { signal: backgroundSignal() },
        );
        if (!cancelled) applyLiveStatuses(res.statuses ?? {});
      } catch {
        // A failed batch must never blank the badges - keep the last known
        // state and let the next tick retry.
        failed = true;
      }
      if (cancelled) return;
      // Retry FAST after a failure: on a cold boot the first attempts hit a
      // proxy/API that is not listening yet, and backing off to 30 s exactly
      // when the server comes up is the "no badges for ages" case this whole
      // effect exists to remove. Scheduling after the await (instead of before
      // it) also stops a slow boot-time tick from stacking requests.
      timeout = window.setTimeout(
        tick,
        failed || pollCount <= FAST_POLLS ? FAST_POLL_MS : SLOW_POLL_MS,
      );
    };
    // ONE request for the whole grid, and never two chains' worth at once: a
    // re-creation inside the cadence waits out the remainder instead of firing.
    const sinceLast = Date.now() - lastLivePollAtRef.current;
    if (sinceLast >= FAST_POLL_MS) {
      void tick();
    } else {
      timeout = window.setTimeout(tick, FAST_POLL_MS - sinceLast);
    }
    // Coming back to the tab must not wait out the 30 s slow cadence: a window
    // that was hidden at boot has an EMPTY strip until the first visible tick,
    // and the owner's default view is the surface the objective is about.
    const onVisible = () => {
      if (cancelled || document.hidden) return;
      if (Date.now() - lastLivePollAtRef.current < FAST_POLL_MS) return;
      if (timeout) window.clearTimeout(timeout);
      void tick();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      cancelled = true;
      document.removeEventListener('visibilitychange', onVisible);
      if (timeout) window.clearTimeout(timeout);
    };
  }, [savedChannelsLength, previewOpen, applyLiveStatuses]);

  return {
    channelLiveStatuses,
    selectedChannelFirstLiveEntry,
    selectedChannelLiveEntries,
    kickChannelLiveStatus,
  };
}
