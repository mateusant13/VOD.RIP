"""Single gate for all yt-dlp — blocks getpot_wpc (Chrome); allows bgutil PO plugin.

Also decides the remote n-challenge solver grant (`remote_components`), which
is ON by default (measured 2026-10-31) and reverted only by
`VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER=0`.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from services import rl_counter
from services import ytdlp_env  # noqa: F401
from services import ytdlp_outcomes

logger = logging.getLogger(__name__)

# Ceilings for admission waits. A holder that has not handed its turn
# back by the deadline is wedged, not merely slow; refuse instead of
# inheriting the holder's hang.
GATE_WAIT_CEILING_SEC = 30.0  # slowest healthy turn measured here was 21.2 s
LANE_LOCK_CEILING_SEC = 10.0  # gate already granted; a second holder is a leaked grant


class YtdlpAdmissionRefused(RuntimeError):
    """A bounded admission wait expired; the caller must fail, not wait on."""


def _refuse_admission(waiter: str, holder: str, elapsed: float, ceiling: float) -> YtdlpAdmissionRefused:
    logger.error(
        "wait_refused: waiter=%s holder=%s elapsed=%.1fs ceiling=%.1fs",
        waiter, holder or "unknown", elapsed, ceiling,
    )
    return YtdlpAdmissionRefused(
        f"{waiter}: {holder or 'unknown'} held admission {elapsed:.1f}s "
        f"(ceiling {ceiling:.1f}s)"
    )


def _acquire_lane(lock: threading.Lock, waiter: str) -> None:
    """Take a lane lock with a ceiling; a leaked grant cannot park a caller."""
    started = time.monotonic()
    if not lock.acquire(timeout=LANE_LOCK_CEILING_SEC):
        raise _refuse_admission(
            waiter, "leaked grant", time.monotonic() - started,
            LANE_LOCK_CEILING_SEC,
        )


# --- priority gate -----------------------------------------------------------
#
# MEASURED DEFECT this addresses: yt-dlp egress had no priority at all. The
# comment that used to sit here recorded the gap verbatim -- "Why no
# priority/bounded acquire here: a plain Lock has no priority" -- and the log
# shows the cost. `rate_budget: pacing yt-dlp yt_channel_list for 21.2s` recurs
# throughout tmp/vodrip-devall-api.log at the learned 4.04 rpm ceiling, and in
# the same window a real preview session measured `server_ms=22875`. A
# background caller that finishes a slice and immediately re-offers work wins
# every race against a preview that is already waiting, so the preview never
# gets a turn.
#
# WHAT THIS DOES *NOT* DO, deliberately:
#   * It does NOT time out a holder, and it does NOT preempt one. A 2-hour VOD
#     legitimately holds yt-dlp for minutes; a bounded acquire that failed it
#     would break real downloads, and nothing here interrupts a running
#     holder. Priority applies only at the instant the gate is GRANTED, which
#     is what makes it safe to let a live download finish in peace. The
#     pathological holder (a 0 B/s stall) stays DownloadManager's job
#     (STALL_WATCHDOG_SEC = 90s), which is the right mechanism for that.
#   * It does NOT starve background work. Arrival order is kept within a
#     class, so a walk with real work still runs it. The defect is a caller
#     that re-offers forever and a user who never gets a turn -- not
#     background work itself.
#   * It does NOT change the two-lane lock split. YTDLP_EXTRACT_LOCK and
#     YTDLP_CHANNEL_LOCK stay two distinct real locks, as
#     backend/tests/test_ytdlp_guard.py and the import-time assert in
#     ytdlp_hls.py require. This gate is the ADMISSION point in front of
#     them, not a replacement for them.
class _PriorityGate:
    """One-at-a-time admission that grants to the best WAITING caller.

    ``kind`` is ``"interactive"`` (a person is waiting on it: the preview
    resolve) or anything else -- ``background`` and ``download`` share the low
    class, because a long VOD download is exactly the holder that must not be
    cut off by either. FIFO within a class.
    """

    INTERACTIVE = "interactive"

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._busy = False
        self._waiters: list = []  # list[[is_high, seq]] in arrival order
        self._seq = 0
        # WHO holds the gate, and since when. Without this, "the VOD preview
        # took 8 s to become ready" cannot be split into "waited for the lock"
        # vs "did the work" - and those two have opposite fixes.
        self._holder_kind = ""
        self._holder_since = 0.0
        # The LAST holder survives its release: an interactive caller that
        # waits through a whole background turn must be able to name who held
        # the gate for it, and by the time it is granted that holder is gone.
        self._last_holder_kind = ""
        self._last_held_ms = 0

    def reset(self) -> None:
        """Test-only: drop waiter bookkeeping. Never releases a live holder."""
        with self._cond:
            self._waiters.clear()
            self._seq = 0

    @contextlib.contextmanager
    def acquire(self, kind: str = "background"):
        high = kind == self.INTERACTIVE
        waited_from = time.monotonic()
        with self._cond:
            self._seq += 1
            ticket = [high, self._seq]
            self._waiters.append(ticket)
            try:
                while True:
                    # THE RULE, in one place: when the gate is free, it goes to
                    # the EARLIEST-WAITING interactive caller if any is queued,
                    # otherwise to the earliest waiter of any class.
                    #
                    # Deliberately NOT "an interactive that arrived before me":
                    # a background walk that was already queued must still yield
                    # to a preview that arrives while it waits. That re-offering
                    # walk is the measured defect -- it wins the next grant every
                    # time otherwise, and the owner's preview never gets a turn.
                    head_high = next(
                        (w for w in self._waiters if w[0]), None
                    )
                    winner = head_high if head_high is not None else (
                        self._waiters[0] if self._waiters else None
                    )
                    if not self._busy and winner is ticket:
                        self._waiters.remove(ticket)
                        self._busy = True
                        waited_ms = (time.monotonic() - waited_from) * 1000.0
                        if high and waited_ms >= 250.0:
                            # MEASURED QUESTION this answers: a Twitch VOD
                            # preview reported session_ready open_ms=6170..8070
                            # while its own POST answered in 328-625 ms. Either
                            # the mux waited this long for the gate (a fixable
                            # queueing defect) or it worked this long (a
                            # different problem). One line, only when it hurts.
                            logger.info(
                                "ytdlp gate: interactive waited %dms held=%s held_ms=%d",
                                int(waited_ms),
                                self._last_holder_kind or self._holder_kind or "none",
                                self._last_held_ms,
                            )
                        self._holder_kind = kind
                        self._holder_since = time.monotonic()
                        break
                    # WAIT UNTIL NOTIFIED, not until a 20 ms timer fires. The
                    # gate has exactly two state changes that can grant a turn
                    # -- ``_busy`` going False (``_release_turn``) and a ticket
                    # leaving the queue (the ``except`` above) -- and BOTH call
                    # ``notify_all()`` while holding this condition, so there
                    # is no transition a parked waiter can miss. Measured
                    # 2026-11-05: the old ``wait(0.02)`` burned 395 wakeups
                    # across the five guard test files (37 tests, 14.0 s) for
                    # zero extra grants, i.e. 50 pointless wakeups/s per parked
                    # caller.
                    if ticket not in self._waiters:
                        # reset() is test-only and must never be called with a
                        # waiter parked; say so instead of parking forever.
                        raise RuntimeError(
                            "ytdlp gate: waiter ticket dropped while waiting "
                            "(reset() called with a live waiter)"
                        )
                    elapsed = time.monotonic() - waited_from
                    if elapsed >= GATE_WAIT_CEILING_SEC:
                        raise _refuse_admission(
                            f"gate/{kind}", self._holder_kind or "unknown",
                            elapsed, GATE_WAIT_CEILING_SEC,
                        )
                    self._cond.wait(GATE_WAIT_CEILING_SEC - elapsed)
            except BaseException:
                if ticket in self._waiters:
                    self._waiters.remove(ticket)
                self._cond.notify_all()
                raise
        grant = _Grant(self, kind)
        try:
            yield grant
        finally:
            grant.release()

    def _release_turn(self, kind: str) -> None:
        """Free the slot at the end of a turn, however that turn ended.

        Called by ``_Grant.release`` and therefore at most once per grant, so
        a holder that gave the slot up early (the byte-transfer case) and a
        later holder cannot free each other's turn.
        """
        with self._cond:
            self._busy = False
            if self._holder_since:
                self._last_holder_kind = self._holder_kind
                self._last_held_ms = int((time.monotonic() - self._holder_since) * 1000.0)
            self._holder_kind = ""
            self._holder_since = 0.0
            self._cond.notify_all()


class _Grant:
    """One granted turn of the gate, releasable early exactly once.

    The gate is deliberately non-preemptive, but a holder is allowed to give
    its turn back before its ``with`` block ends: a byte transfer can last
    minutes and it is the transfer, not the extract, that must not own the
    slot. ``release()`` is idempotent so the context manager's ``finally``
    and an early release cannot both free the same turn.
    """

    __slots__ = ("_gate", "_kind", "_released", "_lock")

    def __init__(self, gate: "_PriorityGate", kind: str) -> None:
        self._gate = gate
        self._kind = kind
        self._released = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._gate._release_turn(self._kind)


class _Admission:
    """A guarded call's turn: the priority grant plus its lane lock.

    Both are given back together and at most once. ``on_progress`` is installed
    as the FIRST yt-dlp progress hook, so a caller that transfers bytes frees
    the slot the moment the transfer begins instead of holding the only
    admission slot for the length of a multi-GB download.
    """

    __slots__ = ("_lane", "_grant", "_lock", "_released")

    def __init__(self, lane, grant: _Grant) -> None:
        self._lane = lane
        self._grant = grant
        self._lock = threading.Lock()
        self._released = False

    def on_progress(self, event: dict | None) -> None:
        if (event or {}).get("status") == "downloading":
            self.release()

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        # Lane first: a waiter that was granted in the meantime must find the
        # lane lock free, or it would sit on a slot it cannot use.
        self._lane.release()
        self._grant.release()


#: Shared admission point in front of the two lane locks.
priority_lock = _PriorityGate()


# The two lane locks stay real, distinct threading.Lock objects: the extract
# lane and the channel-listing lane remain separate mutexes. This change is
# about WHO GETS THE NEXT TURN, not about merging the lanes.
_YTDLP_LOCK = threading.Lock()
_YTDLP_CHANNEL_LOCK = threading.Lock()

_FORBIDDEN_PLUGIN_MARKERS = ("getpot_wpc", "getpot-wpc")
_BLOCKED_YOUTUBE_KEYS = frozenset()
_YTDLP_FORBIDDEN_PLUGIN_CACHED: bool | None = None


def _forbidden_plugin_present() -> bool:
    global _YTDLP_FORBIDDEN_PLUGIN_CACHED
    if _YTDLP_FORBIDDEN_PLUGIN_CACHED is not None:
        return _YTDLP_FORBIDDEN_PLUGIN_CACHED
    try:
        from yt_dlp.plugins import directories as plugin_dirs

        roots = plugin_dirs()
    except Exception as exc:  # noqa: BLE001 - a probe that cannot run is not a verdict
        # A failed probe used to be cached as a CLEAN verdict for the life of the
        # process, so `assert_ytdlp_safe()` could never refuse on this path again.
        # Not caching is the honest state: the next call re-probes.
        logger.warning("yt-dlp plugin probe failed (%s); not caching a clean verdict", exc)
        return False
    probe_complete = True
    for root in roots:
        try:
            base = Path(root)
            if not base.is_dir():
                continue
            for entry in base.iterdir():
                name = entry.name.lower()
                if any(marker in name for marker in _FORBIDDEN_PLUGIN_MARKERS):
                    _YTDLP_FORBIDDEN_PLUGIN_CACHED = True
                    return True
        except OSError as exc:
            # One unreadable root is not proof the others are clean either: defer
            # the verdict so a later call can finish the walk.
            probe_complete = False
            logger.warning(
                "yt-dlp plugin root %r unreadable (%s); not caching a clean verdict", root, exc)
            continue
    if probe_complete:
        _YTDLP_FORBIDDEN_PLUGIN_CACHED = False
    return False


# The ping is a network round trip with a 1.5 s timeout, and it used to run TWICE
# per `sanitize_ytdlp_opts` - i.e. per yt-dlp invocation. Measured 2026-11-04 by
# the runtime audit lane (runs/optimization-runtime.md R01): `pot_ping_down`
# 1500 ms, and `sanitize_ytdlp_opts` cost 3004.6 ms cold against a closed POT
# port, on the boot path where the POT server has not started yet. A ping answer
# is a property of the machine, not of the options dict, so it is memoised: 30 s
# while the server answers, 5 s while it does not (a restart must be seen fast).
_POT_PING_TTL_UP_S = 30.0
_POT_PING_TTL_DOWN_S = 5.0
_pot_auto_cache: Optional[tuple[float, bool]] = None


def reset_pot_auto_cache() -> None:
    """Forget the memoised ping (tests, and after a POT service restart)."""
    global _pot_auto_cache
    _pot_auto_cache = None


def _pot_auto_enabled() -> bool:
    global _pot_auto_cache
    now = time.monotonic()
    cached = _pot_auto_cache
    if cached is not None:
        ttl = _POT_PING_TTL_UP_S if cached[1] else _POT_PING_TTL_DOWN_S
        if now - cached[0] < ttl:
            return cached[1]
    try:
        from services.youtube_pot_service import pot_service_ping

        up = bool(pot_service_ping())
    except Exception:
        up = False
    _pot_auto_cache = (now, up)
    return up


def assert_ytdlp_safe() -> None:
    """Fail fast if getpot_wpc PO plugin is installed (spawns headless Chrome)."""
    if _forbidden_plugin_present():
        raise RuntimeError(
            "yt-dlp getpot_wpc plugin must not be installed — it spawns headless Chrome",
        )


# --- remote challenge solver (yt-dlp "remote components") -------------------
#
# WHAT THIS IS. YouTube gates its adaptive (audio-only) streams behind an
# "n challenge" that must be solved by EXECUTING JavaScript. yt-dlp ships the
# `core` half of the solver locally but NOT the `lib` half, so out of the box
# the challenge cannot be solved and every audio-only itag (140/251) drops out
# of the format list. The observable symptom was that the transcription lane
# fell through `bestaudio` to muxed itag 18 and fed h264 video to a speech
# recogniser (see archive_ytdlp._AUDIO_ONLY_FORMAT_SPEC).
#
# THE SECURITY CONSEQUENCE, PLAINLY: turning this on makes yt-dlp DOWNLOAD
# JavaScript from a remote source (a GitHub release asset) and EXECUTE it,
# with the local JS runtime (deno/node), during challenge solving. That is
# remote code execution by design. It is bounded — the asset URL is pinned to
# a yt-dlp-pinned version tag, and yt-dlp verifies the downloaded script
# against a hash that is vendored INSIDE the installed yt-dlp
# (jsc/_builtin/vendor/_info.py HASHES), refusing it on mismatch — but it is
# a real, permanent trust grant, not a toggle we can pretend is free.
#
# THE KNOB. `VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER` reads as what it does.
# It is deliberately named "execute" so nobody enables it by accident.
# THE DEFAULT IS ON, NOT OFF. UNSET MEANS ON — the default — because the
# measured decision on 2026-10-31 (AGENTS.md, "The knob") decided it that way:
# with the solver OFF, yt-dlp mints a muxed 360p URL whose `n=` is unsolved
# and the CDN answers 403 on it AND on the anonymized InnerTube tier, so every
# preview click fell to the window-HLS remux (measured 18.3 s to `canplay` on a
# 98%-CPU box; the card arm with the solver ON measured 2 131 ms). An earlier
# version of this comment said "(or unset — the default) forbids", which was
# false about its own default: `_env_flag(..., default=True)` below and the
# OFF-by-default wording contradicted each other, and following the comment
# would have flipped the default and cost previews 18.3 s of remux per click.
# THE THREE ARMS, EXPLICITLY:
#   unset              -> ON   (the measured default; deleting the var is NOT
#                              a revert any more, unlike before 2026-10-31)
#   1/true/yes/on      -> ON
#   0/false/no/off    -> OFF  (the ONE documented revert, and ONLY that)
# The OFF arm is not a hint: `_apply_remote_challenge_solver` OVERWRITES
# `remote_components` with [] and ALSO PURGES the cached solver scripts
# (`_purge_cached_solver_script`), because yt-dlp's `_cached_source` reads
# `<cachedir>/challenge-solver/{core,lib}.json` WITHOUT consulting
# `remote_components` — so clearing the key alone would stop the FETCH but keep
# EXECUTING the cached script, and "I set it to 0" would be a false claim.
# `test_remote_challenge_solver.py` asserts all three arms at the seam and
# pins the purge file list against the installed yt-dlp's own `ScriptType`
# values.
#
# RE-MEASURED 2026-10-06, and this line used to over-claim. It previously said
# the challenge "cannot be solved and every audio-only itag (140/251) drops
# out of the format list". Three arms on two real archived videos, all with
# remote_components == [] and cookiefile == None (solver OFF, no cookies):
#     Vja1Z1eoQrM (the video the original "0 audio-only itags" test used):
#         47 formats, 5 audio-only  ids 139 140 249 250 251   <- 140/251 PRESENT
#     ugqNqe-qaVo (11.92 h), three arms -- app defaults, cookies+extractor_args
#     stripped, and also http_headers stripped:
#         47 formats, 10 audio-only (139/140/249/250/251 + the -drc variants)
# An earlier measurement on this same box recorded 0 audio-only itags on ten
# real extracts, so SOMETHING changed - YouTube's gating, the yt-dlp build, or
# session state. Nothing measured here identifies which. So the claim is now
# scoped to what was seen, not to a mechanism nobody can reproduce:
# the transcription lane currently gets audio at 16 kHz mono WITHOUT this
# grant. Do not re-enable remote JS execution on the strength of the old
# sentence - re-run the format check first.
#
# WHY IT LIVES HERE AND NOT IN A CALLER. `sanitize_ytdlp_opts` is the function
# that already decides `fetch_pot`, and it runs on the single guarded egress
# seam, so a future refactor cannot quietly drop the option: the regression
# test asserts the EFFECTIVE opts at the seam, not a constant.

# Only the pinned GitHub release asset. `ejs:npm` would pull npm packages at
# solve time; it is deliberately NOT enabled — one source, one grant.
EJS_REMOTE_SOLVER_COMPONENTS = ("ejs:github",)

#: The two cache entries `_web_release_source` can leave behind, named after
#: yt-dlp's own `ScriptType` values (verified: ScriptType.LIB.value == 'lib',
#: ScriptType.CORE.value == 'core'; `cache.py::_get_cache_fn` writes
#: `<root>/<section>/<key>.json`). Both are remote-fetched JavaScript and both
#: are read back by `_cached_source`, which does not consult
#: `remote_components` — so revoking the grant has to remove both.
_EJS_CACHED_SOLVER_FILES = ("core.json", "lib.json")

_EXECUTE_REMOTE_SOLVER_ENV = "VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER"

_EJS_STATE_REPORTED: bool = False
_EJS_PURGE_DONE: bool = False


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def execute_remote_challenge_solver() -> bool:
    """Whether yt-dlp may download+execute the remote n-challenge solver.

    UNSET MEANS ON. This is a measured decision, recorded in AGENTS.md ("The
    knob"): on 2026-10-31, with the solver OFF, yt-dlp mints a muxed 360p URL
    whose ``n=`` is unsolved and the CDN answers 403 on it AND on the
    anonymized InnerTube tier, so every preview click fell to the window-HLS
    remux — measured 18.3 s to ``canplay`` on a 98%-CPU box; with it ON, the
    same tier answered 206 and the card arm measured 2 131 ms. So the default
    is ON and flipping it to OFF would cost previews that remux per click.

    THE THREE ARMS:
      * unset             -> ON  (the default; NOT a revert any more)
      * ``1/true/yes/on`` -> ON
      * ``0/false/no/off``-> OFF (the ONE documented revert, and ONLY that)

    The OFF arm is a real revert, not a hint: ``_apply_remote_challenge_solver``
    overwrites ``remote_components`` with ``[]`` so a caller cannot smuggle the
    grant back in, AND purges the cached ``challenge-solver/{core,lib}.json``
    scripts, because yt-dlp reads those back WITHOUT consulting
    ``remote_components``. "Off" therefore means no fetch and no execution.

    The knob stays one env var so "is this box executing remote JS?" is a
    one-line answer.
    """
    return _env_flag(_EXECUTE_REMOTE_SOLVER_ENV, default=True)


def _ejs_vendor_manifest() -> dict:
    """Pinned solver version + expected script hash from the INSTALLED yt-dlp.

    Read from the package so "what code ran" is answerable later: the version
    tag yt-dlp requests and the sha3-512 it verifies the download against both
    come from here, not from us.
    """
    try:
        from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info

        return {
            "version": _info.VERSION,
            "lib_min_hash": _info.HASHES.get("yt.solver.lib.min.js", ""),
        }
    except Exception:  # pragma: no cover - yt-dlp internals moved
        return {}


def _report_ejs_state_once() -> None:
    """Log the resolved component/version/hash exactly once per process.

    This is the audit line: it names the source, the pinned version and the
    hash that gates the download, so a log search answers "did this box
    execute remote JS, and which bytes?".
    """
    global _EJS_STATE_REPORTED
    if _EJS_STATE_REPORTED:
        return
    _EJS_STATE_REPORTED = True
    if not execute_remote_challenge_solver():
        logger.info(
            "yt-dlp remote challenge solver DISABLED (%s=0; UNSET WOULD BE ON "
            "— the 2026-10-31 measured default) — n-challenge stays unsolved, "
            "audio-only formats absent",
            _EXECUTE_REMOTE_SOLVER_ENV,
        )
        return
    man = _ejs_vendor_manifest()
    logger.warning(
        "yt-dlp remote challenge solver ENABLED: yt-dlp will DOWNLOAD and "        "EXECUTE JavaScript from github.com/yt-dlp/ejs releases (v%s) to solve "
        "YouTube's n-challenge. Expected lib.min.js sha3-512=%s. Turn off with "
        "%s=0.",
        man.get("version", "unknown"),
        (man.get("lib_min_hash") or "unknown")[:16],
        _EXECUTE_REMOTE_SOLVER_ENV,
    )


def _apply_remote_challenge_solver(out: dict[str, Any]) -> dict[str, Any]:
    """Set (or clear) `remote_components` on the effective yt-dlp opts.

    Always writes the key — enabled OR disabled — so a caller that previously
    set `remote_components` cannot smuggle it past the seam, and so the
    disabled state is explicit rather than "whatever the caller passed".

    WHEN DISABLED, IT ALSO PURGES THE CACHED SOLVER SCRIPTS. This is not
    decoration — it is what makes the documented revert real. yt-dlp caches
    BOTH halves of the challenge solver under
    `<cachedir>/challenge-solver/<script_type>.json` (ejs.py
    `_web_release_source` -> `ie.cache.store`), and its `_cached_source` reads
    them WITHOUT consulting `remote_components`. So `remote_components=[]`
    alone stops the FETCH but not the USE: a box where the solver ran once
    would keep executing the cached scripts, and "I set it to 0" would be a
    false claim. Purge makes off mean off.

    BOTH files, not just `lib.json`. `_iter_script_sources` yields
    PYPACKAGE -> CACHE -> BUILTIN -> WEB, so a cached entry outranks the
    vendored one, and `_web_release_source` is what wrote BOTH `core.json`
    and `lib.json` (it is called per `script_type`). Purging only `lib.json`
    would leave the box loading and executing a cached remote `core.js` while
    the operator was told the grant was fully off. The behavioural symptom
    hides it — the vendored `lib` stubs are 245-byte shims that need the npm
    package, so the n-challenge stays unsolved either way — which is exactly
    why the security claim has to be checked against the source order rather
    than against "did the formats come back".
    """
    _report_ejs_state_once()
    if execute_remote_challenge_solver():
        out["remote_components"] = list(EJS_REMOTE_SOLVER_COMPONENTS)
    else:
        out["remote_components"] = []
        _purge_cached_solver_script(out.get("cachedir"))
    return out


def _purge_cached_solver_script(cachedir: Any) -> None:
    """Delete yt-dlp's cached n-challenge solver script, best-effort.

    Only ever removes the TWO known files (`challenge-solver/core.json` and
    `challenge-solver/lib.json`) inside the cache dir yt-dlp itself would use,
    and nothing else — the same cache dir holds the po_token (`sigfuncs`) and
    the POT, and deleting those would break authentication. Never raises: a
    failure here must not break yt-dlp, it is logged and the run continues.
    Guarded to run once per process so a per-extract call does not stat the
    disk on every request.
    """
    global _EJS_PURGE_DONE
    if _EJS_PURGE_DONE:
        return
    _EJS_PURGE_DONE = True
    root: Optional[Path] = None
    try:
        if isinstance(cachedir, str) and cachedir:
            root = Path(cachedir)
        else:
            cache_home = os.environ.get("XDG_CACHE_HOME", "") or (
                os.path.join(Path.home(), ".cache")
            )
            root = Path(cache_home) / "yt-dlp"
        for name in _EJS_CACHED_SOLVER_FILES:
            target = root / "challenge-solver" / name
            if target.is_file():
                target.unlink()
                logger.info(
                    "yt-dlp: purged cached n-challenge solver script %s (solver "
                    "disabled; the grant is fully off, not just unfetched)",
                    target,
                )
    except OSError as exc:
        logger.warning("yt-dlp: could not purge cached solver script: %s", exc)


def sanitize_ytdlp_opts(opts: dict[str, Any]) -> dict[str, Any]:
    """Strip blocked keys; enable bgutil fetch_pot when the POT server is up.

    Also decides `remote_components` — the option that lets yt-dlp download and
    execute the remote n-challenge solver. See the block comment above it; the
    knob is VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER, where UNSET MEANS ON
    (measured 2026-10-31) and ONLY `=0` (or false/no/off) reverts.
    """
    out = dict(opts)
    ext = out.get("extractor_args")
    if not isinstance(ext, dict):
        ext = {}
    else:
        ext = dict(ext)
    yt = dict(ext.get("youtube") or {})
    for key in _BLOCKED_YOUTUBE_KEYS:
        yt.pop(key, None)
    clients = yt.get("player_client")
    if clients and (out.get("cookiefile") or out.get("cookiesfrombrowser")):
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

        compatible = [
            client for client in clients
            if client not in INNERTUBE_CLIENTS or INNERTUBE_CLIENTS[client]["SUPPORTS_COOKIES"]
        ]
        if compatible:
            yt["player_client"] = compatible
        else:
            yt.pop("player_client")
    pot_up = _pot_auto_enabled()          # ONE ping per call, not two
    yt["fetch_pot"] = ["auto"] if pot_up else ["never"]
    bgutil = dict(ext.get("youtubepot-bgutilhttp") or {})
    if pot_up:
        from services.youtube_pot_service import POT_DEFAULT_BASE

        bgutil.setdefault("base_url", [POT_DEFAULT_BASE])
    ext["youtube"] = yt
    if bgutil:
        ext["youtubepot-bgutilhttp"] = bgutil
    out["extractor_args"] = ext
    # A STALLED SOCKET MUST NOT PIN THE ONE YT-DLP SLOT. yt-dlp's own default
    # is no timeout at all, and the archive paths set 30 s by hand while the
    # INTERACTIVE metadata resolve (ytdlp_download.get_video_info) set none.
    # Measured 2026-11-01 in backend/logs/background.log: an interactive
    # holder logged at held_ms=301844 while another interactive caller waited
    # 422031 ms behind it - five minutes of a stalled read, not of work, with
    # every live warm and the whole background daemon queued behind the gate.
    # 30 s matches the value the archive paths already use; yt-dlp's retry
    # ladder still rides out a slow link, and an explicit per-call value wins.
    out.setdefault("socket_timeout", 30)
    return _apply_remote_challenge_solver(out)


_EXPECTED_YTDLP_MARKERS = (
    "not currently live",
    "this video is not available",
    "video unavailable",
    "sign in to confirm your age",
    "faça login para confirmar sua idade",
    "this live stream recording is not available",
    "começará em breve",
    "foi encerrado",
    "não está disponível",
)


_YTDLP_VIDEO_PREFIX_RE = re.compile(r"^\[[a-z0-9:_-]+\] [A-Za-z0-9_-]{6,}: ", re.I)


class _YtdlpConsoleLogger:
    """yt-dlp logger that keeps REAL errors visible but drops expected
    extractor failures (offline channel, deleted video, age gate) from the
    console — those are normal conditions surfaced in the UI/job rows.
    Warnings are deduped process-wide on the NORMALIZED message (video-id
    prefix stripped), so per-video repeats of the same environmental note
    (EJS "no JS runtime", GVS PO token, SABR/DRM skips) log once.

    WHY THE VOCABULARY IS A SEPARATE MODULE: an earlier version of this filter
    was a substring list (_EXPECTED_YTDLP_MARKERS) tested against the message.
    It did not match the messages that actually dominated the live error ring
    — of 500 retained records, 411 were yt-dlp errors and the highest-volume
    shapes ("This channel does not have a streams tab", "Unable to download
    API page: HTTP Error 404", "Faça login para confirmar que você não é um
    bot") were NOT in the list, so ~324 of them reached the ring as errors
    while genuinely expected conditions. services.ytdlp_outcomes is a closed
    vocabulary with anchored markers and, crucially, an `unknown` default: a
    line it does not recognise stays a real error and keeps its log record.

    Errors are counted per code (process-wide) so an operator can tell "the
    filter is working" from "yt-dlp went quiet" — a bare drop would make both
    look identical, which is the honesty discipline 3f4ceb9 applied to
    /api/asr/runtime."""

    _seen_warnings: set[str] = set()  # class-level: shared across instances
    _expected_counts: "collections.Counter[str]" = collections.Counter()

    def __init__(self) -> None:
        pass

    def debug(self, msg):
        pass

    def warning(self, msg):
        text = str(msg)
        if re.fullmatch(
            r'\[youtube(?::tab)?\] Preferring "[a-zA-Z-]+" translated fields\. '
            r'Note that some metadata extraction may fail or be incorrect\.',
            text,
        ):
            # The extractor is reporting the explicit VOD.RIP locale choice.
            logger.debug("yt-dlp: %s", text)
            return
        norm = _YTDLP_VIDEO_PREFIX_RE.sub("", text, count=1)
        if norm in self._seen_warnings:
            return
        self._seen_warnings.add(norm)
        logger.warning("yt-dlp: %s", text)

    def error(self, msg):
        text = str(msg)
        code = ytdlp_outcomes.classify(text)
        if ytdlp_outcomes.is_expected(code):
            type(self)._expected_counts[code] += 1
            logger.debug("yt-dlp expected error [%s]: %s", code, msg)
            return
        # NOT expected (or unrecognised): a real error. It keeps its log
        # record — the ring buffer's budget belongs to defects.
        logger.error("yt-dlp: %s", msg)

    @classmethod
    def expected_counts(cls) -> "collections.Counter[str]":
        """{outcome_code: times seen} since process start. A code absent here
        was never observed — which is NOT the same as a count of zero."""
        return collections.Counter(cls._expected_counts)


def ytdlp_console_logger():
    """A yt-dlp-compatible logger (debug/info/warning/error) for the `logger=`
    option that filters expected extractor failures from the console."""
    return _YtdlpConsoleLogger()


import functools as _functools
import shutil as _shutil


@_functools.lru_cache(maxsize=1)
def ytdlp_js_runtimes() -> dict[str, dict]:
    """Enable locally-available JS runtimes for yt-dlp's n-challenge solver.

    yt-dlp 2026.07.04 enables only deno by default; with no JS runtime the
    YouTube extractor warns on EVERY extract that formats may be missing
    (n-challenge unsolved). Node ships with any dev setup — enabling it
    recovers those formats. Deno stays first when installed (yt-dlp priority).
    """
    return {name: {} for name in ("deno", "node", "bun") if _shutil.which(name)}


    """A yt-dlp-compatible logger (debug/info/warning/error) for the `logger=`
    option that filters expected extractor failures from the console."""
    return _YtdlpConsoleLogger()


@contextlib.contextmanager
def guarded_youtube_dl(opts: dict[str, Any], kind: str = "background") -> Iterator[Any]:
    """Only supported way to construct YoutubeDL — one instance at a time.

    Instrumentation: this is the single funnel every YouTube metadata /
    download request passes through, so it is where the YouTube request
    count that yt_gate's rate-limit history reports comes from. One
    in-memory increment per context entry (see services.rl_counter) —
    the process-wide gate below already serializes construction, so this adds
    no contention and no DB write. yt-dlp's individual HTTP requests are
    NOT counted separately: they are invisible from here, and pretending
    otherwise would inflate the number a throttle is calibrated on.

    ``kind="interactive"`` marks the request as one a person is waiting on
    (the preview resolve). It draws from the USER rate-budget reserve and,
    at the lock, is granted ahead of any background walk that is already
    QUEUED. It never preempts a holder -- see ``_PriorityGate``.

    THE SLOT IS NOT HELD FOR BYTES. A guarded body that transfers (any
    ``download=True`` / ``ydl.download``) gives the slot and the lane lock
    back at the first ``downloading`` progress tick — after the extract that
    chose the formats, before a byte moves. Measured on this box: a 2.0 s
    transfer held the slot for the whole transfer and made a waiting
    interactive caller wait 1 766 ms; with this release the same probe waits
    0 ms. The extract itself is still fully serialized, which is what the
    gate exists to order.
    """
    import yt_dlp  # lazy: keeps yt-dlp (~0.5s) off the app import path

    assert_ytdlp_safe()
    safe = sanitize_ytdlp_opts(opts)
    safe.setdefault("logger", ytdlp_console_logger())
    safe.setdefault("js_runtimes", ytdlp_js_runtimes())
    rl_counter.count_request("youtube")
    with priority_lock.acquire(kind=kind) as grant:
        _acquire_lane(_YTDLP_LOCK, "lane/extract")
        admission = _Admission(_YTDLP_LOCK, grant)
        # First hook, so the slot is free the instant the transfer starts and
        # every caller hook still runs afterwards.
        safe["progress_hooks"] = [admission.on_progress, *(safe.get("progress_hooks") or [])]
        try:
            with yt_dlp.YoutubeDL(safe) as ydl:
                yield ydl
        finally:
            admission.release()


@contextlib.contextmanager
def guarded_youtube_dl_channel(
    opts: dict[str, Any], kind: str = "background"
) -> Iterator[Any]:
    """Flat channel playlists — the background enumeration path.

    Counted like guarded_youtube_dl: one in-memory increment per context
    entry, no DB write.

    It passes through the SAME priority gate as the extract path, while still
    holding its own distinct lane lock. The separate lane lock alone could
    never order the two: a walk holding its own lock and re-offering work never
    contends with a waiting preview at all, which is exactly how the preview
    ended up waiting on a 21.2 s rate-budget pace instead. A walk that is
    ALREADY running is still never interrupted, and an interactive request
    that arrives while it runs takes the very next grant.
    """
    import yt_dlp  # lazy

    assert_ytdlp_safe()
    safe = sanitize_ytdlp_opts(opts)
    safe.setdefault("logger", ytdlp_console_logger())
    safe.setdefault("js_runtimes", ytdlp_js_runtimes())
    rl_counter.count_request("youtube")
    with priority_lock.acquire(kind=kind) as grant:
        _acquire_lane(_YTDLP_CHANNEL_LOCK, "lane/channel")
        admission = _Admission(_YTDLP_CHANNEL_LOCK, grant)
        safe["progress_hooks"] = [admission.on_progress, *(safe.get("progress_hooks") or [])]
        try:
            with yt_dlp.YoutubeDL(safe) as ydl:
                yield ydl
        finally:
            admission.release()


#: Unchanged: two distinct real locks, as test_ytdlp_guard.py and the
#: import-time assert in ytdlp_hls.py both require.
YTDLP_EXTRACT_LOCK = _YTDLP_LOCK
YTDLP_CHANNEL_LOCK = _YTDLP_CHANNEL_LOCK


assert_ytdlp_safe()
out_never = sanitize_ytdlp_opts({
    "extractor_args": {"youtube": {"fetch_pot": ["auto"], "player_client": ["ios"]}},
})
assert out_never["extractor_args"]["youtube"]["fetch_pot"] in (["auto"], ["never"])
