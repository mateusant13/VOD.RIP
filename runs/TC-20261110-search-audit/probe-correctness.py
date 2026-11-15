"""Correctness spot check: 10 queries whose expected hit is defined by the DB.

For every query the probe first resolves a GROUND-TRUTH video by asking the
DB which video's transcript/chat text carries every query token (FTS5 AND
pattern), then calls the live /api/archive/search and records at which rank
(1-based, -1 = absent from the page) that video appears. Nothing here reads
the search code's own ranking to pick the expectation.
"""
from __future__ import annotations

import http.client
import json
import sqlite3
import time
import urllib.parse

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"
HOST, PORT = "127.0.0.1", 7897

# (label, query, table the ground truth comes from)
CASES = [
    ("pt rare word", "estranheza", "transcripts"),
    ("pt two-word phrase", "vale da estranheza", "transcripts"),
    ("pt accented word", "flexões", "transcripts"),
    ("pt two-word phrase 2", "fim de ano", "transcripts"),
    ("en word", "pirate", "transcripts"),
    ("en two-word", "pirate token", "transcripts"),
    ("pt common word", "jogo", "messages"),
    ("pt chat word", "bronzinhos", "messages"),
    ("en chat word", "pdl", "messages"),
    ("pt typo (fuzzy)", "estranhesa", "transcripts"),
]


def truth(c: sqlite3.Connection, query: str, table: str) -> tuple[str, str, str] | None:
    """A video whose <table> text carries every query token, via FTS5 AND."""
    toks = [t for t in query.split() if t]
    pat = " AND ".join('"' + t.replace('"', '""') + '"*' for t in toks)
    fts = "transcripts_fts" if table == "transcripts" else "messages_fts"
    sql = (
        f"SELECT t.platform, t.video_id, t.text FROM {fts} f JOIN {table} t ON t.id = f.rowid "
        f"WHERE {fts} MATCH ? ORDER BY rank LIMIT 1"
    )
    try:
        rows = c.execute(sql, (pat,)).fetchall()
    except sqlite3.Error as exc:
        print(f"    ground-truth query failed: {exc}")
        return None
    if not rows:
        return None
    return rows[0][0], rows[0][1], rows[0][2]


def api(params: dict) -> tuple[list[dict], float, str | None]:
    url = "/api/archive/search?" + urllib.parse.urlencode({**params, "limit": 30})
    conn = http.client.HTTPConnection(HOST, PORT, timeout=120)
    t = time.perf_counter()
    try:
        conn.request("GET", url)
        r = conn.getresponse()
        body = json.loads(r.read())
        return body.get("hits") or [], (time.perf_counter() - t) * 1000.0, body.get("error")
    finally:
        conn.close()


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    print(f"{'case':22s} {'query':22s} {'mode':7s} {'rank':>5s} {'ms':>8s}  expected")
    for label, query, table in CASES:
        gt = truth(c, query, table)
        if gt is None:
            print(f"{label:22s} {query:22s} {'-':7s} {'n/a':>5s} {'-':>8s}  NO GROUND TRUTH in {table}")
            continue
        plat, vid, text = gt
        for mode, extra in (
            ("exact", {"mode": "exact", "source": "transcript,chat"}),
            ("broad", {"mode": "broad", "source": "transcript,chat"}),
            ("semantic", {"mode": "semantic", "source": "transcript"}),
        ):
            hits, ms, err = api({"q": query, **extra})
            rank = -1
            for i, h in enumerate(hits, 1):
                if h.get("platform") == plat and h.get("video_id") == vid:
                    rank = i
                    break
            print(f"{label:22s} {query:22s} {mode:7s} {rank:>5d} {ms:>8.0f}  "
                  f"{plat}/{vid} {text[:60]!r}{'  ERR=' + str(err) if err else ''}", flush=True)


if __name__ == "__main__":
    main()
