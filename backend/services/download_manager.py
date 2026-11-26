"""Download manager — manages download queue, progress, cancellation, and pause.

Persists finished downloads to ``history.json`` and resumable queue entries
to ``queue.json`` via the ``DownloadPersistence`` helper class.
"""

import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, TYPE_CHECKING

from models.schemas import DownloadState
from services import ytdlp_service
from services.download_cleanup import (
    delete_download_output,
    delete_partial_output,
    drop_kept_partials,
    keep_partial_output,
    remove_temp_dirs,
)
from services.download_persistence import DownloadPersistence
from services.url_validation import is_sensible_vod_url
from services.download_utils import (
    DOWNLOAD_PROGRESS_CAP,
    POSTPROCESS_PROGRESS_FLOOR,
    POSTPROCESS_PROGRESS_SPAN,
    _DONE_STATUSES,
    _UNFINISHED_STATUSES,
    _RESUMABLE_STATUSES,
    _QUEUE_PERSIST_INTERVAL,
    _TRANSCODE_TIMEOUT_SEC,
    _download_timeout_seconds,
    _hook_progress_percent,
)
from services.ytdlp_download import kill_pp_state_procs, sanitize_download_error
from services.ytdlp_ffmpeg import (
    download_ffmpeg_pid_count,
    kill_download_ffmpeg_pids,
    reset_download_context,
    set_download_context,
)

if TYPE_CHECKING:
    from services.settings import SettingsManager

logger = logging.getLogger(__name__)

# Stall watchdog — a download that emits no *byte* progress for this long is
# dead (0 B/s). A true stall emits no progress hooks, so the hook-driven
# deadline can never fire for it; without this watchdog the process-wide
# yt-dlp lock stays held forever, blocking every other guarded yt-dlp op
# (preview extracts, other downloads, enrich).
STALL_WATCHDOG_SEC = 90.0
STALL_CHECK_INTERVAL_SEC = 10.0
# How far the budget may stretch when several of OUR pulls share the pipe.
STALL_BUDGET_MAX_SEC = STALL_WATCHDOG_SEC * 4

# Fair share with the archive's backfill pulls (dm-938fd552aa4cc5b2bb93).
# The archive drain (`services/archive_transcribe.py`) runs up to `_PULL_LANES`
# concurrent pulls in ANOTHER process, so the only signal the two can share is
# a file: this manager publishes how many of the OWNER's downloads are live,
# and the drain holds one lane back while that number is non-zero (it never
# goes to zero — the queue keeps moving, per the owner's no-stop rule).
# Staleness is part of the contract: a manager that dies mid-download must not
# throttle the queue forever, so a snapshot older than
# USER_ACTIVITY_TTL_SEC reads as "no user download".
USER_ACTIVITY_FILENAME = "user-downloads-active.json"
USER_ACTIVITY_TTL_SEC = 120.0
_ACTIVITY_TICK_SEC = 15.0


def user_activity_path() -> Path:
    from services.settings import app_data_dir

    return app_data_dir() / USER_ACTIVITY_FILENAME


def note_user_activity(active: int) -> None:
    """Publish ``active`` live user downloads for the archive drain to see."""
    path = user_activity_path()
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({"active": int(active), "ts": time.time()}), encoding="utf-8"
        )
        os.replace(tmp, path)
    except Exception:
        logger.debug("download_manager: activity publish failed", exc_info=True)


def user_downloads_active(now: Optional[float] = None) -> int:
    """How many of the owner's downloads are live, from the published file.

    Read by the archive drain (a different process). Any doubt — missing file,
    unparsable body, stale timestamp — answers 0, i.e. the drain keeps its full
    declared width: the failure mode is "the queue runs as before", never "the
    queue is throttled by a ghost".
    """
    try:
        raw = user_activity_path().read_text(encoding="utf-8")
        snap = json.loads(raw)
        if (now if now is not None else time.time()) - float(snap.get("ts", 0)) > USER_ACTIVITY_TTL_SEC:
            return 0
        return max(0, int(snap.get("active", 0)))
    except Exception:
        return 0


def stall_budget_sec(active_pulls: int) -> float:
    """Stall budget for a download when `active_pulls` are running — including it.

    The watchdog's premise is "no bytes for 90 s means the source is dead". With
    several queue workers pulling through one egress that premise is FALSE: a
    dry spell is what a shared pipe looks like. Measured 2026-11-10 by lane
    w1A:p1 (dm-938fd552aa4cc5b2bb93): 30 audio-only pulls in six minutes gave 13
    completions and 14 failures, every failure
    `download stalled (0 B/s) - cancelling to free the yt-dlp lock`, at 33-74 %
    progress — while the SAME VODs completed when they won the race. Our own
    concurrency is the competing explanation for a slow window, so the budget
    grows with it, bounded by STALL_BUDGET_MAX_SEC so a genuine stall still frees
    the process-wide yt-dlp lock it exists to free.
    """
    return STALL_WATCHDOG_SEC * max(1, min(4, int(active_pulls or 1)))


def _stall_state(
    stall: dict, now: float, active: bool, stall_sec: float = STALL_WATCHDOG_SEC
) -> Optional[str]:
    """Return a stall error message when an *active* download has made no
    byte progress for >= ``stall_sec``, else None (latching the clock on the
    first armed check).

    Pure decision helper — unit tests drive it with a fake holder + fake
    clock, no network. ``stall`` mirrors the per-download holder written by
    the progress hook: ``armed`` (a hook has fired — startup extract does not
    count as stalled), ``last_bytes`` / ``last_move_wall`` (byte progress),
    ``error`` (latched once detected).
    """
    if not active or not stall.get("armed"):
        return None
    last = stall.get("last_move_wall")
    if last is None:
        stall["last_move_wall"] = now
        return None
    if (now - last) >= stall_sec:
        msg = stall.get("error") or "download stalled (0 B/s)"
        stall["error"] = msg
        return msg
    return None


def _stall_tick(
    stall: dict,
    now: float,
    active: bool,
    cancel_event: threading.Event,
    abort_fns: List[Callable[[], None]],
    stall_sec: float = STALL_WATCHDOG_SEC,
) -> bool:
    """One stall-watchdog interval action: returns True when a stall was
    detected and the download was cancelled (cancel event set + abort fns
    fired so ffmpeg children / the yt-dlp call unwind and the global yt-dlp
    lock frees). Mirrors the daemon loop's body so tests can drive the
    cancel wiring with a fake holder + fake events (no network)."""
    if not _stall_state(stall, now, active, stall_sec):
        return False
    cancel_event.set()
    for fn in abort_fns:
        try:
            fn()
        # survival guarantee for arbitrary abort callbacks
        except Exception:
            logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
    return True


class DownloadManager:
    def __init__(self, max_workers: int = 4):
        self._downloads: Dict[str, DownloadState] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._pause_events: Dict[str, threading.Event] = {}
        self._abort_fns: Dict[str, List[Callable[[], None]]] = {}
        self._cleanup_info: Dict[str, dict] = {}
        self._worker_params: Dict[str, dict] = {}
        self._sse_queues: Dict[str, list] = {}
        # Guards the executor OBJECT: read at every submit, replaced by
        # set_max_workers. Deliberately separate from `self._lock`, which
        # protects the download state maps and is held across sqlite calls —
        # merging the two would put those maps behind a pool shutdown, and any
        # lock held across a `busy_timeout` spin is the event-loop wedge this
        # repo just fixed (23c600f9). Only in-memory work happens under it
        # (queue put + thread spawn + flag set), so it never blocks meaningfully.
        self._executor_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._lock = threading.Lock()
        # Persistent history + queue — loaded on construction so the queue
        # tab is populated immediately on startup.
        self._db = DownloadPersistence()
        # Publish the live user-download count so the archive drain can leave a
        # lane for the owner's own downloads (see USER_ACTIVITY_FILENAME). One
        # daemon per manager, one file write per tick: the count is read off
        # the state map, so no per-download plumbing can drift out of sync.
        threading.Thread(
            target=self._activity_heartbeat, daemon=True, name="download-activity-heartbeat",
        ).start()

    def _active_count(self) -> int:
        with self._lock:
            return sum(
                1
                for row in self._downloads.values()
                if row.status not in _DONE_STATUSES and row.status != "Paused"
            )

    def _activity_heartbeat(self) -> None:
        last = -1
        while True:
            try:
                active = self._active_count()
                if active != last:
                    note_user_activity(active)
                    last = active
            except Exception:
                logger.debug("download_manager: activity heartbeat skipped a tick", exc_info=True)
            time.sleep(_ACTIVITY_TICK_SEC)

    def start_download(
        self,
        url: str,
        output_file: str,
        quality: Optional[str] = None,
        crop_start: Optional[float] = None,
        crop_end: Optional[float] = None,
        download_type: str = "video",
        audio_only: bool = False,
        audio_codec: Optional[str] = None,
        download_func: Optional[Callable[..., str]] = None,
        settings_mgr: Optional["SettingsManager"] = None,
        title: Optional[str] = None,
        channel: Optional[str] = None,
        thumbnail: Optional[str] = None,
        duration: Optional[float] = None,
        duration_string: Optional[str] = None,
        download_id: Optional[str] = None,
        estimated_bytes: Optional[int] = None,
        platform: Optional[str] = None,
        include_transcript: bool = False,
        include_chat: bool = False,
        chat_start_sec: Optional[float] = None,
        chat_end_sec: Optional[float] = None,
        transcript_formats: str = "srt",
    ) -> str:
        download_id = download_id or f"dl_{uuid.uuid4().hex[:12]}"
        resolved_platform = platform or ytdlp_service.detect_platform(url)
        state = DownloadState(
            download_id=download_id,
            url=url,
            type=download_type,
            platform=resolved_platform,
            status="Starting...",
            output_file=output_file,
            started_at=datetime.now(timezone.utc).isoformat(),
            quality=quality,
            crop_start=crop_start,
            crop_end=crop_end,
            title=title,
            channel=channel,
            thumbnail=thumbnail,
            duration=duration,
            duration_string=duration_string,
        )
        if audio_only:
            # The request is not the answer: an omitted codec means the DEFAULT
            # (`copy`, the platform's own AAC), and the state says so up front so
            # a caller cannot think it asked for nothing and got a re-encode.
            from services.audio_format import AUDIO_CODEC_EXT, resolve_audio_codec

            _audio = resolve_audio_codec(audio_codec)
            state.audio_format = _audio
            state.audio_container = AUDIO_CODEC_EXT[_audio]

        cancel_event = threading.Event()
        pause_event = threading.Event()
        output_existed = os.path.isfile(output_file)
        abort_fns: List[Callable[[], None]] = []

        worker_params = {
            "url": url,
            "output_file": output_file,
            "quality": quality,
            "crop_start": crop_start,
            "crop_end": crop_end,
            "download_type": download_type,
            "audio_only": audio_only,
            "audio_codec": audio_codec,
            "download_func": download_func,
            "settings_mgr": settings_mgr,
            "title": title,
            "channel": channel,
            "thumbnail": thumbnail,
            "duration": duration,
            "duration_string": duration_string,
            "estimated_bytes": estimated_bytes,
            "platform": resolved_platform,
            "include_transcript": include_transcript,
            "include_chat": include_chat,
            "chat_start_sec": chat_start_sec,
            "chat_end_sec": chat_end_sec,
            "transcript_formats": transcript_formats,
        }

        with self._lock:
            self._downloads[download_id] = state
            self._cancel_events[download_id] = cancel_event
            self._pause_events[download_id] = pause_event
            self._abort_fns[download_id] = abort_fns
            self._cleanup_info[download_id] = {
                "output_file": output_file,
                "output_existed": output_existed,
                "temp_dirs": [],
                "expected_duration": (
                    (crop_end - crop_start)
                    if (crop_start is not None and crop_end is not None
                        and crop_end > crop_start)
                    else None
                ),
            }
            self._worker_params[download_id] = worker_params

        self._db.upsert_queue_entry(state, worker_params)
        from services.youtube_diag import log_download
        trim = ""
        if crop_start is not None or crop_end is not None:
            trim = f"trim={crop_start}-{crop_end}"
        log_download(
            download_id,
            "queued",
            url=url,
            platform=platform,
            detail=f"type={download_type} quality={quality or 'default'} {trim}".strip(),
        )
        self._spawn_worker(download_id)
        # Publish NOW rather than at the next tick: the owner's click is the
        # moment the archive drain must make room.
        note_user_activity(self._active_count())
        return download_id

    def _spawn_worker(self, download_id: str) -> None:
        with self._lock:
            state = self._downloads.get(download_id)
            cancel_event = self._cancel_events.get(download_id)
            pause_event = self._pause_events.get(download_id)
            params = self._worker_params.get(download_id)
            if not state or not cancel_event or not pause_event or not params:
                return
            abort_fns: List[Callable[[], None]] = []
            self._abort_fns[download_id] = abort_fns
            output_file = params["output_file"]
            output_existed = self._cleanup_info[download_id]["output_existed"]

        def _register_abort(fn: Callable[[], None]) -> None:
            abort_fns.append(fn)

        timeout_sec = _download_timeout_seconds(params.get("estimated_bytes"))
        job_started = time.monotonic()
        deadline_holder: dict[str, Optional[float]] = {
            "deadline": (job_started + timeout_sec) if timeout_sec else None,
        }
        # Stall watchdog state — written by the progress hook, read by a
        # daemon thread. Armed on the first hook event so a slow startup
        # extract (20-120s, no bytes) is never mistaken for a stall.
        stall_holder: dict = {
            "armed": False,
            "last_bytes": 0.0,
            "last_move_wall": None,
            "error": None,
        }
        stall_stop = threading.Event()

        def _enforce_deadline() -> None:
            deadline = deadline_holder["deadline"]
            if deadline is None or time.monotonic() <= deadline:
                return
            cancel_event.set()
            for fn in list(abort_fns):
                try:
                    fn()
                # survival guarantee — deadline enforcement errors must not block cleanup
                except Exception:
                    logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
            elapsed_min = max(1, int((time.monotonic() - job_started) // 60))
            raise ytdlp_service.DownloadTimeoutError(
                f"Download timed out after {elapsed_min} minutes"
            )

        def _maybe_tighten_transcode_deadline(d: dict) -> None:
            enc = d.get("concat_encoder")
            if not enc or enc == "copy":
                return
            cap = time.monotonic() + _TRANSCODE_TIMEOUT_SEC
            cur = deadline_holder["deadline"]
            if cur is None or cap < cur:
                deadline_holder["deadline"] = cap
                logger.info(
                    "Download %s: transcode detected (%s) — %ds wall-clock cap",
                    download_id, enc, _TRANSCODE_TIMEOUT_SEC,
                )

        def _progress_hook(d):
            _maybe_tighten_transcode_deadline(d)
            _enforce_deadline()
            if cancel_event.is_set():
                raise ytdlp_service.CancelledError("Download cancelled by user")
            if pause_event.is_set():
                raise ytdlp_service.PausedError("Download paused by user")

            # Stall watchdog bookkeeping: any hook event arms the clock; only
            # *byte growth* (or a phase change) resets it — a retry loop that
            # keeps emitting 0-byte "downloading" events is still a stall.
            stall_holder["armed"] = True
            if d.get("status") == "downloading":
                db = d.get("downloaded_bytes")
                if (
                    isinstance(db, (int, float))
                    and db > 0
                    and float(db) != stall_holder.get("last_bytes")
                ):
                    stall_holder["last_bytes"] = float(db)
                    stall_holder["last_move_wall"] = time.monotonic()
            elif d.get("status") in ("finished", "postprocessing"):
                # Phase change / mux activity counts as progress; mux hangs
                # are bounded by the transcode deadline, not this watchdog.
                stall_holder["last_move_wall"] = time.monotonic()

            if d.get("status") in ("downloading", "postprocessing"):
                pct = _hook_progress_percent(d)
                if pct is not None:
                    if d.get("status") == "postprocessing":
                        label = str(d.get("phase") or "Encoding")
                    else:
                        label = "Downloading"
                    extras: list[str] = []
                    sp = d.get("speed")
                    if sp:
                        extras.append(str(sp))
                    eta = d.get("eta_seconds")
                    if isinstance(eta, (int, float)) and eta >= 0 and eta < 24 * 3600:
                        if eta >= 60:
                            mm, ss = divmod(int(eta), 60)
                            extras.append(f"ETA {mm}m{ss:02d}s")
                        else:
                            extras.append(f"ETA {int(eta)}s")
                    sep = " \u2022 "
                    suffix = f"{sep}{sep.join(extras)}" if extras else ""
                    with self._lock:
                        if pct < state.progress:
                            pct = state.progress
                        state.progress = pct
                        state.status = f"{label} {pct}%{suffix}"
                    self._notify_sse(download_id, "progress", pct)
                    self._notify_sse(download_id, "status", state.status)
                    self._db.maybe_persist_queue_progress(
                        download_id, state,
                        self._worker_params.get(download_id),
                    )
            elif d.get("status") == "finished":
                with self._lock:
                    state.status = "Finalising\u2026"
                    # Clip path emits finished after ffmpeg; jump to 100 if output exists.
                    out = params.get("output_file") or ""
                    if out and os.path.isfile(out) and os.path.getsize(out) >= 1024:
                        state.progress = 100
                    else:
                        state.progress = 99
                self._notify_sse(download_id, "progress", state.progress)
                self._notify_sse(download_id, "status", state.status)

        def _cleanup_output(keep_evidence: bool = False):
            expected_duration = None
            with self._lock:
                info = self._cleanup_info.get(download_id) or {}
                expected_duration = info.get("expected_duration")
            if keep_evidence and not output_existed:
                # A FAILURE keeps its partial as `<output>.partial` so the next
                # diagnosis has bytes to look at; cancel/timeout still delete
                # (a live resume must not inherit a truncated file).
                kept = keep_partial_output(output_file)
                if kept:
                    logger.warning(
                        "Download %s failed - partial kept at %s", download_id, kept
                    )
                    delete_partial_output(
                        output_file, output_existed,
                        expected_duration=expected_duration,
                    )
                    return
            delete_partial_output(
                output_file, output_existed, expected_duration=expected_duration,
            )

        def _register_temp_dir(path: str) -> None:
            with self._lock:
                info = self._cleanup_info.setdefault(
                    download_id,
                    {"output_file": output_file, "output_existed": output_existed,
                     "temp_dirs": [], "expected_duration": None},
                )
                info.setdefault("temp_dirs", []).append(path)

        # PP-state progress poller
        pp_holder: dict = {}
        pp_stop = threading.Event()
        last_emit_pct = -1.0
        last_emit_wall = time.monotonic()
        poller_thread: Optional[threading.Thread] = None

        def _pp_progress_poller():
            nonlocal last_emit_pct, last_emit_wall
            while not pp_stop.is_set():
                pp_state = pp_holder.get("state")
                if pp_state is None:
                    pp_stop.wait(0.25)
                    continue
                with pp_state["lock"]:
                    pct = pp_state.get("last_percent") or 0.0
                    speed = pp_state.get("last_speed") or ""
                    eta = pp_state.get("last_eta_seconds")
                if pct > 0.0:
                    ui_pct = POSTPROCESS_PROGRESS_FLOOR + min(
                        POSTPROCESS_PROGRESS_SPAN, pct * POSTPROCESS_PROGRESS_SPAN,
                    )
                    now = time.monotonic()
                    d = None
                    if (
                        int(ui_pct) != int(last_emit_pct)
                        or (now - last_emit_wall) > 0.5
                    ):
                        last_emit_pct = ui_pct
                        last_emit_wall = now
                        d = {
                            "status": "postprocessing",
                            "percent": ui_pct,
                            "phase": "Muxing",
                            "phase_id": "encoding",
                            "speed": speed or None,
                            "eta_seconds": eta,
                        }
                    if d is not None:
                        try:
                            _progress_hook(d)
                        # survival guarantee for PP poller
                        except Exception:
                            pp_stop.set()
                            return
                else:
                    now = time.monotonic()
                    if (now - last_emit_wall) > 3.0:
                        last_emit_wall = now
                        with self._lock:
                            hb_pct = max(1, state.progress)
                        d = {
                            "status": "postprocessing",
                            "percent": hb_pct,
                            "phase": "Muxing\u2026",
                            "phase_id": "encoding",
                            "heartbeat": True,
                        }
                        try:
                            _progress_hook(d)
                        # survival guarantee for PP poller
                        except Exception:
                            pp_stop.set()
                            return
                pp_stop.wait(0.25)

        def _start_poller() -> None:
            nonlocal poller_thread
            if poller_thread is not None and poller_thread.is_alive():
                return
            poller_thread = threading.Thread(
                target=_pp_progress_poller, daemon=True,
                name=f"pp-poller-{download_id[:8]}",
            )
            poller_thread.start()

        def _stop_poller() -> None:
            pp_stop.set()
            if poller_thread is not None:
                poller_thread.join(timeout=2)

        def _register_pp_state(state: dict) -> None:
            pp_holder["state"] = state
            with self._lock:
                info = self._cleanup_info.get(download_id)
                if info is not None:
                    info["pp_state"] = state
            if info is None:
                # Not cosmetic: the cleanup pass reads `pp_state` off this entry
                # to kill the postprocessor's children. With the entry gone, a
                # cancel leaves ffmpeg/yt-dlp PP processes running past the
                # download, holding the process-wide yt-dlp lock.
                logger.warning(
                    "download_manager: pp_state for %s not registered — its "
                    "postprocessor children will outlive the download and keep "
                    "the yt-dlp lock: cleanup entry missing",
                    download_id[:8],
                )
            _start_poller()

        def _stall_watchdog_loop() -> None:
            """Cancel a download whose bytes have not moved for
            STALL_WATCHDOG_SEC — a true stall emits no progress hooks, so
            neither the hook-driven deadline nor a user cancel can ever fire.
            Cancelling frees the process-wide yt-dlp lock (held for the whole
            download) for preview extracts / other downloads."""
            while not stall_stop.wait(STALL_CHECK_INTERVAL_SEC):
                with self._lock:
                    st = self._downloads.get(download_id)
                    # How many pulls of OURS are running: our own concurrency is
                    # the competing explanation for a 0 B/s window (see
                    # stall_budget_sec), so it sets the budget for this check.
                    active_pulls = sum(
                        1
                        for row in self._downloads.values()
                        if row.status not in _DONE_STATUSES and row.status != "Paused"
                    )
                active = (
                    st is not None
                    and st.status not in _DONE_STATUSES
                    and st.status != "Paused"
                )
                if not active:
                    continue
                if not _stall_tick(
                    stall_holder, time.monotonic(), True, cancel_event, abort_fns,
                    stall_budget_sec(active_pulls),
                ):
                    continue
                logger.warning(
                    "Download %s: %s — cancelling to free the yt-dlp lock",
                    download_id, stall_holder["error"],
                )

        def _start_stall_watchdog() -> None:
            threading.Thread(
                target=_stall_watchdog_loop, daemon=True,
                name=f"stall-watchdog-{download_id[:8]}",
            ).start()

        def _download_worker():
            ctx_token = set_download_context(download_id)
            try:
                _download_worker_body()
            finally:
                reset_download_context(ctx_token)
                cleanup_snapshot = None
                with self._lock:
                    cleanup_snapshot = dict(self._cleanup_info.get(download_id) or {})
                kill_pp_state_procs(cleanup_snapshot.get("pp_state"))
                kill_download_ffmpeg_pids(download_id)

        def _download_worker_body():
            try:
                _enforce_deadline()
                if cancel_event.is_set():
                    raise ytdlp_service.CancelledError("Download cancelled by user")
                if pause_event.is_set():
                    raise ytdlp_service.PausedError("Download paused by user")

                state.status = "Downloading..."
                self._notify_sse(download_id, "status", "Downloading...")

                download_func = params.get("download_func")
                if download_func is not None:
                    import inspect
                    sig = inspect.signature(download_func)
                    kwargs = {
                        "url": params["url"],
                        "output_path": output_file,
                        "quality": params.get("quality"),
                        "crop_start": params.get("crop_start"),
                        "crop_end": params.get("crop_end"),
                        "progress_hook": _progress_hook,
                        "cancel_event": cancel_event,
                        "pause_event": pause_event,
                        "register_abort": _register_abort,
                        "register_temp_dir": _register_temp_dir,
                        "settings_mgr": params.get("settings_mgr"),
                        "audio_only": params.get("audio_only"),
                    }
                    kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    output_file_result = download_func(**kwargs)
                else:
                    output_file_result = ytdlp_service.download_video_sync(
                        url=params["url"],
                        output_path=output_file,
                        quality=params.get("quality"),
                        crop_start=params.get("crop_start"),
                        crop_end=params.get("crop_end"),
                        progress_hook=_progress_hook,
                        settings_mgr=params.get("settings_mgr"),
                        cancel_event=cancel_event,
                        pause_event=pause_event,
                        register_abort=_register_abort,
                        register_temp_dir=_register_temp_dir,
                        register_pp_state=_register_pp_state,
                        audio_only=bool(params.get("audio_only")),
                        audio_codec=params.get("audio_codec"),
                    )

                if cancel_event.is_set():
                    raise ytdlp_service.CancelledError("Download cancelled by user")
                if pause_event.is_set():
                    raise ytdlp_service.PausedError("Download paused by user")

                if output_file_result and os.path.isfile(output_file_result):
                    size = os.path.getsize(output_file_result)
                    if size < ytdlp_service.MIN_VALID_OUTPUT_BYTES:
                        raise RuntimeError(
                            f"Output file too small ({size} bytes); download incomplete"
                        )
                    from services.youtube_diag import log_download
                    log_download(
                        download_id,
                        "completed",
                        url=params.get("url", ""),
                        platform=state.platform,
                        detail=f"bytes={size}",
                    )
                    try:
                        from services.download_sidecars import write_download_sidecars
                        sidecars = write_download_sidecars(
                            output_file_result,
                            params.get("url") or "",
                            include_transcript=bool(params.get("include_transcript")),
                            include_chat=bool(params.get("include_chat")),
                            crop_start=params.get("crop_start"),
                            crop_end=params.get("crop_end"),
                            chat_start_sec=params.get("chat_start_sec"),
                            chat_end_sec=params.get("chat_end_sec"),
                            platform=state.platform,
                            transcript_formats=params.get("transcript_formats"),
                        )
                        # A sidecar that could not be written is a WARNING,
                        # not a debug line: the setting is on by default, so
                        # silence here is what made "the transcript came with
                        # the download" a lie. The queue item carries the
                        # reason so the user can see it happened.
                        if params.get("include_transcript"):
                            _t_status = sidecars.get("transcript_status")
                            if _t_status and _t_status != "written":
                                _t_note = sidecars.get("transcript_detail") or _t_status
                                logger.warning(
                                    "download %s: transcript sidecar %s — %s",
                                    download_id, _t_status, _t_note,
                                )
                                with self._lock:
                                    state.extra = {
                                        **(state.extra or {}),
                                        "transcript_note": _t_note,
                                    }
                    except Exception:
                        logger.warning("download sidecars failed", exc_info=True)
                    try:
                        # TASK1: persist a local thumbnail next to the file —
                        # yt-dlp's writethumbnail sidecar when present, else a
                        # download of the remote thumb URL (<stem>.thumb.jpg).
                        from services.download_sidecars import (
                            resolve_remote_thumbnail,
                            write_thumbnail_sidecar,
                        )
                        thumb_url = state.thumbnail
                        if not thumb_url:
                            thumb_url = resolve_remote_thumbnail(
                                params.get("url") or "", state.platform
                            )
                        local_thumb = write_thumbnail_sidecar(thumb_url, output_file_result)
                        if local_thumb:
                            with self._lock:
                                state.thumbnail = local_thumb
                    except Exception:
                        logger.debug("thumbnail sidecar skipped", exc_info=True)
                    if state.audio_format:
                        # Replace the declared spec with what the FILE holds: a
                        # `copy` of a non-AAC source is transcoded by yt-dlp and
                        # a source below the target bitrate comes out smaller.
                        from services.audio_format import probe_audio

                        measured = probe_audio(output_file_result)
                        if measured:
                            with self._lock:
                                state.audio_container = measured.get("container") or state.audio_container
                                state.audio_codec_name = measured.get("codec")
                                if measured.get("bitrate_kbps"):
                                    state.audio_bitrate_kbps = int(measured["bitrate_kbps"])
                    with self._lock:
                        state.status = "Completed"
                        state.progress = 100
                    # A previous attempt's kept evidence must not sit beside the
                    # finished file; the success is the only proof it is stale.
                    drop_kept_partials(output_file)
                    self._notify_sse(download_id, "complete", 100)
                else:
                    raise RuntimeError("Download finished but output file is missing")
            except ytdlp_service.DownloadTimeoutError as e:
                from services.youtube_diag import log_download
                log_download(download_id, "timeout", url=params.get("url", ""), platform=state.platform, detail=str(e))
                with self._lock:
                    state.status = "Failed"
                    state.error = str(e)
                self._notify_sse(download_id, "error", str(e))
                _cleanup_output()
            except ytdlp_service.PausedError:
                notify = False
                with self._lock:
                    # Notify only on a real transition. pause() already wrote
                    # "Paused" and emitted it, so re-emitting here would give
                    # the UI a second Paused event for one user action.
                    if state.status != "Paused":
                        state.status = "Paused"
                        notify = True
                    # No queue write here: the finally block below is the single
                    # Paused persistence point, and it takes the ownership check
                    # and the write inside one lock hold. Persisting from here
                    # too was both redundant and a TOCTOU — a discard landing
                    # between the check and the write resurrected the row.
                if notify:
                    self._notify_sse(download_id, "status", "Paused")
            except ytdlp_service.CancelledError:
                stall_msg = stall_holder.get("error")
                if stall_msg:
                    with self._lock:
                        state.status = "Failed"
                        state.error = stall_msg
                    self._notify_sse(download_id, "error", stall_msg)
                    _cleanup_output()
                else:
                    # Notify only on a real transition, and OUTSIDE the lock:
                    # _notify_sse takes _lock itself, so calling it while the
                    # worker holds it self-deadlocks (same class as the pause
                    # unwind fixed below). Only cancel() publishes the terminal
                    # status itself; discard_from_queue/remove_history leave it
                    # to this handler, which is why the transition cannot be
                    # skipped here.
                    notify = False
                    with self._lock:
                        if state.status != "Cancelled":
                            state.status = "Cancelled"
                            notify = True
                    if notify:
                        self._notify_sse(download_id, "status", "Cancelled")
                    _cleanup_output()
            # survival guarantee for download worker
            except Exception as e:
                stall_msg = stall_holder.get("error")
                if stall_msg and not pause_event.is_set():
                    # The stall watchdog cancelled this download — surface its
                    # message, not the (usually cryptic) abort-time exception.
                    logger.warning(
                        "Download %s failed by stall watchdog: %s", download_id, stall_msg,
                    )
                    with self._lock:
                        state.status = "Failed"
                        state.error = stall_msg
                    self._notify_sse(download_id, "error", stall_msg)
                    _cleanup_output()
                    return
                if pause_event.is_set() and not cancel_event.is_set():
                    notify = False
                    with self._lock:
                        if state.status != "Paused":
                            state.status = "Paused"
                            notify = True
                        # Same shape as the PausedError handler: the gated
                        # persist happens once in the finally block, under the
                        # same lock hold as the ownership check.
                    if notify:
                        self._notify_sse(download_id, "status", "Paused")
                    return
                logger.exception(
                    "Download worker failure for %s", download_id, exc_info=e
                )
                from services.youtube_diag import log_download
                log_download(
                    download_id,
                    "failed",
                    url=params.get("url", ""),
                    platform=state.platform,
                    detail=sanitize_download_error(e),
                )
                with self._lock:
                    state.status = "Failed"
                    state.error = sanitize_download_error(e)
                self._notify_sse(download_id, "error", state.error)
                _cleanup_output(keep_evidence=True)
            finally:
                stall_stop.set()
                with self._lock:
                    # Zombie-row guard: a worker that exits WITHOUT a terminal
                    # status (BaseException escape like SystemExit/KeyboardInterrupt,
                    # or thread death) would leave the persisted queue entry at
                    # "Finalising… 99/100%" forever — the in-memory row is popped
                    # below but the queue entry survives and get_active_and_history
                    # revives it as non-terminal (no worker, no SSE, no cancel
                    # event). Mark it Failed so the _DONE_STATUSES branch below
                    # persists it to history and removes the queue entry.
                    if state.status not in _DONE_STATUSES and state.status != "Paused":
                        state.status = "Failed"
                        state.error = "Download worker exited unexpectedly"
                        state.progress = min(state.progress, 99)
                    final_state = (
                        self._downloads.get(download_id)
                        or DownloadState(
                            download_id=download_id,
                            url=params.get("url", ""),
                            type=params.get("download_type", "video"),
                            platform="Unknown",
                            status=state.status,
                            output_file=params.get("output_file", ""),
                            started_at=state.started_at,
                        )
                    )
                    cleanup = self._cleanup_info.get(download_id) or {}
                    temp_dirs: List[str] = list(cleanup.get("temp_dirs") or [])
                    # Ownership gate. `_worker_params[download_id]` IS the
                    # ownership token: this worker registered it. start_download
                    # writes a FRESH dict into the slot (restart-resume = a new
                    # generation, identity fails); a live resume -> _spawn_worker
                    # reuses the SAME dict on purpose (the paused runtime was
                    # kept for it). _purge_download_runtime pops the slot. Only
                    # identity — not membership — distinguishes "my runtime" from
                    # "replaced or claimed"; tearing down on a shared token would
                    # destroy the resumed generation's state.
                    if state.status == "Paused":
                        # Check + write under this single lock hold, so a claim
                        # landing here cannot interleave: _purge_download_runtime
                        # needs _lock to revoke the token. This is the one and
                        # only Paused persistence point (the except handlers
                        # above deliberately leave the write to here — the crash
                        # window they'd otherwise own is a worker that dies
                        # between setting "Paused" and reaching finally, which
                        # loses the queue row either way).
                        if self._worker_params.get(download_id) is params:
                            self._abort_fns[download_id] = []
                            params_snapshot = dict(params)
                            self._db.upsert_queue_entry(
                                final_state, params_snapshot or None
                            )
                        else:
                            self._abort_fns.pop(download_id, None)
                        return
                    self._sse_queues.pop(download_id, None)
                    self._cancel_events.pop(download_id, None)
                    self._pause_events.pop(download_id, None)
                    self._abort_fns.pop(download_id, None)
                    self._cleanup_info.pop(download_id, None)
                    # `_worker_params` is NOT popped here. It is released with
                    # the terminal write below, which is what keeps that write
                    # claimable: a discard/remove_history/cancel that purges the
                    # runtime in the meantime both revokes the token and thereby
                    # suppresses the history row it would otherwise resurrect.
                    if state.status not in _DONE_STATUSES:
                        self._downloads.pop(download_id, None)
                try:
                    if final_state.status != "Completed" and temp_dirs:
                        remove_temp_dirs(temp_dirs)
                # cleanup survival — remove_temp_dirs can raise OSError
                except OSError:
                    logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
                # Stops the postprocess poller BEFORE the terminal write: a live
                # poller can upsert the queue row from a progress tick and would
                # re-add what remove_queue_entry just deleted.
                _stop_poller()
                with self._lock:
                    if self._worker_params.get(download_id) is params:
                        self._worker_params.pop(download_id, None)
                        if final_state.status in _DONE_STATUSES:
                            self._db.remove_queue_entry(download_id)
                            self._db.record_history(final_state)

        _start_stall_watchdog()
        self._submit(_download_worker)

    def _submit(self, fn: Callable[[], None]) -> None:
        """Schedule `fn` on whichever pool is current.

        `set_max_workers` replaces the pool (changing download_threads in
        Settings does exactly that, from a worker thread —
        `routers/settings.py::update_settings`) while download/resume/remove
         submit from others. Reading `self._executor` and submitting are two
        steps, so an unsynchronised submit can grab the pool a nanosecond
        after it was shut down and raise
        `RuntimeError: cannot schedule new futures after shutdown` — which for
        `_spawn_worker` means a queued download that never starts (and a 500).
        Holding `_executor_lock` across the read+submit closes that window;
        the swap path takes the same lock, and both bodies are pure in-memory
        work (`submit` only queues + maybe spawns a thread; `shutdown
        (wait=False)` does not join), so neither can block on sqlite or a
        download.
        """
        with self._executor_lock:
            self._executor.submit(fn)

    def pause(self, download_id: str) -> bool:
        abort_fns: List[Callable[[], None]] = []
        with self._lock:
            pause_event = self._pause_events.get(download_id)
            state = self._downloads.get(download_id)
            if not pause_event or not state:
                return False
            if state.status in _DONE_STATUSES or state.status == "Paused":
                return False
            pause_event.set()
            state.status = "Paused"
            abort_fns = list(self._abort_fns.get(download_id, []))
            params_snapshot = dict(self._worker_params.get(download_id) or {})

        for fn in abort_fns:
            try:
                fn()
            # survival guarantee for arbitrary abort callbacks
            except Exception:
                logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
        with self._lock:
            state = self._downloads.get(download_id)
            if state:
                self._db.upsert_queue_entry(state, params_snapshot or None)
        self._notify_sse(download_id, "status", "Paused")
        return True

    def resume(
        self,
        download_id: str,
        download_func: Optional[Callable[..., str]] = None,
        settings_mgr: Optional["SettingsManager"] = None,
    ) -> Optional[str]:
        live_resume = False
        with self._lock:
            pause_event = self._pause_events.get(download_id)
            state = self._downloads.get(download_id)
            if pause_event and state and state.status == "Paused":
                pause_event.clear()
                state.status = "Starting..."
                state.error = None
                params_snapshot = dict(self._worker_params.get(download_id) or {})
                live_resume = True
        if live_resume:
            self._db.upsert_queue_entry(state, params_snapshot or None)
            self._notify_sse(download_id, "status", "Starting...")
            self._spawn_worker(download_id)
            return download_id
        return self._restart_resumable(
            download_id,
            download_func=download_func,
            settings_mgr=settings_mgr,
        )

    def _restart_resumable(
        self,
        download_id: str,
        download_func: Optional[Callable[..., str]] = None,
        settings_mgr: Optional["SettingsManager"] = None,
    ) -> Optional[str]:
        entry = self.get_resumable_entry(download_id)
        if not entry:
            return None
        params = entry.get("_params") or entry
        self._db.remove_queue_entry(download_id)
        self.remove_history(download_id)
        return self.start_download(
            download_id=download_id,
            url=params["url"],
            output_file=params["output_file"],
            quality=params.get("quality"),
            crop_start=params.get("crop_start"),
            crop_end=params.get("crop_end"),
            download_type=params.get("download_type", params.get("type", "video")),
            download_func=download_func,
            settings_mgr=settings_mgr,
            title=params.get("title"),
            channel=params.get("channel"),
            thumbnail=params.get("thumbnail"),
            duration=params.get("duration"),
            duration_string=params.get("duration_string"),
            estimated_bytes=params.get("estimated_bytes"),
        )

    def cancel_all(self) -> int:
        with self._lock:
            active_ids = [
                download_id
                for download_id, state in self._downloads.items()
                if state.status not in _DONE_STATUSES
            ]
        cancelled = 0
        for download_id in active_ids:
            if self.cancel(download_id):
                cancelled += 1
        return cancelled

    def interrupt_all(self) -> int:
        """SHUTDOWN path: mark in-flight jobs Interrupted and KEEP their bytes.

        Distinct from `cancel_all()` on purpose, and the distinction is a
        measured incident rather than a preference: the dev API reloads on a
        backend save, every reload called `cancel_all()`, and a lane pulling 4 h
        of Twitch audio watched `dl_aced0dc1aef2` go 3% -> terminal "Cancelled"
        with no cancel request from it (DM dm-f0946df38bc56d2e511f, 2026-11-09).
        `cancel()` deletes the partial output and the temp dirs and removes the
        queue row, so the work was gone, not resumable.

        A shutdown is NOT the owner's intent to throw work away: the process is
        ending, the worker threads die with it, and `_reconcile_queue_on_startup`
        already turns a non-terminal row into "Interrupted". This keeps the row,
        the partial file and the temp dirs so the UI's resume is real."""
        with self._lock:
            active = [
                download_id
                for download_id, state in self._downloads.items()
                if state.status not in _DONE_STATUSES
            ]
        interrupted = 0
        for download_id in active:
            with self._lock:
                state = self._downloads.get(download_id)
                if not state or state.status in _DONE_STATUSES:
                    continue
                state.status = "Interrupted"
                snapshot = state.model_copy(deep=True)
                params = self._worker_params.get(download_id) or {}
            cleanup = self._force_stop_download(download_id)
            if cleanup:
                # The ffmpeg children are stopped, the OUTPUT IS NOT DELETED:
                # `delete_partial_output`/`remove_temp_dirs` are what makes a
                # cancel unrecoverable and they are deliberately absent here.
                pass
            self._notify_sse(download_id, "status", "Interrupted")
            self._db.upsert_queue_entry(snapshot, params)
            interrupted += 1
        return interrupted

    def cancel(self, download_id: str) -> bool:
        snapshot: Optional[DownloadState] = None
        with self._lock:
            state = self._downloads.get(download_id)
            if not state or state.status in _DONE_STATUSES:
                return False
            state.status = "Cancelled"
            state.progress = 0
            snapshot = state.model_copy(deep=True)
        cleanup = self._force_stop_download(download_id)
        if cleanup:
            expected_duration = cleanup.get("expected_duration")
            temp_dirs = list(cleanup.get("temp_dirs") or [])
            delete_partial_output(
                cleanup["output_file"], cleanup["output_existed"],
                expected_duration=expected_duration,
            )
            if temp_dirs:
                remove_temp_dirs(temp_dirs)
        self._notify_sse(download_id, "status", "Cancelled")
        self._purge_download_runtime(download_id)
        if snapshot is not None:
            self._db.remove_queue_entry(download_id)
            self._db.record_history(snapshot)
        return True

    def get(self, download_id: str) -> Optional[DownloadState]:
        with self._lock:
            return self._downloads.get(download_id)

    def get_all(self) -> list:
        with self._lock:
            return sorted(
                self._downloads.values(),
                key=lambda d: d.started_at,
                reverse=True,
            )[:50]

    def get_active_and_history(self) -> dict:
        """Return unified queue + completed history lists.

        Active queue: in-memory + persisted queue entries that are still
        running / paused / not yet terminal. Failed / Cancelled / Interrupted
        belong in the *recent* section of history (with a Resume button)
        — promoting them back into the queue created runaway duplicate rows
        after a handful of retries, so keep them in history only.
        """
        with self._lock:
            in_memory = list(self._downloads.values())

        queue_map: Dict[str, DownloadState] = {}
        for state in in_memory:
            if state.status not in _DONE_STATUSES:
                queue_map[state.download_id] = state

        for entry in self._db.queue:
            did = entry.get("download_id")
            if not did or did in queue_map:
                continue
            state = self._db.queue_entry_to_state(entry)
            if state and state.status not in _DONE_STATUSES:
                queue_map[did] = state

        in_memory_done = {d.download_id: d for d in in_memory if d.status in _DONE_STATUSES}
        merged_history: Dict[str, DownloadState] = dict(in_memory_done)
        for entry in self._db.history:
            did = entry.get("download_id")
            if not did or did in merged_history:
                continue
            try:
                merged_history[did] = DownloadState(**entry)
            # Pydantic validation errors only
            except (ValueError, TypeError, RuntimeError):
                logger.debug("Skipping malformed history entry %s", did, exc_info=True)

        # Dedupe by (url, status in {_UNFINISHED_STATUSES_}) so the same
        # failed URL doesn't appear N times after repeated retries.
        queue_list = sorted(
            queue_map.values(),
            key=lambda d: d.started_at or "",
            reverse=True,
        )
        seen_unfinished: set[tuple[str, str]] = set()
        deduped_queue: list[DownloadState] = []
        for d in queue_list:
            if d.status in _UNFINISHED_STATUSES:
                key = (d.url, d.status)
                if key in seen_unfinished:
                    continue
                seen_unfinished.add(key)
            deduped_queue.append(d)
            if len(deduped_queue) >= 50:
                break

        recent_history = sorted(
            merged_history.values(),
            key=lambda d: d.started_at or "",
            reverse=True,
        )[:50]

        # Split recent into resumable vs completed so the UI can show
        # a "Recent" section with Resume buttons and a "Completed" section.
        recent_unfinished = [
            d for d in recent_history
            if d.status in _UNFINISHED_STATUSES and is_sensible_vod_url(d.url)
        ]
        completed_history = [
            d for d in recent_history
            if d.status == "Completed" and is_sensible_vod_url(d.url)
        ]

        return {
            "queue": [d for d in deduped_queue if is_sensible_vod_url(d.url)],
            "recent": recent_unfinished,
            "history": completed_history,
        }

    def get_resumable_entry(self, download_id: str) -> Optional[dict]:
        """Return a resumable entry from memory, queue.json, or history."""
        with self._lock:
            state = self._downloads.get(download_id)
            if state and state.status in _RESUMABLE_STATUSES:
                payload = state.model_dump(mode="json")
                params = self._worker_params.get(download_id)
                if params:
                    payload["_params"] = self._db._serializable_worker_params(params)
                return payload
        for entry in self._db.queue:
            if entry.get("download_id") == download_id:
                return dict(entry)
        for entry in self._db.history:
            if entry.get("download_id") != download_id:
                continue
            if entry.get("status") in _RESUMABLE_STATUSES | _UNFINISHED_STATUSES:
                return dict(entry)
            return None
        return None

    def get_history_entry(self, download_id: str) -> Optional[dict]:
        entry = self.get_resumable_entry(download_id)
        if not entry:
            return None
        status = entry.get("status")
        if status in _RESUMABLE_STATUSES | _UNFINISHED_STATUSES:
            return entry
        return None

    def retry_download(
        self,
        download_id: str,
        download_func: Optional[Callable[..., str]] = None,
        settings_mgr: Optional["SettingsManager"] = None,
    ) -> str:
        new_id = self._restart_resumable(
            download_id,
            download_func=download_func,
            settings_mgr=settings_mgr,
        )
        if not new_id:
            raise ValueError("Download not found or not retryable")
        return new_id

    def _has_active_runtime(self, download_id: str) -> bool:
        with self._lock:
            state = self._downloads.get(download_id)
            if state and state.status not in _DONE_STATUSES:
                return True
            # Live-ownership check: `_worker_params[download_id]` is the ownership
            # token. `_cancel_events` key presence IS NOT — bool(Event()) is True
            # even unset, so `.get(id)` was indistinguishable from `id in dict`,
            # and any cancel/purge that pops the token pops _cancel_events together
            # with it, so key-presence never survives a purged runtime. A stale
            # Event whose worker was already torn down (purge under the same lock
            # this method holds) would otherwise report "active" and resurrect
            # the queue row the purge just removed.
            return download_id in self._worker_params

    def _force_stop_download(self, download_id: str) -> Optional[dict]:
        """Cancel worker, run abort hooks, kill tracked ffmpeg. Returns cleanup info."""
        cleanup: Optional[dict] = None
        pp_state = None
        deadline = time.monotonic() + 2.5
        while True:
            abort_fns: List[Callable[[], None]] = []
            with self._lock:
                pause_event = self._pause_events.get(download_id)
                event = self._cancel_events.get(download_id)
                if pause_event:
                    pause_event.clear()
                if event:
                    event.set()
                abort_fns = list(self._abort_fns.get(download_id, []))
                raw_cleanup = self._cleanup_info.get(download_id)
                if raw_cleanup:
                    cleanup = dict(raw_cleanup)
                    pp_state = cleanup.get("pp_state")
            for fn in abort_fns:
                try:
                    fn()
                # survival guarantee for arbitrary abort callbacks
                except Exception:
                    logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
            kill_pp_state_procs(pp_state)
            kill_download_ffmpeg_pids(download_id, remove=False)
            if time.monotonic() >= deadline:
                break
            # The spin exists to catch a child that respawns while the worker
            # unwinds. Once the worker owns nothing AND no child is registered,
            # there is nothing left to catch and the remaining wait is pure
            # delay in front of the caller: measured 2026-11-05, cancel spent
            # the full 2.5 s every time (2.58 s worst) even when the worker had
            # already unwound.
            if not self._has_active_runtime(download_id) and not download_ffmpeg_pid_count(download_id):
                break
            time.sleep(0.15)
        kill_download_ffmpeg_pids(download_id, remove=True)
        return cleanup

    def _purge_download_runtime(self, download_id: str) -> None:
        with self._lock:
            self._downloads.pop(download_id, None)
            self._cancel_events.pop(download_id, None)
            self._pause_events.pop(download_id, None)
            # abort_fns + cleanup_info: worker thread finally-block still needs these
            # while ffmpeg winds down after cancel/remove.
            self._worker_params.pop(download_id, None)
            self._sse_queues.pop(download_id, None)

    def discard_from_queue(self, download_id: str) -> bool:
        if self._has_active_runtime(download_id):
            cleanup = self._force_stop_download(download_id)
            if cleanup:
                delete_partial_output(
                    cleanup["output_file"],
                    cleanup["output_existed"],
                    expected_duration=cleanup.get("expected_duration"),
                )
                temp_dirs = list(cleanup.get("temp_dirs") or [])
                if temp_dirs:
                    remove_temp_dirs(temp_dirs)
            # Purge + row deletes are ordered after the worker's single terminal
            # lock hold (both take _lock), so whichever claim path runs here sees
            # the row the other left: revoke the token first and the worker's
            # gated write is skipped; let the worker write first and these deletes
            # remove what it persisted. Discard has to clear history as well as
            # the queue row — remove_history already drops history itself.
            self._purge_download_runtime(download_id)
            self._db.drop_history(download_id)
            self._db.remove_queue_entry(download_id)
            return True
        return self.remove_history(download_id)

    def remove_history(self, download_id: str) -> bool:
        removed = False
        cleanup = self._force_stop_download(download_id)
        if self._has_active_runtime(download_id):
            if cleanup:
                delete_partial_output(
                    cleanup["output_file"],
                    cleanup["output_existed"],
                    expected_duration=cleanup.get("expected_duration"),
                )
                temp_dirs = list(cleanup.get("temp_dirs") or [])
                if temp_dirs:
                    remove_temp_dirs(temp_dirs)
            self._purge_download_runtime(download_id)
            self._db.remove_queue_entry(download_id)
            # This branch is itself the removal: we just purged the runtime and
            # dropped the queue row. The `_DONE_STATUSES` re-read below can no
            # longer see `state` (it was purged), so without this flag the call
            # would return False for the exact worker it tore down — discarding
            # + removing own work would look like a no-op.
            removed = True
        output_file: Optional[str] = None
        status: Optional[str] = None
        cleanup: Optional[dict] = None
        with self._lock:
            state = self._downloads.get(download_id)
            if state:
                output_file = state.output_file or None
                status = state.status
            cleanup = self._cleanup_info.get(download_id)
            if state and state.status in _DONE_STATUSES:
                self._downloads.pop(download_id, None)
                removed = True
        if not output_file:
            for entry in self._db.history:
                if entry.get("download_id") == download_id:
                    output_file = entry.get("output_file") or None
                    status = status or entry.get("status")
                    break
        if not output_file:
            for entry in self._db.queue:
                if entry.get("download_id") == download_id:
                    output_file = entry.get("output_file") or None
                    status = status or entry.get("status")
                    break
        had_on_disk = any(e.get("download_id") == download_id for e in self._db.history)
        if had_on_disk:
            self._db.drop_history(download_id)
            removed = True
        had_queue = any(e.get("download_id") == download_id for e in self._db.queue)
        if had_queue:
            self._db.remove_queue_entry(download_id)
            removed = True
        if output_file:
            self._schedule_output_delete(output_file, status, cleanup)
        return removed

    def _schedule_output_delete(
        self,
        output_file: str,
        status: Optional[str],
        cleanup: Optional[dict],
    ) -> None:
        """drop DB first, delete files on executor so /remove returns fast."""

        def _run() -> None:
            try:
                if status in ("Failed", "Cancelled"):
                    output_existed = bool(cleanup and cleanup.get("output_existed"))
                    expected_duration = cleanup.get("expected_duration") if cleanup else None
                    delete_partial_output(
                        output_file,
                        output_existed,
                        expected_duration=expected_duration,
                    )
                delete_download_output(output_file)
            except Exception as exc:
                logger.warning("background delete failed for %s: %s", output_file, exc)

        try:
            self._submit(_run)
        except RuntimeError:
            # _submit takes the swap lock, so "pool shut down under us" can no
            # longer happen; this now only covers a pool that cannot spawn a
            # thread at all. Deleting the user's file synchronously is still
            # better than silently leaving it behind.
            _run()

    def unregister_sse(self, download_id: str, queue):
        with self._lock:
            queues = self._sse_queues.get(download_id)
            if queues and queue in queues:
                queues.remove(queue)
            if not queues:
                self._sse_queues.pop(download_id, None)

    def register_sse(self, download_id: str, queue) -> bool:
        with self._lock:
            state = self._downloads.get(download_id)
            if state is None:
                return False
            queues = self._sse_queues.setdefault(download_id, [])
            if queue in queues:
                return True
            if state.status in _DONE_STATUSES:
                snapshot = (
                    ("progress", 100 if state.status == "Completed" else state.progress),
                    ("status", state.status),
                )
            else:
                queues.append(queue)
                snapshot = (
                    ("progress", state.progress),
                    ("status", state.status),
                )
        for event_type, data in snapshot:
            try:
                queue.put_nowait({"type": event_type, "data": data})
            # survival guarantee for SSE notification
            except Exception:
                logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
        return True

    def set_max_workers(self, max_workers: int) -> None:
        """Resize the download pool (Settings > download_threads).

        Compare-shutdown-rebind is three steps on shared state, so it runs
        under the same `_executor_lock` `_submit` holds across read+submit:
        without that, a submit could pick up the pool between `shutdown()`
        and the rebind and raise `RuntimeError: cannot schedule new futures
        after shutdown`. In-flight downloads keep finishing on the old pool —
        `shutdown(wait=False)` does not join and must not: joining here would
        block the settings request for the length of a video. Only the next
        download uses the new width.

        Note the read of `_max_workers` (a CPython private) is now under the
        lock too, so the compare cannot race a concurrent swap.
        """
        max_workers = max(1, min(16, int(max_workers)))
        with self._executor_lock:
            if max_workers == self._executor._max_workers:
                return
            old = self._executor
            self._executor = ThreadPoolExecutor(max_workers=max_workers)
            # Rebound BEFORE shutting the old pool down: any submit that
            # already read `self._executor` is holding this lock and will
            # finish first, and anything arriving later sees the new pool, so
            # there is no window where the only live reference is dead.
            old.shutdown(wait=False)

    def apply_settings(self, settings_mgr: "SettingsManager") -> None:
        self.set_max_workers(settings_mgr.get().download_threads)

    def _notify_sse(self, download_id: str, event_type: str, data):
        with self._lock:
            queues = list(self._sse_queues.get(download_id, []))
        for q in queues:
            try:
                q.put_nowait({"type": event_type, "data": data})
            # survival guarantee for SSE notification
            except Exception:
                logger.debug("download_manager: swallowed in a best-effort path", exc_info=True)
