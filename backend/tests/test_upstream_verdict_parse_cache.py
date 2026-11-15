"""Content-keyed parse cache for the terminal-verdict map.

`upstream._load()` was re-reading AND `json.loads`-ing the whole file on every
call, and its two hot callers do it in a LOOP (warm leg: once per planned row;
coverage gate: once per saved row). This pins the two things that make the
cache safe: a HIT must return the same answer, and a CHANGED FILE must never
serve the stored one (the negative arm).
"""
from __future__ import annotations

import json
import os
import time

import pytest

from services.preview import upstream


@pytest.fixture()
def verdict_file(tmp_path, monkeypatch):
    path = tmp_path / "upstream_unavailable.json"
    monkeypatch.setattr(upstream, "_path", lambda: path)
    monkeypatch.setattr(upstream, "_PARSE_CACHE", {})
    return path


def _write(path, rows):
    path.write_text(json.dumps(rows), encoding="utf-8")


def test_hit_returns_the_same_answer_without_reparsing(verdict_file, monkeypatch):
    _write(verdict_file, {"kick_a": {"ts": time.time(), "reason": "gone"}})
    assert upstream.unavailable_reason("Kick", "a") == "gone"

    # A second read must NOT call json.loads again: the parse is content-keyed.
    calls = []
    real_loads = json.loads

    def counting(raw, *a, **k):
        calls.append(raw)
        return real_loads(raw, *a, **k)

    monkeypatch.setattr(upstream.json, "loads", counting)
    assert upstream.unavailable_reason("Kick", "a") == "gone"
    assert calls == [], "a content-identical file must not be re-parsed"


def test_changed_input_never_serves_the_stored_answer(verdict_file):
    """NEGATIVE ARM: the cache is keyed on content, not on a path or a TTL."""
    _write(verdict_file, {"kick_a": {"ts": time.time(), "reason": "gone"}})
    assert upstream.unavailable_reason("Kick", "a") == "gone"

    # Same key, different reason — the answer MUST change.
    _write(verdict_file, {"kick_a": {"ts": time.time(), "reason": "private"}})
    assert upstream.unavailable_reason("Kick", "a") == "private"

    # Row removed entirely — the answer MUST become "".
    _write(verdict_file, {"kick_b": {"ts": time.time(), "reason": "gone"}})
    assert upstream.unavailable_reason("Kick", "a") == ""
    assert upstream.unavailable_reason("Kick", "b") == "gone"

    # File deleted — the answer MUST become "".
    os.unlink(verdict_file)
    assert upstream.unavailable_reason("Kick", "b") == ""


def test_writers_do_not_mutate_the_shared_cached_map(verdict_file):
    _write(verdict_file, {})
    assert upstream.unavailable_reason("Kick", "a") == ""
    first = upstream._load()

    upstream.note_unavailable("Kick", "a", "gone")
    second = upstream._load()
    assert first is not second, "the write changed the content, so the parse changed"
    assert upstream.unavailable_reason("Kick", "a") == "gone"

    upstream.forget("Kick", "a")
    assert upstream.unavailable_reason("Kick", "a") == ""
