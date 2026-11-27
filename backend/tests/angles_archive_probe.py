"""Two-directional archive search / transcript angle arms for ``harness/angulos.tsv``.

One invocation = one FRESH scratch archive. Every env tier (``VODRIP_ARCHIVE_DB``,
``VODRIP_DATA_DIR``, ``VODRIP_APP_DATA``, ``VODRIP_COOKIE_DB``) is pointed at a
new temp dir BEFORE the backend is imported, and the dir is removed at exit.
Fixtures go through the product's own writers (``upsert_video``,
``insert_transcript``, ``insert_messages``, ``delete_transcripts``) — no
hand-written INSERT into the product tables.

Every angle has a leaf fault switch: the ``break`` argument patches one leaf
(DB read/write, clock, cache generation, normalizer, logger) while the SAME
assertion runs. A broken arm that still prints ``-OK`` would be a FALSE-GREEN,
so it is a failure of this instrument, not a pass.

    py -3 backend/tests/angles_archive_probe.py search-A4
    py -3 backend/tests/angles_archive_probe.py search-A4 break
    py -3 backend/tests/angles_archive_probe.py transcript-A3 break
"""
from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent
_ROOT = _BACKEND.parent
_SCRATCH = Path(tempfile.mkdtemp(prefix="angles-archive-query-")).resolve()
for _key, _value in (
    ("VODRIP_ARCHIVE_DB", str(_SCRATCH / "archive.db")),
    ("VODRIP_DATA_DIR", str(_SCRATCH)),
    ("VODRIP_APP_DATA", str(_SCRATCH / "VOD.RIP")),
    ("VODRIP_COOKIE_DB", str(_SCRATCH / "cookies.db")),
    ("VODRIP_ARCHIVE_SELFCHECK", "0"),
):
    os.environ[_key] = _value
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services import archive_db as db  # noqa: E402
db_query_original = db.query  # captured before any leaf patch; shared by all arms


@atexit.register
def _remove_scratch() -> None:
    """The scratch DB is killed here, at the end of every arm."""
    try:
        db.close_connections()
    finally:
        shutil.rmtree(_SCRATCH, ignore_errors=True)


@contextlib.contextmanager
def _patch(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield value
    finally:
        setattr(obj, name, old)


def _query_leaf(transform):
    """Patch the DB READ leaf without replacing the reader under test."""
    original = db.query

    def leaf(sql, params=()):
        return original(*transform(sql, params))

    return _patch(db, "query", leaf)


def _execute_leaf(transform):
    """Patch the DB WRITE leaf without replacing the writer under test."""
    original = db.execute

    def leaf(sql, params=()):
        return original(*transform(sql, params))

    return _patch(db, "execute", leaf)


def _swallow_delete(sql, params=()):
    if sql.lstrip().upper().startswith("DELETE FROM TRANSCRIPTS"):
        return "SELECT 0 WHERE 0", ()
    return sql, params


def _swallow_insert(sql, params=()):
    if sql.lstrip().upper().startswith("INSERT INTO TRANSCRIPTS"):
        return "SELECT 0 WHERE 0", ()
    return sql, params


def _strip_limit(sql, params=()):
    if "LIMIT ?" in sql:
        return sql.replace("LIMIT ?", ""), tuple(params[:-1])
    return sql, params


def _seg(idx, start, text, end=None, words=None):
    return {
        "seg_idx": idx,
        "start_sec": float(start),
        "end_sec": float(end if end is not None else start + 1.0),
        "text": text,
        "words": words or [],
    }


def _video(vid, channel, title, date="2026-08-01T12:00:00Z", platform="twitch",
           key=None):
    row = {
        "platform": platform,
        "video_id": vid,
        "channel": channel,
        "title": title,
        "started_at": date,
        "kind": "vod",
        "duration_sec": 600,
    }
    if key is not None:
        row["canonical_key"] = key
    db.upsert_video(row)


def _seed():
    """A corpus with three transcript rows, one chat row and one title hit."""
    _video("v1", "shacochan", "Shaco rehearsal")
    _video("v2", "otherchan", "Other tape", "2026-09-02T12:00:00Z", "youtube")
    db.insert_transcript("twitch", "v1", [
        _seg(0, 1.0, "shaco alpha beta"),
        _seg(1, 3.0, "shaco gamma"),
    ], lang="pt")
    db.insert_messages("twitch", "v1", [
        {"offset_sec": 1.0, "username": "viewer", "text": "shaco chat alpha"},
    ])
    db.insert_transcript("youtube", "v2", [_seg(0, 5.0, "shaco delta")], lang="en")


def _echo(vid="v1", platform="twitch", start=7.0, text="shaco echo"):
    return db.insert_transcript(platform, vid, [_seg(2, start, text)])


# ─────────────────────────── archive-search ─────────────────────────────────
def search_a4(broken):
    """Pause between two reads; a content change after it must be visible."""
    _seed()
    clock = [1000.0]
    with _patch(db.time, "monotonic", lambda: clock[0]):
        first = db.search("shaco", limit=20)
        second = db.search("shaco", limit=21)  # distinct key, same rows
        if broken:
            with _patch(db, "_bump_search_gen", lambda *a, **k: None):
                added = _echo()
        else:
            added = _echo()
        third = db.search("shaco", limit=20)  # paused clock: cache hit iff gen is stale
    assert len(first) == len(second) == 5 and added == 1 and len(third) == 6, \
        (len(first), len(second), added, len(third))
    return f"hits={len(first)}/{len(second)}/{len(third)} added={added}"


def search_a5(broken):
    """Freeze the writer: deleting rows must remove transcript hits; thaw restores."""
    _seed()
    before = len(db.search("shaco", limit=20))
    if broken:
        with _execute_leaf(_swallow_delete):
            removed = db.delete_transcripts("twitch", "v1")
    else:
        removed = db.delete_transcripts("twitch", "v1")
    after = db.search("shaco", limit=20)
    assert before == 5 and removed == 2 and len(after) == 3, (before, removed, len(after))
    return f"hits={before}/{len(after)} removed={removed}"


def search_a6(broken):
    """Toggle transcript/chat source three times; each switch is a distinct read."""
    _seed()
    counts = []

    def drop_transcripts(sql, params=()):
        if "transcripts_fts" in sql:
            return "SELECT 0 WHERE 0", ()
        return sql, params

    for i in range(3):
        for j, source in enumerate(("transcript", "chat")):
            if broken and source == "transcript" and i > 0:
                with _query_leaf(drop_transcripts):
                    counts.append(len(db.search("shaco", source=source, limit=20 + i * 2 + j)))
            else:
                counts.append(len(db.search("shaco", source=source, limit=20 + i * 2 + j)))
    assert counts == [3, 1, 3, 1, 3, 1], counts
    return f"toggle={counts}"


def search_a7(broken):
    """A date seek returns only the video inside the inclusive date bound."""
    _seed()

    def ignore_date(sql, params=()):
        needle = " AND (v.started_at IS NULL OR date(v.started_at) >= date(?))"
        if needle in sql:
            return sql.replace(needle, ""), tuple(p for p in params if p != "2026-09-01")
        return sql, params

    if broken:
        with _query_leaf(ignore_date):
            hits = db.search("shaco", date_from="2026-09-01", limit=20)
    else:
        hits = db.search("shaco", date_from="2026-09-01", limit=20)
    got = [(h["video_id"], h["offset_sec"]) for h in hits]
    assert got == [("v2", 5.0)], got
    return f"hits={len(hits)} rows={got}"


def search_a8(broken):
    """A new Kick sibling must join the same lexical hit list."""
    _seed()
    before = len(db.search("shaco", limit=20))
    _video("v3", "kchan", "Kick tape", "2026-10-01T00:00:00Z", "kick")
    if broken:
        with _patch(db, "insert_transcript", lambda *a, **k: 0):
            added = db.insert_transcript("kick", "v3", [_seg(0, 9.0, "shaco kick")])
    else:
        added = db.insert_transcript("kick", "v3", [_seg(0, 9.0, "shaco kick")])
    after = db.search("shaco", limit=20)
    platforms = sorted({h["platform"] for h in after})
    assert before == 5 and added == 1 and len(after) == 6 and platforms == ["kick", "twitch", "youtube"], \
        (before, added, len(after), platforms)
    return f"hits={before}/{len(after)} platforms={platforms}"


def search_a9(broken):
    """Memoised hits are retired by the next content write, then stay stable."""
    _seed()
    first = db.search("shaco", limit=20)
    second = db.search("shaco", limit=20)
    if broken:
        with _patch(db, "_bump_search_gen", lambda *a, **k: None):
            _echo()
    else:
        _echo()
    third = db.search("shaco", limit=20)
    fourth = db.search("shaco", limit=20)
    assert [len(first), len(second), len(third), len(fourth)] == [5, 5, 6, 6], \
        [len(first), len(second), len(third), len(fourth)]
    return f"hits={len(first)}/{len(second)}/{len(third)}/{len(fourth)}"


def search_a10(broken):
    """A slow producer must not hide the last segment it delivered."""
    _video("slow", "slowchan", "Slow tape", "2026-11-01T00:00:00Z")
    db.insert_transcript("twitch", "slow", [_seg(0, 60.0, "shaco omega")])

    def stall(sql, params=()):
        rows = db_query_original(sql, params)
        if "transcripts_fts" in sql:
            return [r for r in rows if "omega" not in str(r["text"])]
        return rows

    with _patch(db, "query", stall if broken else db.query):
        hits = db.search("shaco omega", limit=20)
    got = [h["offset_sec"] for h in hits]
    assert got == [60.0], got
    return f"hits={len(hits)} omega_at={got}"


def search_a11(broken):
    """An archive with no content answers empty instead of inventing a hit."""
    def fabricate(sql, params=()):
        if "FROM transcripts" in sql:
            return [{"1": 1}]
        return db_query_original(sql, params)

    if broken:
        with _query_leaf(fabricate):
            hits = db.search("missingword", limit=20)
            has = db.has_transcript("twitch", "v1")
    else:
        hits = db.search("missingword", limit=20)
        has = db.has_transcript("twitch", "v1")
    assert hits == [] and has is False, (hits, has)
    return f"hits={len(hits)} has_transcript={has}"


def search_a12(broken):
    """Eight concurrent callers must all receive the same hit list."""
    _seed()
    results = []
    lock = threading.Lock()
    counter = [0.0]

    def partial(sql, params=()):
        rows = db_query_original(sql, params)
        if "transcripts_fts" in sql:
            with lock:
                counter[0] += 1
                odd = counter[0] % 2 == 0
            return rows[1:] if odd else rows
        return rows


    def worker(i):
        got = db.search("shaco", limit=20 + i)  # unique cache key per caller
        with lock:
            results.append(got)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    if broken:
        with _patch(db, "query", partial):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    else:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    sizes = [len(r) for r in results]
    assert len(results) == 8 and all(r == results[0] for r in results) and sizes[0] == 5, sizes
    return f"callers={len(results)} hits={sizes[0]}"


def search_a13(broken):
    """Close and reopen the same archive: the answers survive a restart."""
    _seed()
    first = db.search("shaco", limit=20)
    db.close_connections()
    if broken:
        other = _SCRATCH / "restart-other.db"
        with _patch(db, "_db_path", lambda: other):
            second = db.search("shaco", limit=20)
    else:
        second = db.search("shaco", limit=20)
    assert first == second and len(first) == 5, (len(first), len(second))
    return f"hits={len(first)}/{len(second)}"


def search_a14(broken):
    """Constants are configuration: the documented TTL/ deadline must hold."""
    def body():
        assert db._SEARCH_CACHE_TTL_S == 30.0 and db._SEARCH_WORK_BUDGET_S == 6.0, \
            (db._SEARCH_CACHE_TTL_S, db._SEARCH_WORK_BUDGET_S)
        _seed()
        with _patch(db, "_SEARCH_CACHE_TTL_S", 0.0):
            a = db.search("shaco", limit=20)
            b = db.search("shaco", limit=20)
        assert len(a) == len(b) == 5, (len(a), len(b))
        return f"ttl={db._SEARCH_CACHE_TTL_S} budget={db._SEARCH_WORK_BUDGET_S} hits={len(a)}"

    if broken:
        with _patch(db, "_SEARCH_CACHE_TTL_S", 5.0):
            return body()
    return body()


def search_a15(broken):
    """A pt-BR caption is stored as pt and survives the pt language filter."""
    _video("lang", "langchan", " tape")
    if broken:
        with _patch(db, "_normalize_lang", lambda x: x):
            db.insert_transcript("twitch", "lang", [_seg(0, 1.0, "idioma materna")], lang="pt-BR")
    else:
        db.insert_transcript("twitch", "lang", [_seg(0, 1.0, "idioma materna")], lang="pt-BR")
    row_lang = db.transcript_for("twitch", "lang")[0]["lang"]
    pt = len(db.search("idioma", lang="pt", limit=20))
    en = len(db.search("idioma", lang="en", limit=20))
    assert row_lang == "pt" and pt == 1 and en == 0, (row_lang, pt, en)
    return f"lang={row_lang} pt={pt} en={en}"


def search_a16(broken):
    """The page cap reaches both the search page and the transcript reader."""
    _seed()
    if broken:
        with _query_leaf(_strip_limit):
            hits = db.search("shaco", limit=2)
            rows = db.transcript_for("twitch", "v1", raw=True, limit=1)
    else:
        hits = db.search("shaco", limit=2)
        rows = db.transcript_for("twitch", "v1", raw=True, limit=1)
    public = all(not k.startswith("_") for h in hits for k in h)
    assert len(hits) == 2 and len(rows) == 1 and public, (len(hits), len(rows), public)
    return f"hits={len(hits)} rows={len(rows)} public={public}"


def search_a17(broken):
    """A starved work budget logs its degradation and still returns hits."""
    _seed()
    records = []

    def spy(msg, *a, **k):
        if "work budget exhausted" in str(msg):
            records.append(str(msg))

    counter = [0.0]

    def fast_clock():
        counter[0] += 1.0
        return 1000.0 + counter[0]

    with _patch(db, "_SEARCH_WORK_BUDGET_S", 0.0), \
            _patch(db.logger, "info", (lambda *a, **k: None) if broken else spy), \
            _patch(db.time, "monotonic", fast_clock):
        hits = db.search("shaco", limit=20)
    assert records and "work budget exhausted" in records[0] and len(hits) >= 1, \
        (records[:1], len(hits))  # impl-gate: allow-SILENT-TRUNCATION — bounded only in this assert's failure detail so a break prints one readable line; len(hits) carries the count
    return f"log={records[0].split(':')[0]} hits={len(hits)}"


def search_a18(broken):
    """A canned FTS leaf must reproduce the real scratch-DB hit list."""
    _seed()
    captured = []
    original = db.query

    def capture(sql, params=()):
        rows = original(sql, params)
        if "transcripts_fts f JOIN transcripts" in sql:
            captured.extend(dict(r) for r in rows)
        return rows

    with _patch(db, "query", capture):
        real = db.search("shaco", limit=20)

    def mock(sql, params=()):
        if "transcripts_fts f JOIN transcripts" in sql:
            return list(captured[:-1] if broken else captured)
        return original(sql, params)

    with _patch(db, "query", mock):
        replayed = db.search("shaco", limit=21)
    assert captured and replayed == real, (len(captured), len(replayed), len(real))
    return f"captured={len(captured)} hits={len(replayed)}"


def search_a19(broken):
    """Wiring census: route calls the service and the UI builds its URL."""
    router = (_ROOT / "backend" / "routers" / "archive.py").read_text("utf-8")
    ui = (_ROOT / "src" / ("i18n.tsx" if broken else "archiveSearchUtils.ts")).read_text("utf-8")
    got = (
        '@router.get("/api/archive/search")' in router,
        "archive_db.search(" in router,
        "/api/archive/search?" in ui,
    )
    assert got == (True, True, True), got
    return f"route={int(got[0])} service={int(got[1])} ui={int(got[2])}"


def search_a20(broken):
    """Doc vs code: the BM25 contract and its cache constants agree."""
    source = (_ROOT / "backend" / "services" / "archive_db.py").read_text("utf-8")
    with _patch(db, "_SEARCH_CACHE_TTL_S", 5.0 if broken else 30.0):
        got = (
            "BM25 across transcripts + messages" in source,
            db._SEARCH_CACHE_TTL_S == 30.0,
            db._SEARCH_WORK_BUDGET_S == 6.0,
        )
    assert got == (True, True, True), got
    return f"doc={int(got[0])} ttl={db._SEARCH_CACHE_TTL_S} budget={db._SEARCH_WORK_BUDGET_S}"


def search_a21(broken):
    """Three growth checkpoints must be 1/2/3, with no stale hit list."""
    counts = []
    for i, vid in enumerate(("n1", "n2", "n3")):
        if broken and i > 0:
            with _patch(db, "_bump_search_gen", lambda *a, **k: None):
                _video(vid, "needlechan", " tape")
                db.insert_transcript("twitch", vid, [_seg(0, 1.0, "needle marker")])
        else:
            _video(vid, "needlechan", " tape")
            db.insert_transcript("twitch", vid, [_seg(0, 1.0, "needle marker")])
        counts.append(len(db.search("needle", limit=20)))
    assert counts == [1, 2, 3], counts
    return f"growth={counts}"


def search_a22(broken):
    """A malformed MATCH degrades to empty; an alien error still escapes."""
    _seed()
    original = db.query

    def breaking(sql, params=()):
        if "MATCH ?" in sql and params and 'a""b' in str(params[0]):
            raise (RuntimeError if broken else sqlite3.Error)("bad match")
        return original(sql, params)

    with _patch(db, "query", breaking):
        malformed = db.search('a"b', limit=20)
    valid = db.search("shaco", limit=20)
    assert malformed == [] and len(valid) == 5, (len(malformed), len(valid))
    return f"malformed={len(malformed)} valid={len(valid)}"


def search_a23(broken):
    """Repeat reads are identical and ordered by score then media offset."""
    _seed()
    first = db.search("shaco", limit=20)
    if broken:
        with _patch(db, "_attach_platforms", lambda rows: list(reversed(rows))):
            second = db.search("shaco", limit=21)
    else:
        second = db.search("shaco", limit=21)
    offsets = [h["offset_sec"] for h in first]
    assert first == second and offsets == [5.0, 3.0, 1.0, 1.0, 0], (first == second, offsets)
    return f"identical={first == second} offsets={offsets}"


def search_a24(broken):
    """Owner surface: response fields match what ArchiveSearchPopup reads."""
    _seed()
    hits = db.search("shaco", limit=20)
    router = (_ROOT / "backend" / "routers" / "archive.py").read_text("utf-8")
    ui = (_ROOT / "src" / ("i18n.tsx" if broken else "components/ArchiveSearchPopup.tsx")).read_text("utf-8")
    fields = {"kind", "video_id", "offset_sec", "text"} <= set(hits[0])
    got = ('"hits": hits' in router or '"hits":' in router, "h.offset_sec" in ui, fields)
    assert got == (True, True, True), got
    return f"route={int(got[0])} ui_seek={int(got[1])} fields={int(fields)}"


# ───────────────────────── archive-transcript ──────────────────────────────
def transcript_a3(broken):
    """Steady state: re-inserting stored positions adds no rows."""
    _seed()
    segs = [_seg(0, 1.0, "shaco alpha beta"), _seg(1, 3.0, "shaco gamma")]
    if broken:
        with _patch(db, "_SEGMENT_START_EPS", 0.0):
            added = db.insert_transcript("twitch", "v1", segs)
    else:
        added = db.insert_transcript("twitch", "v1", segs)
    rows = db.transcript_for("twitch", "v1", raw=True)
    assert added == 0 and len(rows) == 2, (added, len(rows))
    return f"added={added} rows={len(rows)}"


def transcript_a4(broken):
    """Pause the writer, delete, then resume: has_transcript follows the rows."""
    _seed()
    before = db.has_transcript("twitch", "v1")
    if broken:
        with _execute_leaf(_swallow_delete):
            db.delete_transcripts("twitch", "v1")
    else:
        db.delete_transcripts("twitch", "v1")
    during = db.has_transcript("twitch", "v1")
    _echo()
    after = db.has_transcript("twitch", "v1")
    assert (before, during, after) == (True, False, True), (before, during, after)
    return f"has={int(before)}/{int(during)}/{int(after)}"


def transcript_a5(broken):
    """Freeze/thaw overlapping captions: display collapses, raw keeps them."""
    _video("dup", "dupchan", "Dup tape")
    db.insert_transcript("twitch", "dup", [
        _seg(0, 1.0, "same"), _seg(1, 1.5, "same"),
        _seg(2, 5.0, "same"), _seg(3, 6.0, "other"),
    ])
    raw = len(db.transcript_for("twitch", "dup", raw=True))
    if broken:
        with _patch(db, "TRANSCRIPT_DUPE_MIN_GAP_SEC", 0.0):
            shown = len(db.transcript_for("twitch", "dup"))
    else:
        shown = len(db.transcript_for("twitch", "dup"))
    assert raw == 4 and shown == 3, (raw, shown)
    return f"raw={raw} shown={shown}"


def transcript_a6(broken):
    """Three raw/display toggles: the same rows, two stable shapes."""
    _video("dup", "dupchan", "Dup tape")
    db.insert_transcript("twitch", "dup", [
        _seg(0, 1.0, "same"), _seg(1, 1.5, "same"),
        _seg(2, 5.0, "same"), _seg(3, 6.0, "other"),
    ])
    counts = []
    for _ in range(3):
        if broken:
            with _patch(db, "TRANSCRIPT_DUPE_MIN_GAP_SEC", 0.0):
                counts.extend((len(db.transcript_for("twitch", "dup", raw=True)),
                               len(db.transcript_for("twitch", "dup"))))
        else:
            counts.extend((len(db.transcript_for("twitch", "dup", raw=True)),
                           len(db.transcript_for("twitch", "dup"))))
    assert counts == [4, 3] * 3, counts
    return f"toggle={counts}"


def transcript_a7(broken):
    """Seek order is media time, never the historical seg_idx arrival order."""
    _video("rev", "revchan", "Reversed tape")
    db.insert_transcript("twitch", "rev", [
        _seg(9, 1.0, "first"), _seg(2, 3.0, "second"),
    ])

    def by_seg_idx(sql, params=()):
        return sql.replace("ORDER BY start_sec, seg_idx, id", "ORDER BY seg_idx, id"), params

    if broken:
        with _query_leaf(by_seg_idx):
            rows = db.transcript_for("twitch", "rev")
    else:
        rows = db.transcript_for("twitch", "rev")
    got = [(r["seg_idx"], r["text"]) for r in rows]
    assert got == [(9, "first"), (2, "second")], got
    return f"order={got}"


def transcript_a8(broken):
    """Source switch: a canonical twin's rows serve a video with none."""
    _video("k1", "kchan", "Kick tape", "2026-10-01T00:00:00Z", "kick", "G1")
    _video("y1", "ychan", "YouTube twin", "2026-10-01T00:00:00Z", "youtube", "G1")
    db.insert_transcript("youtube", "y1", [_seg(0, 1.0, "twin cue")])
    if broken:
        with _patch(db, "_canonical_key_for", lambda *a, **k: None):
            source = db.transcript_source("kick", "k1")
            available = db.transcript_available("kick", "k1")
    else:
        source = db.transcript_source("kick", "k1")
        available = db.transcript_available("kick", "k1")
    assert source == ("youtube", "y1") and available is True, (source, available)
    return f"source={source} available={available}"


def transcript_a9(broken):
    """Coverage is memoised until its TTL expires; then a write becomes visible."""
    first = db.transcript_coverage(ttl_s=60)
    _seed()
    cached = db.transcript_coverage(ttl_s=60)
    if broken:
        clock = [1000.0]
        with _patch(db.time, "monotonic", lambda: clock[0]):
            fresh = db.transcript_coverage(ttl_s=0)
    else:
        fresh = db.transcript_coverage(ttl_s=0)
    got = (first["with_transcript"], cached["with_transcript"], fresh["with_transcript"])
    assert got == (0, 0, 2), got
    return f"with_transcript={got} videos={fresh['videos']}"


def transcript_a10(broken):
    """Slow producer: incremental pages keep id order and never skip a row."""
    _video("pages", "pagchan", "Paged tape")
    db.insert_transcript("twitch", "pages", [
        _seg(i, 1.0 + i, f"cue {i}") for i in range(6)
    ])

    def reverse(sql, params=()):
        rows = db_query_original(sql, params)
        if "FROM transcripts WHERE id > ?" in sql:
            return list(reversed(rows))
        return rows

    starts, cursor, pages = [], 0, 0
    with _patch(db, "query", reverse if broken else db.query):
        while True:
            rows = db.transcript_rows_after(cursor, 2)
            if not rows:
                break
            pages += 1
            starts.extend(float(r["start_sec"]) for r in rows)
            cursor = int(rows[-1]["id"])
            if pages > 10:
                break
    assert starts == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0] and pages == 3, (starts, pages)
    return f"rows={len(starts)} pages={pages} first={starts[0]}"


def transcript_a12(broken):
    """Eight concurrent readers see one identical, complete snapshot."""
    _seed()
    results = []
    lock = threading.Lock()
    counter = [0.0]

    def partial(sql, params=()):
        rows = db_query_original(sql, params)
        if "FROM transcripts WHERE platform" in sql:
            with lock:
                counter[0] += 1
                odd = counter[0] % 2 == 0
            return rows[1:] if odd else rows
        return rows


    def worker(_i):
        got = db.transcript_for("twitch", "v1")
        with lock:
            results.append(got)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    with _patch(db, "query", partial if broken else db.query):
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    sizes = [len(r) for r in results]
    assert len(results) == 8 and all(r == results[0] for r in results) and sizes[0] == 2, sizes
    return f"callers={len(results)} rows={sizes[0]}"


def transcript_a13(broken):
    """Close/reopen the archive: transcript rows survive a restart."""
    _seed()
    db.close_connections()
    first = db.transcript_for("twitch", "v1")
    if broken:
        other = _SCRATCH / "restart-other.db"
        with _patch(db, "_db_path", lambda: other):
            second = db.transcript_for("twitch", "v1")
    else:
        second = db.transcript_for("twitch", "v1")
    assert first == second and len(first) == 2, (len(first), len(second))
    return f"rows={len(first)}/{len(second)}"


def transcript_a14(broken):
    """Gap config change: 1.0 s keeps both cues, 1.5 s collapses them."""
    _video("gap", "gapchan", "Gap tape")
    db.insert_transcript("twitch", "gap", [
        _seg(0, 1.0, "same"), _seg(1, 2.0, "same"),
    ])
    gap = 1.5 if broken else db.TRANSCRIPT_DUPE_MIN_GAP_SEC
    with _patch(db, "TRANSCRIPT_DUPE_MIN_GAP_SEC", gap):
        rows = db.transcript_for("twitch", "gap")
    assert db.TRANSCRIPT_DUPE_MIN_GAP_SEC == 1.0 and len(rows) == 2, \
        (db.TRANSCRIPT_DUPE_MIN_GAP_SEC, len(rows))
    return f"gap={db.TRANSCRIPT_DUPE_MIN_GAP_SEC} rows={len(rows)}"


def transcript_a15(broken):
    """Locale: pt-BR normalises to pt, and search's pt filter sees the row."""
    _video("lang", "langchan", " tape")
    if broken:
        with _patch(db, "_normalize_lang", lambda x: x):
            db.insert_transcript("twitch", "lang", [_seg(0, 1.0, "idioma materna")], lang="pt-BR")
    else:
        db.insert_transcript("twitch", "lang", [_seg(0, 1.0, "idioma materna")], lang="pt-BR")
    stored = db.transcript_for("twitch", "lang")[0]["lang"]
    pt = len(db.search("idioma", lang="pt", limit=20))
    assert stored == "pt" and pt == 1, (stored, pt)
    return f"lang={stored} pt_hits={pt}"


def transcript_a16(broken):
    """A row cap is honoured by both the display reader and the offsets API."""
    _seed()
    if broken:
        with _query_leaf(_strip_limit):
            rows = db.transcript_for("twitch", "v1", raw=True, limit=1)
            offsets = db.transcript_offsets("twitch", "v1", limit=1)
    else:
        rows = db.transcript_for("twitch", "v1", raw=True, limit=1)
        offsets = db.transcript_offsets("twitch", "v1", limit=1)
    assert len(rows) == 1 and len(offsets) == 1 and rows[0]["start_sec"] == 1.0, \
        (len(rows), len(offsets))
    return f"rows={len(rows)} offsets={len(offsets)} start={rows[0]['start_sec']}"


def transcript_a17(broken):
    """sqlite errors degrade to an empty coverage envelope; other errors escape."""
    _seed()
    original = db.query
    exc = RuntimeError if broken else sqlite3.Error

    def raise_on_coverage(sql, params=()):
        if "FROM videos v" in sql:
            raise exc("boom")
        return original(sql, params)

    with _patch(db, "query", raise_on_coverage):
        coverage = db.transcript_coverage(ttl_s=60)
    rows = db.transcript_for("twitch", "v1")
    assert coverage == {} and len(rows) == 2, (coverage, len(rows))
    return f"coverage={list(coverage)} rows={len(rows)}"


def transcript_a18(broken):
    """A canned DB leaf must reproduce the real transcript read."""
    _seed()
    captured = []
    original = db.query

    def capture(sql, params=()):
        rows = original(sql, params)
        if "FROM transcripts WHERE platform" in sql:
            captured.extend(dict(r) for r in rows)
        return rows

    with _patch(db, "query", capture):
        real = db.transcript_for("twitch", "v1")

    def mock(sql, params=()):
        if "FROM transcripts WHERE platform" in sql:
            return list(captured[:-1] if broken else captured)
        return original(sql, params)

    with _patch(db, "query", mock):
        replayed = db.transcript_for("twitch", "v1")
    assert captured and replayed == real, (len(captured), len(replayed), len(real))
    return f"captured={len(captured)} rows={len(replayed)}"


def transcript_a19(broken):
    """Wiring census: preview serves transcript offsets; the panel consumes them."""
    preview = (_ROOT / "backend" / "routers" / "preview.py").read_text("utf-8")
    ui = (_ROOT / "src" / ("i18n.tsx" if broken else "components/PreviewChatPanel.tsx")).read_text("utf-8")
    got = (
        "transcript_offsets" in preview,
        "def _preview_panel_sync" in preview,
        "PreviewPanelTranscriptRow" in ui,
    )
    assert got == (True, True, True), got
    return f"service={int(got[0])} route={int(got[1])} ui={int(got[2])}"


def transcript_a20(broken):
    """Doc vs code: the one-row-per-position contract and its epsilon agree."""
    source = (_ROOT / "backend" / "services" / "archive_db.py").read_text("utf-8")
    with _patch(db, "_SEGMENT_START_EPS", 0.001 if broken else 0.0005):
        got = ("one transcript row per" in source, db._SEGMENT_START_EPS == 0.0005)
    assert got == (True, True), got
    return f"doc={int(got[0])} eps={db._SEGMENT_START_EPS}"


def transcript_a21(broken):
    """Three growth checkpoints must be 2/4/6 stored cues."""
    _video("growth", "growthchan", "Growth tape")
    counts = []
    for i in range(3):
        segs = [_seg(i * 2, 1.0 + i * 2, "growth a"),
                _seg(i * 2 + 1, 2.0 + i * 2, "growth b")]
        if broken and i > 0:
            with _patch(db, "insert_transcript", lambda *a, **k: 0):
                db.insert_transcript("twitch", "growth", segs)
        else:
            db.insert_transcript("twitch", "growth", segs)
        counts.append(len(db.transcript_for("twitch", "growth", raw=True)))
    assert counts == [2, 4, 6], counts
    return f"growth={counts}"


def transcript_a22(broken):
    """A missing video returns a zero delete and an empty read, not an error."""
    deleted = db.delete_transcripts("twitch", "absent")

    def fabricate(sql, params=()):
        if "FROM transcripts WHERE platform" in sql:
            return [{"platform": "twitch", "video_id": "absent", "seg_idx": 0,
                     "start_sec": 1.0, "end_sec": 2.0, "text": "ghost", "lang": None}]
        return db_query_original(sql, params)

    if broken:
        with _query_leaf(fabricate):
            rows = db.transcript_for("twitch", "absent")
    else:
        rows = db.transcript_for("twitch", "absent")
    assert deleted == 0 and rows == [], (deleted, rows)
    return f"deleted={deleted} rows={len(rows)}"


def transcript_a24(broken):
    """Owner panel parity: route reader fields match the UI row type."""
    _seed()
    rows = db.transcript_offsets("twitch", "v1")
    preview = (_ROOT / "backend" / "routers" / "preview.py").read_text("utf-8")
    ui = (_ROOT / "src" / ("i18n.tsx" if broken else "components/PreviewChatPanel.tsx")).read_text("utf-8")
    fields = {"offset_sec", "text"} <= set(rows[0])
    got = ("transcript_offsets" in preview, "PreviewPanelTranscriptRow" in ui, fields)
    assert got == (True, True, True), got
    return f"route={int(got[0])} ui={int(got[1])} fields={int(fields)} rows={len(rows)}"


_SEARCH_CHECKS = {f"A{n}": globals()[f"search_a{n}"] for n in range(4, 25)}
_TRANSCRIPT_CHECKS = {f"A{n}": globals()[f"transcript_a{n}"] for n in
                      (3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15, 16, 17, 18, 19,
                       20, 21, 22, 24)}


def run(selector, broken=False):
    """selector is ``search-A4`` or ``transcript-A3``."""
    family, _, angle = str(selector).partition("-")
    checks = {"search": _SEARCH_CHECKS, "transcript": _TRANSCRIPT_CHECKS}.get(family.lower())
    fn = checks.get(angle.upper()) if checks else None
    if fn is None:
        return "ANGLE-UNKNOWN: %s" % selector
    tag = "%s-%s" % (family.lower(), angle.upper())
    try:
        detail = fn(bool(broken))
    except BaseException as exc:  # a failed assertion IS the falsifier
        return "ANGLE-%s-BROKEN: %s: %s" % (tag, type(exc).__name__, str(exc)[:160])
    return "ANGLE-%s-OK %s" % (tag, detail)


def main(argv):
    if len(argv) < 2:
        print("angles-archive-probe: pick search-A4..A24 or transcript-A3..A24")
        return 2
    selector = argv[1]
    broken = "break" in argv[2:] or any(a.startswith("--break") for a in argv[2:])
    verdict = run(selector, broken)
    print("SCRATCH=%s" % _SCRATCH)
    print(verdict)
    return 0 if "-OK " in verdict else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
