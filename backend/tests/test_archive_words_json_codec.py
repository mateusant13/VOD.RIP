import json

from services.archive_db import decode_transcript_words, encode_transcript_words


def test_compressible_word_array_uses_versioned_compact_encoding():
    words = [{"word": "eco", "start": 1.0, "end": 1.25}] * 200

    encoded = encode_transcript_words(words)
    raw_json = json.dumps(words, ensure_ascii=False, separators=(",", ":"))

    assert encoded.startswith("zlib1:")
    assert len(encoded) < len(raw_json)
    assert decode_transcript_words(encoded) == words


def test_decoder_accepts_legacy_raw_json():
    legacy = '[{"word":"oi","start":0.0,"end":0.4}]'

    assert decode_transcript_words(legacy) == [
        {"word": "oi", "start": 0.0, "end": 0.4}
    ]


def test_transcript_readers_skip_word_payload_unless_requested():
    from services import archive_db

    video_id = "__words-json-reader-contract__"
    archive_db.execute(
        "DELETE FROM transcripts WHERE platform = ? AND video_id = ?",
        ("twitch", video_id),
    )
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

    try:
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
        archive_db.execute(
            "DELETE FROM transcripts WHERE platform = ? AND video_id = ?",
            ("twitch", video_id),
        )
