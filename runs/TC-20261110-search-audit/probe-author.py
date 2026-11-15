"""Why does the author-history path time out? Isolate scan vs sort."""
from __future__ import annotations

import sqlite3
import time

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"

A = (
    "(replace(lower(m.username), '@', '') = ?"
    " OR (m.display_name IS NOT NULL AND replace(lower(m.display_name), '@', '') = ?))"
)


def run(c, label: str, sql: str, p: tuple) -> None:
    t = time.perf_counter()
    rows = c.execute(sql, p).fetchall()
    print(f"{label:46s} rows={len(rows):>7}  {(time.perf_counter() - t) * 1000:9.0f} ms", flush=True)


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    full = (
        "SELECT m.id AS _rowid, 1.0 AS score, m.platform, m.video_id, m.offset_sec, "
        "m.text, NULL AS lang, COALESCE(m.display_name, m.username) AS author, "
        "v.channel AS channel, COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
        "FROM messages m LEFT JOIN videos v ON v.platform = m.platform AND v.video_id = m.video_id "
        f"WHERE {A}"
    )
    for who in ("scriptingkata", "lubu"):
        run(c, f"{who}: count(*) matches",
            f"SELECT count(*) FROM messages m WHERE {A}", (who, who))
        for plan in c.execute("EXPLAIN QUERY PLAN " + full +
                              " ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT 90",
                              (who, who)):
            print("   PLAN:", plan[-1])
        run(c, f"{who}: full hit list, started_at DESC LIMIT 90",
            full + " ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT 90", (who, who))
        run(c, f"{who}: ids only, m.id DESC LIMIT 90",
            f"SELECT m.id FROM messages m WHERE {A} ORDER BY m.id DESC LIMIT 90", (who, who))


if __name__ == "__main__":
    main()
