"""Two-arm proof for the extreme arm's ops/s false positive.

Reads the actuator from I:\\!watcher. No OS process is ever started, signalled
or killed: FakeKiller only records the identity it was asked to terminate.
Ceilings: one short python, <1 MB I/O, no browser, <60 s wall, no network.
"""
from __future__ import annotations

import sys
import time
from types import SimpleNamespace

sys.path.insert(0, r"I:\!watcher")

from watcher import stutterrelief as relief  # noqa: E402
from watcher.perf import Thresholds  # noqa: E402

ROOT = 424242
LINE = 20000.0
MBPS = 1_000_000


class Clock:
    def __init__(self, now: float):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class FakeDisk:
    def __init__(self):
        self.queue_avg = 20.0
        self.queue_now = 20
        self.latency_ms = 377.0
        self.letter = "I"
        self.busy_pct = 2000.0

    def worst(self):
        return self


class FakeBackend:
    def prime(self, procs):
        for p in procs:
            self.identity(p.pid)

    def identity(self, pid):
        return f"pid{pid}.exe", 999000.0

    def open(self, pid):
        return SimpleNamespace(
            pid=pid, handle=1, originals=SimpleNamespace(priority=0x20, io=2)
        )

    def eco_was(self, handle):
        return False

    def demote(self, handle, e_ids):
        return True, "ecoqos"

    def lift(self, handle, state):
        return True, "ecoqos"

    def close(self, handle):
        return None


class FakeKiller:
    """Records termination requests; never opens a handle to a real process."""

    def __init__(self, procs):
        self.names = {p.pid: p.name for p in procs}
        self.create = {p.pid: p.create_time for p in procs}
        self.killed: list[int] = []
        self.log: list[str] = []

    def identity(self, pid):
        if pid not in self.names:
            raise ProcessLookupError(pid)
        return self.names[pid], self.create[pid]

    def kill(self, pid, *, create_time, name):
        if pid not in self.names:
            return False, "gone"
        if abs(self.create[pid] - float(create_time)) >= 0.01:
            return False, "create-time-moved"
        del self.names[pid]
        self.killed.append(pid)
        self.log.append(
            f"TERMINATE pid={pid} name={name} create_time={create_time:.3f}"
        )
        return True, "killed"


class FakeNotifier:
    def __init__(self):
        self.enabled = True
        self.kill_dms = []
        self.offense_dms = []

    def deliver(self, culprit, count=1, bursting=False):
        record = f"dm-kill-{len(self.kill_dms) + 1}"
        self.kill_dms.append((culprit, record))
        return SimpleNamespace(record=record, reason="", injected=True)

    def send_offense(self, culprit, key, floor_s=600.0):
        record = f"dm-offense-{len(self.offense_dms) + 1}"
        self.offense_dms.append((str(key), culprit, record))
        return SimpleNamespace(record=record, reason="", injected=True)


def make_proc(now: float, ops: float):
    return SimpleNamespace(
        pid=ROOT,
        parent_pid=0,
        name="python.exe",
        exe=r"C:\Program Files\Python311\python.exe",
        cwd=r"C:\...\VOD.RIP\backend",
        cmdline=r"C:\Program Files\Python311\python.exe run.py",
        cpu_pct_of_machine=2.89,
        io_read_bps=1.23662 * MBPS,
        io_write_bps=0.0,
        io_ops_bps=float(ops),
        commit_bytes=0.0,
        create_time=now - 2.0,  # born inside the 45 s rule-(d) window
        project_id="proj-a",
        is_protected=False,
        is_game=False,
        is_foreground=False,
    )


def make_sample(now: float):
    return SimpleNamespace(
        ts=now,
        stall_gap_ms=400.0,
        dpc_pct=30.0,
        dpc_max_core_pct=1.0,
        irq_pct=0.0,
        irq_max_core_pct=1.0,
        disk=FakeDisk(),
        creation=None,
        commit_pct=40.0,
        stall=SimpleNamespace(actor_pid=ROOT, peak_gap_ms=0.0),
    )


def rate_row(ts: float, ops: float, *, carry_ops: bool = True):
    row = SimpleNamespace(ts=ts, pid=ROOT, cpu_pct=2.89, io_mbps=1.23662)
    if carry_ops:
        row.io_ops = float(ops)
    return row


def run_arm(name: str, rows, *, firing_ops: float, expect_kill: bool, carry_ops: bool = True):
    now = time.time()
    proc = make_proc(now, firing_ops)
    emitted: list[tuple[str, dict]] = []

    def fake_emit(kind, **kw):
        emitted.append((kind, kw))
        return True

    real_emit = relief.journal_emit
    relief.journal_emit = fake_emit
    try:
        clock = Clock(now)
        killer = FakeKiller([proc])
        notifier = FakeNotifier()
        actuator = relief.StutterRelief(
            SimpleNamespace(e_cpu_set_ids=[]),
            backend=FakeBackend(),
            clock=clock,
            killer=killer,
            notifier=notifier,
            dm_async=False,
            tui_free=[],
            tui_free_cmdline=[],
        )
        report = actuator.tick(
            sample=make_sample(now),
            procs=[proc],
            thresholds=Thresholds(),
            activity_rows=rows,
        )
    finally:
        relief.journal_emit = real_emit

    print(f"--- ARM {name} ---")
    print(f"arm={name} firing_ops={firing_ops:g} line={LINE:g} "
          f"reason={report.get('reason', '')} killed={len(killer.killed)}")
    for line in killer.log:
        print(f"actuator.killer {line}")
    for kind, kw in emitted:
        keep = {k: kw[k] for k in (
            "reason", "measured", "threshold", "unit", "rate_verdict",
            "rate_window_s", "rate_mean", "rate_latest", "rate_ticks",
            "rate_samples", "rate_over_ticks", "rate_over_span_s", "killed",
        ) if k in kw}
        print(f"actuator.journal kind={kind} {keep}")
    if not emitted:
        print("actuator.journal <no row>")
    for culprit, record in notifier.kill_dms:
        print(f"actuator.dm {record} killed={getattr(culprit, 'killed', '?')}")

    killed = bool(killer.killed)
    assert killed == expect_kill, (
        f"{name}: expected killed={expect_kill}, got {killer.killed}; "
        f"reason={report.get('reason', '')}"
    )
    kinds = {k for k, _ in emitted}
    if expect_kill:
        assert relief.KIND_EXTREME_KILL in kinds, emitted
    else:
        assert relief.KIND_EXTREME_REFUSED in kinds, emitted
        assert not notifier.kill_dms, "a refused kill must not send a kill DM"
    print(f"ARM {name}: PASS (killed={killed}, expected={expect_kill})")
    return emitted


def main() -> int:
    now = time.time()
    # The owner's measured 2026-11-26 boot wave: ~3 s at 972 574 ops/s,
    # then 57 s at ~1 046 ops/s. One ring tick per second, 60 s window.
    spike = [
        rate_row(now - 59.0 + i, 972574.0 if i < 3 else 1046.0)
        for i in range(60)
    ]
    # The genuine case: the same process holding the owner's measured
    # 106 084 ops/s for the whole 60 s window.
    sustained = [rate_row(now - 59.0 + i, 106084.0) for i in range(60)]
    # No ops column at all: the window cannot measure the line (old behaviour).
    unknown = [rate_row(now - 59.0 + i, 106084.0, carry_ops=False) for i in range(60)]

    run_arm("boot-wave-spike", spike, firing_ops=972574.0, expect_kill=False)
    run_arm("sustained-60s", sustained, firing_ops=106084.0, expect_kill=True)
    run_arm("ops-column-absent", unknown, firing_ops=106084.0, expect_kill=False,
            carry_ops=False)
    print("ALL ARMS PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
