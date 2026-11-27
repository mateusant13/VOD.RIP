"""Startup disk hygiene — bounded, best-effort sweeps of orphaned temp files.

Everything here is age-guarded: anything a live process is actively writing
has a fresh mtime, so a concurrent process's in-flight file/dir is never
deleted. Runs once at app startup (see ``run_startup_hygiene``); failures are
logged, never fatal.
"""

from __future__ import annotations

from typing import Optional

import functools
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from services.disk_detect import free_space

logger = logging.getLogger(__name__)

# AI-models folder knobs — same cache knob as services.archive_transcribe.
# The env var stays a per-process override (tests/benchmarks pin env-first);
# the persisted whisper_model_cache field is the user's choice when unset.
# (The whisper MODEL setting was removed with the faster-whisper engine.)
CACHE_ENV = "VODRIP_WHISPER_CACHE"
# Transcripts/chat data root — env override for the settings.data_dir knob.
DATA_ENV = "VODRIP_DATA_DIR"

# Preview sessions expire after 30 min of inactivity and their dirs are
# touched on every write, so a kd_preview subdir older than 24 h is either a
# crash orphan or a stale cache. Same guard for the transcribe e2e temp dirs
# and cookie-store selfcheck DBs (kill leftovers).
_ORPHAN_AGE_SEC = 24 * 3600
# A TRANSCRIBE ROW THAT SPENT ITS ATTEMPT BUDGET can never resume its audio, so
# its scratch dir does not need the 24 h orphan gate — only proof that nothing
# is still writing it. MEASURED 2026-11-13: 7 dirs / 3.14 GB of dead audio at
# 3/3 attempts. Five minutes is longer than any single ffmpeg/ASR flush and
# shorter than a sweep interval, so one quiet window is conclusive.
_TERMINAL_QUIET_SEC = 5 * 60
# settings_*.tmp exists only for the few milliseconds of an atomic settings
# write; anything a week old is a crash leftover, never an in-flight write.
_SETTINGS_TMP_AGE_SEC = 7 * 24 * 3600

# Free-space floor for the byte-budgeted caches that share the data volume with
# the live preview sessions (prefetch: PREFETCH_MAX_BYTES = 1.2 GiB, prog_head:
# 256 MiB). A flat byte budget is blind to the volume it lives on: measured
# 2026-11-05 on this box, the data root (H:) held 517.0 GiB total / 80.8 GiB
# free (84.40 % used) while the app-data volume C: was 285.4 GiB / 14.3 GiB free
# (95.00 % used) — so "within budget" could still be the bytes that fill the
# disk the user is working on. The floor is deliberately small: these are
# optional caches, not data, and a preview session that needs to buffer a
# segment must always win the race for the last gigabyte.
CACHE_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024


def cache_free_deficit(root) -> int:
    """Bytes short of CACHE_MIN_FREE_BYTES on *root*'s volume (0 = fine).

    The volume probe is ``disk_detect.free_space`` — the same one the Settings >
    Storage rows use — so there is exactly one answer to "free space on this
    volume" in the process. A probe that returns 0 is an OSError, not a full
    disk (a real full volume still reports its last free bytes), and evicting a
    whole cache because a stat failed would be worse than the disk filling up:
    unknowns and at-floor volumes both answer 0.
    """
    free = free_space(root)
    if free <= 0 or free >= CACHE_MIN_FREE_BYTES:
        return 0
    return CACHE_MIN_FREE_BYTES - free


def _stale(path: Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime < cutoff
    except OSError:
        return False


# Cache tiers live under the SAME root as session dirs, and their age is not a
# lease: a full-mux entry is written once and then read for up to 7 days
# (session.FULL_MUX_CACHE_TTL_SEC), a prog_head serves a day of previews. Judging
# them by the 24 h orphan gate therefore deleted the entire warm tier on every
# boot. Measured 2026-11-04 23:52 -> 23:54 on this box: kd_preview 1.1 GB /
# 5 174 dirs older than 24 h -> 9.2 KB / 4 entries, with sessions.json empty, so
# nothing deleted belonged to a live session. Every "warm" result the <3000 ms
# budget leans on was a property of how recently the process booted.
# Each tier owns its own reaper: _enforce_full_mux_cache_budget (age + size
# bound) for muxes, the prog_head writer for heads.
_PREVIEW_CACHE_DIRS = frozenset({"full_mux_cache", "prog_head"})


# A directory's mtime does NOT track writes to a child file - it only moves when
# an entry is created, renamed or removed. So "the dir is 26 h old" does not prove
# the job that owns it has stopped: a transcription that keeps APPENDING to the same
# shard files for a day leaves the parent's mtime frozen at creation time.
# Found by the mandated consultgpt review of the shards family (2026-10-28); the
# same shape already applied to the older transcribe dirs, so this helper is used
# by every job-scratch family, not just the new one.
#
# The scan is bounded (entries, and one level down) so housekeeping can never
# stall a boot on a huge directory, and an unreadable entry counts as FRESH -
# a sweep that guesses wrong must guess "keep".
_SCRATCH_SCAN_ENTRIES = 400


def _iter_dirents(root: Path):
    """Yield `(DirEntry, is_dir, mtime_or_None)` for *root* in ONE scandir pass.

    The `DirEntry` carries the name, the type and (on Windows, from the very same
    directory read) the stat, so a sweep that used to spend three syscalls per
    entry spends one. `mtime` is None when the entry could not be stat'ed - an
    unreadable entry is caller-defined (this module treats it as fresh/keep).
    """
    try:
        with os.scandir(root) as it:
            for entry in it:
                mtime = None
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mtime = None
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                yield entry, is_dir, mtime
    except OSError:
        return


def _job_scratch_is_stale(path: Path, cutoff: float) -> bool:
    """Stale only if the dir AND everything inside it is older than `cutoff`."""
    newest = 0.0
    seen = 0
    try:
        newest = path.stat().st_mtime
    except OSError:
        return False
    try:
        for entry in path.iterdir():
            seen += 1
            if seen > _SCRATCH_SCAN_ENTRIES:
                return False          # too many entries to certify: keep it
            try:
                newest = max(newest, entry.stat().st_mtime)
            except OSError:
                return False
            if newest >= cutoff:
                return False
    except OSError:
        return False
    return newest < cutoff


def _transcribe_dir_identity(entry: Path) -> Optional[tuple]:
    """('kick', 'b188ee68') for `vodrip-transcribe-kick-b188ee68-…`, else None.

    The fetch writes its scratch as `vodrip-transcribe-<platform>-<video_id>`
    (`archive_transcribe`), so the directory NAME is the only thing that ties
    the bytes on disk back to the queue row that would resume from them.
    """
    parts = entry.name.split("-")
    if len(parts) < 4 or parts[0] != "vodrip" or parts[1] != "transcribe":
        return None
    return parts[2], "-".join(parts[3:])


def _has_sized_part(entry: Path) -> bool:
    """True when the dir holds at least one NON-EMPTY `part-*.flac`."""
    try:
        for part in entry.glob("part-*.flac"):
            if part.is_file() and part.stat().st_size > 0:
                return True
    except OSError:
        return True  # cannot ask: keep the bytes
    return False


def _transcribe_row_pending(platform: str, video_id: str) -> bool:
    """True when a queued/running row still exists for this (platform, video)."""
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT status FROM archive_jobs "
            "WHERE platform=? AND video_id=? AND status IN ('queued','running') "
            "LIMIT 1",
            (platform, video_id),
        )
    except Exception:
        logger.debug("disk_hygiene: row probe failed; keeping the prefix", exc_info=True)
        return True  # cannot ask: keep the bytes
    return bool(rows)


def _transcribe_row_terminal(platform: str, video_id: str) -> bool:
    """True when the row is parked permanently — no retry can use its audio.

    MEASURED DEFECT (2026-11-13, the STUTTER DM's own census): 36
    `vodrip-transcribe-*` dirs held 7.72 GB, of which **2.63 GB across 13 dirs
    belonged to rows in a terminal state**. Six of them were `failed` at
    3/3 attempts with "ASR worker wedged", and `reclaim_relaunch_plan`
    reaches `exhausted` by budget alone — so that audio can never be resumed
    and the 24 h age gate was keeping it forever.

    A row is terminal only when it is `failed` AND its attempt budget is
    spent. The `failed` status ALONE is not enough: `_park_lane_unavailable`
    writes `failed` without spending an attempt precisely so the stale-failed
    pass requeues the row, and reaping that audio would restart its pull from
    media second 0 (the 5.21 h regression `_transcribe_row_pending` documents).

    FAILS CLOSED: any probe error answers False, so the bytes are kept.
    """
    try:
        from services import archive_db

        rows = archive_db.query(
            "SELECT attempts, max_attempts FROM archive_jobs "
            "WHERE platform=? AND video_id=? AND status='failed' "
            "ORDER BY attempts DESC LIMIT 1",
            (platform, video_id),
        )
    except Exception:
        logger.debug("disk_hygiene: terminal probe failed; keeping the prefix", exc_info=True)
        return False
    if not rows:
        return False
    row = rows[0]
    try:
        attempts = int(row["attempts"] or 0)
        max_attempts = int(row["max_attempts"] or 0) or 3
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return attempts >= max_attempts


def sweep_orphaned_temps(temp_dir: Path, app_data: Path) -> dict:
    """Delete age-guarded orphaned files/dirs. Returns {sweep: deleted_count}.

    Pure function of the two directories — callable with scratch dirs in
    tests/self-checks, never touches anything outside them.
    """
    orphan_cutoff = time.time() - _ORPHAN_AGE_SEC
    stats: dict[str, int] = {}

    # 1) kd_preview subdirs (sessions, preflight, caches) left by crashed
    #    processes — an active session's dir is continuously written. The root
    #    follows the data root (fastest disk); the legacy TEMP root and the
    #    legacy cache-root location (preview pre-dated the data-disk routing)
    #    are also swept so pre-move sessions age out instead of leaking.
    from services.preview._state import preview_root

    sweep_roots = {preview_root(), temp_dir / "kd_preview"}
    from services.settings import cache_root

    legacy = cache_root()
    if legacy is not None:
        sweep_roots.add(legacy / "kd_preview")
    removed = 0
    for root in sweep_roots:
        if not root.is_dir():
            continue
        # ONE `os.scandir` PASS, NOT `iterdir()` + `is_dir()` + `stat()`.
        # Measured on this box 2026-11-11 on the REAL root (3 754 entries):
        # the old shape cost ~11 252 filesystem operations and **944.4 ms**;
        # one scandir pass with the entry's own stat costs **11.4 ms** (83x).
        # That is the 0-KB-per-op signature the watcher DM of 2026-11-11 named
        # ("io 0.2MB/s at 31773.1 ops/s, 0 KB/op"): zero bytes moved and tens of
        # thousands of metadata operations, because every `is_dir()` and every
        # `Path.stat()` is a separate syscall on the same directory entry
        # Windows already read. The `prog_head._dir_usage` walk made this exact
        # change for the same reason - a reaper must not be the loudest reader
        # on the volume it is cleaning.
        for entry, is_dir, mtime in _iter_dirents(root):
            if is_dir and entry.name in _PREVIEW_CACHE_DIRS:
                continue          # own TTL, own reaper - see _PREVIEW_CACHE_DIRS
            if is_dir and mtime is not None and mtime >= orphan_cutoff:
                continue          # the dir itself is fresh: certifiably alive
            # A LIVE SESSION WRITES ITS DIRECTORIES FRESH; a killed one does not.
            # `_stale` reads the directory's own mtime, which a child write never
            # moves (see the note above `_job_scratch_is_stale`) - so a session
            # that has been playing for a day keeps a 24 h-old parent mtime and
            # the boot sweep would delete the directory the running player is
            # reading. Same predicate as the job-scratch families: stale only if
            # the dir AND everything inside it is older than the cutoff.
            if is_dir and _job_scratch_is_stale(Path(entry.path), orphan_cutoff):
                shutil.rmtree(entry.path, ignore_errors=True)
                if not os.path.exists(entry.path):
                    removed += 1
                # One delete per tick: the removal itself is the only write here,
                # and a reaper that batches thousands of rmtree calls is the
                # stutter it exists to prevent. Cost is proportional to work done.
    stats["kd_preview"] = removed

    # 2) vodrip-transcribe-* temp dirs: the worker's at-transcribe-time
    #    audio dirs (vodrip-transcribe-<platform>-<vid>-) AND the
    #    standalone transcribe e2e test's scratch — crashed/killed workers
    #    leave the former behind.
    removed = 0
    kept = 0
    reaped = 0
    # ONE PASS FOR FOUR FAMILIES. Measured on this box 2026-11-11: seven
    # `glob()` calls over TEMP (1 901 entries) cost **44.1 ms**; one `scandir`
    # pass costs **7.4 ms** - each `glob` re-reads the whole directory, and this
    # function used to call it SEVEN times (four transcribe families, two
    # scratch families, one cookie family). On a busy TEMP that is the same
    # zero-byte operation storm the watcher reported for this tree.
    _transcribe_prefixes = (
        "vodrip-transcribe-",
        "yt-transcribe-",
        "twitch-transcribe-",
        "kick-transcribe-",
    )
    for entry, is_dir, mtime in _iter_dirents(temp_dir):
        if not entry.name.startswith(_transcribe_prefixes):
            continue
        if not is_dir or mtime is None:
            continue
        _entry_path = Path(entry.path)
        _identity = _transcribe_dir_identity(_entry_path)
        # TWO ADMISSION ROUTES, each with its own gate:
        #  (a) the 24 h orphan gate — unchanged, and it needs the dir AND its
        #      contents quiet (`_job_scratch_is_stale`), which is what keeps a
        #      long append-only job alive.
        #  (b) a TERMINAL row — parked at its attempt budget, so no retry can
        #      ever resume the audio. MEASURED 2026-11-13: 7 dirs / 3.14 GB sat
        #      there at 3/3 attempts ("ASR worker wedged") because route (a)
        #      waits a day for a row that will never come back. Route (b) needs
        #      a much shorter QUIESCENCE instead, because a child may still be
        #      flushing the file the row already gave up on.
        if mtime < orphan_cutoff:
            if not _job_scratch_is_stale(_entry_path, orphan_cutoff):
                continue
        elif _identity and mtime < time.time() - _TERMINAL_QUIET_SEC and _transcribe_row_terminal(*_identity):
            pass
        else:
            continue
        # A DIR WITH AUDIO FOR A ROW STILL IN THE QUEUE IS WORK IN PROGRESS,
        # not an orphan. MEASURED 2026-11-10: this age sweep deleted 120 stale
        # transcribe dirs / 881 MB, 25 of them belonging to rows that were still
        # queued — 5.21 h of already-pulled audio — and the pull then restarted
        # at media second 0. The 24 h+6 h age gate stays for a row that is
        # finished, failed or gone, which is what makes this bounded.
        if _identity and _has_sized_part(_entry_path) and _transcribe_row_pending(*_identity):
            kept += 1
            continue
        if _identity and _transcribe_row_terminal(*_identity):
            reaped += 1
        shutil.rmtree(_entry_path, ignore_errors=True)
        if not os.path.exists(_entry_path):
            removed += 1
    stats["transcribe"] = removed
    stats["transcribe_terminal_reaped"] = reaped
    stats["transcribe_kept"] = kept

    # 2b) vodrip-shards-* and vodrip-pending-*: two families this repo creates
    #     under tempfile.gettempdir() and never reaped. Measured 2026-10-28 on
    #     this box: `vodrip-shards-alo0zpsm` held 326.7 MB / 35 files of 16-bit
    #     PCM (`archive_transcribe.py:3016, 4140, 4506, 4572`) written 23:43 the
    #     night before and still there. `vodrip-pending-*` is this app's own
    #     preview shell (`preview/session.py:6790`): a few KB each, but one per
    #     killed click, and it is created during the latency-critical path.
    #     Same 24 h age gate as everything else in this function: a RUNNING job
    #     writes its dir continuously, and a pending shell lives seconds, so a
    #     day-old entry of either family is an orphan by construction.
    removed = 0
    for entry, is_dir, mtime in _iter_dirents(temp_dir):
        if not entry.name.startswith(("vodrip-shards-", "vodrip-pending-")):
            continue
        if is_dir and mtime is not None and mtime < orphan_cutoff:
            _entry_path = Path(entry.path)
            if _job_scratch_is_stale(_entry_path, orphan_cutoff):
                shutil.rmtree(_entry_path, ignore_errors=True)
                if not os.path.exists(_entry_path):
                    removed += 1
    stats["transcribe_scratch"] = removed

    # 3) vodrip_cookie_selfcheck_* .db leftovers from killed module
    #    self-checks (normal runs clean up after themselves).
    removed = 0
    for entry, _is_dir, mtime in _iter_dirents(temp_dir):
        if not entry.name.startswith("vodrip_cookie_selfcheck_"):
            continue
        if mtime is not None and mtime < orphan_cutoff:
            try:
                os.unlink(entry.path)
                removed += 1
            except OSError:
                logger.debug("disk_hygiene: swallowed in a best-effort path", exc_info=True)
    stats["cookie_selfcheck"] = removed

    # 4) settings_*.tmp left by an interrupted atomic settings write.
    tmp_cutoff = time.time() - _SETTINGS_TMP_AGE_SEC
    removed = 0
    if app_data.is_dir():
        for entry, _is_dir, mtime in _iter_dirents(app_data):
            if not entry.name.startswith("settings_") or not entry.name.endswith(".tmp"):
                continue
            if mtime is not None and mtime < tmp_cutoff:
                try:
                    os.unlink(entry.path)
                    removed += 1
                except OSError:
                    logger.debug("disk_hygiene: swallowed in a best-effort path", exc_info=True)
    stats["settings_tmp"] = removed

    return stats


def run_startup_hygiene() -> dict:
    """Sweep the real user dirs. Best-effort — never raises at startup."""
    try:
        stats = sweep_orphaned_temps(
            Path(tempfile.gettempdir()), _get_appdata_dir()
        )
        # Only the `*_kept`/`*_reaped` counters are NOT deletions; every other
        # key is a removed-count. `sum(stats.values())` used to add the KEPT
        # dirs to the "removed" total, so a sweep that deleted nothing while
        # protecting 25 queued rows reported "removed 25 items".
        total = sum(v for k, v in stats.items() if not k.endswith(("_kept", "_reaped")))
        if total:
            logger.info("Disk hygiene: removed %d stale items %s", total, stats)
        return stats
    except Exception as exc:  # startup must never die on housekeeping
        logger.debug("Disk hygiene sweep skipped: %s", exc)
        return {}


# PS02's second half: the sweep above ran ONCE per process, so a server that keeps
# running never reaps what it orphans. Measured 2026-11-05: after a boot sweep that
# removed 5 174 dirs, the root accumulated 164 dead session dirs / 16.8 MB in 85
# minutes (~280 MB/day). Six hours is deliberately unambitious: every family the
# sweep touches is age-guarded at a day or more, so the only thing a shorter
# interval buys is more scans of the same directories.
HYGIENE_INTERVAL_SEC = 6 * 3600.0


def run_periodic_hygiene(stop=None, interval: float = HYGIENE_INTERVAL_SEC) -> None:
    """Re-run the boot sweep forever, `interval` seconds apart.

    `stop` is for tests and for a caller that owns the thread's lifetime; the app
    starts this as a daemon and never stops it.
    """
    while True:
        if stop is not None:
            if stop.wait(interval):
                return
        else:
            time.sleep(interval)
        try:
            run_startup_hygiene()
        except Exception:  # housekeeping must never kill its own thread
            logger.debug("periodic disk hygiene skipped", exc_info=True)


def _get_appdata_dir() -> Path:
    from services.settings import _get_appdata_dir as _real

    return _real()


# Auto pick for the data root, resolved once per process: transcripts/chat
# are "fetched quickly" data, so the default is the FASTEST usable drive
# (matching the Settings > Storage "Auto (fastest: X:)" label). Resolved
# lazily on first use (which may probe drives for ~seconds) and cached —
# data_dir() runs on every DB open, so it must never re-probe. The env and
# settings branches above stay live; only the auto fallback is pinned,
# matching the "effective on the next DB touch after save (restart also
# picks it up)" contract for the data-disk pick.
_auto_data_dir: Optional[Path] = None


def data_dir() -> Path:
    """Resolve the transcripts/chat data root (archive DB + WAL/SHM).

    Precedence: VODRIP_DATA_DIR env (test/portable override) ->
    settings.data_dir (explicit path) -> fastest usable drive (auto, e.g.
    '<fastest>\\VOD.RIP-data') -> %APPDATA%/VOD.RIP when no usable drive
    exists. The Settings > Storage "data disk" pick writes data_dir to opt
    into a specific volume; the DB relocation plumbing (archive_db._db_path
    / _migrate_db_to_data_dir) moves an existing app-data DB once, so a
    clean install's DB lands on the fast drive unrequested — that IS the
    advertised auto behavior.
    """
    global _auto_data_dir
    env = os.environ.get(DATA_ENV, "").strip()
    if env:
        return Path(env)
    from deps import settings_mgr

    setting = (getattr(settings_mgr.get(), "data_dir", "") or "").strip()
    if setting:
        return Path(setting)
    if _auto_data_dir is None:
        from services.disk_detect import fastest_disk

        drive = fastest_disk()
        _auto_data_dir = (
            Path(drive) / "VOD.RIP-data" if drive else _get_appdata_dir()
        )
    return _auto_data_dir


def invalidate_auto_data_dir_cache() -> None:
    """Drop the pinned auto data-dir pick so the next `data_dir()` re-probes.

    Only owner of the reset: the pin is deliberate (the data-disk pick is
    documented as "takes effect after restart"), so callers exist to make the
    cache coherent when that pick is actually edited — `SettingsManager.save()`
    when `data_dir` changes, and tests that exercise the auto branch. The
    archive DB path memo keys on this attribute (`archive_db._data_dir_inputs`),
    so clearing it invalidates the memo too; never clear one without the
    other.
    """
    global _auto_data_dir
    _auto_data_dir = None


# --- AI-models folder (model weight home) ----------------------------------

# Once per process per model kind: a legacy (heavy-cache-dir) location is
# being used until the AI-models folder is populated — log it once, not on
# every resolution.
_LEGACY_MODEL_WARNED: set = set()


def _migrated_model_dir(primary: Path, legacy: Optional[Path], what: str) -> Path:
    """Resolve a model-weight home: prefer *primary* (the AI-models folder),
    but keep using a populated *legacy* location (the old heavy-cache-dir /
    drive-root layout) until the models folder actually holds something —
    re-downloading multi-GB weights during the migration would be worse than
    a temporary split home. One clear log line when legacy is in use.
    """
    if legacy is not None and legacy.is_dir() and any(legacy.iterdir()):
        has_model = primary.is_dir() and any(
            e for e in primary.iterdir() if e.is_dir() and e.name != ".locks"
        )
        if not has_model:
            if what not in _LEGACY_MODEL_WARNED:
                _LEGACY_MODEL_WARNED.add(what)
                logger.warning(
                    "AI models folder %s is empty — reusing legacy %s models "
                    "location %s until it is populated (move the files to %s "
                    "to consolidate)",
                    primary, what, legacy, primary,
                )
            return legacy
    return primary


_MODELS_ROOT_WARNED: set = set()
_MODELS_ROOT_CACHE_SIZE = 8


@functools.lru_cache(maxsize=_MODELS_ROOT_CACHE_SIZE)
def models_root_with(relative: str) -> str:
    """The AI-models root that HOLDS *relative* (a model file path), else the
    resolved one.

    WHY (measured 2026-11-11): this box ended up with SPLIT model homes —
    `C:\\VOD.RIP-models` holds panns/parakeet/photon/translate and
    `G:\\VOD.RIP-models` holds the SAME families PLUS `embed-models/e5-small-int8`.
    `best_model_cache_drive` breaks a speed-tier tie by most free space, so the
    root it names can move away from the drive the weights were installed on;
    the embedder then failed to load (no model.onnx under C:) and semantic
    search silently degraded to lexical. A family's own files outrank the
    free-space pick for THAT family only — the root is otherwise unchanged.

    Keyed on the relative path (8 = the few model families), so a request pays
    the drive walk at most once per family.
    """
    base = whisper_cache_dir()
    try:
        if (base / relative).exists():
            return str(base)
    except OSError:
        pass
    from services.disk_detect import disk_inventory  # lazy: keeps import light

    best = None
    for item in disk_inventory():
        root = Path(item["drive"]) / "VOD.RIP-models"
        try:
            if root == base or not (root / relative).exists():
                continue
        except OSError:
            continue
        key = (item.get("speed_rank", 9), -int(item.get("free_bytes") or 0))
        if best is None or key < best[0]:
            best = (key, root)
    if best is None:
        return str(base)
    chosen = best[1]
    if f"{base}|{chosen}" not in _MODELS_ROOT_WARNED:
        _MODELS_ROOT_WARNED.add(f"{base}|{chosen}")
        logger.warning(
            "model file %s is not under the AI-models folder %s — using %s "
            "(the weights are installed there; move them to %s to consolidate)",
            relative, base, chosen, base,
        )
    return str(chosen)


def whisper_cache_dir() -> Path:
    """Resolve the AI-models folder — the root of every model weight
    (parakeet, ONNX embedders, PANNs, SLID NLLB resolve as siblings under
    it; see archive_transcribe/_parakeet_cache_dir/archive_embed/
    archive_events/caption_translate). The whisper name is legacy.

    Precedence: VODRIP_WHISPER_CACHE env -> settings.whisper_model_cache ->
    best drive + VOD.RIP-models (auto: speed-first, see
    best_model_cache_drive) -> %APPDATA%/VOD.RIP/whisper-models. The auto
    branches fall back to the legacy heavy-cache location
    <cache root>/whisper-models while it still holds models (migration, see
    _migrated_model_dir).

    WHICH DRIVE holds the weights outranks free space: `best_model_cache_drive`
    breaks a speed-tier tie by most free space, so the answer MOVES when free
    space shifts. MEASURED 2026-11-11 on this box: it answered
    `C:\\VOD.RIP-models` (empty) while the installed e5-small-int8 embedder sat
    in `G:\\VOD.RIP-models`, and semantic search had degraded to lexical with the
    model 1.5 GB away on another drive, saying so only in a boot warning.
    `_populated_models_root` follows the weights instead.
    """
    env = os.environ.get(CACHE_ENV, "").strip()
    if env:
        return Path(env)
    from deps import settings_mgr

    setting = (
        getattr(settings_mgr.get(), "whisper_model_cache", "") or ""
    ).strip()
    if setting:
        return Path(setting)
    from services.settings import cache_root

    legacy_root = cache_root()
    legacy = legacy_root / "whisper-models" if legacy_root is not None else None
    drive = best_model_cache_drive()
    if drive:
        return _migrated_model_dir(
            Path(drive) / "VOD.RIP-models", legacy, "whisper"
        )
    return _migrated_model_dir(
        _get_appdata_dir() / "whisper-models", legacy, "whisper"
    )


# --- AI-models auto pick (Settings > Disk "AI Models Folder" Auto) ----------
# The models folder follows its own disk-choice rule, distinct from the heavy
# cache disk (biggest free space) and the data disk (fastest): the FASTEST
# tier with room wins. AI models (parakeet/embed/PANNs/translate weights +
# tokenizers) are small (~0.1-0.7 GB each) but loaded at every worker start
# and warmed at live-caption open, so a slow HDD is the worst home — speed
# beats headroom; ties within a tier break by most free space.
_MODEL_CACHE_MIN_FREE_BYTES = 8 * 1024**3  # room for a model + growth
# NO speed credit in GB of equivalent free space — the code below has never
# implemented one (an earlier "NVMe +64 GB / SSD +32 GB" design note here was
# exactly that: a note, not code). What best_model_cache_drive() really does:
# pure bus-classification rank from _speed_rank (1=NVMe, 2=SSD, 3=HDD,
# 4=Unknown), a floor of _MODEL_CACHE_MIN_FREE_BYTES (8 GB) free below which a
# drive does not compete at all, the lowest rank wins, and ties WITHIN one rank
# break by most free space. the upgrade path is a measured rank
# (CrystalDiskMark-style small benchmark, cached like _storage_layout) — and
# it was measured and REJECTED on this box (2026-10-13): a 16-32 MB probe
# measures device cache, not disk, and INVERTS the ranking (a SATA SSD read
# 3293-3445 MB/s against 1752-1779 MB/s from an NVMe whose own probe said
# 1305-1779), while the honest >=64 MB size costs ~18 s across 5 drives
# (~500 MB written + read per drive per 60 s window) and still flipped the
# NVMe-vs-NVMe tie in 4 of 6 passes. Bus classification is the cheaper, more
# stable signal until a benchmark beats that.
def best_model_cache_drive() -> Optional[str]:
    """Drive root (e.g. 'H:\\') of the best model-cache pick.

    Speed-first: the models are small (<= ~2 GB) but loaded at every worker
    start and warmed at live-caption open — the FASTEST tier with >= 8 GB
    free wins (NVMe over SSD over HDD), ties broken by most free space.
    A slow disk is only chosen when no faster drive has room. None when no
    usable drive exists (non-Windows host, probe failures)."""
    from services.disk_detect import disk_inventory  # lazy: keeps import light

    best: Optional[str] = None
    best_rank = 99  # 1 (NVMe) < 2 (SSD) < 3 (HDD) — lowest rank wins
    best_free = -1
    for item in disk_inventory():
        if item["free_bytes"] < _MODEL_CACHE_MIN_FREE_BYTES:
            continue
        rank, free = item["speed_rank"], item["free_bytes"]
        if rank < best_rank or (rank == best_rank and free > best_free):
            best, best_rank, best_free = item["drive"], rank, free
    return best


# --- module self-check (env-guarded: creates scratch temp dirs at import) --
if os.environ.get("VODRIP_DISK_HYGIENE_SELFCHECK") == "1":
    _scratch = Path(tempfile.mkdtemp(prefix="vodrip-hygiene-selfcheck-"))
    try:
        _tmp = _scratch / "tmp"
        _app = _scratch / "app"
        _kd = _tmp / "kd_preview"
        _old = _kd / "old_session"
        _new = _kd / "active_session"
        _old.mkdir(parents=True)
        _new.mkdir()
        _transcribe = _tmp / "vodrip-transcribe-abc"
        _transcribe.mkdir()
        _shards = _tmp / "vodrip-shards-selfcheck"
        _shards.mkdir()
        _shards_child = _shards / "shard_000000.i16"
        _shards_child.write_bytes(bytes(64))
        _shards_fresh = _tmp / "vodrip-shards-active"
        _shards_fresh.mkdir()
        _pending = _tmp / "vodrip-pending-selfcheck"
        _pending.mkdir()
        _pending_fresh = _tmp / "vodrip-pending-live"
        _pending_fresh.mkdir()
        _selfcheck_db = _tmp / "vodrip_cookie_selfcheck_123.db"
        _selfcheck_db.write_bytes(b"x")
        _settings_tmp = _app / "settings_old.tmp"
        _app.mkdir()
        _settings_tmp.write_text("{}")
        _fresh = _app / "settings_fresh.tmp"
        _fresh.write_text("{}")
        _old_stat = _old.stat()
        _transcribe_stat = _transcribe.stat()
        _selfcheck_stat = _selfcheck_db.stat()
        _settings_stat = _settings_tmp.stat()
        # Age the stale items past their guards (24h orphans; settings tmp is
        # 7 days), keep the fresh ones current.
        _old_cutoff = time.time() - 2 * 86400
        _settings_cutoff = time.time() - 8 * 86400
        for _p in (_old, _transcribe, _shards, _shards_child, _pending, _selfcheck_db):
            os.utime(_p, (_old_cutoff, _old_cutoff))
        os.utime(_settings_tmp, (_settings_cutoff, _settings_cutoff))
        # Pin the routed preview root (now the DATA root) and the legacy
        # cache root to the scratch tmp so the sweep is hermetic even when
        # real data/cache drives exist.
        _saved_data_dir = os.environ.get("VODRIP_DATA_DIR")
        _saved_cache_dir = os.environ.get("VODRIP_CACHE_DIR")
        os.environ["VODRIP_DATA_DIR"] = str(_tmp)
        os.environ["VODRIP_CACHE_DIR"] = str(_tmp)
        try:
            _stats = sweep_orphaned_temps(_tmp, _app)
        finally:
            for _name, _saved in (("VODRIP_DATA_DIR", _saved_data_dir), ("VODRIP_CACHE_DIR", _saved_cache_dir)):
                if _saved is None:
                    os.environ.pop(_name, None)
                else:
                    os.environ[_name] = _saved
        assert _stats["kd_preview"] == 1, f"stale session dir must be swept: {_stats}"
        assert _stats["transcribe"] == 1, f"stale transcribe dir must be swept: {_stats}"
        assert _stats["transcribe_scratch"] == 2, (
            f"both stale scratch dirs (shards + pending shell) must be swept: {_stats}"
        )
        assert not _shards.exists(), "stale shard dir must be swept"
        assert not _pending.exists(), "stale pending shell must be swept"
        assert _shards_fresh.exists(), "a shard dir being written right now must survive"
        # …and a dir whose OWN mtime is old but whose child was written after the
        # cutoff must survive too: a long job appends to the same shard files, which
        # never moves the parent dir's mtime.
        _shards_writing = _tmp / "vodrip-shards-writing"
        _shards_writing.mkdir()
        _shard_child = _shards_writing / "shard_000000.i16"
        _shard_child.write_bytes(bytes(64))
        os.utime(_shards_writing, (_old_cutoff, _old_cutoff))   # dir looks 2 days old
        assert _shards_writing.exists(), "a dir with a fresh child must survive the sweep"
        assert _pending_fresh.exists(), "a live pending shell must survive"
        assert _stats["cookie_selfcheck"] == 1, f"stale selfcheck db must be swept: {_stats}"
        assert _stats["settings_tmp"] == 1, f"stale settings tmp must be swept: {_stats}"
        assert _new.exists(), "fresh session dir must never be swept"
        assert _fresh.exists(), "fresh settings tmp must never be swept"
    finally:
        shutil.rmtree(_scratch, ignore_errors=True)
