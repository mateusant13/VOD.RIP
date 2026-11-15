"""Read-only plan + cost probe for the MATCH passes search() builds.

Replicates _table_search / _phrase_span_rows SQL against archive.db opened
READ-ONLY, so no schema/migration code from archive_db runs against the live
file. Prints EXPLAIN QUERY PLAN plus wall time per pass.
"""
from __future__ import annotations

import sqlite3
import time

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"

CHANNEL_LANG_EXCL = (
    "(v.channel_language IS NULL"
    " OR v.channel_language NOT IN ('pt','en','es')"
    " OR t.lang IS NULL"
    " OR lower(substr(t.lang,1,instr(t.lang || '-', '-') - 1)) = lower(v.channel_language)"
    " OR NOT EXISTS (SELECT 1 FROM transcripts s"
    "   WHERE s.platform = t.platform AND s.video_id = t.video_id"
    "   AND s.start_sec >= t.start_sec - 0.0005 AND s.start_sec < t.start_sec + 0.0005"
    "   AND lower(substr(s.lang,1,instr(s.lang || '-', '-') - 1)) = lower(v.channel_language)))"
)


def table_search_plan(c: sqlite3.Connection, q: str, fts: str, src: str, fetch: int = 90,
                      channel: str | None = None) -> None:
    """The exact shape _table_search builds (archive_db.py:6794-6892)."""
    off = "t.start_sec" if src == "transcripts" else "t.offset_sec"
    lang = "t.lang" if src == "transcripts" else "NULL"
    sql = (
        f"SELECT t.rowid AS _rowid, -bm25({fts}) AS score, "
        f"t.platform, t.video_id, {off} AS offset_sec, t.text, {lang} AS lang, "
        f"NULL AS author, v.channel, "
        f"COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        f"v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
        f"FROM {fts} f JOIN {src} t ON t.id = f.rowid "
        f"LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id "
        f"WHERE {fts} MATCH ?"
    )
    params: list = [q]
    if src == "transcripts":
        sql += " AND " + CHANNEL_LANG_EXCL
    if channel:
        sql += " AND lower(v.channel) IN (?)"
        params.append(channel)
    sql += f" ORDER BY rank LIMIT {fetch}"
    print(f"\n### {fts} MATCH {q!r}{' channel=' + channel if channel else ''}")
    for r in c.execute("EXPLAIN QUERY PLAN " + sql, params):
        print("   ", r[-1])
    t = time.perf_counter()
    n = len(c.execute(sql, params).fetchall())
    print(f"    rows={n}  {(time.perf_counter() - t) * 1000:.1f} ms")


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    c.row_factory = sqlite3.Row
    for label, pat in [
        ("common pt word", '"jogo"'),
        ("common en word", '"stream"'),
        ("phrase", '"vale da estranheza"'),
        ("two-word AND", '"top" AND "one"'),
        ("prefix tier", '"estranh"*'),
        ("rare word", '"estranheza"'),
        ("1-char token", '"a"'),
        ("probe token", '"campeonato" AND "brasileiro" AND "league" AND "legends"'),
    ]:
        print(f"\n=== {label}")
        for fts, src in (("transcripts_fts", "transcripts"), ("messages_fts", "messages")):
            table_search_plan(c, pat, fts, src)
    print("\n=== channel-filtered, common word")
    table_search_plan(c, '"stream"', "transcripts_fts", "transcripts", channel="gaveta")
    table_search_plan(c, '"stream"', "messages_fts", "messages", channel="gaveta")


if __name__ == "__main__":
    main()
