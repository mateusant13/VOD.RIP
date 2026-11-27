"""Bounded evidence row: what a SECOND worker start costs versus a second
inference in the SAME resident process.

This is the instrument behind the 2026-11-26 worker-residency change. It uses
only psutil (already a project dependency) and never touches the live archive
DB, the shared :7897 API, or the GPU: it launches ONE child at a time with a
CPU parakeet recognizer, samples that CHILD's `io_counters()` / `cpu_times()`,
and stops at its own log markers.

Declared ceilings (also enforced below):
  CPU 10% of ONE core -- supplied by `watcher run --cpu 10 --single`
  3 GiB private commit, 2 GB read per child, 1 child at a time, 180 s window
  1.5 s box sample before the run; >85% busy => STARVED, retry once

Run:
  py -3 I:/!watcher/watcher.py run --cpu 10 --single model-residency-probe \
      --timeout 180 --cwd <repo> -- py -3 scripts/measure-resident-model-load.py
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

BACKEND = Path(__file__).resolve().parent.parent / "backend"
READ_CEILING = 2_000_000_000        # 2 GB per child
COMMIT_CEILING = 3 * 1024 ** 3      # 3 GiB private commit
WINDOW_S = 180.0
BOX_BUSY_CEILING = 85.0
SAMPLE_S = 0.05

CEILINGS = (
    "CPU 10% of one core (watcher --cpu 10 --single); "
    "private commit <=3 GiB; read <=2 GB/child; "
    "1 child at a time; window <=180 s; box busy <=85%"
)


def _box_sample(seconds: float = 1.5) -> dict:
    """Busy % over a 1.5 s window plus the three biggest CPU holders."""
    pids = {p.pid: p for p in psutil.process_iter(["name"])}
    before = {}
    for pid, p in pids.items():
        try:
            before[pid] = sum(p.cpu_times()[:2])
        except psutil.Error:
            pass
    busy = []
    n = max(1, int(seconds / 0.25))
    for _ in range(n):
        busy.append(psutil.cpu_percent(interval=0.25))
    top = []
    for pid, p in pids.items():
        if pid not in before:
            continue
        try:
            delta = sum(p.cpu_times()[:2]) - before[pid]
        except psutil.Error:
            continue
        top.append((delta, pid, p.name()))
    top.sort(reverse=True)
    return {
        "busy_pct": round(sum(busy) / len(busy), 2),
        "top3": [
            {"pid": pid, "name": name, "cpu_s": round(d, 3)}
            for d, pid, name in top[:3]
        ],
        "seconds": seconds,
    }


def _arm_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    # The probe is CPU-only: no CUDA context, no shared VRAM with the seat API.
    env["VODRIP_PARAAKEET"] = "1"
    env["VODRIP_NO_CUDA_LIBS"] = "1"
    env["VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER"] = "0"
    return env


def _run_arm(arm: str, deadline: float) -> dict:
    """Launch ONE child, sample its counters, return stage facts at its markers."""
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--child", arm],
        cwd=str(BACKEND), env=_arm_env(),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
     **no_window_kwargs({}), )
    child = psutil.Process(proc.pid)
    marks: dict = {}
    lines: queue.Queue = queue.Queue()
    tail: list[str] = []
    started = time.perf_counter()

    def _reader() -> None:
        for line in proc.stdout:
            text = line.rstrip()
            tail.append(text)
            del tail[:-30]
            lines.put((text, time.perf_counter()))
        lines.put(("__EOF__", time.perf_counter()))

    threading.Thread(target=_reader, daemon=True).start()
    peak_commit = 0
    last = {"read": 0, "ops": 0, "write": 0, "cpu": 0.0, "rss": 0}
    while True:
        now = time.perf_counter()
        try:
            io = child.io_counters()
            cpu = sum(child.cpu_times()[:2])
            mem = child.memory_full_info()
            last = {
                "read": io.read_bytes, "ops": io.read_count,
                "write": io.write_bytes, "cpu": cpu, "rss": mem.rss,
            }
            peak_commit = max(peak_commit, mem.private)
        except psutil.Error:
            pass
        if peak_commit > COMMIT_CEILING:
            raise RuntimeError(f"private commit {peak_commit} exceeded ceiling")
        if last["read"] > READ_CEILING:
            raise RuntimeError(f"child read {last['read']} exceeded ceiling")
        if now - started > deadline:
            raise RuntimeError(f"{arm}: exceeded the {deadline:.0f}s window")
        try:
            line, at = lines.get(timeout=SAMPLE_S)
        except queue.Empty:
            continue
        if line == "__EOF__":
            break
        if line.startswith("MARK "):
            parts = line.split()
            name = parts[1]
            marks[name] = {
                "wall_ms": round((at - started) * 1000.0, 1),
                "read_bytes": last["read"], "read_ops": last["ops"],
                "write_bytes": last["write"],
                "cpu_s": round(last["cpu"], 3),
                "child_ms": float(parts[2]) if len(parts) > 2 else 0.0,
                "detail": " ".join(parts[3:]),
            }
    rc = proc.wait(timeout=5)
    return {"arm": arm, "pid": proc.pid, "rc": rc, "marks": marks,
            "peak_private_bytes": peak_commit, "final": last, "tail": tail,
            "total_wall_ms": round((time.perf_counter() - started) * 1000.0, 1)}


def _child(arm: str) -> int:
    sys.path.insert(0, str(BACKEND))
    from services import archive_transcribe as at

    def mark(name: str, seconds: float, detail: str = "") -> None:
        print(f"MARK {name} {seconds:.6f} {detail}", flush=True)

    t0 = time.perf_counter()
    if arm == "boot-only":
        # The counterfactual WORKER START: pay the interpreter/module import
        # and STOP before the model load. This is the delta residency removes.
        mark("boot_done", time.perf_counter() - t0)
        return 0
    import numpy as np

    t1 = time.perf_counter()
    rec = at._load_parakeet(provider="cpu")
    mark("model_loaded", time.perf_counter() - t1)
    audio = np.zeros(at.SAMPLE_RATE, dtype=np.float32)  # 1 s of real silence
    texts = []
    for i in (1, 2):
        s = time.perf_counter()
        stream = rec.create_stream()
        stream.accept_waveform(at.SAMPLE_RATE, audio)
        with at.transcription_cpu_limiter(2):
            rec.decode_stream(stream)
        result = stream.result
        elapsed = time.perf_counter() - s
        texts.append(result.text)
        mark(f"inference_{i}", elapsed, repr(result.text))
    digest = hashlib.sha256(" | ".join(texts).encode("utf-8")).hexdigest()
    print(f"TRANSCRIPT_SHA256 {digest}", flush=True)
    return 0


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        return _child(sys.argv[2])
    print(f"CEILINGS {CEILINGS}")
    box = _box_sample()
    print(f"BOX_SAMPLE {json.dumps(box)}")
    starved = box["busy_pct"] > BOX_BUSY_CEILING
    if starved:
        print("BOX_SAMPLE STARVED — retrying once after 5 s")
        time.sleep(5.0)
        box = _box_sample()
        print(f"BOX_SAMPLE_RETRY {json.dumps(box)}")
        starved = box["busy_pct"] > BOX_BUSY_CEILING

    deadline = time.monotonic() + WINDOW_S
    loaded = _run_arm("load-infer", deadline)
    started = _run_arm("boot-only", deadline)
    print(f"RESULT loaded={json.dumps(loaded)}")
    print(f"RESULT second_worker_start={json.dumps(started)}")
    if loaded["rc"] != 0 or "inference_2" not in loaded["marks"]:
        print("FAILED load-infer child; last lines:")
        for line in loaded.get("tail", []):
            print("  " + line)
        return 3
    marks = loaded["marks"]
    first = marks["inference_1"]
    second = marks["inference_2"]
    boot = started["marks"]["boot_done"]
    model = marks["model_loaded"]
    print(
        "BEFORE first worker: bytes_before_first_inference={} MB cpu={}s "
        "wall_to_first_inference={}ms child_inference_ms={:.1f} process_count=1".format(
            round(first["read_bytes"] / 1e6, 1), first["cpu_s"],
            first["wall_ms"], first["child_ms"],
        )
    )
    print(
        "AFTER resident second inference: delta_bytes={} MB child_inference_ms={:.1f} "
        "process_count=1".format(
            round((second["read_bytes"] - first["read_bytes"]) / 1e6, 3), second["child_ms"],
        )
    )
    print(
        "COUNTERFACTUAL second worker start (spawn, no model load): "
        "bytes={} MB wall={}ms process_count=1 (old contract: 2)".format(
            round(boot["read_bytes"] / 1e6, 1), boot["wall_ms"],
        )
    )
    print(
        "STAGES model_load_bytes={} MB ({} ms), boot_bytes={} MB ({} ms)".format(
            round((model["read_bytes"] - boot["read_bytes"]) / 1e6, 1),
            model["wall_ms"], round(boot["read_bytes"] / 1e6, 1), boot["wall_ms"],
        )
    )
    print(f"BOX_SAMPLE_FINAL starved={starved}")
    return 2 if starved else 0


if __name__ == "__main__":
    sys.exit(main())
