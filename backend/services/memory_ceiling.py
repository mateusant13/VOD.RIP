"""The dev API's declared private-commit ceiling, MEASURED instead of documented.

`backend/run.py` has said "Declared ceiling for this process: <= 900 MB private
commit" since the BLAS reservation pass, and nothing read it: the number lived in
a comment, the watcher's COMMIT DMs reported 1 012-1 059 MB, and a status claim
had no way to be wrong. This module turns the sentence into a sample.

Contract:
  * `start(ceiling_mb)` starts one daemon sampler (idempotent, never raises);
  * `sample()` reads this process's private commit NOW (psutil, ~0.2 ms) and
    records it with the ceiling it was judged against;
  * `status()` returns the last sample so a caller (`/api/health`) can publish
    `private_mb`, `ceiling_mb`, `over` and the AGE of the measurement - an old
    sample is visibly old instead of silently green.

The sampler is one thread at 60 s: it is a read of the process's own memory
counters, not a walk, and it must never be on a request path.
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

# MEASURED 2026-11-27 in a fresh process of this tree (psutil private commit),
# with OMP_NUM_THREADS/MKL_NUM_THREADS pinned to 1 BEFORE torch is imported:
#   deps + app + every router imported              95.4 MB
#   + `import torch`                               +859.6 MB
#   + all 232 module-level executor slots warm     +61.2 MB
#   ------------------------------------------------------------
#   worst case with every pool populated         1016.2 MB
# The old 900 MB declaration was written when the API held ~161 MB and never
# accounted for torch's import-time arena (1473.9 MB at the default 14 OMP
# threads; 0 MB of it is returned by a post-import set_num_threads). This is a
# declaration of what the pinned process can meet: 1016.2 MB + 18% headroom.
BUDGET_ITEMS_MB: tuple[tuple[str, float], ...] = (
    ("app module population (deps+app+routers)", 95.4),
    ("torch import with OMP/MKL pinned to 1", 859.6),
    ("232 saturated executor slots", 61.2),
)
DEFAULT_CEILING_MB = 1200
# Who this module's sampler belongs to when the caller does not say. The child
# passes its own name and ceiling (see services/archive_transcribe.py).
_OWNER = "backend/run.py (dev API)"
_SAMPLE_INTERVAL_S = 60.0
_lock = threading.Lock()
_started = False
_last: dict = {}


def _private_mb() -> float | None:
    try:
        import psutil

        return psutil.Process().memory_info().private / 1e6
    except Exception:  # noqa: BLE001 - a probe must never raise
        logger.debug("private commit probe unavailable", exc_info=True)
        return None


def sample(ceiling_mb: float = DEFAULT_CEILING_MB, *, owner: str = "") -> dict:
    """Read the current private commit and record it against *ceiling_mb*.

    *owner* names the process the ceiling belongs to in the warning — the
    dev API and the transcribe child share this module, and a warning that
    does not say WHICH process tripped sends the reader to `backend/run.py`
    for a 9.9 GB number that belongs to a child of the worker."""
    global _last
    mb = _private_mb()
    out = {
        "private_mb": None if mb is None else round(mb, 1),
        "ceiling_mb": float(ceiling_mb),
        "over": (mb is not None and mb > ceiling_mb),
        "owner": owner or _OWNER,
        "at": time.time(),
    }
    with _lock:
        _last = out
    if out["over"]:
        logger.warning(
            "private commit %.0f MB is over the declared %.0f MB ceiling for %s - "
            "this is a leak, not a pool",
            mb, ceiling_mb, out["owner"],
        )
    return out


def start(ceiling_mb: float = DEFAULT_CEILING_MB, *, owner: str = "") -> None:
    """Start the 60 s sampler once. Safe to call from any import order."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    who = owner or _OWNER

    def _run() -> None:
        while True:
            try:
                sample(ceiling_mb, owner=who)
            except Exception:  # noqa: BLE001 - the sampler dies only with the process
                logger.debug("memory ceiling sample failed", exc_info=True)
            time.sleep(_SAMPLE_INTERVAL_S)

    threading.Thread(target=_run, name="memory-ceiling", daemon=True).start()


def status() -> dict:
    """Last sample plus its age in seconds (None when never sampled)."""
    with _lock:
        last = dict(_last)
    if not last:
        return {"private_mb": None, "ceiling_mb": DEFAULT_CEILING_MB,
                "over": None, "age_s": None}
    last["age_s"] = round(time.time() - float(last.get("at") or 0), 1)
    last.pop("at", None)
    return last
