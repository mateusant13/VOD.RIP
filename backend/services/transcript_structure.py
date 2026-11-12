"""Transcript structuring: words -> sentences -> paragraphs.

Ported from Sotto's transcription pipeline (owner decision 2026-10-27: "manda o
vodrip implementar essa melhora de transcricao igual o sotto faz"). The
behaviour and its numbers come from
``H:\\sotto\\worker\\models\\parakeet-redux-onnx-int4\\transcribe.py:132-149``
(sentence segmentation) and ``H:\\sotto\\worker\\_prefix_audioflag.py:1785-1792``
(the readable-line constants). They are reused by both engines in this app:

* :mod:`services.parakeet_onnx` - the ONNX int4 engine (Sotto's model);
* :mod:`services.archive_transcribe` - the sherpa-onnx engine, which already has
  word-level timestamps and used to emit ONE segment per VAD chunk (up to 60 s,
  several sentences glued together).

Why a separate module: the structuring is a pure function of word timings, so it
is testable without a GPU, without a model, and without touching the database.
An engine change must not be able to change where a sentence ends.

THE RULES (each cites its source, none invented here):

1. A sentence ends at a word whose text ends in ``.``, ``?`` or ``!``
   (transcribe.py:137), or when the sentence would run past ``max_seconds``
   (transcribe.py:32 - ``SEGMENT_SECONDS = 30``).
2. A paragraph closes when the silence before the next sentence is at least
   ``PARAGRAPH_GAP_S`` (Sotto's ``SENTENCE_GAP_S = 8.0``, measured on real speech
   there: within-burst gaps reached 2.8 s, the next band started at 11.2 s).
3. A caption LINE additionally closes at ``LINE_MAX_CHARS = 90`` (Sotto's
   on-screen cap). A paragraph in an archive is not a line on screen, so the
   character cap is NOT applied to paragraphs by default - it is a parameter.
"""

from __future__ import annotations

from typing import Iterable, Optional, Sequence

# transcribe.py:32
SEGMENT_SECONDS = 30.0
# _prefix_audioflag.py:1785-1789
PARAGRAPH_GAP_S = 8.0
LINE_GAP_S = PARAGRAPH_GAP_S
LINE_MAX_CHARS = 90
# _prefix_audioflag.py:1792
LINE_TERMINAL = ".!?\u2026"
SENTENCE_TERMINAL = (".", "?", "!")


def _ends_sentence(text: str) -> bool:
    stripped = text.rstrip()
    return bool(stripped) and stripped.endswith(SENTENCE_TERMINAL)


def sentence_segments(words: Sequence[dict],
                      max_seconds: float = SEGMENT_SECONDS) -> list[dict]:
    """Group word dicts into sentence segments.

    ``words`` carry absolute times (``start`` / ``end`` in seconds). The returned
    segments carry ``text``, ``start``, ``end`` and ``words`` - the words keep
    their absolute times, so a consumer can still address any word.
    """
    segments: list[dict] = []
    pending: list[dict] = []
    for word in words:
        pending.append(word)
        long_enough = word["end"] - pending[0]["start"] >= max_seconds
        if _ends_sentence(str(word.get("word", ""))) or long_enough:
            segments.append(_segment(pending))
            pending = []
    if pending:
        segments.append(_segment(pending))
    return segments


def _segment(words: Sequence[dict]) -> dict:
    return {
        "text": " ".join(str(w.get("word", "")) for w in words).strip(),
        "start": words[0]["start"],
        "end": words[-1]["end"],
        "words": list(words),
    }


def paragraphs(segments: Sequence[dict],
               gap_s: float = PARAGRAPH_GAP_S,
               max_chars: Optional[int] = None) -> list[dict]:
    """Group sentence segments into readable paragraphs.

    A paragraph closes when the gap before the next sentence is at least
    ``gap_s``, or - only when ``max_chars`` is given - when the next sentence
    would push it past that many characters.
    """
    out: list[dict] = []
    current: list[dict] = []

    def flush() -> None:
        nonlocal current
        if current:
            out.append({
                "text": " ".join(s["text"] for s in current),
                "start": current[0]["start"],
                "end": current[-1]["end"],
                "segments": len(current),
            })
            current = []

    for segment in segments:
        if current:
            gap = float(segment["start"]) - float(current[-1]["end"])
            if max_chars is not None:
                would_be = len(" ".join(s["text"] for s in current + [segment]))
                if would_be > max_chars:
                    flush()
            if gap >= gap_s:
                flush()
        current.append(segment)
    flush()
    return out


def caption_lines(segments: Sequence[dict],
                  gap_s: float = LINE_GAP_S,
                  max_chars: int = LINE_MAX_CHARS) -> list[str]:
    """Sotto's on-screen line form: terminal mark, ``gap_s``, or ``max_chars``."""
    lines: list[str] = []
    current: list[str] = []
    last_end: Optional[float] = None
    for segment in segments:
        text = str(segment.get("text", "")).strip()
        if not text:
            continue
        if current:
            gap = float(segment["start"]) - (last_end if last_end is not None
                                             else float(segment["start"]))
            joined = len(" ".join(current + [text]))
            if gap >= gap_s or joined > max_chars:
                lines.append(" ".join(current))
                current = []
        current.append(text)
        last_end = float(segment["end"])
        if text.rstrip().endswith(tuple(LINE_TERMINAL)):
            lines.append(" ".join(current))
            current = []
            last_end = None
    if current:
        lines.append(" ".join(current))
    return [line for line in lines if line]


def split_clip_words(words: Iterable[dict], clip_start: float, clip_end: float,
                     text: str = "", max_seconds: float = SEGMENT_SECONDS,
                     tail_pad: float = 0.3) -> list[dict]:
    """Turn one decoded clip's words into transcript rows (the DB shape).

    This is the seam :mod:`services.archive_transcribe` calls: it used to emit a
    single row per clip whose text was the whole clip. Words arrive with
    clip-RELATIVE times and are returned absolute; the LAST row keeps the
    historical ``+0.3 s`` tail pad and never passes ``clip_end``, so a transcript
    read back by the archive UI ends where it always did.

    A clip with no usable word timings degrades to the old one-row behaviour
    rather than dropping text.
    """
    absolute = []
    for word in words:
        absolute.append({
            **word,
            "start": round(float(word["start"]) + clip_start, 3),
            "end": round(float(word["end"]) + clip_start, 3),
        })
    if not absolute:
        body = (text or "").strip()
        if not body:
            return []
        return [{"start_sec": round(clip_start, 3),
                 "end_sec": round(clip_end, 3),
                 "text": body, "words": []}]

    segments = sentence_segments(absolute, max_seconds=max_seconds)
    last_word_end = absolute[-1]["end"]
    rows: list[dict] = []
    for index, segment in enumerate(segments):
        if not segment["text"]:
            continue
        end = segment["end"]
        if index == len(segments) - 1:
            end = min(clip_end, max(end, last_word_end) + tail_pad)
        rows.append({
            "start_sec": round(segment["start"], 3),
            "end_sec": round(end, 3),
            "text": segment["text"],
            "words": segment["words"],
        })
    if not rows:
        body = (text or "").strip()
        return ([{"start_sec": round(clip_start, 3),
                  "end_sec": round(min(clip_end, last_word_end + tail_pad), 3),
                  "text": body, "words": absolute}] if body else [])
    return rows
