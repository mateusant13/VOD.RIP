"""How much CPU this process actually gets per wall second — measured, not assumed.

Several arms in this suite measure WALL-CLOCK latency or CPU-based liveness, and
the mandated launch form for a heavy job caps the process
(`python -m watcher run --cpu 40 -- ...`). The cap is not readable from inside:
`QueryInformationJobObject(hJob=None, JobObjectCpuRateControlInformation)` reports
`ControlFlags=0` while the throttle is demonstrably in force (probed twice from
inside the capped child, 2026-11-08). So the throttle is measured instead, with a
0.3 s busy loop: cpu-seconds divided by wall-seconds.

Below `HEALTHY_SHARE` an arm whose premise is "this process gets CPU" reports
itself SKIPPED with the number, instead of going red for a reason that is not the
code under test.
"""
from __future__ import annotations

import os
import time

# 0.25, not 0.60: measured inside the cage (2026-11-08), a run at the default
# 20 % ceiling gets a share of ~0.36-0.47, and a 0.60 threshold SKIPPED the whole
# module there - a skip counted as a pass is exactly the suppression this helper
# must not become. At 0.25 only a genuinely starved box (--cpu 5 measured 0.05)
# reports itself skipped; the ordinary capped run RUNS its arms.
HEALTHY_SHARE = 0.25


def cpu_share(seconds: float = 0.30) -> float:
    start_cpu, start_wall = sum(os.times()[:2]), time.perf_counter()
    stop_at = start_wall + seconds
    x = 0
    while time.perf_counter() < stop_at:
        for _ in range(2000):
            x += 1
    cpu = sum(os.times()[:2]) - start_cpu
    wall = time.perf_counter() - start_wall
    return cpu / wall if wall > 0 else 0.0


SHARE = cpu_share()
CAPPED_REASON = (
    "this process gets %.2f cpu-seconds per wall second: a capped or loaded box. "
    "These arms measure wall-clock latency / CPU-based liveness, so they would be "
    "red for a reason that is not the code under test. Run this file uncapped."
    % SHARE
)

def require_cpu(floor: float = HEALTHY_SHARE) -> float:
    """Measure the share AT TEST TIME and skip only if the box is truly starved.

    The module-level constant cannot decide this: measured 2026-11-08, the same
    file read 0.728 in a fresh capped process and 0.00 when imported by pytest
    inside the SAME cage (the job's accounting is not warm at import, and the
    import itself is CPU-heavy). A skip decided at import therefore suppressed 13
    real arms on a box that could run them - a skip counted as a pass. Called from
    the arm itself, after the collector and the fixtures are done, the number is
    real.
    """
    share = cpu_share(0.15)
    if share < floor:
        import pytest
        # skip-until: 2026-12-15 needs an uncapped CPU lane (cpu_share(0.15) >= floor); a caged lane clamps share below it
        pytest.skip(
            "this process gets %.2f cpu-seconds per wall second (floor %.2f): the "
            "arm's premise is that it gets CPU, so the measurement would be about "
            "the box. Re-run uncapped." % (share, floor))
    return share
