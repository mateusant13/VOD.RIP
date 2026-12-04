"""Per-platform chat group endpoint tests against a scratch archive DB.

A canonical dedupe group (videos sharing one canonical_key, video_aliases
overrides included) merges every member's chat into one offset-ordered
stream; each row keeps its platform/video_id, pagination is a per-platform
keyset (`next_offsets` → `offsets` echo), and single-platform groups behave
exactly like the pre-group endpoint.

Run from backend/: python -m pytest tests/test_archive_chat_group.py
"""
from __future__ import annotations

import sqlite3
import json

import pytest


from services import archive_db


@pytest.fixture(autouse=True)
def _chat_scratch_db(tmp_path, monkeypatch):
    """One scratch DB per arm; nothing is minted or exported at import."""
    db = tmp_path / "archive.db"
    sqlite3.connect(str(db)).close()  # empty scratch DB: app DDL on first connect
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    yield
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


def _seed_group() -> None:
    """One canonical VOD mirrored on twitch + kick, 3 chat rows each,
    interleaved offsets (10,20,30,40,50,60)."""
    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    archive_db.upsert_video({
        "platform": "twitch", "video_id": "t1", "channel": "chan",
        "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
        "canonical_key": "ck-1",
    })
    archive_db.upsert_video({
        "platform": "kick", "video_id": "k1", "channel": "chan",
        "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
        "canonical_key": "ck-1",
    })
    archive_db.insert_messages("twitch", "t1", [
        {"offset_sec": 10.0, "username": "a", "text": "twitch 10"},
        {"offset_sec": 30.0, "username": "a", "text": "twitch 30"},
        {"offset_sec": 50.0, "username": "a", "text": "twitch 50"},
    ])
    archive_db.insert_messages("kick", "k1", [
        {"offset_sec": 20.0, "username": "b", "text": "kick 20"},
        {"offset_sec": 40.0, "username": "b", "text": "kick 40"},
        {"offset_sec": 60.0, "username": "b", "text": "kick 60"},
    ])


async def test_chat_group_merges_members_and_keeps_platform():
    from routers.archive import archive_chat_window

    _seed_group()
    resp = archive_chat_window("twitch", "t1", offset=0.0, half=0, limit=5000)
    # Requested platform first, then the rest in dedupe order.
    assert resp["platforms"] == ["twitch", "kick"]
    assert [m["offset_sec"] for m in resp["messages"]] == [10, 20, 30, 40, 50, 60]
    for m in resp["messages"]:
        assert m["platform"] in ("twitch", "kick")
        assert m["video_id"] in ("t1", "k1")
    assert [m["platform"] for m in resp["messages"]] == [
        "twitch", "kick", "twitch", "kick", "twitch", "kick",
    ]
    assert resp["truncated"] is False
    assert resp["next_offsets"] == {"twitch": 50.0, "kick": 60.0}


async def test_chat_group_requesting_any_member_resolves_the_same_group():
    from routers.archive import archive_chat_window

    _seed_group()
    resp = archive_chat_window("kick", "k1", offset=0.0, half=0, limit=5000)
    assert resp["platforms"] == ["kick", "twitch"]  # requested first
    assert [m["offset_sec"] for m in resp["messages"]] == [10, 20, 30, 40, 50, 60]


async def test_chat_group_per_platform_keyset_pagination_no_gaps():
    from routers.archive import archive_chat_window

    _seed_group()
    collected: list[tuple[str, float, str, str]] = []
    resume = ""
    truncated = True
    page = 0
    while truncated and page < 10:
        page += 1
        resp = archive_chat_window(
            "twitch", "t1", offset=0.0, half=0, limit=3, offsets=resume or None,
        )
        for m in resp["messages"]:
            row = (m["platform"], m["offset_sec"], m["username"], m["text"])
            if row not in collected:
                collected.append(row)
        truncated = resp["truncated"]
        resume = ",".join(f"{p}:{o}" for p, o in resp["next_offsets"].items())
    # Deduped union covers the whole merged stream, offset-ordered, and the
    # page key always advanced (no infinite loop on a same-offset run).
    assert [r[1] for r in collected] == [10, 20, 30, 40, 50, 60]
    assert [r[0] for r in collected] == [
        "twitch", "kick", "twitch", "kick", "twitch", "kick",
    ]
    assert page > 1


async def test_chat_group_single_member_unchanged():
    from routers.archive import archive_chat_window

    _seed_group()
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos WHERE platform='kick'")
    resp = archive_chat_window("twitch", "t1", offset=25.0, half=0, limit=5000)
    assert resp["platforms"] == ["twitch"]
    assert [m["offset_sec"] for m in resp["messages"]] == [30, 50]
    assert all(m["platform"] == "twitch" and m["video_id"] == "t1" for m in resp["messages"])
    assert resp["truncated"] is False
    assert resp["next_offsets"] == {"twitch": 50.0}


async def test_chat_group_window_mode_merges_per_member():
    from routers.archive import archive_chat_window

    _seed_group()
    resp = archive_chat_window("twitch", "t1", offset=25.0, half=10.0, limit=5000)
    # ±10s around 25 → twitch 30 + kick 20 only (10 and 40+ fall outside).
    assert {m["offset_sec"] for m in resp["messages"]} == {20, 30}
    assert resp["truncated"] is False
    assert resp["platforms"] == ["twitch", "kick"]


async def test_chat_group_nearby_window_has_global_and_member_bounds():
    from routers.archive import archive_chat_window, MAX_CANONICAL_CHAT_WINDOW_MEMBERS

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    for i in range(10):
        video_id = f"t{i}"
        archive_db.upsert_video({
            "platform": "twitch", "video_id": video_id, "channel": "chan",
            "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
            "canonical_key": "ck-many",
        })
        archive_db.insert_messages("twitch", video_id, [
            {"offset_sec": 50.0 + n, "username": f"u{i}", "text": f"{video_id}:{n}"}
            for n in range(5)
        ])

    # The requested video remains in the bounded member set even though the
    # rest of its canonical group is larger than the source-work ceiling.
    resp = archive_chat_window("twitch", "t9", offset=50.0, half=20.0, limit=4)
    assert len(resp["platforms"]) == MAX_CANONICAL_CHAT_WINDOW_MEMBERS
    assert resp["platforms"][0] == "twitch"
    assert len(resp["messages"]) <= 4
    assert resp["truncated"] is True
    assert resp["messages"][0]["video_id"] == "t9"
    assert {m["video_id"] for m in resp["messages"]}.issubset({"t9", "t0", "t1", "t2", "t3", "t4", "t5"})


async def test_chat_group_byte_budget_bounds_oversized_utf8_message_and_keeps_default_text():
    from routers.archive import archive_chat_window

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    archive_db.upsert_video({
        "platform": "twitch", "video_id": "large", "channel": "chan",
        "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
        "canonical_key": "ck-large",
    })
    original = "🙂" * 4_000
    archive_db.insert_messages("twitch", "large", [
        {"offset_sec": 10.0, "username": "oracle", "text": original},
    ])

    bounded = archive_chat_window(
        "twitch", "large", offset=10.0, half=1.0, limit=1,
        max_response_bytes=2_048,
    )
    body = bounded.body
    payload = json.loads(body)
    assert len(body) <= 2_048
    assert payload["truncated"] is True
    assert "db_text_projection_limit" in payload["truncation_reasons"] or "serialized_byte_budget" in payload["truncation_reasons"]
    row = payload["messages"][0]
    assert row["text_truncated"] is True
    assert row["text_bytes_original"] == len(original.encode("utf-8"))
    assert row["text_bytes_returned"] == len(row["text"].encode("utf-8"))
    assert payload["provenance"]["source"] == "archive.messages"
    assert payload["provenance"]["serialized_bytes"] == len(body)

    legacy = archive_chat_window("twitch", "large", offset=10.0, half=1.0, limit=1)
    assert isinstance(legacy, dict)
    assert legacy["messages"][0]["text"] == original


async def test_chat_group_byte_budget_preserves_multiple_same_platform_members():
    from routers.archive import archive_chat_window

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    for i in range(3):
        video_id = f"t-sibling-{i}"
        archive_db.upsert_video({
            "platform": "twitch", "video_id": video_id, "channel": "chan",
            "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
            "canonical_key": "ck-same-platform",
        })
        archive_db.insert_messages("twitch", video_id, [
            {"offset_sec": float(10 + i), "username": f"u{i}", "text": f"message {i}"},
        ])

    bounded = archive_chat_window(
        "twitch", "t-sibling-0", offset=10.0, half=10.0, limit=20,
        max_response_bytes=2_048,
    )
    payload = json.loads(bounded.body)
    assert len(bounded.body) <= 2_048
    assert payload["provenance"]["canonical_members"] == [
        {"platform": "twitch", "video_id": f"t-sibling-{i}"} for i in range(3)
    ]
    assert {row["video_id"] for row in payload["messages"]} == {
        "t-sibling-0", "t-sibling-1", "t-sibling-2",
    }


async def test_chat_group_byte_budget_exact_serialized_cap_is_allowed():
    from routers.archive import archive_chat_window

    _seed_group()
    cap = 1_000_000
    for _ in range(5):
        response = archive_chat_window(
            "twitch", "t1", offset=30.0, half=30.0, limit=20,
            max_response_bytes=cap,
        )
        cap = len(response.body)
    response = archive_chat_window(
        "twitch", "t1", offset=30.0, half=30.0, limit=20,
        max_response_bytes=cap,
    )
    payload = json.loads(response.body)
    assert len(response.body) == cap
    assert payload["provenance"]["serialized_bytes"] == cap
    assert payload["truncated"] is False


async def test_chat_group_byte_budget_preserves_full_history_contract_and_refuses_unbounded_groups():
    from fastapi import HTTPException
    from routers.archive import archive_chat_window

    _seed_group()
    legacy = archive_chat_window("twitch", "t1", offset=0.0, half=0, limit=5_000)
    assert isinstance(legacy, dict)
    assert legacy["messages"][0]["text"] == "twitch 10"
    assert legacy["next_offsets"] == {"twitch": 50.0, "kick": 60.0}
    with pytest.raises(HTTPException) as byte_error:
        archive_chat_window(
            "twitch", "t1", offset=0.0, half=0, limit=5_000,
            max_response_bytes=2_048,
        )
    assert byte_error.value.status_code == 422
    assert byte_error.value.detail["code"] == "byte_budget_requires_nearby_window"

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    for i in range(9):
        archive_db.upsert_video({
            "platform": "twitch", "video_id": f"unbounded-{i}", "channel": "chan",
            "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
            "canonical_key": "ck-over-limit",
        })
    with pytest.raises(HTTPException) as member_error:
        archive_chat_window("twitch", "unbounded-0", offset=0.0, half=0, limit=5_000)
    assert member_error.value.status_code == 413
    assert member_error.value.detail["code"] == "canonical_group_member_limit_exceeded"


async def test_chat_group_full_history_global_merge_reads_only_one_bounded_page(monkeypatch):
    from routers.archive import archive_chat_window

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    for platform, video_id in (("twitch", "t1"), ("kick", "k1")):
        archive_db.upsert_video({
            "platform": platform, "video_id": video_id, "channel": "chan",
            "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
            "canonical_key": "ck-global-page",
        })
    archive_db.insert_messages("twitch", "t1", [
        {"offset_sec": 10.0, "username": "t", "text": "t10"},
        {"offset_sec": 20.0, "username": "t", "text": "t20a"},
        {"offset_sec": 20.0, "username": "t", "text": "t20b"},
        {"offset_sec": 40.0, "username": "t", "text": "t40"},
    ])
    archive_db.insert_messages("kick", "k1", [
        {"offset_sec": 10.0, "username": "k", "text": "k10"},
        {"offset_sec": 20.0, "username": "k", "text": "k20"},
        {"offset_sec": 30.0, "username": "k", "text": "k30"},
        {"offset_sec": 40.0, "username": "k", "text": "k40"},
    ])

    real_read_conn = archive_db._get_read_conn()
    reads = {"message_queries": 0, "message_fetchone": 0, "message_fetchall": 0}

    class CursorProbe:
        def __init__(self, cursor, is_message_query):
            self.cursor = cursor
            self.is_message_query = is_message_query

        def fetchone(self):
            if self.is_message_query:
                reads["message_fetchone"] += 1
            return self.cursor.fetchone()

        def fetchall(self):
            if self.is_message_query:
                reads["message_fetchall"] += 1
            return self.cursor.fetchall()

        def close(self):
            return self.cursor.close()

    class ConnectionProbe:
        def execute(self, sql, params=()):
            is_message_query = "FROM messages" in sql
            if is_message_query:
                reads["message_queries"] += 1
            return CursorProbe(real_read_conn.execute(sql, params), is_message_query)

    monkeypatch.setattr(archive_db, "_get_read_conn", lambda: ConnectionProbe())

    def reject_per_member_fetch(*_args, **_kwargs):
        raise AssertionError("full-history route must not fetch a cap-sized list per member")

    monkeypatch.setattr(archive_db, "chat_window", reject_per_member_fetch)
    response = archive_chat_window("twitch", "t1", offset=0.0, half=0, limit=4)

    rows = response["messages"]
    assert [(row["platform"], row["offset_sec"], row["text"]) for row in rows] == [
        ("twitch", 10.0, "t10"),
        ("kick", 10.0, "k10"),
        ("twitch", 20.0, "t20a"),
        ("twitch", 20.0, "t20b"),
    ]
    assert response["truncated"] is True
    assert response["next_offsets"] == {"twitch": 20.0, "kick": 10.0}
    assert reads["message_queries"] == 2  # one streaming cursor per member
    assert reads["message_fetchall"] == 0
    assert reads["message_fetchone"] == 6  # two initial heads + four successor fetches (including the probe)


async def test_chat_group_byte_budget_projection_reason_only_describes_delivered_rows():
    from routers.archive import archive_chat_window

    archive_db.execute("DELETE FROM messages")
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("DELETE FROM videos")
    for video_id in ("small", "large"):
        archive_db.upsert_video({
            "platform": "twitch", "video_id": video_id, "channel": "chan",
            "title": "VOD", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
            "canonical_key": "ck-projection-reason",
        })
    archive_db.insert_messages("twitch", "small", [
        {"offset_sec": 10.0, "username": "u", "text": "delivered"},
    ])
    archive_db.insert_messages("twitch", "large", [
        {"offset_sec": 20.0, "username": "u", "text": "x" * 3_000},
    ])

    projected, _ = archive_db.chat_window(
        "twitch", "large", 10.0, 20.0, 1, max_text_bytes=64,
    )
    assert projected[0]["text_truncated"] is True

    response = archive_chat_window(
        "twitch", "small", offset=10.0, half=20.0, limit=1,
        max_response_bytes=2_048,
    )
    payload = json.loads(response.body)
    assert [row["video_id"] for row in payload["messages"]] == ["small"]
    assert "global_row_limit" in payload["truncation_reasons"]
    assert "db_text_projection_limit" not in payload["truncation_reasons"]


async def test_chat_group_honors_video_aliases_override():
    from routers.archive import archive_chat_window

    _seed_group()
    # The alias re-maps kick to a DIFFERENT canonical key — the group must
    # follow the override, so twitch is alone again.
    archive_db.set_alias("kick", "k1", "ck-other")
    resp = archive_chat_window("twitch", "t1", offset=0.0, half=0, limit=5000)
    assert resp["platforms"] == ["twitch"]
    assert all(m["platform"] == "twitch" for m in resp["messages"])


async def test_chat_group_orphan_video_is_single_member():
    from routers.archive import archive_chat_window

    _seed_group()
    archive_db.execute("DELETE FROM video_aliases")
    archive_db.execute("UPDATE videos SET canonical_key = NULL")
    resp = archive_chat_window("twitch", "t1", offset=0.0, half=0, limit=5000)
    assert resp["platforms"] == ["twitch"]
    assert all(m["platform"] == "twitch" for m in resp["messages"])


async def test_chat_group_unknown_offsets_segments_are_dropped():
    from routers.archive import archive_chat_window

    _seed_group()
    # Malformed / unknown-platform segments must not break the request; the
    # known kick segment still applies (kick resumes at 40 → 40,60 delivered
    # merged with twitch rows, sliced to the 3-row page).
    resp = archive_chat_window(
        "twitch", "t1", offset=0.0, half=0, limit=3,
        offsets="youtube:5,garbage,kick:40",
    )
    assert [m["offset_sec"] for m in resp["messages"]] == [10, 30, 40]


def test_chat_for_and_slice_keep_platform_and_video_id():
    _seed_group()
    rows = archive_db.chat_for("twitch", "t1")
    assert len(rows) == 3
    assert all(r["platform"] == "twitch" and r["video_id"] == "t1" for r in rows)
    slice_rows, total = archive_db.chat_slice_for("twitch", "t1", None)
    assert total == 3
    assert all(r["platform"] == "twitch" and r["video_id"] == "t1" for r in slice_rows)


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-p", "no:cacheprovider", "--tb=short"])
