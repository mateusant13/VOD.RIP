"""Which candidate handle is LIVE right now? One probe, no loops over a
population the channel search already read."""
import sys
import time

sys.path.insert(0, "backend")

from services.live_capture import youtube_live_info  # noqa: E402

for handle in sys.argv[1:]:
    t0 = time.time()
    try:
        info = youtube_live_info(handle)
    except Exception as exc:  # noqa: BLE001
        print(f"{handle}: ERROR {exc}")
        continue
    ms = int((time.time() - t0) * 1000)
    if info and info.get("url"):
        print(f"{handle}: LIVE {ms} ms viewers={info.get('viewers')} {info.get('url')}")
    else:
        print(f"{handle}: offline {ms} ms")
