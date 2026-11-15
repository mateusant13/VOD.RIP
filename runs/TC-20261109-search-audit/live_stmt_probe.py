"""Read-only probe #2: the REAL statements archive_db issues, incl. ORDER BY rank,
the >50k gate path, and channel-filtered variants. Never writes."""
import sqlite3, time

P = r"H:\VOD.RIP-data\archive.db"
con = sqlite3.connect(f"file:{P}?mode=ro", uri=True, timeout=60)
con.row_factory = sqlite3.Row

def t(label, sql, params=()):
    t0 = time.perf_counter()
    rows = con.execute(sql, params).fetchall()
    print(f"  {label:<62} {(time.perf_counter()-t0)*1000:8.1f} ms rows={len(rows)}")
    return rows

def plan(sql, params=()):
    return [r["detail"] for r in con.execute("EXPLAIN QUERY PLAN " + sql, params)]

T = """SELECT t.rowid AS _rowid, -bm25(transcripts_fts) AS score, t.platform, t.video_id,
 t.start_sec AS offset_sec, t.text, t.lang AS lang, NULL AS author, v.channel,
 COALESCE(NULLIF(v.original_title,''), v.title) AS title, v.started_at AS date,
 v.kind AS video_kind, v.channel_language AS channel_language
FROM transcripts_fts f JOIN transcripts t ON t.id = f.rowid
LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id
WHERE transcripts_fts MATCH ?{extra} ORDER BY rank LIMIT 60"""
M = """SELECT t.rowid AS _rowid, -bm25(messages_fts) AS score, t.platform, t.video_id,
 t.offset_sec AS offset_sec, t.text, NULL AS lang, COALESCE(t.display_name,t.username) AS author, v.channel,
 COALESCE(NULLIF(v.original_title,''), v.title) AS title, v.started_at AS date,
 v.kind AS video_kind, v.channel_language AS channel_language
FROM messages_fts f JOIN messages t ON t.id = f.rowid
LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id
WHERE messages_fts MATCH ?{extra} ORDER BY rank LIMIT 60"""

CHAN = " AND lower(v.channel) IN ('gaules')"

for q in ("estranheza", "vale da estranheza", "gaveta"):
    pat = '"' + q + '"'
    print(f"\n=== phrase {q!r} ===")
    t("transcripts ORDER BY rank (no filter)", T.format(extra=""), (pat,))
    t("transcripts ORDER BY rank + channel=gaules", T.format(extra=CHAN), (pat,))
    t("messages    ORDER BY rank (no filter)", M.format(extra=""), (pat,))
    t("messages    ORDER BY rank + channel=gaules", M.format(extra=CHAN), (pat,))
    n1 = con.execute("SELECT count(*) FROM transcripts_fts WHERE transcripts_fts MATCH ?", (pat,)).fetchone()[0]
    n2 = con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?", (pat,)).fetchone()[0]
    print(f"  gate counts: transcripts={n1} messages={n2}  (>50000 => rowid order)")
    if n2 > 50000:
        t("messages rowid-DESC fallback (the gate path)",
          M.format(extra="").replace("ORDER BY rank", "ORDER BY f.rowid DESC"), (pat,))

print("\n=== plans (ORDER BY rank) ===")
for d in plan(T.format(extra=""), ('"estranheza"',)): print("  transcripts:", d)
for d in plan(M.format(extra=""), ('"estranheza"',)): print("  messages   :", d)
for d in plan(T.format(extra=CHAN), ('"estranheza"',)): print("  tr+channel :", d)

print("\n=== 2-char token gate (the shape the route now rejects at 1 char) ===")
for pat in ('"da"',):
    n2 = con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?", (pat,)).fetchone()[0]
    print("  messages count:", n2)
    t("messages rowid-DESC (gate path)", M.format(extra="").replace("ORDER BY rank", "ORDER BY f.rowid DESC"), (pat,))

print("\n=== titles pass full walk (no LIMIT in SQL, Python slices) ===")
t("SELECT ... FROM videos (all 22484 rows)", "SELECT platform, video_id, channel, title, original_title, started_at, kind, channel_language FROM videos")

print("\n=== author-history path ===")
A = """SELECT m.id, m.platform, m.video_id, m.offset_sec, m.text, NULL AS lang,
 COALESCE(m.display_name, m.username) AS author, v.channel,
 COALESCE(NULLIF(v.original_title,''), v.title) AS title, v.started_at AS date,
 v.kind AS video_kind, v.channel_language AS channel_language
FROM messages m LEFT JOIN videos v ON v.platform=m.platform AND v.video_id=m.video_id
WHERE (replace(lower(m.username),'@','') = ? OR (m.display_name IS NOT NULL AND replace(lower(m.display_name),'@','') = ?))
ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT 60"""
t("author history (username exact)", A, ("gaules", "gaules"))
print("  plan:", plan(A, ("gaules","gaules")))
con.close()
