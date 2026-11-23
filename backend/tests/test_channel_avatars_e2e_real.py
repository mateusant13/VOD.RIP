"""LIVE proof that real avatar URLs travel from the platform payload to the DB.

Run explicitly: cd backend && py -3 -m pytest tests/test_channel_avatars_e2e_real.py -q
The ordinary suite skips *_real*.py (pytest.ini addopts).
"""
from __future__ import annotations

import pytest

from services import archive_db, kick_api_service, twitch_gql_service


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db.close_connections()
    archive_db.invalidate_db_path_cache()
    yield
    archive_db.close_connections()


def test_live_kick_profile_pic_is_stored(scratch_archive):
    kick_api_service.get_channel_api("https://kick.com/xqc", origin="user")
    rows = archive_db.channel_avatars(["xqc"])
    assert rows and rows[0]["channel"] == "xqc", "the real fetch must store a row"
    url = rows[0]["avatars"]["kick"]
    assert url.startswith("https://files.kick.com/images/user/"), url


def test_live_twitch_profile_image_url_is_stored(scratch_archive):
    status = twitch_gql_service.get_channel_stream_status_sync("xqc")
    assert status is not None, "GQL must answer the live-status query"
    rows = archive_db.channel_avatars(["xqc"])
    assert rows and rows[0]["channel"] == "xqc"
    url = rows[0]["avatars"]["twitch"]
    assert url.startswith("https://static-cdn.jtvnw.net/jtv_user_pictures/"), url
    assert "profile_image" in url, url
