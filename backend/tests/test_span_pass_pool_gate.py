"""The cross-segment span pass must refuse a candidate pool it cannot pay for.

MEASURED 2026-11-15 on the live archive (8 270 336 transcripts) through
`/api/archive/search?mode=exact`, one row per point:

    pool   54 348  ->  210 ms, produced hits   ('virada do segundo tempo')
    pool  196 822  ->  8.47 s tottime, 71.8 s cumulative, ZERO hits
                       ('virada do segundo tempo que nunca aparece assim')

The 196 822-row case ran the Python split loop 770 714 times to recover a
phrase that never occurs split across two segments. So the gate is a pool-size
ceiling, not a longer timeout. These arms pin both directions: over the cap the
pass returns [] WITHOUT fetching a row, and under the cap it still runs and
still finds the split phrase.
"""

from __future__ import annotations

import sqlite3

import pytest

from services import archive_db

# A split phrase: segment 0 ends "vale da", segment 1 starts "estranheza" —
# the exact shape the pass exists to recover.
SPLIT_QUERY = "vale da estranheza"
# A sentence of common words: every long token appears in a huge slice of the
# corpus on its own, so the OR prefilter admits far more than the pass can
# justify. This is the measured 196 822-row / 71.8 s failure.
COMMON_QUERY = "virada do segundo tempo que nunca aparece assim"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A real SQLite FTS5 archive with ONE split phrase plus filler.

    Real index, real `_phrase_span_rows` — the gate reads the index's own
    COUNT, so a stubbed search would prove nothing.
    """
    db_path = tmp_path / "archive.db"
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.executescript(archive_db.SCHEMA)
    with con:
        for vid, title in (("v-split", "split demo"), ("v-filler", "filler")):
            con.execute(
                "INSERT INTO videos (platform, video_id, channel, title, kind,"
                " created_at, updated_at) VALUES ('twitch',?,'tester',?,'vod',"
                " '2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                (vid, title),
            )

        def seg(vid: str, idx: int, text: str) -> None:
            con.execute(
                "INSERT INTO transcripts (platform, video_id, seg_idx, start_sec,"
                " end_sec, text) VALUES ('twitch',?,?,?,?,?)",
                (vid, idx, idx * 10.0, (idx + 1) * 10.0, text),
            )

        # the split: phrase prefix ends seg 0, remainder starts seg 1
        seg("v-split", 0, "aquela coisa vale da")
        seg("v-split", 1, "estranheza total hoje")
        # filler holding each COMMON_QUERY token in its own row
        for i, word in enumerate(
            ("virada", "segundo", "tempo", "nunca", "aparece", "assim")
        ):
            seg("v-filler", i, f"fala sobre {word} e mais nada")
        # External-content FTS5 (content='transcripts') keeps its index in sync
        # through triggers that production's _init_schema creates, NOT the
        # SCHEMA text this fixture executes — so seed rows land in the content
        # table while the index stays empty and MATCH answers 0. An explicit
        # rebuild is what makes the fixture's index match its rows.
        con.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('rebuild')")
    con.commit()
    con.close()

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    archive_db._DB_PATH_MEMO = None
    yield
    archive_db._DB_PATH_MEMO = None


def _kw(**over):
    base = dict(
        platforms=[], video_id=None, channel=None, kinds=[],
        date_from=None, date_to=None, lang=None,
    )
    base.update(over)
    return base


def test_under_the_cap_the_split_phrase_is_still_found(db):
    """POSITIVE ARM: the real reason the pass exists must keep working."""
    hits = archive_db._phrase_span_rows(SPLIT_QUERY.split(), 10, exact=True, **_kw())
    assert hits, "the phrase split across two adjacent segments must still be found"
    texts = " ".join(h["text"] for h in hits).lower()
    assert "vale da" in texts or "estranheza" in texts


def test_over_the_cap_the_pass_returns_empty_without_fetching(db, monkeypatch):
    """NEGATIVE ARM: an unpayable pool must cost one COUNT, not 71.8 s."""
    monkeypatch.setattr(archive_db, "_SPAN_MAX_POOL", 1)
    sql_seen: list[str] = []
    real_query = archive_db.query

    def spy(sql, params=()):
        sql_seen.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(archive_db, "query", spy)
    hits = archive_db._phrase_span_rows(COMMON_QUERY.split(), 10, exact=True, **_kw())
    assert hits == [], "over-cap pool must skip the pass, not scan it"
    # The gate fires AFTER the COUNT probe and BEFORE the row fetch. The count
    # must be the statement that ran (a row fetch would be the 71.8 s scan).
    assert sql_seen, "the gate must probe the pool, not guess"
    assert "count(*)" in sql_seen[0].lower(), sql_seen[0][:120]


def test_a_cheap_pool_is_not_refused(db):
    """The gate must not block the pool size that MEASURED cheap and productive."""
    assert archive_db._SPAN_MAX_POOL > 54348
    hits = archive_db._phrase_span_rows(
        ["virada", "segundo", "tempo"], 10, exact=True, **_kw()
    )
    assert isinstance(hits, list)


def test_the_cap_sits_between_the_two_measured_pools():
    """A silent re-tune changes the cost of every exact search — pin the number.

    Below the cheap pool it would block the feature; above the pathological
    pool it would save nothing.
    """
    assert archive_db._SPAN_MAX_POOL == 60000
    assert 54348 < archive_db._SPAN_MAX_POOL < 196822
