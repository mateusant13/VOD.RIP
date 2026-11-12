"""SSRF guard: `_validate_proxy_url` must refuse if ANY resolved address is not
globally routable.

Run from the backend directory:
    python -m pytest tests/test_ssrf_guard.py -q -p no:cacheprovider

The guard's whole job is to be hard to bypass, so every arm here is a bypass that
was possible before 2026-11-05: the AAAA answer was never consulted (the check
asked `getaddrinfo(AF_INET)[0]`), and a round-robin name whose SECOND IPv4 answer
was private still passed. Resolution is stubbed — no network, no DNS flakiness.
"""
from __future__ import annotations

import socket
from unittest.mock import patch

import pytest

from services.preview._state import _validate_proxy_url

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


def _resolve(*answers: tuple[int, str]):
    """Patch getaddrinfo to answer with exactly these addresses."""
    infos = [
        (fam, socket.SOCK_STREAM, 6, "", (addr, 443, 0, 0)) for fam, addr in answers
    ]
    return patch.object(
        __import__("services.preview._state", fromlist=["socket"]).socket,
        "getaddrinfo",
        return_value=infos,
    )


@pytest.mark.parametrize(
    "answers, expected, why",
    [
        ([(socket.AF_INET, PUBLIC_V4)], True, "public IPv4 only"),
        ([(socket.AF_INET, PUBLIC_V4), (socket.AF_INET6, PUBLIC_V6)], True, "public dual stack"),
        # The pre-fix bypass: public A + loopback AAAA.
        ([(socket.AF_INET, PUBLIC_V4), (socket.AF_INET6, "::1")], False, "AAAA loopback behind a public A"),
        # The other pre-fix bypass: only the first IPv4 answer was read.
        ([(socket.AF_INET, PUBLIC_V4), (socket.AF_INET, "10.0.0.5")], False, "second IPv4 answer private"),
        ([(socket.AF_INET, "0.0.0.0")], False, "unspecified"),
        ([(socket.AF_INET, "100.64.1.1")], False, "CGNAT (100.64/10)"),
        ([(socket.AF_INET, "169.254.169.254")], False, "link-local metadata endpoint"),
        ([(socket.AF_INET6, "fe80::1")], False, "IPv6 link-local"),
        ([(socket.AF_INET6, "fd00::1")], False, "IPv6 unique-local"),
        ([(socket.AF_INET6, "::ffff:10.0.0.1")], False, "IPv4-mapped private"),
        ([(socket.AF_INET6, "::ffff:93.184.216.34")], True, "IPv4-mapped public"),
        ([(socket.AF_INET, "192.0.2.10")], False, "documentation range (not global)"),
    ],
)
def test_validate_proxy_url_judges_every_address(answers, expected, why):
    with _resolve(*answers):
        assert _validate_proxy_url("https://cdn.example/media.m3u8") is expected, why


def test_validate_proxy_url_fails_closed():
    with patch.object(
        __import__("services.preview._state", fromlist=["socket"]).socket,
        "getaddrinfo",
        side_effect=socket.gaierror("nope"),
    ):
        assert _validate_proxy_url("https://does-not-resolve.invalid/a.m3u8") is False
    with _resolve():
        assert _validate_proxy_url("https://empty-answer.invalid/a.m3u8") is False


def test_literal_loopback_and_localhost_are_refused_without_resolving():
    for url in ("http://localhost/a.m3u8", "http://127.0.0.1/a.m3u8", "http://[::1]/a.m3u8"):
        assert _validate_proxy_url(url) is False, url


def test_the_real_hosts_this_product_proxies_still_pass():
    """Offline-safe public literals: getaddrinfo returns literals unchanged."""
    for url in (
        f"http://{PUBLIC_V4}/media.m3u8",
        f"http://[{PUBLIC_V6}]/media.m3u8",
    ):
        assert _validate_proxy_url(url) is True, url
