/** The saved-channel LIST of the CHANNELS tab: one draggable row per channel
 *  (platform chips with hover-unlink, live/blocked badges, search / edit /
 *  reload / delete controls) plus the detail pane node for the selected row.
 *
 *  Extracted from App.tsx (report.md #8) as a props-first component: every
 *  input arrives as a prop, every side effect leaves through a callback, and it
 *  imports nothing from App. `App` renders it with a single element and hands
 *  the already-extracted `SelectedChannelPanel` in as `detail`.
 */

import { Fragment, memo, useMemo, useState, type Dispatch, type MutableRefObject, type PointerEvent as ReactPointerEvent, type ReactNode, type SetStateAction } from 'react';
import { GripVertical, Loader2, Pencil, RefreshCw, Search, X } from 'lucide-react';
import { applyListSort, loadListSort, saveListSort } from '../listSort';
import { useI18n } from '../i18n';
import { channelInsertIndex, dedupeLiveEntries, preferReplayLiveEntries, reorderChannelsById } from '../channelUtils';
import { warmChannelRowVod } from '../previewPlayerUtils';
import { BlockedBadge, LiveBadge } from '../components/LiveBadge';
import ChannelPlatformLabel from '../components/ChannelPlatformLabel';
import { ChannelAvatar } from '../components/ChannelAvatar';
import type { ChannelContentFilter } from '../channelContentFilter';
import type { SavedChannel } from '../types';

export interface ChannelLiveStatus {
  channel_id: string;
  /** Present on the batch endpoint since 2026-10-26: it lets the start view paint
   *  live tiles without waiting for /api/settings (3.2 MB). */
  name?: string;
  live: Array<{
    platform: string;
    is_live: boolean;
    title: string;
    url: string;
    headers: Record<string, string>;
    type: string;
    /** Live frame the backend emits per platform (2026-11-23). */
    thumbnail?: string;
    thumbnail_url?: string;
    viewers?: number;
    started_at?: string;
    /** Small rendition + its audio, when the platform signs one per quality
     *  (YouTube live). The popup opens on it: a preview's first frame is a
     *  DECODE event, and the best rendition costs seconds of VP9/AVC work the
     *  user never asked to see in a hover thumbnail. `url` stays untouched —
     *  the download route records archives at full quality. */
    preview_url?: string;
    preview_height?: number;
    audio_url?: string;
    preview_ladder?: Array<{ height: number; url: string; width?: number; tbr?: number; muxed?: boolean }>;
  }>;
  /** Platforms that answered "refused", not "offline" (the Kick Cloudflare/
   *  rate-limit gate). Present only while a platform refuses; an entry here is
   *  NEVER live and never becomes a tile — the ChannelRow renders a BLOCKED
   *  chip instead of leaving the channel looking merely offline. */
  blocked?: Array<{
    platform: string;
    reason: string;
    reason_code: string;
    retry_after_sec: number;
  }>;
}

export interface ChannelListProps {
  savedChannels: SavedChannel[];
  selectedChannelId: string | null;
  channelLiveStatuses: Record<string, ChannelLiveStatus>;
  channelListRef: MutableRefObject<HTMLDivElement | null>;
  channelDragId: string | null;
  channelDropInsertIndex: number | null;
  channelContentFilter: ChannelContentFilter;
  setSavedChannels: Dispatch<SetStateAction<SavedChannel[]>>;
  setChannelDragId: Dispatch<SetStateAction<string | null>>;
  setChannelDropInsertIndex: Dispatch<SetStateAction<number | null>>;
  toggleChannelSelection: (id: string) => void;
  removeChannel: (id: string) => void;
  refreshChannel: (channelId: string, channelOverride?: SavedChannel, contentMode?: ChannelContentFilter, opts?: { incremental?: boolean; silent?: boolean; force?: boolean }) => Promise<unknown>;
  clearChannelRefreshFlight: (channelId: string, mode?: ChannelContentFilter) => void;
  startEditChannelLinks: (id: string) => void;
  removePlatformFromChannel: (channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => void;
  openLivePreview: (entry: ChannelLiveStatus['live'][number], entries: ChannelLiveStatus['live'], channelName?: string, channel?: SavedChannel | null) => Promise<void> | void;
  openChannelSearch: (ch: SavedChannel) => void;
  /** Pre-warm a live session on hover — fired from the LiveBadge. */
  prefetchLiveSession?: (entry: ChannelLiveStatus['live'][number]) => void;
  /** Detail pane of the selected channel, rendered directly below its row. */
  detail?: ReactNode;
  detailChannelId?: string | null;
}

function startChannelReorderDrag(
  e: ReactPointerEvent<HTMLButtonElement>,
  channelId: string,
  listRef: MutableRefObject<HTMLDivElement | null>,
  setChannels: Dispatch<SetStateAction<SavedChannel[]>>,
  setDragId: Dispatch<SetStateAction<string | null>>,
  setDropInsertIndex: Dispatch<SetStateAction<number | null>>,
) {
  e.preventDefault();
  e.stopPropagation();
  const handle = e.currentTarget;
  handle.setPointerCapture(e.pointerId);
  setDragId(channelId);

  const prevUserSelect = document.body.style.userSelect;
  document.body.style.userSelect = 'none';
  document.body.style.cursor = 'grabbing';

  let frame = 0;
  let pendingY: number | null = null;
  let lastInsert = -1;

  const flush = () => {
    frame = 0;
    if (pendingY === null) return;
    const list = listRef.current;
    if (!list) return;
    const insertAt = channelInsertIndex(list, pendingY);
    if (insertAt === lastInsert) return;
    lastInsert = insertAt;
    setDropInsertIndex(insertAt);
  };

  const onMove = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    pendingY = ev.clientY;
    if (!frame) frame = requestAnimationFrame(flush);
  };

  const onUp = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    if (frame) cancelAnimationFrame(frame);
    const list = listRef.current;
    const insertAt = list && pendingY !== null
      ? channelInsertIndex(list, pendingY)
      : lastInsert;
    if (insertAt >= 0) {
      setChannels((prev) => reorderChannelsById(prev, channelId, insertAt));
    }
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', onUp);
    handle.removeEventListener('pointercancel', onUp);
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = '';
    setDragId(null);
    setDropInsertIndex(null);
  };

  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', onUp);
  handle.addEventListener('pointercancel', onUp);
}

// ─── CHANNEL ROW ────────────────────────────────────────────────────────────

interface ChannelRowProps {
  ch: SavedChannel;
  index: number;
  /** False while the list is sorted/reversed: the grip would write the array
   *  order while the user sees a different order. */
  dragEnabled: boolean;
  selected: boolean;
  dragId: string | null;
  dropInsertIndex: number | null;
  isLast: boolean;
  savedChannelsLength: number;
  liveStatus: ChannelLiveStatus | undefined;
  openLivePreview: (entry: ChannelLiveStatus['live'][number], entries: ChannelLiveStatus['live'], channelName?: string, channel?: SavedChannel | null) => Promise<void> | void;
  onOpenChannelSearch: (ch: SavedChannel) => void;
  channelListRef: MutableRefObject<HTMLDivElement | null>;
  toggleChannelSelection: (id: string) => void;
  removeChannel: (id: string) => void;
  refreshChannel: (channelId: string, channelOverride?: SavedChannel, contentMode?: ChannelContentFilter, opts?: { incremental?: boolean; silent?: boolean; force?: boolean }) => Promise<unknown>;
  clearChannelRefreshFlight: (channelId: string, mode?: ChannelContentFilter) => void;
  startEditChannelLinks: (id: string) => void;
  removePlatformFromChannel: (channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => void;
  channelContentFilter: ChannelContentFilter;
  setSavedChannels: Dispatch<SetStateAction<SavedChannel[]>>;
  setChannelDragId: Dispatch<SetStateAction<string | null>>;
  setChannelDropInsertIndex: Dispatch<SetStateAction<number | null>>;
  /** Pre-warm a live session on hover — fired from the LiveBadge. */
  onPrefetchLive?: (entry: ChannelLiveStatus['live'][number]) => void;
}

const ChannelRow = memo(function ChannelRow({
  ch, index, dragEnabled, selected,
  dragId, dropInsertIndex, isLast, savedChannelsLength, liveStatus,
  openLivePreview, onOpenChannelSearch,
  channelListRef,
  toggleChannelSelection, removeChannel, refreshChannel, clearChannelRefreshFlight,
  startEditChannelLinks,
  removePlatformFromChannel, channelContentFilter,
  setSavedChannels, setChannelDragId, setChannelDropInsertIndex,
  onPrefetchLive,
}: ChannelRowProps) {
  const { t } = useI18n();
  const dropAbove = dragId != null && dropInsertIndex === index;
  const dropBelow = dragId != null && dropInsertIndex === savedChannelsLength && isLast;
  // Dedupe live entries by URL — a duplicate stream row would render a
  // duplicate badge and feed the popup duplicate fallback/platform entries.
  const liveEntries = preferReplayLiveEntries(dedupeLiveEntries(liveStatus?.live ?? []));
  // THE TITLE MUST CLIP, NOT RUN UNDER THE BUTTONS. MEASURED 2026-11-26 at a
  // 294 px panel (scripts/verify-preview-ui-defects.mjs, D1a): the title node was
  // 26 px wide while its text painted 242.8 px, so "cellbit/CellbitLives"
  // crossed 9 control boxes with 272 px^2 of overlap - the owner's "title runs
  // under the buttons". The title div below therefore carries
  // `overflow-hidden text-ellipsis` instead of `overflow-visible`.
  return (
    <div
      data-channel-row
      data-channel-id={ch.id}
      className={`relative flex items-center gap-1 border px-2 py-1 overflow-visible ${
        selected ? 'border-white bg-zinc-900' : 'border-zinc-800'
      } ${ch.id === dragId ? 'opacity-45' : ''} ${
        dropAbove ? 'shadow-[inset_0_2px_0_0_rgba(255,255,255,0.95)]' : ''
      } ${dropBelow ? 'shadow-[inset_0_-2px_0_0_rgba(255,255,255,0.95)]' : ''}`}
    >
      <button
        type="button"
        title={dragEnabled ? t('Drag to reorder') : t('Switch to Added ↑ to reorder')}
        aria-label={t('Reorder {name}', { name: ch.displayName })}
        disabled={!dragEnabled}
        onPointerDown={(e) => {
          if (!dragEnabled) return;
          setChannelDropInsertIndex(index);
          startChannelReorderDrag(
            e,
            ch.id,
            channelListRef,
            setSavedChannels,
            setChannelDragId,
            setChannelDropInsertIndex,
          );
        }}
        className="shrink-0 text-zinc-600 hover:text-zinc-300 p-0.5 cursor-grab active:cursor-grabbing touch-none disabled:opacity-30 disabled:cursor-not-allowed"
      >
        <GripVertical size={12} />
      </button>
      <ChannelAvatar
        channel={ch.displayName}
        size={18}
        cycleLabel={t('Switch profile photo')}
        platformChannels={{
          kick: ch.kickSlug || undefined,
          twitch: ch.twitchSlug || undefined,
          youtube: ch.youtubeSlug || undefined,
        }}
      />
      <div
        role="button"
        tabIndex={0}
        onMouseEnter={() => warmChannelRowVod(ch)}
        onClick={() => {
          // Expand is the click that REVEALS the VOD rows, and the row click that
          // follows it is a separate gesture (100-1 000 ms later in the measured
          // arm: `status` polls alone take 373 ms). Starting the resolve here is
          // what can land before that second click; a hover cannot, because a
          // scripted click moves and clicks in the same frame (measured
          // 2026-10-28: warm resolved 429 ms AFTER session_created). Idempotent
          // and coalesced for 90 s, so expand-then-hover pays once.
          if (!selected) warmChannelRowVod(ch);
          toggleChannelSelection(ch.id);
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            toggleChannelSelection(ch.id);
          }
        }}
        className="flex-1 min-w-0 whitespace-nowrap overflow-hidden text-ellipsis text-left text-xs font-mono text-zinc-200 hover:text-white select-none cursor-pointer"
      >
          <ChannelPlatformLabel
            kickSlug={ch.kickSlug}
            twitchSlug={ch.twitchSlug}
            youtubeSlug={ch.youtubeSlug}
            onRemoveKick={() => removePlatformFromChannel(ch.id, 'Kick')}
            onRemoveTwitch={() => removePlatformFromChannel(ch.id, 'Twitch')}
            onRemoveYoutube={() => removePlatformFromChannel(ch.id, 'YouTube')}
          />
        </div>
      <BlockedBadge entries={liveStatus?.blocked ?? []} />
      <LiveBadge
        entries={liveEntries}
        invisible={liveEntries.length === 0}
        onClick={liveEntries.length ? (e) => {
          e.stopPropagation();
          void openLivePreview(liveEntries[0], liveEntries, ch.displayName, ch);
        } : undefined}
        onMouseEnter={liveEntries.length ? () => onPrefetchLive?.(liveEntries[0]) : undefined}
        ariaLabel={t('Live {name}', { name: ch.displayName })}
      />
      <button
        type="button"
        title={t('Search channel')}
        onClick={(e) => { e.stopPropagation(); onOpenChannelSearch(ch); }}
        className="text-zinc-600 hover:text-white p-0.5"
      >
        <Search size={11} />
      </button>
      <button type="button" title={t('Edit')}
        onClick={(e) => { e.stopPropagation(); startEditChannelLinks(ch.id); }}
        className="text-zinc-600 hover:text-white p-0.5">
        <Pencil size={11} />
      </button>
      <button type="button" title={t('Reload')}
        onClick={(e) => {
          e.stopPropagation();
          clearChannelRefreshFlight(ch.id);
          void refreshChannel(ch.id, undefined, channelContentFilter, { force: true, incremental: true });
        }}
        disabled={ch.loading}
        className="text-zinc-600 hover:text-white p-0.5 disabled:opacity-40">
        {ch.loading ? <Loader2 size={11} className="animate-spin" /> : <RefreshCw size={11} />}
      </button>
      <button type="button" title={t('Delete')}
        onClick={(e) => { e.stopPropagation(); removeChannel(ch.id); }}
        className="text-zinc-600 hover:text-red-400 p-0.5">
        <X size={11} />
      </button>
    </div>
  );
});

// ─── SORT ───────────────────────────────────────────────────────────────────

/** How the channel list is ordered. `added` is the saved array itself (the
 *  order the owner built by adding and dragging); `name` is alphabetical.
 *  `dir` flips on a second click of the active button — the owner's rule:
 *  "clicar duas vezes em cada uma faz ser decrescente ou crescente". */
type ChannelSortKey = 'added' | 'name';
interface ChannelSort {
  key: ChannelSortKey;
  dir: 1 | -1;
}

const SORT_KEY = 'vodrip.channels.sort';

function loadChannelSort(): ChannelSort {
  return loadListSort(SORT_KEY);
}

function saveChannelSort(s: ChannelSort): void {
  saveListSort(SORT_KEY, s);
}

/** Apply the sort to the saved array. `added` returns the array untouched
 *  (or reversed), so the stored order stays the source of truth. */
export function sortChannels<T extends { displayName?: string | null }>(
  channels: readonly T[],
  sort: ChannelSort,
): T[] {
  return applyListSort(channels, sort, (c) => String(c.displayName ?? ''));
}

// ─── LIST ───────────────────────────────────────────────────────────────────

/** The channel rows in saved order, with the detail pane node placed under the
 *  selected row. Renders nothing while no channel is saved. */
export default function ChannelList({
  savedChannels, selectedChannelId, channelLiveStatuses, channelListRef,
  channelDragId, channelDropInsertIndex, channelContentFilter,
  setSavedChannels, setChannelDragId, setChannelDropInsertIndex,
  toggleChannelSelection, removeChannel, refreshChannel, clearChannelRefreshFlight,
  startEditChannelLinks, removePlatformFromChannel,
  openLivePreview, openChannelSearch, prefetchLiveSession,
  detail, detailChannelId,
}: ChannelListProps) {
  const { t } = useI18n();
  const [sort, setSort] = useState<ChannelSort>(loadChannelSort);
  const ordered = useMemo(() => sortChannels(savedChannels, sort), [savedChannels, sort]);
  /** Dragging writes the array order, so it is only meaningful while the list
   *  IS the array order. Under a name sort or a reversed list the grip is
   *  disabled instead of silently moving a row the user cannot see move. */
  const dragEnabled = sort.key === 'added' && sort.dir === 1;
  const pickSort = (key: ChannelSortKey) => {
    setSort((prev) => {
      // Second click on the active button flips direction; a different button
      // starts at ascending.
      const next: ChannelSort = prev.key === key ? { key, dir: prev.dir === 1 ? -1 : 1 } : { key, dir: 1 };
      saveChannelSort(next);
      return next;
    });
  };
  if (savedChannels.length === 0) return null;
  const sortBtn = (key: ChannelSortKey, label: string) => {
    const active = sort.key === key;
    return (
      <button
        key={key}
        type="button"
        onClick={() => pickSort(key)}
        aria-pressed={active}
        title={t('Sort channels by {by} — click again to reverse', { by: label })}
        className={`px-1.5 py-0.5 border font-mono text-[9px] uppercase tracking-wider ${
          active
            ? 'border-white text-white bg-zinc-900'
            : 'border-zinc-800 text-zinc-500 hover:text-white'
        }`}
      >
        {label}
        {active && <span className="ml-1 text-zinc-400">{sort.dir === 1 ? '↑' : '↓'}</span>}
      </button>
    );
  };
  return (
    <div ref={channelListRef} className="flex flex-col gap-1">
      <div className="flex items-center gap-1" data-channel-sort>
        <span className="text-[9px] font-mono uppercase tracking-widest text-zinc-600 mr-0.5">
          {t('Sort:')}
        </span>
        {sortBtn('added', t('Added'))}
        {sortBtn('name', t('A–Z'))}
      </div>
      {ordered.map((ch, index) => {
        const liveStatus = channelLiveStatuses[ch.id];
        return (
          <Fragment key={ch.id}>
            <ChannelRow
              ch={ch}
              index={index}
              dragEnabled={dragEnabled}
              selected={ch.id === selectedChannelId}
              dragId={channelDragId}
              dropInsertIndex={channelDropInsertIndex}
              isLast={index === savedChannels.length - 1}
              savedChannelsLength={savedChannels.length}
              liveStatus={liveStatus}
              channelListRef={channelListRef}
              toggleChannelSelection={toggleChannelSelection}
              removeChannel={removeChannel}
              refreshChannel={refreshChannel}
              clearChannelRefreshFlight={clearChannelRefreshFlight}
              startEditChannelLinks={startEditChannelLinks}
              removePlatformFromChannel={removePlatformFromChannel}
              channelContentFilter={channelContentFilter}
              setSavedChannels={setSavedChannels}
              setChannelDragId={setChannelDragId}
              setChannelDropInsertIndex={setChannelDropInsertIndex}
              openLivePreview={openLivePreview}
              onOpenChannelSearch={openChannelSearch}
              onPrefetchLive={prefetchLiveSession}
            />
            {detailChannelId === ch.id ? detail : null}
          </Fragment>
        );
      })}
    </div>
  );
}
