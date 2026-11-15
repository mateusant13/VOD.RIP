"""OLD vs NEW shape for the author-only (empty q + username) search.

Old: one statement, `FROM messages m LEFT JOIN videos v` — SQLite probes the
videos index once per message row of the 25.6M-row scan.

New: materialise the candidate ids from the scan ONLY, then join messages and
videos for the candidates. Same rows, same order, and the 90-row page's text is
fetched once per candidate instead of being carried through the sort of every
match.
"""
from __future__ import annotations

import sqlite3
import time

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"

A = (
    "(replace(lower(m.username), '@', '') = ?"
    " OR (m.display_name IS NOT NULL AND replace(lower(m.display_name), '@', '') = ?))"
)

OLD = (
    "SELECT m.id AS _rowid, 1.0 AS score, m.platform, m.video_id, m.offset_sec, "
    "m.text, NULL AS lang, COALESCE(m.display_name, m.username) AS author, "
    "v.channel AS channel, COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
    "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
    "FROM messages m LEFT JOIN videos v "
    "ON v.platform = m.platform AND v.video_id = m.video_id "
    f"WHERE {A} ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT ?"
)

NEW = (
    "WITH cand AS MATERIALIZED ("
    "  SELECT m.id AS id, m.platform AS p, m.video_id AS vid, m.offset_sec AS off"
    f"  FROM messages m WHERE {A}"
    ") "
    "SELECT m.id AS _rowid, 1.0 AS score, c.p AS platform, c.vid AS video_id, "
    "c.off AS offset_sec, m.text AS text, NULL AS lang, "
    "COALESCE(m.display_name, m.username) AS author, "
    "v.channel AS channel, COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
    "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
    "FROM cand c JOIN messages m ON m.id = c.id "
    "LEFT JOIN videos v ON v.platform = c.p AND v.video_id = c.vid "
    "ORDER BY v.started_at DESC, c.off DESC LIMIT ?"
)


def run(c, label, sql, params) -> tuple[int, float, list]:
    t = time.perf_counter()
    rows = c.execute(sql, params).fetchall()
    return len(rows), (time.perf_counter() - t) * 1000, rows


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    vid = "twitch-live-cellbit-1794085032000"
    top = c.execute(
        "SELECT username, COUNT(*) n FROM messages WHERE platform='twitch' AND video_id=? "
        "GROUP BY username ORDER BY n DESC LIMIT 3", (vid,)).fetchall()
    print("top chatters in one VOD:", [(r[0], r[1]) for r in top])

    authors = ["scriptingkata", "lubu", top[0][0], top[1][0]]
    for who in authors:
        n, ms, _ = c.execute("SELECT COUNT(*), 0 FROM messages m WHERE " + A, (who, who)).fetchone() \
            if False else (None, None, None)
        cnt = c.execute("SELECT COUNT(*) FROM messages m WHERE " + A, (who, who)).fetchone()[0]
        print(f"\nauthor {who!r}: {cnt} messages in the archive", flush=True)
        for label, sql in (("OLD", OLD), ("NEW", NEW)):
            for plan in c.execute("EXPLAIN QUERY PLAN " + sql, (who, who, 90)):
                print(f"   {label} PLAN: {plan[-1]}")
            rows, ms, out = run(c, label, sql, (who, who, 90))
            print(f"   {label}: rows={rows}  {ms:9.1f} ms", flush=True)
            if label == "NEW":
                pass
        # Identity check: same (video_id, offset_sec) sequence in both shapes.
        _, _, old_rows = run(c, "old", OLD, (who, who, 90))
        _, _, new_rows = run(c, "new", NEW, (who, who, 90))
        same = [(r[2], r[3], r[4]) for r in old_rows] == [(r[2], r[3], r[4]) for r in new_rows]
        print(f"   order identical: {same}")


if __name__ == "__main__":
    main()
