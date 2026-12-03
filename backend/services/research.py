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
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Optional

from services import chat_embed, vod_twins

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
    tok = _terms(q)
    if not tok:
        return '""'
    return " OR ".join('"' + t.replace('"', "") + '"' for t in tok)



def _candidates(q: str, **kw: Any) -> list[dict[str, Any]]:
    return chat_embed.candidate_videos(archive_path(), **kw)


def _archive_phrase_candidates(q: str, platform: str | None) -> list[dict[str, Any]]:
    """Recover exact matches outside the recent VOD list on unfiltered searches."""
    phrase = _fts_phrase(q)
    if phrase == '""':
        return []
    found: dict[tuple[str, str], dict[str, Any]] = {}
    conn = _ro()
    try:
        for table in ("transcripts", "messages"):
            fts = f"{table}_fts"
            platform_filter = " AND v.platform = ?" if platform else ""
            params = [phrase, platform, 60] if platform else [phrase, 60]
            rows = conn.execute(
                f"SELECT v.platform, v.video_id, v.channel, v.title, v.started_at "
                f"FROM {fts} JOIN {table} b ON b.id = {fts}.rowid "
                f"JOIN videos v ON v.platform = b.platform AND v.video_id = b.video_id "
                f"WHERE {fts} MATCH ?{platform_filter} LIMIT ?", params,
            )
            for row in rows:
                found.setdefault((row["platform"], row["video_id"]), dict(row))
    finally:
        conn.close()
    return list(found.values())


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
    ranked = hits[: max(1, limit)]
    expanded = vod_twins.expand_hits(ranked, videos, only_platform=platform)
    scope = _scope(videos, channel=channel, platform=platform,
                   date_from=date_from, date_to=date_to)
    scope["twin_scope"] = expanded["scope"]
    return {"query": q, "hits": expanded["hits"], "terms": terms,
            "archive": archive_path(),
            "videos": len(videos), "wall_s": round(time.monotonic() - started, 3),
            "twins": expanded["stats"], "scope": scope}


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
        best_per_window: dict[tuple[str, str, int], dict[str, Any]] = {}
        for h in hits:
            key = (h["platform"], h["video_id"], int(h["start_sec"]))
            best = best_per_window.get(key)
            if best is None or h["_norm"] > best["_norm"]:
                best_per_window[key] = h
        for key, h in best_per_window.items():
            cur = merged.get(key)
            if cur is None:
                cur = dict(h)
                cur["score"] = 0.0
                cur["signals"] = []
                merged[key] = cur
            cur["score"] += weight * float(h["_norm"])
            cur["signals"].append(source)
    ranking = sorted(merged.values(), key=lambda h: -h["score"])
    for h in ranking:
        h["score"] = round(h["score"], 4)
        h.pop("_norm", None)
    hits = ranking[: max(1, min(limit, 200))]
    expanded = vod_twins.expand_hits(hits, videos, only_platform=platform)
    hits = expanded["hits"][: max(1, min(limit, 200))]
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
        "twins": expanded["stats"],
        "scope": {**_scope(videos, channel=channel, platform=platform,
                           date_from=date_from, date_to=date_to),
                  "twin_scope": expanded["scope"]},
    }


def _eval_key(hit: dict[str, Any]) -> tuple[str, str, int]:
    """60 s bucket key shared by both grading arms; twin starts are fractional."""
    return (
        hit["platform"], hit["video_id"],
        math.floor(float(hit["start_sec"] or 0.0) / 60) * 60,
    )


def evaluate(q: str, **kw: Any) -> dict[str, Any]:
    """Grade the tool against the independent raw scan, at 60 s granularity."""
    tool = research(q, **kw)
    raw = raw_hits(q, **kw)
    tk = {_eval_key(h) for h in tool["hits"]}
    rk = {_eval_key(h) for h in raw["hits"]}
    both = tk & rk
    precision = round(len(both) / len(tk), 4) if tk else 0.0
    recall = round(len(both) / len(rk), 4) if rk else 0.0
    f1 = round(2 * precision * recall / (precision + recall), 4) if (precision + recall) else 0.0
    positions = {_eval_key(h): i + 1 for i, h in enumerate(tool["hits"])}
    missed = [
        {k: h[k] for k in ("platform", "video_id", "start_sec", "snippet")}
        | {"tool_rank": positions.get(_eval_key(h))}
        for h in raw["hits"]
        if _eval_key(h) not in tk
    ]
    extra = [
        {k: h[k] for k in ("platform", "video_id", "start_sec", "snippet", "signals")}
        for h in tool["hits"]
        if _eval_key(h) not in rk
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


# ---------------------------------------------------------------------------
# Narrative thread reconstruction: anchor -> contiguous cross-platform window
# -> bounded graph -> beam walk. Deterministic, no LLM, no new DB.
# ---------------------------------------------------------------------------

THREAD_WINDOW_SEC = float(os.environ.get("VODRIP_RESEARCH_THREAD_WINDOW_SEC", "1800"))
THREAD_ADJACENCY_SEC = float(os.environ.get("VODRIP_RESEARCH_THREAD_ADJACENCY_SEC", "300"))
THREAD_MAX_VIDEOS = max(1, min(int(os.environ.get("VODRIP_RESEARCH_THREAD_MAX_VIDEOS", "40")), 200))
THREAD_MAX_ROWS = max(1, min(int(os.environ.get("VODRIP_RESEARCH_THREAD_MAX_ROWS", "200")), 1000))
THREAD_MAX_NODES = max(1, min(int(os.environ.get("VODRIP_RESEARCH_THREAD_MAX_NODES", "400")), 2000))
THREAD_MAX_HOPS = max(1, min(int(os.environ.get("VODRIP_RESEARCH_THREAD_MAX_HOPS", "12")), 40))
THREAD_DECAY = 0.85
THREAD_MIN_SCORE = 0.05
_THREAD_BUCKET = 60


def _wall_ts(value: Any, offset_sec: float = 0.0) -> Optional[float]:
    """Wall-clock epoch for ``started_at + offset_sec``; None when unparseable."""
    try:
        if isinstance(value, (int, float)):
            return float(value) + float(offset_sec or 0.0)
        text = str(value or "").strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            return float(text) + float(offset_sec or 0.0)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() + float(offset_sec or 0.0)
    except (ValueError, TypeError, OverflowError):
        return None


def _thread_schema(index_path: str | os.PathLike[str]) -> None:
    with chat_embed.connect_index(index_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS thread_runs ("
            "cache_key TEXT PRIMARY KEY, query TEXT, created REAL, payload TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS thread_nodes ("
            "cache_key TEXT, idx INTEGER, platform TEXT, video_id TEXT, "
            "bucket_sec INTEGER, wall_ts REAL, score REAL, sources TEXT, "
            "PRIMARY KEY (cache_key, idx))"
        )


def _thread_cache_key(
    q: str, *, platform, channel, date_from, date_to, window_sec, max_hops,
    use_vector: bool,
) -> str:
    base = {
        "q": q, "platform": platform, "channel": channel,
        "date_from": date_from, "date_to": date_to,
        "window": window_sec, "hops": max_hops, "vector": bool(use_vector),
        "archive": archive_path(), "algorithm": 7, "twins": True,
        "graph": {
            "adjacency_sec": THREAD_ADJACENCY_SEC,
            "decay": THREAD_DECAY,
            "min_score": THREAD_MIN_SCORE,
            "max_videos": THREAD_MAX_VIDEOS,
            "max_rows": THREAD_MAX_ROWS,
            "max_nodes": THREAD_MAX_NODES,
            "event_gap_sec": EVENT_GAP_SEC,
        },
    }
    try:
        st = os.stat(archive_path())
        base["size"] = int(st.st_size)
        base["mtime"] = int(st.st_mtime)
    except OSError:
        base["size"] = base["mtime"] = 0
    try:
        from services import archive_embed
        base["model"] = archive_embed.embed_fingerprint() or ""
    except Exception:
        base["model"] = ""
    return hashlib.sha256(
        json.dumps(base, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _clip_hints(
    conn: sqlite3.Connection, key: tuple[str, str], lo: float, hi: float, limit: int
) -> set[int]:
    """Clips are hints only: never a precondition for an event to exist."""
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(clips)").fetchall()}
    except sqlite3.Error:
        return set()
    if not {"start_sec", "platform", "video_id"} <= cols:
        return set()
    try:
        rows = conn.execute(
            "SELECT start_sec FROM clips WHERE platform = ? AND video_id = ? "
            "AND start_sec >= ? AND start_sec <= ? LIMIT ?",
            (key[0], key[1], max(0.0, lo), max(0.0, hi), max(1, limit)),
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {int(float(r[0] or 0) // _THREAD_BUCKET) * _THREAD_BUCKET for r in rows}


def _rare_tokens(nodes: list[dict[str, Any]]) -> list[set[str]]:
    all_tokens = [
        set(re.findall(r"[\wÀ-ÿ]{4,}", (n["snippet"] or "").lower())) for n in nodes
    ]
    counts: dict[str, int] = {}
    for tokens in all_tokens:
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
    cutoff = max(2, len(nodes) // 10)
    return [{t for t in tokens if counts.get(t, 0) <= cutoff} for tokens in all_tokens]


def _node_vectors(nodes: list[dict[str, Any]]) -> Optional[object]:
    from services import archive_embed
    return archive_embed.embed_texts(
        [n["snippet"] for n in nodes], archive_embed._PASSAGE_PREFIX
    )


def _walk(
    nodes: list[dict[str, Any]], anchors: list[int], max_hops: int,
    use_vector: bool = True,
) -> tuple[list[int], dict[int, float]]:
    """Deterministic beam walk; edges are time adjacency + rare token + e5 cosine."""
    import heapq
    import numpy as np

    tokens = _rare_tokens(nodes)
    vecs = None
    if use_vector and len(nodes) <= THREAD_MAX_NODES:
        try:
            vecs = _node_vectors(nodes)
        except Exception:
            vecs = None
    matrix = None
    if vecs is not None:
        matrix = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1)
        norms[norms <= 0] = 1.0
        matrix = matrix / norms[:, None]
    edges: dict[int, list[tuple[int, float]]] = {i: [] for i in range(len(nodes))}
    # Edges are undirected; the visited set, not the arrow, keeps the walk acyclic.
    # A forward-only edge would strand an anchor that is last in wall-clock order.
    order = sorted(range(len(nodes)), key=lambda i: (nodes[i]["wall_ts"], i))
    for pos, i in enumerate(order):
        for j in order[pos + 1:]:
            gap = nodes[j]["wall_ts"] - nodes[i]["wall_ts"]
            if gap > THREAD_ADJACENCY_SEC:
                break
            weight = 0.15 * (1.0 - gap / THREAD_ADJACENCY_SEC)
            overlap = len(tokens[i] & tokens[j])
            if overlap:
                weight += 0.25 * min(overlap, 3)
            if matrix is not None:
                weight += 0.2 * max(0.0, float(np.dot(matrix[i], matrix[j])))
            if weight > 0.05:
                edges[i].append((j, weight))
                edges[j].append((i, weight))
    best: dict[int, float] = {}
    heap: list[tuple[float, int, int]] = []
    for i in anchors:
        score = float(nodes[i].get("score") or 1.0) + 1.0
        best[i] = score
        heapq.heappush(heap, (-score, 0, i))
    visited: list[int] = []
    while heap:
        neg, depth, i = heapq.heappop(heap)
        score = -neg
        if score < best.get(i, 0.0) - 1e-9 or score < THREAD_MIN_SCORE:
            continue
        if i not in best or any(v == i for v in visited):
            continue
        visited.append(i)
        if depth >= max_hops:
            continue
        for j, w in edges[i]:
            nxt = score * THREAD_DECAY + w
            if nxt > best.get(j, 0.0) + 1e-9 and nxt >= THREAD_MIN_SCORE:
                best[j] = nxt
                heapq.heappush(heap, (-nxt, depth + 1, j))
    ordered = sorted(visited, key=lambda i: (-best[i], nodes[i]["wall_ts"], i))
    return ordered, best


def thread(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    window_sec: Optional[float] = None,
    max_hops: Optional[int] = None,
    use_vector: bool = True,
    refresh: bool = False,
) -> dict[str, Any]:
    """Reconstruct a bounded narrative thread across all platforms.

    An exact anchor is expanded by a wall-clock window; chat, transcript and
    clip hints in that window become nodes; a beam walk follows temporal and
    semantic links until evidence decays. No LLM, no unbounded walk, and the
    independent ``raw_hits`` arm stays the ground truth for validation.
    """
    started = time.monotonic()
    window = max(60.0, min(float(window_sec or THREAD_WINDOW_SEC), 7200.0))
    hops = max(1, min(int(max_hops or THREAD_MAX_HOPS), 40))
    videos = _candidates(q, platform=platform, channel=channel,
                         date_from=date_from, date_to=date_to,
                         limit=THREAD_MAX_VIDEOS * 3)
    idx_path = chat_embed.default_index_path()
    cache_key = _thread_cache_key(q, platform=platform, channel=channel,
                                  date_from=date_from, date_to=date_to,
                                  window_sec=window, max_hops=hops,
                                  use_vector=use_vector)
    if not refresh:
        try:
            _thread_schema(idx_path)
            with chat_embed.connect_index(idx_path) as conn:
                row = conn.execute(
                    "SELECT payload FROM thread_runs WHERE cache_key = ?", (cache_key,)
                ).fetchone()
            if row is not None:
                payload = json.loads(row[0])
                payload["cache"] = "HIT"
                payload.setdefault("stats", {})["cache"] = "HIT"
                return payload
        except (sqlite3.Error, ValueError, OSError):
            pass

    if not (channel or date_from or date_to):
        recent = _keys(videos)
        videos.extend(
            candidate for candidate in _archive_phrase_candidates(q, platform)
            if (candidate["platform"], candidate["video_id"]) not in recent
        )
    scope = _scope(videos, channel=channel, platform=platform,
                   date_from=date_from, date_to=date_to)
    anchors = lexical_hits(q, videos, limit=60)
    has_exact_anchors = bool(anchors)
    if not anchors:
        term_anchors = lexical_hits(q, videos, limit=60, terms=True)
        for h in term_anchors:
            h["score"] *= 0.5
        anchors = term_anchors[:20]
    if not anchors:
        empty = vod_twins.expand_events([], videos, only_platform=platform)
        twin_scope = dict(scope)
        twin_scope["twin_scope"] = empty["scope"]
        payload = {
            "status": "NO-THREAD", "query": q, "threads": [], "events": [],
            "cache": "MISS",
            "twins": empty["stats"],
            "stats": {"anchors": 0, "nodes": 0, "windows": 0, "clip_hints": 0,
                      "omitted_nodes": 0,
                      "twins_injected": empty["stats"]["twins_injected"],
                      "cache": "MISS"},
            "scope": twin_scope, "archive": archive_path(),
            "wall_s": round(time.monotonic() - started, 3),
        }
        return payload

    start_by_key = {
        (v["platform"], v["video_id"]): _wall_ts(v.get("started_at")) for v in videos
    }
    undated: dict[tuple[str, str, float], dict[str, Any]] = {}
    if has_exact_anchors:
        for hit in sorted(anchors, key=lambda h: -h["score"]):
            key = (hit["platform"], hit["video_id"])
            if start_by_key.get(key) is not None:
                continue
            event_key = (*key, hit["start_sec"])
            source = hit["kind"].split("_", 1)[0]
            event = undated.setdefault(event_key, {
                "platform": key[0], "video_id": key[1],
                "start_sec": hit["start_sec"], "end_sec": hit["end_sec"],
                "wall_ts": None, "score": hit["score"],
                "sources": [], "snippets": [], "twins": [],
            })
            if source not in event["sources"]:
                event["sources"].append(source)
            snippet = hit["snippet"][:220]
            if snippet and snippet not in event["snippets"] and len(event["snippets"]) < 3:
                event["snippets"].append(snippet)
    nodes: dict[tuple[str, str, int], dict[str, Any]] = {}
    windows = 0
    clip_total = 0
    conn = _ro()
    try:
        for anchor in anchors[:12]:
            key = (anchor["platform"], anchor["video_id"])
            anchor_wall = _wall_ts(
                next((v.get("started_at") for v in videos
                      if (v["platform"], v["video_id"]) == key), ""),
                anchor["offset_sec"],
            )
            if anchor_wall is None:
                continue
            windows += 1
            for vkey, base_wall in start_by_key.items():
                if len(nodes) >= THREAD_MAX_NODES:
                    break
                if base_wall is None or base_wall > anchor_wall + window:
                    continue
                if base_wall + 12 * 3600 < anchor_wall - window:
                    continue
                lo = max(0.0, anchor_wall - window - base_wall)
                hi = max(0.0, anchor_wall + window - base_wall)
                center = max(0.0, anchor_wall - base_wall)
                hints = _clip_hints(conn, vkey, lo, hi, THREAD_MAX_ROWS)
                clip_total += len(hints)
                for table, time_col in (("messages", "offset_sec"),
                                        ("transcripts", "start_sec")):
                    rows = conn.execute(
                        f"SELECT {time_col} AS t, text FROM {table} "
                        "WHERE platform = ? AND video_id = ? "
                        "AND " + time_col + " BETWEEN ? AND ? "
                        "ORDER BY ABS(" + time_col + " - ?) LIMIT ?",
                        (vkey[0], vkey[1], lo, hi, center, THREAD_MAX_ROWS),
                    ).fetchall()
                    for r in rows:
                        if len(nodes) >= THREAD_MAX_NODES:
                            break
                        t = float(r["t"] or 0.0)
                        bucket = int(t // _THREAD_BUCKET) * _THREAD_BUCKET
                        nkey = (vkey[0], vkey[1], bucket)
                        node = nodes.get(nkey)
                        if node is None:
                            wall = _wall_ts(
                                next((v.get("started_at") for v in videos
                                      if (v["platform"], v["video_id"]) == vkey), ""),
                                bucket,
                            )
                            if wall is None:
                                continue
                            node = {
                                "kind": "thread_span", "platform": vkey[0],
                                "video_id": vkey[1], "start_sec": bucket,
                                "end_sec": bucket + _THREAD_BUCKET,
                                "offset_sec": bucket, "wall_ts": wall,
                                "snippet": "", "score": 0.0,
                                "sources": [], "clip": False, "anchor": False,
                            }
                            nodes[nkey] = node
                        text = (r["text"] or "")[:300]
                        if len(node["snippet"]) < 900:
                            node["snippet"] = (node["snippet"] + " " + text).strip()[:900]
                        source = "chat" if table == "messages" else "transcript"
                        if source not in node["sources"]:
                            node["sources"].append(source)
                        if bucket in hints:
                            node["clip"] = True
                        anchor_bucket = int(anchor["offset_sec"] // _THREAD_BUCKET) * _THREAD_BUCKET
                        if (vkey[0], vkey[1], bucket) == (key[0], key[1], anchor_bucket):
                            node["anchor"] = True
                            node["score"] = max(node["score"], 1.0)
    finally:
        conn.close()

    node_list = list(nodes.values())
    anchors_idx = [i for i, n in enumerate(node_list) if n["anchor"]]
    walk, scores = _walk(node_list, anchors_idx, hops, use_vector=use_vector)
    threads = [[
        {"platform": node_list[i]["platform"], "video_id": node_list[i]["video_id"],
         "start_sec": node_list[i]["start_sec"], "end_sec": node_list[i]["end_sec"]}
        for i in walk
    ]] if walk else []

    # Coalesce walked spans into events, per video, when gaps stay under EVENT_GAP_SEC.
    grouped: list[dict[str, Any]] = []
    for i in walk:
        node = node_list[i]
        last = next((e for e in reversed(grouped)
                     if e["platform"] == node["platform"]
                     and e["video_id"] == node["video_id"]), None)
        if last is not None and node["start_sec"] - last["end_sec"] <= EVENT_GAP_SEC:
            last["end_sec"] = node["end_sec"]
            last["score"] = max(last["score"], scores[i])
            if len(last["snippets"]) < 4:
                last["snippets"].append(node["snippet"][:220])
            for src in node["sources"]:
                if src not in last["sources"]:
                    last["sources"].append(src)
            last["clip"] = last["clip"] or node["clip"]
        else:
            grouped.append({
                "platform": node["platform"], "video_id": node["video_id"],
                "start_sec": node["start_sec"], "end_sec": node["end_sec"],
                "wall_ts": node["wall_ts"], "score": round(scores[i], 4),
                "sources": list(node["sources"]), "clip": bool(node["clip"]),
                "snippets": [node["snippet"][:220]],
            })
    grouped.sort(key=lambda e: (-e["score"], e["wall_ts"]))
    expanded = vod_twins.expand_events(
        grouped[:MAX_EVENTS], videos, only_platform=platform
    )
    # An exact mention can be reviewed at its VOD offset even when the broadcast
    # start is unknown. Only dated events participate in wall-clock linking.
    events = [*expanded["events"], *undated.values()][:MAX_EVENTS]
    twin_scope = dict(scope)
    twin_scope["twin_scope"] = expanded["scope"]
    payload = {
        "cache": "MISS",
        "status": "OK" if events else "NO-THREAD",
        "query": q, "threads": threads, "events": events,
        "twins": expanded["stats"],
        "stats": {
            "anchors": len(anchors), "nodes": len(nodes), "windows": windows,
            "clip_hints": clip_total, "walked": len(walk),
            "twins_injected": expanded["stats"]["twins_injected"],
            "undated_events": sum(event.get("wall_ts") is None for event in events),
            "omitted_events": max(0, len(grouped) - len(events)),
            "omitted_nodes": max(0, len(nodes) - THREAD_MAX_NODES),
            "cache": "MISS",
        },
        "scope": twin_scope, "archive": archive_path(),
        "wall_s": round(time.monotonic() - started, 3),
    }
    try:
        _thread_schema(idx_path)
        with chat_embed.connect_index(idx_path) as conn:
            conn.execute(
                "INSERT INTO thread_runs (cache_key, query, created, payload) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(cache_key) DO UPDATE SET "
                "created=excluded.created, payload=excluded.payload",
                (cache_key, q, time.time(), json.dumps(payload, ensure_ascii=False)),
            )
            conn.executemany(
                "INSERT INTO thread_nodes (cache_key, idx, platform, video_id, "
                "bucket_sec, wall_ts, score, sources) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(cache_key, idx) DO UPDATE SET score=excluded.score",
                [(cache_key, i, node_list[i]["platform"], node_list[i]["video_id"],
                  node_list[i]["start_sec"], node_list[i]["wall_ts"],
                  round(scores.get(i, 0.0), 4),
                  ",".join(node_list[i]["sources"])) for i in walk],
            )
    except (sqlite3.Error, OSError, TypeError):
        logger.debug("thread cache write unavailable", exc_info=True)
    return payload
