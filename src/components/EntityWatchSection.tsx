import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Check, ExternalLink, Loader2, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { apiDelete, apiGet, apiPost, apiPut } from '../hooks/useApiClient';
import { useI18n } from '../i18n';
import { applyListSort, loadListSort, nextListSort, saveListSort } from '../listSort';
import Toggle from './Toggle';
import { ChannelAvatar } from './ChannelAvatar';

type Entity = {
  id: number;
  text: string;
  kind: 'auto' | 'manual';
  source_channel?: string | null;
  aliases: string[];
  enabled: boolean | number;
  hit_count?: number | null;
  unacked_count?: number | null;
};

type Hit = {
  id: number;
  entity_id: number;
  entity_text: string;
  platform: string;
  video_id: string;
  video_title?: string | null;
  video_channel?: string | null;
  offset_sec: number;
  snippet: string;
  variant?: string | null;
  seen_count?: number;
  acked: boolean | number;
};

type EntityResponse = { entities: Entity[]; cursor: number; auto_channels: number };
type HitResponse = { hits: Hit[] };
type ScanResponse = { scanned: number; hits: number; cursor: number };

const HIT_LIMIT = 100;

function parseAliases(value: string): string[] {
  return [...new Set(value.split(/[\n,]/).map((item) => item.trim()).filter(Boolean))];
}

function isEnabled(entity: Entity): boolean {
  return entity.enabled === true || entity.enabled === 1;
}

function providerUrl(hit: Hit): string | null {
  const id = hit.video_id || '';
  const seconds = Math.max(0, Math.floor(Number(hit.offset_sec) || 0));
  const stamp = `${seconds}s`;
  switch (hit.platform.toLowerCase()) {
    case 'youtube':
      return /^[A-Za-z0-9_-]{11}$/.test(id)
        ? `https://www.youtube.com/watch?v=${encodeURIComponent(id)}&t=${stamp}`
        : null;
    case 'twitch': {
      const twitchId = id.startsWith('v') ? id.slice(1) : id;
      if (!/^\d+$/.test(twitchId)) return null;
      const hours = Math.floor(seconds / 3600);
      const minutes = Math.floor((seconds % 3600) / 60);
      const remainder = seconds % 60;
      return `https://www.twitch.tv/videos/${encodeURIComponent(twitchId)}?t=${hours}h${minutes}m${remainder}s`;
    }
    case 'kick': {
      if (!/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(id)) return null;
      const channel = (hit.video_channel || '').trim();
      if (!/^[A-Za-z0-9_-]+$/.test(channel)) return null;
      return `https://kick.com/${encodeURIComponent(channel)}/videos/${encodeURIComponent(id)}`;
    }
    default:
      return null;
  }
}

function formatOffset(value: number): string {
  const total = Math.max(0, Math.floor(Number(value) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
    : `${minutes}:${String(seconds).padStart(2, '0')}`;
}

export default function EntityWatchSection({
  enabled,
  onEnabledChange,
}: {
  enabled: boolean;
  onEnabledChange: (enabled: boolean) => void;
}) {
  const { t } = useI18n();
  const [entities, setEntities] = useState<Entity[]>([]);
  const [sort, setSort] = useState(() => loadListSort('vodrip.entities.sort'));
  const changeSort = (key: 'added' | 'name') => {
    const next = nextListSort(sort, key);
    setSort(next);
    saveListSort('vodrip.entities.sort', next);
  };
  const [hits, setHits] = useState<Hit[]>([]);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [onlyUnacked, setOnlyUnacked] = useState(false);
  const [text, setText] = useState('');
  const [aliases, setAliases] = useState('');
  const [aliasDrafts, setAliasDrafts] = useState<Record<number, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [scanResult, setScanResult] = useState<ScanResponse | null>(null);
  const requestRef = useRef<AbortController | null>(null);
  const operationRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(false);
  const loadingRef = useRef(false);
  const busyRef = useRef<string | null>(null);

  const loadData = useCallback(async (unackedOnly: boolean) => {
    if (!mountedRef.current || loadingRef.current) return;
    loadingRef.current = true;
    const controller = new AbortController();
    requestRef.current = controller;
    setLoading(true);
    setError(null);
    const query = new URLSearchParams({ limit: String(HIT_LIMIT) });
    if (unackedOnly) query.set('unacked_only', 'true');
    try {
      const [entityResponse, hitResponse] = await Promise.all([
        apiGet<EntityResponse>('/api/entities', { signal: controller.signal }),
        apiGet<HitResponse>(`/api/entities/hits?${query.toString()}`, { signal: controller.signal }),
      ]);
      if (!mountedRef.current || controller.signal.aborted) return;
      setEntities(entityResponse.entities);
      setHits(hitResponse.hits);
      setAliasDrafts(Object.fromEntries(
        entityResponse.entities
          .filter((entity) => entity.kind === 'manual')
          .map((entity) => [entity.id, entity.aliases.join(', ')])
      ));
      setLoaded(true);
    } catch (err) {
      if (!controller.signal.aborted && mountedRef.current) {
        setError(err instanceof Error ? err.message : String(err));
      }
      // Promise.all rejects as soon as one request fails; stop its sibling so
      // a dead companion request cannot keep the component's read in flight.
      controller.abort();
    } finally {
      if (requestRef.current === controller) {
        requestRef.current = null;
        loadingRef.current = false;
        if (mountedRef.current) setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void loadData(false);
    return () => {
      mountedRef.current = false;
      requestRef.current?.abort();
      requestRef.current = null;
      operationRef.current?.abort();
      operationRef.current = null;
      loadingRef.current = false;
    };
  }, [loadData]);

  const refresh = () => void loadData(onlyUnacked);

  const perform = async <T,>(
    key: string,
    request: (signal: AbortSignal) => Promise<T>,
    onSuccess: (result: T) => Promise<void> | void,
  ) => {
    if (!mountedRef.current || busyRef.current !== null) return;
    const controller = new AbortController();
    operationRef.current = controller;
    busyRef.current = key;
    setBusy(key);
    setError(null);
    try {
      const result = await request(controller.signal);
      if (controller.signal.aborted || !mountedRef.current) return;
      await onSuccess(result);
    } catch (err) {
      if (!controller.signal.aborted && mountedRef.current) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (operationRef.current === controller) {
        operationRef.current = null;
        busyRef.current = null;
        if (mountedRef.current) setBusy(null);
      }
    }
  };

  const addEntity = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const normalized = text.trim().toLocaleLowerCase();
    if (!normalized) return;
    if (entities.some((entity) => entity.text.trim().toLocaleLowerCase() === normalized)) {
      setError(t('That word or phrase is already being watched.'));
      return;
    }
    await perform('add', (signal) => apiPost('/api/entities', {
      text: text.trim(), aliases: parseAliases(aliases),
    }, { signal }), async () => {
      setText('');
      setAliases('');
      await loadData(onlyUnacked);
    });
  };

  const updateEntity = async (entity: Entity, update: { enabled?: boolean; aliases?: string[] }) => {
    const key = `entity-${entity.id}`;
    await perform(key, (signal) => apiPut(`/api/entities/${entity.id}`, update, { signal }), async () => {
      await loadData(onlyUnacked);
    });
  };

  const deleteEntity = async (entity: Entity) => {
    if (!window.confirm(t('Delete {term} and its recorded matches?', { term: entity.text }))) return;
    const key = `entity-${entity.id}`;
    await perform(key, (signal) => apiDelete(`/api/entities/${entity.id}`, undefined, { signal }), async () => {
      await loadData(onlyUnacked);
    });
  };

  const acknowledgeHit = async (hit: Hit) => {
    const key = `hit-${hit.id}`;
    await perform(key, (signal) => apiPost(`/api/entities/hits/${hit.id}/ack`, {}, { signal }), async () => {
      await loadData(onlyUnacked);
    });
  };

  const scanNow = async () => {
    setScanResult(null);
    await perform('scan', (signal) => apiPost<ScanResponse>('/api/entities/scan', {}, { signal }), async (result) => {
      setScanResult(result);
      await loadData(onlyUnacked);
    });
  };

  // Owner order 2026-11-23: saved words get the same Added / A–Z control as
  // the channel list, a second click flipping direction.
  const autos = applyListSort(
    entities.filter((entity) => entity.kind === 'auto'),
    sort,
    (entity) => entity.text,
  );
  const manuals = applyListSort(
    entities.filter((entity) => entity.kind === 'manual'),
    sort,
    (entity) => entity.text,
  );

  return (
    <div className="flex flex-col gap-3" data-testid="entity-watch-section">
      <Toggle
        label={t('Watch saved channels and terms')}
        info={t('When enabled, the background watcher checks new transcripts about once a minute. Saving this setting applies the change.')}
        checked={enabled}
        onChange={onEnabledChange}
        ariaLabel="entity watch enabled"
      />
      <p className="text-[10px] font-mono text-zinc-500">
        {t('Saved channels are managed automatically. New terms are monitored in new transcripts; older transcripts are not checked again.')}
      </p>

      {error ? <div className="text-[11px] font-mono text-red-400" role="alert">{error}</div> : null}

      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[10px] font-black uppercase tracking-wide text-zinc-400">{t('Watched channels')}</h3>
        <div className="flex items-center gap-1" role="group" aria-label={t('Saved words order')}>
          {(['added', 'name'] as const).map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={sort.key === key}
              onClick={() => changeSort(key)}
              className={`px-1.5 py-0.5 border-2 font-mono text-[9px] uppercase tracking-wider ${
                sort.key === key ? 'border-white text-white' : 'border-zinc-800 text-zinc-500 hover:text-white'
              }`}
            >
              {key === 'added' ? t('Added') : t('A–Z')}
              {sort.key === key ? (sort.dir === 1 ? ' ↑' : ' ↓') : ''}
            </button>
          ))}
        </div>
        {loading ? <Loader2 size={13} className="animate-spin text-zinc-500" aria-label={t('Loading')} /> : null}
      </div>
      {autos.length ? (
        <ul className="flex flex-col gap-1.5" aria-label={t('Watched channels')}>
          {autos.map((entity) => (
            <li key={entity.id} className="flex items-center justify-between gap-2 border border-zinc-800 px-2 py-1.5">
              <span className="min-w-0 truncate text-[11px] font-mono text-zinc-200">{entity.text}</span>
              <ChannelAvatar channel={entity.source_channel} size={14} />
              <span className="shrink-0 text-[9px] font-mono uppercase text-zinc-500">{entity.source_channel || t('Saved channel')}</span>
            </li>
          ))}
        </ul>
      ) : loaded ? (
        <p className="text-[10px] font-mono text-zinc-500">{t('Save channels to watch their names in transcripts.')}</p>
      ) : null}

      <form onSubmit={(event) => void addEntity(event)} className="flex flex-col gap-2 border-t border-zinc-800 pt-3">
        <h3 className="text-[10px] font-black uppercase tracking-wide text-zinc-400">{t('Manual words and phrases')}</h3>
        <input
          value={text}
          onChange={(event) => setText(event.target.value)}
          aria-label={t('Word or phrase')}
          placeholder={t('Word or phrase')}
          maxLength={160}
          className="w-full bg-zinc-950 border-2 border-zinc-800 text-white font-mono py-2 px-2.5 text-xs focus:outline-none focus:border-white"
        />
        <input
          value={aliases}
          onChange={(event) => setAliases(event.target.value)}
          aria-label={t('Pronunciation variants')}
          placeholder={t('Pronunciation variants (comma-separated, optional)')}
          maxLength={500}
          className="w-full bg-zinc-950 border-2 border-zinc-800 text-white font-mono py-2 px-2.5 text-xs focus:outline-none focus:border-white"
        />
        <button
          type="submit"
          disabled={!text.trim() || busy !== null || loading}
          className="self-start bg-zinc-900 text-zinc-200 font-black uppercase px-3 py-1.5 text-[10px] border-2 border-zinc-600 hover:border-white hover:text-white disabled:opacity-40 flex items-center gap-1.5"
        >
          {busy === 'add' ? <Loader2 size={12} className="animate-spin" /> : <Plus size={12} />}
          {t('Add term')}
        </button>
      </form>

      <div className="border-t border-zinc-800 pt-3 flex flex-col gap-2">
        <h3 className="text-[10px] font-black uppercase tracking-wide text-zinc-400">{t('Manual terms')}</h3>
        {manuals.length ? (
          <ul className="flex flex-col gap-2" aria-label={t('Manual terms')}>
            {manuals.map((entity) => (
              <li key={entity.id} className="flex flex-col gap-2 border border-zinc-800 p-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="min-w-0 truncate text-[11px] font-mono text-zinc-200">{entity.text}</span>
                  <span className="shrink-0 text-[9px] font-mono text-zinc-500">
                    {t('{count} hits · {unread} unread', {
                      count: entity.hit_count ?? 0,
                      unread: entity.unacked_count ?? 0,
                    })}
                  </span>
                </div>
                <input
                  value={aliasDrafts[entity.id] ?? ''}
                  onChange={(event) => setAliasDrafts((current) => ({ ...current, [entity.id]: event.target.value }))}
                  aria-label={t('Pronunciation variants for {term}', { term: entity.text })}
                  placeholder={t('Pronunciation variants (comma-separated, optional)')}
                  maxLength={500}
                  className="w-full bg-zinc-950 border border-zinc-800 text-zinc-300 font-mono py-1.5 px-2 text-[10px] focus:outline-none focus:border-white"
                />
                <div className="flex items-center justify-between gap-2">
                  <Toggle
                    label={t('Enabled')}
                    checked={isEnabled(entity)}
                    onChange={(value) => {
                      if (busy === null && !loading) void updateEntity(entity, { enabled: value });
                    }}
                    ariaLabel={t('Enable {term}', { term: entity.text })}
                  />
                  <div className="flex gap-1.5">
                    <button
                      type="button"
                      disabled={busy !== null || loading}
                      onClick={() => void updateEntity(entity, { aliases: parseAliases(aliasDrafts[entity.id] ?? '') })}
                      aria-label={t('Save variants for {term}', { term: entity.text })}
                      className="border border-zinc-700 p-1.5 text-zinc-300 hover:border-white disabled:opacity-40"
                    >
                      {busy === `entity-${entity.id}` ? <Loader2 size={12} className="animate-spin" /> : <Check size={12} />}
                    </button>
                    <button
                      type="button"
                      disabled={busy !== null || loading}
                      onClick={() => void deleteEntity(entity)}
                      aria-label={t('Delete {term}', { term: entity.text })}
                      className="border border-zinc-700 p-1.5 text-zinc-400 hover:border-red-500 hover:text-red-300 disabled:opacity-40"
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        ) : loaded ? (
          <p className="text-[10px] font-mono text-zinc-500">{t('No manual terms yet.')}</p>
        ) : null}
      </div>

      <div className="border-t border-zinc-800 pt-3 flex flex-col gap-2">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-[10px] font-black uppercase tracking-wide text-zinc-400">{t('Recent matches')}</h3>
          <button
            type="button"
            onClick={refresh}
            disabled={loading || busy !== null}
            aria-label={t('Refresh matches')}
            className="border border-zinc-700 p-1.5 text-zinc-300 hover:border-white disabled:opacity-40"
          >
            {loading ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
          </button>
        </div>
        <Toggle
          label={t('Unread only')}
          checked={onlyUnacked}
          onChange={(value) => {
            if (loading || busy !== null) return;
            setOnlyUnacked(value);
            void loadData(value);
          }}
          ariaLabel="entity hits unread only"
        />
        {scanResult ? (
          <p className="text-[10px] font-mono text-emerald-400" role="status">
            {t('Checked {rows} transcript segments; found {hits} matches.', {
              rows: scanResult.scanned,
              hits: scanResult.hits,
            })}
          </p>
        ) : null}
        {hits.length ? (
          <ul className="flex flex-col gap-2" aria-label={t('Recent matches')}>
            {hits.map((hit) => {
              const url = providerUrl(hit);
              const title = hit.video_title || hit.video_id;
              const acked = hit.acked === true || hit.acked === 1;
              return (
                <li key={hit.id} className="border border-zinc-800 p-2 flex flex-col gap-1.5">
                  <div className="flex items-start justify-between gap-2">
                    <span className="min-w-0 text-[10px] font-mono text-zinc-400">{hit.entity_text}</span>
                    {!acked ? (
                      <button
                        type="button"
                        disabled={busy !== null}
                        onClick={() => void acknowledgeHit(hit)}
                        aria-label={t('Mark {term} match as read', { term: hit.entity_text })}
                        className="shrink-0 text-[9px] font-mono uppercase text-zinc-400 hover:text-white disabled:opacity-40"
                      >
                        {busy === `hit-${hit.id}` ? t('Saving…') : t('Mark read')}
                      </button>
                    ) : null}
                  </div>
                  <p className="text-[11px] text-zinc-200 break-words">{hit.snippet}</p>
                  <div className="flex items-center justify-between gap-2 text-[9px] font-mono text-zinc-500">
                    <ChannelAvatar channel={hit.video_channel || hit.platform} size={14} />
                    <span className="truncate">{hit.video_channel || hit.platform}</span>
                    {url ? (
                      <a href={url} target="_blank" rel="noopener noreferrer" className="shrink-0 inline-flex items-center gap-1 text-zinc-300 hover:text-white">
                        {title} · {formatOffset(hit.offset_sec)} <ExternalLink size={10} />
                      </a>
                    ) : (
                      <span className="shrink-0">{title} · {formatOffset(hit.offset_sec)}</span>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        ) : loaded && !loading ? (
          <p className="text-[10px] font-mono text-zinc-500">{t('No matches yet.')}</p>
        ) : null}
        <p className="text-[9px] font-mono text-zinc-600">
          {t('Showing the {count} most recent matches.', { count: HIT_LIMIT })}
        </p>
        <button
          type="button"
          onClick={() => void scanNow()}
          disabled={!enabled || busy !== null || loading}
          className="self-start bg-zinc-900 text-zinc-300 font-bold uppercase px-2.5 py-1.5 text-[9px] border border-zinc-700 hover:border-white disabled:opacity-40"
        >
          {busy === 'scan' ? t('Checking…') : t('Check new transcripts now')}
        </button>
      </div>
    </div>
  );
}
