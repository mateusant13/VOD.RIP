"""Response bodies as text WITHOUT the chardet scan.

`requests`' `Response.text` computes `apparent_encoding` first, and that feeds
the ENTIRE body to chardet to guess a charset. Measured 2026-11-08 with
`py-spy record` on this server's boot warm (45 spheres, YouTube InnerTube): 15.7 %
of all stack samples sat inside `chardet.detect`, reached as

    _resolve_profile (services/youtube_innertube.py:1338)
    text (requests/models.py:1071) -> apparent_encoding (models.py:898)
    detect (chardet/__init__.py:49) -> ...

while the process held 182 473 read syscalls/s at 0.37 MB/s and 87.5 % of one
core with nothing else to do — the "interrupt" the watcher charges to this box.

Every body this application fetches is UTF-8 by specification: HLS playlists
(RFC 8216 §3: "Playlist files MUST be encoded in UTF-8"), InnerTube JSON, and
Twitch's GQL responses. Guessing is therefore pure waste, and `errors="replace"`
keeps the one behaviour `.text` had that mattered — never raise on a weird byte.

Use `body_text(resp)` instead of `resp.text` for any body that can be large.
"""
from __future__ import annotations

__all__ = ["body_text"]


def body_text(resp) -> str:
    """Decode a `requests` response body as UTF-8, skipping the chardet guess."""
    content = getattr(resp, "content", None)
    if content is None:  # streaming response that has not been read yet
        content = resp.raw.read() if getattr(resp, "raw", None) else b""
    return (content or b"").decode("utf-8", errors="replace")
