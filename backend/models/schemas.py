from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator
from typing import Any, Dict, List, Literal, Optional
from pathlib import Path

class VideoInfo(BaseModel):
    id: str
    title: Optional[str] = None
    duration: Optional[float] = None
    include_transcript: Optional[bool] = None
    duration_string: Optional[str] = None
    uploader: Optional[str] = None
    thumbnail: Optional[str] = None
    webpage_url: Optional[str] = None
    extractor: Optional[str] = None
    is_live: Optional[bool] = None
    qualities: List[str] = []
    platform: Optional[str] = None
    created_at: Optional[str] = None
    views: Optional[int] = None
    size_by_quality: Optional[Dict[str, int]] = None
    estimated_bytes: Optional[int] = None
    bitrate_kbps: Optional[float] = None


class DownloadRequest(BaseModel):
    url: str
    output_file: Optional[str] = None
    quality: Optional[str] = None
    crop_start: Optional[float] = None
    crop_end: Optional[float] = None
    audio_only: bool = False
    # Audio-only encoding, resolved by services.audio_format. Default is
    # `copy` — the platform's own AAC,
    # stream-copied into .m4a, ZERO generations; every other option is a
    # re-encode. Omitted means the default, and the download state echoes which
    # one it resolved to so a caller cannot silently receive a re-encode.
    audio_codec: Optional[str] = None
    # client already fetched info — skip slow re-extract before queue insert
    title: Optional[str] = None
    channel: Optional[str] = None
    thumbnail: Optional[str] = None
    duration: Optional[float] = None
    include_transcript: Optional[bool] = None
    # Chat .txt export: the user toggles "Download chat history (.txt)" on
    # the download confirm form; chat_start_sec/chat_end_sec carry the
    # START/END markers from the chat history when set, else null — the
    # sidecar writer then falls back to the download's trim window (whole
    # chat when there is no trim).
    include_chat: bool = False
    chat_start_sec: Optional[float] = None
    chat_end_sec: Optional[float] = None

    @field_validator("audio_codec")
    @classmethod
    def _known_audio_codec(cls, value: Optional[str]) -> Optional[str]:
        """Refuse an unknown codec instead of silently writing mp3.

        The alternative — a fallback — hands back a LOSSY file to a caller that
        asked for a lossless one, and the corpus cannot tell the two apart
        afterwards.
        """
        if value is None:
            return None
        codec = value.strip().lower()
        from services.audio_format import AUDIO_CODECS

        if codec not in AUDIO_CODECS:
            raise ValueError(f"audio_codec must be one of {', '.join(AUDIO_CODECS)}")
        return codec


class DownloadState(BaseModel):
    download_id: str
    url: str
    type: str = "video"
    platform: str = "Unknown"
    status: str = "Queued"
    progress: int = 0
    output_file: str = ""
    error: Optional[str] = None
    started_at: str = ""
    # Enriched metadata for the queue UI. Populated by the download manager
    # when the download is enqueued (or fetched lazily) so the queue tab
    # can show the title, thumbnail, channel, and chosen trim range without
    # a second round-trip.
    title: Optional[str] = None
    channel: Optional[str] = None
    thumbnail: Optional[str] = None
    duration: Optional[float] = None
    duration_string: Optional[str] = None
    quality: Optional[str] = None
    crop_start: Optional[float] = None
    crop_end: Optional[float] = None
    estimated_size: Optional[str] = None
    # Audio-only echo, filled from the FILE when it is probed (container, codec
    # and bitrate actually produced), else the resolved spec at submit time.
    audio_format: Optional[str] = None
    audio_container: Optional[str] = None
    audio_codec_name: Optional[str] = None
    audio_bitrate_kbps: Optional[int] = None
    extra: Optional[Dict[str, Any]] = None

def _default_download_folder() -> str:
    return str(Path.home() / "Downloads")


class A11yPrefs(BaseModel):
    """Legibility picker (Settings > Legibilidade, owner order 2026-11-23).

    Bounds are the same ones the frontend clamps to (`src/a11yPrefs.ts`), so a
    hand-edited settings file cannot render the UI at 7x. `contrast` is a named
    preset, not a free colour, because the presets are the app's own ramp.
    """

    text: float = Field(default=1.0, ge=0.85, le=1.6)
    chat: float = Field(default=1.0, ge=0.85, le=1.6)
    transcript: float = Field(default=1.0, ge=0.85, le=1.6)
    search: float = Field(default=1.0, ge=0.85, le=1.6)
    contrast: Literal["normal", "high", "max"] = "normal"


class AppSettings(BaseModel):
    download_folder: str = Field(default_factory=_default_download_folder)
    download_folder_confirmed: bool = False
    download_threads: int = 8
    max_cache_mb: int = 512
    video_encoder: str = "auto"
    throttle_kib: int = -1
    ffmpeg_path: str = ""
    temp_folder: str = ""
    # Cache root for large ephemeral on-disk caches (yt-dlp cache,
    # transcript-fix cache, temp files — no AI models). '' = auto -> the
    # fixed drive with the most free space; an explicit path wins.
    # VODRIP_CACHE_DIR env overrides both.
    cache_dir: str = ""
    # Data root for transcripts/chat (archive DB + WAL/SHM). '' = auto ->
    # the fastest usable drive (<fastest>\VOD.RIP-data); an explicit path
    # wins. VODRIP_DATA_DIR env overrides both. Takes effect on the next DB
    # touch after save (restart also picks it up); the DB itself is moved by
    # the relocation plumbing.
    data_dir: str = ""
    youtube_cookies_file: str = ""
    youtube_cookies_browser: str = ""
    youtube_visitor_data: str = ""
    youtube_po_token: str = ""
    youtube_tokens_file: str = ""
    youtube_auto_auth: bool = True
    youtube_pot_headless: bool = True
    youtube_wpc_pot: bool = False
    mp4_faststart: bool = False
    quality: str = "1080p"
    panel_layout: Optional[Dict[str, Any]] = None
    window_geometry: Optional[Dict[str, Any]] = None
    saved_channels: Optional[List[Dict[str, Any]]] = None
    channel_kick_enabled: bool = True
    channel_twitch_enabled: bool = True
    channel_youtube_enabled: bool = True
    channel_content_filter: str = "vods"
    skip_youtube_startup_warm: bool = False
    # Run the app at Windows boot (HKCU Run key -> VOD-RIP.exe --autostart).
    # Autostart launches hidden-to-tray with VODRIP_BACKGROUND=1 so the
    # background machinery (transcribe, index, chat capture) keeps working
    # at a quieter pace; the tray icon reopens the window.
    start_with_windows: bool = True
    cookie_bridge_token: str = ""
    cookie_bridge_enabled: bool = True
    # One-click cookie-extension install (Settings toggle): when ON, the
    # first-run offer auto-installs the unpacked extension via silent UIA
    # (cookie_extension_auto_install.ps1); OFF = manual drag-and-drop only. Absent on older backends -> ON (getattr).
    auto_install_extension: bool = True
    entity_watch_enabled: bool = True
    # Owner switch (Settings > Danger Zone, order 2026-11-24): when True the
    # app stops model-heavy transcription (ASR + ffmpeg media work). Chat
    # backfill is cheap network-only work and the UI's only heat source, so it
    # keeps running. Anything the owner clicks still runs. Persisted so a
    # restart does not silently resume the work he paused.
    transcribe_paused: bool = False
    # Settings > Legibilidade: text scale + contrast presets. Absent on older
    # backends -> defaults (all 1.0, normal contrast).
    a11y: A11yPrefs = Field(default_factory=A11yPrefs)
    # Slow-disk warning (services/disk_burden.py): once the owner ticks "don't
    # show again" this stays true; the Settings toggle is the way back.
    disk_warning_hidden: bool = False
    # Archived VOD retention: keep only the newest N video FILES per
    # (platform, channel); older files are deleted but DB rows/transcripts/chat
    # stay forever. A VOD mirrored on two platforms keeps one file only.
    archive_vod_keep_count: int = Field(default=8, ge=1, le=50)
    # AI-models folder: home of every model weight — sherpa-onnx parakeet,
    # ONNX embedders, PANNs + tokenizers, the SLID NLLB translator
    # (parakeet/embed/PANNs/translate resolve as siblings under it).
    # None/'' = auto -> best-value drive (free space AND speed, see
    # best_model_cache_drive); a custom path pointing at a shared HF hub dir
    # reuses existing weights. (Name is legacy: whisper_model_cache now IS
    # the AI-models root — the faster-whisper engine is gone.)
    whisper_model_cache: Optional[str] = None
    # Captions-first: when a YouTube video already has auto-caption rows at
    # ingest, ASR transcription skips it (default on; toggle in Disk UI).
    yt_subtitles_first: bool = True
    # Targeted search enrichment: lazily backfill chat / enqueue transcribe
    # jobs for videos matching the search scope (default on). Off disables
    # the whole enrichment pass — hits-only responses.
    archive_smart_enrich: bool = True
    # Queue management. Autonomous enqueue: when a channel is added, ingest
    # alone never produced transcribe work (the old BOOT-02 gate only topped
    # up a queue that already had work in it), so nothing was ever
    # transcribed until the user opened or searched something by hand. ON by
    # default — the per-pass budget and the one-VOD-at-a-time job cap bound
    # the work; turn it OFF for strictly opt-in transcription.
    archive_auto_transcribe: bool = True
    # "The latest N per channel" — how many of a channel's most recent
    # videos are transcription candidates (recency-ordered, per-channel
    # capped). Replaces a global 50-shortest window that starved every
    # recent VOD of a large channel.
    archive_transcribe_latest_per_channel: int = 5
    # How many VODs transcribe at once. 1 = one VOD at a time with every
    # lane (GPU + CPU) cooperating on that single VOD; 0 = unlimited, the
    # legacy pool where each lane claims its own VOD.
    archive_transcribe_concurrency: int = 1
    # While the user is interacting with an item, give it the transcribe
    # queue and hold the rest (chat/events keep draining). Focus expires on
    # its own, so it can never wedge the queue.
    archive_focus_pauses_queue: bool = True
    # Force ASR even while the caption question is open (captions never
    # arrived and the ingest leg never stamped a verdict). Ignores terminal
    # music/blocked verdicts, which are facts about the media.
    archive_force_transcribe: bool = False
    # Default ASR language for parakeet jobs: 'auto' (parakeet has no
    # detection — the job language stays None and the channel-language
    # aggregation stamps the family) or a family code ('pt', 'en', 'es').
    # Per-channel overrides win over this (channel_asr_languages: slug ->
    # code or 'auto'). A known language outside parakeet's 26 European
    # coverage fails the job cleanly — there is no whisper fallback.
    asr_language: str = "auto"
    channel_asr_languages: Optional[Dict[str, str]] = None
    # App UI language: 'en' | 'pt-BR' | 'es'. '' = not set yet — the
    # frontend seeds it from the system language on first run (the seed
    # also picks asr_language from the same family, once, never overriding
    # an explicit user choice).
    ui_language: str = ""
    # Download folder layout: 'flat' (everything in download_folder) or
    # 'typed' (VODs / Cuts / Clips / Twitch clips / Live / Audio / Chat).
    download_layout: str = "typed"
    # Write a subtitle sidecar next to finished downloads (on by default).
    # '.srt' is the default because it is the only form video editors accept
    # as a subtitle track; 'srt+txt' adds a plain-text copy, 'txt' is the
    # legacy text-only output. YouTube fetches its captions at completion
    # when the archive has no transcript yet; Twitch/Kick reuse the archived
    # (or the clip's source VOD) transcript.
    download_transcript_sidecar: bool = True
    download_transcript_sidecar_format: str = "srt"
    # Experimental AI ask-about-channel: single-turn RAG over the local
    # archive (chat + transcripts). The API key is WRITE-ONLY — GET never
    # returns it (ai_api_key_set reports presence instead); only the update
    # path accepts it (empty string clears).
    experimental_ai_enabled: bool = False
    ai_api_key: str = ""
    ai_api_key_set: bool = False
    # Live-caption low-latency mode: 1s windows instead of 2s, raising the
    # flush-fail tolerance to compensate for shorter/emptier frames. Drops
    # total caption lag from ~1-2s to ~0.5-1s behind the live edge.
    caption_low_latency: bool = True
    # Opt-in feature registry — persisted to settings.json (see services/feature_registry.py).
    # Keys are feature ids from FEATURE_MANIFEST; absent keys fall back to manifest defaults.
    features: Optional[Dict[str, bool]] = None
    # Opt-in plugin registry — persisted to settings.json (see services/plugin_registry.py).
    # Keys are the plugins' settingsKey ("plugin_<id>"); absent keys fall back
    # to the registry rule (core ON / light ON / heavy OFF, or the legacy
    # feature flag for the four aliased plugins). A real model FIELD, not a
    # loose top-level key: measured, a flat top-level key is dropped by this
    # strict model on the next save, so a plugin toggle stored that way would
    # silently revert itself.
    plugins: Optional[Dict[str, bool]] = None
    # Window-active runtime policy: controls behavior when window is
    # minimized or closed (hidden to tray). Keys: 'when_minimized',
    # 'when_closed'. Values: 'normal' (default), 'reduced', 'off'.
    window_policy: Dict[str, str] = Field(default_factory=lambda: {
        "when_minimized": "normal",
        "when_closed": "normal",
    })
    # Viral-moment detector tunables (services/moments.py). Raw map on purpose:
    # validation is per key in the detector so one bad value cannot make the
    # whole settings.json unreadable and reset every other setting.
    moments_tuning: Dict[str, Any] = Field(default_factory=dict)
    # Per-channel detector overrides, keyed by "platform:channel". Same raw
    # map discipline as moments_tuning: one bad value must not invalidate the
    # settings file; the detector validates one key at a time.
    moments_tuning_by_channel: Dict[str, Dict[str, Any]] = Field(default_factory=dict)

    # --- persistence provenance (not a setting; never serialized) ----------
    # SettingsManager.save() is a compare-and-swap merge (see
    # services/settings.py): to tell "another writer committed key K since I
    # read" apart from "the CALLER changed key K", a save needs the exact
    # state its payload was read from. That baseline rides on the object
    # itself, because the read and the write are separated by arbitrary work
    # (sqlite busy_timeout) and a manager-level "last known" cannot be
    # attributed to a writer. model_copy() carries private attrs forward, so
    # get() -> mutate -> save() preserves provenance with no signature change
    # at any of the 13 call sites.
    _vodrip_base: Any = PrivateAttr(default=None)

class SettingsUpdate(BaseModel):
    download_folder: Optional[str] = None
    download_folder_confirmed: Optional[bool] = None
    download_threads: Optional[int] = None
    max_cache_mb: Optional[int] = None
    video_encoder: Optional[str] = None
    throttle_kib: Optional[int] = None
    ffmpeg_path: Optional[str] = None
    temp_folder: Optional[str] = None
    cache_dir: Optional[str] = None
    data_dir: Optional[str] = None
    youtube_cookies_file: Optional[str] = None
    youtube_cookies_browser: Optional[str] = None
    youtube_visitor_data: Optional[str] = None
    youtube_po_token: Optional[str] = None
    youtube_tokens_file: Optional[str] = None
    youtube_auto_auth: Optional[bool] = None
    youtube_pot_headless: Optional[bool] = None
    youtube_wpc_pot: Optional[bool] = None
    quality: Optional[str] = None
    panel_layout: Optional[Dict[str, Any]] = None
    window_geometry: Optional[Dict[str, Any]] = None
    saved_channels: Optional[List[Dict[str, Any]]] = None
    channel_kick_enabled: Optional[bool] = None
    channel_twitch_enabled: Optional[bool] = None
    channel_youtube_enabled: Optional[bool] = None
    channel_content_filter: Optional[str] = None
    mp4_faststart: Optional[bool] = None
    skip_youtube_startup_warm: Optional[bool] = None
    start_with_windows: Optional[bool] = None
    cookie_bridge_token: Optional[str] = None
    cookie_bridge_enabled: Optional[bool] = None
    auto_install_extension: Optional[bool] = None
    entity_watch_enabled: Optional[bool] = None
    transcribe_paused: Optional[bool] = None
    a11y: Optional[A11yPrefs] = None
    disk_warning_hidden: Optional[bool] = None
    archive_vod_keep_count: Optional[int] = None
    whisper_model_cache: Optional[str] = None
    yt_subtitles_first: Optional[bool] = None
    archive_smart_enrich: Optional[bool] = None
    archive_auto_transcribe: Optional[bool] = None
    archive_transcribe_latest_per_channel: Optional[int] = None
    archive_transcribe_concurrency: Optional[int] = None
    archive_focus_pauses_queue: Optional[bool] = None
    archive_force_transcribe: Optional[bool] = None
    asr_language: Optional[str] = None
    channel_asr_languages: Optional[Dict[str, str]] = None
    ui_language: Optional[str] = None
    download_layout: Optional[str] = None
    download_transcript_sidecar: Optional[bool] = None
    download_transcript_sidecar_format: Optional[str] = None
    experimental_ai_enabled: Optional[bool] = None
    ai_api_key: Optional[str] = None
    caption_low_latency: Optional[bool] = None
    # NO `features` here, ever: the plugin map (`plugins`) is the only writer
    # of a toggle. Accepting the map on the whole-object save let it write the
    # legacy key directly
    # (measured 2026-11-10: features["live-preview"] false on disk while
    # plugins["plugin_live_preview"] was true — dead state that cost a
    # diagnosis because two maps disagreed).
    # NO `plugins` here, deliberately. A plugin flag has exactly ONE writer:
    # POST /api/plugins. GET /api/settings returns the map, so a page that
    # loads settings and later saves the whole object used to echo a STALE
    # plugin flag back and silently turn the plugin off (measured
    # 2026-11-10: plugin_live_preview reverted to false on disk mid-session
    # with no user action). Accepting the field at all is the defect, so the
    # field is gone and pydantic drops what a client still sends.
    window_policy: Optional[Dict[str, str]] = None
    moments_tuning: Optional[Dict[str, Any]] = None
    moments_tuning_by_channel: Optional[Dict[str, Dict[str, Any]]] = None


class CalibrateChannelRequest(BaseModel):
    """POST /api/moments/calibrate body."""

    platform: str
    channel: str


class OpenFolderRequest(BaseModel):
    path: str


class AiAskRequest(BaseModel):
    """POST /api/ai/ask body — single-turn RAG over one channel's archive."""
    channel: str
    platform: str
    question: str
    # 'chat' | 'transcript' | 'all' — which indexed content to search.
    scope: str = "all"
    # Optional window: only videos from the last N days (None = entire history).
    days: Optional[int] = None


class AiSource(BaseModel):
    video_title: str
    created_at: Optional[str] = None
    matched_text: str


class AiAskResponse(BaseModel):
    answer: str
    sources: List[AiSource] = []


class PreviewWarmRequest(BaseModel):
    url: str
    # hint that the user is likely to open preview soon (hover/pre-mux).
    # Triggers a background full-VOD mux so first open is instant from cache.
    full_mux: bool = False
    prefer_height: int = 720


class PreviewBatchWarmRequest(BaseModel):
    # A typo'd key used to be silently ignored: `{"wav": true}` left the
    # request at the background default and the person's channel queued behind
    # the sweep again, with tsc and the whole test suite still green. Refusing
    # the unknown key is what makes the mistake loud on the wire (422) instead
    # of a quiet loss of priority.
    model_config = ConfigDict(extra="forbid")

    # One request used to create one asyncio task per URL string: the route's
    # semaphore capped CONCURRENCY, not WIP, and any client could post 10 000
    # URLs. The route additionally slices to `_TWITCH_WARM_MAX_TASKS`; this
    # upper bound refuses an oversized body before it is parsed into tasks.
    urls: list[str] = Field(default_factory=list, max_length=64)
    prefer_height: int = 360
    # CHANNEL OPEN vs the background sweep. Both post the same URL shape; only
    # this flag says a person is looking at these rows, and Kick's lane prices
    # that difference (routers/preview.py `_kick_wave_admit`): a wave goes to
    # the front, the sweep's rows wait behind it. Default False = background.
    wave: bool = False


class PreviewBatchWarmStatusRequest(BaseModel):
    """Many rows, one `warm/status` answer each — the batched probe.

    Per-row polling is what put 2 628 GETs on the wire in 32 s on 2026-11-26
    (measured) and preceded a 160.9 s event-loop stall. `extra="forbid"` for the
    same reason as `PreviewBatchWarmRequest`: a typo must be a 422, not a silent
    empty batch that reads as "everything is cold".
    """

    model_config = ConfigDict(extra="forbid")

    urls: list[str]
    prefer_height: int = 0


class PreviewVodWarmRequest(BaseModel):
    """Hover warm for a non-YouTube VOD (Twitch/Kick).

    Warms the playback *resolve* and, once it lands, the head (first seconds)
    of the picked tier. Session creation and segment prefetch are deliberately
    not done here — those own the box the moment a preview opens.
    """

    url: str
    platform: str = ""
    # Guides the resolve/snapshot only. The cached head itself is warmed at the
    # rung the player OPENS (the lowest one, `session._prewarm_open_rung_url`),
    # not at this height — measured 2026-11-08: hls.js starts on the cheapest
    # level, so a 720p prefix answered nothing at click time.
    prefer_height: int = 720
    # HOVER vs WAVE. Both ask for the same head; they differ in what the person
    # did, and Kick is priced on that difference (routers/preview.py
    # `_kick_wave_warm`). A hover (`False`, the default) is a mouse crossing a
    # row: it must never spend a Kick capture. A wave (`True`) is a channel
    # opened — the person asked for this channel's last 8 rows on every
    # platform, so the capture is scheduled, one at a time.
    wave: bool = False

class PreviewMomentVerdictRequest(BaseModel):
    """One human verdict on a kept span; `unset` removes the stored row."""

    model_config = ConfigDict(extra="forbid")

    start_sec: float
    end_sec: float
    verdict: str
    note: Optional[str] = None


class PreviewSessionCreateRequest(BaseModel):
    url: str
    crop_start: float = 0.0
    crop_end: float = 0.0
    prefer_height: int = 720


class PreviewSessionResponse(BaseModel):
    session_id: str
    master_url: str
    playback_url: str  # alias for master_url (frontend compat)
    kind: str = "hls"  # "hls" (default) or "progressive" for direct MP4 sources
    variant_heights: List[int] = []
    quality_labels: List[str] = []
    active_height: int = 0
    extract_source: str = ""
    mux_ready: bool = True
    playlist_ready: bool = True  # full VOD playlist exists — player can attach immediately
    segment_buffer_ready: bool = True  # first segment(s) on disk (optional warm)
    trim_timeline: bool = False  # window-HLS: playlist is 0-based from window_hls_mux_start
    duration_sec: float = 0.0  # real VOD length from extract (crop_end clamped to this)
    window_hls_mux_start: float = 0.0
    window_hls_mux_end: float = 0.0
    # when the backend is serving a local cached MP4, the browser can
    # do native byte-range seeks without a refresh/mux round-trip.
    cached_progressive: bool = False
    # Live/DVR session fields: is_live marks a create_live_session session,
    # growing_vod means the VOD media playlist has no ENDLIST (in-progress
    # broadcast), archive_url/archive_duration expose the REPLAY snapshot.
    is_live: bool = False
    growing_vod: bool = False
    # Quality policy: True for YouTube sessions resolved without user auth —
    # the frontend must keep such previews at 360p (VOD and live alike).
    anonymous: bool = False
    archive_url: str = ""
    archive_duration: float = 0.0
    # WS-2 preview chat panel: true when the archived video for this session
    # has transcript / chat rows in the local archive DB (empty states).
    has_transcript: bool = False
    has_chat: bool = False
    # WS-3: detected channel language of the previewed archived video
    # ('' when the video is not archived / language unknown) — the preview
    # header badge renders this.
    channel_language: str = ""
    # Gap 1: server-side create_session wall time (ms) — surfaces cold vs warm
    # resolve cost to the client (console diagnostic; 0 for non-create paths).
    resolve_ms: float = 0.0
    # Instant create: the POST registers the session and returns BEFORE the
    # upstream resolve finishes. While `resolving` is true the fields above are
    # placeholders (no variants, no mux bounds, duration 0) — the client polls
    # GET /api/preview/session/{id} until it flips false, then uses THAT body.
    # `resolve_error` is the terminal failure (non-empty => stop polling, show
    # the retry UI); it is never a timeout, it is a real answer.
    resolving: bool = False
    resolve_error: str = ""
    # True only when this body was rebuilt from an already-warm disk
    # snapshot/head; instrumentation can distinguish a warm hit from a cold
    # resolve that happened after a warm-status probe.
    warm_session_used: bool = False


class PreviewSeekRequest(BaseModel):
    position_sec: float = 0.0


class PreviewTimingEvent(BaseModel):
    """One client milestone. Kept flat so the log lines stay greppable."""

    platform: str = ""
    surface: str = "main"
    event: str = ""
    session_id: str = ""
    open_ms: float = 0.0
    seek_ms: float = 0.0
    detail: str = ""


class PreviewTimingRequest(PreviewTimingEvent):
    # The client COALESCES its milestones into ONE post per flush instead of
    # spending the browser's ~6 per-origin connections on 4-6 posts per click
    # (measured 2026-10-15: 26 posts over 6 reps, 3.1-8.0s of duration, which
    # is what stalled the click they were reporting on). A single event keeps
    # its flat shape on the wire, so an old client still works unchanged.
    events: List[PreviewTimingEvent] = Field(default_factory=list)



class LivePreviewRequest(BaseModel):
    url: str
    platform: str
    headers: Dict[str, str] = Field(default_factory=dict)
    title: str = ""
    # Channel's current (in-progress) VOD URL — REPLAY/DVR archive source.
    vod_url: str = ""
    # Seek into the live DVR for a same-broadcast mirror (source VOD seconds
    # are shifted by the proven broadcast-start offset before reaching here).
    dvr_start_sec: float = 0.0
    # Small rendition the preview should open with, plus the audio stream that
    # goes beside it. YouTube live signs one m3u8 per quality; `url` is the
    # best (archive source) and these are the preview's ceiling. Both empty =
    # no separate rendition, play `url` as-is.
    preview_url: str = ""
    preview_height: int = 0
    audio_url: str = ""
    # Every rung the preview may climb to, OPENING RUNG FIRST. Empty = the
    # master lists `preview_url` alone (no ABR, no upgrade).
    preview_ladder: List[Dict[str, Any]] = Field(default_factory=list)


class LiveRotateRequest(BaseModel):
    # Optional explicit next player type (default: advance in vaft order
    # embed -> popout -> autoplay). Unknown values are rejected by the route.
    player_type: Optional[str] = None


class PreviewSessionStatusResponse(BaseModel):
    mux_ready: bool
    playlist_ready: bool = True
    segment_buffer_ready: bool = True
    mux_status: str = "unnecessary"
    mux_error: str = ""
    window_hls_mux_start: float = 0.0
    window_hls_mux_end: float = 0.0
    # Live sessions only: last background master/media prewarm failure
    # ('' = healthy). Lets the poller surface a dead upstream instead of
    # spinning forever on an all-green status.
    live_upstream_error: str = ""
    # Seconds until the session is wiped by the idle TTL (or LRU eviction).
    # Sessions die silently — the poll is the only lifecycle surface the
    # client has; expires_in lets it see the end coming. 0 = already
    # eligible for the next cleanup sweep.
    expires_in: int = 0
    # Instant create: the session is registered before the upstream resolve
    # finishes. `resolving` is the ONE signal the poller needs (empty variants
    # are normal while it is true); `resolve_error` is the terminal answer —
    # non-empty means "never going to be ready", so the client fails fast
    # instead of spending its poll budget.
    resolving: bool = False
    resolve_error: str = ""
    # The session's CURRENT playback kind. `kind` is not fixed at create time:
    # a YouTube session is registered as window-HLS before the extract lands and
    # `_apply_muxed_progressive_session` / `_refresh_youtube_preview_urls` can
    # turn it into progressive afterwards. Measured 2026-11-01: the create body
    # said `kind=hls`, the snapshot one second later said `kind=progressive`, and
    # the card attached hls.js to a window master that answered 409 for 22 s and
    # never played. The poll the client already makes carries the flip, so the
    # client never has to guess which loader the session ended up with.
    kind: str = ""


class PreviewQualityUpdateRequest(BaseModel):
    prefer_height: int = 720


class ChannelOutcomeReleaseRequest(BaseModel):
    """POST /api/channel/outcome-park/release body.

    `tab` is OPTIONAL and that optionality is the contract, not a convenience:
    the learned state is keyed per (platform, channel, tab), because "no
    /streams" says nothing about /videos (archive_db._CHANNEL_OUTCOME_DDL). So a
    caller may release one tab, or omit it to release every tab of the channel.
    Omitting it is therefore a real, wider action and must never be inferred
    from a blank string — an empty `tab` is normalised to None at the route so
    `{"tab": ""}` and an absent `tab` mean the same deliberate thing: all tabs.
    """

    channel: str
    tab: Optional[str] = None
    platform: str = "youtube"
