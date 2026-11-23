"""End-to-end proof of channel auto-discovery against an ISOLATED settings dir.

Seeds one saved channel that has a Twitch slug and NO youtubeSlug, named after
a streamer who is live on YouTube right now, then runs the real
`autodiscover_channel` and reads the slug back out of the persisted file.

Usage: py -3 runs/tmp-probe/discover_e2e.py <displayName>
"""
import json
import os
import sys
import tempfile
from pathlib import Path

name = sys.argv[1] if len(sys.argv) > 1 else "titiltei"
tmp = Path(tempfile.mkdtemp(prefix="vodrip-discover-"))
os.environ["VODRIP_APP_DATA"] = str(tmp)
os.environ["VODRIP_ARCHIVE_DB"] = str(tmp / "archive.db")
sys.path.insert(0, "backend")

from deps import settings_mgr  # noqa: E402
from services import channel_discovery  # noqa: E402

cur = settings_mgr.get()
rows = [
    {
        "id": "idx_probe",
        "displayName": name,
        "twitchSlug": name,
        "kickSlug": "",
        "youtubeSlug": "",
    }
]
settings_mgr.save(cur.model_copy(update={"saved_channels": rows}))

handle = channel_discovery.autodiscover_channel("idx_probe", claimed=True)
raw = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
persisted = next(c for c in raw["saved_channels"] if c["id"] == "idx_probe")
print(f"handle={handle!r} persisted_youtubeSlug={persisted.get('youtubeSlug')!r}")
assert handle, "discovery found no live YouTube handle"
assert persisted.get("youtubeSlug") == handle, "slug was not persisted"
print("PASS: discovery persisted the live handle to disk")
