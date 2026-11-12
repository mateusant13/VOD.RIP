"""/api/health must expose the body-sid audit population (§56.1).

The counters exist so "0 foreign sid" always arrives with its denominator. A
counter nobody can read on demand only helps every 200th serve, which is exactly
the "eventually" this replaces.
"""

from routers import system
from services.preview import hls


def test_the_counters_are_read_from_the_audit_module(monkeypatch):
    monkeypatch.setattr(hls, "_PLAYLIST_AUDITS", 41)
    monkeypatch.setattr(hls, "_PLAYLIST_FOREIGN_AUDITS", 2)
    assert system._playlist_audit_counters() == {
        "playlist_audits": 41,
        "playlist_foreign_audits": 2,
    }


def test_nonsense_counters_do_not_break_health(monkeypatch):
    """Health is polled by the supervisor: a weird counter must not 500 it."""
    monkeypatch.setattr(hls, "_PLAYLIST_AUDITS", "not-a-number")
    assert system._playlist_audit_counters() == {}


def test_missing_counters_read_as_zero(monkeypatch):
    """A process that predates the attribute still answers health sanely."""
    monkeypatch.delattr(hls, "_PLAYLIST_AUDITS", raising=False)
    monkeypatch.delattr(hls, "_PLAYLIST_FOREIGN_AUDITS", raising=False)
    assert system._playlist_audit_counters() == {
        "playlist_audits": 0,
        "playlist_foreign_audits": 0,
    }


def test_the_health_payload_carries_both_counters(monkeypatch):
    """The route, not just the helper: a helper nobody calls answers nothing."""
    import asyncio

    monkeypatch.setattr(hls, "_PLAYLIST_AUDITS", 7)
    monkeypatch.setattr(hls, "_PLAYLIST_FOREIGN_AUDITS", 1)
    payload = asyncio.run(system.health())
    assert payload["playlist_audits"] == 7
    assert payload["playlist_foreign_audits"] == 1
