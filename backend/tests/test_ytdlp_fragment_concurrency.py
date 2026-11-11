"""Fragment-socket width is adaptive, not a constant 8.

Measured 2026-11-11 (dm-191ed7670f411c6e6fc6): one archive pull lane beside the
owner's own work raised `WinError 10055 ... sistema nao tinha espaco suficiente
no buffer` inside a Twitch GQL request, while the watcher read
`creation`/`interrupt` and ranked this tree the producer. 8 concurrent fragments
per download, times every lane, is what empties the socket buffers; on a
saturated link those extra sockets buy no throughput.
"""
import services.ytdlp_download as y


def test_a_socket_exhaustion_narrows_the_width_and_the_hold_expires(monkeypatch):
    monkeypatch.setattr(y, "_socket_exhausted_at", 0.0)
    assert y.note_socket_exhaustion("[WinError 10055] no buffer space") is True
    assert y._fragment_concurrency() == y._FRAGMENT_CONCURRENCY_UNDER_PRESSURE
    # The hold expires: the width comes back to the fast path unless RAM is tight.
    y._socket_exhausted_at = -10_000.0
    assert y._fragment_concurrency() in (y.FRAGMENT_CONCURRENCY, y._FRAGMENT_CONCURRENCY_UNDER_PRESSURE)
    y._socket_exhausted_at = 0.0


def test_another_error_does_not_narrow_the_width():
    assert y.note_socket_exhaustion("HTTP Error 404: Not Found") is False
    assert y.note_socket_exhaustion("") is False


def test_the_download_opts_carry_the_adaptive_width(monkeypatch):
    monkeypatch.setattr(y, "_fragment_concurrency", lambda: 3)
    opts = y._build_ydl_opts("https://example.com/v", "out.mp4", video_encoder="auto")
    assert opts["concurrent_fragment_downloads"] == 3
