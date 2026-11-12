"""WS-3: per-channel language detection — migration + aggregation, real-data E2E.

Runs against a COPY of the real %APPDATA% archive.db (29,167 titiltei pt
transcript rows) plus synthesized srdogg(en)/gaveta(pt) transcript evidence:
  * migration: videos.channel_language exists on fresh AND pre-existing DBs,
  * aggregation: titiltei -> pt (transcript tally), srdogg -> en, gaveta -> pt,
  * precedence: per-channel override (1.0) > transcript tally,
  * on_transcribe_done throttle + persist_platform_clue stamping,
  * WS-4 defensive read: channel_original_languages None without the column,
    consensus 0.95 when the column exists,
  * archive search hits carry channel_language.

Run directly (isolated process — env must precede the archive_db import):
    python tests/test_channel_language.py
Under pytest it needs a real-DB copy too (same env guard).
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import shutil
import sys
import tempfile

def _wants_real_archive_copy() -> bool:
    name = pathlib.Path(__file__).name
    if any(pathlib.Path(str(a).replace(chr(92), "/")).name == name for a in sys.argv):
        return True
    joined = " ".join(sys.argv)
    if " -m real" in f" {joined}" or joined.endswith("-m real"):
        return True
    return os.environ.get("VODRIP_REAL_DB_TESTS", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


_TMP = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-ws3-lang-"))
# WHICH archive.db IS THE REAL ONE. This used to be %APPDATA%\VOD.RIP\archive.db
# alone; since the data disk moved, that path is a 24 KB STUB left behind by the
# migration while the archive the app actually serves is the one on the data
# disk (H:\VOD.RIP-data\archive.db, 12.2 GB measured 2026-11-09). The old
# constant made three "real-data" tests here fail against an empty copy
# (`language: None`, `set()`). Pick the candidate that actually holds rows:
# the explicit override first, then the data-dir locations, then appdata, and
# never a file too small to be an archive.
def _real_archive_candidates() -> list[pathlib.Path]:
    out: list[pathlib.Path] = []
    for key in ("VODRIP_ARCHIVE_DB",):
        val = os.environ.get(key, "").strip()
        if val:
            out.append(pathlib.Path(val))
    for key in ("VODRIP_DATA_DIR", "VODRIP_APP_DATA"):
        val = os.environ.get(key, "").strip()
        if val:
            out.append(pathlib.Path(val) / "archive.db")
    try:
        import json

        settings = (
            pathlib.Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "settings.json"
        )
        if settings.exists():
            data_dir = str(
                (json.loads(settings.read_text(encoding="utf-8")) or {}).get("data_dir")
                or ""
            ).strip()
            if data_dir:
                out.append(pathlib.Path(data_dir) / "archive.db")
    except Exception:  # noqa: BLE001 - a settings read must not break collection
        pass
    out.append(pathlib.Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "archive.db")
    return out


_MIN_ARCHIVE_BYTES = 1_000_000  # a migrated-away stub is 24 KB; any real archive is GBs


def _pick_real_archive() -> pathlib.Path:
    best: pathlib.Path | None = None
    for cand in _real_archive_candidates():
        try:
            if cand.exists() and cand.stat().st_size >= _MIN_ARCHIVE_BYTES:
                if best is None or cand.stat().st_size > best.stat().st_size:
                    best = cand
        except OSError:
            continue
    return best or (pathlib.Path(os.environ.get("APPDATA", "")) / "VOD.RIP" / "archive.db")


_REAL_DB = _pick_real_archive()
_DB_COPY = _TMP / "archive.db"
_COPY_TABLES = ("videos", "transcripts", "channel_snapshots")
# A SAMPLE, NOT A CENSUS. The real archive moved to the data disk and grew to
# 12.2 GB; one channel alone is 1 249 videos / 1 028 925 transcript rows
# (measured 2026-11-09), which is 272 MB and ~50 s of I/O to copy per test
# session. These tests assert a language DISTRIBUTION (pt wins, source is the
# tally, confidence >= 0.65), so the newest 400 videos of the channel carry the
# same evidence at a quarter of the cost. Nothing here counts rows.
_COPY_MAX_VIDEOS = 400


def _bounded_copy(src: pathlib.Path, dst: pathlib.Path, channel: str) -> bool:
    """Copy ONE channel's rows — and only the three tables these tests read.

    A `shutil.copy2` of the real file is no longer acceptable: the archive moved
    to the data disk and is 12.2 GB (measured 2026-11-09), so the "copy" this
    test used to perform read the whole volume — on the box the owner is typing
    against — to produce 29 167 rows. These tests only touch one channel (the
    others are synthesized), so the copy carries exactly that.

    The SCHEMA is not copied wholesale: the archive carries FTS5 virtual tables,
    and re-creating `messages_fts` in the target makes SQLite build its shadow
    tables, which then collide with the rows copied afterwards (`fts5: error
    creating shadow table messages_fts_data: table ... already exists`). Only
    the tables these tests read are created, from their own `CREATE` text.

    Returns False when the source has no such channel: nothing real to copy, and
    the caller falls back to an empty DB (the "real" tests then say so).
    """
    import sqlite3

    # THE TARGET SCHEMA IS THE APP'S OWN. A hand-copied `sqlite_master` produced
    # a file that answered `PRAGMA quick_check: ok` and then raised "database
    # disk image is malformed" on the first big UPDATE through the app's
    # connection — the archive's live schema carries migrations and index forms
    # that a naive copy reproduces subtly differently. `SCHEMA` is the same text
    # every real open runs, so the copy cannot differ from what the app expects.
    try:
        from services import archive_db as _schema_src
    except Exception:  # noqa: BLE001 - collection-time import must not explode
        return False
    dst_conn = sqlite3.connect(str(dst), uri=True)
    # The SOURCE is the live archive of a running app: a read that lands in a
    # writer's window raises "database is locked" instead of waiting. 5 s is far
    # above the app's own write bursts (a channel upsert commits in ms).
    dst_conn.execute("PRAGMA busy_timeout = 5000")
    src_conn = None
    copied = 0
    try:
        try:
            dst_conn.execute(
                "ATTACH DATABASE ? AS src", (f"file:{src.as_posix()}?mode=ro",)
            )
        except sqlite3.Error:
            return False
        try:
            n_videos = dst_conn.execute(
                "SELECT count(*) FROM src.videos WHERE lower(channel) = lower(?)",
                (channel,),
            ).fetchone()[0]
        except sqlite3.Error:
            return False
        if not n_videos:
            return False
        dst_conn.executescript(_schema_src.SCHEMA)
        for table in _COPY_TABLES:
            try:
                src_cols = [
                    r[1] for r in dst_conn.execute(f"PRAGMA src.table_info({table})")
                ]
                dst_cols = {
                    r[1] for r in dst_conn.execute(f"PRAGMA main.table_info({table})")
                }
            except sqlite3.Error:
                continue
            # The live archive can be AHEAD of `SCHEMA` (a migration added a
            # column at runtime: `videos.duration_string` measured 2026-11-09).
            # Copy the intersection; the app's own migrations re-add the rest.
            cols = [c for c in src_cols if c in dst_cols]
            if not cols:
                continue
            if "channel" in cols:
                where, args = "lower(channel) = lower(?)", (channel,)
            elif "video_id" in cols:
                where, args = (
                    "video_id IN (SELECT video_id FROM videos"
                    " WHERE lower(channel) = lower(?))",
                    (channel,),
                )
            elif table == "channel_snapshots":
                where, args = "1 = 1", ()  # one row per channel, no channel column
            else:
                continue
            limit = (
                f" ORDER BY started_at DESC LIMIT {_COPY_MAX_VIDEOS}"
                if table == "videos"
                else ""
            )
            try:
                cur = dst_conn.execute(
                    f"INSERT INTO {table} ({','.join(cols)})"
                    f" SELECT {','.join(cols)} FROM src.{table} WHERE {where}{limit}",
                    args,
                )
                copied += cur.rowcount or 0
            except sqlite3.Error:
                continue
        dst_conn.commit()
        # FTS5 EXTERNAL-CONTENT TABLES MUST BE REBUILT, not copied. `transcripts`
        # carries `transcripts_fts` (content='transcripts', content_rowid='id');
        # its shadow index is empty while the content table has rows, and the
        # FIRST UPDATE through the app then raises "database disk image is
        # malformed" from inside FTS5 — measured 2026-11-09 on exactly this
        # fixture, with `PRAGMA integrity_check` answering ok.
        for (name,) in dst_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE"
            " '%USING fts5%' AND sql LIKE '%content=%'"
        ).fetchall():
            try:
                dst_conn.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")
            except sqlite3.Error:
                continue
        dst_conn.commit()
        # A SCHEMA-ONLY FILE IS NOT A COPY. Every per-table insert above swallows
        # its own `sqlite3.Error`, so the honest verdict is the row count, not
        # "no exception was raised": with zero rows the fixture must fall back to
        # an empty DB and let the tests skip loudly, never pass on an archive
        # that has no data in it.
        return copied > 1
    finally:
        try:
            dst_conn.execute("DETACH DATABASE src")
        except sqlite3.Error:
            pass
        dst_conn.close()
        if src_conn is not None:
            src_conn.close()


_WANT_REAL_COPY = _REAL_DB.exists() and _wants_real_archive_copy()
_DB_COPY.touch()  # the fixture fills it: the schema must be the APP's own

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytestmark = pytest.mark.real


@pytest.fixture(scope="module", autouse=True)
def _point_env_at_copy() -> None:
    """Env must be set at TEST time, not collection: pytest imports every
    module before running any test, and later-collected modules overwrite
    module-level env writes — the copy would be lost and tests would bind a
    foreign scratch DB (order-dependent failure in the full suite)."""
    prev = {k: os.environ.get(k) for k in ("VODRIP_ARCHIVE_DB", "VODRIP_APP_DATA")}
    # BUILD THE COPY HERE, not at collection: `_bounded_copy` creates the target
    # from `archive_db.SCHEMA`, and archive_db must not be imported before the
    # env is pointed at the scratch dir (module-level env writes are overwritten
    # by later-collected modules).
    if _WANT_REAL_COPY and _DB_COPY.stat().st_size <= 0:
        try:
            _bounded_copy(_REAL_DB, _DB_COPY, "titiltei")
        except Exception:  # noqa: BLE001 - a fixture failure is a test failure, not a crash
            pass
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB_COPY)
    os.environ["VODRIP_APP_DATA"] = str(_TMP)
    yield
    for k, v in prev.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

from services import archive_db  # noqa: E402
from services.channel_language import (  # noqa: E402
    aggregate_channel_language,
    normalize_language,
    on_transcribe_done,
    persist_aggregated,
    persist_platform_clue,
    run_aggregation,
)

_db = archive_db


def _fresh_db() -> str:
    """A brand-new empty archive DB (fresh-schema migration check).

    archive_db re-binds its connection when VODRIP_ARCHIVE_DB changes, so the
    env is restored to the copy afterwards — the rest of the suite must keep
    hitting the real-data copy."""
    p = str(_TMP / f"fresh-{len(os.listdir(_TMP))}.db")
    os.environ["VODRIP_ARCHIVE_DB"] = p
    import sqlite3

    con = sqlite3.connect(p)
    con.executescript(archive_db.SCHEMA)
    for fn in (archive_db._ensure_channel_language_column, archive_db._ensure_lang_column):
        fn(con)
    con.commit()
    cols = {r[1] for r in con.execute("PRAGMA table_info(videos)")}
    assert "channel_language" in cols, "fresh DB must gain videos.channel_language"
    con.close()
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB_COPY)
    return p


def _synthesize_channel_transcripts(platform: str, channel: str, lang: str, segments: int = 40) -> None:
    """Insert realistic per-segment transcript rows for one channel's video."""
    vid = f"syn-{channel}-{lang}"
    _db.upsert_channel_video({
        "platform": platform, "video_id": vid, "channel": channel,
        "title": f"synthetic {channel}", "kind": "vod",
        "started_at": "2026-01-01T00:00:00+00:00",
    })
    _db.insert_transcript(
        platform, vid,
        [{"seg_idx": i, "start_sec": float(i), "end_sec": float(i + 1), "text": f"segment {i} {channel}"}
         for i in range(segments)],
        lang=lang,
    )


def test_normalize_language() -> None:
    assert normalize_language("pt-BR") == "pt"
    assert normalize_language("pt-pt") == "pt"
    assert normalize_language("en-US") == "en"
    assert normalize_language("es-ES") == "es"
    assert normalize_language("es-419") == "es"
    assert normalize_language("ja") == "ja"
    assert normalize_language(None) is None
    assert normalize_language("") is None
    assert normalize_language("auto") is None
    # Platform clues arrive as DISPLAY NAMES (Kick: livestream.language =
    # 'Portuguese'). Keeping the name as the "code" stored 1 152 videos
    # stamped 'portuguese' in the live archive, where no consumer understood
    # it and the ASR gate refused the language.
    assert normalize_language("Portuguese") == "pt"
    assert normalize_language("Portuguese (BR)") == "pt"
    assert normalize_language("English") == "en"
    assert normalize_language("  Spanish ") == "es"


def test_migration_on_existing_and_fresh() -> None:
    cols = {r[1] for r in _db.query("PRAGMA table_info(videos)")}
    assert "channel_language" in cols, "existing (real) DB copy must gain the column"
    _fresh_db()


def test_aggregation_real_titiltei_pt() -> None:
    # The real archive copy carries 29,167 titiltei transcript rows, but they
    # predate transcripts.lang (all NULL — whisper/caption tags were not
    # persisted then). Stamp them on the COPY as pt (their actual language:
    # the fixture is the channel's PT-BR VOD archive), which is exactly the
    # evidence the whisper pipeline now writes per job; the tally must then
    # decide pt with transcript-source confidence.
    # The real DB may have drifted (WS-4 wrote original_language='pt'); clear
    # it on the copy so this test exercises the transcript-tally decision.
    _db.execute(
        "UPDATE videos SET original_language=NULL "
        "WHERE platform='youtube' AND channel='titiltei'"
    )
    _db.execute(
        "UPDATE transcripts SET lang='pt' WHERE video_id IN "
        "(SELECT v.video_id FROM videos v WHERE lower(v.channel)='titiltei')"
    )
    res = aggregate_channel_language("youtube", "titiltei")
    assert res["language"] == "pt", res
    assert res["source"] == "transcript", res
    assert res["confidence"] >= 0.65, res


def test_aggregation_srdogg_en_gaveta_pt() -> None:
    _synthesize_channel_transcripts("twitch", "srdogg", "en")
    _synthesize_channel_transcripts("twitch", "gaveta", "pt")
    assert aggregate_channel_language("twitch", "srdogg")["language"] == "en"
    assert aggregate_channel_language("twitch", "gaveta")["language"] == "pt"


def test_override_wins() -> None:
    res = aggregate_channel_language(
        "twitch", "srdogg", overrides={"srdogg": "es"}
    )
    assert res["language"] == "es" and res["source"] == "override" and res["confidence"] == 1.0


def test_platform_clue_stamps_and_never_wipes() -> None:
    # Clue stamping writes the decision; a failed/empty clue leaves it intact.
    assert persist_platform_clue("twitch", "srdogg", "en-US") == "en"
    assert _db.video_channel_language("twitch", "syn-srdogg-en") == "en"
    assert persist_platform_clue("twitch", "srdogg", None) is None
    assert _db.video_channel_language("twitch", "syn-srdogg-en") == "en"


def test_platform_display_name_stamps_the_code() -> None:
    # Kick serves 'Portuguese', not 'pt'. The stamp must land as the code —
    # 'portuguese' is what the live archive carried on 1 152 videos, and the
    # ASR gate failed those jobs with "language 'portuguese' is not covered".
    assert persist_platform_clue("twitch", "srdogg", "Portuguese") == "pt"
    assert _db.video_channel_language("twitch", "syn-srdogg-en") == "pt"
    persist_platform_clue("twitch", "srdogg", "en-US")  # restore for later arms


def test_repair_migration_normalizes_stored_display_names() -> None:
    # A legacy archive carries the display name on every video row of the
    # channel; the schema repair rewrites it to the code, idempotently.
    _db.execute(
        "UPDATE videos SET channel_language='portuguese' WHERE lower(channel)='titiltei'"
    )
    _db._repair_channel_language_names(_db.get_conn())
    vals = {
        r["v"] for r in _db.query(
            "SELECT DISTINCT channel_language v FROM videos WHERE lower(channel)='titiltei'"
        )
    }
    assert vals == {"pt"}, vals
    # Idempotent: a second pass changes nothing.
    _db._repair_channel_language_names(_db.get_conn())
    assert {
        r["v"] for r in _db.query(
            "SELECT DISTINCT channel_language v FROM videos WHERE lower(channel)='titiltei'"
        )
    } == {"pt"}
    # Leave the copy as the earlier aggregation arms expect it (no platform
    # decision), so this arm stays order-independent.
    _db.execute(
        "UPDATE videos SET channel_language=NULL WHERE lower(channel)='titiltei'"
    )


def test_persist_aggregated_and_full_pass() -> None:
    assert persist_aggregated("twitch", "srdogg") == "en"
    report = run_aggregation()
    assert report["channels"] >= 2, report
    assert report["decided"] >= 2, report


def test_on_transcribe_done_throttled() -> None:
    assert on_transcribe_done("twitch", "syn-gaveta-pt") == "pt"
    # Second call within the 600 s throttle window returns None (no re-run).
    assert on_transcribe_done("twitch", "syn-gaveta-pt") is None


def test_ws4_defensive_column() -> None:
    # Without the WS-4 column the defensive read must return None, never raise.
    # (The real DB already carries the column — drop it on the copy to
    # synthesize the pre-WS-4 schema.)
    _db.execute("ALTER TABLE videos DROP COLUMN original_language")
    assert _db.channel_original_languages("twitch", "titiltei") is None
    # With it (synthetic ALTER), a 100% consensus beats the transcript tally.
    _db.execute("ALTER TABLE videos ADD COLUMN original_language TEXT")
    _db.execute(
        "UPDATE videos SET original_language='es' WHERE platform='twitch' AND channel='srdogg'"
    )
    rows = _db.channel_original_languages("twitch", "srdogg")
    assert rows and rows[0]["language"] == "es"
    res = aggregate_channel_language("twitch", "srdogg")
    assert res["language"] == "es" and res["source"] == "original_title", res


def test_search_hits_carry_channel_language() -> None:
    hits = _db.search("srdogg", limit=5)
    assert hits, "synthetic rows must be searchable"
    assert all(h.get("channel_language") in (None, "pt", "en", "es") for h in hits)


def test_tally_501_videos_straddling_chunks_is_exact() -> None:
    """The chunked tally is exact BECAUSE the chunks partition unique video ids.

    The old code ran a second "exact" pass when `len(vids) > 500`; it bound one
    variable per channel video and would raise `too many SQL variables` past
    SQLite's limit. This fixture is the branch that never executed before: 501
    videos, two languages, one chunk boundary at 500 (251 pt + 250 en, so both
    languages have rows on BOTH sides of it).
    """
    from services.channel_language import _tally_cached, reset_tally_cache

    reset_tally_cache()
    plat, chan = "youtube", "chunkboundary"
    for i in range(501):
        lang = "pt" if i < 251 else "en"
        vid = f"chunk-{i}"
        _db.upsert_channel_video({
            "platform": plat, "video_id": vid, "channel": chan,
            "title": f"chunk {i}", "kind": "vod",
            "started_at": "2026-01-01T00:00:00+00:00",
        })
        _db.insert_transcript(
            plat, vid,
            [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": f"c{i}"}],
            lang=lang,
        )
    rows = _tally_cached(plat, chan)
    got = {r["language"]: (r["segments"], r["videos"]) for r in rows}
    assert got == {"pt": (251, 251), "en": (250, 250)}, got
    reset_tally_cache()


def _pick_real_channel() -> tuple[str, str]:
    """The (platform, channel) pair the COPY actually carries transcripts for.

    The copy is a 400-row cut of one channel across every platform, so which
    platform survives is an accident of the archive's recency: measured
    2026-11-09, titiltei's 400 newest were 290 kick / 93 twitch / 17 youtube and
    only 7 of the 93 twitch videos carried transcripts. A hard-coded
    ("twitch", "titiltei") therefore goes red on the next kick refresh without a
    line of code changing."""
    rows = _db.query(
        "SELECT v.platform AS platform, v.channel AS channel, count(*) AS n"
        " FROM videos v JOIN transcripts t"
        " ON t.platform = v.platform AND t.video_id = v.video_id"
        " GROUP BY v.platform, v.channel ORDER BY n DESC LIMIT 1"
    )
    assert rows, "the real-data copy must carry at least one transcribed video"
    return rows[0]["platform"], rows[0]["channel"]


def test_tally_cache_survives_a_platform_clue_and_dies_on_a_delete() -> None:
    """The cache dependency set, pinned: a clue write must NOT drop it (that
    invalidate fired on every channel fetch and made the cache useless), and a
    video delete MUST drop it (its segment rows leave the distribution)."""
    from services.channel_language import _tally_cached, reset_tally_cache

    reset_tally_cache()
    plat, chan = _pick_real_channel()
    first = _tally_cached(plat, chan)
    assert first, "the real-data copy must carry titiltei transcripts"
    persist_platform_clue(plat, chan, "Portuguese")
    assert _tally_cached(plat, chan) == first, (
        "a platform clue changes videos.channel_language, which the tally never "
        "reads — dropping the cache here is what made every channel page cold"
    )
    # The cached distribution is handed out as a COPY: the aggregator sorts and
    # annotates what it gets, and an in-place edit must not survive into the
    # next reader for the rest of the TTL.
    handed = _tally_cached(plat, chan)
    handed.append({"language": "xx", "segments": 10**9, "videos": 10**9})
    assert _tally_cached(plat, chan) == first, (
        "a caller mutated the cached tally; the next reader must not see it"
    )
    victim = _db.query(
        "SELECT video_id FROM videos WHERE platform = ? AND lower(channel) = lower(?)"
        " AND EXISTS (SELECT 1 FROM transcripts t WHERE t.platform = videos.platform"
        " AND t.video_id = videos.video_id) LIMIT 1",
        (plat, chan),
    )
    assert victim, "need one transcribed video to delete"
    _db.delete_video(plat, victim[0]["video_id"])
    assert _tally_cached(plat, chan) != first, (
        "a deleted video's segments must not stay in the cached distribution"
    )
    reset_tally_cache()


def test_transcript_write_drops_the_cached_tally() -> None:
    """`insert_transcript` / `delete_transcripts` write on a raw connection.

    They never pass through `execute()`, so the tally memo has to be dropped by
    the writer itself: without it a channel page keeps serving the pre-write
    distribution for TALLY_TTL_SEC (300 s) after a transcription lands."""
    from services.channel_language import _tally_cached, reset_tally_cache

    reset_tally_cache()
    plat, chan = _pick_real_channel()
    before = _tally_cached(plat, chan)
    assert before, "the real-data copy must carry titiltei transcripts"
    vid = _db.query(
        "SELECT video_id FROM videos WHERE platform = ? AND lower(channel) = lower(?)"
        " AND NOT EXISTS (SELECT 1 FROM transcripts t WHERE t.platform = videos.platform"
        " AND t.video_id = videos.video_id) LIMIT 1",
        (plat, chan),
    )
    assert vid, "need one untranscribed video of the channel"
    video_id = vid[0]["video_id"]
    added = _db.insert_transcript(
        plat,
        video_id,
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 4.0, "text": "hello there"}],
        lang="en",
    )
    assert added == 1, added
    after = _tally_cached(plat, chan)
    assert after != before, (
        "a transcript landed but the cached tally still describes the rows "
        "before the write"
    )
    assert any(r["language"] == "en" for r in after), after
    _db.delete_transcripts(plat, video_id)
    reset_tally_cache()


def test_rehome_drops_both_channels_tallies() -> None:
    """`upsert_video` is the OTHER writer of videos.channel, and the tally derives
    membership from that column: a re-home moves one video's segments out of the
    old channel AND into the new one, so BOTH memos must drop. The bulk writer
    had this; the single-row one (reachable from POST /api/archive/videos) did
    not — measured 2026-11-09 by the lens that reviewed the cache commit."""
    from services.channel_language import _tally_cached, reset_tally_cache

    plat, chan = _pick_real_channel()
    moved_to = chan + "-tally-rehome-target"
    row = _db.query(
        "SELECT v.video_id FROM videos v JOIN transcripts t"
        " ON t.platform = v.platform AND t.video_id = v.video_id"
        " WHERE v.platform = ? AND lower(v.channel) = lower(?) LIMIT 1",
        (plat, chan),
    )
    assert row, "need one transcribed video of the real channel"
    video_id = row[0]["video_id"]
    reset_tally_cache()
    old_before = _tally_cached(plat, chan)
    new_before = _tally_cached(plat, moved_to)
    assert old_before, "the real channel must have a tally"
    assert new_before == [], "the target channel must start empty"

    _db.upsert_video({"platform": plat, "video_id": video_id, "channel": moved_to})
    old_after = _tally_cached(plat, chan)
    new_after = _tally_cached(plat, moved_to)
    assert old_after != old_before, (
        "the re-homed video's segments are still counted for the channel it left"
    )
    assert new_after != new_before, (
        "the re-homed video's segments never arrived at the channel it joined"
    )
    _db.upsert_video({"platform": plat, "video_id": video_id, "channel": chan})
    reset_tally_cache()


def main() -> None:
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB_COPY)
    os.environ["VODRIP_APP_DATA"] = str(_TMP)
    for fn in (
        test_normalize_language,
        test_migration_on_existing_and_fresh,
        test_aggregation_real_titiltei_pt,
        test_aggregation_srdogg_en_gaveta_pt,
        test_override_wins,
        test_platform_clue_stamps_and_never_wipes,
        test_platform_display_name_stamps_the_code,
        test_repair_migration_normalizes_stored_display_names,
        test_persist_aggregated_and_full_pass,
        test_on_transcribe_done_throttled,
        test_ws4_defensive_column,
        test_search_hits_carry_channel_language,
        test_tally_501_videos_straddling_chunks_is_exact,
        test_tally_cache_survives_a_platform_clue_and_dies_on_a_delete,
        test_transcript_write_drops_the_cached_tally,
        test_rehome_drops_both_channels_tallies,
    ):
        fn()
        print(f"PASS {fn.__name__}")
    print("ALL WS-3 CHANNEL-LANGUAGE TESTS PASSED")


if __name__ == "__main__":
    main()
