"""Semantic embeddings for LIVE CHAT, bucketed by broadcast time.

Why this module exists (measured 2026-11-29, live archive H:/VOD.RIP-data/archive.db):
transcripts already carry e5 vectors in ``transcript_embeddings``, but chat has
only FTS5. The question "when was the cursed knife used in Cellbit's lives?"
has **3 exact hits in chat and 0 in transcript** — a semantic search over the
existing vector store cannot even see the evidence. Chat needs vectors too.

Design constraints, all measured on this box:

* One vector per 60 s bucket per (platform, video_id), not one per message.
  A 20 000-message Twitch live becomes ~660 vectors (about 1 MB), not a
  116 k-row index. The passage is bounded by ``MAX_MSGS`` and ``MAX_CHARS``.
* Vectors live in a SIDECAR sqlite file next to the archive. The 14 GB live
  archive is never migrated, and a rebuild never writes to owner content.
* The index is built by an explicit, bounded, resumable pass — never on boot.
  A per-video message-id cursor means a killed pass costs only its last page.
* The same e5-small-int8 ONNX session and thread caps as transcript search are
  reused; no second model, no torch, no GPU.
* Every sqlite connection is OPENED AND CLOSED by one operation. A long-lived
  connection holding an uncommitted cursor write blocked the batch writer
  (measured: `database is locked` twice on the first Cellbit pass).

Nothing here imports numpy at module scope: a bare probe of this module must
not reserve a multi-GB BLAS arena before the five thread variables are set.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

BUCKET_SEC = int(os.environ.get("VODRIP_RESEARCH_BUCKET_SEC", "60"))
MAX_MSGS = int(os.environ.get("VODRIP_RESEARCH_MAX_MSGS", "80"))
MAX_CHARS = int(os.environ.get("VODRIP_RESEARCH_MAX_CHARS", "3000"))
MAX_MSG_CHARS = int(os.environ.get("VODRIP_RESEARCH_MAX_MSG_CHARS", "200"))
PAGE_SIZE = int(os.environ.get("VODRIP_RESEARCH_PAGE_SIZE", "2000"))
INDEX_DB_NAME = "research-index.db"
CURSOR_PREFIX = "chat_cursor:"


def default_index_path(archive_path: str | os.PathLike[str] | None = None) -> Path:
    """Where the sidecar lives. Env wins; otherwise beside the archive."""
    env = os.environ.get("VODRIP_RESEARCH_INDEX_DB", "").strip()
    if env:
        return Path(env)
    if archive_path is None:
        archive_path = os.environ.get("VODRIP_ARCHIVE_DB", "").strip() or None
    if archive_path:
        p = Path(archive_path)
        return p.with_name(INDEX_DB_NAME)
    from services.disk_hygiene import data_dir

    return Path(data_dir()) / INDEX_DB_NAME


@contextmanager
def connect_index(path: str | os.PathLike[str]):
    """One sqlite connection, always closed.

    sqlite3's plain context manager commits but does NOT close, which left our
    own reader holding the sidecar while the batch writer tried to write.
    Journal mode is set once in ensure_schema — switching it needs an
    exclusive header lock and must never happen on a hot connection.
    """
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_schema(path: str | os.PathLike[str]) -> None:
    """Create the sidecar tables. Idempotent; safe to call on every CLI run."""
    with connect_index(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_buckets (
                platform   TEXT    NOT NULL,
                video_id   TEXT    NOT NULL,
                bucket_sec INTEGER NOT NULL,
                t_start    REAL    NOT NULL,
                t_end      REAL    NOT NULL,
                n_msgs     INTEGER NOT NULL,
                text       TEXT    NOT NULL,
                vec        BLOB    NOT NULL,
                model_fp   TEXT    NOT NULL,
                PRIMARY KEY (platform, video_id, bucket_sec)
            );
            CREATE INDEX IF NOT EXISTS chat_buckets_video
                ON chat_buckets (platform, video_id);
            CREATE TABLE IF NOT EXISTS index_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )


def _meta_get(path: str | os.PathLike[str], key: str, default: str = "") -> str:
    with connect_index(path) as conn:
        row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _meta_set(path: str | os.PathLike[str], key: str, value: str) -> None:
    with connect_index(path) as conn:
        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def bucket_rows(
    messages: Iterable[dict[str, Any]],
    *,
    bucket_sec: int = BUCKET_SEC,
    max_msgs: int = MAX_MSGS,
    max_chars: int = MAX_CHARS,
) -> list[dict[str, Any]]:
    """Group raw chat rows into bounded, deterministic time passages."""
    step = max(1, int(bucket_sec))
    acc: dict[tuple[str, str, int], dict[str, Any]] = {}
    for m in messages:
        try:
            off = float(m.get("offset_sec") or 0.0)
        except (TypeError, ValueError):
            continue
        platform = str(m.get("platform") or "")
        video_id = str(m.get("video_id") or "")
        if not platform or not video_id:
            continue
        key = (platform, video_id, int(off // step) * step)
        b = acc.get(key)
        if b is None:
            b = {
                "platform": platform,
                "video_id": video_id,
                "bucket_sec": key[2],
                "t_start": off,
                "t_end": off,
                "n_msgs": 0,
                "lines": [],
                "chars": 0,
            }
            acc[key] = b
        b["t_start"] = min(b["t_start"], off)
        b["t_end"] = max(b["t_end"], off)
        if b["n_msgs"] >= max_msgs or b["chars"] >= max_chars:
            continue
        user = str(m.get("username") or "?")[:40]
        text = " ".join(str(m.get("text") or "").split())[:MAX_MSG_CHARS]
        if not text:
            continue
        line = f"{user}: {text}"
        room = max_chars - b["chars"]
        if room <= 0:
            continue
        line = line[:room]
        b["lines"].append(line)
        b["chars"] += len(line) + 1
        b["n_msgs"] += 1
    out = []
    for key in sorted(acc):
        b = acc[key]
        b["text"] = "\n".join(b.pop("lines"))
        b.pop("chars")
        out.append(b)
    return out


def missing_bucket_keys(
    index_path: str | os.PathLike[str],
    buckets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Only buckets not already indexed — keyed to THIS page, not the whole sidecar."""
    if not buckets:
        return []
    needed = {(b["platform"], b["video_id"]) for b in buckets}
    done: set[tuple[str, str, int]] = set()
    with connect_index(index_path) as conn:
        ordered = sorted(needed)
        for i in range(0, len(ordered), 400):
            chunk = ordered[i : i + 400]
            ph = ",".join("(?,?)" for _ in chunk)
            flat = [v for pair in chunk for v in pair]
            rows = conn.execute(
                f"SELECT platform, video_id, bucket_sec FROM chat_buckets "
                f"WHERE (platform, video_id) IN ({ph})",
                flat,
            ).fetchall()
            done.update((r["platform"], r["video_id"], r["bucket_sec"]) for r in rows)
    return [b for b in buckets if (b["platform"], b["video_id"], b["bucket_sec"]) not in done]



def embed_buckets(buckets: list[dict[str, Any]]) -> Optional[object]:
    """Embed passage texts with the existing e5 session. None = unavailable."""
    from services import archive_embed

    if not buckets:
        return None
    return archive_embed.embed_texts(
        [b["text"] for b in buckets], archive_embed._PASSAGE_PREFIX
    )


def upsert_buckets(
    index_path: str | os.PathLike[str],
    buckets: list[dict[str, Any]],
    vectors: object,
    model_fp: str,
) -> int:
    """Write one batch of (bucket, vector) pairs atomically."""
    if not buckets or vectors is None:
        return 0
    import numpy as np

    rows = [
        (
            b["platform"], b["video_id"], b["bucket_sec"],
            float(b["t_start"]), float(b["t_end"]), int(b["n_msgs"]),
            b["text"], np.asarray(vectors[i], dtype=np.float32).tobytes(), model_fp,
        )
        for i, b in enumerate(buckets)
    ]
    with connect_index(index_path) as conn:
        conn.executemany(
            "INSERT INTO chat_buckets "
            "(platform, video_id, bucket_sec, t_start, t_end, n_msgs, text, vec, model_fp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(platform, video_id, bucket_sec) DO UPDATE SET "
            "t_start=excluded.t_start, t_end=excluded.t_end, n_msgs=excluded.n_msgs, "
            "text=excluded.text, vec=excluded.vec, model_fp=excluded.model_fp",
            rows,
        )
    return len(rows)


def vector_search(
    index_path: str | os.PathLike[str],
    query_vec: object,
    *,
    video_keys: Optional[set[tuple[str, str]]] = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Cosine rank stored chat buckets against one query vector.

    A missing or unbuilt index is a normal empty result, not an exception:
    lexical search must still answer before the first index pass runs.
    """
    if query_vec is None or not Path(index_path).exists():
        return []
    import numpy as np

    q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(q))
    if norm <= 0:
        return []
    q = q / norm
    with connect_index(index_path) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_buckets'"
        ).fetchone():
            return []
        if video_keys:
            keys = sorted(video_keys)
            cap = max(1, min(int(limit) * 50, 20000))
            rows = []
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                ph = ",".join("(?,?)" for _ in chunk)
                flat = [v for pair in chunk for v in pair]
                rows.extend(
                    conn.execute(
                        f"SELECT platform, video_id, bucket_sec, t_start, t_end, "
                        f"n_msgs, text, vec FROM chat_buckets "
                        f"WHERE (platform, video_id) IN ({ph}) "
                        f"ORDER BY bucket_sec DESC LIMIT ?",
                        [*flat, cap],
                    ).fetchall()
                )
        else:
            rows = conn.execute(
                "SELECT platform, video_id, bucket_sec, t_start, t_end, "
                "n_msgs, text, vec FROM chat_buckets "
                "ORDER BY bucket_sec DESC LIMIT ?",
                (max(1, min(int(limit) * 50, 20000)),),
            ).fetchall()
    scored = []
    for r in rows:
        v = np.frombuffer(r["vec"], dtype=np.float32)
        if v.size != q.size:
            continue
        denom = float(np.linalg.norm(v))
        if denom <= 0:
            continue
        score = float(np.dot(q, v) / denom)
        scored.append({
            "kind": "chat_semantic",
            "platform": r["platform"],
            "video_id": r["video_id"],
            "start_sec": float(r["bucket_sec"]),
            "end_sec": float(r["bucket_sec"] + BUCKET_SEC),
            "offset_sec": float(r["t_start"]),
            "score": score,
            "snippet": r["text"],
            "n_msgs": int(r["n_msgs"]),
        })
    scored.sort(key=lambda h: -h["score"])
    return scored[: max(1, int(limit))]


_CHANNEL_SUFFIXES = ("lives", "live", "tv", "official", "oficial")


def _channel_key(value: str) -> str:
    """Normalize a channel slug: YouTube's CellbitLives == Twitch's cellbit."""
    key = "".join(ch for ch in str(value or "").lower() if ch.isalnum())
    for suffix in _CHANNEL_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            return key[: -len(suffix)]
    return key


def channel_family(archive_path, channel: str, *, limit: int = 256) -> list[str]:
    """Every channel slug for one personality, across ALL platforms.

    A channel filter must never silently drop Twitch or Kick because the
    YouTube slug carries a 'Lives' suffix. The family comes from the archive,
    not a hardcoded name, and the distinct-channel read is bounded.
    """
    requested = _channel_key(channel)
    if not requested:
        return []
    conn = sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True, timeout=30.0)
    try:
        rows = conn.execute(
            "SELECT DISTINCT channel FROM videos WHERE channel IS NOT NULL "
            "AND lower(channel) LIKE ? ORDER BY channel LIMIT ?",
            (requested[:40] + "%", max(1, min(int(limit), 1000))),
        ).fetchall()
    finally:
        conn.close()
    family = sorted({str(r[0]) for r in rows if _channel_key(r[0]) == requested})
    return family or [str(channel)]


def channel_platform_counts(
    archive_path,
    *,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Rows per platform BEFORE a platform filter — the removal ledger."""
    clauses: list[str] = []
    args: list[Any] = []
    family: list[str] = []
    if channel:
        family = channel_family(archive_path, channel)
        ph = ",".join("?" for _ in family)
        clauses.append(f"lower(v.channel) IN ({ph})")
        args.extend(c.lower() for c in family)
    if date_from:
        clauses.append("substr(v.started_at, 1, 10) >= ?")
        args.append(date_from)
    if date_to:
        clauses.append("substr(v.started_at, 1, 10) <= ?")
        args.append(date_to)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT v.platform AS platform, COUNT(*) AS n FROM videos v" + where
            + " GROUP BY v.platform ORDER BY v.platform",
            args,
        ).fetchall()
    finally:
        conn.close()
    return {str(r["platform"]): int(r["n"]) for r in rows}, family


def candidate_videos(
    archive_path: str | os.PathLike[str],
    *,
    channel: Optional[str] = None,
    platform: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Resolve the small candidate set from the videos table, not from chat."""
    clauses: list[str] = []
    args: list[Any] = []
    if channel:
        family = channel_family(archive_path, channel)
        ph = ",".join("?" for _ in family)
        clauses.append(f"lower(v.channel) IN ({ph})")
        args.extend(c.lower() for c in family)
    if platform:
        clauses.append("lower(v.platform) = lower(?)")
        args.append(platform)
    if date_from:
        clauses.append("substr(v.started_at, 1, 10) >= ?")
        args.append(date_from)
    if date_to:
        clauses.append("substr(v.started_at, 1, 10) <= ?")
        args.append(date_to)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    cap = max(1, min(int(limit), 2000))
    if platform:
        sql = (
            "SELECT v.platform, v.video_id, v.channel, v.title, v.started_at "
            "FROM videos v" + where + " ORDER BY v.started_at DESC LIMIT ?"
        )
        args.append(cap)
    else:
        # A global LIMIT buries minority platforms under YouTube's larger
        # catalogue. Cap PER platform so Twitch/Kick are always in the set.
        sql = (
            "SELECT platform, video_id, channel, title, started_at FROM ("
            "SELECT v.platform, v.video_id, v.channel, v.title, v.started_at, "
            "ROW_NUMBER() OVER (PARTITION BY v.platform "
            "ORDER BY v.started_at DESC) AS rn FROM videos v" + where
            + ") WHERE rn <= ? ORDER BY started_at DESC"
        )
        args.append(cap)
    conn = sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def backfill(
    archive_path: str | os.PathLike[str],
    index_path: str | os.PathLike[str],
    *,
    channel: Optional[str] = None,
    platform: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    budget_s: float = 60.0,
    max_buckets: int = 4000,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Bounded, resumable chat-index pass.

    Each video has its own message-id cursor in ``index_meta``, so a kill
    costs at most one page. The pass stops at ``budget_s`` or ``max_buckets``
    and reports how many videos still have pending pages — it never silently
    truncates and calls the index complete.
    """
    from services import archive_embed

    ensure_schema(index_path)
    fp = archive_embed.embed_fingerprint() or ""
    if not fp:
        return {"status": "CANNOT-MEASURE", "reason": "embed model unavailable"}
    videos = candidate_videos(
        archive_path, channel=channel, platform=platform,
        date_from=date_from, date_to=date_to
    )
    if not videos:
        return {"status": "EMPTY", "videos": 0, "buckets": 0, "model_fp": fp}
    started = time.monotonic()
    ro = sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True, timeout=30.0)
    ro.row_factory = sqlite3.Row
    total_buckets = 0
    videos_done = 0
    videos_pending = 0
    try:
        for v in videos:
            if time.monotonic() - started >= budget_s or total_buckets >= max_buckets:
                videos_pending += 1
                continue
            plat, video_id = v["platform"], v["video_id"]
            ckey = f"{CURSOR_PREFIX}{plat}|{video_id}"
            last_id = int(_meta_get(index_path, ckey, "0") or 0)
            while True:
                if time.monotonic() - started >= budget_s or total_buckets >= max_buckets:
                    videos_pending += 1
                    break
                rows = ro.execute(
                    "SELECT id, platform, video_id, offset_sec, username, text "
                    "FROM messages WHERE platform = ? AND video_id = ? AND id > ? "
                    "ORDER BY id LIMIT ?",
                    (plat, video_id, last_id, PAGE_SIZE),
                ).fetchall()
                if not rows:
                    videos_done += 1
                    break
                page = [dict(r) for r in rows]
                buckets = bucket_rows(page)
                pending = missing_bucket_keys(index_path, buckets)
                if pending:
                    vecs = embed_buckets(pending)
                    if vecs is not None:
                        total_buckets += upsert_buckets(index_path, pending, vecs, fp)
                last_id = int(page[-1]["id"])
                _meta_set(index_path, ckey, str(last_id))
                if on_progress:
                    on_progress({
                        "platform": plat, "video_id": video_id,
                        "last_id": last_id, "buckets": total_buckets,
                    })
                if len(rows) < PAGE_SIZE:
                    videos_done += 1
                    break
    finally:
        ro.close()
    return {
        "status": "OK" if videos_pending == 0 else "PARTIAL",
        "videos": len(videos),
        "videos_done": videos_done,
        "videos_pending": videos_pending,
        "buckets_written": total_buckets,
        "model_fp": fp,
        "wall_s": round(time.monotonic() - started, 3),
    }
