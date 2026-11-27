"""The warm must hold the rung the PLAYER opens on — which is `entry_url`.

SUPERSEDED IN PART, 2026-10-28, by the measurement below. This file used to pin
"warm the LOWEST level". That was right for the symptom it was written against and
wrong as a rule, and the difference matters:

  * Session 4e014277, ask `prefer_height: 360`, box 636x353: the server built
    `entry_url = 360p30/index-dvr.m3u8`, the warm followed "lowest" to
    `160p30/index-dvr.m3u8`, and the player asked for the 360p rung the warm did
    NOT hold — a warm cache hit for a playlist nobody requests.
  * The lowest level only wins when the ask is a cap the box cannot render. That
    is now closed on the client (§54.7): the create path waits one bounded frame
    for the panel, so the ask equals the box (measured: `prefer_height: 720`
    before, `360` after, for a 636x353 box).

So the invariant pinned here is: `entry_url` wins when it is a playlist, and
`_prewarm_open_rung_url` (the lowest level) is the fallback for a session whose
entry is a media file. Each guard has a revert that must redden (rung 5).

History kept because it is why the fallback exists —

hls.js 1.6.2 sorts levels by bitrate internally and starts on the LOWEST one
whatever order the master lists them in. That fact is measured, not assumed:
`tests/test_master_lowest_first.py` records the 2026-10-14 A/B (extract order
2.74 s median, reordered 8.23 s) that refuted "the master order sets the start
level" and reverted the reordering.

The VOD warm targeted `entry_url` - the prefer_height rung (720p60 for a 720p
request) - while the browser opened the lowest level. So the media playlist the
player asked for was a guaranteed cache miss even when the bytes were already in
memory under a different key. Measured 2026-10-28 (runs/TC-20261027-preview-3s.md
section 54): a seeded 720p60 playlist, and the browser's own request arriving
with a different fingerprint for a playlist of the same size.

The invariant pinned here: `_prewarm_open_rung_url` answers the LOWEST level, and
`_prewarm_session` seeds and warms that rung. Each guard has a revert that must
redden (rung 5).
"""

from __future__ import annotations

import pytest

from services.preview import session as S


VOD_VARIANTS = [
    # the extract's own order: highest first (measured shape, Twitch VOD)
    {"height": 1080, "width": 1920, "tbr": 7712.952, "url": "https://cdn.example/1080p60/index-dvr.m3u8"},
    {"height": 720, "width": 1280, "tbr": 3249.846, "url": "https://cdn.example/720p60/index-dvr.m3u8"},
    {"height": 480, "width": 853, "tbr": 1347.115, "url": "https://cdn.example/480p/index-dvr.m3u8"},
    {"height": 360, "width": 640, "tbr": 649.229, "url": "https://cdn.example/360p/index-dvr.m3u8"},
    {"height": 160, "width": 284, "tbr": 249.336, "url": "https://cdn.example/160p/index-dvr.m3u8"},
]


class _Session:
    session_id = "sess0123456789"
    platform = "Twitch"
    is_live = False
    kind = "hls"
    custom_master = None
    master_url = "https://cdn.example/master.m3u8"
    entry_url = "https://cdn.example/720p60/index-dvr.m3u8"
    vod_url = "https://www.twitch.tv/videos/1"
    prefer_height = 720
    allowed_hosts = set()
    resource_map: dict = {}
    variant_entries: list = []
    # Mirrors the dataclass defaults. `_playlist_ttl_for` (the raw-playlist
    # read-through's freshness rule) reads both, so a double without them made
    # the warm raise into its own try/except and seed nothing.
    playlist_ttl_sec = 0.0
    master_text = ""

    def __init__(self):
        self.allowed_hosts = set()
        self.resource_map = {}
        self.variant_entries = [(int(f["height"]), f["url"]) for f in VOD_VARIANTS]

    def touch(self, *a, **k):
        return None


def _master_urls(master: str) -> list:
    return [ln.strip() for ln in master.splitlines() if ln.strip() and not ln.startswith("#")]


def _opening_rung(session, master: str) -> str:
    """The upstream URL index 0 names, via the session's own resource map.

    A synthetic master never shows the rung's URL: each variant line is our own
    `/resource?id=<sha>` proxy, which is exactly why the prewarm has to resolve
    it through `resource_map` instead of pattern-matching the text.
    """
    first = _master_urls(master)[0]
    rid = first.rsplit("id=", 1)[-1]
    return session.resource_map.get(rid, first)  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request


# ---------------------------------------------------------------------------
# the prewarm must seed the rung the player opens on
# ---------------------------------------------------------------------------

def _warm_fixture(monkeypatch, *, entry_url: str, open_rung: str):
    """A session whose master opens on `open_rung` while entry_url is another."""
    sess = _Session()
    sess.entry_url = entry_url
    # synthetic master: variant lines are our own resource proxies
    sess.custom_master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3249846,RESOLUTION=1280x720\n"
        "/api/preview/hls/sess0123456789/resource?id=aaaaaaaaaaaaaaaa\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=7712952,RESOLUTION=1920x1080\n"
        "/api/preview/hls/sess0123456789/resource?id=bbbbbbbbbbbbbbbb\n"
    )
    sess.resource_map = {"aaaaaaaaaaaaaaaa": open_rung}
    sess.playlist_cache = {}

    monkeypatch.setattr(S, "get_session", lambda sid: sess)
    monkeypatch.setattr(
        S,
        "_cache_playlist",
        lambda session, url, body, now: session.playlist_cache.__setitem__(
            url, (body, now)
        )
        or True,
    )
    # `**kw` because `_rewrite_playlist` gained `parsed=` (one walk per warm); a
    # fixture with the old signature raises inside the seed's try/except and the
    # warm then silently seeds NOTHING - which is what these two tests caught.
    monkeypatch.setattr(
        S, "_rewrite_playlist", lambda content, session, url, **kw: content
    )

    media = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
        "#EXTINF:4.0,\nhttps://cdn.example/seg-0.ts\n"
    )
    import services.preview.hls as H

    monkeypatch.setattr(
        H,
        "_http_get_bytes",
        lambda session, url: (media.encode(), "application/vnd.apple.mpegurl", {}, 200),
    )
    monkeypatch.setattr(H, "proxy_segment", lambda sid, url: None)
    return sess


def test_the_warm_seeds_both_the_first_frame_rung_and_the_climb(monkeypatch):
    """Session 4e014277's shape: ask 360 -> entry 360p, lowest 160p.

    BOTH rungs are read by the player and so both must be in the warm:

    * the LOWEST level carries the first frame - the client pins the player
      there until a frame is on screen (`previewFirstFrameSeenRef`), and the
      lowest rung is also where the cheapest fragment lives;
    * `entry_url` is the rung the player CLIMBS to immediately afterwards.

    History: this test used to assert `open_rung not in playlist_cache`, on the
    2026-10-28 finding that the warm held the lowest level while the player
    opened `entry_url` (a warm hit nobody read). The client-side pinning added
    later made the lowest level the rung that IS read first, and the climb leg
    then paid its own media-playlist fetch (278-430 KB, 1 090-1 313 ms on Twitch
    VOD). Seeding both costs one extra GET and one extra small text body.
    """
    entry = "https://cdn.example/360p/index-dvr.m3u8"
    open_rung = "https://cdn.example/160p/index-dvr.m3u8"
    sess = _warm_fixture(monkeypatch, entry_url=entry, open_rung=open_rung)
    S._prewarm_session("sess0123456789", 0.0)
    assert open_rung in sess.playlist_cache, (
        "the first frame is pinned to the lowest level, so that rung's playlist "
        "must be in the warm or the frame pays the upstream fetch"
    )
    assert entry in sess.playlist_cache, (
        "the player climbs to entry_url right after the first frame - an "
        "unseeded climb rung is a guaranteed upstream fetch on the same arm"
    )


def test_a_synthetic_master_with_a_media_entry_warms_nothing(monkeypatch):
    """The guard that precedes the rung choice: a media-file entry is never fetched.

    So the "lowest level" fallback below it is defence, not a path the product
    takes — a synthetic master whose entry is a playlist is the Twitch VOD case and
    is warmed; one whose entry is a media file is refused outright.
    """
    entry = "https://cdn.example/720p60/index-dvr.mp4"
    open_rung = "https://cdn.example/160p/index-dvr.m3u8"
    sess = _warm_fixture(monkeypatch, entry_url=entry, open_rung=open_rung)
    fetched: list[str] = []
    MEDIA = b"#EXTM3U"
    import services.preview.hls as H

    monkeypatch.setattr(
        H,
        "_http_get_bytes",
        lambda session, url: (fetched.append(url) or MEDIA, "", {}, 200),
    )
    S._prewarm_session("sess0123456789", 0.0)
    assert fetched == [], "a multi-GB media entry was buffered by the warm"
    assert sess.playlist_cache == {}


def test_the_warm_still_seeds_entry_url_when_the_master_is_unavailable(monkeypatch):
    """No variant table and no master text: fall back to entry_url, never nothing."""
    entry = "https://cdn.example/720p60/index-dvr.m3u8"
    sess = _warm_fixture(monkeypatch, entry_url=entry, open_rung=entry)
    sess.variant_entries = []
    sess.master_text = ""
    S._prewarm_session("sess0123456789", 0.0)
    assert entry in sess.playlist_cache


def test_the_open_rung_is_the_lowest_level():
    sess = _Session()
    assert S._prewarm_open_rung_url(sess) == VOD_VARIANTS[-1]["url"]


def test_the_open_rung_skips_a_progressive_variant():
    """A progressive variant is not a playlist: warming it would buffer a VOD."""
    sess = _Session()
    sess.variant_entries = [
        (160, "https://cdn.example/whole-160.mp4"),
        (720, "https://cdn.example/720p60/index-dvr.m3u8"),
    ]
    assert (
        S._prewarm_open_rung_url(sess)
        == "https://cdn.example/720p60/index-dvr.m3u8"
    )


def test_a_session_without_a_variant_table_falls_back_to_the_master_text():
    """Rehydrated sessions can lose `variant_entries`; the master is the source."""
    sess = _Session()
    sess.variant_entries = []
    sess.master_url = "https://cdn.example/vod/master.m3u8"
    sess.master_text = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=7712952,RESOLUTION=1920x1080\n"
        "1080p60/index-dvr.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=249336,RESOLUTION=284x160\n"
        "160p/index-dvr.m3u8\n"
    )
    assert (
        S._prewarm_open_rung_url(sess)
        == "https://cdn.example/vod/160p/index-dvr.m3u8"
    )


def test_a_session_with_nothing_to_read_answers_empty():
    """An empty answer means "fall back to entry_url", never "warm nothing"."""
    sess = _Session()
    sess.variant_entries = []
    sess.master_text = ""
    assert S._prewarm_open_rung_url(sess) == ""
