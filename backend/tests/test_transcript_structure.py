"""Structuring rules ported from Sotto - pure functions, no model, no GPU.

Sources: H:\\sotto\\worker\\models\\parakeet-redux-onnx-int4\\transcribe.py:132-149
(sentence segmentation) and H:\\sotto\\worker\\_prefix_audioflag.py:1785-1792
(the readable-line constants). See services/transcript_structure.py.
"""
from services import transcript_structure as ts


def _word(word, start, end):
    return {"word": word, "start": start, "end": end}


def test_sentence_ends_at_terminal_punctuation():
    words = [
        _word("First", 0.0, 0.4),
        _word("sentence.", 0.4, 1.0),
        _word("Second", 1.0, 1.4),
        _word("one?", 1.4, 2.0),
    ]
    segments = ts.sentence_segments(words)
    assert [s["text"] for s in segments] == ["First sentence.", "Second one?"]
    assert segments[0]["start"] == 0.0
    assert segments[0]["end"] == 1.0


def test_sentence_breaks_on_the_duration_cap():
    # 40 s of continuous speech with no terminal mark: the 30 s cap must split it.
    # Sotto's rule appends the word and THEN checks, so a segment may overrun the
    # cap by at most one word - asserting a hard 30 s would test a rule the
    # reference does not implement.
    words = [_word("word", i * 1.0, i * 1.0 + 0.9) for i in range(40)]
    segments = ts.sentence_segments(words, max_seconds=30.0)
    assert len(segments) >= 2
    for segment in segments:
        assert segment["end"] - segment["start"] <= 30.0 + 1.0


def test_paragraph_closes_on_the_eight_second_gap():
    segments = [
        {"text": "a.", "start": 0.0, "end": 1.0},
        {"text": "b.", "start": 3.0, "end": 4.0},    # 2 s gap: same paragraph
        {"text": "c.", "start": 20.0, "end": 21.0},  # 16 s gap: new paragraph
    ]
    paragraphs = ts.paragraphs(segments)
    assert len(paragraphs) == 2
    assert paragraphs[0]["text"] == "a. b."
    assert paragraphs[1]["text"] == "c."
    assert paragraphs[0]["segments"] == 2


def test_paragraph_gap_threshold_is_the_ported_constant():
    assert ts.PARAGRAPH_GAP_S == ts.LINE_GAP_S == 8.0
    assert ts.LINE_MAX_CHARS == 90
    assert ts.SEGMENT_SECONDS == 30.0


def test_caption_line_closes_at_the_character_cap():
    long_text = "x" * 60
    segments = [
        {"text": long_text + ".", "start": 0.0, "end": 1.0},
        {"text": long_text + "!", "start": 1.0, "end": 2.0},
    ]
    lines = ts.caption_lines(segments)
    # Each sentence already ends in a terminal mark, so each is its own line.
    assert len(lines) == 2
    segments_no_terminal = [
        {"text": long_text, "start": 0.0, "end": 1.0},
        {"text": long_text, "start": 1.0, "end": 2.0},
    ]
    assert len(ts.caption_lines(segments_no_terminal)) == 2   # 121 > 90


def test_split_clip_words_makes_times_absolute_and_keeps_the_tail_pad():
    words = [
        _word("Hello", 0.0, 0.5),
        _word("there.", 0.5, 1.0),
        _word("Again", 1.2, 1.7),
    ]
    rows = ts.split_clip_words(words, clip_start=100.0, clip_end=140.0, text="ignored")
    assert [r["text"] for r in rows] == ["Hello there.", "Again"]
    assert rows[0]["start_sec"] == 100.0
    assert rows[0]["end_sec"] == 101.0
    assert rows[1]["start_sec"] == 101.2
    # The final row keeps the historical +0.3 s tail pad and never passes clip_end.
    assert rows[1]["end_sec"] == 101.7 + 0.3
    for row in rows:
        assert row["end_sec"] <= 140.0
        assert all(isinstance(w["start"], float) for w in row["words"])


def test_split_clip_words_preserves_text_when_there_are_no_word_times():
    rows = ts.split_clip_words([], clip_start=5.0, clip_end=9.0, text="  no timings  ")
    assert len(rows) == 1
    assert rows[0]["text"] == "no timings"
    assert rows[0]["start_sec"] == 5.0 and rows[0]["end_sec"] == 9.0


def test_split_clip_words_is_deterministic():
    words = [_word("alpha", 0.0, 0.4), _word("beta.", 0.4, 0.9)]
    first = ts.split_clip_words(words, 0.0, 10.0)
    second = ts.split_clip_words(words, 0.0, 10.0)
    assert first == second
