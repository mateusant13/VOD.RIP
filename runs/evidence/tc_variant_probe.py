"""Measure delivered x-realtime for one Kick VOD audio pull, per HLS variant.

Runs the EXACT argv shape archive_transcribe._fetch_audio_cmd builds
(-readrate 12, -rw_timeout 30s, -vn, mono 16 kHz FLAC), bounded to the same
number of audio seconds, against the master playlist (what production uses
today) and against the two lowest variants. Reports wall time, delivered
audio seconds, x-realtime and output bytes.
"""
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")
from services.kick_api_service import _BASE, get_video_info_api  # noqa: E402

VIDEO = "b188ee68-84bb-458d-8a55-dea7c6e9c590"
CHANNEL = "titiltei"
AUDIO_SECONDS = 180.0

page = f"{_BASE}/{CHANNEL}/videos/{VIDEO}"
info = get_video_info_api(page)
master = info.m3u8_url
base = master.rsplit("/", 1)[0]
headers = {"referer": page, "origin": _BASE, "user-agent": "Mozilla/5.0"}


def resolve(rel: str) -> str:
    return master if rel == "master" else f"{base}/{rel}/playlist.m3u8"


def probe(label: str, url: str) -> dict:
    out = Path(tempfile.mkdtemp(prefix="tcvariant-")) / "audio.flac"
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-threads", "1",
        "-headers", f"referer: {page}", "-headers", f"origin: {_BASE}",
        "-rw_timeout", "30000000", "-readrate", "12",
        "-i", url,
        "-t", f"{AUDIO_SECONDS:g}",
        "-threads", "1", "-vn", "-ac", "1", "-ar", "16000",
        "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac", str(out),
    ]
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, timeout=900)
    wall = time.monotonic() - t0
    size = out.stat().st_size if out.is_file() else 0
    audio_s = size / 19600.0  # same constant production uses
    print(f"{label:<10} rc={proc.returncode} wall={wall:7.1f}s "
          f"flac={size/1e6:8.2f}MB audio={audio_s:7.1f}s "
          f"delivered={audio_s/wall:6.2f}x  bytes/s={size/wall/1e6:.2f}MB/s")
    if proc.returncode != 0:
        print("   stderr:", (proc.stderr or b"")[:300])
    return {"label": label, "wall": wall, "audio_s": audio_s, "size": size}


print(f"master = {master}")
print(f"bounded to {AUDIO_SECONDS:g}s of audio, -readrate 12 (production argv)\n")
results = []
for label, rel in (("master", "master"), ("360p30", "360p30"), ("160p30", "160p30")):
    try:
        results.append(probe(label, resolve(rel)))
    except Exception as exc:  # noqa: BLE001
        print(f"{label:<10} FAILED: {type(exc).__name__}: {exc}")

base_r = next((r for r in results if r["label"] == "master"), None)
print()
for r in results:
    if base_r and base_r["wall"] > 0 and r["label"] != "master":
        print(f"speedup {r['label']} vs master: {base_r['wall']/r['wall']:.2f}x  "
              f"bytes {base_r['size']/max(r['size'],1):.2f}x less")
