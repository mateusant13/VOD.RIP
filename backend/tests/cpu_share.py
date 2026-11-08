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

HEALTHY_SHARE = 0.60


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
