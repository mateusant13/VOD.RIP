"""
Main download entry point — yt-dlp wrapper, InstrumentedFFmpegPP, URL helpers, and video info.
Depends on `ytdlp_ffmpeg`, `ytdlp_hls`, and `ytdlp_cache`.
"""
import functools
import itertools
import json
import logging
import os
import re
import threading
import contextvars
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Tuple

import subprocess
import time

import requests
from services import ytdlp_env  # noqa: F401 — YTDLP_NO_PLUGINS before yt-dlp import
# The MODULE, never the name: every `ytdlp_guard.guarded_youtube_dl(...)` call
# below resolves the attribute at call time, so
# `monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", stub)` — the one
# process-wide seam — intercepts all of them. Binding the name here would
# publish `ytdlp_download.guarded_youtube_dl`, which is NOT the seam: patching
# it intercepts only module-global lookups, so a function-local re-import
# bypasses it and the real extractor runs. See archive_ytdlp.py:41 and
# backend/tests/test_guard_binding_seam.py.
from services import ytdlp_guard
from services.audio_format import AUDIO_ONLY_FORMAT_SPEC
import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

from models.schemas import VideoInfo

logger = logging.getLogger(__name__)

from services.ytdlp_ffmpeg import (
    CancelledError, PausedError, DownloadTimeoutError,
    MIN_VALID_OUTPUT_BYTES,
    _check_pause_cancel, _check_cancelled,
    resolve_video_encoder, resolve_concat_encoder,
    normalize_video_encoder, normalize_video_encoder_setting,
    _resolve_ffmpeg_exe,
    _parse_speed_multiplier,
    _phase_id,
    ffmpeg_h264_encode_args,
    _require_crop_range,
    _verify_output_file,
    _normalize_crop_range,
    _format_ts,
    _find_ffmpeg,
    VIDEO_ENCODER_OPTIONS,
    _track_ffmpeg_proc, _untrack_ffmpeg_proc,
)
from services.ytdlp_hls import (
    _download_hls_clip,
    _parse_prefer_height,
    _pick_format_by_height,
    prefer_height_from_quality,
    HLS_DOWNLOAD_PROGRESS_CAP,
    YOUTUBE_LEAST_GATED_PLAYER_CLIENTS,
)
from services.ytdlp_cache import _get_cache_dir, _prune_cache_dir
from services import hidden_spawn
from services.youtube_diag import age_gate_actionable_message, is_age_gate_error

logger = logging.getLogger(__name__)

# The module-level PP install is performed at the end of this file.

def _hostname_from_url(url_str: str) -> str:
    """Extract hostname from a URL string."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url_str)
        return parsed.hostname or ""
    # urlparse errors only — ValueError, AttributeError
    except (ValueError, AttributeError):
        return ""

def is_clip_url(url: str) -> bool:
    """True for Twitch/Kick clip pages (not full VODs)."""
    host = _hostname_from_url(url)
    path = (url or "").lower()
    if host == "clips.twitch.tv":
        return True
    if host in ("twitch.tv", "www.twitch.tv") and "/clip/" in path:
        return True
    if host in ("kick.com", "www.kick.com") and "/clips/" in path:
        return True
    # THE QUERY SHAPE TOO (measured 2026-11-15). The client sends a Kick clip as
    # `https://kick.com/<slug>?clip=clip_<ULID>` — no `/clips/` segment — and
    # this predicate answered False for it, so the click took the VOD path,
    # resolved nothing, and parked the session as `kind=hls` with no upstream
    # master: a 503 that never becomes a 404 and never becomes media. The same
    # URL already resolves through `_KICK_QUERY_VOD_RE`, so the predicate was
    # the only half that disagreed.
    if host in ("kick.com", "www.kick.com") and re.search(r"[?&]clip=", path):
        return True
    return False

def detect_platform(url: str) -> str:
    host = _hostname_from_url(url)
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com") or host == "youtu.be":
        return "YouTube"
    if host in ("clips.twitch.tv", "twitch.tv", "www.twitch.tv") or host.endswith(".twitch.tv"):
        return "Twitch"
    if host in ("kick.com", "www.kick.com") or host.endswith(".kick.com"):
        return "Kick"
    if re.match(r"^\d+$", url.strip()):
        return "Twitch"
    if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", url.strip()):
        return "Kick"
    return "Unknown"

def build_url(id_or_url: str, platform: Optional[str] = None) -> str:
    detected = platform or detect_platform(id_or_url)
    if id_or_url.startswith("http"):
        return id_or_url
    if detected == "Twitch":
        if re.match(r"^\d+$", id_or_url):
            return f"https://www.twitch.tv/videos/{id_or_url}"
        return f"https://www.twitch.tv/{id_or_url}/videos"
    if detected == "Kick":
        if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", id_or_url):
            return f"https://kick.com/video/{id_or_url}"
        return f"https://kick.com/{id_or_url}/videos"
    if detected == "YouTube" and id_or_url.startswith("http"):
        return id_or_url
    return id_or_url

def _qualities_from_formats(formats: list, is_clip: bool = False) -> list[str]:
    """Build sorted quality labels (e.g. 1080p) from yt-dlp format entries."""
    qualities: list[str] = []
    for f in formats:
        h = f.get("height")
        if not h or h <= 0:
            continue
        fid = (f.get("format_id") or "")
        fid_lower = fid.lower()
        if fid_lower.startswith("portrait"):
            continue
        if "Audio" in fid:
            continue
        ext = (f.get("ext") or "").lower()
        vcodec = f.get("vcodec") or "none"
        if is_clip:
            if ext not in ("mp4", "m4v", "mov", "webm"):
                continue
        elif vcodec == "none":
            continue
        fps = f.get("fps")
        fps_suffix = "60" if fps and fps > 30 else ""
        label = f"{int(h)}p{fps_suffix}"
        if label not in qualities:
            qualities.append(label)
    qualities.sort(key=lambda q: int(re.search(r"\d+", q).group()), reverse=True)
    return qualities

async def get_video_info(url: str, settings_mgr=None) -> VideoInfo:
    """Extract video metadata without downloading."""
    import asyncio
    full_url = build_url(url)
    platform = detect_platform(full_url)
    cache_dir = _get_cache_dir()
    max_cache_mb = 200
    cookies_file = None
    if settings_mgr is not None:
        max_cache_mb = settings_mgr.get().max_cache_mb
        cookies_file = settings_mgr.get().youtube_cookies_file or None
    max_bytes = max_cache_mb * 1024 * 1024

    # The cache prelude is a REAL filesystem walk: `_prune_cache_dir` stats
    # every entry and recursively sizes every subdirectory, and it used to run
    # on the event loop on the first line of this coroutine. MEASURED
    # 2026-11-28 with a 6 000-file cache: 998-1 099 ms per call, and while it
    # ran the loop gaped 1 174 ms - every other endpoint (the preview click,
    # the SSE panel) parked behind one metadata paste. It runs on
    # INFO_EXECUTOR, the pool that already owns this route's extracts.
    from deps import INFO_EXECUTOR

    def _cache_prelude() -> None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _prune_cache_dir(cache_dir, max_bytes)

    await asyncio.get_running_loop().run_in_executor(INFO_EXECUTOR, _cache_prelude)

    def _extract():
        if platform == "YouTube":
            from services.ytdlp_hls import cached_extract_info, youtube_preview_ytdl_opts

            opts = youtube_preview_ytdl_opts(
                full_url, cachedir=cache_dir,
                cookies_file=cookies_file,
            )
            # Gap 4: this caller only reads metadata (title/duration/quality
            # ladder) — VideoInfo carries no stream URL — so it may be served a
            # stale-but-accurate cached resolve while the cache revalidates.
            # Stream consumers (preview, download) never set this.
            opts["_stale_metadata_ok"] = True
            return cached_extract_info(full_url, opts)
        from services.ytdlp_ffmpeg import _ytdlp_engine_opts

        ydl_opts = {
            "format": "bestvideo+bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
        "writethumbnail": True,
        "convert_thumbnails": "jpg",
            "cachedir": str(cache_dir),
            **_ytdlp_engine_opts(),
        }
        try:
            # kind="interactive": get_video_info is the on-demand metadata
            # resolve behind the preview button — a person is waiting on it. It
            # takes the next grant ahead of a queued background channel walk.
            with ytdlp_guard.guarded_youtube_dl(ydl_opts, kind="interactive") as ydl:
                return ydl.extract_info(full_url, download=False)
        except Exception:
            # Twitch sub-only VOD: yt-dlp can't extract (persisted GQL denied)
            if full_url.startswith("https://www.twitch.tv/videos/"):
                import re
                from services.ytdlp_hls import _try_twitch_subonly_bypass

                bypass = _try_twitch_subonly_bypass(full_url, ydl_opts)
                if bypass is not None:
                    return bypass
            raise

    def _enrich():
        """Merged multi-client InnerTube resolve — the metadata for a paste.

        Never raises: a failed enrichment costs quality tiers, not the request.
        """
        try:
            from services.youtube_innertube import innertube_extract_info

            # source="user": a person is waiting on this paste, and the
            # governor only ever queues the AUTO pool. Calls left on the
            # default "auto" were paced as background work — measured
            # 2026-10-30: three resolves in one process took 2304, 862 and
            # 20370 ms, the third one waiting out the learned ceiling before
            # it even started.
            return innertube_extract_info(
                full_url, timeout=12.0, preview_fast=False, source="user",
            )
        except Exception as exc:
            logger.debug("YouTube quality enrichment failed: %s", exc)
            return None

    loop = asyncio.get_running_loop()
    # CPU-01: route yt-dlp extracts off the unbounded asyncio default pool
    # onto the bounded INFO_EXECUTOR so a warm storm cannot spawn ~60
    # concurrent extract threads.
    from deps import INFO_EXECUTOR

    if platform == "YouTube":
        # MEASURED 2026-10-30 (the `url:card` arm of
        # scripts/verify-live-preview-3s.mjs): pasting `watch?v=aqz-KE-bpKQ` and
        # pressing Enter answered in 12409 ms, of which 11208 ms was this
        # yt-dlp player extract. The merged InnerTube resolve — already here
        # for quality — answered the same video in 2471-3293 ms carrying every
        # field VideoInfo has: title, duration, thumbnail, upload_date and
        # created_at, uploader, view_count, and a 2160..360 ladder whose URLs
        # carry `clen` (so size_by_quality_from_formats works unchanged).
        # A paste needs metadata, not a player resolve, so ask InnerTube FIRST
        # and pay yt-dlp only when it cannot answer at all.
        info = await loop.run_in_executor(INFO_EXECUTOR, _enrich)
        if not (isinstance(info, dict) and info.get("title") and info.get("formats")):
            info = await loop.run_in_executor(INFO_EXECUTOR, _extract)
    else:
        info = await loop.run_in_executor(INFO_EXECUTOR, _extract)
    if info is None:
        raise ValueError("Could not extract video info")

    formats = list(info.get("formats") or [])

    try:
        dur = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    # SOTA-02: a fast/preview extract can under-report duration on short
    # videos, so the row metadata used to be re-probed here — a third
    # serial resolve (up to 5s) on every sub-90s click. The merged player
    # response that just landed carries the same videoDetails.lengthSeconds
    # and microformat dates, so use it and only re-probe when it is missing
    # or carries no microformat (i.e. we genuinely still don't know).
    has_microformat = bool(info.get("created_at") or info.get("upload_date"))
    if 0 < dur < 90 and not has_microformat:
        from services.youtube_innertube import extract_video_id, innertube_video_row_metadata

        vid = extract_video_id(full_url)
        if vid:
            # Off-loop: this is a live InnerTube player fetch (read_timeout
            # 5.0). On the loop it parked every other endpoint for its whole
            # RTT; the same reason the resolves above run on INFO_EXECUTOR.
            meta = await asyncio.get_running_loop().run_in_executor(
                INFO_EXECUTOR,
                functools.partial(innertube_video_row_metadata, vid, read_timeout=5.0))
            if meta:
                try:
                    fallback = float(meta.get("duration") or 0)
                except (TypeError, ValueError):
                    fallback = 0.0
                if fallback > dur:
                    info["duration"] = int(fallback)
    formats = list(info.get("formats") or [])
    # WS-4: prefer the archived original title over the en-serving yt-dlp
    # copy (the walk stores hl=en translations). Archived row = instant DB
    # read; otherwise one cheap hl-free InnerTube player fetch, persisted so
    # the next lookup is a read. Language guard mirrors the backfill: pt
    # (serving) → the fetched copy is the original; en → the yt-dlp copy IS
    # the original, just recorded; anything else → left alone.
    if platform == "YouTube" or re.match(r"^[a-zA-Z0-9_-]{11}$", full_url.strip()):
        # Off-loop end to end: one SQLite read plus, on a cache miss, a live
        # InnerTube player fetch AND a write. Left inline it blocked the loop
        # for a full network RTT on every first lookup of a video.
        def _prefer_original_title() -> None:
            try:
                from services.youtube_innertube import extract_video_id, innertube_original_meta
                from services import archive_db

                vid = extract_video_id(full_url)
                row = None
                if vid:
                    rows = archive_db.query(
                        "SELECT original_title, original_language FROM videos"
                        " WHERE platform='youtube' AND video_id=?",
                        (vid,),
                    )
                    row = rows[0] if rows else None
                original_title = str(row["original_title"] or "") if row else ""
                if not original_title and vid:
                    meta = innertube_original_meta(vid)
                    if meta and meta.get("title") and meta.get("language") in ("pt", "en"):
                        original_title = (
                            meta["title"] if meta["language"] == "pt"
                            else str(info.get("title") or "")
                        )
                        try:
                            archive_db.set_original_title(
                                "youtube", vid, original_title or None, meta["language"],
                            )
                        except Exception:
                            logger.debug(
                                "ytdlp_download: swallowed in a best-effort path",
                                exc_info=True)
                if original_title:
                    info["title"] = original_title
            except Exception as exc:
                logger.debug("original-title preference failed: %s", exc)

        await asyncio.get_running_loop().run_in_executor(INFO_EXECUTOR, _prefer_original_title)
    qualities = _qualities_from_formats(formats, is_clip_url(full_url))

    created_at = info.get("created_at") or info.get("upload_date")
    if not created_at and info.get("timestamp"):
        try:
            from datetime import datetime, timezone
            created_at = datetime.fromtimestamp(
                float(info["timestamp"]), tz=timezone.utc
            ).isoformat()
        except (TypeError, ValueError, OSError):
            created_at = None
    if created_at and re.match(r"^\d{8}$", str(created_at)):
        try:
            from datetime import datetime, timezone
            created_at = datetime.strptime(
                str(created_at), "%Y%m%d",
            ).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)

    from services.size_estimate import enrich_info_dict

    payload = {
        "id": info.get("id", ""),
        "title": info.get("title"),
        "duration": info.get("duration"),
        "duration_string": info.get("duration_string"),
        "uploader": info.get("uploader"),
        "channel": info.get("channel") or info.get("channel_id") or info.get("uploader"),
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url"),
        "extractor": info.get("extractor"),
        "is_live": info.get("is_live"),
        "qualities": qualities,
        "platform": detect_platform(full_url),
        "created_at": created_at,
        "views": info.get("view_count"),
    }
    enrich_info_dict(
        payload,
        formats=formats,
        is_clip=is_clip_url(full_url),
    )
    return VideoInfo(**payload)

_PP_PROGRESS_STATE_ATTR = "_vodrip_progress_state"
_pp_state_ctx: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "vodrip_pp_state", default=None,
)

def _set_pp_progress_state(pp: FFmpegPostProcessor, state: dict) -> None:
    """Attach a thread-safe progress-state dict to a postprocessor instance.

    The postprocessor lives inside the yt-dlp download thread. We use a
    plain ``dict`` + a ``threading.Lock`` for the cross-thread handoff
    because the manager's progress thread polls every 250 ms and yt-dlp
    may invoke the postprocessor from a different thread (e.g. the
    file-download thread). Lock contention is essentially zero because
    the post is a single dict-set and the reads are dict-gets.
    """
    state_lock = state.setdefault("lock", threading.Lock())
    setattr(pp, _PP_PROGRESS_STATE_ATTR, state)
    # Keep a back-reference so we can reach the lock from the manager
    # without poking the private attribute twice.
    state["pp_lock"] = state_lock

def kill_pp_state_procs(pp_state: Optional[dict]) -> None:
    """Kill every ffmpeg Popen tracked for one download (cancel/remove)."""
    if not pp_state:
        return
    for proc in list(pp_state.get("active_procs") or []):
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)
    pp_state["active_procs"] = []

_ORIGINAL_REAL_RUN_FFMPEG = FFmpegPostProcessor.real_run_ffmpeg

def _ytdlp_stock_ffmpeg_cmd(
    pp: FFmpegPostProcessor,
    input_path_opts: Sequence[Tuple[str, Sequence]],
    output_path_opts: Sequence[Tuple[str, Sequence]],
) -> list:
    """Mirror yt-dlp's ``real_run_ffmpeg`` argv (merge-safe, no progress flags)."""
    from yt_dlp.utils import encodeArgument

    cmd = [pp.executable, encodeArgument("-y")]
    if pp.basename == "ffmpeg":
        cmd += [encodeArgument("-loglevel"), encodeArgument("repeat+info")]

    def make_args(file, args, name, number):
        keys = [f"_{name}{number}", f"_{name}"]
        arg_list = list(args)
        if name == "o":
            arg_list += ["-movflags", "+faststart"]
            if number == 1:
                keys.append("")
        arg_list += pp._configuration_args(pp.basename, keys)
        if name == "i":
            arg_list.append("-i")
        return (
            [encodeArgument(arg) for arg in arg_list]
            + [pp._ffmpeg_filename_argument(file)]
        )

    for arg_type, path_opts in (("i", input_path_opts), ("o", output_path_opts)):
        cmd += itertools.chain.from_iterable(
            make_args(path, list(opts), arg_type, i + 1)
            for i, (path, opts) in enumerate(path_opts) if path
        )
    return cmd

def _ytdlp_stock_ffmpeg_cmd_with_progress(
    pp: FFmpegPostProcessor,
    input_path_opts,
    output_path_opts,
) -> list:
    """Stock yt-dlp argv + ``-progress pipe:1`` (stdout) for live mux percent."""
    from yt_dlp.utils import encodeArgument

    cmd = _ytdlp_stock_ffmpeg_cmd(pp, input_path_opts, output_path_opts)
    for i, arg in enumerate(cmd):
        if str(arg) == "-i":
            cmd[i:i] = [
                encodeArgument("-nostats"),
                encodeArgument("-progress"),
                encodeArgument("pipe:1"),
            ]
            break
    return cmd

def _run_tracked_stock_ffmpeg(
    pp: FFmpegPostProcessor,
    input_path_opts,
    output_path_opts,
    *,
    state: dict,
    expected_retcodes=(0,),
) -> str:
    """Stock yt-dlp ffmpeg argv with a tracked, killable ``Popen`` (merge path)."""
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessorError
    from yt_dlp.utils import shell_quote

    pp.check_version()
    oldest_mtime = min(
        os.stat(path).st_mtime for path, _ in input_path_opts if path
    )
    cmd = _ytdlp_stock_ffmpeg_cmd_with_progress(pp, input_path_opts, output_path_opts)
    pp.write_debug(f"ffmpeg command line: {shell_quote(cmd)}")

    cancel_event = state.get("cancel_event")
    pause_event = state.get("pause_event")
    register_abort = state.get("register_abort")
    state_lock = state.get("lock") or state.get("pp_lock")
    duration_us = int(state.get("duration_us") or 0)
    _check_pause_cancel(cancel_event, pause_event)

    def _emit_progress_us(out_us: int) -> None:
        if not state_lock or duration_us <= 0 or out_us <= 0:
            return
        pct = min(0.99, out_us / duration_us)
        with state_lock:
            state["last_percent"] = pct
            state["last_emit_wall"] = time.monotonic()

    try:
        proc = hidden_spawn.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return _ORIGINAL_REAL_RUN_FFMPEG(
            pp, input_path_opts, output_path_opts,
            expected_retcodes=expected_retcodes,
        )

    def _kill_proc() -> None:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)

    _track_ffmpeg_proc(proc)
    state.setdefault("active_procs", []).append(proc)
    if callable(register_abort):
        register_abort(_kill_proc)

    stderr_lines: list[str] = []
    last_progress_us = 0

    def _drain_stdout() -> None:
        nonlocal last_progress_us
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    last_progress_us = int(line.split("=", 1)[1])
                    _emit_progress_us(last_progress_us)
                except ValueError:
                    logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)
            elif line.startswith("progress=") and line.endswith("end"):
                if duration_us > 0:
                    _emit_progress_us(duration_us)

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()
    retcode = 0
    try:
        while proc.poll() is None:
            try:
                _check_pause_cancel(cancel_event, pause_event)
            except PausedError:
                _kill_proc()
                raise
            except CancelledError:
                _kill_proc()
                raise
            time.sleep(0.15)
        retcode = proc.returncode or 0
    except KeyboardInterrupt:
        _kill_proc()
        raise
    finally:
        if proc.poll() is None:
            _kill_proc()
        _untrack_ffmpeg_proc(proc)
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    stderr = "".join(stderr_lines)
    if retcode not in tuple(expected_retcodes):
        pp.write_debug(stderr)
        last = stderr.strip().splitlines()
        raise FFmpegPostProcessorError(last[-1] if last else f"ffmpeg failed (rc={retcode})")
    for out_path, _ in output_path_opts:
        if out_path:
            pp.try_utime(out_path, oldest_mtime, oldest_mtime)
    return stderr

def _selfcheck_ytdlp_stock_cmd() -> None:
    class _StubPP:
        executable = "ffmpeg"
        basename = "ffmpeg"

        def _configuration_args(self, *_a, **_k):
            return []

        def _ffmpeg_filename_argument(self, path):
            return path

    cmd = _ytdlp_stock_ffmpeg_cmd(
        _StubPP(),
        [("a.mp4", [])],
        [("out.mp4", ["-c", "copy"])],
    )
    assert any("movflags" in str(x) for x in cmd)

_selfcheck_ytdlp_stock_cmd()

def _build_ffmpeg_progress_cmd(
    executable: str,
    input_path_opts,
    output_path_opts,
) -> list:
    """ffmpeg argv with ``-progress pipe:2`` for live mux/encode percent."""
    cmd = [executable, "-y", "-loglevel", "info", "-nostats", "-progress", "pipe:2"]
    for path, opts in input_path_opts:
        if not path:
            continue
        cmd += ["-i", f"file:{path}"]
        for opt in (opts or []):
            cmd += [opt] if isinstance(opt, str) else list(opt)
    for path, opts in output_path_opts:
        if not path:
            continue
        for opt in (opts or []):
            cmd += [opt] if isinstance(opt, str) else list(opt)
        cmd += ["-movflags", "+faststart", path]
    return cmd

def _instrumented_real_run_ffmpeg(
    self,
    input_path_opts,
    output_path_opts,
    *,
    expected_retcodes=(0,),
):
    """Patch all ffmpeg postprocessors (merge, convert, extract) for progress."""
    import shlex

    state = getattr(self, _PP_PROGRESS_STATE_ATTR, None) or _pp_state_ctx.get()
    if state is None:
        return _ORIGINAL_REAL_RUN_FFMPEG(
            self, input_path_opts, output_path_opts,
            expected_retcodes=expected_retcodes,
        )

    self.check_version()
    oldest_mtime = min(
        os.stat(path).st_mtime for path, _ in input_path_opts if path
    )

    state_lock = state.get("lock") or state.get("pp_lock")
    cancel_event = state.get("cancel_event")
    pause_event = state.get("pause_event")
    register_abort = state.get("register_abort")

    # yt-dlp merge — stock argv (not progress cmd); tracked Popen so delete can kill ffmpeg
    input_count = sum(1 for path, _ in input_path_opts if path)
    if input_count > 1:
        try:
            return _run_tracked_stock_ffmpeg(
                self, input_path_opts, output_path_opts,
                state=state, expected_retcodes=expected_retcodes,
            )
        finally:
            with state_lock:
                state["last_percent"] = 1.0
                state["last_speed"] = ""
                state["last_eta_seconds"] = 0
                state["last_emit_wall"] = time.monotonic()

    cmd = _build_ffmpeg_progress_cmd(self.executable, input_path_opts, output_path_opts)
    self.write_debug(f"instrumented ffmpeg command line: {shlex.join(cmd)}")

    duration_us = state.get("duration_us") or 0

    try:
        proc = hidden_spawn.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return _run_tracked_stock_ffmpeg(
            self, input_path_opts, output_path_opts,
            state=state, expected_retcodes=expected_retcodes,
        )

    def _kill_proc() -> None:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)

    _track_ffmpeg_proc(proc)
    state.setdefault("active_procs", []).append(proc)
    if callable(register_abort):
        register_abort(_kill_proc)

    def _drain_stdout():
        last_speed = ""
        last_progress_us = 0
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    last_progress_us = int(line.split("=", 1)[1])
                except ValueError:
                    logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)
            elif line.startswith("speed="):
                raw = line.split("=", 1)[1].strip()
                if raw and raw != "N/A":
                    last_speed = raw
            elif line.startswith("progress="):
                with state_lock:
                    if duration_us > 0 and last_progress_us > 0:
                        pct = min(0.99, last_progress_us / duration_us)
                    elif line.endswith("end"):
                        pct = 0.999
                    else:
                        pct = state.get("last_percent") or 0.0
                    state["last_percent"] = pct
                    state["last_speed"] = last_speed
                    if duration_us > 0 and last_progress_us > 0 and last_speed:
                        state["last_eta_seconds"] = (
                            (duration_us - last_progress_us) / 1_000_000
                            / max(0.01, _parse_speed_multiplier(last_speed) or 1.0)
                        )
                    else:
                        state["last_eta_seconds"] = None
                    state["last_emit_wall"] = time.monotonic()

    def _drain_stderr():
        assert proc.stderr is not None
        for _line in proc.stderr:
            pass

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()
    retcode = 0
    try:
        while proc.poll() is None:
            try:
                _check_pause_cancel(cancel_event, pause_event)
            except PausedError:
                _kill_proc()
                raise
            except CancelledError:
                _kill_proc()
                raise
            time.sleep(0.15)
        retcode = proc.returncode or 0
    except KeyboardInterrupt:
        _kill_proc()
        raise
    finally:
        if proc.poll() is None:
            _kill_proc()
        _untrack_ffmpeg_proc(proc)
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    if retcode not in expected_retcodes:
        raise Exception(f"ffmpeg failed (rc={retcode})")
    for out_path, _ in output_path_opts:
        if out_path:
            self.try_utime(out_path, oldest_mtime, oldest_mtime)
    with state_lock:
        state["last_percent"] = 1.0
        state["last_speed"] = ""
        state["last_eta_seconds"] = 0
        state["last_emit_wall"] = time.monotonic()
    return ""

FFmpegPostProcessor.real_run_ffmpeg = _instrumented_real_run_ffmpeg

def _youtube_remux_by_default(encoder: Optional[str]) -> bool:
    """YouTube with auto/copy skips H.264 re-encode — merge-only is seconds."""
    return (encoder or "auto").strip().lower() in ("auto", "copy", "")

assert _youtube_remux_by_default("auto") and not _youtube_remux_by_default("libx264")
assert _youtube_remux_by_default("copy") and not _youtube_remux_by_default("h264_nvenc")

# Stall guard — a download that emits no *bytes* for this long is dead
# (0 B/s). yt-dlp's socket_timeout bounds each attempt, but the retry storm
# (inner HttpFD ``retries`` × outer ``fragment_retries``) plus a trickling
# upstream can sit at 0 B/s for minutes before yt-dlp gives up; the guard
# aborts at the next hook event with a clear message instead.
# heuristic — the clock resets on every byte growth, so
# slow-but-moving links never trip it; a steady multi-KB/s crawl is bounded
# by DownloadManager's wall-clock deadline, not by this guard.
STALL_GUARD_NO_PROGRESS_SEC = 60.0
STALL_GUARD_CHECK_INTERVAL_SEC = 5.0


def _stall_guard_state(holder: dict, now: float) -> Optional[str]:
    """Return the stall error when an armed download has made no byte
    progress for >= ``no_progress_abort_sec``, else None (latching the
    clock on the first armed check). Pure decision helper — tests drive it
    with a fake holder + fake clock, no network."""
    if holder.get("done") or holder.get("abort"):
        return holder.get("error")
    if not holder.get("armed"):
        return None
    last = holder.get("last_move_wall")
    if last is None:
        holder["last_move_wall"] = now
        return None
    if now - last >= holder.get("no_progress_abort_sec", STALL_GUARD_NO_PROGRESS_SEC):
        holder["abort"] = True
        holder["error"] = holder.get("error") or (
            "download stalled — no bytes received for "
            f"{int(holder['no_progress_abort_sec'])}s (0 B/s); "
            "upstream unreachable"
        )
        return holder["error"]
    return None


def _make_stall_guard_hook(holder: dict, hook: Optional[Callable]) -> Callable:
    """Wrap a yt-dlp progress hook to track byte progress and to raise
    DownloadTimeoutError once the stall guard aborts the download.

    Runs inside the yt-dlp download thread: the raise unwinds
    ``ydl.download()`` with a clear error instead of letting the retry
    storm hold 0 B/s for minutes. Byte growth resets the clock; 0-byte
    retry events do not (they are the stall)."""
    def wrapped(d: dict) -> None:
        if d.get("status") == "downloading":
            holder["armed"] = True
            db = d.get("downloaded_bytes")
            if (
                isinstance(db, (int, float))
                and db > 0
                and float(db) != holder.get("last_bytes")
            ):
                holder["last_bytes"] = float(db)
                holder["last_move_wall"] = time.monotonic()
        elif d.get("status") in ("finished", "postprocessing"):
            holder["done"] = True
        if holder.get("abort") and d.get("status") == "downloading":
            raise DownloadTimeoutError(
                holder["error"] or "download stalled (0 B/s)"
            )
        if hook:
            hook(d)

    return wrapped


# Fragment sockets are a NON-PAGED-POOL cost, not a free knob. Measured
# 2026-11-11 (dm-191ed7670f411c6e6fc6): one archive pull lane beside the owner's
# own work raised
#   RuntimeError: Twitch GQL request failed: <urlopen error [WinError 10055]
#   Uma operação em um soquete não pôde ser executada porque o sistema não tinha
#   espaço suficiente no buffer>
# and the watcher read `creation`/`interrupt` while this tree was the ranked
# producer. 8 concurrent fragments per download x every lane is what empties the
# socket buffers on this box, and on a saturated link those extra sockets buy no
# throughput (the stall guard already measures bytes/s).
FRAGMENT_CONCURRENCY = 8
_FRAGMENT_CONCURRENCY_UNDER_PRESSURE = 2
# How long one observed socket exhaustion keeps the reduced width.
_SOCKET_EXHAUSTION_HOLD_S = 600.0
_socket_exhausted_at = 0.0
_SOCKET_EXHAUSTION_MARKERS = ("10055", "10048", "10024")


def note_socket_exhaustion(text: str) -> bool:
    """Remember an OS socket-buffer failure so the next pull is narrower.

    Returns True when the text carried one of those markers. Cheap on purpose:
    it runs on an error path, not per fragment.
    """
    global _socket_exhausted_at
    if not text or not any(m in text for m in _SOCKET_EXHAUSTION_MARKERS):
        return False
    _socket_exhausted_at = time.monotonic()
    return True


def _fragment_concurrency() -> int:
    """8 normally; 2 right after REAL socket exhaustion.

    The memory-pressure leg is GONE. It used to force 2 fragments whenever
    physical RAM read >= 80 %, which is this box's resting state: MEASURED
    2026-11-15, 77.3 % used with 10.8 GB available and 47.7 GB total, so every
    download was one background Chrome tab away from running at a quarter of
    its width. The cost it was guarding against is nothing: yt-dlp's HttpFD
    buffers ~1 MB per in-flight fragment, so 8 fragments is ~8 MB — 0.07 % of
    available RAM. A cap sized to 4x the thing it protects is the forbidden
    kind: it made work SLOWER without making it LESS.

    The socket-exhaustion leg STAYS and is the opposite case — a measured,
    dated OS failure (WinError 10055/10048/10024, dm-191ed7670f411c6e6fc on
    2026-11-11) whose limit belongs to the box's non-paged pool, not to us. It
    is triggered by evidence, not by a standing guess, and it expires.
    """
    if _socket_exhausted_at and time.monotonic() - _socket_exhausted_at < _SOCKET_EXHAUSTION_HOLD_S:
        return _FRAGMENT_CONCURRENCY_UNDER_PRESSURE
    return FRAGMENT_CONCURRENCY


def _build_ydl_opts(
    url: str,
    output_path: str,
    quality: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
    cachedir: Optional[str] = None,
    throttle_kib: Optional[int] = None,
    temp_folder: Optional[str] = None,
    ffmpeg_path: Optional[str] = None,
    video_encoder: Optional[str] = None,
    pp_state: Optional[dict] = None,
    expected_duration: Optional[float] = None,
    audio_only: bool = False,
    audio_codec: Optional[str] = None,
) -> dict:
    from services.ytdlp_ffmpeg import _ytdlp_engine_opts

    from pathlib import Path as _Path

    opts = {
        "outtmpl": output_path,
        "noplaylist": True,
        "no_warnings": True,
        "quiet": True,
        "concurrent_fragment_downloads": _fragment_concurrency(),
        # Hardened transport: bounded retries — the inner per-fragment
        # HttpFD attempt count comes from ``retries`` and the outer
        # fragment attempts from ``fragment_retries``; 10×10 with a 20s
        # socket timeout was a ~40min worst-case dead window per fragment
        # on a blackholed CDN (observed: fragments at 0.00B/s for 5+ min).
        # Explicit per-attempt socket timeout, and no throttled-rate floor —
        # per-fragment speed measurement is unreliable with -N > 1 and the
        # default 100K floor false-aborts fast lines (yt-dlp docs).
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 20,
        "throttledratelimit": 0,
        # Stall guard config — consumed by _ydl_download's watchdog: a
        # download that emits no *bytes* for STALL_GUARD_NO_PROGRESS_SEC
        # aborts with a clear error instead of crawling at 0 B/s.
        "_vodrip_stall_guard": {
            "no_progress_abort_sec": STALL_GUARD_NO_PROGRESS_SEC,
        },
        **_ytdlp_engine_opts(),
    }
    if audio_only:
        # Let yt-dlp append the postprocessor codec extension so the final
        # file is e.g. ``...mp3`` rather than ``...mp3.mp3``.
        opts["outtmpl"] = str(_Path(output_path).with_suffix("")) + ".%(ext)s"
    if not audio_only:
        opts["merge_output_format"] = "mp4"

    if cachedir:
        opts["cachedir"] = cachedir

    # UI default is "source" — not a valid yt-dlp format id; omit so HLS clip
    # extraction picks the best m3u8 variant (same as test_downloads.py).
    if audio_only:
        opts["format"] = AUDIO_ONLY_FORMAT_SPEC
        # See services/audio_format.py: "copy" is a stream copy (no generation),
        # "flac" stores the decoded AAC samples exactly, mp3 stays the default.
        from services.audio_format import audio_postprocessor

        opts["postprocessors"] = [audio_postprocessor(audio_codec)]
    elif quality and quality.lower() != "source":
        m = re.search(r"(\d+)p?", quality)
        if m:
            height = m.group(1)
            opts["format"] = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
        elif quality not in ("best", "worst"):
            opts["format"] = quality

    # Auto-inject YouTube cookies (auto-extracted from browser at startup)
    if not opts.get("cookies") and "youtube" in url.lower():
        from services.youtube_auth import find_fresh_cookie_cache

        cookie_path = find_fresh_cookie_cache()
        if cookie_path:
            opts["cookies"] = cookie_path

    # Age-gated videos must reach the extractor regardless of age_limit: pin
    # 100 so no config path (yt-dlp's CLI default is 0, which would silently
    # SKIP age_limit>=18 videos after extraction) drops them. The gate itself
    # needs logged-in cookies — wired above — yt-dlp 2026 has no anonymous
    # client that passes it (verified against 2026.07.04, 2026-08-12).
    if "youtube" in url.lower():
        opts["age_limit"] = 100

    # Enable POT (Proof of Origin Token) as anti-bot measure for YouTube.
    # Mirror the preview ladder exactly (YOUTUBE_LEAST_GATED_PLAYER_CLIENTS):
    # android is the least bot-gated client that needs no POT and still exposes
    # a muxed 360p + adaptive ladder; the old android/web ladder is what YouTube
    # throttles to ~0 B/s on some networks (4:13 VOD zZeycndzX24 stalled at
    # fragment 438-444 while its android-family preview played in ~1.8s).
    if "youtube" in url.lower() and not opts.get("cookies"):
        opts["po_token"] = ["web+default", "android+default"]
        opts["extractor_args"] = opts.get("extractor_args", {})
        opts["extractor_args"].setdefault("youtube", {})
        opts["extractor_args"]["youtube"]["player_client"] = list(
            YOUTUBE_LEAST_GATED_PLAYER_CLIENTS
        )

    if progress_hook:
        if "_vodrip_stall_guard" in opts:
            progress_hook = _make_stall_guard_hook(
                opts["_vodrip_stall_guard"], progress_hook,
            )
        opts["progress_hooks"] = [progress_hook]

        def _postprocessor_hook(d: dict) -> None:
            # Attach the progress-state dict to the postprocessor
            # instance the first time we see it. The instrumented PP
            # (``_InstrumentedFFmpegPP``) writes its real out_time_ms
            # into this state, which the manager polls from its
            # progress thread. We do the attach here (not in the PP
            # constructor) so the state lives only for this download.
            pp = d.get("postprocessor")
            # yt-dlp may provide either a PostProcessor instance or a string name.
            # Only attach state to real objects that support instance attributes.
            if pp_state is not None and pp is not None and hasattr(pp, "__dict__"):
                _set_pp_progress_state(pp, pp_state)

            # yt-dlp's own postprocessor pipeline (used when we hand it
            # the file directly, e.g. download_sections for non-HLS
            # sources) doesn't expose a real progress stream. These
            # placeholders are the only feedback we get; map them into
            # the 90→99 postprocess range (download phase caps at 90).
            status = d.get("status")
            if status == "started":
                progress_hook({
                    "status": "postprocessing", "percent": 90,
                    "phase": "Postprocess", "phase_id": "encoding",
                })
            elif status == "processing":
                progress_hook({
                    "status": "postprocessing", "percent": 94,
                    "phase": "Postprocess", "phase_id": "encoding",
                })
            elif status == "finished":
                if pp_state is not None:
                    lock = pp_state.get("lock") or pp_state.get("pp_lock")
                    with lock:
                        pp_state["last_percent"] = 1.0
                        pp_state["last_emit_wall"] = time.monotonic()
                progress_hook({
                    "status": "postprocessing", "percent": 99,
                    "phase": "Finalising", "phase_id": "encoding",
                })

        opts["postprocessor_hooks"] = [_postprocessor_hook]

    if throttle_kib is not None and throttle_kib > 0:
        opts["ratelimit"] = throttle_kib * 1024

    if temp_folder:
        # temp only — never redirect the finished file away from output_path
        # (old paths.home dumped clips into the local temp VOD.RIP folder).
        opts["paths"] = {"temp": temp_folder}

    resolved_ffmpeg = ffmpeg_path or _find_ffmpeg()
    if resolved_ffmpeg:
        opts["ffmpeg_location"] = (
            resolved_ffmpeg
            if os.path.isdir(resolved_ffmpeg)
            else os.path.dirname(resolved_ffmpeg)
        )

    encoder_setting = (video_encoder or "auto").strip().lower()
    wants_transcode = not audio_only and encoder_setting not in ("auto", "copy", "")
    if not audio_only and wants_transcode:
        encode_args = ffmpeg_h264_encode_args(resolve_video_encoder(video_encoder))
        opts["postprocessors"] = [
            {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"},
        ]
        opts["postprocessor_args"] = {"ffmpeg": encode_args}
    # Default format when no explicit quality is set
    if "format" not in opts:
        opts["format"] = "bestvideo+bestaudio/best"

    if pp_state is not None:
        # Populate the state dict the manager will poll. The total
        # duration is the *only* denominator we need to turn the raw
        # out_time_ms into a real 0..1 percent.
        pp_state.setdefault("lock", threading.Lock())
        if expected_duration:
            pp_state["duration_us"] = int(expected_duration * 1_000_000)
        else:
            pp_state["duration_us"] = 0

    return opts

assert not _build_ydl_opts(
    "https://www.youtube.com/watch?v=x", "/tmp/out.mp4", video_encoder="auto",
).get("postprocessors")

def _wrap_progress_hook(
    progress_hook: Optional[Callable],
    cancel_event: Optional[threading.Event],
    pause_event: Optional[threading.Event] = None,
) -> Optional[Callable]:
    if not progress_hook and not cancel_event and not pause_event:
        return progress_hook

    def hook(d):
        _check_pause_cancel(cancel_event, pause_event)
        if progress_hook:
            progress_hook(d)

    return hook

def sanitize_download_error(exc: BaseException) -> str:
    """Strip yt-dlp ANSI noise; return a short user-facing message."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
    msg = re.sub(r"^ERROR:\s*", "", msg, flags=re.IGNORECASE).strip()
    low = msg.lower()
    # Definitive age gate — retrying NEVER helps without a logged-in account
    # (no anonymous player client passes it since 2024+; verified 2026-08-12
    # on yt-dlp 2026.07.04). Say so instead of the transient bot-gate line.
    # Shared with the API/preview surfaces so the download panel and the job
    # error never disagree about what is wrong or what to do.
    if is_age_gate_error(exc):
        return age_gate_actionable_message()
    if "sign in to confirm" in low or "not a bot" in low:
        return (
            "Preview unavailable for this video — try again in a moment."
        )
    if "members-only content" in low or "join this channel" in low:
        return "Members-only video — requires channel membership."
    if "private video" in low:
        return "This video is private."
    if (
        "video has been removed" in low
        or "video is not available" in low
        or "video is unavailable" in low
    ):
        return "This video is unavailable."
    if msg.lower().startswith("error:"):
        msg = msg[6:].strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


_guard_probe = _build_ydl_opts(
    "https://www.youtube.com/watch?v=x", "/tmp/out.mp4", video_encoder="auto",
).get("_vodrip_stall_guard") or {}
assert _guard_probe.get("no_progress_abort_sec") == STALL_GUARD_NO_PROGRESS_SEC
assert _stall_guard_state(dict(_guard_probe, armed=False), 10 ** 6) is None
assert _stall_guard_state(
    dict(_guard_probe, armed=True, last_move_wall=0.0),
    STALL_GUARD_NO_PROGRESS_SEC,
) is not None


def _ydl_download(
    url: str,
    opts: dict,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
) -> None:
    from services.ytdlp_hls import _YtdlpQuietLogger, _silence_stderr

    quiet_opts = dict(opts)
    quiet_opts.setdefault("quiet", True)
    quiet_opts.setdefault("no_warnings", True)
    quiet_opts["logger"] = _YtdlpQuietLogger()

    guard = quiet_opts.get("_vodrip_stall_guard")
    if guard is not None:
        for key, default in (
            ("no_progress_abort_sec", STALL_GUARD_NO_PROGRESS_SEC),
            ("last_bytes", 0.0),
            ("last_move_wall", None),
            ("armed", False),
            ("done", False),
            ("abort", False),
            ("error", None),
        ):
            guard.setdefault(key, default)
    stall_stop = threading.Event()

    def _stall_watchdog() -> None:
        while not stall_stop.wait(STALL_GUARD_CHECK_INTERVAL_SEC):
            if _stall_guard_state(guard, time.monotonic()):
                return

    watchdog_thread = None
    if guard is not None:
        watchdog_thread = threading.Thread(
            target=_stall_watchdog, daemon=True, name="ytdlp-stall-guard",
        )
        watchdog_thread.start()

    with _silence_stderr():
        with ytdlp_guard.guarded_youtube_dl(quiet_opts) as ydl:
            if register_abort:
                register_abort(lambda: getattr(ydl, "cancel_download", lambda: None)())
            try:
                ydl.download([url])
            except Exception as exc:  # noqa: BLE001 - classify, then re-raise
                note_socket_exhaustion(str(exc))
                raise
            finally:
                if guard is not None:
                    guard["done"] = True
                if watchdog_thread is not None:
                    stall_stop.set()
                    watchdog_thread.join(timeout=2)
                _check_pause_cancel(cancel_event, pause_event)

def _download_twitch_clip_sync(
    url: str,
    output_path: str,
    quality: Optional[str],
    crop_start: float,
    crop_end: float,
    progress_hook: Optional[Callable],
    cancel_event: Optional[threading.Event],
    pause_event: Optional[threading.Event],
    register_abort: Optional[Callable[[Callable[[], None]], None]],
    audio_only: bool = False,
    audio_codec: Optional[str] = None,
) -> None:
    """Download a Twitch clip (full or trimmed, video or audio-only) via signed
    progressive MP4 + ffmpeg.

    yt-dlp's ``download_sections`` does not reliably trim or parallelize Twitch
    clip MP4s, so we pick a signed variant from Twitch's GQL API and either
    stream-copy the video window or extract the audio track to MP3.
    """
    from services.twitch_gql_service import get_clip_signed_variants_sync
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe, _run_ffmpeg, _verify_output_file

    variants = get_clip_signed_variants_sync(url)
    if not variants:
        raise RuntimeError("No signed Twitch clip variants found")

    prefer_height = _parse_prefer_height(quality, default=1080)
    variant = _pick_format_by_height(variants, prefer_height)
    signed_url = variant.get("url")
    if not signed_url:
        raise RuntimeError("Selected Twitch clip variant has no URL")

    duration = max(0.1, crop_end - crop_start)
    ffmpeg_exe = _resolve_ffmpeg_exe()
    out_parent = os.path.dirname(os.path.abspath(output_path))
    if out_parent:
        os.makedirs(out_parent, exist_ok=True)

    if progress_hook:
        progress_hook({
            "status": "downloading",
            "percent": 0,
            "phase": "Downloading" if not audio_only else "Encoding",
            "phase_id": _phase_id("Downloading" if not audio_only else "Encoding"),
        })

    cmd = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", str(crop_start),
        "-i", signed_url,
        "-t", str(duration),
    ]
    if audio_only:
        # The caller's codec, not a hardcoded mp3: this path is the whole Twitch
        # clip route, so a fixed encoder here silently overrode the selector.
        from services.audio_format import audio_ffmpeg_args

        cmd += [*audio_ffmpeg_args(audio_codec, output_path), output_path]
    else:
        cmd += ["-c", "copy", "-movflags", "+faststart", output_path]
    _run_ffmpeg(
        cmd,
        cancel_event=cancel_event,
        pause_event=pause_event,
        register_abort=register_abort,
        progress_hook=progress_hook,
        encode_duration=duration,
        progress_from=0.0,
        progress_to=95.0,
        phase="Encoding" if audio_only else "Downloading",
    )
    _verify_output_file(output_path)
    if progress_hook:
        progress_hook({
            "status": "postprocessing",
            "percent": 99,
            "phase": "Finalising",
            "phase_id": _phase_id("Finalising"),
        })
        progress_hook({"status": "finished"})


# One mirror retry per download chain (see the DownloadError branch below).
_mirror_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_mirror_depth", default=0
)


def _wrapped_mirror_error(original: BaseException, mirror: dict, exc: BaseException) -> str:
    """Say WHY the fallback did not save the download.

    MEASURED 2026-11-23: YouTube began answering `@CellbitLives` with its bot
    check ("Faça login para confirmar que você não é um bot") while the Twitch
    wall was still there, and the user was shown the ORIGINAL
    `subscriber-only` line — which reads as "the mirror feature is not wired"
    when in fact the mirror was found, tried, and refused. Keep both facts.
    """
    return (
        f"{original}\n"
        f"Cross-platform fallback: {mirror.get('platform')} "
        f"{mirror.get('video_id')} failed too: {exc}"
    )

# The download manager keeps only the output PATH the worker returns. A `str`
# subclass keeps every existing caller working (`os.path.isfile`, equality)
# while carrying the proof to the caller; the sidecar carries it further to
# `GET /api/downloads` (the queue UI) without touching the manager.
_MIRROR_SIDECAR_SUFFIX = ".mirror.json"


class MirrorDownloadResult(str):
    """Output path plus the mirror evidence and the crop ACTUALLY downloaded."""

    def __new__(cls, path, *, mirrored_from="", mirror_offset_sec=0.0,
                crop_start=None, crop_end=None, mirror_platform="",
                mirror_kind="vod", mirror_dvr_start_sec=0.0):
        obj = super().__new__(cls, str(path))
        obj.mirrored_from = str(mirrored_from or "")
        obj.mirror_offset_sec = float(mirror_offset_sec or 0.0)
        obj.crop_start = crop_start
        obj.crop_end = crop_end
        obj.mirror_platform = str(mirror_platform or "")
        obj.mirror_kind = str(mirror_kind or "vod")
        obj.mirror_dvr_start_sec = float(mirror_dvr_start_sec or 0.0)
        return obj

    def as_dict(self):
        return {
            "mirrored_from": self.mirrored_from,
            "mirror_offset_sec": self.mirror_offset_sec,
            "crop_start": self.crop_start,
            "crop_end": self.crop_end,
            "platform": self.mirror_platform,
            "kind": self.mirror_kind,
            "dvr_start_sec": self.mirror_dvr_start_sec,
        }


def _mirror_result(result, plan: dict, crop_start, crop_end) -> MirrorDownloadResult:
    payload = {
        "mirrored_from": str(plan.get("mirrored_from") or ""),
        "mirror_offset_sec": float(plan.get("offset_sec") or 0.0),
        "crop_start": crop_start,
        "crop_end": crop_end,
        "mirror_platform": str(plan.get("platform") or ""),
        "mirror_kind": str(plan.get("kind") or "vod"),
        "mirror_dvr_start_sec": float(plan.get("dvr_start_sec") or 0.0),
    }
    if isinstance(result, MirrorDownloadResult):
        for key, value in payload.items():
            setattr(result, key, value)
        return result
    return MirrorDownloadResult(result, **payload)


def _mirror_live_download(
    plan: dict, output_path: str, start: Optional[float], end: Optional[float],
    *,
    progress_hook=None,
    cancel_event=None,
) -> str:
    """Capture the corresponding moment from a live mirror's DVR window."""
    from services.live_capture import download_live_stream

    seek = max(0.0, float(start or 0.0))
    duration = None
    if start is not None and end is not None and float(end) > float(start):
        duration = float(end) - float(start)
    return download_live_stream(
        str(plan.get("url") or ""), output_path,
        headers=dict(plan.get("headers") or {}),
        cancel_event=cancel_event or threading.Event(),
        progress_hook=progress_hook,
        dvr_start_sec=seek,
        duration_sec=duration,
    )


def _clear_mirror_sidecar(output_path: str) -> None:
    # The inner (mirror) call must not erase what the outer call will write.
    if _mirror_depth.get():
        return
    try:
        Path(str(output_path) + _MIRROR_SIDECAR_SUFFIX).unlink(missing_ok=True)
    except OSError:
        pass


def _write_mirror_sidecar(output_path: str, result: MirrorDownloadResult) -> None:
    try:
        Path(str(output_path) + _MIRROR_SIDECAR_SUFFIX).write_text(
            json.dumps(result.as_dict(), ensure_ascii=False), encoding="utf-8",
        )
    except OSError:
        logger.debug("mirror download sidecar failed for %s", output_path, exc_info=True)


def _mirror_retry_details(
    *, original: BaseException, platform: str, video_id: Optional[str],
    channel: Optional[str], broadcast_duration: Optional[float],
    source_url: str, crop_start: Optional[float], crop_end: Optional[float],
):
    """Proven mirror + the crop shifted onto ITS timeline. None = keep the wall.

    A window entirely outside the mirror is a typed 'no playable source'
    refusal: downloading the unshifted seconds would be the WRONG MOMENT of a
    real broadcast, which is worse than reporting the wall.
    """
    from services import cross_platform as cp

    plan = cp.mirror_plan_for_source(
        platform=platform, video_id=str(video_id or ""), channel=channel,
        duration_sec=broadcast_duration, source_url=source_url, walled=True,
    )
    if not plan:
        return None
    try:
        offset = float(plan.get("offset_sec") or 0.0)
        mirror_duration = float(plan.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        return None
    shifted_start, shifted_end = crop_start, crop_end
    if shifted_start is not None and shifted_end is not None:
        shifted_start += offset
        shifted_end += offset
        if mirror_duration <= 0 or shifted_end <= 0 or shifted_start >= mirror_duration:
            raise _no_playable_refusal(platform, video_id, original)
        shifted_start = max(0.0, min(shifted_start, mirror_duration))
        shifted_end = max(shifted_start, min(shifted_end, mirror_duration))
        if shifted_end <= shifted_start:
            raise _no_playable_refusal(platform, video_id, original)
    return plan, shifted_start, shifted_end


def _no_playable_refusal(platform: str, video_id: Optional[str], original: BaseException):
    """The same terminal type the source platform uses for a dead VOD."""
    if (platform or "").lower() == "kick":
        from services.kick_api_service import KickVideoUnavailable

        return KickVideoUnavailable(
            f"Kick video unavailable: no playable source on the proved mirror "
            f"for video {video_id}: {original}"
        )
    from services.twitch_gql_service import TwitchVodUnavailable

    return TwitchVodUnavailable(
        f"Twitch VOD {video_id} is unavailable — the proved mirror reports no "
        f"playable source for the requested window: {original}"
    )


def download_video_sync(
    url: str,
    output_path: str,
    quality: Optional[str] = None,
    crop_start: Optional[float] = None,
    crop_end: Optional[float] = None,
    progress_hook: Optional[Callable] = None,
    settings_mgr=None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    register_temp_dir: Optional[Callable[[str], None]] = None,
    video_encoder: Optional[str] = None,
    register_pp_state: Optional[Callable[[dict], None]] = None,
    audio_only: bool = False,
    audio_codec: Optional[str] = None,
    max_rate_bps: Optional[float] = None,
) -> str:
    """Download a video or clip. Called from the download manager's worker thread.

    *max_rate_bps* is an optional byte-rate budget for THIS download's bytes.
    The instant-preview fill names one (a four-second clip needs no more than a
    few MB/s, and its unbounded fetch is what saturated the I: volume);
    a user's own download names nothing and keeps the whole line.
    """
    full_url = build_url(url)
    platform = detect_platform(full_url)
    # The mirror fallback (a subscriber wall on Twitch) needs to know WHICH
    # channel the broadcast belongs to, because the live archive usually lives
    # on a separate YouTube handle (`cellbit` -> `CellbitLives`). Read it from
    # the URL now: by the time the wall is hit the original url string is the
    # only thing still in scope.
    _vod_id: Optional[str] = None
    try:
        from services.cross_platform import broadcast_id_of

        _vod_id = broadcast_id_of(platform.lower(), full_url)
    except Exception:
        _vod_id = None
    _vod_channel: Optional[str] = None
    if platform in ("Twitch", "Kick"):
        try:
            from services.cross_platform import channel_of_broadcast

            _vod_channel = channel_of_broadcast(platform.lower(), full_url)
        except Exception:
            _vod_channel = None

    progress_hook = _wrap_progress_hook(progress_hook, cancel_event, pause_event)
    encoder_setting = normalize_video_encoder_setting(
        video_encoder or (settings_mgr.get().video_encoder if settings_mgr else None),
    )
    resolved_encoder = resolve_video_encoder(encoder_setting)

    cache_dir = _get_cache_dir()
    max_cache_mb = 200
    cookies_file = None
    if settings_mgr is not None:
        max_cache_mb = settings_mgr.get().max_cache_mb
        cookies_file = settings_mgr.get().youtube_cookies_file or None
    max_bytes = max_cache_mb * 1024 * 1024
    cache_dir.mkdir(parents=True, exist_ok=True)
    _prune_cache_dir(cache_dir, max_bytes)

    # Allocate the progress-state dict that the instrumented PP will
    # write to. The manager's progress thread polls it every 250 ms and
    # synthesises a progress event whenever ffmpeg's out_time_ms is
    # newer than the last reported one. We pass the expected duration
    # (in seconds, from the extract step) so the PP can convert
    # out_time_ms to a real 0..1 percent.
    pp_state: dict = {
        "lock": threading.Lock(),
        "duration_us": 0,
        "last_percent": 0.0,
        "last_speed": "",
        "last_eta_seconds": None,
        "last_emit_wall": 0.0,
    }
    # The expected duration is the full VOD/clip length. We re-use the
    # extract step's network call result (yt-dlp would do this anyway
    # before the download, so it's a free call from our perspective).
    expected_duration: Optional[float] = None
    try:
        if platform == "YouTube":
            from services.ytdlp_hls import cached_extract_info, youtube_preview_ytdl_opts

            info = cached_extract_info(
                full_url,
                youtube_preview_ytdl_opts(
                    full_url, cachedir=cache_dir,
                    cookies_file=cookies_file,
                ),
            )
            if info:
                expected_duration = info.get("duration")
        else:
            from services.ytdlp_ffmpeg import _ytdlp_engine_opts
            with ytdlp_guard.guarded_youtube_dl({
                "format": "bestvideo+bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "cachedir": str(cache_dir),
                **_ytdlp_engine_opts(),
            }) as ydl:
                info = ydl.extract_info(full_url, download=False)
            if info:
                expected_duration = info.get("duration")
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RuntimeError):
        expected_duration = None
    except (IndexError, KeyError, AttributeError) as exc:
        # yt-dlp extractors can raise these unwrapped (e.g. TwitchClipsIE's
        # formats[-1] on a clip page with no media variants) — the probe is
        # best-effort metadata; never let it crash the download.
        logger.debug("Duration probe extractor error: %s", exc)
        expected_duration = None
    except yt_dlp.utils.DownloadError as exc:
        logger.debug("YouTube duration probe failed: %s", exc)
        expected_duration = None

    # The FULL broadcast length — before a trim overwrites `expected_duration`
    # with the trim's own length. The mirror search compares whole broadcasts,
    # so handing it a 60 s trim length filtered out the 40 195 s mirror on every
    # trimmed download (measured 2026-11-23: `find_mirror(duration_sec=60.0)`).
    _broadcast_duration = expected_duration
    trim = _normalize_crop_range(crop_start, crop_end)
    if trim:
        expected_duration = trim[1] - trim[0]

    # Twitch clip downloads: yt-dlp's download_sections does not reliably crop
    # or parallelize clip MP4s, so use a signed GQL variant for all Twitch clip
    # downloads (full clip uses 0..duration; audio-only extracts MP3).
    if platform == "Twitch" and is_clip_url(full_url):
        clip_start = trim[0] if trim else 0.0
        if trim:
            clip_end = trim[1]
        elif expected_duration:
            clip_end = expected_duration
        else:
            # Probe failed (broken/empty clip extractor) — resolve the clip's
            # duration via our own GQL path so the yt-dlp-free download below
            # still runs instead of falling into yt-dlp's clip extractor.
            from services.twitch_gql_service import get_clip_info_sync

            try:
                clip_end = float(get_clip_info_sync(full_url).get("duration") or 0)
            except Exception as exc:
                # Both the yt-dlp probe AND our GQL fetch failed — never fall
                # into yt-dlp's clip extractor (empty formats -> IndexError).
                raise RuntimeError(
                    "Twitch clip metadata unavailable — the clip may be removed "
                    "or still processing"
                ) from exc
            if clip_end <= 0:
                # The clip exists on GQL but was never transcoded (duration 0,
                # empty videoQualities) — there is no media to download.
                # Raising keeps direct clip URLs out of yt-dlp's clip
                # extractor, which IndexErrors on the empty formats list.
                raise RuntimeError(
                    "Twitch clip has no media — it was never transcoded. "
                    "Re-create the clip and try again."
                )
        if clip_end > clip_start:
            _download_twitch_clip_sync(
                full_url, output_path, quality, clip_start, clip_end,
                progress_hook=progress_hook,
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                audio_only=audio_only,
                audio_codec=audio_codec,
            )
            return output_path

    opts = _build_ydl_opts(
        full_url, output_path, quality, progress_hook, cachedir=str(cache_dir),
        throttle_kib=int(max_rate_bps / 1024) if max_rate_bps else None,
        temp_folder=settings_mgr.get().temp_folder if settings_mgr is not None else None,
        ffmpeg_path=settings_mgr.get().ffmpeg_path if settings_mgr is not None else None,
        video_encoder=encoder_setting,
        pp_state=pp_state,
        expected_duration=expected_duration,
        audio_only=audio_only,
        audio_codec=audio_codec,
    )
    from services.youtube_session import (
        youtube_session_from_settings,
        ytdlp_extractor_args,
        apply_ytdlp_cookie_opts,
    )
    from services.youtube_innertube import extract_video_id

    yt_session = youtube_session_from_settings(settings_mgr, video_id=extract_video_id(full_url))
    opts["_youtube_session"] = yt_session
    try:
        auto_auth = getattr(settings_mgr.get(), "youtube_auto_auth", True)
    except Exception:
        auto_auth = True
    apply_ytdlp_cookie_opts(
        opts, yt_session, auto_auth=auto_auth, cookies_file=cookies_file,
    )
    # TWITCH NEEDS THE OWNER'S OWN COOKIES TOO.
    #
    # `apply_ytdlp_cookie_opts` only ever wired YouTube (`cookies_file` comes
    # from `settings.youtube_cookies_file`). MEASURED 2026-11-22: every download
    # of cellbit's broadcast died with
    #   DownloadError: [twitch:vod] 2936467645: You must be logged into an
    #   account that has access to this subscriber-only content
    # while the SAME box already held one live Twitch cookie
    # (`GET /api/session/cookies/status` -> twitch count=1, expired 0) and the
    # PREVIEW played that VOD fine (it resolves through the anonymous GQL +
    # Usher path, which is a different lane from yt-dlp's).
    #
    # `cookie_store.pull_netscape` is the one serializer the app already owns;
    # writing it to the download's temp dir keeps the file private to this run
    # and deletes it with the rest of the temp tree.
    if platform == "Twitch" and not opts.get("cookiefile"):
        try:
            from services import cookie_store

            netscape = cookie_store.pull_netscape("twitch")
            # Count REAL rows, not newlines: a single-cookie jar (the normal
            # case — Twitch login is one `auth-token`) is the whole point, and
            # a newline count silently skipped it.
            rows = [
                ln for ln in netscape.splitlines()
                if ln and not ln.startswith("# https") and not ln.startswith("# This")
                and ln != "# Netscape HTTP Cookie File"
            ]
            if rows:
                jar = Path(cache_dir) / f"twitch-cookies-{os.getpid()}.txt"
                jar.write_text(netscape, encoding="utf-8")
                opts["cookiefile"] = str(jar)
                logger.info(
                    "twitch download: using %d stored cookie(s) from the app's store",
                    len(rows),
                )
        except Exception:
            logger.debug("twitch cookie export failed", exc_info=True)
    if platform == "YouTube":
        ext_args = ytdlp_extractor_args(yt_session, auto_auth=auto_auth)
        yt_args = opts.get("extractor_args") or {}
        opts["extractor_args"] = {
            **yt_args,
            **ext_args,
            "youtube": {
                **(yt_args.get("youtube") or {}),
                **ext_args["youtube"],
            },
        }

    if register_abort is not None:
        register_abort(lambda: kill_pp_state_procs(pp_state))

    # The download manager will poll the state dict to synthesise
    # real-time progress events for the postprocess phase. We expose
    # it via the opts dict so the manager can find it without having
    # to know about yt_dlp's internal state.
    opts["_vodrip_pp_state"] = pp_state

    is_hls = (
        platform == "YouTube"
        or (
            platform in ("Twitch", "Kick")
            and not is_clip_url(full_url)
        )
    )
    if platform == "YouTube":
        from services.ytdlp_hls import _youtube_info_use_clip_path, cached_extract_info

        # A TRIMMED YouTube download must NOT use the clip path.
        #
        # MEASURED 2026-11-23: a 60 s window at t=6800 s of an 11 h VOD through
        # the clip path wrote a 262-byte file and "succeeded". Cause: itag 18
        # is a PROGRESSIVE MP4 whose `moov` atom sits at the END of a 2.1 GB
        # file, so a byte window taken from the middle has no index and no
        # stream — `ffmpeg` reports "Output file does not contain any stream".
        # yt-dlp's own `download_sections` drives ffmpeg's HTTP range requests
        # and produced a valid 60 s clip in 11 s for the same window, so the
        # section path is the one that works. Clip path stays for previews and
        # for full downloads, where it does not need a remote seek.
        if crop_start is not None or crop_end is not None:
            is_hls = False
        else:
            try:
                probe = cached_extract_info(full_url, opts)
                is_hls = _youtube_info_use_clip_path(probe)
            except Exception as exc:
                logger.debug("YouTube probe failed, preferring clip path over yt-dlp: %s", exc)
                is_hls = True

    # HLS downloads report their own 0→90% progress while segments are
    # fetched and muxed. The yt-dlp postprocessor poller only applies to
    # the direct yt-dlp download path (non-HLS).
    if register_pp_state is not None and not is_hls:
        pp_state["cancel_event"] = cancel_event
        pp_state["pause_event"] = pause_event
        pp_state["register_abort"] = register_abort
        try:
            register_pp_state(pp_state)
        # survival guarantee for register_pp_state callback — arbitrary callback
        except Exception:
        # best-effort — register_pp_state(pp_state)
            logger.debug("ytdlp_download: swallowed in a best-effort path", exc_info=True)

    if is_hls:
        crop = _normalize_crop_range(crop_start, crop_end)
        if crop is not None:
            start_sec, end_sec = crop
        else:
            # Full VOD download — start at 0, end at known duration.
            # download_hls_media_clip caps end_sec at actual segment length,
            # so a large fallback is safe (ffmpeg stops at EOF anyway).
            start_sec = 0.0
            end_sec = expected_duration if expected_duration and expected_duration > 0 else 1_000_000_000.0
        mp4_faststart = bool(settings_mgr.get().mp4_faststart) if settings_mgr else False
        from services.youtube_diag import log as yt_log
        yt_log.info(
            "download path=hls_clip url=%s trim=%s-%s quality=%s",
            full_url[:100],
            start_sec,
            end_sec,
            quality,
        )
        def _run_hls_clip():
            _download_hls_clip(
                full_url, output_path, start_sec, end_sec, opts,
            progress_hook=progress_hook,
            cancel_event=cancel_event,
            pause_event=pause_event,
            register_abort=register_abort,
            prefer_height=_parse_prefer_height(quality),
            video_encoder=resolved_encoder,
            register_temp_dir=register_temp_dir,
            mp4_faststart=mp4_faststart,
            audio_only=audio_only,
            audio_codec=audio_codec,
            # Instrumentation: name the counter bucket the segment fetches
            # land in. detect_platform already ran for this call, and
            # rl_counter normalizes the label ('YouTube' -> 'youtube').
            # No origin here: download_video_sync is entered from the
            # download-manager worker for both the worker and the
            # on-demand preview, so 'auto' stays the conservative default.
            platform=platform,
                max_rate_bps=max_rate_bps,
            )


        try:
            _run_hls_clip()
        except Exception as exc:
            # THE SAME WALL CAN HIT THIS BRANCH: a Twitch VOD is HLS, so a
            # subscriber wall surfaces here, not in the yt-dlp download above.
            # MEASURED 2026-11-23: `/api/download/video` on cellbit answered
            # `[twitch:vod] ... subscriber-only` straight from this path.
            from services.cross_platform import is_access_wall

            if not is_access_wall(exc) or _mirror_depth.get() > 0:
                raise
            retry = _mirror_retry_details(
                original=exc, platform=platform, video_id=_vod_id,
                channel=_vod_channel, broadcast_duration=_broadcast_duration,
                source_url=full_url, crop_start=crop_start, crop_end=crop_end,
            )
            if retry is None:
                raise
            plan, mirror_start, mirror_end = retry
            logger.warning(
                "HLS download walled on %s; retrying %s from %s (%s) crop %s-%s",
                platform, full_url[:80], plan["platform"], plan["video_id"],
                mirror_start, mirror_end,
            )
            _tok = _mirror_depth.set(_mirror_depth.get() + 1)
            try:
                if str(plan.get("kind") or "") == "live":
                    result = _mirror_live_download(
                        plan, output_path, mirror_start, mirror_end,
                        progress_hook=progress_hook, cancel_event=cancel_event,
                    )
                else:
                    result = download_video_sync(
                        url=plan["url"], output_path=output_path, quality=quality,
                        crop_start=mirror_start, crop_end=mirror_end,
                        progress_hook=progress_hook, settings_mgr=settings_mgr,
                        cancel_event=cancel_event, pause_event=pause_event,
                        register_abort=register_abort,
                        register_temp_dir=register_temp_dir,
                        register_pp_state=register_pp_state,
                        audio_only=audio_only, audio_codec=audio_codec,
                    )
            except Exception as mirror_exc:
                raise RuntimeError(
                    _wrapped_mirror_error(exc, plan, mirror_exc)
                ) from mirror_exc
            finally:
                _mirror_depth.reset(_tok)
            mirrored = _mirror_result(result, plan, mirror_start, mirror_end)
            _write_mirror_sidecar(output_path, mirrored)
            return mirrored

    else:
        crop = _normalize_crop_range(crop_start, crop_end)
        from services.youtube_diag import log as yt_log
        yt_log.info(
            "download path=ytdlp url=%s trim=%s platform=%s",
            full_url[:100],
            crop,
            platform,
        )
        if crop_start is not None or crop_end is not None:
            if crop is None:
                raise ValueError(
                    "Both crop_start and crop_end are required for trimmed downloads"
                )
            # `download_sections` IS A COMMAND-LINE-ONLY OPTION. The Python
            # API ignores it silently: measured 2026-11-23, a 60 s trim of an
            # 11 h VOD downloaded the entire 2 162 468 818-byte file and then
            # reported success. The API key is `download_ranges`, a callable
            # returning {start_time, end_time} dicts — `download_range_func`
            # is yt-dlp's own implementation of exactly that.
            from yt_dlp.utils import download_range_func

            opts["download_ranges"] = download_range_func(
                None, [(crop[0], crop[1])],
            )
        _pp_token = _pp_state_ctx.set(pp_state)
        try:
            _ydl_download(full_url, opts, cancel_event, pause_event, register_abort)
        except yt_dlp.utils.DownloadError as exc:
            # A WALL IS NOT THE END OF THE DOWNLOAD.
            #
            # MEASURED 2026-11-22: every cellbit broadcast died with
            #   [twitch:vod] 2936467645: You must be logged into an account
            #   that has access to this subscriber-only content
            # while the SAME broadcast was public on YouTube (`CellbitLives`,
            # verified by audio fingerprint: chromaprint matched the Twitch clip
            # at 2.59/32 bits, and the YouTube frame at that second is the same
            # graffiti wall the clip shows).
            #
            # So before reporting failure, look for the mirror and try again.
            # Only the WALL class is retried: an ordinary network error keeps
            # its existing retry path, and a mirror of a genuinely broken URL
            # would not help.
            from services.cross_platform import is_access_wall

            if not is_access_wall(exc) or _mirror_depth.get() > 0:
                raise
            retry = _mirror_retry_details(
                original=exc, platform=platform, video_id=_vod_id,
                channel=_vod_channel, broadcast_duration=_broadcast_duration,
                source_url=full_url, crop_start=crop_start, crop_end=crop_end,
            )
            if retry is None:
                raise
            plan, mirror_start, mirror_end = retry
            logger.warning(
                "download walled on %s; retrying %s from %s (%s) crop %s-%s",
                platform, full_url[:80], plan["platform"], plan["video_id"],
                mirror_start, mirror_end,
            )
            # Recurse ONCE with the mirror as the source. The depth guard stops
            # a chain: a mirror that is ALSO walled must fail rather than
            # ping-pong between platforms.
            _tok = _mirror_depth.set(_mirror_depth.get() + 1)
            try:
                if str(plan.get("kind") or "") == "live":
                    result = _mirror_live_download(
                        plan, output_path, mirror_start, mirror_end,
                        progress_hook=progress_hook, cancel_event=cancel_event,
                    )
                else:
                    result = download_video_sync(
                        url=plan["url"],
                        output_path=output_path,
                        quality=quality,
                        crop_start=mirror_start,
                        crop_end=mirror_end,
                        progress_hook=progress_hook,
                        settings_mgr=settings_mgr,
                        cancel_event=cancel_event,
                        pause_event=pause_event,
                        register_abort=register_abort,
                        register_temp_dir=register_temp_dir,
                        register_pp_state=register_pp_state,
                        audio_only=audio_only,
                        audio_codec=audio_codec,
                    )
            except Exception as mirror_exc:
                raise RuntimeError(
                    _wrapped_mirror_error(exc, plan, mirror_exc)
                ) from mirror_exc
            finally:
                _mirror_depth.reset(_tok)
            mirrored = _mirror_result(result, plan, mirror_start, mirror_end)
            _write_mirror_sidecar(output_path, mirrored)
            return mirrored
        finally:
            _pp_state_ctx.reset(_pp_token)

    _verify_output_file(output_path)
    return output_path


def join_download_sync(
    url: str,
    output_path: str,
    quality: Optional[str] = None,
    crop_start: Optional[float] = None,
    crop_end: Optional[float] = None,
    progress_hook: Optional[Callable] = None,
    settings_mgr=None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    register_abort: Optional[Callable[[Callable[[], None]], None]] = None,
    register_temp_dir: Optional[Callable[[str], None]] = None,
    audio_only: bool = False,
    audio_codec: Optional[str] = None,
    **_ignored: Any,
) -> str:
    """Download every segment of a context join and concatenate one file.

    ``url`` is the caller-written JSON plan (the download manager passes the
    queue row's URL through unchanged)::

        {"segments": [{"url": ..., "start_sec": ..., "end_sec": ...}, ...]}

    Each segment goes through the normal ``download_video_sync`` path (yt-dlp
    sections / HLS window, mirror fallback, sidecar transcript) into its own
    temp part; the parts are then joined with ffmpeg's concat demuxer. Stream
    copy is the default because all parts come from the same VOD quality; a
    single re-encode fallback covers mixed sources whose codec parameters make
    ``-c copy`` refuse.
    """
    import shutil
    import tempfile

    spec_path = Path(str(url))
    if not spec_path.is_file():
        raise RuntimeError("join plan file is missing")
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"join plan is unreadable: {exc}") from exc
    segs = [s for s in (spec.get("segments") or []) if isinstance(s, dict) and s.get("url")]
    if not segs:
        raise RuntimeError("join has no segments")

    durations: list[float] = []
    for s in segs:
        try:
            start = float(s.get("start_sec") or 0.0)
            end = float(s.get("end_sec") or 0.0)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"join segment has invalid times: {s!r}") from exc
        if end <= start:
            raise RuntimeError(f"join segment ends before it starts: {s!r}")
        durations.append(end - start)
    total = max(0.1, sum(durations))

    tmpdir = tempfile.mkdtemp(prefix="vodrip-join-")
    if register_temp_dir is not None:
        register_temp_dir(tmpdir)
    parts: list[str] = []
    done = 0.0
    try:
        for i, (seg, dur) in enumerate(zip(segs, durations)):
            _check_pause_cancel(cancel_event, pause_event)
            part = os.path.join(tmpdir, f"part{i:03d}.mp4")
            base_done = done

            def _part_hook(d: dict, _base: float = base_done, _dur: float = dur) -> None:
                if progress_hook is None:
                    return
                try:
                    pct = float(d.get("percent"))
                except (TypeError, ValueError):
                    progress_hook(d)
                    return
                overall = ((_base + _dur * (pct / 100.0)) / total) * 95.0
                progress_hook({
                    **d,
                    "percent": max(0.0, min(95.0, overall)),
                    "phase": d.get("phase") or "Downloading",
                    "phase_id": d.get("phase_id"),
                })

            download_video_sync(
                url=str(seg["url"]),
                output_path=part,
                quality=quality,
                crop_start=float(seg["start_sec"]),
                crop_end=float(seg["end_sec"]),
                progress_hook=_part_hook if progress_hook is not None else None,
                settings_mgr=settings_mgr,
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                register_temp_dir=register_temp_dir,
                audio_only=audio_only,
                audio_codec=audio_codec,
            )
            parts.append(part)
            done += dur
        _check_pause_cancel(cancel_event, pause_event)

        listfile = os.path.join(tmpdir, "concat.txt")
        with open(listfile, "w", encoding="utf-8") as fh:
            for part in parts:
                # ffmpeg's concat demuxer wants forward slashes on Windows and
                # single quotes escaped inside the quoted filename.
                safe = part.replace("\\", "/").replace("'", "'\\''")
                fh.write(f"file '{safe}'\n")

        from services.ytdlp_ffmpeg import _run_ffmpeg

        ffmpeg = _resolve_ffmpeg_exe()
        base = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", listfile,
        ]
        if progress_hook is not None:
            progress_hook({
                "status": "postprocessing", "percent": 95,
                "phase": "Joining", "phase_id": _phase_id("Joining"),
            })
        try:
            _run_ffmpeg(
                base + ["-c", "copy", "-movflags", "+faststart", output_path],
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                progress_hook=progress_hook,
                encode_duration=total,
                progress_from=95.0,
                progress_to=99.0,
                phase="Joining",
            )
            _verify_output_file(output_path)
        except (CancelledError, PausedError):
            raise
        except Exception:
            # Mixed platform sources (Twitch + YouTube) can carry codec
            # parameters that refuse a stream copy. One re-encode is the honest
            # fallback; it costs time but keeps the join usable.
            _check_pause_cancel(cancel_event, pause_event)
            _run_ffmpeg(
                base + [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", output_path,
                ],
                cancel_event=cancel_event,
                pause_event=pause_event,
                register_abort=register_abort,
                progress_hook=progress_hook,
                encode_duration=total,
                progress_from=95.0,
                progress_to=99.0,
                phase="Joining",
            )
            _verify_output_file(output_path)
        if progress_hook is not None:
            progress_hook({"status": "finished"})
        return output_path
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
