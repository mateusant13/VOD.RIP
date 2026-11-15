"""Does `-readrate 12` actually bind? Same URL, same 180 s slice, paced vs not."""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")
from services.kick_api_service import _BASE, get_video_info_api  # noqa: E402

VIDEO = "b188ee68-84bb-458d-8a55-dea7c6e9c590"
CHANNEL = "titiltei"
AUDIO_SECONDS = 180.0

page = f"{_BASE}/{CHANNEL}/videos/{VIDEO}"
master = get_video_info_api(page).m3u8_url


def probe(label: str, readrate: float) -> None:
    out = Path(tempfile.mkdtemp(prefix="tcrate-")) / "audio.flac"
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-threads", "1",
        "-headers", f"referer: {page}", "-headers", f"origin: {_BASE}",
        "-rw_timeout", "30000000",
    ]
    if readrate > 0:
        cmd += ["-readrate", f"{readrate:g}"]
    cmd += [
        "-i", master, "-t", f"{AUDIO_SECONDS:g}",
        "-threads", "1", "-vn", "-ac", "1", "-ar", "16000",
        "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac", str(out),
    ]
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, timeout=900)
    wall = time.monotonic() - t0
    size = out.stat().st_size if out.is_file() else 0
    audio_s = size / 19600.0
    print(f"{label:<18} rc={proc.returncode} wall={wall:6.1f}s "
          f"flac={size/1e6:6.2f}MB audio={audio_s:6.1f}s delivered={audio_s/wall:6.2f}x")
    if proc.returncode != 0:
        print("  stderr:", (proc.stderr or b"")[:200])


probe("unpaced", 0.0)
probe("-readrate 12", 12.0)
