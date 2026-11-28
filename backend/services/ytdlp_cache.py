"""
Cache directory management for yt-dlp — manages the `.cache/KickDownloader/yt-dlp-cache` directory.
"""
import logging
import os
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def _get_cache_dir() -> Path:
    """Return the dedicated yt-dlp cache directory for this application.

    Routed through the cache root (cache_dir setting -> biggest fixed drive)
    when one exists, else the historical `~/.cache/KickDownloader`. If the
    resolved path can't be created (e.g. the home dir is a UNC share the OS
    won't create child directories on, or has illegal characters in it), fall
    back to the system temp dir. This is the most common cause of `[Errno 22]
    Invalid argument` users see when fetching a VOD.
    """
    from services.settings import cache_root

    root = cache_root()
    if root is not None:
        target = root / "yt-dlp-cache"
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            logger.debug("ytdlp_cache: swallowed in a best-effort path", exc_info=True)
    base = Path.home() / ".cache" / "KickDownloader"
    try:
        base.mkdir(parents=True, exist_ok=True)
        return base / "yt-dlp-cache"
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "KickDownloader" / "yt-dlp-cache"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

# The size walk runs on the metadata prelude's critical path, so it must not
# stat an unbounded tree. yt-dlp stores MiB-scale fragments: a cache that fits
# in `max_bytes` cannot plausibly hold more than one accountable file per MiB.
_MIN_WALK_ENTRY_BYTES = 1024 * 1024

def _prune_cache_dir(cache_dir: Path, max_bytes: int) -> None:
    """Remove oldest entries from *cache_dir* until its size is <= *max_bytes*."""
    if not cache_dir.is_dir():
        return

    entries = []
    for entry in cache_dir.iterdir():
        try:
            atime = entry.stat().st_atime
        except OSError:
            continue
        if entry.is_file():
            size = entry.stat().st_size
        elif entry.is_dir():
            size = _dir_size(entry, max_bytes)
        else:
            continue
        entries.append((atime, entry, size))

    entries.sort(key=lambda t: t[0])

    current_size = sum(size for _, _, size in entries)
    while entries and current_size > max_bytes:
        atime, oldest, oldest_size = entries.pop(0)
        try:
            if oldest.is_dir():
                shutil.rmtree(oldest)
            else:
                oldest.unlink()
            current_size -= oldest_size
        except OSError:
            logger.debug("ytdlp_cache: swallowed in a best-effort path", exc_info=True)

def _dir_size(path: Path, max_bytes: int) -> int:
    """Sum file sizes under *path*, stat-ing at most `max_bytes / 1 MiB` files.

    Truncation is explicit: hitting the cap returns ``max_bytes + 1``
    ("unknown, but over the ceiling"), so pruning still evicts the directory
    instead of silently crediting it with zero bytes. An implausible tree of
    more than `walk_cap` sub-MiB files is over-pruned, never left over budget.
    """
    walk_cap = max(1, max_bytes // _MIN_WALK_ENTRY_BYTES)
    total = 0
    walked = 0
    try:
        for root, _dirs, files in os.walk(path):
            for fname in files:
                if walked >= walk_cap:
                    logger.warning(
                        "ytdlp_cache: size walk truncated after %d entries in %s",
                        walk_cap, path,
                    )
                    return max_bytes + 1
                fpath = Path(root) / fname
                walked += 1
                try:
                    total += fpath.stat().st_size
                except OSError:
                    logger.debug("ytdlp_cache: swallowed in a best-effort path", exc_info=True)
    except OSError:
        logger.debug("ytdlp_cache: swallowed in a best-effort path", exc_info=True)
    return total
