"""
Settings routes — GET/POST /api/settings, /api/pick-folder, /api/open-folder.
"""

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from models.schemas import AppSettings, OpenFolderRequest, SettingsUpdate

from deps import settings_mgr, download_mgr, OS_EXECUTOR
from utils import (
    open_folder_sync,
    pick_folder_sync,
    validate_open_folder_path,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["settings"])

# reject obviously dangerous system-critical paths as download folder.
_DANGEROUS_DOWNLOAD_FOLDERS: set[str] = {
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/lost+found",
    "/media", "/mnt", "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys",
    "/tmp", "/usr", "/var",
    "c:\\", "c:\\windows", "c:\\windows\\system32", "c:\\program files",
    "c:\\program files (x86)", "c:\\users", "c:\\programdata",
}


def _redact_secrets(settings: AppSettings) -> AppSettings:
    """Never serialize write-only secrets in settings responses.

    Three fields reach the server once and are never read back by the UI: the
    AI key, the cookie-bridge token, and the YouTube PO token. The broad
    settings payload used to echo the PO token in plaintext (report.md #30);
    it is a bearer credential for YouTube and the frontend never reads it
    (`src/types.ts` is the only mention in the tree). Both POST paths treat
    ``None`` as "leave unchanged", so a client that never sends the field
    cannot wipe it.
    """
    return settings.model_copy(update={
        "ai_api_key": "",
        "ai_api_key_set": bool(settings.ai_api_key),
        "cookie_bridge_token": "",
        "youtube_po_token": "",
    })


def _prioritize_new_channels(old: list, new: list) -> None:
    """Top-priority the archive scheduler for channels that were just added.

    The FE saves the whole saved_channels list on every change (debounced),
    so a fresh channel is one whose id was not in the previous list. Marking
    happens before the swap so its first ingest passes skip the older
    backlog; edit/removal of existing ids leaves their priority untouched.
    """
    old_ids = {str(c.get("id") or "") for c in (old or [])}
    fresh = [
        c for c in (new or [])
        if str(c.get("id") or "") and str(c.get("id")) not in old_ids
    ]
    if not fresh:
        return
    try:
        from services.archive_db import mark_channel_priority

        for ch in fresh:
            for platform, key in (
                ("twitch", ch.get("twitchSlug")),
                ("kick", ch.get("kickSlug")),
                ("youtube", ch.get("youtubeSlug")),
            ):
                if (key or "").strip():
                    mark_channel_priority(platform, key)
    except Exception:  # noqa: BLE001 — priority marking must never fail the save
        logger.debug("channel priority mark skipped", exc_info=True)


@router.get("/api/settings", response_model=AppSettings, response_model_exclude={"saved_channels"})
async def get_settings():
    # Boot read: everything except saved_channels. The channel list is a
    # separate, multi-megabyte resource (GET /api/settings/saved-channels),
    # fetched by the channel/video pickers instead of every app start.
    # Every blocking store touch (settings JSON read, the
    # channel-snapshots sqlite read, the reconcile write-back) runs on a
    # worker thread via asyncio.to_thread — NEVER on the event loop. sqlite's
    # busy_timeout (10s) is an in-process C-level spin: one WAL-busy write
    # frozen here stops ALL endpoints at once (the dev-backend wedge). The
    # default to_thread pool is deliberate — the named INFO_EXECUTOR can be
    # saturated by hung yt-dlp extracts and must not be able to starve
    # settings. The reconcile's live-detection kicks are thread-safe by
    # construction (lock + executor.submit + daemon thread; no loop affinity
    # in routers/live._submit_refresh).
    return _redact_secrets(await asyncio.to_thread(_load_settings_with_reconcile))


def _load_settings_with_reconcile() -> AppSettings:
    """Sync body of both settings reads — runs on a worker thread."""
    settings = settings_mgr.get()
    # Reconcile saved_channels with the browse index: every channel that ever
    # had a successful fetch lives in channel_snapshots, so a channel the user
    # browsed or downloaded (e.g. via the explore popup) surfaces in the
    # CANAIS list even when it was never explicitly added. The merge is
    # PERSISTED so live-status, the archive scheduler and the boot warm —
    # which all read settings_mgr, not this response — see the same list.
    # Entries already present (by id or by any platform slug) are never
    # touched, so user-pinned channels keep their cached rows and order.
    try:
        from services.archive_db import list_indexed_channels

        saved = settings.saved_channels or []
        known = {str(c.get("id") or "") for c in saved}
        # Slug-collision guard: an indexed identity that matches an existing
        # entry on any platform slug is already represented — skip it instead
        # of rendering a duplicate row for the same channel.
        known_slugs = {
            slug
            for c in saved
            for slug in (
                str(c.get("kickSlug") or "").strip().lower(),
                str(c.get("twitchSlug") or "").strip().lower(),
                str(c.get("youtubeSlug") or "").strip().lower(),
            )
            if slug
        }
        def _collides(ch: dict) -> bool:
            return any(
                str(ch.get(k) or "").strip().lower() in known_slugs
                for k in ("kickSlug", "twitchSlug", "youtubeSlug")
            )
        missing = [ch for ch in list_indexed_channels() if ch["id"] not in known and not _collides(ch)]
        if missing:
            settings = settings.model_copy(update={
                "saved_channels": saved + missing,
            })
            # save() is a CAS merge — return its result, not the local
            # pre-merge view, so GET answers with what actually stuck on disk.
            settings = settings_mgr.save(settings)
            # New channels: kick live detection so LIVE badges show within
            # seconds instead of waiting for the frontend poll cycle.
            try:
                from routers.live import trigger_live_detection

                for ch in missing:
                    trigger_live_detection(str(ch["id"]))
            except Exception:  # noqa: BLE001
                logger.debug("live detection trigger skipped", exc_info=True)
    except Exception:  # noqa: BLE001 — reconcile must never fail the read
        logger.debug("channel index reconcile skipped", exc_info=True)
    return settings


@router.get("/api/settings/saved-channels")
async def get_saved_channels():
    """The saved-channel list (identity + cached clip/VOD catalogs).

    Same reconciled store as the old settings payload had: indexed channels
    are merged and persisted before the list is returned, so a picker that
    opens before the first settings GET still sees the whole list.
    """
    return (await asyncio.to_thread(_load_settings_with_reconcile)).saved_channels or []


@router.post("/api/settings", response_model=AppSettings, response_model_exclude={"saved_channels"})
async def update_settings(update: SettingsUpdate):
    # Same rule as GET /api/settings: every blocking store touch of the save
    # (settings JSON read + atomic write, the mark_channel_priority /
    # forget_channel_snapshots sqlite writes, the autostart registry call)
    # runs on a worker thread — a WAL-busy sqlite write spins busy_timeout
    # in-process, and on the event loop that freezes every endpoint at once.
    # HTTPException raised by the body (the 400 guards) propagates through
    # the await unchanged, so error shapes stay identical.
    return _redact_secrets(await asyncio.to_thread(_apply_settings_update, update))


def _apply_settings_update(update: SettingsUpdate) -> AppSettings:
    """Sync body of POST /api/settings — runs on a worker thread (see caller)."""
    current = settings_mgr.get()
    if update.download_threads is not None:
        current.download_threads = max(1, min(16, update.download_threads))
    if update.max_cache_mb is not None:
        current.max_cache_mb = max(50, min(2000, update.max_cache_mb))
    if update.video_encoder is not None:
        from services.ytdlp_service import normalize_video_encoder_setting
        current.video_encoder = normalize_video_encoder_setting(update.video_encoder)
    if update.throttle_kib is not None:
        current.throttle_kib = update.throttle_kib
    if update.ffmpeg_path is not None:
        current.ffmpeg_path = update.ffmpeg_path
    if update.download_folder is not None:
        folder = update.download_folder.strip()
        # reject obviously dangerous system-critical paths.
        if folder and folder.lower() in _DANGEROUS_DOWNLOAD_FOLDERS:
            raise HTTPException(status_code=400, detail=f"Refusing to use system-critical path as download folder: {folder}")
        current.download_folder = folder
        if current.download_folder:
            current.download_folder_confirmed = True
    if update.download_folder_confirmed is not None:
        current.download_folder_confirmed = update.download_folder_confirmed
    if update.temp_folder is not None:
        current.temp_folder = update.temp_folder
    if update.cache_dir is not None:
        # '' = auto (biggest fixed drive); any explicit path wins.
        current.cache_dir = update.cache_dir.strip()
    if update.data_dir is not None:
        # '' = auto (fastest usable drive); any explicit path wins.
        current.data_dir = update.data_dir.strip()
    if update.youtube_cookies_file is not None:
        current.youtube_cookies_file = update.youtube_cookies_file.strip()
    if update.youtube_cookies_browser is not None:
        current.youtube_cookies_browser = update.youtube_cookies_browser.strip()
    if update.youtube_visitor_data is not None:
        current.youtube_visitor_data = update.youtube_visitor_data.strip()
    if update.youtube_po_token is not None:
        current.youtube_po_token = update.youtube_po_token.strip()
    if update.youtube_tokens_file is not None:
        current.youtube_tokens_file = update.youtube_tokens_file.strip()
    if update.youtube_auto_auth is not None:
        current.youtube_auto_auth = update.youtube_auto_auth
    if update.youtube_pot_headless is not None:
        current.youtube_pot_headless = update.youtube_pot_headless
    if update.youtube_wpc_pot is not None:
        if update.youtube_wpc_pot:
            raise HTTPException(
                status_code=400,
                detail="WPC PO tokens are disabled — they spawn headless Chrome",
            )
        current.youtube_wpc_pot = False
    if update.quality is not None:
        current.quality = update.quality
    if update.panel_layout is not None:
        current.panel_layout = update.panel_layout
    if update.window_geometry is not None:
        current.window_geometry = update.window_geometry
    if update.saved_channels is not None:
        _prioritize_new_channels(current.saved_channels, update.saved_channels)
        # Snapshot the PRE-EXISTING channel ids up front: every later
        # sub-block that wants "which channels are newly added" reads this
        # set (the various old_ids local re-assignments after the
        # `current.saved_channels = update.saved_channels` overwrite would
        # otherwise see the NEW list and never flag an addition).
        prior_cids = {str(c.get("id") or "") for c in (current.saved_channels or [])}
        # Instant previews are keyed by channel id. A removed channel keeps its
        # HEAVY cache for 48h (heavy_cache policy) instead of losing it on the
        # spot: removal is often a mistake, and re-downloading 5 MB to undo it
        # is exactly the wait this app exists to remove. Light cache is not
        # part of that policy and is never touched here.
        try:
            from services.heavy_cache import note_added, note_removed

            old_ids = {str(c.get("id") or "") for c in (current.saved_channels or [])}
            for ch in (update.saved_channels or []):
                old_ids.discard(str(ch.get("id") or ""))
            for cid in old_ids:
                note_removed(cid)
            for ch in (update.saved_channels or []):
                cid = str(ch.get("id") or "")
                if cid and cid not in prior_cids:
                    note_added(cid)  # re-add cancels a pending deletion
        except Exception:  # noqa: BLE001 - cleanup must never fail the save
            logger.debug("heavy cache bookkeeping skipped", exc_info=True)
        current.saved_channels = update.saved_channels
        # Forgetting an indexed channel: removing an idx_* entry from the
        # saved list must stick — delete its channel_snapshots rows so the
        # GET reconcile does not immediately re-add it. Re-browsing the
        # channel re-creates the snapshot (and thus the entry), which is the
        # intended lifecycle.
        try:
            from services.archive_db import forget_channel_snapshots

            new_ids = {str(c.get("id") or "") for c in (update.saved_channels or [])}
            dropped = [
                str(c.get("id") or "")
                for c in (current.saved_channels or [])
                if str(c.get("id") or "").startswith("idx_")
                and str(c.get("id") or "") not in new_ids
            ]
            for cid in dropped:
                forget_channel_snapshots(cid)
        except Exception:  # noqa: BLE001 — forget must never fail the save
            logger.debug("indexed channel forget skipped", exc_info=True)
        # A channel was added/edited/removed — wake the archive scheduler
        # so indexing for the new channel starts immediately instead of
        # waiting for the next periodic pass.
        try:
            from services.archive_scheduler import kick_scheduler_pass

            kick_scheduler_pass()
        except Exception:
            logger.debug("archive scheduler kick skipped", exc_info=True)
        # New channel: immediately kick a live-status refresh so the frontend
        # sees the LIVE badge within ~10s instead of waiting for the next
        # 60s poll cycle.
        try:
            from routers.live import trigger_live_detection

            for ch in (update.saved_channels or []):
                cid = str(ch.get("id") or "")
                # prior_cids (pre-overwrite) = channels that existed before
                # this save; only genuinely-new ids trigger a live refresh.
                if cid and cid not in prior_cids:
                    trigger_live_detection(cid)
        except Exception:
            logger.debug("live detection trigger skipped", exc_info=True)
        # New channel: warm its recent YouTube previews right away so the
        # first open is instant — the next periodic prewarm would take up to
        # 15 min to reach it. Selection is capped + dead-vid filtered inside;
        # submit is non-blocking (deduped on WARM_EXECUTOR).
        try:
            from services.preview.warm import warm_youtube_recent_channels

            warm_youtube_recent_channels(
                [c for c in (update.saved_channels or []) if str(c.get("id") or "") not in prior_cids],
                per_channel=5,
            )
        except Exception:
            logger.debug("channel-add preview warm skipped", exc_info=True)
        # New channel: fire a caption-ingest pump right away so its FULL
        # scope (uploads+shorts+streams, NOT just the vod/clip URL lists the
        # old path used) is captured without waiting for the next periodic
        # pass. Runs on its own daemon thread — the save (already off the
        # event loop via asyncio.to_thread) returns before the first fetch —
        # and the pump skips itself when the YouTube bot gate is frozen
        # (the scheduler reclaims the channel once it clears) or when the
        # cross-channel pump cap is already met (later scheduler passes drain
        # the backlog).
        try:
            from routers.archive import _start_caption_ingest_channel

            for ch in (update.saved_channels or []):
                cid = str(ch.get("id") or "")
                if cid and cid not in prior_cids:
                    slug = str(ch.get("youtubeSlug") or "").strip()
                    if slug:
                        _start_caption_ingest_channel(slug)
        except Exception:
            logger.debug("channel-add caption ingest kick skipped", exc_info=True)
    if update.channel_kick_enabled is not None:
        current.channel_kick_enabled = bool(update.channel_kick_enabled)
    if update.channel_twitch_enabled is not None:
        current.channel_twitch_enabled = bool(update.channel_twitch_enabled)
    if update.channel_youtube_enabled is not None:
        current.channel_youtube_enabled = bool(update.channel_youtube_enabled)
    if update.channel_content_filter is not None:
        filt = (update.channel_content_filter or "vods").strip().lower()
        current.channel_content_filter = filt if filt in ("clips", "vods", "streams") else "vods"
    if update.mp4_faststart is not None:
        current.mp4_faststart = bool(update.mp4_faststart)
    if update.skip_youtube_startup_warm is not None:
        current.skip_youtube_startup_warm = bool(update.skip_youtube_startup_warm)
    if update.start_with_windows is not None:
        current.start_with_windows = bool(update.start_with_windows)
        try:
            from services.autostart import set_windows_autostart

            ok = set_windows_autostart(current.start_with_windows)
            if not ok:
                logger.warning("autostart registry update failed — setting kept, launch stays manual")
        except Exception:
            logger.debug("autostart update skipped", exc_info=True)
    if update.cookie_bridge_enabled is not None:
        current.cookie_bridge_enabled = bool(update.cookie_bridge_enabled)
    if update.auto_install_extension is not None:
        current.auto_install_extension = bool(update.auto_install_extension)
    if update.entity_watch_enabled is not None:
        current.entity_watch_enabled = bool(update.entity_watch_enabled)
    if update.disk_warning_hidden is not None:
        current.disk_warning_hidden = bool(update.disk_warning_hidden)
    if update.a11y is not None:
        current.a11y = update.a11y
    if update.transcribe_paused is not None:
        current.transcribe_paused = bool(update.transcribe_paused)
        # Apply IMMEDIATELY, not at the next restart: the owner flipped a
        # switch to stop model-heavy transcription right now. Chat backfill
        # keeps running through the same save.
        try:
            from services import user_activity

            user_activity.set_transcribe_paused(current.transcribe_paused)
        except Exception:
            logger.debug("transcription pause apply skipped", exc_info=True)
    if update.archive_vod_keep_count is not None:
        current.archive_vod_keep_count = max(1, min(50, update.archive_vod_keep_count))
    if update.whisper_model_cache is not None:
        # Any non-empty path, or None to clear back to the default cache.
        val = update.whisper_model_cache.strip()
        current.whisper_model_cache = val or None
    if update.yt_subtitles_first is not None:
        current.yt_subtitles_first = bool(update.yt_subtitles_first)
    if update.archive_smart_enrich is not None:
        current.archive_smart_enrich = bool(update.archive_smart_enrich)
    if update.archive_auto_transcribe is not None:
        current.archive_auto_transcribe = bool(update.archive_auto_transcribe)
    if update.archive_transcribe_latest_per_channel is not None:
        # 0 = never auto-select candidates (explicit enqueue only). Negative
        # or absurd values clamp rather than 400 — this is a tuning knob, and
        # a clamped number is friendlier than a rejected save.
        current.archive_transcribe_latest_per_channel = max(
            0, min(200, int(update.archive_transcribe_latest_per_channel))
        )
    if update.archive_transcribe_concurrency is not None:
        # 0 = unlimited (legacy pool: one VOD per lane); 1 = one VOD at a
        # time with all lanes cooperating on it.
        current.archive_transcribe_concurrency = max(
            0, min(64, int(update.archive_transcribe_concurrency))
        )
    if update.archive_focus_pauses_queue is not None:
        current.archive_focus_pauses_queue = bool(update.archive_focus_pauses_queue)
    if update.archive_force_transcribe is not None:
        current.archive_force_transcribe = bool(update.archive_force_transcribe)
    if update.asr_language is not None:
        # 'auto' or a family code ('pt'/'en'/'es'); anything else is kept
        # verbatim (parakeet accepts raw codes) but never left blank.
        val = (update.asr_language or "").strip().lower()
        current.asr_language = val or "auto"
    if update.channel_asr_languages is not None:
        current.channel_asr_languages = {
            str(k).strip(): str(v).strip().lower()
            for k, v in (update.channel_asr_languages or {}).items()
            if str(k).strip()
        } or None
    if update.ui_language is not None:
        # 'en' | 'pt-BR' | 'es' — anything else is rejected ('' clears it
        # so the frontend re-seeds from the system language).
        val = (update.ui_language or "").strip()
        current.ui_language = val if val in ("en", "pt-BR", "es") else ""

    if update.download_layout is not None:
        layout = (update.download_layout or 'typed').strip().lower()
        current.download_layout = layout if layout in ('flat', 'typed') else 'typed'
    if update.download_transcript_sidecar is not None:
        current.download_transcript_sidecar = bool(update.download_transcript_sidecar)
    if update.download_transcript_sidecar_format is not None:
        # 'srt' (default) | 'srt+txt' | 'txt' — anything else falls back to
        # the editor-importable subtitle default rather than writing nothing.
        from services.download_sidecars import SIDECAR_FORMAT_CHOICES

        fmt = (update.download_transcript_sidecar_format or "srt").strip().lower()
        current.download_transcript_sidecar_format = (
            fmt if fmt in SIDECAR_FORMAT_CHOICES else "srt"
        )
    # Write-only AI key: handled BEFORE the toggle so a single save that sets
    # both key and toggle-on validates against the fresh key.
    if update.ai_api_key is not None:
        current.ai_api_key = (update.ai_api_key or "").strip()
        current.ai_api_key_set = bool(current.ai_api_key)
    if update.experimental_ai_enabled is not None:
        if update.experimental_ai_enabled and not current.ai_api_key:
            raise HTTPException(
                status_code=400,
                detail="Cannot enable experimental AI without an API key — add your OpenAI-compatible key first.",
            )
        current.experimental_ai_enabled = bool(update.experimental_ai_enabled)
    if update.window_policy is not None:
        valid_values = {"normal", "reduced", "off"}
        policy = update.window_policy
        merged = dict(current.window_policy)
        for key in ("when_minimized", "when_closed"):
            val = policy.get(key, merged.get(key, "normal"))
            merged[key] = val if val in valid_values else "normal"
        current.window_policy = merged
        # Sync module-level runtime policy so get_window_policy() picks up changes.
        try:
            from services.app_lifecycle import _WINDOW_POLICY
            _WINDOW_POLICY.update(merged)
        except (ImportError, AttributeError):
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)
    if update.caption_low_latency is not None:
        current.caption_low_latency = bool(update.caption_low_latency)
    # The features map is NOT writable here: PUT /api/settings/features is its
    # writer, and feature_registry._feature_keys() routes a plugin-owned id to
    # `plugins` so the two maps cannot disagree on disk. Accepting the map on
    # the whole-object save wrote the legacy key raw (measured 2026-11-10:
    # features["live-preview"] false while plugins["plugin_live_preview"] was
    # true). See SettingsUpdate — pydantic drops what a client still sends.
    # The plugin map is NOT writable here: POST /api/plugins is its only
    # writer (see SettingsUpdate — accepting it let a stale page revert a
    # toggle the owner had already made).
    # save() is a CAS merge: what landed on disk may carry a key a concurrent
    # writer committed (see services/settings.py). Return that, not the local
    # pre-merge view, so the AppSettings response reports what is actually
    # persisted — otherwise the client's next read disagrees with this reply.
    current = settings_mgr.save(current)
    download_mgr.apply_settings(settings_mgr)
    return current


@router.get("/api/settings/features")
async def get_features():
    from services.feature_registry import get_enabled_map, get_manifest
    # The map is derived from plugin_registry, which reads settings via
    # settings_mgr.get() (in-memory copy under the manager lock, which can
    # queue behind a concurrent save's disk write, and may probe ffmpeg) —
    # worker thread.
    return {"features": await asyncio.to_thread(get_enabled_map), "manifest": get_manifest()}


@router.put("/api/settings/features")
async def put_features(body: dict):
    from services.feature_registry import set_features_bulk, get_manifest, get_enabled_map
    feats = body.get("features") if isinstance(body, dict) else None
    if not isinstance(feats, dict):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="features dict required")
    # set_features_bulk() is settings_mgr.get() + save() — blocking IO.
    updated = await asyncio.to_thread(set_features_bulk, {k: bool(v) for k, v in feats.items()})
    # THE SETTING MUST TAKE EFFECT WITHOUT A RESTART. Measured 2026-11-15:
    # enabling `transcribe-vod` here flipped the flags and left 50 queued jobs
    # untouched (`running: 0`, no `worker_pid`) because app.py's boot gate is the
    # only starter and it runs once at startup. A restart re-reads 1.65 GB of
    # models, so the cheap answer is to start the consumer on the same request
    # that switched it on. Off is deliberately NOT handled: stopping a worker
    # mid-job would abandon a half-written transcript, and the loop already
    # exits on its own when the flag goes false at the next claim.
    if updated.get("transcribe-vod") or updated.get("chat-live"):
        try:
            from services.archive_transcribe import ensure_worker_running

            await asyncio.to_thread(ensure_worker_running)
        except Exception:  # noqa: BLE001 - the flag write already succeeded
            import logging

            logging.getLogger(__name__).debug(
                "worker hot-start after feature enable failed", exc_info=True
            )
    return {"features": updated, "manifest": get_manifest()}

def _plugins_payload() -> dict:
    """GET/POST /api/plugins response shape — the contract the UI codes against.

    Three lists, because the model changed on 2026-10-15:
      * ``plugins`` - the HEAVY, toggleable ones, ordered for display
        (enabled first, then recommended, then cheapest). Each carries its
        disk_mb / vram_mb / ram_mb so the UI never has to hardcode a cost.
      * ``alwaysOn`` - features that are not plugins because nothing about them
        is heavy. No toggle: there is nothing to switch off.
      * ``totals`` - what the CURRENT selection costs, honouring the model
        transcribe and live-subtitles share, so 397 MB is not counted twice.
    """
    from services.plugin_registry import (
        cost_bundle,
        enabled_map,
        get_always_on,
        get_manifest,
    )

    enabled = enabled_map()
    plugin_rows = get_manifest()
    on_ids = [d["id"] for d in plugin_rows if d.get("enabled")]
    return {
        "plugins": plugin_rows,
        "alwaysOn": get_always_on(),
        "totals": cost_bundle(on_ids),
        "enabled": [pid for pid, on in enabled.items() if on],
    }


@router.get("/api/plugins")
async def get_plugins():
    # enabled_map() reads settings_mgr.get() (in-memory copy under the manager
    # lock; the first call may probe ffmpeg) — worker thread.
    return await asyncio.to_thread(_plugins_payload)


@router.post("/api/plugins")
async def post_plugin(body: dict, request: Request):
    """{id, enabled} -> persist one toggle. Core plugins refuse to turn off
    (services.plugin_registry.set_plugin raises ValueError -> 400).

    Every write is LOGGED with the caller and the resulting value. Measured
    2026-11-10: `plugin_live_preview` was found `false` on disk twice with no
    user action anyone could name, and the ONLY evidence left was four POSTs in
    one second from two client ports — a write nobody could attribute to a tab,
    a wizard preset or a script. One line per write makes the next flip name its
    author instead of leaving the lane to guess between three candidates.
    """
    from services.plugin_registry import set_plugin

    pid = body.get("id") if isinstance(body, dict) else None
    enabled = body.get("enabled") if isinstance(body, dict) else None
    if not isinstance(pid, str) or not pid.strip():
        raise HTTPException(status_code=400, detail="id (plugin id string) required")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled (boolean) required")
    logger.info(
        "plugin write: id=%s enabled=%s from=%s ua=%s",
        pid.strip(),
        enabled,
        getattr(getattr(request, "client", None), "port", None),
        (request.headers.get("user-agent") or "")[:60],
    )
    # set_plugin() is settings_mgr.get() + save() — blocking IO.
    try:
        await asyncio.to_thread(set_plugin, pid.strip(), enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await asyncio.to_thread(_plugins_payload)


@router.get("/api/settings/recommended")
async def recommended_resources():
    """Resource defaults suggested for THIS machine: download threads + max
    cache MB, computed from CPU threads, RAM and the cache drive's free
    space (services.settings.recommended_resource_defaults). The Settings
    UI exposes this as a one-click "Recommended" fill next to the fields."""
    from services.settings import recommended_resource_defaults

    # Probes fixed drives (shutil.disk_usage / EnumDrives) — blocking FS IO.
    return await asyncio.to_thread(recommended_resource_defaults)


@router.post("/api/pick-folder")
async def pick_folder():
    path, err = await asyncio.get_running_loop().run_in_executor(
        OS_EXECUTOR, pick_folder_sync
    )
    if path:
        # Same sync save as POST /api/settings — off the loop.
        def _save_folder():
            current = settings_mgr.get()
            current.download_folder = path
            current.download_folder_confirmed = True
            settings_mgr.save(current)
        await asyncio.to_thread(_save_folder)
    return {"path": path, "error": err}


@router.post("/api/open-folder")
async def open_folder(req: OpenFolderRequest):
    from utils import allow_foreground

    allow_foreground()
    raw = (req.path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="path is required")
    # validate_open_folder_path reads settings + stats paths; open_folder_sync
    # shells out to Explorer. Both blocking — worker thread.
    def _reveal():
        validated = validate_open_folder_path(raw, settings_mgr)
        open_folder_sync(validated)
    try:
        await asyncio.to_thread(_reveal)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"ok": True}
