"""Real channel avatars: captured from existing payloads, stored, served.

The URLs in these tests are the SHAPES the live probe saw (2026-11-23):
  Kick  user.profile_pic = https://files.kick.com/images/user/.../...-fullsize.webp
  Twitch data.user.profileImageURL = https://static-cdn.jtvnw.net/jtv_user_pictures/...-300x300.jpeg
  YouTube channelRenderer.thumbnail.thumbnails[0].url = //yt3.ggpht.com/...
No URL is fabricated from a slug, and `javascript:`/`data:` never reach <img>.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import archive as archive_router
from services import archive_db, kick_api_service, twitch_gql_service


KICK = "https://files.kick.com/images/user/676/profile_image/conversion/abc-fullsize.webp"
TWITCH = "https://static-cdn.jtvnw.net/jtv_user_pictures/xqc-profile_image-deadbeef-300x300.jpeg"
YOUTUBE = "//yt3.ggpht.com/PMeukBwPjWGLxnGauK3n8e41PbKZtQPJ-LLUnlmnCBldo7h-Bi358zmDptx4PFmO-4N7o355Lg=s88"


@pytest.fixture()
def client(scratch_archive):
    app = FastAPI()
    app.include_router(archive_router.router)
    archive_router._avatar_cache.clear()
    with TestClient(app) as c:
        yield c
    archive_router._avatar_cache.clear()


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db.close_connections()
    archive_db.invalidate_db_path_cache()
    archive_router._avatar_cache.clear()
    yield tmp_path / "archive.db"
    archive_db.close_connections()
    archive_router._avatar_cache.clear()


def test_empty_db_returns_no_items(client):
    assert archive_db.channel_avatars(["srdogg"]) == []
    resp = client.get("/api/archive/channel-avatars", params={"channels": "srdogg"}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


def test_upsert_then_read_prefers_twitch_and_normalizes_channel(client):
    archive_db.upsert_channel_avatar("kick", "SrDogg", KICK)
    archive_db.upsert_channel_avatar("youtube", "@srdogg", YOUTUBE)
    archive_db.upsert_channel_avatar("twitch", "srdogg", TWITCH)

    rows = archive_db.channel_avatars(["@SrDogg"])
    assert rows == [{
        "channel": "srdogg",
        "avatars": {"twitch": TWITCH, "kick": KICK, "youtube": "https:" + YOUTUBE},
    }]
    assert list(rows[0]["avatars"]) == ["twitch", "kick", "youtube"]

    resp = client.get("/api/archive/channel-avatars", params={"channels": "SrDogg"}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["items"][0]["avatars"]["twitch"] == TWITCH



def test_legacy_ref_and_composite_display_name_resolve(client):
    """A formatting variant must never look like a missing photo."""
    yt = "https://yt3.ggpht.com/cellbitlives=s88"
    tw = "https://static-cdn.jtvnw.net/jtv_user_pictures/cellbit.png"
    legacy = "https://www.youtube.com/@cellbitlives"
    archive_db.execute(
        "INSERT INTO channel_avatars (platform, channel, url, fetched_at) VALUES (?,?,?,?)",
        ("youtube", legacy, yt, "2026-11-24T00:00:00+00:00"),
    )
    archive_db.execute(
        "INSERT INTO channel_avatars (platform, channel, url, fetched_at) VALUES (?,?,?,?)",
        ("twitch", "cellbit", tw, "2026-11-24T00:00:00+00:00"),
    )
    expected_yt = [{"channel": "cellbitlives", "avatars": {"youtube": yt}}]
    for ref in ("@CellbitLives", legacy, "cellbitlives"):
        assert archive_db.channel_avatars([ref]) == expected_yt, ref
        resp = client.get("/api/archive/channel-avatars", params={"channels": ref}, timeout=10.0)
        assert resp.json()["items"][0]["avatars"]["youtube"] == yt, ref
    # A saved display name's first slug is the canonical channel.
    assert archive_db.channel_avatars(["cellbit / cellbitlives"]) == [
        {"channel": "cellbit", "avatars": {"twitch": tw}},
    ]

    # New captures are stored under the canonical key, not the full ref.
    archive_db.upsert_channel_avatar("youtube", "https://www.youtube.com/@gaules/videos", yt)
    assert sorted(r["channel"] for r in archive_db.query(
        "SELECT channel FROM channel_avatars WHERE platform='youtube'"
    )) == ["gaules", legacy]


def test_javascript_and_data_urls_are_rejected(scratch_archive):
    archive_db.upsert_channel_avatar("twitch", "evil", "javascript:alert(1)")
    archive_db.upsert_channel_avatar("kick", "evil", "data:text/html,<script>alert(1)</script>")
    assert archive_db.channel_avatars(["evil"]) == []

    archive_db.upsert_channel_avatar("kick", "evil", "http://example.com/a.png")
    assert archive_db.channel_avatars(["evil"]) == [{
        "channel": "evil", "avatars": {"kick": "http://example.com/a.png"},
    }]


def test_sixty_channel_cap_and_cache_identity(client, monkeypatch):
    calls: list[list[str]] = []
    real_read = archive_db.channel_avatars

    def spy(channels):
        calls.append(list(channels))
        return real_read(channels)

    monkeypatch.setattr(archive_db, "channel_avatars", spy)
    many = [f"ch{i}" for i in range(75)]

    resp = client.get("/api/archive/channel-avatars", params={"channels": ",".join(many)}, timeout=10.0)
    assert resp.status_code == 200
    assert len(calls) == 1 and len(calls[0]) == 60, calls

    # same set in the opposite order -> same cache key
    client.get("/api/archive/channel-avatars", params={"channels": ",".join(reversed(many))}, timeout=10.0)
    assert len(calls) == 1, "sorted key must make the reversed list a cache hit"

    # a different channel set -> a real second read
    client.get("/api/archive/channel-avatars", params={"channels": "other"}, timeout=10.0)
    assert len(calls) == 2

    # expire that one entry -> read again
    key = archive_router._avatar_key(["other"])
    stamp, items = archive_router._avatar_cache[key]
    archive_router._avatar_cache[key] = (stamp - archive_router.AVATAR_CACHE_TTL_S - 1, items)
    client.get("/api/archive/channel-avatars", params={"channels": "other"}, timeout=10.0)
    assert len(calls) == 3


def test_kick_channel_payload_capture_is_wired(scratch_archive, monkeypatch):
    payload = {
        "id": 1,
        "user": {"username": "xqc", "profile_pic": KICK},
        "livestream": None,
    }
    monkeypatch.setattr(kick_api_service, "_get_json", lambda *a, **k: payload)
    kick_api_service.get_channel_api("https://kick.com/xqc")
    assert archive_db.channel_avatars(["xqc"])[0]["avatars"]["kick"] == KICK


def test_twitch_live_status_payload_capture_is_wired(scratch_archive, monkeypatch):
    body = {
        "user": {
            "profileImageURL": TWITCH,
            "stream": {"id": "1", "createdAt": "2026-11-23T00:00:00Z", "viewersCount": 42, "title": "live"},
        },
    }
    monkeypatch.setattr(twitch_gql_service, "_gql_request", lambda *a, **k: body)
    status = twitch_gql_service.get_channel_stream_status_sync("xQc")
    assert status and status["live"] is True
    assert archive_db.channel_avatars(["xqc"])[0]["avatars"]["twitch"] == TWITCH


def test_slug_edit_invalidation_red_green(client):
    old = "https://static-cdn.jtvnw.net/old-necrosow-300x300.jpeg"
    new = "https://static-cdn.jtvnw.net/necros-300x300.jpeg"
    archive_db.upsert_channel_avatar("twitch", "necrosow", old)
    saved = {"twitchSlug": "necrosow"}
    primed = client.get("/api/archive/channel-avatars", params={"channels": "necrosow"}, timeout=10.0)
    assert primed.json()["items"][0]["avatars"]["twitch"] == old

    # RED — the pre-fix commit only patches the slug. No avatar row or GET
    # cache entry is touched, so the OLD url is still served afterwards.
    saved["twitchSlug"] = "necros"
    stale = client.get("/api/archive/channel-avatars", params={"channels": "necrosow"}, timeout=10.0)
    assert stale.json()["items"][0]["avatars"]["twitch"] == old
    assert archive_db.channel_avatars([saved["twitchSlug"]]) == []  # new slug has no row

    # GREEN — the fixed commit evicts the old (channel, platform) row and the
    # cached answer before the next metadata capture writes the new one.
    removed = client.request(
        "DELETE",
        "/api/archive/channel-avatars",
        json={"channels": ["necrosow"], "platform": "twitch"},
     timeout=10.0)
    assert removed.status_code == 200
    assert removed.json() == {"removed": 1}
    after = client.get("/api/archive/channel-avatars", params={"channels": "necrosow"}, timeout=10.0)
    assert after.json() == {"items": []}

    archive_db.upsert_channel_avatar("twitch", saved["twitchSlug"], new)
    refreshed = client.get("/api/archive/channel-avatars", params={"channels": "necros"}, timeout=10.0)
    assert refreshed.json()["items"][0]["avatars"]["twitch"] == new
