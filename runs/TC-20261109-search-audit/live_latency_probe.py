"""Read-only latency probe against the LIVE archive (never writes).

Measures the exact SQL passes _search_uncached issues for representative
queries, plus the title and author passes, and the query plans.
"""
import sqlite3, time, sys, os

P = r"H:\VOD.RIP-data\archive.db"
con = sqlite3.connect(f"file:{P}?mode=ro", uri=True, timeout=30)
con.row_factory = sqlite3.Row

def t(label, sql, params=(), reps=1):
    best = None
    for _ in range(reps):
        t0 = time.perf_counter()
        rows = con.execute(sql, params).fetchall()
        dt = (time.perf_counter() - t0) * 1000
        best = dt if best is None else min(best, dt)
    print(f"  {label:<58} {best:8.1f} ms rows={len(rows)}")
    return rows

print("db:", P, "size_GB", round(os.path.getsize(P)/1e9, 2))
for tbl in ("transcripts", "messages", "videos", "transcripts_fts", "messages_fts"):
    try:
        print(" ", tbl, con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])
    except Exception as e:
        print(" ", tbl, "ERR", e)

q = sys.argv[1] if len(sys.argv) > 1 else "estranheza"
phrase = '"' + q + '"'
print(f"\nquery={q!r}")
for fts, src, off in (("transcripts_fts", "transcripts", "t.start_sec"),
                      ("messages_fts", "messages", "t.offset_sec")):
    base = f"""SELECT t.rowid AS rid, t.video_id, {off} AS off, bm25({fts}) AS sc
FROM {fts} f JOIN {src} t ON t.rowid = f.rowid
WHERE {fts} MATCH ? ORDER BY sc LIMIT 60"""
    t(f"{src}: ORDER BY bm25 (relevance)", base, (phrase,))
    base_rid = f"""SELECT t.rowid AS rid, t.video_id, {off} AS off
FROM {fts} f JOIN {src} t ON t.rowid = f.rowid
WHERE {fts} MATCH ? ORDER BY f.rowid DESC LIMIT 60"""
    t(f"{src}: ORDER BY f.rowid DESC (gate fallback)", base_rid, (phrase,))
    t(f"{src}: MATCH count (gate probe)",
      f"SELECT count(*) FROM {fts} WHERE {fts} MATCH ?", (phrase,))

print("\n-- query plans --")
for sql, params in (
    (f"""SELECT t.rowid FROM transcripts_fts f JOIN transcripts t ON t.rowid=f.rowid
         WHERE transcripts_fts MATCH ? ORDER BY bm25(transcripts_fts) LIMIT 60""", (phrase,)),
    (f"""SELECT t.rowid FROM messages_fts f JOIN messages t ON t.rowid=f.rowid
         WHERE messages_fts MATCH ? ORDER BY f.rowid DESC LIMIT 60""", (phrase,)),
    ("SELECT platform, video_id, title FROM videos WHERE title LIKE ? ORDER BY started_at DESC",
     (f"%{q}%",)),
):
    print(" ", sql.split("FROM",1)[0].strip()[:80])
    for r in con.execute("EXPLAIN QUERY PLAN " + sql, params):
        print("     ", r["detail"])

print("\n-- LIKE scan on title pass (the documented tradeoff) --")
t("videos.title LIKE %q% (full pass)", "SELECT platform, video_id, title FROM videos WHERE title LIKE ? LIMIT 60", (f"%{q}%",))
print("\n-- tests table for cache gen --")
con.close()
