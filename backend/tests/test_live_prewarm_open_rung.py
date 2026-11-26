"""The live edge warm must hold the rung the PLAYER opens — the served master's.

A live session created with `preview_url` + `preview_ladder` is served a
SYNTHETIC master (`session.custom_master`), whose variant lines are our own
`/resource?id=<sha>` proxies over the LADDER's signed upstream URLs. The CDN
master fetched at create (`session.master_text`) lists the same renditions under
DIFFERENT signatures, so a warm that reads it populates cache keys no player
ever asks for.

Measured 2026-11-26 (cold live opens, both platforms): the warmed playlist
answered in 6.3 ms while the rung hls.js actually opened read in 109.7 ms, and
the two rungs' segment id sets shared 0 of 15 ids. The old code could not see
this because its synthetic-master branch was unreachable: `text` is always the
CDN master, which always carries `#EXT-X-STREAM-INF`, so the `if` won every
time and the `elif` that handled `custom_master` was dead.

hls.js 1.6.2 starts on its LOWEST level (`startLevel: 0`, levels sorted
ascending by bitrate), so the rung to warm is the CHEAPEST line of the SERVER's
master — regardless of listing order, and regardless of which rung `entry_url`
names.
"""

from __future__ import annotations

import services.preview.hls as H
from services.preview import session as S

SID = "sess0123456789"
ENTRY = "https://cdn.example/live/480p/index.m3u8"
LOW = "https://cdn.example/live/160p/index.m3u8"
MID = "https://cdn.example/live/360p/index.m3u8"

# The CDN master: same renditions, different (signed) URLs — what the OLD warm
# read, and what must not be warmed any more.
CDN_LOW = "https://cdn.example/cdn-master/160p/index.m3u8?token=cdn"


class _Session:
    session_id = SID
    platform = "Twitch"
    is_live = True
    closed = False
    kind = "hls"
    master_url = "https://cdn.example/live/master.m3u8"
    entry_url = ENTRY
    preview_audio_url = None
    allowed_hosts = set()
    resource_map: dict = {}
    variant_entries: list = []
    playlist_ttl_sec = 2.0

    def __init__(self) -> None:
        self.resource_map = {}
        self.playlist_cache = {}
        # CDN master (the body `master_text` carries at create): always a real
        # master, exactly like Twitch/Kick usher bodies.
        self.master_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3900000,RESOLUTION=1280x720\n"
            "cdn-master/720p/index.m3u8?token=cdn\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=284x160\n"
            "cdn-master/160p/index.m3u8?token=cdn\n"
        )
        # The ladder the server actually hands the player. Listing order puts
        # the ENTRY rung (480p) first — `_live_preview_ladder` does exactly that
        # — while BANDWIDTH order puts 160p lowest.
        self.variant_entries = [(480, ENTRY), (160, LOW), (360, MID)]
        self.custom_master = (
            "#EXTM3U\n#EXT-X-VERSION:6\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=1800000,RESOLUTION=854x480,CODECS="avc1.4d401e"\n'
            f"/api/preview/hls/{SID}/resource?id={_rid(ENTRY)}\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=284x160,CODECS="avc1.4d401e"\n'
            f"/api/preview/hls/{SID}/resource?id={_rid(LOW)}\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401e"\n'
            f"/api/preview/hls/{SID}/resource?id={_rid(MID)}\n"
        )
        for height, url in self.variant_entries:
            self.resource_map[_rid(url)] = url

    def touch(self, *a, **k):
        return None


def _rid(url: str) -> str:
    import hashlib

    return hashlib.sha256(url.encode()).hexdigest()[:16]


MEDIA = (
    "#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
    "#EXTINF:2.0,\nseg-1.ts\n#EXTINF:2.0,\nseg-2.ts\n"
)


def _install(monkeypatch, sess):
    monkeypatch.setattr(S, "get_session", lambda sid: sess)
    monkeypatch.setattr(
        S,
        "_cache_playlist",
        lambda s, url, body, now: s.playlist_cache.__setitem__(url, (body, now)) or True,
    )
    monkeypatch.setattr(S, "_rewrite_playlist", lambda text, s, url, **kw: text)
    monkeypatch.setattr(H, "_playlist_raw_bytes", lambda s, url: MEDIA.encode())
    warmed: list[str] = []

    def _seg(sid, url, *a, **k):
        warmed.append(url)
        return (b"x" * 32, "video/mp2t", {}, 200)

    monkeypatch.setattr(H, "proxy_segment", _seg)
    return warmed


def test_the_warm_holds_the_ladder_rung_the_player_opens_not_the_cdn_one(monkeypatch):
    sess = _Session()
    warmed = _install(monkeypatch, sess)
    S._prewarm_live_edge(SID)

    assert LOW in sess.playlist_cache, (
        "the served master's cheapest rung (160p, the one hls.js opens) must be "
        f"seeded; seeded keys={sorted(sess.playlist_cache)}"
    )
    assert CDN_LOW not in sess.playlist_cache
    assert ENTRY not in sess.playlist_cache, (
        "the 480p entry rung is what `preview_url` names — warming it holds a "
        "playlist the player never opens on"
    )
    assert warmed, "no segment was warmed"
    assert all("cdn-master" not in u for u in warmed), (
        f"segments from the CDN master's rung were warmed: {warmed}"
    )


def test_the_warm_logs_the_cost_and_the_cache_key(monkeypatch, caplog):
    sess = _Session()
    _install(monkeypatch, sess)
    with caplog.at_level("INFO", logger="services.preview.session"):
        S._prewarm_live_edge(SID)
    line = next(r.message for r in caplog.records if "live edge prewarm" in r.message)
    assert f"rid={_rid(LOW)}" in line, line
    assert "bytes=" in line and "playlist_bytes=" in line and "key=" in line, line


def test_a_body_without_bandwidth_falls_back_to_the_lowest_height():
    text = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:RESOLUTION=1280x720\n720p/index.m3u8\n"
        "#EXT-X-STREAM-INF:RESOLUTION=284x160\n160p/index.m3u8\n"
    )
    assert (
        S._lowest_master_rung(text, lambda u: "https://cdn.example/" + u)
        == "https://cdn.example/160p/index.m3u8"
    )
