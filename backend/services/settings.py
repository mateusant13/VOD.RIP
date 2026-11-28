"""Settings manager — persists settings to a JSON file."""

import contextlib
import json
import logging
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from models.schemas import AppSettings

logger = logging.getLogger(__name__)


def _get_appdata_dir() -> Path:
    """Return the platform-appropriate user data directory for VOD.RIP.

    VODRIP_APP_DATA overrides the base dir (tests isolate all JSON/DB
    stores from real %APPDATA% before any import-time singleton binds it;
    the archive/cookie DBs use their own VODRIP_*_DB overrides)."""
    if os.environ.get("VODRIP_APP_DATA", "").strip():
        return Path(os.environ["VODRIP_APP_DATA"].strip())
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "VOD.RIP"


def app_data_dir() -> Path:
    """Public name for the %APPDATA%\\VOD.RIP root that every store binds to."""
    return _get_appdata_dir()


def cache_root() -> Optional[Path]:
    """Effective root for the large ephemeral on-disk caches (yt-dlp cache,
    transcript-fix cache, temp files). AI model weights do NOT live here —
    they resolve under the AI-models folder (whisper_model_cache).

    Precedence: VODRIP_CACHE_DIR env (test/portable override) ->
    settings.cache_dir (explicit path) -> biggest fixed drive + VOD.RIP-cache
    (auto: most free space — throwaway data grows with the archive, so
    headroom beats speed) -> None (each cache keeps its historical default —
    e.g. non-Windows hosts with no fixed drive to pick). Per-cache env knobs
    (VODRIP_WHISPER_CACHE, VODRIP_EMBED_CACHE) are checked by each cache's own
    resolver BEFORE this — env always wins over the setting.
    """
    env = os.environ.get("VODRIP_CACHE_DIR", "").strip()
    if env:
        return Path(env)
    from deps import settings_mgr

    setting = (getattr(settings_mgr.get(), "cache_dir", "") or "").strip()
    if setting:
        return Path(setting)
    from services.disk_detect import biggest_fixed_drive

    drive = biggest_fixed_drive()
    if drive:
        return Path(drive) / "VOD.RIP-cache"
    return None


# A save is read → three-way merge → atomic replace. Two writers that BOTH read
# before either replaces the file lose one edit (the merge can only restore a
# key the other writer already committed), and while one writer holds the
# target open the other's `os.replace` fails on Windows with WinError 5. Both
# are that single unsynchronised window, so both are closed here: the window is
# serialised by a per-file OS lock, and the replace retries the transient
# sharing violation a non-cooperating reader (AV scanner) still causes.
# 15 s, not 2 s, because of which failure is worse. The per-file OS lock is released by the OS when its holder
# exits, so waiting on it is bounded by the holder's real critical section: a read of this file plus a replace,
# tens of milliseconds. Giving up at 2 s therefore bought no liveness -- and it let the save run UNSERIALISED,
# which is exactly the window where two writers both read before either replaces and one edit is lost.
# Measured 2026-11-26 03:39:51-53, two saves during a preview warm storm: `PermissionError: [WinError 5]
# 'settings_kug_bonl.tmp' -> 'settings.json'` (26 rows in api-seat.log.1, 55 in background.log.3).
_SETTINGS_LOCK_TIMEOUT_SEC = 15.0
# 2 s with a jittered backoff: the remaining competitor for the target handle is a NON-cooperating reader (an AV
# scanner holding settings.json open), and a replace that retried for only 0.5 s gave up while that scanner was
# still mid-file.
_SETTINGS_REPLACE_RETRY_SEC = 2.0
_LOCK_FALLBACK_WARNED_AT = 0.0  # rate-limited: a once-per-process flag hides every later event behind the first
_LOCK_FALLBACK_COUNT = 0

# ONE in-process serialization point for every SettingsManager instance. The
# per-instance `self._lock` cannot protect two managers, and the per-file OS
# lock is best-effort (read-only data dir, no fcntl/msvcrt, expired deadline).
# Card #238 / report.md #15: when the OS lock is unavailable, a read → merge →
# replace that spans two managers still loses a key. This RLock closes that
# window; the OS lock adds cross-process exclusion on top.
_SETTINGS_PROCESS_LOCK = threading.RLock()


def _try_os_lock(fh) -> bool:  # type: ignore[no-untyped-def]
    """Take a non-blocking exclusive lock on *fh*'s first byte. True if held.

    The seek is load-bearing on Windows: ``msvcrt.locking`` locks bytes from the
    file POSITION, so two writers whose positions differ would lock different
    bytes and both believe they hold it.
    """
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    # no locking primitive on this host
    except (ImportError, OSError):
        return False


@contextlib.contextmanager
def _settings_write_lock(directory: Path):
    """Serialise read→merge→replace of settings.json across ALL writers.

    `_SETTINGS_PROCESS_LOCK` is the single in-process point: every manager
    instance holds it across the whole section, even when the OS lock below
    cannot be taken. The per-file OS lock spans a second VOD.RIP process (the
    startup race) and is released by closing the handle. Best-effort: if the
    lock cannot be taken within the deadline the body still runs, but only
    AFTER the process lock has been acquired — a wedged lock file must never
    block a save forever, and an unserialised save must never lose a key.
    """
    with _SETTINGS_PROCESS_LOCK:
        fh = None
        locked = False
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fh = open(directory / "settings.lock", "a+b")
        # no lock file (read-only data dir) — degrade to the in-process lock
        except OSError:
            fh = None
        if fh is not None:
            deadline = time.monotonic() + _SETTINGS_LOCK_TIMEOUT_SEC
            while not _try_os_lock(fh):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            else:  # the while-else runs only when no break happened: the lock is ours
                locked = True
        try:
            global _LOCK_FALLBACK_WARNED_AT, _LOCK_FALLBACK_COUNT
            if not locked:
                # Never silent, and never just once per process: an unserialised save can lose a concurrent write,
                # and a flag latched by the first event reports every later one as protected. One line per minute
                # carries the count so a storm is visible without flooding the log.
                _LOCK_FALLBACK_COUNT += 1
                now = time.monotonic()
                if now - _LOCK_FALLBACK_WARNED_AT >= 60.0:
                    _LOCK_FALLBACK_WARNED_AT = now
                    logger.warning(
                        "settings OS lock not held (%s) — %d save(s) relied on the in-process lock",
                        "no lock file" if fh is None else "deadline %.1fs" % _SETTINGS_LOCK_TIMEOUT_SEC,
                        _LOCK_FALLBACK_COUNT,
                    )
            yield
        finally:
            if fh is not None:
                try:
                    fh.close()
                # best-effort — closing releases the lock either way
                except OSError:
                    logger.debug("settings: swallowed in a best-effort path", exc_info=True)


def _replace_with_retry(src: str, dst: Path) -> None:
    """`os.replace` with a bounded retry for Windows sharing violations.

    WinError 5/32 means another handle still has the target open; it clears in
    milliseconds. Bounded so a real failure still reaches the caller.
    """
    deadline = time.monotonic() + _SETTINGS_REPLACE_RETRY_SEC
    delay = 0.01
    while True:
        try:
            os.replace(src, str(dst))
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            # Jitter matters: two writers retrying on the same fixed cadence collide again on every attempt.
            time.sleep(min(remaining, delay) * (0.5 + random.random()))
            delay = min(delay * 1.6, 0.08)


_legacy_pause_checked: set[str] = set()


def _migrate_pause_key(path: Path) -> None:
    """Fold the owner's legacy switch into `transcribe_paused` once, in place.

    Callers hold `_settings_write_lock`: the loader takes it around this call,
    and `save()`'s merge read already runs inside it. So the read, the rewrite
    and every concurrent writer are serialised across processes. A half-written
    JSON file is left untouched — the loader falls back to defaults and the
    next successful write commits the new key.

    ONCE PER PROCESS, and that is a measurement, not tidiness: this file is
    1.3+ MB, and `_read_disk_settings()` runs on EVERY `save()`. MEASURED
    2026-11-24 (`test_liveness_endpoints_stay_live_during_busy_settings_save`):
    an unguarded call here read and parsed the whole file on each of 425 saves
    in one spin and stalled the event loop for 1 068 ms (budget 250 ms).
    """
    global _legacy_pause_checked
    key = str(path)
    if key in _legacy_pause_checked:
        return
    _legacy_pause_checked.add(key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(data, dict) or "background_paused" not in data:
        return
    if "transcribe_paused" not in data:
        data["transcribe_paused"] = bool(data["background_paused"])
    del data["background_paused"]
    tmp = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(path.parent), prefix="settings_", suffix=".tmp"
        )
        tmp = tmp_path
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2))
        _replace_with_retry(tmp_path, path)
    except OSError:
        logger.debug("settings: legacy pause-key migration failed", exc_info=True)
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                logger.debug("settings: swallowed in a best-effort path", exc_info=True)


class SettingsManager:
    def __init__(self):
        self._settings_dir = _get_appdata_dir()
        self._settings_file = self._settings_dir / "settings.json"
        self._lock = threading.RLock()  # get() → _autofill_ffmpeg_if_needed → save() re-enters
        self._settings = self._load()
        # negative-cache for the ffmpeg probe — get() runs on every
        # request; when _find_ffmpeg() fails (no ffmpeg installed), re-probing
        # per call is a syscall ladder for nothing. Reset by save() so a
        # settings change re-arms one probe (upgrade path: settings field).
        self._ffmpeg_probe_failed = False
        # Guards the background one-shot probe (see _start_ffmpeg_probe_once):
        # _find_ffmpeg() must never run under self._lock on the request path.
        self._ffmpeg_probe_lock = threading.Lock()
        self._ffmpeg_probe_started = False
        # Auto-create file with defaults if it doesn't exist
        if not self._settings_file.exists():
            self.save(self._settings)

    def _normalize_loaded(self, data: dict) -> AppSettings:
        """Build an AppSettings from a raw settings.json payload.

        Shared by `_load()` (first read at import) and `_read_disk_settings()`
        (the merge read inside save()) so both agree on what "the file says" —
        same legacy defaults, same derived key flag, no phantom diffs.
        """
        if "download_folder_confirmed" not in data:
            data["download_folder_confirmed"] = bool(
                (data.get("download_folder") or "").strip()
            )
        if "video_encoder" not in data:
            data["video_encoder"] = "auto"
        settings = AppSettings(**data)
        # The write-only key flag is derived from the actual key — never trust
        # a stale persisted copy.
        settings.ai_api_key_set = bool(settings.ai_api_key)
        return settings

    def _load(self) -> AppSettings:
        settings = None
        try:
            if self._settings_file.exists():
                with _settings_write_lock(self._settings_dir):
                    _migrate_pause_key(self._settings_file)
                settings = self._normalize_loaded(
                    json.loads(self._settings_file.read_text(encoding="utf-8"))
                )
        except Exception:
        # best-effort — fall back to defaults rather than crash boot
            settings = None
        if settings is None:
            settings = AppSettings()
        # Give the freshly-read state its own baseline: `get()` copies this
        # object and `model_copy()` carries private attrs forward, so the
        # first save after boot is already a three-way merge instead of a
        # blind wholesale write. That matters for the second SettingsManager
        # instance (`services/app_lifecycle.py`) — its `_load()` snapshot is
        # the only thing telling its save which keys another writer committed
        # since. Stamped here, not in `_normalize_loaded`, because the merge
        # read inside save() also uses that helper and needs no baseline.
        settings._vodrip_base = settings.model_copy(deep=True)
        return settings

    def _read_disk_settings(self) -> Optional[AppSettings]:
        """Strict read of settings.json for the merge pass in save().

        Unlike `_load()` this NEVER swallows a parse/validation error into a
        default object: a defaults-shaped object would look like "another
        writer reset everything" and the merge would happily revert real user
        settings. Returns None when the file is absent or unreadable, which
        tells save() to write the caller's payload wholesale (there is no disk
        state to preserve).
        Plain file IO only — no sqlite, no archive_db lock, no network. That
        is what makes it safe to call this under `self._lock` (see save()).
        `save()` must also hold `_settings_write_lock` across this call: the
        legacy key fold below rewrites the file in place.
        """
        try:
            if not self._settings_file.exists():
                return None
            _migrate_pause_key(self._settings_file)
            return self._normalize_loaded(
                json.loads(self._settings_file.read_text(encoding="utf-8"))
            )
        except Exception as exc:
            # A failed read must not be indistinguishable from "there is no disk state": returning None makes
            # save() write the caller's payload WHOLESALE over a file we could not read, which is how a locked or
            # half-written settings.json loses every key the caller did not touch. It still returns None (the merge
            # has nothing to diff against), but the line is what turns a lost write into a trace.
            logger.warning("settings: %s unreadable (%s) - a save now writes wholesale", self._settings_file, exc)
            return None

    @staticmethod
    def _three_way_merge(
        settings: AppSettings, disk: AppSettings
    ) -> AppSettings:
        """Layer on-disk commits the payload never touched back onto it.

        Pure given (payload, disk, payload._vodrip_base); does no IO and takes
        no lock, so it is directly testable. Returns `settings` unchanged (no
        copy) when there is nothing to restore.
        """
        base = settings._vodrip_base
        if base is None:
            # No provenance → nothing can be attributed to a third writer →
            # today's wholesale write.
            return settings
        restored = {
            key: getattr(disk, key)
            for key in type(settings).model_fields
            if getattr(settings, key) == getattr(base, key)
            and getattr(disk, key) != getattr(base, key)
        }
        if not restored:
            return settings
        return settings.model_copy(update=restored)

    def _autofill_ffmpeg_if_needed(self) -> None:
        """Detect ffmpeg once; persist via atomic save. NEVER on the request path.

        Measured 2026-10-26: py-spy caught a worker parked in this probe -
        ``_find_ffmpeg`` -> ``shutil.which`` (PATH scan) and, on a miss, an
        ``rglob`` walk over the WinGet packages dir - while holding
        ``self._lock``. ``get()`` is called on every request, so one slow probe
        serialised every settings read behind a disk walk (and a settings
        write, when it found something). It now runs on its own thread; callers
        read the current settings immediately and the probe lands afterwards.
        """
        if self._ffmpeg_probe_failed:
            return
        from services.ytdlp_ffmpeg import _find_ffmpeg

        found = _find_ffmpeg()
        if not found:
            self._ffmpeg_probe_failed = True
            return
        # Read-modify-save must be ONE hold of self._lock. Measured 2026-11-08:
        # this probe thread built `updated` from `self._settings` and committed it
        # AFTER another writer had already committed — reverting
        # `auto_install_extension` from False to True (the flag survived a
        # POST /api/settings that had set it, and the arm that asserts the
        # round-trip went RED only in the full run, where this probe thread from
        # an earlier module was still in flight:
        #   [LEAK] thread=ffmpeg-probe auto_install False -> True)
        # `base` is re-stamped to the state this payload was actually derived
        # from, so the CAS merge attributes every key correctly.
        with self._lock:
            current = self._settings
            if found == current.ffmpeg_path:
                self._ffmpeg_probe_failed = True
                return
            updated = current.model_copy(update={"ffmpeg_path": found})
            updated._vodrip_base = current.model_copy(deep=True)
            self.save(updated)
        # save() re-arms the probe for explicit callers; this pass already
        # completed the probe and must not immediately repeat it.
        self._ffmpeg_probe_failed = True

    def _start_ffmpeg_probe_once(self) -> None:
        """Kick the one-shot ffmpeg probe on a background thread (idempotent)."""
        if self._ffmpeg_probe_failed:
            return
        with self._ffmpeg_probe_lock:
            if self._ffmpeg_probe_started or self._ffmpeg_probe_failed:
                return
            self._ffmpeg_probe_started = True
        try:
            threading.Thread(
                target=self._run_ffmpeg_probe, name="ffmpeg-probe", daemon=True
            ).start()
        except Exception:
            # A probe that cannot start must not break a settings read.
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)

    def _run_ffmpeg_probe(self) -> None:
        try:
            self._autofill_ffmpeg_if_needed()
        except Exception:
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)
        finally:
            with self._ffmpeg_probe_lock:
                self._ffmpeg_probe_started = False

    def get(self) -> AppSettings:
        with self._lock:
            snapshot = self._settings.model_copy()
        # Never probe under the lock (see _autofill_ffmpeg_if_needed): the
        # request path gets its snapshot and the detection runs behind it.
        self._start_ffmpeg_probe_once()
        return snapshot

    def save(self, settings: AppSettings) -> AppSettings:
        """Persist `settings` with last-writer-per-KEY semantics (CAS merge).

        The old shape of this method was a wholesale replace of the file with
        whatever object the caller held, and every caller builds that object by
        read-modify-write (`get()` → set one field → `save()`). Two such
        writers on different threads therefore lose one of them: `POST
        /api/settings` changes field X, the cookie-bridge toggle changes field
        Y, and whichever lands second reverts the first — for whole-object
        fields like `features` or `saved_channels` the reverted entry never
        comes back (P2 from the 23c600f9 review).

        So this is a three-way merge against the state the caller read from:
          * caller changed the key (payload != base)       → payload wins,
            i.e. a genuine edit is still last-writer-wins;
          * someone else committed the key (disk != base,
            payload == base)                               → disk wins, so a
            write never clobbers a field it never touched;
          * nobody touched it                              → unchanged.

        `base` (see `AppSettings._vodrip_base`) is the snapshot this payload
        was derived from, and it rides on the object, NOT on the manager: a
        writer's read and its save are separated by arbitrary work —
        `routers/settings.py::_apply_settings_update` does sqlite writes with a
        10 s busy_timeout between `get()` and `save()` — so any manager-level
        "last known state" would be re-attributed to whichever writer happened
        to commit in between. A payload with no provenance (hand-built object,
        `__init__` seeding the file) keeps the old wholesale behaviour and
        restores nothing.

        Locking: `self._lock` is an RLock (`get()` →
        `_autofill_ffmpeg_if_needed()` → `save()` re-enters) and is held across
        the read + merge + atomic write below. That is deliberately the only IO
        it spans — plain JSON file ops on a small file. NEVER widen it to
        sqlite or to `archive_db._lock`: holding any lock across a
        `busy_timeout` spin re-creates the event-loop wedge that 23c600f9 just
        removed, and the CAS must stay file-level for exactly that reason.
        Inside that, `_settings_write_lock` holds a per-file OS lock across the
        read+merge+replace, so the CAS is atomic against another manager
        instance and another VOD.RIP process too — a lost update is exactly the
        window where two writers both read before either commits.

        Returns the object actually written (the merged result), so a caller
        that cares can read back what stuck.
        """
        with self._lock:
            prev = self._settings
            with _settings_write_lock(self._settings_dir):
                merged, data_dir_changed = self._merge_and_write(settings, prev)
            # Gap 3a: the archive DB path memo reads settings.data_dir — any
            # save may change the data-disk pick, so drop the memo too. Lazy
            # import, same pattern as every other service in this method.
            try:
                from services.archive_db import invalidate_db_path_cache

                invalidate_db_path_cache()
            except Exception:
                logger.debug("settings: swallowed in a best-effort path", exc_info=True)  # best-effort — invalidation must never break a save
            # When this save actually edited data_dir, also drop the auto
            # pick (the fallback the explicit value replaces): both caches
            # must move together, or the next resolution re-answers from the
            # stale pin (see disk_hygiene.invalidate_auto_data_dir_cache).
            # Separate try block: a failure here must neither skip the reset
            # nor undo the memo drop.
            try:
                if data_dir_changed:
                    from services.disk_hygiene import invalidate_auto_data_dir_cache

                    invalidate_auto_data_dir_cache()
            except Exception:
                logger.debug("settings: swallowed in a best-effort path", exc_info=True)  # best-effort — invalidation must never break a save
            # One fresh ffmpeg probe re-armed per explicit save.
            self._ffmpeg_probe_failed = False
            return merged

    def _merge_and_write(
        self, settings: AppSettings, prev: AppSettings
    ) -> tuple[AppSettings, bool]:
        """Read → three-way merge → atomic replace, under the file lock.

        Split out of `save()` so the cross-process critical section has one
        entry and one exit: the merge only protects against a concurrent writer
        when the read it diffs against and the replace it publishes sit inside
        the same `_settings_write_lock` hold.
        """
        disk = self._read_disk_settings()
        merged = settings
        if disk is not None:
            merged = self._three_way_merge(settings, disk)
            # ai_api_key_set is derived from the key, never authored —
            # recompute so a restored key can't desync its own flag.
            merged.ai_api_key_set = bool(merged.ai_api_key)
        # The auto data-dir pick is pinned in disk_hygiene._auto_data_dir
        # (resolved once per process), and the DB path memo keys on it.
        # Only an ACTUAL EFFECTIVE CHANGE — a merged value that differs
        # from the previously persisted state captured in `prev` — may
        # un-pin it: saves fire constantly (window geometry, toggles),
        # and dropping the pin on every one would re-run the drive
        # inventory on the next DB touch for no reason.
        data_dir_changed = merged.data_dir != prev.data_dir
        # Baseline for this writer's NEXT save. It has to be a DEEP copy:
        # it is what the merge diffs against, and a caller may mutate a
        # nested container in place (`s = get(); s.features["x"] = True;
        # save(s)`). Shallow-aliased, that edit would read as "unchanged"
        # (payload == base) and another writer's value would revert it.
        # The previous generation is detached FIRST because deep copy
        # recurses through `_vodrip_base`: without the reset every save
        # would chain one level deeper (window-geometry saves are frequent),
        # leaking memory and making each copy slower.
        merged._vodrip_base = None
        snapshot = merged.model_copy(deep=True)
        merged._vodrip_base = snapshot
        self._settings = merged
        # Atomic write: write to temp file, then replace to avoid corruption.
        # `tmp` must be assigned BEFORE the replace: when the replace fails
        # (Windows: the target is open in a concurrent reader), a `tmp`
        # assigned only on success leaves the written snapshot behind, and
        # every retry of a write storm leaks another full settings copy.
        # Measured 2026-11-01: 15 orphans × 4.7 MB, all from one 8-minute
        # burst in %APPDATA%\VOD.RIP on 2026-10-27.
        tmp = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self._settings_dir),
                prefix="settings_",
                suffix=".tmp",
            )
            tmp = tmp_path
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(merged.model_dump_json(indent=2))
            _replace_with_retry(tmp_path, self._settings_file)
        finally:
            if tmp is not None and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except Exception:
                # best-effort — I/O errors only
                    logger.debug("settings: swallowed in a best-effort path", exc_info=True)
        return merged, data_dir_changed


# --- recommended resource defaults (Settings > Recommended) -----------------
# Machine-aware suggestions for download_threads / max_cache_mb, served by
# GET /api/settings/recommended and filled via the Settings UI "Recommended"
# button. Formulas are pure given the host facts (tests inject them); the
# route probes the real host.

# Each parallel download is a yt-dlp python process + ffmpeg child; the work
# is network/disk-bound, so half the logical cores keeps the other half for
# the UI, preview muxing, transcription and the OS.
_THREADS_CORES_RATIO = 0.5
# Rough RSS per concurrent downloader (yt-dlp + ffmpeg): ~2 GB is a safe cap
# for low-RAM boxes (an 8 GB machine gets at most 4 threads from this guard).
_RAM_BYTES_PER_DOWNLOADER = 2 * 1024**3
# Clamps mirror the /api/settings validation (1-16 / 50-2000).
_THREADS_MIN, _THREADS_MAX = 2, 16
_CACHE_MB_MIN, _CACHE_MB_MAX = 50, 2000
# Max cache = 2000 MB when the drive is 100% free; scale linearly with the
# free share so a nearly-full volume is never filled further (this machine's
# disks are all >90% full, so the honest suggestion is a small cache).
_CACHE_MB_PER_FREE_PCT = 20


def _probe_cpu_count() -> int:
    return os.cpu_count() or 4


def _probe_ram_bytes() -> int:
    """Total physical RAM in bytes. Windows: GlobalMemoryStatusEx (stdlib
    ctypes, no psutil dep); POSIX: sysconf pages. Falls back to 8 GiB."""
    if sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullTotalPhys)
        except (AttributeError, OSError):
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)
    elif sys.platform == "darwin":
        try:
            return int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
        except (ValueError, OSError):
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)
    else:
        try:
            return int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
        except (ValueError, OSError):
            logger.debug("settings: swallowed in a best-effort path", exc_info=True)
    return 8 * 1024**3


def _recommended_threads(cpu_count: int, ram_bytes: int) -> int:
    """clamp(round(0.5 * logical cores), 2, 16), then RAM-guarded:
    at least 2 GB per downloader so an 8 GB box never suggests 16."""
    threads = max(_THREADS_MIN, min(_THREADS_MAX, round(cpu_count * _THREADS_CORES_RATIO)))
    ram_guard = max(_THREADS_MIN, int(ram_bytes // _RAM_BYTES_PER_DOWNLOADER))
    return max(_THREADS_MIN, min(threads, ram_guard))


def _recommended_cache_mb(drive_total: int, drive_free: int) -> int:
    """Free-share of the cache drive -> MB, clamped 50-2000.

    drive_total/drive_free come from the drive the heavy caches auto-land on
    (biggest fixed drive). A disk that is 100% free suggests the 2000 MB cap;
    a disk with 2.5% free hits the 50 MB floor."""
    pct_free = (drive_free / drive_total * 100.0) if drive_total > 0 else 100.0
    return max(_CACHE_MB_MIN, min(_CACHE_MB_MAX, round(pct_free * _CACHE_MB_PER_FREE_PCT)))


def recommended_resource_defaults(
    cpu_count: Optional[int] = None,
    ram_bytes: Optional[int] = None,
    drive_total: Optional[int] = None,
    drive_free: Optional[int] = None,
) -> dict:
    """download_threads + max_cache_mb suggested for this machine.

    Pure when all four facts are passed (tests); probes the host otherwise.
    The cache drive defaults to the biggest fixed drive — the same auto pick
    cache_dir uses — so the cache-size suggestion matches where the cache
    actually lands."""
    if cpu_count is None:
        cpu_count = _probe_cpu_count()
    if ram_bytes is None:
        ram_bytes = _probe_ram_bytes()
    if drive_total is None or drive_free is None:
        total = free = 0
        from services.disk_detect import biggest_fixed_drive, free_space

        drive = biggest_fixed_drive()
        if drive:
            free = free_space(drive)
            try:
                total = int(shutil.disk_usage(drive).total)
            except OSError:
                total = 0
        drive_total, drive_free = total, free
    return {
        "download_threads": _recommended_threads(cpu_count, ram_bytes),
        "max_cache_mb": _recommended_cache_mb(drive_total, drive_free),
    }
