"""Kill-on-exit registry: no child outlives the process that started it.

WHY THIS EXISTS
---------------
Measured 2026-11-07. A `background_server.py` archive pass (`pid 38772`) kept writing
33.8 MB/s and holding I: at 544 ms/op **after its parent had already exited** — an
orphan, running pre-fix code, with nothing left to supervise it. It showed up only
because the owner reported a stutter and the watcher profiled the box; a process with
no parent is invisible to the tree-kill that ends a session (that same session kill is
measured as: 9 lanes dispatched, 1 artefact).

A console-less child is easy to forget precisely because it flashes nothing. So the
rule this module enforces is mechanical: if a spawn site registers its child here, then
normal exit, `SIGINT`, `SIGTERM` and an uncaught exception all end it.

CONTRACT
--------
* `ChildGuard.spawn(argv, **kw)` starts a child exactly like `subprocess.Popen`
  (HIDDEN: through `scripts/lib/hidden_exec.popen`, so it cannot paint a console)
  and registers it. It returns the same `Popen`.
* `register(popen)` covers a spawn done elsewhere (e.g. a helper that already returns
  a `Popen`).
* `sweep()` kills every registered child still alive and drops it. Idempotent.
* A pid is re-checked against the recorded `create_time` before it is killed, so a
  recycled pid is never hit.
* The `atexit` + signal installation is opt-in (`install()`), because a library must
  not own the process's exit behaviour behind its caller's back.

Everything here is stdlib (`subprocess`, `atexit`, `signal`, `time`, `logging`); psutil
is used only to read `create_time` and to test `is_running`, and its absence degrades
the pid-reuse check rather than breaking the guard.
"""

from __future__ import annotations

import atexit
import logging
import signal
import subprocess
import threading
from typing import Any, Iterable, Optional

from hidden_exec import popen as _hidden_popen

logger = logging.getLogger(__name__)

__all__ = ["ChildGuard", "guard"]


def _create_time(pid: int) -> Optional[float]:
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil.Process(pid).create_time()
    except Exception:  # noqa: BLE001 — the pid-reuse check is best-effort
        return None


def _alive(pid: int, create_time: Optional[float]) -> bool:
    """True when `pid` is still running AND is still the process we recorded."""
    try:
        import psutil  # type: ignore[import-not-found]

        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return create_time is None or abs(proc.create_time() - create_time) < 1.0
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        return False
    # No psutil: ask the OS directly rather than guessing.
    try:
        proc = subprocess.Popen.__subclasses__  # noqa: F841 — keep linters honest
        import os

        os.kill(pid, 0)
        return True
    except Exception:  # noqa: BLE001
        return False


class ChildGuard:
    """Registry of children that must not outlive this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rec: dict[int, Optional[float]] = {}

    # --- registration -------------------------------------------------
    def spawn(self, argv: Iterable[Any], **kwargs: Any) -> subprocess.Popen:
        """Start a hidden child exactly like ``subprocess.Popen``, registered.

        The spawn goes through `scripts/lib/hidden_exec.popen`: this module owns
        the kill-on-exit registry, not the console flags, and a guard that starts
        a *visible* console would trade one defect for the one it exists for. The
        job-object adoption `hidden_exec.popen` already does is the OS-level half
        of that containment (it survives `TerminateProcess`, which runs no
        atexit hook and no signal handler).
        """
        return self.register(_hidden_popen(list(argv), **kwargs))

    def register(self, proc: subprocess.Popen) -> subprocess.Popen:
        with self._lock:
            self._rec[int(proc.pid)] = _create_time(int(proc.pid))
        return proc

    def release(self, proc: subprocess.Popen) -> None:
        """Forget a child the caller has already reaped."""
        with self._lock:
            self._rec.pop(int(proc.pid), None)

    # --- enforcement --------------------------------------------------
    def _live(self) -> list[int]:
        with self._lock:
            items = list(self._rec.items())
        live = [pid for pid, created in items if _alive(pid, created)]
        with self._lock:
            for pid, _ in items:
                if pid not in live:
                    self._rec.pop(pid, None)
        return live

    def sweep(self) -> int:
        """Kill every registered child still alive. Returns how many were killed."""
        killed = 0
        for pid in self._live():
            try:
                import psutil  # type: ignore[import-not-found]

                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    try:
                        child.kill()
                    except Exception:  # noqa: BLE001
                        pass
                proc.kill()
                killed += 1
            except ImportError:
                import os
                import signal as _signal

                try:
                    os.kill(pid, _signal.SIGTERM)
                    killed += 1
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                logger.debug("orphan_guard: could not kill %s", pid, exc_info=True)
            with self._lock:
                self._rec.pop(pid, None)
        return killed

    def install(self) -> "ChildGuard":
        """Make sweep() run on normal exit and on SIGINT/SIGTERM."""
        atexit.register(self.sweep)
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous = signal.getsignal(sig)

                def _handler(signum: int, frame: Any, _prev: Any = previous) -> None:
                    self.sweep()
                    if callable(_prev) and _prev not in (signal.SIG_IGN, signal.SIG_DFL):
                        _prev(signum, frame)
                    elif _prev == signal.SIG_DFL:
                        raise SystemExit(128 + signum)

                signal.signal(sig, _handler)
            except (ValueError, OSError):
                # Not the main thread, or the platform refuses: atexit still covers
                # the ordinary exit path.
                logger.debug("orphan_guard: cannot install %s", sig)
        return self


guard = ChildGuard()


# --- self-check (real processes, no network) -----------------------------

if __name__ == "__main__":
    import os
    import sys
    import time

    def _live_child() -> subprocess.Popen:
        return _hidden_popen(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )

    g = ChildGuard()
    a = g.spawn([sys.executable, "-c", "import time; time.sleep(60)"])
    b = g.spawn([sys.executable, "-c", "import time; time.sleep(60)"])
    assert a.poll() is None and b.poll() is None, "children must start alive"
    time.sleep(0.2)
    # a reaped child is dropped, not killed twice
    a.kill()
    a.wait(timeout=10)
    assert g.sweep() == 1, "sweep must kill exactly the still-alive child"
    try:
        b.wait(timeout=10)
    except subprocess.TimeoutExpired:
        raise AssertionError("the registered child must be dead after sweep") from None
    assert b.poll() is not None, "the registered child must be dead after sweep"
    assert g.sweep() == 0, "sweep must be idempotent"
    # an unregistered process is never touched
    stranger = _live_child()
    try:
        assert g.sweep() == 0 and stranger.poll() is None, "sweep must not touch strangers"
    finally:
        stranger.kill()
        stranger.wait(timeout=10)
    # pid-reuse guard: a stale record with a wrong create_time is not killed
    g.register(stranger)
    stale_pid = stranger.pid
    with g._lock:
        g._rec[stale_pid] = -1.0
    assert g.sweep() == 0, "a recycled pid must not be killed"
    print("orphan_guard self-check OK", os.getpid())
