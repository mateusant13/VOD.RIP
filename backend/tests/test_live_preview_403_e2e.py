"""Collected regression: Kick's playback CDN hosts are allowed by the suffix list.

Previously this file's checks were module-level asserts, so pytest collected
zero items and the gate never ran them.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.preview_service import _ALLOWED_HOST_SUFFIXES, _host_allowed


class _FakeSession:
    allowed_hosts = set()
    http_headers = {}


ALLOW_HOSTS = [
    "playback.live-video.net",
    "fa723fc1b171.us-west-2.playback.live-video.net",
    "seg123.playback.live-video.net",
    "cdn.kick.com",
    "kick.com",
]
DENY_HOSTS = ["evil.example.com", "localhost", "playback.not-live-video.net"]


def test_kick_cdn_hosts_are_allowed():
    session = _FakeSession()
    for host in ALLOW_HOSTS:
        assert _host_allowed(host, session) is True, f"{host} must be allowed"


def test_unrelated_hosts_are_denied():
    session = _FakeSession()
    for host in DENY_HOSTS:
        assert _host_allowed(host, session) is False, f"{host} must be denied"


def test_live_video_suffix_is_listed():
    assert "live-video.net" in _ALLOWED_HOST_SUFFIXES
