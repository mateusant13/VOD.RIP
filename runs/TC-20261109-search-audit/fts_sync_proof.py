import os, sys, tempfile, sqlite3, time
sys.path.insert(0, r"C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/backend")
tmp = tempfile.mkdtemp(prefix="vodsync_")
db = os.path.join(tmp, "archive.db")
os.environ["VODRIP_ARCHIVE_DB"] = db
from services import archive_db
print("db:", archive_db._db_path(), "exists:", os.path.exists(db))
print("== triggers ==")
rows = archive_db.query("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND (name LIKE '%fts%' OR name LIKE '%search%') ORDER BY name")
for r in rows: print(" ", r["name"], "on", r["tbl_name"])
print("== FTS DDL ==")
for r in archive_db.query("SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ('transcripts_fts','messages_fts','titles_fts')"):
    print(" ", r["name"], "|", (r["sql"] or "")[:120])

archive_db.upsert_video({"platform":"kick","video_id":"V1","channel":"chan","title":"Alpha Dog stream","kind":"vod"})
def n(fts, q):
    return archive_db.query(f"SELECT count(*) c FROM {fts} WHERE {fts} MATCH ?", (q,))[0]["c"]

print("\n== INSERT ==")
archive_db.insert_transcript("kick","V1",[{"seg_idx":0,"start_sec":1.0,"end_sec":3.0,"text":"the walrus spoke"},{"seg_idx":1,"start_sec":4.0,"end_sec":6.0,"text":"alpha bravo"}])
archive_db.insert_messages("kick","V1",[{"offset_sec":10.0,"user_id":"u1","username":"u1","text":"hello walrus","badges":[],"emotes":[]}])
print(" transcripts_fts walrus:", n("transcripts_fts","walrus"))
print(" messages_fts walrus:", n("messages_fts","walrus"))
print(" titles pass alpha:", [h["kind"] for h in archive_db.search("alpha", source="video")])

print("\n== UPDATE transcript text ==")
tid = archive_db.query("SELECT id FROM transcripts WHERE text LIKE '%walrus%'")[0]["id"]
archive_db.execute("UPDATE transcripts SET text=? WHERE id=?", ("the walrus vanished", tid))
print(" transcripts_fts walrus:", n("transcripts_fts","walrus"), "(expect 1: row still exists, new text)")
print(" transcripts_fts vanished:", n("transcripts_fts","vanished"), "(expect 1)")
print(" transcripts_fts spoke:", n("transcripts_fts","spoke"), "(expect 0 if triggers are bare INSERT-only; check)")

print("\n== DELETE ==")
archive_db.execute("DELETE FROM transcripts WHERE id=?", (tid,))
print(" transcripts_fts walrus:", n("transcripts_fts","walrus"), "(expect 0)")
print(" transcripts_fts vanished:", n("transcripts_fts","vanished"), "(expect 0)")
archive_db.execute("DELETE FROM messages WHERE text LIKE '%walrus%'")
print(" messages_fts walrus:", n("messages_fts","walrus"), "(expect 0)")

print("\n== upsert_video title change ==")
archive_db.upsert_video({"platform":"kick","video_id":"V1","channel":"chan","title":"Bravo stream","kind":"vod"})
print(" titles pass alpha:", [h["title"] for h in archive_db.search("alpha", source="video")], "(expect [] after rename)")
print(" titles pass bravo:", [h["title"] for h in archive_db.search("bravo", source="video")], "(expect [Bravo stream])")
print("\ntmpdb:", db)
