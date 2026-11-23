"""Auto-discovery of a channel's OTHER platform account.

Owner report 2026-11-23, verbatim: *"se 'cellbit' existe na twitch, mas o
cellbit no youtube tem um canal principal que nao usa mas escrito cellbit,
porem tem 'cellbitlives' onde ele ta fazendo live, deveria fazer uma
autodescoberta pra esse canal. nao necessariamente nesse 'hardcode' de apenas
inserir a palavra live no final."*

Why the naive approach fails: appending "live"/"lives" to the slug guesses a
name; measured 2026-11-23 the real accounts are `@CellbitLives`,
`@canalrodil`, `@livedorodil`, `@JBSniperPRIME` — no rule produces those.

Approach (measured on the same probe): ask YouTube's own channel search for the
display name, rank the returned handles by name similarity, then confirm each
candidate against `/@handle/live` with the existing `youtube_live_info`. Only a
handle that ANSWERS LIVE is persisted, so a wrong guess can never overwrite a
real slug. Probe run 2026-11-23 (`runs/tmp-probe/yt_live_search.py`): "cellbit"
→ 20 channel hits headed by `@CellbitVODS`, `@CellbitLives`; "titiltei" →
`@TiTiltei`, confirmed LIVE end-to-end by `yt_candidates_live.py`.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse

import requests

logger = logging.getLogger(__name__)

# sp=EgIQAg%3D%3D is YouTube's "Channel" type filter. The live-video filter
# (EgJAAQ) was tried first and is noisier: searching "rodil" returned a
# sleep-sounds channel called MrDissed, and channels live under a display name
# that differs from the search term never surface at all.
_CHANNEL_FILTER = "EgIQAg%253D%253D"
_SEARCH_URL = "https://www.youtube.com/results?search_query={q}&sp=" + _CHANNEL_FILTER
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_CANDIDATES = 4
# Handles that exist but never carry the broadcast — VOD/clip mirrors rank high
# in YouTube's channel search for a streamer's name.
_NOISE = ("clips", "clip", "vods", "vod", "shorts", "fan", "archive")

                    thumbs = ((renderer.get("thumbnail") or {}).get("thumbnails") or [])
                    if thumbs and isinstance(thumbs[0], dict) and thumbs[0].get("url"):
                        from services import archive_db

                        archive_db.upsert_channel_avatar(
                            "youtube", url[2:], thumbs[0]["url"]
                        )