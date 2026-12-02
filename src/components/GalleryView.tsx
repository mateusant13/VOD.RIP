/**
 * Gallery — the left/right surface from contract §4. Left: the stitched videos
 * returned by GET /api/gallery. Right: the selected video's hour-by-hour
 * chapters (thumbnail + contextual title) from GET /api/gallery/{id}.
 *
 * The form is an explicit opt-in: "Costurar vídeo" sends `stitch: true`,
 * "Só texto" sends `stitch: false`. Both keep the API's {query, days,
 * platforms, titles} fields; a text-only job ends with research events in the
 * status record and never claims a video exists.
 */
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { CircleAlert, Loader2, Play, RefreshCw } from 'lucide-react';
import { resolveVideoThumbnail } from '../channelUtils';
import './GalleryView.css';

export const GALLERY_PLATFORMS = ['youtube', 'twitch', 'kick'] as const;
export const GALLERY_POLL_MS = 1500;
/** One queued job is watched at most this many times; a job that never settles
 *  becomes an honest message, not an endless timer on the UI thread. */
const MAX_STATUS_POLLS = 120;

export interface GalleryEntry {
  id: string;
  title: string;
  duration_sec: number;
  chapter_count: number;
  thumbnail: string | null;
  video_url: string | null;
}

export interface GalleryEvent {
  platform?: string;
  video_id?: string;
  start_sec?: number;
  end_sec?: number;
  wall_ts?: string;
  /** research.thread emits the plural lists; the singular fields are legacy. */
  source?: string;
  snippet?: string;
  sources?: string[];
  snippets?: string[];
  score?: number;
}

export interface GalleryChapter {
  hour: number;
  start_sec: number;
  end_sec: number;
  title: string;
  thumbnail: string;
  events?: GalleryEvent[];
}

export interface GalleryDetail {
  id: string;
  title: string;
  duration_sec: number;
  chapters: GalleryChapter[];
  has_video: boolean;
}

export interface GalleryList {
  entries?: GalleryEntry[];
  /** Finished entries excluded by the server's 500-entry listing cap. */
  omitted?: number;
}

export interface GalleryStatus {
  id: string;
  status: 'queued' | 'running' | 'done' | 'error';
  status_url?: string;
  text_only?: boolean;
  event_count?: number;
  events_omitted?: number;
  entry_id?: string;
  /** A text-only job ends with the research events in the status record. */
  events?: GalleryEvent[];
  error?: { code: string; message: string } | null;
  query?: string;
  days?: number;
  platforms?: string[];
  titles?: boolean;
}

/** HTTP failures carry their status and the server's detail. Rendering the
 *  empty right pane for a 404/503 is what hid failures before this type. */
export class GalleryApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly path: string;

  constructor(status: number, detail: string, path: string) {
    super(`${status}: ${detail}`);
    this.name = 'GalleryApiError';
    this.status = status;
    this.detail = detail;
    this.path = path;
  }
}

export async function toGalleryApiError(res: Response, path: string): Promise<GalleryApiError> {
  const text = await res.text();
  let detail = text || res.statusText || 'request failed';
  try {
    const body: unknown = JSON.parse(text);
    if (body && typeof body === 'object' && 'detail' in body) {
      const inner: unknown = body.detail;
      if (typeof inner === 'string') detail = inner;
    } else if (typeof body === 'string') {
      detail = body;
    }
  } catch {
    // A non-JSON 502 still has to show its status, not a parse stack.
  }
  return new GalleryApiError(res.status, detail, path);
}

async function getJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) throw await toGalleryApiError(res, path);
  return (await res.json()) as T;
}

function thumbSrc(path: string | null | undefined): string | null {
  const resolved = resolveVideoThumbnail(path, 160, 90);
  if (!resolved) return null;
  return /^https?:\/\//i.test(resolved)
    ? resolved
    : `/api/local/media?path=${encodeURIComponent(resolved)}`;
}

/** research.thread emits plural `sources`/`snippets`; the twin and legacy rows
 *  carry the singular spellings. Reading only one shape dropped evidence. */
function eventSource(event: GalleryEvent): string {
  if (event.source) return event.source;
  const list = Array.isArray(event.sources) ? event.sources : [];
  return list.filter(Boolean).join(' + ') || 'thread';
}

function eventSnippet(event: GalleryEvent): string {
  if (event.snippet) return event.snippet;
  const list = Array.isArray(event.snippets) ? event.snippets : [];
  return list.filter(Boolean).join(' ').trim();
}

function clock(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  return `${String(Math.floor(s / 3600)).padStart(2, '0')}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}

function duration(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  return h ? `${h}h ${Math.floor((s % 3600) / 60)}m` : `${Math.floor(s / 60)}m`;
}

function ChapterThumb({ path, hour }: { path: string; hour: number }) {
  const [failed, setFailed] = useState(false);
  const src = thumbSrc(path);
  if (!src || failed) {
    return (
      <div className="gv-thumb gv-thumb-empty" aria-hidden>
        <Play size={14} />
      </div>
    );
  }
  return (
    <img
      className="gv-thumb"
      src={src}
      alt={`Thumbnail for hour ${hour}`}
      loading="lazy"
      decoding="async"
      onError={() => setFailed(true)}
    />
  );
}

function EntryThumb({ path }: { path: string | null }) {
  const [failed, setFailed] = useState(false);
  const src = thumbSrc(path);
  if (!src || failed) {
    return (
      <div className="gv-entry-thumb gv-thumb-empty" aria-hidden>
        <Play size={12} />
      </div>
    );
  }
  return (
    <img
      className="gv-entry-thumb"
      src={src}
      alt=""
      loading="lazy"
      decoding="async"
      onError={() => setFailed(true)}
    />
  );
}

export default function GalleryView() {
  const [entries, setEntries] = useState<GalleryEntry[] | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [omitted, setOmitted] = useState(0);
  const [detail, setDetail] = useState<GalleryDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [entriesError, setEntriesError] = useState<GalleryApiError | null>(null);
  const [detailError, setDetailError] = useState<GalleryApiError | null>(null);

  const [query, setQuery] = useState('');
  const [days, setDays] = useState(7);
  const [platforms, setPlatforms] = useState<Record<string, boolean>>({
    youtube: true,
    twitch: true,
    kick: true,
  });
  const [mode, setMode] = useState<'stitch' | 'text'>('stitch');
  const [titles, setTitles] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [job, setJob] = useState<GalleryStatus | null>(null);
  const [jobError, setJobError] = useState<GalleryApiError | null>(null);
  const pollCount = useRef(0);

  const loadEntries = useCallback(async () => {
    try {
      const payload = await getJson<GalleryList>('/api/gallery');
      const rows = Array.isArray(payload.entries) ? payload.entries : [];
      setEntries(rows);
      setOmitted(payload.omitted ?? 0);
      setEntriesError(null);
      setSelectedId((current) => rows.some((row) => row.id === current) ? current : rows[0]?.id ?? null);
    } catch (err) {
      setEntriesError(err as GalleryApiError);
    }
  }, []);

  useEffect(() => {
    void loadEntries();
  }, [loadEntries]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    let alive = true;
    setDetail(null);
    setDetailLoading(true);
    setDetailError(null);
    getJson<GalleryDetail>(`/api/gallery/${encodeURIComponent(selectedId)}`)
      .then((payload) => {
        if (alive) setDetail(payload);
      })
      .catch((err: unknown) => {
        if (alive) setDetailError(err as GalleryApiError);
      })
      .finally(() => {
        if (alive) setDetailLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [selectedId]);

  const statusUrl = job?.status_url ?? (job ? `/api/gallery/${encodeURIComponent(job.id)}/status` : null);
  useEffect(() => {
    if (!job || job.status === 'done' || job.status === 'error' || !statusUrl) return;
    let alive = true;
    let timer = 0;
    const tick = async () => {
      try {
        const next = await getJson<GalleryStatus>(statusUrl);
        if (!alive) return;
        setJob(next);
        if (next.status === 'done' || next.status === 'error') return;
      } catch (err) {
        if (alive) {
          setJobError(err as GalleryApiError);
          return;
        }
      }
      if (alive && pollCount.current++ < MAX_STATUS_POLLS) {
        timer = window.setTimeout(() => void tick(), GALLERY_POLL_MS);
      }
    };
    timer = window.setTimeout(() => void tick(), GALLERY_POLL_MS);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [job?.id, job?.status, statusUrl]);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setJobError(null);
    const clean = query.trim();
    const selected = GALLERY_PLATFORMS.filter((p) => platforms[p]);
    if (!clean) {
      setJobError(new GalleryApiError(0, 'query must be non-empty', '/api/gallery/stitch'));
      return;
    }
    if (!selected.length) {
      setJobError(new GalleryApiError(0, 'select at least one platform', '/api/gallery/stitch'));
      return;
    }
    setSubmitting(true);
    try {
      const created = await getJson<GalleryStatus>('/api/gallery/stitch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          query: clean,
          days,
          platforms: selected,
          titles,
          stitch: mode === 'stitch',
        }),
      });
      pollCount.current = 0;
      setJob(created);
      if (created.entry_id) {
        await loadEntries();
        setSelectedId(created.entry_id);
      }
    } catch (err) {
      setJobError(err as GalleryApiError);
    } finally {
      setSubmitting(false);
    }
  }

  const error = entriesError ?? detailError ?? jobError;
  const selected = entries?.find((row) => row.id === selectedId) ?? null;
  const chapters = detail && Array.isArray(detail.chapters) ? detail.chapters : [];
  const events = job?.status === 'done' && job.text_only && Array.isArray(job.events) ? job.events : [];
  /* Only the server's own route for this entry: has_video is true but the
      listing omitted video_url (older manifest) must not guess a 404 src. */
  const videoSrc = selected?.video_url ?? null;

  return (
    <section className="gv-root" aria-label="Gallery">
      <header className="gv-head">
        <div>
          <p className="gv-kicker">Research thread / stitched VOD</p>
          <h1 className="gv-title">Gallery</h1>
        </div>
        <button type="button" className="gv-refresh" onClick={() => void loadEntries()}>
          <RefreshCw size={12} /> Refresh
        </button>
      </header>

      {error ? (
        <div
          className="gv-error"
          role="alert"
          data-testid="gallery-error"
          data-error-code={error.status}
        >
          <CircleAlert size={14} />
          <span>{error.status ? `${error.status}: ${error.detail}` : error.detail}</span>
        </div>
      ) : null}

      <form className="gv-form" onSubmit={(event) => void onSubmit(event)} aria-label="Stitch form">
        <label className="gv-field gv-field-wide">
          <span>Query</span>
          <input
            type="text"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="topic or narrative thread"
          />
        </label>
        <label className="gv-field">
          <span>Days</span>
          <input
            type="number"
            min={1}
            max={365}
            value={days}
            onChange={(event) => setDays(Number(event.target.value))}
          />
        </label>
        <fieldset className="gv-fieldset">
          <legend>Platforms</legend>
          <div className="gv-inline">
            {GALLERY_PLATFORMS.map((platform) => (
              <label key={platform} className="gv-check">
                <input
                  type="checkbox"
                  checked={!!platforms[platform]}
                  onChange={(event) => setPlatforms((prev) => ({ ...prev, [platform]: event.target.checked }))}
                />
                {platform[0].toUpperCase() + platform.slice(1)}
              </label>
            ))}
          </div>
        </fieldset>
        <fieldset className="gv-fieldset">
          <legend>Opt-in</legend>
          <div className="gv-inline">
            <label className="gv-check">
              <input
                type="radio"
                name="gallery-mode"
                checked={mode === 'stitch'}
                onChange={() => setMode('stitch')}
              />
              Costurar vídeo
            </label>
            <label className="gv-check">
              <input
                type="radio"
                name="gallery-mode"
                checked={mode === 'text'}
                onChange={() => setMode('text')}
              />
              Só texto
            </label>
          </div>
        </fieldset>
        <label className="gv-check gv-titles">
          <input type="checkbox" checked={titles} onChange={(event) => setTitles(event.target.checked)} />
          Generate chapter titles
        </label>
        <button type="submit" className="gv-submit" disabled={submitting}>
          {submitting ? <Loader2 size={12} className="gv-spin" /> : null}
          {submitting ? 'Starting…' : 'Start'}
        </button>
      </form>

      {job ? (
        <div className="gv-job" role="status">
          {job.status === 'done'
            ? job.text_only
              ? `Text-only research complete (${job.event_count ?? events.length} events)`
              : `Stitched video ready${job.entry_id ? `: ${job.entry_id}` : ''}`
            : job.status === 'error'
              ? `Job failed: ${job.error?.message ?? 'unknown error'}`
              : `Job ${job.id}: ${job.status}`}
        </div>
      ) : null}

      {events.length ? (
        <ul className="gv-events" aria-label="Research events">
          {events.slice(0, 50).map((item, index) => (
            <li key={`${item.platform ?? ''}:${item.video_id ?? ''}:${item.start_sec ?? 0}:${index}`}>
              <span className="gv-event-source">{eventSource(item)}</span>
              <span>{eventSnippet(item)}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {job?.status === 'done' && job.text_only && job.events_omitted ? (
        <p className="gv-muted">{job.events_omitted} more events omitted from the status record</p>
      ) : null}

      <div className="gv-grid">
        <section className="gv-list" aria-label="Stitched videos">
          <h2 className="gv-section-title">Stitched videos</h2>
          {entries === null && !entriesError ? <p className="gv-muted">Loading gallery…</p> : null}
          {entries && entries.length === 0 ? <p className="gv-muted">No stitched videos yet</p> : null}
          {entries?.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`gv-entry${item.id === selectedId ? ' gv-entry-active' : ''}`}
              aria-current={item.id === selectedId ? 'true' : undefined}
              onClick={() => setSelectedId(item.id)}
            >
              <EntryThumb path={item.thumbnail} />
              <span className="gv-entry-body">
                <span className="gv-entry-title">{item.title}</span>
                <span className="gv-entry-meta">
                  {item.chapter_count} chapters · {duration(item.duration_sec)}
                </span>
              </span>
            </button>
          ))}
          {omitted ? <p className="gv-muted">{omitted} older entries omitted by the listing cap</p> : null}
        </section>

        <section className="gv-chapters" aria-label="Chapters">
          <h2 className="gv-section-title">
            {selected ? selected.title : 'Chapters'}
          </h2>
          {!selectedId ? <p className="gv-muted">Select a video to see its hour-by-hour chapters.</p> : null}
          {selectedId && detailLoading ? <p className="gv-muted">Loading chapters…</p> : null}
          {selected && detail?.has_video && videoSrc ? (
            <video
              className="gv-video"
              data-testid="gallery-video"
              src={videoSrc}
              controls
              preload="metadata"
            />
          ) : null}
          {selected && detail?.has_video && !videoSrc ? (
            <p className="gv-muted">This entry has a video file the list did not reference; open /api/gallery/{selected.id}/video.</p>
          ) : null}
          {selectedId && detail && chapters.length === 0 ? (
            <p className="gv-muted">This entry has no chapters yet.</p>
          ) : null}
          {chapters.length ? (
            <ol className="gv-chapter-list">
              {chapters.map((item) => (
                <li className="gv-chapter" key={`${item.hour}:${item.start_sec}`}>
                  <ChapterThumb path={item.thumbnail} hour={item.hour} />
                  <div className="gv-chapter-body">
                    <span className="gv-hour">Hour {item.hour}</span>
                    <h3 className="gv-chapter-title">{item.title}</h3>
                    <span className="gv-chapter-time">{clock(item.start_sec)} – {clock(item.end_sec)}</span>
                  </div>
                </li>
              ))}
            </ol>
          ) : null}
        </section>
      </div>
    </section>
  );
}
