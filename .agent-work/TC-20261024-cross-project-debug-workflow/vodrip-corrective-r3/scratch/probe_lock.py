"""Mechanism probe B: is an OS advisory lock (msvcrt.locking) an exclusive,
crash-releasing single-writer latch on one output directory?

Arms:
  HOLD        a child takes the lock and holds it 3 s -> acquirer must REFUSE at once
  CRASH       a child takes the lock and is killed    -> acquirer must SUCCEED
  TWO-WRITER  two acquirers contend at the same instant -> exactly one wins

The refusal must be immediate (non-blocking) and the winner must be unique;
otherwise the latch is a queue, not a guard, or it deadlocks.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ACQUIRE = r'''import msvcrt, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
try:
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
except OSError as exc:
    print("BUSY:%d" % (exc.errno or 0))
    sys.exit(4)
print("GOT")
sys.stdout.flush()
time.sleep(float(sys.argv[2]))
os.close(fd)
'''


def acquire(lock: Path, hold: float = 0.0, timeout: float = 10.0):
    started = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", ACQUIRE, str(lock), str(hold)],
                          capture_output=True, text=True, timeout=timeout)
    return {"out": proc.stdout.strip(), "rc": proc.returncode,
            "elapsed_s": round(time.monotonic() - started, 2)}


def main():
    root = Path(tempfile.mkdtemp(prefix="probe-lock-"))
    lock = root / ".delta-minimize.lock"
    lock.write_bytes(b"\0")

    # HOLD: a live holder must make a second acquirer refuse, and refuse fast.
    holder = subprocess.Popen([sys.executable, "-c", ACQUIRE, str(lock), "3"],
                              stdout=subprocess.PIPE, text=True)
    first = holder.stdout.readline().strip()
    second = acquire(lock, 0.0)
    holder.wait(timeout=15)
    hold_arm = {"holder": first, "second": second,
                "refused_fast": second["out"].startswith("BUSY") and second["elapsed_s"] < 1.5}

    # CRASH: a holder killed outright must not strand the lock.
    victim = subprocess.Popen([sys.executable, "-c", ACQUIRE, str(lock), "30"],
                              stdout=subprocess.PIPE, text=True)
    got = victim.stdout.readline().strip()
    victim.kill()
    victim.wait(timeout=10)
    time.sleep(0.2)
    after_crash = acquire(lock, 0.0)
    crash_arm = {"victim": got, "after": after_crash,
                 "released": after_crash["out"] == "GOT"}

    # TWO-WRITER: launch two simultaneously, count winners.
    procs = [subprocess.Popen([sys.executable, "-c", ACQUIRE, str(lock), "1.5"],
                              stdout=subprocess.PIPE, text=True) for _ in range(2)]
    outs = [p.stdout.readline().strip() for p in procs]
    for p in procs:
        p.wait(timeout=20)
    two_arm = {"outs": outs,
               "winners": sum(1 for o in outs if o == "GOT"),
               "losers": sum(1 for o in outs if o.startswith("BUSY"))}

    verdict = (hold_arm["holder"] == "GOT" and hold_arm["refused_fast"]
               and crash_arm["released"]
               and two_arm["winners"] == 1 and two_arm["losers"] == 1)
    print(json.dumps({"HOLD": hold_arm, "CRASH": crash_arm, "TWO-WRITER": two_arm},
                     indent=2))
    print("PROBE-B %s" % ("PASS: exclusive, non-blocking, crash-releasing"
                          if verdict else "FAIL"))
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
