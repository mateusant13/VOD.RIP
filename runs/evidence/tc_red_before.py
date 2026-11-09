"""RED-BEFORE / GREEN-AFTER for the adopted fetch child.

Runs the SAME adoption assertion twice against the same sleeper command:
  OLD: _run_fetch_child replaced by the pre-fix `hidden_spawn.run` body
  NEW: the real _run_fetch_child
Exit code 1 when the old shape is (correctly) not adopted, 0 when the new one is.
"""
import ctypes
import subprocess
import sys
import threading
import time

sys.path.insert(0, ".")
from services import archive_transcribe as at
from services import hidden_spawn

SLEEPER = [sys.executable, "-c", "import time; time.sleep(30)"]


def in_job(proc) -> bool:
    job = hidden_spawn._job()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    k.IsProcessInJob.restype = ctypes.c_int
    r = ctypes.c_int(0)
    ok = k.IsProcessInJob(
        ctypes.c_void_p(int(proc._handle)),
        ctypes.c_void_p(job._vodrip_job),
        ctypes.byref(r),
    )
    return bool(ok and r.value)


def observe(spawn) -> bool:
    seen = {}
    real = subprocess.Popen

    def spy(*a, **kw):
        p = real(*a, **kw)
        seen.setdefault("proc", p)
        return p

    subprocess.Popen = spy
    t = threading.Thread(target=lambda: _swallow(spawn), daemon=True)
    t.start()
    deadline = time.monotonic() + 20
    while "proc" not in seen and time.monotonic() < deadline:
        time.sleep(0.02)
    subprocess.Popen = real
    proc = seen.get("proc")
    assert proc is not None, "no child was spawned"
    try:
        return in_job(proc)
    finally:
        proc.kill()
        t.join(5)


def _swallow(fn):
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def old_shape():
    hidden_spawn.run(SLEEPER, capture_output=True, timeout=25.0)


def new_shape():
    at._run_fetch_child(SLEEPER, 25.0)


for label, fn in (("OLD hidden_spawn.run", old_shape), ("NEW _run_fetch_child", new_shape)):
    adopted = observe(fn)
    print(f"{label:<28} adopted_into_kill_on_close_job = {adopted}")
    if label.startswith("OLD") and adopted:
        sys.exit(2)
    if label.startswith("NEW") and not adopted:
        print("FAIL: the fetch child is still not adopted")
        sys.exit(1)
print("RESULT: old shape NOT adopted (the leak), new shape adopted")
sys.exit(0)
