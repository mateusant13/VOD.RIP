"""Launch script for the Python Kick & Twitch Downloader"""
import atexit
import faulthandler
import logging
import socket
import subprocess
import sys
import os
import threading
import time
import traceback

# ponytail: YTDLP_NO_PLUGINS=1 set in services/ytdlp_env.py — silences the
# bundled bgutil duplicate-register warning (PoTokenProvider BgUtilHTTP already
# registered) that fires when yt-dlp 2026.07.04 plugin discovery runs twice.
# getpot_wpc is still blocked by ytdlp_guard.assert_ytdlp_safe().
from services import loop_beat as _loop_beat
from services import ytdlp_env  # noqa: F401
from services.ytdlp_guard import assert_ytdlp_safe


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


def _next_strikes(verdict: str, beat_before: int, beat_after: int, strikes: int) -> int:
    """How many consecutive misses to hold after ONE probe.

    THE RULE, and the reason this is a pure function: a listener that refused the
    connection is gone; a listener that ACCEPTED and then said nothing may simply
    be late. Killing the late one is worse than waiting — it tears down every
    preview session the player holds, and the browser then polls dead session ids
    forever (404 `Unknown preview resource`). So silence only counts as a miss
    when the loop's own beat did not move while the probe waited; a beating loop
    resets the count instead.

    Measured 2026-10-27 19:18:18: three 12 s silent probes killed a process that
    had answered a playlist 23 s earlier, while the keeper thread logged on the
    dot every 5 s — starved, not dead. See services/loop_beat.py.

    THE BEAT IS THE ONLY ARBITER (measured 2026-10-27 19:59:50, the kill AFTER
    the first version of this rule). That version still struck immediately on a
    REFUSED connect, on the theory that "no listener at all" is unambiguous. It
    is not: on this box a refused connect also happens while the process is
    visibly serving — the log shows an answered `/api/extension/status` 10 s
    before the kill, and the 3 strikes needed ~36 s of probes, so requests were
    being served throughout. A full accept backlog (or a transient RST) under
    load answers ECONNREFUSED on a server that is up. Ruling on the socket shape
    alone therefore kills a live server, which is the exact defect the first
    version was written to stop.

    So a verdict may DESCRIBE the miss; only a beat that did not move may COUNT
    it. A truly dead loop freezes the beat, and that still strikes. A truly
    zombie listener (process alive, loop gone) also freezes it.
    """
    if verdict == _PROBE_ANSWER:
        return 0
    if beat_after > beat_before:
        # The event loop ran while the socket did not answer: starved, backed
        # up, or refusing under load — never dead.
        return 0
    if verdict in (_PROBE_REFUSED, _PROBE_SILENT):
        return strikes + 1
    return 0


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


def _start_listener_watchdog(host: str, port: int) -> None:
    """Exit this process once it stops owning its listening socket.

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

    A refused connection means no listener. TWO shapes mean the same thing and
    both must count as a miss: nothing listening, and a socket that still
    accepts but never answers (see `_probe_listener` - the kernel honours the
    handshake from the backlog, so a process frozen inside the event loop looks
    perfectly alive to a connect-only probe). Three misses 5 s apart cannot be
    a reload blip.
    """
    if os.environ.get("VODRIP_NO_LISTENER_WATCHDOG") == "1":
        return
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host

    def _probe() -> bool:
        return _probe_listener(probe_host, port)

    def _watch() -> None:
        started = time.monotonic()
        strikes = 0
        # Arm only after the listener has answered once. A cold boot on this box
        # takes longer than the grace period (archive open + WAL checkpoint), and
        # a watchdog that counts boot seconds as strikes would kill a perfectly
        # healthy process mid-startup - a restart loop that looks exactly like
        # the bug it is meant to prevent.
        armed = False
        while True:
            time.sleep(_WATCHDOG_INTERVAL_SEC)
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
            strikes = _next_strikes(verdict, beat_before, beat_after, strikes)
            if strikes == 0:
                continue
            # A strike was previously SILENT until the kill, which is why the
            # 19:59 incident could not be diagnosed from the log afterwards.
            # One line per strike, naming the verdict and whether the loop moved.
            logging.getLogger("VOD.RIP").warning(
                "listener watchdog: strike %d/%d verdict=%s loop_beat=%d->%d",
                strikes,
                _WATCHDOG_STRIKES,
                verdict,
                beat_before,
                beat_after,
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
                sys.stdout.flush()
                sys.stderr.flush()
                # os._exit, not sys.exit: the accept loop is already broken and a
                # graceful shutdown would wait on the same dead loop.
                os._exit(1)

    threading.Thread(target=_watch, name="listener-watchdog", daemon=True).start()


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
        pass


def _install_shutdown_hook() -> None:
    def _atexit_shutdown() -> None:
        try:
            from services.shutdown_util import shutdown_downloads_and_children

            shutdown_downloads_and_children()
        except Exception:
            pass

    atexit.register(_atexit_shutdown)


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
            pass
    # Debug mode removed — the `--debug` flag pointed to a missing `debug_cli.py`.
    # ponytail: Restore when a real debug CLI is built. For now, ignore --debug.
    if "--debug" in sys.argv:
        print("Debug mode is not available in this build.", file=sys.stderr)
        sys.argv = [a for a in sys.argv if a != "--debug"]

    port = int(os.environ.get("PORT", "7897"))
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])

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
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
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

    # ponytail: Windows TIME_WAIT holds the socket for ~30s after the old
    # process exits. dev-all kills the old API, but the socket lingers.
    # Retry bind with backoff instead of crashing. uvicorn reports bind
    # failure as SystemExit (not OSError), so catch both. If the port was
    # taken by a healthy VOD.RIP API meanwhile (lost supervisor race),
    # first-wins: exit 0 instead of retrying a doomed bind.
    import time as _time

    bind_host = (os.environ.get("VODRIP_BIND") or "127.0.0.1").strip() or "127.0.0.1"

    # One watchdog for the process, started before the first bind attempt so a
    # process that loses its listener later cannot outlive it (see the docstring).
    _start_listener_watchdog(bind_host, port)

    max_bind_attempts = 3
    for attempt in range(1, max_bind_attempts + 1):
        try:
            uvicorn.run("main:app", host=bind_host, port=port, reload=use_reload)
            break
        except (OSError, SystemExit) as exc:
            if isinstance(exc, OSError) and exc.errno != 10048:  # WSAEADDRINUSE
                raise
            from services.server_lifecycle import vodrip_api_healthy

            if vodrip_api_healthy(port):
                print(f"VOD.RIP API won :{port} — exiting")
                sys.exit(0)
            if attempt < max_bind_attempts:
                wait_s = attempt * 2
                print(
                    f"Port {port} still in TIME_WAIT (attempt {attempt}/{max_bind_attempts}) — retrying in {wait_s}s",
                    file=sys.stderr,
                )
                _time.sleep(wait_s)
                continue
            raise

if __name__ == "__main__":
    main()
