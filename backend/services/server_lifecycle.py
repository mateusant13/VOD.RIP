"""Uvicorn / API port lifecycle — start, stop, and release port 7897 on app exit."""
    # A LISTENER THAT DID NOT ANSWER IS NOT A CORPSE.
    #
    # MEASURED 2026-11-17: `dev-all` logged `api exited: code=1 signal=none` for a
    # process that had no traceback and had never struck the listener watchdog,
    # exactly while five preview players were open. `release_api_port` is the only
    # code on this box that exits with code 1 (TerminateProcess), so a SECOND run.py
    # killed the live one: its `/api/info` probe (1.5 s per attempt, 12 s of polls)
    # timed out under the burst, the port read as "not healthy", and the guard's
    # answer was to murder the instance it was meant to replace. Every open preview
    # died at once - the lives re-resolved together, the VOD session ids vanished
    # and errored together, which is the shape the owner reported.
    #
    # A wedged instance is the listener watchdog's business: that thread lives
    # INSIDE the process and calls `os._exit(1)` so the supervisor restarts a clean
    # one. A newcomer therefore never needs to kill; it yields, and an operator who
    # really wants the port passes VODRIP_TAKE_PORT=1 above.
    if _port_has_listener(port):
        print(
            f"VOD.RIP API port :{port} is held by a listener that answered no health "
            f"probe within {timeout:.0f}s — yielding instead of killing it (a busy API "
            "under a preview burst looks exactly like this). "
            "Set VODRIP_TAKE_PORT=1 to force takeover."
        )
        return True
    # A LISTENER THAT DID NOT ANSWER IS NOT A CORPSE.
    #
    # MEASURED 2026-11-17: `dev-all` logged `api exited: code=1 signal=none` for a
    # process that had no traceback and had never struck the listener watchdog,
    # exactly while five preview players were open. `release_api_port` is the only
    # code on this box that exits with code 1 (TerminateProcess), so a SECOND run.py
    # killed the live one: its `/api/info` probe (1.5 s per attempt, 12 s of polls)
    # timed out under the burst, the port read as "not healthy", and the guard's
    # answer was to murder the instance it was meant to replace. Every open preview
    # died at once - the lives re-resolved together, the VOD session ids vanished
    # and errored together, which is the shape the owner reported.
    #
    # A wedged instance is the listener watchdog's business: that thread lives
    # INSIDE the process and calls `os._exit(1)` so the supervisor restarts a clean
    # one. A newcomer therefore never needs to kill; it yields, and an operator who
    # really wants the port passes VODRIP_TAKE_PORT=1 above.
    if _port_has_listener(port):
        print(
            f"VOD.RIP API port :{port} is held by a listener that answered no health "
            f"probe within {timeout:.0f}s — yielding instead of killing it (a busy API "
            "under a preview burst looks exactly like this). "
            "Set VODRIP_TAKE_PORT=1 to force takeover."
        )
        return True

from __future__ import annotations


import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import Any, Optional

from services import hidden_spawn

logger = logging.getLogger(__name__)

_logger = logging.getLogger(__name__)

_shutdown_event = threading.Event()
_uvicorn_server: Any = None
_server_lock = threading.Lock()

def register_uvicorn_server(server: Any) -> None:
    global _uvicorn_server
    with _server_lock:
        _uvicorn_server = server


def should_stop_supervisor() -> bool:
    return _shutdown_event.is_set()


_WIN_LISTEN_MARKERS = (
    "LISTENING", "OUVINDO", "ABH", "ÉCOUTE", "ESCUCHA", "IN ASCOLTO", "LISTEN",
)


def _local_endpoint_port(addr: str) -> Optional[int]:
    if addr.startswith("["):
        m = re.search(r"]:(\d+)$", addr)
    else:
        m = re.search(r":(\d+)$", addr)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _port_has_listener(port: int) -> bool:
    """Fast TCP-connect probe. Returns True if *port* is already in use.

    Avoids the 5-second ``netstat`` round-trip during cold start when
    nothing is listening on the port.
    """
    import socket as _socket

    try:
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            return s.connect_ex(("127.0.0.1", int(port))) == 0
    except (OSError, ValueError):
        return False


def _pids_via_netstat_windows(port: int) -> list[int]:
    """List PIDs listening on *port* via netstat (no PowerShell)."""
    pids: list[int] = []
    try:
        result = hidden_spawn.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in (result.stdout or "").splitlines():
            upper = line.upper()
            if not any(marker in upper for marker in _WIN_LISTEN_MARKERS):
                continue
            cols = line.split()
            if len(cols) < 5:
                continue
            if _local_endpoint_port(cols[1]) != port:
                continue
            pid = cols[-1]
            if pid.isdigit():
                pids.append(int(pid))
    # subprocess errors only — OSError, timeout, CalledProcessError
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        _logger.debug("netstat for port %s: %s", port, exc)
    return list(dict.fromkeys(pids))


def _pids_listening_on_port_windows(port: int) -> list[int]:
    # Prefer netstat — avoids spawning PowerShell during startup (EDR heuristic).
    pids = _pids_via_netstat_windows(port)
    if pids:
        return pids
    try:
        ps = (
            f"(Get-NetTCPConnection -LocalPort {port} -State Listen "
            f"-ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess)"
        )
        result = hidden_spawn.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=6,
        )
        for line in (result.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
    # subprocess errors only — OSError, timeout, CalledProcessError
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        _logger.debug("Get-NetTCPConnection for port %s: %s", port, exc)
    return list(dict.fromkeys(pids))


def _pids_listening_on_port(port: int) -> list[int]:
    pids: list[int] = []
    if os.name == "nt":
        return _pids_listening_on_port_windows(port)
    else:
        try:
            result = hidden_spawn.run(
                ["lsof", "-ti", f":{port}"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for part in result.stdout.split():
                if part.strip().isdigit():
                    pids.append(int(part.strip()))
        # subprocess errors only — OSError, timeout, CalledProcessError
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            _logger.debug("lsof for port %s: %s", port, exc)
    return list(dict.fromkeys(pids))


def _process_image_name(pid: int) -> Optional[str]:
    if os.name != "nt":
        try:
            result = hidden_spawn.run(
                ["ps", "-p", str(pid), "-o", "comm="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            name = result.stdout.strip()
            return name or None
        # subprocess errors only — OSError, timeout, CalledProcessError
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            return None
    try:
        result = hidden_spawn.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        line = result.stdout.strip()
        if not line or line.upper().startswith("INFO:"):
            return None
        return line.split(",")[0].strip().strip('"') or None
    # subprocess errors only — OSError, timeout, CalledProcessError
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return None


def _request_graceful_shutdown(port: int, *, allowed_pids: Optional[set[int]] = None) -> bool:
    """Send POST /api/exit to *port*. If *allowed_pids* is given, only proceed when
    the listener PID is in that set — otherwise a fresh API spawned mid-call would
    be killed.
    """
    try:
        import requests

        info = requests.get(f"http://127.0.0.1:{port}/api/info", timeout=1.5)
        from services.single_instance import is_vodrip_api_name

        if info.status_code != 200 or not is_vodrip_api_name(info.json().get("name", "")):
            return False
        if allowed_pids is not None:
            # Find the listener PID; if it's not in our snapshot, abort.
            current = _pids_listening_on_port(port)
            if not any(p in allowed_pids for p in current):
                _logger.info(
                    "Port %s listener changed mid-call (was %s, now %s) — not shutting down",
                    port, sorted(allowed_pids), current,
                )
                return False
        response = requests.post(f"http://127.0.0.1:{port}/api/exit", timeout=2)
        return response.status_code == 200
    # best-effort graceful shutdown — import/requests/json errors handled gracefully
    except (ImportError, OSError, requests.RequestException, json.JSONDecodeError) as exc:
        _logger.debug("graceful shutdown on port %s: %s", port, exc)
        return False


def _wait_for_port_free(port: int, *, skip_pid: Optional[int], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = [p for p in _pids_listening_on_port(port) if skip_pid is None or p != skip_pid]
        if not remaining:
            return True
        time.sleep(0.15)
    return not [p for p in _pids_listening_on_port(port) if skip_pid is None or p != skip_pid]


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return exit_code.value == STILL_ACTIVE
        # ctypes/Win32 API errors only
        except (ImportError, OSError, AttributeError, ValueError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_process_windows(pid: int) -> bool:
    try:
        import ctypes

        PROCESS_TERMINATE = 0x0001
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            if not ctypes.windll.kernel32.TerminateProcess(handle, 1):
                return False
            ctypes.windll.kernel32.WaitForSingleObject(handle, 3000)
            return not _process_alive(pid)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    # ctypes/Win32 API errors only
    except (ImportError, OSError, AttributeError, ValueError) as exc:
        _logger.debug("TerminateProcess pid %s: %s", pid, exc)
        return False


def _kill_pid_windows(port: int, pid: int, image: str) -> bool:
    _logger.info("Stopping port %s listener pid %s (%s)", port, pid, image)
    for args in (
        ["taskkill", "/F", "/PID", str(pid)],
    ):
        try:
            result = hidden_spawn.run(
                args,
                capture_output=True,
                text=True,
                timeout=4,
            )
            if result.returncode == 0 or not _process_alive(pid):
                return True
            err = (result.stderr or result.stdout or "").strip()
            if err:
                _logger.debug("%s: %s", " ".join(args), err)
        except subprocess.TimeoutExpired:
            _logger.debug("%s timed out", " ".join(args))
        if not _process_alive(pid):
            return True

    # F6 (ANTIVIRUS_AUDIT): the PowerShell `Stop-Process -Force` fallback was
    # a top-tier EDR heuristic. `_terminate_process_windows` already uses
    # `kernel32.TerminateProcess` directly via ctypes, which is the right
    # primitive. Fall straight through to it.
    return _terminate_process_windows(pid)


def _kill_pid(port: int, pid: int) -> bool:
    """Force-stop *pid*. Returns True if the process is gone afterward."""
    if pid == os.getpid():
        return True
    image = _process_image_name(pid) or "unknown"
    try:
        if os.name == "nt":
            if not _kill_pid_windows(port, pid, image):
                _logger.warning(
                    "Could not stop pid %s (%s) on port %s",
                    pid,
                    image,
                    port,
                )
                return False
        else:
            os.kill(pid, 15)
            time.sleep(0.25)
            try:
                os.kill(pid, 0)
                os.kill(pid, 9)
            except OSError:
                logger.debug("server_lifecycle: swallowed in a best-effort path", exc_info=True)
    # os.kill/os errors only — OSError, AttributeError
    except (OSError, AttributeError) as exc:
        _logger.debug("kill pid %s: %s", pid, exc)
    time.sleep(0.2)
    return not _process_alive(pid)


def _pid_is_vodrip_api(port: int, pid: int) -> bool:
    """True only when *pid* is our API — never kill unrelated port listeners."""
    image = (_process_image_name(pid) or "").upper()
    if "VOD-RIP" in image or "VOD_RIP" in image:
        return True
    try:
        import requests

        info = requests.get(f"http://127.0.0.1:{port}/api/info", timeout=1.0)
        from services.single_instance import is_vodrip_api_name

        if info.status_code == 200 and is_vodrip_api_name(info.json().get("name", "")):
            return True
    # best-effort API identity check — any error means not-our-API
    except (ImportError, OSError, requests.RequestException, json.JSONDecodeError, KeyError):
        logger.debug("server_lifecycle: swallowed in a best-effort path", exc_info=True)
    return False


def vodrip_api_healthy(port: int, *, timeout: float = 12.0) -> bool:
    """True when a healthy VOD.RIP API answers GET /api/info on *port*.

    Returns immediately when nothing is listening. While a listener exists
    but isn't answering yet (fresh instance mid-import), polls until
    *timeout* — closes the race where an automatic restart probes before
    the port owner's app has finished starting.
    """
    try:
        import requests
    except ImportError:
        return False
    from services.single_instance import is_vodrip_api_name

    deadline = time.monotonic() + timeout
    while True:
        if not _port_has_listener(port):
            return False
        try:
            info = requests.get(f"http://127.0.0.1:{port}/api/info", timeout=1.5)
            if info.status_code == 200 and is_vodrip_api_name(info.json().get("name", "")):
                return True
        # best-effort health probe — any error means not-healthy-yet
        except (OSError, requests.RequestException, json.JSONDecodeError, KeyError):
            logger.debug("server_lifecycle: swallowed in a best-effort path", exc_info=True)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.4)


def release_api_port(port: int, *, skip_pid: Optional[int] = None, timeout: float = 10.0) -> None:
    """Free *port* for a new VOD.RIP instance (graceful first; kill only our PIDs).

    Snapshot the listener PIDs at function start so any process that bound *port*
    AFTER we started (e.g. a freshly-spawned dev API) is not killed by us. This
    prevents a racing ``release_api_port`` call from one process killing the API
    just spawned by another.
    """
    # Fast path: nothing is listening, so we don't even need netstat/tasklist.
    if not _port_has_listener(port):
        return

    deadline = time.monotonic() + timeout
    # Snapshot listeners now — only these PIDs are eligible for kill. Any PID
    # that appears later (newly spawned by another process) is left alone.
    snapshot_pids = {
        p for p in _pids_listening_on_port(port)
        if skip_pid is None or p != skip_pid
    }
    def target_listeners() -> list[int]:
        return [p for p in snapshot_pids if _pid_is_vodrip_api(port, p)]

    listeners = target_listeners()
    if not listeners:
        if snapshot_pids:
            _logger.warning(
                "Port %s in use by non-VOD.RIP process(es) %s — not force-killing",
                port,
                sorted(snapshot_pids),
            )
        return

    _logger.info("Port %s busy — asking existing VOD.RIP API to exit", port)
    if _request_graceful_shutdown(port, allowed_pids=snapshot_pids):
        # Only count snapshot PIDs as gone — a new listener is not our target.
        if _wait_for_port_free(port, skip_pid=skip_pid, timeout=min(4.0, timeout)):
            _logger.info("Port %s released after graceful shutdown", port)
            return

    # DO NOT MURDER A HEALTHY API THAT IS MERELY BUSY. Measured 2026-10-27: the
    # same app reports `PREVIEW_TIMING event=segment_serve server_ms=7078` for a
    # 7.3 MB live segment, and during that fetch `/api/health` does not answer.
    # A takeover that decides "dead" on a fast probe therefore kills a perfectly
    # healthy server mid-preview - TerminateProcess(handle, 1) below is the only
    # code on this box that exits with code 1, which is exactly the code the dev
    # supervisor reports on every restart. So re-probe with a budget that outlasts
    # our own worst case before any kill. `VODRIP_TAKE_PORT=1` keeps the old,
    # unconditional takeover semantics for an operator who means it.
    if os.environ.get("VODRIP_TAKE_PORT", "").strip() != "1" and guard_api_port(
        port, timeout=12.0
    ):
        _logger.warning(
            "Port %s holder answers /api/health - leaving it alive "
            "(set VODRIP_TAKE_PORT=1 to force takeover)",
            port,
        )
        return

    while time.monotonic() < deadline:
        remaining = target_listeners()
        if not remaining:
            return

        _logger.info("Releasing port %s — stopping VOD.RIP listener(s): %s", port, remaining)
        for pid in remaining:
            if not _kill_pid(port, pid) and _process_alive(pid):
                _logger.warning(
                    "Could not stop pid %s (%s) on port %s",
                    pid,
                    _process_image_name(pid) or "unknown",
                    port,
                )

        # Wait for snapshot PIDs to release; ignore new listeners from elsewhere.
        deadline2 = time.monotonic() + 1.5
        while time.monotonic() < deadline2:
            live_targets = [p for p in snapshot_pids if _process_alive(p)]
            if not live_targets:
                break
            time.sleep(0.15)
        else:
            # Snapshot PIDs still alive after 1.5s — keep going in main loop.
            continue
        _logger.info("Port %s released", port)
        return

    still = target_listeners()
    if still:
        _logger.error("Port %s still busy after shutdown attempt: %s", port, still)


def guard_api_port(port: int, *, timeout: float = 12.0) -> bool:
    """First-wins API port guard — returns True when the caller should exit 0.

    A healthy VOD.RIP API on *port* belongs to another supervisor (dev
    server, tray app, user's own launch). Never double-bind: on Windows,
    SO_REUSEADDR lets a second bind steal the port and silently kills the
    first instance (observed: guarded-less ``python app.py`` died exit 1
    with no traceback when a later run.py launch won the race).

    Honors ``VODRIP_TAKE_PORT=1`` — releases the port instead (forced
    takeover, same semantics as the old inline check in run.py). Never
    touches unrelated listeners.

    *timeout* bounds the wait for a listener that exists but is not answering
    yet (``vodrip_api_healthy``). Callers that only need a fast pre-flight
    answer pass a short one; a silent port then reads as "boot anyway", which
    is the correct move for a starting or dying instance.
    """
    if os.environ.get("VODRIP_TAKE_PORT", "").strip() == "1":
        release_api_port(port, skip_pid=os.getpid())
        return False
    if vodrip_api_healthy(port, timeout=timeout):
        print(
            f"VOD.RIP API already running on :{port} — exiting "
            "(set VODRIP_TAKE_PORT=1 to force takeover)"
        )
        return True
    return False


def stop_api_server(
    port: Optional[int] = None,
    timeout: float = 4.0,
    *,
    wait_for_port: bool = True,
    restart: bool = False,
) -> None:
    """Signal uvicorn to exit and optionally wait until *port* is no longer listening.

    ``restart=True`` stops the current listener without permanently stopping the
    supervisor; normal application shutdown keeps the supervisor stop event set.
    """
    if not restart:
        _shutdown_event.set()
    with _server_lock:
        server = _uvicorn_server
    if server is not None:
        try:
            server.should_exit = True
        # uvicorn attribute/set error only
        except (AttributeError, RuntimeError) as exc:
            _logger.debug("uvicorn should_exit: %s", exc)

    if port is None or not wait_for_port:
        return

    if _wait_for_port_free(port, skip_pid=os.getpid(), timeout=timeout):
        return

    listeners = [
        p for p in _pids_listening_on_port(port)
        if p != os.getpid() and _pid_is_vodrip_api(port, p)
    ]
    if listeners:
        _logger.info("Force-releasing port %s (VOD.RIP pids: %s)", port, listeners)
        for pid in listeners:
            _kill_pid(port, pid)
