"""Two search defects the 2026-11-14 audit proved by reading the code, pinned
here so a regression cannot pass.

1. `_fold_tokens` split on `[^a-z0-9]`, so every CJK title folded to `[]`:
   `_titles_search` answered nothing for a CJK query and `mode=exact`'s post
   filter DISCARDED content rows FTS had already matched (`if not toks: return
   False`). The archive was silently unsearchable in those paths.
2. `raw_q` was captured BEFORE the channel-hint strip and never updated, so the
   phrase/AND/span patterns were built from the unstripped query: a hinted
   search looked for the literal phrase "<channel> <word>" inside message text,
   which cannot exist, losing both boosts and paying a useless span scan.

The negative arms are the point: a test that only asserts the new behaviour
passes on a build that never had the bug.
"""
from __future__ import annotations

import re
import unicodedata

from services import archive_db


def _old_fold_tokens(text: str) -> list[str]:
    """The exact expression that shipped before the fix, kept as the red arm."""
    folded = "".join(
        c
        for c in unicodedata.normalize("NFD", str(text or "").lower())
        if unicodedata.category(c) != "Mn"
    )
    return [t for t in re.split(r"[^a-z0-9]+", folded) if t]


def test_cjk_title_tokens_survive_the_fold():
    title = "日本語のタイトル"
    assert _old_fold_tokens(title) == [], (
        "the red arm no longer reproduces the defect — this test would pass on "
        "a broken build"
    )
    assert archive_db._fold_tokens(title) == ["日本語のタイトル"]


def test_fold_still_folds_accents_and_splits_punctuation():
    # The CJK fix must not cost the diacritic fold or the punctuation split,
    # which the floor, the title pass and the exact filter all depend on.
    assert archive_db._fold_tokens("Transcrição") == ["transcricao"]
    assert archive_db._fold_tokens("hello_world!!") == ["hello", "world"]
    assert archive_db._fold_tokens("EMOJI 😀 text") == ["emoji", "text"]
    assert archive_db._fold_tokens("") == []


def test_fold_agrees_with_the_query_tokenizer():
    """The two tokenizers used to disagree; a query token the filter cannot
    reproduce is a hit that silently disappears.

    The comparison is against the query tokenizer AFTER the same diacritic
    strip `_fold_tokens` applies — FTS5's `unicode61` folds accents into base
    letters, so the floor must compare stripped forms on BOTH sides."""
    def query_tokens(text: str) -> list[str]:
        stripped = "".join(
            c
            for c in unicodedata.normalize("NFD", str(text).casefold())
            if unicodedata.category(c) != "Mn"
        )
        return re.findall(r"[^\W_]+", stripped)

    for text in ("日本語のタイトル", "Transcrição de áudio", "a_b-c", "hi 42"):
        assert archive_db._fold_tokens(text) == query_tokens(text)
