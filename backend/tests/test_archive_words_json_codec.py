import json

import pytest

from services.archive_db import decode_transcript_words, encode_transcript_words


@pytest.mark.parametrize("limit", [-1, 0, 200_001])
def test_transcript_row_read_limits_reject_unbounded_sql_values(monkeypatch, limit):
    from services import archive_db

    def unexpected_query(*_args, **_kwargs):
        raise AssertionError("invalid transcript limits must fail before SQL")

    monkeypatch.setattr(archive_db, "query", unexpected_query)
    with pytest.raises(ValueError, match="transcript read limit"):
        archive_db.transcript_for("youtube", "limit-test", limit=limit)
    with pytest.raises(ValueError, match="transcript read limit"):
        archive_db.transcript_rows_after(0, limit)


def test_compressible_word_array_uses_versioned_compact_encoding():
    words = [{"word": "eco", "start": 1.0, "end": 1.25}] * 200

    encoded = encode_transcript_words(words)
    raw_json = json.dumps(words, ensure_ascii=False, separators=(",", ":"))

    assert encoded.startswith("zlib1:")
    assert len(encoded) < len(raw_json)
    assert decode_transcript_words(encoded) == words


def test_small_word_array_stays_plain_json_when_marker_would_grow_it():
    words = [{"word": "oi", "start": 0.0, "end": 0.4}]

    encoded = encode_transcript_words(words)

    assert encoded == json.dumps(words, ensure_ascii=False, separators=(",", ":"))
    assert decode_transcript_words(encoded) == words


def test_new_transcript_write_keeps_small_word_payload_compact(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "small-write.db"))
    archive_db.close_connections()
    try:
        archive_db.insert_transcript(
            "twitch",
            "__small-write__",
            [{
                "seg_idx": 0,
                "start_sec": 0.0,
                "end_sec": 0.4,
                "text": "hello",
                "words": [{"word": "hello", "start": 0.0, "end": 0.4}],
            }],
        )
        row = archive_db.query(
            "SELECT words_json FROM transcripts WHERE platform=? AND video_id=?",
            ("twitch", "__small-write__"),
        )[0]
        assert row["words_json"] == json.dumps(
            [{"word": "hello", "start": 0.0, "end": 0.4}],
            ensure_ascii=False, separators=(",", ":"),
        )
        assert decode_transcript_words(row["words_json"]) == [
            {"word": "hello", "start": 0.0, "end": 0.4}
        ]
    finally:
        archive_db.close_connections()


def test_omitted_words_json_default_stays_compact_empty_array(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-default.db"))
    archive_db.close_connections()
    try:
        archive_db.execute(
            "INSERT INTO transcripts "
            "(platform, video_id, seg_idx, start_sec, end_sec, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("youtube", "__words-default__", 0, 0.0, 1.0, "line"),
        )
        row = archive_db.query(
            "SELECT words_json FROM transcripts WHERE platform=? AND video_id=?",
            ("youtube", "__words-default__"),
        )[0]
        marker_trigger = archive_db.query(
            "SELECT count(*) AS n FROM sqlite_master "
            "WHERE type='trigger' AND name='transcripts_words_json_default_ai'"
        )[0]["n"]

        assert row["words_json"] == "[]"
        assert decode_transcript_words(row["words_json"]) == []
        assert marker_trigger == 0
    finally:
        archive_db.close_connections()


def test_decoder_accepts_legacy_raw_json():
    legacy = '[{"word":"oi","start":0.0,"end":0.4}]'

    assert decode_transcript_words(legacy) == [
        {"word": "oi", "start": 0.0, "end": 0.4}
    ]


def test_decoder_bounds_plain_json_and_treats_empty_blob_as_empty(monkeypatch):
    from services import archive_db

    assert decode_transcript_words("") == []
    assert decode_transcript_words(b"") == []
    assert decode_transcript_words("\x01") == []

    monkeypatch.setattr(archive_db, "_WORDS_JSON_MAX_DECODE_BYTES", 4)
    try:
        decode_transcript_words("[1,2]")
    except ValueError as exc:
        assert "decode limit" in str(exc)
    else:
        raise AssertionError("oversized plain JSON should be refused")


def test_words_migration_normalizes_empty_and_small_blob_values_to_text(
    tmp_path, monkeypatch
):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-storage-types.db"))
    archive_db.close_connections()
    video_id = "__words-storage-types__"
    small_json = '[{"word":"ok","start":0,"end":0.2}]'
    try:
        for index, words_json in enumerate((small_json.encode("utf-8"), "")):
            archive_db.execute(
                "INSERT INTO transcripts "
                "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("youtube", video_id, index, float(index), float(index + 1), f"line {index}", words_json),
            )

        result = archive_db.migrate_transcript_words_batch(row_limit=2)
        rows = archive_db.query(
            "SELECT words_json, typeof(words_json) AS storage_type "
            "FROM transcripts WHERE video_id=? ORDER BY seg_idx",
            (video_id,),
        )

        assert result["state"] == "complete", json.dumps(result, sort_keys=True)
        assert result["rewritten"] == 2
        assert result["payload_bytes_delta"] == -2
        assert [(row["words_json"], row["storage_type"]) for row in rows] == [
            (small_json, "text"),
            ("[]", "text"),
        ]
        assert decode_transcript_words(rows[0]["words_json"]) == json.loads(small_json)
        assert decode_transcript_words(rows[1]["words_json"]) == []
    finally:
        archive_db.close_connections()


def test_bounded_words_migration_resumes_and_compresses_only_profitable_values(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-migration.db"))
    archive_db.close_connections()
    video_id = "__words-migration-resume__"
    large_words = [{"word": "eco", "start": 1.0, "end": 1.25}] * 300
    small_words = [{"word": "oi", "start": 0.0, "end": 0.2}]
    small_json = json.dumps(small_words, separators=(",", ":"))
    values = [
        json.dumps(large_words, separators=(",", ":")),
        small_json,
        encode_transcript_words(large_words),
        "\x01" + small_json,
        json.dumps(large_words, separators=(",", ":")).encode("utf-8"),
    ]
    try:
        for index, words_json in enumerate(values):
            archive_db.execute(
                "INSERT INTO transcripts "
                "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("youtube", video_id, index, float(index), float(index + 1), f"line {index}", words_json),
            )

        first = archive_db.migrate_transcript_words_batch(row_limit=1, byte_budget=1024)
        second = archive_db.migrate_transcript_words_batch(row_limit=1, byte_budget=1024)
        third = archive_db.migrate_transcript_words_batch(row_limit=1, byte_budget=1024)
        fourth = archive_db.migrate_transcript_words_batch(row_limit=1, byte_budget=1024)
        fifth = archive_db.migrate_transcript_words_batch(row_limit=1, byte_budget=1024)

        assert all(result["state"] == "pending" for result in (first, second, third, fourth))
        assert fifth["state"] == "complete"
        assert [first["cursor"], second["cursor"], third["cursor"], fourth["cursor"], fifth["cursor"]] == [1, 2, 3, 4, 5]
        assert fifth["total_rows"] == 5
        assert fifth["total_rewritten"] == 3
        expected_delta = sum(
            len(value if isinstance(value, bytes) else value.encode("utf-8"))
            - len(encode_transcript_words(decode_transcript_words(value)))
            for value in (values[0], values[3], values[4])
        )
        assert fifth["total_payload_bytes_delta"] == expected_delta
        assert fifth["total_payload_bytes_saved"] == expected_delta
        rows = archive_db.query(
            "SELECT words_json FROM transcripts WHERE platform=? AND video_id=? ORDER BY id",
            ("youtube", video_id),
        )
        assert rows[0]["words_json"].startswith("zlib1:")
        assert rows[1]["words_json"] == values[1]
        assert rows[2]["words_json"] == values[2]
        assert rows[3]["words_json"] == small_json
        assert rows[4]["words_json"].startswith("zlib1:")
        assert all(row["words_json"].startswith("zlib1:") for row in (rows[0], rows[4]))
        assert decode_transcript_words(rows[0]["words_json"]) == large_words
        assert decode_transcript_words(rows[1]["words_json"]) == small_words
        assert decode_transcript_words(rows[4]["words_json"]) == large_words
    finally:
        archive_db.close_connections()


def test_small_legacy_migration_reports_signed_payload_delta(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "small-delta.db"))
    archive_db.close_connections()
    legacy = '[{"word":"ok","start":0,"end":0.2}]'
    try:
        archive_db.execute(
            "INSERT INTO transcripts "
            "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("twitch", "__small-delta__", 0, 0.0, 1.0, "line", legacy),
        )
        result = archive_db.migrate_transcript_words_batch(row_limit=1)
        expected_delta = 0

        assert result["state"] == "complete", result
        assert result["payload_bytes_delta"] == expected_delta
        assert result["total_payload_bytes_delta"] == expected_delta
        assert result["payload_bytes_saved"] == expected_delta
    finally:
        archive_db.close_connections()


def test_migration_removes_historical_raw_marker_without_reformatting(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "raw-marker.db"))
    archive_db.close_connections()
    legacy_json = '[{"word":"oi", "start":0,"end":0.4}]'
    marked = "\x01" + legacy_json
    try:
        archive_db.execute(
            "INSERT INTO transcripts "
            "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("twitch", "__old-marker__", 0, 0.0, 1.0, "line", marked),
        )
        result = archive_db.migrate_transcript_words_batch(row_limit=1)
        stored = archive_db.query(
            "SELECT words_json FROM transcripts WHERE video_id=?",
            ("__old-marker__",),
        )[0]["words_json"]

        assert result["state"] == "complete"
        assert result["rewritten"] == 1
        assert result["payload_bytes_delta"] == 1
        assert stored == legacy_json
        assert decode_transcript_words(stored) == json.loads(legacy_json)
    finally:
        archive_db.close_connections()


def test_words_migration_defers_next_row_after_first_row_exceeds_batch_budget(
    tmp_path, monkeypatch
):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-budget.db"))
    archive_db.close_connections()
    video_id = "__words-migration-budget__"
    large_words = [{"word": "a" * 24, "start": 0.0, "end": 0.2}] * 80
    legacy_large = json.dumps(large_words, separators=(",", ":"))
    legacy_small = '[{"word":"ok","start":0,"end":0.2}]'
    try:
        for index, words_json in enumerate((legacy_large, legacy_small)):
            archive_db.execute(
                "INSERT INTO transcripts "
                "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("youtube", video_id, index, float(index), float(index + 1), f"line {index}", words_json),
            )

        first = archive_db.migrate_transcript_words_batch(
            row_limit=2, byte_budget=1024
        )
        second = archive_db.migrate_transcript_words_batch(
            row_limit=2, byte_budget=1024
        )

        assert len(legacy_large.encode("utf-8")) > 1024
        assert first["state"] == "pending"
        assert first["cursor"] == 1
        assert first["total_rows"] == 1
        assert first["blocker_id"] is None
        assert second["state"] == "complete"
        assert second["cursor"] == 2
        assert second["total_rows"] == 2
        rows = archive_db.query(
            "SELECT words_json FROM transcripts WHERE platform=? AND video_id=? ORDER BY id",
            ("youtube", video_id),
        )
        assert rows[0]["words_json"].startswith("zlib1:")
        assert rows[1]["words_json"] == legacy_small
        assert decode_transcript_words(rows[1]["words_json"]) == json.loads(legacy_small)
        assert decode_transcript_words(rows[0]["words_json"]) == large_words
    finally:
        archive_db.close_connections()


def test_words_migration_blocks_on_invalid_legacy_row_and_can_resume(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-migration-block.db"))
    archive_db.close_connections()
    video_id = "__words-migration-block__"
    try:
        archive_db.execute(
            "INSERT INTO transcripts "
            "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("twitch", video_id, 0, 0.0, 1.0, "line", "not-json"),
        )
        archive_db.execute(
            "INSERT INTO transcripts "
            "(platform, video_id, seg_idx, start_sec, end_sec, text, words_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("twitch", video_id, 1, 1.0, 2.0, "later", '[{"word":"later"}]'),
        )
        blocked = archive_db.migrate_transcript_words_batch(row_limit=1)
        assert blocked["state"] == "blocked"
        assert blocked["cursor"] == 0
        assert blocked["blocker_id"] == 1
        later = archive_db.query(
            "SELECT words_json FROM transcripts WHERE platform=? AND video_id=? AND seg_idx=1",
            ("twitch", video_id),
        )[0]["words_json"]
        assert later == '[{"word":"later"}]'

        archive_db.execute(
            "UPDATE transcripts SET words_json=? WHERE platform=? AND video_id=?",
            ("zlib1:not-valid-base64", "twitch", video_id),
        )
        corrupt = archive_db.migrate_transcript_words_batch(row_limit=1)
        assert corrupt["state"] == "blocked"
        assert corrupt["cursor"] == 0
        assert corrupt["blocker_id"] == 1

        archive_db.execute(
            "UPDATE transcripts SET words_json=? WHERE platform=? AND video_id=?",
            ('[{"word":"fixed","start":0,"end":0.2}]', "twitch", video_id),
        )
        resumed = archive_db.migrate_transcript_words_batch(row_limit=1)
        assert resumed["state"] == "pending"
        assert resumed["cursor"] == 1
        finished = archive_db.migrate_transcript_words_batch(row_limit=1)
        assert finished["state"] == "complete"
        assert finished["cursor"] == 2
    finally:
        archive_db.close_connections()


def test_transcript_readers_skip_word_payload_unless_requested(tmp_path, monkeypatch):
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "words-reader.db"))
    archive_db.close_connections()
    video_id = "__words-json-reader-contract__"
    try:
        archive_db.insert_transcript(
            "twitch",
            video_id,
            [{
                "seg_idx": 0,
                "start_sec": 0.0,
                "end_sec": 1.0,
                "text": "palavra",
                "words": [{"word": "eco", "start": 0.0, "end": 0.2}] * 200,
            }],
        )
        row_id = archive_db.query(
            "SELECT MAX(id) AS id FROM transcripts WHERE platform = ? AND video_id = ?",
            ("twitch", video_id),
        )[0]["id"]
        ordinary = archive_db.transcript_for("twitch", video_id, raw=True)
        explicit = archive_db.transcript_for(
            "twitch", video_id, raw=True, include_words=True
        )
        after = archive_db.transcript_rows_after(int(row_id) - 1, 1)
        after_explicit = archive_db.transcript_rows_after(
            int(row_id) - 1, 1, include_words=True
        )

        assert "words_json" not in ordinary[0]
        assert "words_json" not in after[0]
        assert explicit[0]["words_json"].startswith("zlib1:")
        assert after_explicit[0]["words_json"].startswith("zlib1:")
        expected = [{"word": "eco", "start": 0.0, "end": 0.2}] * 200
        assert decode_transcript_words(explicit[0]["words_json"]) == expected
        assert decode_transcript_words(after_explicit[0]["words_json"]) == expected
    finally:
        archive_db.close_connections()
