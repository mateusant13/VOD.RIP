"""Correctness spot check with FAIR ground truth.

A page holds 30 hits and caps 3 per video, so "the video is absent" only
means something when the query matches at most ~10 videos. This probe picks
its queries that way: rare vocabulary terms (from the archive's own FTS vocab)
whose document frequency is small, plus two-word phrases taken from a real
segment, then asks whether the live API puts the ground-truth video on the
page and at which rank.
"""
from __future__ import annotations

import http.client
import json
import pickle
import sqlite3
import time
import urllib.parse
from pathlib import Path

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"
HOST, PORT = "127.0.0.1", 7897
VOCAB = Path("H:/VOD.RIP-data/.archive.db.vocab.transcripts.pkl")


def fts(pat: str) -> str:
    return '"' + pat.replace('"', '""') + '"'


def video_freq(c: sqlite3.Connection, term: str) -> int:
    r = c.execute(
        "SELECT COUNT(DISTINCT t.video_id) FROM transcripts_fts f "
        "JOIN transcripts t ON t.id = f.rowid WHERE transcripts_fts MATCH ?",
        (fts(term),),
    ).fetchone()
    return int(r[0])


def ground_truth(c: sqlite3.Connection, pat: str) -> tuple[str, str, str] | None:
    rows = c.execute(
        "SELECT t.platform, t.video_id, t.text FROM transcripts_fts f "
        "JOIN transcripts t ON t.id = f.rowid WHERE transcripts_fts MATCH ? "
        "ORDER BY rank LIMIT 1",
        (pat,),
    ).fetchall()
    return (rows[0][0], rows[0][1], rows[0][2]) if rows else None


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


def pick_terms(c: sqlite3.Connection, want: int = 8) -> list[str]:
    saved_at, saved_rows, by_len = pickle.loads(VOCAB.read_bytes())
    cands = [
        (term, n)
        for bucket in by_len.values()
        for term, n in bucket
        if 6 <= n <= 60 and len(term) >= 6 and term.isalpha()
    ]
    cands.sort(key=lambda kv: kv[1])
    out: list[str] = []
    for term, _n in cands:
        if len(out) >= want:
            break
        if term in out:
            continue
        if video_freq(c, term) <= 8:
            out.append(term)
    return out


def phrase_from(c: sqlite3.Connection, term: str) -> str | None:
    """A real 2-word phrase containing the term, taken from the segment."""
    rows = c.execute(
        "SELECT t.text FROM transcripts_fts f JOIN transcripts t ON t.id = f.rowid "
        "WHERE transcripts_fts MATCH ? ORDER BY rank LIMIT 5",
        (fts(term),),
    ).fetchall()
    for (text,) in rows:
        toks = [w.strip(".,!?;:\"'()[]") for w in (text or "").split()]
        toks = [w for w in toks if w]
        for i, w in enumerate(toks):
            if w.casefold() == term:
                if i + 1 < len(toks):
                    return f"{w} {toks[i + 1]}"
                if i > 0:
                    return f"{toks[i - 1]} {w}"
    return None


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    print("vocab snapshot:", time.strftime("%Y-%m-%d %H:%M", time.localtime(VOCAB.stat().st_mtime)),
          flush=True)
    cases: list[tuple[str, str]] = []
    for term in pick_terms(c):
        cases.append((f"rare pt word '{term}'", term))
    for term in cases[:2]:
        ph = phrase_from(c, term[1])
        if ph:
            cases.append((f"2-word phrase from segment", ph))
    cases.append(("single common word (control)", "jogo"))
    print(f"{'case':34s} {'query':24s} {'vids':>5s} {'mode':8s} {'rank':>5s} {'ms':>7s}")
    for label, query in cases[:12]:
        gt = ground_truth(c, query)
        nvid = video_freq(c, query)
        if gt is None:
            print(f"{label:34s} {query:24s} {nvid:5d} {'-':8s} {'n/a':>5s} {'-':>7s} (no ground truth)")
            continue
        plat, vid, text = gt
        for mode, extra in (
            ("exact", {"mode": "exact", "source": "transcript,chat"}),
            ("broad", {"mode": "broad", "source": "transcript,chat"}),
        ):
            hits, ms, err = api({"q": query, **extra})
            rank = next((i for i, h in enumerate(hits, 1)
                         if h.get("platform") == plat and h.get("video_id") == vid), -1)
            print(f"{label:34s} {query:24s} {nvid:5d} {mode:8s} {rank:>5d} {ms:>7.0f}  "
                  f"{plat}/{vid} {text[:44]!r}{'  ERR' if err else ''}", flush=True)


if __name__ == "__main__":
    main()
