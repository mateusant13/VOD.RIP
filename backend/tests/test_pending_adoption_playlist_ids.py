"""The pending-session adoption must re-point the playlists it inherits (§56.1 root).

A click registers a PENDING shell session, the resolve builds its own session with
its own id, and adoption moves the resolved state onto the shell while keeping the
shell's id (the client already holds URLs built from it). The rewritten playlist
bodies come across by reference and every line in them names the OLD id — so the
shell served playlists pointing at a session that no longer exists, and the page's
requests for them answered 404 while the preview was healthy.

Measured 2026-10-29 (body-sid audit): 9 foreign serves in one batch, each a
shell/resolved pair sharing one `rewritten_playlists` identity.
"""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.preview import session as S


SHELL_ID = "aaaaaaaaaaaaaaaa"
RESOLVED_ID = "bbbbbbbbbbbbbbbb"


def _session(session_id: str, **kw):
    return S.PreviewSession(
        session_id=session_id,
        vod_url="https://www.twitch.tv/videos/1",
        master_url=f"/api/preview/hls/{session_id}/master.m3u8",
        entry_url=f"https://cdn/x/{session_id}/index-dvr.m3u8",
        platform="Twitch",
        kind="hls",
        crop_start=0.0,
        crop_end=10.0,
        **kw,
    )


def _body(session_id: str) -> bytes:
    return (
        b"#EXTM3U\n"
        b"#EXT-X-TARGETDURATION:2\n"
        + f"/api/preview/hls/{session_id}/resource?id=deadbeef\n".encode()
    )


@pytest.fixture(autouse=True)
def _clean_registry():
    S._manager._sessions.clear()
    yield
    S._manager._sessions.clear()


def _adopt(shell, resolved):
    S._manager._sessions[shell.session_id] = shell
    S._manager._sessions[resolved.session_id] = resolved
    S._adopt_resolved_session(shell, resolved)
    return shell


def test_an_inherited_playlist_body_is_re_pointed_at_the_shell_id():
    shell = _session(SHELL_ID)
    resolved = _session(RESOLVED_ID)
    url = "https://cdn/x/360p30/index-dvr.m3u8"
    resolved.rewritten_playlists = {url: (_body(RESOLVED_ID), time.time())}

    _adopt(shell, resolved)

    body, _stamp = shell.rewritten_playlists[url]
    assert SHELL_ID.encode() in body
    assert RESOLVED_ID.encode() not in body, "a playlist still names the dead session"


def test_the_playlist_cache_is_the_shells_own_dict_after_adoption():
    shell = _session(SHELL_ID)
    resolved = _session(RESOLVED_ID)
    url = "https://cdn/x/360p30/index-dvr.m3u8"
    resolved.rewritten_playlists = {url: (_body(RESOLVED_ID), time.time())}

    _adopt(shell, resolved)

    assert shell.rewritten_playlists is not resolved.rewritten_playlists


def test_an_entry_of_unknown_shape_does_not_break_adoption():
    shell = _session(SHELL_ID)
    resolved = _session(RESOLVED_ID)
    resolved.rewritten_playlists = {"weird": ("not-a-tuple",)}  # type: ignore[dict-item]

    _adopt(shell, resolved)

    assert "weird" in shell.rewritten_playlists


def test_equal_ids_leave_the_cache_untouched():
    shell = _session(SHELL_ID)
    resolved = _session(SHELL_ID)
    url = "https://cdn/x/360p30/index-dvr.m3u8"
    body = _body(SHELL_ID)
    resolved.rewritten_playlists = {url: (body, time.time())}

    _adopt(shell, resolved)

    assert shell.rewritten_playlists[url][0] == body


def test_a_body_the_player_already_holds_survives_resolve_adoption():
    """The shell prewarms the top rung; the deferred resolve rewrites its own
    entry rung. Adoption must not drop the ids in the body the player already
    holds — that body's first segment answered 404 until the player retried.
    """
    import hashlib

    shell = _session(SHELL_ID)
    resolved = _session(RESOLVED_ID)
    chunked = "https://cdn/x/chunked/index-dvr.m3u8"
    entry = "https://cdn/x/360p30/index-dvr.m3u8"
    seg = "https://cdn/x/chunked/0.ts"
    rid = hashlib.sha256(seg.encode()).hexdigest()[:16]

    S._rewrite_playlist("#EXTM3U\n#EXTINF:2,\n0.ts\n", shell, chunked)
    S._rewrite_playlist("#EXTM3U\n#EXTINF:2,\n0.ts\n", resolved, entry)
    assert shell.resource_map[rid] == seg  # the body the player was handed

    _adopt(shell, resolved)

    assert shell.resource_map.get(rid) == seg, (
        "adoption dropped the ids of a playlist body the player already holds"
    )
