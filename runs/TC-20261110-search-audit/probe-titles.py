"""Where does the title pass spend its ~500 ms?

Replicates _titles_search's algorithm (archive_db.py:6590) over the live videos
table, read-only, and times each phase: SQL fetch, fold, accept-set build, the
per-video coverage walk, and the per-row set ops.
"""
from __future__ import annotations

import re
import sqlite3
import time
import unicodedata

DB = "file:H:/VOD.RIP-data/archive.db?mode=ro"
STOPWORDS = frozenset("a o e de da do das dos que em um uma para com nao na no por se".split())


def fold(text: str) -> list[str]:
    folded = "".join(c for c in unicodedata.normalize("NFD", str(text or "").lower())
                     if unicodedata.category(c) != "Mn")
    return [t for t in re.split(r"[^a-z0-9]+", folded) if t]


def main() -> None:
    c = sqlite3.connect(DB, uri=True)
    t = time.perf_counter()
    rows = c.execute("SELECT platform, video_id, title, original_title FROM videos").fetchall()
    print(f"SQL fetch            {len(rows):>6} rows  {(time.perf_counter()-t)*1000:8.1f} ms")

    t = time.perf_counter()
    folded = []
    universe_by_len: dict[int, set[str]] = {}
    for r in rows:
        toks = tuple(fold(f"{r[2] or ''} {r[3] or ''}"))
        folded.append(toks)
        for tok in toks:
            universe_by_len.setdefault(len(tok), set()).add(tok)
    print(f"fold + universe      {len(rows):>6} rows  {(time.perf_counter()-t)*1000:8.1f} ms "
          f"(distinct title tokens={sum(len(v) for v in universe_by_len.values())})")

    for q in ([("jogo", 4000)], [("vale", 4000), ("estranheza", 0)],
              [("fim", 4000), ("de", 9000), ("ano", 4000)]):
        t = time.perf_counter()
        accept: dict[str, frozenset[str]] = {}
        for qt, freq in q:
            out = {qt}
            if len(qt) >= 4:
                if freq <= 300:
                    for bucket in universe_by_len.values():
                        for tt in bucket:
                            if qt in tt:
                                out.add(tt)
                for n in (len(qt) - 1, len(qt), len(qt) + 1):
                    for tt in universe_by_len.get(n, ()):
                        out.add(tt)
            accept[qt] = frozenset(out)
        t_accept = (time.perf_counter() - t) * 1000
        qtoks = [x[0] for x in q]
        t = time.perf_counter()
        n = 0
        for toks in folded:
            tokset = frozenset(toks)
            if not toks:
                continue
            if all(not tokset.isdisjoint(accept[qt]) for qt in qtoks):
                n += 1
        print(f"query {qtoks!s:42s} accept={t_accept:7.1f} ms  walk={(time.perf_counter()-t)*1000:7.1f} ms "
              f"matched={n}")


if __name__ == "__main__":
    main()
