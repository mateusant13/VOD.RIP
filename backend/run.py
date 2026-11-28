"""Launch script for the Python Kick & Twitch Downloader"""
import atexit
import errno
import faulthandler
import logging
import math
import socket
import sys
import subprocess
import os
import threading
import time
import traceback


# YTDLP_NO_PLUGINS=1 set in services/ytdlp_env.py — silences the
# bundled bgutil duplicate-register warning (PoTokenProvider BgUtilHTTP already
# registered) that fires when yt-dlp 2026.07.04 plugin discovery runs twice.
# getpot_wpc is still blocked by ytdlp_guard.assert_ytdlp_safe().
#
# THE BLAS THREAD COUNT IS A PRIVATE-COMMIT CEILING, NOT A TUNING KNOB, and it
# has to be set BEFORE the first numpy import (hence above the `services`
# imports). MEASURED 2026-11-10 on this box, same instrument, same interpreter:
#
#   bare python                                9.7 MB private commit
#   + `import numpy` (defaults, 20-core box) 630.5 MB   <- rss only 33.2 MB
#   + `import numpy`, OPENBLAS/OMP/MKL = 2    52.8 MB   <- rss 32.9 MB
#
# 577.7 MB of RESERVED-BUT-UNTOUCHED commit from OpenBLAS's per-thread buffers:
# the watcher's COMMIT DMs read that reservation as a backend "parked at 1.44 GB"
# while the API held 161 MB of resident memory (dm-f0bd864d28e157dd9555,
# dm-1f3d20c7df981c6c3f6b, dm-02e496da — three reports, one cause). The API's
# vector work is tiny (search rerank over a few thousand floats), so two BLAS
# threads cost nothing measurable in latency and remove the reservation.
# 2026-11-27: the declaration below was written when the API held ~161 MB and
# the 900 MB line covered the BLAS reservation. It no longer describes this
# process: live-caption translation imports torch here, and torch reserves
# per-thread arenas at IMPORT. MEASURED in a fresh process of this tree
# (psutil private commit): default import 1494.7 MB / 14 threads, with
# OMP_NUM_THREADS=1 + MKL_NUM_THREADS=1 set BEFORE import 881.2 MB / 1 thread,
# and `torch.set_num_threads(1)` AFTER import returns 0 MB (1494.7 MB stays).
# Declared ceiling with the pin: services/memory_ceiling.py (1200 MB).
for _blas_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                  "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_blas_var, "2")
del _blas_var

# Assignment, not setdefault: an inherited OMP setting must NOT win here, and
# this runs before any torch import. The detached archive worker is unaffected:
# worker_server._child_env() ASSIGNS 2 to all five BLAS vars for the child, so
# ASR keeps its own measured thread count.
for _api_var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_api_var] = "1"
del _api_var

from services import loop_beat as _loop_beat
from services import memory_ceiling as _memory_ceiling
from services import hidden_spawn
from services import ytdlp_env  # noqa: F401
from services.ytdlp_guard import assert_ytdlp_safe


def _install_fast_win32_ver() -> None:
    """Stop the boot path from shelling out to `cmd /c ver`.

    MEASURED 2026-11-26 in `backend/logs/api-seat.log`: two `EVENT LOOP LAG`
    events at boot, 1 250 ms and 6 266 ms, both with the stack
    `uvicorn/server.py is_windows -> platform.system() -> uname -> win32_ver ->
    _syscmd_ver -> subprocess.check_output`. CPython spawns `ver`, then
    `command /c ver`, then `cmd /c ver` to read a version string the OS already
    returns from `sys.getwindowsversion()`, which is what every consumer of
    `platform` actually needs.

    This REPLACES memoising `platform.win32_ver()`: a memo still pays the spawn
    once, and `test_boot_platform_probe_never_shells_out` counts spawns.
    """
    if sys.platform != "win32":
        return
    import platform as _platform

    if getattr(_platform._syscmd_ver, "_vodrip_fast_ver", False):
        return
    _wv = sys.getwindowsversion()

    def _fast_syscmd_ver(system="", release="", version="", supported_platforms=()):
        return ("Microsoft Windows", "Windows", "%d.%d.%d" % (_wv.major, _wv.minor, _wv.build))

    _fast_syscmd_ver._vodrip_fast_ver = True  # type: ignore[attr-defined]
    _platform._syscmd_ver = _fast_syscmd_ver
    _platform._uname_cache = None  # may have been filled by an earlier call


_install_fast_win32_ver()


logger = logging.getLogger(__name__)

# The ceiling above is a MEASUREMENT now, not a comment: one 60 s sample of this
# process's private commit, published by /api/health with the age of the sample.
_memory_ceiling.start(_memory_ceiling.DEFAULT_CEILING_MB)


def _install_fatal_hooks() -> None:
    faulthandler.enable(all_threads=True)

    def _excepthook(exc_type, exc, tb):
        print("\n===== UNCAUGHT EXCEPTION =====", flush=True)
        traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = _excepthook


# How long to leave a starting server alone, how often to look, and how many
# consecutive misses mean "this process no longer serves anything".
_WATCHDOG_GRACE_SEC = 60.0
_WATCHDOG_INTERVAL_SEC = 5.0
# How long the watchdog waits for the loop to start a trivial callback before it
# calls the loop BLOCKED. Two seconds is far longer than a healthy loop needs
# (microseconds) and far shorter than the 5 s tick, so a busy loop is detected
# without delaying the next probe.
_WATCHDOG_LOOP_ASK_SEC = 2.0
_WATCHDOG_STRIKES = 3
# The liveness budget for one probe. NOT a performance budget, and it must be
# longer than the app's own worst-case answer: the archive's sqlite busy_timeout
# is 10 s (`archive_db.py`) and /api/health runs its DB probe on a 2-worker pool,
# so two WAL-busy probes queue the next one for ~20 s. dev-all.mjs already has
# the scar for getting this wrong - a 2.5 s probe timeout force-killed a LIVE API
# mid-request and took six in-flight POST /api/preview/session sockets with it.
# Measured 2026-10-23 while adding this probe: one healthy /api/health took over
# 2 s on this governor-throttled box. 12 s + 3 strikes is ~50 s of continuous
# silence, which a working app cannot produce and a frozen one cannot escape.
_WATCHDOG_PROBE_TIMEOUT_SEC = 12.0


_PROBE_ANSWER = "answer"
_PROBE_REFUSED = "refused"
_PROBE_SILENT = "silent"


def _listener_socket_alive(
    listener: socket.socket | list[socket.socket] | None,
) -> bool:
    """Is the listening socket THIS process bound still open?

    This is the fact that separates a loop stall from a dead listener. A
    synchronous boot warm, a sqlite lock or a big query freezes the loop and
    makes every probe silent, but the socket we bound stays open. A process
    whose accept loop actually died has no listener: uvicorn closes the
    socket, `fileno()` goes to -1 and `getsockname()` raises.

    The dual-stack boot owns TWO sockets, and ANY of them still open means this
    process still serves an address a client can reach: a v6 half that died
    leaves `localhost` slow, not the app dead, and killing the process over it
    would turn a degraded preview into an outage. Only when no socket is left
    is there nothing to accept on.
    """
    if listener is None:
        return False
    sockets = listener if isinstance(listener, (list, tuple)) else [listener]
    for sock in sockets:
        try:
            if sock.fileno() >= 0 and sock.getsockname() is not None:
                return True
        except OSError:
            continue
    return False


def _next_strikes(
    verdict: str, listener_alive: bool, strikes: int, beat_moved: bool = False,
    loop_responsive: bool = False,
) -> int:
    """How many consecutive misses to hold after ONE probe.

    THE RULE: only a listener that is GONE may end the process. A miss while
    our socket is still open is a busy loop, never a dead one — killing it
    turns a transient 15 s warm/sqlite stall into a full outage for the owner
    (measured 2026-11-26: three 5 s strikes and `os._exit(1)` on a healthy
    process whose loop was inside boot work). The beat is still sampled and
    logged for diagnosis, but it is not the arbiter any more: a frozen beat
    with a live socket is a stall, and the work blocking it is bounded.

    The verdict stays honest in the other direction: a refused/silent probe
    WITH our socket closed is a listener that can never answer again, and it
    still strikes three times before the exit.

    A THIRD state exists and it is the one that wedged the owner's API twice on
    2026-11-26: the socket is still bound, the loop is still turning (the beat
    advanced across the probe), and the connection is accepted by the kernel yet
    never answered. `OSError: [WinError 64] ... finish_accept` closes asyncio's
    accept pipe, so `netstat` keeps reporting LISTENING and the event loop stays
    idle in `_poll` - while every new request hangs in the backlog. A moving beat
    plus a silent/refused probe is therefore NOT a stall: nothing in the loop is
    blocking the answer, the accept path is gone. That counts as a strike.
    """
    if verdict == _PROBE_ANSWER:
        return 0
    if not listener_alive:
        return strikes + 1
    if beat_moved:
        return strikes + 1
    # FOURTH STATE, measured 2026-11-26/27 and the reason this argument exists:
    # a FROZEN beat is two different faults. A busy loop cannot start a callback at
    # all (`loop_responsive` False: the sweep/extraction owns the loop thread, and
    # MEASURED 45 s of silence followed by a 200 in 17 ms), so it must not strike.
    # A wedged loop sits idle in `_poll` and runs a callback INSTANTLY while its
    # accept path is gone (MEASURED an hour of accepted-but-silent connections), so
    # it strikes: nothing in the loop is blocking, the listener just never answers.
    return strikes + 1 if loop_responsive else 0


def _probe_listener_detail(
    host: str, port: int, timeout: float | None = None
) -> str:
    """Same probe as `_probe_listener`, but naming WHY it did not answer.

    Both non-answer shapes must stay distinguishable: a refused connect means no
    listener at all (a zombie), an accepted-but-silent connect means the loop is
    blocked or starved (which the beat then rules on).
    """
    budget = _WATCHDOG_PROBE_TIMEOUT_SEC if timeout is None else timeout
    try:
        with socket.create_connection((host, port), timeout=budget) as sock:
            sock.settimeout(budget)
            sock.sendall(
                b"GET /api/health HTTP/1.0\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Connection: close\r\n\r\n"
            )
            head = sock.recv(64)
    except (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError):
        return _PROBE_REFUSED
    except OSError:
        # Timeout with the socket open: accepted, never answered.
        return _PROBE_SILENT
    return _PROBE_ANSWER if head.startswith(b"HTTP/") else _PROBE_SILENT


def _probe_listener(
    host: str, port: int, timeout: float | None = None
) -> bool:
    """Is the HTTP listener ANSWERING, or merely accepting into its backlog?

    A bare TCP connect is not a liveness test on this platform, and measuring
    that cost hours of owner-visible downtime (2026-10-23). The dev API was
    deaf: a plain socket connected in 0.7 ms, sent `GET /api/health` and read
    ZERO bytes for 15 s; uvicorn logged no request at all; two py-spy dumps 3 s
    apart showed the main thread frozen in
    `connection_made -> get_local_addr -> getsockname`. `socket.create_connection`
    answered "healthy" the whole time, because the kernel completes the
    handshake from the listen backlog without the process ever accepting it.
    So the watchdog could not fire, and the process sat there holding the
    archive DB while the owner's screen said the backend was down
    ("o backend sempre cai, nunca ta on como deve. tem algo esquisito").

    The probe therefore speaks HTTP/1.0 and needs a status line back. ANY
    status line counts - a 404 or a 500 is an answer, and this function must
    never be the thing that decides an app is dead for returning the "wrong"
    code. Only silence, a refused connect or a reset is a miss.
    """
    budget = _WATCHDOG_PROBE_TIMEOUT_SEC if timeout is None else timeout
    try:
        with socket.create_connection((host, port), timeout=budget) as sock:
            sock.settimeout(budget)
            sock.sendall(
                b"GET /api/health HTTP/1.0\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Connection: close\r\n\r\n"
            )
            head = sock.recv(64)
    except OSError:
        return False
    return head.startswith(b"HTTP/")


# ---------------------------------------------------------------------------
# Boot station: the listening socket is taken BEFORE the app is imported
# ---------------------------------------------------------------------------
#
# MEASURED 2026-11-01 in tmp/vodrip-devall-api.log: "Daemon warm:" 16 times in
# 70 minutes, "detached supervisor spawned" 34 times, "API won :7897" once.
# Every one of those boots ran the ENTIRE startup first - boot maintenance, the
# 45-channel live warm (135 platform fetches), two YouTube sync-warps, the ONNX
# model load, up to 20 000 embed-backfill segments - and only THEN reached
# uvicorn.run(), which imports `app:app` and binds. A process that loses that
# bind has already burned ~18 s of CPU and a warm storm on the machine the
# winner is trying to serve, ~14 times an hour.
#
# So the order is inverted: bind + listen here, hand the socket to uvicorn. A
# lost port now costs one syscall and exits before `app` is ever imported.
# The two BOOT_STATION counters make that provable from the log afterwards:
#   ok=1  this process owns the port and the warm work below is legitimately ours
#   ok=0  it exited without the port; `cpu_s` (process_time) is the proof that
#         the warm work was skipped rather than merely not logged
#
# uvicorn.Config("app:app", ...) does NOT import the app - that happens in
# Config.load(), inside Server.run(). Verified against uvicorn 0.34.2 here.

_BOOT_STATION = "BOOT_STATION"


def _boot_station(ok: bool, reason: str = "") -> None:
    """One line per boot attempt: did this process get a socket to serve?"""
    logger = logging.getLogger("VOD.RIP")
    cpu_s = time.process_time()
    if ok:
        logger.warning("%s ok=1 pid=%d cpu_s=%.1f", _BOOT_STATION, os.getpid(), cpu_s)
    else:
        logger.warning(
            "%s ok=0 pid=%d cpu_s=%.1f reason=%s",
            _BOOT_STATION,
            os.getpid(),
            cpu_s,
            reason or "unspecified",
        )


# MEASURED 2026-11-26 on this box, the owner's ">3 s preview in MY tab":
#   getaddrinfo("localhost") -> ::1 first, then 127.0.0.1 (19 ms)
#   netstat -> ONE listener, 127.0.0.1:<port>
#   raw connect to ::1:<port> -> ConnectionRefusedError after 2004 ms
#   curl /api/health -> 127.0.0.1 total 7.2 ms, localhost total 235.6 ms
# So a `localhost:` origin paid a ~200 ms connect tax on EVERY request while the
# page also polls, which is where the seconds came from. The answer is to serve
# the address the browser actually resolves: both loopback families, one port.
_LOOPBACK_V4 = "127.0.0.1"
_LOOPBACK_V6 = "::1"
# The default bind (VODRIP_BIND unset, or set to the same loopback name) is the
# only case that becomes dual-stack. Anything else the operator names - a host,
# 0.0.0.0, :: - keeps its exact previous meaning: one socket, that address.
_DUAL_STACK_DEFAULT_HOSTS = ("127.0.0.1", "localhost")


def _is_dual_stack_default(host: str) -> bool:
    """Is *host* the loopback default the dual-stack bind applies to?"""
    return (host or "").strip().lower() in _DUAL_STACK_DEFAULT_HOSTS


def _probe_address(host: str) -> str:
    """The ONE address a liveness probe dials for a bind *host*.

    Always the mandatory half. `localhost` and the wildcards answer on
    127.0.0.1, and the dual-stack default cannot live without it: probing ::1
    would report a healthy app as dead exactly when the v6 degrade fired, which
    is the one moment the watchdog must NOT strike.
    """
    if host in ("0.0.0.0", "::", "") or _is_dual_stack_default(host):
        return _LOOPBACK_V4
    return host


def _bind_listener(host: str, port: int) -> socket.socket:
    """Bind + listen, exclusively on Windows.

    Same address family rule, same inheritable flag, same default backlog (2048)
    as uvicorn's own ``Config.bind_socket``, with ONE deliberate difference on
    Windows: ``SO_EXCLUSIVEADDRUSE`` instead of ``SO_REUSEADDR``.

    measured 2026-11-05 on this box: THREE ``run.py`` processes held
    ``LISTEN 127.0.0.1:7897`` at once (pids 37780 up 751 s and wedged, 27484 up
    137 s, 31460 up 12 s) after the dev supervisor reloaded the API, and a plain
    probe then took three shapes:
      * ``curl 127.0.0.1:7897/api/health`` -> 200 in 5 ms (a healthy sibling)
      * the same URL -> no answer for 60 s at 0.0 % CPU (the wedged sibling)
      * ``urllib`` -> WinError 10061 refused (the kernel routed to a dead one)
    On Windows ``SO_REUSEADDR`` does not mean "reuse a TIME_WAIT port" as it does
    on POSIX - it means "another socket may bind this port too", and which socket
    receives a connection is unspecified. The pre-bind guard cannot save this:
    it asks whether the port ANSWERS, and a wedged process refuses or ignores, so
    the guard says "free" and the second bind SUCCEEDS. Two listeners on one port
    is unobservable from outside except as random silence, which is exactly what
    the owner experienced as previews that never load and what the falsifier kept
    recording as NO-VERDICT.

    ``SO_EXCLUSIVEADDRUSE`` turns that silent split into a loud, retryable
    ``WSAEADDRINUSE`` (10048), which ``_bind_retryable``/``_boot_station_bind``
    already handle with three attempts, and which the supervisor already reports
    as ``port-busy``. A restart that races the previous listener now waits or
    fails visibly instead of quietly sharing the port.

    POSIX keeps ``SO_REUSEADDR`` (that is what it is for: TIME_WAIT restart).
    """
    family = socket.AF_INET6 if host and ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    if family == socket.AF_INET6:
        # IPV6_V6ONLY keeps this socket serving ::1 and nothing else. Without
        # it the family's dual-stack behaviour varies by stack and platform
        # (a v6 wildcard can accept v4-mapped connections), so the v6 sibling
        # could answer 127.0.0.1 too - and then the explicit v4 bind loses the
        # race and the LAN exposure of a `::` bind comes with it. MEASURED
        # 2026-11-26 on this box: with V6ONLY=1, ::1:port and
        # 127.0.0.1:port bind independently on the same port; a second ::1
        # bind raises WSAEADDRINUSE (10048).
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    sock.listen(2048)
    return sock


def _bind_retryable(exc: OSError) -> bool:
    """Is this OSError "the port is not ours to take" (and worth re-asking)?

    Two Windows errnos mean that: WSAEADDRINUSE (10048) when the address is
    held, and WSAEACCES (10013) when Windows refuses the bind over an address
    that is already bound without reuse rights - measured here on 2026-11-01:
    ``PYTHON/BASH> python run.py PORT=7899`` against a foreign listener ended
    with ``OSError: [WinError 10013]``, not 10048. Anything else (bad host,
    unsupported family) is a real error and must fail at once.
    """
    return getattr(exc, "winerror", None) in (10048, 10013) or exc.errno in (
        10048,  # WSAEADDRINUSE, also what CPython sets for errno on Windows
        10013,  # WSAEACCES
        errno.EADDRINUSE,
        errno.EACCES,
    )


def _bind_loopback_v6(port: int) -> tuple[socket.socket | None, str]:
    """Bind ::1:port, or return (None, why-not) for the honest degrade log.

    The BIND decides, because it is the authoritative and cheap answer: with
    ``SO_EXCLUSIVEADDRUSE`` a listener holding ::1 makes it raise
    WSAEADDRINUSE/ACCESS (10048/10013), and a free port binds in under a
    millisecond. The probe is paid ONLY on failure, to say whether the holder
    answers at all (bounded at 0.5 s, because a refused loopback connect on this
    box takes 2004 ms - the ask is not a boot cost, it is the wording of a
    warning that already happened).
    """
    try:
        return _bind_listener(_LOOPBACK_V6, port), ""
    except OSError as exc:
        if _listener_present(_LOOPBACK_V6, port):
            return None, f"{exc}; ::1:{port} is held by a listener that does not answer"
        return None, f"{type(exc).__name__}: {exc}"


def _dual_stack_bind(port: int, attempts: int = 3) -> list[socket.socket]:
    """Bind 127.0.0.1:port AND ::1:port, or say why the v6 half is missing.

    The v4 socket is the app: if it cannot be taken this raises exactly like
    `_boot_station_bind` did, because a process without 127.0.0.1 serves nothing
    the browser can name. The v6 socket is pure latency relief for
    `localhost:` origins (measured 2026-11-26: a live ::1 answers in 0.7 ms, the
    missing listener costs 2004 ms per connect). Losing it must never abort a
    working app, so it degrades to a single WARNING naming the reason and the
    IPv4 listener keeps serving. `localhost` then falls back to the v4 address
    after the same connect wait - slow, but alive, and the log says why.

    Returns [v4] or [v4, v6]; never a wildcard, so nothing leaves the loopback.
    """
    sock = _boot_station_bind(_LOOPBACK_V4, port, attempts=attempts)
    sock6, reason = _bind_loopback_v6(port)
    if sock6 is None:
        logging.getLogger("VOD.RIP").warning(
            "IPv6 loopback listener unavailable on :%d (%s) - serving IPv4 only; "
            "`localhost:` will pay one connect wait per request",
            port,
            reason,
        )
        return [sock]
    return [sock, sock6]


def _listener_present(host: str, port: int) -> bool:
    """Does ANYTHING accept a TCP connection on this port right now?

    The bind alone cannot answer this on Windows. With SO_REUSEADDR - which
    uvicorn sets and this bind mirrors, because a restart has to rebind over
    TIME_WAIT - ``bind()`` SUCCEEDS over a live listener and silently steals the
    port from it. That is the murder `guard_api_port` documents ("on Windows,
    SO_REUSEADDR lets a second bind steal the port and silently kills the first
    instance"). So the port is ASKED first: a live listener means "taken", and
    whether it is this VOD.RIP API decides exit-0 vs keep-waiting. TIME_WAIT
    sockets are not listening, so a port we may legitimately rebind still reads
    as free here.

    ONE address per call, and the caller names which: the dual-stack boot asks
    127.0.0.1 for the socket it cannot live without, and lets ::1 degrade. A
    second VOD.RIP API is still refused, because the v4 half is mandatory in
    every instance this repo starts - the ::1 half being taken by a stray
    listener must cost a warning, never the whole app.
    """
    try:
        with socket.create_connection((_probe_address(host), port), timeout=0.5):
            return True
    except OSError:
        return False


def _reclaim_wedged_listener(host: str, port: int) -> bool:
    """Free the port when a WEDGED VOD.RIP API of this repo owns it.

    MEASURED 2026-11-10 00:00-03:01Z: `/api/exit` ran, the old process did NOT
    exit (232 threads, 63 of them a leaked yt extract pool), and it kept the
    :7897 listener open under SO_EXCLUSIVEADDRUSE. Every relaunch died on
    `WinError 10048` and every client got `connection refused` for **1932 s**
    (dev-all: "API dead on :7897 for 1932s ... attempt 60, never giving up") -
    the API came back 9 s after the zombie was killed by hand.

    The takeover is deliberately narrow. It acts ONLY when all three hold:
      * the pid owning the port has `run.py` in its cmdline AND its cwd is THIS
        repository, so a foreign program is never touched;
      * `/api/health` does not answer 200 - a healthy sibling is the first-wins
        case and exits 0 instead;
      * the pid is not this process.
    Returns True when the port was freed (the caller then re-binds).
    """
    try:
        import psutil
    except Exception:
        return False

    healthy = False
    try:
        from services.server_lifecycle import vodrip_api_healthy

        healthy = bool(vodrip_api_healthy(port))
    except Exception:
        healthy = False
    if healthy:
        return False

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Deduped by pid: the dual-stack boot owns TWO LISTEN entries on this port
    # (127.0.0.1 and ::1), and terminating one process twice is noise at best.
    victims: dict[int, "psutil.Process"] = {}
    try:
        for conn in psutil.net_connections(kind="inet"):
            if not conn.laddr or conn.laddr.port != port or not conn.pid:
                continue
            if conn.pid == os.getpid() or conn.pid in victims:
                continue
            try:
                proc = psutil.Process(conn.pid)
                cmdline = " ".join(proc.cmdline())
                cwd = proc.cwd()
            except Exception:
                logger.debug("port probe: cannot read cmdline/cwd of pid %s", conn.pid, exc_info=True)
                continue
            if "run.py" not in cmdline:
                continue
            try:
                if os.path.normcase(os.path.abspath(cwd)) != os.path.normcase(here):
                    continue
            except Exception:
                logger.debug("port probe: cannot compare cwd of pid %s", proc.pid, exc_info=True)
                continue
            victims[proc.pid] = proc
    except Exception:
        return False

    freed = False
    for proc in victims.values():
        try:
            print(
                f"Port {port} is held by a WEDGED VOD.RIP API (pid {proc.pid}, "
                f"{proc.num_threads()} threads) that does not answer /api/health - "
                "reclaiming the listener",
                file=sys.stderr,
            )
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except psutil.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except psutil.NoSuchProcess:
                    pass
            freed = True
        except psutil.NoSuchProcess:
            freed = True     # it was already gone: the port is free, which is the goal
        except Exception as exc:
            print(f"could not reclaim pid {proc.pid}: {exc}", file=sys.stderr)
    if freed:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _listener_present(host, port):
            time.sleep(0.25)
    return freed


def _boot_station_bind(host: str, port: int, attempts: int = 3) -> socket.socket:
    """Take the listening socket, or exit/raise WITHOUT importing the app.

    Retries because Windows holds the port in TIME_WAIT for ~30 s after the old
    process exits. Every failed attempt re-asks who holds the port:
    a HEALTHY VOD.RIP API means this process lost the supervisor race - log
    BOOT_STATION ok=0 and exit 0 (first-wins). Any OTHER live listener is never
    hijacked; it is waited out and then reported as an error.
    """
    for attempt in range(1, attempts + 1):
        if _listener_present(host, port):
            from services.server_lifecycle import vodrip_api_healthy

            if vodrip_api_healthy(port):
                _boot_station(False, "sibling-healthy")
                print(f"VOD.RIP API already serving :{port} — exiting")
                sys.exit(0)
            if attempt < attempts:
                # A listener that answers nothing is either a WEDGED sibling of
                # this repo (measured: 1932 s of dead API) or a foreign program.
                # The reclaim only touches the former; otherwise the wait below
                # is the whole answer.
                _reclaim_wedged_listener(host, port)
                wait_s = attempt * 2
                print(
                    f"Port {port} is held by a listener that is not a healthy VOD.RIP "
                    f"API (attempt {attempt}/{attempts}) — not stealing it, retrying in {wait_s}s",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
                continue
            _boot_station(False, "port-busy")
            raise SystemExit(
                f"Port {port} is held by a listener that is not a healthy VOD.RIP API"
            )
        try:
            sock = _bind_listener(host, port)
        except OSError as exc:
            if not _bind_retryable(exc):
                _boot_station(False, f"bind-error:{exc}")
                raise
            if attempt < attempts:
                wait_s = attempt * 2
                print(
                    f"Port {port} busy (attempt {attempt}/{attempts}) — retrying in {wait_s}s",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
                continue
            _boot_station(False, "port-busy")
            raise
        _boot_station(True)
        return sock
    raise AssertionError("unreachable: _boot_station_bind exhausted its loop")


def _install_accept_failure_exit() -> None:
    """Exit the process the instant asyncio reports a dead accept loop.

    MEASURED 2026-11-26, twice in one session (05:02 and 06:0x) on this box:
    `OSError: [WinError 64] O nome da rede especificado nao esta mais disponivel`
    is raised in `asyncio/windows_events.py:589 finish_accept`, asyncio logs
    `ERROR asyncio: Accept failed on a socket` with
    `laddr=('127.0.0.1', 7897)` and CLOSES the proactor accept pipe. What is left
    is worse than a crash: the listening socket stays bound (`netstat` reports
    LISTENING), the event loop stays idle in `_poll`, so every new connection is
    completed by the kernel into the backlog and never answered - `curl
    /api/health` timed out for minutes while the process looked healthy. That is
    the owner's "health sometimes does not answer" symptom.

    No in-process recovery exists: the accept loop this server needs is the pipe
    that died. The listener watchdog reaches the same verdict about 20 s later
    (silent probe + moving beat); reacting to asyncio's own line makes it
    immediate, which is the rule that a verdict is printed the instant it is
    decided instead of after a timer. A supervisor is expected to restart this
    process (`scripts/serve-built.mjs`, `scripts/dev-all.mjs`).
    """
    marker = "Accept failed on a socket"

    class _AcceptFailureExit(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D401 - handler
            try:
                message = record.getMessage()
            except Exception:  # noqa: BLE001 - a diagnostic must never crash logging
                message = str(record.msg)
            if marker not in message:
                return
            logging.getLogger("VOD.RIP").error(
                "accept loop died (%s) - exiting so the supervisor restarts a "
                "clean listener instead of leaving a socket nobody accepts on",
                message,
            )
            try:
                logging.shutdown()
            finally:
                os._exit(1)

    asyncio_logger = logging.getLogger("asyncio")
    # Identity by NAME, not by class object: every call defines a fresh class, so
    # an isinstance check against this call's class never matches the handler the
    # previous boot installed and the handlers would stack.
    if any(type(h).__name__ == "_AcceptFailureExit" for h in asyncio_logger.handlers):
        return
    asyncio_logger.addHandler(_AcceptFailureExit(level=logging.ERROR))


def _serve_bound_socket(
    config,
    socks: socket.socket | list[socket.socket],
    owned: threading.Event,
):
    """Run uvicorn on ALREADY-BOUND socket(s) and mark owned once serving.

    ``Server.startup`` is where uvicorn turns that socket into an accept loop
    (``loop.create_server(sock=...)``) and sets ``started`` after the lifespan
    has finished. That instant - not "a listener answered on the port" - is the
    only honest moment for this process to say the listener is ITS OWN, which is
    what the watchdog requires before it may arm.
    """
    import uvicorn

    class _OwnedServer(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                # Stock uvicorn logs "Uvicorn running on ..." from `startup()`,
                # but SKIPS it when it is handed sockets ("we're most likely
                # running multiple workers") - so it is reproduced here, at the
                # same point in the sequence (after the lifespan, after the
                # accept loop exists), to keep the log shape byte-comparable
                # with a pre-change boot.
                for bound in bound_sockets:
                    name = bound.getsockname()
                    host = name[0]
                    if ":" in host:
                        host = f"[{host}]"
                    logging.getLogger("uvicorn.error").info(
                        "Uvicorn running on http://%s:%d (Press CTRL+C to quit)",
                        host,
                        name[1],
                    )
                owned.set()

    bound_sockets = socks if isinstance(socks, (list, tuple)) else [socks]
    server = _OwnedServer(config)
    _install_accept_failure_exit()
    server.run(sockets=list(bound_sockets))
    return server


# Every listener watchdog this process started, with the Event that disarms it.
# Bounded by the number of times a caller starts one (once per server boot), and
# drained by `_stop_listener_watchdogs` — the handle conftest's leak guard uses
# so a thread that outlived its owner cannot end the process it landed in.
_watchdogs_lock = threading.Lock()
_watchdogs: list[threading.Thread] = []
_watchdog_stops: list[threading.Event] = []


def _stop_listener_watchdogs() -> int:
    """Disarm every listener watchdog this process started. Returns the count.

    Setting the Event is what stops the loop; the join is bounded and
    best-effort because a thread may be inside a 12 s probe, and the caller
    (test teardown, shutdown) must not block on it. The Event is already set at
    that point, so the probe's result can no longer reach `os._exit`.
    """
    with _watchdogs_lock:
        stops = list(_watchdog_stops)
        threads = list(_watchdogs)
        _watchdog_stops.clear()
        _watchdogs.clear()
    for stop in stops:
        stop.set()
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=0.25)
    return len(stops)


def _start_listener_watchdog(
    host: str,
    port: int,
    owned: threading.Event,
    listener: socket.socket | list[socket.socket],
) -> threading.Event:
    """Exit this process once it stops owning its listening socket.

    Returns the Event that STOPS this watchdog. That handle is not a
    convenience: the thread's only action is `os._exit(1)`, so a caller with no
    way to disarm it has started a fuse it cannot put out. MEASURED 2026-11-08:
    tests/test_run_listener_watchdog.py monkeypatched the grace, the interval,
    the strikes and `os._exit`, started a watchdog, closed its listener, and
    walked away; monkeypatch restored the real values and the leaked thread
    called the REAL `os._exit(1)` inside the pytest process about 75 s later —
    `pytest backend/tests` died silently (exit code 1, no traceback, no
    summary) at 57-84 % of the run, three times.

    Uvicorn's accept loop can die on Windows without stopping the process. The
    real signature, captured 2026-10-20 from the dev log:

        OSError: [WinError 64] The specified network name is no longer available
        ERROR asyncio: Accept failed on a socket
        socket: <asyncio.TransportSocket fd=1992 ... laddr=('127.0.0.1', 7897)>

    After that line the process kept running, kept its 367 MB RSS, and kept the
    archive DB open - while nothing was listening. `uvicorn.run()` never
    returned, so nothing ever tore it down.

    That zombie is worse than a crash, because a supervisor cannot tell it from
    a healthy instance: it is a SECOND writer on the same SQLite file, so the
    healthy process hits `database is locked` on its first write, its health
    check fails, and it gets restarted into the same wall. Observed on this box:
    two `run.py` processes, one without a listener, `database is locked` in
    `worker_heartbeat`, and a `GET /api/channel/outcome-parks` that never
    answered until the zombie was killed.

    A refused connection means no listener; an accepted-but-silent connection
    means the loop is blocked or starved. The socket this process bound is the
    arbiter between them: with the socket gone, three misses 5 s apart cannot
    be a reload blip and the process must exit; with the socket still open, a
    silent probe is a busy loop and never a strike. A frozen loop alone was
    the 2026-11-26 outage (boot warm holding the loop past three strikes).
    """
    stop = threading.Event()
    if os.environ.get("VODRIP_NO_LISTENER_WATCHDOG") == "1":
        stop.set()  # already stopped: nothing was started, nothing can fire
        return stop
    # The watchdog judges ONE address, and on the dual-stack default that is
    # 127.0.0.1: the v4 listener is mandatory (it is the one the app aborts
    # without), while ::1 is the optional latency half. Probing v6 would report
    # a healthy app as dead exactly when the degrade path fired.
    probe_host = _probe_address(host)

    def _probe() -> bool:
        return _probe_listener(probe_host, port)

    def _watch() -> None:
        started = time.monotonic()
        strikes = 0
        # Arm only after BOTH facts hold: OUR server is serving on the socket we
        # bound (`owned`), and that listener answered a probe. The second half
        # is the old cold-boot protection (this box's boot outlives any fixed
        # grace period, and counting boot seconds as strikes is a restart loop
        # that looks exactly like the bug this guard prevents).
        #
        # The FIRST half is the 2026-11-01 defect, measured in
        # tmp/vodrip-devall-api.log: "listener watchdog: strike 1/3
        # verdict=refused loop_beat=0->0" fired 80 ms after "Waiting for
        # application startup" in a process that had no listener yet - the probe
        # was answered (or refused) by the sibling that still held :7897, and
        # this process counted the sibling's refusals against itself. `owned` is
        # set by `_serve_bound_socket` only once uvicorn's accept loop exists, so
        # nothing that answers the port before then can arm or strike us.
        armed = False
        while not stop.wait(_WATCHDOG_INTERVAL_SEC):
            if not owned.is_set():
                continue
            if not armed:
                if _probe():
                    armed = True
                    started = time.monotonic()
                continue
            if time.monotonic() - started < _WATCHDOG_GRACE_SEC:
                continue
            beat_before = _loop_beat.snapshot()[1]
            verdict = _probe_listener_detail(probe_host, port)
            beat_after = _loop_beat.snapshot()[1]
            alive = _listener_socket_alive(listener)
            responsive = _loop_beat.responsive(_WATCHDOG_LOOP_ASK_SEC)
            strikes = _next_strikes(
                verdict, alive, strikes, beat_after > beat_before, responsive
            )
            if strikes == 0:
                if alive and verdict != _PROBE_ANSWER:
                    # Loud, but NOT a strike: a warm, a sqlite lock or a big
                    # query is holding the loop. The owner sees the reason in
                    # the log instead of an unexplained API restart.
                    logging.getLogger("VOD.RIP").warning(
                        "listener watchdog: loop stalled verdict=%s "
                        "loop_beat=%d->%d socket=alive - not exiting",
                        verdict, beat_before, beat_after,
                    )
                continue
            # A strike was previously SILENT until the kill, which is why the
            # 19:59 incident could not be diagnosed from the log afterwards.
            # One line per strike, naming the verdict and whether the loop moved.
            logging.getLogger("VOD.RIP").warning(
                "listener watchdog: strike %d/%d verdict=%s loop_beat=%d->%d socket=%s",
                strikes,
                _WATCHDOG_STRIKES,
                verdict,
                beat_before,
                beat_after,
                "alive" if alive else "gone",
            )
            if strikes >= _WATCHDOG_STRIKES:
                logging.getLogger("VOD.RIP").error(
                    "listener watchdog: nothing is listening on %s:%d after %d "
                    "checks - exiting so the supervisor restarts a clean process "
                    "instead of leaving a DB-holding zombie",
                    probe_host,
                    port,
                    strikes,
                )
                if stop.is_set():
                    # Disarmed between the probe and the kill: the owner has
                    # taken this process's fate out of the watchdog's hands.
                    return
                sys.stdout.flush()
                sys.stderr.flush()
                # os._exit, not sys.exit: the accept loop is already broken and a
                # graceful shutdown would wait on the same dead loop.
                os._exit(1)

    thread = threading.Thread(target=_watch, name="listener-watchdog", daemon=True)
    # The Event travels WITH the thread so a guard outside this module can tell
    # a watchdog that was disarmed (fuse out, thread unwinding) from one that is
    # still able to end the process. conftest's leak guard reads this attribute.
    thread.stop_event = stop  # type: ignore[attr-defined]
    with _watchdogs_lock:
        _watchdog_stops.append(stop)
        _watchdogs.append(thread)
    thread.start()
    return stop


def _install_logging() -> None:
    """Console INFO logs for dev (frozen EXE configures logging in __main_launcher__)."""
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("VOD.RIP.youtube").setLevel(logging.INFO)
    logging.getLogger("VOD.RIP.preview_timing").setLevel(logging.INFO)
    # Central ERROR ring/file (latest-500, sanitized) — must attach even in
    # dev so uncaught server/app 500s land in the inspectable error log.
    try:
        from services.error_log import install_error_handler

        install_error_handler()
    except Exception:
        logger.debug("run: swallowed in a best-effort path", exc_info=True)


def _install_shutdown_hook() -> None:
    def _atexit_shutdown() -> None:
        try:
            from services.shutdown_util import shutdown_downloads_and_children

            shutdown_downloads_and_children()
        except Exception:
            logger.debug("run: swallowed in a best-effort path", exc_info=True)

    atexit.register(_atexit_shutdown)


_PID_STARTUP_GRACE_SEC = 45.0


def _claim_pid_file(port: int) -> None:
    """One API per data dir, and its pid is readable from the filesystem.

    MEASURED 2026-11-19 (`tmp/vodrip-devall-api.log`): one launch produced FIVE
    server starts in 44 s - `03:28:06`, `03:28:20`, `03:28:36`, `03:28:49`,
    each printing `48 channel(s) burst launched (4x8)`, and only the fifth
    discovered the duplicate at `03:29:50` (`already serving :7897 - exiting`).
    Four complete warm storms for one app, and the same channel sinks opened
    twice (`IRC joined #cellbit` at 00:28:39 and 00:28:52). The port guard is
    the last line; this file is the first, before a single warm job starts.

    Live owner of this record -> log the named reason and exit 75 (the project's
    duplicate convention). A record whose process is gone, or whose number now
    belongs to a DIFFERENT process (creation time is the discriminator, never
    the argv) -> say so and take the file.

    ALIVE IS NOT ENOUGH: THE OWNER MUST BE SERVING. MEASURED 2026-11-20: pid
    47244 was alive (`python.exe run.py`, 364 MB, 4 h 35 m) with NO LISTEN
    socket, 73 CLOSE_WAIT sockets and 175 threads - uvicorn's listener was gone
    while the process lived on. Every restart was refused as a duplicate (516
    attempts, `attempt 516, never giving up`), :7897 stayed down, and the
    owner's app loaded forever. Liveness alone cannot tell "serving" from
    "wedged", so this guard now requires the recorded pid to ACCEPT a
    connection on its recorded port. A record younger than
    `_PID_STARTUP_GRACE_SEC` is exempt because a claim is written before uvicorn
    binds. A record that is alive but refuses a connection past that grace is a
    dead-serving owner: log it, terminate it (create time already matched, so
    this is our own wedged process and two-writers is the alternative), and
    take the file.

    EVERY parse failure refuses. The record is read as BYTES: a non-UTF-8 byte,
    a `nan` create_time, a non-positive pid, a truncated field list - each one
    is `exit 75` with the raw bytes logged, because a guard that fails open
    reports success while two writes share one archive. Decoding is part of
    parsing, and this is where that lesson was paid for.

    The write is temp + `os.replace`, with the temp name derived from the FULL
    name (`api.pid.tmp<pid>`, not `Path.with_suffix`, which replaces `.pid`).
    """
    try:
        from services.disk_hygiene import data_dir

        path = data_dir() / "api.pid"
    except Exception:
        logger.exception("api pid file path unresolved - cannot prove one instance")
        return
    try:
        if path.exists():
            raw = path.read_bytes()
            try:
                fields = raw.decode("utf-8", "replace").split()
                old = int(fields[0])
                created_at = float(fields[3])
                if old <= 0:
                    raise ValueError("non-positive pid")
                # A record cannot carry a non-finite or negative epoch unless it
                # was corrupted, and every such value makes `abs(real - recorded)
                # < 30` False - which declares a LIVE owner stale and starts a
                # second copy. `nan` was one token of this hole; inf/-inf/-1 are
                # the same hole.
                if not (created_at > 0 and math.isfinite(created_at)):
                    raise ValueError("non-finite create_time")
            except (IndexError, ValueError) as exc:
                logger.error(
                    "api pid file %s is unreadable (%r, %s) - refusing to start: "
                    "delete it if no VOD.RIP API is running",
                    path,
                    raw[:80],
                    exc,
                )
                sys.exit(75)
            if old != os.getpid():
                import psutil

                alive = False
                if psutil.pid_exists(old):
                    # PID REUSE is the discriminator: a reused number belongs to
                    # someone else entirely, and a lane that launched the app
                    # through a wrapper carries no "run.py" in its cmdline. The
                    # window covers the coarse clock the record stores.
                    #
                    # `pid_exists` IS NOT LIVENESS on Windows. MEASURED
                    # 2026-11-20: pid 46936 had already exited with code 0 (its
                    # `status()` read `stopped`, i.e. exit code 0) while a handle
                    # kept its PID entry - and its LISTEN entry - readable. The
                    # guard called that a live owner and refused every restart.
                    # `is_running()` asks the exit code (`wait(0)`), so an
                    # exited-but-unreaped child reads False and the data dir is
                    # taken over instead of blocked.
                    try:
                        _owner = psutil.Process(old)
                        alive = _owner.is_running() and (
                            abs(_owner.create_time() - created_at) < 30.0
                        )
                    except psutil.Error:
                        alive = False
                if alive:
                    # SAME PID + SAME CREATE TIME does not mean it still serves.
                    #
                    # MEASURED 2026-11-20, two dead-serving owners:
                    #  - pid 47244: alive, 364 MB, ZERO LISTEN sockets, 73
                    #    CLOSE_WAIT, 175 threads, 1 % CPU;
                    #  - pid 20532: alive, 126 threads, 0 % CPU, the kernel's
                    #    LISTEN entry STILL PRESENT - and every connect ACTIVELY
                    #    REFUSED (WinError 10061). uvicorn's listener was shut
                    #    down; the process lived on and the table kept the ghost.
                    #
                    # Therefore the kernel LISTEN table is NOT the presence test
                    # (a stale entry hides a dead loop) and a connect that
                    # SUCCEEDS is not one either (measured on the exited pid
                    # 46936). The decision that holds for every measured case:
                    #   1. exited            -> stale (handled above, is_running)
                    #   2. alive + REFUSED   -> wedged: terminate, take the dir
                    #   3. alive + ACCEPTED  -> someone owns it, even when busy or
                    #      governor-suspended (a suspended app accepts into its
                    #      backlog and never answers; killing it would fight the
                    #      governor and duplicate the archive)
                    try:
                        recorded_port = int(fields[1])
                    except (IndexError, ValueError):
                        recorded_port = 0
                    age = max(0.0, time.time() - float(fields[2])) if len(fields) > 2 else 0.0
                    serving = False
                    if recorded_port > 0 and age >= _PID_STARTUP_GRACE_SEC:
                        try:
                            with socket.create_connection(
                                ("127.0.0.1", recorded_port), timeout=2.0
                            ):
                                serving = True
                        except OSError:
                            serving = False
                    elif recorded_port > 0:
                        # Within the grace window the claim is fresh: assume the
                        # owner is binding rather than start a second writer.
                        serving = True
                    if serving:
                        logger.error(
                            "another VOD.RIP API owns this data dir: pid %d "
                            "(port %s, started %s) - refusing to start a second",
                            old,
                            fields[1] if len(fields) > 1 else "?",
                            fields[2] if len(fields) > 2 else "?",
                        )
                        sys.exit(75)
                    logger.error(
                        "api pid file: pid %d is alive but NOT serving port %d "
                        "after %.0fs (no listener) - wedged owner, terminating it "
                        "and taking the data dir",
                        old,
                        recorded_port,
                        age,
                    )
                    try:
                        _wedged = psutil.Process(old)
                        _wedged.terminate()
                        _wedged.wait(timeout=20)
                    except psutil.Error:
                        logger.warning(
                            "api pid file: could not terminate wedged pid %d "
                            "(it may have exited on its own) - continuing",
                            old,
                            exc_info=True,
                        )
                logger.info("api pid file: stale pid %d (previous owner died)", old)
        import psutil as _ps

        me = _ps.Process()
        tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
        tmp.write_text(
            f"{me.pid} {port} {int(time.time())} {me.create_time():.0f}\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)

        def _drop() -> None:
            try:
                if path.read_text(encoding="utf-8").split()[0] == str(os.getpid()):
                    path.unlink()
            except Exception:
                logger.debug("api pid file removal skipped", exc_info=True)

        atexit.register(_drop)
    except SystemExit:
        raise
    except Exception:
        logger.exception("api pid file not written - one instance is unproven")


# The opt-in `pip install -r requirements.txt` is the one boot-time child whose
# registry excuse was "the user owns the lifetime". It is a network/compile
# child, not an interactive console: 900 s matches the archive transcribe
# subprocess ceiling (archive_transcribe.py:7113) and stops a stalled registry
# from holding the launcher open forever.
_PIP_INSTALL_TIMEOUT_S = 900


def _install_dependencies() -> None:
    """Install requirements under a hard ceiling; never swallow a timeout."""
    try:
        hidden_spawn.check_call(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
            timeout=_PIP_INSTALL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"dependency install exceeded {_PIP_INSTALL_TIMEOUT_S}s ceiling"
        ) from exc


def main():
    _install_fatal_hooks()
    _install_logging()
    _install_shutdown_hook()
    # Truthful log ordering: when stdout is a PIPE (dev supervisor, Tee-Object,
    # `| tee`) Python block-buffers it, so the banner and uvicorn's own lines
    # land in the log out of order — the banner once appeared 3.1s AFTER
    # "Uvicorn running". Line-buffering stdout makes the piped log match real
    # event order. No-op-safe for a TTY and for a redirected file handle.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            logger.debug("run: swallowed in a best-effort path", exc_info=True)
    # Debug mode removed — the `--debug` flag pointed to a missing `debug_cli.py`.
    # Restore when a real debug CLI is built. For now, ignore --debug.
    if "--debug" in sys.argv:
        print("Debug mode is not available in this build.", file=sys.stderr)
        sys.argv = [a for a in sys.argv if a != "--debug"]

    port = int(os.environ.get("PORT", "7897"))
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])

    # Before any warm job: one API per data dir, with a pid the governor can read.
    _claim_pid_file(port)

    # dev-all.mjs releases the port before spawning us, so taking it from anyone
    # is skipped unless standalone. ASKING is not taking, and it is always done:
    # measured 2026-10-21 in tmp/vodrip-devall-api.log, a spawn that skipped the
    # guard ran the WHOLE startup first - 39-channel live warm, YouTube sync
    # warm, detached daemons, an archive chat watchdog - and only then lost the
    # bind to the healthy instance and exited ("won :7897 - exiting"). Every
    # duplicate multiplied the warm storm that was starving the API it lost to,
    # and the storm is what made a click look like a dead app.
    # guard_api_port never kills anything: it only reports a healthy VOD.RIP API.
    from services.server_lifecycle import guard_api_port

    # A HEALTHY SIBLING IS ALLOWED TO BE BUSY. Measured 2026-10-27: this API
    # serves live segments through the proxy with `PREVIEW_TIMING event=segment_serve
    # server_ms=7078` for a 7.3 MB body, during which it answers health only after
    # the fetch completes. The previous 4.0 s guard therefore declared a healthy
    # server "starting/dying", fell through to release_api_port(), and killed it -
    # TerminateProcess(handle, 1) at server_lifecycle.py:250 is the only code on
    # this box that exits with code 1, and it is exactly what the supervisor
    # reported ("api exited: code=1"). The guard must outlast our own worst case,
    # or every restart murders the instance it is meant to replace.
    if guard_api_port(port, timeout=12.0):
        _boot_station(False, "sibling-healthy")
        sys.exit(0)
    if os.environ.get("VODRIP_SKIP_PORT_RELEASE", "").strip() != "1":
        from services.server_lifecycle import release_api_port

        # First-wins: a healthy API on the port belongs to another supervisor
        # (dev-all session, tray app). An automatic restart (hub/watchdog)
        # must never kill it — that caused a murder loop where a hub-restarted
        # instance POSTed /api/exit to the dev API 0.5s after it bound.
        # VODRIP_TAKE_PORT=1 forces the old takeover behavior.
        release_api_port(port, skip_pid=os.getpid())

    # Install deps if needed
    assert_ytdlp_safe()
    try:
        import fastapi  # noqa: F401
        import yt_dlp  # noqa: F401
    except ImportError:
        if os.environ.get("VODRIP_ALLOW_PIP_INSTALL") == "1":
            print("Installing dependencies...")
            _install_dependencies()
        else:
            print("WARNING: Missing dependencies. Set VODRIP_ALLOW_PIP_INSTALL=1 to auto-install.")

    ui_url = os.environ.get("KICK_UI_URL", "http://localhost:5173")
    print("================================================")
    print("  Kick & Twitch Downloader v2.0 (Python)")
    print(f"  UI (dev):     {ui_url}  — npm run dev")
    print(f"  API:          http://localhost:{port}")
    print("  (Set KICK_SERVE_UI=1 after npm run build-copy to serve UI on API port)")
    print("================================================")

    import uvicorn

    # Uvicorn --reload on Windows often leaves a hung parent that accepts
    # connections but never responds (Playwright + file-watch reload). Opt in
    # with KICK_RELOAD=1 when you need auto-reload.
    use_reload = os.environ.get("KICK_RELOAD", "").strip() == "1"

    bind_host = (os.environ.get("VODRIP_BIND") or "127.0.0.1").strip() or "127.0.0.1"

    # RELOAD CANNOT TAKE A PRE-BOUND SOCKET: --reload spawns a supervising
    # parent plus a fresh worker, and the worker does its own bind. That path is
    # a deliberate dev opt-in (see above), so it keeps the old ordering and
    # says so in the log instead of pretending it got the socket.
    if use_reload:
        _boot_station(False, "reload-mode")
        uvicorn.run("app:app", host=bind_host, port=port, reload=True)
        return

    # THE BOOT STATION. Everything below this line is warm work: `app:app` is
    # imported by uvicorn's Config.load() inside Server.run, which is where the
    # 45-channel live warm, the YouTube sync-warps, the ONNX load and the embed
    # backfill all begin. It runs only for the process that already OWNS the
    # listener, so a lost supervisor race costs a bind, not a boot.
    config = uvicorn.Config("app:app", host=bind_host, port=port)
    # ONE address keeps the previous single-socket path; the LOOPBACK DEFAULT
    # takes 127.0.0.1 *and* ::1 on the same port, because `localhost` resolves
    # to ::1 first and a missing v6 listener cost ~200 ms per connect here
    # (measured 2026-11-26: 202.8 ms vs 7.2 ms). The v6 half degrades to a
    # WARNING and never aborts the app - see `_dual_stack_bind`.
    if _is_dual_stack_default(bind_host):
        socks = _dual_stack_bind(port)
    else:
        socks = [_boot_station_bind(bind_host, port)]

    # One watchdog for the process, armed only once OUR server serves these
    # sockets (see the docstring) - never on a listener a sibling answers.
    owned = threading.Event()
    _start_listener_watchdog(bind_host, port, owned, socks)
    _finish_serve(owned, port, _serve_bound_socket(config, socks, owned))


def _finish_serve(owned: threading.Event, port: int, server: object | None = None) -> None:
    """Leave after uvicorn's loop ends, instead of becoming a DB-holding zombie.

    MEASURED 2026-11-20: pid 20532 served :7897, then the accept loop died with
    `OSError: [WinError 64] ... Accept failed on a socket`. `Server.run()`
    RETURNED, `main()` returned, and the interpreter kept living because the
    process owns ~126 non-daemon threads (previews, sinks, sinks' reconnects,
    the archive daemon). The result was the worst state a supervisor can meet:
    the process holds `archive.db` and answers nothing, so every restart is a
    duplicate writer and the owner's UI loads forever. The listener watchdog
    cannot save this either - it is disarmed on the way out of `main()`.
    So a process that HAD served and no longer has a loop must exit, and
    `os._exit` is the only honest way out: a graceful shutdown waits on the
    same dead loop.
    """
    _stop_listener_watchdogs()
    if not owned.is_set():
        # Never served: this is the first-wins race (a sibling answered the
        # port before us). Exit 0 is the convention dev-all reads as such.
        return
    if getattr(server, "should_exit", False):
        # A shutdown was REQUESTED (Ctrl+C / the app's own exit path). uvicorn
        # returning is the intended ending here, not a broken accept loop, and
        # reporting it as one would put a false zombie alarm on every clean stop.
        return
    logging.getLogger("VOD.RIP").error(
        "server loop ended after serving :%d - exiting so a clean process can "
        "take the data dir (non-daemon threads would otherwise keep this "
        "listener-less zombie alive)",
        port,
    )
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(1)


if __name__ == "__main__":
    main()
