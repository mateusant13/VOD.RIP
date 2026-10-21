"""Self-check: first-wins single-instance — a second run.py must NOT kill a
healthy API on the port, it must exit 0 instead.

The bug: hub/watchdog auto-restarts of `python backend/run.py` found :7897
busy (owned by a dev-all session) and POSTed /api/exit via release_api_port,
murdering the healthy dev API seconds after it bound. Now run.py probes
/api/info first and yields when a healthy VOD.RIP API owns the port.

Run against a LIVE dev API:  python backend/tests/test_first_wins_port.py
"""

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.server_lifecycle import vodrip_api_healthy  # noqa: E402

PORT = 7897
BACKEND = os.path.join(os.path.dirname(__file__), "..")


def main() -> int:
    # 1. Live API answers the identity probe; dead port fails fast.
    t = time.monotonic()
    assert vodrip_api_healthy(PORT), f"no healthy VOD.RIP API on :{PORT} — start one first"
    print(f"OK: vodrip_api_healthy({PORT}) True ({time.monotonic() - t:.2f}s)")

    t = time.monotonic()
    assert not vodrip_api_healthy(7991), "dead port reported healthy"
    elapsed = time.monotonic() - t
    assert elapsed < 2.0, f"dead-port probe too slow: {elapsed:.2f}s"
    print(f"OK: vodrip_api_healthy(7991) False fast ({elapsed:.2f}s)")

    # 2. A second run.py against the healthy API must exit 0, not kill it.
    proc = subprocess.run(
        [sys.executable, "run.py"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"second instance exit={proc.returncode}\n{out}"
    assert "already running" in out, f"missing first-wins message:\n{out}"
    print(f"OK: second run.py exited 0 ({proc.returncode}) with first-wins message")

    # 2b. The dev-all spawn path sets VODRIP_SKIP_PORT_RELEASE=1. That variable
    # means "do not TAKE the port from anyone" - it must never mean "do not
    # ASK". Measured 2026-10-21 (tmp/vodrip-devall-api.log) a spawn that skipped
    # the guard ran the whole startup first - 39-channel live warm, YouTube sync
    # warm, detached daemons, an archive chat watchdog - and only then lost the
    # bind and exited. Every duplicate multiplied the warm storm that was
    # starving the API it lost to.
    t = time.monotonic()
    proc2 = subprocess.run(
        [sys.executable, "run.py"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "VODRIP_SKIP_PORT_RELEASE": "1"},
    )
    elapsed2 = time.monotonic() - t
    out2 = proc2.stdout + proc2.stderr
    assert proc2.returncode == 0, f"skip-release instance exit={proc2.returncode}\n{out2}"
    assert "already running" in out2, (
        "with VODRIP_SKIP_PORT_RELEASE=1 a duplicate spawn must STILL ask the "
        f"first-wins question:\n{out2}"
    )
    assert "Kick & Twitch Downloader" not in out2, (
        "the duplicate ran the startup banner - it booted the app before "
        f"discovering the port was taken:\n{out2}"
    )
    assert "STARTUP_SYNC_WARM" not in out2, (
        f"the duplicate ran the startup warm wave:\n{out2}"
    )
    assert elapsed2 < 20.0, f"duplicate spawn took {elapsed2:.1f}s to stand down"
    print(
        f"OK: duplicate spawn with VODRIP_SKIP_PORT_RELEASE=1 stood down in "
        f"{elapsed2:.2f}s without booting"
    )

    # 3. The original API survived.
    assert vodrip_api_healthy(PORT), "API was killed by the second instance"
    print(f"OK: API on :{PORT} still alive after second instance ran")

    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
