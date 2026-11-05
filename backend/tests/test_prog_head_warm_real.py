"""Real-network check: the warmed head must contain the leading `moov`.

Run this when touching the progressive head cache. It resolves a real YouTube
VOD, warms its head through the production function, and asserts the cached
bytes are a complete container prefix — i.e. that `_prog_head_target` finds the
whole leading `moov` inside the file that was actually written.

Why it matters (measured 2026-10-21, VOD k3gYX1c0wKI): the head was capped at a
fixed 2 MiB while `moov` ended at byte 8,407,328, so the browser could not answer
`loadedmetadata` from cache and pulled the remaining 6.4 MB from the network —
7,995 ms to metadata and 8,223 ms to playing on a session whose first byte
arrived in 46 ms.
"""
from __future__ import annotations

from services.preview import prog_head
from services.preview import session as preview_session

URL = "https://www.youtube.com/watch?v=k3gYX1c0wKI"
VID = "k3gYX1c0wKI"
HEIGHT = 360


def test_the_warmed_head_covers_the_leading_moov(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)

    ok = prog_head._youtube_prog_head_warm(
        URL, VID, prefer_height=HEIGHT, deps=preview_session._prog_head_deps()
    )
    assert ok is True, "the warm reported failure — see the logged reason"

    bin_path, meta_path = prog_head._prog_head_paths(VID, HEIGHT)
    assert bin_path.is_file()

    data = bin_path.read_bytes()
    end, decided = prog_head._prog_head_target(data)

    if decided and end is not None:
        assert len(data) >= end, (
            "the cached head stops before the leading moov — that is the "
            "truncation this warm exists to prevent"
        )
        assert end > prog_head._PROG_HEAD_BYTES, (
            "the file is still the old fixed playback head — the moov chase did "
            "not happen for a file whose index is 8 MB in"
        )
    else:
        # A trailer index (mdat first) is a legitimate verdict: the playback
        # head is all that can be cached. The VOD in URL is faststart, so this
        # branch means the fixture video changed layout.
        assert decided is True
        assert len(data) >= prog_head._PROG_HEAD_BYTES

    meta = prog_head._prog_head_index_complete(VID, HEIGHT)
    assert meta is True, "meta must record the verdict, or every pass re-warms"
