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
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { CircleAlert, Download, Loader2, Play, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { resolveVideoThumbnail } from '../channelUtils';
import './GalleryView.css';

export const GALLERY_PLATFORMS = ['youtube', 'twitch', 'kick'] as const;
export const GALLERY_POLL_MS = 1500;
/** One queued job is watched at most this many times; a job that never settles
 *  becomes an honest message, not an endless timer on the UI thread. */
const MAX_STATUS_POLLS = 120;
const MAX_GALLERY_CUT_RANGES = 8;

export async function galleryJoinEntryId(downloadId: string): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) throw new Error('Secure hash support is unavailable in this browser.');
  const digest = new Uint8Array(await subtle.digest(
    'SHA-256',
    new TextEncoder().encode(downloadId),
  ));
  const token = Array.from(digest.slice(0, 16), (byte) => byte.toString(16).padStart(2, '0')).join('');
  return `context-join-${token}`;
}

interface GalleryViewProps {
  /** Download-manager id returned by POST /api/download/join after completion. */
  focusJoinDownloadId?: string | null;
  onFocusJoinHandled?: (downloadId: string) => void;
}

export interface GalleryEntry {
  id: string;
  kind?: 'stitched' | 'context_join';
  title: string;
  duration_sec: number;
  chapter_count: number;
  segment_count?: number;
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

type HourTitleVideoRef = { platform: string; video_id: string };
type HourTitleEvidence = { kind?: string; platform?: string; video_id?: string; requested_platform?: string; requested_video_id?: string; excerpt?: string };
type HourTitleSequenceItem = HourTitleVideoRef & {
  sequence_order: number;
  sequence_basis: string;
  continuity_scope: string;
  channel?: string | null;
  source_title?: string | null;
  source_hour: number;
  start_sec: number;
  end_sec: number;
  wall_start_at?: string | null;
  wall_end_at?: string | null;
  timestamp_provenance?: string;
  status: string;
  title?: string | null;
  title_source?: string | null;
  evidence: HourTitleEvidence[];
};
type HourTitlesResult = {
  status?: string;
  oracle_status?: string;
  total_hours?: number;
  chronology_status?: string;
  narrative_sequence?: HourTitleSequenceItem[];
  videos: Array<HourTitleVideoRef & { title?: string | null; channel?: string | null; started_at?: string | null; timestamp_status?: string; timestamp_provenance?: string; hours: Array<{
    source_hour: number; wall_start_at?: string | null; timestamp_provenance?: string; status: string; title?: string | null;
    title_source?: string | null; evidence: HourTitleEvidence[];
  }> }>;
};

const EMPTY_GALLERY_EVENTS: GalleryEvent[] = [];
const MAX_HOUR_TITLE_VODS = 12;
const sourceVideoKey = (video: HourTitleVideoRef) => `${video.platform}:${video.video_id}`;

function sourceVideosFromEvents(events: GalleryEvent[]): HourTitleVideoRef[] {
  const unique = new Map<string, HourTitleVideoRef>();
  for (const event of events) {
    const platform = event.platform?.trim().toLowerCase();
    const video_id = event.video_id?.trim();
    if (!platform || !video_id || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(video_id)
      || !GALLERY_PLATFORMS.includes(platform as typeof GALLERY_PLATFORMS[number])) continue;
    const ref = { platform, video_id };
    unique.set(sourceVideoKey(ref), ref);
  }
  return Array.from(unique.values());
}

export interface GalleryChapter {
  hour: number;
  start_sec: number;
  end_sec: number;
  title: string;
  thumbnail: string;
  events?: GalleryEvent[];
}

export interface GalleryNarrativeItem {
  platform: string;
  video_id: string;
  /** Zero-based hour bucket in the original source VOD. */
  source_hour: number;
  /** Position in the stitched gallery video, in seconds. */
  start_sec: number;
  title: string;
  events: GalleryEvent[];
}

export interface GalleryJoinSegment {
  platform: string | null;
  video_id: string | null;
  channel: string | null;
  source_title: string | null;
  source_start_sec: number;
  source_end_sec: number;
  planned_output_start_sec: number;
  planned_output_end_sec: number;
}

export interface GalleryDetail {
  id: string;
  title: string;
  duration_sec: number;
  chapters: GalleryChapter[];
  narrative?: GalleryNarrativeItem[];
  kind?: 'stitched' | 'context_join';
  timeline_kind?: string;
  join_segments?: GalleryJoinSegment[];
  has_video: boolean;
}

export interface GalleryCutRange {
  start_sec: number;
  end_sec: number;
}

interface GalleryCutResult {
  download_url: string;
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
  kind?: string;
  progress?: Record<string, unknown>;
  result?: HourTitlesResult;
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

export default function GalleryView({ focusJoinDownloadId = null, onFocusJoinHandled }: GalleryViewProps = {}) {
  const [entries, setEntries] = useState<GalleryEntry[] | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [omitted, setOmitted] = useState(0);
  const [detail, setDetail] = useState<GalleryDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [entriesError, setEntriesError] = useState<GalleryApiError | null>(null);
  const [detailError, setDetailError] = useState<GalleryApiError | null>(null);
  const [focusError, setFocusError] = useState<string | null>(null);
  const [playhead, setPlayhead] = useState(0);
  const [cutStart, setCutStart] = useState<number | null>(null);
  const [cutEnd, setCutEnd] = useState<number | null>(null);
  const [cuts, setCuts] = useState<GalleryCutRange[]>([]);
  const [cutError, setCutError] = useState<string | null>(null);
  const [cutting, setCutting] = useState(false);
  const [cutFeedback, setCutFeedback] = useState<string | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const cutRequestId = useRef(0);
  const focusJoinDownloadIdRef = useRef(focusJoinDownloadId);
  focusJoinDownloadIdRef.current = focusJoinDownloadId;
  const onFocusJoinHandledRef = useRef(onFocusJoinHandled);
  onFocusJoinHandledRef.current = onFocusJoinHandled;

  const [query, setQuery] = useState('');
  const [days, setDays] = useState(7);
  const [entireArchive, setEntireArchive] = useState(false);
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
  const [hourTitleJob, setHourTitleJob] = useState<GalleryStatus | null>(null);
  const [hourTitleError, setHourTitleError] = useState<GalleryApiError | null>(null);
  const [startingHourTitles, setStartingHourTitles] = useState(false);
  const hourTitlePollCount = useRef(0);

  const loadEntries = useCallback(async () => {
    const requestedDownloadId = focusJoinDownloadIdRef.current;
    setFocusError(null);
    try {
      const payload = await getJson<GalleryList>('/api/gallery');
      let rows = Array.isArray(payload.entries) ? payload.entries : [];
      let requestedEntryId: string | null = null;
      if (requestedDownloadId) {
        try {
          requestedEntryId = await galleryJoinEntryId(requestedDownloadId);
          if (!rows.some((row) => row.id === requestedEntryId)) {
            // The normal listing is capped. A completed join can fall beyond
            // that cap, so resolve its exact artifact through the detail route.
            const requestedDetail = await getJson<GalleryDetail>(
              `/api/gallery/${encodeURIComponent(requestedEntryId)}`,
            );
            if (!requestedDetail.has_video) throw new Error('Gallery artifact has no playable video.');
            rows = [{
              id: requestedEntryId,
              kind: 'context_join',
              title: requestedDetail.title,
              duration_sec: requestedDetail.duration_sec,
              chapter_count: requestedDetail.join_segments?.length ?? 0,
              segment_count: requestedDetail.join_segments?.length ?? 0,
              thumbnail: null,
              video_url: `/api/gallery/${encodeURIComponent(requestedEntryId)}/video`,
            }, ...rows];
          }
        } catch (err) {
          setFocusError(err instanceof Error ? err.message : 'The completed join is not available in Gallery yet.');
          requestedEntryId = null;
        }
      }
      setEntries(rows);
      setOmitted(payload.omitted ?? 0);
      setEntriesError(null);
      const focusedEntryId = requestedEntryId;
      setSelectedId((current) => focusedEntryId && rows.some((row) => row.id === focusedEntryId)
        ? focusedEntryId
        : rows.some((row) => row.id === current) ? current : rows[0]?.id ?? null);
      if (requestedDownloadId && focusedEntryId && rows.some((row) => row.id === focusedEntryId)) {
        onFocusJoinHandledRef.current?.(requestedDownloadId);
      }
    } catch (err) {
      setEntriesError(err as GalleryApiError);
    }
  }, []);

  useEffect(() => {
    if (!focusJoinDownloadId) void loadEntries();
  }, [loadEntries]);

  useEffect(() => {
    if (focusJoinDownloadId) void loadEntries();
  }, [focusJoinDownloadId, loadEntries]);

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

  useEffect(() => {
    cutRequestId.current += 1;
    setPlayhead(0);
    setCutStart(null);
    setCutEnd(null);
    setCuts([]);
    setCutError(null);
    setCutFeedback(null);
    setCutting(false);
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

  const hourTitleStatusUrl = hourTitleJob?.status_url ?? (
    hourTitleJob ? `/api/gallery/${encodeURIComponent(hourTitleJob.id)}/status` : null
  );
  useEffect(() => {
    if (!hourTitleJob || hourTitleJob.status === 'done' || hourTitleJob.status === 'error' || !hourTitleStatusUrl) return;
    let alive = true;
    let timer = 0;
    const tick = async () => {
      try {
        const next = await getJson<GalleryStatus>(hourTitleStatusUrl);
        if (!alive) return;
        setHourTitleJob(next);
        if (next.status === 'done' || next.status === 'error') return;
      } catch (err) {
        if (alive) setHourTitleError(err as GalleryApiError);
        return;
      }
      if (alive && hourTitlePollCount.current++ < MAX_STATUS_POLLS) {
        timer = window.setTimeout(() => void tick(), GALLERY_POLL_MS);
      } else if (alive) {
        setHourTitleError(new GalleryApiError(0, 'hour-title job did not settle after 120 polls', hourTitleStatusUrl));
      }
    };
    timer = window.setTimeout(() => void tick(), GALLERY_POLL_MS);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [hourTitleJob?.id, hourTitleJob?.status, hourTitleStatusUrl]);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setJobError(null);
    setHourTitleJob(null);
    setHourTitleError(null);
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
          days: entireArchive ? null : days,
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

  async function onGenerateHourTitles() {
    setHourTitleError(null);
    const selected = sourceVideoRefs;
    if (!selected.length || selected.length > MAX_HOUR_TITLE_VODS) {
      setHourTitleError(new GalleryApiError(0, `select between 1 and ${MAX_HOUR_TITLE_VODS} source VODs`, '/api/gallery/hour-titles'));
      return;
    }
    setStartingHourTitles(true);
    try {
      const created = await getJson<GalleryStatus>('/api/gallery/hour-titles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ videos: selected }),
      });
      hourTitlePollCount.current = 0;
      const statusUrl = created.status_url ?? `/api/gallery/${encodeURIComponent(created.id)}/status`;
      setHourTitleJob(created.status === 'done' || created.status === 'error'
        ? await getJson<GalleryStatus>(statusUrl)
        : created);
    } catch (err) {
      setHourTitleError(err as GalleryApiError);
    } finally {
      setStartingHourTitles(false);
    }
  }

  function capturePlayhead(): number {
    const value = videoRef.current?.currentTime ?? playhead;
    return Number.isFinite(value) ? Math.max(0, value) : 0;
  }

  function seekNarrative(item: GalleryNarrativeItem) {
    const video = videoRef.current;
    if (!video || !Number.isFinite(item.start_sec) || item.start_sec < 0) return;
    video.currentTime = item.start_sec;
    setPlayhead(item.start_sec);
  }

  function seekJoinSegment(item: GalleryJoinSegment) {
    const video = videoRef.current;
    if (!video || !Number.isFinite(item.planned_output_start_sec) || item.planned_output_start_sec < 0) return;
    video.currentTime = item.planned_output_start_sec;
    setPlayhead(item.planned_output_start_sec);
  }

  function addCutRange(start: number, end: number) {
    if (cuts.length >= MAX_GALLERY_CUT_RANGES) {
      setCutError(`A single export supports up to ${MAX_GALLERY_CUT_RANGES} ranges.`);
      return;
    }
    const playerDuration = videoRef.current?.duration;
    const total = Number.isFinite(playerDuration) && playerDuration! > 0
      ? playerDuration!
      : detail?.duration_sec ?? selected?.duration_sec ?? 0;
    if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start || end > total) {
      setCutError('Cut range must have an end after its start and stay inside the video.');
      return;
    }
    setCuts((current) => [...current, { start_sec: start, end_sec: end }]);
    setCutError(null);
    setCutFeedback(null);
  }

  function addCut() {
    const start = cutStart;
    const end = cutEnd;
    if (start === null || end === null) {
      setCutError('Mark both the start and end from the video playhead.');
      return;
    }
    addCutRange(start, end);
    setCutStart(null);
    setCutEnd(null);
  }

  async function exportCuts() {
    if (!selectedId || cuts.length === 0 || cutting) return;
    const requestEntryId = selectedId;
    const requestCuts = cuts.map((cut) => ({ ...cut }));
    const requestId = ++cutRequestId.current;
    const path = `/api/gallery/${encodeURIComponent(requestEntryId)}/cut`;
    setCutting(true);
    setCutError(null);
    setCutFeedback(null);
    try {
      const result = await getJson<GalleryCutResult>(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ranges: requestCuts }),
      });
      const expectedPrefix = `/api/gallery/${encodeURIComponent(requestEntryId)}/cut/`;
      const rawUrl = result.download_url;
      const token = typeof rawUrl === 'string' && rawUrl.startsWith(expectedPrefix)
        ? rawUrl.slice(expectedPrefix.length)
        : '';
      let parsedUrl: URL | null = null;
      try {
        if (typeof rawUrl === 'string') parsedUrl = new URL(rawUrl, window.location.origin);
      } catch {
        // Malformed URLs are rejected by the exact path/token check below.
      }
      if (
        !parsedUrl
        || !/^[a-f0-9]{32}$/i.test(token)
        || parsedUrl.origin !== window.location.origin
        || parsedUrl.pathname !== `${expectedPrefix}${token}`
        || parsedUrl.search !== ''
        || parsedUrl.hash !== ''
      ) {
        throw new Error('The server returned an invalid cut download link.');
      }
      const anchor = document.createElement('a');
      anchor.href = rawUrl;
      anchor.download = `${requestEntryId}-cuts.mp4`;
      anchor.rel = 'noopener';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      if (cutRequestId.current === requestId) {
        setCutFeedback(`${requestCuts.length} cut${requestCuts.length === 1 ? '' : 's'} ready; download started.`);
      }
    } catch (err) {
      if (cutRequestId.current === requestId) {
        setCutError(err instanceof Error ? err.message : 'Could not create the cut video.');
      }
    } finally {
      if (cutRequestId.current === requestId) setCutting(false);
    }
  }

  const error = entriesError ?? detailError ?? jobError ?? hourTitleError;
  const selected = entries?.find((row) => row.id === selectedId) ?? null;
  const chapters = detail && Array.isArray(detail.chapters) ? detail.chapters : [];
  const narrative = detail && Array.isArray(detail.narrative) ? detail.narrative : [];
  const joinSegments = detail && Array.isArray(detail.join_segments) ? detail.join_segments : [];
  const events = job?.status === 'done' && job.text_only && Array.isArray(job.events) ? job.events : EMPTY_GALLERY_EVENTS;
  const sourceVideoRefs = useMemo(() => sourceVideosFromEvents(events), [events]);
  const hourlyResult = hourTitleJob?.status === 'done' ? hourTitleJob.result : undefined;
  const narrativeSequence = hourlyResult?.narrative_sequence ?? [];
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
      {focusError ? <p className="gv-muted" role="alert">Could not open the completed join: {focusError}</p> : null}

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
        <div className="gv-field">
          <label htmlFor="gv-days">Days</label>
          <input
            id="gv-days"
            type="number"
            min={1}
            max={365}
            value={days}
            disabled={entireArchive}
            onChange={(event) => setDays(Number(event.target.value))}
          />
          <label className="gv-check gv-archive-scope">
            <input
              type="checkbox"
              checked={entireArchive}
              onChange={(event) => setEntireArchive(event.target.checked)}
            />
            Entire archive
          </label>
        </div>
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
                {platform === 'youtube' ? 'YouTube' : platform[0].toUpperCase() + platform.slice(1)}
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

      {job?.status === 'done' && job.text_only && sourceVideoRefs.length ? (
        <section className="gv-narrative" aria-label="Hourly narrative generation">
          <h2 className="gv-section-title">Build an hourly narrative from the research VODs</h2>
          <p className="gv-muted">Uses the source VODs represented in the events above and preserves each requested VOD plus the transcript/chat source behind its evidence.</p>
          <p className="gv-narrative-origin">{sourceVideoRefs.map((video) => `${video.platform} VOD ${video.video_id}`).join(' · ')}</p>
          {sourceVideoRefs.length > MAX_HOUR_TITLE_VODS ? (
            <p className="gv-muted">This run found {sourceVideoRefs.length} VODs; refine the query to stay within the {MAX_HOUR_TITLE_VODS}-VOD service limit.</p>
          ) : null}
          <button type="button" className="gv-submit"
            disabled={startingHourTitles || sourceVideoRefs.length === 0 || sourceVideoRefs.length > MAX_HOUR_TITLE_VODS}
            onClick={() => void onGenerateHourTitles()}>
            {startingHourTitles ? <Loader2 size={12} className="gv-spin" /> : null}
            {startingHourTitles ? 'Starting narrative…' : 'Generate hourly narrative'}
          </button>
          {hourTitleJob && <div className="gv-job" role="status">{hourTitleJob.status === 'done'
            ? `Hourly narrative ${hourlyResult?.status ?? 'complete'} · ${hourlyResult?.total_hours ?? 0} VOD hours · oracle ${hourlyResult?.oracle_status ?? 'status unavailable'}`
            : hourTitleJob.status === 'error' ? `Hourly narrative failed: ${hourTitleJob.error?.message ?? 'unknown error'}`
              : `Hourly narrative ${hourTitleJob.id}: ${hourTitleJob.status}`}</div>}
          {narrativeSequence.length ? (
            <section className="gv-narrative" aria-label="Cross-live narrative sequence">
              <h3 className="gv-narrative-heading">Cross-live sequence · {hourlyResult?.chronology_status ?? 'chronology unknown'}</h3>
              <p className="gv-muted">Global order follows verified Twitch/Kick broadcast starts plus VOD offsets. Entries without a verified start stay grouped by source VOD in source-hour order.</p>
              <ol className="gv-narrative-list">
                {narrativeSequence.map((item) => (
                  <li className="gv-narrative-item" key={item.sequence_order}>
                    <h4>{item.title || `Hour ${item.source_hour}: ${item.status.replace(/_/g, ' ')}`}</h4>
                    <span className="gv-narrative-origin">#{item.sequence_order} · {item.channel || item.platform} · {item.platform} VOD {item.video_id}{item.source_title ? ` · ${item.source_title}` : ''}</span>
                    <span className="gv-chapter-time">{item.wall_start_at ? `Broadcast ${item.wall_start_at.replace('T', ' ').replace('Z', ' UTC')}` : `VOD hour ${item.source_hour} · broadcast time unknown`}{item.timestamp_provenance ? ` · ${item.timestamp_provenance}` : ''} · {item.continuity_scope.replace(/_/g, ' ')}</span>
                    <details className="gv-narrative-evidence"><summary>Evidence ({item.evidence.length})</summary><ul>
                      {item.evidence.map((evidence, index) => <li key={`${evidence.kind ?? 'evidence'}:${evidence.video_id ?? ''}:${index}`}>
                        {evidence.kind ?? 'evidence'} · requested {evidence.requested_platform ?? item.platform} VOD {evidence.requested_video_id ?? item.video_id} · source {evidence.platform ?? item.platform} VOD {evidence.video_id ?? item.video_id}
                        {evidence.excerpt && <p>{evidence.excerpt}</p>}
                      </li>)}
                    </ul></details>
                  </li>
                ))}
              </ol>
            </section>
          ) : null}
          {hourlyResult?.videos?.map((video) => (
            <section className="gv-narrative" aria-label={`Hourly titles for ${video.platform} VOD ${video.video_id}`} key={`${video.platform}:${video.video_id}`}>
              <h3 className="gv-narrative-heading">{video.title || video.channel || `${video.platform} VOD ${video.video_id}`}</h3>
              <p className="gv-narrative-origin">Requested source: {video.platform} · VOD {video.video_id}{video.channel ? ` · ${video.channel}` : ''}{video.timestamp_status === 'known' && video.started_at ? ` · broadcast start ${video.started_at} · ${video.timestamp_provenance ?? 'verified platform start'}` : ' · broadcast time unknown; source-hour order only'}{video.started_at && video.timestamp_status !== 'known' ? ` · stored started_at ${video.started_at} (unverified for broadcast)` : ''}</p>
              <ol className="gv-narrative-list">{video.hours.map((hour, index) => <li className="gv-narrative-item" key={`${hour.source_hour}:${index}`}>
                <h4>{hour.title || `Hour ${hour.source_hour}: ${hour.status.replace(/_/g, ' ')}`}</h4>
                <span className="gv-chapter-time">{hour.wall_start_at ? `Broadcast ${hour.wall_start_at.replace('T', ' ').replace('Z', ' UTC')}` : `VOD hour ${hour.source_hour} · wall time unknown`}{hour.timestamp_provenance ? ` · ${hour.timestamp_provenance}` : ''}</span>
                {hour.title_source && <span className="gv-narrative-origin">Title source: {hour.title_source}</span>}
                <details className="gv-narrative-evidence"><summary>Evidence ({hour.evidence.length})</summary><ul>
                  {hour.evidence.map((item, index) => <li key={`${item.kind ?? 'evidence'}:${item.video_id ?? ''}:${index}`}>
                    {item.kind ?? 'evidence'} · requested {item.requested_platform ?? video.platform} VOD {item.requested_video_id ?? video.video_id} · source {item.platform ?? video.platform} VOD {item.video_id ?? video.video_id}
                    {item.excerpt && <p>{item.excerpt}</p>}
                  </li>)}
                </ul></details>
              </li>)}</ol>
            </section>
          ))}
        </section>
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
              {item.kind === 'context_join'
                ? `${item.segment_count ?? item.chapter_count} joined moments · ${duration(item.duration_sec)}`
                : `${item.chapter_count} chapters · ${duration(item.duration_sec)}`}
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
              ref={videoRef}
              src={videoSrc}
              controls
              preload="metadata"
              onTimeUpdate={(event) => {
                const next = event.currentTarget.currentTime;
                if (Number.isFinite(next)) {
                  setPlayhead((current) => Math.floor(current) === Math.floor(next) ? current : next);
                }
              }}
            />
          ) : null}
          {selected && detail?.has_video && videoSrc ? (
            <section className="gv-cut-editor" aria-label="Cut editor">
              <div className="gv-cut-heading">
                <div>
                  <h3>Multiple cuts</h3>
                  <p>Mark up to {MAX_GALLERY_CUT_RANGES} ranges from the player; export follows the order listed.</p>
                </div>
                <span className="gv-playhead">Playhead {clock(playhead)}</span>
              </div>
              <div className="gv-cut-markers">
                <div className="gv-cut-marker">
                  <span>Start</span>
                  <strong>{cutStart === null ? 'Not set' : clock(cutStart)}</strong>
                  <button type="button" aria-label="Use playhead for start" onClick={() => { setCutStart(capturePlayhead()); setCutError(null); }}>
                    Use playhead
                  </button>
                </div>
                <div className="gv-cut-marker">
                  <span>End</span>
                  <strong>{cutEnd === null ? 'Not set' : clock(cutEnd)}</strong>
                  <button type="button" aria-label="Use playhead for end" onClick={() => { setCutEnd(capturePlayhead()); setCutError(null); }}>
                    Use playhead
                  </button>
                </div>
                <button type="button" className="gv-cut-add" onClick={addCut}>
                  <Plus size={13} /> Add range
                </button>
              </div>
              {cutError ? <p className="gv-cut-error" role="alert">{cutError}</p> : null}
              {cuts.length ? (
                <ol className="gv-cut-list" aria-label="Selected cuts">
                  {cuts.map((range, index) => (
                    <li key={`${range.start_sec}:${range.end_sec}:${index}`}>
                      <span><b>{index + 1}</b> {clock(range.start_sec)} – {clock(range.end_sec)}</span>
                      <button
                        type="button"
                        aria-label={`Remove cut ${index + 1}`}
                        onClick={() => setCuts((current) => current.filter((_, cutIndex) => cutIndex !== index))}
                      >
                        <Trash2 size={13} />
                      </button>
                    </li>
                  ))}
                </ol>
              ) : <p className="gv-muted">No ranges selected yet.</p>}
              <div className="gv-cut-footer">
                <button type="button" className="gv-cut-export" disabled={!cuts.length || cutting} onClick={() => void exportCuts()}>
                  {cutting ? <Loader2 size={13} className="gv-spin" /> : <Download size={13} />}
                  {cutting ? 'Preparing…' : `Export ${cuts.length ? `${cuts.length} ` : ''}cut${cuts.length === 1 ? '' : 's'}`}
                </button>
                {cutFeedback ? <span role="status">{cutFeedback}</span> : null}
              </div>
            </section>
          ) : null}
          {selected && detail?.has_video && !videoSrc ? (
            <p className="gv-muted">This entry has a video file the list did not reference; open /api/gallery/{selected.id}/video.</p>
          ) : null}
          {selectedId && detail && chapters.length === 0 && narrative.length === 0 && joinSegments.length === 0 ? (
            <p className="gv-muted">This entry has no chapters yet.</p>
          ) : null}
          {joinSegments.length ? (
            <section className="gv-narrative" aria-label="Joined moments">
              <h3 className="gv-narrative-heading">Joined moments</h3>
              <p className="gv-muted">Video positions are planned from requested source durations; keyframe boundaries can shift the actual timing.</p>
              <ol className="gv-narrative-list">
                {joinSegments.map((item, index) => {
                  const identity = [item.platform, item.video_id ? `VOD ${item.video_id}` : null, item.channel]
                    .filter(Boolean).join(' · ') || 'Source identity unavailable';
                  const title = item.source_title || identity;
                  return (
                    <li className="gv-narrative-item" key={`${item.platform ?? ''}:${item.video_id ?? ''}:${index}`}>
                      <div className="gv-narrative-main">
                        <div className="gv-narrative-copy">
                          <h4>{title}</h4>
                          <span className="gv-narrative-origin">{identity}</span>
                          <span className="gv-chapter-time">
                            Source {clock(item.source_start_sec)} – {clock(item.source_end_sec)}
                          </span>
                          <span className="gv-chapter-time">
                            Planned video {clock(item.planned_output_start_sec)} – {clock(item.planned_output_end_sec)}
                          </span>
                        </div>
                        <div className="gv-inline">
                          <button
                            type="button"
                            className="gv-narrative-seek"
                            aria-label={`Seek to joined moment ${index + 1}`}
                            disabled={!videoSrc || !detail?.has_video}
                            onClick={() => seekJoinSegment(item)}
                          >
                            <Play size={12} /> Seek
                          </button>
                          <button
                            type="button"
                            className="gv-narrative-seek"
                            aria-label={`Add joined moment ${index + 1} to cuts`}
                            disabled={!videoSrc || !detail?.has_video}
                            onClick={() => addCutRange(item.planned_output_start_sec, item.planned_output_end_sec)}
                          >
                            <Plus size={12} /> Add to cuts
                          </button>
                        </div>
                      </div>
                    </li>
                  );
                })}
              </ol>
            </section>
          ) : null}
          {narrative.length ? (
            <section className="gv-narrative" aria-label="Narrative moments">
              <h3 className="gv-narrative-heading">Narrative moments</h3>
              <ol className="gv-narrative-list">
                {narrative.map((item, index) => (
                  <li className="gv-narrative-item" key={`${item.platform}:${item.video_id}:${item.source_hour}:${item.start_sec}:${index}`}>
                    <div className="gv-narrative-main">
                      <div className="gv-narrative-copy">
                        <h4>{item.title}</h4>
                        <span className="gv-narrative-origin">
                          {item.platform} · VOD {item.video_id} · original hour {item.source_hour + 1}
                        </span>
                        <span className="gv-chapter-time">Montage {clock(item.start_sec)}</span>
                      </div>
                      <button
                        type="button"
                        className="gv-narrative-seek"
                        aria-label={`Seek to ${item.title} in the stitched video`}
                        disabled={!videoSrc || !detail?.has_video}
                        onClick={() => seekNarrative(item)}
                      >
                        <Play size={12} /> Seek
                      </button>
                    </div>
                    <details className="gv-narrative-evidence">
                      <summary>Evidence ({item.events.length})</summary>
                      {item.events.length ? (
                        <ul>
                          {item.events.map((event, eventIndex) => (
                            <li key={`${event.platform ?? ''}:${event.video_id ?? ''}:${event.start_sec ?? ''}:${eventIndex}`}>
                              <span>{eventSource(event)}</span>
                              <p>{eventSnippet(event) || 'No text snippet available.'}</p>
                              {Number.isFinite(event.start_sec) ? <small>Source {clock(event.start_sec ?? 0)}</small> : null}
                            </li>
                          ))}
                        </ul>
                      ) : <p className="gv-muted">No evidence events attached.</p>}
                    </details>
                  </li>
                ))}
              </ol>
            </section>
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
