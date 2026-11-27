"""A 12-second live capture must be a PLAYABLE MP4, not a 20 MB prefix.

MEASURED DEFECT (2026-11-15, download audit): every live capture on all three
platforms produced an unplayable file. `find(b"moov") == -1` on Twitch
(15.2 MB), Kick (20.7 MB) and YouTube (1.8 MB); `ffprobe` answered "moov atom
not found" on all three, because `download_live_stream` stopped ffmpeg with
`taskkill /F /T` and the `moov` trailer only lands on a clean exit.

This test is the REAL network arm (no mocks): it records ~10 s of a live Kick
channel through the shipped function and asserts the artifact is a readable
MP4 with a duration. A pass here is the only thing that says the recording path
works; a unit test with a fake Popen cannot see a missing trailer.

It skips (does not fail) when no channel is live, because "nobody is streaming
at 4 a.m." is not a defect.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from services.hidden_spawn import no_window_kwargs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LIVE_SLUGS = ("xqc", "kaicenat", "jynxzi", "tarik")


def _live_master() -> tuple[str, str]:
    from services import live_capture

    for slug in LIVE_SLUGS:
        try:
            info = live_capture.kick_live_info(slug)
        # A dead channel API is a skip, not a failure: the caller iterates the
        # next slug, and the arm's own assert names what it needed.
        except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT
            continue
        url = (info or {}).get("url")
        if url:
            return slug, str(url)
    # skip-until: 2026-12-15 needs at least one live Kick channel among LIVE_SLUGS
    pytest.skip("no live Kick channel among %s right now" % (LIVE_SLUGS,))


def test_a_cancelled_live_capture_is_a_playable_mp4(tmp_path):
    from services import live_capture
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe

    slug, master = _live_master()
    out = tmp_path / "capture.mp4"
    cancel = threading.Event()
    threading.Timer(10.0, cancel.set).start()

    live_capture.download_live_stream(master, str(out), cancel_event=cancel)

    assert out.exists(), "the capture wrote no file at all"

    blob = out.read_bytes()
    assert len(blob) > 100_000, f"only {len(blob)} bytes captured from {slug}"

    # THE ASSERTION THAT WOULD HAVE CAUGHT THE DEFECT. `moov` is the MP4 index;
    # without it the file is a prefix that no player will open.
    assert b"moov" in blob, (
        f"{len(blob):,} bytes with NO moov atom: the capture was killed before "
        "ffmpeg could finalize it (this is the 2026-11-15 defect)"
    )

    ffprobe = _resolve_ffmpeg_exe().replace("ffmpeg", "ffprobe")
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(out)],
        capture_output=True,
        text=True,
        timeout=60,
        **no_window_kwargs(),
    )
    assert probe.returncode == 0, f"ffprobe rejected the capture: {probe.stderr[:400]}"

    duration = float(probe.stdout.strip() or 0)
    assert 5.0 <= duration <= 40.0, (
        f"captured {duration:.2f}s, expected roughly the 10 s we asked for "
        "(a wrong duration means the trailer has no real frame index)"
    )
