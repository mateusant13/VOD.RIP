"""Ceiling probe for the transcribe fetch lane (TC-20261109-transcribe-stall-ceiling).

Measures, with the REAL `_run_fetch_child` (the same watchdog/kill path the
worker uses) and real ffmpeg children:

  * one fetch pull: bytes/s and %c of the ffmpeg child,
  * two concurrent pulls: the marginal bytes/s and %c of the SECOND stream,
  * the declared STALL floor: `_FETCH_STALL_FLOOR_BPS` and the bytes a window
    of `_FETCH_STALL_WINDOW_S` must add.

Input is a LOCAL 600 s 16 kHz mono FLAC at `-readrate 12`, so the pull paces
like the CDN path without touching the network (the live CDN stall cannot be
reproduced on demand; the stall arm is the driven test
`test_a_trickling_pull_is_killed_by_the_stall_floor`).

Run (per the lane rules): pythonw.exe, output redirected to a file.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

import psutil  # noqa: E402

from services import archive_transcribe as at  # noqa: E402
from services import hidden_spawn  # noqa: E402


def _make_source(path: Path, seconds: float) -> None:
    ffmpeg = at._resolve_ffmpeg_exe()
    hidden_spawn.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:sample_rate=16000", "-t", str(seconds),
         *at._FETCH_CODEC_ARGS, str(path)],
        capture_output=True, timeout=600,
    )


def _pull_cmd(src: Path, dst: Path) -> list:
    return [
        at._resolve_ffmpeg_exe(), "-y", "-v", "error", "-readrate", "12",
        "-i", str(src), "-threads", "1", "-vn", "-ac", "1", "-ar", "16000",
        *at._FETCH_CODEC_ARGS, str(dst),
    ]


def _run_lane(src: Path, tmp: Path, n: int, results: dict) -> None:
    samples = []
    stop = threading.Event()

    def _sample():
        last: dict = {}
        while not stop.is_set():
            now = time.monotonic()
            total = 0.0
            for child in psutil.Process().children(recursive=True):
                try:
                    ct = sum(child.cpu_times()[:2])
                except psutil.Error:
                    continue
                prev = last.get(child.pid)
                if prev is not None:
                    delta_ct = ct - prev[0]
                    delta_wall = now - prev[1]
                    if delta_wall > 0:
                        total += min(100.0, 100.0 * delta_ct / delta_wall)
                last[child.pid] = (ct, now)
            samples.append(total)
            time.sleep(0.5)

    sampler = threading.Thread(target=_sample, daemon=True)
    sampler.start()
    started = time.monotonic()
    threads = []
    out_paths = [tmp / f"lane-{n}-{i}.flac" for i in range(n)]

    def _one(out: Path) -> None:
        try:
            at._run_fetch_child(
                _pull_cmd(src, out), 200.0, watch_path=out,
                stall_s=600.0,  # the probe is not a stall test: one long window
            )
        except Exception as exc:  # noqa: BLE001 - recorded in the result
            results.setdefault("errors", []).append(repr(exc)[:200])

    for out in out_paths:
        t = threading.Thread(target=_one, args=(out,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    elapsed = time.monotonic() - started
    stop.set()
    sampler.join(timeout=5.0)
    size = sum(p.stat().st_size for p in out_paths if p.is_file())
    results[n] = {
        "wall_s": elapsed,
        "bytes": size,
        "bps": size / elapsed if elapsed else 0.0,
        "cpu_peak": max(samples) if samples else 0.0,
        "cpu_mean": sum(samples) / len(samples) if samples else 0.0,
    }
    for p in out_paths:
        try:
            p.unlink()
        except OSError:
            pass


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="tc-ceiling-probe-"))
    src = tmp / "source.flac"
    _make_source(src, 60.0)
    src_bytes = src.stat().st_size
    results: dict = {}
    for n in (1, 2):
        _run_lane(src, tmp, n, results)
    print(f"source: {src_bytes} B of FLAC (60 s of 16 kHz mono)")
    if results.get("errors"):
        print("lane errors:", results["errors"])
    print(f"floor: {at._FETCH_STALL_FLOOR_BPS:.0f} B/s over "
          f"{at._FETCH_STALL_WINDOW_S:.0f}s = "
          f"{at._FETCH_STALL_FLOOR_BPS * at._FETCH_STALL_WINDOW_S / 1e6:.2f} MB/window")
    print(f"ceiling slack: {at._FETCH_CEILING_SLACK}")
    for n in (1, 2):
        r = results.get(n)
        if r is None:
            print(f"lanes={n}: NO RESULT")
            continue
        print(
            f"lanes={n}: wall={r['wall_s']:.1f}s bytes={r['bytes']} "
            f"= {r['bps'] / 1024:.0f} KB/s total "
            f"({r['bps'] / n / 1024:.0f} KB/s per stream), "
            f"cpu peak={r['cpu_peak']:.1f}% mean={r['cpu_mean']:.1f}%"
        )
    if 1 not in results or 2 not in results:
        print("marginal second lane: n/a (a lane did not finish)")
        return
    one, two = results[1], results[2]
    print(
        f"marginal second lane: +{two['bps'] / 1024 - one['bps'] / 1024:.0f} KB/s, "
        f"cpu +{two['cpu_peak'] - one['cpu_peak']:.1f}% peak "
        f"(+{two['cpu_mean'] - one['cpu_mean']:.1f}% mean), "
        f"wall x{two['wall_s'] / one['wall_s']:.2f}"
    )
    print(f"cpu_count={psutil.cpu_count()} box_busy_floor=36% (brief)")


if __name__ == "__main__":
    main()
