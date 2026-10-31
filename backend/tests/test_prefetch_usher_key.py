"""Prefetch cache key: the SHAPES a real preview session's ``vod_url`` takes.

Manager's discipline (2026-10-26): the RED ARM comes first. Each test below states
the CURRENT behaviour of the shipped regex so that the assertion is proven
sensitive to the fix - an assertion that passes both before and after proves
nothing about the change.

Three shapes, measured from this box's own logs:

  page URL      https://www.twitch.tv/videos/1234567890          -> HIT today
  usher URL     https://usher.ttvnw.net/vod/v2/2895993306.m3u8   -> MISS today
                (logs 2026-10-15 05:04:14 and 2026-10-23 22:29:45 both show
                 "Preview resolved https://usher.ttvnw.net/vod/v2/<id>.m3u8")
  kick resolved https://stream.kick.com/<hash>/ivs/v1/<num>/...  -> MISS today
                (logs 2026-10-11; the kick video uuid is NOT in this string, so
                 no regex can recover it - recorded, not "fixed")

Env vars mirror test_prefetch_cache.py: everything lands in scratch dirs.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(Path(tempfile.mkdtemp(prefix="pfx-usher-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(Path(tempfile.mkdtemp(prefix="pfx-usher-app-")))
os.environ["VODRIP_DATA_DIR"] = str(Path(tempfile.mkdtemp(prefix="pfx-usher-data-")))
os.environ["VODRIP_CACHE_DIR"] = str(Path(tempfile.mkdtemp(prefix="pfx-usher-cache-")))

from services.prefetch_cache import _platform_video_id  # noqa: E402
from services.preview.session import PreviewSession  # noqa: E402

PAGE = "https://www.twitch.tv/videos/1234567890"
USHER = (
    "https://usher.ttvnw.net/vod/v2/2895993306.m3u8?allow_source=true"
    "&allow_audio_only=true&nauth=%7B%22embed%22%3Afalse%7D"
)
KICK_RESOLVED = (
    "https://stream.kick.com/3c81249a5ce0/ivs/v1/196233775518/I3c8Xq9Example"
    "/media/hls/master.m3u8"
)


def _sess(vod_url: str, platform: str) -> PreviewSession:
    return PreviewSession(
        session_id="pfx-usher",
        vod_url=vod_url,
        master_url="",
        entry_url="",
        platform=platform,
        cache_dir=Path(tempfile.mkdtemp(prefix="pfx-usher-sess-")),
    )


# --- arm 1: the shape that has always worked --------------------------------
def test_page_url_yields_the_id():
    assert _platform_video_id(_sess(PAGE, "Twitch")) == ("twitch", "1234567890")


# --- arm 2: THE RED ARM. Before the fix this is what the product does -------
def test_usher_url_yields_the_id_after_the_fix():
    """Was `is None` against the shipped regex (the defect); now must HIT.

    Before the fix this asserted `is None` and PASSED - which is what proved the
    assertion can see the regex at all, and what made the fix a red-to-green.
    """
    assert _platform_video_id(_sess(USHER, "Twitch")) == ("twitch", "2895993306")


# --- arm 3: the miss no regex can fix --------------------------------------
def test_kick_resolved_url_has_no_recoverable_id():
    """The kick video uuid is absent from the resolved CDN URL.

    Kept as a recorded limitation, not a pass: kick prefetch coverage cannot be
    repaired by matching this string, because the id is not in it. The session
    has to retain the page URL (or carry the id) for kick prefetch to have a key.
    """
    assert _platform_video_id(_sess(KICK_RESOLVED, "kick")) is None
