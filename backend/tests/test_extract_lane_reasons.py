"""Every exhausted YouTube extract must name WHY each lane lost.

Measured 2026-11-10: GrRGS8d_gPU (oEmbed 404, nine InnerTube clients answering
"This video is unavailable") was retried seven times in seven hours, each attempt
costing 24 031 ms, and both failure log lines carried a wall time and nothing
else — so a genuinely removed video and a bot gate were the same evidence. The
cause was only visible after a DEBUG capture, and yt-dlp answers in the box's
locale: `Este vídeo não está disponível` matches none of the English fatal
markers, which is exactly why it reached the log instead of the classifier.

The arms below pin the two halves: the swallowed lane error is RECORDED, and the
final failure line carries every lane.
"""

from __future__ import annotations

import pytest

from services import ytdlp_hls as H

LOCALISED = "ERROR: [youtube] GrRGS8d_gPU: Este vídeo não está disponível"


def test_quiet_extract_records_the_swallowed_localised_error(monkeypatch):
    """A non-fatal yt-dlp error is the lane's only evidence — it must survive."""
    reasons: list[str] = []

    def boom(_url, _opts):
        raise RuntimeError(LOCALISED)

    monkeypatch.setattr(H, "_extract_hls_info", boom)
    assert H._extract_hls_info_quiet("u", {}, reasons) is None
    assert reasons == [f"ytdlp:{LOCALISED}"[:120]]


def test_quiet_extract_still_raises_a_fatal(monkeypatch):
    """The fatal path is unchanged: a members-only answer is not swallowed."""

    def boom(_url, _opts):
        raise RuntimeError("members-only content")

    monkeypatch.setattr(H, "_extract_hls_info", boom)
    reasons: list[str] = []
    with pytest.raises(RuntimeError, match="members-only"):
        H._extract_hls_info_quiet("u", {}, reasons)
    assert reasons == []


def test_reasons_detail_names_every_lane_and_caps_at_six():
    assert H._reasons_detail([]) == "lanes=none-recorded"
    assert H._reasons_detail(None) == "lanes=none-recorded"
    detail = H._reasons_detail(["a:1", "b:2", "a:1", "c:3", "d:4", "e:5", "f:6", "g:7"])
    # deduped, in order, capped
    assert detail == "lanes=a:1 | b:2 | c:3 | d:4 | e:5 | f:6"


def test_all_fallbacks_line_carries_the_lanes(monkeypatch):
    """The end-of-chain log is where a dead video is told apart from a gate."""
    captured: list[dict] = []
    monkeypatch.setattr(
        H, "_youtube_extract_pass", lambda url, opts, reasons=None: reasons.append("ytdlp:" + LOCALISED) or None
    )
    import services.youtube_diag as diag

    monkeypatch.setattr(
        diag,
        "log_extract_fail",
        lambda vid, reason, session=None, **kw: captured.append({"reason": reason, **kw}),
    )
    with pytest.raises(RuntimeError):
        H._youtube_extract_with_retries(
            "https://www.youtube.com/watch?v=GrRGS8d_gPU", {}, attempts=2
        )
    assert captured[-1]["reason"] == "all_fallbacks_exhausted"
    detail = captured[-1]["detail"]
    assert "lanes=" in detail
    assert "Este vídeo não está disponível" in detail
