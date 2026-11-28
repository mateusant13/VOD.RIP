"""Root conftest — registers the opt-in test-impact plugin (tests/impact_plugin.py).

The plugin is inert unless enabled with ``--impact`` or ``VODRIP_IMPACT=1``;
see tests/test_impact_selfcheck.py for what it proves.

A per-test wall deadline is OPT-IN via ``VODRIP_TEST_DEADLINE_SEC``: a job
that can stall forever is a defect, so a configured deadline refuses to park;
with no value the normal suite is untouched. See tests/test_deadline_guard.py.
"""

import sys
from pathlib import Path

# tests/ is not a package (no __init__.py), so make the backend/ root
# importable as the `tests` namespace for pytest_plugins resolution.
_backend_root = str(Path(__file__).resolve().parent)
if _backend_root not in sys.path:
    sys.path.insert(0, _backend_root)

# ...and PIN that namespace. `sys.path` alone is not enough: any other directory called
# `tests` that a `.pth` file or pytest's rootdir insertion put on the path earlier becomes
# a namespace portion, and `import tests.impact_plugin` then resolves against a `tests`
# that has no impact_plugin in it — measured 2026-11-07, when an editable install of a
# sibling tree on this box made EVERY pytest run in this repo die at startup with
#   ImportError: Error importing plugin "tests.impact_plugin"
# before a single test was collected. An explicit module carrying our own __path__ makes
# the resolution deterministic instead of path-order dependent.
import types as _types

if "tests" not in sys.modules:
    _tests_ns = _types.ModuleType("tests")
    _tests_ns.__path__ = [str(Path(__file__).resolve().parent / "tests")]
    sys.modules["tests"] = _tests_ns

pytest_plugins = ["tests.impact_plugin"]

import pytest
import os


def _owner_is_at_the_machine(max_idle_ms: int = 60_000) -> bool:
    """True when the interactive session has had input in the last minute.

    This is the whole point of the cage below: a test run started while the
    owner is typing must yield to him, and one started while the box is idle
    may use more of it. `GetLastInputInfo` is the OS's own record of the last
    keystroke/mouse event, so it needs no coupling to the app.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return False
        idle_ms = (
            ctypes.windll.kernel32.GetTickCount() - info.dwTime
        ) & 0xFFFFFFFF
        return idle_ms < max_idle_ms
    except Exception:
        return False


# Failures from best-effort teardown / optimisation paths.
#
# Each of these is genuinely optional -- the suite must never go red because a
# cache clear was refused or a power-throttling call was rejected by an older
# Windows build. "Optional" is not "invisible", though: a handler that only
# passes reports nothing, so a path that ran and a path that never ran look
# identical to every later reader (and to impl-gate's SUPPRESS-BROAD-EXCEPT,
# which is right to refuse it). They are collected here and surfaced once at
# session end instead.
_OPTIONAL_FAILURES: list[str] = []


def _note_optional_failure(what: str, exc: BaseException) -> None:
    """Record a best-effort failure without failing the run that caused it."""
    _OPTIONAL_FAILURES.append(f"{what}: {type(exc).__name__}: {exc}")


def _apply_ecoqos() -> None:
    """Ask Windows to park this process's threads on E-cores / low clocks.

    `PROCESS_POWER_THROTTLING_EXECUTION_SPEED` is what makes a background
    process stop competing with the owner's foreground work for the same
    cores; it is best-effort (older builds reject it) and never load-bearing.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        class POWER_THROTTLING(ctypes.Structure):
            _fields_ = [
                ("Version", wintypes.ULONG),
                ("ControlMask", wintypes.ULONG),
                ("StateMask", wintypes.ULONG),
            ]

        state = POWER_THROTTLING(1, 0x1, 0x1)  # v1, EXECUTION_SPEED, on
        ctypes.windll.kernel32.SetProcessInformation(
            ctypes.windll.kernel32.GetCurrentProcess(),
            4,  # ProcessPowerThrottling
            ctypes.byref(state),
            ctypes.sizeof(state),
        )
    except Exception as exc:  # noqa: BLE001 - never load-bearing, but never silent
        _note_optional_failure('apply_ecoqos', exc)


def _cheapen_test_process() -> str:
    """Make THIS test process cheap before a single test module is imported.

    The owner's order (2026-11-07, "é pra tu mandar otimizar, nao parar") and
    the stutter DMs since are about one thing: heavy verification run on his
    box at his machine, uncaged, because nobody remembers a flag. A rule in
    AGENTS.md cannot hold that line -- the launch is what decides, so the cage
    lives in the ONE file every pytest run in this repo imports, before numpy
    or torch can pick a thread count.

    Order matters: `OMP_NUM_THREADS` and friends are read ONCE, when the BLAS
    library loads, so setting them here (import-time) is the only place that
    works for every suite. Returns the applied level for the banner.
    """
    for var in (
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ.setdefault(var, "2")
    knob = (os.environ.get("VODRIP_TEST_CAGE", "") or "").strip().lower()
    if knob in ("0", "off"):
        return "off"
    level = "idle"
    try:
        import psutil

        # `VODRIP_TEST_CAGE=below` asks for BELOW_NORMAL even while the owner is
        # at the keyboard: still yields to every interactive thread, but does not
        # get starved to a crawl. Measured 2026-11-08: the full backend suite
        # took 863 s uncaged and over 2 700 s at IDLE with the owner present, so
        # the landing gate needs this rung -- a ceiling that makes the gate
        # unusable is the same as no gate, it just moves the pressure to people
        # who then bypass it.
        if knob == "below":
            level = "below-normal"
            psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        elif _owner_is_at_the_machine():
            # He is HERE. A test suite is the least important thing on the box.
            level = "interactive"
            psutil.Process().nice(psutil.IDLE_PRIORITY_CLASS)
        else:
            psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        _apply_ecoqos()
    except Exception:
        return "failed"
    return level


# BANNER: printed only when the run is NOT caged, so a human/agent sees the
# one command that would have caged it -- never per-test noise.
_TEST_CAGE = _cheapen_test_process()
if _TEST_CAGE == "failed":
    print(
        "conftest: test-process cage FAILED (psutil?) — run heavy suites as "
        "`py -3 -m watcher run --cpu 40 -- py -3 -m pytest ...` (I:/!watcher)",
        flush=True,
    )

# archive_db's module-level self-check (25-40s DB-backed invariants) is gated
# behind VODRIP_ARCHIVE_SELFCHECK=1. It used to be set to "1" here, so EVERY
# pytest process paid it on first import. The suite now defaults it OFF; the
# single owning arm is backend/tests/test_archive_selfcheck_optin.py, which
# opts in and asserts on the check's own output.
os.environ.setdefault("VODRIP_ARCHIVE_SELFCHECK", "0")
# cookie_store's module self-check (~1.2s) is gated the same way.
os.environ.setdefault("VODRIP_COOKIE_SELFCHECK", "1")
# Never spawn detached daemons (background_server/worker_server) from test
# processes: the app's lifespan spawns them unconditionally, the heartbeat
# dedupe is DB-scoped (scratch DBs make it a no-op), and the orphan
# launcher defeats tree-kill — every `with TestClient(app)` leaked one
# daemon that lived forever, burning CPU at 30+ accumulated instances.
os.environ.setdefault("VODRIP_NO_DAEMONS", "1")

import shutil
import stat
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path
from typing import NamedTuple


# How far AHEAD of our clock read a node's mtime may sit and still count as a
# node that was just written, rather than a node with a wrong timestamp.
# Windows stamps file times from a system clock that is coarse (the system
# time is advanced in ~15.6 ms steps and NTP slews it), while time.time()
# interpolates smoothly — so a node written microseconds ago routinely reads
# slightly in the future. That is a clock artefact, not freshness, and it must
# not be a silent skip. Well above any real skew, and far below the "this
# timestamp is simply wrong" band an hour of future-dating falls into.
_MTIME_FUTURE_TOLERANCE_S = 2.0


# Scratch is not always a directory: services/youtube_session.py:98 does
# mkstemp(prefix="yt_anon_", suffix=".txt"), so a leaked cookie jar is a
# regular FILE. shutil.rmtree is directory-only and used to run with
# ignore_errors=True, which turned that NotADirectoryError into silence —
# the leak was invisible and only showed up as another test's leftover.
def _remove_scratch_node(p: Path) -> None:
    """Delete ONE scratch node — directory or file — and let failures raise.

    Generic on purpose: the old defect was not a missing prefix, it was that
    the wiper only knew how to delete one KIND of node. Dispatching on the
    node type is safe for every existing prefix because all of them are
    mkdtemp scratch, which is exactly what rmtree handles; file-shaped
    entries only become reachable through prefixes that create them.

    lstat (not stat) is deliberate: a symlink/junction inside the temp dir
    must be UNLINKED, never recursed into, so a link planted in temp can
    never walk the wipe out to %APPDATA%/VOD.RIP or any other real data.
    rmtree refuses a symlink outright and unlink removes a link, so both
    branches stay inside the temp dir.
    """
    if stat.S_ISDIR(p.lstat().st_mode):
        shutil.rmtree(p)  # strict — no ignore_errors, so nothing is hidden
    else:
        p.unlink()


# The OS temp root as it was when this conftest was imported, i.e. BEFORE any
# test module got the chance to rebind it. tests/test_transcribe_shards.py:49
# sets tempfile.tempdir (plus TMP/TEMP) to a private scope dir so its shard
# leak-checks are hermetic, and collection imports EVERY test module before the
# first test runs — so by session end tempfile.gettempdir() points at that
# private dir and the reaper was scanning the wrong root, silently skipping the
# vodrip-tests-* dir THIS conftest mkdtemps in the real temp dir. The scratch
# the reaper exists to clean is created before the rebind, so the root it lives
# under must be captured before it too.
_TEMP_ROOT_AT_IMPORT = Path(tempfile.gettempdir()).resolve()


class ScratchReap(NamedTuple):
    """What one reaper sweep actually DID, per node.

    The reaper used to return None, so the only way to learn its outcome was
    to look at the filesystem afterwards — which cannot tell you whether a node
    it left behind was left on purpose. Every outcome is a distinct field, and
    a node is in exactly one of them, so "declined", "declined because the
    clock is wrong" and "could not do its job" can never be confused for
    "cleaned". The sweep also warns on the outcomes that mean the reaper did
    not finish its job; this is the machine-readable half of the same report.
    """

    removed: tuple
    kept_young: tuple
    kept_future: tuple
    stuck: tuple


def _name_list(names: list[str], limit: int = 10) -> str:
    """Names for a warning, carrying the count of what the message omits."""
    shown = ", ".join(names[:limit])
    return shown if len(names) <= limit else "%s (+%d more)" % (shown, len(names) - limit)


def _wipe_vodrip_scratch(min_age_s: float, root: Path | None = None) -> ScratchReap:
    """Delete leftover test/scratch dirs in the system temp dir.

    Tests mkdtemp scratch dirs (vodrip-tests-*, ai-ask-tests-*, …) at
    MODULE IMPORT — every pytest process, even --collect-only, leaks one,
    and killed/interrupted runs never clean the transcribe shard dirs
    (vodrip-shards-*). Observed: 1,497 dirs / ~44 GB on a dev box.
    Live worker shards are never touched here (the worker reaps its own
    stale ones); only dirs untouched for min_age_s are removed.

    DISK-01: the wipe used to glob only ``vodrip-*`` — every non-vodrip
    test prefix (archive-*, ai-ask-*, kd_test/, …) leaked forever. The
    prefix list below mirrors every mkdtemp(prefix=…) in backend/tests
    today; new test scratch MUST use the ``vodrip-`` prefix so the generic
    rule covers it (the list is the safety net for legacy names).

    DISK-01b: the mkstemp families (yt_anon_*) are FILES, so the wiper now
    deletes any node type and SURFACES what it could not remove (warn after
    a retry) instead of swallowing the error.

    ``root`` defaults to the CURRENT gettempdir() so a test can point the wipe
    at its own tmp_path (test_exhaust_disk_scratch does exactly that). The
    session fixture passes _TEMP_ROOT_AT_IMPORT instead, because the root that
    holds this session's own scratch is the one captured at import — see the
    comment there.

    SAFETY: iterates the temp dir's own children only, and never follows a
    link (see _remove_scratch_node). The real data root is
    %APPDATA%\\VOD.RIP (override VODRIP_APP_DATA), which is not under the
    temp dir, and the prefix/name allowlists below match nothing there.

    REPORTING (a skip is a decision, and it is stated): every node this
    function declines to remove lands in exactly one field of the returned
    ScratchReap, and every outcome other than a clean removal is raised as a
    warning — a node kept for being too young, a node kept because its
    timestamp is wrong, and a node that could not be removed. It used to
    `continue` past anything younger than min_age_s in silence, which made a
    reaper that deliberately declined to clean a node look exactly like one
    that cleaned it. A sub-tick-future mtime — a negative age, from a node
    written in this same run — failed the same `>= min_age_s` test and was
    skipped the same silent way; that is the flake that failed
    tests/test_exhaust_disk_scratch.py::test_wipe_surfaces_unremovable_scratch
    with DID NOT WARN and no way to reproduce. See _MTIME_FUTURE_TOLERANCE_S.
    """
    tdir = Path(root) if root is not None else Path(tempfile.gettempdir()).resolve()
    now = time.time()
    stuck: list[str] = []
    kept_young: list[str] = []
    kept_future: list[str] = []
    removed: list[str] = []
    for p in sorted(tdir.iterdir()):
        name = p.name
        if not (
            name.startswith(_SCRATCH_PREFIXES) or name in _SCRATCH_NAMES
        ):
            continue
        try:
            mtime = p.lstat().st_mtime
        except OSError:
            # DELIBERATE best-effort: the node vanished between iterdir() and
            # lstat(), i.e. another process already removed it. NOTHING is
            # lost — there is no longer anything to clean — so this must not
            # become an error, and re-raising would abort a sweep over a race
            # that is already resolved. Loses only the mtime of a node that
            # does not exist.
            continue
        age_s = now - mtime
        if name.startswith(_WORKER_OWNED_PREFIXES):
            continue  # worker-owned, transient while a job runs
        if name.startswith(_LIVE_NAMESPACE_PREFIXES) and age_s < _STALE_MIN_AGE_S:
            # A young scope dir is kept because its session MIGHT be live - but
            # that was a guess on mtime alone, and a killed session left 14 dirs /
            # 195.7 MB held to this floor (measured 2026-11-08 on G:/Temp). The
            # creator writes `.owner` (its pid) so the question becomes a fact:
            # a dead owner is reaped NOW, a live one is still kept.
            marker = p / ".owner"
            if marker.is_file():
                try:
                    owner = int(marker.read_text(encoding="ascii").strip() or "0")
                except (OSError, ValueError):
                    owner = 0
                if owner and not _pid_alive(owner):
                    try:
                        _remove_scratch_node(p)
                        removed.append("%s (dead owner %d)" % (name, owner))
                    except OSError:
                        if os.path.lexists(p):
                            kept_young.append(name)  # still locked: next run
                        else:
                            removed.append("%s (dead owner %d)" % (name, owner))
                    continue
            # A LIVE temp root another process is using right now — never reap
            # on a min_age_s=0 sweep. test_transcribe_shards.py:46-49 rebinds
            # tempfile.tempdir onto a vodrip-shardtest-scope-* dir at IMPORT,
            # and collection imports every module before the first test runs,
            # so from that point on EVERY mkdtemp() in the session lands inside
            # it. Deleting it mid-collection is what turned a concurrent
            # session's run into FileNotFoundError: [WinError 3] ... cannot
            # find the path ... at collection time — the whole suite then
            # exits rc=1 with zero tests run.
            #
            # Same "owned by a running process, not a leak" family as
            # vodrip-shards- above, but that one is skipped OUTRIGHT because
            # the worker reaps its own; a scope dir is not self-reaped, so
            # skipping it unconditionally would leak one dir per session
            # forever. Hence the floor rather than a bare continue: a live
            # session keeps its mtime fresh by writing into it, and a dead one
            # crosses _STALE_MIN_AGE_S and is reclaimed (asserted by
            # test_reaper_still_reaps_a_dead_temp_namespace_dir in
            # tests/test_scratch_db_teardown.py — the second half of the gate).
            kept_young.append(name)
            continue
        if age_s < -_MTIME_FUTURE_TOLERANCE_S:
            # A stamp this far ahead is not a fresh node, it is a WRONG one:
            # it cannot age past min_age_s until the clock catches up, so every
            # future run declines it too and the node leaks forever. Kept (we
            # do not delete a node whose timestamp we do not understand) and
            # reported — the old code skipped it in silence.
            kept_future.append(name)
            continue
        # Sub-tick skew is NOT "too young": the node's own mtime reads a hair
        # ahead of our clock (Windows stamps file times from a coarse system
        # clock, and NTP slews it), so a node written in THIS run can present a
        # negative age. Clamp it to zero and let min_age_s decide, as it would
        # for a node whose stamp landed a hair behind. Treating the negative
        # value as a policy skip is what made a same-run node vanish from the
        # sweep silently.
        if max(age_s, 0.0) < min_age_s:
            kept_young.append(name)
            continue
        # Retry once: on Windows a scratch node can be transiently locked by
        # a process that is still exiting. A second failure is a real leak and
        # is reported below rather than lost.
        for attempt in (1, 2):
            try:
                _remove_scratch_node(p)
                removed.append(name)
                break
            except OSError:
                if not os.path.lexists(p):
                    removed.append(name)  # someone else got there first
                    break
                if attempt == 2:
                    stuck.append(name)
    if stuck:
        warnings.warn(
            "conftest scratch reaper could not remove %d node(s) after a "
            "retry: %s" % (len(stuck), _name_list(stuck)),
            UserWarning,
            stacklevel=2,
        )
    if kept_future:
        warnings.warn(
            "conftest scratch reaper kept %d node(s) whose mtime is more than "
            "%.1fs in the FUTURE: %s — a node stamped this way never ages past "
            "the floor, so no later run can reap it; the timestamp is wrong"
            % (len(kept_future), _MTIME_FUTURE_TOLERANCE_S,
               _name_list(kept_future)),
            UserWarning,
            stacklevel=2,
        )
    if kept_young:
        # Report the floor that was ACTUALLY applied to these nodes, which is
        # not always min_age_s: a live temp-namespace dir is held to
        # _STALE_MIN_AGE_S even when the sweep asked for min_age_s=0.0 (see
        # the _LIVE_NAMESPACE_PREFIXES guard above). Printing min_age_s there
        # would say "younger than the 0.0s floor" for a node that was in fact
        # held to 6h — a message that contradicts the decision it reports.
        kept_live = [n for n in kept_young if n.startswith(_LIVE_NAMESPACE_PREFIXES)]
        kept_ordinary = [n for n in kept_young
                         if not n.startswith(_LIVE_NAMESPACE_PREFIXES)]
        bits = []
        if kept_ordinary:
            bits.append(
                "%d node(s) younger than the %.1fs floor (expected while "
                "another process is live): %s"
                % (len(kept_ordinary), min_age_s, _name_list(kept_ordinary))
            )
        if kept_live:
            bits.append(
                "%d live temp-namespace dir(s) held to the %.1fs staleness "
                "floor (a live session keeps its mtime fresh; a dead one ages "
                "out and is reaped): %s"
                % (len(kept_live), _STALE_MIN_AGE_S, _name_list(kept_live))
            )
        warnings.warn(
            "conftest scratch reaper kept " + "; ".join(bits),
            UserWarning,
            stacklevel=2,
        )
    return ScratchReap(
        removed=tuple(removed),
        kept_young=tuple(kept_young),
        kept_future=tuple(kept_future),
        stuck=tuple(stuck),
    )


# Every scratch dir prefix tests create in the system temp dir (mkdtemp).
_SCRATCH_PREFIXES = (
    # MEASURED DATA LOSS (2026-11-07): a bare `vodrip-` prefix reaped a 3.48 GB
    # audio.wav under %TEMP%\vodrip-transcribe-twitch-2914020757 while this suite
    # ran in the same temp dir. The exclusion list below was the patch for that
    # one family; this is the class fix - the sweep matches the prefixes the
    # TESTS actually create, so a node named `vodrip-<anything else>` (a worktree,
    # a model, a download) is never a candidate at all.
    "vodrip-tests-", "vodrip-shards-", "vodrip-shardcheck-", "vodrip-shardtest-",
    "vodrip-shardtest-scope-", "vodrip-ytchat-", "vodrip-vad-",
    "vodrip-transcript-uniq-", "vodrip-transcribe-", "vodrip-sidecar-asr-",
    "ai-ask-tests-", "archive-chat-group-", "archive-enrich-v2-",
    "archive-jobs-api-", "archive-jobs-retry-", "archive-phonetic-",
    "archive-ranking-", "archive-robust-", "archive-search-filters-",
    "archive-semantic-", "archive-semantic-real-", "archive-spam-collapse-",
    "archive-transcribe-download-", "chat-backfill-jobs-",
    "chat-full-history-", "chat-full-history-real-", "chat-txt-export-",
    "content-dedup-test-", "dash_clip_", "dash_window_hls_test_",
    "gv_deep_", "gv_par_", "hls_clip_", "hook-job-media-",
    "impact-selfcheck-", "ingest-chat-backfill-", "instant-preview-",
    "instant-preview-app-", "instant-preview-cache-", "instant-preview-data-",
    "kind-rebuild-", "kind-rebuild-alter-", "persist-fixes-", "prefetch-",
    "prefetch-app-", "prefetch-cache-", "prefetch-data-", "preflight_adopt_",
    "prog-head-grace-", "prog_clip_", "retention-test-",
    "scheduler-yt-chat-backfill-", "search-titles-", "tk-local-",
    "transcribe-cross-", "transcribe-cross-app-", "transcript-fix-",
    "transcript-fix-app-", "transcript-pipeline-", "transcript-pipeline-app-",
    "twitch-clip-chat-", "watchdog-test-", "window_hls_test_",
    "ws1-arch-", "ws1-queue-", "yt-captions-test-", "yt-display-names-", "yt-transcribe-", "twitch-transcribe-", "kick-transcribe-", "bw-a4-", "bw-auth-", "bw-crash-",
    "yt-gate-", "yt-policy-test-", "yt_anon_", "ytdlp_aud_", "ytdlp_seg_",
    # Discovered from every mkdtemp(prefix=...) in backend/tests, not
    # hand-listed: 99 of 162 creations were uncovered when measured
    # 2026-11-27 (one leaked dir per pytest process, forever).
    # test_scratch_prefixes_cover_every_creation.py keeps this and the
    # tests in sync, so it cannot rot back.
    "angles-archive-query-", "angles-channel-discovery-", "angles-download-chat-",
    "archive-enqueue-revive-", "archive-frontier-", "archive-int8-", "archive-jobs-control-",
    "archive-jobs-orphan-", "archive-moment-pool-", "archive-relevance-", "archive-sample-text-",
    "archive-search-audit-fixes-", "archive-snapshot-", "archive-title-exact-",
    "archive-transcribe-failclass-", "archive-transcribe-guard-", "archive-worker-supervision-",
    "asr-stall-sup-", "bf-status-terminal-", "cap-work-window-", "chat-backfill-ceiling-",
    "chat-guard-stale-", "claim-reason-", "fetch-once-", "fetch-once-app-", "fts-merge-",
    "fts-merge-app-", "gpu-batching-", "job-liveness-", "lock-lint-mutant-", "lph-park-",
    "pfx-usher-", "pfx-usher-app-", "pfx-usher-cache-", "pfx-usher-data-", "pfx-usher-sess-",
    "pipeline-final-", "preview-ceiling-", "preview-ceiling-app-", "preview-ceiling-cache-",
    "preview-ceiling-data-", "preview-kind-", "preview-kind-app-", "preview-kind-data-",
    "preview-multi-", "preview-multi-app-", "preview-multi-data-", "preview-protect-",
    "preview-protect-app-", "preview-protect-data-", "queue-claim-", "queue-policy-",
    "rate-budget-", "rate-budget-rr-", "rate-events-migration-", "rate-limit-history-",
    "rl-counter-", "sched-placeholder-", "stale-reclaim-", "stall-io-", "vocab-lock-lint-mutant-",
    "vodrip-archive-search-cache-", "vodrip-archive-search-kind-", "vodrip-archive-span-",
    "vodrip-archive-title-cache-", "vodrip-cache-floor-", "vodrip-cache-floor-app-",
    "vodrip-cache-floor-cache-", "vodrip-cache-floor-data-", "vodrip-caption-translate-",
    "vodrip-ceil-", "vodrip-ceil-app-", "vodrip-ceil-cache-", "vodrip-ceil-data-",
    "vodrip-chatcolor-", "vodrip-entities-", "vodrip-entity-e2e-", "vodrip-events-",
    "vodrip-fetch-dead-set-", "vodrip-fetch-progress-", "vodrip-fetch-stall-",
    "vodrip-fetch-trickle-", "vodrip-fetch-two-parts-", "vodrip-lifecycle-test-",
    "vodrip-livecap-e2e-", "vodrip-livecap-probe-", "vodrip-parakeet-e2e-", "vodrip-pgh-",
    "vodrip-pgh-app-", "vodrip-pgh-cache-", "vodrip-pgh-data-", "vodrip-pol-",
    "vodrip-rel-", "vodrip-remediation-", "vodrip-sellaw-app-", "vodrip-sellaw-cache-",
    "vodrip-sellaw-data-", "vodrip-ws2-panel-", "vodrip-ws3-lang-",
    # Created by tests added after the first discovery pass; each of these
    # leaked one directory per pytest process until listed here.
    "cellbit-asr-selection-", "archive-video-index-arm-", "vodrip-asr-idle-",
    "jobs-lookup-index-", "moment-verdicts-", "raw-json-arm-",
    "ingest-severity-", "sched-kick-gate-",
)
# Bare scratch dir names (not mkdtemp-prefixed) in the temp dir.
# Deliberately NOT "VOD.RIP": in the SYSTEM temp dir that is the running
# app's own tree (routers/disk.py:79, services/updater.py:169,
# routers/live.py:1049), and in a test's tmp_path it is the autouse
# _isolated_download_appdata dir. Never scratch — see
# test_wipe_leaves_bare_vodrip_dir_alone.
_SCRATCH_NAMES = ("kd_test", "vodrip-search-lab")

# Scratch dirs that belong to a RUNNING process and are therefore not leaks.
#
# _WORKER_OWNED_PREFIXES — owned by an archive worker mid-job; the worker
# reaps its own stale ones, so this sweep skips them outright.
#   vodrip-shards-       the ASR decode's spill files (a job reads them back).
#   vodrip-transcribe-   the whole-VOD audio the fetch is WRITING right now
#                        (_prefetch_twitch_kick_audio). Measured 2026-11-07:
#                        a 39.3 h VOD's 3.48 GB audio.wav under
#                        %TEMP%\vodrip-transcribe-twitch-2914020757-lh6i4ud8
#                        was gone between 13:46 and 13:47 while this suite ran
#                        in the same temp dir — the `vodrip-` rule above
#                        matched it and min_age_s=0 sweeps have no floor. The
#                        worker's own finally (or disk_hygiene's 24 h
#                        vodrip-transcribe-* sweep, for a taskkill) is what
#                        removes a dead one, so nothing here leaks.
#
# _LIVE_NAMESPACE_PREFIXES — a pytest session's private TEMP ROOT, created at
# MODULE IMPORT by test_transcribe_shards.py. It is not self-reaped, so it is
# floored at _STALE_MIN_AGE_S rather than skipped outright: alive keeps its
# mtime fresh, dead ages out and is reclaimed. See _wipe_vodrip_scratch.
_WORKER_OWNED_PREFIXES = ("vodrip-shards-", "vodrip-transcribe-")
_LIVE_NAMESPACE_PREFIXES = ("vodrip-shardtest-scope-",)
# Must stay in sync with the stale sweep in _reap_vodrip_scratch.
_STALE_MIN_AGE_S = 6 * 3600.0


# Module-level sqlite connections the tests create stay OPEN for the life of
# the pytest process (archive_db: one shared write conn plus one read conn per
# thread that called query(); cookie_store: one lazy module conn). On Windows an
# open file cannot be unlinked, so the scratch dir holding archive.db /
# cookies.db could not be deleted at session end — the reaper below reported it
# as unremovable and one vodrip-tests-* dir leaked per run. Releasing the
# handles is the fix; the warning stays because a handle from a live foreign
# process is still a real leak worth surfacing.
_DB_MODULES = ("services.archive_db", "services.cookie_store")


def _close_scratch_db_handles() -> int:
    """Close the sqlite connections this process holds. Returns the count.

    Resolves the modules through sys.modules on purpose: importing a DB module
    that no test touched would CREATE the very scratch DB the reaper is about
    to delete. A module that was never loaded holds no handle.
    """
    closed = 0
    for name in _DB_MODULES:
        mod = sys.modules.get(name)
        closer = getattr(mod, "close_connections", None) if mod else None
        if closer is None:
            continue
        try:
            closed += int(closer() or 0)
        except Exception as exc:  # noqa: BLE001 - teardown must not mask the wipe
            _note_optional_failure(f'close_connections:{name}', exc)
    return closed


@pytest.fixture(scope="session", autouse=True)
def _reap_vodrip_scratch():
    """Stop the temp-dir accumulation: wipe stale scratch at session start,
    and every scratch dir this session created at session end.

    ORDER at session end is load-bearing: the DB handles MUST be released
    before the wipe, or the reaper can only warn about the dirs this very
    session locked. The close lives in THIS fixture's teardown (not in a
    sibling session fixture in tests/conftest.py) so the two steps cannot be
    reordered by pytest's fixture-finalization order: they are two statements
    in one function, in the order the disk requires.

    Both wipes target _TEMP_ROOT_AT_IMPORT, not the live gettempdir(): by the
    time this teardown runs, a test module may have rebound tempfile.tempdir
    to a private dir, and the scratch this session created is under the root
    captured at import. (See _TEMP_ROOT_AT_IMPORT.)
    """
    _acquire_suite_lock()  # one pytest session per temp root (see the block below)
    _wipe_vodrip_scratch(min_age_s=_STALE_MIN_AGE_S,
                         root=_TEMP_ROOT_AT_IMPORT)  # stale from dead procs
    yield
    _close_scratch_db_handles()
    _wipe_vodrip_scratch(min_age_s=0.0,
                         root=_TEMP_ROOT_AT_IMPORT)  # this session's own
    _release_suite_lock()


def pytest_collection_modifyitems(config, items):
    """Mark tests in ``*_real*.py`` files as ``real`` (live network/env).

    Real-network suites (test_*_real*.py) exercise YouTube/Twitch/Kick/CDN
    endpoints and depend on live tokens, bot-gate state and channel uptime.
    They are expensive (~15min for the full set) and fail for environmental
    reasons that are not regressions. pytest.ini's ``addopts = -m "not real"``
    skips them by default; run them explicitly with ``pytest -m real``.

    Explicit invocation of a *_real* file is itself the opt-in: when every
    collected item lives in a *_real* file, the default 'not real'
    deselection is flipped to 'real' so `pytest tests/test_foo_real.py`
    collects the tests instead of exiting 5 with '0 tests (1 deselected)'.
    Directory/merged runs keep the default opt-in behavior.
    """
    for item in items:
        if item.path.name.endswith("_real.py"):
            item.add_marker("real")
    if items and all(item.path.name.endswith("_real.py") for item in items):
        # Runs before pytest's own deselect_by_mark (conftest hooks are
        # registered later), so this override takes effect for this run only.
        config.option.markexpr = "real"


@pytest.fixture(autouse=True)
def _clear_module_level_resolve_caches():
    """Module-level caches must not leak BETWEEN tests.

    `twitch_gql_service` caches a VOD playback resolve for 120 s (it is two
    upstream round trips in front of the first frame). An intra-file test that
    resolved the same video id earlier made a later test skip the GQL call it
    was asserting on — measured 2026-10-27, `test_get_vod_playback_sync_defaults_
    to_auto` saw `[]` instead of `["auto"]` whenever that file ran twice in one
    session. The cache is process state, so the isolation belongs here and not
    in the caller's test.
    """
    yield
    try:
        from services import twitch_gql_service

        with twitch_gql_service._VOD_PLAYBACK_CACHE_LOCK:
            twitch_gql_service._VOD_PLAYBACK_CACHE.clear()
    except Exception as exc:  # noqa: BLE001 - module not importable in some shards
        _note_optional_failure('clear_vod_playback_cache', exc)
    # `live_capture` memoises a confirmed-live YouTube answer for 45 s (one
    # extract per handle per window instead of one per consumer). Same reason as
    # above: a test that resolved "@somechannel" made the NEXT test see a memo
    # hit and record zero extracts where it asserts exactly one - measured
    # 2026-10-27 in test_live_upcoming_no_egress.
    try:
        from services import live_capture

        live_capture.clear_youtube_live_memo()
    except Exception as exc:  # noqa: BLE001 - module not importable in some shards
        _note_optional_failure('clear_youtube_live_memo', exc)


# --- one pytest session per temp root ----------------------------------------
# The session teardown wipes every scratch dir under the temp root, which is
# correct for ONE session and destroys another one's live dirs. Measured
# 2026-11-08 with two suites running at once: test_archive_enrich_v2 raised
# FileNotFoundError on 'G:\\watcher-state\\cache\\tmp\\archive-enrich-v2-*/transcribe-1.mp4'
# -- mkdtemp(prefix="archive-enrich-v2-") at MODULE IMPORT lands under the temp
# root, and the OTHER session's end-of-session wipe deleted it mid-test. Green
# alone, red in company: three of the eight failures in that slice were this.
# The owner's rule is also one heavy job at a time, so serialising is the
# intended shape, not a workaround.
_SUITE_LOCK = Path(tempfile.gettempdir()) / ".vodrip-pytest-suite.lock"
# Shorten with VODRIP_PYTEST_SUITE_WAIT_S for a probe that touches no scratch
# while a full run holds the lock: it still WAITS and still says so, it just does
# not sit behind the whole suite.
# 120 s, NOT 600: measured 2026-11-08, two overlapping sessions made the second one
# wait inside a fixture while pytest.ini's `timeout = 180` fired, and the run died
# silently (exit 1, no summary). A wait that cannot finish before the per-test
# deadline is not a wait, it is a silent death - so the wait gives up first and
# prints its message (the run continues on its own scratch).
_SUITE_LOCK_WAIT_S = float(os.environ.get("VODRIP_PYTEST_SUITE_WAIT_S", 120.0))
_suite_lock_held = False


def _pid_alive(pid: int) -> bool:
    """True when `pid` names a LIVE process. NEVER os.kill on Windows.

    `os.kill(pid, 0)` is not a liveness test on Windows: CPython routes it to
    TerminateProcess, so a "is the lock holder alive?" question would KILL the
    holder -- and a recycled pid makes that an innocent process, including the
    owner's running app. (backend/services/photon_asr.py:863 documents the same
    trap.) Two tests raised SystemError from it; the tests were the symptom.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False  # gone, or not ours to ask about
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except (ImportError, OSError, AttributeError, ValueError):
            return True  # cannot ask: assume alive, never steal a live lock
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _acquire_suite_lock(wait_s: float | None = None) -> bool:
    """Take the box-wide suite lock, or give up after `wait_s` and say so.

    Never fails a run: a stuck lock must not become a stuck gate (AGENTS.md, "a
    gate that cannot print a verdict is not a gate"). It waits because the other
    session's wipe is seconds away, then proceeds with its own scratch anyway.
    """
    global _suite_lock_held
    deadline = time.monotonic() + (_SUITE_LOCK_WAIT_S if wait_s is None else wait_s)
    announced = False
    while True:
        try:
            fd = os.open(_SUITE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = 0
            try:
                holder = int((_SUITE_LOCK.read_text() or "0").split()[0])
            except (OSError, ValueError, IndexError):
                holder = 0
            if holder and not _pid_alive(holder):
                try:
                    _SUITE_LOCK.unlink()  # a killed session's stale lock
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                print("conftest: another pytest session (pid %s) still holds %s "
                      "after %ss; running anyway -- its teardown can wipe this "
                      "session's scratch dirs" % (holder or "?", _SUITE_LOCK,
                                                  int(wait_s or _SUITE_LOCK_WAIT_S)))
                return False
            if not announced:
                print("conftest: waiting for the other pytest session (pid %s) "
                      "to finish; one suite at a time on this box" % (holder or "?"))
                announced = True
            time.sleep(2.0)
            continue
        else:
            with os.fdopen(fd, "w") as fh:
                fh.write("%d %d\n" % (os.getpid(), int(time.time())))
            _suite_lock_held = True
            return True


def _release_suite_lock() -> None:
    global _suite_lock_held
    if not _suite_lock_held:
        return
    _suite_lock_held = False
    try:
        _SUITE_LOCK.unlink()
    except OSError:
        pass


# A listener watchdog is a process-lifetime daemon thread whose ONLY action is
# `os._exit(1)` (backend/run.py::_start_listener_watchdog). A test that starts
# one and walks away does not just leak a thread: `_fast_watchdog` in
# tests/test_run_listener_watchdog.py monkeypatches the grace, the interval, the
# strike count AND `os._exit`, so when monkeypatch restores them the leaked
# thread reads the REAL values back and calls the REAL `os._exit(1)` inside the
# pytest process. MEASURED 2026-11-08: `pytest backend/tests` died silently
# (exit code 1, no traceback, no summary) at 57-84 % of the run, three times,
# always ~75 s after that module ran: the run never reaches a summary because
# the leak ends the process, not the test.
#
# The guard is mechanical and repo-wide: any test that leaves a NEW
# `listener-watchdog` thread still ABLE to exit the process fails, naming
# itself, and every watchdog is disarmed so it cannot kill a later test (or the
# session). `run.py` exposes `_stop_listener_watchdogs()` for it and attaches the
# stop Event to the thread; the handle `_start_listener_watchdog` returns is the
# intended, per-call fix.
def _listener_watchdogs() -> set:
    return {t for t in threading.enumerate() if t.name == "listener-watchdog"}


def _watchdog_is_disarmed(thread) -> bool:
    """True when the watchdog can no longer end this process.

    The Event is attached to the thread by `run._start_listener_watchdog`; a
    thread without one is from a build that handed the caller no handle, which
    is the defect itself. Liveness is deliberately NOT the test: a disarmed
    thread may still be unwinding a probe, and its stop flag already forbids the
    `os._exit` — a stopped-and-still-unwinding watchdog is harmless.
    """
    stop = getattr(thread, "stop_event", None)
    return stop is not None and stop.is_set()


def _disarm_every_listener_watchdog() -> int:
    """Stop every watchdog started by every imported copy of run.py."""
    stopped = 0
    for module in list(sys.modules.values()):
        stop_all = getattr(module, "_stop_listener_watchdogs", None)
        if not callable(stop_all):
            continue
        try:
            stopped += int(stop_all() or 0)
        except Exception as exc:  # noqa: BLE001 - the guard must never mask the test
            _note_optional_failure(
                f"stop_listener_watchdogs:{getattr(module, '__name__', '?')}", exc
            )
    return stopped


@pytest.fixture(autouse=True)
def _no_listener_watchdog_outlives_its_test():
    before = _listener_watchdogs()
    yield
    leaked = [t for t in _listener_watchdogs() - before if not _watchdog_is_disarmed(t)]
    if not leaked:
        return
    stopped = _disarm_every_listener_watchdog()
    pytest.fail(
        "this test left %d listener-watchdog thread(s) able to exit the process "
        "(disarmed %d now): run._start_listener_watchdog returns the Event that "
        "stops the thread — set it in a finally/fixture. A live watchdog reads "
        "the real _WATCHDOG_* values after monkeypatch restores them and calls "
        "the real os._exit(1) ~75 s later, which kills the whole pytest process "
        "with exit code 1 and no summary (measured 2026-11-08)."
        % (len(leaked), stopped)
    )


@pytest.fixture(autouse=True)
def _no_global_gate_outlives_its_test():
    """A test that trips a global cooldown must not leave it armed for others.

    `kick_gate` and `yt_gate` are PROCESS-WIDE fuses: one test classifies a 403
    as a Cloudflare event and arms a 35 s freeze, and every later test that
    touches Kick or reads a platform's presence inherits it. Measured 2026-11-08
    in a full run (3 210 passed): `test_kick_requests_carry_bridge_cookies` died
    with `KickGateError: frozen for 35s`, and `test_cookie_auto_import.py::
    test_nothing_to_do_makes_no_request_at_all` reported `ok=False` because a
    GATED platform is force-refreshed by `_stale_or_gated` -- the same fuse seen
    from a different file, three files apart from the test that set it. Both are
    green in their own file, which is what a leaked fuse looks like.

    Cleared AFTER each test, not before: the test that trips it keeps its own
    behaviour (several arms pin the cooldown), and the next one starts clean.
    """
    yield
    for module_name, clearer in (
        ("services.kick_gate", "clear_kick_gate"),
        ("services.yt_gate", "clear_youtube_gate"),
    ):
        module = sys.modules.get(module_name)
        fn = getattr(module, clearer, None) if module else None
        if fn is None:
            continue
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - teardown must not mask the result
            _note_optional_failure(f'{module_name}.{clearer}', exc)


# ---------------------------------------------------------------- wall clock
# A SUITE THAT CANNOT FINISH MUST NOT PARK. Measured 2026-11-12 (watcher commit
# DM dm-072bea6883679e62e7f4): `pytest tests/test_transcribe_shards.py -m real`
# sat 601 s with 1.61 GB of private commit and no CPU progress at 81 % commit
# charge, so the pagefile served every other process and the owner felt it as a
# freeze. `pytest.ini`'s `timeout = 180` (`timeout_method = thread`) cannot
# cover that shape: it clocks a TEST, not collection, not an import, not a
# session fixture waiting on the suite lock, and a thread cannot interrupt a
# native call at all. Proven on this box: a 5 s `--timeout` stopped a parked
# `subprocess.wait` in 6.6 s, so the plugin works and the budget was elsewhere.
#
# So the process carries its OWN ceiling: one daemon thread armed at import,
# `os._exit(3)` when the whole run exceeds `VODRIP_PYTEST_MAX_WALL_S` (default
# 900 s, well above the 76 s happy slice and the 180 s per-test clock). It
# prints the stack of every thread before it exits, so the park names itself
# instead of being inferred from a DM. `VODRIP_PYTEST_MAX_WALL_S=0` disarms it.
def _arm_suite_wall_clock() -> None:
    import os as _os
    import threading as _threading

    try:
        budget = float(_os.environ.get("VODRIP_PYTEST_MAX_WALL_S", "900") or 0)
    except ValueError:
        budget = 900.0
    if budget <= 0:
        return

    def _refuse() -> None:
        import faulthandler as _faulthandler
        import traceback as _tb

        try:
            sys.stderr.write(
                f"\n=== VODRIP pytest wall clock: {int(budget)} s exceeded — refusing to park ===\n"
            )
            _faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        except Exception:  # noqa: BLE001 - the exit must not depend on printing
            _tb.print_exc()
        sys.stderr.flush()
        _os._exit(3)

    timer = _threading.Timer(budget, _refuse)
    timer.daemon = True
    timer.start()


_arm_suite_wall_clock()

# --- opt-in per-test wall deadline -------------------------------------------
# Many TestClient calls in this suite carry no per-call timeout, so a wedged
# route parks the whole run with no verdict. pytest-timeout's thread method
# cannot interrupt a native call, so arm ONE watchdog around the whole test
# protocol instead. It is OFF unless VODRIP_TEST_DEADLINE_SEC is set; an
# ordinary suite then pays nothing for it.
def _deadline_log_path() -> str:
    """Where the deadline guard writes its report (an artifact, never a buffer)."""
    import tempfile as _tempfile

    return os.environ.get("VODRIP_TEST_DEADLINE_LOG") or os.path.join(
        _tempfile.gettempdir(), "vodrip-test-deadline.log"
    )


def _deadline_seconds() -> float | None:
    """Parsed per-test deadline in seconds, or None when the guard is off."""
    raw = os.environ.get("VODRIP_TEST_DEADLINE_SEC")
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise ValueError(
            f"VODRIP_TEST_DEADLINE_SEC must be a number of seconds, got {raw!r}"
        ) from exc
    return seconds if seconds > 0 else None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Refuse to let one test park the suite when a deadline is configured."""
    deadline = _deadline_seconds()
    if deadline is None:
        return (yield)

    import faulthandler

    def _expire() -> None:
        # The report must survive pytest's OWN capture. MEASURED 2026-11-27: a
        # hung test under VODRIP_TEST_DEADLINE_SEC=2 exited 4 with an EMPTY
        # output file -- pytest's default capture mode redirects the OS-level
        # fd 2 (not just `sys.stderr`), so `os.dup(2)` was still the capture
        # file and `os._exit` skipped the teardown that would have replayed it.
        # The guard therefore writes an artifact file whose path the operator
        # can read, and also tries fd 2 for the `-s` / console case.
        message = (
            f"=== VODRIP per-test deadline: {item.nodeid} exceeded "
            f"{deadline:g} s - refusing to park ===\n"
        )
        try:
            with open(_deadline_log_path(), "a", encoding="utf-8") as log:
                log.write(message)
                log.flush()
                faulthandler.dump_traceback(file=log, all_threads=True)
                log.flush()
        except OSError:
            pass
        try:
            os.write(2, message.encode("utf-8", "replace"))
        except OSError:
            pass
        os._exit(4)

    timer = threading.Timer(deadline, _expire)
    timer.name = "vodrip-test-deadline"
    timer.daemon = True
    timer.start()
    try:
        return (yield)
    finally:
        timer.cancel()
