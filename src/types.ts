/**
 * Shared type definitions extracted from App.tsx.
 */

export interface VideoInfo {
  id: string;
  title: string | null;
  duration: number | null;
  duration_string: string | null;
  uploader: string | null;
  /** Broadcaster login/slug when returned by the API (e.g. Twitch VOD owner login). */
  channel?: string | null;
  thumbnail: string | null;
  webpage_url: string | null;
  extractor: string | null;
  is_live: boolean | null;
  qualities: string[];
  platform: string | null;
  created_at?: string | null;
  views?: number | null;
  size_by_quality?: Record<string, number>;
  estimated_bytes?: number;
  bitrate_kbps?: number;
}

export interface DownloadState {
  download_id: string;
  url: string;
  type: string;
  platform: string;
  status: string;
  progress: number;
  output_file: string;
  error: string | null;
  started_at: string;
  title?: string | null;
  channel?: string | null;
  thumbnail?: string | null;
}

export interface DownloadsResponse {
  queue: DownloadState[];
  /** Failed / Cancelled / Interrupted entries — resumable, but not "active". */
  recent?: DownloadState[];
  history: DownloadState[];
}

export interface ChannelVideo {
  id: string;
  platform: string;
  title: string;
  duration: number | null;
  duration_string?: string | null;
  created_at: string | null;
  views: number | null;
  thumbnail_url: string | null;
  url: string;
  channel: string;
  /** 'short' is real and arrives on the wire: youtube_service
   *  _content_kind_for_playlist() returns it for the shorts playlist and
   *  _classify_youtube_video() returns it for any /shorts/ url, and that value
   *  is what lands here (and in the archive `kind` column). The old union
   *  omitted it, which made every `=== 'short'` a compile error and hid the
   *  fact that shorts and clips are different kinds. */
  content_kind?: 'vod' | 'clip' | 'stream' | 'short';
  /** Twitch-only: what the row ACTUALLY is on the platform — `ARCHIVE` (a
   *  recorded broadcast), `HIGHLIGHT` (a clip-length edit published as a
   *  video) or `UPLOAD`. Twitch's channel list mixes all three with no filter,
   *  so anything that treats a row as a full broadcast (a resume offset, a trim
   *  window, a download) must check this first. Absent on non-Twitch rows and
   *  on index rows the type was never learned for. */
  broadcast_type?: string | null;
  /** Detected channel language ('pt'/'en'/'es'/raw code; absent = unknown). */
  channel_language?: string | null;
  /** yt-dlp availability — 'subscriber_only' marks members-only rows (no preview possible). */
  availability?: string | null;
  /** WS-4: original (non-auto-translated) YouTube title + its language. */
  original_title?: string | null;
  original_language?: string | null;
}

export interface ListedChannelVideo extends ChannelVideo {
  /** 1-based index within the currently visible list for this platform. */
  platformListIndex: number;
}

/** Channel list row badge shown on main preview when opened from Channels. */
export interface ChannelPreviewBadge {
  platform: string;
  platformListIndex: number;
  isClip: boolean;
}

export interface AppSettings {
  download_folder: string;
  download_folder_confirmed?: boolean;
  download_threads: number;
  max_cache_mb: number;
  video_encoder?: string;
  throttle_kib: number;
  ffmpeg_path: string;
  temp_folder: string;
  /** Cache root for large EPHEMERAL on-disk caches — yt-dlp cache, temp
   * files ('' = auto -> biggest fixed drive). AI model weights live under
   * whisper_model_cache, NOT here. */
  cache_dir?: string;
  /** Transcripts/chat data root — archive DB lives here ('' = auto ->
   * fastest usable drive; an explicit path wins). Takes effect after
   * restart (DB relocation). */
  data_dir?: string;
  youtube_cookies_file?: string;
  youtube_cookies_browser?: string;
  youtube_visitor_data?: string;
  youtube_po_token?: string;
  youtube_tokens_file?: string;
  youtube_auto_auth?: boolean;
  youtube_pot_headless?: boolean;
  youtube_wpc_pot?: boolean;
  quality: string;
  panel_layout?: PersistedPanelLayout | null;
  window_geometry?: Record<string, number | boolean> | null;
  saved_channels?: SavedChannel[] | null;
  channel_kick_enabled?: boolean;
  channel_twitch_enabled?: boolean;
  channel_youtube_enabled?: boolean;
  channel_content_filter?: 'vods' | 'clips' | 'streams' | 'shorts';
  skip_youtube_startup_warm?: boolean;
  /** Run at Windows boot (HKCU Run key -> --autostart): launches
   * hidden-to-tray with quiet pacing for background work. */
  start_with_windows?: boolean;
  download_layout?: 'flat' | 'typed';
  download_transcript_sidecar?: boolean;
  /** 'srt' (default, editor-importable subtitles) | 'srt+txt' | 'txt' */
  download_transcript_sidecar_format?: 'srt' | 'srt+txt' | 'txt';
  cookie_bridge_enabled?: boolean;
  /** One-click extension auto-install: ON offers the install on first run;
   * OFF = manual drag-and-drop only. Absent on older backends -> ON. */
  auto_install_extension?: boolean;
  /** Pause/resume the saved-channel and manual-term transcript watcher. */
  entity_watch_enabled?: boolean;
  /** Owner switch (Settings > Danger Zone): transcription only — ASR models
   *  and the ffmpeg media work behind them wait until the owner asks. Chat
   *  history, warm sweeps and previews keep running (they are cheap network
   *  work, and chat is the only heat source the UI has). Persisted. */
  transcribe_paused?: boolean;
  /** Slow-disk warning (services/disk_burden.py): "don't show again". */
  disk_warning_hidden?: boolean;
  /** Settings > Legibilidade: text scale per surface + contrast preset. */
  a11y?: {
    text: number;
    chat: number;
    transcript: number;
    search: number;
    contrast: 'normal' | 'high' | 'max';
  };
  /** Post-merge field (VOD retention slice); absent on older backends -> default 5. */
  archive_vod_keep_count?: number;
  /** AI-models folder — home of all model weights (parakeet, embed ONNX,
   * PANNs + tokenizers). '' = auto -> best-value drive (free space +
   * speed). */
  whisper_model_cache?: string | null;
  /** Captions-first: skip ASR for YouTube videos that already have
   * auto-caption rows at ingest (absent on older backends -> default true). */
  yt_subtitles_first?: boolean;
  /** Queue management (absent on older backends -> the defaults below).
   *  auto: add a channel and its newest videos get transcribed without
   *  waiting for the user to open one. latest_per_channel: how many of a
   *  channel's most recent videos are candidates. concurrency: VODs
   *  transcribed at once (1 = one VOD at a time, all lanes on it; 0 = one
   *  VOD per lane). focus_pauses_queue: the item the user is interacting
   *  with gets the transcribe queue. force_transcribe: run ASR even while
   *  the caption question is open. */
  archive_auto_transcribe?: boolean;
  archive_transcribe_latest_per_channel?: number;
  archive_transcribe_concurrency?: number;
  archive_focus_pauses_queue?: boolean;
  archive_force_transcribe?: boolean;
  /** Default ASR language for parakeet jobs: 'auto' or a family code ('pt','en','es'). */
  asr_language?: string;
  /** Per-channel ASR override: channel slug -> 'auto' or family code. */
  channel_asr_languages?: Record<string, string> | null;
  /** App UI language: 'en' | 'pt-BR' | 'es'. Absent/'' = not set yet —
   * the FE seeds it from the system language on first run. */
  ui_language?: string;
  /** Experimental AI ask-about-channel (single-turn RAG over the local
   * archive). The key is WRITE-ONLY — the API never returns it, only
   * ai_api_key_set (presence flag). */
  experimental_ai_enabled?: boolean;
  ai_api_key_set?: boolean;
  features?: Record<string, boolean> | null;
}

/** One row of GET /api/archive/jobs (rendered by NotificationsPanel).
 *  `title` is enriched by the backend router and may be '' when the video
 *  row is absent. Lives here, not in QueueTab: the job table is rendered by
 *  the notifications panel, and a job type exported from the queue tab
 *  read as if the queue tab owned the queue. */
export interface ArchiveJobRow {
  id: string;
  kind: 'ingest' | 'chat' | 'transcribe' | 'events' | string;
  platform: string;
  video_id: string;
  /** 'paused' is a user-held row: it is never claimed by the worker. */
  status: 'queued' | 'running' | 'paused' | 'done' | 'failed' | string;
  progress: number; // 0..1
  error: string | null;
  priority: number;
  created_at: string;
  updated_at: string;
  heartbeat: string | null;
  title?: string;
  /** TASK10 retry bookkeeping — absent on older backends; all optional. */
  attempts?: number;
  max_attempts?: number;
  next_retry_at?: string | null;
}

/** TASK10: a queued job with attempts > 0 was auto-requeued after a failure —
 *  an informational retry, NOT a final failure (only status 'failed' is final). */
export const isRetryJob = (j: Pick<ArchiveJobRow, 'status' | 'attempts'>): boolean =>
  j.status === 'queued' && (j.attempts ?? 0) > 0;

/** Priority tiers, mirroring services/queue_policy.py. Sent by NAME so the
 *  UI states intent instead of hardcoding a magic number. */
export type JobPriorityTier = 'background' | 'search' | 'preview' | 'focus';

/** A running job is never preempted (the executor is mid-decode), so the
 *  control surface only offers actions on queued/paused rows. */
export const canControlJob = (j: Pick<ArchiveJobRow, 'status'>): boolean =>
  j.status === 'queued' || j.status === 'paused';

export interface AiAskSource {
  video_title: string;
  created_at?: string | null;
  matched_text: string;
}

export interface AiAskResponse {
  answer: string;
  sources: AiAskSource[];
}

export interface DiskUsage {
  archive_vods: number;
  ai_models: number;
  db: number;
  logs: number;
  preview_cache: number;
  update_temps: number;
  total: number;
}

export interface DiskStatus {
  free_bytes: number;
  threshold_bytes: number;
  low: boolean;
  keep_count: number;
  /** Effective cache root ('' when none) + free space on its volume. */
  cache_dir?: string;
  cache_free_bytes?: number;
  /** Auto pick: drive with the most free space (informational). */
  biggest_drive?: string;
}

/** One drive letter from /api/disks (Settings > Storage pickers). */
export interface DiskInfo {
  drive: string;
  label?: string;
  total_bytes: number;
  free_bytes: number;
  media_type: 'NVMe' | 'SSD' | 'HDD' | 'Unknown';
  bus_type: string;
  /** Lower = faster: 1 NVMe, 2 SSD, 3 HDD, 4 Unknown (bus-classified). */
  speed_rank: number;
}

export interface DisksResponse {
  drives: DiskInfo[];
  /** Auto pick for transcripts/chat: fastest usable drive ('' when none). */
  fastest: string;
  /** Auto pick for heavy caches: drive with the most free space. */
  biggest?: string;
  /** Auto pick for the whisper model cache: best-ROI drive (free space AND
   * speed; '' when none). */
  model_cache?: string;
}

/** Token pool for one origin under a platform's ceiling (rate_budget). */
export interface RateBudgetPool {
  tokens: number;
  capacity: number;
  refill_rpm: number;
  exhausted?: boolean;
}

/**
 * What the governor has LEARNED so far. `seconds_since_event` is null when no
 * event was ever recorded — "not measured" must never render as 0, because a
 * fabricated zero reads as a clean window.
 */
export interface RateBudgetLearning {
  events: number;
  trip_rpm: number;
  min_trip_rpm: number;
  seconds_since_event: number | null;
  ramp_pending: boolean;
}

/** One platform row of GET /api/archive/rate-budget. */
export interface RateBudgetPlatform {
  platform: string;
  ceiling_rpm: number;
  default_ceiling_rpm: number;
  auto_share: number;
  auto: RateBudgetPool;
  user: RateBudgetPool;
  learning: RateBudgetLearning;
  hot?: { calls_last_min: number; limited_last_min: number };
}

export interface RateBudgetDecision {
  platform: string;
  source: string;
  allowed: boolean;
  wait_s: number;
  ceiling_rpm: number;
  tokens: number;
  reason: string;
}

/** Read-only view of the adaptive rate governor (Settings > Platform Requests). */
export interface RateBudgetStatus {
  auto_share: number;
  max_auto_wait_s: number;
  platforms: RateBudgetPlatform[];
  scheduler?: Record<string, { auto_exhausted: boolean; backoff_s: number }>;
  recent_decisions?: RateBudgetDecision[];
}

export interface UpdateInfo {
  version: string;
  release_notes?: string;
  release_url?: string;
  asset_name?: string;
}

export interface SavedChannel {
  id: string;
  displayName: string;
  kickSlug: string;
  twitchSlug: string;
  youtubeSlug: string;
  vodVideos: ChannelVideo[];
  clipVideos: ChannelVideo[];
  vodErrors?: Record<string, string>;
  clipErrors?: Record<string, string>;
  updatedAt: string;
  loading?: boolean;
  /** True after at least one clips fetch completed (success or failure). */
  clipsFetched?: boolean;
  /** True after at least one YouTube /streams fetch completed. */
  streamsFetched?: boolean;
  /** Per-platform VOD list fetch completed (empty list counts). */
  vodPlatformsFetched?: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>>;
  /** Per-platform clips/shorts fetch completed (empty list counts). */
  clipPlatformsFetched?: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>>;
  /** 1-based page cursor of the last full-size (CHANNEL_FETCH_LIMIT) VOD fetch.
   * Show-more fetches page+1 when the reveal pierces the cached rows. */
  vodPages?: number;
  /** Backend reported deeper VOD pages exist past the cached list. */
  vodHasMore?: boolean;
  /** 1-based page cursor of the last full-size clips/shorts fetch. */
  clipPage?: number;
  /** Backend reported deeper clips pages exist. */
  clipHasMore?: boolean;
  /** 1-based page cursor of the last full-size YouTube streams fetch. */
  streamPage?: number;
  /** Backend reported deeper streams pages exist. */
  streamHasMore?: boolean;
  /** Legacy — migrated to vodVideos / clipVideos on load */
  videos?: ChannelVideo[];
}

export interface PreviewSessionResponse {
  session_id: string;
  master_url: string;
  playback_url?: string;
  kind?: string;
  variant_heights?: number[];
  quality_labels?: string[];
  active_height?: number;
  extract_source?: string;
  /** False while async YouTube DASH mux is still running on the backend. */
  mux_ready?: boolean;
  /** True when master/media playlist exists — attach player without waiting for segment mux. */
  playlist_ready?: boolean;
  /** True when first segment(s) are cached on disk (warm path). */
  segment_buffer_ready?: boolean;
  /** HLS playlist is 0-based from window_hls_mux_start (YouTube window-HLS). */
  trim_timeline?: boolean;
  /** Real VOD length from backend extract (crop_end clamped to this). */
  duration_sec?: number;
  window_hls_mux_start?: number;
  window_hls_mux_end?: number;
  /** True when the backend is serving a local cached MP4 (instant byte-range seeks). */
  cached_progressive?: boolean;
  /** True for create_live_session sessions (live popup). */
  is_live?: boolean;
  /** VOD media playlist has no ENDLIST — in-progress broadcast (grows). */
  growing_vod?: boolean;
  /** Quality policy: YouTube session resolved without user auth — 360p only. */
  anonymous?: boolean;
  /** DVR archive media URL — REPLAY mode snapshots this (empty = no archive). */
  archive_url?: string;
  /** Archive duration at session creation (grows while the stream runs). */
  archive_duration?: number;
  /** WS-3: detected channel language of the previewed archived video ('' = unknown). */
  channel_language?: string;
  /** Gap 1: server-side create_session wall time (ms) — cold vs warm resolve cost. */
  resolve_ms?: number;
  /**
   * Instant create: the POST answered BEFORE the upstream resolve finished.
   * While true every other field here is a placeholder (no variants, no trim
   * window, duration 0). Poll /status until it flips false, then refetch
   * GET /api/preview/session/{id} and continue with THAT body.
   */
  resolving?: boolean;
  /** Terminal resolve failure (non-empty => stop polling, show retry UI). */
  resolve_error?: string;
}

export interface PreviewSessionStatusResponse {
  mux_ready: boolean;
  playlist_ready?: boolean;
  segment_buffer_ready?: boolean;
  mux_status?: string;
  mux_error?: string;
  window_hls_mux_start?: number;
  window_hls_mux_end?: number;
  /** Live sessions only: last background master/media prewarm failure
   *  ('' = healthy) — a dead usher/kick/googlevideo master surfaces here
   *  instead of leaving the player spinning on an all-green status. */
  live_upstream_error?: string;
  /** Instant create: upstream resolve still running (fields are placeholders). */
  resolving?: boolean;
  /** Terminal resolve failure — stop polling, surface the retry UI. */
  resolve_error?: string;
  /** The session's CURRENT playback kind ('hls' | 'progressive'). A YouTube
   *  session is registered as window-HLS before the extract lands and can flip
   *  to progressive afterwards; a player that binds to the create-time kind
   *  attaches hls.js to a window master that 409s forever. */
  kind?: string;
}

export type Tab = 'url' | 'channels' | 'queue' | 'settings';

export interface PersistedPanelLayout {
  previewPanelWidth: number;
  urlAside: { w: number; h: number };
  main: { w: number; h: number };
  /** Width of the live player panel (live replaces the preview slot while open). */
  livePanelWidth?: number;
  /**
   * User-owned widths — the widths each panel last had when the user dragged IT.
   * Sibling squeezes never write here, so a reverse drag restores the row to the
   * user's shapes instead of latching the squeezed (thin) widths forever.
   * Optional for back-compat with layouts persisted before this field existed.
   */
  owned?: { preview: number; urlAside: number; main: number };
}

export type PanelSize = { w: number; h: number };
export type PanelPos = { x: number; y: number };
export type LayoutPanelKey = 'preview' | 'urlAside' | 'main' | 'live';

export interface LayoutPanelBoundsInput {
  previewOpen: boolean;
  urlPanelAside: boolean;
  preview: PanelSize;
  urlAside: PanelSize;
  main: PanelSize;
  /** Live player panel; replaces the preview slot while open (never coexists with preview). */
  liveOpen?: boolean;
  live?: PanelSize;
}
