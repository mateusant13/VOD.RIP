"""End-to-end research over live transcript AND chat, plus a raw-only audit arm.

The product question this serves (measured 2026-11-29): "every use of the
cursed knife in Cellbit's lives, and which events depended on it". That answer
lives in CHAT — FTS finds 3 exact rows, transcript FTS finds 0. A transcript-
only vector store is blind to it. This module joins four signals:

1. chat bucket vectors      (services.chat_embed, sidecar index)
2. transcript vectors       (the existing transcript_embeddings table)
3. FTS5 BM25 on both tables (exact lexical evidence)
4. moment/heatmap context   (time-clustered events across the candidate lives)

Then ``raw_hits`` re-answers the SAME question by direct substring scans of
raw rows with no embedding and no FTS ranking, and ``evaluate`` grades the
tool against that independent answer. Tools first, raw verification second —
the "best of all worlds" contract the owner asked for.

Every pass is bounded: candidate videos come from the small ``videos`` table,
and each source has its own LIMIT. No LIKE '%...%' and no unbounded walk.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import time
from typing import Any, Optional

from services import chat_embed

logger = logging.getLogger(__name__)

EVENT_GAP_SEC = float(os.environ.get("VODRIP_RESEARCH_EVENT_GAP_SEC", "1800"))
MAX_EVENTS = 12
MAX_TERMS = 4
MIN_TERM_LEN = 3
_STOP = {
    "a", "as", "o", "os", "e", "em", "de", "da", "do", "que", "pra", "para",
    "com", "no", "na", "um", "uma", "isso", "ele", "ela", "se", "por", "mais",
}


def archive_path() -> str:
    env = os.environ.get("VODRIP_ARCHIVE_DB", "").strip()
    if env:
        return env
    from services import archive_db

    return str(archive_db._db_path())


def _terms(q: str) -> list[str]:
    words = re.findall(r"[\wÀ-ÿ]+", (q or "").lower())
    keep = [w for w in words if len(w) >= MIN_TERM_LEN and w not in _STOP]
    return (keep or words)[:MAX_TERMS]


def _fts_phrase(q: str) -> str:
    """Quote a user string into a safe FTS5 phrase (no injection, no LIKE)."""
    tok = re.findall(r"[\wÀ-ÿ]+", q or "")[:MAX_TERMS]
    if not tok:
        return '""'
    return '"' + " ".join(t.replace('"', "") for t in tok) + '"'

def _fts_terms(q: str) -> str:
    """FTS5 OR expression over the query tokens; phrase matching stays separate."""
    tok = re.findall(r"[\wÀ-ÿ]+", q or "")[:MAX_TERMS]
    if not tok:
        return '""'
    return " OR ".join('"' + t.replace('"', "") + '"' for t in tok)



def _candidates(q: str, **kw: Any) -> list[dict[str, Any]]:
    return chat_embed.candidate_videos(archive_path(), **kw)


def _keys(videos: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(v["platform"], v["video_id"]) for v in videos}


def _scope(videos, *, channel=None, platform=None, date_from=None, date_to=None):
    """Name every platform searched and every platform a filter removed."""
    counts, family = chat_embed.channel_platform_counts(
        archive_path(), channel=channel, date_from=date_from, date_to=date_to,
    )
    searched = sorted({str(v["platform"]) for v in videos})
    removed = {p: n for p, n in counts.items() if p not in searched}
    excluded: list[dict[str, Any]] = []
    if removed:
        excluded.append({
            "filter": "platform", "value": platform, "removed": removed,
            "reason": "explicit platform filter" if platform else "candidate cap",
        })
    return {
        "channel": channel, "channel_family": family, "platform": platform,
        "date_from": date_from, "date_to": date_to,
        "platform_counts": counts, "platforms_searched": searched,
        "excluded": excluded, "archive": archive_path(),
    }


def _ro() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{archive_path()}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _in_clause(keys: set[tuple[str, str]], chunk: int = 400):
    ordered = sorted(keys)
    for i in range(0, len(ordered), chunk):
        part = ordered[i : i + chunk]
        sql = ",".join("(?,?)" for _ in part)
        yield sql, [v for pair in part for v in pair]


def lexical_hits(
    q: str,
    videos: list[dict[str, Any]],
    *,
    limit: int = 120,
    terms: bool = False,
) -> list[dict[str, Any]]:
    """BM25 over transcripts_fts and messages_fts, restricted to candidates."""
    phrase = _fts_terms(q) if terms else _fts_phrase(q)
    suffix = "_terms" if terms else "_lexical"
    keys = _keys(videos)
    if not keys:
        return []
    out: list[dict[str, Any]] = []
    conn = _ro()
    try:
        for table, time_col, text_col, kind in (
            ("transcripts", "start_sec", "text", "transcript" + suffix),
            ("messages", "offset_sec", "text", "chat" + suffix),
        ):
            fts = f"{table}_fts"
            for where, args in _in_clause(keys):
                rows = conn.execute(
                    f"SELECT b.platform, b.video_id, b.{time_col} AS t, b.{text_col} AS txt, "
                    f"-bm25({fts}) AS bm FROM {fts} "
                    f"JOIN {table} b ON b.id = {fts}.rowid "
                    f"WHERE {fts} MATCH ? AND (b.platform, b.video_id) IN ({where}) "
                    f"ORDER BY bm DESC LIMIT ?",
                    [phrase, *args, max(1, min(limit, 500))],
                ).fetchall()
                for r in rows:
                    t = float(r["t"] or 0.0)
                    out.append({
                        "kind": kind,
                        "platform": r["platform"],
                        "video_id": r["video_id"],
                        "start_sec": math.floor(t / 60) * 60,
                        "end_sec": math.floor(t / 60) * 60 + 60,
                        "offset_sec": t,
                        "score": float(r["bm"] or 0.0),
                        "snippet": (r["txt"] or "")[:500],
                    })
    finally:
        conn.close()
    return out


def transcript_vector_hits(
    query_vec: object,
    videos: list[dict[str, Any]],
    *,
    limit: int = 60,
) -> list[dict[str, Any]]:
    """Cosine over the existing transcript_embeddings, candidate videos only."""
    if query_vec is None:
        return []
    import numpy as np

    q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(q))
    if norm <= 0:
        return []
    q = q / norm
    out: list[dict[str, Any]] = []
    conn = _ro()
    try:
        for where, args in _in_clause(_keys(videos)):
            rows = conn.execute(
                "SELECT t.platform, t.video_id, t.start_sec, t.end_sec, t.text, e.vec "
                "FROM transcript_embeddings e JOIN transcripts t ON t.id = e.transcript_id "
                f"WHERE (t.platform, t.video_id) IN ({where}) "
                "ORDER BY t.start_sec DESC LIMIT ?",
                [*args, max(1, min(limit * 50, 20000))],
            ).fetchall()
            for r in rows:
                v = np.frombuffer(r["vec"], dtype=np.float32)
                if v.size != q.size:
                    continue
                d = float(np.linalg.norm(v))
                if d <= 0:
                    continue
                t = float(r["start_sec"] or 0.0)
                out.append({
                    "kind": "transcript_semantic",
                    "platform": r["platform"],
                    "video_id": r["video_id"],
                    "start_sec": math.floor(t / 60) * 60,
                    "end_sec": math.floor(t / 60) * 60 + 60,
                    "offset_sec": t,
                    "score": float(np.dot(q, v) / d),
                    "snippet": (r["text"] or "")[:500],
                })
    finally:
        conn.close()
    out.sort(key=lambda h: -h["score"])
    return out[: max(1, min(limit, 500))]


def raw_hits(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Independent ground truth: direct substring scans of RAW rows.

    No embeddings, no FTS ranking, no moment detector. The query is split
    into literal terms and matched with ``instr(lower(text), ?)`` over the
    candidate videos only. This is deliberately slower than the indexed path
    but bounded per video/term, and it is the arm that can catch a semantic
    ranker that missed a literal mention.
    """
    started = time.monotonic()
    videos = _candidates(q, platform=platform, channel=channel,
                         date_from=date_from, date_to=date_to)
    terms = _terms(q)
    if not terms:
        return {"query": q, "archive": archive_path(), "hits": [], "terms": [], "wall_s": 0.0}
    found: dict[tuple[str, str, int], dict[str, Any]] = {}
    conn = _ro()
    try:
        for v in videos:
            for table, time_col in (("messages", "offset_sec"), ("transcripts", "start_sec")):
                for term in terms:
                    rows = conn.execute(
                        f"SELECT {time_col} AS t, text FROM {table} "
                        "WHERE platform = ? AND video_id = ? "
                        "AND instr(lower(text), lower(?)) > 0 LIMIT ?",
                        (v["platform"], v["video_id"], term, max(1, min(limit, 500))),
                    ).fetchall()
                    for r in rows:
                        t = float(r["t"] or 0.0)
                        key = (v["platform"], v["video_id"], math.floor(t / 60) * 60)
                        hit = found.get(key)
                        if hit is None:
                            hit = {
                                "kind": "raw_scan",
                                "platform": v["platform"],
                                "video_id": v["video_id"],
                                "start_sec": key[2],
                                "end_sec": key[2] + 60,
                                "offset_sec": t,
                                "score": 0.0,
                                "snippet": (r["text"] or "")[:500],
                                "terms": [],
                            }
                            found[key] = hit
                        hit["score"] += 1.0
                        if term not in hit["terms"]:
                            hit["terms"].append(term)
    finally:
        conn.close()
    hits = sorted(found.values(), key=lambda h: (-h["score"], h["offset_sec"]))
    return {"query": q, "hits": hits[: max(1, limit)], "terms": terms,
            "archive": archive_path(),
            "videos": len(videos), "wall_s": round(time.monotonic() - started, 3),
            "scope": _scope(videos, channel=channel, platform=platform,
                            date_from=date_from, date_to=date_to)}


def _normalise(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not hits:
        return []
    top = max(abs(float(h.get("score") or 0.0)) for h in hits) or 1.0
    for h in hits:
        h["_norm"] = abs(float(h.get("score") or 0.0)) / top
    return hits


def _events(hits: list[dict[str, Any]], videos: list[dict[str, Any]]) -> dict[str, Any]:
    """Cluster nearby hits that share a rare token into named events."""
    by_video = {(v["platform"], v["video_id"]): v for v in videos}
    clusters: list[dict[str, Any]] = []
    for h in sorted(hits, key=lambda x: (x["platform"], x["video_id"], x["offset_sec"])):
        tokens = set(re.findall(r"[\wÀ-ÿ]{4,}", (h["snippet"] or "").lower()))
        best = None
        for c in clusters:
            if c["platform"] != h["platform"] or c["video_id"] != h["video_id"]:
                continue
            if abs(h["offset_sec"] - c["last_sec"]) > EVENT_GAP_SEC:
                continue
            overlap = len(tokens & c["tokens"])
            if overlap >= 1 or h["offset_sec"] - c["last_sec"] < 180:
                best = c
                break
        if best is None:
            v = by_video.get((h["platform"], h["video_id"]), {})
            best = {
                "platform": h["platform"], "video_id": h["video_id"],
                "title": v.get("title") or "", "started_at": v.get("started_at") or "",
                "start_sec": h["offset_sec"], "last_sec": h["offset_sec"],
                "tokens": set(tokens), "hits": [],
            }
            clusters.append(best)
        best["last_sec"] = max(best["last_sec"], h["offset_sec"])
        best["tokens"] |= tokens
        best["hits"].append(h)
    out = []
    omitted_events = max(0, len(clusters) - MAX_EVENTS)
    for c in clusters[:MAX_EVENTS]:
        omitted_snippets = max(0, len(c["hits"]) - 4)
        out.append({
            "platform": c["platform"], "video_id": c["video_id"],
            "title": c["title"], "started_at": c["started_at"],
            "start_sec": round(c["start_sec"], 1),
            "end_sec": round(c["last_sec"], 1),
            "hit_count": len(c["hits"]),
            "snippets": [h["snippet"] for h in c["hits"][:4]],
            "omitted_snippets": omitted_snippets,
        })
    return {"events": out, "omitted_events": omitted_events}


def research(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 20,
    mode: str = "hybrid",
) -> dict[str, Any]:
    """Unified, ranked transcript+chat research answer."""
    started = time.monotonic()
    from services import archive_embed

    videos = _candidates(q, platform=platform, channel=channel,
                         date_from=date_from, date_to=date_to, limit=400)
    keys = _keys(videos)
    signals: dict[str, list[dict[str, Any]]] = {}
    signals["fts"] = _normalise(lexical_hits(q, videos, limit=max(60, limit * 3)))
    # Term hits are the bridge to the raw arm: the exact phrase is rare, but
    # "a faca?" / "perdeu a faca" are the same event minutes later.
    signals["fts_terms"] = _normalise(
        lexical_hits(q, videos, limit=max(60, limit * 3), terms=True)
    )
    qvec = archive_embed.embed_query(q)
    if qvec is not None:
        signals["chat_vector"] = _normalise(
            chat_embed.vector_search(
                chat_embed.default_index_path(), qvec, video_keys=keys,
                limit=max(40, limit * 3),
            )
        )
        if mode != "chat_only":
            signals["transcript_vector"] = _normalise(
                transcript_vector_hits(qvec, videos, limit=max(40, limit * 3))
            )
    # Measured baseline: equal weights let 60 near-identical chat vectors bury
    # the 2 exact lexical rows (precision 0.05, recall 0.0833). Exact evidence
    # outranks terms, terms outrank semantic echoes.
    weights = {
        "fts": 4.0, "fts_terms": 1.5,
        "chat_vector": 0.7, "transcript_vector": 0.7,
    }
    merged: dict[tuple[str, str, int], dict[str, Any]] = {}
    for source, hits in signals.items():
        weight = weights.get(source, 0.5)
        for h in hits:
            key = (h["platform"], h["video_id"], int(h["start_sec"]))
            cur = merged.get(key)
            if cur is None:
                cur = dict(h)
                cur["score"] = 0.0
                cur["signals"] = []
                merged[key] = cur
            cur["score"] += weight * float(h["_norm"])
            cur["signals"].append(source)
            if len(h.get("snippet") or "") > len(cur.get("snippet") or ""):
                cur["snippet"] = h["snippet"]
    ranking = sorted(merged.values(), key=lambda h: -h["score"])
    for h in ranking:
        h["score"] = round(h["score"], 4)
        h.pop("_norm", None)
    hits = ranking[: max(1, min(limit, 200))]
    grouped = _events(hits, videos)
    return {
        "query": q, "mode": mode, "hits": hits,
        "archive": archive_path(),
        "events": grouped["events"],
        "omitted_events": grouped["omitted_events"],
        "signals": {k: len(v) for k, v in signals.items()},
        "counts": {"videos": len(videos), "candidates": len(merged), "returned": len(hits)},
        "model": archive_embed.MODEL_ID,
        "wall_s": round(time.monotonic() - started, 3),
        "scope": _scope(videos, channel=channel, platform=platform,
                        date_from=date_from, date_to=date_to),
    }


def evaluate(q: str, **kw: Any) -> dict[str, Any]:
    """Grade the tool against the independent raw scan, at 60 s granularity."""
    tool = research(q, **kw)
    raw = raw_hits(q, **kw)
    tk = {(h["platform"], h["video_id"], int(h["start_sec"])) for h in tool["hits"]}
    rk = {(h["platform"], h["video_id"], int(h["start_sec"])) for h in raw["hits"]}
    both = tk & rk
    precision = round(len(both) / len(tk), 4) if tk else 0.0
    recall = round(len(both) / len(rk), 4) if rk else 0.0
    f1 = round(2 * precision * recall / (precision + recall), 4) if (precision + recall) else 0.0
    positions = {k: i + 1 for i, h in enumerate(tool["hits"])
                 for k in [(h["platform"], h["video_id"], int(h["start_sec"]))]}
    missed = [
        {k: h[k] for k in ("platform", "video_id", "start_sec", "snippet")}
        | {"tool_rank": positions.get((h["platform"], h["video_id"], int(h["start_sec"])))}
        for h in raw["hits"]
        if (h["platform"], h["video_id"], int(h["start_sec"])) not in tk
    ]
    extra = [
        {k: h[k] for k in ("platform", "video_id", "start_sec", "snippet", "signals")}
        for h in tool["hits"]
        if (h["platform"], h["video_id"], int(h["start_sec"])) not in rk
    ]
    return {
        "query": q, "precision": precision, "recall": recall, "f1": f1,
        "archive": archive_path(),
        "tool_hits": len(tk), "raw_hits": len(rk), "shared": len(both),
        "missed_by_tool": missed, "tool_only": extra,
        "tool_signals": tool["signals"], "raw_terms": raw["terms"],
        "wall_s": round(float(tool["wall_s"]) + float(raw["wall_s"]), 3),
        "scope": tool["scope"],
    }
