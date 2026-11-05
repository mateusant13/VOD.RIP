"""report.md §29: the CDN suffix allowlist must stop applying to a session that
has learned its own hosts, and the learned set must be bounded.

Run from the backend directory:
    py -3 -m pytest tests/test_host_allowlist_session_scoped.py -q -p no:cacheprovider

Pre-change rule (GREEN here, RED on this file): ``is_host_allowed`` returned True
for ANY host under ``_ALLOWED_HOST_SUFFIXES`` regardless of what the session
itself had learned, so `d1234.cloudfront.net` — never named by the session's
playlists — was proxyable for the whole life of every session. No network: the
checks are pure membership tests on the session's own learned set.
"""
from __future__ import annotations

from services.preview.session import (
    _ALLOWED_HOST_SUFFIXES,
    _MAX_LEARNED_HOSTS,
    PreviewSession,
    _host_allowed,
    is_host_allowed,
)

# Suffix-listed, but never learned by the session under test.
CDN_HOST = "d1234.cloudfront.net"


def _session(hosts=()):
    return PreviewSession(
        session_id="t",
        vod_url="https://kick.com/somechannel?vod=1",
        master_url="https://master.example/720.m3u8",
        entry_url="https://master.example/720.m3u8",
        platform="Kick",
        allowed_hosts=set(hosts),
    )


def test_learned_session_refuses_a_suffix_listed_host_it_never_learned():
    assert any(
        CDN_HOST == s or CDN_HOST.endswith(f".{s}") for s in _ALLOWED_HOST_SUFFIXES
    ), "the arm is worthless unless CDN_HOST is on the blanket suffix list"

    session = _session({"hostA.example"})
    assert is_host_allowed("hostA.example", session) is True, "learned host"

    assert is_host_allowed(CDN_HOST, session) is False, (
        "a session that learned {hostA.example} must NOT be able to proxy "
        "d1234.cloudfront.net just because cloudfront.net is suffix-listed (report §29)"
    )
    # The two real fetch paths call the internal wrapper, not the public name.
    assert _host_allowed(CDN_HOST, session) is False


def test_a_session_with_no_learned_hosts_keeps_the_suffix_fallback():
    assert is_host_allowed(CDN_HOST, _session()) is True
    assert is_host_allowed(CDN_HOST, None) is True  # cold server-initiated fetch


def test_unrelated_and_empty_hosts_stay_denied():
    session = _session({"hostA.example"})
    assert is_host_allowed("evil.example", session) is False
    assert is_host_allowed("evil.example", None) is False
    assert is_host_allowed("", session) is False
    assert is_host_allowed("", None) is False


def test_learned_hosts_are_capped_and_evict_the_oldest():
    session = _session()
    newest = f"h{_MAX_LEARNED_HOSTS + 39}.example"
    for i in range(_MAX_LEARNED_HOSTS + 40):
        session.allowed_hosts.add(f"h{i}.example")

    assert len(session.allowed_hosts) == _MAX_LEARNED_HOSTS
    assert "h0.example" not in session.allowed_hosts, "oldest insertion evicted"
    assert newest in session.allowed_hosts, "newest insertion kept"
    assert is_host_allowed(newest, session) is True
    assert is_host_allowed("h0.example", session) is False

    # The Twitch re-master path clears then re-learns (hls._twitch_refresh_and_remap):
    # a cleared-then-re-added host must be live again, not swallowed by the order map.
    session.allowed_hosts.clear()
    session.allowed_hosts.add("h0.example")
    assert is_host_allowed("h0.example", session) is True

    # Three call sites REPLACE the set with a plain set (remaster / snapshot
    # restore); the bound must survive the assignment.
    session.allowed_hosts = {f"g{i}.example" for i in range(_MAX_LEARNED_HOSTS * 2)}
    assert len(session.allowed_hosts) == _MAX_LEARNED_HOSTS


def test_the_learned_set_is_what_playlist_rewriting_builds():
    """A rewrite learns the host in the same pass that mints the resource id,
    so the player can never request a URL the session has not learned."""
    from services.preview.playlist import _rewrite_playlist_line

    session = _session({"master.example"})
    out = _rewrite_playlist_line(
        "seg-00001.ts",
        session,
        "https://cdn2.example/v1/playlist/abc.m3u8",
        base="https://cdn2.example/v1/playlist/",
        base_host="cdn2.example",
    )
    assert "cdn2.example" in session.allowed_hosts
    assert out.startswith("/api/preview/hls/t/resource?id=")
    rid = out.rsplit("id=", 1)[1]
    assert session.resource_map[rid].startswith("https://cdn2.example/")
    assert is_host_allowed("cdn2.example", session) is True
