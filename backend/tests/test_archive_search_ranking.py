"""Multi-word ranking tests: the all-tokens AND tier, the partial-match
flag, the prefix-expansion gate (present tokens must not flood tier 0),
and the multi-token relevance floor (partials must carry a discriminative
query token or they are dropped).

Regression: "vale da estranheza" used to return only vale*/valendo/valeu
noise at score 1.0 — the phrase was absent from the corpus and every word
starting with the 3-char phonetic fold 'val' was treated as a distance-0
equal match. FTS5's implicit multi-word AND semantics are now an explicit
tier (phrase > AND > OR), OR-only hits carry partial=True, and prefix
expansion only fires for tokens ABSENT from the corpus. Results order by
relevance (complete matches lead, score desc), and a partial that carries
none of the query's rarest tokens is dropped instead of demoted.

Run from backend/: python -m pytest tests/test_archive_search_ranking.py
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-ranking-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db as db  # noqa: E402


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    """Three videos with distinct match shapes for 'vale da estranheza':
    A = exact phrase (one row), C = both content words, separated, B = only
    'vale' forms (distractor that used to flood the top)."""
    db_path = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    for vid in ("vra", "vrb", "vrc"):
        db.upsert_video(
            {
                "platform": "youtube",
                "video_id": vid,
                "channel": "chan",
                "title": "t",
                "canonical_key": f"chan-{vid}",
            }
        )

    def add(video_id: str, text: str) -> None:
        db.insert_transcript(
            "youtube",
            video_id,
            [
                {
                    "seg_idx": 0,
                    "start_sec": 0.0,
                    "end_sec": 1.0,
                    "text": text,
                    "words": [],
                }
            ],
            lang="pt",
        )

    add("vra", "vale da estranheza aconteceu no fim")
    add("vrb", "valeu galera valendo demais hoje")
    add("vrc", "estranheza veio depois do vale")
    # Prime the search caches synchronously: the request path no longer
    # builds vocab/bigrams inline (cold searches serve exact tokens and
    # rebuild in background threads), but these tests assert the fuzzy
    # expansion and tier contracts that need a warm vocab.
    import time as _t

    for t in ("transcripts", "messages"):
        db._load_vocab_uncached(t, _t.monotonic())
    tables = ["transcripts", "messages"]
    db._load_bigrams(tables)  # cold -> kicks a background rebuild
    key = str(db._db_path()) + "|" + "|".join(tables)
    for _ in range(1000):
        with db._vocab_lock:
            if key in db._bigram_cache:
                break
        _t.sleep(0.005)
    return db


def test_phrase_then_and_then_partial(scratch):
    hits = db.search("vale da estranheza", limit=20)
    texts = [h.get("text", "").lower() for h in hits]
    # Exact-phrase row first, all-words row second; both are complete
    # matches (partial False) and lead the relevance-ordered results.
    assert texts[0].startswith("vale da estranheza")
    assert any("estranheza veio depois do vale" in t for t in texts)
    assert hits[0]["partial"] is False
    and_row = next(
        h for h in hits if "estranheza veio depois do vale" in h.get("text", "")
    )
    assert and_row["partial"] is False, "both query words present -> exact"
    # The expansion-only distractor ("valeu galera valendo" — the row holds
    # no real query token) is DROPPED by the multi-token relevance floor,
    # not demoted: partials must carry a discriminative query token.
    assert not any("valeu galera" in t for t in texts), (
        "expansion-only partial must not surface for a multi-token query"
    )


def test_missing_word_marks_all_partial(scratch):
    # "estranheza" present, "fantasma" absent -> every hit is a partial
    # match carrying the one discriminative token; the expansion-only
    # distractor is dropped, but closest matches still surface.
    hits = db.search("estranheza fantasma", limit=20)
    assert hits, "estranheza rows still surface as closest matches"
    assert all(h["partial"] for h in hits)
    texts = [h.get("text", "").lower() for h in hits]
    assert all("estranheza" in t for t in texts), (
        "only rows carrying the rare query token survive the floor"
    )


def test_single_word_never_partial(scratch):
    hits = db.search("valeu", limit=20)
    assert hits
    # The exact-token row leads and is not partial; fuzzy twins ("vale" is
    # a dist-1 twin of "valeu") are correctly flagged as partial matches.
    assert hits[0]["partial"] is False
    assert "valeu" in hits[0].get("text", "").lower()


def test_multi_token_floor_drops_common_token_noise(scratch):
    """A partial matching only the COMMON query token is single-token noise
    and is dropped; only partials carrying the rare token survive.

    Regression: 'vale da estranheza' flooded the literal-results page with
    2000 vale-only partials (corpus freq ~3106) while the real hits sat
    buried. BM25 separates the terms, but the relevance floor is what
    actually culls the vale-only rows for multi-word queries."""
    import time as _t

    for i in range(20):
        db.insert_transcript(
            "youtube", "cnoise",
            [{"seg_idx": i, "start_sec": float(i), "end_sec": float(i) + 1.0,
              "text": "vale a pena assistir de novo", "words": []}],
            lang="pt",
        )
    db.insert_transcript(
        "youtube", "crare",
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0,
          "text": "aquela estranheza aconteceu", "words": []}],
        lang="pt",
    )
    db._load_vocab_uncached("transcripts", _t.monotonic())
    hits = db.search("vale estranheza", limit=50)
    texts = [h.get("text", "").lower() for h in hits]
    assert any("estranheza aconteceu" in t for t in texts), (
        "rare-token partial survives the floor"
    )
    assert not any("a pena assistir" in t for t in texts), (
        "common-token-only partial must be dropped"
    )


def test_present_token_no_prefix_flood(scratch):
    # 'vale' EXISTS in the corpus vocab -> complete word: prefix forms are
    # DEMOTED to tier 1 (never distance 0), so they can't tie with the
    # exact token. Distance-1 typo tolerance still applies.
    terms = dict(db._expand_query("vale", ["transcripts"]))
    assert terms["vale"] == 0
    assert terms.get("valendo") == 1, "prefix form must not sit at tier 0"
    assert terms.get("valeu") == 1
    assert 0 not in {d for t, d in db._expand_query("vale", ["transcripts"]) if t != "vale"}


def test_absent_token_still_prefix_expands(scratch):
    # 'kata' is not in this corpus -> partial word -> prefix expansion
    # still reaches 'katarina' when the corpus has it.
    db.insert_transcript(
        "youtube",
        "vra",
        [
            {
                "seg_idx": 9,
                "start_sec": 9.0,
                "end_sec": 10.0,
                "text": "a Catarina feedou de novo",
                "words": [],
            }
        ],
        lang="pt",
    )
    # The new word is corpus-only until the vocab rebuild lands; prime it
    # synchronously (production reaches the same state ~1s after ingestion
    # via the background rebuild).
    import time as _t

    db._load_vocab_uncached("transcripts", _t.monotonic())
    terms = dict(db._expand_query("kata", ["transcripts"]))
    assert any(t == "catarina" for t in terms), "absent token keeps prefix reach"


def test_title_partial_flag(scratch):
    db.upsert_video(
        {
            "platform": "youtube",
            "video_id": "vrt1",
            "channel": "chan",
            "title": "VALE DA ESTRANHEZA - episódio 3",
            "canonical_key": "chan-vrt1",
        }
    )
    db.upsert_video(
        {
            "platform": "youtube",
            "video_id": "vrt2",
            "channel": "chan",
            "title": "CAMPEONATO DO BOGUR VALENDO 75 MIL DÓLARES",
            "canonical_key": "chan-vrt2",
        }
    )
    db.upsert_video(
        {
            "platform": "youtube",
            "video_id": "vrt3",
            "channel": "chan",
            "title": "FIZ O VALE TILT NO CHALLENGER",
            "canonical_key": "chan-vrt3",
        }
    )
    # Make 'vale' a corpus-common word (freq > _PREFIX_GATE_FREQ), as it is
    # in the real archive (~3106), so the title pass gates its substring
    # reach: 'vale' ⊂ 'valendo' must not surface the BOGUR title.
    db.insert_transcript(
        "youtube",
        "vrtv",
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0,
          "text": "vale " * 350, "words": []}],
        lang="pt",
    )
    import time as _t

    db._load_vocab_uncached("transcripts", _t.monotonic())
    hits = db.search("vale da estranheza", limit=20)
    title_hits = [h for h in hits if h["kind"] == "title"]
    assert title_hits, "titles pass still runs"
    exact = next(h for h in title_hits if "episódio" in h.get("text", ""))
    assert exact["partial"] is False
    # 'vale' ⊂ 'valendo' is a substring leak of a complete common word: the
    # BOGUR title drops out entirely instead of surfacing as partial.
    assert not any("BOGUR" in h.get("text", "").upper() for h in title_hits), (
        "present common token must not substring-match titles"
    )
    # A title that literally contains 'vale' still matches by equality and
    # is correctly flagged partial (1 of 2 query tokens).
    partial = next(h for h in title_hits if "VALE TILT" in h.get("text", "").upper())
    assert partial["partial"] is True


def test_and_tier_any_order(scratch):
    # Same row, reversed order: phrase fails (order), AND still matches.
    hits = db.search("estranheza vale", limit=20)
    row = next(h for h in hits if "estranheza veio depois do vale" in h.get("text", ""))
    assert row["partial"] is False, "all words present regardless of order"


# --- fuzzy admission gate (R4) -------------------------------------------

def test_fuzzy_gate_blocks_fold_only_neighbors(scratch):
    """'caralho' must not expand to 'cavalo'/'carrasco' — those are fold-
    near but raw-far (raw Damerau 3); the phonetic fold collapses distinct
    words and used to flood the tier-1 OR pattern with unrelated hits."""
    for vid, text in (
        ("fz1", "que cavalo bonito"),
        ("fz2", "o carrasco não perdoa"),
        ("fz3", "caralho que jogada"),
    ):
        db.insert_transcript(
            "youtube", vid,
            [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": text, "words": []}],
            lang="pt",
        )
    terms = dict(db._expand_query("caralho", ["transcripts"]))
    assert "cavalo" not in terms, "fold-only neighbor must not expand"
    assert "carrasco" not in terms, "fold-only neighbor must not expand"
    hits = db.search("caralho", limit=20)
    texts = [h.get("text", "").lower() for h in hits]
    assert any("caralho que jogada" in t for t in texts)
    assert not any("cavalo" in t for t in texts)
    assert not any("carrasco" in t for t in texts)


def test_fuzzy_gate_keeps_true_typos_and_prefix_stretch(scratch):
    """Raw-near variants still expand: 'estranheza'->'estranhesa' (raw 1)
    and 'caraio'->'cara' (raw 2 + shared 3-char prefix).

    The segments are REPEATED on purpose. _load_vocab_uncached keeps only the
    top _VOCAB_MAX_TOKENS terms by frequency (archive_db.py:6049, ORDER BY n
    DESC LIMIT 25000, with no tiebreaker). These modules share one session
    scratch DB, so a token seeded once competes with every word the rest of
    the suite inserted; at full-suite corpus size a count-1 token falls
    outside the retained vocabulary and _expand_query can never see it — the
    assertion then fails on a token the product never dropped, only ranked
    out of a truncated snapshot. Repeating the segments puts these tokens
    comfortably inside the cut, which is the precondition this test always
    silently assumed. The assertions themselves are unchanged.
    """
    reps = 80
    db.insert_transcript(
        "youtube", "ty1",
        [{"seg_idx": i, "start_sec": float(i), "end_sec": i + 1.0,
          "text": "aquela estranhesa de sempre, coisa estranha", "words": []}
         for i in range(reps)],
        lang="pt",
    )
    db.insert_transcript(
        "youtube", "ty2",
        [{"seg_idx": i, "start_sec": float(i), "end_sec": i + 1.0,
          "text": "cara que loucura carai", "words": []}
         for i in range(reps)],
        lang="pt",
    )
    # New corpus words need the rebuilt vocab (see absent-token test above).
    import time as _t

    db._load_vocab_uncached("transcripts", _t.monotonic())
    terms = dict(db._expand_query("estranheza", ["transcripts"]))
    assert terms.get("estranhesa") == 1, "raw dist-1 ASR variant kept"
    terms = dict(db._expand_query("caraio", ["transcripts"]))
    assert terms.get("carai") == 1, "raw dist-1 typo kept"
    # Raw dist-2 + shared 3-char prefix: 'estranheza'->'estranha' (same
    # word family, ASR variant) survives the admission gate.
    terms = dict(db._expand_query("estranheza", ["transcripts"]))
    assert terms.get("estranha") == 2, "raw dist-2 prefix stretch kept"


# --- title pass predicate -------------------------------------------------

def test_title_no_reverse_substring(scratch):
    """'caralho' must not match a title containing 'cara' or 'car': the old
    bidirectional-substring rule surfaced 'Pé na porta, I.A. na cara!' at
    score 1.0 above real fuzzy chat hits."""
    db.upsert_video({
        "platform": "youtube", "video_id": "tnoise", "channel": "chan",
        "title": "Pé na porta, I.A. na cara! | Gaveta", "canonical_key": "chan-tnoise",
    })
    db.upsert_video({
        "platform": "youtube", "video_id": "tgood", "channel": "chan",
        "title": "CARALHO O QUE ACONTECEU", "canonical_key": "chan-tgood",
    })
    hits = db.search("caralho", limit=20)
    title_hits = [h for h in hits if h["kind"] == "title"]
    texts = [h.get("text", "").lower() for h in title_hits]
    assert any("caralho o que aconteceu" in t for t in texts)
    assert not any("na cara" in t for t in texts), "reverse substring must not match"


def test_title_prefix_and_asr_variants(scratch):
    """Partial-word prefixes ('estranh' -> 'ESTRANHEZA') and dist-1 ASR
    variants ('estranheza' ~ 'estranhesa') still match titles."""
    db.upsert_video({
        "platform": "youtube", "video_id": "tp1", "channel": "chan",
        "title": "ESTRANHEZA TOTAL", "canonical_key": "chan-tp1",
    })
    db.upsert_video({
        "platform": "youtube", "video_id": "tp2", "channel": "chan",
        "title": "A ESTRANHESA DO DIA", "canonical_key": "chan-tp2",
    })
    for q in ("estranh", "estranheza"):
        hits = db.search(q, limit=20)
        title_texts = [h.get("text", "").lower() for h in hits if h["kind"] == "title"]
        assert any("estranheza total" in t for t in title_texts), q
        assert any("estranhesa do dia" in t for t in title_texts), q


def test_title_present_token_gated_from_substring_matches(scratch):
    """R2 mirror in the title pass: a COMPLETE, corpus-present token matches
    titles only by equality / _tok_eq — never by substring ('vale' must not
    reach "VALENDO" or "Cavaleiro"); an ABSENT partial token ("estranh")
    keeps its substring reach into longer words.

    Regression: 'vale da estranheza' surfaced "CAMPEONATO DO BOGUR VALENDO
    75 MIL DÓLARES" ('vale' ⊂ 'valendo') and "…de O Cavaleiro dos 7 Reinos…
    | Gaveta" ('vale' ⊂ 'cavaleiro' — a mid-word substring, not a prefix)
    as partial title hits."""
    db.upsert_video({
        "platform": "youtube", "video_id": "vg1", "channel": "chan",
        "title": "CAMPEONATO DO BOGUR VALENDO 75 MIL DÓLARES", "canonical_key": "chan-vg1",
    })
    db.upsert_video({
        "platform": "youtube", "video_id": "vg2", "channel": "chan",
        "title": "O carisma - sem spoilers - de O Cavaleiro dos 7 Reinos | Gaveta",
        "canonical_key": "chan-vg2",
    })
    db.upsert_video({
        "platform": "youtube", "video_id": "vg3", "channel": "chan",
        "title": "FIZ O VALE TILT NO CHALLENGER", "canonical_key": "chan-vg3",
    })
    db.upsert_video({
        "platform": "youtube", "video_id": "vg4", "channel": "chan",
        "title": "ESTRANHAMENTE FELIZ", "canonical_key": "chan-vg4",
    })
    # 'vale' becomes a common corpus word (freq > _PREFIX_GATE_FREQ), as in
    # the real archive (~3106); 'estranh' stays absent.
    db.insert_transcript(
        "youtube", "vgv",
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0,
          "text": "vale " * 350, "words": []}],
        lang="pt",
    )
    import time as _t

    db._load_vocab_uncached("transcripts", _t.monotonic())
    hits = db.search("vale da estranheza", limit=20)
    title_texts = [h.get("text", "").lower() for h in hits if h["kind"] == "title"]
    # 'vale' ⊂ 'valendo' (prefix) and 'vale' ⊂ 'cavaleiro' (mid-word) are
    # both substring leaks of a complete word — neither title surfaces.
    assert not any("valendo" in t or "cavaleiro" in t for t in title_texts), (
        "present common token must not substring-match titles"
    )
    # The title literally containing 'vale' still matches by equality.
    assert any("vale tilt" in t for t in title_texts), "exact-token title survives"
    # An absent partial token keeps substring reach.
    hits = db.search("estranh", limit=20)
    title_texts = [h.get("text", "").lower() for h in hits if h["kind"] == "title"]
    assert any("estranhamente feliz" in t for t in title_texts), (
        "absent partial token keeps substring reach"
    )


# --- search-first vocab reload -------------------------------------------

def test_vocab_stale_served_and_background_rebuild(scratch, monkeypatch):
    """A corpus growth must not block the next search with the 25k-row vocab
    rebuild: the stale vocab is served immediately and the rebuild lands in
    the background (generation bumps, cache updates).

    The gate is driven to 1 row here so the rebuild path itself stays
    covered: _VOCAB_REBUILD_MIN_GROWTH (5 000) is what keeps ordinary chat
    traffic from re-paying a rebuild on every search, and
    test_vocab_serves_stale_below_the_growth_gate pins that it holds."""
    import threading
    import time as _t

    monkeypatch.setattr(db, "_VOCAB_REBUILD_MIN_GROWTH", 1)
    before = dict(db._expand_query("vale", ["transcripts"]))
    # The cache keeps the content WATERMARK (MAX(rowid)), not COUNT(*): the
    # COUNT was 3 595 ms on the live messages table.
    cached_count = db._vocab_cache["transcripts"][3]
    db.insert_transcript(
        "youtube", "vw",
        [{"seg_idx": 99, "start_sec": 99.0, "end_sec": 100.0,
          "text": "zorknovo surgiu aqui", "words": []}],
        lang="pt",
    )
    # Hold the background rebuild hostage so the stale window is
    # deterministic: the count-mismatch lookup must serve the cached vocab
    # while the rebuild thread is blocked, then release and watch it land.
    gate = threading.Event()
    orig = db._load_vocab_uncached

    def gated(table, now):
        gate.wait(10)
        return orig(table, now)

    monkeypatch.setattr(db, "_load_vocab_uncached", gated)
    db._expand_query("vale", ["transcripts"])  # count mismatch observed here
    assert db._vocab_cache["transcripts"][3] == cached_count, "stale served, not rebuilt inline"
    n = db._table_watermark("transcripts")
    assert n > cached_count, "insert landed (watermark advanced)"
    gate.set()
    deadline = _t.monotonic() + 10.0
    while db._vocab_cache["transcripts"][3] != n and _t.monotonic() < deadline:
        _t.sleep(0.05)
    assert db._vocab_cache["transcripts"][3] == n, "background rebuild catches up"
    # The new word is reachable once the rebuilt vocab knows it.
    terms = dict(db._expand_query("zorknovo", ["transcripts"]))
    assert terms.get("zorknovo") == 0
    assert before  # sanity: the stale snapshot was non-empty


def test_vocab_serves_stale_below_the_growth_gate(scratch):
    """The other half of the contract: with the REAL gate, ordinary ingest
    must NOT re-pay the 25k-row vocab rebuild.

    Live capture writes a videos row every few seconds and chat lands
    continuously, so a rebuild-per-write meant a GROUP BY per search plus a
    generation bump that threw away every cached token expansion (measured
    2026-11-09: the messages COUNT alone was 3 595 ms, and the vocab walk was
    2.7 s of a 7.7 s query). The vocabulary is the top-25k terms BY
    FREQUENCY on a 5.8M-row table; a handful of new rows cannot reorder it."""
    import time as _t

    db._expand_query("vale", ["transcripts"])  # warm: builds the snapshot
    built_at = db._vocab_cache["transcripts"][3]
    db.insert_transcript(
        "youtube", "vgate",
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0,
          "text": "zorkgate apareceu uma vez", "words": []}],
        lang="pt",
    )
    grew = db._table_watermark("transcripts") - built_at
    assert 0 < grew < db._VOCAB_REBUILD_MIN_GROWTH, (
        f"one insert must sit under the gate (grew {grew}, gate {db._VOCAB_REBUILD_MIN_GROWTH})"
    )
    gen = db._vocab_generation.get(str(db._db_path()), 0)
    db._expand_query("vale", ["transcripts"])
    _t.sleep(0.3)  # a rebuild, if wrongly kicked, lands fast on this scratch DB
    assert db._vocab_cache["transcripts"][3] == built_at, (
        "growth below the gate must serve the snapshot, not rebuild it"
    )
    assert db._vocab_generation.get(str(db._db_path()), 0) == gen, (
        "no rebuild means no generation bump (which would drop every cached expansion)"
    )
