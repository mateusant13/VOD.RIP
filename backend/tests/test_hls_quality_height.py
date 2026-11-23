"""`source` and `best` must both mean the TOP variant, not 1080p.

Measured 2026-11-20: `_parse_prefer_height("best")` fell through to
`default=1080` while `"source"` returned 10_000, so the same user request
("give me the best") downloaded 1080p on a Kick 1440p/4K stream. The three
live call sites (ytdlp_download Twitch-clip path, Kick HLS download, Kick
`get_video_info`) all read this one helper, so the cap had three owners.
"""
from services.ytdlp_hls import _pick_format_by_height, prefer_height_from_quality


def test_source_best_and_bare_are_all_uncapped():
    assert prefer_height_from_quality("source") == 10_000
    assert prefer_height_from_quality("best") == 10_000
    assert prefer_height_from_quality("BEST") == 10_000
    assert prefer_height_from_quality(" best ") == 10_000
    assert prefer_height_from_quality(None) == 10_000
    assert prefer_height_from_quality("") == 10_000


def test_explicit_heights_still_cap():
    assert prefer_height_from_quality("1080p") == 1080
    assert prefer_height_from_quality("720p60") == 720
    assert prefer_height_from_quality("1440p") == 1440
    assert prefer_height_from_quality("160p") == 160


def test_best_takes_the_top_of_a_1440p_ladder_not_1080():
    ladder = [
        {"height": 160, "tbr": 300},
        {"height": 480, "tbr": 1200},
        {"height": 1080, "tbr": 6000},
        {"height": 1440, "tbr": 9000},
    ]
    assert _pick_format_by_height(ladder, prefer_height_from_quality("best"))["height"] == 1440
    assert _pick_format_by_height(ladder, prefer_height_from_quality("source"))["height"] == 1440
    # An explicit cap must still be honoured.
    assert _pick_format_by_height(ladder, prefer_height_from_quality("1080p"))["height"] == 1080


def test_uncapped_request_returns_the_ladder_maximum_even_below_1080():
    ladder = [{"height": 480, "tbr": 1200}, {"height": 720, "tbr": 2500}]
    assert _pick_format_by_height(ladder, prefer_height_from_quality("best"))["height"] == 720


def test_ytdlp_best_is_uncapped_and_a_tier_still_caps():
    """The yt-dlp selector is the OTHER owner of the same user request.

    `best` has no digits, so it must fall through to the default
    `bestvideo+bestaudio/best` (no height filter) rather than to a tier; a
    tier like 720p must still emit a bounded selector.
    """
    from services.ytdlp_download import _build_ydl_opts

    best = _build_ydl_opts("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "x.%(ext)s", quality="best")
    fmt = str(best.get("format") or "")
    assert "height<=" not in fmt, f"best must not cap: {fmt}"
    assert "bestvideo" in fmt

    tier = _build_ydl_opts("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "x.%(ext)s", quality="720p")
    assert "height<=720" in str(tier.get("format") or "")

    source = _build_ydl_opts("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "x.%(ext)s", quality="source")
    assert "height<=" not in str(source.get("format") or "")
