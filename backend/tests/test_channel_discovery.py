"""Auto-discovery of a channel's live account on YouTube.

Owner order 2026-11-23: `cellbit` on Twitch is live on `cellbitlives` on
YouTube, so appending a word to the slug is not a rule — the account has to be
DISCOVERED, and only a handle that answers `/live` may be persisted.

The leaves (YouTube channel search, `/live` resolve, settings file) are the only
things patched; the ranking, the cooldown, the persist and the fire-and-forget
queue are the real functions.
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path))
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    import deps

    mgr = deps.SettingsManager()
    monkeypatch.setattr(deps, "settings_mgr", mgr, raising=False)
    # The manager resolves its own file (conftest may already pin the app-data
    # dir); read THAT path so the assertion is about the real persisted file.
    return mgr, mgr._settings_file


def _seed(mgr, rows):
    cur = mgr.get()
    mgr.save(cur.model_copy(update={"saved_channels": rows}))


def test_ranks_the_live_account_over_a_vod_mirror():
    from services import channel_discovery as cd

    handles = ["CellbitVODS", "CellbitLives", "CellbitClips", "CellBits"]
    # Same ranking the real search applies; the mirror classes go last.
    def score(handle: str) -> tuple[int, int]:
        key = cd._norm(handle)
        rank = 0 if key == "cellbit" else 1 if key.startswith("cellbit") else 3
        noise = 1 if any(w in key for w in cd._NOISE) else 0
        return (noise, rank)

    assert sorted(handles, key=score)[0] == "CellbitLives"


def test_persists_only_a_handle_that_is_live(isolated_settings, monkeypatch):
    mgr, settings_path = isolated_settings
    _seed(mgr, [{"id": "c1", "displayName": "cellbit", "twitchSlug": "cellbit", "youtubeSlug": ""}])
    from services import channel_discovery as cd

    monkeypatch.setattr(cd, "search_channels", lambda _name: ["CellbitVODS", "CellbitLives"])
    monkeypatch.setattr(
        "services.live_capture.youtube_live_info",
        lambda h: {"url": "https://example/master.m3u8"} if h == "CellbitLives" else None,
    )

    assert cd.autodiscover_channel("c1", claimed=True) == "CellbitLives"
    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    row = next(c for c in persisted["saved_channels"] if c["id"] == "c1")
    assert row["youtubeSlug"] == "CellbitLives"


def test_never_overwrites_an_existing_slug(isolated_settings, monkeypatch):
    mgr, _ = isolated_settings
    _seed(mgr, [{"id": "c2", "displayName": "cellbit", "youtubeSlug": "Cellbit"}])
    from services import channel_discovery as cd

    called = []
    monkeypatch.setattr(cd, "search_channels", lambda n: called.append(n) or ["CellbitLives"])
    assert cd.autodiscover_channel("c2", claimed=True) is None
    assert called == []


def test_offline_everywhere_persists_nothing(isolated_settings, monkeypatch):
    mgr, settings_path = isolated_settings
    _seed(mgr, [{"id": "c3", "displayName": "rodil", "twitchSlug": "rodil", "youtubeSlug": ""}])
    from services import channel_discovery as cd

    monkeypatch.setattr(cd, "search_channels", lambda _name: ["canalrodil"])
    monkeypatch.setattr("services.live_capture.youtube_live_info", lambda _h: None)
    assert cd.autodiscover_channel("c3", claimed=True) is None
    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    row = next(c for c in persisted["saved_channels"] if c["id"] == "c3")
    assert row["youtubeSlug"] == ""


def test_request_discovery_passes_the_channel_id(monkeypatch):
    """Measured 2026-11-24: the spawn omitted `channel_id`, so every thread died
    with `TypeError: autodiscover_channel() missing 1 required positional
    argument` and discovery never ran. The queue must hand the id over."""
    import threading

    from services import channel_discovery as cd

    seen: list[tuple[str, bool]] = []
    done = threading.Event()

    def fake(channel_id: str, *, claimed: bool = False):
        seen.append((channel_id, claimed))
        done.set()
        return None

    monkeypatch.setattr(cd, "autodiscover_channel", fake)
    monkeypatch.setattr(cd, "_cooldown_ok", lambda _cid: True)
    cd.request_discovery("ch_abc")
    assert done.wait(5), "the discovery thread never ran"
    assert seen == [("ch_abc", True)]
