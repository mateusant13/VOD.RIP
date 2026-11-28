"""Disk management — per-category usage, one-click cleanups, low-disk status.

Settings > Disk surface. All paths resolve at request time from the same env
knobs the services use (VODRIP_ARCHIVE_DIR, VODRIP_WHISPER_CACHE,
VODRIP_ARCHIVE_DB, APPDATA, LOCALAPPDATA, TEMP), so tests run against scratch
dirs and never touch the real user profile. Handlers are sync ``def`` so the
blocking scandir/rmtree work runs in FastAPI's threadpool.
"""

from __future__ import annotations


import logging

import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from services.disk_detect import (
    biggest_fixed_drive,
    disk_inventory,
    fastest_disk,
    free_space,
)
from services.disk_hygiene import (
    best_model_cache_drive,
    whisper_cache_dir,
)
from services.settings import _get_appdata_dir

logger = logging.getLogger(__name__)

router = APIRouter(tags=["disk"])

FREE_THRESHOLD_BYTES = 5 * 1024**3  # low-disk warning below 5 GB free
DEFAULT_KEEP_COUNT = 5

CLEANABLE = ("archive_vods", "ai_models", "preview_cache", "update_temps")


class CleanupRequest(BaseModel):
    category: str


# --- path resolution (mirrors each service's own env knob) -----------------

def _archive_dir() -> Path:
    override = os.environ.get("VODRIP_ARCHIVE_DIR", "").strip()
    if override:
        return Path(override)
    return _get_appdata_dir() / "archive"


def _whisper_cache_dir() -> Path:
    # Shared resolver (services.disk_hygiene): VODRIP_WHISPER_CACHE env ->
    # settings.whisper_model_cache (the AI-models folder) -> best-ROI drive +
    # VOD.RIP-models -> appdata. Legacy cache-dir models are redirected with
    # a log until the models folder is populated. Name is legacy — this IS
    # the AI-models root (parakeet/embed/PANNs/translate live under it).
    return whisper_cache_dir()


def _db_path() -> Path:
    # Mirrors archive_db._db_path so the usage "Database" row reports the
    # REAL db (data-disk root) instead of the stale app-data copy.
    override = os.environ.get("VODRIP_ARCHIVE_DB", "").strip()
    if override:
        return Path(override)
    from services.disk_hygiene import data_dir

    return data_dir() / "archive.db"


def _bgutil_dir() -> Path:
    # mirrors youtube_pot_service._pot_server_dir (LOCALAPPDATA on
    # Windows, TEMP elsewhere); importing that module drags in yt-dlp deps.
    base = os.environ.get("LOCALAPPDATA")
    if base is None or base == "":
        # `youtube_pot_service._pot_server_dir` uses TEMP where there is no
        # LOCALAPPDATA (a unix box, or a stripped service environment).
        base = os.environ.get("TEMP") or tempfile.gettempdir()
    return Path(base) / "VOD.RIP" / "bgutil-pot"


def _category_paths() -> dict[str, list[Path]]:
    db = _db_path()
    return {
        "archive_vods": [_archive_dir()],
        "ai_models": [_whisper_cache_dir()],
        "db": [db, Path(str(db) + "-wal"), Path(str(db) + "-shm")],
        "logs": [_get_appdata_dir() / "logs", _bgutil_dir() / "pot-server.log"],
        "preview_cache": [_preview_root()],
        "update_temps": [Path(tempfile.gettempdir()) / "VOD.RIP-Updates"],
    }


def _preview_root() -> Path:
    """kd_preview root — routed through the data root (fastest disk) so live
    preview media is fetched from quick storage (see services.preview._state)."""
    from services.preview._state import preview_root

    return preview_root()


# --- sizing ----------------------------------------------------------------

def _dir_size(root: Path) -> int:
    """Recursive scandir sum; no symlink following, errors treated as 0.

    O(n) single pass per request is fine at these sizes; if the
    archive ever grows past ~100k files, cache sizes with an mtime index.
    """
    total = 0
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += _dir_size(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat().st_size
                except OSError:
                    continue
    except OSError:
        logger.debug("disk: swallowed in a best-effort path", exc_info=True)
    return total


def _path_size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return _dir_size(path)
    except OSError:
        logger.debug("disk: swallowed in a best-effort path", exc_info=True)
    return 0


# --- usage cache ------------------------------------------------------------
# MEASURED 2026-11-28 on the owner's tree (`_category_paths()` resolved):
# `/api/disk/usage` walks 8.85 GB of ai_models (726.3 ms) and 1.71 GB of
# kd_preview (440.5 ms) per call — cold 406.9 / warm 571.9 ms for a number the
# Settings panel only needs to be roughly current. A 60 s memo plus an explicit
# invalidation on every cleanup is the cheapest honest answer: file GROWTH in a
# live download does not change any directory mtime, so an mtime index would
# report a stale size in exactly the case the owner watches.
_USAGE_TTL_S = 60.0
# (monotonic stamp, path-set the numbers describe, payload). The path set is
# part of the key: the owner can repoint the AI-models folder or the cache root
# in Settings, and a total for the OLD tree presented as the new one is the
# staleness a TTL alone would admit. Resolution costs ~2 ms warm (measured;
# 4.9 s on the first call while the drive probe runs) against a 403-1197 ms walk.
_usage_cache: "tuple[float, tuple, dict[str, int]] | None" = None
_usage_lock = threading.Lock()


def _invalidate_usage() -> None:
    """Drop the memo so the next `/api/disk/usage` re-walks (called on cleanup)."""
    global _usage_cache
    with _usage_lock:
        _usage_cache = None


# --- deletion helpers ------------------------------------------------------

def _delete_entry(path: Path) -> int:
    """Delete a file or dir tree; returns pre-delete size (0 if gone/failed)."""
    try:
        if path.is_dir() and not path.is_symlink():
            size = _dir_size(path)
            shutil.rmtree(path, ignore_errors=True)
            return size if not path.exists() else 0
        if path.is_file():
            size = path.stat().st_size
            path.unlink()
            return size
    except OSError:
        logger.debug("disk: swallowed in a best-effort path", exc_info=True)
    return 0


def _delete_contents(root: Path) -> int:
    """Delete a dir's entries but keep the root itself (recreatable caches)."""
    freed = 0
    if not root.is_dir():
        return 0
    for entry in root.iterdir():
        freed += _delete_entry(entry)
    return freed


# --- category cleanups -----------------------------------------------------

def _keep_count() -> int:
    try:
        from deps import settings_mgr

        return int(getattr(settings_mgr.get(), "archive_vod_keep_count", DEFAULT_KEEP_COUNT))
    except Exception:
        return DEFAULT_KEEP_COUNT


def _cleanup_archive_vods() -> int:
    """Evict old archive VODs via the shared retention service (DB-driven:
    files are deleted only when their rows exist and are beyond the keep
    count); returns bytes freed (dir-size before/after)."""
    from services.archive_retention import enforce_archive_vod_retention

    root = _archive_dir()
    before = _dir_size(root)
    enforce_archive_vod_retention(keep_count=_keep_count())
    return max(0, before - _dir_size(root))


# --- routes ----------------------------------------------------------------

@router.get("/api/disk/usage")
def disk_usage() -> dict[str, int]:
    """Per-category bytes under the app's data dirs (memoized `_USAGE_TTL_S`).

    The lock serializes the walk: a second caller inside the window either
    reads the fresh memo or waits for the one walk instead of paying its own
    1.2 s of scandir on the same two trees. The memo is keyed on the resolved
    path set, so a repointed cache/models folder is re-measured on the next
    poll rather than reporting the old tree's bytes as the new one's.
    """
    global _usage_cache
    with _usage_lock:
        by_cat = _category_paths()
        key = tuple((cat, tuple(str(p) for p in paths)) for cat, paths in by_cat.items())
        cached = _usage_cache
        if (
            cached is not None
            and cached[1] == key
            and time.monotonic() - cached[0] < _USAGE_TTL_S
        ):
            return dict(cached[2])
        usage: dict[str, int] = {}
        total = 0
        for cat, paths in by_cat.items():
            cat_bytes = sum(_path_size(p) for p in paths)
            usage[cat] = cat_bytes
            total += cat_bytes
        usage["total"] = total
        _usage_cache = (time.monotonic(), key, usage)
        return dict(usage)


@router.get("/api/disks")
def disks() -> dict:
    """Per-drive inventory for the Settings > Storage pickers, plus the
    auto-pick winners: the fastest usable drive (transcripts/chat data), the
    biggest-free-space drive (heavy caches) and the best-ROI drive for the
    AI-models folder (free space AND speed). PowerShell classification is
    cached 60s; probe failures degrade to Unknown ranks."""
    return {
        "drives": disk_inventory(),
        "fastest": fastest_disk(),
        "biggest": biggest_fixed_drive() or "",
        "model_cache": best_model_cache_drive() or "",
    }


@router.get("/api/disk/status")
def disk_status() -> dict:
    """Free space on the data drive + cache location info + VOD retention."""
    free = _free_bytes()
    cache_dir, cache_free = _cache_status()
    return {
        "free_bytes": free,
        "threshold_bytes": FREE_THRESHOLD_BYTES,
        "low": free < FREE_THRESHOLD_BYTES,
        "keep_count": _keep_count(),
        # Effective cache root (settings.cache_dir or the auto biggest-drive
        # pick) and free space on its volume — for the Disk UI cache row.
        "cache_dir": cache_dir,
        "cache_free_bytes": cache_free,
        "biggest_drive": biggest_fixed_drive() or "",
    }


def _cache_status() -> tuple[str, int]:
    from services.settings import cache_root

    root = cache_root()
    if root is None:
        return "", 0
    return str(root), free_space(root)


@router.post("/api/disk/cleanup")
def disk_cleanup(req: CleanupRequest) -> dict[str, int]:
    """One-click cleanup per category. Returns freed_bytes (pre-delete size)."""
    cat = req.category
    if cat == "archive_vods":
        freed = _cleanup_archive_vods()
    elif cat == "ai_models":
        # Explicit user override: empty the AI-models folder (parakeet, embed
        # ONNX, PANNs, SLID weights). The next job/live caption re-downloads
        # what it needs. Deliberate wipe — the old "prune inactive whisper
        # models" guard is gone with the whisper engine (one model family now).
        freed = _delete_contents(_whisper_cache_dir())
    elif cat == "preview_cache":
        freed = _delete_contents(_preview_root())
    elif cat == "update_temps":
        freed = _delete_contents(Path(tempfile.gettempdir()) / "VOD.RIP-Updates")
    else:
        raise HTTPException(status_code=400, detail=f"unsupported category: {cat}")
    _invalidate_usage()
    return {"freed_bytes": freed}


def _free_bytes() -> int:
    """Free bytes on the drive holding the app data dir (climb to an
    existing ancestor so scratch APPDATA paths that don't exist yet work)."""
    path = _get_appdata_dir()
    while not path.exists():
        parent = path.parent
        if parent == path:
            break
        path = parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0
