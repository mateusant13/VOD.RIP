"""Local archive store — SQLite WAL + FTS5 for chat, transcripts, and video index.

The "local Google" contract every ingestion/chat/transcription/search slice
builds against. Single-writer design: the app is a desktop process, so one
module-level connection guarded by a lock is sufficient.

Storage layout (all offsets are seconds into the stream, monotonic):
  videos        — one row per (platform, video_id); canonical_key dedupes
                  the same live/VOD simulcast across platforms
  messages      — chat rows, append-only; FTS5 contentless index
  transcripts   — word-timestamped segments (optional lang tag); FTS5
                  contentless index
  video_aliases — manual canonical_key overrides for cross-platform dedupe
  archive_jobs  — ingest / chat / transcribe / events queue

DB location: %APPDATA%/VOD.RIP/archive.db (same dir as settings.json);
override with env VODRIP_ARCHIVE_DB (used by tests).
"""
from __future__ import annotations

import collections
import contextlib
import functools
import gc
import html
import heapq
import itertools
import bisect
import base64
import json
import logging
import math
import os
import pickle
import random
import re
import shutil
import sqlite3
import threading
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from services import settings as _settings
from services.language_names import display_name_to_code

logger = logging.getLogger(__name__)

PLATFORMS = ("youtube", "twitch", "kick")
# "stream" = YouTube was_live content from the /streams tab (recorded live
# broadcasts). Without it, _normalize_kind mapped every stream row to "vod",
# so stream VODs were indistinguishable from regular uploads in the index.
KINDS = ("vod", "clip", "short", "live", "stream", "video")
MOMENT_VERDICTS = ("keep", "reject", "unset")
# `unset` is not stored: it deletes the row so the tuner's labelled population
# counts only spans a human actually decided on.

# The rate_limit_events DDL, as a CONSTANT that SCHEMA concatenates, so there
# is exactly one copy of it in this file. That is what lets
# _ensure_rate_limit_events() create the table itself instead of deferring to
# SCHEMA's executescript: the prose below is the same text that used to sit
# inline in SCHEMA, and the "-- Rate-limit / bot-gate HISTORY" marker is
# preserved verbatim because backend/tests/test_rate_limit_history.py derives
# its pre-change schema fixture by partitioning SCHEMA on it.
_RL_EVENT_DDL = """
-- Rate-limit / bot-gate HISTORY. The gates (services.yt_gate,
-- services.kick_gate) hold a per-process monotonic deadline that dies with
-- the process, so nothing could be learned from them: every restart reset
-- the knowledge to zero. This table is the durable record of WHEN each
-- platform limits us, on WHICH surface, and — the field that makes adaptive
-- throttling possible at all — whether the request that tripped it was
-- background work ('auto') or something a user is waiting on ('user').
-- Read-only consumers: /api/archive/rate-limits/{recent,summary}.
-- Row volume is tiny (one row per real limit event, pruned at
-- RATE_LIMIT_RETENTION_DAYS), so this stays cheap next to a 485MB archive.
CREATE TABLE IF NOT EXISTS rate_limit_events (
  id              INTEGER PRIMARY KEY,   -- append-only log; rowid is the order
  ts              TEXT NOT NULL,          -- ISO-8601 UTC (_now_iso), lexicographically comparable
  platform        TEXT NOT NULL
                  CHECK (platform IN ('youtube','twitch','kick','other')),
  surface         TEXT NOT NULL DEFAULT 'other'
                  CHECK (surface IN ('metadata','chat','captions','download',
                                     'live-status','other')),
  kind            TEXT NOT NULL
                  CHECK (kind IN ('http_429','http_403','bot_gate','captcha',
                                  'soft_neg','proactive_low','other')),
  origin          TEXT NOT NULL DEFAULT 'auto'
                  CHECK (origin IN ('auto','user')),
  -- Load context at the moment of the event. NULL means "not measured" and
  -- is never coerced to 0: a gate that cannot see request counts must not
  -- fabricate a clean-window of zero requests.
  recent_requests INTEGER,   -- requests this process had issued in the window
  in_flight       INTEGER,   -- concurrent requests at signal time
  context         TEXT,       -- free text: URL template, job id, error marker
  backoff_s       REAL        -- cooldown actually applied, if any
);
-- Every read is a time-window scan (recent/summary) plus a per-platform
-- grouping; the (platform, ts) index serves both and the ts-only index
-- serves the retention prune.
CREATE INDEX IF NOT EXISTS idx_rl_events_ts ON rate_limit_events(ts);
CREATE INDEX IF NOT EXISTS idx_rl_events_platform_ts ON rate_limit_events(platform, ts);"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  platform      TEXT NOT NULL CHECK (platform IN ('youtube','twitch','kick')),
  video_id      TEXT NOT NULL,
  channel       TEXT NOT NULL,
  title         TEXT NOT NULL,
  started_at    TEXT,
  ended_at      TEXT,
  duration_sec  REAL,
  archive_path  TEXT,
  canonical_key TEXT,
  -- SHA-256 of the archived media file bytes (content dedup: two rows may
  -- share one archive_path when their files are byte-identical).
  content_sha256 TEXT,
  -- WS-4: original (non-auto-translated) YouTube title + its language.
  -- YouTube localizes titles to the viewer's hl (the channel walk's yt-dlp
  -- default is en), so `title` may hold an auto-translated English copy for
  -- PT channels; original_title is captured from an hl-free InnerTube player
  -- fetch (youtube_innertube.innertube_original_meta) and preferred for
  -- display. NULL until backfilled; original_language feeds WS-3 detection.
  original_title TEXT,
  original_language TEXT,
  status        TEXT NOT NULL DEFAULT 'known'
                CHECK (status IN ('known','downloading','ready','failed')),
  kind          TEXT NOT NULL DEFAULT 'vod'
                CHECK (kind IN ('vod','clip','short','live','stream','video')),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  PRIMARY KEY (platform, video_id)
);
CREATE INDEX IF NOT EXISTS idx_videos_channel  ON videos(channel);
CREATE INDEX IF NOT EXISTS idx_videos_canonical ON videos(canonical_key);
-- Case-insensitive channel lookup (see _VIDEO_INDEX_SQL): every channel-language
-- read compares lower(videos.channel), which the plain channel index cannot serve.
CREATE INDEX IF NOT EXISTS idx_videos_channel_lower ON videos(platform, lower(channel));
-- The dedupe view (`dedupe_view`) selects exactly (platform, video_id, canonical_key,
-- channel, title) for EVERY video and groups them by canonical key. Without this
-- index SQLite scanned the `videos` table itself: MEASURED 2026-11-16 on this box's
-- archive (23 097 videos) one `dedupe_view()` call took 4 898 ms, and the Kick ingest
-- paid it PER STREAM (watcher dm-4c5e7492e481a6fac8f8, 48 MB/s at 11 757 ops/s).
-- As a COVERING index the same call is 62-110 ms.
CREATE INDEX IF NOT EXISTS idx_videos_dedupe ON videos(platform, video_id, canonical_key, channel, title);

CREATE TABLE IF NOT EXISTS messages (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  offset_sec REAL NOT NULL,
  user_id    TEXT,
  username   TEXT NOT NULL,
  -- Resolved platform chat display name (YouTube only: captured chat carries
  -- the @handle in username; the display name is resolved per UC channel id
  -- and cached here so the USER search filter matches what viewers see).
  display_name TEXT,
  text       TEXT NOT NULL,
  badges     TEXT NOT NULL DEFAULT '[]',
  emotes     TEXT NOT NULL DEFAULT '[]',
  ts         TEXT,
  -- Platform chat username color (#RRGGBB, NULL = use deterministic palette).
  color      TEXT,
  -- Collapsed-duplicate counter: identical consecutive chat rows within 60 s
  -- merge into one stored row and this column counts the merged messages.
  spam_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_messages_video ON messages(platform, video_id, offset_sec);

-- External-content FTS5 (text stored once in the content table; the index
-- holds token data only). The AFTER INSERT/UPDATE/DELETE triggers created by
-- _migrate_fts_contentless() own the index — contentless-style tables cannot
-- be updated directly. Fresh DBs get this DDL; legacy regular-FTS DBs are
-- converted by the migration on first open.
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, content='messages', content_rowid='id');

CREATE TABLE IF NOT EXISTS transcripts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  seg_idx    INTEGER NOT NULL,
  start_sec  REAL NOT NULL,
  end_sec    REAL NOT NULL,
  text       TEXT NOT NULL,
  words_json TEXT NOT NULL DEFAULT '[]',
  lang       TEXT
);
CREATE INDEX IF NOT EXISTS idx_transcripts_video ON transcripts(platform, video_id, start_sec);

-- NOTE: idx_transcripts_lang is NOT created here in SCHEMA. A legacy
-- transcripts table (no `lang` column) makes `CREATE INDEX ...
-- ON transcripts(lang)` raise "no such column" during executescript(SCHEMA),
-- which runs BEFORE the _ensure_* migrations. The index is created inside
-- _ensure_lang_column instead, which guards on PRAGMA table_info and runs
-- on every fresh open (so the live archive gets it too).

CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
  text, content='transcripts', content_rowid='id');

-- Semantic-search vectors, one row per transcript segment (float32 blob,
-- 1536 bytes for multilingual-e5-small). Produced lazily by the semantic
-- search pass; the DELETE trigger keeps the row in sync with its transcript
-- (mirrors the FTS trigger pattern).
CREATE TABLE IF NOT EXISTS transcript_embeddings (
  transcript_id INTEGER PRIMARY KEY,
  vec           BLOB NOT NULL
);
CREATE TRIGGER IF NOT EXISTS transcript_embeddings_ad AFTER DELETE ON transcripts BEGIN
  DELETE FROM transcript_embeddings WHERE transcript_id = old.id;
END;

-- Model-version stamp for stored semantic vectors: a fingerprint of the
-- embed-model files that produced them. A mismatch with the current model
-- triggers a full re-embed — vectors from two different embedders are not
-- comparable, so a model upgrade must never silently mix vector spaces.
CREATE TABLE IF NOT EXISTS semantic_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Acoustic-event rows from the PANNs stage (kind='events' jobs, or the
-- VODRIP_EVENTS_ENABLED auto-run after transcription): laughs, claps,
-- screams, music, ... with real boundaries and a confidence score.
CREATE TABLE IF NOT EXISTS audio_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  start_sec  REAL NOT NULL,
  end_sec    REAL NOT NULL,
  event      TEXT NOT NULL,
  score      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audio_events_video ON audio_events(platform, video_id, start_sec);
-- Human clip markers for the moment detector's strongest prior. One row per
-- clipped instant of a source VOD; offset_sec is the START of the clip in the
-- VOD (Twitch GQL reports the END, so the ingest subtracts the duration).
-- UNIQUE makes a repeated ingest of the same published clip a no-op.
CREATE TABLE IF NOT EXISTS clips (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  platform     TEXT NOT NULL CHECK (platform IN ('youtube','twitch','kick')),
  video_id     TEXT NOT NULL,
  clip_id      TEXT NOT NULL,
  offset_sec   REAL NOT NULL,
  duration_sec REAL,
  title        TEXT,
  url          TEXT,
  UNIQUE (platform, clip_id)
);
CREATE INDEX IF NOT EXISTS idx_clips_video ON clips(platform, video_id, offset_sec);

-- Saved-word / entity watching: entities the user (or auto mode from saved
-- channels) wants detected across all transcriptions. entity_hits rows are
-- the detection log; the unique key (entity, platform, video_id, seg_idx)
-- makes repeated scans idempotent (INSERT OR IGNORE + last_seen refresh).
CREATE TABLE IF NOT EXISTS watched_entities (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  text           TEXT NOT NULL UNIQUE,
  kind           TEXT NOT NULL DEFAULT 'manual' CHECK (kind IN ('auto','manual')),
  source_channel TEXT,
  aliases        TEXT NOT NULL DEFAULT '[]',
  enabled        INTEGER NOT NULL DEFAULT 1,
  created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entity_hits (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_id  INTEGER NOT NULL,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  seg_idx    INTEGER NOT NULL,
  offset_sec REAL NOT NULL,
  snippet    TEXT NOT NULL,
  variant    TEXT,
  seen_count INTEGER NOT NULL DEFAULT 1,
  first_seen TEXT NOT NULL,
  last_seen  TEXT NOT NULL,
  acked      INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_hits_dedup
  ON entity_hits(entity_id, platform, video_id, seg_idx);
CREATE INDEX IF NOT EXISTS idx_entity_hits_recent ON entity_hits(last_seen);
-- Watcher watermark: highest transcripts.id already scanned for entities.
CREATE TABLE IF NOT EXISTS entity_watch_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS entity_hits_entity_ad AFTER DELETE ON watched_entities BEGIN
  DELETE FROM entity_hits WHERE entity_id = old.id;
END;

CREATE TABLE IF NOT EXISTS video_aliases (
  platform      TEXT NOT NULL,
  video_id      TEXT NOT NULL,
  canonical_key TEXT NOT NULL,
  note          TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (platform, video_id)
);
-- The alias half of the group query (see _group_members): without it that
-- branch is a scan of video_aliases. Declared AFTER the table, never beside
-- idx_videos_canonical (a CREATE INDEX before its table fails the whole
-- SCHEMA script - measured: "no such table: main.video_aliases").
CREATE INDEX IF NOT EXISTS idx_video_aliases_canonical ON video_aliases(canonical_key);

CREATE TABLE IF NOT EXISTS archive_jobs (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL CHECK (kind IN ('ingest','chat','transcribe','events')),
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'queued'
             CHECK (status IN ('queued','running','paused','done','failed')),
  progress   REAL NOT NULL DEFAULT 0,
  error      TEXT,
  priority   INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  heartbeat  TEXT
);
-- the (status, priority, created_at) index is created by
-- _ensure_jobs_priority AFTER the column migration — SCHEMA's executescript
-- runs before the rebuilds, so an index on a not-yet-migrated column would
-- fail on any legacy DB (CREATE INDEX resolves columns at definition time).

-- Per-channel/platform last-refresh time for the channel VOD index. The
-- videos table accumulates fetched channel lists forever (upsert-only);
-- snapshots decide when a background delta refresh is due.
CREATE TABLE IF NOT EXISTS channel_snapshots (
  platform    TEXT NOT NULL CHECK (platform IN ('youtube','twitch','kick')),
  channel_key TEXT NOT NULL,
  fetched_at  TEXT NOT NULL,
  PRIMARY KEY (platform, channel_key)
);

-- Archive-scheduler top-priority windows: a channel marked here (newly
-- added, or the user viewing its page) is processed ahead of the queued
-- older backlog until priority_until (ISO UTC) expires — bounded, so the
-- backlog can never starve permanently. channel_key is lowercased so the
-- scheduler's lower(channel) joins match YouTube @Handles too.
CREATE TABLE IF NOT EXISTS channel_priorities (
  platform       TEXT NOT NULL CHECK (platform IN ('youtube','twitch','kick')),
  channel_key    TEXT NOT NULL,
  priority_until TEXT NOT NULL,
  PRIMARY KEY (platform, channel_key)
);

-- Worker liveness: the transcribe worker stamps a heartbeat every poll
-- iteration; search enrichment checks worker_live() before enqueueing jobs
-- so the honest 'Indexing…' line never sits on a queue nobody consumes.
CREATE TABLE IF NOT EXISTS worker_heartbeats (
  tag TEXT PRIMARY KEY,
  at  TEXT NOT NULL,
  pid INTEGER
);

-- User-interaction focus: the item the user is currently looking at. The
-- worker consults this BEFORE claiming a transcribe job and gives the
-- focused video the queue while the rest wait (see services.queue_policy).
-- Rows expire on read (FOCUS_TTL_S) — a stale focus must never wedge the
-- queue, so a crash mid-session cannot leave a permanent hold.
CREATE TABLE IF NOT EXISTS user_focus (
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  focused_at TEXT NOT NULL,
  PRIMARY KEY (platform, video_id)
);
CREATE INDEX IF NOT EXISTS idx_user_focus_at ON user_focus(focused_at);

-- Real channel avatars, captured from payloads the app ALREADY fetches for a
-- channel (Kick /api/v2/channels user.profile_pic, Twitch GQL user.profileImageURL,
-- YouTube channel-tab thumbnails). A URL is never derived from a slug: if no
-- payload carried one, there is simply no row and the UI shows initials.
CREATE TABLE IF NOT EXISTS channel_avatars (
  platform   TEXT NOT NULL CHECK (platform IN ('twitch','kick','youtube')),
  channel    TEXT NOT NULL,   -- lowercase, @ stripped
  url        TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (platform, channel)
);

-- Human verdicts on detector-kept spans. The labelled population moment-tune
-- needs to argue in BOTH directions: `reject` spans are the evidence a
-- tightening rule would fire on, `keep` spans the evidence for loosening.
-- One verdict per span: a second call REPLACES the first (upsert), and
-- `unset` removes the row entirely.
CREATE TABLE IF NOT EXISTS moment_verdicts (
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  start_sec  REAL NOT NULL,
  end_sec    REAL NOT NULL,
  verdict    TEXT NOT NULL CHECK (verdict IN ('keep','reject','unset')),
  note       TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (platform, video_id, start_sec, end_sec)
);
""" + _RL_EVENT_DDL


def _data_dir_inputs() -> tuple[str, str, Optional[Path]]:
    """Every input that can change the data-root precedence answer.

    `VODRIP_DATA_DIR` (the env tier), `VODRIP_APP_DATA` (the root of the
    fallback tier) and `disk_hygiene._auto_data_dir` — the SECOND cache in
    the chain, pinned once the auto branch has probed the drives. Omitting
    that last one used to freeze the whole precedence at its first
    resolution: a later data-dir change fell through to a memo hit and the
    DB path never moved. The settings tier is deliberately absent — reading
    it is the cost this memo exists to remove, so
    `SettingsManager.save()` drops the memo instead.
    """
    from services import disk_hygiene  # lazy: keeps module import light

    return (
        os.environ.get("VODRIP_DATA_DIR", ""),
        os.environ.get("VODRIP_APP_DATA", ""),
        disk_hygiene._auto_data_dir,
    )


def _db_path() -> Path:
    override = os.environ.get("VODRIP_ARCHIVE_DB", "").strip()
    if override:
        return Path(override)
    # Gap 3a: data_dir() reads settings (a model_copy of the whole 12k-line
    # AppSettings) — re-resolving it on every DB touch made warm panel opens
    # scale with payload size. Memoized on the inputs above (cheap attribute
    # and env reads, no probing) + invalidated by SettingsManager.save()
    # (same lazy pattern as feature_registry), so the runtime data-disk pick
    # still rebinds via _init_schema's path compare.
    global _DB_PATH_MEMO
    key = _data_dir_inputs()
    if _DB_PATH_MEMO is not None and _DB_PATH_MEMO[0] == key:
        return _DB_PATH_MEMO[1]
    from services.disk_hygiene import data_dir  # lazy: keeps module import light

    path = data_dir() / "archive.db"
    # Re-read the inputs AFTER resolving: the auto branch populates
    # disk_hygiene._auto_data_dir as a side effect, and the key must
    # describe the state that produced `path` — storing the pre-resolution
    # witness would cost one pointless memo miss on the next call.
    _DB_PATH_MEMO = (_data_dir_inputs(), path)
    return path


_DB_PATH_MEMO: tuple[tuple[str, str, Optional[Path]], Path] | None = None


def invalidate_db_path_cache() -> None:
    """Drop the memoized DB path (settings save / tests)."""
    global _DB_PATH_MEMO
    _DB_PATH_MEMO = None


def _migrate_db_to_data_dir(target: Path) -> None:
    """One-time move of the DB (and sidecars) to the configured data disk.

    Runs before the first connection opens at a new data_dir: if a DB exists
    at the default app-data location and the target is elsewhere, copy
    archive.db (+ -wal/-shm) and the whisper resume manifests so the switch
    is seamless. Idempotent — no-op when nothing to move or target exists.
    """
    # An explicit VODRIP_ARCHIVE_DB override means "use exactly this file":
    # test/CLI scratch DBs must start EMPTY, never seeded from the real
    # appdata archive. A fresh scratch target otherwise satisfies every
    # migration condition, so the worker would claim real user jobs from it.
    if os.environ.get("VODRIP_ARCHIVE_DB", "").strip():
        return
    src_dir = _settings._get_appdata_dir()
    if src_dir == target.parent:
        return
    src = src_dir / "archive.db"
    if not src.exists() or target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = src_dir / f"archive.db{suffix}"
        if p.exists():
            shutil.copy2(p, target.parent / f"archive.db{suffix}")
    src_manifest = src_dir / "whisper_manifest"
    if src_manifest.is_dir():
        shutil.copytree(src_manifest, target.parent / "whisper_manifest", dirs_exist_ok=True)


# Write-path lock: guards every WRITE transaction (execute, insert_messages,
# dedupe_messages, the *_embeddings/stamp paths) AND the brief schema-ready
# check. RLock (not Lock) because query()/execute() call get_conn() from inside
# locked regions, which re-enters the lock. Reads do NOT hold this lock across
# a query — each thread owns a private READ connection (see _get_read_conn).
# --- WAL space hygiene -------------------------------------------------------
#
# MEASURED 2026-11-01 on this box: H:\VOD.RIP-data\archive.db-wal was 3.64 GB
# while its live frame count was 766 (PRAGMA wal_checkpoint(PASSIVE) answered
# busy=0 log=766, i.e. nothing was pinning it). A WAL that size is not lost
# data — it is the file's HIGH-WATER MARK: SQLite resets the header after a
# checkpoint but never shrinks the file, so one heavy insert burst leaves
# gigabytes allocated until a TRUNCATE checkpoint runs, and that only happens
# in _init_schema when the freelist ALSO outgrew 10% (a VACUUM). Measured
# `PRAGMA wal_checkpoint(TRUNCATE)` on the growth file: instant, plain
# connection, reclaimed 3.64 GB — H: free went 35.0 -> 38.7 GB. On a volume
# that also holds the owner's games (H:\Riot Games, H:\SteamLibrary) that is
# space the owner cannot get back any other way.
#
# The pass below is the missing half: check the FILE, not the freelist. It
# truncates only when no reader is pinning the WAL (a TRUNCATE that has to
# wait for readers was measured at 10,914 ms on this same file — see the
# boot comment in _init_schema), and it is rate-limited so a burst that
# regrows the WAL is truncated once, not per write.
_WAL_TRUNCATE_THRESHOLD_BYTES = int(
    float(os.environ.get("VODRIP_WAL_TRUNCATE_MB", "256") or 256) * 1024 * 1024
)
_WAL_HYGIENE_PERIOD_S = float(os.environ.get("VODRIP_WAL_HYGIENE_PERIOD_S", "60") or 60.0)
# Never wait long for a checkpoint lock: this runs every 60 s and a wait here is
# the same wait every writer behind it pays.
_WAL_HYGIENE_BUSY_S = 1.0
_wal_hygiene_started = False

# How long a connection spins on a BUSY peer before giving up, in MILLISECONDS.
#
# The default is 15 s, not the 10 s this module used to hard-code, because the
# contention is CROSS-PROCESS and this box runs five processes on one archive
# file (app, worker, archive_transcribe, background_server, plus a probe).
# `_lock` only serializes writers INSIDE one process; between processes SQLite's
# busy handler is the only arbiter. MEASURED 2026-11-26 on the live
# H:\VOD.RIP-data\archive.db: a continuous write-lock-busy window from 14:24:04
# to 14:24:29 — ~25 s, longer than the old 10 s timeout — and
# `dedupe_messages`' deep pass measured 546.8 s in ONE transaction. 15 s covers
# the observed ordinary holds; the long ones are fixed at their source (bounded
# transactions, see dedupe_messages/insert_transcript) rather than by waiting
# longer for them.
#
# Overridable so a test can compress it, never so production can grow it: a
# larger number here is a slower failure, not a fix.
_BUSY_TIMEOUT_MS = int(os.environ.get("VODRIP_SQLITE_BUSY_TIMEOUT_MS", "15000") or 15000)

# --- Unattended VACUUM policy ------------------------------------------------
#
# A full VACUUM copies the WHOLE database into a temp file beside it. On this
# project's archive that is MEASURED 2026-11-24 as 17.23 GiB
# (page_count 4 516 462 x 4096 B = the file size, freelist_count 0), i.e. a
# second ~18 GiB write on the volume the owner's interactive work waits
# behind. Two boot paths could issue it: the freelist gate below (fires when
# free pages exceed 10 % of the file) and the one-time legacy-FTS rebuild.
# Neither may spend that write without proving it can pay for it and that
# there is something to reclaim, so both go through `_vacuum_decision`.
VACUUM_MAX_GB_ENV = "VODRIP_VACUUM_MAX_GB"
_VACUUM_TEMP_HEADROOM = 1.10  # temp copy + WAL frames on top of the file


def _vacuum_decision(
    *, freelist: int, file_bytes: int, free_bytes: int, max_gb: Optional[float] = None
) -> tuple[bool, str]:
    """May an UNATTENDED VACUUM run here? ``(allowed, reason)``.

    Refusals are the useful answers: they are printed with the numbers that
    produced them, so a future reader cannot mistake "skipped" for "clean".
    """
    if freelist <= 0:
        return False, "freelist is empty — a VACUUM would rewrite the file for 0 bytes"
    need = int(file_bytes * _VACUUM_TEMP_HEADROOM)
    if free_bytes < need:
        return False, (
            f"needs {need / 1024**3:.1f} GiB free for the temp copy, volume has "
            f"{free_bytes / 1024**3:.1f} GiB"
        )
    cap_gb = max_gb
    if cap_gb is None:
        try:
            cap_gb = float(os.environ.get(VACUUM_MAX_GB_ENV, "2") or 2.0)
        except ValueError:
            cap_gb = 2.0
    if cap_gb > 0 and file_bytes > cap_gb * 1024**3:
        return False, (
            f"file is {file_bytes / 1024**3:.2f} GiB, above the {cap_gb:.0f} GiB "
            f"unattended-VACUUM cap ({VACUUM_MAX_GB_ENV}); free pages are reused "
            "by the next writes instead"
        )
    return True, "freelist, headroom and size cap all allow it"


def _try_reclaim_freed_pages(conn: sqlite3.Connection, *, why: str) -> None:
    """VACUUM + checkpoint ONLY when `_vacuum_decision` allows it.

    Called from the two boot paths that used to run VACUUM unconditionally
    once their own gate passed. Never raises: reclaiming space is hygiene, and
    a refusal is logged with its numbers.
    """
    try:
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        path = _conn_path or _db_path()
        file_bytes = os.path.getsize(path) if os.path.exists(path) else 0
        free_bytes = shutil.disk_usage(os.path.dirname(str(path)) or ".").free
    except (sqlite3.Error, OSError):
        logger.debug("archive_db: VACUUM policy could not read its inputs", exc_info=True)
        return
    allowed, reason = _vacuum_decision(
        freelist=freelist, file_bytes=file_bytes, free_bytes=free_bytes
    )
    if not allowed:
        logger.info(
            "archive_db: VACUUM skipped (%s): %s [pages=%d freelist=%d file=%.2f GiB free=%.1f GiB]",
            why, reason, page_count, freelist, file_bytes / 1024**3, free_bytes / 1024**3,
        )
        return
    try:
        conn.execute("VACUUM")
        # In WAL mode VACUUM rewrites through the -wal, so the main file only
        # shrinks once the new frames are checkpointed back. Drain passively
        # first, then TRUNCATE only when nothing is pinning the WAL — TRUNCATE
        # on a busy file is the 10 s stall.
        busy, _log_frames, _moved = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if not busy:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logger.info(
            "archive_db: VACUUM ran (%s): reclaimed %d free pages from %.2f GiB",
            why, freelist, file_bytes / 1024**3,
        )
    except sqlite3.Error:
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)


def wal_hygiene_once(
    path: Optional[Path] = None, threshold: Optional[int] = None
) -> int:
    """Truncate a WAL file that outgrew its high-water mark; return bytes freed.

    Returns 0 when the file is under the threshold, absent, or when a reader
    still pins the WAL (the next pass retries). Never raises: this is disk
    hygiene, not correctness — the data is already in the main database after
    the PASSIVE checkpoint.
    """
    target = Path(path) if path is not None else _db_path()
    wal = Path(str(target) + "-wal")
    try:
        before = wal.stat().st_size
    except OSError:
        return 0
    limit = int(threshold if threshold is not None else _WAL_TRUNCATE_THRESHOLD_BYTES)
    if before < limit:
        return 0
    try:
        conn = sqlite3.connect(str(target), timeout=_WAL_HYGIENE_BUSY_S)
        # A checkpoint that cannot take the lock answers `busy=1` instead of
        # raising, so the busy handler only needs to cover the file open. Kept
        # SHORT on purpose: this runs every 60 s and must never be the reason a
        # writer waits — measured 2026-11-26, a TRUNCATE against a pinned WAL
        # burned its whole 5 s timeout and returned nothing.
        conn.execute(f"PRAGMA busy_timeout={int(_WAL_HYGIENE_BUSY_S * 1000)}")
    except sqlite3.Error:
        return 0
    try:
        busy, _log, _moved = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if busy:
            return 0
        busy, _log, _moved = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            return 0
    except sqlite3.Error:
        return 0
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    try:
        after = wal.stat().st_size
    except OSError:
        return before
    return max(0, before - after)


def _ensure_wal_hygiene() -> None:
    """Start the one WAL-space watcher this process will ever have."""
    global _wal_hygiene_started
    if _wal_hygiene_started:
        return
    _wal_hygiene_started = True

    def _loop() -> None:
        while True:
            time.sleep(_WAL_HYGIENE_PERIOD_S)
            try:
                freed = wal_hygiene_once()
                if freed:
                    logger.info(
                        "WAL truncated: reclaimed %.1f MB of archive.db-wal "
                        "(threshold %.0f MB)",
                        freed / (1024 * 1024),
                        _WAL_TRUNCATE_THRESHOLD_BYTES / (1024 * 1024),
                    )
            except Exception:  # disk hygiene never breaks the app
                logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)

    threading.Thread(target=_loop, daemon=True, name="wal-hygiene").start()


_lock = threading.RLock()
# INIT-ONLY lock: serializes the one-time executescript(SCHEMA),
# _migrate_fts_contentless, _migrate_db_to_data_dir so concurrent reader and
# writer threads never race `_schema_ready`. Acquired ONLY inside
# _ensure_schema_ready, which already holds _lock — lock order is always
# _lock -> _init_lock, never inverted (both acquire _lock first).
_init_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None   # shared WRITE connection
_conn_path: Optional[str] = None
_schema_ready = False
# worker_heartbeats gained a pid column for daemon take-over detection
# (ALTER applied lazily on first heartbeat with a pid).
_HB_PID_COL = False
# Last time worker_heartbeat() told a reader its stamp was skipped. Workers
# stamp per poll iteration, so the receipt is rate-limited to one line a
# minute — the first skip is always written.
_HB_SKIP_WARN_AT = 0.0
# Per-thread READ connections. query() uses one connection per thread so a long
# read (search, _phrase_span_rows full-table scan, chat_window) neither
# serializes against other readers nor blocks on the write path's _lock. The
# shared _conn above is NEVER handed to a reader.
_local = threading.local()
# Every connection _open_conn hands out, so close_connections() can release the
# WHOLE set. threading.local values are only reachable from the thread that set
# them: a worker/pool thread that opened a read connection and is still alive at
# shutdown leaves a handle this module can otherwise not name. Registry under
# _conns_lock (appended on open, drained on close) so teardown does not depend on
# enumerating threads.
_conns_lock = threading.Lock()
_conns: list[sqlite3.Connection] = []
# Name of the thread that opened the most recent connection. DIAGNOSIS ONLY.
# `close_connections()` is a documented RELEASE (see its docstring): the very
# next read from any live thread re-opens, so "a connection is live right after
# the lifespan's shutdown" is a true observation that says nothing about
# whether the shutdown ran. Any arm asserting on post-shutdown state has to be
# able to say WHO opened it rather than call the observation a defect
# (backend/tests/test_app_lifespan_dispose.py measures exactly this).
_last_opener = ""
# Bumped by close_connections() so a thread whose thread-local read connection
# was closed underneath it re-opens instead of handing back a dead handle.
_conn_gen = 0

# --- hot-read snapshot -------------------------------------------------------
#
# The heartbeat/watchdog/transcribe/scheduler readers poll the SAME few rows
# (worker liveness, pending work, channel-snapshot ages, priority windows) far
# more often than those rows change. Left uncached, each poll thread opens its
# own read cursor and the shared WAL is hammered with identical SELECTs (the
# measured ~206k read ops/s). A tiny TTL snapshot coalesces concurrent readers
# onto one query per window and is invalidated the moment ANY write lands, so
# it can never serve a value a caller could have observed before its own write.
_SNAPSHOT_TTL_S = float(os.environ.get("VODRIP_DB_SNAPSHOT_TTL_S", "2.0") or 2.0)
_snapshot_lock = threading.Lock()
_snapshot: dict[str, tuple[float, Any]] = {}
_snapshot_stats = {"hits": 0, "misses": 0}
# Total SQL reads issued through query() — the before/after metric for the
# consolidation (exposed via read_ops_total()).
_read_ops = 0
_read_ops_lock = threading.Lock()

# Opt-in slow-read diagnostic, in MILLISECONDS. Unset or 0 disables it, which
# is the default: query() then takes the fast path above and never touches a
# clock. Set VODRIP_SLOW_QUERY_MS=250 to log every read that slow or worse.
_SLOW_QUERY_MS = int(os.environ.get("VODRIP_SLOW_QUERY_MS") or 0)


def _snapshot_get(key: str, ttl: float, producer):
    """Return a cached value for *key*, or produce and cache it.

    ttl <= 0 (or VODRIP_DB_SNAPSHOT_TTL_S=0) disables the snapshot entirely.
    The producer runs OUTSIDE the lock so a slow query never serializes other
    readers; a benign race (two producers on a cold key) costs one extra query,
    never a wrong answer."""
    global _read_ops
    if _SNAPSHOT_TTL_S <= 0 or ttl <= 0:
        return producer()
    now = time.monotonic()
    with _snapshot_lock:
        ent = _snapshot.get(key)
        if ent is not None and now - ent[0] < ttl:
            _snapshot_stats["hits"] += 1
            return ent[1]
    value = producer()
    with _snapshot_lock:
        _snapshot[key] = (time.monotonic(), value)
        _snapshot_stats["misses"] += 1
    return value


def invalidate_snapshot() -> None:
    """Drop every cached hot-read value. Called from execute() after a write."""
    with _snapshot_lock:
        _snapshot.clear()


def snapshot_stats() -> dict:
    """Diagnostics: snapshot hit/miss counters and the read-ops total."""
    with _snapshot_lock:
        stats = dict(_snapshot_stats)
    stats["read_ops_total"] = read_ops_total()
    stats["ttl_s"] = _SNAPSHOT_TTL_S
    return stats


def read_ops_total() -> int:
    """Total SQL reads issued through query() (the consolidation metric)."""
    with _read_ops_lock:
        return _read_ops


# Page cache for the per-thread READ connections, in KiB (SQLite negative
# cache_size = KiB). MEASURED 2026-11-26 on the live 19 GB archive.db: 16
# threads each ran an FTS `messages` scan over their own read connection and
# held it open. The writer's 128 MB cache (-131072, see _open_conn) applied to
# ALL of them cost 236.6 MB private commit; the same 16 reads at -8192 cost
# 175.3 MB, and at -2048 the whole set fits in ~15 MB. The API process runs
# 184-220 threads (measured: 220 at 1 201 MB private, ceiling 900), so the
# reader cache is the one number that scales with threads and it must be small.
# 8 MB is 4x the SQLite default and 16x smaller than the writer's, still far
# above the working set of a single indexed lookup.
_READ_CACHE_KIB = -8192
# The writer's page cache: one connection, so its 128 MB is a bounded single
# cost (measured the working set of a bulk ingest — see _open_conn).
_WRITE_CACHE_KIB = -131072


def _open_conn(
    path: Path, *, cache_kib: int = _READ_CACHE_KIB, read_only: bool = False
) -> sqlite3.Connection:
    """Open a fresh WAL connection, re-applying PER-CONNECTION pragmas.

    busy_timeout / synchronous are per-connection settings (only journal_mode
    is persisted in the file), so every new connection — the shared write conn
    and each per-thread read conn — must re-assert them. *cache_kib* bounds
    the page cache: the shared write connection passes the writer's larger
    budget explicitly; every per-thread reader gets _READ_CACHE_KIB.

    ``read_only`` marks a per-thread READ connection with ``query_only=1``, so a
    write that ever reaches one of them fails as "attempt to write a readonly
    database" instead of opening a transaction on a connection that never
    commits — which holds the write lock until the process dies (MEASURED
    2026-11-26: five processes, `busy_timeout=10000`, and a 25 s write-lock
    window; every read connection was write-capable).

    ORDER MATTERS: ``busy_timeout`` is installed FIRST so the ``journal_mode``
    statement is governed by it too — a legacy rollback-journal archive really
    does take the exclusive lock there, and a timer installed AFTER cannot cover
    the statement that needed it."""
    # check_same_thread=False: workers (archive_transcribe, chat backfill,
    # chat sinks) call into this module from pool threads. Read connections
    # are thread-local (one per thread); the shared write connection is
    # serialized by _lock. `timeout=` is what pysqlite turns into the busy
    # handler at connect time; the PRAGMA below re-asserts the same number so
    # the two can never drift.
    conn = sqlite3.connect(
        str(path), timeout=_BUSY_TIMEOUT_MS / 1000.0, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    if read_only:
        conn.execute("PRAGMA query_only=1")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    # MEASURED 2026-11-10 03:2xZ: the transcribe child held this 12.2 GB file open
    # and pulled 38.3 MB/s of READS plus 36.3 MB/s of WRITES for a whole 20 s
    # window (the watcher's own stutter DM ranked the tree first on io). The
    # default page cache is 2 MB, so every probe against idx_transcripts_video
    # and every FTS trigger page went to disk on a file that no longer fits in
    # anything but RAM. 128 MB is the writer's working set for one video's row
    # set; it is bounded (one shared write connection) and it does not touch the
    # thread-local READ connections, whose count grows with the thread count.
    # The READ side defaults to _READ_CACHE_KIB (8 MB) — the cap that keeps
    # 200+ threads from paying 128 MB each.
    conn.execute(f"PRAGMA cache_size={cache_kib}")
    # BOUND THE WAL (measured 2026-11-10, watcher dm-7de6682d9ef91cc91b80): the
    # WAL was found at 15.7 GB during a bulk ingest with `journal_size_limit=-1`,
    # i.e. nothing capped it but wal_autocheckpoint's 1000-page trigger and the
    # TRUNCATE that follows. A commit window that big is a correctness risk as
    # well as a volume one: a checkpoint that cannot finish leaves readers on a
    # 15.7 GB WAL (10.9 s TRUNCATE measured). 512 MB is 25x the WAL that was
    # resident when this landed (20 MB), so ordinary traffic never pays a
    # checkpoint; a bulk ingest checkpoints at a bound instead of at the
    # pagefile's mercy.
    conn.execute("PRAGMA journal_size_limit=536870912")
    # Name the opener BEFORE the registry append, so a reader that finds the
    # connection can always name the thread that made it (see _last_opener).
    # DEBUG: one line per connection, and connections are rare by design.
    global _last_opener
    _last_opener = threading.current_thread().name
    logger.debug("archive_db: opened conn thread=%s path=%s", _last_opener, path)
    with _conns_lock:
        _conns.append(conn)
    return conn


def last_open_thread() -> str:
    """Name of the thread that opened the most recent connection ("" if none).

    Exists for teardown arms: `close_connections()` releases, so a connection
    that is live after a shutdown belongs to whichever thread read next, and the
    honest assertion is about that thread, not about a state that re-forms."""
    return _last_opener


def _init_schema() -> None:
    """One-time DDL + migrations on the shared WRITE connection.

    Call with _lock AND _init_lock both held (via _ensure_schema_ready).
    Idempotent: the executescript uses CREATE IF NOT EXISTS and every _ensure_*
    migration guards on PRAGMA table_info, so re-running is a no-op.

    The path-rebind logic lives here (tests repoint VODRIP_ARCHIVE_DB at fresh
    scratch DBs per suite): when the resolved path differs from the cached one,
    the old connection is dropped and migrations re-run against the new DB."""
    global _conn, _conn_path, _schema_ready
    path = _db_path()
    # Tracks whether the fresh-open branch below already ran the CREATE
    # script, so the guarded block at the bottom does not run it a 2nd time.
    # _schema_ready is only cleared at the path-rebind (which also nils _conn
    # and therefore re-enters the fresh-open branch) and set True at the very
    # end, so the bottom executescript is redundant on every path.
    schema_applied = False
    if _conn is not None and _conn_path != str(path):
        _retire_conn(_conn)
        _conn = None
        _schema_ready = False
    if _conn is None:
        _conn_path = str(path)
        # A (re)open means the file behind this path may be a different
        # archive entirely (test suites rebind VODRIP_ARCHIVE_DB, the data
        # dir moves). Retire every path-keyed memo, exactly like the
        # rowcount/vocab caches, so nothing survives across the swap.
        _bump_search_gen()
        # The tally cache is keyed by (platform, channel) and holds an aggregate
        # read from THIS file; a rebound path can be a different archive. Local
        # import: channel_language imports this module.
        try:
            from services.channel_language import reset_tally_cache

            reset_tally_cache()
        except Exception as _swallowed:  # noqa: BLE001 - a rebind must never fail on a cache reset
            logger.debug("tally cache reset skipped: %s", _swallowed)
        _migrate_db_to_data_dir(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _conn = _open_conn(path, cache_kib=_WRITE_CACHE_KIB)
        _conn.executescript(SCHEMA)
        schema_applied = True
        _conn.commit()
        # Disk hygiene (fresh open only): checkpoint a stale -wal left by a
        # killed process. PASSIVE, never TRUNCATE: TRUNCATE has to wait for
        # EVERY reader to drain first, and a live archive always has one (the
        # app's own worker, a second VOD.RIP process, a read-only probe), so it
        # spins for the whole busy_timeout and then gives up having moved
        # nothing. Measured 2026-10-20 against H:\VOD.RIP-data\archive.db:
        # PRAGMA wal_checkpoint(TRUNCATE) took 10,914 ms and answered
        # (busy=1, log=209, checkpointed=0) - eleven seconds of boot cost for
        # zero frames moved. PASSIVE takes whatever no reader is pinning and
        # returns at once; the rest is checkpointed by the next writer.
        try:
            _busy, _log_frames, _moved = _conn.execute(
                "PRAGMA wal_checkpoint(PASSIVE)"
            ).fetchone()
            if _moved:
                logger.debug(
                    "startup checkpoint moved %d/%d WAL frames", _moved, _log_frames
                )
        except sqlite3.Error:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
        # The file-size half of the same problem: a WAL that grew during a
        # burst stays gigabytes large forever without this watcher (measured
        # 3.64 GB at 766 live frames, 2026-11-01).
        _ensure_wal_hygiene()
        # Then VACUUM when the freelist outgrows 10% of the file (heavy
        # insert/delete churn). VACUUM needs exclusivity, so it fails fast on a
        # live DB and is retried next start - unlike the checkpoint above, it is
        # never attempted while another writer holds the file. The size/headroom
        # decision lives in _try_reclaim_freed_pages: on a 17 GiB archive a full
        # rewrite is refused unless it can pay for its own temp copy.
        try:
            page_count = _conn.execute("PRAGMA page_count").fetchone()[0]
            freelist = _conn.execute("PRAGMA freelist_count").fetchone()[0]
            if page_count > 0 and freelist > page_count // 10:
                _try_reclaim_freed_pages(_conn, why="freelist > 10% of pages")
        except sqlite3.Error:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    if not _schema_ready:
        if not schema_applied:
            # Only reachable if _conn was already open but the schema was not
            # marked ready (a defensive path; the fresh-open branch above
            # already applied SCHEMA on the normal boot). Keep it for safety.
            _conn.executescript(SCHEMA)
        # F6: drop the orphaned broken view from the live DB. A one-time bad
        # call to _load_vocab_uncached("messages_fts") built
        #   CREATE VIRTUAL TABLE messages_fts_vocab USING fts5vocab(messages_fts_fts,'row')
        # (reference to a NON-EXISTENT messages_fts_fts), so querying it
        # raised "no such fts5 table". IF NOT EXISTS on the next good run
        # could never repair it; DROP here reclaims the name. Idempotent.
        try:
            _conn.execute("DROP TABLE IF EXISTS messages_fts_vocab")
        except sqlite3.Error:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
        _ensure_kind_column(_conn)
        _ensure_kind_check_includes_stream(_conn)
        _ensure_channel_columns(_conn)
        _ensure_content_sha_column(_conn)
        _ensure_broadcast_type_column(_conn)
        _ensure_channel_language_column(_conn)
        _repair_channel_language_names(_conn)
        _ensure_original_columns(_conn)
        _ensure_captions_unavailable_column(_conn)
        _ensure_captions_unavailable_kind_column(_conn)
        _ensure_vod_unavailable_columns(_conn)
        _ensure_transcript_kind_column(_conn)
        _ensure_original_failed_column(_conn)
        _ensure_lang_column(_conn)
        _ensure_spam_column(_conn)
        _ensure_message_color_column(_conn)
        _ensure_message_display_name_column(_conn)
        _ensure_jobs_kind_events(_conn)
        _ensure_jobs_priority(_conn)
        _ensure_jobs_kind_chat(_conn)
        _ensure_jobs_heartbeat_column(_conn)
        _ensure_jobs_retry_columns(_conn)
        _ensure_jobs_work_heartbeat_column(_conn)
        _ensure_jobs_worker_pid_column(_conn)
        _ensure_worker_heartbeat_pid_column(_conn)
        _ensure_jobs_stall_count_column(_conn)
        _ensure_jobs_status_paused(_conn)
        _ensure_jobs_video_lookup_index(_conn)
        _ensure_rate_limit_events(_conn)
        _ensure_youtube_channel_outcomes_table(_conn)
        # Older builds wrapped every short words_json value in a raw marker.
        # That added one byte even to the common empty array. Keep reading
        # those rows, but remove the insert trigger that recreated the overhead.
        _conn.execute("DROP TRIGGER IF EXISTS transcripts_words_json_default_ai")
        rebuilt = _migrate_fts_contentless(_conn)
        # One-time data migrations on transcripts (entity + lang backfill).
        # Runs after the FTS rebuild so the current trigger set re-indexes.
        # Gated on user_version HERE, not inside the function: step (1) is a
        # full-corpus leading-wildcard scan, so it is paid once per database at
        # boot rather than on every process start. _migrate_transcript_data
        # itself stays ungated (and idempotent) so a direct call made after boot
        # still migrates legacy-shaped rows.
        if _conn.execute("PRAGMA user_version").fetchone()[0] < _TRANSCRIPT_MIGRATION_VERSION:
            _migrate_transcript_data(_conn)
        _conn.commit()
        if rebuilt:
            # Legacy index rebuilds leave the old FTS shadow-table pages on
            # the freelist. VACUUM only when the policy allows it: on this
            # archive (17.23 GiB) a full rewrite costs a second ~18 GiB write,
            # and the freed pages are reused by the next inserts anyway.
            _try_reclaim_freed_pages(_conn, why="legacy FTS rebuild")
        _schema_ready = True


# A lock wait this long is the 10 s wedge starting; warn at well under it so the
# log shows the approach, not only the arrival.
_SLOW_LOCK_WARN_MS = 250.0


def _ensure_schema_ready() -> None:
    """Guarantee the shared write connection is open and schema-migrated.

    Lock order _lock -> _init_lock (never inverted): writers funnel through
    here, so the one-time migration ALTERs never run twice and a reader never
    observes a half-migrated DB.

    Fast path (no locks): once _schema_ready is True for the current path it
    is never reset while that path stays active (the rebind in _init_schema
    clears the flag BEFORE assigning the new _conn_path), so the two plain
    reads below can only skip when the schema is fully committed. Without
    this, every fresh thread's first read serialises behind _lock — and a
    WAL-busy write holds _lock while sqlite spins busy_timeout (10s) — so
    even off-loop readers would wedge behind it (the dev-backend wedge)."""
    if _schema_ready and _conn_path == str(_db_path()):
        return
    # MEASURE THE WEDGE. A fresh thread first read takes _lock, and a WAL-busy
    # write holds _lock while sqlite spins the 10 s busy_timeout, so this call
    # can park for the full timeout. Measured 2026-10-15 in the frozen v1.0.60:
    # two /api/preview/hls/.../master.m3u8 requests took EXACTLY 10004 ms while
    # every other one took 6-9 ms. Until now that wait left no trace anywhere,
    # which is why it took a per-request breakdown to find at all.
    _wait0 = time.perf_counter()
    with _lock:
        _waited = (time.perf_counter() - _wait0) * 1000.0
        if _waited >= _SLOW_LOCK_WARN_MS:
            logger.warning(
                "archive_db: _ensure_schema_ready waited %.0f ms for _lock "
                "(thread first read behind a WAL-busy writer?) path=%s",
                _waited,
                _conn_path,
            )
        with _init_lock:
            _init_schema()


def get_conn() -> sqlite3.Connection:
    """Return the shared WRITE WAL connection, schema-ready.

    The cache is keyed on the resolved DB path: if VODRIP_ARCHIVE_DB (or the
    appdata dir) changes at runtime — test modules rebind it per suite — the
    old connection is dropped and a fresh one for the new path is opened.
    In production the path never changes, so this is a no-op there.

    Callers holding _lock (execute, insert_messages, ...) call this directly;
    it re-enters _lock via _ensure_schema_ready (RLock). Callers MUST hold
    _lock before issuing a write on the returned connection. Long reads go
    through query(), which uses a per-thread read connection instead."""
    _ensure_schema_ready()
    return _conn


def _get_read_conn() -> sqlite3.Connection:
    """Per-thread READ connection (WAL), schema-ready.

    Each thread gets its own connection so concurrent reads never serialize on
    _lock and a long read (search, _phrase_span_rows LIKE scan, chat_window)
    never blocks the write path. Cached in threading.local keyed on the
    resolved DB path, so a test rebinding VODRIP_ARCHIVE_DB reopens against the
    new DB.

    The schema-ready check runs ONCE per thread per DB path (the fast path
    below returns the cached connection without touching any lock), so steady-
    state reads are lock-free. busy_timeout/synchronous are re-applied on every
    fresh connection (_open_conn). close_connections() bumps the connection
    generation, so a thread-local cached across that call re-opens instead of
    handing back a closed handle."""
    path = str(_db_path())
    conn = getattr(_local, "read_conn", None)
    conn_path = getattr(_local, "read_conn_path", None)
    # The gen check is what makes close_connections() safe: a thread whose
    # connection was closed underneath it still finds its (dead) handle in the
    # thread-local, and must re-open instead of returning it.
    if conn is not None and conn_path == path and getattr(_local, "read_conn_gen", 0) == _conn_gen:
        return conn
    _ensure_schema_ready()  # slow path: rebind/reopen — serialize schema init
    if conn is not None:
        _retire_conn(conn)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # read_only=True: PRAGMA query_only=1. A read connection that can write is
    # a write lock waiting to leak — it never commits, so one stray DML holds
    # the lock for the life of the process (measured 2026-11-12, and the shape
    # `query()` now routes away from). With query_only the same statement fails
    # loudly instead of poisoning every other writer.
    conn = _open_conn(p, read_only=True)
    _local.read_conn = conn
    _local.read_conn_path = path
    _local.read_conn_gen = _conn_gen
    return conn


def _retire_conn(conn: sqlite3.Connection) -> None:
    """Close one connection and drop it from the shutdown registry."""
    with _conns_lock:
        try:
            _conns.remove(conn)
        except ValueError:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    try:
        conn.close()
    except sqlite3.Error:
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)


def close_connections() -> int:
    """Close EVERY connection this module holds and return how many closed.

    The app process lives forever and never needs this; the TEST process does:
    the module-level write conn plus one read conn per thread that ever called
    query() keep the sqlite file OPEN, and on Windows an open file cannot be
    unlinked — so a scratch dir holding archive.db could not be deleted at
    session end, leaking one dir per run (the warning in backend/conftest.py
    was built on top of that leak). Idempotent, and safe to call while another
    thread is mid-query: the loser gets sqlite3.ProgrammingError, not a
    corrupted handle, because every path re-opens on the next call.

    Must run BEFORE the directory is deleted, hence the reaper's session-end
    ordering in backend/conftest.py.
    """
    global _conn, _conn_path, _schema_ready, _conn_gen
    with _lock:  # blocks writers; readers are lock-free by design
        with _conns_lock:
            conns = list(_conns)
            _conns.clear()
            # The count memo keys on connection handles; dropping it here is
            # what lets this function's callers delete a scratch DB dir.
            _COUNT_MEMO.clear()
            _conn_gen += 1  # stale thread-locals must re-open, not return a corpse
        _conn = None
        _conn_path = None
        _schema_ready = False
        _local.read_conn = None
        _local.read_conn_path = None
        closed = 0
        for conn in conns:
            try:
                conn.close()
                closed += 1
            except sqlite3.Error:
                logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    return closed


def _ensure_kind_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.kind (vod|clip|short|live|stream, 'vod' default).

    Safe on pre-kind DBs: ADD COLUMN with NOT NULL DEFAULT is immediate and
    backfills existing rows with 'vod'. PRAGMA table_info guard makes repeated
    calls (re-imports, reloads) no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "kind" not in cols:
        conn.execute(
            "ALTER TABLE videos ADD COLUMN kind TEXT NOT NULL DEFAULT 'vod'"
            " CHECK (kind IN ('vod','clip','short','live','stream','video'))"
        )


_VIDEO_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_videos_channel ON videos(channel)",
    "CREATE INDEX IF NOT EXISTS idx_videos_canonical ON videos(canonical_key)",
    # `dedupe_view()` reads five columns of EVERY video; as a covering index the
    # call goes from 4 898 ms to 62-110 ms on this box's 23 097-row archive.
    "CREATE INDEX IF NOT EXISTS idx_videos_dedupe"
    " ON videos(platform, video_id, canonical_key, channel, title)",
    "CREATE INDEX IF NOT EXISTS idx_video_aliases_canonical ON video_aliases(canonical_key)",
    # `idx_videos_channel` cannot serve `lower(channel) = lower(?)`, and that is
    # how EVERY channel-language read asks for a channel's rows. Measured on
    # this box's own archive (2026-11-09, 3 channels): one
    # `channel_language_tally` call took **7 997 / 13 145 / 15 148 ms**, i.e. a
    # full scan of `videos` + a nested join into `transcripts` per channel, per
    # platform, per channel page — the read burst the watcher measured at
    # 523-884 MB/s in `backend/run.py`. The expression index makes the same
    # comparison an index seek.
    "CREATE INDEX IF NOT EXISTS idx_videos_channel_lower"
    " ON videos(platform, lower(channel))",
)

# NOTE: idx_transcripts_lang is created inside _ensure_lang_column, NOT here.
# An earlier revision put a bare `CREATE INDEX ... ON transcripts(lang)` in the
# SCHEMA constant; on a legacy DB whose transcripts table predates the lang
# column, executescript(SCHEMA) raised "no such column: lang" and the module
# self-check died at import (the index ran before any migration could add the
# column). _ensure_lang_column runs on every fresh open and guards on
# PRAGMA table_info, so both fresh and migrated archives get the index safely.


def _ensure_kind_check_includes_stream(conn: sqlite3.Connection) -> None:
    """Rebuild videos once so its kind CHECK accepts 'stream'.

    The original CHECK (vod/clip/short/live) predates the recorded-broadcast
    kind, and SQLite cannot alter constraints in place — so the table is
    swapped via rename+copy when the stored DDL lacks 'stream'. The rebuild
    is safe for the FTS shadow tables: transcripts/messages link to videos by
    (platform, video_id) columns, never rowid. A crash mid-swap leaves
    videos_old behind; the next open restores it if the copy never landed.
    """
    def _recreate_indexes() -> None:
        # An index is only creatable over a table that exists. `IF NOT EXISTS`
        # does not save us: a legacy DB (or a migration fixture) with no
        # `video_aliases` table raised `no such table: main.video_aliases` out
        # of the videos rebuild, so the rebuild never finished (measured
        # 2026-11-11 in tests/test_archive_search_filters.py). Skip the
        # statements whose table is absent instead of failing the migration.
        present = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for sql in _VIDEO_INDEX_SQL:
            target = re.search(r" ON (\w+)\(", sql)
            if target and target.group(1) not in present:
                continue
            conn.execute(sql)

    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "videos_old" in tables:
        # Crash-leftover from a prior swap: restore when the new table is an
        # empty shell (copy never landed), else the leftover is dead weight.
        n_videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        n_old = conn.execute("SELECT COUNT(*) FROM videos_old").fetchone()[0]
        if n_videos == 0 and n_old > 0:
            conn.execute("DROP TABLE videos")
            conn.execute("ALTER TABLE videos_old RENAME TO videos")
            _recreate_indexes()
        else:
            conn.execute("DROP TABLE videos_old")
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='videos'"
    ).fetchone()
    ddl = (row[0] or "") if row else ""
    if not ddl or "'video'" in ddl:
        return
    _KIND_CHECK = "CHECK (kind IN ('vod','clip','short','live','stream','video'))"
    ddl = re.sub(r"CHECK \(kind IN \([^)]+\)\)", _KIND_CHECK, ddl, count=1)
    if "kind" not in ddl:
        # kind was added via ALTER TABLE (pre-kind DBs) — ALTER never touches
        # sqlite_master.sql, so the stored DDL lacks the column. Rebuild with
        # kind appended (same position ALTER would have used: last column).
        pk_idx = ddl.rfind("PRIMARY KEY")
        if pk_idx == -1:
            ddl = ddl.rstrip().rstrip(")").rstrip() + (
                ", kind TEXT NOT NULL DEFAULT 'vod'"
                " CHECK (kind IN ('vod','clip','short','live','stream','video')))"
            )
        else:
            ddl = ddl[:pk_idx] + (
                "  kind TEXT NOT NULL DEFAULT 'vod'"
                " CHECK (kind IN ('vod','clip','short','live','stream','video')),\n"
            ) + ddl[pk_idx:]
    conn.execute("ALTER TABLE videos RENAME TO videos_old")
    conn.execute(ddl)
    conn.execute("INSERT INTO videos SELECT * FROM videos_old")
    conn.execute("DROP TABLE videos_old")
    _recreate_indexes()


def _ensure_channel_columns(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add channel-view metadata columns to videos.

    The channel VOD index (upsert_channel_video) stores what the channel
    list payload needs — duration_string, views, thumbnail_url — so the
    list can be served straight from the disk index. Additive only; nothing
    is ever dropped or reset."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "duration_string" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN duration_string TEXT")
    if "views" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN views INTEGER")
    if "thumbnail_url" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN thumbnail_url TEXT")


def _ensure_content_sha_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.content_sha256 (content-dedup hash).

    The ingest path hashes each freshly written media file and stores the
    SHA-256 here; a second row with byte-identical content reuses the first
    row's archive_path instead of keeping a second copy. Additive only;
    NULL means "not yet hashed" (pre-dedup rows). PRAGMA table_info guard
    makes repeated calls no-ops. The index is created here (not in SCHEMA)
    so legacy DBs — where the column does not exist yet when SCHEMA's DDL
    runs — never see a CREATE INDEX on a missing column."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "content_sha256" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN content_sha256 TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_content_sha ON videos(content_sha256)"
    )


def _ensure_broadcast_type_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.broadcast_type (Twitch row type).

    Twitch's `user.videos` connection mixes ARCHIVE/HIGHLIGHT/UPLOAD in one
    list with no server-side filter, so a consumer asking for full broadcasts
    needs the type on the row (measured 2026-11-12: `naguura`'s newest 300 rows
    are 117 ARCHIVE + 180 HIGHLIGHT + 3 UPLOAD). NULL means "not learned yet" —
    older index rows predate the field, and a filtered read must treat NULL as
    unknown rather than as an archive. Additive only."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "broadcast_type" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN broadcast_type TEXT")


def _ensure_channel_language_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.channel_language (per-channel language).

    Owner of the per-channel language detection (WS-3): every video row of a
    channel carries the channel's language ('pt'/'en'/'es'/raw code, NULL =
    unknown). Populated at channel-fetch time from platform clues and by the
    transcript-evidence aggregation (services/channel_language.py). Additive
    only; PRAGMA table_info guard makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "channel_language" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN channel_language TEXT")


def _repair_channel_language_names(conn: sqlite3.Connection) -> None:
    """Idempotent repair: videos.channel_language holding a DISPLAY NAME.

    `normalize_language` used to keep the raw platform string, and Kick serves
    `livestream.language='Portuguese'`, so the live archive carries 1 152
    videos (5 channels) stamped 'portuguese' — a value no consumer understands:
    `_channel_lang_exclusion` only knows pt/en/es (the row-level language
    exclusion never fired for those channels) and
    `archive_transcribe._resolve_job_language` handed 'portuguese' to the ASR
    gate, which failed 3 transcribe jobs with "ASR unsupported: language
    'portuguese'". Stored shape moves to the code; distinct-value scan over a
    ~20k-row table, UPDATE only for names in the shared table."""
    rows = conn.execute(
        "SELECT DISTINCT lower(channel_language) FROM videos "
        "WHERE channel_language IS NOT NULL"
    ).fetchall()
    touched = 0
    for (value,) in rows:
        code = display_name_to_code(value)
        if code and code != value:
            touched += conn.execute(
                "UPDATE videos SET channel_language = ? WHERE lower(channel_language) = ?",
                (code, value),
            ).rowcount
    # COMMIT — the repair must be durable, not just visible on this connection.
    # `query()` reads on a PER-THREAD connection (see _get_read_conn), so an
    # uncommitted rewrite is invisible to every caller that reads back through
    # `query` while the write connection still holds the transaction; measured
    # 2026-11-09 by the WS-3 test that sets 'portuguese' and asserts the stored
    # shape is 'pt' — it read the old value back through `query`. The open path
    # happened to commit right after, which is why this never showed in
    # production.
    if touched:
        conn.commit()


def _ensure_original_columns(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.original_title / original_language.

    WS-4: YouTube localizes titles to the viewer's hl (the channel walk's
    yt-dlp default is en), so the stored title of a PT channel may be an
    auto-translated English copy. These columns hold the original
    (hl-free fetch) title and its caption-derived language. Plain nullable
    TEXT columns — ALTER ADD COLUMN matches _ensure_channel_columns; the
    table-rebuild pattern (_ensure_kind_check_includes_stream) is only
    needed when a CHECK constraint must widen, which is not the case here.
    The rebuild runs BEFORE this migration in get_conn, so its
    `INSERT INTO videos SELECT * FROM videos_old` never sees the new
    columns at a different position. PRAGMA table_info guard makes
    repeated calls (re-imports, reloads) no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "original_title" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN original_title TEXT")
    if "original_language" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN original_language TEXT")


def _ensure_captions_unavailable_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.captions_unavailable_at (no-captions marker).

    Persists the "this YouTube video has no auto captions" verdict so the
    scheduler stops re-extracting captionless videos every pass/boot (the
    in-memory _yt_attempted_at 1h backoff dies with the process). Stamped
    by archive_ytdlp.ingest_video when an ingest stores zero caption
    segments; cleared on any successful caption ingest. NULL = unknown or
    captions exist. Plain nullable TEXT (ISO UTC) — ALTER ADD COLUMN is
    immediate and additive; PRAGMA table_info guard makes repeated calls
    (re-imports, reloads) no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "captions_unavailable_at" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN captions_unavailable_at TEXT")


# The persisted vocabulary of videos.captions_unavailable_kind — the ONE place
# that decides what an age-gate park looks like in the DB. NULL = an ordinary
# "this video has no captions" verdict, which the marker already meant before
# this column existed.
#
# Why a code and not a sentence: the marker row is the durable state, and the
# frontend renders what it reads. Storing English prose would make the UI
# string-match it to know WHICH remedy applies (no session vs a rejected
# session) — a wording edit would silently break every client. A code is a
# contract; the sentence is derived from it at read time
# (routers/archive._age_gate_park_text).
CAPTIONS_PARK_AGE_GATE_NO_SESSION = "age_gate_no_session"
CAPTIONS_PARK_AGE_GATE_SESSION_REJECTED = "age_gate_session_rejected"
CAPTIONS_PARK_AGE_GATE_KINDS: tuple[str, ...] = (
    CAPTIONS_PARK_AGE_GATE_NO_SESSION,
    CAPTIONS_PARK_AGE_GATE_SESSION_REJECTED,
)


def _ensure_captions_unavailable_kind_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.captions_unavailable_kind.

    The no-captions marker (captions_unavailable_at) is shared by every kind of
    captionless verdict, so on its own it cannot tell the UI that a video is
    parked waiting on the user's sign-in — that is exactly the "indistinguishable
    from an ordinary no-captions verdict" gap the videos endpoint documents.
    This column carries the classification ON THE SAME ROW: it is not a second
    copy of whether the video is parked (that stays captions_unavailable_at, and
    is still cleared by a successful caption ingest and by release), only WHY.

    Deliberately NOT transcript_kind='blocked': that is the irreversible
    terminal ASR verdict. An age gate is credential-bound and must stay
    reversible, so it rides the reversible marker. Plain nullable TEXT — same
    pattern as _ensure_captions_unavailable_column. The composite index keeps
    the polled park query off a full videos scan."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "captions_unavailable_kind" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN captions_unavailable_kind TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_captions_unavailable_kind "
        "ON videos(platform, captions_unavailable_kind)"
    )


def _ensure_vod_unavailable_columns(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.vod_unavailable_at / _reason.

    Persists the "upstream says this VOD is gone" verdict so a click on an
    expired VOD stops paying a full resolve to learn the same thing, and so
    the listing can mark the row instead of offering it as clickable.
    Measured 2026-11-10: 5 795 Twitch rows carry no archive_path, 4 243 of
    them started before Twitch's ~60-day retention; VOD 2883275549 answered
    `TwitchVodUnavailable` only after 9.0 s of resolve (24.8 s with the
    capped boot) and the row's `status` had been the constant 'known'.

    Deliberately NOT videos.status: that CHECK admits only
    ('known','downloading','ready','failed') and an expired VOD is NONE of
    those -- 'failed' would claim a download that never ran. These are two
    nullable columns on the same row, the same shape as
    captions_unavailable_at, and they are RELEASABLE (a VOD that comes back,
    or a verdict that turns out to be transient, is cleared by the next
    successful resolve). PRAGMA guard makes repeat calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "vod_unavailable_at" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN vod_unavailable_at TEXT")
    if "vod_unavailable_reason" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN vod_unavailable_reason TEXT")


def _ensure_transcript_kind_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.transcript_kind (terminal ASR verdict).

    Persists the music/no-speech verdict (a captionless YouTube ASR run
    whose VAD speech fraction fell below VODRIP_MUSIC_SPEECH_FRAC) and the
    blocked verdict (permanent audio-download failure — DRM/age-gated/
    deleted/private) so the scheduler never re-enqueues a video that can
    never produce a useful transcript. Plain nullable TEXT column — same
    pattern as _ensure_captions_unavailable_column."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "transcript_kind" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN transcript_kind TEXT")


def _ensure_original_failed_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add videos.original_fetch_failed_at (orig-title cooldown).

    Persists the WS-4 original-title backfill failure cooldown (in-memory
    _original_failed_at in archive_ytdlp dies with the process, so a
    permanently failing video is re-fetched once per app restart forever).
    Stamped by archive_ytdlp._mark_original_failed; read by
    _original_failed_recently. NULL = no recent failure. Plain nullable
    TEXT (ISO UTC) — additive ALTER ADD COLUMN; PRAGMA table_info guard
    makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "original_fetch_failed_at" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN original_fetch_failed_at TEXT")


def _ensure_lang_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add transcripts.lang (subtitle/whisper language).

    YT captions and whisper rows carry an optional ISO-ish language tag
    ('pt', 'en', or raw codes); search() filters on it. Additive only; NULL
    means "unknown — treated as PT content" (whisper rows without a
    detected language are Portuguese). PRAGMA table_info guard makes
    repeated calls no-ops.

    Also creates idx_transcripts_lang here (NOT in SCHEMA): a legacy table
    without the column would make the unguarded CREATE INDEX raise "no such
    column" during executescript(SCHEMA), which runs before this migration.
    `lang` needs its own index. Measured 2026-10-13 on the live archive
    (H:\\VOD.RIP-data\\archive.db, 3,372,472 transcript rows):
    _migrate_transcript_data probes `WHERE t.lang IS NULL AND EXISTS(...)` and,
    with no index on lang, the planner answered SCAN t - a FULL TABLE SCAN that
    took 83.93 s. That probe runs inside _init_schema, which
    _ensure_schema_ready calls from _get_read_conn, i.e. ON THE READ PATH, so
    the first reader paid 84 s and every other thread blocked behind
    _init_lock."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(transcripts)")}
    if "lang" not in cols:
        conn.execute("ALTER TABLE transcripts ADD COLUMN lang TEXT")
    # Guarded index creation: only once the column actually exists (fresh DBs
    # get it via the same path — the SCHEMA CREATE TABLE includes lang, so the
    # PRAGMA guard passes and the index is created here on first open).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_transcripts_lang ON transcripts(lang)")


def _clean_legacy_transcript_text(text: str) -> str:
    """Twin of archive_ytdlp._clean_caption_text for the data backfill.

    Kept inline (not imported) because archive_ytdlp imports this module at
    module level — a top-level import here would be circular; a lazy import
    from get_conn would still run mid-import for the archive_db self-check.
    html.unescape once, then strip '>>' speaker-turn markers exactly like
    the ingest path so old rows converge to the same stored shape."""
    text = html.unescape(text)
    return re.sub(r"\s*>{2,}\s*", " ", text).strip()


# Bump ONLY when a new one-time transcript data migration is added.
# Stored in PRAGMA user_version; 0 means "never run".
_TRANSCRIPT_MIGRATION_VERSION = 1

def _migrate_transcript_data(conn: sqlite3.Connection) -> None:
    """Idempotent one-time data migration on transcripts (batch-3).

    Two steps, both naturally no-op on repeat runs:
    1. Entity backfill: legacy rows stored caption text VERBATIM from a
       pre-fix build — '&gt;&gt;' speaker markers, '&amp;' etc. Ingest now
       unescapes (_clean_caption_text) but never rewrote old rows. Only
       rows that still contain entities are touched; each UPDATE fires the
       transcripts_ai FTS trigger so search re-indexes the cleaned text.
    2. Lang backfill: rows with lang IS NULL get the owning video's channel
       language family (pt/en/es) — makes the channel-family search
       exclusion (_channel_lang_exclusion) effective for pre-lang builds
       where every row is untagged. Unknown channel languages stay NULL.

    Both steps mutate rows whose embeddings may already be stored, so every
    touched id has its vector deleted in batches (missing_embedding_segments
    re-enqueues them; the inline backfill re-embeds against the new data).

    Owns and commits its transaction (same `with conn:` convention as
    _migrate_fts_contentless): readers go through the per-thread WAL
    connection, so an uncommitted backfill would stay invisible to a caller
    that runs this standalone instead of from _init_schema.

    Precondition: the caller must have no uncommitted DML of its own pending
    on `conn` — `with conn:` commits the whole open transaction on exit, so a
    caller's half-written work would be published with it. Every caller here
    either starts a clean connection (_init_schema's migration pass) or has
    already committed.
    """
    # The user_version gate that keeps this ONE TIME, EVER now lives in the
    # CALLER (_init_schema), not here. Step (1) below is:
    #
    #     SELECT id, text FROM transcripts
    #     WHERE text LIKE '%&amp;%' OR text LIKE '%&lt;%' OR text LIKE '%&gt;%'
    #
    # A leading-wildcard LIKE cannot use an index, so it scans every row AND reads
    # the whole `text` column - the entire transcript corpus - into memory via
    # fetchall(). And the corpus had NOTHING to clean: the same predicate with
    # LIMIT 1 returns None. So this paid a full-corpus scan on EVERY process start,
    # inside _init_schema, ON THE READ PATH, with every other thread parked on
    # _ensure_schema_ready - which py-spy showed as the last reason /api/health went
    # silent (commit 9afa568 fixed a sibling of this: optimize_fts on the loop).
    #
    # Step (2) already had a cheap reader-only EXISTS probe before its write, and
    # the comment there says why. Step (1) did not. Rather than add a probe that
    # still full-scans once per boot, _init_schema gates the whole migration on a
    # persisted marker: PRAGMA user_version was 0 and unused, so it is the
    # migration ledger. The scan then costs one boot, not every boot.
    #
    # The gate is deliberately NOT here: a direct call must still migrate. A
    # caller that just inserted legacy-shaped rows (a test, or a repair path)
    # gets them cleaned even after boot already marked the ledger done. Both
    # steps are idempotent - step (1) only rewrites text that still differs,
    # step (2) only touches lang IS NULL rows - so re-running is a cheap no-op.
    with conn:
        # (1) entity unescape + turn-marker strip.
        legacy = conn.execute(
            "SELECT id, text FROM transcripts "
            "WHERE text LIKE '%&amp;%' OR text LIKE '%&lt;%' OR text LIKE '%&gt;%'"
        ).fetchall()
        mutated_ids: list[int] = []
        for r in legacy:
            clean = _clean_legacy_transcript_text(r["text"])
            if clean != r["text"]:
                conn.execute(
                    "UPDATE transcripts SET text = ? WHERE id = ?", (clean, r["id"])
                )
                mutated_ids.append(r["id"])
        # (2) lang backfill from the video's channel language family. Only
        # known families (pt/en/es) are stamped — the exclusion only fires for
        # them; raw codes ('ja', ...) keep NULL so the tally never mistakes a
        # derived tag for independent evidence.
        # The UPDATE itself takes SQLite's write lock for its whole scan, so
        # it is gated behind a reader-only EXISTS probe: on a current corpus
        # (every lang already stamped) no write lock is ever taken — a fresh
        # backend process used to hold a multi-minute write lock on connect,
        # stalling the archive worker and every other writer on the DB. The
        # probe stays a SELECT, and pysqlite opens `with conn:`'s transaction
        # lazily at the first DML, so that property survives the block.
        need_lang = conn.execute(
            """SELECT 1 FROM transcripts t WHERE t.lang IS NULL AND EXISTS (
                   SELECT 1 FROM videos v
                   WHERE v.platform = t.platform AND v.video_id = t.video_id
                     AND v.channel_language IS NOT NULL AND v.channel_language != ''
                     AND lower(substr(v.channel_language, 1,
                          instr(v.channel_language || '-', '-') - 1)) IN ('pt','en','es')
               ) LIMIT 1"""
        ).fetchone()
        if need_lang is not None:
            # Collect the ids BEFORE the sweep — after it, lang IS NULL no
            # longer matches the same predicate.
            lang_rows = conn.execute(
                """SELECT t.id FROM transcripts t WHERE t.lang IS NULL AND EXISTS (
                       SELECT 1 FROM videos v
                       WHERE v.platform = t.platform AND v.video_id = t.video_id
                         AND v.channel_language IS NOT NULL AND v.channel_language != ''
                         AND lower(substr(v.channel_language, 1,
                              instr(v.channel_language || '-', '-') - 1)) IN ('pt','en','es')
                   )"""
            ).fetchall()
            mutated_ids.extend(r["id"] for r in lang_rows)
            conn.execute(
                """UPDATE transcripts SET lang = (
                       SELECT lower(substr(v.channel_language, 1,
                              instr(v.channel_language || '-', '-') - 1))
                       FROM videos v
                       WHERE v.platform = transcripts.platform
                         AND v.video_id = transcripts.video_id
                         AND v.channel_language IS NOT NULL AND v.channel_language != ''
                   )
                   WHERE lang IS NULL AND EXISTS (
                       SELECT 1 FROM videos v2
                       WHERE v2.platform = transcripts.platform
                         AND v2.video_id = transcripts.video_id
                         AND lower(substr(v2.channel_language, 1,
                              instr(v2.channel_language || '-', '-') - 1))
                             IN ('pt','en','es')
                   )"""
            )
        # Batched vector invalidation: chunked to stay under
        # SQLITE_MAX_VARIABLE_NUMBER.
        for i in range(0, len(mutated_ids), _SQLITE_IN_CHUNK):
            chunk = mutated_ids[i : i + _SQLITE_IN_CHUNK]
            conn.execute(
                f"DELETE FROM transcript_embeddings WHERE transcript_id "
                f"IN ({','.join('?' * len(chunk))})",
                chunk,
            )
            # The floor is the lowest id in this chunk: everything below it was
            # scanned and still carries a vector, so the queue re-walks this
            # chunk instead of the whole corpus (see _reopen_embed_queue).
            _reopen_embed_queue(min(chunk))
        # This migration rewrites transcript TEXT and lang on the raw
        # connection, so it never reaches execute()'s SQL match — retire the
        # search cache by hand. Unconditional: a boot migration runs once, so
        # an extra bump costs nothing and cannot be skipped by a caller.
        _bump_content_ref("transcripts")
        # Mark it done so the full-corpus scan above runs ONCE, not every boot.
        conn.execute(f"PRAGMA user_version = {_TRANSCRIPT_MIGRATION_VERSION}")


def _ensure_spam_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add messages.spam_count (collapsed-dup counter).

    insert_messages merges identical consecutive chat rows within 60 s into
    one stored row; spam_count counts how many messages that row represents
    (1 = a plain row, >1 = a collapsed spam burst). Additive only; PRAGMA
    table_info guard makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "spam_count" not in cols:
        conn.execute(
            "ALTER TABLE messages ADD COLUMN spam_count INTEGER NOT NULL DEFAULT 1"
        )


def _ensure_message_color_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add messages.color (platform chat username color).

    YouTube live-chat renderers carry authorNameTextColor; Twitch GQL VOD
    comments do not (clients fall back to a deterministic palette). The
    column is NULL for rows without a platform-provided color — the UI
    applies the per-platform palette hash then. Additive only; PRAGMA
    table_info guard makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "color" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN color TEXT")


def _ensure_message_display_name_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add messages.display_name (chat display name).

    YouTube live-chat payloads only carry the @handle (username); the name
    viewers actually see is resolved from the author's UC channel id and
    cached here. NULL for rows whose display name is unresolved (Twitch and
    Kick already store the displayed name in username, so their rows stay
    NULL and COALESCE(display_name, username) reads them correctly).
    Additive only; PRAGMA table_info guard makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "display_name" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN display_name TEXT")


def _ensure_jobs_kind_events(conn: sqlite3.Connection) -> None:
    """Idempotent migration: widen archive_jobs.kind CHECK to include 'events'.

    SQLite cannot ALTER a CHECK constraint, so the table is rebuilt
    (rename -> create -> copy -> drop) only when the stored DDL lacks it.
    The rebuild also normalizes legacy kind='chat_backfill' rows to 'chat'
    (the single chat-job kind) so the pre-chat kind never re-appears."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='archive_jobs'"
    ).fetchone()
    if row and "'events'" in (row[0] or ""):
        return
    conn.execute("ALTER TABLE archive_jobs RENAME TO archive_jobs_old")
    conn.execute(
        """CREATE TABLE archive_jobs (
             id         TEXT PRIMARY KEY,
             kind       TEXT NOT NULL CHECK (kind IN ('ingest','chat','transcribe','events')),
             platform   TEXT NOT NULL,
             video_id   TEXT NOT NULL,
             status     TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','running','done','failed')),
             progress   REAL NOT NULL DEFAULT 0,
             error      TEXT,
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL,
             heartbeat  TEXT
           )"""
    )
    conn.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, progress, error, created_at, updated_at, heartbeat) "
        "SELECT id, CASE kind WHEN 'chat_backfill' THEN 'chat' ELSE kind END, "
        "platform, video_id, status, progress, error, created_at, updated_at, NULL AS heartbeat "
        "FROM archive_jobs_old"
    )
    conn.execute("DROP TABLE archive_jobs_old")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON archive_jobs(status, created_at)")


def _ensure_jobs_priority(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs.priority (preview-queue priority).

    Same rebuild pattern as _ensure_jobs_kind_events (SQLite cannot ALTER a
    NOT NULL DEFAULT column): rename -> create -> copy -> drop. Legacy rows
    copy with priority=0; the rebuild DDL is the final shape (wider kind
    CHECK included), so a DB lacking both columns converges in two rebuilds
    and the (status, priority, created_at) index replaces the old one.
    The index is created HERE (after any rebuild) and NOT in SCHEMA: on a
    pre-priority archive_jobs, SCHEMA's unconditional CREATE INDEX would
    fail with 'no such column: priority' before this migration could run —
    that is exactly the DB shape the real %APPDATA% archive.db has."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "priority" in cols:
        # Column already migrated (fresh DB or intermediate version) — the
        # index is no longer part of SCHEMA, so this migration owns it.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority ON archive_jobs(status, priority, created_at)"
        )
        return
    conn.execute("ALTER TABLE archive_jobs RENAME TO archive_jobs_old")
    conn.execute(
        """CREATE TABLE archive_jobs (
             id         TEXT PRIMARY KEY,
             kind       TEXT NOT NULL CHECK (kind IN ('ingest','chat','transcribe','events')),
             platform   TEXT NOT NULL,
             video_id   TEXT NOT NULL,
             status     TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','running','done','failed')),
             progress   REAL NOT NULL DEFAULT 0,
             error      TEXT,
             priority   INTEGER NOT NULL DEFAULT 0,
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL,
             heartbeat  TEXT
           )"""
    )
    conn.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, progress, error, priority, created_at, updated_at, heartbeat) "
        "SELECT id, CASE kind WHEN 'chat_backfill' THEN 'chat' ELSE kind END, "
        "platform, video_id, status, progress, error, 0, created_at, updated_at, NULL AS heartbeat "
        "FROM archive_jobs_old"
    )
    conn.execute("DROP TABLE archive_jobs_old")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority ON archive_jobs(status, priority, created_at)"
    )


def _ensure_jobs_kind_chat(conn: sqlite3.Connection) -> None:
    """Idempotent migration: switch chat jobs to the single 'chat' kind.

    The pre-background-worker builds tracked chat backfills as
    'chat_backfill'; the queue is now drained by the archive worker and
    chat fetches use kind 'chat'. SQLite cannot ALTER a CHECK constraint,
    so the table is rebuilt when the stored DDL lacks 'chat'. Legacy
    'chat_backfill' rows (queued/running/done/failed) become 'chat' so
    pending backfills are picked up by the worker instead of sitting
    orphaned. Runs AFTER _ensure_jobs_priority, so the rebuild DDL is the
    final shape (priority column included)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='archive_jobs'"
    ).fetchone()
    if row and "'chat'" in (row[0] or ""):
        return
    conn.execute("ALTER TABLE archive_jobs RENAME TO archive_jobs_old")
    conn.execute(
        """CREATE TABLE archive_jobs (
             id         TEXT PRIMARY KEY,
             kind       TEXT NOT NULL CHECK (kind IN ('ingest','chat','transcribe','events')),
             platform   TEXT NOT NULL,
             video_id   TEXT NOT NULL,
             status     TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','running','done','failed')),
             progress   REAL NOT NULL DEFAULT 0,
             error      TEXT,
             priority   INTEGER NOT NULL DEFAULT 0,
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL,
             heartbeat  TEXT
           )"""
    )
    conn.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, progress, error, priority, created_at, updated_at, heartbeat) "
        "SELECT id, CASE kind WHEN 'chat_backfill' THEN 'chat' ELSE kind END, "
        "platform, video_id, status, progress, error, 0, created_at, updated_at, NULL AS heartbeat "
        "FROM archive_jobs_old"
    )
    conn.execute("DROP TABLE archive_jobs_old")
    conn.execute(
        "UPDATE archive_jobs SET kind = 'chat' WHERE kind = 'chat_backfill'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority ON archive_jobs(status, priority, created_at)"
    )


def _ensure_jobs_video_lookup_index(conn: sqlite3.Connection) -> None:
    """Idempotent migration: index the (platform, video_id, kind) lookup.

    ``latest_job`` is the queue's hottest read: the scheduler's chat-backfill
    producer asks it once per candidate video, every pass. Without this index
    that statement planned as ``SCAN archive_jobs`` plus
    ``USE TEMP B-TREE FOR ORDER BY``. MEASURED 2026-11-28 on the real archive's
    10 162 job rows over the real 5 811 chat-less YouTube streams, read-only:
    5 798 ms median for the whole candidate walk (3 490 us/call warm). With the
    index the plan is ``SEARCH archive_jobs USING INDEX idx_jobs_video_lookup
    (platform=? AND video_id=? AND kind=?)`` with no temp B-tree, and the same
    walk costs 245 ms median — 23.7x. The whole ``_backfill_youtube_chat`` leg
    went 41 415 ms -> 4 969 ms, and the pass's DB-side legs together
    46 218 ms -> 6 251 ms, from the SAME rows and the SAME queue outcome.

    The trailing ``created_at`` is what makes it covering for the ORDER BY:
    the statement picks the NEWEST row per (platform, video_id, kind), so the
    index is scanned backwards and stops at the first hit.

    Created HERE and never in SCHEMA: index columns are resolved at definition
    time, so a legacy DB without ``kind``/``priority`` would fail the
    executescript before the rebuilds that add them could run."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_video_lookup "
        "ON archive_jobs(platform, video_id, kind, created_at)"
    )


def _ensure_jobs_status_paused(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add the 'paused' job status.

    SQLite cannot ALTER a CHECK constraint, so the table is rebuilt
    (rename -> create -> copy -> drop) exactly like
    _ensure_jobs_kind_events / _ensure_jobs_priority / _ensure_jobs_kind_chat
    before it. Runs LAST, after every additive column migration, so the
    rebuild DDL is the final shape (priority + heartbeat + the retry-queue
    columns + worker_pid included) and the copy is driven by PRAGMA
    table_info: a legacy
    DB that predates ANY of those columns copies only the ones it has, and
    the missing ones fall back to their column DEFAULT. That keeps a real
    user DB (485 MB, rows mid-queue) readable across the upgrade instead of
    failing on 'no such column'.

    The copy PRESERVES heartbeat, unlike the older rebuilds which wrote
    NULL AS heartbeat: nulling it would make every 'running' chat job look
    stale to _claim_next_job's COALESCE fallback and get reclaimed the
    instant the app restarted.

    'paused' is a pure claim-time state: _claim_next_job only selects
    status='queued', so a paused row is never claimed and needs no
    predicate change — but a paused row must also never be resurrected by a
    terminal requeue, which is why the API's resume is explicit.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='archive_jobs'"
    ).fetchone()
    if row and "'paused'" in (row[0] or ""):
        return
    existing = {r[1] for r in conn.execute("PRAGMA table_info(archive_jobs)")}
    conn.execute("ALTER TABLE archive_jobs RENAME TO archive_jobs_old")
    conn.execute(
        """CREATE TABLE archive_jobs (
             id           TEXT PRIMARY KEY,
             kind         TEXT NOT NULL CHECK (kind IN ('ingest','chat','transcribe','events')),
             platform     TEXT NOT NULL,
             video_id     TEXT NOT NULL,
             status       TEXT NOT NULL DEFAULT 'queued'
                          CHECK (status IN ('queued','running','paused','done','failed')),
             progress     REAL NOT NULL DEFAULT 0,
             error        TEXT,
             priority     INTEGER NOT NULL DEFAULT 0,
             created_at   TEXT NOT NULL,
             updated_at   TEXT NOT NULL,
             heartbeat    TEXT,
             attempts     INTEGER NOT NULL DEFAULT 0,
             max_attempts INTEGER NOT NULL DEFAULT 3,
             next_retry_at TEXT,
             work_heartbeat TEXT,
             worker_pid   INTEGER,
             stall_count  INTEGER
           )"""
    )
    # Copy only the columns this DB actually has; anything absent takes the
    # new table's DEFAULT (attempts 0 / max_attempts 3 / next_retry_at NULL).
    # worker_pid is added by _ensure_jobs_worker_pid_column just BEFORE this
    # migration in the init chain, so on a DB that upgrades across both
    # changes it already exists here: dropping it (this rebuild used to omit
    # it) left every claim raising 'no such column: worker_pid'.
    target = [
        "id", "kind", "platform", "video_id", "status", "progress", "error",
        "priority", "created_at", "updated_at", "heartbeat",
        "attempts", "max_attempts", "next_retry_at", "work_heartbeat",
        "worker_pid", "stall_count",
    ]
    cols = [c for c in target if c in existing]
    conn.execute(
        f"INSERT INTO archive_jobs ({', '.join(cols)}) "
        f"SELECT {', '.join(cols)} FROM archive_jobs_old"
    )
    conn.execute("DROP TABLE archive_jobs_old")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority ON archive_jobs(status, priority, created_at)"
    )


def _ensure_jobs_heartbeat_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs.heartbeat (job-liveness touch).

    The archive worker stamps heartbeat (via update_job) as a job makes
    progress; _claim_next_job reclaims a 'running' chat job whose heartbeat
    went stale instead of waiting out the flat 2h window. NULL for rows
    that never heartbeated (pre-heartbeat builds, YouTube chat downloads
    that touch the row only at start/end) — the reclaim falls back to
    updated_at. Additive only; PRAGMA table_info guard makes repeated calls
    no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "heartbeat" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN heartbeat TEXT")


def _ensure_jobs_retry_columns(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs retry-queue columns.

    TASK10 immortal retry queue: a failed job is requeued (status='queued')
    with a next_retry_at deadline instead of staying terminal, unless it
    exhausted max_attempts or failed for a terminal reason (file missing).
    attempts counts prior failures; next_retry_at (UTC ISO, NULL = due now)
    is the backoff/gate-aware deadline _claim_next_job honors. Additive
    only; PRAGMA table_info guard makes repeated calls no-ops."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "attempts" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    if "max_attempts" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 3")
    if "next_retry_at" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN next_retry_at TEXT")


def _ensure_jobs_work_heartbeat_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs.work_heartbeat.

    `heartbeat` and `updated_at` are stamped by `update_job` on EVERY call,
    including calls that carry no work at all — the download watchdogs
    (archive_transcribe._dl_progress, _fetch_heartbeat) and the twitch page
    heartbeat (archive_twitch) all issue a bare `update_job(job_id)` every
    few minutes purely to hold the coarse stale-reclaim window open across a
    long blocking download. So "the heartbeat advanced" cannot distinguish a
    job being worked on from a timestamp being refreshed for free, which is
    exactly how a job that computes nothing held a row 'running' for two
    months on the live archive.

    work_heartbeat is the second, stricter stamp: it advances ONLY on a
    work-bearing update (one carrying progress and/or status) and on a real
    claim. A liveness touch cannot move it, so a stuck download ages out on
    this signal even while the watchdog keeps the coarse heartbeat fresh, and
    an executor's claim is recorded as a fact instead of being inferred from
    a free-to-refresh timestamp. NULL for rows that never claimed (a fresh
    enqueue), matching heartbeat's NULL-until-touched convention.

    Additive only; PRAGMA table_info guard makes repeated calls no-ops. Runs
    before _ensure_jobs_status_paused so that rebuild's DDL is the final
    shape, as its docstring requires.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "work_heartbeat" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN work_heartbeat TEXT")


def _ensure_jobs_worker_pid_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs.worker_pid (the claiming process).

    A timestamp cannot say WHO owns a 'running' row, and every timestamp-based
    verdict was wrong on this box: `heartbeat` is refreshed for free by watchdogs
    (so a wedged row looked alive), and `error` survives a re-claim (so a live
    row looked wedged). The claiming process's pid is the one fact that decides
    the question without a clock: if that pid is gone, nothing is working on the
    row, whatever the timestamps say. Measured 2026-11-08: the dev stack reloads
    every ~20-40 s, so a killed executor is the NORMAL case, and with
    transcribe_concurrency=1 one orphaned row shut 943 queued jobs out.

    NULL for rows claimed before this column existed; those fall back to the
    coarse window (see requeue_dead_owner_jobs). Additive only; the PRAGMA guard
    makes repeated calls no-ops.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "worker_pid" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN worker_pid INTEGER")


def _ensure_worker_heartbeat_pid_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add worker_heartbeats.pid (WHO stamped the beat).

    This column used to be created lazily, by `worker_heartbeat()`'s own
    catch-the-column-error self-heal (see `_HB_PID_COL`), so it existed only
    on a DB some process had already stamped a pid into. Every READER then had
    to hope: `_progress_marks(pid)` filters on `pid`, and a scratch/older DB
    without the column raised `no such column: pid`, which its `except`
    swallowed as "the DB is unreachable" -> `None` -> "no evidence".

    MEASURED 2026-11-12 (tmp/marksprobe.py): a fresh DB answered
    `PRAGMA table_info(worker_heartbeats)` = `['tag','at']`, `_progress_marks`
    returned None, and a module-scoped test DB therefore reported the stall
    verdict as unobservable for every arm after it. Deeper consequence on the
    product path, and the reason this is a migration and not a comment: a
    wedged transcribe child could never arm the watchdog on any database that
    had not stamped a pid, which is the same 4-hour freeze this column's
    readers were written to prevent.

    Creating it at boot makes the column part of the schema, not a race.
    Additive only; the PRAGMA guard makes repeated calls no-ops, and
    `worker_heartbeat()` keeps its self-heal for databases rebound after boot.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(worker_heartbeats)")}
    if "pid" not in cols:
        conn.execute("ALTER TABLE worker_heartbeats ADD COLUMN pid INTEGER")
    # The boot connection now provably has the column, so the write path
    # skips its self-heal probe. A later rebind (tests) can point at a DB this
    # process never migrated; `worker_heartbeat()` still catches that case.
    global _HB_PID_COL
    _HB_PID_COL = True


def _ensure_jobs_stall_count_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add archive_jobs.stall_count.

    A STALL (the audio pull stopped arriving inside its window) charges an
    attempt — it is a real attempt spent — but it is not a verdict about the
    video, so `max_attempts` must not be what ends it, and the generic failure
    backoff (60 s doubling) would put the same dead row straight back at the
    head of a 1 285-row queue. The worker counts stalls here and parks the row
    out of the claim order after a named threshold
    (archive_transcribe._STALL_PARK_AFTER). `attempts` cannot answer this: it
    counts EVERY failed attempt, and a row that failed once for a network blip
    has no stall history.

    NULL means "never stalled" (every pre-existing row and every fresh enqueue);
    the reader COALESCEs it to 0. Additive only; the PRAGMA guard makes
    repeated calls no-ops.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(archive_jobs)")}
    if "stall_count" not in cols:
        conn.execute("ALTER TABLE archive_jobs ADD COLUMN stall_count INTEGER")


# Columns of rate_limit_events declared in SCHEMA, in order. A later lane
# that adds a field appends here and _ensure_rate_limit_events backfills it
# with ALTER TABLE (additive, instant) instead of rebuilding the table.
_RL_EVENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("id", "INTEGER PRIMARY KEY"),
    ("ts", "TEXT NOT NULL"),
    ("platform", "TEXT NOT NULL"),
    ("surface", "TEXT NOT NULL DEFAULT 'other'"),
    ("kind", "TEXT NOT NULL"),
    ("origin", "TEXT NOT NULL DEFAULT 'auto'"),
    ("recent_requests", "INTEGER"),
    ("in_flight", "INTEGER"),
    ("context", "TEXT"),
    ("backoff_s", "REAL"),
)


def _split_ddl(script: str) -> list[str]:
    """Split a DDL script into its complete statements, one list item each.

    `sqlite3.complete_statement` is the same completeness test the sqlite3
    module applies internally, so this splits exactly where a DDL is safe to
    split and never cuts a statement in half; leading `--` comment lines stay
    attached to the statement they introduce.

    Used instead of `executescript` because that implicitly COMMITs a pending
    transaction before it runs. This migration sits in the middle of a larger
    idempotent batch in _init_schema, and a batch should not have its
    transaction boundary moved by one statement of it.
    """
    out: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt:
                out.append(stmt)
            buf = ""
    tail = buf.strip()
    if tail:
        out.append(tail)
    return out


def _ensure_rate_limit_events(conn: sqlite3.Connection) -> None:
    """Idempotent migration: the rate-limit history table + its columns.

    Self-sufficient: when the table is ABSENT this creates it (from the one
    shared DDL, _RL_EVENT_DDL) instead of deferring to SCHEMA, and when it is
    PRESENT it backfills any column a later lane appended to
    _RL_EVENT_COLUMNS. Both halves are guarded, so repeated calls are no-ops
    and two processes racing on the same archive both succeed — CREATE TABLE
    IF NOT EXISTS plus the PRAGMA table_info check are both race-safe, and
    ALTER TABLE ADD COLUMN is additive and instant (no table rewrite), which
    is what a 485MB archive can afford.

    Why the create half exists: this used to `return` when the table was
    absent, on the assumption that SCHEMA's executescript had already created
    it. That made the one migration named after this table incapable of
    creating it, and the failure was invisible — record_rate_limit() catches
    every exception at debug level, so a missing table looked exactly like a
    platform that simply never got limited, and prime_from_history() returned
    {} forever. A long-lived archive now gets its history table from the same
    call that backfills its columns, with no dependency on statement order.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(rate_limit_events)")}
    except sqlite3.Error:
        return
    if not cols:
        # Absent: create the whole table (DDL + both indexes), one statement
        # at a time so an enclosing transaction is left for _init_schema to
        # commit. Either/or with the ALTER loop below, never both.
        try:
            for stmt in _split_ddl(_RL_EVENT_DDL):
                conn.execute(stmt)
        except sqlite3.Error:
            logger.debug("rate_limit_events: create failed", exc_info=True)
            return
        cols = {row[1] for row in conn.execute("PRAGMA table_info(rate_limit_events)")}
        if not cols:
            return
    for name, decl in _RL_EVENT_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE rate_limit_events ADD COLUMN {name} {decl}")


# --- learned per-channel yt-dlp conditions ----------------------------------
#
# A channel with no /streams tab (or one that 404s) answers the same way every
# cycle, forever: measured over the 500-record error ring (2026-09-15 ->
# 2026-10-05), 144 records were "does not have a streams tab" and 54 were a
# 404 on a channel tab, retried every ~12 minutes since 2026-09-04 with no
# terminal classification and no memory of the failure. Each retry cost a
# governor token, a yt-dlp spawn and ~8s to learn nothing new.
#
# This table is that memory. One row per (platform, channel, tab) PERMANENT
# condition; the walk skips it instead of re-proving it. Keyed by the TAB as
# well as the channel, because "no /streams" says nothing about /videos -- a
# channel that never livestreams still has an ordinary videos tab, and parking
# the whole channel on its streams verdict would be a false, irreversible
# claim.
#
# outcome_code is the vocabulary CODE from services.ytdlp_outcomes, not prose:
# a code is a contract, the human phrase is derived at read time, and a
# wording edit cannot break a stored row. Same discipline as
# videos.captions_unavailable_kind.
#
# RELEASABLE, deliberately. A channel can gain a streams tab later, and a park
# that cannot be released is worse than the bug it fixes -- so release is a
# COLUMN UPDATE (released_at), it is in the same transaction family as the
# park, and it survives a restart for the same reason the park does. `skipped`
# counts how many times the condition was seen (so a skip is observable and
# not a silent zero); it is never reset by a park, only by a release.
_CHANNEL_OUTCOME_DDL = """
CREATE TABLE IF NOT EXISTS youtube_channel_outcomes (
  channel_norm TEXT NOT NULL,
  tab          TEXT NOT NULL,
  platform     TEXT NOT NULL DEFAULT 'youtube',
  outcome_code TEXT NOT NULL,
  first_seen   TEXT NOT NULL,
  last_seen    TEXT NOT NULL,
  released_at  TEXT,
  skipped      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (platform, channel_norm, tab)
)
"""
_CHANNEL_OUTCOME_COLUMNS: tuple[tuple[str, str], ...] = (
    ("platform", "TEXT NOT NULL DEFAULT 'youtube'"),
    ("channel_norm", "TEXT NOT NULL"),
    ("tab", "TEXT NOT NULL"),
    ("outcome_code", "TEXT NOT NULL"),
    ("first_seen", "TEXT NOT NULL"),
    ("last_seen", "TEXT NOT NULL"),
    ("released_at", "TEXT"),
    ("skipped", "INTEGER NOT NULL DEFAULT 0"),
)
# An index is unnecessary: the primary key already covers every read (the walk
# probes one (platform, channel, tab) triple per request) and the only scan is
# the full release sweep, which is bounded by the row count.


def _ensure_youtube_channel_outcomes_table(conn: sqlite3.Connection) -> None:
    """Idempotent migration: the learned per-channel yt-dlp condition table.

    Self-sufficient in the same shape as _ensure_rate_limit_events: when the
    table is ABSENT this creates it from the one shared DDL, and when it is
    PRESENT it backfills any column a later lane appended. Both halves are
    guarded, so repeated calls are no-ops and two processes racing on the same
    archive both succeed (CREATE TABLE IF NOT EXISTS and the PRAGMA
    table_info check are both race-safe; ALTER ADD COLUMN is additive and
    instant, which is what a multi-GB archive can afford).

    A failure here is debug-level and non-fatal on purpose, exactly like the
    rate-limit history create: the callers degrade to "no memory, try the
    channel" -- i.e. back to today's behaviour -- and a learning table must
    never become a new failure mode for the walk.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(youtube_channel_outcomes)")}
    except sqlite3.Error:
        return
    if not cols:
        try:
            for stmt in _split_ddl(_CHANNEL_OUTCOME_DDL):
                conn.execute(stmt)
        except sqlite3.Error:
            logger.debug("youtube_channel_outcomes: create failed", exc_info=True)
            return
        cols = {row[1] for row in conn.execute("PRAGMA table_info(youtube_channel_outcomes)")}
        if not cols:
            return
    for name, decl in _CHANNEL_OUTCOME_COLUMNS:
        if name not in cols:
            try:
                conn.execute(f"ALTER TABLE youtube_channel_outcomes ADD COLUMN {name} {decl}")
            except sqlite3.Error:
                logger.debug("youtube_channel_outcomes: add %s failed", name, exc_info=True)


# (fts_table, content_table) pairs kept in sync by FTS triggers.
_FTS_TABLES = (
    ("messages_fts", "messages"),
    ("transcripts_fts", "transcripts"),
)

# One trigger triple per FTS table. Contentless/external-content indexes
# cannot be updated in place: the AFTER INSERT/UPDATE/DELETE triggers on the
# content tables own every index entry. The 'delete' command needs the old
# row's text, which is why each trigger supplies it explicitly.
#
# `UPDATE OF text` AND NOT `UPDATE`: the index has ONE column (`text`), so a
# write that leaves `text` alone cannot change an index entry. MEASURED
# 2026-11-19 on a temp DB with an sqlite3 trace callback, replaying the real
# `insert_messages` flush sequence (400 flushes that each CONTINUE one stored
# burst row, i.e. the cross-flush `UPDATE ... SET spam_count, offset_sec, color`
# at `archive_db.py:3037`):
#   legacy trigger : 3 326 FTS statements (8.3 per flush), 123.5 ms
#   UPDATE OF text :         6 FTS statements (0.01 per flush), 42.3 ms
# with the same stored row count and the same spam_count (401) on both sides.
# A fresh chat row still costs its 5 shadow writes — that is the index's job;
# what disappears is the re-write of a doc whose text did not move. The YouTube
# display-name resolve (`archive_db.py:3466`) pays the same saving once per row
# of the affected user.
_FTS_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS {fts}_ai AFTER INSERT ON {content} BEGIN
  INSERT INTO {fts}(rowid, text) VALUES (new.id, new.text);
END""",
    """CREATE TRIGGER IF NOT EXISTS {fts}_ad AFTER DELETE ON {content} BEGIN
  INSERT INTO {fts}({fts}, rowid, text) VALUES('delete', old.id, old.text);
END""",
    """CREATE TRIGGER IF NOT EXISTS {fts}_au AFTER UPDATE OF text ON {content} BEGIN
  INSERT INTO {fts}({fts}, rowid, text) VALUES('delete', old.id, old.text);
  INSERT INTO {fts}(rowid, text) VALUES (new.id, new.text);
END""",
)


def _migrate_fts_contentless(conn: sqlite3.Connection) -> bool:
    """Idempotent migration: convert FTS5 indexes to external-content mode.

    Legacy DBs have `USING fts5(text)` — the index duplicated every
    message/transcript text. This rebuilds each index as
    `USING fts5(text, content='<table>', content_rowid='id')` (tokens only;
    text lives once in the content table) and installs the triggers that own
    the index from then on. Detects legacy tables by the absence of the
    content= option in their sqlite_master SQL; PRAGMA table_xinfo cannot
    tell the modes apart. Runs inside one transaction; returns True when a
    rebuild happened so the caller can VACUUM the freed pages."""
    changed = False
    with conn:
        for fts, content in _FTS_TABLES:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (fts,)
            ).fetchone()
            if row is None or "content=" in (row[0] or ""):
                continue
            # Create the new index beside the legacy one, copy the tokens,
            # then swap names (FTS5 shadow tables follow the rename).
            conn.execute(
                f"CREATE VIRTUAL TABLE {fts}_new USING fts5("
                f"text, content='{content}', content_rowid='id')"
            )
            conn.execute(
                f"INSERT INTO {fts}_new(rowid, text) SELECT id, text FROM {content}"
            )
            conn.execute(f"DROP TABLE {fts}")
            conn.execute(f"ALTER TABLE {fts}_new RENAME TO {fts}")
            changed = True
        for fts, content in _FTS_TABLES:
            # Also covers fresh DBs (SCHEMA creates the external-content
            # tables; triggers are installed here).
            #
            # `IF NOT EXISTS` would keep a trigger body this file has since
            # fixed, so the existing SQL is compared to what this version
            # installs and a stale one is REPLACED (measured need: every live
            # archive still carries the `AFTER UPDATE` body, which rewrites the
            # index for writes that never touch `text`). The check reads the
            # trigger's own definition, so it is idempotent and terminates.
            for tpl in _FTS_TRIGGERS:
                name = tpl.split("{fts}", 1)[1].split(" ", 1)[0]
                row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                    (f"{fts}{name}",),
                ).fetchone()
                if row is not None and row[0] != tpl.format(fts=fts, content=content):
                    conn.execute(f"DROP TRIGGER {fts}{name}")
                conn.execute(tpl.format(fts=fts, content=content))
    return changed


# reads use per-thread connections (threading.local); the WRITE path
# still uses a single global lock + shared write connection. Upgrade path for
# writes is per-thread write connections, or aiosqlite if the app goes async.
def _bind(params: Any) -> Any:
    # Named :placeholders need the dict itself — tuple() on a dict would bind
    # its KEYS as positional values and silently corrupt every row.
    return params if isinstance(params, dict) else tuple(params)


# --- search result cache ---------------------------------------------------
# search() re-ran every FTS/span/title pass from scratch on an identical
# query, so a re-fired (debounce echo, filter toggle, panel reopen) or retyped
# query paid the full cold cost again — 600ms-2.1s on the real archive. This
# memoises the FINAL hit list, keyed by the full argument tuple + the DB path +
# a content generation counter.
#
# Invalidation rides the central write funnel: every statement goes through
# execute() below, so bumping the generation there covers inserts AND the
# write paths that never call _bump_content_ref (dedupe_messages,
# delete_video, the transcript text/lang fixes, the spam-collapse UPDATE).
# Over-invalidation is safe — the entry is just recomputed; under-invalidation
# would be a correctness regression, so this is the funnel and not a
# hand-picked list of call sites. Statements that only touch non-content
# tables (archive_jobs heartbeats, transcripts_vocab) never match and leave
# the cache alone.
#
# CAVEAT — the funnel is not universal: the batch writers below run their own
# transaction via conn.execute() and so never reach execute() at all. They
# call _bump_search_gen() themselves (insert_transcript, insert_messages).
# If you add a writer of transcripts/messages/videos that bypasses execute(),
# it must bump the generation or a memoised search will serve pre-write hits.
#
# The generation is read BEFORE the search runs: a write landing mid-search
# advances it, so the entry would be stored under an already-dead generation
# and could never be served (the store re-checks before publishing).
_SEARCH_CACHE_TTL_S = 30.0
_SEARCH_CACHE_MAX = 32
# A cached entry is a whole hit list; cap the list too so the cache's memory
# ceiling is MAX x MAX_HITS regardless of what limit a caller asks for.
_SEARCH_CACHE_MAX_HITS = 400
# key -> (stored_at, hits, channel_hint, tables)
_search_cache: dict[tuple, tuple[float, list[dict], Optional[str], tuple]] = {}
_search_cache_lock = threading.Lock()
# PER-TABLE generations. A single global counter retired every memoised search
# on EVERY content write, and this archive is written continuously (chat
# ingest, transcribe). Measured 2026-10-24 on the live archive: the identical
# call returned 9 ms once and 6 159 ms minutes later - the cache was correct,
# and almost never usable. A chat write cannot change a transcript-only hit
# list, so it must not evict one.
_SEARCH_GEN_TABLES = ("messages", "transcripts", "videos")
_search_gen: dict[str, int] = {t: 0 for t in _SEARCH_GEN_TABLES}
# Matches a write aimed at a searchable content table, capturing WHICH table.
# \b after the name keeps transcripts_vocab / messages_fts (word-char '_'
# follows) out.
_SEARCHABLE_WRITE_RE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+"
    r"(?:main\.)?(?P<table>messages|transcripts|videos)\b",
    re.IGNORECASE,
)


def _search_tables_for_source(source: str) -> tuple:
    """The content tables a search of *source* actually reads.

    'videos' is always included: every hit list is joined against videos for
    the title and platform filters, so a title change is visible in a
    transcript search too.
    """
    wanted = {s.strip() for s in (source or "both").split(",") if s.strip()} or {"both"}
    tables = ["videos"]
    if "both" in wanted or "chat" in wanted:
        tables.append("messages")
    if "both" in wanted or "transcript" in wanted:
        tables.append("transcripts")
    return tuple(tables)


def _bump_search_gen(table: Optional[str] = None) -> None:
    """Advance the generation and retire only the entries the write can affect.

    With no table (a batch writer that does not name one) every generation
    advances and the whole cache is dropped: over-invalidation is safe, and
    missing a writer would be a correctness regression.
    """
    with _search_cache_lock:
        if table in _search_gen:
            _search_gen[table] += 1
            for key in [k for k, v in _search_cache.items() if len(v) < 4 or table in v[3]]:
                _search_cache.pop(key, None)
            return
        for t in _SEARCH_GEN_TABLES:
            _search_gen[t] += 1
        _search_cache.clear()


def _search_gen_now(tables: Optional[tuple] = None) -> tuple:
    """A hashable snapshot of the generations one result depends on."""
    with _search_cache_lock:
        return tuple(_search_gen[t] for t in (tables or _SEARCH_GEN_TABLES))


def _search_gen_now_locked(tables: Optional[tuple] = None) -> tuple:
    """Generation snapshot for a caller that ALREADY holds `_search_cache_lock`.

    `_search_cache_lock` is a plain `threading.Lock()`, not an RLock, so re-acquiring it
    from the same thread is a deterministic self-deadlock - never a slow read. Measured
    2026-10-25: `search()` held the lock at :5044 to make "compare generations and publish"
    atomic against `_bump_search_gen`, then called `_search_gen_now()` at :5048, which
    re-acquired the same lock at :1890 and parked forever. The module self-check calls
    `search()` at :7916, so what surfaced as "pytest collection hangs" was this deadlock -
    reproduced on an empty temp archive, with the self-check disabled.

    The answer is this locked helper rather than dropping the hold (the comparison and the
    publish must stay in ONE hold or a write can land between them and memoise stale hits)
    and rather than promoting the lock to an RLock (that would silently hide any future
    re-entry instead of keeping the contract explicit).
    """
    return tuple(_search_gen[t] for t in (tables or _SEARCH_GEN_TABLES))


class _ExecResult:
    """What ``execute()`` returns: the write metrics, and no live statement.

    ``execute()`` used to return the raw ``sqlite3.Cursor``. For a SELECT that
    handed the caller a LIVE statement on the SHARED WRITE connection, and a
    live statement holds a read snapshot. Once any other process (or thread)
    committed, that snapshot was stale, and the next write on the same
    connection could not upgrade it: SQLite answers ``database is locked``
    IMMEDIATELY, without ever calling the busy handler.

    MEASURED 2026-11-26 (scratch WAL DB, Python 3.11.8 / SQLite 3.43.1), each
    case a write on the shared connection behind a peer that had just
    committed::

        no cursor on the connection                 OK            3.1 ms
        cursor created, never stepped               locked        0.1 ms
        cursor, one row fetched                     locked        0.1 ms
        cursor fully drained but still referenced   locked        0.1 ms
        cursor closed / dropped (refcount 0)        OK            0.1 ms

    So the trigger is the live statement object, not an unread tail, and it is
    NOT something a longer ``busy_timeout`` can fix — 0.1 ms is faster than any
    timeout. That is why the two visible failure classes in the 2026-11-26
    worker log (``update_job`` at 14:16:55 and 14:18:04) are instant rather
    than 10 s late.

    ``rowcount`` and ``lastrowid`` are read while the statement is still open
    and then the cursor is closed, so ``_lock`` never guards a live statement
    and every existing ``cur.rowcount`` / ``cur.lastrowid`` caller keeps
    working unchanged.
    """

    __slots__ = ("rowcount", "lastrowid")

    def __init__(self, rowcount: int, lastrowid: Optional[int]) -> None:
        self.rowcount = rowcount
        self.lastrowid = lastrowid


def execute(sql: str, params: Any = ()) -> _ExecResult:
    with _lock:
        conn = get_conn()
        cur = conn.execute(sql, _bind(params))
        conn.commit()
        # Read the metrics and RELEASE the statement while still inside _lock.
        # A cursor that escapes this function is a read snapshot the next write
        # cannot upgrade (see _ExecResult).
        result = _ExecResult(cur.rowcount, cur.lastrowid)
        cur.close()
        if _SEARCHABLE_WRITE_RE.search(sql):
            m = _SEARCHABLE_WRITE_RE.search(sql)
            _bump_search_gen((m.group("table") or "").lower() if m else None)
        # A write invalidates the hot-read snapshot: a cached liveness/snapshot
        # value must never outlive the write that changed it.
        invalidate_snapshot()
        return result


@contextlib.contextmanager
def write_transaction():
    """A write transaction on the shared connection, bounded by ``_lock``.

    Yields the shared write connection; the caller issues DML on it and the
    block commits on the way out. Use this INSTEAD of ``with get_conn():`` for
    any multi-statement write, because of how a deferred transaction behaves
    under contention:

    ``with conn:`` (pysqlite's implicit BEGIN) starts a DEFERRED transaction —
    it takes no lock until the first statement that needs one. If that first
    statement is a SELECT, the connection gets a read snapshot, and if any
    other process commits before the write lands, SQLite cannot upgrade that
    snapshot: it raises ``database is locked``/SQLITE_BUSY_SNAPSHOT *at once*.
    MEASURED 2026-11-26: ``BEGIN`` + SELECT + peer commit + write failed in
    **0.0 ms** with ``busy_timeout=15000`` — the busy handler is never called,
    so no timeout can rescue that shape.

    ``BEGIN IMMEDIATE`` takes the write lock BEFORE the first read, so the
    snapshot can never go stale underneath the transaction; the ordinary busy
    handler covers the wait for the lock itself. MEASURED, same box: the
    failing shape above completes in 0.1 ms with IMMEDIATE (a peer's write
    attempt inside our transaction correctly fails BUSY instead of ours).

    Re-entrancy: ``_lock`` is an RLock, so a writer already holding it (or a
    helper called from inside a block) enters here without deadlocking, and
    pysqlite's ``BEGIN IMMEDIATE`` inside a live transaction is rejected by
    SQLite ("cannot start a transaction within a transaction"), so the
    already-in-transaction case simply joins the outer transaction.
    """
    with _lock:
        conn = get_conn()
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        conn.commit()


# A leading write keyword. Deliberately narrow: `WITH …` and `PRAGMA` are not
# matched (a CTE can end in a SELECT, a PRAGMA read is legitimate), and the
# pattern only looks at the START of the statement, so a column named
# `updated_at` inside a SELECT never trips it.
_WRITE_STATEMENT_RE = re.compile(
    r"^(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", re.IGNORECASE
)


def query(sql: str, params: Any = ()) -> list[sqlite3.Row]:
    # Per-thread READ connection: no _lock, so a long read (search,
    # _phrase_span_rows full-table scan, chat_window) neither serializes
    # against other readers nor blocks the write path.
    #
    # A WRITE reaching this function is not a read that returns no rows: the
    # read connection never commits, so the statement opens a transaction that
    # holds the write lock until this PROCESS dies. MEASURED 2026-11-12
    # (tmp/lockprobe.py): one `query("UPDATE archive_jobs SET worker_pid …")`
    # made the very next `execute("DELETE FROM archive_jobs")` fail with
    # `database is locked` after 10.56 s of busy_timeout, and every write
    # after it too. The caller in that case was a test arranging a row, but
    # the boundary is the library's, not the caller's, so writes are routed to
    # the write path here instead of being executed on a connection that
    # cannot commit them.
    if _WRITE_STATEMENT_RE.match(sql.lstrip()):
        logger.warning(
            "archive_db.query got a WRITE statement, routing to execute(): %s",
            " ".join(sql.split())[:120],
        )
        execute(sql, params)
        return []
    global _read_ops
    with _read_ops_lock:
        _read_ops += 1
    if not _SLOW_QUERY_MS:
        return _get_read_conn().execute(sql, _bind(params)).fetchall()
    # Opt-in diagnostic, OFF by default (VODRIP_SLOW_QUERY_MS unset or 0).
    #
    # Why it exists: measured 2026-10-14 with py-spy sampling the API every
    # 100 ms while a preview was clicked in a real browser. In the 24.8 s rep,
    # 10 distinct threads were inside archive_db.query at the same time,
    # versus 6 in the 4-5 s reps - so read latency tracked the click latency
    # and nothing else I measured did. This is the knob that turns that
    # correlation into a number, and it costs nothing when unset.
    _t0 = time.perf_counter()
    try:
        return _get_read_conn().execute(sql, _bind(params)).fetchall()
    finally:
        _dt = (time.perf_counter() - _t0) * 1000.0
        if _dt >= _SLOW_QUERY_MS:
            logger.warning(
                "slow read %.1fms (>=%dms) thread=%s sql=%s",
                _dt, _SLOW_QUERY_MS, threading.current_thread().name,
                " ".join(sql.split())[:160],
            )


def _moment_span(start_sec: Any, end_sec: Any) -> tuple[float, float]:
    """Validate a span before SQLite sees it; the reason is raised verbatim."""
    try:
        start = float(start_sec)
        end = float(end_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("start_sec and end_sec must be numbers") from exc
    if not math.isfinite(start) or not math.isfinite(end):
        raise ValueError("start_sec and end_sec must be finite")
    if start < 0.0:
        raise ValueError("start_sec must be >= 0")
    if start >= end:
        raise ValueError("start_sec must be < end_sec")
    return start, end


def set_moment_verdict(
    platform: str,
    video_id: str,
    start_sec: Any,
    end_sec: Any,
    verdict: str,
    note: Optional[str] = None,
) -> dict:
    """Upsert one human verdict; `unset` deletes it.

    The UNIQUE key is the span, so a second verdict replaces the first instead
    of leaving two conflicting labels for the tuner to reconcile. Returns the
    row now in force (for `unset`, the removed row plus `deleted: True`).
    """
    p = (platform or "").strip().lower()
    if p not in PLATFORMS:
        raise ValueError(f"Unknown platform: {platform}")
    if not video_id:
        raise ValueError("Invalid video ID")
    if verdict not in MOMENT_VERDICTS:
        raise ValueError(f"Invalid verdict: {verdict!r} (expected keep/reject/unset)")
    start, end = _moment_span(start_sec, end_sec)
    row = {
        "platform": p, "video_id": video_id, "start_sec": start, "end_sec": end,
        "verdict": verdict, "note": note,
    }
    if verdict == "unset":
        execute(
            "DELETE FROM moment_verdicts WHERE platform=? AND video_id=? "
            "AND start_sec=? AND end_sec=?",
            (p, video_id, start, end),
        )
        return {**row, "deleted": True}
    execute(
        "INSERT INTO moment_verdicts "
        "(platform, video_id, start_sec, end_sec, verdict, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(platform, video_id, start_sec, end_sec) DO UPDATE SET "
        "verdict=excluded.verdict, note=excluded.note, created_at=excluded.created_at",
        (p, video_id, start, end, verdict, note, _utc_now()),
    )
    return row


def moment_verdicts_for(platform: str, video_id: str) -> list[dict]:
    """Verdicts currently stored for one broadcast (tombstones are absent)."""
    p = (platform or "").strip().lower()
    rows = query(
        "SELECT start_sec, end_sec, verdict, note FROM moment_verdicts "
        "WHERE platform=? AND video_id=? ORDER BY start_sec, end_sec",
        (p, video_id),
    )
    return [dict(row) for row in rows]


def moment_verdict_counts() -> dict[str, int]:
    """Labelled spans: `keep` supports loosening, `reject` supports tightening."""
    counts = {"keep": 0, "reject": 0}
    for row in query("SELECT verdict, COUNT(*) AS n FROM moment_verdicts GROUP BY verdict"):
        verdict = str(row["verdict"])
        if verdict in counts:
            counts[verdict] = int(row["n"])
    return counts

def _query_id_array(sql: str, params: Any = ()):
    """Run a single-column integer query straight into an int64 numpy array.

    `[r["id"] for r in query(...)]` materialises one `sqlite3.Row` per row
    (~100 B each) before the array exists, which on a million-row scope is a
    few hundred MB of live objects for 8 MB of payload. This walks the cursor
    instead, so peak memory is the array itself plus a list of Python ints
    that is appended in bounded slices rather than held whole.

    Small scopes (the overwhelmingly common case) go through the same path:
    the chunk flush only kicks in past `_ID_CHUNK`, so the behaviour and the
    cost are identical to the old expression below a few thousand ids.
    """
    import numpy as np

    _ID_CHUNK = 200_000
    buf: list[int] = []
    chunks: list[Any] = []
    global _read_ops
    with _read_ops_lock:
        _read_ops += 1
    for row in _get_read_conn().execute(sql, _bind(params)):
        buf.append(int(row[0]))
        if len(buf) >= _ID_CHUNK:
            chunks.append(np.asarray(buf, dtype=np.int64))
            buf = []
    if buf:
        chunks.append(np.asarray(buf, dtype=np.int64))
    if not chunks:
        return np.empty(0, dtype=np.int64)
    if len(chunks) == 1:
        return chunks[0]
    return np.concatenate(chunks)


# --- videos ---------------------------------------------------------------

def _normalize_kind(value: Any) -> str:
    k = str(value or "vod").strip().lower()
    return k if k in KINDS else "vod"


def upsert_video(video: dict) -> None:
    now = _now_iso()
    row = {
        "platform": video["platform"],
        "video_id": video["video_id"],
        "channel": video.get("channel", ""),
        "title": video.get("title", ""),
        "kind": _normalize_kind(video.get("kind")),
        "started_at": video.get("started_at"),
        "ended_at": video.get("ended_at"),
        "duration_sec": video.get("duration_sec"),
        "archive_path": video.get("archive_path"),
        "canonical_key": video.get("canonical_key"),
        "content_sha256": video.get("content_sha256"),
        "original_title": video.get("original_title"),
        "original_language": video.get("original_language"),
        "status": video.get("status", "known"),
        "updated_at": now,
    }
    # A re-home changes the OLD channel's tally membership as well as the new
    # one's, and `channel_language_tally` derives membership from videos.channel
    # — so the pre-write channel has to be read before the row moves. One PK
    # seek, only when the caller actually carries a channel.
    prev_channel = None
    if "channel" in video:
        try:
            prev = query(
                "SELECT channel FROM videos WHERE platform = ? AND video_id = ?",
                (row["platform"], row["video_id"]),
            )
            prev_channel = prev[0]["channel"] if prev else None
        except Exception:  # noqa: BLE001 - a cache drop must not fail a write
            prev_channel = None
    execute(
        """INSERT INTO videos (platform, video_id, channel, title, started_at,
           ended_at, duration_sec, archive_path, canonical_key, content_sha256,
           original_title, original_language, status, kind, created_at, updated_at)
           VALUES (:platform, :video_id, :channel, :title, :started_at,
           :ended_at, :duration_sec, :archive_path, :canonical_key,
           :content_sha256, :original_title, :original_language, :status, :kind,
           :created_at, :updated_at)
           ON CONFLICT(platform, video_id) DO UPDATE SET
             channel=excluded.channel, title=excluded.title,
             started_at=excluded.started_at, ended_at=excluded.ended_at,
             duration_sec=excluded.duration_sec,
             archive_path=excluded.archive_path,
             canonical_key=excluded.canonical_key,
             -- Derived, ingest-owned state: an absent dict key must never
             -- NULL out a stored hash (metadata refreshes, re-ingests).
             content_sha256=COALESCE(excluded.content_sha256, videos.content_sha256),
             -- WS-4: same preserve rule — a channel-walk upsert that does
             -- not know the original title must not clobber a backfilled one.
             original_title=COALESCE(excluded.original_title, videos.original_title),
             original_language=COALESCE(excluded.original_language, videos.original_language),
             status=excluded.status, kind=excluded.kind,
             updated_at=excluded.updated_at""",
        {**row, "created_at": now},
    )
    _bump_content_ref("videos")
    if prev_channel != row["channel"]:
        for chan in {prev_channel, row["channel"]}:
            if chan:
                try:
                    from services.channel_language import invalidate_tally

                    invalidate_tally(row["platform"], chan)
                except Exception as _swallowed:  # noqa: BLE001 - a cache drop must not fail a write
                    logger.debug("tally invalidate skipped for %s/%s: %s, row['platform'], chan", _swallowed)


_CHANNEL_VIDEO_UPSERT_SQL = """INSERT INTO videos (platform, video_id, channel, title, started_at,
   duration_sec, duration_string, views, thumbnail_url, kind,
   original_title, original_language, broadcast_type, created_at, updated_at)
   VALUES (:platform, :video_id, :channel, :title, :started_at,
   :duration_sec, :duration_string, :views, :thumbnail_url, :kind,
   :original_title, :original_language, :broadcast_type, :created_at, :updated_at)
   ON CONFLICT(platform, video_id) DO UPDATE SET
     channel=excluded.channel, title=excluded.title,
     started_at=excluded.started_at,
     duration_sec=excluded.duration_sec,
     duration_string=excluded.duration_string,
     views=excluded.views, thumbnail_url=excluded.thumbnail_url,
     kind=excluded.kind,
     -- ARCHIVE|HIGHLIGHT|UPLOAD. COALESCE so a later list refresh that
     -- carries no type never erases a type already learned.
     broadcast_type=COALESCE(excluded.broadcast_type, videos.broadcast_type),
     -- WS-4: an absent original key (plain list refresh) must never
     -- clobber a backfilled original title/language.
     original_title=COALESCE(excluded.original_title, videos.original_title),
     original_language=COALESCE(excluded.original_language, videos.original_language),
     updated_at=excluded.updated_at"""


def _channel_video_row(video: dict, now: str) -> dict:
    """Normalise a channel-list metadata dict into a videos upsert row."""
    return {
        "platform": video["platform"],
        "video_id": video["video_id"],
        "channel": video.get("channel", ""),
        "title": video.get("title", ""),
        "kind": _normalize_kind(video.get("kind")),
        "started_at": video.get("started_at"),
        "duration_sec": video.get("duration_sec"),
        "duration_string": video.get("duration_string"),
        "views": video.get("views"),
        "thumbnail_url": video.get("thumbnail_url"),
        "original_title": video.get("original_title"),
        "original_language": video.get("original_language"),
        "broadcast_type": video.get("broadcast_type"),
        "created_at": now,
        "updated_at": now,
    }


def upsert_channel_videos_bulk(videos: list[dict], chunk: int = 500) -> int:
    """Upsert many channel-list metadata rows in ONE transaction.

    Identical semantics to upsert_channel_video, but the per-row round-trip
    cost disappears: a 2005-video deep sweep used to issue 2005 separate
    INSERTs — each its own commit on the shared write connection (~6.6s) —
    and now lands in a handful of executemany batches inside a single commit.
    Returns the number of rows written."""
    rows = [_channel_video_row(v, _now_iso()) for v in videos]
    if not rows:
        return 0
    moved: set[tuple[str, str]] = set()
    with _lock:
        with write_transaction() as conn:
            for i in range(0, len(rows), chunk):
                part = rows[i : i + chunk]
                # A POST-CHANNEL CHANGE re-homes rows (`channel=excluded.channel`,
                # i.e. a slug rename): the OLD channel's cached transcript tally
                # then counts rows that left it. Read the stored owner for this
                # batch (PK lookup, the same index the upsert uses) and collect
                # the pairs that actually move; invalidating the new owner alone
                # leaves the old one stale for TALLY_TTL_SEC.
                plat = part[0]["platform"]
                ids = [r["video_id"] for r in part]
                try:
                    marks = ",".join("?" * len(ids))
                    stored = {
                        r["video_id"]: r["channel"]
                        for r in conn.execute(
                            f"SELECT video_id, channel FROM videos"
                            f" WHERE platform = ? AND video_id IN ({marks})",
                            [plat, *ids],
                        )
                    }
                except Exception:  # noqa: BLE001 - a rename check must not block the write
                    stored = {}
                if stored:
                    for r in part:
                        old = stored.get(r["video_id"])
                        if old and old != r["channel"]:
                            moved.add((plat, old))
                            moved.add((plat, r["channel"]))
                conn.executemany(_CHANNEL_VIDEO_UPSERT_SQL, part)
    if moved:
        try:
            from services.channel_language import invalidate_tally

            for plat, chan in moved:
                invalidate_tally(plat, chan)
        except Exception as _swallowed:  # noqa: BLE001 - an upsert must not fail on a cache drop
            logger.debug("tally invalidate skipped for moved rows: %s", _swallowed)
    # _bump_content_ref retires the search memo for EVERY table (it calls
    # _bump_search_gen() with no table), so the batch writer needs no second
    # bump — and this is what lets the folded-title cache key on the videos
    # generation without going stale after a channel-list refresh.
    _bump_content_ref("videos")
    return len(rows)


def upsert_channel_video(video: dict) -> None:
    """Upsert a channel-list metadata row WITHOUT touching archive fields.

    The channel view accumulates every VOD it has ever seen for a channel
    (perma, never pruned). On conflict only list metadata is updated —
    archive_path, canonical_key, status and ended_at belong to the archive
    pipeline and must survive intact (a download in flight is never
    clobbered by a list refresh)."""
    upsert_channel_videos_bulk([video])


def touch_channel_snapshot(platform: str, channel_key: str) -> None:
    """Record that a platform fetch for a channel just succeeded."""
    execute(
        """INSERT INTO channel_snapshots (platform, channel_key, fetched_at)
           VALUES (?, ?, ?)
           ON CONFLICT(platform, channel_key) DO UPDATE SET
             fetched_at=excluded.fetched_at""",
        (platform, channel_key, _now_iso()),
    )


def channel_snapshot_age_sec(platform: str, channel_key: str) -> Optional[float]:
    """Seconds since the last successful fetch, or None when never fetched.

    Snapshot-cached for the hot-read TTL: the scheduler asks this once per
    channel per pass, and the underlying row changes far more slowly."""
    def _produce() -> Optional[float]:
        row = query(
            "SELECT fetched_at FROM channel_snapshots WHERE platform = ? AND channel_key = ?",
            (platform, channel_key),
        )
        if not row:
            return None
        try:
            from datetime import datetime, timezone

            fetched = datetime.fromisoformat(row[0]["fetched_at"])
        except (ValueError, TypeError):
            return None
        age = (datetime.now(timezone.utc) - fetched).total_seconds()
        return max(0.0, age)

    return _snapshot_get(f"snap_age:{platform}:{channel_key}", 2.0, _produce)


# --- real channel avatars ---------------------------------------------------
# Captured from payloads already in flight, never guessed from a slug. These
# helpers are best-effort by contract: a metadata fetch must not fail because
# a picture could not be stored.
AVATAR_PLATFORMS = ("twitch", "kick", "youtube")


def _avatar_channel_key(raw: Any) -> str:
    """Canonical archive key for a channel ref used by an avatar lookup.

    Requests arrive as a bare handle (`@CellbitLives`), a saved composite
    display name (`cellbit / cellbitlives`) or a full YouTube ref. Rows written
    before this rule existed can still be keyed by the ref, so the read path
    applies the same rule to stored keys instead of leaving a formatting miss.
    """
    name = str(raw or "").strip().lower()
    if not name:
        return ""
    if " / " in name:
        name = name.split(" / ", 1)[0].strip()
    handle = re.search(r"(?:^|[/?=])@([a-z0-9._-]+)", name)
    if handle:
        return handle.group(1)
    legacy = re.search(r"youtube\.com/c/([a-z0-9._-]+)", name)
    if legacy:
        return legacy.group(1)
    return name.lstrip("@")


def upsert_channel_avatar(platform: str, channel: str, url: Any) -> None:
    """Store one REAL avatar URL, keyed by lowercase channel. No-op on junk."""
    p = str(platform or "").strip().lower()
    name = _avatar_channel_key(channel)
    value = str(url or "").strip()
    # YouTube's InnerTube channel renderer returns protocol-relative URLs.
    if value.startswith("//"):
        value = "https:" + value
    if (
        p not in AVATAR_PLATFORMS
        or not name
        or not value.lower().startswith(("http://", "https://"))
        or any(ch.isspace() for ch in value)
    ):
        return
    try:
        execute(
            """INSERT INTO channel_avatars (platform, channel, url, fetched_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(platform, channel) DO UPDATE SET
                 url=excluded.url, fetched_at=excluded.fetched_at""",
            (p, name, value, _now_iso()),
        )
    except Exception:  # noqa: BLE001 - storage of a picture is never fatal
        logger.debug("channel avatar upsert failed for %s/%s", p, name, exc_info=True)


def delete_channel_avatars(channels: list[str], platform: str | None = None) -> int:
    """Forget stored photos for these channel refs (slug edit / unlink).

    Both the canonical handle and the raw ref are matched: an older capture
    may be keyed by a full YouTube URL even though reads map it to a handle.
    """
    p = str(platform or "").strip().lower()
    if p and p not in AVATAR_PLATFORMS:
        return 0
    keys: list[str] = []
    for raw in channels or []:
        for value in (str(raw or "").strip().lower().lstrip("@"), _avatar_channel_key(raw)):
            if value and value not in keys:
                keys.append(value)
    if not keys:
        return 0
    sql = "DELETE FROM channel_avatars WHERE (" + " OR ".join(
        "lower(channel) = ?" for _ in keys
    ) + ")"
    params: list[str] = list(keys)
    if p:
        sql += " AND platform = ?"
        params.append(p)
    try:
        return execute(sql, tuple(params)).rowcount
    except Exception:  # noqa: BLE001 - a missing table is not fatal
        logger.debug("channel avatar delete failed for %s", keys, exc_info=True)
        return 0


def channel_avatars(channels: list[str]) -> list[dict]:
    """Only channels WITH a stored avatar, in request order, Twitch first.

    An empty DB returns no items: the caller's initials path owns the missing
    case, so a row here always means a real URL was once captured.
    """
    keys: list[str] = []
    seen: set[str] = set()
    candidates: set[str] = set()
    for raw in channels or []:
        name = _avatar_channel_key(raw)
        if name and name not in seen:
            seen.add(name)
            keys.append(name)
        # Rows captured before canonicalisation can still be keyed by the
        # full ref. Include that spelling in the read, then map it back to the
        # handle so the caller can find it.
        stored = str(raw or "").strip().lower().lstrip("@")
        if stored:
            candidates.add(stored)
            candidates.add(name)
    candidates.update(keys)
    if not keys:
        return []
    wanted = set(keys)
    found: dict[str, dict[str, tuple[int, str, str]]] = {}

    def absorb(row: Any) -> None:
        key = _avatar_channel_key(row["channel"])
        if key not in wanted:
            return
        slot = found.setdefault(key, {})
        platform = row["platform"]
        # An exact-key row wins over a legacy ref; then the newest capture wins,
        # never an arbitrary SQLite row order.
        exact = 0 if str(row["channel"]).strip().lower().lstrip("@") == key else 1
        stamp = str(row["fetched_at"] or "")
        prev = slot.get(platform)
        if prev is None or exact < prev[0] or (exact == prev[0] and stamp > prev[1]):
            slot[platform] = (exact, stamp, row["url"])

    try:
        ordered = sorted(candidates - {""})
        for i in range(0, len(ordered), 500):
            chunk = ordered[i:i + 500]
            marks = ",".join("?" for _ in chunk)
            for row in query(
                f"SELECT channel, platform, url, fetched_at "
                f"FROM channel_avatars WHERE lower(channel) IN ({marks})",
                tuple(chunk),
            ):
                absorb(row)
        # A bare handle cannot reconstruct the full URL that an older writer
        # used as a key. Measured 2026-11-24: all 25 such rows are YouTube, so
        # only channels still lacking a YouTube row pay for this scan; the
        # canonical check in absorb() rejects lookalike handles.
        missing = [name for name in keys if "youtube" not in found.get(name, {})]
        for i in range(0, len(missing), 100):
            chunk = missing[i:i + 100]
            clause = " OR ".join("lower(channel) LIKE ?" for _ in chunk)
            for row in query(
                f"SELECT channel, platform, url, fetched_at FROM channel_avatars WHERE {clause}",
                tuple(f"%{name}" for name in chunk),
            ):
                absorb(row)
    except Exception:  # noqa: BLE001 - a missing table degrades to no avatars
        logger.debug("channel avatars read failed", exc_info=True)
        return []
    return [
        {"channel": name, "avatars": {p: found[name][p][2] for p in AVATAR_PLATFORMS if p in found[name]}}
        for name in keys
        if name in found
    ]


# --- scheduler top-priority windows --------------------------------------

# Default window a channel stays top-priority after being added or viewed.
# 30 min at the scheduler's 180 s pass cadence = ~10 passes — enough for a
# fresh channel's first ingests without starving the older backlog forever.
PRIORITY_WINDOW_S = 1800.0


def mark_channel_priority(
    platform: str, channel_key: str, *, window_s: float = PRIORITY_WINDOW_S
) -> None:
    """Top-priority this channel for the archive scheduler until now+window_s.

    The key is lowercased to match the scheduler's lower(channel) joins.
    Upsert semantics: repeat marks (repeated page views) extend the window."""
    key = (channel_key or "").strip().lower()
    if not key or platform not in PLATFORMS:
        return
    from datetime import datetime, timedelta, timezone

    until = (datetime.now(timezone.utc) + timedelta(seconds=window_s)).isoformat(
        timespec="seconds"
    )
    execute(
        """INSERT INTO channel_priorities (platform, channel_key, priority_until)
           VALUES (?, ?, ?)
           ON CONFLICT(platform, channel_key) DO UPDATE SET
             priority_until=excluded.priority_until""",
        (platform, key, until),
    )


def priority_channel_keys() -> set[tuple[str, str]]:
    """(platform, channel_key) pairs still inside their priority window.

    Snapshot-cached for the hot-read TTL: read once per scheduler pass, written
    only when the user opens/adds a channel."""
    def _produce() -> set[tuple[str, str]]:
        now = _now_iso()
        rows = query(
            "SELECT platform, channel_key FROM channel_priorities WHERE priority_until > ?",
            (now,),
        )
        return {(r["platform"], r["channel_key"]) for r in rows}

    return _snapshot_get("priority_channel_keys", 2.0, _produce)


def expire_channel_priorities() -> int:
    """Drop expired priority rows (lazy housekeeping); returns count removed."""
    now = _now_iso()
    cur = execute("DELETE FROM channel_priorities WHERE priority_until <= ?", (now,))
    return cur.rowcount



def list_indexed_channels() -> list[dict]:
    """Minimal channel identities known to the browse index.

    channel_snapshots holds one row per (platform, channel_key) that ever had
    a successful fetch. Rows are grouped by lowercase key across platforms —
    the same handle on Twitch/Kick/YouTube joins into one identity; a channel
    with a different YouTube handle surfaces as its own identity (the index
    stores no canonical cross-platform id). Returns dicts shaped like sparse
    saved-channel entries: id, displayName, kickSlug, twitchSlug, youtubeSlug.
    """
    rows = query(
        "SELECT platform, channel_key FROM channel_snapshots ORDER BY channel_key"
    )
    grouped: dict[str, dict[str, str]] = {}
    for r in rows:
        key = (r["channel_key"] or "").strip()
        if not key:
            continue
        g = grouped.setdefault(key.lower(), {})
        if not g.get(r["platform"]):
            g[r["platform"]] = key
    out: list[dict] = []
    for key, g in grouped.items():
        display = g.get("twitch") or g.get("kick") or g.get("youtube") or key
        out.append(
            {
                "id": f"idx_{key}",
                "displayName": display,
                "kickSlug": g.get("kick", ""),
                "twitchSlug": g.get("twitch", ""),
                "youtubeSlug": g.get("youtube", ""),
            }
        )
    return out


def forget_channel_snapshots(index_id: str) -> None:
    """Drop every channel_snapshots row for an idx_* channel identity.

    The id is 'idx_' + the lowercase grouped key; rows may store the key in
    any case, so match case-insensitively. Called when the user removes an
    indexed channel from the saved list — without this the next GET /settings
    reconcile would instantly re-add it."""
    key = (index_id or "").strip()
    if not key.startswith("idx_"):
        return
    execute(
        "DELETE FROM channel_snapshots WHERE LOWER(channel_key) = ?",
        (key[4:],),
    )

def list_videos(
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    video_id: Optional[str] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> list[dict]:
    sql = "SELECT * FROM videos WHERE 1=1"
    params: list[Any] = []
    if platform:
        sql += " AND platform = ?"
        params.append(platform)
    if channel:
        sql += " AND channel = ?"
        params.append(channel)
    if video_id:
        # MEASURED 2026-11-14: without this, a caller that wants ONE video's
        # park reason (src/captionsPark.ts `fetchParkedReason`) pulled every row
        # of a platform — 2.74 s for 21 622 rows — because the route had no
        # way to scope by id. The index is (platform, video_id).
        sql += " AND video_id = ?"
        params.append(video_id)
    sql += " ORDER BY started_at DESC"
    # MEASURED 2026-11-14: the route had no LIMIT at all, so a request for one
    # row returned all 21 626 (1 640 ms) — the owner's 1.3 s archive click
    # while the box was busy. A page is a page; an unbounded read is a full
    # table materialisation in Python, which no index can save.
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(0, int(limit)))
        if offset:
            sql += " OFFSET ?"
            params.append(max(0, int(offset)))
    return [dict(r) for r in query(sql, params)]


# --- channel language (WS-3) ---------------------------------------------

def set_channel_language(platform: str, channel: str, language: Optional[str]) -> None:
    """Persist the per-channel language on every video row of the channel.

    This is the single owner of the detected channel language — the API/UI
    read it from videos.channel_language. Called by the platform-clue path
    at fetch time and by the transcript aggregation (channel_language.py)."""
    execute(
        "UPDATE videos SET channel_language = ?, updated_at = updated_at "
        "WHERE platform = ? AND lower(channel) = lower(?)",
        (language, platform, channel),
    )


def video_channel(platform: str, video_id: str) -> Optional[str]:
    """Channel slug of an archived video (None when the row is absent)."""
    row = query(
        "SELECT channel FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return row[0]["channel"] if row else None


def video_channel_language(platform: str, video_id: str) -> Optional[str]:
    """Stored channel_language of the video's channel (None = unknown)."""
    row = query(
        "SELECT channel_language FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return row[0]["channel_language"] if row and row[0]["channel_language"] else None


def channel_language_tally(platform: str, channel: str) -> list[dict]:
    """Transcript-language evidence per channel: [{language, segments, videos}].

    Whisper/YT-caption rows carry a per-segment lang tag (transcripts.lang);
    the tally over all of a channel's transcribed sections is the empirical
    language distribution the aggregation heuristic uses.

    DRIVEN FROM `videos`, NOT FROM `transcripts`. The obvious form of this
    query — `JOIN videos v ON … WHERE lower(v.channel)=lower(?)` — makes SQLite
    scan the whole `transcripts` lang index (**5 861 707 rows** on this box) and
    probe `videos` 5.8 M times for one channel's answer. Measured 2026-11-09:
    one call took **7 997 / 13 145 / 15 148 ms** and read hundreds of MB, and
    `/api/channel/videos` calls it per platform per channel while the startup
    wave opens every saved channel — the 523-884 MB/s read burst the watcher
    attributed to `backend/run.py`.
    The channel's own video ids are a few hundred rows, so they are fetched
    first and the tally is a bounded set of `idx_transcripts_video` range scans:
    same answer, ~5 000x less work (see the measurement in the receipt).
    """
    vids = [
        r["video_id"]
        for r in query(
            "SELECT video_id FROM videos WHERE platform = ? AND lower(channel) = lower(?)",
            (platform, channel),
        )
    ]
    if not vids:
        return []
    tally: dict[str, dict] = {}
    # 500 ids per statement keeps every bind list far below SQLite's limit.
    for i in range(0, len(vids), 500):
        chunk = vids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for r in query(
            f"""SELECT lang AS language, COUNT(*) AS segments,
                       COUNT(DISTINCT video_id) AS videos
                  FROM transcripts INDEXED BY idx_transcripts_video
                 WHERE platform = ? AND video_id IN ({marks})
                   AND lang IS NOT NULL AND lang != ''
                 GROUP BY lang""",
            [platform, *chunk],
        ):
            lang = r["language"]
            slot = tally.get(lang)
            if slot is None:
                tally[lang] = {
                    "language": lang,
                    "segments": int(r["segments"]),
                    "videos": int(r["videos"]),
                }
            else:
                # `videos` is exact per chunk, and the chunks partition UNIQUE
                # ids (`videos` PK is (platform, video_id)), so no video can
                # appear in two chunks and the sum IS the channel-wide distinct
                # count. The second "exact" pass this used to run was redundant
                # AND unbounded: it bound one variable per channel video, so a
                # channel with more than SQLite's MAX_VARIABLE_NUMBER videos
                # (32 766 measured on this build) raised `too many SQL
                # variables` inside a request that has no handler — a 500 on
                # the channel page. Measured 2026-11-09 by review: the extra
                # pass was 53 % of a 2 554 ms cold tally for zero change in the
                # answer.
                slot["segments"] += int(r["segments"])
                slot["videos"] += int(r["videos"])
    return sorted(tally.values(), key=lambda r: -r["segments"])


def channel_video_languages(platform: str, channel: str) -> list[dict]:
    """Platform-clue evidence: distinct stored channel_language + row counts.

    The clue fetch stamps videos.channel_language at channel-list refresh
    time; the aggregation reads it back here to weigh clue vs tally."""
    return [
        dict(r)
        for r in query(
            """SELECT channel_language AS language, COUNT(*) AS videos
               FROM videos
               WHERE platform = ? AND lower(channel) = lower(?)
                 AND channel_language IS NOT NULL AND channel_language != ''
               GROUP BY channel_language
               ORDER BY videos DESC""",
            (platform, channel),
        )
    ]


def channel_original_languages(platform: str, channel: str) -> Optional[list[dict]]:
    """WS-4 clue: videos.original_language consensus, read DEFENSIVELY.

    WS-4 (original titles) adds videos.original_language in parallel — the
    column may not exist on this build, so the read is guarded by a PRAGMA
    table_info check instead of crashing on sqlite3.OperationalError.
    Returns None when the column is absent (no evidence)."""
    cols = {row[1] for row in query("PRAGMA table_info(videos)")}
    if "original_language" not in cols:
        return None
    return [
        dict(r)
        for r in query(
            """SELECT original_language AS language, COUNT(*) AS videos
               FROM videos
               WHERE platform = ? AND lower(channel) = lower(?)
                 AND original_language IS NOT NULL AND original_language != ''
               GROUP BY original_language
               ORDER BY videos DESC""",
            (platform, channel),
        )
    ]


def videos_missing_original_title(platform: str, channel: str, limit: int) -> list[dict]:
    """YouTube rows for a channel still lacking original_title (WS-4 backfill).

    Newest first; the caller (archive_ytdlp.backfill_original_titles) applies
    its own throttle + failure cooldown on top."""
    rows = query(
        """SELECT video_id, title FROM videos
           WHERE platform = ? AND lower(channel) = lower(?) AND (original_title IS NULL OR original_title = '')
           ORDER BY started_at DESC LIMIT ?""",
        (platform, channel, max(1, int(limit))),
    )
    return [dict(r) for r in rows]


def set_original_title(
    platform: str,
    video_id: str,
    original_title: Optional[str],
    original_language: Optional[str],
) -> None:
    """Store the WS-4 original title/language for one video.

    COALESCE keeps existing values, so a caller that only knows one of the
    two fields (e.g. the language without a trustworthy title) never wipes
    the other. Stored `title` is deliberately NOT touched — display paths
    prefer original_title, the archive keeps the walk-time copy."""
    execute(
        """UPDATE videos
           SET original_title = COALESCE(?, original_title),
               original_language = COALESCE(?, original_language),
               updated_at = ?
           WHERE platform = ? AND video_id = ?""",
        (original_title, original_language, _now_iso(), platform, video_id),
    )

# --- messages -------------------------------------------------------------

# Cross-writer dedupe window: multiple capture paths write the same live
# message at slightly different offsets (watchdog live sink anchored to the
# stream-start epoch vs Twitch GQL video-relative backfill vs YouTube replay
# ingest), so an identical (username, text) row can arrive from a second
# writer a couple of seconds apart. Rows inside this window are skipped.
_CROSS_FLUSH_DEDUPE_WIN_S = 2.0

# Bounded-commit size for insert_messages: caps how long one SQLite write
# transaction can hold the DB busy. A 100k-row backfill batch would
# otherwise lock out concurrent readers/checkpoints for the whole insert.
_MESSAGES_COMMIT_CHUNK = 5000


def insert_messages(platform: str, video_id: str, rows: Iterable[dict]) -> int:
    """Batch insert chat rows; each row: offset_sec, user_id, username, text,
    badges (list), emotes (list), ts (optional ISO).

    Spam collapse: consecutive rows with IDENTICAL username+text whose offset
    delta is within 60 s merge into a single stored row; the stored row's
    spam_count counts the merged messages (chat spam floods one row instead
    of a thousand). Collapse runs within the batch AND across flushes: the
    batch's first run merges into the LAST stored row for this video when it
    matches (chat_sinks flush every 5 s / 100 rows, so a burst spans flushes).

    Cross-writer dedupe: every remaining run is skipped when an identical
    (username, text) row already exists within +/-_CROSS_FLUSH_DEDUPE_WIN_S
    (the (platform, video_id, offset_sec) index bounds the probe to the few
    rows in the window). Multiple writers clock the same message differently,
    so without this gate each writer appends its own copy of every message.

    Returns the ACCEPTED count — every row that arrived, collapsed or not
    (chat_sinks/base.py rows_flushed and the ingest API 'inserted' field
    build on this). Idempotent: a re-sent row whose offset is <= the stored
    row's (delta 0) is consumed without bumping spam_count, so replaying a
    flush never double-counts.

    Commits in _MESSAGES_COMMIT_CHUNK-sized chunks (not one giant
    transaction) so a 100k-row batch never holds the SQLite write lock for
    the whole insert; a mid-batch failure leaves the earlier chunks
    committed and rolls back only the current one. Backfill pages and live
    sink flushes are far below the chunk size, so their per-call atomicity
    is unchanged.

    only the batch's FIRST run merges cross-flush (per contract,
    the last stored row). A burst whose text differs from the last row but
    matches an earlier one starts a new row; upgrade path is merging against
    the last row per username+text, or per-message ids."""
    batch = sorted(
        (dict(r) for r in rows),
        key=lambda r: float(r["offset_sec"]),
    )
    if not batch:
        return 0

    # Collapse within the batch first: each run of identical username+text
    # with 0 < offset delta <= 60 s becomes ONE anchor row carrying the run's
    # count. A delta <= 0 duplicate (same offset re-send) is consumed without
    # bumping, keeping replays idempotent.
    runs: list[tuple[dict, int]] = []
    anchor: Optional[dict] = None
    count = 0
    for r in batch:
        if anchor is None:
            anchor, count = r, 1
            continue
        same = anchor["username"] == r.get("username", "") and anchor["text"] == r["text"]
        delta = float(r["offset_sec"]) - float(anchor["offset_sec"])
        if same and 0 < delta <= 60.0:
            count += 1  # merge into the anchor
        elif same and delta <= 0:
            pass  # re-sent duplicate — consumed, no bump
        else:
            runs.append((anchor, count))
            anchor, count = r, 1
    runs.append((anchor, count))

    accepted = len(batch)
    # MEASURED 2026-11-27: a backfill's insert_messages held _lock AND
    # BEGIN IMMEDIATE from the first dedupe probe to the final COMMIT (40/40
    # py-spy dumps over 24 s in the transcribe child, three execute() threads
    # parked on _lock). Read-only probes belong on the per-thread read conn;
    # the write lock must cover only the DML it actually guards.
    first_anchor, first_count = runs[0]
    stored_rows = query(
        """SELECT id, offset_sec, username, text, spam_count
           FROM messages WHERE platform = ? AND video_id = ?
           ORDER BY offset_sec DESC, id DESC LIMIT 1""",
        (platform, video_id),
    )
    stored = stored_rows[0] if stored_rows else None
    if stored is not None:
        same = (
            stored["username"] == first_anchor.get("username", "")
            and stored["text"] == first_anchor["text"]
        )
        delta = float(first_anchor["offset_sec"]) - float(stored["offset_sec"])
        if same and 0 < delta <= 60.0:
            # Continuation of the previous flush's burst: bump the
            # stored row and re-anchor it at the newest offset (a
            # re-sent duplicate then lands at delta 0 and is consumed).
            # COALESCE keeps a stored platform color when the new
            # anchor carries none.
            with write_transaction() as conn:
                conn.execute(
                    "UPDATE messages SET spam_count = ?, offset_sec = ?, "
                    "color = COALESCE(?, color) WHERE id = ?",
                    (int(stored["spam_count"]) + first_count,
                     first_anchor["offset_sec"], first_anchor.get("color"),
                     stored["id"]),
                )
            runs = runs[1:]
        elif same and delta <= 0:
            runs = runs[1:]  # re-send of the stored row — already counted

    # Cross-writer dedupe: after the first-run merge above, drop any
    # remaining anchor whose identical (username, text) row is already
    # stored within +/-_CROSS_FLUSH_DEDUPE_WIN_S. The index bounds the
    # probe to the few rows in the window; skipped rows are consumed
    # (accepted still counts them) without touching spam_count — a
    # parallel writer's copy is not spam continuation.
    kept: list[tuple[dict, int]] = []
    for anchor, count in runs:
        offset = float(anchor["offset_sec"])
        hit = query(
            """SELECT 1 FROM messages
               WHERE platform = ? AND video_id = ?
                 AND username = ? AND text = ?
                 AND offset_sec BETWEEN ? AND ?
               LIMIT 1""",
            (platform, video_id, anchor.get("username", ""), anchor["text"],
             offset - _CROSS_FLUSH_DEDUPE_WIN_S,
             offset + _CROSS_FLUSH_DEDUPE_WIN_S),
        )
        if not hit:
            kept.append((anchor, count))
    runs = kept

    # One short BEGIN IMMEDIATE per chunk: _lock AND SQLite's write lock are
    # released between chunks, so a 100k-row backfill can no longer park every
    # writer behind it for the whole batch. Cross-flush merge and dedupe
    # probes ran above, before any insert, so chunk boundaries cannot change
    # their outcome. On failure mid-batch only the CURRENT chunk rolls back
    # (earlier chunks stay committed) — callers are idempotent re-runs, so
    # partial batches are safe. The messages_ai trigger writes the FTS entry.
    for start in range(0, len(runs), _MESSAGES_COMMIT_CHUNK):
        with write_transaction() as conn:
            for anchor, count in runs[start:start + _MESSAGES_COMMIT_CHUNK]:
                conn.execute(
                    """INSERT INTO messages (platform, video_id, offset_sec,
                       user_id, username, display_name, text, badges, emotes, ts, color, spam_count)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        platform,
                        video_id,
                        float(anchor["offset_sec"]),
                        anchor.get("user_id"),
                        anchor.get("username", ""),
                        anchor.get("display_name"),
                        anchor["text"],
                        json.dumps(anchor.get("badges", []), ensure_ascii=False),
                        json.dumps(anchor.get("emotes", []), ensure_ascii=False),
                        anchor.get("ts"),
                        anchor.get("color"),
                        count,
                    ),
                )
    if runs:
        # F5.3: a content write invalidates the row-count cache so the next
        # vocab/bigram warm probe sees the new count, not a stale one.
        _bump_content_ref("messages")
        _bump_content_ref("messages_fts")
        # Own transaction via conn.execute() - never reaches the execute()
        # funnel that bumps the search generation (see _SEARCH_CACHE_TTL_S).
        # Named, so a chat write retires chat-dependent entries only: chat
        # ingest is the continuous writer that made the cache unusable
        # (measured 2026-10-24: 9 ms and 6 159 ms for the same call).
        _bump_search_gen("messages")
    return accepted


# How often the chat dedupe may do a full-table pass. Every other run scans
# only the rows written since the previous run (see dedupe_messages).
_CHAT_DEDUPE_FULL_INTERVAL_SEC = 7 * 24 * 3600.0
# The routine pass scans "rows written since the last clean run". After a long
# shutdown that window is the whole gap, and the pass is O(that window) while
# the table only grows. MEASURED on this box's 16.2 GB archive, four boots,
# same call: 49.2 s for ZERO duplicate rows (2026-11-16T18:14), 45.1 s for 29,
# 47.4 s for 108, 73.2 s for 144 (2026-11-19T00:21) - a constant multi-minute
# cost for near-zero work, paid while the owner's first clicks waited, with a
# 4 KB/op SQLite read profile at 14k ops/s. Above this many rows the pass is
# skipped outright and the weekly deep pass owns cleanup: a boot must never
# scan a gap it did not create.
_CHAT_DEDUPE_WINDOW_MAX_ROWS = 250_000


def _chat_rows_since(after_id: int) -> int:
    """Rows newer than the dedupe watermark. One index range count, read on the
    per-thread READ connection so the count never waits for a writer."""
    try:
        row = query("SELECT COUNT(*) AS n FROM messages WHERE id > ?", (after_id,))
        return int(row[0]["n"]) if row else 0
    except sqlite3.Error:
        return -1


# How many (platform, video_id) pairs _dedupe_full_pass takes per read page.
# The page is a COVERING INDEX walk of idx_messages_video - measured on a
# 180k-row scratch table: 3 000 videos paged in 26 ms, no table access, no
# temp b-tree - so paging keeps the video list off the heap without costing an
# extra scan.
_DEDUPE_FULL_VIDEO_PAGE = 200


def _dedupe_full_pass() -> int:
    """The weekly deep dedupe, one video at a time. Returns rows deleted.

    Exact and idempotent: for each (platform, video_id) it keeps the MIN rowid
    per (offset_sec, username, text) - the same rows the single-statement
    `DELETE ... WHERE id NOT IN (SELECT MIN(id) ... GROUP BY platform,
    video_id, offset_sec, username, text)` kept, because the platform and
    video_id in that GROUP BY are constant inside one video.

    WHY per video (measured 2026-11-26): the single-statement form held the
    SQLite write lock for 546.8 s on the live 17M-row archive and every writer
    in the other four processes died on `database is locked`. On a 1.2M-row
    scratch table of this exact shape the longest continuous lock stretch fell
    from 1 717 ms to 70 ms with the same rows deleted; each video is one short
    `write_transaction()` (BEGIN IMMEDIATE) and the lock is released between
    them, so the longest hold is one video, never the table.
    """
    deleted = 0
    after: tuple[str, str] = ("", "")
    delete_sql = (
        "DELETE FROM messages WHERE platform = ? AND video_id = ? AND id NOT IN ("
        "  SELECT MIN(id) FROM messages WHERE platform = ? AND video_id = ?"
        "  GROUP BY offset_sec, username, text)"
    )
    while True:
        page = query(
            "SELECT platform, video_id FROM messages "
            "WHERE (platform, video_id) > (?, ?) "
            "GROUP BY platform, video_id "
            "ORDER BY platform, video_id LIMIT ?",
            (after[0], after[1], _DEDUPE_FULL_VIDEO_PAGE),
        )
        if not page:
            return deleted
        for row in page:
            plat, vid = row["platform"], row["video_id"]
            with write_transaction() as conn:
                deleted += conn.execute(delete_sql, (plat, vid, plat, vid)).rowcount
        after = (page[-1]["platform"], page[-1]["video_id"])


def dedupe_messages() -> int:
    """Delete exact-duplicate chat rows, keeping the MIN rowid per
    (platform, video_id, offset_sec, username, text); returns the deleted
    count.

    Pre-fix builds wrote the same message more than once when multiple
    capture paths landed the IDENTICAL (offset_sec, username, text) row
    (watchdog live sink vs GQL backfill vs YouTube replay ingest, and the
    yt_live tail's post-rename full re-send). The key is exact — no window —
    so two genuinely distinct messages never merge, and the operation is
    idempotent: a second run finds nothing and deletes 0 rows.

    Bounded, and scheduled rather than obligatory. ``semantic_meta`` keeps the
    high-water mark of the last clean run (``chat_dedupe_max_id``) and the time
    of the last deep pass (``chat_dedupe_full_at``):

    * nothing written since the last run -> skip outright (an index lookup, not
      a scan); duplicates always have a newer twin, so "nothing new" means
      "nothing to do";
    * a routine run scans only the rows written since that watermark;
    * a deep pass over the whole table runs once a week (and on the first run
      after this change), because a twin that straddles a watermark keeps the
      newer row and only the deep pass collapses it.

    That matters on the live archive: ~17M chat rows in a 9.6 GB database made
    every boot pay a minutes-long full pass that evicted the page cache.
    Measured 2026-10-20: a Twitch preview click that resolves in 2.6 s in
    isolation answered in 7.1 s inside the app, with py-spy showing this
    thread holding the GIL.
    """
    # READS go through query() (a per-thread READ connection, no _lock and no
    # write transaction): the scan that decides WHAT to delete must never make
    # another process's writer wait.
    try:
        row = query("SELECT COALESCE(MAX(id), 0) AS n FROM messages")
        current_max = int(row[0]["n"]) if row else 0
    except sqlite3.Error:
        current_max = -1
    try:
        stored = query("SELECT value FROM semantic_meta WHERE key='chat_dedupe_max_id'")
        stored_max = (
            int(stored[0]["value"])
            if stored and stored[0]["value"] not in (None, "")
            else None
        )
    except (sqlite3.Error, ValueError):
        stored_max = None
    if current_max >= 0 and stored_max is not None and stored_max == current_max:
        return 0
    try:
        row = query("SELECT value FROM semantic_meta WHERE key='chat_dedupe_full_at'")
        stored_full_at = float(row[0]["value"]) if row and row[0]["value"] else 0.0
    except (sqlite3.Error, ValueError):
        stored_full_at = 0.0
    need_full = (
        stored_max is None
        or (time.time() - stored_full_at) >= _CHAT_DEDUPE_FULL_INTERVAL_SEC
    )
    if need_full:
        # First pass, or the periodic deep one. The whole-table sweep is
        # CHUNKED BY VIDEO (see _dedupe_full_pass): measured 2026-11-26 on the
        # live archive, ONE `DELETE ... WHERE id NOT IN (SELECT MIN(id) ...
        # GROUP BY ...)` over 17M rows held the write lock for 546.8 s
        # (api-seat.log: "1759 duplicate row(s) removed in 546.8s") while every
        # other process's writer waited out its busy_timeout and raised
        # `database is locked`. Per video the same delete is EXACT - the key is
        # (platform, video_id, offset_sec, username, text), so grouping inside
        # one video's rows answers the same MIN - and the lock is released
        # between videos.
        deleted = _dedupe_full_pass()
    else:
        pending = _chat_rows_since(stored_max) if stored_max is not None else 0
        if pending > _CHAT_DEDUPE_WINDOW_MAX_ROWS:
            logger.info(
                "chat dedupe skipped: %d rows since the last clean run "
                "(> %d); the weekly deep pass owns it",
                pending,
                _CHAT_DEDUPE_WINDOW_MAX_ROWS,
            )
            return 0
        # Routine pass: only rows written since the last clean run can carry a
        # duplicate twin, so scan that window instead of the whole table. Twins
        # are written by the same ingest a few rows apart, so they share a
        # window; a twin that straddles the watermark keeps the newer row (same
        # offset, username and text - only the id differs) and the weekly deep
        # pass collapses it. BEGIN IMMEDIATE, not a deferred `with conn:`: a
        # deferred transaction whose first statement reads gets a snapshot that
        # a concurrent commit makes un-upgradable (0.0 ms BUSY, see
        # write_transaction).
        sql = (
            "DELETE FROM messages WHERE id IN ("
            "  SELECT id FROM ("
            "    SELECT id, ROW_NUMBER() OVER ("
            "      PARTITION BY platform, video_id, offset_sec, username, text"
            "      ORDER BY id) AS rn"
            "    FROM messages WHERE id > ?"
            "  ) WHERE rn > 1)"
        )
        with write_transaction() as conn:
            deleted = conn.execute(sql, (stored_max,)).rowcount
    # Record the watermark AFTER the delete: a deleted row may itself have held
    # MAX(id), and re-reading is a cheap index lookup that keeps the next boot
    # from re-running a pass it has nothing to do.
    try:
        row = query("SELECT COALESCE(MAX(id), 0) AS n FROM messages")
        after_max = int(row[0]["n"]) if row else 0
        marks = [("chat_dedupe_max_id", str(after_max))]
        if need_full:
            marks.append(("chat_dedupe_full_at", str(time.time())))
        with write_transaction() as conn:
            for key, value in marks:
                conn.execute(
                    "INSERT INTO semantic_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
    except sqlite3.Error:
        logger.debug("chat dedupe watermark not stored", exc_info=True)
    if deleted:
        # Bulk delete leaves the FTS index fragmented — merge it like the
        # post-backfill path does so searches stay fast.
        optimize_fts()
        # Counting invalidation too (gate F-rowcount): the DELETE moved rows
        # in both tables; mirror insert_messages' hooks so the next warm
        # probe re-COUNTs instead of serving the stale total for up to
        # _ROWCOUNT_TTL_S.
        _bump_content_ref("messages")
        _bump_content_ref("messages_fts")
        # Same bypass caveat: own transaction, so retire memoised searches.
        _bump_search_gen()
    return deleted


CHAT_WINDOW_HALF_LIMIT = 200
CHAT_FROM_OFFSET_LIMIT = 5000


def chat_window(
    platform: str,
    video_id: str,
    offset_sec: float,
    half: float = 30.0,
    limit: Optional[int] = None,
    max_text_bytes: Optional[int] = None,
) -> tuple[list[dict], bool]:
    """Chat rows for a video, time-ordered. Returns (rows, truncated).

    half > 0 → the classic ±half window around offset_sec (BETWEEN, capped at
    CHAT_WINDOW_HALF_LIMIT rows, or a lower requested limit). half <= 0 → "from
    offset onward": every row with offset_sec >= offset_sec, capped at
    `limit` rows (default CHAT_FROM_OFFSET_LIMIT) — the popup's
    whole-history-from-hit view. Both caps probe LIMIT cap+1, so truncated
    is honest: True only when a tail beyond the cap was cut off.

    A truncated tail is paginated by re-calling with offset_sec = the last
    delivered row's offset_sec: the inclusive >= boundary re-returns rows
    sharing that offset (so a page cut inside a same-offset run never skips
    the run's tail), and the client dedupes by row identity. if
    archive data ever produces a run of identical offset_sec longer than the
    page cap, this would stall (the page never advances past the run) —
    upgrade path: keyset pagination on (offset_sec, id). Nearby callers may
    pass max_text_bytes to project a bounded UTF-8 text prefix and the original
    text byte length; the default path retains the full legacy row shape."""
    if half is not None and half > 0:
        cap = CHAT_WINDOW_HALF_LIMIT if limit is None else min(
            CHAT_WINDOW_HALF_LIMIT, max(1, int(limit)),
        )
        if max_text_bytes is not None:
            text_cap = max(1, int(max_text_bytes))
            rows = query(
                """SELECT id, platform, video_id, offset_sec,
                          substr(username, 1, 128) AS username,
                          length(username) > 128 AS _username_truncated,
                          substr(CAST(text AS BLOB), 1, ?) AS _text_prefix,
                          length(CAST(text AS BLOB)) AS text_bytes_original,
                          spam_count, substr(ts, 1, 64) AS ts,
                          length(ts) > 64 AS _timestamp_truncated
                   FROM messages
                   WHERE platform = ? AND video_id = ?
                     AND offset_sec BETWEEN ? AND ?
                   ORDER BY offset_sec, id LIMIT ?""",
                (text_cap, platform, video_id, offset_sec - half,
                 offset_sec + half, cap + 1),
            )
            bounded: list[dict] = []
            for row in rows[:cap]:
                item = dict(row)
                prefix = item.pop("_text_prefix") or b""
                if isinstance(prefix, str):
                    prefix_bytes = prefix.encode("utf-8", errors="replace")
                else:
                    prefix_bytes = bytes(prefix)
                item["text"] = prefix_bytes.decode("utf-8", errors="ignore")
                item["text_truncated"] = int(item["text_bytes_original"] or 0) > len(prefix_bytes)
                item["username_truncated"] = bool(item.pop("_username_truncated"))
                item["timestamp_truncated"] = bool(item.pop("_timestamp_truncated"))
                bounded.append(item)
            return bounded, len(rows) > cap
        rows = query(
            """SELECT * FROM messages
               WHERE platform = ? AND video_id = ?
                 AND offset_sec BETWEEN ? AND ?
               ORDER BY offset_sec, id LIMIT ?""",
            (platform, video_id, offset_sec - half, offset_sec + half, cap + 1),
        )
        return [dict(r) for r in rows[:cap]], len(rows) > cap
    cap = CHAT_FROM_OFFSET_LIMIT if limit is None else max(1, int(limit))
    rows = query(
        """SELECT * FROM messages
           WHERE platform = ? AND video_id = ? AND offset_sec >= ?
           ORDER BY offset_sec LIMIT ?""",
        (platform, video_id, offset_sec, cap + 1),
    )
    truncated = len(rows) > cap
    return [dict(r) for r in rows[:cap]], truncated


def chat_group_window(
    members: list[dict],
    offset_sec: float,
    member_offsets: dict[str, float],
    limit: int,
) -> tuple[list[dict], bool]:
    """Return one globally ordered full-history page for a bounded group.

    The route caps groups at eight members. One ordered cursor per member is
    merged lazily, so Python holds at most one pending row per member plus the
    requested page instead of fetching `limit + 1` rows for every member.
    Offset order is primary; member order breaks ties, then id makes ties
    within a member stable. The extra row reports whether another page exists.
    """
    if not members:
        return [], False
    cap = max(1, int(limit))
    cursors: list[sqlite3.Cursor] = []
    heap: list[tuple[float, int, int, sqlite3.Row]] = []
    result: list[dict] = []
    truncated = False
    started_at = time.perf_counter()
    global _read_ops
    with _read_ops_lock:
        _read_ops += len(members)
    try:
        conn = _get_read_conn()
        for index, member in enumerate(members):
            platform = str(member["platform"])
            video_id = str(member["video_id"])
            cursor = conn.execute(
                """SELECT * FROM messages
                   WHERE platform = ? AND video_id = ? AND offset_sec >= ?
                   ORDER BY offset_sec, id""",
                _bind((platform, video_id, member_offsets.get(platform, offset_sec))),
            )
            cursors.append(cursor)
            row = cursor.fetchone()
            if row is not None:
                heapq.heappush(heap, (float(row["offset_sec"]), index, int(row["id"]), row))

        while heap:
            _row_offset, index, _row_id, row = heapq.heappop(heap)
            if len(result) >= cap:
                truncated = True
                break
            result.append(dict(row))
            next_row = cursors[index].fetchone()
            if next_row is not None:
                heapq.heappush(
                    heap,
                    (float(next_row["offset_sec"]), index, int(next_row["id"]), next_row),
                )
        return result, truncated
    finally:
        for cursor in cursors:
            cursor.close()
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        if _SLOW_QUERY_MS and elapsed_ms >= _SLOW_QUERY_MS:
            logger.warning(
                "slow grouped chat read %.1fms (>=%dms) thread=%s members=%d limit=%d",
                elapsed_ms, _SLOW_QUERY_MS, threading.current_thread().name,
                len(members), cap,
            )


def chat_group_members(
    platform: str, video_id: str, *, limit: int | None = None,
) -> list[dict]:
    """Every (platform, video_id) member of the video's canonical dedupe
    group — the set of platforms where the same live/VOD exists (video_aliases
    overrides included), requested video first, then the rest in dedupe-view
    order. A supplied limit returns at most limit+1 rows so a caller can report
    that a bounded group was cut. Videos with no canonical key (orphan rows)
    return just the requested video, so single-platform behavior is unchanged."""
    rows = query(
        """SELECT v.platform, v.video_id,
                  COALESCE(a.canonical_key, v.canonical_key) AS key
           FROM videos v
           LEFT JOIN video_aliases a USING (platform, video_id)
           WHERE v.platform = ? AND v.video_id = ?""",
        (platform, video_id),
    )
    if not rows or not rows[0]["key"]:
        return [{"platform": platform, "video_id": video_id}]
    key = rows[0]["key"]
    if limit is None:
        members = query(
            """SELECT v.platform, v.video_id
               FROM videos v
               LEFT JOIN video_aliases a USING (platform, video_id)
               WHERE COALESCE(a.canonical_key, v.canonical_key) = ?
               ORDER BY v.platform, v.video_id""",
            (key,),
        )
    else:
        members = query(
            """SELECT v.platform, v.video_id
               FROM videos v
               LEFT JOIN video_aliases a USING (platform, video_id)
               WHERE COALESCE(a.canonical_key, v.canonical_key) = ?
               ORDER BY (v.platform = ? AND v.video_id = ?) DESC,
                        v.platform, v.video_id
               LIMIT ?""",
            (key, platform, video_id, max(1, int(limit)) + 1),
        )
    out = [dict(r) for r in members]
    out.sort(key=lambda m: (m["platform"] != platform or m["video_id"] != video_id, m["platform"], m["video_id"]))
    return out


# How many of the channel's NEWEST captures the backlog query may read (see
# chat_history_for_channel's docstring for the measured numbers).
_CHAT_BACKLOG_VIDEO_SCAN = 25


def chat_history_for_channel(platform: str, channel: str, limit: int = 50) -> list[dict]:
    """Newest ``limit`` chat rows captured for one channel, oldest→newest —
    the Chatterino-style backlog the live panel pre-fills from.

    Spans every archived video of the channel (live captures included: the
    watchdog stores synthetic ``<platform>-live-<slug>-<epoch-ms>`` ids with
    the login in videos.channel, matched case-insensitively). Recency key is
    ts (ISO, lexicographically sortable) when present, else the
    video_id/offset_sec fallback (synthetic live ids embed epoch ms, so that
    key is chronological too). Best-effort by design: an empty DB or a
    channel with no captures returns [] — the endpoint must never 500.

    Two steps AND a video budget, on purpose. This used to be ONE query with
    ``JOIN videos v ... WHERE LOWER(TRIM(v.channel,'@')) = LOWER(?)``: a
    function on the joined column cannot use ``idx_messages_video``, so SQLite
    searched the whole messages table — measured by the watcher on 2026-11-07
    with the archive at 11.9 GB on H:: the backend was the box's top CPU
    consumer (456% of one core, 22.8% of the machine) and **read H: at
    213 MB/s** while two pool threads sat inside this function
    (``_slow_ydl`` in the same pool). Measured on the same archive, per call:

    ```
    old (all 1 501-2 341 videos of the channel)  15 391 / 29 015 / 34 547 ms
    new, newest CHAT_BACKLOG_VIDEO_SCAN videos         15 /  16 / 125 /   0 ms
    ```

    The panel wants the RECENT backlog, so the newest captures are enough: a
    channel whose chat lives only in an ancient capture now returns [] instead
    of paying thirty seconds for one row. Deliberately UNcached: the cost of a
    repeat call is 0-16 ms, and a cache in front of an archive that is being
    written to would hand the panel rows the caller already deleted.
    """
    cap = max(1, int(limit))
    # YouTube chat-room slugs arrive as the bare login ('titiltei') or with
    # the @ handle prefix ('@titiltei') depending on the caller (settings
    # store either; liveChatSlugFromUrl's youtube branch returns path[0] of
    # youtube.com URLs, which carries the @). videos.channel is stored
    # verbatim from settings. Normalize BOTH sides so every slug form finds
    # every stored form — one guard for all callers (backlog prefill, search
    # kick). Twitch/Kick logins never carry a prefix, so they are unaffected.
    slug = (channel or "").strip().lstrip("@")
    if not slug:
        return []
    vids = [
        r["video_id"]
        for r in query(
            """SELECT video_id FROM videos
               WHERE platform = ? AND LOWER(TRIM(channel, '@')) = LOWER(?)
               ORDER BY COALESCE(started_at, created_at) DESC
               LIMIT ?""",
            (platform, slug, _CHAT_BACKLOG_VIDEO_SCAN),
        )
    ]
    rows: list[dict] = []
    if vids:
        marks = ",".join("?" * len(vids))
        rows = [
            dict(r)
            for r in query(
                f"""SELECT username, text, ts, color
                    FROM messages
                    WHERE platform = ? AND video_id IN ({marks})
                    ORDER BY COALESCE(ts, video_id || '#' || printf('%020.0f', offset_sec)) DESC
                    LIMIT ?""",
                (platform, *vids, cap),
            )
        ]
        rows.reverse()
    return rows


# --- preview chat panel (WS-2) --------------------------------------------

def has_transcript(platform: str, video_id: str) -> bool:
    """True when the video has at least one transcript row (cheap EXISTS)."""
    return bool(
        query(
            "SELECT 1 FROM transcripts WHERE platform = ? AND video_id = ? LIMIT 1",
            (platform, video_id),
        )
    )


def youtube_chat_user_ids_without_display_name(limit: int = 20) -> list[str]:
    """Distinct YouTube chat author channel ids whose display name is unresolved.

    YouTube live-chat payloads carry the @handle (username) and the author's
    UC channel id, but NOT the displayed name — the resolver fetches it from
    the channel page and caches it in messages.display_name. Rows whose
    display name is already resolved (or that have no channel id) never
    come back, so repeated runs stay cheap."""
    rows = query(
        """SELECT DISTINCT user_id FROM messages
           WHERE platform = 'youtube'
             AND user_id IS NOT NULL AND user_id != ''
             AND user_id LIKE 'UC%'
             AND display_name IS NULL
           LIMIT ?""",
        (int(limit),),
    )
    return [r["user_id"] for r in rows]


# Rowid span one set_message_display_name transaction may touch. There is NO
# index on (platform, user_id), so the statement is a full scan of `messages`;
# bounding it by the INTEGER PRIMARY KEY turns that one unbounded write
# transaction (17M rows on the live archive) into ~70 short ones, each holding
# the write lock for a single id window. Same rows updated, same result.
_DISPLAY_NAME_ID_CHUNK = 250_000


def set_message_display_name(platform: str, user_id: str, display_name: str) -> int:
    """Cache one author's display name on every stored row (messages table).

    The user filter matches COALESCE(display_name, username), so a resolved
    name takes effect immediately for all videos the author appears in."""
    try:
        row = query("SELECT MIN(id) AS lo, MAX(id) AS hi FROM messages")
        lo = int(row[0]["lo"] or 0) if row else 0
        hi = int(row[0]["hi"] or 0) if row else 0
    except sqlite3.Error:
        return 0
    updated = 0
    sql = (
        "UPDATE messages SET display_name = ? "
        "WHERE id BETWEEN ? AND ? AND platform = ? AND user_id = ?"
    )
    for start in range(lo, hi + 1, _DISPLAY_NAME_ID_CHUNK):
        stop = start + _DISPLAY_NAME_ID_CHUNK - 1
        with write_transaction() as conn:
            updated += conn.execute(
                sql, (display_name, start, stop, platform, user_id)
            ).rowcount
    if updated:
        # display_name feeds the author filter and rides on every hit for that
        # user; these raw-connection writes bypass execute(). _bump_content_ref
        # also retires the search generation, so it subsumes a bare
        # _bump_search_gen() here.
        _bump_content_ref("messages")
    return updated


def chat_row_id(platform: str, video_id: str) -> str:
    """The row id whose CHAT belongs to this broadcast.

    A stream is archived twice: our watchdog records it under a synthetic id
    (`twitch-live-cellbit-1795289737000`) and the platform later publishes the
    finished broadcast under its real VOD id (`2936467645`). Both rows carry
    one `canonical_key`. The chat lands on the capture row, so a reader handed
    the VOD id must follow that key or it sees an empty panel for a video whose
    112 825 chat rows are right there (measured 2026-11-22, cellbit).

    Returns *video_id* unchanged when it already has rows or has no sibling
    with rows — this only ever redirects to a row that HAS chat."""
    if has_chat_literal(platform, video_id):
        return video_id
    rows = query(
        """SELECT v.video_id,
                  (SELECT 1 FROM messages m WHERE m.platform = v.platform
                    AND m.video_id = v.video_id LIMIT 1) AS has
           FROM videos v
           WHERE v.platform = ? AND v.video_id <> ?
             AND v.canonical_key = (SELECT canonical_key FROM videos
                                     WHERE platform = ? AND video_id = ?)
             AND v.canonical_key IS NOT NULL
           ORDER BY (v.kind = 'live') DESC, v.duration_sec DESC""",
        (platform, video_id, platform, video_id),
    )
    for r in rows:
        if r["has"]:
            return str(r["video_id"])
    return video_id


def has_chat_literal(platform: str, video_id: str) -> bool:
    """Chat rows stored under EXACTLY this id (no sibling follow)."""
    return bool(
        query(
            "SELECT 1 FROM messages WHERE platform = ? AND video_id = ? LIMIT 1",
            (platform, video_id),
        )
    )


def has_chat(platform: str, video_id: str) -> bool:
    """True when the BROADCAST has chat (this row or its archived sibling)."""
    return has_chat_literal(platform, chat_row_id(platform, video_id))


# A VOD's stored chat "covers" the stream when the newest row sits within
# this margin of the VOD's known duration. Chat that stops earlier is an
# INCOMPLETE capture — a backfill that died mid-sweep (429/transient on the
# fail-fast interactive lane), a run that happened while the broadcast was
# still live, or a watchdog capture of only the watched window — and must be
# resumed, not served as the full history.
CHAT_COVERAGE_MARGIN_SEC = 120.0


def chat_covered(
    platform: str, video_id: str, margin_sec: float = CHAT_COVERAGE_MARGIN_SEC
) -> bool:
    """True when stored chat plausibly covers the whole video.

    False when no rows exist (or the video row is unknown). With rows: True
    when the video's duration is unknown (watchdog synthetic captures have
    no duration to measure against), else True only when
    MAX(messages.offset_sec) >= duration_sec - *margin_sec*. A short head
    (e.g. rows 0..16 min of a 5 h VOD) reports False, so the resume paths
    re-kick an incremental backfill that re-fetches only the missing tail
    instead of treating the partial capture as complete. """
    row = query(
        """SELECT (SELECT MAX(offset_sec) FROM messages
                  WHERE platform = ? AND video_id = ?) AS m,
                  duration_sec
           FROM videos WHERE platform = ? AND video_id = ?""",
        (platform, video_id, platform, video_id),
    )
    if not row:
        return False
    m = row[0]["m"]
    dur = row[0]["duration_sec"]
    if m is None or (dur and float(dur) > 0 and float(m) < float(dur) - float(margin_sec)):
        # THE BROADCAST'S CHAT MAY LIVE UNDER ITS SIBLING ROW.
        #
        # The watchdog records a live stream under OUR OWN synthetic id
        # (`twitch-live-cellbit-1795289737000`), and Twitch later publishes the
        # finished broadcast as the real VOD id (`2936467645`). Both carry one
        # `canonical_key` — that is exactly what `resolve_moment_targets` uses to
        # remap a moment onto a playable row — but this predicate only ever
        # looked at the id it was handed.
        #
        # MEASURED 2026-11-22 on cellbit: `2936467645` had 0 message rows while
        # its sibling held 112 825 rows covering 55 s -> 40 431 s of a 40 260 s
        # VOD (`chat_covered` sibling=True). Because this answered False,
        # `preview_backfill_status` answered `running` FOREVER, and the preview
        # panel polls every 2.5 s while that status is `running` — re-running
        # `chat_slice_for` (COUNT + two window scans), `transcript_offsets`,
        # `audio_events_for` and the two `EXISTS` probes on every poll. The API
        # server was measured at 6 362 IO ops/s with 25 identical panel GETs in
        # 59 s for one video, which is what the watcher billed as a stutter
        # (`dm-08c633c466a880371f22`).
        sibling = _chat_covered_sibling(platform, video_id, margin_sec)
        if sibling is not None:
            return sibling
        if m is None:
            return False
    if not dur or float(dur) <= 0:
        return True
    return float(m) >= float(dur) - float(margin_sec)


def _chat_covered_sibling(
    platform: str, video_id: str, margin_sec: float = CHAT_COVERAGE_MARGIN_SEC
) -> Optional[bool]:
    """Coverage of the same broadcast under one of its sibling rows.

    Returns None when the video has no sibling (so the caller keeps its own
    answer), else True/False from the sibling's chat against the sibling's
    duration. One indexed lookup on `canonical_key`, then one MAX()."""
    rows = query(
        """SELECT v.video_id, v.duration_sec,
                  (SELECT MAX(m.offset_sec) FROM messages m
                    WHERE m.platform = v.platform AND m.video_id = v.video_id) AS m
           FROM videos v
           WHERE v.platform = ? AND v.video_id <> ?
             AND v.canonical_key = (SELECT canonical_key FROM videos
                                     WHERE platform = ? AND video_id = ?)
             AND v.canonical_key IS NOT NULL""",
        (platform, video_id, platform, video_id),
    )
    if not rows:
        return None
    for r in rows:
        m = r["m"]
        if m is None:
            continue
        dur = r["duration_sec"]
        if not dur or float(dur) <= 0:
            return True
        if float(m) >= float(dur) - float(margin_sec):
            return True
    return False


# YouTube auto-caption tracks emit the same cue text twice (same words at
# ~+10 ms and again ~+3.3 s — overlapping ASR cues) and the pre-fix ingest
# stored them row-for-row; the display reads collapse such repeats. A legit
# repeat of the same phrase further apart is real re-spoken content and kept.
TRANSCRIPT_DUPE_MIN_GAP_SEC = 1.0


def _collapse_transcript_dupes(hits: list[dict]) -> list[dict]:
    """Drop transcript hits that repeat the same moment of the same video:
    identical (offset, text) rows (duplicate caption rows in the archive —
    re-fetched VTTs re-inserted instead of upserting) or identical text
    < 1s later (YouTube caption overlap, same rule as _dedupe_transcript_rows).

    The search merge only dedupes by per-video cap, so duplicate caption
    rows used to eat cap slots and show the same sentence twice in a row.
    Distinct rows whose text merely OVERLAPS (one a truncated whisper
    fragment of the other, e.g. auto-caption full + partial cues a few ms
    apart) are legitimate mentions and are kept even when the shorter text
    is a substring of the longer — each is a separate real row at a
    different offset. Preserves the input order of the survivors."""
    by_video: dict[tuple[str, str], list[dict]] = {}
    for h in hits:
        if h.get("hit_kind") == "transcript" or h.get("kind") == "transcript":
            by_video.setdefault((h["platform"], h["video_id"]), []).append(h)
    if not by_video:
        return hits
    dropped: set[int] = set()
    for video_hits in by_video.values():
        video_hits.sort(key=lambda h: float(h.get("offset_sec") or 0.0))
        kept: list[dict] = []
        for h in video_hits:
            text = str(h.get("text") or "")
            off = float(h.get("offset_sec") or 0.0)
            if (
                kept
                and text
                and text == str(kept[-1].get("text") or "")
                and off - float(kept[-1].get("offset_sec") or 0.0)
                < TRANSCRIPT_DUPE_MIN_GAP_SEC
            ):
                dropped.add(id(h))
                continue
            kept.append(h)
    if not dropped:
        return hits
    return [h for h in hits if id(h) not in dropped]


def _dedupe_transcript_rows(rows: list[dict]) -> list[dict]:
    """Drop a row whose text equals the previous KEPT row's text AND starts
    < TRANSCRIPT_DUPE_MIN_GAP_SEC later (YouTube auto-caption overlap).

    Single order-preserving pass over a time-ordered window; comparing to
    the previous kept row collapses whole duplicate chains (0.0, 0.01, 0.02)
    down to the first row.
    dedupe lives at read, not ingest — a UNIQUE(platform,
    video_id, seg_idx) is structural but overlapping CUE text is a source
    artifact; a real fix is deduping in _parse_vtt before insert."""
    out: list[dict] = []
    prev_text: Optional[str] = None
    prev_start: Optional[float] = None
    for r in rows:
        start = float(r.get("start_sec") if r.get("start_sec") is not None else r.get("offset_sec") or 0.0)
        text = r.get("text") or ""
        if (
            prev_text is not None
            and text == prev_text
            and prev_start is not None
            and start - prev_start < TRANSCRIPT_DUPE_MIN_GAP_SEC
        ):
            continue
        out.append(r)
        prev_text = text
        prev_start = start
    return out


def transcript_offsets(platform: str, video_id: str, limit: int = 200_000) -> list[dict]:
    """Transcript rows as preview-panel payload rows, time-ordered by start_sec.

    Same transcripts table the search/transcript_for paths read; the panel
    payload only needs (offset_sec, text) per row, so the heavy word/lang
    columns are not selected. When the video has no rows of its own, the
    canonical twin's rows (youtube > twitch > kick) are served instead, so
    a Twitch VOD with a transcribed YouTube mirror shows its transcript."""
    rows = query(
        "SELECT start_sec AS offset_sec, text FROM transcripts "
        "WHERE platform = ? AND video_id = ? ORDER BY start_sec LIMIT ?",
        (platform, video_id, limit),
    )
    out = [dict(r) for r in rows]
    if not out:
        src = transcript_source(platform, video_id)
        if src is not None and src != (platform, video_id):
            return transcript_offsets(src[0], src[1], limit)
        return []
    return _dedupe_transcript_rows(out)


def chat_for(platform: str, video_id: str, limit: int = 200_000) -> list[dict]:
    """All chat rows for a video as preview-panel payload rows, time-ordered.

    Thin projection of the same messages table chat_window/insert_messages
    use; explicit ORDER BY offset_sec because live-capture inserts can land
    out of order. The (platform, video_id, offset_sec) index serves it.
    platform/video_id stay on every row so group-aware consumers (multi-
    platform canonical VODs) can attribute merged rows."""
    rows = query(
        "SELECT platform, video_id, offset_sec, text, username, spam_count, color, badges "
        "FROM messages WHERE platform = ? AND video_id = ? ORDER BY offset_sec LIMIT ?",
        (platform, chat_row_id(platform, video_id), limit),
    )
    out = [dict(r) for r in rows]
    # The CALLER's id stays on every row: group-aware consumers key on it, and
    # which row the capture happened to be stored under is not their business.
    for r in out:
        r["video_id"] = video_id
    return out


def _count_video_rows(platform: str, row_id: str) -> int:
    """Exact chat-row count for one stored row id (one index walk)."""
    return int(
        query(
            "SELECT COUNT(*) n FROM messages WHERE platform = ? AND video_id = ?",
            (platform, row_id),
        )[0]["n"]
    )


# A COUNT(*) over idx_messages_video is an O(rows) index walk, and the preview
# panel pays it on every COLD build for `total_rows` — a number the client only
# reads in its search-with-no-match note ("loaded 2 000 of N"). MEASURED
# 2026-11-28 on the live archive: 13.9 ms / 112 825 rows (cellbit),
# 17.9-82.4 ms / 190 537 rows (xqc capture) against a 15-20 us tail probe, i.e.
# the walk is the whole cost and its answer never moves between two polls of an
# idle video.
#
# The witness is `PRAGMA data_version` on the caller's OWN read connection:
# SQLite bumps it when any OTHER connection commits, so a cached count served
# under an unchanged value describes exactly the database this connection sees
# (each `query()` statement takes its own snapshot, and the witness is read
# BEFORE the count, so a commit in between bumps the value and the next call
# recomputes). It costs 7-8 us and needs no writer cooperation, no new table
# and no write-path change — the 32-bit wrap is the only stale window and it
# needs 2^32 commits between two polls of one video.
#
# Lockless on purpose: entries are per-connection (thread-local), every insert
# is one atomic dict store, and the only cross-thread writers are `clear()` and
# the eviction — both of which cost a recompute, never a wrong answer, because
# a value is only trusted when its `data_version` still matches.
_COUNT_MEMO: dict[tuple[sqlite3.Connection, str, str], tuple[int, int]] = {}
_COUNT_MEMO_MAX = 8192


def _count_rows_cached(platform: str, row_id: str) -> int:
    """`_count_video_rows` memoized until another connection commits."""
    conn = _get_read_conn()
    try:
        dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
    except sqlite3.Error:
        return _count_video_rows(platform, row_id)
    # Keyed on the connection itself, not `id(conn)`: the dict holds the handle,
    # so an id can never be reused underneath a live entry. Holding it is safe
    # because close_connections() drops the memo before it closes anything —
    # a reference here must not be what keeps a scratch DB open on Windows.
    key = (conn, platform, row_id)
    hit = _COUNT_MEMO.get(key)
    if hit is not None and hit[0] == dv:
        return hit[1]
    n = _count_video_rows(platform, row_id)
    if len(_COUNT_MEMO) >= _COUNT_MEMO_MAX:
        # Bounded and rebuildable from one index walk: evicting everything
        # costs one COUNT per re-asked video, never a wrong number.
        _COUNT_MEMO.clear()
    _COUNT_MEMO[key] = (dv, n)
    return n


def count_messages(platform: str, video_id: str) -> int:
    """Total chat rows for one video (COUNT over the video index, memoized)."""
    return _count_rows_cached(platform, chat_row_id(platform, video_id))


# Bounded preview-panel chat window (WS-2): while a Twitch backfill runs the
# panel polls every ~2.5 s and must not re-serialize the whole growing
# archive. Row-based (not seconds) so dense chat is not cut by a time span.
_PANEL_CHAT_SLICE_ROWS = 4000


def chat_slice_for(
    platform: str,
    video_id: str,
    offset_sec: Optional[float],
    slice_rows: int = _PANEL_CHAT_SLICE_ROWS,
) -> tuple[list[dict], int]:
    """Bounded preview-panel chat window around *offset_sec*, time-ordered.

    Returns (rows, total_rows) — total_rows is the full message count and
    the returned slice is only a window of it. The window is
    ±slice_rows/2 rows around the first row at/after *offset_sec* (None →
    the head of the timeline), so the panel's ±150-row render + binary
    search stay exact while responses stay bounded. The
    (platform, video_id, offset_sec) index serves every query."""
    row_id = chat_row_id(platform, video_id)
    # SAME COUNT AS `count_messages`, so the panel's running-backfill polls
    # (this slice is never memoized: the client polls to watch it grow) stop
    # paying a second index walk per 2 500 ms poll for the same number.
    total = _count_rows_cached(platform, row_id)
    if total == 0:
        return [], 0
    half = max(1, slice_rows // 2)
    if offset_sec is None:
        anchor = 0
    else:
        anchor = min(
            int(
                query(
                    "SELECT COUNT(*) n FROM messages "
                    "WHERE platform = ? AND video_id = ? AND offset_sec < ?",
                    (platform, row_id, float(offset_sec)),
                )[0]["n"]
            ),
            total - 1,
        )
    start = max(0, anchor - half)
    take = min(total - start, slice_rows)
    rows = query(
        "SELECT platform, video_id, offset_sec, text, username, spam_count, color, badges "
        "FROM messages WHERE platform = ? AND video_id = ? ORDER BY offset_sec LIMIT ? OFFSET ?",
        (platform, row_id, take, start),
    )
    out = [dict(r) for r in rows]
    for r in out:
        r["video_id"] = video_id
    return out, total


# --- transcripts ----------------------------------------------------------

# Half-width of the on-screen-start window that counts as "the same segment
# position" for insert_transcript's uniqueness guard: |a - b| < eps is the
# sargable form of round(a, 3) == round(b, 3) (the duplicate key measured on
# the live archive), and it keeps idx_transcripts_video seekable.
_SEGMENT_START_EPS = 0.0005
_WORDS_JSON_COMPRESSION_PREFIX = "zlib1:"
_WORDS_JSON_RAW_PREFIX = "\x01"
_WORDS_JSON_MAX_DECODE_BYTES = 2 * 1024 * 1024
_WORDS_MIGRATION_CURSOR_KEY = "transcript_words_v2_cursor"
_WORDS_MIGRATION_UPPER_KEY = "transcript_words_v2_upper_id"
_WORDS_MIGRATION_STATUS_KEY = "transcript_words_v2_status"
_WORDS_MIGRATION_TOTAL_ROWS_KEY = "transcript_words_v2_total_rows"
_WORDS_MIGRATION_TOTAL_REWRITTEN_KEY = "transcript_words_v2_total_rewritten"
_WORDS_MIGRATION_TOTAL_PAYLOAD_DELTA_KEY = "transcript_words_v2_total_payload_delta_bytes"
_WORDS_MIGRATION_BLOCKER_KEY = "transcript_words_v2_blocker"
_WORDS_MIGRATION_MAX_ROW_BYTES = _WORDS_JSON_MAX_DECODE_BYTES
_WORDS_MIGRATION_MAX_BATCH_ROWS = 256
_WORDS_MIGRATION_MAX_BATCH_BYTES = 1024 * 1024


def _normalize_lang(lang: Any) -> Optional[str]:
    """Normalize a caption/whisper language tag for transcripts.lang.

    pt / pt-br / pt-pt -> 'pt'; en / en-* -> 'en'; anything else keeps the
    raw code lowercased; empty -> None (untagged = PT content for search)."""
    if not lang:
        return None
    text = str(lang).strip().lower()
    base = text.split("-")[0]
    if base in ("pt", "en"):
        return base
    return text or None


def encode_transcript_words(words: Any) -> str:
    """Compress word timings only when the stored representation gets smaller.

    Profitable larger payloads use versioned, base64-wrapped zlib. Small or
    poorly compressible arrays stay as compact plain JSON. Historical raw
    markers remain readable, but the encoder never emits their one-byte cost.
    """
    raw = json.dumps(words or [], ensure_ascii=False, separators=(",", ":"))
    raw_bytes = raw.encode("utf-8")
    if len(raw_bytes) >= 256:
        # Fast zlib mode keeps per-segment CPU bounded; the data is small and
        # highly repetitive, so the storage gain does not need max compression.
        packed = base64.b64encode(zlib.compress(raw_bytes, level=1)).decode("ascii")
        encoded = f"{_WORDS_JSON_COMPRESSION_PREFIX}{packed}"
        # Avoid making poorly compressible arrays larger than the raw JSON.
        if len(encoded) + 16 <= len(raw_bytes):
            return encoded
    return raw


def decode_transcript_words(value: str | bytes | None) -> list[Any]:
    """Decode current versioned values and pre-migration raw JSON rows safely."""
    if value is None or value == "" or value == b"":
        return []
    # Current versioned values are smaller than their source JSON. Refuse an
    # oversized stored representation before UTF-8 decoding or base64
    # allocation; the decompressed payload has its own separate limit.
    stored_limit = _WORDS_JSON_MAX_DECODE_BYTES + len(_WORDS_JSON_COMPRESSION_PREFIX)
    if isinstance(value, bytes) and len(value) > stored_limit:
        raise ValueError("transcript words payload exceeds the decode limit")
    if isinstance(value, str) and len(value) > stored_limit:
        raise ValueError("transcript words payload exceeds the decode limit")
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if value.startswith(_WORDS_JSON_RAW_PREFIX):
        value = value[len(_WORDS_JSON_RAW_PREFIX):]
        if not value:
            return []
        if len(value.encode("utf-8")) > _WORDS_JSON_MAX_DECODE_BYTES:
            raise ValueError("transcript words payload exceeds the decode limit")
    elif value.startswith(_WORDS_JSON_COMPRESSION_PREFIX):
        token = value[len(_WORDS_JSON_COMPRESSION_PREFIX):]
        try:
            packed = base64.b64decode(token, validate=True)
            decoder = zlib.decompressobj()
            raw = decoder.decompress(packed, _WORDS_JSON_MAX_DECODE_BYTES + 1)
            if len(raw) > _WORDS_JSON_MAX_DECODE_BYTES or decoder.unconsumed_tail:
                raise ValueError("transcript words payload exceeds the decode limit")
            raw += decoder.flush(_WORDS_JSON_MAX_DECODE_BYTES + 1 - len(raw))
            if (
                len(raw) > _WORDS_JSON_MAX_DECODE_BYTES
                or not decoder.eof
                or decoder.unused_data
            ):
                raise ValueError("invalid compressed transcript words payload")
            value = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError, zlib.error) as exc:
            raise ValueError("invalid compressed transcript words JSON") from exc
    # Plain JSON is the canonical uncompressed representation; older archives
    # use the same bytes, so the reader needs no copy or migration for it.
    if len(value.encode("utf-8")) > _WORDS_JSON_MAX_DECODE_BYTES:
        raise ValueError("transcript words payload exceeds the decode limit")
    words = json.loads(value)
    if not isinstance(words, list):
        raise ValueError("transcript words JSON must contain an array")
    return words


def insert_transcript(
    platform: str, video_id: str, segments: Iterable[dict], *, lang: Optional[str] = None
) -> int:
    """Segments: seg_idx, start_sec, end_sec, text, words (list of
    {word, start, end}). lang: optional ISO-ish language tag, normalized
    (pt-br -> pt, en-US -> en, raw codes kept). Returns count inserted.

    INVARIANT (enforced here, the single writer for every ingest path):
    one transcript row per (platform, video_id, round(start_sec, 3)). A
    segment whose on-screen start a stored row already occupies is SKIPPED,
    not appended. Measured 2026-11-09 on the live archive: 1 142 283 of
    5 829 596 rows (19.6 %) sat in such duplicated groups, written by three
    appenders — the YouTube caption ingest storing the primary AND the
    secondary language track (`archive_ytdlp._ingest_video`), the deep-sweep
    caption re-store (`routers/archive._deep_store_transcript`) and a
    re-transcription that appended beside the old rows. Any of those writing
    again is now a no-op for the positions already stored.

    The rounded-key test is expressed as the sargable half-open range
    start_sec +/- _SEGMENT_START_EPS so idx_transcripts_video
    (platform, video_id, start_sec) answers it with one index probe per row;
    `round(start_sec, 3) = round(?, 3)` would scan the video's whole row set
    on every insert."""
    count = 0
    lang_norm = _normalize_lang(lang)
    # The dedupe window is judged from ONE read of this video's stored starts,
    # not one index probe per segment. Measured 2026-11-11: a transcribe of a
    # 9.1 h row hands this writer ~30 k segments, and the old
    # `WHERE NOT EXISTS (...)` ran a seek per segment on a 6.7 M-row table —
    # the worker's disk profile at the owner's stutter was 1 KB per operation
    # at tens of thousands of operations per second, i.e. small random index
    # reads, which is exactly this shape. One bounded SELECT (the video's own
    # rows) plus a bisect in Python answers the same predicate.
    #
    # The read runs on the per-thread READ connection: a read inside the write
    # transaction is what made this shape fail instantly under contention
    # (deferred BEGIN + SELECT + peer commit + write = 0.0 ms BUSY).
    stored = sorted(
        r["start_sec"]
        for r in query(
            "SELECT start_sec FROM transcripts WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    )
    rows: list[tuple] = []
    for seg in segments:
        start = float(seg["start_sec"])
        # |stored - start| < eps, answered by one bisect instead of a seek. A
        # row accepted here is added to `stored` so two segments of the SAME
        # batch at one position still collapse, exactly as they did when the
        # guard ran per insert.
        lo = bisect.bisect_left(stored, start - _SEGMENT_START_EPS)
        if lo < len(stored) and stored[lo] < start + _SEGMENT_START_EPS:
            continue
        stored.insert(lo, start)
        rows.append(
            (
                platform,
                video_id,
                int(seg["seg_idx"]),
                start,
                float(seg["end_sec"]),
                seg["text"],
                encode_transcript_words(seg.get("words", [])),
                lang_norm,
            )
        )
    # Chunked commits, like insert_messages: one executemany of 30 k segments
    # held the write lock for 3 541 ms (measured 2026-11-26 on this schema),
    # longer than a peer's whole busy wait can be useful. The chunks are
    # disjoint slices of `rows`, so no row is written twice and a mid-batch
    # failure leaves the earlier chunks committed (same contract as
    # _MESSAGES_COMMIT_CHUNK). FTS entries come from the transcripts_ai
    # trigger.
    for i in range(0, len(rows), _MESSAGES_COMMIT_CHUNK):
        part = rows[i : i + _MESSAGES_COMMIT_CHUNK]
        with write_transaction() as conn:
            cur = conn.executemany(
                """INSERT INTO transcripts (platform, video_id, seg_idx,
                   start_sec, end_sec, text, words_json, lang)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                part,
            )
            if cur.rowcount is not None:
                count += cur.rowcount
            else:
                count += len(part)
    if count:
        _bump_content_ref("transcripts")
        _bump_content_ref("transcripts_fts")
        # This writer uses conn.execute() directly (it is a batch insert in
        # one transaction), so it never passes through the execute() funnel
        # that bumps the search generation. Without this a memoised search
        # would keep serving hits from before the insert.
        _bump_search_gen("transcripts")
        # ...and the channel-language tally is memoised too, on the same rows.
        invalidate_tally_for_video(platform, video_id)
    return count


def migrate_transcript_words_batch(
    *, row_limit: int = 128, byte_budget: int = 512 * 1024
) -> dict[str, Any]:
    """Resumably compress old word-timing JSON without scanning on app boot.

    One call materializes at most ``row_limit`` payloads and ordinarily at most
    ``byte_budget`` stored bytes. It probes each candidate with a bounded SQL
    prefix before loading its value, so one oversized row cannot be copied
    without limit into Python. The first row may use up to the decode bound.
    The migration snapshots MAX(id) on its first call, then walks the INTEGER
    PRIMARY KEY forward; new transcript writes already use the current encoder
    and cannot extend this cycle.

    Rewritten rows and the cursor commit in the same transaction. An invalid or
    oversized value parks the cursor at that row and returns ``blocked`` with
    its id, so a later repair can resume without skipping evidence. Only
    profitable arrays are rewritten; small or poorly compressible values stay
    plain JSON. Payload delta is signed. V2 state keys prevent a prior
    compression-only completion from skipping unmarked rows. This maintenance
    function is explicit; it is never called by schema init or a request path.
    """
    row_limit = int(row_limit)
    byte_budget = int(byte_budget)
    if not 1 <= row_limit <= _WORDS_MIGRATION_MAX_BATCH_ROWS:
        raise ValueError(
            f"row_limit must be between 1 and {_WORDS_MIGRATION_MAX_BATCH_ROWS}"
        )
    if not 1 <= byte_budget <= _WORDS_MIGRATION_MAX_BATCH_BYTES:
        raise ValueError(
            f"byte_budget must be between 1 and {_WORDS_MIGRATION_MAX_BATCH_BYTES}"
        )

    examined = rewritten = before_bytes = after_bytes = 0
    blocker_id: Optional[int] = None
    blocker_reason: Optional[str] = None
    with write_transaction() as conn:
        def meta(key: str) -> Optional[str]:
            row = conn.execute(
                "SELECT value FROM semantic_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row[0]) if row else None

        def put(key: str, value: str) -> None:
            conn.execute(
                "INSERT INTO semantic_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

        status = meta(_WORDS_MIGRATION_STATUS_KEY)
        cursor = int(meta(_WORDS_MIGRATION_CURSOR_KEY) or 0)
        upper_raw = meta(_WORDS_MIGRATION_UPPER_KEY)
        if upper_raw is None:
            upper = int(
                conn.execute("SELECT COALESCE(MAX(id), 0) FROM transcripts").fetchone()[0]
                or 0
            )
            put(_WORDS_MIGRATION_UPPER_KEY, str(upper))
            put(_WORDS_MIGRATION_CURSOR_KEY, str(cursor))
            put(_WORDS_MIGRATION_STATUS_KEY, "pending")
            status = "pending"
        else:
            upper = int(upper_raw)

        totals = {
            "total_rows": int(meta(_WORDS_MIGRATION_TOTAL_ROWS_KEY) or 0),
            "total_rewritten": int(meta(_WORDS_MIGRATION_TOTAL_REWRITTEN_KEY) or 0),
            "total_payload_bytes_delta": int(
                meta(_WORDS_MIGRATION_TOTAL_PAYLOAD_DELTA_KEY) or 0
            ),
        }
        totals["total_payload_bytes_saved"] = totals["total_payload_bytes_delta"]
        if status == "complete":
            return {
                "state": "complete", "cursor": cursor, "upper_id": upper,
                "examined": 0, "rewritten": 0, "payload_bytes_delta": 0,
                "payload_bytes_saved": 0,
                "blocker_id": None, **totals,
            }

        last_good_id = cursor
        consumed_bytes = 0
        saw_row = False
        scan_id = cursor
        completed_rows = 0
        while examined < row_limit:
            remaining = byte_budget - consumed_bytes
            if examined and remaining <= 0:
                # The first row may legitimately exceed the ordinary batch
                # budget up to the row ceiling. Defer the next row instead of
                # deriving a zero/negative SQLite substr length from it.
                break
            # The first row may use the larger per-row ceiling. Later rows
            # need only a `remaining + 1` byte prefix to prove they do not fit
            # this batch; leave them for the next call without loading them.
            sample_limit = (
                _WORDS_MIGRATION_MAX_ROW_BYTES + 1
                if examined == 0
                else min(_WORDS_MIGRATION_MAX_ROW_BYTES + 1, remaining + 1)
            )
            row = conn.execute(
                "SELECT id, typeof(words_json) AS storage_type, "
                "coalesce(length(substr(CAST(words_json AS BLOB), 1, ?)), 0) AS sample_bytes "
                "FROM transcripts WHERE id > ? AND id <= ? ORDER BY id LIMIT 1",
                (sample_limit, scan_id, upper),
            ).fetchone()
            if row is None:
                break
            saw_row = True
            row_id = int(row["id"])
            sample_bytes = row["sample_bytes"]
            storage_type = str(row["storage_type"])
            if sample_bytes is None or storage_type not in ("text", "blob"):
                blocker_id = row_id
                blocker_reason = (
                    "stored value is NULL or not text/blob "
                    f"(storage_type={storage_type}, sample_bytes={sample_bytes!r})"
                )
                break
            sample_bytes = int(sample_bytes)
            if examined and sample_bytes > remaining:
                # This sample ends at remaining + 1, so the full value would
                # exceed this batch even if its exact size is not yet known.
                break
            if sample_bytes > _WORDS_MIGRATION_MAX_ROW_BYTES:
                blocker_id = row_id
                blocker_reason = "stored value exceeds the bounded migration row limit"
                break

            value_row = conn.execute(
                "SELECT substr(CAST(words_json AS BLOB), 1, ?) AS words_bytes "
                "FROM transcripts WHERE id = ?",
                (sample_bytes, row_id),
            ).fetchone()
            if value_row is None:
                blocker_id = row_id
                blocker_reason = "row disappeared during bounded read; retry this row"
                break
            stored_bytes = bytes(value_row["words_bytes"] or b"")
            try:
                raw = stored_bytes.decode("utf-8")
            except UnicodeDecodeError:
                blocker_id = row_id
                blocker_reason = "stored value is not valid UTF-8"
                break
            raw_bytes = stored_bytes
            if len(raw_bytes) != sample_bytes:
                blocker_id = row_id
                blocker_reason = "stored value changed during bounded read; retry this row"
                break
            consumed_bytes += len(raw_bytes)
            examined += 1

            if raw.startswith(_WORDS_JSON_COMPRESSION_PREFIX):
                try:
                    # Validate current rows too: a corrupt marker must not be
                    # counted as migrated merely because its prefix matches.
                    decode_transcript_words(raw)
                except (TypeError, ValueError, RecursionError):
                    blocker_id = row_id
                    blocker_reason = "stored versioned value is invalid"
                    break
                encoded = raw
            else:
                was_raw_marked = raw.startswith(_WORDS_JSON_RAW_PREFIX)
                json_value = (
                    raw[len(_WORDS_JSON_RAW_PREFIX):] if was_raw_marked else raw
                )
                if not json_value:
                    # The decoder has always treated an empty stored value as
                    # an empty word array. Historical builds could prefix that
                    # empty value too; canonicalize it instead of blocking the
                    # resumable pass on JSON's stricter empty-string rule.
                    words = []
                else:
                    try:
                        words = json.loads(json_value)
                    except (TypeError, ValueError, RecursionError):
                        blocker_id = row_id
                        blocker_reason = "stored value is not valid JSON"
                        break
                if not isinstance(words, list):
                    blocker_id = row_id
                    blocker_reason = "stored JSON is not a word array"
                    break

                encoded = encode_transcript_words(words)
                if not encoded.startswith(_WORDS_JSON_COMPRESSION_PREFIX):
                    # Keep the exact plain JSON bytes when compression is not
                    # profitable; for old marked rows, strip only the obsolete
                    # marker so the migration saves that byte without reformatting.
                    if was_raw_marked:
                        encoded = json_value
                    elif not raw:
                        encoded = "[]"
                    else:
                        encoded = raw
            encoded_bytes = encoded.encode("utf-8")
            if encoded != raw or storage_type != "text":
                # Recreate the original SQLite storage class for the
                # compare-and-swap predicate. TEXT and BLOB are not equal in
                # SQLite even when their byte content matches.
                original_value: str | bytes = raw if storage_type == "text" else raw_bytes
                cur = conn.execute(
                    "UPDATE transcripts SET words_json = ? "
                    "WHERE id = ? AND typeof(words_json) = ? AND words_json IS ?",
                    (encoded, row_id, storage_type, original_value),
                )
                if not cur.rowcount:
                    # Do not advance past a row whose representation changed
                    # since it was read. The next invocation re-reads it.
                    blocker_id = row_id
                    blocker_reason = "row changed during migration; retry this row"
                    break
                rewritten += 1
                before_bytes += len(raw_bytes)
                after_bytes += len(encoded_bytes)
            last_good_id = row_id
            scan_id = row_id
            completed_rows += 1

        if blocker_id is not None:
            # The invalid row itself is deliberately not included in the
            # cursor. Rows before it in this transaction remain safe and
            # resumable; the malformed value remains untouched.
            state = "blocked"
            put(_WORDS_MIGRATION_BLOCKER_KEY, f"{blocker_id}:{blocker_reason}")
        else:
            put(_WORDS_MIGRATION_BLOCKER_KEY, "")
            if not saw_row or last_good_id >= upper:
                state = "complete"
                last_good_id = upper
            else:
                state = "pending"

        cursor = last_good_id
        put(_WORDS_MIGRATION_CURSOR_KEY, str(cursor))
        put(_WORDS_MIGRATION_STATUS_KEY, state)
        totals["total_rows"] += completed_rows
        totals["total_rewritten"] += rewritten
        payload_bytes_saved = before_bytes - after_bytes
        totals["total_payload_bytes_delta"] += payload_bytes_saved
        totals["total_payload_bytes_saved"] = totals["total_payload_bytes_delta"]
        put(_WORDS_MIGRATION_TOTAL_ROWS_KEY, str(totals["total_rows"]))
        put(_WORDS_MIGRATION_TOTAL_REWRITTEN_KEY, str(totals["total_rewritten"]))
        put(
            _WORDS_MIGRATION_TOTAL_PAYLOAD_DELTA_KEY,
            str(totals["total_payload_bytes_delta"]),
        )

    return {
        "state": state,
        "cursor": cursor,
        "upper_id": upper,
        "examined": examined,
        "rewritten": rewritten,
        "payload_bytes_delta": before_bytes - after_bytes,
        # Retained as a signed compatibility alias; negative means growth.
        "payload_bytes_saved": before_bytes - after_bytes,
        "blocker_id": blocker_id,
        "blocker_reason": blocker_reason,
        **totals,
    }


def invalidate_tally_for_video(platform: str, video_id: str) -> None:
    """Drop the channel's cached transcript tally after a transcript write.

    The tally aggregates `transcripts` per channel, so ANY writer of that table
    changes it. `insert_transcripts` and `archive_ytdlp._wipe_media_rows` write
    on a raw connection (batch insert / one transaction), so they never pass
    through `execute()`; without this the distribution served to the UI keeps
    the pre-write segments for TALLY_TTL_SEC (300 s). Cost is one indexed
    lookup of the video's channel, paid only by a write that changed rows."""
    try:
        rows = query(
            "SELECT channel FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    except Exception as _swallowed:  # noqa: BLE001 - a cache drop must never fail a write
        logger.debug("channel lookup for %s/%s failed: %s, platform, video_id", _swallowed)
        return
    channel = rows[0]["channel"] if rows else None
    if not channel:
        return
    try:
        from services.channel_language import invalidate_tally

        invalidate_tally(platform, channel)
    except Exception as _swallowed:  # noqa: BLE001
        logger.debug("tally invalidate skipped for %s/%s: %s, platform, channel", _swallowed)


def delete_transcripts(platform: str, video_id: str) -> int:
    """Remove every transcript row for a video; returns the deleted count.

    Used when a full re-transcribe replaces stale rows instead of appending
    a duplicate copy beside them."""
    cur = execute("DELETE FROM transcripts WHERE platform = ? AND video_id = ?", (platform, video_id))
    if cur.rowcount:
        _bump_content_ref("transcripts")
        _bump_content_ref("transcripts_fts")
        invalidate_tally_for_video(platform, video_id)
    return cur.rowcount


_TRANSCRIPT_READ_MAX_ROWS = 200_000


def _checked_transcript_read_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= _TRANSCRIPT_READ_MAX_ROWS:
        raise ValueError(
            f"transcript read limit must be between 1 and {_TRANSCRIPT_READ_MAX_ROWS}"
        )
    return limit


def transcript_for(
    platform: str,
    video_id: str,
    *,
    raw: bool = False,
    limit: int = 200_000,
    include_words: bool = False,
) -> list[dict]:
    """Transcript rows for a video, MEDIA-ordered, capped at ``limit``.

    Ordered by ``start_sec`` -- the column that describes the media -- and not
    by ``seg_idx``. MEASURED 2026-11-16 over the whole archive: **558 of 7 933
    videos (7.0 %, 1 526 477 rows) carry a seg_idx that disagrees with
    start_sec**, because the writer used to assign it by chunk ARRIVAL order
    rather than by the media (fixed for new rows in §95, never repaired for the
    rows already on disk). Two readers were wrong because of it:

    - this one served 17.6 % of rows out of order, and
    - ``_dedupe_transcript_rows`` is an ORDER-PRESERVING pass over a time-ordered
      window that compares each row to the previous KEPT one, so a seg_idx-ordered
      window made it miss caption duplicates in exactly those videos.

    ``idx_transcripts_video ON transcripts(platform, video_id, start_sec)``
    supports this order directly; ``seg_idx`` and ``id`` only break ties.

    Default is the display shape: overlapping YouTube auto-caption
    duplicates are dropped (see _dedupe_transcript_rows). raw=True returns
    every stored row — the whisper resume path needs the full set
    so a deduped read can never make it re-insert an existing segment.

    ``words_json`` is excluded unless ``include_words`` is requested. Most
    readers only need text/timing/identity; projecting the word column out
    avoids reading or inflating a large payload on those paths. When requested,
    the value is the stored representation (legacy JSON or versioned zlib1),
    and consumers must call ``decode_transcript_words``.

    The cap mirrors chat_for's: a 10h ASR VOD is tens of thousands of rows
    and a download worker thread has no reason to materialize more (a
    sidecar writer that wants a tighter bound passes a smaller limit)."""
    limit = _checked_transcript_read_limit(limit)
    columns = (
        "id, platform, video_id, seg_idx, start_sec, end_sec, text, words_json, lang"
        if include_words
        else "id, platform, video_id, seg_idx, start_sec, end_sec, text, lang"
    )
    rows = [
        dict(r)
        for r in query(
            f"SELECT {columns} FROM transcripts WHERE platform = ? AND video_id = ? "
            "ORDER BY start_sec, seg_idx, id LIMIT ?",
            (platform, video_id, limit),
        )
    ]
    return rows if raw else _dedupe_transcript_rows(rows)


def transcript_source(platform: str, video_id: str) -> Optional[tuple[str, str]]:
    """(src_platform, src_video_id) whose transcript rows should serve this
    video for display: the video's own rows when present, else the best
    canonical-group member that has rows, priority youtube > twitch > kick
    (mirrors _PLATFORM_TRANSCRIBE_PRIORITY). None when nothing has rows.

    Group resolution uses the same COALESCE(a.canonical_key, v.canonical_key)
    LEFT JOIN as dedupe_view/_attach_platforms; a video outside any group
    resolves to itself."""
    if has_transcript(platform, video_id):
        return (platform, video_id)
    if platform not in _PLATFORM_TRANSCRIBE_PRIORITY:
        return None
    key = _canonical_key_for(platform, video_id)
    if not key:
        return None
    best: Optional[tuple[str, str]] = None
    best_prio = len(_PLATFORM_TRANSCRIBE_PRIORITY)
    for v in _group_members(key):
        p = v["platform"]
        prio = _PLATFORM_TRANSCRIBE_PRIORITY.get(p)
        if prio is None or prio >= best_prio:
            continue
        if has_transcript(p, v["video_id"]):
            best = (p, v["video_id"])
            best_prio = prio
    return best


def transcript_available(platform: str, video_id: str) -> bool:
    """Display 'has transcript' flag: the video's own rows OR a canonical
    twin's rows. Raw has_transcript() stays the internal guard (the
    transcribe dedupe/skip paths need the video's OWN rows); display paths
    use this so a Twitch VOD with a transcribed YouTube twin is not an
    empty state."""
    return bool(has_transcript(platform, video_id) or transcript_source(platform, video_id))


def set_transcript_lang(platform: str, video_id: str, lang: Optional[str]) -> int:
    """Rewrite every transcript row's lang tag for one video.

    Used by the done-time channel-language correction: when the whisper
    detection disagrees with the now-known channel language, the stored
    rows are re-stamped so search filters agree with the channel decision.
    The rows' stored embeddings are dropped so the inline backfill
    re-embeds them (a stale vector would keep serving pre-correction
    content). Returns the number of rows touched."""
    cur = execute(
        "UPDATE transcripts SET lang = ? WHERE platform = ? AND video_id = ?",
        (lang, platform, video_id),
    )
    if cur.rowcount:
        # Read the window's floor BEFORE the delete: the queue then revisits
        # this video's ids instead of the corpus (see _reopen_embed_queue).
        lowest = query(
            "SELECT MIN(id) AS lo FROM transcripts WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
        execute(
            "DELETE FROM transcript_embeddings WHERE transcript_id IN "
            "(SELECT id FROM transcripts WHERE platform = ? AND video_id = ?)",
            (platform, video_id),
        )
        _reopen_embed_queue(int((lowest[0]["lo"] if lowest else 0) or 0))
        # The re-stamp IS a tally change: this video's segments move from the
        # old language to the new one, and the cached distribution would show
        # the correction nowhere for TALLY_TTL_SEC.
        invalidate_tally_for_video(platform, video_id)
    return cur.rowcount


def insert_audio_events(platform: str, video_id: str, events: Iterable[dict]) -> int:
    """Insert acoustic-event rows {start_sec, end_sec, event, score}; returns count."""
    events = list(events)
    if not events:
        return 0
    with _lock:
        with write_transaction() as conn:
            conn.executemany(
                """INSERT INTO audio_events (platform, video_id, start_sec, end_sec, event, score)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (platform, video_id,
                     float(e["start_sec"]), float(e["end_sec"]),
                     e["event"], float(e["score"]))
                    for e in events
                ],
            )
    return len(events)


def delete_audio_events(platform: str, video_id: str) -> int:
    """Remove every event row for a video (replace-on-rerun); returns count."""
    cur = execute(
        "DELETE FROM audio_events WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return cur.rowcount


def chat_near(
    platform: str,
    video_id: str,
    at_sec: float,
    window_sec: float = 30.0,
    limit: int = 20,
    platforms: Optional[Sequence[str]] = None,
) -> list[dict]:
    """The messages around one second of the broadcast — the heatmap's hover.

    Owner order 2026-11-23: "the markers of heatmap, on hover, should show what
    the chat was talking". A peak with no words is a number; the messages ARE
    the answer to "what happened here". Sums the same `canonical_key` siblings
    the curve does, so the text matches the bar under the cursor.
    """
    sources = chat_sources(platform, video_id, platforms)
    if not sources:
        return []
    at = max(0.0, float(at_sec))
    half = max(1.0, float(window_sec)) / 2.0
    where = " OR ".join("(platform = ? AND video_id = ?)" for _ in sources)
    params: list = [at - half, at + half]
    params.extend(v for s in sources for v in (s["platform"], s["video_id"]))
    try:
        rows = query(
            "SELECT platform, username, text, offset_sec "
            f"FROM messages WHERE offset_sec BETWEEN ? AND ? AND ({where}) "
            "ORDER BY offset_sec LIMIT ?",
            (*params, max(1, int(limit))),
        )
    except Exception:  # noqa: BLE001 - hover text is advisory, never fatal
        logger.debug("chat_near failed", exc_info=True)
        return []
    return [
        {
            "platform": str(r["platform"]).lower(),
            "username": r["username"],
            "text": r["text"],
            "offset_sec": round(float(r["offset_sec"]), 1),
        }
        for r in rows
    ]


def chat_sources(
    platform: str,
    video_id: str,
    platforms: Optional[Sequence[str]] = None,
) -> list[dict]:
    """Every `(platform, video_id)` holding this broadcast's chat.

    The caller's own row first (after `chat_row_id` redirects a VOD id to the
    live-capture row that actually holds the rows), then every sibling of the
    same `canonical_key` — the simulcast twins on the other platforms.
    `platforms` narrows the list. Order is deterministic so the UI's filter
    chips do not reshuffle between requests.
    """
    row_id = chat_row_id(platform, video_id)
    wanted = {str(p).strip().lower() for p in (platforms or ()) if str(p).strip()}
    seen: set[tuple[str, str]] = set()
    sources: list[dict] = []

    def add(plat: str, vid: str) -> None:
        key = (plat.lower(), vid)
        if key in seen or (wanted and key[0] not in wanted):
            return
        seen.add(key)
        sources.append({"platform": plat, "video_id": vid})

    add(platform, row_id)
    try:
        key_row = query(
            "SELECT canonical_key FROM videos WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
        canonical = (key_row[0]["canonical_key"] if key_row else None) or ""
        if canonical:
            for sib in query(
                "SELECT platform, video_id FROM videos WHERE canonical_key = ? "
                "ORDER BY (kind = 'live') DESC, duration_sec DESC",
                (canonical,),
            ):
                sib_plat = str(sib["platform"])
                add(sib_plat, chat_row_id(sib_plat, str(sib["video_id"])))
    except Exception:  # noqa: BLE001 - a sibling lookup must never break the map
        logger.debug("chat_sources: sibling lookup failed", exc_info=True)
    return sources


def chat_heatmap(
    platform: str,
    video_id: str,
    bucket_sec: float = 10.0,
    duration_sec: Optional[float] = None,
    platforms: Optional[Sequence[str]] = None,
) -> dict:
    """Chat activity over the whole broadcast, bucketed — the heatmap feed.

    One GROUP BY over the `(platform, video_id, offset_sec)` index, so a
    full 11 h VOD is a single range scan and two cheap aggregates, not a
    row-by-row Python loop over 112 825 messages.

    CROSS-PLATFORM BY DEFAULT (owner order 2026-11-23: "a streamer que
    multistreamed twitch kick e youtube, deveria ter o heatmap baseado em todos
    eles... mas eu deveria poder filtrar"). A simulcast is one `canonical_key`
    over several `(platform, video_id)` rows, so the same broadcast viewed on
    Kick sums the chat of its Twitch and YouTube twins; `platforms` narrows the
    sum back to the ones the user ticked. Chat that lives under a live-capture
    sibling resolves through `chat_row_id` first, as before.

    Returns per-bucket counts plus a smoothed curve and the detector's own
    verdict (a bucket is "viral" when it clears `median * VIRAL_MULTIPLE`
    inside a `VIRAL_WINDOW_SEC` window), so the UI draws bumps instead of
    inventing its own threshold and disagreeing with the API.
    """
    sources = chat_sources(platform, video_id, platforms)
    row_id = chat_row_id(platform, video_id)
    step = max(1.0, float(bucket_sec))
    if len(sources) == 1:
        where = "platform = ? AND video_id = ?"
        # NOT the caller's (platform, row_id): a platform filter can leave a
        # single SIBLING as the only source.
        params: tuple = (sources[0]["platform"], sources[0]["video_id"])
    else:
        where = " OR ".join("(platform = ? AND video_id = ?)" for _ in sources)
        params = tuple(v for s in sources for v in (s["platform"], s["video_id"]))
    rows = query(
        "SELECT CAST(offset_sec / ? AS INTEGER) AS b, COUNT(*) AS n, "
        "COUNT(DISTINCT username) AS users "
        f"FROM messages WHERE {where} "
        "GROUP BY b ORDER BY b",
        (step, *params),
    )
    by_platform: dict[str, int] = {}
    if len(sources) > 1:
        try:
            for r in query(
                "SELECT platform, COUNT(*) AS n FROM messages "
                f"WHERE {where} GROUP BY platform",
                params,
            ):
                by_platform[str(r["platform"]).lower()] = int(r["n"])
        except Exception:  # noqa: BLE001 - a per-platform count is advisory
            logger.debug("chat_heatmap: per-platform count failed", exc_info=True)
    if not rows:
        return {
            "platform": platform, "video_id": video_id, "bucket_sec": step,
            "total_rows": 0, "duration_sec": duration_sec or 0.0,
            "buckets": [], "curve": [], "moments": [], "baseline_per_min": 0.0,
            "sources": sources, "by_platform": by_platform,
        }

    duration = float(duration_sec or 0.0)
    if duration <= 0:
        last = query(
            "SELECT MAX(offset_sec) m FROM messages WHERE platform = ? AND video_id = ?",
            (platform, row_id),
        )
        duration = float((last[0]["m"] if last else 0) or 0)

    nb = int(duration // step) + 1 if duration else int(rows[-1]["b"]) + 1
    counts = [0] * nb
    users = [0] * nb
    for r in rows:
        b = int(r["b"])
        if 0 <= b < nb:
            counts[b] = int(r["n"])
            users[b] = int(r["users"])

    # Smooth with a 60 s triangular kernel: a burst is a minute of noise, and a
    # single 3 s spike is not what a viewer remembers.
    half = max(1, int(round(60.0 / step / 2)))
    kernel = [half + 1 - abs(i) for i in range(-half, half + 1)]
    ksum = sum(kernel)
    curve = []
    for i in range(nb):
        acc = 0
        for j, w in enumerate(kernel):
            k = i + j - half
            if 0 <= k < nb:
                acc += counts[k] * w
        curve.append(round(acc / ksum, 2))

    positive = sorted(c for c in curve if c > 0)
    median = positive[len(positive) // 2] if positive else 0.0
    VIRAL_MULTIPLE = 3.0
    threshold = max(median * VIRAL_MULTIPLE, median + 1.0)

    moments: list[dict] = []
    i = 0
    while i < nb:
        if curve[i] < threshold:
            i += 1
            continue
        j = i
        peak = i
        while j < nb and curve[j] >= threshold * 0.6:
            if curve[j] > curve[peak]:
                peak = j
            j += 1
        moments.append({
            "start_sec": round(i * step, 1),
            "end_sec": round(min(j, nb) * step, 1),
            "peak_sec": round(peak * step, 1),
            "peak_per_min": round(curve[peak] * (60.0 / step), 1),
            "peak_users": users[peak],
        })
        i = j

    minutes = max(1.0, duration / 60.0)
    return {
        "platform": platform,
        "video_id": video_id,
        "bucket_sec": step,
        "total_rows": sum(counts),
        "duration_sec": round(duration, 1),
        "baseline_per_min": round(sum(counts) / minutes, 2),
        "buckets": [{"t": round(i * step, 1), "n": counts[i], "u": users[i]} for i in range(nb)],
        "curve": curve,
        "moments": moments,
        "sources": sources,
        "by_platform": by_platform,
    }


def audio_events_for(
    platform: str,
    video_id: str,
    limit: Optional[int] = None,
) -> list[dict]:
    sql = (
        "SELECT * FROM audio_events WHERE platform = ? AND video_id = ? "
        "ORDER BY start_sec, event"
    )
    params: tuple[object, ...] = (platform, video_id)
    if limit is not None:
        sql += " LIMIT ?"
        params += (max(1, int(limit)),)
    rows = query(sql, params)
    return [dict(r) for r in rows]


# --- dedupe ---------------------------------------------------------------

def set_alias(platform: str, video_id: str, canonical_key: str, note: str = "") -> None:
    execute(
        """INSERT INTO video_aliases (platform, video_id, canonical_key, note)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(platform, video_id) DO UPDATE SET
             canonical_key=excluded.canonical_key, note=excluded.note""",
        (platform, video_id, canonical_key, note),
    )


def dedupe_view() -> list[dict]:
    """Videos grouped by canonical_key with per-platform members, so callers
    can skip a platform when the same live/VOD exists on a higher-priority one."""
    rows = query(
        """SELECT v.platform, v.video_id, v.channel, v.title,
                  COALESCE(a.canonical_key, v.canonical_key) AS key
           FROM videos v
           LEFT JOIN video_aliases a USING (platform, video_id)
           WHERE COALESCE(a.canonical_key, v.canonical_key) IS NOT NULL
           ORDER BY key, v.platform"""
    )
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["key"], []).append(dict(r))
    return [{"canonical_key": k, "videos": v} for k, v in groups.items()]


# Mirrors archive_kick._PRIORITY: the platform that owns a mirrored live/VOD.
_PLATFORM_TRANSCRIBE_PRIORITY = {"youtube": 0, "twitch": 1, "kick": 2}


def _canonical_key_for(platform: str, video_id: str) -> Optional[str]:
    """The video's canonical key, video_aliases override included
    (COALESCE(a.canonical_key, v.canonical_key)); None when the video row
    is absent or has no key of its own."""
    row = query(
        """SELECT COALESCE(a.canonical_key, v.canonical_key) AS key
           FROM videos v
           LEFT JOIN video_aliases a USING (platform, video_id)
           WHERE v.platform = ? AND v.video_id = ?""",
        (platform, video_id),
    )
    return row[0]["key"] if row else None


def _group_members(canonical_key: str) -> list[dict]:
    """All video rows sharing a canonical key, alias overrides included
    ({platform, video_id, channel, title, key}); [] when none.

    Two INDEXED lookups instead of one `COALESCE(a.canonical_key,
    v.canonical_key) = ?` predicate. MEASURED 2026-11-10 (watcher stutter
    dm-3e3a9e05, py-spy on the transcribe child): `COALESCE` in the WHERE
    clause made SQLite SCAN `videos` fused with a LEFT JOIN on every call, and
    the caller ran it PER TRANSCRIPT CHUNK - 3.36 ms and ~4 MB of 4 KB page
    reads per call on a 21 000-row `videos` (8 500 ops/s, 36 MB/s, 18 GB in one
    job). Same rows, same alias-overrides-video precedence, 0.155 ms on the
    same fixture (21.7x) with both branches served by an index
    (idx_videos_canonical, idx_video_aliases_canonical)."""
    members: dict[tuple[str, str], dict] = {}
    for r in query(
        """SELECT v.platform, v.video_id, v.channel, v.title, a.canonical_key AS key
           FROM video_aliases a
           JOIN videos v USING (platform, video_id)
           WHERE a.canonical_key = ?""",
        (canonical_key,),
    ):
        members[(r["platform"], r["video_id"])] = dict(r)
    for r in query(
        """SELECT v.platform, v.video_id, v.channel, v.title, v.canonical_key AS key
           FROM videos v
           WHERE v.canonical_key = ?
             AND NOT EXISTS (
                 SELECT 1 FROM video_aliases a
                  WHERE a.platform = v.platform AND a.video_id = v.video_id)
        """,
        (canonical_key,),
    ):
        # NOT EXISTS keeps COALESCE's precedence: any alias overrides the
        # video's own key, so this row belongs to the alias's group only.
        members[(r["platform"], r["video_id"])] = dict(r)
    return list(members.values())


def transcribed_on_higher_priority_platform(platform: str, video_id: str) -> bool:
    """True when the same canonical_key group has a member on a HIGHER-priority
    platform (youtube > twitch > kick) that already has transcript rows.

    Mirrors the kick download dedupe rule (archive_kick.dedupe_decision) for
    transcription: if the YouTube (or Twitch) mirror of a Kick VOD is already
    transcribed — free via auto-captions — whisper needn't burn GPU on the
    Kick copy. Kick itself is never a blocker for a higher-priority member
    (the priority direction is one-way)."""
    if platform not in _PLATFORM_TRANSCRIBE_PRIORITY:
        return False
    me = _PLATFORM_TRANSCRIBE_PRIORITY[platform]
    key = _canonical_key_for(platform, video_id)
    if not key:
        return False
    for v in _group_members(key):
        p = v["platform"]
        if p == platform or p not in _PLATFORM_TRANSCRIBE_PRIORITY:
            continue
        if _PLATFORM_TRANSCRIBE_PRIORITY[p] < me and has_transcript(p, v["video_id"]):
            return True
    return False


# --- content dedup (SHA-256) -----------------------------------------------

def find_content_duplicate(sha256: str) -> Optional[dict]:
    """First videos row whose stored media file has this content hash.

    Returns {platform, video_id, archive_path} or None. Only rows that still
    reference a file (archive_path set) are eligible — an evicted row's hash
    is kept but must never be a dedup target."""
    rows = query(
        """SELECT platform, video_id, archive_path FROM videos
           WHERE content_sha256 = ? AND archive_path IS NOT NULL AND archive_path != ''
           ORDER BY created_at LIMIT 1""",
        (sha256,),
    )
    return dict(rows[0]) if rows else None


def content_duplicates() -> list[dict]:
    """Videos grouped by content hash when >= 2 rows share one media file.

    Both rows must still reference a file, so evicted rows (hash kept,
    path cleared) never pollute the list — the UI reports duplicates that
    actually cost disk. Each group: {sha256, count, videos:[{platform,
    video_id, channel, title, archive_path}]}."""
    groups = query(
        """SELECT content_sha256 AS sha256, COUNT(*) AS n
           FROM videos
           WHERE content_sha256 IS NOT NULL AND content_sha256 != ''
             AND archive_path IS NOT NULL AND archive_path != ''
           GROUP BY content_sha256 HAVING COUNT(*) > 1
           ORDER BY n DESC, sha256"""
    )
    out = []
    for g in groups:
        members = query(
            """SELECT platform, video_id, channel, title, archive_path
               FROM videos WHERE content_sha256 = ?
               ORDER BY created_at""",
            (g["sha256"],),
        )
        out.append({"sha256": g["sha256"], "count": g["n"],
                    "videos": [dict(m) for m in members]})
    return out


def release_archive_path(path: str) -> bool:
    """Unlink a media file once no videos row references it anymore.

    Archive rows are the source of truth for references: the caller must
    delete its row (or clear its archive_path) BEFORE calling this. When
    another row still points at the same path the file is kept — content
    dedup makes shared paths the norm, and unlink would be data loss.
    Returns True when the file was removed."""
    if not path:
        return False
    remaining = query(
        "SELECT COUNT(*) AS n FROM videos WHERE archive_path = ?",
        (path,),
    )[0]["n"]
    if remaining:
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


def delete_video(platform: str, video_id: str) -> Optional[str]:
    """Delete one videos row and release its archive file (reference-counted).

    The file is unlinked only when no other row points at it. Returns the
    released path, or None when no such row existed."""
    rows = query(
        "SELECT archive_path, channel FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not rows:
        return None
    path = rows[0]["archive_path"]
    execute(
        "DELETE FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    # The channel's cached transcript tally counts the rows of a video that no
    # longer exists; without this the deleted video's segments stay in the
    # distribution (and in the derived confidence) for TALLY_TTL_SEC.
    channel = rows[0]["channel"]
    if channel:
        try:
            from services.channel_language import invalidate_tally

            invalidate_tally(platform, channel)
        except Exception as _swallowed:  # noqa: BLE001 - a delete must not fail on a cache drop
            logger.debug("tally invalidate skipped on delete for %s/%s: %s, platform, channel", _swallowed)
    if path:
        release_archive_path(path)
    return path


# --- jobs -----------------------------------------------------------------


def maybe_enqueue_transcribe(platform: str, video_id: str, *, archive_path: Optional[str] = None, priority: int = 0) -> bool:
    """Queue whisper when a real archive file exists and no transcript yet."""
    plat = (platform or "").strip().lower()
    vid = (video_id or "").strip()
    if plat not in PLATFORMS or not vid:
        return False
    path = archive_path
    if not path:
        rows = query(
            "SELECT archive_path FROM videos WHERE platform = ? AND video_id = ?",
            (plat, vid),
        )
        path = rows[0]["archive_path"] if rows else None
    if not path or not Path(path).is_file():
        # A finished live has no VOD archive_path: its reusable audio is the
        # scratch audio.flac written by the transcribe pull. It is a real
        # candidate once that file exists (see finished_live_eligible).
        if not (is_live_placeholder(vid) and finished_live_eligible(plat, vid)):
            return False
    if plat == "youtube" and captions_cover(plat, vid):
        return False
    if transcript_for(plat, vid):
        return False
    job_id = f"transcribe-{plat}-{vid}"
    try:
        enqueue_job(job_id, "transcribe", plat, vid, priority=priority)
        return True
    except (sqlite3.IntegrityError, ValueError):
        return False


# Live rows are placeholders, not VODs: twitch-live-xqc-1785720177829,
# kick-live-sorr-1785..., youtube-live-.... The VOD transcribe path can never
# resolve them - the live queue carried "ValueError: Not a Twitch VOD URL or
# id: twitch-live-xqc-1785720177829" as a job failure. Rejected at the door
# with a reason, so it never occupies a queue slot or burns an attempt.
_LIVE_PLACEHOLDER_RE = re.compile(r"^(?:twitch|kick|youtube)-live-", re.IGNORECASE)


def is_live_placeholder(video_id: str) -> bool:
    """True for a live-row placeholder id, which is never a transcribable VOD.

    Exposed so a caller can FILTER BEFORE enqueueing: the door check below is the
    last line of defence, and reaching it is an exception, which is how one live
    row took down a whole scheduler pass (measured 2026-10-28: `archive scheduler
    pass failed` twice in three minutes, `ValueError: live placeholder
    'twitch-live-kingsman265_twitch-1793148843000' cannot be transcribed`, and
    every pass that hit it enqueued no transcriptions at all).
    """
    return bool(_LIVE_PLACEHOLDER_RE.match(video_id or ""))


def live_placeholder_sql(column: str) -> str:
    """SQL twin of ``is_live_placeholder`` for one column expression.

    No REGEXP function is registered on the connection, so the three LIKE
    prefixes ARE the predicate. Kept HERE (not copied per caller) because the
    copy is what let candidate selection keep live rows: measured 2026-11-20,
    ``queue_policy.latest_per_channel_candidates`` partitioned ALL rows,
    including placeholders, so 143 of the 484 rows inside the newest-5 windows
    were ``*-live-*`` rows the scheduler then skipped at
    ``archive_scheduler.py:849`` — and 10 channels (kick gaules/xqc/Mandiocaa,
    twitch midpeco/surtepi/LofiGirl …) spent their ENTIRE window on
    placeholders, so no real VOD of theirs was ever a candidate.
    """
    return (
        f"({column} LIKE 'twitch-live-%' OR {column} LIKE 'kick-live-%' "
        f"OR {column} LIKE 'youtube-live-%')"
    )

# A finished live is NOT a placeholder when its audio already exists on disk:
# the live id cannot be downloaded as a VOD, but ASR never needs a download in
# that case. MEASURED 2026-11-27 on H:/VOD.RIP-data/archive.db (read-only):
# twitch-live-cellbit-1795289737000 has ended_at set, 40 432.7 s, 112 825 chat
# rows and 0 transcripts, but archive_path IS NULL and
# G:/Temp/vodrip-transcribe-twitch-twitch-live-cellbit-1795289737000/audio.flac
# is absent — finished, but NOT eligible. No download path is invented here;
# the gate below is what a REAL audio file flips.
LIVE_AUDIO_NAME = "audio.flac"


def transcribe_scratch_path(platform: str, video_id: str) -> Path:
    """The stable scratch dir the transcribe pull uses for one row."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{platform}-{video_id}")
    return Path(tempfile.gettempdir()) / f"vodrip-transcribe-{safe}"


def live_audio_path(
    platform: str, video_id: str, archive_path: Optional[str] = None,
) -> Optional[Path]:
    """An EXISTING audio file for this row, or None — never a fabricated path."""
    for raw in (archive_path, str(
        transcribe_scratch_path(platform, video_id) / LIVE_AUDIO_NAME
    )):
        if raw:
            path = Path(raw)
            if path.is_file():
                return path
    return None


def finished_live_runnable(
    platform: str, video_id: str, *, conn=None,
) -> bool:
    """True when a LIVE row has ended, has chat and has no transcript yet.

    This is the shape a job must survive the legacy park sweep with: whether the
    audio file is on disk yet is not this question. A row without audio still
    has to reach the worker, because the worker's refusal is what records the
    missing path where the operator reads failures; parking it here instead
    would reproduce the silent loss this predicate exists to prevent.
    """
    rows = (conn or _get_read_conn()).execute(
        """SELECT v.kind, v.ended_at,
             EXISTS (SELECT 1 FROM messages m
                     WHERE m.platform=v.platform AND m.video_id=v.video_id) AS has_chat,
             EXISTS (SELECT 1 FROM transcripts t
                     WHERE t.platform=v.platform AND t.video_id=v.video_id) AS has_transcript
           FROM videos v
           WHERE v.platform=? AND v.video_id=? LIMIT 1""",
        (platform, video_id),
    ).fetchall()
    if not rows:
        return False
    row = rows[0]
    if row["kind"] != "live" or not row["ended_at"]:
        return False
    return bool(row["has_chat"]) and not row["has_transcript"]


def finished_live_eligible(
    platform: str, video_id: str, *, conn=None,
) -> bool:
    """True when a finished live row has chat, no transcript and audio on disk.

    *conn* lets a read-only probe drive this exact predicate without opening
    the live archive read-write.
    """
    if not finished_live_runnable(platform, video_id, conn=conn):
        return False
    rows = (conn or _get_read_conn()).execute(
        "SELECT archive_path FROM videos WHERE platform=? AND video_id=? LIMIT 1",
        (platform, video_id),
    ).fetchall()
    return bool(rows) and live_audio_path(
        platform, video_id, rows[0]["archive_path"]
    ) is not None


def finished_live_candidates(
    limit: int = 100, *, conn=None, require_audio: bool = True,
) -> list[dict]:
    """Finished live rows with chat and no transcript.

    *require_audio* keeps the historical contract (default True): only rows
    with a REAL audio file are returned. The scheduler passes False so a
    finished live with no audio still gets a job row — the worker's typed
    MissingLiveAudio refusal records the reason where /api/archive/jobs reads
    it, instead of the row being invisible. The default is unchanged for
    callers and tests that select runnable work.
    """
    rows = (conn or _get_read_conn()).execute(
        """SELECT v.platform, v.video_id, v.channel, v.duration_sec, v.archive_path
           FROM videos v
           WHERE v.kind='live' AND v.ended_at IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM transcripts t
                             WHERE t.platform=v.platform AND t.video_id=v.video_id)
             AND EXISTS (SELECT 1 FROM messages m
                         WHERE m.platform=v.platform AND m.video_id=v.video_id)
           ORDER BY v.ended_at DESC LIMIT ?""",
        (max(1, int(limit)),),
    ).fetchall()
    if not require_audio:
        return [dict(row) for row in rows]
    return [
        dict(row) for row in rows
        if live_audio_path(
            row["platform"], row["video_id"], row["archive_path"]
        ) is not None
    ]



def park_live_placeholder_transcribe_jobs(*, dry_run: bool = False) -> int:
    """Terminal-park every QUEUED transcribe job whose id is a live placeholder,
    EXCEPT a finished live with chat and audio on disk — that row is real work.

    The door check in ``enqueue_job`` only stops NEW rows; the ones already in
    ``archive_jobs`` came from before that guard and nothing swept them.
    Measured 2026-11-09 on the live archive: 896 transcribe jobs queued, 865 of
    them priority 0 and, in a 400-row sample, 400/400 with ``archive_path IS
    NULL`` and durations up to 160 340 s (44 h) — livestream sessions, not
    VODs. Each claim spends a full attempt downloading a 40-hours-of-audio HLS
    before ASR, which is why the lane did 1 done / 3 failed in 24 h while the
    queue's oldest row dated from 2026-10-04.

    The park is terminal (``attempts = max_attempts``) so the TASK10 immortal
    retry does not resurrect them, and the reason is written where the operator
    reads failures. Returns the number of rows affected.
    """
    where = (
        "kind='transcribe' AND status='queued' AND "
        "(video_id LIKE 'twitch-live-%' OR video_id LIKE 'kick-live-%' "
        " OR video_id LIKE 'youtube-live-%')"
    )
    # Skipping a finished live here is load-bearing: the claim sweep used to
    # park it before the worker ever saw the row. The predicate is the RUNNABLE
    # one, not the eligible one: a finished live with no audio yet must still
    # reach the worker, whose refusal names the missing path. One bounded read
    # per queued live job, none for a queue with no live jobs.
    keep = {
        row["id"] for row in query(
            f"SELECT id, platform, video_id FROM archive_jobs WHERE {where}"
        )
        if finished_live_runnable(row["platform"], row["video_id"])
    }
    keep_sql = ""
    keep_params: list = []
    if keep:
        keep_sql = " AND id NOT IN (%s)" % ",".join("?" * len(keep))
        keep_params = sorted(keep)
    if dry_run:
        rows = query(
            f"SELECT COUNT(*) AS n FROM archive_jobs WHERE {where}{keep_sql}",
            keep_params,
        )
        return int(rows[0]["n"]) if rows else 0
    with _lock:
        cur = _conn.execute(
            f"UPDATE archive_jobs SET status='failed', "
            "attempts = COALESCE(max_attempts, 1), "
            "error = 'live placeholder: a livestream row is not a transcribable VOD', "
            "updated_at = ?, heartbeat = ? WHERE " + where + keep_sql,
            [_now_iso(), _now_iso(), *keep_params],
        )
        _conn.commit()
        return cur.rowcount or 0


def enqueue_job(job_id: str, kind: str, platform: str, video_id: str, *, priority: int = 0) -> None:
    """Queue one job: INSERT, or REVIVE a 'failed' row IN PLACE.

    A 'failed' row is not a permanent tombstone. Nothing in this build resets
    a transcribe job's attempts (only ``_enqueue_chat_job`` does, for chat),
    and every caller treats the row's EXISTENCE as "already queued" — so a job
    parked after max_attempts could never run again, even once its cause was
    fixed: an engine installed, VRAM freed, a wrong channel language
    corrected, a signed URL refreshed. MEASURED 2026-11-09 on the live
    archive: 460 transcribe rows at attempts >= max_attempts (454 of them
    'failed'), and the routing-failure comment promised a resurrection
    ("a later engine install re-drains the row") that had no mechanism.

    The revive is the same shape ``_enqueue_chat_job`` uses for its
    in-place retry: status back to 'queued', attempts back to 0, error and
    next_retry_at cleared, progress rewound. Priority is the HIGHER of the
    stored and the requested value, so a background re-enqueue (priority 0)
    never demotes a row a search kicked to the front.

    Every other existing row keeps the historical contract — the plain
    IntegrityError that lets callers dedupe ("already queued / running /
    done") — because that is what builds the 409, the scheduler's producer
    race backstop and ``maybe_enqueue_transcribe``'s False. A live
    placeholder is still refused BEFORE the insert (except for a finished live
    with audio on disk, which is real work), so a queued live row never
    becomes a failed download attempt.
    """
    if (kind == "transcribe" and is_live_placeholder(video_id)
            and not finished_live_eligible(platform, video_id)):
        raise ValueError(
            f"live placeholder {video_id!r} cannot be transcribed as a VOD - "
            "the VOD id must be enqueued once the stream ends"
        )
    now = _now_iso()
    cur = execute(
        """INSERT INTO archive_jobs (id, kind, platform, video_id, status,
           priority, created_at, updated_at, heartbeat)
           VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)
           ON CONFLICT(id) DO NOTHING""",
        (job_id, kind, platform, video_id, priority, now, now, now),
    )
    if getattr(cur, "rowcount", 0):
        return
    # The id is taken. Revive it only when the previous run already SPENT its
    # verdict — 'failed' is the state a spent row lands in (see update_job).
    revived = execute(
        "UPDATE archive_jobs SET status = 'queued', error = NULL, progress = 0, "
        "attempts = 0, next_retry_at = NULL, worker_pid = NULL, "
        "priority = MAX(priority, ?), updated_at = ?, heartbeat = ? "
        "WHERE id = ? AND status = 'failed'",
        (priority, now, now, job_id),
    )
    if getattr(revived, "rowcount", 0):
        return
    raise sqlite3.IntegrityError(f"archive job {job_id!r} already exists")



def update_job(job_id: str, *, status: Optional[str] = None,
               progress: Optional[float] = None, error: Optional[str] = None,
               expect_status: Optional[str] = None) -> bool:
    """Apply a job update. Returns True when the row was really updated.

    expect_status is an optional compare-and-set guard: the UPDATE only
    matches while the row is still in that status, so a caller that decided
    a row was wedged (and wants to release it) cannot clobber a row an
    executor has already moved on since that decision was taken. It returns
    False instead of silently writing — the caller then knows it lost the
    race and must not assume the row moved. Purely additive: every existing
    caller omits it and gets the previous unconditional UPDATE.
    """
    # One stamp for all three liveness columns so they are directly
    # comparable — a work mark that is a second older than the heartbeat it
    # is meant to accompany would be its own lie.
    now = _now_iso()
    sets = ["updated_at = ?", "heartbeat = ?"]
    params: list[Any] = [now, now]
    # work_heartbeat: a call carrying NO work is a LIVENESS touch, not a
    # claim. Every bare `update_job(job_id)` in the backend is a watchdog
    # (archive_transcribe._dl_progress / _fetch_heartbeat, archive_twitch's
    # page heartbeat) refreshing the row so the coarse stale window does not
    # fire mid-download. Those touches must NOT advance the work signal —
    # see _ensure_jobs_work_heartbeat_column.
    if progress is not None or status is not None:
        sets.append("work_heartbeat = ?")
        params.append(now)
    if status == "failed":
        # TASK10 immortal retry queue: a failed job is requeued with a
        # next_retry_at deadline unless the failure is terminal (file
        # missing / yt-dlp download error) or attempts are exhausted —
        # only THEN it lands on 'failed' (the UI's failure notification).
        err = (error or "")
        terminal = (
            ("FileNotFound" in err)
            or ("archive-file-missing" in err)
            or ("DownloadError" in err)
            or ("no HLS source" in err)
            # ASR routing verdicts are terminal: unsupported language
            # (outside parakeet's 26 European languages) or an unavailable
            # engine lane — no retry will change them (an engine install
            # clears the lane; the scheduler's hourly drain picks the job
            # back up via the normal requeue after attempts reset).
            or ("ASR unsupported" in err)
            or ("ASR unavailable" in err)
        )
        # Age gate — terminal. VOD.RIP never spends stored cookies to pass
        # an age gate, so every retry fails identically (or uses the user's
        # account in a way the app has decided not to). Left in the normal
        # path the job re-queued on the exponential curve forever. Parked
        # here: the job goes 'failed' with the plain skip reason, and
        # _requeue_failed_transcribe_job keeps it there permanently.
        try:
            from services.youtube_diag import is_age_gate_job_error

            if is_age_gate_job_error(err):
                terminal = True
        except Exception:
            logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
        # Gate-aware retry: YouTube bot-gate failures surface as playability
        # RuntimeErrors, not HTTP 429s — the string markers alone miss them,
        # so also run the yt_gate classifier (string-safe) plus the explicit
        # 'bot-gate' marker the ingest path stamps. rate=True makes
        # _retry_delay_sec wait out the active yt/kick gates instead of hot-
        # retrying, and gate/rate failures never exhaust max_attempts: an IP
        # block is a transient condition, not a per-video verdict, so the
        # job stays 'retrying' until the gate clears instead of going
        # terminal after 3 futile attempts.
        try:
            from services.yt_gate import classify_youtube_gate_error

            _gate = classify_youtube_gate_error(err)
        except Exception:
            _gate = False
        rate = (
            ("429" in err)
            or ("rate limit" in err.lower())
            or ("ratelimit" in err.lower())
            or ("bot-gate" in err.lower())
            or _gate
        )
        row_attempts, max_attempts = attempt_budget(job_id)
        attempts = row_attempts + 1
        sets.append("attempts = ?")
        params.append(attempts)
        if terminal or (attempts >= max_attempts and not rate):
            status = "failed"  # final — no more retries
        else:
            status = "queued"
            delay = _retry_delay_sec(attempts, rate)
            sets.append("next_retry_at = ?")
            params.append(_now_iso_plus(delay))
            if progress is None:
                progress = 0
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if progress is not None:
        sets.append("progress = ?")
        params.append(progress)
    if error is not None:
        sets.append("error = ?")
        params.append(error)
    params.append(job_id)
    where = "id = ?"
    if expect_status is not None:
        where += " AND status = ?"
        params.append(expect_status)
    cur = execute(f"UPDATE archive_jobs SET {', '.join(sets)} WHERE {where}", params)
    return bool(getattr(cur, "rowcount", 1))


def running_job_work_marks() -> dict[str, str]:
    """Per-'running'-job fingerprint of WORK, keyed by job id.

    This is the job-status liveness read that deliberately EXCLUDES
    archive_jobs.heartbeat and updated_at. Those two columns are stamped by
    `update_job` on *every* call, including calls that carry no progress at
    all — the download watchdog's bare `update_job(job_id)` touch
    (archive_transcribe._fetch_heartbeat) and the claim-time re-stamp are
    both progress-free. So a row whose heartbeat advances while nothing is
    computed is indistinguishable from a row being worked on, and a
    heartbeat-only liveness test cannot see a wedged job at all: it stays
    'running' forever.

    What is left is what only changes when the job actually advances:
      * progress  — the work counter the processors advance per chunk, per
        stored chat page, per segment commit. Quantised to 4dp so float
        noise cannot read as work.
      * status    — a row that changed state is not the same row any more.

    A healthy job that reports no progress (a YouTube live-chat replay
    download carries no progress callback, so its progress legitimately
    sits at 0.0 for the whole run) is NOT caught by this alone — callers
    must conjoin it with a CPU delta, exactly like the stall watchdog's
    _stall_state does. Read-only; an unreachable DB yields {}.
    """
    try:
        rows = query(
            "SELECT id, kind, platform, video_id, status, progress "
            "FROM archive_jobs WHERE status = 'running' ORDER BY id"
        )
    except Exception:
        return {}
    marks: dict[str, str] = {}
    for r in rows:
        try:
            prog = float(r["progress"] or 0.0)
        except (TypeError, ValueError):
            prog = 0.0
        marks[str(r["id"])] = (
            f"{r['kind']}/{r['platform']}/{r['video_id']}"
            f":{r['status']}:{prog:.4f}"
        )
    return marks


def _retry_delay_sec(attempts: int, rate: bool) -> float:
    """Backoff before the next attempt: exponential with a cap, gate-aware.

    Rate/gate failures (HTTP 429, 'rate limit', YouTube bot-gate, Kick
    Cloudflare block) wait out the active YouTube / Kick gates (honoring
    them instead of hot-retrying), floored at 2 min.
    Everything else: 60 * 2^(attempts-1) seconds, capped at 1 h, plus up to
    30 s of jitter so a batch of failed jobs doesn't retry in lockstep."""
    if rate:
        try:
            from services.yt_gate import gate_remaining_sec as _yt_rem
            from services.kick_gate import gate_remaining_sec as _kick_rem
            return max(120.0, _yt_rem(), _kick_rem()) + 15.0
        except Exception:
            return 135.0  # gates unavailable — fixed 2m15s floor
    delay = min(3600.0, 60.0 * (2 ** max(0, attempts - 1)))
    return delay + (random.random() * 30.0)


def _now_iso_plus(seconds: float) -> str:
    """UTC ISO timestamp `seconds` from now (ISO strings compare lexically)."""
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def attempt_budget(job_id: str) -> tuple[int, int]:
    """(attempts_so_far, max_attempts) for `job_id`.

    One reader for the whole attempt arithmetic, so a crash release and a
    stale-reclaim relaunch can never disagree about how much budget a job has
    left. A row that does not exist reads as (0, 3), which makes its first
    attempt 1 of 3 — identical to the pre-existing inline read.
    """
    rows = query(
        "SELECT attempts, max_attempts FROM archive_jobs WHERE id = ?", (job_id,)
    )
    if not rows:
        return 0, 3
    return int(rows[0]["attempts"] or 0), (int(rows[0]["max_attempts"] or 0) or 3)


def reclaim_relaunch_plan(attempts: int, max_attempts: int) -> dict:
    """Pure: what ONE stale-reclaim relaunch costs. No I/O, no clock.

    The reclaim is a relaunch, so it spends an attempt: `attempts + 1`, judged
    against the same `max_attempts` the crash path uses, with the backoff on
    the same `_retry_delay_sec` curve. That is the whole immortality fix — a
    compare-and-set that re-stamped the heartbeat without touching the budget
    left `attempts` at 0 forever, so `max_attempts` was unreachable and a
    wedged row was relaunched every 2 h indefinitely (the two-month-old
    chat-youtube-0FH0wZfZ82Q row on the live archive).

    It classifies NOTHING, on purpose. A reclaim is not a crash, so it does
    not run the error-string terminal/rate classifiers in `update_job`: a
    reclaim reports what it saw (a stale window, no work), never a cause the
    user did not produce. `exhausted` is reached by budget alone, which is
    what bounds the loop.

    Returns {'attempts', 'exhausted', 'backoff_s'}. `attempts` is the value
    the reclaim must WRITE; the caller keeps the pre-charge value to guard the
    compare-and-set, so a second racing reclaim cannot double-charge.
    """
    charged = attempts + 1
    return {
        "attempts": charged,
        "exhausted": charged >= max_attempts,
        # rate=False: a reclaim is not a rate failure, so this is the plain
        # 60 * 2^(n-1) curve rather than the gate-waiting branch.
        "backoff_s": _retry_delay_sec(charged, False),
    }


def clear_finished_jobs() -> int:
    """Drop done/failed notification rows. Queued/running (immortal retries) stay."""
    cur = execute("DELETE FROM archive_jobs WHERE status IN ('done','failed')")
    return int(cur.rowcount or 0)


# --- user control surface over the queue ---------------------------------
# Every helper below is a compare-and-set on the CURRENT status, so a stale
# UI click can never clobber a transition the worker made in the meantime.
# The shared rule: a RUNNING job is never preempted (the executor is mid
# decode; killing it would lose the in-flight chunk). Pause/cancel/prioritise
# therefore act on queued/paused rows only and report False otherwise, and
# the API turns that into a 409 with the real current status.

def get_job(job_id: str) -> Optional[dict]:
    rows = query("SELECT * FROM archive_jobs WHERE id = ?", (job_id,))
    return dict(rows[0]) if rows else None


def pause_job(job_id: str) -> bool:
    """Hold a queued job. True when this call flipped it to 'paused'."""
    now = _now_iso()
    cur = execute(
        "UPDATE archive_jobs SET status='paused', updated_at=?, heartbeat=? "
        "WHERE id=? AND status='queued'",
        (now, now, job_id),
    )
    return bool(cur.rowcount == 1)


def resume_job(job_id: str) -> bool:
    """Release a paused job back to 'queued'.

    Clears next_retry_at: a paused job may have been sitting under a retry
    backoff (or a GPU-gate cooldown) from before the pause, and resuming it
    into a future deadline would look like the resume did nothing.
    """
    now = _now_iso()
    cur = execute(
        "UPDATE archive_jobs SET status='queued', updated_at=?, heartbeat=?, "
        "next_retry_at=NULL, progress=0 "
        "WHERE id=? AND status='paused'",
        (now, now, job_id),
    )
    return bool(cur.rowcount == 1)


# TWO HOURS, not minutes. `work_heartbeat` only advances on progress/status
# writes, and a YouTube live-chat replay download legitimately carries no
# progress callback (it sits at 0.0 for the whole run - see the stall-watchdog
# note above), so a tight lease would requeue a HEALTHY long jog and run the
# same video twice. Two hours still clears every real orphan on this box
# (measured: the stale rows were 2 days old) while making a false positive the
# exception rather than the rule.
ORPHANED_JOB_LEASE_SEC = 7200


def reap_orphaned_running_jobs(lease_sec: int = ORPHANED_JOB_LEASE_SEC) -> int:
    """Requeue jobs a dead worker left behind in 'running'.

    Measured 2026-11-01 on this box's archive DB (11.6 GB): seven rows sat in
    'running', two of them unchanged since 2026-10-30 — a worker that dies
    mid-job leaves its claim on the row forever. `latest_job` treats
    queued/running work as "already handled", so those videos could never be
    enqueued again; and /api/health reports `queue_pending: true` with no live
    worker for the tag, which is the same pair the dev supervisor watches.

    The stall watchdog cannot cover this case: it runs INSIDE the worker
    process, so it dies with the worker it is supposed to police. This runs at
    boot instead, before any job is claimed, and only touches rows whose last
    work stamp (work_heartbeat, else heartbeat, else created_at) is older than
    the lease. A live worker re-stamps work_heartbeat on every progress or
    status update, so a running job inside the lease is never touched.

    Requeued, not failed: the job did not fail, its executor vanished.
    Attempts are left alone for the same reason.
    """
    from datetime import datetime, timedelta, timezone

    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=max(60, int(lease_sec)))
    ).isoformat(timespec="seconds")
    now = _now_iso()
    cur = execute(
        "UPDATE archive_jobs SET status='queued', updated_at=?, heartbeat=?, "
        "next_retry_at=NULL, progress=0, "
        "error=COALESCE(error, 'requeued: worker vanished mid-job') "
        "WHERE status='running' "
        "AND COALESCE(work_heartbeat, heartbeat, created_at) < ?",
        (now, now, cutoff),
    )
    return int(cur.rowcount or 0)


def _pid_alive(pid: int) -> bool:
    """True when `pid` is a live process. Unmeasurable answers True.

    Conservative on purpose: "alive" means a row is never stolen from an
    executor we cannot rule out, and the coarse window below still heals it.
    """
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            # Access denied (a live process we may not query) or gone; the
            # WIN32 error separates them.
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# A 'running' row claimed BEFORE worker_pid existed cannot be judged by its
# owner, so it is judged by evidence instead: an error string left on a running
# row means the last thing written to it was not a claim (claims clear it), and
# no live phase is silent for this long (the audio-fetch watchdog refreshes the
# row every 5 min — archive_transcribe._FETCH_HEARTBEAT_INTERVAL_S).
LEGACY_ORPHAN_SILENCE_S = 600

# A live consumer re-stamps its 'transcribe' heartbeat every poll iteration
# (~2 s), so this much silence already means dead or wedged — the same window
# worker_live() uses.
CONSUMER_HEARTBEAT_AGE_S = 45


def _consumer_owner_dead() -> bool:
    """True when NO live process owns the 'transcribe' heartbeat.

    The pid on a row is a NUMBER, not an identity: Windows hands a dead
    worker's number to an unrelated process within seconds, so `_pid_alive`
    can answer "alive" for a process that never touched the row. The
    heartbeat's pid is stamped by the consumer itself on every poll, so a
    fresh one names a real owner and a missing/stale one means no process can
    be executing a claim at all.

    Unmeasurable answers False: a broken DB must never make this sweep steal
    a live job.
    """
    try:
        owner = worker_heartbeat_owner("transcribe", age_s=CONSUMER_HEARTBEAT_AGE_S)
    except Exception:
        return False
    if owner is None:
        return True
    return not _pid_alive(int(owner))


def requeue_dead_owner_jobs() -> int:
    """Release 'running' rows whose owning PROCESS is gone, before the cap counts them.

    The defect this closes (measured 2026-11-08, archive.db 12.16 GB):
    `transcribe-twitch-2922637503` sat 'running' with an error and a heartbeat
    8+ min old while `transcribe_concurrency=1` shut out 943 queued rows, and
    the consumer itself was alive and stamping the tag heartbeat. Neither
    existing guard could see it — the 45 min reclaim only fires on a NEW claim
    (the cap is what prevents the claim), and the 2 h boot reaper only runs at
    boot. The claiming pid is the fact that settles it.

    Requeued, never failed: the job did not fail, its executor died.

    THE RELEASE COSTS AN ATTEMPT (measured 2026-11-09, live archive). This CAS
    used to leave `attempts` untouched on the theory that "the ordinary claim
    path charges it" — but the queued claim at archive_transcribe.py never
    touches `attempts` either, so nothing did. Live evidence: job
    `transcribe-twitch-2900632885` created 2026-10-16, `attempts 0/3`,
    `progress 0.0`, `worker_pid` changing 6408 -> 3820 in six minutes, the
    same VOD re-resolved 11 times, 21 "released 1 'running' row(s) whose owning
    process is gone" lines in 14 h, `done:` zero on two consecutive days, and
    the supervisor restarted 161 times. That restart loop IS the interactive
    stutter: it was measured at 36 process creations/s and 8.6 MB/s of disk
    while the owner typed.

    So the release now spends `reclaim_relaunch_plan` budget — the same pure
    arithmetic the stale reclaim uses — and PARKS the row once it is spent.
    `progress` is kept: rewinding it made every relaunch look like fresh work.

    A live recorded pid is not proof of a live owner (Windows recycles pids
    within seconds). That edge is deliberately NOT settled here: the cap's own
    stale window (45 min) already makes such a row reclaimable at the next
    claim, and releasing a row that is still inside that window would break the
    cap boundary `test_stale_transcribe_reclaim_cap_gate` pins (a slow decode
    chunk may legitimately go up to the 1350 s job-liveness bound without a
    stamp). This sweep therefore answers only the one fact it can prove — the
    recorded pid is not alive — plus the boot caller, which is what makes an
    orphaned row reclaimable on the NEXT START instead of waiting for a claim
    the cap is blocking.

    Returns rows SETTLED (released + parked), which is what the callers' "the
    sweep did something" test means.
    """
    try:
        rows = query(
            "SELECT id, worker_pid, COALESCE(heartbeat, updated_at) AS seen, error "
            "FROM archive_jobs WHERE status = 'running'"
        )
    except Exception:
        return 0
    from datetime import datetime, timedelta, timezone

    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=LEGACY_ORPHAN_SILENCE_S)
    ).isoformat(timespec="seconds")
    released = 0
    parked = 0
    for row in rows:
        dead = False
        if row["worker_pid"]:
            dead = not _pid_alive(int(row["worker_pid"]))
        else:
            # Legacy claim (no pid recorded): only the noisy evidence above.
            dead = bool(row["error"]) and str(row["seen"] or "") < cutoff
        if not dead:
            continue
        now = _now_iso()
        prior_attempts, max_attempts = attempt_budget(row["id"])
        plan = reclaim_relaunch_plan(prior_attempts, max_attempts)
        if plan["exhausted"]:
            # Budget spent: park instead of handing the row to the same
            # executor that keeps dying. The message reports what was seen (a
            # dead owner, repeatedly), never a cause the user did not produce.
            reason = (  # impl-gate: allow-SILENT-TRUNCATION — the cap is the 400-char error column, not a row population; the text is built two lines above
                "parked: %d/%d relaunches with the owning process gone, no "
                "recorded work" % (plan["attempts"], max_attempts)
            )[:400]
            cur = execute(
                "UPDATE archive_jobs SET status='failed', updated_at=?, attempts=?, "
                "worker_pid=NULL, next_retry_at=NULL, error=? "
                "WHERE id=? AND status='running' AND COALESCE(attempts, 0)=?",
                (now, plan["attempts"], reason, row["id"], prior_attempts),
            )
            parked += int(cur.rowcount or 0)
            continue
        cur = execute(
            "UPDATE archive_jobs SET status='queued', updated_at=?, heartbeat=?, "
            "work_heartbeat=NULL, worker_pid=NULL, attempts=?, next_retry_at=?, "
            "error='requeued: owning process is gone (pid not alive)' "
            "WHERE id=? AND status='running' AND COALESCE(attempts, 0)=?",
            (now, now, plan["attempts"], _now_iso_plus(plan["backoff_s"]),
             row["id"], prior_attempts),
        )
        released += int(cur.rowcount or 0)
    if parked:
        logger.warning(
            "%d job(s) parked: their executor is gone and the relaunch budget is spent",
            parked,
        )
    return released + parked


def set_job_priority(job_id: str, priority: int) -> bool:
    """Re-prioritise a queued/paused job. Running and terminal rows are
    refused (see the shared rule above)."""
    now = _now_iso()
    cur = execute(
        "UPDATE archive_jobs SET priority=?, updated_at=? "
        "WHERE id=? AND status IN ('queued','paused')",
        (int(priority), now, job_id),
    )
    return bool(cur.rowcount == 1)


def cancel_job(job_id: str) -> bool:
    """Cancel a queued/paused job.

    Writes status='failed' with a 'cancelled by user' error THROUGH A
    DIRECT UPDATE, deliberately NOT update_job(): update_job's failed-path
    requeues anything that is not a terminal error, so routing a cancel
    through it would resurrect the job on a backoff timer seconds later —
    the exact opposite of cancelling. The row stays visible as failed until
    /jobs/clear drops it."""
    now = _now_iso()
    cur = execute(
        "UPDATE archive_jobs SET status='failed', error=?, updated_at=?, heartbeat=?, "
        "next_retry_at=NULL WHERE id=? AND status IN ('queued','paused')",
        ("cancelled by user", now, now, job_id),
    )
    return bool(cur.rowcount == 1)


# --- user-interaction focus ---------------------------------------------
def set_user_focus(platform: str, video_id: str) -> None:
    """Record that the user is interacting with this item right now.

    Re-focusing a DIFFERENT item is the normal case (the user clicks
    through videos), so older rows for the same video are upserted and
    rows for other videos are dropped: exactly one item holds focus, and
    the write is self-cleaning so a crashed app cannot leave a pile."""
    now = _now_iso()
    execute(
        "INSERT INTO user_focus (platform, video_id, focused_at) VALUES (?, ?, ?) "
        "ON CONFLICT(platform, video_id) DO UPDATE SET focused_at=excluded.focused_at",
        (platform, video_id, now),
    )
    execute(
        "DELETE FROM user_focus WHERE NOT (platform = ? AND video_id = ?)",
        (platform, video_id),
    )


def clear_user_focus(platform: Optional[str] = None, video_id: Optional[str] = None) -> None:
    """Drop focus (all of it, or one item's)."""
    if platform and video_id:
        execute(
            "DELETE FROM user_focus WHERE platform = ? AND video_id = ?",
            (platform, video_id),
        )
    else:
        execute("DELETE FROM user_focus")


# --- rate-limit history ----------------------------------------------------

# The event classes the gates (and, later, a Twitch budget reader) emit.
#   http_429 / http_403 — a hard HTTP status we actually saw
#   bot_gate            — "Sign in to confirm you're not a bot" and the
#                         localized playability walls yt_gate already detects
#   captcha             — a challenge page
#   soft_neg            — a ytdlp soft-negative (a video that is simply
#                         unavailable, not an IP-level limit)
#   proactive_low       — NOT a limit: a budget signal that the platform is
#                         running out (e.g. Twitch `Ratelimit-Remaining`
#                         near zero). Supported now so the later policy lane
#                         can emit it without another migration.
RATE_LIMIT_KINDS = (
    "http_429", "http_403", "bot_gate", "captcha", "soft_neg",
    "proactive_low", "other",
)
# What we were doing when the platform said no. 'live-status' is the
# livestream-up check (spelled with a hyphen so the wire value matches the
# task vocabulary; 'live_status' is accepted as an input alias).
RATE_LIMIT_SURFACES = (
    "metadata", "chat", "captions", "download", "live-status", "other",
)
# auto = background worker / scheduled sweep; user = someone is waiting on it
# in the UI right now. This is the split that lets a later lane throttle the
# former to protect the latter.
RATE_LIMIT_ORIGINS = ("auto", "user")
# Retention for a 24/7 app. Volume is one row per real limit event (a heavy
# day is tens), so 30 days is generous for a policy window and keeps the
# table in the kilobytes next to a 485MB archive.
RATE_LIMIT_RETENTION_DAYS = 30
# Retention runs at most once per this many recorded events, so the DELETE
# never sits on the hot path (it would take the global _lock for a full scan).
_RL_PRUNE_EVERY = 64
# Hard row ceiling for the table (retention is normally the binding bound).
_RL_MAX_ROWS = 20_000
# Starts at 1, not 0: the very first event of a fresh process must not spend
# a DELETE, only every _RL_PRUNE_EVERY-th one.
_rl_prune_counter = itertools.count(1)


def _norm_rl_platform(value: Any) -> str:
    p = str(value or "").strip().lower()
    return p if p in PLATFORMS else "other"


def _norm_rl_kind(value: Any) -> str:
    k = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return k if k in RATE_LIMIT_KINDS else "other"


def _norm_rl_surface(value: Any) -> str:
    s = str(value or "").strip().lower().replace("_", "-")
    return s if s in RATE_LIMIT_SURFACES else "other"


def _norm_rl_origin(value: Any) -> str:
    o = str(value or "").strip().lower()
    return o if o in RATE_LIMIT_ORIGINS else "auto"


def record_rate_limit(
    platform: str,
    kind: str,
    *,
    surface: str = "other",
    origin: str = "auto",
    context: str = "",
    backoff_s: Optional[float] = None,
    recent_requests: Optional[int] = None,
    in_flight: Optional[int] = None,
) -> bool:
    """Append one rate-limit event. Returns True when the row landed.

    NEVER raises. This is called from the middle of a network request (a
    429 handler, a bot-gate arm), and a DB hiccup — locked file, full disk,
    a half-migrated schema — must not turn a rate limit into a crash or a
    failed job. Everything is swallowed and logged at debug; the caller
    keeps its own behaviour either way.

    origin='auto' is the DEFAULT on purpose: an unlabelled egress is
    background work, and mislabelling user work as automatic is the safe
    direction (a later policy lane throttles 'auto' first, so a wrong
    default costs latency, never a user's request).

    recent_requests / in_flight are the caller's to supply: pass None and
    NULL is written, which means "not measured" and is NOT the same as 0.
    The two gates (services.yt_gate, services.kick_gate) fill them from
    services.rl_counter, which counts this process's egress per platform;
    a new recorder should do the same rather than leaving them NULL.
    """
    try:
        execute(
            "INSERT INTO rate_limit_events "
            "(ts, platform, surface, kind, origin, recent_requests, in_flight, context, backoff_s) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _now_iso(),
                _norm_rl_platform(platform),
                _norm_rl_surface(surface),
                _norm_rl_kind(kind),
                _norm_rl_origin(origin),
                None if recent_requests is None else int(recent_requests),
                None if in_flight is None else int(in_flight),
                str(context or "")[:500] or None,
                None if backoff_s is None else float(backoff_s),
            ),
        )
    except Exception:
        logger.debug("rate-limit event not recorded", exc_info=True)
        return False
    # Amortized retention: 1 DELETE per 64 events, never on the hot path.
    try:
        if next(_rl_prune_counter) % _RL_PRUNE_EVERY == 0:
            prune_rate_limit_events()
    except Exception:
        logger.debug("rate-limit prune skipped", exc_info=True)
    return True


def prune_rate_limit_events(max_age_days: int = RATE_LIMIT_RETENTION_DAYS) -> int:
    """Drop events older than *max_age_days*. Returns rows removed.

    A lexicographic ts compare is a valid time compare here: every ts is
    _now_iso() output (UTC, fixed width), the same invariant worker_live()
    relies on. Also caps the table by row count, so a pathological event
    storm (a 429 retry loop) cannot outgrow the day-based bound.
    """
    from datetime import datetime, timedelta, timezone

    days = max(1, int(max_age_days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    cur = execute("DELETE FROM rate_limit_events WHERE ts < ?", (cutoff,))
    removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    # Row-count backstop: a 429 retry storm inside one day can outrun the
    # day-based bound, and the aggregate reads the whole window.
    cur = execute(
        "DELETE FROM rate_limit_events WHERE id NOT IN ("
        "  SELECT id FROM rate_limit_events ORDER BY id DESC LIMIT ?)",
        (_RL_MAX_ROWS,),
    )
    if cur.rowcount and cur.rowcount > 0:
        removed += cur.rowcount
    if removed:
        logger.debug("pruned %d rate-limit events (cutoff %s)", removed, cutoff)
    return removed


def recent_rate_limits(
    platform: Optional[str] = None,
    since_hours: int = 24,
    limit: int = 200,
) -> list[dict]:
    """Rate-limit events from the trailing window, newest first.

    Read-only and lock-free (query()'s per-thread connection). since_hours
    and limit are clamped so a fat-fingered query cannot pull the whole
    30-day retention into memory.
    """
    from datetime import datetime, timedelta, timezone

    hours = max(1, min(int(since_hours or 24), 24 * RATE_LIMIT_RETENTION_DAYS))
    cap = max(1, min(int(limit or 200), 2000))
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(
        timespec="seconds"
    )
    sql = "SELECT * FROM rate_limit_events WHERE ts >= ?"
    params: list[Any] = [cutoff]
    if platform:
        sql += " AND platform = ?"
        params.append(_norm_rl_platform(platform))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(cap)
    return [dict(r) for r in query(sql, params)]


def _pctl(values: list[float], q: float) -> Optional[float]:
    """Nearest-rank percentile over a sorted-ish sample (q in 0..1)."""
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def rate_limit_summary(
    since_hours: int = 24,
    platform: Optional[str] = None,
) -> dict:
    """'How often, how hard, and was it us or the worker?' — per platform/origin.

    The aggregate the user actually asked for, computed from the event rows
    ALONE (no second table, no request counter), so it is honest about what
    is measured and what is not:

      count / first_seen / last_seen   — frequency and window
      events_per_hour                  — how often we get limited
      kinds                            — the event-class breakdown
      requests_at_limit_mean / _p95    — the load we were running when the
                                         limit landed (rows that measured it;
                                         gates alone cannot, so this is often
                                         null until a later lane threads a
                                         request counter through)
      observed_rate_per_min            — the requests-per-minute rate we
                                         were running at the measured limit
                                         events, i.e. the rate at which we
                                         were still getting limited. It is
                                         an UPPER bound on a safe rate,
                                         never a claim that the rate was
                                         safe.

    The load columns are fed by services.rl_counter, which counts each
    platform's egress in `recent_requests` = "requests in the trailing
    60 s window" (see that module for the bucket maths). That unit is
    ALREADY requests-per-minute, which is why the observed rate is the
    mean of the measured window counts.

    the first cut computed this as
    `recent_requests / (gap_between_events / 60)`, i.e. it treated the
    column as a cumulative counter and divided by the gap. That is wrong
    the moment a real count lands: the column is a per-window total, not
    a monotonic total, so two limits 30 s apart at 40 req/min reported
    80 req/min and two limits 10 min apart under-reported. The gap also
    says nothing about the rate DURING the window the count describes.
    The field keeps its name and its null-when-unmeasured contract.
    """
    from datetime import datetime, timedelta, timezone

    hours = max(1, min(int(since_hours or 24), 24 * RATE_LIMIT_RETENTION_DAYS))
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=hours)).isoformat(timespec="seconds")
    sql = "SELECT * FROM rate_limit_events WHERE ts >= ?"
    params: list[Any] = [cutoff]
    if platform:
        sql += " AND platform = ?"
        params.append(_norm_rl_platform(platform))
    sql += " ORDER BY ts ASC, id ASC"
    rows = [dict(r) for r in query(sql, params)]

    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        groups.setdefault((r["platform"], r["origin"]), []).append(r)

    out: list[dict] = []
    for (plat, orig), evs in sorted(groups.items()):
        loads = [float(e["recent_requests"]) for e in evs if e["recent_requests"] is not None]
        kinds: dict[str, int] = {}
        for e in evs:
            kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        mean_load = round(sum(loads) / len(loads), 2) if loads else None
        out.append({
            "platform": plat,
            "origin": orig,
            "count": len(evs),
            "first_seen": evs[0]["ts"],
            "last_seen": evs[-1]["ts"],
            "events_per_hour": round(len(evs) / hours, 3),
            "kinds": kinds,
            "requests_at_limit_mean": mean_load,
            "requests_at_limit_p95": _pctl(loads, 0.95),
            # recent_requests is a trailing-60s request COUNT, so its mean
            # is already requests-per-minute. None (never 0) when no row in
            # this group measured the load.
            "observed_rate_per_min": mean_load,
            "surfaces": sorted({e["surface"] for e in evs}),
        })
    return {
        "since_hours": hours,
        "generated_at": _now_iso(),
        "totals": {
            "events": len(rows),
            "auto": sum(1 for r in rows if r["origin"] == "auto"),
            "user": sum(1 for r in rows if r["origin"] == "user"),
            "by_platform": {
                p: sum(1 for r in rows if r["platform"] == p)
                for p in sorted({r["platform"] for r in rows})
            },
        },
        "groups": out,
    }


def list_jobs(limit: int = 50) -> list[dict]:
    rows = query(
        """SELECT * FROM archive_jobs
           ORDER BY CASE status
             WHEN 'running' THEN 0
             WHEN 'queued' THEN 1
             WHEN 'paused' THEN 2
             WHEN 'failed' THEN 3
             ELSE 4 END,
             updated_at DESC
           LIMIT ?""",
        (limit,),
    )
    return [dict(r) for r in rows]


def has_pending_jobs() -> bool:
    """True when any job is queued or running (a worker has real work).

    The app boot and the background daemon poll this; snapshot-cached so the
    poll does not hit the WAL on every tick. Invalidated by any job write."""
    def _produce() -> bool:
        return bool(
            query(
                "SELECT 1 FROM archive_jobs WHERE status IN ('queued','running') LIMIT 1"
            )
        )

    return _snapshot_get("has_pending_jobs", 2.0, _produce)


def latest_job(platform: str, video_id: str, kind: Optional[str] = None) -> Optional[dict]:
    """Newest archive_jobs row for a video (optionally restricted to one
    kind), or None when no job was ever enqueued. Search enrichment uses it
    to skip videos with queued/running work and recently-failed jobs."""
    sql = "SELECT * FROM archive_jobs WHERE platform = ? AND video_id = ?"
    params: list[Any] = [platform, video_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY created_at DESC LIMIT 1"
    rows = query(sql, params)
    return dict(rows[0]) if rows else None


# --- entity watch (saved words / saved channels) ---------------------------

def list_watched_entities() -> list[dict]:
    """All watched entities with live hit counts (recent 30d + total)."""
    rows = query(
        """SELECT e.*,
                  COUNT(h.id) AS hit_count,
                  SUM(CASE WHEN h.acked = 0 THEN 1 ELSE 0 END) AS unacked_count
           FROM watched_entities e
           LEFT JOIN entity_hits h ON h.entity_id = e.id
           GROUP BY e.id
           ORDER BY e.kind, e.created_at"""
    )
    out = []
    for r in rows:
        d = dict(r)
        d["aliases"] = json.loads(d.get("aliases") or "[]")
        out.append(d)
    return out


def get_watched_entity(entity_id: int) -> Optional[dict]:
    rows = query("SELECT * FROM watched_entities WHERE id = ?", (entity_id,))
    if not rows:
        return None
    d = dict(rows[0])
    d["aliases"] = json.loads(d.get("aliases") or "[]")
    return d


def upsert_watched_entity(
    text: str,
    *,
    kind: str = "manual",
    source_channel: Optional[str] = None,
    aliases: Optional[list[str]] = None,
    enabled: bool = True,
) -> int:
    """Insert or update-by-text. Returns the entity id."""
    text = text.strip()
    if not text:
        raise ValueError("entity text must not be empty")
    now = _now_iso()
    aliases_json = json.dumps(
        [a.strip() for a in (aliases or []) if a.strip()], ensure_ascii=False
    )
    existing = query("SELECT id FROM watched_entities WHERE text = ?", (text,))
    if existing:
        eid = existing[0]["id"]
        execute(
            """UPDATE watched_entities
               SET aliases = ?, enabled = ?, source_channel = COALESCE(?, source_channel)
               WHERE id = ?""",
            (aliases_json, 1 if enabled else 0, source_channel, eid),
        )
        return eid
    cur = execute(
        """INSERT INTO watched_entities (text, kind, source_channel, aliases, enabled, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (text, kind, source_channel, aliases_json, 1 if enabled else 0, now),
    )
    # Rowid of the just-inserted row, taken from the write cursor: with
    # per-thread read connections the SELECT above would run on a DIFFERENT
    # connection and last_insert_rowid() would return 0.
    return cur.lastrowid


def set_watched_entity(entity_id: int, *, aliases: Optional[list[str]] = None,
                       enabled: Optional[bool] = None) -> None:
    sets: list[str] = []
    params: list[Any] = []
    if aliases is not None:
        sets.append("aliases = ?")
        params.append(
            json.dumps([a.strip() for a in aliases if a.strip()], ensure_ascii=False)
        )
    if enabled is not None:
        sets.append("enabled = ?")
        params.append(1 if enabled else 0)
    if not sets:
        return
    params.append(entity_id)
    execute(f"UPDATE watched_entities SET {', '.join(sets)} WHERE id = ?", params)


def delete_watched_entity(entity_id: int) -> None:
    execute("DELETE FROM watched_entities WHERE id = ?", (entity_id,))


def record_entity_hits(hits: list[dict]) -> None:
    """Idempotent hit insert: the (entity, platform, video_id, seg_idx) unique
    key refreshes last_seen/seen_count instead of duplicating."""
    now = _now_iso()
    with _lock:
        with write_transaction() as conn:
            for h in hits:
                conn.execute(
                    """INSERT INTO entity_hits
                       (entity_id, platform, video_id, seg_idx, offset_sec,
                        snippet, variant, seen_count, first_seen, last_seen, acked)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 0)
                       ON CONFLICT(entity_id, platform, video_id, seg_idx) DO UPDATE SET
                         last_seen = excluded.last_seen,
                         seen_count = seen_count + 1,
                         snippet = excluded.snippet,
                         variant = excluded.variant""",
                    (
                        h["entity_id"], h["platform"], h["video_id"], h["seg_idx"],
                        h["offset_sec"], h["snippet"][:200], h.get("variant"),
                        now, now,
                    ),
                )


def list_entity_hits(*, entity_id: Optional[int] = None, platform: Optional[str] = None,
                     video_id: Optional[str] = None, acked_only: Optional[bool] = None,
                     limit: int = 100) -> list[dict]:
    where: list[str] = []
    params: list[Any] = []
    if entity_id is not None:
        where.append("h.entity_id = ?")
        params.append(entity_id)
    if platform:
        where.append("h.platform = ?")
        params.append(platform)
    if video_id:
        where.append("h.video_id = ?")
        params.append(video_id)
    if acked_only is not None:
        where.append("h.acked = ?")
        params.append(1 if acked_only else 0)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    rows = query(
        f"""SELECT h.*, e.text AS entity_text, e.kind AS entity_kind,
                   v.title AS video_title, v.channel AS video_channel
            FROM entity_hits h
            JOIN watched_entities e ON e.id = h.entity_id
            LEFT JOIN videos v ON v.platform = h.platform AND v.video_id = h.video_id
            {where_sql}
            ORDER BY h.last_seen DESC, h.id DESC
            LIMIT ?""",
        (*params, max(1, min(int(limit), 500))),
    )
    return [dict(r) for r in rows]


def ack_entity_hit(hit_id: int) -> None:
    execute("UPDATE entity_hits SET acked = 1 WHERE id = ?", (hit_id,))


def entity_watch_cursor() -> int:
    rows = query("SELECT value FROM entity_watch_state WHERE key = 'transcript_cursor'")
    if not rows:
        return 0
    try:
        return int(rows[0]["value"])
    except (TypeError, ValueError):
        return 0


def set_entity_watch_cursor(cursor: int) -> None:
    execute(
        """INSERT INTO entity_watch_state (key, value) VALUES ('transcript_cursor', ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (str(cursor),),
    )


def transcript_rows_after(
    cursor: int, limit: int, *, include_words: bool = False
) -> list[dict]:
    """Return later transcript rows without loading word timings by default.

    ``include_words=True`` returns the stored ``words_json`` representation;
    decode it with ``decode_transcript_words`` before using the word array.
    """
    limit = _checked_transcript_read_limit(limit)
    columns = (
        "id, platform, video_id, seg_idx, start_sec, end_sec, text, words_json, lang"
        if include_words
        else "id, platform, video_id, seg_idx, start_sec, end_sec, text, lang"
    )
    return [
        dict(r)
        for r in query(
            f"SELECT {columns} FROM transcripts WHERE id > ? ORDER BY id LIMIT ?",
            (cursor, limit),
        )
    ]



def worker_heartbeat(tag: str, pid: Optional[int] = None) -> None:
    """Stamp a worker liveness row (upsert); workers call this every poll
    iteration so search enrichment can tell an honest 'Indexing…' line from
    a queue nobody consumes. The background daemon passes its pid so a
    replacement daemon can detect take-over; other callers leave it None
    and the existing pid (if any) is preserved."""
    global _HB_PID_COL
    sql = (
        "INSERT INTO worker_heartbeats (tag, at, pid) VALUES (?, ?, ?) "
        "ON CONFLICT(tag) DO UPDATE SET "
        "at = excluded.at, pid = COALESCE(excluded.pid, worker_heartbeats.pid)"
    )
    # A heartbeat is an ADVISORY write: it tells search enrichment and the
    # background daemon that somebody drains the queue. It must never be the
    # thing that kills the only consumer. Measured 2026-11-09, three times in
    # one day (`backend/logs/worker.log`: 15:33, 20:18, 21:31): a transient
    # `database is locked` raised out of THIS function, the supervisor counted
    # it as crash #3, and transcription stopped for the rest of the day behind
    # the 15 min `worker-gave-up` cooldown. `execute`'s 10 s busy_timeout is
    # not enough when another writer holds the file longer, so retry here and
    # give up QUIETLY — a missing heartbeat costs a redundant supervisor boot,
    # which the named mutex dedupes; a dead process costs the whole queue.
    def _stamp(params) -> None:
        # `execute` already waits busy_timeout=10 s per attempt, so a SECOND
        # attempt is the whole retry budget: 20 s of a poll iteration is
        # already generous, and the next poll stamps it anyway.
        global _HB_SKIP_WARN_AT
        for attempt in range(2):
            try:
                execute(sql, params)
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower():
                    raise
                if attempt:
                    # This write is skipped on purpose; its ABSENCE is not benign.
                    # Bounded to one line a minute: workers stamp every poll
                    # iteration, so a long lock would bury the log it belongs to.
                    now = time.monotonic()
                    if now - _HB_SKIP_WARN_AT >= 60.0:
                        _HB_SKIP_WARN_AT = now
                        logger.warning(
                            "archive_db: heartbeat %r skipped after 2 locked attempts — "
                            "readers of this tag see a stale heartbeat and report "
                            "'Indexing…' until a later poll re-stamps it: %s: %s",
                            tag, type(e).__name__, e,
                        )
                    return
                time.sleep(0.2)

    # _HB_PID_COL is a per-process cache, but the connection can be rebound
    # (tests point VODRIP_ARCHIVE_DB at fresh scratch DBs; a fresh DB has no
    # pid column). The flag alone would skip the migration on a rebound DB,
    # so a column error self-heals: ALTER + retry once.
    if _HB_PID_COL:
        try:
            _stamp((tag, _now_iso(), pid))
            return
        except sqlite3.OperationalError as e:
            if "no column named pid" not in str(e):
                raise
    try:
        execute("ALTER TABLE worker_heartbeats ADD COLUMN pid INTEGER")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):
            raise
    _stamp((tag, _now_iso(), pid))
    _HB_PID_COL = True


def worker_heartbeat_owner(tag: str, age_s: int = 30) -> Optional[int]:
    """PID of the process that owns *tag*'s live heartbeat, or None when
    stale or never stamped. The daemon uses this to detect that another
    daemon took over the machine (owner != own pid → exit 0)."""
    from datetime import datetime, timedelta, timezone

    def _produce() -> Optional[int]:
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(
                timespec="seconds"
            )
            row = query(
                "SELECT pid FROM worker_heartbeats WHERE tag = ? AND at >= ?",
                (tag, cutoff),
            )
            return row[0][0] if row else None
        except sqlite3.Error:
            return None

    return _snapshot_get(f"hb_owner:{tag}:{age_s}", 2.0, _produce)


def worker_live(age_s: int = 30, tag: str = "transcribe") -> bool:
    """True when the *tag*'s heartbeat is younger than age_s.

    'transcribe' (default) = the archive worker owns the queue; the app's
    interactive layer stamps 'app-activity' so the worker can back off
    background YouTube work while the user is actively using the app. Both
    sides of the comparison are _now_iso() output (UTC, fixed width), so a
    lexicographic compare is a valid time compare. Missing table (pre-v2
    DB) or any SQL error means no heartbeat has ever been stamped → False."""
    from datetime import datetime, timedelta, timezone

    def _produce() -> bool:
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(
                timespec="seconds"
            )
            return bool(
                query(
                    "SELECT 1 FROM worker_heartbeats WHERE tag = ? AND at >= ?",
                    (tag, cutoff),
                )
            )
        except sqlite3.Error:
            return False

    # Snapshot-cached: the transcribe worker, watchdog and scheduler poll this
    # many times per second; the heartbeat row itself changes every ~30-45s.
    return _snapshot_get(f"hb_live:{tag}:{age_s}", 2.0, _produce)


def worker_heartbeat_age(tag: str) -> Optional[float]:
    """Seconds since *tag*'s last heartbeat, or None when never stamped.

    The health endpoint and dev tooling read this to tell a live-but-hung
    app (heartbeat stale) from a healthy one — the app stamps 'app-activity'
    every 30s while alive. Timestamps are _now_iso() (UTC, seconds)."""
    from datetime import datetime, timezone

    def _produce() -> Optional[float]:
        try:
            rows = query(
                "SELECT at FROM worker_heartbeats WHERE tag = ? LIMIT 1", (tag,)
            )
        except sqlite3.Error:
            return None
        if not rows:
            return None
        try:
            at = datetime.fromisoformat(rows[0]["at"])
        except ValueError:
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - at).total_seconds())

    return _snapshot_get(f"hb_age:{tag}", 2.0, _produce)


def captions_cover(platform: str, video_id: str, *, subtitles_first: Optional[bool] = None) -> bool:
    """True when YouTube captions already cover the video (captions-first on).

    The ingest-side sibling of the worker's captions-first skip
    (archive_transcribe._youtube_transcribe_verdict): it requires actual
    transcript rows because it drives the re-extract decision — a
    captionless video must stay a re-ingest candidate even while the worker
    treats a captions_unavailable_at-stamped video as an ASR candidate.
    The subtitles_first override lets tests probe the helper without the
    settings singleton."""
    if platform != "youtube":
        return False
    if subtitles_first is None:
        try:
            from deps import settings_mgr  # lazy: same pattern as archive_transcribe

            subtitles_first = bool(getattr(settings_mgr.get(), "yt_subtitles_first", True))
        except Exception:
            subtitles_first = True
    if not subtitles_first:
        return False
    return bool(transcript_for(platform, video_id))


def mark_captions_unavailable(
    platform: str, video_id: str, *, kind: Optional[str] = None
) -> None:
    """Stamp the no-captions marker (persistent re-extract cooldown).

    Set by ingest_video when an ingest stored zero caption segments; the
    scheduler skips re-extract while the stamp is fresh
    (CAPTIONS_UNAVAILABLE_FRESH_S). No row (platform+video_id absent)
    writes nothing — the marker only ever rides an existing row.

    `kind` classifies the verdict ON THE SAME ROW and defaults to None: an
    ordinary "no captions" verdict writes NULL, which is also what un-classifies
    a video whose earlier age-gate park has since been re-stamped by a plain
    captionless fetch (a stale code must never outlive its cause). An age-gate
    park passes one of CAPTIONS_PARK_AGE_GATE_KINDS; the park is reversible and
    is released by clear_captions_unavailable, so the marker stays terminal-now
    / reversible-later — never transcript_kind='blocked'."""

    execute(
        "UPDATE videos SET captions_unavailable_at = ?, captions_unavailable_kind = ? "
        "WHERE platform = ? AND video_id = ?",
        (_now_iso(), str(kind) if kind else None, platform, video_id),
    )


def clear_captions_unavailable(platform: str, video_id: str) -> None:
    """Clear the no-captions marker after a successful caption ingest — or a
    release of a reversible age-gate park.

    A later ingest that DID find captions must immediately make the video
    a re-extract candidate again (e.g. captions were added to the upload
    after the marker was stamped). The classification goes with the stamp: a
    cleared row is an un-marked row, so a later ordinary no-captions verdict
    cannot inherit a dead age-gate code."""
    execute(
        "UPDATE videos SET captions_unavailable_at = NULL, captions_unavailable_kind = NULL "
        "WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )


def captions_unavailable_at(platform: str, video_id: str) -> Optional[str]:
    """Stored no-captions marker (ISO UTC string) or None."""
    row = query(
        "SELECT captions_unavailable_at FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return row[0]["captions_unavailable_at"] if row else None


def mark_vod_unavailable(platform: str, video_id: str, reason: str) -> None:
    """Stamp the upstream-gone verdict after a resolver PROVED it.

    Only a terminal verdict belongs here: the resolver raised
    TwitchVodUnavailable / KickVideoUnavailable / KickNotFound for this exact
    row. A transient failure (gate freeze, 429, network blip) must never
    reach this function -- a false marker hides a playable VOD for the whole
    freshness window.

    THE ROW IS CREATED WHEN ABSENT (measured 2026-11-15). The stamp used to be
    a bare UPDATE, so a CLIP — which has no `videos` row until a channel list
    happens to enumerate it, and often never does — wrote nothing at all.
    Proven by execution: `remember_gone` on a deleted Kick clip reached this
    function, the UPDATE matched zero rows, and `fresh_verdict` still answered
    None, so the master route kept replying 503 "retry" for a clip that will
    never come back. An INSERT ... ON CONFLICT makes the stamp survive on the
    object it describes, which is what the caller already believes it did.
    """
    execute(
        "INSERT INTO videos (platform, video_id, channel, title, kind, "
        "  vod_unavailable_at, vod_unavailable_reason, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(platform, video_id) DO UPDATE SET "
        "  vod_unavailable_at = excluded.vod_unavailable_at, "
        "  vod_unavailable_reason = excluded.vod_unavailable_reason, "
        "  updated_at = excluded.updated_at",
        (
            platform,
            video_id,
            # `channel` and `title` are NOT NULL. This row is created ONLY to
            # carry the gone-verdict; nothing knows a clip's channel or title,
            # and inventing either would be a lie the channel browser renders.
            # The empty string is the honest value, and `status` defaults to
            # 'known' like every other row.
            "",
            "",
            "clip",
            _now_iso(),
            str(reason)[:400],
            _now_iso(),
            _now_iso(),
        ),
    )


def clear_vod_unavailable(platform: str, video_id: str) -> None:
    """Clear the verdict after a resolve that DID produce a session.

    Issued unconditionally: an UPDATE matching no rows (the common case, no
    marker) modifies nothing, so the click path pays one statement and no
    WAL churn instead of a read plus a conditional write."""
    execute(
        "UPDATE videos SET vod_unavailable_at = NULL, vod_unavailable_reason = NULL "
        "WHERE platform = ? AND video_id = ? AND vod_unavailable_at IS NOT NULL",
        (platform, video_id),
    )


def vod_unavailable(platform: str, video_id: str) -> Optional[tuple[Optional[str], Optional[str]]]:
    """Stored (at, reason) for a video, or None when the row has no verdict.

    Returns the raw stamp: the FRESHNESS decision belongs to the caller, the
    same division as captions_unavailable_at (scheduler owns the TTL)."""
    row = query(
        "SELECT vod_unavailable_at, vod_unavailable_reason FROM videos "
        "WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not row:
        return None
    return row[0]["vod_unavailable_at"], row[0]["vod_unavailable_reason"]


def vod_unavailable_many(keys: "list[tuple[str, str]]") -> "dict[tuple[str, str], tuple[Optional[str], Optional[str]]]":
    """Bulk form of `vod_unavailable` for one page of a channel list.

    A list of 200 rows cannot afford 200 SELECTs on one request, and the
    per-row helper opens the read connection each time. One statement over the
    page's keys, exactly like the single-row read: raw stamps only, the
    freshness decision stays with the caller."""
    if not keys:
        return {}
    out: dict[tuple[str, str], tuple[Optional[str], Optional[str]]] = {}
    # Chunked so a very deep page cannot overflow SQLite's variable limit
    # (32766 on this build: 2 binds per key).
    for start in range(0, len(keys), 400):
        chunk = keys[start:start + 400]
        placeholders = ",".join("(?,?)" for _ in chunk)
        params: list[str] = []
        for platform, video_id in chunk:
            params.extend((platform, video_id))
        rows = query(
            "SELECT platform, video_id, vod_unavailable_at, vod_unavailable_reason FROM videos "
            f"WHERE (platform, video_id) IN (VALUES {placeholders})",
            tuple(params),
        )
        for row in rows:
            if row["vod_unavailable_at"]:
                out[(row["platform"], row["video_id"])] = (
                    row["vod_unavailable_at"], row["vod_unavailable_reason"]
                )
    return out


def captions_unavailable_kind(platform: str, video_id: str) -> Optional[str]:
    """Stored no-captions classification (a CAPTIONS_PARK_AGE_GATE_* code) or
    None for an ordinary captionless verdict / an unmarked video."""
    row = query(
        "SELECT captions_unavailable_kind FROM videos "
        "WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return row[0]["captions_unavailable_kind"] if row else None


def age_gate_parked_videos(
    platform: str = "youtube", *, fresh_seconds: Optional[float] = None
) -> list[dict]:
    """Every video currently PARKED on the YouTube age gate, from the DB.

    The park is durable: it is the captions_unavailable_at marker plus its
    age-gate classification, on the video row, so this is the same set after a
    restart (or for a job recovered from the database) that it is in a live
    process. Callers that want only the cooldown the sweep still honours pass
    fresh_seconds (the archive's CAPTIONS_UNAVAILABLE_FRESH_S): a stamp older
    than that is a re-attempt candidate, not a park, and must not be reported
    to the user as one.

    Returns [{video_id, kind, parked_at}] newest-stamp-last. An unparseable
    stamp is treated as ABSENT (retry once) — the same rule
    _deep_covered_ids applies — so a corrupt row can never be a permanent
    park."""
    ph = ",".join("?" * len(CAPTIONS_PARK_AGE_GATE_KINDS))
    rows = query(
        "SELECT video_id, captions_unavailable_kind, captions_unavailable_at "
        "FROM videos WHERE platform = ? AND captions_unavailable_at IS NOT NULL "
        f"AND captions_unavailable_kind IN ({ph})",
        (platform, *CAPTIONS_PARK_AGE_GATE_KINDS),
    )
    out: list[dict] = []
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    for r in rows:
        code = str(r["captions_unavailable_kind"] or "")
        if code not in CAPTIONS_PARK_AGE_GATE_KINDS:
            continue
        try:
            parked_at = datetime.fromisoformat(str(r["captions_unavailable_at"]))
        except (TypeError, ValueError):
            continue
        if (
            fresh_seconds is not None
            and now - parked_at >= timedelta(seconds=float(fresh_seconds))
        ):
            continue  # cooldown expired — a candidate again, not a park
        out.append(
            {
                "video_id": str(r["video_id"]),
                "kind": code,
                "parked_at": str(r["captions_unavailable_at"]),
            }
        )
    return out


# --- learned per-channel yt-dlp conditions (see _CHANNEL_OUTCOME_DDL) --------


def _norm_channel_ref(channel_ref: str) -> str:
    """Canonical key for a channel handle.

    Lowercased with a leading '@' stripped, so '@SeeelBR' and 'seeelbr' are one
    channel. That matters because the key is the primary key of the learning
    table: a walk that spelled the same channel two ways would park it twice
    and skip neither consistently.
    """
    return str(channel_ref or "").strip().lstrip("@").lower()


def channel_outcome_parked(
    channel_ref: str, tab: str, platform: str = "youtube"
) -> Optional[dict]:
    """The learned PERMANENT condition for (channel, tab), or None.

    None means "no memory" -- which is the honest answer for a channel that
    has never been asked, and for a channel whose park was released. A caller
    must not read None as "this channel has no videos": that is the whole
    distinction this table exists to keep, and collapsing it is how an earlier
    version of the age-gate park reported a plausible-looking empty channel.

    Only rows with released_at IS NULL count. A released row is inert and must
    never be re-applied by a later cycle.
    """
    try:
        rows = query(
            "SELECT outcome_code, first_seen, last_seen, skipped "
            "FROM youtube_channel_outcomes "
            "WHERE platform=? AND channel_norm=? AND tab=? AND released_at IS NULL",
            (platform, _norm_channel_ref(channel_ref), str(tab or "").lower()),
        )
    except sqlite3.Error:
        # A missing/broken learning table must degrade to "no memory", never to
        # an exception in the walk's hot path.
        return None
    if not rows:
        return None
    r = rows[0]
    return {
        "outcome_code": str(r["outcome_code"]),
        "first_seen": str(r["first_seen"]),
        "last_seen": str(r["last_seen"]),
        "skipped": int(r["skipped"] or 0),
    }


def learn_channel_outcome(
    channel_ref: str, tab: str, outcome_code: str, platform: str = "youtube"
) -> None:
    """Record (or refresh) a learned permanent condition for (channel, tab).

    Upsert, so re-seeing the condition refreshes last_seen instead of failing
    on the primary key. A park RE-ARMS a previously released row (released_at
    back to NULL) because the channel is answering the same way again -- the
    condition is current, not historical.

    Best-effort: a write failure is debug-level, and the walk then behaves
    exactly as it does today (retry, learn nothing). Learning must never be a
    new failure mode.
    """
    now = _now_iso()
    try:
        execute(
            """INSERT INTO youtube_channel_outcomes
                 (platform, channel_norm, tab, outcome_code, first_seen,
                  last_seen, released_at, skipped)
               VALUES (?, ?, ?, ?, ?, ?, NULL, 0)
               ON CONFLICT(platform, channel_norm, tab) DO UPDATE SET
                 outcome_code=excluded.outcome_code,
                 last_seen=excluded.last_seen,
                 released_at=NULL""",
            (platform, _norm_channel_ref(channel_ref), str(tab or "").lower(),
             str(outcome_code), now, now),
        )
    except sqlite3.Error:
        logger.debug("learn_channel_outcome failed for %s/%s", channel_ref, tab, exc_info=True)


def note_channel_outcome_skipped(
    channel_ref: str, tab: str, platform: str = "youtube"
) -> int:
    """Count one skip served from memory; returns the new count.

    A skip that is never counted is a silent zero -- indistinguishable from
    "this channel was never parked", which is the same NULL!=0 hole the
    /api/asr/runtime fix closed. The counter is what makes the saving
    observable, and it is only ever incremented (a release resets it, because
    after a release the memory is gone and the count no longer describes
    anything).
    """
    try:
        execute(
            "UPDATE youtube_channel_outcomes SET skipped = skipped + 1 "
            "WHERE platform=? AND channel_norm=? AND tab=? AND released_at IS NULL",
            (platform, _norm_channel_ref(channel_ref), str(tab or "").lower()),
        )
        rows = query(
            "SELECT skipped FROM youtube_channel_outcomes "
            "WHERE platform=? AND channel_norm=? AND tab=? AND released_at IS NULL",
            (platform, _norm_channel_ref(channel_ref), str(tab or "").lower()),
        )
        return int(rows[0]["skipped"] or 0) if rows else 0
    except sqlite3.Error:
        logger.debug("note_channel_outcome_skipped failed for %s/%s", channel_ref, tab, exc_info=True)
        return 0


def release_channel_outcome(
    channel_ref: str, tab: str | None = None, platform: str = "youtube"
) -> int:
    """Release learned conditions for a channel (all tabs, or one tab).

    tab=None releases every tab for the channel; a specific tab releases only
    that one. Returns how many rows were released.

    This is the path that makes the park safe to have at all. A channel can
    gain a /streams tab later, and a park that cannot be released would hide
    live content FOREVER -- strictly worse than the retry it prevents. The
    release is a column update on the same durable row, so it survives a
    restart exactly as the park does; a release that died with the process
    would be the same class of bug as the in-memory park this table replaced.
    """
    released = 0
    try:
        if tab:
            execute(
                "UPDATE youtube_channel_outcomes SET released_at=? "
                "WHERE platform=? AND channel_norm=? AND tab=? AND released_at IS NULL",
                (_now_iso(), platform, _norm_channel_ref(channel_ref), str(tab).lower()),
            )
        else:
            execute(
                "UPDATE youtube_channel_outcomes SET released_at=? "
                "WHERE platform=? AND channel_norm=? AND released_at IS NULL",
                (_now_iso(), platform, _norm_channel_ref(channel_ref)),
            )
        rows = query(
            "SELECT released_at FROM youtube_channel_outcomes "
            "WHERE platform=? AND channel_norm=? AND released_at IS NOT NULL"
            + (" AND tab=?" if tab else ""),
            (platform, _norm_channel_ref(channel_ref)) + ((str(tab).lower(),) if tab else ()),
        )
        released = len(rows)
    except sqlite3.Error:
        logger.debug("release_channel_outcome failed for %s/%s", channel_ref, tab, exc_info=True)
    return released


def _skipped_count(value: Any) -> int:
    """A skip counter as a non-negative int; 0 for anything that is not one.

    Used by channel_outcome_snapshot so one corrupt cell cannot fail the whole
    parked-channel read. 0 is the honest answer for a value we could not read:
    it means "no skip was counted", and the UI omits a zero rather than printing
    it, so nothing false reaches the owner either way.
    """
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def channel_outcome_snapshot(platform: str = "youtube") -> list[dict]:
    """Every currently-parked condition, for diagnostics and the API.

    Reads the PERSISTED rows, so a caller that renders this after a restart
    sees the same thing a live process does. The human phrase is derived at
    read time from the stored code (never stored), which is why this returns
    codes and lets the caller render.
    """
    try:
        rows = query(
            "SELECT channel_norm, tab, outcome_code, first_seen, last_seen, skipped "
            "FROM youtube_channel_outcomes "
            "WHERE platform=? AND released_at IS NULL ORDER BY channel_norm, tab",
            (platform,),
        )
    except sqlite3.Error:
        return []
    return [
        {
            "channel": str(r["channel_norm"]),
            "tab": str(r["tab"]),
            "outcome_code": str(r["outcome_code"]),
            "first_seen": str(r["first_seen"]),
            "last_seen": str(r["last_seen"]),
            # Defensive, and deliberately so: a bare int() here raises on a
            # non-numeric cell, and that raise escapes the sqlite3.Error guard
            # above, so ONE corrupt counter would fail the WHOLE read and hide
            # every genuinely parked channel behind it. A counter that will not
            # convert is 0 - "no skip was ever counted" - and costs the caller
            # one number instead of the list. (The column is
            # INTEGER NOT NULL DEFAULT 0, so this only ever fires on a
            # corrupted or hand-edited row; it is here because the failure mode
            # it prevents is the worst kind: a silent, wrong, total absence.)
            "skipped": _skipped_count(r["skipped"]),
        }
        for r in rows
    ]


def mark_video_transcript_kind(platform: str, video_id: str, kind: str) -> None:
    """Persist a terminal transcript verdict on the video row.

    'music' — VAD found (almost) no speech in the captionless-YouTube ASR
    run (instrumental video): the job resolved done without running the
    model and the scheduler never re-enqueues. 'blocked' — the audio can
    never be downloaded (DRM / age-gated / deleted / private): the job
    failed with the real reason and the scheduler never re-enqueues.
    No row (platform+video_id absent) writes nothing."""
    execute(
        "UPDATE videos SET transcript_kind = ? WHERE platform = ? AND video_id = ?",
        (kind, platform, video_id),
    )


def video_transcript_kind(platform: str, video_id: str) -> Optional[str]:
    """Stored terminal transcript verdict ('music' | 'blocked') or None."""
    row = query(
        "SELECT transcript_kind FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    return row[0]["transcript_kind"] if row else None


# CEILING for one FTS merge, in pages (4 KiB each -> 32 MiB). A bare
# `('optimize')` rewrites EVERY segment of the index it is issued on, so its
# cost is the index size: MEASURED 2026-11-10 on the live archive
# (H:/VOD.RIP-data/archive.db, read-only) — transcripts_fts holds 170.7 MB of
# segment blobs and 5.92M docsize rows (63.7 MB), messages_fts holds 374.7 MB
# and 26.10M rows (287.5 MB). One call of the old two-index optimize therefore
# read ~0.9 GB and rewrote the same, on every transcribe job, for a chat index
# that job never wrote. `('merge', N)` is FTS5's incremental form: it merges at
# most N pages and leaves the rest of the index alone, so one call can never
# scan more than this budget no matter how large the index grew.
_FTS_MERGE_PAGE_CEILING = 8192


def optimize_fts(
    tables: tuple[str, ...] = ("transcripts_fts", "messages_fts"),
    *,
    merge_pages: int = _FTS_MERGE_PAGE_CEILING,
) -> None:
    """Merge FTS segments, bounded and only on the indexes the caller wrote.

    `tables` MUST name the index the write was on: the transcribe path passes
    ("transcripts_fts",). Optimizing `messages_fts` (26.1M chat docs) from a
    transcript write was measured at 374.7 MB of segment blobs + 287.5 MB of
    docsize rows per job. Wrapped in try/except per index."""
    budget = max(1, int(merge_pages))
    for fts in tables:
        try:
            execute(
                f"INSERT INTO {fts}({fts}, rank) VALUES('merge', ?)", (budget,),
            )
        except sqlite3.Error:
            logger.warning("fts merge failed for %s", fts)


# --- search ---------------------------------------------------------------

_HITS_PER_VIDEO_CAP = 3  # dedupe ceiling: never let one video flood a result page
# Lifted per-video cap for large-limit "every match" batches: not unlimited —
# a single video's chat can hold 1900+ repeated rows ('cellbit' 3948 hits),
# and the user wants a bounded, varied page, not one video's whole timeline.
# 60 rows per video keeps the top of a 300-row literal page to ~5 videos.
_LITERAL_PER_VIDEO_CAP = 60


def hits_per_video_cap(limit: int) -> int:
    """How many hits of one video a page of `limit` rows may carry.

    A SHARE OF THE PAGE, NOT A CONSTANT (2026-11-15, search audit D2). The cap
    used to be a flat `_HITS_PER_VIDEO_CAP` whenever `limit <= 30`, and 30 is the
    documented client default — so a caller could never see more than three
    mentions of a word in one video even when the index held fifteen. Measured on
    the live archive: two videos with 15 and 9 hits were absent from the page
    entirely and two more were truncated to three, which defeats the counting use
    case `routers/ai.py` already works around by asking for 60.

    Pure and total: one monotone curve from the tight floor to the bounded
    ceiling, so no `limit` value can invert it or reach an unbounded count.
    """
    page = max(1, int(limit))
    return min(_LITERAL_PER_VIDEO_CAP, max(_HITS_PER_VIDEO_CAP, page // 4))


_PHRASE_BOOST = 1.5      # exact-phrase matches get +50% before the cross-table merge
# All-query-tokens-present (any order/position) matches rank between exact
# phrase (1.5) and the tier-0 OR noise floor (1.0). This is FTS5's implicit
# multi-word AND semantics: a row that contains every word the user typed is
# a real match; a row with only one word is partial.
_AND_BOOST = 1.25
# Cross-segment phrase span pass: capped at 8 query tokens. The split loop
# is O(tokens^2) per adjacent segment pair and the LIKE prefilter carries
# one clause per long-token variant, so a long sentence would hang the
# search for nothing — a >8-token "phrase" is not something a user searches
# for, and FTS5 phrases within one segment already cover those cases.
_SPAN_MAX_TOKENS = 8
# Ceiling on how many candidate rows the cross-segment span pass may
# materialise. The pass exists to recover a phrase SPLIT across two adjacent
# segments, so its prefilter admits any row holding ANY long query token — a
# sentence of common words therefore matches a huge slice of the corpus and
# the Python split loop pays for all of it.
#
# MEASURED 2026-11-15 on the live 8 270 336-row archive through
# /api/archive/search, one row per point:
#     pool   54 348  ->  210 ms, produced hits   ('virada do segundo tempo')
#     pool  196 822  ->  8.47 s tottime, 71.8 s cumulative, ZERO hits
# The loop measures ~43 µs per candidate, so 60 000 bounds the pass at ~2.6 s
# worst case — the ceiling sits ABOVE the measured cheap case (so the feature
# keeps its recall) and well BELOW the measured pathological one (where the
# pass cannot pay for itself).
_SPAN_MAX_POOL = 60000
# Expansion work bound: _expand_query flattens every query token's fuzzy
# candidates. Beyond ~64 tokens the tier pattern would be capped out anyway
# (_MAX_EXPANDED_TERMS), so stop scanning the vocab for the rest — the
# exact-token fallback still covers them, and the work is bounded.
# How many query tokens get a FUZZY/prefix expansion. Every expanded token costs
# a vocab scan plus a Damerau pass over its candidates, so a pasted sentence paid
# `tokens x 1.1 s` - MEASURED 2026-11-11 with a 40-token sentence: 89.6 s inside
# `search()` (44.2 s in `_fuzzy_pattern`/`_expand_query`, 525 153 `_damerau_levenshtein`
# calls, 41 s of MATCH passes), while the route abandoned the request at 30 s and
# the thread kept burning. Expansion is a RECALL widening, so the tokens that
# deserve it are the SELECTIVE ones: the rarest by merged corpus frequency, not
# the first by position. Every other token still searches literally at distance 0.
_QUERY_TOKENS_EXPAND_CAP = 6
# Terms inside ONE tier's OR pattern (see `_fuzzy_pattern`).
_MAX_TIER_TERMS = 16
# Wall-clock budget for the PASSES of one lexical search (tier MATCH, AND pass,
# phrase pass, span pass, title pass). Not a throttle on the work itself: past
# the budget the remaining passes cannot finish inside the request, so the search
# returns the page it already has instead of burning a thread for 30-90 s.
# MEASURED 2026-11-11: a 237-char sentence in `mode=broad` cost 89.6 s in-process
# (the route abandoned at 30 s and answered 200 with 0 hits, the thread kept
# running), 12.9 s after the fold/raw expansion cuts; the UI only ever sends
# `mode=exact` (ArchiveSearchPopup), so this budget protects the endpoint's own
# contract, not a user keystroke.
_SEARCH_WORK_BUDGET_S = 6.0
# Title pass token cap: _titles_search iterates every query token against
# every video's title tokens, so an unbounded query is O(q_tokens × videos ×
# title_tokens) — a 2000-token query took ~4 minutes on the real archive.
# Realistic title queries are 1-4 words; the score denominator stays the
# FULL token count, so a title matching only the first few of a huge query
# keeps ranking as noise.
_TITLES_MAX_TOKENS = 16
# Repetitive-row downweight: rows that repeat the same 1-2 tokens 4+ times
# ('CELLBIT CELLBIT CELLBIT CELLBIT', 'LO CELLBIT LO CELLBIT') are hype/
# autocaption spam, not signal — they dominated single-token result pages
# (score 1.5, partial=False, first page) because the exact-phrase tier
# ranks every row carrying the word identically. 1.5 → 0.3 sinks them below
# every real phrase hit while keeping them findable. Rows with ≥3 distinct
# tokens (real sentences) are untouched.
_SPAM_DOWNWEIGHT = 0.2
_SPAM_MIN_TOKENS = 4
_SPAM_MAX_UNIQUE_TOKENS = 2
# Grammatical filler words (pt-BR + EN), pre-folded to the lowercase,
# accent-stripped shape `_fold_tokens` produces. They are in half the catalog,
# so a title that carries ONLY them is not evidence of a match: 'dai a cesar o
# que é de cesaras' surfaced 403 unrelated titles at score 1/4 (they all
# contain 'que'), occupying ranks 11-60 of the real archive's result page.
# Used by the title-coverage score only — never by the content tiers, phrase
# or AND patterns, which must keep every word the user typed.
_STOPWORDS = frozenset({
    # pt-BR articles, contractions, prepositions, pronouns, copula. The
    # 1-2 char entries are unreachable through the title pass (it filters
    # tokens to len>=3 before this set is consulted) but are kept: the
    # _token_expansions seed gate and any future caller consult the set
    # directly, and 'a'/'o'/'e'/'de'... are exactly as filler as their
    # longer siblings.
    "a", "o", "e", "de", "da", "do", "das", "dos", "no", "na", "nos", "vos",
    "em", "um", "uma", "que", "se", "nao", "ser", "sua", "seu",
    "minha", "meu", "pra", "pro", "por", "com", "sem", "para", "muito",
    "mais", "menos", "isso", "isto", "aquilo", "esse", "essa", "este",
    "esta", "eu", "foi", "ja", "me", "te", "as", "os", "aos", "ao",
    "voce", "quem", "onde", "como", "mim",
    # EN high-frequency function words (mixed-language channels are
    # common). 'sim' and 'for' are deliberately NOT here: 'sim' is a real
    # content word in game chat ("sim!" / SIM racing) and 'for' is a
    # homograph of Portuguese 'for' (subjunctive of ser) — a channel
    # searching either must keep full coverage.
    "the", "and", "with", "that", "this", "you", "are", "was", "not",
})


def _span_query_has_signal(
    tokens: list[str],
    frequencies: dict[str, int],
    variants: dict[str, list[str]],
    exact_tokens: set[str] | None = None,
) -> bool:
    """Avoid a full transcript scan when a split phrase cannot match.

    Exact vocabulary terms or a real fuzzy variant keep the cross-segment
    recall pass enabled. An absent short token or an isolated typo has no
    plausible split match and should not scan every transcript row.
    """
    exact_tokens = exact_tokens or set()
    for token in tokens:
        if frequencies.get(token, 0) > 0 or token in exact_tokens:
            continue
        if len(token) >= 4 and any(term != token for term in variants.get(token, ())):
            continue
        return False
    return True


def _spam_penalty(text: str) -> float:
    """1.0 for real content, _SPAM_DOWNWEIGHT for repeated-token spam."""
    toks = re.findall(r"[^\W_]+", str(text or "").casefold())
    if len(toks) < _SPAM_MIN_TOKENS or len(set(toks)) > _SPAM_MAX_UNIQUE_TOKENS:
        return 1.0
    return _SPAM_DOWNWEIGHT


# Cached coverage snapshot: the search box may ask once per page load, and the
# numbers move over hours, not seconds.
_coverage_cache: dict[str, tuple[float, dict]] = {}


def transcript_coverage(ttl_s: float = 60.0) -> dict:
    """How much of the archive the transcript index can actually answer for.

    A search answers with full confidence about the part of the archive it can
    see. Measured 2026-10-24: 5,714 of 18,978 videos had a transcript (30.1 %),
    with Twitch at 2.3 % and Kick at 1.3 % - so a transcript search was, in
    practice, a YouTube search. Returning the number lets the UI say what it
    did not look at instead of implying the whole archive was covered.
    """
    now = time.monotonic()
    cached = _coverage_cache.get("v")
    if cached is not None and now - cached[0] < ttl_s:
        return dict(cached[1])
    try:
        rows = query(
            """
            SELECT v.platform,
                   COUNT(*) AS videos,
                   SUM(CASE WHEN EXISTS (
                           SELECT 1 FROM transcripts t WHERE t.video_id = v.video_id
                       ) THEN 1 ELSE 0 END) AS with_transcript
            FROM videos v
            GROUP BY v.platform
            """
        )
    except sqlite3.Error:
        return {}
    by_platform = {
        str(r["platform"]): {
            "videos": int(r["videos"] or 0),
            "with_transcript": int(r["with_transcript"] or 0),
        }
        for r in rows
    }
    data = {
        "videos": sum(p["videos"] for p in by_platform.values()),
        "with_transcript": sum(p["with_transcript"] for p in by_platform.values()),
        "by_platform": by_platform,
    }
    _coverage_cache["v"] = (now, data)
    return dict(data)


def _emit_search_batch(
    on_batch: Optional[Callable[[str, list[dict]], None]],
    kind: str,
    rows: Iterable[dict],
) -> None:
    """Publish one pass' rows to the NDJSON stream, without search-private keys."""
    if on_batch is None:
        return
    on_batch(kind, [
        {k: v for k, v in r.items() if not k.startswith("_")} for r in rows
    ])


def search(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    kind: Optional[str] = None,
    source: str = "both",
    video_id: Optional[str] = None,
    lang: Optional[str] = None,
    limit: int = 20,
    semantic: bool = False,
    mode: str = "broad",
    _channel_hint_out: Optional[list] = None,
    username: Optional[str] = None,
    _semantic_out: Optional[dict] = None,
    deadline: Optional[float] = None,
    on_batch: Optional[Callable[[str, list[dict]], None]] = None,
) -> list[dict]:
    """BM25 across transcripts + messages, memoised on the exact arguments.

    The search itself is a pure function of its arguments and the archive
    contents, so an identical call inside _SEARCH_CACHE_TTL_S returns the
    previous hit list without re-running any pass. Correctness comes from the
    generation counter execute() bumps on every content write (see
    _SEARCH_CACHE_TTL_S above): any transcript/chat/title change retires the
    entry, so a stale list is never served.

    The caller gets a fresh list object every time (the cached dicts are
    shared and treated as read-only), and the channel-hint out-param is
    replayed from the cache on a hit so the response shape is identical
    either way. Semantics, ordering and mode handling all live in
    _search_uncached below.
    A semantic call is also never a silent degradation: `_semantic_out`
    (an out-param like _channel_hint_out) receives `served` plus a
    SEMANTIC_* `reason` when the concept pass could not run, so the route
    can answer with a distinct status instead of a lexical hit list.

    Semantic (embedding) searches ARE memoised, on the SNAPSHOT plus the model
    fingerprint (`_embed_matrix_key`) rather than on the content generation
    alone. That identity is what the old bypass was protecting: a re-embed
    changes the fingerprint and retires the entry by itself, and a vector the
    queue just wrote cannot be scored until a new pair is saved, so it cannot
    change this hit list. MEASURED 2026-11-16: three identical
    `mode=semantic` requests bought the same answer three times — 15.45 s /
    1.08 s / 1.80 s and 406 MB of disk reads — because the bypass sent every
    one of them to `_search_uncached`.
    """
    search_tables = _search_tables_for_source(source)
    gen = _search_gen_now(search_tables)
    # A semantic hit list depends on the vector space AND the snapshot the
    # matrix was loaded from; both are in `_embed_matrix_key`. An unkeyable
    # call runs uncached rather than landing under a None that another
    # unkeyable call would collide with.
    semantic_id = None
    if semantic or mode == "semantic":
        try:
            semantic_id = _embed_matrix_key(int(query(
                "SELECT COALESCE(MAX(transcript_id), 0) AS mx FROM transcript_embeddings"
            )[0]["mx"]))
        except Exception:  # noqa: BLE001 - cannot key it, so do not memoise it
            logger.debug("archive_db: semantic cache identity unavailable", exc_info=True)
    sem_box = _semantic_out
    if (semantic or mode == "semantic") and sem_box is None:
        sem_box = {}
    # _channel_hint_out is part of the KEY, not just replayed: passing the box
    # turns on the implicit channel-scope pass, which strips the slug token
    # from q and filters by channel — a different result set, not a different
    # report of the same one. Omitting it would let a hint=True search poison
    # the hint=False (UI-dismissed) one.
    key = (
        str(_db_path()), gen, q, platform, channel, date_from, date_to, kind,
        source, video_id, lang, limit, semantic, mode, username,
        _channel_hint_out is not None, semantic_id,
    )
    now = time.monotonic()
    with _search_cache_lock:
        hit = _search_cache.get(key)
        if hit is not None and now - hit[0] < _SEARCH_CACHE_TTL_S:
            if _channel_hint_out is not None and hit[2] is not None:
                _channel_hint_out.append(hit[2])
            # The semantic verdict is part of the ANSWER, not just telemetry:
            # the route answers a distinct status from it, so a hit replays it.
            if _semantic_out is not None and hit[4] is not None:
                _semantic_out.update(hit[4])
            _emit_search_batch(on_batch, "final", hit[1])
            return list(hit[1])
    hits = _search_uncached(
        q,
        platform=platform,
        channel=channel,
        date_from=date_from,
        date_to=date_to,
        kind=kind,
        source=source,
        video_id=video_id,
        lang=lang,
        limit=limit,
        semantic=semantic,
        mode=mode,
        _channel_hint_out=_channel_hint_out,
        username=username,
        _semantic_out=sem_box,
        deadline=time.monotonic() + _SEARCH_WORK_BUDGET_S,
        on_batch=on_batch,
    )
    hint = _channel_hint_out[0] if _channel_hint_out else None
    memoise = len(hits) <= _SEARCH_CACHE_MAX_HITS
    if (semantic or mode == "semantic") and semantic_id is None:
        memoise = False  # unkeyable: never land under a key another call could collide with
    if memoise:
        with _search_cache_lock:
            # Publish only if no content write landed while the search ran -
            # gen is the same counter execute() bumps, so a mismatch means
            # these hits are already stale and must not be memoised.
            # `_search_gen_now_locked`: this thread already holds the lock, so the
            # acquiring variant would deadlock on it (see its docstring).
            if _search_gen_now_locked(search_tables) == gen:
                if len(_search_cache) >= _SEARCH_CACHE_MAX:
                    # FIFO eviction: dicts keep insertion order, and a cache
                    # hit does not refresh it (a refresh would let a hot
                    # entry pin the whole budget).
                    _search_cache.pop(next(iter(_search_cache)), None)
                _search_cache[key] = (
                    time.monotonic(), hits, hint, search_tables,
                    dict(sem_box) if sem_box is not None else None,
                )
    return list(hits)


def _search_uncached(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    kind: Optional[str] = None,
    source: str = "both",
    video_id: Optional[str] = None,
    lang: Optional[str] = None,
    limit: int = 20,
    semantic: bool = False,
    mode: str = "broad",
    _channel_hint_out: Optional[list] = None,
    username: Optional[str] = None,
    _semantic_out: Optional[dict] = None,
    deadline: Optional[float] = None,
    on_batch: Optional[Callable[[str, list[dict]], None]] = None,
) -> list[dict]:
    """BM25 across transcripts + messages. Returns unified hits ordered by
    relevance: complete matches lead (exact phrase, then all-words), partial
    (subset-of-tokens) hits follow — each group by score desc, the owning
    video's started_at desc as the within-score tiebreak and NULL dates (no
    videos row) last; each hit carries enough to seek: platform, video_id,
    offset_sec, plus the owning video's channel/title/started_at (date),
    video_kind and lang (transcripts: transcripts.lang; messages: None).

    Merge semantics: each table is fetched ~3x limit (no per-table cap below
    that), scores are normalized per table (divided by the batch max, so the
    best hit of a table scores 1.0 — BM25 scales are not comparable across
    tables), and hits are deduped by (platform, video_id) with a ~3-hit cap
    per video — lifted for large limits (literal "every match" mode), so a
    targeted word surfaces every mention instead of one video's top 3. When
    the raw query as a quoted FTS5 phrase MATCHes, those
    hits get a +50% score boost before the cross-table merge (phrase pass
    runs first, then the fuzzy OR pass, unioned by rowid — phrase wins).

    Query understanding: when no explicit channel is given and the query's
    FIRST token case-insensitively matches a known videos.channel slug, the
    channel filter is applied implicitly. For ≥2-token queries the slug
    token is stripped from the query; a single-token query keeps its token
    (a bare channel search scopes to the channel while still matching the
    name inside its content — 'gaveta' no longer means 'drawer' archive-
    wide). The whole pass only runs when a _channel_hint_out list is passed
    (None = feature off, e.g. a UI that dismissed the hint); the matched
    slug (as stored in the DB) is appended to the box and the search router
    surfaces it as channel_hint.

    Filters: platform exact; channel exact or comma-separated slug list
    ("a,b" → IN clause, empty segments dropped, case-insensitive); kind is a
    comma-separated list ("vod,clip" → IN clause, unknown values dropped);
    date_from/date_to are inclusive YYYY-MM-DD bounds on the video's
    started_at date part; source narrows to one content kind ("chat" →
    messages only, "transcript" → transcripts only, "both" default);
    video_id scopes to a single archived video; lang filters transcripts
    only ('pt'/'es' → lang IS NULL OR LIKE '<lang>%' — untagged whisper rows
    are PT-family content; 'en' → lang = 'en'; other values ignored). The
    videos join is
    LEFT so rows whose video was never indexed still surface when no
    video-backed filter is active.

    username narrows to chat rows from one or more authors — comma-separated
    ("a,b" → OR set, '@' stripped per token, empty segments dropped).
    Case-insensitive exact match on the @-stripped username OR the resolved
    display name (YouTube rows store the @handle; Twitch/Kick store the
    displayed name, so "scriptingkata" finds both '@Scriptingkata' and the
    resolved display name). Setting it implies source='chat' — transcript/
    title rows have no author. With an empty q it becomes a pure author
    history: every message from those authors, newest video first, no
    per-video cap (the FTS passes never run).

    Query tokens are fuzzy-expanded from the FTS5 vocab (exact + close
    Levenshtein matches, length-filtered, capped per token and in total);
    the expansion falls back to the exact tokens when the vocab is
    unavailable or the query is huge. Multi-token queries additionally
    apply a relevance floor to partial hits: an OR-only row carrying none
    of the query's rarest (lowest merged-corpus-frequency) tokens is
    single-token noise ('vale' ~3106 rows) and is dropped, so a common
    word can no longer flood the literal-results page; partials carrying
    the rare token ('estranheza') survive as closest matches. Single-token
    queries skip the floor — their phrase pass marks every exact row
    non-partial, preserving the "every mention" literal mode.

    Robustness: the query is sanitized (control chars -> spaces) so NUL can
    never corrupt a MATCH string; every quoted pattern escapes embedded
    quotes and every MATCH pass degrades to the remaining passes instead of
    raising (a query like 'a"b' used to 500). Partial words of >= 4 chars
    ABSENT from the corpus get native FTS5 prefix reach ("estranh" finds
    estranheza rows in chat/transcript content, not just titles); present
    tokens never prefix-flood tier 0 (the 'vale' -> valendo/valeu regression
    guard). The cross-segment span pass is capped at _SPAN_MAX_TOKENS and
    expands variants with ONE vocab/bigram load, so long queries return
    promptly instead of hanging the request path."""
    mode = (mode or "broad").strip().lower()
    if mode not in ("exact", "broad", "semantic"):
        mode = "broad"
    if mode == "semantic" or semantic:
        semantic = True
        mode = "broad"
    if not q.strip() and not (username or "").strip():
        return []
    # Control characters (NUL and friends) can never appear in indexed
    # tokens but corrupt FTS5 MATCH strings — sqlite truncates the query at
    # the NUL, leaving an unterminated quote that raises OperationalError
    # (a 500). Replace them with spaces; tabs/newlines stay separators.
    q = "".join(c if ord(c) >= 32 or c in "\t\n\r" else " " for c in q)
    raw_q = q.strip()
    kinds_raw = [k.strip().lower() for k in (kind or "").split(",") if k.strip()]
    want_yt_video = "video" in kinds_raw
    kinds = [k for k in kinds_raw if k in KINDS]
    platforms = (
        [p for p in (p.strip().lower() for p in platform.split(",")) if p in PLATFORMS]
        if platform
        else []
    )
    if not raw_q:
        # Chat-author-only mode: every message from the chosen author(s),
        # newest video first then newest message — no text matching, no
        # per-video cap (the point is the author's whole history).
        author_rows = _attach_platforms(_username_only_search(
            fetch=max(int(limit) * 3, 3),
            platforms=platforms, video_id=video_id, channel=channel,
            kinds=kinds, date_from=date_from, date_to=date_to,
            username=username, want_yt_video=want_yt_video,
        )[:int(limit)])
        _emit_search_batch(on_batch, "chat", author_rows)
        return author_rows
    if channel is None and _channel_hint_out is not None:
        hint = _channel_hint_for(raw_q)
        if hint is not None:
            channel = hint
            q = " ".join(q.split()[1:]) or q
            # raw_q MUST follow the strip. Measured 2026-11-14: it did not, and
            # every derived value below (`q_tokens_all`, `phrase_pattern`, the
            # span tokens) was built from the UNSTRIPPED query, so a hinted
            # search ("titiltei zebra") looked for the literal phrase "titiltei
            # zebra" in message text — guaranteed empty — losing the phrase and
            # AND boosts and paying a useless transcript span scan.
            raw_q = q.strip()
            _channel_hint_out.append(hint)
    if username:
        # Chat-only: transcripts/title rows have no author.
        source = "chat"
    # Multi-select source: comma-joined subset ("video,transcript") maps to
    # the tables that stay in the loop; "both" (or empty) = everything.
    wanted = {s.strip() for s in source.split(",") if s.strip()} or {"both"}
    if "both" in wanted:
        wanted = {"chat", "transcript", "video"}
    loops = []
    if "transcript" in wanted:
        loops.append(("transcript", "transcripts_fts", "transcripts", "t.start_sec", "t.lang"))
    if "chat" in wanted:
        loops.append(("message", "messages_fts", "messages", "t.offset_sec", "NULL"))
    # All-tokens AND pattern: FTS5's implicit multi-word semantics. Quoted
    # tokens joined with AND match rows containing EVERY query word (any
    # order/position). 1-2 char tokens ("da") are OR-noise and phrase-only
    # (mirrors the fuzzy expansion filter) — dropping them here means
    # "vale estranheza" still finds rows that say "vale da estranheza".
    q_tokens_all = re.findall(r"[^\W_]+", raw_q.casefold())
    q_tokens = [t for t in q_tokens_all if len(t) >= 3]
    # Multi-token relevance floor: an OR-only (partial) row is only useful
    # if it carries a DISCRIMINATIVE query token — one of the rarest in the
    # merged corpus. Rows matching only common tokens ('vale' 3106 rows)
    # are the recall noise that flooded literal-results pages.
    # A token ABSENT from the vocab snapshot (freq 0 — rare words, typos,
    # accented spellings the diacritic-stripped fts5vocab keys by) is the
    # rarest possible signal, and its rows ARE reachable through the fuzzy
    # tiers ('estranheza' → 'estranha' tier 2) — so absent tokens join the
    # keep set together with their vocabulary expansions, instead of
    # letting a common sibling token define the floor ('vale da
    # estranheza' on a corpus lacking 'estranheza' used to keep 'VALE VALE'
    # rows and drop every genuine 'estranha' match — inverted floor).
    # Single-token queries skip the floor.
    exact_mode = mode == "exact"
    # q_freq feeds, in BROAD mode: the q_keep relevance floor, the tiered
    # _fuzzy_pattern tiers and the transcript span signal gate; in BOTH
    # modes it feeds the _titles_search substring gate (_PREFIX_GATE_FREQ)
    # and the transcript span signal gate. In EXACT mode the OR pattern is
    # empty (no q_keep floor, no fuzzy tiers), so the q_freq consumers are
    # the title pass (video in scope), the transcript span gate, and the
    # exact POST-filter below — which disables its own substring branch
    # wholesale when q_freq is empty (unknown frequency must never read as
    # absent/rare; gate F-qfreq). exact + chat-only therefore has NO
    # consumer needing the walk, and _load_vocab is dominated by COUNT(*)
    # probes on 3M/8.4M-row tables, so skip it there (F5.2).
    q_freq: dict[str, int] = {}
    if not exact_mode or "video" in wanted or "transcript" in wanted:
        for vocab in (_load_vocab(t[2]) for t in loops):
            if not vocab:
                continue
            for bucket in vocab.values():
                for term, n in bucket:
                    q_freq[term] = q_freq.get(term, 0) + n
    q_keep_tokens: set[str] = set()
    if len(q_tokens) >= 2:
        q_absent = [t for t in q_tokens if q_freq.get(t, 0) == 0]
        q_present = {t: q_freq[t] for t in q_tokens if q_freq.get(t, 0) > 0}
        if q_absent:
            # Absent tokens (freq 0) are the rarest signal; their rows only
            # surface through fuzzy expansions, so they (and their variants,
            # added below) define the floor. Present tokens below the
            # chat-spam gate are genuinely discriminative too and survive
            # alongside ('estranheza fantasma' must keep estranheza rows);
            # common present tokens ('vale' ~3106) stay out or the floor
            # loses its bite on corpora where the rare word is the absent one.
            q_keep_tokens = set(q_absent) | {
                t for t, n in q_present.items() if n <= _SUPPRESS_DIST1_FREQ
            }
        elif q_present:
            q_keep_tokens = {t for t, n in q_present.items() if n == min(q_present.values())}
    pattern = None
    if not exact_mode:
        # Tiered OR pattern (exact/fuzzy expansions + native prefix reach for
        # partial words) — see _fuzzy_pattern. Skipped wholesale in EXACT mode:
        # the result is unconditionally discarded below (pattern = {}), so the
        # _expand_query walk (2 COUNT(*) re-checks per table via _load_bigrams /
        # _load_vocab) would be pure waste on the fast path (F5.2). The
        # fallback quotes every raw token (embedded quotes escaped) so a query
        # like 'a"b' can never build a malformed MATCH string — harmless here,
        # since exact mode never uses the OR pattern.
        pattern = _fuzzy_pattern(q, [t[2] for t in loops], q_freq=q_freq)
        if pattern is None:
            pattern = {0: " OR ".join(_fts_phrase(w) for w in q.split() if w) or _fts_phrase(q)}
    phrase_pattern = _fts_phrase(raw_q) if raw_q else None
    and_pattern = " AND ".join(_fts_phrase(t) for t in q_tokens) if len(q_tokens) >= 2 else None
    # Cross-segment phrase matching: multi-word queries whose tokens are
    # split across two ADJACENT transcript segments ("…vale" | "da
    # estranheza…"). FTS5 phrases cannot span rows, so the span pass scans
    # the transcript table directly (see _phrase_span_rows). Capped at
    # _SPAN_MAX_TOKENS — the split loop is O(tokens^2) per adjacent pair,
    # so an unbounded sentence would hang the search (and a >8-token
    # "phrase" never meaningfully spans two segments).
    span_tokens = q_tokens_all
    span_variants: dict[str, list[str]] = {}
    span_exact_tokens: set[str] = set()
    if len(span_tokens) >= 2 and len(span_tokens) <= _SPAN_MAX_TOKENS:
        # The span pass's LIKE prefilter (see _phrase_span_rows) gates on
        # the literal long tokens, so a segment holding a dist-1 ASR
        # variant ("da estranhesa") would be filtered out before the
        # _tok_eq span match could see it. Expand each long token once and
        # pass the variant map down so the prefilter admits ASR variants
        # too. ONE vocab/bigram load for the whole query: the previous
        # per-token _expand_query calls re-paid the bigram row-count
        # re-checks (2 COUNT(*) on million-row tables) for every token —
        # an N-token query cost N × ~1s on the real archive.
        #
        # F5.2: the span pass only ever runs over TRANSCRIPT rows (the gate
        # below requires hit_kind=="transcript"), so when transcript is out
        # of scope the variant/bigram expansion is dead — skip it. It is
        # also skipped in EXACT mode: span_variants is zeroed anyway
        # (:3390 below), and _phrase_span_rows ignores variants under
        # exact (tok_match is a literal ==), so the whole _token_expansions
        # walk (2 COUNT(*) re-checks per table) would be pure waste. Only
        # the span_exact_tokens probe survives in exact — it is what keeps
        # split-phrase recall for vocab-absent tokens.
        if "transcript" in wanted and mode != "exact":
            span_tables = [t2[2] for t2 in loops]
            span_vocabs = [v for v in (_load_vocab(t) for t in span_tables) if v is not None]
            span_bigrams = _load_bigrams(span_tables)
            span_variants = {
                t: [t] + [
                    term for term, _ in _token_expansions(t, span_vocabs, span_bigrams, q_freq)
                    if term != t
                ]
                for t in span_tokens
                if len(t) >= 4
            }
            # Floor coverage for vocab-absent tokens: their rows only surface
            # through fuzzy expansions ('estranheza' → 'estranha'), so the
            # keep set must admit those variants — otherwise the floor drops
            # exactly the typo/ASR matches the tiers were built to find.
            if q_keep_tokens:
                missing = [t for t in q_keep_tokens if q_freq.get(t, 0) == 0]
                for t in missing:
                    for term, _ in _token_expansions(t, span_vocabs, span_bigrams, q_freq):
                        q_keep_tokens.add(term)
        # The vocabulary may intentionally be stale while a rebuild runs.
        # Probe all unresolved exact terms in one fts5vocab query so newly
        # ingested rows still keep split-phrase recall without token-by-token
        # FTS work or a full scan for isolated typos. Needed for the
        # transcript span gate in BOTH modes; in exact mode span_variants is
        # empty so every freq-0 token is probed — correct for the
        # split-phrase gate.
        if "transcript" in wanted:
            unresolved = [
                token
                for token in span_tokens
                if q_freq.get(token, 0) == 0
                and not any(term != token for term in span_variants.get(token, ()))
            ]
            if unresolved:
                try:
                    placeholders = ", ".join("?" for _ in unresolved)
                    span_exact_tokens = {
                        str(row["term"])
                        for row in query(
                            f"SELECT term FROM transcripts_vocab WHERE term IN ({placeholders})",
                            tuple(unresolved),
                        )
                    }
                except sqlite3.Error:
                    logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    # The floor compares TOKENS, so both sides must live in the same spelling
    # space. The FTS5 index folds diacritics ('cesar' matches 'César', and
    # 'transcricao' matches 'transcrição' — unicode61 strips marks into the
    # BASE letter, ç→c) while the raw row text does not: folding only one
    # side made 60 of the archive's 61 real 'cesar' transcript segments
    # vanish from 'dai a cesar o que é de cesaras' — they spelled 'César'
    # and carried no ASCII 'cesar' token. Raw spellings are KEPT alongside
    # the folded ones (scripts the fold cannot touch must still compare
    # equal to themselves), so the floor can only ever get more permissive
    # here. This is deliberately NOT the phonetic _ACCENT_FOLD (ç→s): the
    # floor asks what the index matched, not what the word sounds like.
    q_keep_tokens |= {_strip_diacritics(t) for t in q_keep_tokens}
    if mode == "exact":
        pattern = {}
        and_pattern = None
        span_variants = {}
    # 3x THE PAGE, BUT NEVER UNBOUNDED. `limit` is `le=1000` at the route, so a
    # single request could ask EVERY one of the 8-10 passes (two tables x distance
    # tiers + and/phrase/span/title) for 3 000 rows each -- measured 2026-11-15
    # (search audit F2) as 30 000 rows of bm25 + sort for one page. The route
    # comment records the same shape at 100 000/300 000, lowered to 1 000 and
    # still 3x. A page larger than this cap is served by the merge that follows,
    # so the cap changes COST, not the answer for any realistic page.
    fetch = min(max(int(limit) * 3, 3), _MAX_FETCH_PER_PASS)
    merged: list[dict] = []
    for tbl_idx, (hit_kind, fts, src, offcol, langcol) in enumerate(loops):
        base = dict(
            hit_kind=hit_kind, fts=fts, src=src, offcol=offcol, langcol=langcol,
            platforms=platforms, video_id=video_id, channel=channel, kinds=kinds,
            date_from=date_from, date_to=date_to, lang=lang,
            username=username, want_yt_video=want_yt_video,
        )
        # Distance tiers: one MATCH pass per tier, unioned by rowid (lowest
        # tier wins). Scores are discounted by 0.5^tier so cross-table merges
        # prefer the intended matches over rare expansion noise.
        by_row: dict[int, dict] = {}
        for dist, tier_pat in pattern.items():
            if deadline is not None and time.monotonic() > deadline:
                logger.info(
                    "search: work budget exhausted before tier %s (%d candidate rows kept)",
                    dist, len(by_row),
                )
                break
            try:
                tier_rows = _table_search(tier_pat, fetch, **base)
            except sqlite3.Error:
                # Pattern not parseable even quoted (defense in depth — the
                # builders escape quotes, but a pathological token can slip
                # through); skip the tier instead of failing the search.
                tier_rows = []
            for r in tier_rows:
                r["_tier"] = dist
                by_row.setdefault(r["_rowid"], r)
        rows = list(by_row.values())
        # When the fallback exact pattern IS the quoted phrase (single-token
        # queries with no fuzzy expansions, e.g. "o"), the phrase pass would
        # re-run the IDENTICAL MATCH over the same rows — mark the tier-0
        # rows as phrase instead. Same rowids, same +50% boost, one full
        # bm25 pass saved (~700ms on a common word). Only fires for
        # single-token queries (multi-token OR patterns never equal the
        # quoted full phrase), so and_rows are always empty here and the
        # overwrite order below is unchanged.
        phrase_is_tier0 = (
            phrase_pattern is not None
            and len(pattern) == 1
            and next(iter(pattern.values())) == phrase_pattern
        )
        if phrase_is_tier0:
            for r in rows:
                r["_phrase"] = True
                r.pop("_tier", None)  # tier rows carry _tier; phrase rows never do
        and_rows: dict[int, dict] = {}
        if and_pattern:
            try:
                for r in _table_search(and_pattern, fetch, **base):
                    r["_and"] = True  # all query tokens present: +25% before merging
                    and_rows[r["_rowid"]] = r
            except sqlite3.Error:
                and_rows = {}  # pattern not parseable — degrade to phrase/fuzzy
        phrase_rows: dict[int, dict] = {}
        if phrase_pattern and not phrase_is_tier0:
            try:
                for r in _table_search(phrase_pattern, fetch, **base):
                    r["_phrase"] = True  # exact-phrase hit: +50% before merging
                    phrase_rows[r["_rowid"]] = r
            except sqlite3.Error:
                phrase_rows = {}  # phrase not parseable — degrade to fuzzy-only
        # Union by rowid; a phrase-marked row replaces its fuzzy twin, and
        # an AND-marked row replaces its OR-only twin (a row matching every
        # query word is a stronger signal than a single-word fuzzy hit).
        by_row: dict[int, dict] = {}
        for r in rows:
            by_row[r["_rowid"]] = r
        for rid, r in and_rows.items():
            by_row[rid] = r
        for rid, r in phrase_rows.items():
            by_row[rid] = r
        table_rows = list(by_row.values())
        # Span pass: the exact phrase split across two adjacent segments.
        # Row scores are re-based to the batch max so they normalize to 1.0
        # and receive the same +50% phrase boost as within-row hits.
        # Skipped when the within-segment phrase pass already matched: the
        # span scan is a full-table LIKE pass (~1-4s on 1.8M rows) that
        # only ADDS split-case recall — when the exact phrase exists in
        # single segments the user already has real hits, so the scan is
        # pure redundant cost ('vale da estranheza' was 15s → ~5s).
        if (
            hit_kind == "transcript"
            and len(span_tokens) >= 2
            and not phrase_rows
            # Thin-page gate: the pass exists to recover a phrase SPLIT across
            # two segments when nothing else matched it. MEASURED 2026-11-09
            # on the live archive: for six real queries whose within-row
            # passes already filled the page, the scan changed NOT ONE of the
            # top-20 videos and cost 2.4-26.3 s each ('tudo isso muda quando'
            # 29.7 s -> 3.4 s with the scan skipped). A filled page is the
            # signal that the split case is not what the user needs.
            and len(table_rows) < max(3, min(fetch, 30))
            and _span_query_has_signal(span_tokens, q_freq, span_variants, span_exact_tokens)
            # THE WORK BUDGET COVERS THIS PASS TOO. Measured 2026-11-15 (search
            # audit): `deadline` was checked ONLY in the tier loop, so a query
            # that blew the 6 s budget still entered the 2.4-26.3 s span scan.
            # A budget that one pass cannot see is not a budget.
            and not (deadline is not None and time.monotonic() > deadline)
        ):
            try:
                span_rows = _phrase_span_rows(
                    span_tokens, fetch, span_variants=span_variants,
                    platforms=platforms,
                    video_id=video_id, channel=channel, kinds=kinds,
                    date_from=date_from, date_to=date_to, lang=lang,
                    want_yt_video=want_yt_video, exact=(mode == "exact"),
                )
            except sqlite3.Error:
                span_rows = []  # scan failed — degrade to phrase/fuzzy-only
            if span_rows:
                sbase = max((h["score"] for h in table_rows), default=1.0)
                for r in span_rows:
                    r["_phrase"] = True
                    r["score"] = sbase or 1.0
                    r["_raw"] = r["score"]
                    by_row[r["_rowid"]] = r
                table_rows = list(by_row.values())
        if not table_rows:
            continue
        # Phrase and AND rows are coverage-tiered (flat), never normalized:
        # raw BM25 degenerates on small tables (idf ~0 for terms in >half
        # the rows) and a multi-rare-term OR row can out-score a phrase row
        # after max-normalization. OR rows normalize against their own max.
        or_max = max(
            (h["score"] for h in table_rows if not h.get("_phrase") and not h.get("_and")),
            default=0.0,
        )
        pass_start = len(merged)
        for h in table_rows:
            phr = h.pop("_phrase", False)
            andf = h.pop("_and", False)
            if phr:
                h["score"] = _PHRASE_BOOST  # exact phrase: 1.5
            elif andf:
                h["score"] = _AND_BOOST  # every query word present: 1.25
            else:
                if or_max > 0:  # guard div-by-zero: keep raw scores if OR max is 0
                    h["score"] = h["score"] / or_max
                h["score"] = h["score"] * 0.5 ** h.pop("_tier", 0)
                # Multi-token relevance floor: an OR-only row carrying none
                # of the query's rarest tokens is single-token noise — drop
                # it instead of letting a common word flood the results
                # page with "vale"-only mentions.
                if q_keep_tokens:
                    row_toks = set(re.findall(r"[^\W_]+", h["text"].casefold()))
                    row_toks |= {
                        _strip_diacritics(t) for t in row_toks if not t.isascii()
                    }
                    if not row_toks.intersection(q_keep_tokens):
                        continue
            # Repetitive-token rows (hype/autocaption spam) are not
            # signal even when they contain the exact query word — sink
            # them below every real phrase hit.
            h["score"] *= _spam_penalty(h["text"])
            # A multi-word hit that reached only the fuzzy OR tier matched a
            # subset of the query — flag it so UIs can say "closest match".
            h["partial"] = not (phr or andf)
            # Table priority for the merge sort: transcripts (2) above
            # messages (1) above title rows (-1) — the sort is reversed,
            # so the bigger value ranks first.
            h["_tbl"] = 2 - tbl_idx
            merged.append(h)
        _emit_search_batch(on_batch, f"literal:{hit_kind}", merged[pass_start:])
    # Video-title pass: matching titles surface saved-channel uploads that
    # have no transcript/chat yet (the channel index accumulates every
    # upload the panel has ever fetched). Included in "both" (titles are
    # neither chat nor transcript) and alone in "video" (the dedicated
    # title filter). Same normalization rule as the content tables: best
    # title hit scores 1.0.
    if "video" in wanted:
        title_rows = _titles_search(
            q,
            fetch,
            q_freq=q_freq,
            platforms=platforms,
            video_id=video_id,
            channel=channel,
            kinds=kinds,
            date_from=date_from,
            date_to=date_to,
            want_yt_video=want_yt_video,
            exact=(mode == "exact"),
        )
        if title_rows:
            # No ÷tmax normalization: a title matching only a common token
            # of a 4-word query ('quem foi que gritou' → "foi") used to
            # normalize to 1.0 and outrank every genuine partial content
            # hit. Score stays matched/len(content tokens) with partial
            # flagged on FULL query coverage (stopwords included), so a
            # 1.0-and-complete title really carries every typed word and
            # the global merge sorts the rest (a "foi"-only title ranks at
            # 0.25 among the partials).
            merged.extend(title_rows)
            _emit_search_batch(on_batch, "title", title_rows)
    # Dedupe by (platform, video_id), capping ~3 hits per video, then slice.
    # Relevance is the primary order: complete matches (partial False —
    # exact phrase 1.5, then all-words 1.25) lead, partial (subset-of-tokens)
    # hits follow, score desc within each group. The owning video's
    # started_at desc (ISO strings — the same lexicographic order the
    # author-history path sorts by in SQL) is the within-score tiebreak, so
    # a strong hit from an older video outranks a weak hit from a newer one.
    # NULL dates (LEFT JOIN miss — no videos row) sort last so archived
    # content never hides behind orphan rows. Equal scores resolve by table
    # priority (transcripts before messages; title rows carry no table slot
    # and rank behind every content hit), then by raw score — raw BM25
    # is only comparable WITHIN a table, so it must never be the
    # cross-table tie-break.
    # Duplicate/overlapping transcript rows (re-fetched VTTs, whisper split
    # artifacts) collapse BEFORE the cap, so one video's caption dups never
    # eat the page or the per-video slots.
    merged = _collapse_transcript_dupes(merged)
    if mode == "exact":
        # EXACT post-filter: every typed token must be covered somewhere in
        # the hit's folded text+title, not as a single contiguous phrase.
        # Research doc F2: the old filter required `phrase in blob` over a
        # contiguous, token-joined casefold of text+title, so cross-segment
        # phrases and repeated lines ("vale da estranheza" appearing across
        # several captions at different timestamps) were cut — 23 hits vs
        # 25 real lines. Contiguity is a ranking bonus, never an acceptance
        # gate. Keeps `partial=False` on survivors; a query with an extra
        # word still fails because every q_token must be covered.
        # The query tokens are FOLDED here (not search-scope raw casefold):
        # search's q_tokens keeps accents, but the hit text is folded — an
        # un-folded 'flexões'/'póstuma'/'gráficos' would never equal the
        # folded 'flexoes'/'postuma'/'graficos' token (research doc F1).
        # EVERY folded token is required (no len>=3 cut), matching
        # _titles_search's exact branch: the literal-phrase invariant — a
        # query with an extra short/stopword word must not match.
        # NO _TITLES_MAX_TOKENS cut here (gate F-exact-token-truncation):
        # the post-filter runs per merged candidate only, so an uncapped
        # literal phrase stays cheap, and a >16-token query must not
        # silently drop its acceptance criteria past token 16.
        exact_q = _fold_tokens(q)
        # The F5.2 skip leaves q_freq = {} on the exact + chat-only path.
        # Empty dict must NOT read as "every token is absent/rare" — that
        # would open the >=4-char substring branch to common tokens and
        # diverge acceptance from the video/transcript paths (gate
        # F-qfreq). With no vocab loaded, exact acceptance is token
        # equality / _tok_eq only (stricter, consistent).
        q_freq_known = bool(q_freq)
        def _exact_covers(h) -> bool:
            toks = _fold_tokens(f"{h.get('text') or ''} {h.get('title') or ''}")
            if not toks:
                return False
            return all(
                any(
                    tt == qt
                    or (
                        len(qt) >= 4
                        and q_freq_known
                        and q_freq.get(qt, 0) <= _PREFIX_GATE_FREQ
                        and qt in tt
                    )
                    or _tok_eq(tt, qt)
                    for tt in toks
                )
                for qt in exact_q
            )
        merged = [h for h in merged if _exact_covers(h)]
        for h in merged:
            h["partial"] = False
    # The per-video cap exists so a common fuzzy word never lets one video
    # flood the default result page. A caller asking for a big batch (the
    # FE's "infinite literal results" mode sends ~2000) wants every match
    # of a targeted word — the cap lifts but stays bounded so one video's
    # chat can't take the whole page.
    #
    # THE CAP IS A SHARE OF THE PAGE, NOT A CONSTANT (2026-11-15, audit D2).
    # It was a flat 3 whenever `limit <= 30`, and 30 IS the documented client
    # default — so a caller could never see more than three mentions of a word
    # in a video even when the index held fifteen. Measured on the live archive:
    # `6xK0oVBaV0Q` (15 hits) and `S4ZB3xTaFDc` (9) were absent from the page
    # entirely and two more videos were truncated to three, which defeats the
    # counting use case `routers/ai.py` already works around by asking for 60.
    #
    # A quarter of the requested page lets a video lead without owning it: at
    # `limit=10` that is the old tight 3, at 30 it is 7, at 2000 it is the
    # bounded 60. Never below `_HITS_PER_VIDEO_CAP`, never above
    # `_LITERAL_PER_VIDEO_CAP` (10**9 once let one video flood a page).
    cap = hits_per_video_cap(limit)
    per_video: dict[tuple[str, str], int] = {}
    out: list[dict] = []
    for h in sorted(
        merged,
        key=lambda h: (not h["partial"], h["score"], h["date"] is not None, h["date"] or "", h.pop("_tbl", -1), h.pop("_raw", 0.0)),
        reverse=True,
    ):
        key = (h["platform"], h["video_id"])
        if per_video.get(key, 0) >= cap:
            continue
        per_video[key] = per_video.get(key, 0) + 1
        h.pop("_rowid", None)
        out.append(h)
    if semantic and "transcript" in wanted:
        # Concept pass: tiered hybrid merge (exact lexical > semantic >
        # partial lexical). A failure no longer degrades silently: the
        # status out-param carries the reason to the route, which refuses
        # instead of dressing lexical rows as semantic hits.
        sem_status: dict[str, Any] = {"served": False, "reason": SEMANTIC_FAILED}
        try:
            sem = _semantic_search(
                q, fetch, platforms=platforms, video_id=video_id,
                channel=channel, kinds=kinds, date_from=date_from,
                date_to=date_to, lang=lang, want_yt_video=want_yt_video,
                status_out=sem_status,
            )
        except Exception:  # noqa: BLE001 - the concept pass is optional
            logger.debug("archive_db: semantic pass raised", exc_info=True)
            sem = None
        if _semantic_out is not None:
            _semantic_out.update(sem_status)
        if sem:
            out = _merge_semantic_hits(out, sem, limit=int(limit))
            _emit_search_batch(on_batch, "semantic", out)
            return _attach_platforms(out)
    elif semantic and _semantic_out is not None:
        _semantic_out.update(
            served=False, reason=SEMANTIC_NO_TRANSCRIPT_SOURCE, matches=0
        )
    final_rows = _attach_platforms(out[:limit])
    _emit_search_batch(on_batch, "final", final_rows)
    return final_rows


def _fold_tokens(text: str) -> list[str]:
    """Lowercase, accent-folded, non-alphanumeric-split tokens (titles).

    THE SPLIT MUST BE UNICODE-WIDE, not `[^a-z0-9]`. Measured 2026-11-14: with
    the ASCII class, every CJK/emoji-adjacent character was a SEPARATOR, so a
    CJK title folded to `[]` — `_titles_search` returned nothing for a CJK
    query, and `mode=exact`'s post-filter (`toks = _fold_tokens(text+title)`;
    `if not toks: return False`) DISCARDED hits FTS had already matched. The
    archive was silently unsearchable in those paths. `[^\\W_]` keeps every
    script's letters and digits (and drops `_`), which is what the QUERY
    tokenizer at `q_tokens_all` already used — the two disagreed.
    """
    import unicodedata
    folded = "".join(
        c for c in unicodedata.normalize("NFD", str(text or "").lower())
        if unicodedata.category(c) != "Mn"
    )
    return re.findall(r"[^\W_]+", folded)


def _strip_diacritics(text: str) -> str:
    """Case-folded NFD accent-strip: 'Transcrição' → 'transcricao'.

    A Unicode NFKD/NFD fold that drops combining marks — the exact
    equivalent of FTS5's default unicode61 tokenizer, which folds
    diacritics into base letters. Unlike the phonetic _ACCENT_FOLD
    table (where ç→s), ç→c here, because the floor compares against
    what the FTS index actually matched, not against pronunciation."""
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", str(text or "").casefold())
        if unicodedata.category(c) != "Mn"
    )


# Folded title tokens per (platform, video_id), keyed by the videos search
# generation. MEASURED 2026-11-09 on the live archive (20 201 videos): the
# title pass cost 15 823 ms over 18 searches — 880 ms each — because it runs
# `_fold_tokens` (an NFD normalize + regex split per title) over EVERY row on
# EVERY search, default source="both" included. The fold is a pure function of
# (title, original_title), so it is computed once per videos write and reused;
# the SQL filter still runs per call (20k rows through sqlite is ~15 ms, the
# fold was the 880 ms). Keyed on (db path, videos generation) — the generation
# every videos writer bumps, including the bulk channel upsert below.
_TITLES_FOLD_KEY = "videos"
_titles_fold_cache: dict[
    str,
    tuple[
        tuple[str, int],
        dict[tuple[str, str], tuple[tuple[str, str], tuple[str, ...], frozenset[str]]],
        dict[int, tuple[str, ...]],
    ],
] = {}
_titles_fold_lock = threading.Lock()

# The fold map is a pure function of the videos rows, so a cold process can
# LOAD it instead of paying the 8.5 s rebuild (43 623 rows measured on the
# quiet box). One sidecar family, written with the same `_np_save_atomic` used
# by the embedding matrix: hidden db-named `.npy` beside the archive DB, the
# stamp in the name, atomic replace, and superseded stamps pruned after write.
# `last_source` is the observable load/build marker: an acceptance arm reads
# it through `_titles_fold_stats_snapshot()` instead of guessing from timing.
_titles_fold_stats: dict[str, object] = {
    "builds": 0,
    "loads": 0,
    "last_source": "",
    "last_ms": 0.0,
    "last_sidecar": "",
}


def _titles_fold_stats_snapshot() -> dict[str, object]:
    """Copy of the load/build counters under the same lock that guards the map."""
    with _titles_fold_lock:
        return dict(_titles_fold_stats)


def _titles_fold_sidecar(gen: int, rows: int) -> Path:
    """The one sidecar for this (db path, videos generation, row count) stamp."""
    dbp = Path(_db_path())
    return dbp.parent / f".{dbp.name}.titles-fold.{gen}.{rows}.npy"


def _titles_fold_sidecars() -> list[Path]:
    """Every fold sidecar in the DB's directory, for the bounded-family prune."""
    dbp = Path(_db_path())
    return sorted(dbp.parent.glob(f".{dbp.name}.titles-fold.*.npy"))


def _titles_fold_map() -> tuple[
    dict[tuple[str, str], tuple[tuple[str, str], tuple[str, ...], frozenset[str]]],
    dict[int, tuple[str, ...]],
]:
    """(platform, video_id) -> (folded title tokens, the same tokens as a set),
    plus the archive's distinct folded title tokens bucketed by length,
    rebuilt only when the videos content generation moves (or the DB path
    rebinds).

    The per-video set answers the common case (a real word present in the
    title) in O(1) instead of walking every title token through the
    `tt == qt` and `_tok_eq` fallbacks. Both are pure OR-ed predicates, so
    checking membership first returns the same answer — it only skips the
    work.

    The length-bucketed universe is what lets _titles_search invert the fuzzy
    half: `_tok_eq` compares ONE query token with ONE title token and bails on
    a length gap over 1, so the set of title tokens that can satisfy a query
    token depends only on that token — not on which video is being examined.
    Computing it once per query turns the per-video walk (1.63M `_tok_eq`
    calls for an 8-token query on the 20k-title archive, 2.2 s warm,
    measured 2026-11-09) into a per-token pass over ~3 length buckets.
    Built here once per videos generation, then persisted beside the DB so
    the next cold process loads it instead of rebuilding from sqlite."""
    with _titles_fold_lock:
        # The FIRST query in a process runs _init_schema, which legitimately
        # bumps the videos generation. Sample the stamp AFTER that query —
        # sampling before it used to name the sidecar with the pre-init gen
        # while every later search ran on the post-init gen, so the map was
        # rebuilt on the next search even with a fresh sidecar on disk.
        rows = int(query("SELECT COUNT(*) AS n FROM videos")[0]["n"])
        db_key = str(Path(_db_path()).resolve())
        key = (db_key, _search_gen_now(("videos",))[0])
        hit = _titles_fold_cache.get(_TITLES_FOLD_KEY)
        if hit is not None and hit[0] == key:
            return hit[1], hit[2]
        gen = key[1]
        sidecar = _titles_fold_sidecar(gen, rows)
        started = time.perf_counter()
        folded: dict[
            tuple[str, str], tuple[tuple[str, str], tuple[str, ...], frozenset[str]]
        ] = {}
        by_len: dict[int, tuple[str, ...]] = {}
        loaded = False
        if sidecar.exists():
            try:
                import numpy as np

                # numpy pickles object arrays with protocol 2 (16.5 MB
                # here); protocol 5 on the payload bytes is 10.7 MB. Cyclic
                # GC must be off while unpickling 300k short-lived objects:
                # measured 77-237 ms with GC off vs 922-1 534 ms on. The
                # `.npy` wrapper and `_np_save_atomic` stay the one idiom.
                blob = np.load(sidecar).tobytes()
                gc_on = gc.isenabled()
                if gc_on:
                    gc.disable()
                try:
                    payload = pickle.loads(blob)
                    if (
                        isinstance(payload, dict)
                        and payload.get("db") == db_key
                        and payload.get("gen") == gen
                        and payload.get("rows") == rows
                        and len(payload.get("keys") or ()) == rows
                    ):
                        folded = dict(zip(
                            payload["keys"],
                            zip(payload["sigs"], payload["toks"], payload["tsets"]),
                        ))
                        by_len = payload["by_len"]
                        loaded = True
                finally:
                    if gc_on:
                        gc.enable()
            except Exception:  # noqa: BLE001 - a broken sidecar is a cache miss
                logger.debug("archive_db: titles fold sidecar unreadable", exc_info=True)
            if not loaded:
                sidecar.unlink(missing_ok=True)
            else:
                ms = (time.perf_counter() - started) * 1000.0
                _titles_fold_stats["loads"] = int(_titles_fold_stats["loads"]) + 1
                _titles_fold_stats["last_source"] = "load"
                _titles_fold_stats["last_ms"] = ms
                _titles_fold_stats["last_sidecar"] = str(sidecar)
                logger.info(
                    "archive_db: titles fold map LOAD %s in %.1f ms (%d rows)",
                    sidecar.name, ms, rows,
                )
                _titles_fold_cache[_TITLES_FOLD_KEY] = (key, folded, by_len)
                return folded, by_len
        # Reuse the previous fold for every row whose titles did not change.
        # Live capture bumps the videos generation every few seconds, so a
        # full re-fold (500 ms of _fold_tokens over 20k titles, measured) was
        # paid on nearly every search. A rebuild after one captured video is
        # now the 87 ms scan + one fold.
        prev = hit[1] if hit is not None else {}
        folded = {}
        universe: dict[int, set[str]] = {}
        for r in query("SELECT platform, video_id, title, original_title FROM videos"):
            sig = (str(r["title"] or ""), str(r["original_title"] or ""))
            vkey = (r["platform"], r["video_id"])
            old = prev.get(vkey)
            if old is not None and old[0] == sig:
                toks, tset = old[1], old[2]
            else:
                toks = tuple(_fold_tokens(f"{sig[0]} {sig[1]}"))
                tset = frozenset(toks)
            folded[vkey] = (sig, toks, tset)
            for t in toks:
                universe.setdefault(len(t), set()).add(t)
        by_len = {n: tuple(sorted(v)) for n, v in universe.items()}
        try:
            import numpy as np

            pairs = list(folded.items())
            payload = pickle.dumps(
                {
                    "db": db_key, "gen": gen, "rows": rows,
                    "keys": [k for k, _ in pairs],
                    "sigs": [v[0] for _, v in pairs],
                    "toks": [v[1] for _, v in pairs],
                    "tsets": [v[2] for _, v in pairs],
                    "by_len": by_len,
                },
                protocol=pickle.HIGHEST_PROTOCOL,
            )
            _np_save_atomic(sidecar, np.frombuffer(payload, dtype=np.uint8))
            for stale in _titles_fold_sidecars():
                if stale != sidecar:
                    stale.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - disk cache is best-effort; RAM still serves
            logger.debug("archive_db: titles fold sidecar write failed", exc_info=True)
        ms = (time.perf_counter() - started) * 1000.0
        _titles_fold_stats["builds"] = int(_titles_fold_stats["builds"]) + 1
        _titles_fold_stats["last_source"] = "build"
        _titles_fold_stats["last_ms"] = ms
        _titles_fold_stats["last_sidecar"] = str(sidecar)
        logger.info(
            "archive_db: titles fold map BUILD %s in %.1f ms (%d rows)",
            sidecar.name, ms, rows,
        )
        _titles_fold_cache[_TITLES_FOLD_KEY] = (key, folded, by_len)
        return folded, by_len


def _titles_search(
    q: str,
    fetch: int,
    *,
    q_freq: Optional[dict[str, int]] = None,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    want_yt_video: bool = False,
    exact: bool = False,
) -> list[dict]:
    """Video-title match over the videos table (folded-token coverage).

    Titles are short and the videos table is small (hundreds of rows), so a
    pure-Python pass is cheaper than an FTS5 titles index. A query token
    matches when it equals a title token, is an edit-distance-1 ASR variant
    of one (_tok_eq), or is a ≥4-char SUBSTRING of one ("estranh" finds
    "ESTRANHEZA"). Substring reach mirrors the R2 gate in
    _token_expansions: a token PRESENT in the merged corpus is a complete
    word, so its embedded matches ('vale' inside "valendo"/"cavaleiro")
    are recall noise and must not surface — 'vale da estranheza' used to
    pull "CAMPEONATO DO BOGUR VALENDO…" and "…Cavaleiro dos 7 Reinos…".
    Only tokens ABSENT from the corpus or below _PREFIX_GATE_FREQ (partial
    words/mishearings like "estranh") keep the substring reach; equality
    and _tok_eq always match. The reverse substring never matches:
    "cara"/"car" inside a "caralho" query must not pull titles like "Pé na
    porta, I.A. na cara!" — that surfaced partial=False noise at rank 1.0
    above real fuzzy chat hits. Score = fraction of query tokens matched.
    when videos grows past ~10k rows, move to an FTS5
    external-content titles table with a unicode61 tokenizer and reuse the
    tier/merge machinery of the content tables."""
    q_folded = _fold_tokens(q)
    # 1-2 char tokens are substring noise in titles ("da" ⊂ "day", "mudam").
    # The content passes keep them for phrase adjacency; here they only
    # match half the catalog except in EXACT literal-phrase mode, where a
    # title must carry EVERY word the user typed — 'vale o da estranheza'
    # must NOT match "vale da estranheza", so the 1-2 char tokens ('o',
    # 'da') stay in the acceptance set. Fuzzy/scored coverage uses the
    # len>=3 set below.
    if exact:
        # Literal-phrase acceptance iterates EVERY typed token — the fuzzy
        # _TITLES_MAX_TOKENS scoring cap must not silently drop criteria
        # past 16 (gate F-exact-token-truncation; the walk is per video row
        # and the cost is O(tokens x title-tokens) on a small table).
        q_tokens = q_folded
    else:
        q_tokens = [t for t in q_folded if len(t) >= 3][:_TITLES_MAX_TOKENS]
    if not q_tokens:
        return []
    # Title COVERAGE is scored on the content words only. Stopwords are in
    # half the catalog, so a title that carries nothing else proves nothing:
    # 'dai a cesar o que é de cesaras' surfaced 403 unrelated titles at
    # 1/4 each — every one of them matched on 'que' alone — and they filled
    # ranks 11-60 of the page. An all-stopword query falls back to the full
    # token list (nothing would score otherwise), and the `exact` branch
    # below keeps the unfiltered list: a literal title phrase must require
    # every word the user typed.
    q_scored = [t for t in q_tokens if t not in _STOPWORDS] or q_tokens
    freq = q_freq or {}
    sql = ("SELECT platform, video_id, channel, title, original_title, "
           "started_at AS date, kind AS video_kind, channel_language FROM videos")
    where: list[str] = []
    params: list[Any] = []
    if platforms:
        where.append(f"platform IN ({','.join('?' * len(platforms))})")
        params.extend(platforms)
    if video_id:
        where.append("video_id = ?")
        params.append(video_id)
    if channel:
        slugs = [c.strip() for c in channel.split(",") if c.strip()]
        if slugs:
            where.append(f"lower(channel) IN ({','.join('?' * len(slugs))})")
            params.extend(s.lower() for s in slugs)
    kind_sql, kind_params = _kind_match_sql(kinds, want_yt_video, "")
    if kind_sql:
        where.append(kind_sql)
        params.extend(kind_params)
    if date_from:
        where.append("date(started_at) >= date(?)")
        params.append(date_from)
    if date_to:
        where.append("date(started_at) <= date(?)")
        params.append(date_to)
    # NOTE: no pre-filter for `exact` here. A per-token `lower(title) LIKE ?`
    # probe receives an already accent-folded query token against a raw --
    # only lowercased, not diacritic-folded -- column, so accented titles
    # (kick 'derrota flexões', twitch 'investigação póstuma', youtube
    # 'gráficos ruins…', 'Edição de vídeo nos GAMES') never reach the Python
    # fold below and yield 0 hits (research doc F1). The videos table is
    # small; the full walk + Python fold costs ~12 ms (doc §3.1), so we drop
    # the LIKE prefilter for exact and let _fold_tokens do the folding on
    # BOTH sides in the loop.
    if where:
        sql += " WHERE " + " AND ".join(where)
    folded_titles, universe_by_len = _titles_fold_map()

    # The set of title tokens that can satisfy ONE query token, computed once
    # per query instead of once per (video, token) pair. The coverage test is
    # `any(tt == qt or (rare-token substring) or _tok_eq(tt, qt) for tt in
    # video_tokens)`, and every clause compares that query token with one
    # title token — so the satisfying title tokens depend only on `qt`. The
    # per-video walk paid _tok_eq 600k-1.7M times per search; this pays it
    # once per distinct query token over the three length buckets _tok_eq can
    # accept (it returns False as soon as the lengths differ by more than 1).
    # Exact-equality and substring membership are unchanged — same predicate,
    # same answer, only evaluated on a set instead of a tuple.
    accept_cache: dict[str, frozenset[str]] = {}

    def _accepts(qt: str) -> frozenset[str]:
        hit = accept_cache.get(qt)
        if hit is not None:
            return hit
        out = {qt}
        if len(qt) >= 4:
            if freq.get(qt, 0) <= _PREFIX_GATE_FREQ:
                for bucket in universe_by_len.values():
                    for tt in bucket:
                        if qt in tt:
                            out.add(tt)
            for n in (len(qt) - 1, len(qt), len(qt) + 1):
                for tt in universe_by_len.get(n, ()):
                    if _tok_eq(tt, qt):
                        out.add(tt)
        hit = frozenset(out)
        accept_cache[qt] = hit
        return hit

    # COST GATE (same shape as the span pass's COUNT probe in
    # _phrase_span_rows): size the candidate POOL before fetching any row
    # text. The fold map is already in RAM, keyed on the videos generation,
    # so this walk is pure set work; the old path materialised every videos
    # row (two title strings each) and folded/scored all 41k of them for a
    # one-word query. Only the top `fetch` keys reach SQL.
    accepted: frozenset[str] = frozenset().union(*(_accepts(qt) for qt in q_tokens))
    scored: list[tuple[float, bool, tuple[str, str]]] = []
    for vkey, (_, _toks, tokset) in folded_titles.items():
        if not tokset or tokset.isdisjoint(accepted):
            continue
        if exact:
            # EXACT coverage: every typed token must be covered -- equality,
            # _tok_eq, or (absent/low-freq token) a >=4-char SUBSTRING of a
            # title token -- across the folded title+original. Research doc
            # F2: contiguity is a SCORE bonus, not an acceptance gate. Every
            # q_tokens (not just q_scored) is required, so a query with an
            # extra word MUST NOT match a phrase title.
            if not all(not tokset.isdisjoint(_accepts(qt)) for qt in q_tokens):
                continue
            # A literal phrase hit carries every typed word, stopwords
            # included; both counters follow so score stays 1.0 and the
            # partial flag stays False.
            matched = den = matched_all = len(q_tokens)
        else:
            # COVERAGE (the score) is counted on the content words only;
            # COMPLETENESS (the partial flag) on every typed token — a
            # title that covers 'vale' but not the stopword 'meu' of
            # 'vale meu' is still a partial match, not a full one, even
            # though the content denominator gives it 1.0.
            matched = sum(
                1 for qt in q_scored if not tokset.isdisjoint(_accepts(qt))
            )
            den = len(q_scored)
            matched_all = sum(
                1 for qt in q_tokens if not tokset.isdisjoint(_accepts(qt))
            )
        if not matched:
            continue
        scored.append((matched / den, matched_all < len(q_tokens), vkey))
    if not scored:
        return []
    # Stable sort: ties keep the fold map's table order, the same order the
    # full videos scan used to hand rows to the old score sort.
    scored.sort(key=lambda c: c[0], reverse=True)
    chosen = scored[:fetch]
    # ONE indexed lookup for the page, not a full-table scan. At most `fetch`
    # pairs (<= 1000 at the route): 2000 bound variables, under SQLite's cap.
    placeholders = ",".join("(?,?)" for _ in chosen)
    sql += (" WHERE " if not where else " AND ") + f"(platform, video_id) IN ({placeholders})"
    params.extend(v for _, _, key in chosen for v in key)
    score_by_key = {key: (score, partial) for score, partial, key in chosen}
    order_by_key = {key: i for i, (_, _, key) in enumerate(chosen)}
    out: list[dict] = []
    for r in query(sql, params):
        vkey = (r["platform"], r["video_id"])
        score, partial = score_by_key[vkey]
        title = str(r["title"] or "")
        original = str(r["original_title"] or "")
        display = original or title
        out.append({
            "kind": "title",
            "platform": r["platform"],
            "video_id": r["video_id"],
            "offset_sec": 0,
            "text": display,
            "score": score,
            "lang": None,
            "channel": r["channel"],
            "title": display,
            "date": r["date"],
            "video_kind": r["video_kind"],
            "channel_language": r["channel_language"],
            "partial": partial,
            "_rowid": f"t:{r['platform']}:{r['video_id']}",
            "_raw": score,
        })
    out.sort(key=lambda h: order_by_key[(h["platform"], h["video_id"])])
    return out


_RANK_SORT_MAX_ROWS = 50000
# Per-pass row ceiling. Measured 2026-11-15: with `limit=1000` the route allowed
# 3 000 rows PER PASS x ~10 passes; this bounds one pass to a page that a merge
# of several passes can still fill.
_MAX_FETCH_PER_PASS = 1000


def _fts_match_count(fts: str, pattern: str) -> int:
    """Rows matching one FTS pattern, or 0 when it cannot be counted.

    Cheap by construction: FTS5 answers count(*) from the postings list without
    scoring or touching the content table. A failure returns 0, which keeps the
    `ORDER BY rank` path (the pre-existing behaviour) for that query.
    """
    try:
        rows = query(f"SELECT count(*) AS n FROM {fts} WHERE {fts} MATCH ?", [pattern])
        return int(rows[0]["n"]) if rows else 0
    except Exception:  # noqa: BLE001 - a count is an optimization, never a gate
        return 0


def _table_search(
    pattern: str,
    fetch: int,
    *,
    hit_kind: str,
    fts: str,
    src: str,
    offcol: str,
    langcol: str,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    lang: Optional[str],
    username: Optional[str] = None,
    want_yt_video: bool = False,
) -> list[dict]:
    """One MATCH pass over one FTS table with the shared filter set.

    score is -bm25 (positive, higher = better); hits carry a private _rowid
    key so the tier/phrase passes can dedupe by row identity, and a _phrase
    flag set by callers that need the exact-phrase boost."""
    author_col = (
        "COALESCE(t.display_name, t.username) AS author, "
        if hit_kind == "message"
        else "NULL AS author, "
    )
    roles_col = "t.badges AS badges, " if hit_kind == "message" else "NULL AS badges, "
    sql = (
        f"SELECT t.rowid AS _rowid, -bm25({fts}) AS score, "
        f"t.platform, t.video_id, {offcol} AS offset_sec, t.text, "
        f"{langcol} AS lang, "
        f"{author_col}"
        f"{roles_col}"
        "v.channel, "
        # WS-4: hit titles display the original (non-translated) YouTube
        # title when the backfill stored one; content matching is on t.text.
        "COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
        f"FROM {fts} f JOIN {src} t ON t.id = f.rowid "
        "LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id "
        f"WHERE {fts} MATCH ?"
    )
    params: list[Any] = [pattern]
    if platforms:
        sql += f" AND t.platform IN ({','.join('?' * len(platforms))})"
        params.extend(platforms)
    if video_id:
        sql += " AND t.video_id = ?"
        params.append(video_id)
    if channel:
        slugs = [c.strip() for c in channel.split(",") if c.strip()]
        if slugs:
            # `lower(v.channel)` is checked after the FTS match. A
            # `(t.platform, t.video_id) IN (SELECT … FROM videos)` prefilter
            # through idx_videos_channel_lower was tried and is NOT faster:
            # MEASURED 2026-11-15 warm on the live archive, 'gaveta' (29 745
            # message rows) + channel=gaules: join 204 ms vs pair-subquery
            # 287 ms (identical 12 hits); transcripts 252 ms vs 226 ms. The
            # two forms trade wins per table, so the simpler join stays.
            sql += f" AND lower(v.channel) IN ({','.join('?' * len(slugs))})"
            params.extend(s.lower() for s in slugs)
    kind_sql, kind_params = _kind_match_sql(kinds, want_yt_video, "v")
    if kind_sql:
        sql += f" AND {kind_sql}"
        params.extend(kind_params)
    # A DATE CHIP MUST NOT DELETE ROWS THAT HAVE NO `videos` ROW. The join is a
    # LEFT JOIN, so an orphan content row has `v.started_at` NULL and `date(NULL)`
    # fails BOTH comparisons -- measured 2026-11-15 (search audit F9): turning on
    # any date chip silently dropped every transcript/chat row whose video row is
    # missing, and no test covered it (`test_archive_search_filters.py` only
    # asserts bounds on rows that HAVE a video). An unknown date is not a date
    # outside the range: the row is kept and the caller still gets an answer.
    if date_from:
        sql += " AND (v.started_at IS NULL OR date(v.started_at) >= date(?))"
        params.append(date_from)
    if date_to:
        sql += " AND (v.started_at IS NULL OR date(v.started_at) <= date(?))"
        params.append(date_to)
    if hit_kind == "transcript" and lang:
        lng = lang.strip().lower()
        if lng == "pt":
            # Untagged rows (whisper without detected language) are PT content.
            sql += " AND (t.lang IS NULL OR t.lang LIKE 'pt%')"
        elif lng == "es":
            # Same NULL-or-family-prefix semantics as pt (es-mx etc. included).
            sql += " AND (t.lang IS NULL OR t.lang LIKE 'es%')"
        elif lng == "en":
            sql += " AND t.lang = 'en'"
    if hit_kind == "transcript":
        # Channel-language-aware exclusion: when the owning video's channel
        # language is a known family, transcript rows of a DIFFERENT family
        # (YouTube caption ingest historically stored en next to pt for the
        # same segment) never surface.
        sql += f" AND {_channel_lang_exclusion()}"
    if username:
        # Author match: case-insensitive exact on the displayed name, with
        # '@' stripped on both sides (YouTube stores @handle; Twitch/Kick
        # store the displayed name). Once a display name is resolved it
        # takes precedence for display, but the @handle still matches — both
        # spellings are the same person. Comma-separated = OR set.
        tokens = _username_tokens(username)
        if tokens:
            clause, token_params = _username_match_clause(tokens, "t")
            sql += f" AND {clause}"
            params.extend(token_params)
    # `ORDER BY rank`, not `ORDER BY -bm25(...) DESC`: they are the SAME order
    # (rank == bm25 ascending, so best-first either way), but only the literal
    # `rank` column lets FTS5 hand rows back already ranked. Measured
    # 2026-11-09 on the live archive with EXPLAIN QUERY PLAN: `ORDER BY score
    # DESC` plans `SCAN f VIRTUAL TABLE INDEX 0:M1` + `USE TEMP B-TREE FOR
    # ORDER BY` — every matching row is materialised, PK-joined to transcripts/
    # videos, run through the channel-language EXISTS and only then sorted;
    # `ORDER BY rank` plans `INDEX 32:M1` with NO temp b-tree, so the scan
    # stops as soon as `fetch` rows pass the filters. On the same archive:
    # 'gaveta' transcripts 135.6 -> 28.9 ms, 'vale' 62.7 -> 37.8 ms, 'vale'
    # messages 86.6 -> 38.3 ms. This is what makes a channel/date filter cheap
    # on a common word — the filter is no longer applied to the whole match set.
    # A VERY COMMON TOKEN CANNOT AFFORD `ORDER BY rank`: FTS5 must score every
    # matching row before it can return the first one, so a 2-char token pays
    # the whole postings list (measured 2026-11-11 on the live archive:
    # messages "da" 1 453 ms sorted vs 15 ms in rowid order, transcripts
    # 344 ms vs 15 ms; the whole 2-char keystroke was 8.8 s cold / 1.8 s warm
    # for that one sort). Above `_RANK_SORT_MAX_ROWS` matches the ranking is
    # noise anyway - every row carries the token, so bm25 only re-orders a
    # homogeneous population - and the caller's own ordering (score, then
    # date) is dominated by the date tiebreak regardless. Recency order is
    # both cheaper and more useful there. The count itself is a postings-length
    # read (16 ms for the worst token on this archive).
    if _fts_match_count(fts, pattern) > _RANK_SORT_MAX_ROWS:
        sql += " ORDER BY f.rowid DESC LIMIT " + str(int(fetch))
    else:
        sql += f" ORDER BY rank LIMIT {int(fetch)}"
    return [
        {
            "kind": hit_kind,
            "platform": r["platform"],
            "video_id": r["video_id"],
            "offset_sec": r["offset_sec"],
            "text": r["text"],
            "author": r["author"],
            "badges": r["badges"],
            "score": r["score"],
            "lang": r["lang"],
            "channel": r["channel"],
            "title": r["title"],
            "date": r["date"],
            "video_kind": r["video_kind"],
            "channel_language": r["channel_language"],
            "_rowid": r["_rowid"],
            "_raw": r["score"],  # pre-normalization -bm25; tie-breaker only
        }
        for r in query(sql, params)
    ]


def _username_tokens(username: Optional[str]) -> list[str]:
    """Comma-separated chat authors → normalized tokens (lowercased,
    '@'-stripped; empty segments dropped)."""
    if not username:
        return []
    return [t.strip().lstrip("@").lower() for t in username.split(",") if t.strip()]


def _username_match_clause(tokens: list[str], alias: str) -> tuple[str, list[str]]:
    """WHERE fragment matching ANY token against the author's @-stripped
    username or resolved display_name (display name takes precedence for
    display, but the @handle still matches — both spellings are one person)."""
    parts: list[str] = []
    params: list[Any] = []
    for t in tokens:
        parts.append(
            f"(replace(lower({alias}.username), '@', '') = ?"
            f" OR ({alias}.display_name IS NOT NULL"
            f"     AND replace(lower({alias}.display_name), '@', '') = ?))"
        )
        params.extend((t, t))
    return "(" + " OR ".join(parts) + ")", params


def _username_only_search(
    fetch: int,
    *,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    username: Optional[str],
    want_yt_video: bool = False,
) -> list[dict]:
    """All chat rows from the chosen author(s) — no text matching.

    Comma-separated usernames become an OR set; each token matches the
    @-stripped username or the resolved display name. Newest video first,
    then newest message within it. No per-video cap: the point is the
    author's whole history, so every row counts toward `fetch` (callers
    slice to their limit). Shared filters (platform/video/channel/kind/
    dates) apply; hits carry the same keys as _table_search message rows.

    ORDER BY shape: `started_at` lives on `videos`, so this materialises the
    author's rows into a temp b-tree. MEASURED 2026-11-15 on the live archive,
    'gaules' (81 676 chat rows, 254 videos): 255 ms warm for a 60-row page
    (3 312 ms on the FIRST run — cold page-cache reads on the H: volume, not
    the sort). A bounded rewrite that first counts rows per video and then
    sorts only the videos needed to fill the page returned byte-identical rows
    but cost 419 ms warm, so the simple shape is both correct and faster.
    """
    tokens = _username_tokens(username)
    if not tokens:
        return []
    where, params = _username_match_clause(tokens, "m")
    sql = (
        "SELECT m.id AS _rowid, 1.0 AS score, m.platform, m.video_id, m.offset_sec, "
        "m.text, NULL AS lang, COALESCE(m.display_name, m.username) AS author, "
        "m.badges AS badges, "
        "v.channel AS channel, "
        "COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        "v.started_at AS date, v.kind AS video_kind, "
        "v.channel_language AS channel_language "
        "FROM messages m LEFT JOIN videos v "
        "ON v.platform = m.platform AND v.video_id = m.video_id "
        f"WHERE {where}"
    )
    if platforms:
        sql += f" AND m.platform IN ({','.join('?' * len(platforms))})"
        params.extend(platforms)
    if video_id:
        sql += " AND m.video_id = ?"
        params.append(video_id)
    if channel:
        slugs = [c.strip().lower() for c in channel.split(",") if c.strip()]
        if slugs:
            sql += f" AND lower(COALESCE(v.channel, '')) IN ({','.join('?' * len(slugs))})"
            params.extend(slugs)
    kind_sql, kind_params = _kind_match_sql(kinds, want_yt_video, "v")
    if kind_sql:
        sql += f" AND {kind_sql}"
        params.extend(kind_params)
    if date_from:
        sql += " AND date(v.started_at) >= date(?)"
        params.append(date_from)
    if date_to:
        sql += " AND date(v.started_at) <= date(?)"
        params.append(date_to)
    sql += " ORDER BY v.started_at DESC, m.offset_sec DESC LIMIT ?"
    params.append(int(fetch))
    return [
        {
            "kind": "message",
            "platform": r["platform"],
            "video_id": r["video_id"],
            "offset_sec": r["offset_sec"],
            "text": r["text"],
            "author": r["author"],
            "badges": r["badges"],
            "score": 1.0,
            "lang": None,
            "channel": r["channel"],
            "title": r["title"],
            "date": r["date"],
            "video_kind": r["video_kind"],
            "channel_language": r["channel_language"],
        }
        for r in query(sql, params)
    ]


def _consonant_skeleton(text: str) -> str:
    """Consonant skeleton of a word: accent-folded, vowels stripped.

    Two words that differ only in their vowels share it — 'nautilus' /
    'nutilos' (a Brazilian mishearing the ASR layer must bridge) — while
    consonant-altering neighbors ('caralho' / 'cavalo') never do. Used by
    the fuzzy admission gate to separate vowel-mishearing bridges from
    fold-collapsed noise."""
    return "".join(
        c for c in str(text or "").translate(_ACCENT_FOLD) if c.isalpha() and c not in "aeiou"
    )


def _tok_eq(a: str, b: str) -> bool:
    """Token equality with ASR tolerance: exact for short tokens, edit
    distance <= 1 for tokens of >= 4 chars (whisper/captions variants like
    'estranheza' vs 'estranhesa' still match)."""
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4:
        return False
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) < len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    return any(a[:i] + a[i + 1:] == b for i in range(len(a)))



def _kind_match_sql(kinds: list[str], want_yt_video: bool, video: str) -> tuple[Optional[str], list[str]]:
    """SQL for videos.kind, plus virtual kind=video (YouTube long-form uploads).

    The virtual 'video' kind is NOT one stored kind: a YouTube /videos-tab
    upload reaches the index as kind='vod' on the deep-sweep path (routers/
    archive.py maps content_kind 'video' -> 'vod') or as literal kind='video'
    on the channel-index path (routers/channels.py), which is exactly why the
    chip has to be virtual (neither value alone is a plain equality). It
    therefore means 'this row is a YouTube upload that is not a short/clip and not a
    broadcast' — live and stream must be excluded alongside short and clip,
    or recorded broadcasts surface under a chip the owner reads as the
    Videos tab. Non-YouTube rows never qualify: 'vod' on Twitch/Kick is a
    recorded broadcast, not a YouTube upload. The virtual token is therefore
    stripped from the stored-kind IN() list as well — 'video' is not a kind
    any pass may match platform-agnostically (the plain list is also what
    _semantic_search reads to decide whether a scope filter exists)."""
    col = f"{video}.kind" if video else "kind"
    plat = f"{video}.platform" if video else "platform"
    clauses: list[str] = []
    params: list[str] = []
    stored = [k for k in kinds if k != "video"]
    if stored:
        clauses.append(f"{col} IN ({','.join('?' * len(stored))})")
        params.extend(stored)
    # The virtual token in `kinds` carries the same meaning as the flag:
    # accepting either makes it impossible to strip the token and end up
    # with no kind predicate at all.
    if want_yt_video or "video" in kinds:
        clauses.append(
            f"({plat} = 'youtube' AND {col} NOT IN "
            "('short', 'clip', 'live', 'stream'))"
        )
    if not clauses:
        return None, []
    if len(clauses) == 1:
        return clauses[0], params
    return "(" + " OR ".join(clauses) + ")", params


def _append_content_filters(
    parts: list[str],
    params: list[Any],
    *,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    lang: Optional[str],
    table: str = "t",
    video: str = "v",
    apply_lang: bool = True,
    want_yt_video: bool = False,
) -> None:
    """Shared WHERE fragment for content-table scans (transcripts/messages).

    Alias-aware so the span pass, the semantic pass and _table_search build
    identical filters: table aliases default to t (content) / v (videos)."""
    if platforms:
        parts.append(f"{table}.platform IN ({','.join('?' * len(platforms))})")
        params.extend(platforms)
    if video_id:
        parts.append(f"{table}.video_id = ?")
        params.append(video_id)
    if channel:
        slugs = [c.strip() for c in channel.split(",") if c.strip()]
        if slugs:
            parts.append(f"lower({video}.channel) IN ({','.join('?' * len(slugs))})")
            params.extend(s.lower() for s in slugs)
    kind_sql, kind_params = _kind_match_sql(kinds, want_yt_video, video)
    if kind_sql:
        parts.append(kind_sql)
        params.extend(kind_params)
    # Same orphan rule as `_table_search` (search audit F9, 2026-11-15): a LEFT
    # JOIN miss leaves `started_at` NULL, and `date(NULL)` fails both bounds -- so
    # a date chip used to delete rows the caller never asked to exclude.
    if date_from:
        parts.append(f"({video}.started_at IS NULL OR date({video}.started_at) >= date(?))")
        params.append(date_from)
    if date_to:
        parts.append(f"({video}.started_at IS NULL OR date({video}.started_at) <= date(?))")
        params.append(date_to)
    if apply_lang and lang:
        lng = lang.strip().lower()
        if lng == "pt":
            # Untagged rows (whisper without detected language) are PT content.
            parts.append(f"({table}.lang IS NULL OR {table}.lang LIKE 'pt%')")
        elif lng == "es":
            # Same NULL-or-family-prefix semantics as pt (es-mx etc. included).
            parts.append(f"({table}.lang IS NULL OR {table}.lang LIKE 'es%')")
        elif lng == "en":
            parts.append(f"{table}.lang = 'en'")


# --- channel-language-aware transcript filtering + cross-platform marking --

# Chunk size for IN-clause lookups: safely under SQLITE_MAX_VARIABLE_NUMBER
# on every supported build (defaults range 999..250000).
_SQLITE_IN_CHUNK = 900


def _channel_lang_exclusion(table: str = "t", video: str = "v") -> str:
    """SQL fragment hiding the DUPLICATE COPY of a transcript row, never the
    only copy.

    Measured 2026-11-09 on the live archive: the old rule hid EVERY transcript
    row whose lang family differs from its video's channel language — 1 831 549
    of 5 829 596 rows (31.4 %), and 1 323 880 of those (22.7 % of the whole
    corpus) had no same-position row in the channel family, i.e. the content
    was unfindable by search. A 200-row sample through search() put the real
    figure at 30.5 % invisible, 60 of the 61 misses from this fragment.

    The rule existed for the old caption ingest, which stored the pt AND the en
    track of the same video (1 018 646 duplicated rows). A row that is genuinely
    in another family is not noise, it is the transcript of that video, so the
    fragment now hides a mismatched row only when a channel-family row occupies
    the same on-screen position (the duplicate). Untagged rows and unknown
    channel languages flow through, as before — rows are hidden, never deleted.
    """
    fam = f"lower(substr({table}.lang, 1, instr({table}.lang || '-', '-') - 1))"
    sib = (
        f"EXISTS (SELECT 1 FROM transcripts s"
        f" WHERE s.platform = {table}.platform AND s.video_id = {table}.video_id"
        f" AND s.start_sec >= {table}.start_sec - {_SEGMENT_START_EPS}"
        f" AND s.start_sec < {table}.start_sec + {_SEGMENT_START_EPS}"
        f" AND lower(substr(s.lang, 1, instr(s.lang || '-', '-') - 1))"
        f" = lower({video}.channel_language))"
    )
    return (
        f"({video}.channel_language IS NULL"
        f" OR {video}.channel_language NOT IN ('pt','en','es')"
        f" OR {table}.lang IS NULL"
        f" OR {fam} = lower({video}.channel_language)"
        f" OR NOT {sib})"
    )


_MOMENT_POOL_LIMIT = 4000
"""Rows a clue-bag moment pass may pull before clustering. Bounded because the
pool is the proof: measured 2026-11-20, a 5-term bag over an archived 5-hour
Twitch channel returned 0 hits from the ranking pass while `mandy pia` — two
terms — found the cluster, because the flat result list is capped ~3 rows per
video. This pool is fetched with its own LIMIT and never feeds the hit list,
so it cannot inflate a page; 4000 rows is ~2 MB of text and clusters in ms."""

_MOMENT_POOL_MIN_HITS = 40
"""Page size below which the moment pool is worth its own query. A page at or
above this already contains the clusters (measured 2026-11-20: 'mandy pia'
returns 46 hits and clusters into 6 moments with no extra read at all), so the
extra FTS pass buys nothing and only adds latency. Under it the ranking has
already failed and the pool IS the fix."""

_MOMENT_QUERY_TIMEOUT_S = 8.0
"""The moment pool is advisory: if the archive is thrashing, answer the search
without moments instead of parking the request (same rule as the pass gates)."""


def collect_moment_pool(
    q: str,
    *,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    source: str = "both",
    video_id: Optional[str] = None,
    limit: int = _MOMENT_POOL_LIMIT,
) -> list[dict]:
    """Fetch the rows a clue-bag moment pass clusters, INDEPENDENTLY of the
    per-video cap that shapes the visible hit list.

    A bag of half-remembered words needs to see every cluster of a video, and
    the result page cannot (3 hits/video by `_cap_for_limit`). One FTS pass per
    table with an OR prefilter is enough — the ranking, not the matching, is
    what rejected the wide bags. Rows carry the same fields the hit list does
    (platform, video_id, offset_sec, text, channel, title, date, video_kind)."""
    want = [t for t in _fold_tokens(q) if len(t) > 2]
    if not want:
        return []
    tables: list[tuple[str, str]] = []
    src = (source or "both").strip().lower()
    if src in ("both", ""):
        tables = [("transcripts", "transcripts_fts"), ("messages", "messages_fts")]
    elif src == "transcript":
        tables = [("transcripts", "transcripts_fts")]
    elif src == "chat":
        tables = [("messages", "messages_fts")]
    if not tables:
        return []
    match = " OR ".join(_fts_phrase(t) + "*" for t in want[:8])
    where: list[str] = []
    params: list[Any] = []
    if platform:
        plats = [p.strip().lower() for p in platform.split(",") if p.strip()]
        if plats:
            where.append("lower(x.platform) IN (" + ",".join("?" * len(plats)) + ")")
            params.extend(plats)
    if channel:
        slugs = [c.strip().lower() for c in channel.split(",") if c.strip()]
        if slugs:
            where.append("lower(v.channel) IN (" + ",".join("?" * len(slugs)) + ")")
            params.extend(slugs)
    if video_id:
        where.append("x.video_id = ?")
        params.append(video_id)
    extra = (" AND " + " AND ".join(where)) if where else ""
    out: list[dict] = []
    for table, fts in tables:
        # Rank and LIMIT the FTS rowids BEFORE the wide base/videos join.
        # Measured 2026-11-27 on the private 19.5 GB copy: the same 4000 rows
        # in the same order, but 892 -> 103 ms (transcripts) and 3188 -> 732 ms
        # (messages). The old form joined every row the prefix MATCH admitted
        # (42k on a 5-word bag) before the LIMIT could discard it.
        offset_col = "x.start_sec AS offset_sec" if table == "transcripts" else "x.offset_sec"
        columns = (
            "SELECT x.platform, x.video_id, " + offset_col + ", x.text, "
            "v.channel, COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
            "v.started_at AS date, v.kind AS video_kind "
        )
        if extra:
            # Filters must bind BEFORE the LIMIT: a channel/page filter may
            # not be crowded out by other channels' higher-ranked rows.
            sql = (
                columns
                + "FROM " + fts + " f JOIN " + table + " x ON x.id = f.rowid "
                + "LEFT JOIN videos v ON v.platform = x.platform AND v.video_id = x.video_id "
                + "WHERE " + fts + " MATCH ?" + extra + " ORDER BY f.rank LIMIT ?"
            )
        else:
            sql = (
                columns
                + "FROM (SELECT rowid FROM " + fts + " WHERE " + fts
                + " MATCH ? ORDER BY rank LIMIT ?) f "
                + "JOIN " + table + " x ON x.id = f.rowid "
                + "LEFT JOIN videos v ON v.platform = x.platform AND v.video_id = x.video_id"
            )
        try:
            rows = query(sql, [match, *params, int(limit)])
        except sqlite3.Error:
            logger.debug("moment pool pass failed on %s", fts, exc_info=True)
            continue
        for r in rows:
            r = dict(r)
            r["kind"] = "transcript" if table == "transcripts" else "message"
            r["score"] = 0.0
            out.append(r)
    return out


_LIVE_SYNTHETIC_ID = re.compile(r"^[a-z]+-live-[a-z0-9_]+-\d+$")
"""A live CAPTURE row: our own recorder's id (`twitch-live-alanzoka-1794...`),
not a platform video id. It has no public URL, so it can never be the jump
target of a moment."""


def resolve_moment_targets(moments: list[dict]) -> list[dict]:
    """Give every moment a PLAYABLE jump target.

    A moment is computed from whatever rows carry the words — and for a live
    stream that is our own capture (`kind='live'`, synthetic id), whose chat
    and transcript are all we archived but which has no URL to open. The same
    broadcast almost always has a real VOD row sharing `canonical_key`
    (measured: `twitch-live-alanzoka-1794997474000` and `2932200023` both
    `vice-city-babyyyyyyyyyyy|2026-11-18`), so the moment is remapped onto it
    and its offset shifted by the start-time delta.

    Pure SQL over the moments' own videos — one query, no scan. Moments that
    already point at a playable id are returned untouched. A capture with no
    known sibling keeps its row and gains `playable=False`, so the UI can say
    'not openable' instead of rendering a button that does nothing."""
    targets = [
        m for m in moments
        if _LIVE_SYNTHETIC_ID.match(str(m.get("video_id") or ""))
    ]
    if not targets:
        for m in moments:
            m["playable"] = not _LIVE_SYNTHETIC_ID.match(str(m.get("video_id") or ""))
        return moments
    keys: dict[str, list[dict]] = {}
    placeholders: list[str] = []
    params: list[Any] = []
    for m in targets:
        vid = str(m.get("video_id") or "")
        if vid not in keys:
            keys[vid] = []
            placeholders.append("?")
            params.append(vid)
    try:
        rows = query(
            "SELECT video_id, platform, canonical_key, started_at, kind, channel FROM videos "
            "WHERE video_id IN (" + ",".join(placeholders) + ")",
            params,
        )
    except sqlite3.Error:
        logger.debug("moment target read failed", exc_info=True)
        rows = []
    src: dict[str, dict] = {str(r["video_id"]): dict(r) for r in rows}
    canon: dict[str, list[dict]] = {}
    for row in src.values():
        ck = str(row.get("canonical_key") or "")
        if ck:
            canon.setdefault(ck, [])
    if canon:
        try:
            for row in query(
                "SELECT video_id, platform, canonical_key, started_at, kind, channel, vod_unavailable_at "
                "FROM videos "
                "WHERE canonical_key IN (" + ",".join("?" * len(canon)) + ") "
                "AND kind IN ('vod', 'clip', 'video')",
                list(canon),
            ):
                r = dict(row)
                canon[str(r["canonical_key"])].append(r)
        except sqlite3.Error:
            logger.debug("canonical sibling read failed", exc_info=True)
    for m in moments:
        vid = str(m.get("video_id") or "")
        m["playable"] = not _LIVE_SYNTHETIC_ID.match(vid)
        if m["playable"]:
            continue
        mine = src.get(vid)
        if not mine:
            continue
        sibs = canon.get(str(mine.get("canonical_key") or ""), [])
        if not sibs:
            continue
        # ONE canonical_key can hold SEVERAL broadcasts: cellbit went live twice
        # on 2026-11-23 (20:36-22:33 and 22:31-05:50) under the same title, so
        # both VOD ids share the key. `sibs[0]` was whichever row SQLite read
        # first, and a moment from the 22:31 capture landed on the 20:36 VOD
        # (measured 2026-11-24: `fantasma` windows came back on 2938687639 with
        # every offset shifted ~7 000 s). The capture row knows when it started:
        # the sibling that started closest to it is the same broadcast.
        t_mine_pre = _parse_iso(mine.get("started_at"))

        def _sib_rank(row: dict) -> tuple[int, float, int]:
            # A row the resolver already refused (subscriber-only / removed)
            # is not a jump target: measured 2026-11-24 on the last Cellbit
            # live, the closest sibling was the subscriber-only Twitch VOD
            # (`vod_unavailable_at` stamped) while the public YouTube copy of
            # the same broadcast sat on the next rung. Prefer a row with no
            # fresh verdict; the 24 h TTL keeps a recovered VOD eligible.
            gone = 0
            stamp = row.get("vod_unavailable_at")
            if stamp:
                try:
                    from services.vod_availability import FRESH_S

                    t_gone = _parse_iso(stamp)
                    gone = 1 if t_gone is not None and (time.time() - t_gone) < FRESH_S else 0
                except Exception:
                    gone = 0
            t_sib = _parse_iso(row.get("started_at"))
            delta = (
                abs(t_mine_pre - t_sib)
                if t_mine_pre is not None and t_sib is not None
                else float("inf")
            )
            return (gone, delta, 0 if str(row.get("kind") or "") in ("vod", "video", "clip") else 1)

        best = min(sibs, key=_sib_rank)
        # Same broadcast, different recording start: shift the offset by the
        # delta so the seek lands on the same exchange.
        shift = 0.0
        try:
            t_mine = _parse_iso(mine.get("started_at"))
            t_sib = _parse_iso(best.get("started_at"))
            if t_mine is not None and t_sib is not None:
                shift = t_mine - t_sib
        except (TypeError, ValueError):
            shift = 0.0
        # Everything moves together: the bucket bounds AND the jump row. The
        # offset lives on `hit`, never on the moment itself.
        hit = dict(m.get("hit") or {})
        try:
            jump = max(0.0, float(hit.get("offset_sec") or 0.0) + shift)
        except (TypeError, ValueError):
            jump = 0.0
        hit.update({
            "platform": str(best.get("platform") or m.get("platform") or ""),
            "video_id": str(best.get("video_id") or ""),
            "channel": str(best.get("channel") or m.get("channel") or "") or None,
            "offset_sec": jump,
        })
        m["hit"] = hit
        m["start_sec"] = max(0.0, float(m.get("start_sec") or 0.0) + shift)
        m["end_sec"] = max(0.0, float(m.get("end_sec") or 0.0) + shift)
        m["platform"] = hit["platform"]
        m["video_id"] = hit["video_id"]
        m["channel"] = hit["channel"]
        m["playable"] = True
        m["capture_video_id"] = vid
    return moments


def _parse_iso(value: Any) -> Optional[float]:
    """ISO-8601 → epoch seconds, None when absent/unparseable. Accepts the
    archive's 'Z' and '+00:00' spellings (both appear in `videos.started_at`)."""
    from datetime import datetime

    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


_MOMENT_BUCKET_SEC = 180.0
"""Width of one 'moment' bucket. A clue bag is a handful of words the owner
half-remembers ('mandy', 'pia', 'mentira'), so what he is looking for is a
STRETCH of video where several of them land together — not the single best
row. 3 min is wide enough that a 30 s exchange never straddles a boundary
(measured on the real case: the cluster spans 7860-7930 s of a live VOD,
70 s against a 180 s bucket) and narrow enough to still be a jump target."""

_MOMENT_MIN_TERMS = 2
"""A bucket is a moment only when at least this many DISTINCT query terms
appear in it. One shared word is a coincidence — 'pia' alone matches sinks,
'mentira' alone matches every lie in two years of chat."""


def _moment_terms(text: str) -> set[str]:
    """Accent-folded content tokens of one hit, for term-coverage scoring."""
    return {t for t in _fold_tokens(text or "") if len(t) > 2}


def rank_moments(
    hits: list[dict],
    q: str,
    *,
    bucket_sec: float = _MOMENT_BUCKET_SEC,
    min_terms: int = _MOMENT_MIN_TERMS,
) -> list[dict]:
    """Fold a hit list into ranked 'moments': time buckets per video where
    several of the query's terms co-occur.

    Pure function of the hits a search already paid for — no extra query, no
    extra read of the 14 GB archive. It answers the question the flat hit
    list cannot: 'WHERE in this 5-hour VOD was that bit?', by ranking
    (distinct query terms covered, then hit count) and returning the bucket's
    best hit as the jump target.

    Each moment carries: platform, video_id, the bucket's start/end offset,
    `terms` (which query terms landed there), `hits` (how many rows), and
    `hit` (the highest-scoring row of that bucket — the one a UI opens/seeks
    to). Ordered best-first; ties keep the earlier offset.

    Terms are accent-folded and the query is split the same way the index
    does (_fold_tokens), so 'pia'/'pía' and 'nao'/'não' are one clue."""
    terms = _fold_tokens(q)
    want = {t for t in terms if len(t) > 2}
    if not want or not hits:
        return []
    buckets: dict[tuple[str, str, int], dict] = {}
    for h in hits:
        text_terms = _moment_terms(str(h.get("text") or ""))
        covered = want & text_terms
        if not covered:
            continue
        try:
            off = float(h.get("offset_sec") or 0.0)
        except (TypeError, ValueError):
            continue
        key = (
            str(h.get("platform") or ""),
            str(h.get("video_id") or ""),
            int(off // bucket_sec),
        )
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = {
                "platform": key[0],
                "video_id": key[1],
                "start_sec": key[2] * bucket_sec,
                "end_sec": (key[2] + 1) * bucket_sec,
                "terms": set(),
                "hits": 0,
                "hit": h,
            }
        b["terms"] |= covered
        b["hits"] += 1
        # The jump target is the row closest to the MIDDLE of the bucket, so a
        # seek lands inside the exchange instead of on its first stray word.
        mid = b["start_sec"] + bucket_sec / 2
        best = b["hit"]
        if b["hits"] == 1 or abs(off - mid) < abs(
            float(best.get("offset_sec") or 0.0) - mid
        ):
            b["hit"] = h
    moments = [m for m in buckets.values() if len(m["terms"]) >= min_terms]
    if not moments:
        return []
    moments.sort(
        key=lambda m: (-len(m["terms"]), -m["hits"], float(m["start_sec"]))
    )
    out: list[dict] = []
    for m in moments:
        out.append({
            "platform": m["platform"],
            "video_id": m["video_id"],
            "start_sec": round(m["start_sec"], 1),
            "end_sec": round(m["end_sec"], 1),
            "terms": sorted(m["terms"]),
            "hits": m["hits"],
            "hit": m["hit"],
        })
    return out


def _attach_platforms(hits: list[dict]) -> list[dict]:
    """Attach `platforms` to every hit in place: all platforms where the same
    canonical VOD exists (dedupe group members, video_aliases overrides
    included), always containing the hit's own platform. Hits with no
    canonical key (orphan rows, never deduped) get [platform]. Two bounded
    lookups (hit videos -> keys, keys -> group platforms), chunked to stay
    under SQLite's IN-list variable limit."""
    pairs = sorted({(h["platform"], h["video_id"]) for h in hits})
    if not pairs:
        return hits
    key_by_video: dict[tuple[str, str], Optional[str]] = {}
    for i in range(0, len(pairs), _SQLITE_IN_CHUNK):
        chunk = pairs[i : i + _SQLITE_IN_CHUNK]
        marks = ",".join("(?,?)" for _ in chunk)
        params = [p for pair in chunk for p in pair]
        for r in query(
            f"""SELECT v.platform, v.video_id,
                       COALESCE(a.canonical_key, v.canonical_key) AS key
                FROM videos v
                LEFT JOIN video_aliases a USING (platform, video_id)
                WHERE (v.platform, v.video_id) IN ({marks})""",
            params,
        ):
            key_by_video[(r["platform"], r["video_id"])] = r["key"]
    keys = sorted({k for k in key_by_video.values() if k})
    platforms_by_key: dict[str, list[str]] = {}
    for i in range(0, len(keys), _SQLITE_IN_CHUNK):
        chunk = keys[i : i + _SQLITE_IN_CHUNK]
        marks = ",".join("?" * len(chunk))
        for r in query(
            f"""SELECT COALESCE(a.canonical_key, v.canonical_key) AS key, v.platform
                FROM videos v
                LEFT JOIN video_aliases a USING (platform, video_id)
                WHERE COALESCE(a.canonical_key, v.canonical_key) IN ({marks})
                ORDER BY v.platform""",
            chunk,
        ):
            platforms_by_key.setdefault(r["key"], []).append(r["platform"])
    for h in hits:
        key = key_by_video.get((h["platform"], h["video_id"]))
        plats = platforms_by_key.get(key) if key else None
        h["platforms"] = plats or [h["platform"]]
    return hits


def _phrase_span_rows(
    q_tokens: list[str],
    fetch: int,
    *,
    span_variants: Optional[dict[str, list[str]]] = None,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    lang: Optional[str],
    want_yt_video: bool = False,
    exact: bool = False,
) -> list[dict]:
    """Exact-phrase hits whose tokens sit in two ADJACENT transcript
    segments: seg N ends with a phrase prefix and seg N+1 starts with the
    remainder. Scans the transcript table with the shared filter set; a
    per-row prefilter on the phrase's long (>= 4 char) tokens keeps the scan
    proportional to the phrase's rarity instead of the archive size.

    Returns hit dicts shaped like _table_search rows; score is a placeholder
    (1.0) that the caller re-bases to the table batch max, so span hits
    normalize like within-row phrase hits. O(archive rows that
    contain a long query token) per phrase search — the prefilter keeps it
    fast for typical phrases; a trigram index would make it O(log n)."""
    if len(q_tokens) < 2 or len(q_tokens) > _SPAN_MAX_TOKENS:
        # Over the cap the split loop below is O(tokens^2) per adjacent
        # pair and the LIKE prefilter carries one clause per variant — a
        # long sentence would hang the request. search() caps the span
        # query before calling; this guard defends direct callers.
        return []
    long_toks = [t for t in q_tokens if len(t) >= 4]
    if span_variants:
        # Admit the query tokens' ASR/fuzzy variants in the prefilter: the
        # literal LIKE gate would skip a segment whose text holds only a
        # dist-1 twin ("estranhesa") before _tok_eq could match it below.
        long_toks = sorted({v for t in long_toks for v in span_variants.get(t, [t])})
    if not long_toks:
        # No prefilter token means the scan below matches EVERY transcript
        # row and materialises the whole table before the Python split loop
        # even starts — a full-corpus read for a query like "de que" whose
        # tokens are all < 4 chars. The prefilter is what makes this pass
        # proportional to the phrase's rarity; without it the pass is pure
        # cost, and the FTS5 phrase/AND passes already cover the real recall
        # for an all-short-token query. Callers gate on query shape already
        # (search() checks the token count and _span_query_has_signal), but
        # that signal gate admits common short words like 'de'/'que' because
        # they DO exist in the vocab — this is the check it cannot make.
        return []
    sql = (
        "SELECT t.rowid AS _rowid, t.platform, t.video_id, t.seg_idx, "
        "t.start_sec AS offset_sec, t.text, t.lang AS lang, "
        "v.channel, "
        "COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
        "FROM transcripts_fts f JOIN transcripts t ON t.id = f.rowid "
        "LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id "
        "WHERE transcripts_fts MATCH ?"
    )
    params: list[Any] = []
    # COST GATE (measured 2026-11-15): an OR prefilter admits a row for ANY
    # long token, so a six-token sentence of common words matches a huge slice
    # of the corpus. MEASURED on the live 8 270 336-row archive through this
    # very endpoint: ['virada','segundo','tempo','nunca','aparece','assim']
    # admitted 196 822 rows; the Python split loop then ran 770 714 times for
    # 8.47 s tottime / 71.8 s cumulative and produced ZERO hits (the phrase
    # never occurs split across adjacent segments). The pass exists only to
    # recover a phrase SPLIT between two segments, so when the candidate pool
    # is larger than any plausible split recovery, the pass is pure cost.
    # COUNT(*) over the FTS index answers in ~37 ms against those 196 822 rows
    # while materialising no text, which is why the probe is affordable and
    # the full fetch is not.
    if long_toks:
        _probe = " OR ".join(_fts_phrase(t) + "*" for t in long_toks)
        try:
            _pool = query(
                "SELECT count(*) AS n FROM transcripts_fts WHERE transcripts_fts MATCH ?",
                [_probe],
            )[0]["n"]
        except (sqlite3.Error, IndexError, KeyError, TypeError):
            _pool = 0  # index refused the probe — keep the pass, it is bounded
        if _pool > _SPAN_MAX_POOL:
            logger.info(
                "search: span pass skipped, candidate pool %d over the %d cap "
                "(phrase would be paid for with a %d-row Python split loop)",
                _pool, _SPAN_MAX_POOL, _pool,
            )
            return []
    if long_toks:
        # FTS5 PREFIX prefilter instead of a LIKE '%tok%' full-table scan.
        # MEASURED 2026-11-09 on the live archive (5 829 625 transcripts):
        # LIKE cost 3 576 / 5 844 ms for two real queries, the FTS index
        # answers the same candidate rows in 1 / 73 ms (528 vs 529 and
        # 64 235 vs 64 267 rows; the extra rows are accented spellings the
        # raw-text LIKE cannot see). The split loop below compares WHOLE
        # tokens (_tok_eq), so the substring reach LIKE added ('estranh'
        # inside 'contrastranh') could never produce a hit — this is a
        # prefilter, and a strictly better one.
        params.append(" OR ".join(_fts_phrase(t) + "*" for t in long_toks))
    parts: list[str] = []
    _append_content_filters(
        parts, params, platforms=platforms, video_id=video_id, channel=channel,
        kinds=kinds, date_from=date_from, date_to=date_to, lang=lang,
        want_yt_video=want_yt_video,
    )
    # Span hits are transcripts: same channel-language family exclusion as
    # _table_search (both segments of the pair must pass the row filter).
    parts.append(_channel_lang_exclusion())
    if parts:
        sql += " AND " + " AND ".join(parts)
    # No ORDER BY in SQL (a filesort of every matched row costs ~200ms): the
    # per-video seg_idx sort below plus the sorted() iteration replicate the
    # old (video_id, seg_idx) order exactly — all real video ids are ASCII,
    # so BINARY collation == Python str order. if non-ASCII video
    # ids ever appear, switch back to the SQL ORDER BY.
    # Keyed by (platform, video_id): Twitch and Kick numeric ids are
    # independent namespaces, so grouping by video_id alone joined two
    # DIFFERENT videos into one adjacent pair and emitted a hit carrying
    # video A's platform and video B's text (measured 2026-11-09: twitch
    # seg 0 'aquela coisa vale da' + kick seg 1 'estranheza total hoje'
    # produced a twitch hit whose text was both segments).
    by_video: dict[tuple[str, str], list[dict]] = {}
    for r in query(sql, params):
        by_video.setdefault((r["platform"], r["video_id"]), []).append(r)
    hits: list[dict] = []
    for _key, segs in sorted(by_video.items()):
        # ADJACENCY IS ORDER IN THE MEDIA, NOT THE STORED INDEX. The guard here
        # used to be `b["seg_idx"] != a["seg_idx"] + 1`, which is only true when
        # seg_idx was assigned in media order -- and it was not: MEASURED
        # 2026-11-16, 558 of 7 933 videos (7.0 %, 1 526 477 rows) carry a
        # seg_idx that disagrees with start_sec (the writer used it as a chunk
        # ARRIVAL counter; §95 fixed new rows only). In those videos the +1 test
        # rejected REAL neighbours, so a phrase split across two adjacent
        # segments simply was not found. Sorting by the media clock and pairing
        # consecutive rows is no weaker than the old test on the axis it guarded
        # (a large time hole with consecutive seg_idx passed it too).
        segs.sort(key=lambda r: (
            r["offset_sec"] if r["offset_sec"] is not None else -1.0,
            r["seg_idx"],
        ))
        for a, b in zip(segs, segs[1:]):
            a_toks = re.findall(r"[^\W_]+", a["text"].casefold())
            b_toks = re.findall(r"[^\W_]+", b["text"].casefold())
            tok_match = (lambda x, y: x == y) if exact else _tok_eq
            for split in range(1, len(q_tokens)):
                prefix, suffix = q_tokens[:split], q_tokens[split:]
                if len(a_toks) < len(prefix) or len(b_toks) < len(suffix):
                    continue
                if not all(
                    tok_match(x, y) for x, y in zip(a_toks[-len(prefix):], prefix)
                ):
                    continue
                if not all(
                    tok_match(x, y) for x, y in zip(b_toks[:len(suffix)], suffix)
                ):
                    continue
                hit = {
                    "kind": "transcript",
                    "platform": a["platform"],
                    "video_id": a["video_id"],
                    "offset_sec": a["offset_sec"],
                    "text": f"{a['text']} {b['text']}",
                    "score": 1.0,
                    "lang": a["lang"],
                    "channel": a["channel"],
                    "title": a["title"],
                    "date": a["date"],
                    "video_kind": a["video_kind"],
                    "channel_language": a["channel_language"],
                    "_rowid": a["_rowid"],
                    "_raw": 1.0,
                }
                hits.append(hit)
                break  # one hit per adjacent pair
    hits.sort(key=lambda h: h["offset_sec"])
    return hits[: max(fetch * 3, 3)]


def _stamp_embed_fingerprint() -> None:
    """Record the current embed-model fingerprint next to the vectors just
    written, so a later model swap is detected and re-embeds the corpus."""
    try:
        from services import archive_embed  # lazy: no import cycle

        fp = archive_embed.embed_fingerprint()
        if fp is None:
            return
        with write_transaction() as conn:
            conn.execute(
                "INSERT INTO semantic_meta (key, value) VALUES ('embed_fingerprint', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (fp,),
        )
    except Exception:
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)  # stamping is best-effort; a missing stamp just re-embeds once


def set_transcript_embedding(transcript_id: int, vec: bytes) -> None:
    """Upsert one segment's embedding blob (float32, 384 dims)."""
    with write_transaction() as conn:
        conn.execute(
            "INSERT INTO transcript_embeddings (transcript_id, vec) VALUES (?, ?) "
            "ON CONFLICT(transcript_id) DO UPDATE SET vec = excluded.vec",
            (transcript_id, vec),
        )
    _stamp_embed_fingerprint()


def set_transcript_embeddings(pairs: list[tuple[int, bytes]]) -> None:
    """Upsert many segment embedding blobs in one transaction (backfill)."""
    if not pairs:
        return
    with write_transaction() as conn:
        conn.executemany(
            "INSERT INTO transcript_embeddings (transcript_id, vec) VALUES (?, ?) "
            "ON CONFLICT(transcript_id) DO UPDATE SET vec = excluded.vec",
            pairs,
        )
    _stamp_embed_fingerprint()


# Backfill cursor. The queue used to be
#   SELECT ... FROM transcripts t LEFT JOIN transcript_embeddings e
#     ON e.transcript_id = t.id WHERE e.vec IS NULL LIMIT n
# which ALWAYS starts at id 1: on a fully backfilled archive it walks every
# transcript row of the 1.79M-row corpus to return nothing. Measured
# 2026-10-30 with py-spy sampling backend/run.py: the `embed-backfill` thread
# was 100% of one core inside this function for the whole boot window, on a
# box running two servers — the owner's desktop stuttered and every preview
# click competed with a full-table scan. The cursor makes the read
# proportional to the rows it RETURNS: each pass walks forward from where the
# last one stopped, and a completed cycle only re-opens when new transcripts
# arrive (MAX(id) moved) or the embed model changes (fingerprint moved).
_EMBED_CURSOR_KEY = "embed_backfill_cursor"
_EMBED_CYCLE_MAX_KEY = "embed_backfill_cycle_max"
_EMBED_CYCLE_FP_KEY = "embed_backfill_cycle_fp"
# Lowest id whose vector was dropped IN PLACE (0 = none pending). A drop
# below the cursor has already been scanned in this cycle, so the re-walk is
# bounded to (this id, cursor] instead of restarting at 1.
_EMBED_REWALK_KEY = "embed_backfill_rewalk_from"


def _meta_get(key: str) -> Optional[str]:
    try:
        row = query("SELECT value FROM semantic_meta WHERE key = ?", (key,))
        return row[0]["value"] if row else None
    except sqlite3.Error:
        return None


def _meta_set(key: str, value: str) -> None:
    with write_transaction() as conn:
        conn.execute(
            "INSERT INTO semantic_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def advance_embed_cursor(transcript_id: int) -> None:
    """Move the backfill frontier past ids that now CARRY a vector.

    The frontier is the resume point of the forward walk, and it may only
    move FORWARD: it is the highest id such that every transcript at or
    below it has been scanned in this cycle. Only a writer that just upserted
    a vector knows an id is covered, so the backfill calls this after each
    upserted batch; a stale batch can never drag the frontier back over ids
    another thread already handled.
    """
    try:
        step = int(transcript_id)
        if step > int(_meta_get(_EMBED_CURSOR_KEY) or 0):
            _meta_set(_EMBED_CURSOR_KEY, str(step))
    except (sqlite3.Error, TypeError, ValueError):
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)


def _reopen_embed_queue(lowest_dropped_id: int = 0) -> None:
    """Re-open the backfill queue after vectors are dropped IN PLACE.

    ``missing_embedding_segments`` stops walking once a full cycle found
    nothing and no new ids arrived (that is what keeps a healthy archive
    free). A bulk ``DELETE FROM transcript_embeddings`` breaks that
    assumption on rows whose ids already existed - re-transcribed videos and
    the lang-migration rewrite both drop vectors that way - so every such
    site must re-open the queue or those segments are never re-embedded and
    semantic search quietly serves stale gaps.

    ``lowest_dropped_id`` BOUNDS the re-walk: every id below it was already
    scanned and still carries a vector, so only (lowest_dropped_id, frontier]
    has to be revisited. Without it the walk restarts at 1, and on a corpus
    whose vectors sit as a 1.96M-id prefix that is 1 961 817 NOT EXISTS probes
    (17.7 s measured 2026-11-10) to find one re-transcribed video's rows.
    Callers that know which ids they dropped must pass it; 0 keeps the old
    full re-walk for a caller that does not.
    """
    try:
        floor = int(lowest_dropped_id or 0)
        if floor > 0:
            pending = int(_meta_get(_EMBED_REWALK_KEY) or 0)
            _meta_set(_EMBED_REWALK_KEY, str(min(pending, floor) if pending else floor))
            return
        _meta_set(_EMBED_CYCLE_MAX_KEY, "0")
        _meta_set(_EMBED_CURSOR_KEY, "0")
        _meta_set(_EMBED_REWALK_KEY, "0")
    except Exception:  # noqa: BLE001 - reopening must never fail a write path
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)


def missing_embedding_segments(limit: int = 0) -> list[sqlite3.Row]:
    """Transcript rows without a stored vector, read FORWARD from a frontier.

    Returns [] the moment a full cycle is complete and nothing new has been
    ingested, so a healthy archive costs one MAX(id) lookup per pass instead
    of a full scan.

    THE COST IS THE WALK, NOT THE ROWS RETURNED, so where the walk starts is
    the whole design. ``cursor`` is a monotonic coverage frontier: everything
    at or below it has been scanned in this cycle, so the only useful resume
    point is the frontier itself. MEASURED 2026-11-10 on the real archive
    (H:/VOD.RIP-data/archive.db, 1 961 817 vectors as a contiguous prefix over
    ids 1..2 115 612, 5.9M transcript rows): the plan is
    ``SEARCH t USING INTEGER PRIMARY KEY (rowid>?)`` + a correlated
    ``SEARCH e USING INTEGER PRIMARY KEY (rowid=?)`` per row, so a walk that
    starts at 0 pays 1 961 945 row visits with 1 961 817 random b-tree probes
    - 17.7 s for limit=128, 37.5 s for limit=20000, i.e. the whole 12 s
    semantic budget and the whole 20 s backfill pass budget. The same call
    from the frontier is 0 ms / 34 ms.

    That is why the frontier is NEVER reset to 0 when a cycle completes (the
    next ingest then costs the new ids instead of the corpus), and why a
    dropped vector only re-opens the window that actually lost a vector
    (_reopen_embed_queue(lowest_dropped_id)). The only full re-walk left is a
    model swap, where every stored vector really is stale.
    """
    try:
        top_row = query("SELECT MAX(id) AS mx FROM transcripts")
        top = int((top_row[0]["mx"] or 0)) if top_row else 0
    except sqlite3.Error:
        top = 0
    try:
        from services import archive_embed  # lazy: no import cycle

        fingerprint = archive_embed.embed_fingerprint() or ""
    except Exception:  # noqa: BLE001 - a missing fingerprint must not stop the queue
        fingerprint = ""

    cycle_fp = _meta_get(_EMBED_CYCLE_FP_KEY) or ""
    if fingerprint and cycle_fp and fingerprint != cycle_fp:
        # The model changed: every stored vector is stale, so the whole corpus
        # is the queue again. Cheap (three writes) and happens once per swap.
        # The dropped-vector window is superseded by the full walk.
        _meta_set(_EMBED_CURSOR_KEY, "0")
        _meta_set(_EMBED_CYCLE_MAX_KEY, "0")
        _meta_set(_EMBED_REWALK_KEY, "0")
        _meta_set(_EMBED_CYCLE_FP_KEY, fingerprint)
        cycle_fp = fingerprint

    cycle_max = int(_meta_get(_EMBED_CYCLE_MAX_KEY) or 0)
    cursor = int(_meta_get(_EMBED_CURSOR_KEY) or 0)
    rewalk = int(_meta_get(_EMBED_REWALK_KEY) or 0)
    if not rewalk and cursor >= cycle_max and top <= cycle_max:
        return []  # a full walk found nothing and nothing new was ingested
    if rewalk:
        # A dropped vector was scanned before, so its id is BELOW the frontier:
        # revisit only (rewalk, cursor] and never the tail past the frontier.
        start, end = rewalk - 1, cursor
        if end <= start:
            end = top
    else:
        start, end = cursor, top

    sql = (
        "SELECT t.id AS transcript_id, t.text AS text FROM transcripts t "
        "WHERE t.id > ? AND t.id <= ? AND NOT EXISTS ("
        "  SELECT 1 FROM transcript_embeddings e WHERE e.transcript_id = t.id) "
        "ORDER BY t.id"
    )
    sql += f" LIMIT {int(limit)}" if limit else ""
    rows = query(sql, (start, end))
    if rows:
        if not rewalk:
            # rows[0] is the FIRST row above the frontier without a vector, so
            # every id before it IS covered. The rows themselves stay missing
            # until the caller upserts them, which is what advance_embed_cursor
            # is for - the frontier never runs ahead of a stored vector.
            advance_embed_cursor(int(rows[0]["transcript_id"]) - 1)
        if not cycle_fp and fingerprint:
            _meta_set(_EMBED_CYCLE_FP_KEY, fingerprint)
        return rows
    if rewalk:
        # The dropped-vector window is clean again. One extra read, not a
        # recursion: the marker is gone, so the next call takes the forward
        # branch, and a caller that stops on an empty pass still gets the
        # backlog it was waiting for.
        _meta_set(_EMBED_REWALK_KEY, "0")
        return missing_embedding_segments(limit)
    # End of the range: this walk covers everything up to MAX(id). The frontier
    # STAYS there - resetting it to 0 would make the next ingest re-walk the
    # whole corpus (the 17.7 s above).
    advance_embed_cursor(top)
    _meta_set(_EMBED_CYCLE_MAX_KEY, str(top))
    if fingerprint:
        _meta_set(_EMBED_CYCLE_FP_KEY, fingerprint)
    return []


# Segments embedded INLINE, inside one semantic query. It used to be 50 000,
# which cannot finish: 50k texts is ~390 ONNX batches, and the pass has a 12 s
# budget it can only check BETWEEN phases — so the search always timed out
# after doing minutes of work nobody could use. 2 000 is a few batches (the
# first search over fresh content stays interactive); the background backfill
# covers the rest within its own bounded budget.
_EMBED_BACKFILL_CAP = 2_000
# Segments one interactive query may embed (one ONNX batch).
_EMBED_LAZY_CAP = 128
# Backlog above which the request path embeds NOTHING: the paced background
# loop owns millions of segments, and the NOT EXISTS scan that finds them is
# 7.3 s of SQL per query on this archive.
_EMBED_INLINE_MAX_BACKLOG = 5_000
# Hard time budget for the semantic pass. The 300s wedge that killed the
# listener was a RAM blow-up: the matrix used to be copied out of its mmap
# (2.8GB) and converted to an fp16 GPU tensor (another 1.4GB this box
# cannot allocate) — swap thrash froze the process. The matrix now stays
# mmap'd, so a phase is bounded by disk read speed (~5-10s cold, ~1-2s
# warm); the budget is the second layer: it degrades to pure lexical when
# it expires BETWEEN phases (a running numpy op cannot be cancelled).
# 12s lets a fully cold first pass (model load ~2.5s + first matrix scan
# page-faulting 2.8GB) complete instead of silently dropping the concept
# tier on the user's very first semantic search.
_SEMANTIC_TIME_BUDGET_S = 12.0
# Semantic candidate pool cap: bounds the candidate id/score slices and the
# per-candidate metadata fetch. The top ~3x fetch get output; the rest of
# the pool is headroom for the per-video cap.
_SEMANTIC_CAND_CAP = 60

# RAM + disk cache of the full (sorted transcript_id, vec) matrix for the
# semantic scan. Reading the corpus blobs is the dominant cost (~80s at
# 1.79M rows), so the matrix is persisted as <db>.embeddings.<maxid>.{ids,mat}.npy
# next to the DB (rebuilds only when MAX(transcript_id) moves) and kept in
# RAM for the process lifetime. COUNT(*) would scan the 2.8GB blob b-tree
# (~21s) — MAX alone is the stamp; a deleted highest-id row leaves a stale
# matrix row that no scope query can select (its transcript is gone), so it
# is harmless until the next insert bumps the stamp.
_embed_matrix_cache: Optional[
    tuple[tuple[str, int, Optional[str]], object, object, object]
] = None
_embed_matrix_lock = threading.Lock()

# Per-process LRU cache for the semantic pass. The embed model is
# deterministic given a query, so an identical repeated query skips the
# ~2s cold embed. Keys carry the CALLABLE itself as an identity stamp:
# test suites monkeypatch it per-test and a model reload swaps the
# session, so a stale key can never serve a vector produced by a different
# model. Bounded by maxsize; popitem(last=False) evicts the
# least-recently-used entry.
# Ranking is the cosine order itself — the cross-encoder that used to sit
# on top was removed: English-trained, it reordered good pt-BR cosine
# rankings into junk, e.g. 0.974 'estratagema magnam' over 0.28 'queimada
# estranha'.
_embed_query_cache: "collections.OrderedDict[tuple, object]" = collections.OrderedDict()
_EMBED_QUERY_CACHE_MAX = 64
# Session-level RESPONSE cache for the whole semantic pass: an identical
# repeat submit (same query + every filter + limit) skips the matrix scan
# entirely — the vector cache above only skips the embed piece. TTL ~60s
# so fresh ingest stays visible; keys carry the embed callable as an
# identity stamp (same convention as the cache above), so a model reload
# can never serve stale vectors. a write-heavy session could
# keep re-serving pre-write vectors for the TTL window — upgrade path:
# stamp the key with the transcript_embeddings MAX(id) when the corpus
# churns faster than 60s.
_semantic_resp_cache: "collections.OrderedDict[tuple, tuple[float, list[dict]]]" = (
    collections.OrderedDict()
)
_SEMANTIC_RESP_CACHE_MAX = 32
_SEMANTIC_RESP_TTL_S = 60.0


def _embed_matrix_paths(mx: int) -> tuple[Path, Path, Path]:
    # Plain f-string names: with_suffix would strip the trailing mx (the
    # last dot segment), collapsing every stamp to one clobbered file.
    # Three files, one snapshot: the ids, the int8 matrix, and the per-row
    # scale that turns a stored byte back into the vector it quantised.
    dbp = Path(_db_path())
    stem = f".{dbp.name}.embeddings.{mx}"
    return (
        dbp.parent / f"{stem}.ids.npy",
        dbp.parent / f"{stem}.mat.npy",
        dbp.parent / f"{stem}.scale.npy",
    )


# ---------------------------------------------------------------------------
# ON-DISK FORM — int8 + a per-row scale (was float32)
#
# MEASURED 2026-11-10 (`runs/TC-20261110-semantic-coverage.md` §6, §7): the
# pair was float32, 3.02 GB for 1 965 225 x 384, and every cold semantic query
# re-read it off a contended disk — 9.56 s at 316 MB/s in the receipt's window
# and 84 s at 36 MB/s in the next one. The matrix is the wall, not the SQL
# (0.6 ms) and not the embedder (10 ms). int8 is 4x smaller (0.76 GB) for a
# measured ranking cost, and the ranking is what a search returns.
#
# The stored row is `round(v / scale_row)` with `scale_row = max|v_row| / 127`
# and the reader recovers `q * scale_row`. PER-ROW, not one scale for the
# whole matrix: the corpus rows are L2-normalised but their largest component
# ranges 0.0931-0.2042 (measured), so a single scale spends up to 2.2x the
# step on the median row (§7.3 has the two arms' top-10 agreement). The scales
# are 7.9 MB of float32 next to a 754 MB matrix.
#
# The QUERY is NOT quantised: the reader converts each int8 chunk to float32
# and runs the same BLAS gemv it always did, then multiplies the score vector
# (7.9 MB) by the row scales. That removes the query-side quantisation error
# entirely and costs one vector multiply per scan.
#
# A row whose every component is 0 would get scale 0, reconstruct to 0 and
# rank last whatever it says — the writer pins that scale to 1.0, and the
# bend negative control models the defect it prevents.
_SEMANTIC_QUANT_MAX = 127.0
# Declared dequantisation chunk: 16 384 rows = 25 MB of float32 per step, so a
# scan never materialises the whole matrix in RAM (a 3 GB anonymous copy inside
# the API process is what wedged the frozen build).
_DEQUANT_CHUNK_ROWS = 16384
# Migration chunk: 32 768 rows = 50 MB read / 12.6 MB written per step, then
# `_SEMANTIC_MIGRATE_PAUSE_S` of wall clock for a live query to interleave.
_SEMANTIC_MIGRATE_CHUNK_ROWS = 32768
_SEMANTIC_MIGRATE_PAUSE_S = 0.02


def _quantise_matrix(mat: object, chunk_rows: int = _DEQUANT_CHUNK_ROWS) -> tuple[object, object]:
    """(int8 matrix, per-row float32 scales) — the ONLY producer of the bytes.

    The writer (`_save_embed_matrix`) and the one-time migration both come
    through here, so the on-disk quantisation cannot drift into two variants.
    Chunked: the float32 intermediate is one chunk, never the whole matrix.
    """
    import numpy as np

    shape = tuple(int(x) for x in getattr(mat, "shape", (0, 0)))
    if not shape or shape[0] == 0:
        return np.empty((0, shape[1] if len(shape) > 1 else 0), dtype=np.int8), np.empty(0, dtype=np.float32)
    n, d = shape
    out = np.empty((n, d), dtype=np.int8)
    scales = np.empty(n, dtype=np.float32)
    chunk = max(1, int(chunk_rows))
    for i in range(0, n, chunk):
        j = min(i + chunk, n)
        block = np.asarray(mat[i:j], dtype=np.float32)
        scale = (np.abs(block).max(axis=1) / np.float32(_SEMANTIC_QUANT_MAX)).astype(np.float32)
        scale[scale == 0] = np.float32(1.0)  # a zero row must not score 0
        q = np.rint(block / scale[:, None])
        np.clip(q, -_SEMANTIC_QUANT_MAX, _SEMANTIC_QUANT_MAX, out=q)
        out[i:j] = q.astype(np.int8)
        scales[i:j] = scale
    return out, scales


def _dequantise_scores(dots: object, scales: object) -> object:
    """Recovered cosine scores from integer dots: `q * scale_row` per row.

    The multiply lands on the score vector (n floats), never on the matrix —
    dequantising the matrix would move the 3.02 GB page-in into RAM instead of
    removing it."""
    import numpy as np

    return np.asarray(dots, dtype=np.float32) * np.asarray(scales, dtype=np.float32)


def _np_save_atomic(path: Path, arr: object) -> None:
    """`np.save` beside the target, then rename — a crash mid-write leaves the
    previous file intact instead of a truncated matrix the reader would map."""
    import numpy as np

    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        np.save(fh, arr)
    os.replace(tmp, path)


def _release_mmap(arr: object) -> None:
    """Unmap a numpy memmap NOW.

    Windows refuses to rename or replace a file that is still mapped, and `del`
    alone does not close the mapping: MEASURED 2026-11-10, two `del`-ed memmaps
    were still alive (and the swap still failed) after `gc.collect()`, because
    contextlib/closing happens in the object's cycle. `._mmap.close()` is the
    only timely release; a viewer that still exports a buffer raises
    `BufferError`, which leaves the file mapped and the swap deferred -- the
    correct outcome while a live query holds it."""
    mm = getattr(arr, "_mmap", None)
    if mm is None:
        return
    try:
        mm.close()
    except (BufferError, OSError, ValueError):
        logger.debug("archive_db: a memmap is still in use; leaving it mapped", exc_info=True)


def _save_embed_matrix(ids: object, mat: object, ids_p: Path, mat_p: Path, scale_p: Path) -> object:
    """Persist (ids, int8 matrix, per-row scales); return the quantised pair.

    Order matters only for the reader's self-healing: a matrix without its
    scales is treated as unusable and rebuilt, so the matrix goes first and
    the ids (which `_embedding_count_from_matrix` trusts) last."""
    q, scales = _quantise_matrix(mat)
    _np_save_atomic(mat_p, q)
    _np_save_atomic(scale_p, scales)
    _np_save_atomic(ids_p, ids)
    return q, scales


def _matrix_pairs_on_disk() -> list[tuple[Path, Path, Path]]:
    """Every (ids, mat, scale) snapshot the cache directory holds."""
    dbp = Path(_db_path())
    pairs: list[tuple[Path, Path, Path]] = []
    for mat_p in dbp.parent.glob(f".{dbp.name}.embeddings.*.mat.npy"):
        ids_p = mat_p.with_name(mat_p.name.replace(".mat.npy", ".ids.npy"))
        if ids_p.exists():
            pairs.append(
                (ids_p, mat_p, mat_p.with_name(mat_p.name.replace(".mat.npy", ".scale.npy")))
            )
    return pairs


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


_migrate_lock = threading.Lock()
_migrate_spawned = False


def migrate_matrix_to_int8(
    *,
    chunk_rows: int = _SEMANTIC_MIGRATE_CHUNK_ROWS,
    pause_s: float = _SEMANTIC_MIGRATE_PAUSE_S,
    max_chunks: Optional[int] = None,
) -> str:
    """Bounded, resumable float32 -> int8 conversion of the matrix pair.

    Verdict tokens: `no_matrix` (nothing on disk), `int8` (already converted),
    `running` (another pass holds the lock), `migrated` (converted, verified and
    swapped), `partial` (the chunk budget ran out; the marker resumes at
    `next_row`), `deferred:<why>` (the swap lost to a live reader that still
    maps the old file — the verified pair is staged and the marker survives).

    The declared budget is `chunk_rows` rows per step (default 32 768 = 50 MB
    read / 12.6 MB written) plus `pause_s` of wall clock between steps, so a
    live query interleaves instead of waiting behind a 3 GB conversion. The
    on-disk marker (`<stem>.migrate.json`) carries the SOURCE identity (size +
    mtime_ns) and the next row: a crash resumes there, and a changed source
    restarts from 0, because a stale offset would quantise the wrong rows.
    """
    import numpy as np

    if not _migrate_lock.acquire(blocking=False):
        return "running"
    try:
        todo = []
        for ids_p, mat_p, scale_p in _matrix_pairs_on_disk():
            try:
                mat = np.load(mat_p, mmap_mode="r")
            except Exception:  # noqa: BLE001 - an unreadable pair is not ours to convert
                logger.debug("archive_db: matrix unreadable for migration", exc_info=True)
                continue
            if getattr(mat, "dtype", None) != np.int8:
                todo.append((ids_p, mat_p, scale_p))
            _release_mmap(mat)
            del mat
        if not todo:
            return "int8"
        verdict = "int8"
        for ids_p, mat_p, scale_p in todo:
            verdict = _migrate_one_pair(
                mat_p, scale_p, chunk_rows=int(chunk_rows), pause_s=float(pause_s),
                max_chunks=max_chunks,
            )
        return verdict
    finally:
        _migrate_lock.release()


def _migrate_one_pair(
    mat_p: Path, scale_p: Path, *, chunk_rows: int, pause_s: float,
    max_chunks: Optional[int],
) -> str:
    import numpy as np

    marker_p = mat_p.with_name(mat_p.name.replace(".mat.npy", ".migrate.json"))
    tmp_mat = mat_p.with_name(mat_p.name + ".int8.tmp")
    tmp_scale = scale_p.with_name(scale_p.name + ".tmp")

    try:
        st = mat_p.stat()
    except OSError:
        return "no_matrix"
    source = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}

    src = np.load(mat_p, mmap_mode="r")
    n, d = (int(x) for x in src.shape)
    if getattr(src, "dtype", None) == np.int8:
        return "int8"
    if n == 0 or d == 0:
        return "no_matrix"

    # ---- resume, or start clean ------------------------------------------
    state: Optional[dict] = None
    try:
        state = json.loads(marker_p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    usable = bool(
        state
        and state.get("stage") in ("writing", "verified")
        and state.get("size") == source["size"]
        and state.get("mtime_ns") == source["mtime_ns"]
        and state.get("rows") == n
        and state.get("dims") == d
        and tmp_mat.exists()
        and tmp_scale.exists()
    )
    if not usable:
        state = {
            "source": mat_p.name, "size": source["size"], "mtime_ns": source["mtime_ns"],
            "rows": n, "dims": d, "chunk_rows": chunk_rows, "next_row": 0,
            "stage": "writing", "started": _utc_now(),
        }
        for p in (tmp_mat, tmp_scale):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                logger.debug("archive_db: could not drop a stale migration tmp", exc_info=True)
        _write_json_atomic(marker_p, state)

    if state["stage"] == "writing":
        out = np.lib.format.open_memmap(
            tmp_mat,
            mode="r+" if state["next_row"] else "w+",
            dtype="i1",
            shape=(n, d),
        )
        scales_out = np.lib.format.open_memmap(
            tmp_scale,
            mode="r+" if state["next_row"] else "w+",
            dtype="f4",
            shape=(n,),
        )
        start = int(state["next_row"]) if state["next_row"] else 0
        chunks = 0
        for i in range(start, n, chunk_rows):
            if max_chunks is not None and chunks >= max_chunks:
                break
            j = min(i + chunk_rows, n)
            block = np.asarray(src[i:j], dtype=np.float32)
            scale = (np.abs(block).max(axis=1) / np.float32(_SEMANTIC_QUANT_MAX)).astype(np.float32)
            scale[scale == 0] = np.float32(1.0)
            q = np.rint(block / scale[:, None])
            np.clip(q, -_SEMANTIC_QUANT_MAX, _SEMANTIC_QUANT_MAX, out=q)
            out[i:j] = q.astype(np.int8)
            scales_out[i:j] = scale
            state["next_row"] = j
            _write_json_atomic(marker_p, state)
            chunks += 1
            if pause_s > 0:
                time.sleep(pause_s)
        out.flush()
        scales_out.flush()
        del out, scales_out
        if state["next_row"] < n:
            logger.debug(
                "archive_db: int8 migration paused at row %s/%s (chunk budget)",
                state["next_row"], n,
            )
            return "partial"
        state["stage"] = "verified"
        _write_json_atomic(marker_p, state)

    # ---- verify, then swap: the float32 pair is removed by the replace ----
    q = np.load(tmp_mat, mmap_mode="r")
    scales = np.load(tmp_scale, mmap_mode="r")
    if getattr(q, "dtype", None) != np.int8 or tuple(q.shape) != (n, d) or len(scales) != n:
        for p in (tmp_mat, tmp_scale, marker_p):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                logger.debug("archive_db: could not drop an invalid migration tmp", exc_info=True)
        logger.warning("archive_db: int8 migration produced a bad pair; restarting")
        return "partial"
    step = max(1, n // 64)
    rows = list(range(0, n, step))[:64]
    sample = np.asarray(src[rows], dtype=np.float32)
    got = q[rows].astype(np.float32) * scales[rows, None]
    err = np.abs(got - sample).max(axis=1)
    bound = scales[rows] * np.float32(0.505)
    if bool((err > bound + np.float32(1e-6)).any()):
        for p in (tmp_mat, tmp_scale, marker_p):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                logger.debug("archive_db: could not drop a failed migration tmp", exc_info=True)
        logger.warning(
            "archive_db: int8 migration failed its reconstruction check; the float32 pair stays"
        )
        return "partial"
    del q, scales
    try:
        new_size = tmp_mat.stat().st_size
    except OSError:
        new_size = 0
    # Release the source mmap: Windows will not replace a file that is mapped.
    _release_mmap(src)
    del src
    # The cache holds its own mapping of the same pair: dropping the reference
    # is not enough on Windows, the mapping has to be closed before the replace
    # (measured: two `del`-ed memmaps still held the file until the frame died).
    global _embed_matrix_cache
    with _embed_matrix_lock:
        cached = _embed_matrix_cache
        _embed_matrix_cache = None
    if cached:
        for part in cached[1:]:
            _release_mmap(part)
    import gc

    gc.collect()
    last_error: Optional[BaseException] = None
    for attempt in range(20):
        try:
            # The scale first (tiny), then the matrix: an int8 matrix never
            # appears without its scale, so a half-done swap stays unusable.
            if tmp_scale.exists():
                os.replace(tmp_scale, scale_p)
            os.replace(tmp_mat, mat_p)
            break
        except OSError as exc:
            last_error = exc
            if attempt == 19:
                logger.info(
                    "archive_db: int8 pair verified but not swapped (%s); a live reader still maps it",
                    exc,
                )
                return "deferred:source_mapped"
            time.sleep(0.1)
    if last_error is not None:
        logger.debug("archive_db: swap retried after %s", last_error)
    try:
        marker_p.unlink(missing_ok=True)
    except OSError:
        logger.debug("archive_db: could not drop the migration marker", exc_info=True)
    logger.info(
        "archive_db: matrix pair migrated to int8 (%d rows x %d dims, %d bytes -> %d bytes + %d scales)",
        n, d, source["size"], new_size, n * 4,
    )
    return "migrated"


# --- legibility sample (Settings "now vs after" preview) ---------------------
#
# The preview shows a REAL chat row and a REAL transcript cue when the archive
# has them. Two tail queries (rowid DESC, so no full-table scan) memoised 60s
# on the DB path: the Settings panel can poll/refresh for free, and a stale
# sample for one minute is preferable to walking a 25M-row table per poll.
_SAMPLE_TEXT_TTL_S = 60.0
_SAMPLE_CHAT_CANDIDATES = 200  # newest N valid rows considered for a badged one
_sample_text_lock = threading.Lock()
_sample_text_cache: dict[str, tuple[float, dict]] = {}


def invalidate_sample_text_cache() -> None:
    """Drop the memoised legibility sample (tests / explicit refresh)."""
    with _sample_text_lock:
        _sample_text_cache.clear()


def _sample_text_uncached() -> dict:
    """Two tiny tail reads, no network, no model load."""
    rows = query(
        "SELECT platform, username, text, badges, offset_sec, video_id "
        "FROM messages "
        "WHERE TRIM(COALESCE(text, '')) <> '' AND TRIM(COALESCE(username, '')) <> '' "
        "ORDER BY id DESC LIMIT ?",
        (_SAMPLE_CHAT_CANDIDATES,),
    )
    chat = None
    if rows:
        # Prefer a row that ACTUALLY carries badges so the preview can show
        # role chips; never fabricate one when the newest rows have none.
        pick = rows[0]
        for candidate in rows:
            badges = candidate["badges"]
            if badges and str(badges).strip() not in ("", "[]"):
                pick = candidate
                break
        chat = {
            "platform": pick["platform"],
            "username": pick["username"],
            "text": pick["text"],
            "badges": pick["badges"],
            "offset_sec": pick["offset_sec"],
            "video_id": pick["video_id"],
        }
    cues = query(
        "SELECT platform, text, start_sec, video_id FROM transcripts "
        "WHERE TRIM(COALESCE(text, '')) <> '' ORDER BY id DESC LIMIT 1"
    )
    transcript = None
    if cues:
        cue = cues[0]
        transcript = {
            "platform": cue["platform"],
            "text": cue["text"],
            "start_sec": cue["start_sec"],
            "video_id": cue["video_id"],
        }
    return {"chat": chat, "transcript": transcript}


def sample_text() -> dict:
    """One real chat row + one real transcript cue, cached 60s per DB path.

    Empty archives answer {"chat": None, "transcript": None} (never an error),
    so the caller can fall back to its built-in sample.
    """
    key = str(_db_path())
    now = time.monotonic()
    with _sample_text_lock:
        hit = _sample_text_cache.get(key)
        if hit is not None and now - hit[0] < _SAMPLE_TEXT_TTL_S:
            return hit[1]
        result = _sample_text_uncached()
        _sample_text_cache[key] = (now, result)
        return result


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# A float32 pair below this many rows is a TEST fixture, not a corpus: the
# background conversion is started only for a real matrix, so a pytest process
# never rewrites a fixture underneath its own arm.
_SEMANTIC_MIGRATE_MIN_ROWS = 50_000


def _spawn_matrix_migration() -> None:
    """Convert a legacy float32 pair in the background, once per process.

    The conversion is a maintenance job, never a request path: a semantic query
    keeps serving from the float32 mmap while it runs (`_embed_matrix` triggers
    this when the pair it loaded is not int8)."""
    global _migrate_spawned
    if _migrate_spawned:
        return
    _migrate_spawned = True

    def _run() -> None:
        try:
            verdict = migrate_matrix_to_int8()
            logger.info("archive_db: int8 matrix migration -> %s", verdict)
        except Exception:  # noqa: BLE001 - a maintenance failure must never break search
            logger.warning("archive_db: int8 matrix migration failed", exc_info=True)

    threading.Thread(target=_run, name="matrix-int8-migrate", daemon=True).start()


# Reason codes for the semantic pass: stable machine-readable tokens a caller
# (the search route, the UI, an operator) branches on instead of parsing
# prose. `_semantic_search` fills a status_out dict with one of these, and
# semantic_status() names the request-time embedder verdict.
SEMANTIC_EMBEDDER_MISSING = "embedder_missing"
SEMANTIC_EMBEDDER_UNLOADABLE = "embedder_unloadable"
SEMANTIC_EMBEDDER_UNAVAILABLE = "embedder_unavailable"
SEMANTIC_QUERY_EMBED_FAILED = "query_embed_failed"
SEMANTIC_EMPTY_INDEX = "empty_index"
SEMANTIC_MATRIX_UNAVAILABLE = "matrix_unavailable"
SEMANTIC_MATRIX_SCOPE_MISMATCH = "matrix_scope_mismatch"
SEMANTIC_TIME_BUDGET = "time_budget_exceeded"
SEMANTIC_PASSAGE_EMBED_FAILED = "passage_embed_failed"
# The stored vectors were produced by a DIFFERENT embedder. Ranking a query
# against them is meaningless, and re-embedding 5.8M segments on a request
# path is not a repair — it is the 30 s timeout measured 2026-11-10. The
# request refuses in one statement; the re-embed is a background decision.
SEMANTIC_MODEL_CHANGED = "model_changed_reembed_required"
SEMANTIC_NO_TRANSCRIPT_SOURCE = "no_transcript_source"
SEMANTIC_FAILED = "semantic_pass_failed"

# Index-state reporting for the semantic pass. Cost, measured 2026-11-10 on
# the live archive: `COUNT(*) FROM transcripts` 0.11 s warm / 0.85 s cold;
# `COUNT(*) FROM transcript_embeddings` walks the 3.0 GB blob b-tree and
# took 5.9-64 s. So the transcript count is queried on every call, the
# vector count is read from the persisted .npy id header when that pair
# matches the current head (exact for the snapshot `as_of` names), and the
# blob COUNT(*) is only a fallback, memoised 60 s and stamped `counted_at`.
_SEMANTIC_STATUS_TTL_S = 60.0
_semantic_count_cache: dict[str, tuple[float, int]] = {}


def _matrix_snapshot_at(head_id: int) -> Optional[tuple[Path, Path, Path]]:
    """The triple the READER would load for `head_id` — exact stamp first, then
    the newest snapshot at or below it.

    The exact stamp almost never exists: the embed queue writes a vector every
    few seconds, so `MAX(transcript_id)` moves past the pair's head while the
    pair stays a perfectly good snapshot. Reporting on the exact stamp alone
    said `matrix: absent` and fell back to `COUNT(*)` (5.9-64 s) with a usable
    1.97M-row pair on disk — measured on the live archive, head 2 851 703
    against a pair stamped 2 838 935."""
    exact = _embed_matrix_paths(head_id)
    if exact[0].exists() and exact[1].exists():
        return exact
    return _newest_matrix_pair_at_or_below(head_id)


def _embedding_count_from_matrix(head_id: int) -> Optional[int]:
    """Exact vector count from the persisted .npy id header, or None.

    The ids array saved next to the matrix carries the count in its
    128-byte header — the blob b-tree behind
    `SELECT COUNT(*) FROM transcript_embeddings` took 5.9-64 s here."""
    try:
        import numpy as np

        pair = _matrix_snapshot_at(head_id)
        if pair is None:
            return None
        return int(np.load(pair[0], mmap_mode="r").shape[0])
    except Exception:  # noqa: BLE001 - a broken .npy falls back to SQL
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)
    return None


def _vector_count_cached(db_key: str, refresh: bool) -> tuple[int, Optional[str]]:
    """(embedded rows, ISO read time) — the exact COUNT(*), 60 s memoised.

    Only the fallback path reaches this (no matching .npy header); the
    timestamp travels with the number so a caller can see its age instead
    of reading a cached count as live."""
    now = time.monotonic()
    hit = _semantic_count_cache.get(db_key)
    if hit is not None and not refresh and now - hit[0] < _SEMANTIC_STATUS_TTL_S:
        from datetime import datetime, timezone

        read_at = datetime.fromtimestamp(
            time.time() - (now - hit[0]), tz=timezone.utc
        ).isoformat(timespec="seconds")
        return hit[1], read_at
    n = int(query("SELECT COUNT(*) AS n FROM transcript_embeddings")[0]["n"])
    _semantic_count_cache[db_key] = (time.monotonic(), n)
    from datetime import datetime, timezone

    return n, datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_int(value: Optional[str]) -> Optional[int]:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _backfill_state(
    transcripts: int, indexed: int, head_id: int, table_max: int
) -> dict:
    """Why the vector index is where it is — the number alone hides exactly
    the distinction the owner needs ("backfill disabled by feature X" vs
    "running, cursor N of M" vs "stalled: cursor N, no completed cycle").

    Read-only: no setting is flipped, no backfill is started."""
    meta: dict[str, str] = {}
    try:
        for row in query(
            "SELECT key, value FROM semantic_meta WHERE key IN (?, ?, ?, ?)",
            (
                _EMBED_CURSOR_KEY,
                _EMBED_CYCLE_MAX_KEY,
                _EMBED_CYCLE_FP_KEY,
                _EMBED_REWALK_KEY,
            ),
        ):
            meta[str(row["key"])] = str(row["value"])
    except sqlite3.Error:
        pass
    cursor = _as_int(meta.get(_EMBED_CURSOR_KEY))
    cycle_max = _as_int(meta.get(_EMBED_CYCLE_MAX_KEY))
    rewalk_from = _as_int(meta.get(_EMBED_REWALK_KEY)) or None
    try:
        from services.plugin_registry import is_enabled

        feature_enabled: Optional[bool] = bool(is_enabled("transcribe"))
    except Exception:  # noqa: BLE001 - a probe that cannot answer says so
        feature_enabled = None
    try:
        # <db>.embed-backfill.lock is created by the running pass and
        # removed when it exits (services/archive_embed.py).
        running = Path(str(_db_path()) + ".embed-backfill.lock").exists()
    except OSError:
        running = False
    if feature_enabled is False:
        state = "disabled_by_feature"
    elif running:
        state = "running"
    elif cursor and cycle_max is None:
        # A walk advanced the cursor and never completed the range: the
        # queue keeps resuming from a cursor with no cycle_max stamp.
        state = "incomplete_cycle"
    elif cycle_max is not None and table_max and table_max <= cycle_max:
        state = "complete"
    else:
        state = "pending"
    detail = {
        "disabled_by_feature": "backfill disabled by feature transcribe-vod",
        "running": f"backfill running (cursor {cursor} of {table_max})",
        "incomplete_cycle": f"backfill stalled: cursor {cursor} with no completed cycle",
        "complete": f"backfill complete through id {cycle_max}",
        "pending": "backfill pending",
        "unknown": "backfill state unknown",
    }[state]
    ahead = bool(cursor and head_id and cursor > head_id)
    if ahead:
        detail += f" (cursor {cursor} is ahead of the last written id {head_id})"
    if rewalk_from:
        detail += f" (re-walking dropped vectors from id {rewalk_from})"
    return {
        "state": state,
        "detail": detail,
        "feature": "transcribe-vod",
        "feature_enabled": feature_enabled,
        "cursor": cursor,
        "cycle_max": cycle_max,
        "rewalk_from": rewalk_from,
        "cycle_fingerprint": meta.get(_EMBED_CYCLE_FP_KEY),
        "lock": "held" if running else "absent",
        "cursor_ahead_of_head": ahead,
        "missing": max(0, int(transcripts) - int(indexed)),
    }


def semantic_status(refresh: bool = False) -> dict:
    """What the semantic pass can answer RIGHT NOW, and over how much.

    `available` is the per-request verdict the search route refuses on: the
    embedder resolves and can produce a query vector. `reason` carries the
    machine-readable WHY when it cannot — `embedder_missing` (the model files
    are absent) or `embedder_unloadable` (present but the ONNX session
    failed). A model installed mid-process is picked up on the next call.

    `index` always describes the stored vectors, so a caller can tell a
    caught-up index from "33.5 % and frozen in August":
      indexed / transcripts / coverage_fraction / missing — segments with
        a vector, out of the transcript rows (both queried)
      head_id — MAX(transcript_id) carrying a vector
      table_max_id — MAX(transcripts.id)
      indexed_source — "matrix_header" (the .npy snapshot, exact for the
        head it was built at) or "count" (blob COUNT(*), see counted_at)
      as_of — mtime of the persisted matrix pair (the vector snapshot date)
      matrix — "ready" when the .npy pair for head_id exists, else "absent"
      fingerprint_match — stored vectors came from the CURRENT model (None
        when the model files are absent, so there is nothing to compare)
      backfill — state/detail/cursor/cycle_max/lock for the embed queue

    `refresh` re-reads the fallback COUNT(*) as well.
    """
    from services import archive_embed  # lazy: onnxruntime stays out of boot

    db_key = str(_db_path())
    index: dict[str, Any] = {
        "indexed": 0,
        "indexed_source": "unknown",
        "counted_at": None,
        "transcripts": 0,
        "coverage_fraction": 0.0,
        "missing": 0,
        "head_id": 0,
        "table_max_id": 0,
        "as_of": None,
        "matrix": "absent",
        "fingerprint_match": None,
        "backfill": {"state": "unknown", "detail": "backfill state unknown"},
    }
    try:
        transcripts = int(query("SELECT COUNT(*) AS n FROM transcripts")[0]["n"])
        head_id = int(query(
            "SELECT COALESCE(MAX(transcript_id), 0) AS mx FROM transcript_embeddings"
        )[0]["mx"])
        table_max = int(query(
            "SELECT COALESCE(MAX(id), 0) AS mx FROM transcripts"
        )[0]["mx"])
        indexed = _embedding_count_from_matrix(head_id)
        counted_at: Optional[str] = None
        if indexed is None:
            indexed, counted_at = _vector_count_cached(db_key, refresh)
            indexed_source = "count"
        else:
            indexed_source = "matrix_header"
        pair = _matrix_snapshot_at(head_id)
        # `ready` mirrors the reader, not the exact stamp: a snapshot at or
        # below the head is what `_embed_matrix` loads. The presence of the
        # ids file is the commit marker (`_save_embed_matrix` writes matrix,
        # then scales, then ids), so ids+mat means the triple is complete.
        matrix_ready = pair is not None
        as_of = None
        if matrix_ready:
            from datetime import datetime, timezone

            as_of = datetime.fromtimestamp(
                pair[1].stat().st_mtime, tz=timezone.utc
            ).isoformat(timespec="seconds")
        index = {
            "indexed": indexed,
            "indexed_source": indexed_source,
            "counted_at": counted_at,
            "transcripts": transcripts,
            "coverage_fraction": (
                round(indexed / transcripts, 4) if transcripts else 0.0
            ),
            "missing": max(0, transcripts - indexed),
            "head_id": head_id,
            "table_max_id": table_max,
            "as_of": as_of,
            "matrix": "ready" if matrix_ready else "absent",
            "fingerprint_match": None,
            "backfill": _backfill_state(transcripts, indexed, head_id, table_max),
        }
    except (sqlite3.Error, OSError):
        logger.debug("archive_db: semantic index state unavailable", exc_info=True)

    fingerprint = archive_embed.embed_fingerprint()
    available = archive_embed.model_available()
    if available:
        reason = None
    elif fingerprint is None:
        reason = SEMANTIC_EMBEDDER_MISSING
    else:
        reason = SEMANTIC_EMBEDDER_UNLOADABLE
    stored_fp: Optional[str] = None
    try:
        row = query("SELECT value FROM semantic_meta WHERE key = 'embed_fingerprint'")
        stored_fp = row[0]["value"] if row else None
    except sqlite3.Error:
        pass
    # None = the current model files cannot be fingerprinted, so a stored
    # vector-space stamp cannot be compared (not the same as "mismatched").
    index["fingerprint_match"] = (stored_fp == fingerprint) if fingerprint else None
    return {
        "available": available,
        "reason": reason,
        "model": archive_embed.MODEL_ID,
        "model_fingerprint": fingerprint,
        "index": index,
    }


def _newest_matrix_pair_at_or_below(mx: int) -> Optional[tuple[Path, Path, Path]]:
    """The newest persisted (ids, mat, scale) snapshot whose head id is <= `mx`.

    The pair is a snapshot of the corpus at one head. A later row id has no
    vector in it, which is exactly what the scope intersect handles; what must
    never happen is a query paying to rebuild the whole matrix because the
    queue added a segment two seconds ago.

    `scale` is returned whether or not it exists: a float32 pair written before
    the int8 cutover has none, and `_embed_matrix` needs to see that pair so it
    can serve it once more while the migration converts it."""
    dbp = Path(_db_path())
    best: Optional[tuple[int, Path, Path, Path]] = None
    for ids_p in dbp.parent.glob(f".{dbp.name}.embeddings.*.ids.npy"):
        try:
            head = int(ids_p.name.split(".")[-3])
        except (IndexError, ValueError):
            continue
        if head > mx:
            continue
        mat_p = dbp.parent / ids_p.name.replace(".ids.npy", ".mat.npy")
        if not mat_p.exists():
            continue
        scale_p = dbp.parent / ids_p.name.replace(".ids.npy", ".scale.npy")
        if best is None or head > best[0]:
            best = (head, ids_p, mat_p, scale_p)
    return (best[1], best[2], best[3]) if best else None


def _matrix_snapshot(mx: int) -> Optional[tuple[Path, Path, Path]]:
    """The snapshot a load at `mx` will actually read.

    ONE resolver for the cache key and the reader: the pair named for `mx` when it
    exists, else the newest pair at or below it. Two resolvers is how a key comes
    to name a pair the load never touches. None means nothing is on disk and the
    caller must rebuild from the blob column."""
    ids_p, mat_p, scale_p = _embed_matrix_paths(mx)
    if ids_p.exists() and mat_p.exists():
        return ids_p, mat_p, scale_p
    return _newest_matrix_pair_at_or_below(mx)


def _embed_matrix_key(mx: int) -> tuple:
    """The cache identity of the corpus matrix, and the fix for a measured stutter.

    THE KEY IS THE SNAPSHOT ON DISK, NOT THE MOVING HEAD (measured 2026-11-16).
    Keying it on `mx` made the embed queue's own inserts — a new vector every few
    seconds — change the key, so the next `_semantic_search` or backfill batch
    re-mapped the 15.7 MB ids index and the 754 MB int8 matrix and re-faulted
    their pages: bursts of 55-80 MB read at exactly 4 096 bytes per operation
    every ~4 s, measured against `.archive.db.embeddings.<head>.{ids,mat}.npy`
    on the H: volume (36 ms per op) — the stutter this project paid for.

    A pair at or below the head is a VALID snapshot (see `_embed_matrix_paths`
    and the scope intersect in `_semantic_search`), so the files' own identity is
    what must invalidate the cache: a re-saved pair gets a new head, mtime and
    size. Resolving the pair costs one listdir (19 entries, 0.0 ms measured here).
    """
    from services import archive_embed  # lazy: keeps onnxruntime out of boot

    pair = _matrix_snapshot(mx)
    if pair is not None:
        # THE HEAD IS IN THE FILE NAME (`.archive.db.embeddings.<head>.ids.npy`), so
        # the three paths ARE the snapshot's identity: a re-save at a newer head is
        # a new name and invalidates by itself. Statting them (mtime/size) was tried
        # and REMOVED the same hour: the pair is rewritten while the app runs, so a
        # stat that raced the replace produced a different key and forced a 754 MB
        # re-map with no new content. An in-place rewrite at the SAME head (the int8
        # migration) is safe to miss: the live mmap pins the old file, the conversion
        # is caught by the dtype check in `_embed_matrix`, and the next save writes a
        # new head name.
        return (str(_db_path()), "pair", tuple(str(p) for p in pair),
                archive_embed.embed_fingerprint())
    # No persisted pair yet: the rebuild path reads the blob column, so the live
    # head IS the identity that matters.
    return (str(_db_path()), "rows", mx, archive_embed.embed_fingerprint())


def _embed_matrix() -> tuple[object, object, object]:
    """(sorted transcript_ids, int8 matrix, per-row scales) — lazy corpus cache.

    Loads the persisted triple when the snapshot is usable, else builds it from
    the blob column and saves that. The matrix stays MMAP'd: a RAM copy of the
    corpus is exactly what wedged the frozen build (MemoryError thrash → the
    listener hung past 300s), and `_score_int8` reads the mapped pages lazily.
    The mmap pins the .npy file until the cache is replaced; the stale-file
    cleanup skips the live triple and any unlink of a file this process still
    maps raises, which is caught. The caller handles an empty corpus (never
    None).

    A float32 triple (the pre-int8 on-disk form) is served ONCE from its mmap
    and a background migration is started; every later load gets int8. That is
    the whole backward-compatibility budget: one bounded, resumable conversion
    (`migrate_matrix_to_int8`), not a second steady-state format."""
    global _embed_matrix_cache
    import numpy as np

    mx = int(query(
        "SELECT COALESCE(MAX(transcript_id), 0) AS mx FROM transcript_embeddings"
    )[0]["mx"])
    # The embed-model fingerprint is part of the key: after a model swap the
    # corpus vectors are re-embedded (same ids, new values), so a matrix
    # cached under the old model must never be served.
    key = _embed_matrix_key(mx)
    hit = _embed_matrix_cache
    if hit is not None and hit[0] == key:
        return hit[1], hit[2], hit[3]
    with _embed_matrix_lock:
        hit = _embed_matrix_cache
        if hit is not None and hit[0] == key:
            return hit[1], hit[2], hit[3]
        ids, mat, scales = None, None, None
        ids_p, mat_p, scale_p = _embed_matrix_paths(mx)
        # A pair whose head is the CURRENT max is what we want, but the queue
        # writes new vectors every few seconds, so demanding exact equality
        # missed every time: measured 2026-11-10, the .npy pair on disk was at
        # head 2 838 935 while MAX(transcript_id) had already moved, and the
        # fallback below rebuilt 1.96M blobs into RAM — 3.31 GB resident, then
        # 7.56 GB during one search, on a box whose commit charge is 51 GB.
        # ANY pair at or below the current max is a valid snapshot: ids above
        # its head simply have no vector there yet (the scope intersect below
        # drops them), and the next background pass eventually re-saves.
        resolved = _matrix_snapshot(mx)
        if resolved is not None:
            ids_p, mat_p, scale_p = resolved
        legacy = False
        try:
            if ids_p.exists() and mat_p.exists():
                ids = np.load(ids_p, mmap_mode="r")
                mat = np.load(mat_p, mmap_mode="r")
                # Shape check: three files are one snapshot, and a crash
                # between two replaces must degrade to a rebuild, not to a
                # scan over misaligned rows.
                if len(ids) != int(mat.shape[0]):
                    ids, mat, scales = None, None, None
                elif getattr(mat, "dtype", None) == np.int8:
                    scales = np.load(scale_p, mmap_mode="r") if scale_p.exists() else None
                    if scales is None or len(scales) != int(mat.shape[0]):
                        ids, mat, scales = None, None, None
                else:
                    legacy = True  # float32 pair: serve it, convert it in the background
        except Exception:
            ids, mat, scales = None, None, None
        if legacy and mat is not None and int(mat.shape[0]) >= _SEMANTIC_MIGRATE_MIN_ROWS:
            _spawn_matrix_migration()
        if ids is None:
            rows = query(
                "SELECT transcript_id, vec FROM transcript_embeddings "
                "WHERE vec IS NOT NULL"
            )
            if rows:
                ids_arr = np.fromiter(
                    (r["transcript_id"] for r in rows), dtype=np.int64, count=len(rows)
                )
                order = np.argsort(ids_arr)
                ids = ids_arr[order]
                mat = np.frombuffer(
                    b"".join(r["vec"] for r in rows), dtype="<f4"
                ).reshape(len(rows), -1)
                mat = np.ascontiguousarray(mat[order])
                mat, scales = _save_embed_matrix(ids, mat, ids_p, mat_p, scale_p)
            else:
                ids = np.empty(0, dtype=np.int64)
                mat = np.empty((0, 0), dtype=np.int8)
                scales = np.empty(0, dtype=np.float32)
            try:
                for stale in Path(_db_path()).parent.glob(
                    f".{Path(_db_path()).name}.embeddings.*.npy"
                ):
                    if str(stale) not in (str(ids_p), str(mat_p), str(scale_p)):
                        stale.unlink(missing_ok=True)
            except Exception:
                logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)  # disk cache is best-effort; RAM cache still serves
        _embed_matrix_cache = (key, ids, mat, scales)
        return ids, mat, scales


def _score_int8(mat: object, scales: object, qv: object, idx: object = None) -> object:
    """Cosine scores over the int8 matrix — chunked, no full float32 copy.

    Per chunk: the mmap slice converts to float32 (touching only those pages),
    one BLAS gemv over the 384-dim query, and the ROW SCALES then multiply the
    n-float score vector instead of the matrix. A 16 384-row chunk is 25 MB of
    float32, so the resident working set is one chunk plus the 7.9 MB score
    vector; dequantising the whole matrix would have moved the same 3.02 GB
    page-in into RAM rather than removing it."""
    import numpy as np

    qf = np.asarray(qv, dtype=np.float32)
    n = int(mat.shape[0])
    if idx is None:
        dots = np.empty(n, dtype=np.float32)
        for i in range(0, n, _DEQUANT_CHUNK_ROWS):
            j = min(i + _DEQUANT_CHUNK_ROWS, n)
            dots[i:j] = mat[i:j].astype(np.float32) @ qf
        return _dequantise_scores(dots, scales)
    pos = np.asarray(idx, dtype=np.int64)
    dots = np.empty(len(pos), dtype=np.float32)
    # `pos` is ascending (np.searchsorted over the sorted ids), so the gather
    # walks the matrix forward and the page cache still helps.
    for i in range(0, len(pos), _DEQUANT_CHUNK_ROWS):
        j = min(i + _DEQUANT_CHUNK_ROWS, len(pos))
        rows = pos[i:j]
        dots[i:j] = mat[rows].astype(np.float32) @ qf
    return _dequantise_scores(dots, np.asarray(scales)[pos])


def _matmul_scores(mat: object, qv: object, idx: object = None, scales: object = None) -> object:
    """Cosine scores for the scope slice.

    int8 is the shipped on-disk form and goes through `_score_int8`; float32 is
    reachable only while a pair still awaits the one-time migration, and keeps
    the mmap'd BLAS matmul it always had."""
    import numpy as np

    if getattr(mat, "dtype", None) == np.int8:
        if scales is None:
            raise ValueError("an int8 matrix cannot be scored without its per-row scales")
        return _score_int8(mat, scales, qv, idx)
    sub = mat if idx is None else np.asarray(mat)[idx]
    return np.asarray(sub) @ np.asarray(qv)


def _semantic_noise(text: Optional[str]) -> bool:
    """True when a transcript row carries no meaningful words.

    ASR censorship/profanity masking leaves placeholder rows like
    '[&nbsp;__&nbsp;]', event tags ('Ã,', '[ ]') or punctuation runs. They
    embed to a dense, generic region (XLM-R special-token space) and rank
    near MANY queries, so they would pollute the semantic candidate pool —
    the FTS lexical passes never match them (no real tokens), but the
    cosine scan does. Rows with at least one 2+ char word token are real
    content and kept ('[risadas]' is a meaningful laugh marker)."""
    t = re.sub(r"&[a-z]+;", " ", str(text or ""))  # strip HTML entities (nbsp)
    return not [w for w in re.findall(r"[^\W_]+", t) if len(w) >= 2]


def _semantic_query_text(q: str) -> str:
    """Corpus-spelling-corrected query for embedding.

    e5 embeds the raw spelling; a typo'd or ASR-mangled token ("preato",
    "recita") yields a weaker vector than the corpus form ("preto",
    "receita"). Every query token ABSENT from the transcript vocab is
    replaced by its closest conservative expansion — a dist-0 variant
    (fold/digraph-equal) or a dist-1 true typo sharing the 3-char prefix
    or consonant skeleton. Intent-preserving by construction: 'molho' is
    never rewritten to the corpus word 'olho' (dist 1 but no prefix/
    skeleton bridge), and tokens present in the corpus are left untouched
    (they are already the intended word). An unavailable vocab degrades to
    the raw query. Deterministic per vocab snapshot, so the semantic
    response cache (keyed on the raw query) stays effective on repeats."""
    tokens = q.split()
    if not tokens:
        return q
    vocab = _load_vocab("transcripts")
    if not vocab:
        return q
    merged: dict[str, int] = {}
    for bucket in vocab.values():
        for term, n in bucket:
            merged[term] = merged.get(term, 0) + n
    bigrams = _load_bigrams(["transcripts"])
    out: list[str] = []
    for tok in tokens:
        w = re.sub(r"[^\w]+", "", tok).casefold()
        if len(w) < 4 or not w.isalnum() or merged.get(w, 0) > 0:
            out.append(tok)
            continue
        best: Optional[str] = None
        for term, dist in _token_expansions(w, [vocab], bigrams, merged):
            if term == w:
                continue
            if dist == 0 or (
                dist == 1
                and (
                    w[:3] == term[:3]
                    or _consonant_skeleton(w) == _consonant_skeleton(term)
                )
            ):
                best = term
                break
        out.append(best if best is not None else tok)
    return " ".join(out)


def _merge_semantic_hits(
    lex: list[dict], sem: list[dict], limit: int
) -> list[dict]:
    """Tiered hybrid merge of lexical and semantic passes.

    Exact lexical hits (phrase/all-words, partial=False) lead — they are
    literally what the user typed — then semantic concept hits, then
    partial lexical matches. Dedupes by (platform, video_id, offset_sec)
    with the higher tier winning (a semantic hit never shadows the exact
    lexical hit of the same segment), and the per-video cap applies across
    the merged stream so one video cannot flood the concept page with
    near-identical rows."""
    exact = [h for h in lex if not h.get("partial")]
    partial = [h for h in lex if h.get("partial")]
    per_video: dict[tuple[str, str], int] = {}
    seen: set[tuple] = set()
    out: list[dict] = []
    for h in exact + sem + partial:
        key = (h["platform"], h["video_id"])
        skey = (h["platform"], h["video_id"], h.get("offset_sec"))
        if skey in seen:
            continue
        seen.add(skey)
        if per_video.get(key, 0) >= _HITS_PER_VIDEO_CAP:
            continue
        per_video[key] = per_video.get(key, 0) + 1
        out.append(h)
        if len(out) >= limit:
            break
    return out


def _compact_scope(idx, scope_ids, keep):
    """Apply `keep` to BOTH the matrix indices and the scope ids.

    `scores` is produced from the kept `idx`, so anything that indexes
    `scores` must index the kept arrays. Splitting the compaction (dropping
    rows from `idx` only) made `cand_ids` read the unfiltered `scope_ids` while
    `cand_scores` read the filtered scores: every candidate after a dropped
    middle id was attributed to the wrong transcript, silently. Kept as its own
    function so a test can prove the two arrays move together.
    """
    return idx[keep], scope_ids[keep]


def _semantic_search(
    q: str,
    fetch: int,
    *,
    platforms: list[str],
    video_id: Optional[str],
    channel: Optional[str],
    kinds: list[str],
    date_from: Optional[str],
    date_to: Optional[str],
    lang: Optional[str],
    want_yt_video: bool = False,
    status_out: Optional[dict] = None,
) -> Optional[list[dict]]:
    """Concept pass over transcript embeddings: cosine scan of the filtered
    scope with segments embedded lazily (bounded per query), ranked by
    cosine similarity alone — no second-stage model sits on top. Returns hits shaped
    like _table_search rows with score (0..1) and a 'semantic' flag, or
    None when the pass could not run.

    A None is never silent: `status_out` (when the caller passes a dict)
    gets `served: False` plus a SEMANTIC_* `reason`, so the search route can
    refuse instead of dressing lexical rows as semantic hits. An empty scope
    is a SERVED pass with zero concept matches (`served: True, matches: 0`).

    Hot path: the scope query selects ids only (no vec blobs, no text), the
    scan is a numpy BLAS matmul over the mmap'd matrix cache, and metadata
    is fetched for just the top candidates."""
    import numpy as np

    from services import archive_embed  # lazy: onnxruntime stays out of boot

    def _stop(reason: str) -> None:
        if status_out is not None:
            status_out["served"] = False
            status_out["reason"] = reason
            status_out["matches"] = 0
        return None

    def _done(hits: list[dict]) -> list[dict]:
        if status_out is not None:
            status_out["served"] = True
            status_out["reason"] = None
            status_out["matches"] = len(hits)
        return hits

    # Fail fast when the embedder is absent (this box has no ONNX model):
    # one memoized-load probe, then straight back to the caller's lexical
    # pass — before the vocab walk in _semantic_query_text, the fingerprint
    # stat chain, or any response-cache churn. model_available() re-attempts
    # per call (a model installed mid-process is picked up on the next
    # search), and after _cache_dir() got memoized the failed attempt is a
    # sub-millisecond FileNotFoundError, so the gate is cheaper than
    # negative-caching a degraded verdict would be.
    if not archive_embed.model_available():
        return _stop(SEMANTIC_EMBEDDER_UNAVAILABLE)

    # Time budget: the pass must never wedge the request path on a slow
    # box. Checked between phases only (numpy ops cannot be cancelled); an
    # expired deadline degrades to pure lexical instead of returning a
    # half-ranked result. Budget expiry is NOT cached — the next attempt may
    # succeed warm. (An absent model never reaches this line: the gate above
    # already short-circuits it at zero cost.)
    deadline = time.monotonic() + _SEMANTIC_TIME_BUDGET_S

    def _over_budget() -> bool:
        return time.monotonic() > deadline

    # Whole-pass response cache: identical params within the TTL return the
    # previous hit list (deep-copied — callers mutate hits, e.g. the
    # _attach_platforms pass). Key carries the model callable AND its file
    # fingerprint, so a session that swaps models (or re-exports a model
    # file) never reuses stale vectors.
    efp = archive_embed.embed_fingerprint()
    # Query spelling is corrected against the corpus vocab before embedding
    # (deterministic given q, so the cache stays effective on repeat
    # submits; both the raw and corrected forms ride in the key).
    q_embed = _semantic_query_text(q)
    resp_key = (
        q, q_embed, tuple(platforms), video_id, channel, tuple(kinds),
        date_from, date_to, lang, fetch, efp,
        archive_embed.embed_query,
    )
    cached = _semantic_resp_cache.get(resp_key)
    if cached is not None:
        if time.monotonic() - cached[0] <= _SEMANTIC_RESP_TTL_S:
            return _done([dict(h) for h in cached[1]])
        _semantic_resp_cache.pop(resp_key, None)

    qkey = (q_embed, efp, archive_embed.embed_query)
    qv = _embed_query_cache.get(qkey)
    if qv is None:
        if _over_budget():
            return _stop(SEMANTIC_TIME_BUDGET)
        raw = archive_embed.embed_query(q_embed)
        if raw is None:
            return _stop(SEMANTIC_QUERY_EMBED_FAILED)
        qv = np.asarray(raw).reshape(-1).copy()  # (1, dim) -> (dim,)
        if len(_embed_query_cache) >= _EMBED_QUERY_CACHE_MAX:
            _embed_query_cache.popitem(last=False)
        _embed_query_cache[qkey] = qv

    # Bounded lazy backfill: only when the corpus grew past the last
    # embedded id (new transcripts always get higher ids). Full scan is
    # gated on that cheap MAX comparison, so steady state never pays it.
    mx_emb = int(query(
        "SELECT COALESCE(MAX(transcript_id), 0) AS mx FROM transcript_embeddings"
    )[0]["mx"])
    mx_tr = int(query("SELECT COALESCE(MAX(id), 0) AS mx FROM transcripts")[0]["mx"])
    # Model-version check: stored vectors carry the fingerprint of the
    # embedder that produced them. A missing/mismatched stamp means the
    # corpus was embedded by another model (or before fingerprinting) —
    # those vectors live in a different space, so the whole corpus is
    # re-embedded in bounded batches and the disk/RAM matrix caches are
    # invalidated first.
    stored_fp: Optional[str] = None
    fp_row = query("SELECT value FROM semantic_meta WHERE key = 'embed_fingerprint'")
    if fp_row:
        stored_fp = fp_row[0]["value"]
    # Only a PRESENT stamp can disagree. An archive that has never been stamped
    # (fresh db, tests, a corpus embedded before fingerprinting) is not "stale":
    # its vectors are whatever its own writes produced, and the first backfill
    # pass stamps them. Refusing on `None != efp` blanked semantic search on
    # every fresh archive.
    model_stale = bool(stored_fp) and stored_fp != efp
    if model_stale and efp is not None:
        # Two failure modes lived here, both measured 2026-11-10 on the real
        # archive (3.9M segments awaiting a vector): the request path UNLINKED
        # the 3 GB matrix cache, and it re-embedded 2 000 segments from the
        # first rows of `transcripts` — the same 2 000 rows on every query,
        # whether or not they already carried a vector — and the answer was
        # `search_timeout` at 30-49 s. A mismatched stamp means every stored
        # vector lives in another space, so there is nothing to rank: say so
        # once, cheaply, and let a re-embed be a deliberate background job
        # (`scripts/repair-embed-fingerprint.py` measures whether the vectors
        # actually disagree before anyone pays for 5.8M embeddings).
        return _stop(SEMANTIC_MODEL_CHANGED)
    # Inline backfill stays, but ONLY in the steady state. A segment that was
    # just transcribed should be searchable on the next query, and with a short
    # backlog one ONNX batch (128 texts, ~0.15 s) makes that true.
    #
    # It must not run against a real backlog. MEASURED 2026-11-10 on this
    # archive (3.9M segments awaiting a vector, cursor at 2 831 783):
    # `missing_embedding_segments(128)` cost 7.3 s in the SQL alone — the
    # NOT EXISTS scan is over millions of rows — before a single embedding ran,
    # so the 12 s budget was gone and the route answered `search_timeout` at
    # 30-49 s. Above this threshold the paced background loop
    # (`app.py` -> `_embed_backfill_guarded`, 150 ms per 128 segments, 20k per
    # boot) is the only writer and an interactive query is a pure read.
    #
    # THE PROXY UNDERCOUNTS, SO IT IS NO LONGER THE GATE (2026-11-15). `mx_tr -
    # mx_emb` is a LOWER BOUND: it only counts rows whose id exceeds the highest
    # embedded id, so a corpus with mid-range gaps reports less than it has —
    # measured on this archive as 5 513 956 against a true `NOT EXISTS` count of
    # 6 089 141, a 575 410 shortfall. Over the threshold the answer is unchanged
    # (both are far above 5 000), but under it a real backlog could read as small
    # and pay the 7.3 s scan on an interactive query, which is the very failure
    # this gate exists to prevent. The gate now asks the question it means: the
    # EXACT missing count, when the cheap lower bound is small enough for the
    # answer to matter. `count(*)` is 75 ms and `count(id > emb_head)` is 749 ms
    # on this archive, so the exact probe runs only in the regime where a wrong
    # answer is expensive and a right one is affordable.
    backlog_lower_bound = max(0, mx_tr - mx_emb)
    backlog = backlog_lower_bound
    if backlog_lower_bound <= _EMBED_INLINE_MAX_BACKLOG:
        # The cheap bound says "small", so a MISS here is a real cost: pay one
        # exact count instead of trusting an estimate that can only be low.
        try:
            backlog = int(query(
                "SELECT COUNT(*) AS n FROM transcripts t "
                "WHERE NOT EXISTS (SELECT 1 FROM transcript_embeddings e "
                "WHERE e.rowid = t.id)"
            )[0]["n"])
        except Exception:  # noqa: BLE001 - a count must never break a search
            logger.debug("semantic backlog count failed", exc_info=True)
            backlog = backlog_lower_bound
    if 0 < backlog <= _EMBED_INLINE_MAX_BACKLOG:
        missing = missing_embedding_segments(_EMBED_LAZY_CAP)
        if missing:
            if _over_budget():
                return _stop(SEMANTIC_TIME_BUDGET)
            vecs = archive_embed.embed_texts([r["text"] for r in missing], "passage: ")
            if vecs is None:
                return _stop(SEMANTIC_PASSAGE_EMBED_FAILED)
            for r, v in zip(missing, vecs):
                set_transcript_embedding(r["transcript_id"], v.astype("<f4").tobytes())
            advance_embed_cursor(int(missing[-1]["transcript_id"]))

    if _over_budget():
        return _stop(SEMANTIC_TIME_BUDGET)
    try:
        ids, mat, scales = _embed_matrix()
    except Exception:  # noqa: BLE001 - an unloadable matrix is reported, never raised
        logger.debug("archive_db: embed matrix unavailable", exc_info=True)
        return _stop(SEMANTIC_MATRIX_UNAVAILABLE)
    if len(ids) == 0:
        return _stop(SEMANTIC_EMPTY_INDEX)
    if _over_budget():
        return _stop(SEMANTIC_TIME_BUDGET)

    # Scope ids: every matching transcript that has a vector. Unfiltered
    # searches (the common case) reuse the matrix ids — no per-query scan.
    if not (platforms or video_id or channel or kinds or date_from or date_to or lang):
        scope_ids = ids
    else:
        if _over_budget():
            return _stop(SEMANTIC_TIME_BUDGET)
        # LEFT JOIN videos, matching the lexical passes: transcript rows
        # whose video was never indexed stay in scope when only segment-
        # native filters (platform/video_id/lang) are active; video-backed
        # filters (channel/kind/date) exclude them exactly as the lexical
        # WHERE fragments do (NULL video columns never match).
        sql = (
            "SELECT t.id AS id FROM transcripts t "
            "JOIN transcript_embeddings e ON e.transcript_id = t.id "
            "LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id "
            "WHERE 1=1"
        )
        params: list[Any] = []
        parts: list[str] = []
        _append_content_filters(
            parts, params, platforms=platforms, video_id=video_id, channel=channel,
            kinds=kinds, date_from=date_from, date_to=date_to, lang=lang,
            want_yt_video=want_yt_video,
        )
        if parts:
            sql += " AND " + " AND ".join(parts)
        # STREAM the ids into the array instead of materialising one
        # `sqlite3.Row` per matching segment. MEASURED 2026-11-14 (audit): a
        # broad filter (`platform=youtube`, `source=transcript`) matches
        # millions of segments, so `[r["id"] for r in query(sql)]` built a
        # multi-hundred-MB list of Row objects before any bounding ran, and
        # `_SEMANTIC_TIME_BUDGET_S` only checks BETWEEN phases so it could not
        # interrupt the allocation. The int64 array this produces is 8 bytes
        # per id; the Row list was ~100.
        scope_ids = _query_id_array(sql, params)

    if len(scope_ids) == 0:
        return _done([])  # the pass ran; nothing in scope has a vector
    if scope_ids is ids:
        # Full-corpus scope: score the matrix directly (indexing would copy
        # 3 GB of float32 for zero benefit; `_score_int8` walks it in chunks).
        scores = _matmul_scores(mat, qv, scales=scales)
    else:
        idx = np.searchsorted(ids, scope_ids)
        # The SQL scope joins on "has a vector NOW", which can name ids newer
        # than the in-memory snapshot's head. Those have no row in `ids`, so
        # they cannot be scored — drop them instead of refusing the whole
        # query (a single new vector used to degrade every filtered search).
        keep = (idx < len(ids)) & (ids[np.minimum(idx, len(ids) - 1)] == scope_ids)
        # `scope_ids` MUST be compacted with `idx`: it is indexed below by
        # `order`, whose indices address the POST-filter `scores`. Leaving the
        # unfiltered array here attributes every score to a different
        # transcript the moment a dropped id is not trailing — and a middle
        # gap is exactly the state the embed rewalk repairs (audit 2026-11-14).
        idx, scope_ids = _compact_scope(idx, scope_ids, keep)
        if idx.size == 0:
            return _done([])  # every vector in scope is newer than the snapshot
        scores = _matmul_scores(mat, qv, idx=idx, scales=scales)
    if _over_budget():
        return _stop(SEMANTIC_TIME_BUDGET)
    order = np.argsort(-scores)
    top_n = min(max(fetch * 2, 30), _SEMANTIC_CAND_CAP)
    cand_ids = [int(scope_ids[int(i)]) for i in order[:top_n]]
    cand_scores = [float(scores[int(i)]) for i in order[:top_n]]
    if not cand_ids:
        return _done([])
    rows = query(
        "SELECT t.id AS transcript_id, t.platform, t.video_id, t.start_sec, "
        "t.text, t.lang AS lang, v.channel, "
        "COALESCE(NULLIF(v.original_title, ''), v.title) AS title, "
        "v.started_at AS date, v.kind AS video_kind, v.channel_language AS channel_language "
        "FROM transcripts t "
        "LEFT JOIN videos v ON v.platform = t.platform AND v.video_id = t.video_id "
        f"WHERE t.id IN ({','.join('?' * len(cand_ids))})",
        cand_ids,
    )
    by_id = {r["transcript_id"]: dict(r) for r in rows}
    # Placeholder/empty rows ('[&nbsp;__&nbsp;]', 'Ã,') are semantically
    # empty — they embed to a dense region and rank near many queries, so
    # they never enter the candidate pool (see _semantic_noise).
    cand = []
    keep = []
    for i, s in zip(cand_ids, cand_scores):
        r = by_id.get(i)
        if r is not None and not _semantic_noise(r["text"]):
            cand.append(r)
            keep.append(s)
    cand_scores = keep
    # Candidate order IS the cosine order, descending — no second-stage
    # model reorders it (the removed cross-encoder was English-trained: on
    # pt-BR queries it ranked junk above real matches, e.g. 'estratagema
    # magnam' 0.974 over 'queimada estranha' 0.28 for 'estranheza'; for
    # 'vale da estranheza' it demoted 0.90 cosine hits to 0.26). The
    # multilingual e5 cosine ranking stands as-is.
    out: list[dict] = []
    per_video: dict[tuple[str, str], int] = {}
    for cos, r in zip(cand_scores, cand):
        key = (r["platform"], r["video_id"])
        if per_video.get(key, 0) >= _HITS_PER_VIDEO_CAP:
            continue
        per_video[key] = per_video.get(key, 0) + 1
        out.append({
            "kind": "transcript",
            "platform": r["platform"],
            "video_id": r["video_id"],
            "offset_sec": r["start_sec"],
            "text": r["text"],
            "score": cos,
            "lang": r["lang"],
            "channel": r["channel"],
            "title": r["title"],
            "date": r["date"],
            "video_kind": r["video_kind"],
            "channel_language": r["channel_language"],
            "semantic": True,
        })
        if len(out) >= max(fetch * 3, 3):
            break
    # The lexical passes hide a mismatched-family row only when a channel-family
    # row sits at the same position (see _channel_lang_exclusion). This pass has
    # no SQL row filter, and the duplicate it used to hide is collapsed by the
    # identical-text pass right below, so the family filter is gone: a
    # mismatched-family row that is the ONLY copy of its content stays
    # searchable (1 323 880 rows were unreachable before 2026-11-09).
    # Duplicate caption rows (re-fetched VTTs) embed identically and used
    # to rank as repeated hits ('Esther fênix' twice at 0.619 for
    # 'estranheza') — collapse them like the lexical merge does.
    out = _collapse_transcript_dupes(out)
    if len(_semantic_resp_cache) >= _SEMANTIC_RESP_CACHE_MAX:
        _semantic_resp_cache.popitem(last=False)
    _semantic_resp_cache[resp_key] = (time.monotonic(), [dict(h) for h in out])
    return _done(out)


# Channel-slug cache for the channel_hint query understanding: (loaded_at,
# db_path, content_stamp, {lower_slug: stored_slug}); TTL 300s mirrors the
# vocab cache. Reloads when the resolved DB path changed (test modules rebind
# VODRIP_ARCHIVE_DB) or when videos.content stamp moved — the test suites
# share one process-wide DB (last module-level env override wins), so a
# TTL-only cache would silently serve another module's slugs.
_CHANNEL_SLUG_TTL_S = 300.0
_channel_slug_lock = threading.Lock()
_channel_slug_cache: tuple[float, str, tuple[int, Optional[str]], dict[str, str]] = (
    0.0, "", (0, None), {},
)


def _videos_stamp() -> tuple[int, Optional[str]]:
    """(row count, max updated_at) — cheap content fingerprint for caches."""
    row = query("SELECT COUNT(*) AS n, MAX(updated_at) AS at FROM videos")[0]
    return row["n"], row["at"]


def _channel_hint_for(q: str) -> Optional[str]:
    """First-token channel slug match, or None.

    Fires for ≥2-token queries (scope + strip the leading slug) and for
    single-token queries that ARE a channel slug (scope only — the caller
    keeps the token, so 'gaveta' matches 'gaveta' inside the Gaveta
    channel's content instead of every drawer mention in the archive).
    Returns the slug exactly as stored in videos.channel so the UI can
    render a canonical chip."""
    tokens = q.split()
    if not tokens:
        return None
    first = tokens[0].lower()
    global _channel_slug_cache
    with _channel_slug_lock:
        now = time.monotonic()
        loaded_at, db_path, stamp, slugs = _channel_slug_cache
        if (
            now - loaded_at >= _CHANNEL_SLUG_TTL_S
            or db_path != str(_db_path())
            or stamp != _videos_stamp()
        ):
            slugs = {}
            for r in query("SELECT DISTINCT lower(channel) AS slug, channel FROM videos"):
                slugs.setdefault(r["slug"], r["channel"])
            _channel_slug_cache = (now, str(_db_path()), _videos_stamp(), slugs)
    return slugs.get(first)


# --- fuzzy expansion (FTS5 vocab) -------------------------------------------
# Query tokens are expanded with close vocabulary matches so typos still hit
# ("arthur" finds "artur"). The vocab is read once per table via fts5vocab
# (works on external-content tables — verified) and cached in memory for
# _VOCAB_TTL_S; per-token expansions are cached the same way. Everything
# degrades to the exact token pattern on failure.

_VOCAB_MAX_TOKENS = 25_000
# 30 min for the vocab snapshot itself: a reload bumps _vocab_generation and
# that stamp is what invalidates the per-token expansion cache (no TTL there —
# an unchanged vocabulary means an unchanged expansion). Restart or material
# corpus growth still refreshes it promptly.
_VOCAB_TTL_S = 1800.0
# Disk snapshot of the vocab (pickle beside the DB): the fts5vocab GROUP BY
# costs ~0.5-1s per table on a fresh process — the dominant cold-search tax
# after a backend restart. The snapshot is keyed by the content row count
# and a TTL, so chat growth or an hour of uptime still rebuilds it.
_VOCAB_DISK_TTL_S = 3600.0
_TOKEN_EXPAND_CAP = 12
_MAX_EXPANDED_TERMS = 64
# R3/R2 tuning: dist>=1 expansions above the merged corpus frequency are
# dropped (chat-spam noise); short rare tokens unlock tier-0 prefix
# expansion (gate on the token's own merged freq, at most _TOKEN_PREFIX_CAP
# terms, ranked by frequency).
_SUPPRESS_DIST1_FREQ = 1000
_PREFIX_GATE_FREQ = 300
_TOKEN_PREFIX_CAP = 8

_vocab_lock = threading.Lock()
# content table -> (loaded_at_monotonic, {token_len: [(term, freq), ...]}, row_count)
# (db_path, loaded_at, by_len, row_count) per table — db_path guards against
# test suites rebinding VODRIP_ARCHIVE_DB mid-process.
_vocab_cache: dict[str, tuple[str, float, dict[int, list[tuple[str, int]]], int]] = {}
# query token -> ((db path, vocabulary generation), expansion). The expansion
# is a pure function of the token and the vocabulary, so a generation stamp is
# the exact invalidation contract — the same shape _titles_fold_cache uses.
# A clock-based TTL threw away still-valid results and re-paid the fuzzy walk.
_token_cache: dict[str, tuple[tuple[str, int], list[tuple[str, int]]]] = {}
_vocab_generation: dict[str, int] = {}
# tables with a background vocab rebuild in flight (search-latency guard)
_vocab_rebuild_pending: set[str] = set()


def _vocab_disk_path(table: str) -> str:
    dbp = str(_db_path())
    return os.path.join(os.path.dirname(dbp), f".{os.path.basename(dbp)}.vocab.{table}.pkl")


def _load_vocab_disk(table: str) -> Optional[tuple[int, dict[int, list[tuple[str, int]]]]]:
    """Read the pickled vocab snapshot if fresh. Best-effort: any failure
    degrades to the GROUP BY rebuild.

    Returns (saved_row_count, by_len): validity is TTL AND the content
    row count the snapshot was built from — the caller compares it with
    the current COUNT(*) (a cheap indexed scan, same gate the warm path
    uses) so a corpus that grew since the snapshot never serves a vocab
    missing the new words. Old 2-tuple pickles unpickle as a length error
    and degrade to a rebuild."""
    try:
        path = _vocab_disk_path(table)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            saved_at, saved_rows, by_len = pickle.load(fh)
        if time.time() - saved_at > _VOCAB_DISK_TTL_S:
            return None
        return int(saved_rows), by_len
    except Exception as _swallowed:
        logger.debug("vocabulary disk cache unreadable: %s", _swallowed)
        return None


def _save_vocab_disk(
    table: str, row_count: int, by_len: dict[int, list[tuple[str, int]]]
) -> None:
    """Persist the snapshot (with the content row count it was built from)
    for the next process. Best-effort: a failed write (read-only dir, disk
    full) only costs the next process a rebuild."""
    try:
        path = _vocab_disk_path(table)
        with open(path, "wb") as fh:
            pickle.dump((time.time(), int(row_count), by_len), fh, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        logger.debug("archive_db: swallowed in a best-effort path", exc_info=True)


def _load_vocab(table: str) -> Optional[dict[int, list[tuple[str, int]]]]:
    """Top-N FTS5 tokens for one content table, bucketed by length.

    Reads the index vocabulary through an fts5vocab virtual table (verified
    to work on these external-content indexes) and keeps the ~25k most
    frequent tokens in memory for _VOCAB_TTL_S. The cache reloads when the
    content table has grown by _VOCAB_REBUILD_MIN_GROWTH rows since the last
    load — chat spam arriving between searches would otherwise skew the
    top-25k ranking and push content words out of the expansion vocabulary.
    Returns None when the vocab is unavailable so callers fall back to exact
    matching."""
    now = time.monotonic()
    # Read the snapshot and LEAVE the lock before touching the DB. The
    # freshness probe used to be `SELECT COUNT(*)` over the whole content
    # table (5.8M transcripts / 25.5M messages on the live archive; measured
    # 3 595 ms on messages) and _vocab_lock is the global that every
    # concurrent search must take: holding it across the COUNT serialised the
    # entire search path behind one scan, once per _ROWCOUNT_TTL_S per table.
    # It is now the O(1) rowid watermark (_table_watermark). The
    # key/provider pair is copied out so a racing rebuild can only replace
    # the cache entry, never mutate what this caller returned.
    with _vocab_lock:
        hit = _vocab_cache.get(table)
        if hit is not None and (now - hit[1] >= _VOCAB_TTL_S or hit[0] != str(_db_path())):
            hit = None
        stale = hit[2] if hit is not None else None
        cached_rows = hit[3] if hit is not None else None
    if stale is not None:
        if _table_watermark(table) - cached_rows < _VOCAB_REBUILD_MIN_GROWTH:
            return stale
        # Corpus grew materially since the snapshot (live chat lands between
        # searches): serve the STALE vocab right now — the rebuild is a
        # 25k-row GROUP BY worth ~600ms on a 200k-message archive and must
        # never sit in the search response — and refresh in the background.
        # The generation bump on completion invalidates per-token
        # expansions, so new chat words stay reachable within a TTL, not
        # after it.
        _kick_vocab_rebuild(table, now)
        return stale
    # Cold path (new process or TTL expired): try the on-disk snapshot
    # before paying for the fts5vocab GROUP BY. Disk validity is TTL-only
    # (see _load_vocab_disk); the in-memory tuple keeps the content watermark
    # as the warm-path frequency-churn proxy.
    disk = _load_vocab_disk(table)
    if disk is not None:
        saved_rows, by_len = disk
        row_count = _table_watermark(table)
        if 0 <= row_count - saved_rows < _VOCAB_REBUILD_MIN_GROWTH:
            with _vocab_lock:
                dbp = str(_db_path())
                _vocab_generation[dbp] = _vocab_generation.get(dbp, 0) + 1
                _vocab_cache[table] = (dbp, now, by_len, row_count)
            return by_len
        # Corpus grew since the snapshot: serve the STALE snapshot right now
        # — the GROUP BY is ~0.5-1s/table and must never sit in the search
        # response — and refresh in the background. New corpus words become
        # reachable once the rebuild lands (~1s), not after the next TTL.
        _kick_vocab_rebuild(table, now)
        return by_len
    # No snapshot at all (first run ever / snapshot cleaned): serve NO vocab
    # — the query degrades to the exact-token pattern for this one search,
    # the established fallback when the vocab is unavailable — and rebuild in
    # the background so the next search is fully fuzzy.
    _kick_vocab_rebuild(table, now)
    return None


def _kick_vocab_rebuild(table: str, loaded_at: float) -> None:
    """Start one background vocab rebuild per table; no-ops when one is
    already in flight (the pending set also guards duplicate threads when
    concurrent searches observe the same staleness)."""
    with _vocab_lock:
        if table in _vocab_rebuild_pending:
            return
        _vocab_rebuild_pending.add(table)
        threading.Thread(
            target=_rebuild_vocab, args=(table, loaded_at), daemon=True
        ).start()


def _rebuild_vocab(table: str, loaded_at: float) -> None:
    """Background vocab rebuild — keeps the search request path free of the
    fts5vocab GROUP BY. One in-flight rebuild per table."""
    try:
        _load_vocab_uncached(table, loaded_at)
    except Exception:
        logger.warning("background vocab rebuild failed for %s", table, exc_info=True)
    finally:
        with _vocab_lock:
            _vocab_rebuild_pending.discard(table)


def _load_vocab_uncached(
    table: str, now: float
) -> Optional[dict[int, list[tuple[str, int]]]]:
    """The rebuild body: recreate the fts5vocab view if needed, read the
    top-N tokens bucketed by length, and store the snapshot.
    F6 guard: `table` must be a CONTENT table ("messages"/"transcripts"),
    never its FTS index ({"messages_fts", ...}) — feeding "#{table}_fts" of
    an _fts table would build "{name}_fts_fts" and create an orphaned
    broken view (the live-DB messages_fts_vocab bug). Refusing the suffix
    returns the "vocab unavailable" fallback instead of poisoning the DB.
    """
    if table.endswith("_fts"):
        logger.warning(
            "_load_vocab_uncached called with FTS table %r — refusing "
            "(vocab views are built from CONTENT tables, not their index)",
            table,
        )
        return None
    # This DDL lives on the shared WRITE connection, so it must run under
    # _lock like every other write, and it must COMMIT: pysqlite's legacy
    # isolation does not open a transaction for DDL, but the statement still
    # takes SQLite's write lock while it runs, and running it outside _lock
    # raced the writer lock with execute()'s hold. Lock order is safe: nothing
    # that holds _vocab_lock calls this (see _rebuild_vocab, which drops
    # _vocab_lock before the body), so _lock -> no _vocab_lock edge is added
    # from inside a _vocab_lock hold.
    with _lock:
        get_conn().execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {table}_vocab "
            f"USING fts5vocab({table}_fts, 'row')"
        )
        get_conn().commit()
    # Probe the watermark BEFORE the GROUP BY: a row landing between the two
    # then makes the stored mark look older than the vocab, which costs one
    # redundant rebuild later — the other order would hide real growth.
    row_count = _table_watermark(table)
    rows = query(
        f"SELECT term, SUM(cnt) AS n FROM {table}_vocab "
        "GROUP BY term ORDER BY n DESC LIMIT ?",
        (_VOCAB_MAX_TOKENS,),
    )
    by_len: dict[int, list[tuple[str, int]]] = {}
    for r in rows:
        term = r["term"]
        by_len.setdefault(len(term), []).append((term, int(r["n"])))
    with _vocab_lock:
        # Bump the per-DB generation so cached token expansions (which are
        # vocab-derived) invalidate when the corpus grows — chat ingestion
        # must make new words reachable within the TTL, not after it.
        dbp = str(_db_path())
        _vocab_generation[dbp] = _vocab_generation.get(dbp, 0) + 1
        _vocab_cache[table] = (dbp, now, by_len, row_count)
    _save_vocab_disk(table, row_count, by_len)
    return by_len


_ACCENT_FOLD = str.maketrans(
    {
        "á": "a", "à": "a", "â": "a", "ã": "a", "ä": "a", "å": "a",
        "é": "e", "è": "e", "ê": "e", "ë": "e",
        "í": "i", "ì": "i", "î": "i", "ï": "i",
        "ó": "o", "ò": "o", "ô": "o", "õ": "o", "ö": "o",
        "ú": "u", "ù": "u", "û": "u", "ü": "u",
        "ç": "s", "ñ": "n",
    }
)


@functools.lru_cache(maxsize=65536)
def _fold_core(word: str) -> str:
    """Phonetic fold WITHOUT the final-unstressed-vowel step: digraphs,
    hard-c, silent-h, doubling collapse. Two words whose cores are equal
    are the same word modulo spelling ('chau'~'xau', 'xauuu'~'xau',
    'katarina'~'catarina'); the vowel step is the lossy one — it merges
    distinct words ('chão'->'xau', 'não'->'nau') and must not count as
    word equality on its own."""
    w = word.lower().translate(_ACCENT_FOLD)
    w = w.replace("ph", "f").replace("th", "t").replace("ch", "x").replace("qu", "k")
    out: list[str] = []
    for i, c in enumerate(w):
        if c == "y":
            c = "i"
        elif c == "h":
            # Silent h: dropped at word start and after vowels. After s it
            # is a foreign digraph ('shaco', 'Shen') — kept unless the s
            # itself sits after a vowel, where 'sh' is just a sibilant ASR
            # artifact ('nasho' from 'nasço').
            if i > 0 and w[i - 1] == "s" and (i == 1 or w[i - 2] not in "aeiou"):
                out.append("h")
            continue
        elif c == "c":
            # Hard c: s before e/i/o (soft — diacritic-stripped ç tokens
            # keep bridging: 'aco' from 'aço' -> 'asu', 'nasco' from
            # 'nasço' -> 'nasu'); k before a/u or word end (hard — 'cata'
            # -> 'kata' folds equal to 'kata'); c before other consonants
            # ('claro' stays 'claro').
            nxt = w[i + 1] if i + 1 < len(w) else ""
            c = "s" if nxt in "eio" else ("k" if nxt in "au" or nxt == "" else "c")
        elif c == "g":
            c = "j" if i + 1 < len(w) and w[i + 1] in "ei" else "g"
        elif c == "q":
            c = "k"
        elif c == "w":
            c = "v"
        out.append(c)
    return _DEDUP_RE.sub(r"\1", "".join(out))


@functools.lru_cache(maxsize=65536)
def _phonetic_fold(word: str) -> str:
    """Lightweight grapheme→phoneme fold that bridges ASR/typo spellings.

    Reimplements the published Brazilian-Portuguese phonetic rules (Várzea
    Paulista REDECA project, carlosjordao/metaphone-ptbr) minus the vowel
    dropping — dropping vowels is exactly what kills 'yasuo'↔'e aço'. Folds:
    accents, ç→s, ñ→n, y→i, ph→f, th→t, ch→x, qu→k, c→s before e/i/o and
    c→k before a/u/word-end ('cata' -> 'kata' bridges 'kata' while 'aco'
    from 'aço' still -> 'asu'), g→j before e/i, q→k, w→v, silent h
    dropped, doubled letters
    collapsed, final unstressed e→i and o→u. h drops word-initially and
    after vowels; the sh digraph is kept when the s starts the word or
    follows a consonant ('shaco' -> 'shasu' must NOT collapse onto
    'caso'/'saco'), while sibilant artifacts after vowels still drop
    ('nasho' -> 'nashu' keeps bridging 'nasço'). Deliberately does NOT fold
    intervocallic s→z ('aço' /asu/ must stay close to 'yasuo', not 'yazu')
    and does NOT fold sh→x (the h handling is enough: 'shen'->'shen' ~
    'suen')."""
    s = _fold_core(word)
    # Final unstressed vowels fold at any length — 'e aço' needs 'e' -> 'i'
    # so the bigram key 'iasu' matches 'yasuo'.
    if s:
        if s[-1] == "e":
            s = s[:-1] + "i"
        elif s[-1] == "o":
            s = s[:-1] + "u"
    # Collapse doubled letters AFTER the final-vowel fold so the fold-created
    # doubles collapse too ('yasuo' -> 'iasuu' -> 'iasu').
    return _DEDUP_RE.sub(r"\1", s)


def _damerau_levenshtein(a: str, b: str, max_dist: int) -> Optional[int]:
    """Damerau–Levenshtein (adjacent transposition counts as one edit) with
    an early bail when the row minimum exceeds max_dist.

    Hot path of the fuzzy expansion (~17k calls per unique query token):
    min() calls and the loop-invariant transposition guards (prev2 is not
    None / i > 1 / j > 1) cost ~30us/call. The rewritten inner loop hoists
    the guards out of the j-loop and uses if-chains instead of min() —
    identical results, ~3x faster."""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return None
    if lb == 0:
        return la if la <= max_dist else None
    prev2: Optional[list[int]] = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        ai = a[i - 1]
        cur = [i] + [0] * lb
        row_min = i
        cur_jm1 = i  # cur[j - 1]; cur[0] = i for the first cell
        if prev2 is not None:
            prev2_row = prev2
            for j in range(1, lb + 1):
                bj = b[j - 1]
                cost = 0 if ai == bj else 1
                v = prev[j] + 1
                t = cur_jm1 + 1
                if t < v:
                    v = t
                t = prev[j - 1] + cost
                if t < v:
                    v = t
                if j > 1 and ai == b[j - 2] and a[i - 2] == bj:
                    t = prev2_row[j - 2] + cost
                    if t < v:
                        v = t
                cur[j] = v
                if v < row_min:
                    row_min = v
                cur_jm1 = v
        else:
            for j in range(1, lb + 1):
                cost = 0 if ai == b[j - 1] else 1
                v = prev[j] + 1
                t = cur_jm1 + 1
                if t < v:
                    v = t
                t = prev[j - 1] + cost
                if t < v:
                    v = t
                cur[j] = v
                if v < row_min:
                    row_min = v
                cur_jm1 = v
        if row_min > max_dist:
            return None
        prev2, prev = prev, cur
    dist = prev[lb]
    return dist if dist <= max_dist else None


def _levenshtein(a: str, b: str, max_dist: int) -> Optional[int]:
    """Levenshtein distance with an early bail when it exceeds max_dist."""
    if abs(len(a) - len(b)) > max_dist:
        return None
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > max_dist:
            return None
        prev = cur
    dist = prev[-1]
    return dist if dist <= max_dist else None


_TOKEN_BIGRAM_CAP = 3
_BIGRAM_TTL_S = 900.0
_BIGRAM_EVICT_AT = 150_000
_BIGRAM_MAX_ROWS = 300_000

# "table1|table2" -> (loaded_at, {folded_pair_key: [(raw_pair, freq), ...]}, row_counts)
_bigram_cache: dict[str, tuple[float, dict[str, list[tuple[str, int]]], list[int]]] = {}
# cache keys with a background bigram rebuild in flight (search-latency guard)
_bigram_rebuild_pending: set[str] = set()

# Corpus-growth probe cache. The vocab/bigram warm paths used to re-probe
# `SELECT COUNT(*) FROM {table}` on EVERY search (25.5M messages / 5.8M
# transcripts on the real archive; the messages COUNT measured 3 595 ms) —
# content writes pop the entry via _bump_content_ref, so steady searches cost
# one dict lookup instead of a COUNT(*) per table, and the TTL is only a
# backstop for out-of-band writers (manual SQL, another process touching the
# DB), which no app hook will ever flush. 60s bounds that stale window while
# keeping the probe off the request path — at 2s the backstop fired roughly
# once per search and paid the full COUNT(*) tax anyway.
_ROWCOUNT_TTL_S = 60.0
# Dedicated lock: the probe is called from _load_vocab/_load_bigrams while
# they already hold _vocab_lock, so it must never re-acquire it
# (threading.Lock is not reentrant). Only the probe takes this lock, so there
# is no second lock-order edge to deadlock against.
_rowcount_lock = threading.Lock()


def _bump_content_ref(table: str) -> None:
    """Invalidate the corpus-growth cache for a content table after a write,
    so the next vocab/bigram warm probe re-reads the watermark.

    It also retires the search result cache. This hook is the one every
    content-write path already carries — including the two that write on the
    shared connection directly and therefore never reach execute()'s SQL
    match (insert_messages' batched chat insert, insert_transcript) — so
    tying the search cache to it closes those holes in one place instead of
    duplicating the call at each site. _bump_search_gen takes only the leaf
    cache lock, never _rowcount_lock's counterpart, so the two are safe to
    call in sequence here."""
    with _rowcount_lock:
        _watermark_cache.pop(table, None)
    # PASS THE TABLE, or every chat flush retires the whole result cache.
    #
    # `_bump_search_gen(None)` clears `_search_cache` outright, and this hook
    # runs on EVERY content write — the batched chat insert fires it per flush
    # on a live archive, so the cache was empty whenever a keystroke landed and
    # every search paid the full FTS walk. Measured 2026-11-15 on the live
    # server: five distinct queries answered 842-2 547 ms and four repetitions
    # of one query answered 383/365/880/999 ms — no hit pattern at all.
    # `_bump_search_gen(table)` retires only the entries that named that table
    # and advances only its generation, which is what the docstring on
    # `_bump_search_gen` already promised.
    #
    # Callers come in two spellings — `messages` and `messages_fts` (both are
    # bumped by insert_messages) — but a search result depends on the CONTENT
    # table, so the index alias maps onto it. Passing `messages_fts` through
    # unnormalised would miss `_search_gen`, fall into the whole-cache clear,
    # and leave the defect in place for the hottest writer in the app.
    _bump_search_gen(table[:-4] if table.endswith("_fts") else table)


# Material-growth gate for the vocab rebuild. The vocab freshness probe is the
# content table's rowid high-water mark (O(1)), NOT COUNT(*): MEASURED
# 2026-11-09 on the live archive, `SELECT COUNT(*) FROM messages` (25.5M rows)
# took 3 595 ms and the probe runs on the search path once per
# _ROWCOUNT_TTL_S — so one search per minute paid a 3.6 s spike, while
# `SELECT MAX(id)` costs 0.0 ms. Equality against a COUNT also meant EVERY
# newly ingested chat row kicked a rebuild: on a live archive that bumped
# _vocab_generation roughly once a minute, which threw away every cached token
# expansion and re-paid the whole fuzzy vocab walk (~2.7 s of the 7.7 s
# 'vale da estranheza' pass). The vocabulary is the top-25k terms by
# frequency, so a few thousand new rows cannot reorder it; the mark only has
# to be re-read when the corpus has grown enough for that to be plausible.
_VOCAB_REBUILD_MIN_GROWTH = 5000
_watermark_cache: dict[str, tuple[float, int]] = {}


def _table_watermark(table: str) -> int:
    """Highest rowid in a content table — the O(1) corpus-growth probe.

    `rowid`, not `id`: the content tables alias it (`id INTEGER PRIMARY KEY
    AUTOINCREMENT`), but `videos` has a composite primary key and no `id`
    column, and _load_bigrams may be handed any table name. The mark is
    monotone under inserts (a delete leaves it unchanged, which is exactly
    what the vocab wants: removing rows adds no new terms). It is NOT a row
    count — AUTOINCREMENT keeps climbing across deletes."""
    with _rowcount_lock:
        now = time.monotonic()
        hit = _watermark_cache.get(table)
        if hit and now - hit[0] < _ROWCOUNT_TTL_S:
            return hit[1]
    n = int(query(f"SELECT COALESCE(MAX(rowid), 0) AS n FROM {table}")[0]["n"])
    with _rowcount_lock:
        _watermark_cache[table] = (time.monotonic(), n)
    return n


_TOKEN_RE = re.compile(r"[^\w]+")
_DEDUP_RE = re.compile(r"(.)\1+")  # fold's doubled-letter collapse — compiled once


def _load_bigrams(tables: list[str]) -> Optional[dict[str, list[tuple[str, int]]]]:
    """Folded adjacent-pair index merged across the content tables.

    Keys are phonetic folds of adjacent token pairs joined without a space
    ('e aço' -> 'iasu'), values the canonical raw pairs ranked by frequency.
    This is the mechanism that bridges cross-token ASR errors: query
    'yasuo' folds to 'iasu' and picks up the corpus phrase 'e aço'. Built by
    scanning content rows. The scan is bounded by an entry cap that evicts
    the MOST frequent pairs when over budget — rare pairs are exactly the
    ASR families this index exists for, while the top-frequency entries are
    caption artifacts ('&gt;&gt;', '&nbsp;') or trivial phrases that exact
    matching covers anyway. Cached like the vocab (TTL + row-count gate) so
    steady chat growth does not rebuild it on every search; tables over
    _BIGRAM_MAX_ROWS are skipped.

    The rebuild is a full-corpus Python scan worth ~20s at 200k rows (207k
    message rows -> 1.5M+ fold calls) and NEVER runs inline on the request
    path: a stale-but-cached index is served as-is with the rebuild kicked
    to a background thread, and a cold (uncached) index degrades to None —
    the bigram bridge is recall-only, exact/fuzzy matching still works —
    while the rebuild runs in the background."""
    key = str(_db_path()) + "|" + "|".join(tables)
    now = time.monotonic()
    with _vocab_lock:
        hit = _bigram_cache.get(key)
    # Row counts OUTSIDE the lock: each one is a corpus-size probe over a
    # content table, and _vocab_lock is the global every concurrent search
    # takes — a probe held under it stalls the whole search path (see
    # _load_vocab). These are the O(1) rowid watermark, not COUNT(*): a
    # COUNT on the 25.5M-row messages table measured 3 595 ms and this runs
    # once per _ROWCOUNT_TTL_S on the request path. The cached tuple is
    # copied, so a racing rebuild that replaces the entry cannot mutate what
    # this caller reads.
    if hit is not None and now - hit[0] < _BIGRAM_TTL_S:
        counts_now = [_table_watermark(t) for t in tables]
        # Steady chat growth must NOT rebuild the index on every search:
        # a live stream ingests rows continuously. Reuse the cache while
        # each table drifted by <10% (or <5000 rows for small tables).
        drift_ok = all(
            abs(cur - cached) <= max(5000, int(cached * 0.10))
            for cur, cached in zip(counts_now, hit[2])
        )
        if drift_ok:
            return hit[1]
    with _vocab_lock:
        # Stale (TTL expired or material growth since load): serve the
        # cached index and rebuild in the background. Cold (no cache yet):
        # serve None and build in the background. Either way the request
        # path never pays the full-corpus scan. The pending set keeps one
        # rebuild per key even when concurrent searches observe the same
        # staleness.
        current = _bigram_cache.get(key)
        stale = current[1] if current is not None else None
        if key not in _bigram_rebuild_pending:
            _bigram_rebuild_pending.add(key)
            threading.Thread(
                target=_rebuild_bigrams, args=(key, tables, now), daemon=True
            ).start()
    return stale


def _build_bigrams(tables: list[str]) -> Optional[dict[str, list[tuple[str, int]]]]:
    """The bigram rebuild body: scan every content row, fold adjacent
    token pairs, evict the frequent tail over budget. Returns the merged
    pair index, or None when every table is empty or over the row cap."""
    counts: dict[tuple[str, str], int] = {}
    for table in tables:
        row_count = _table_watermark(table)
        if row_count == 0 or row_count > _BIGRAM_MAX_ROWS:
            continue
        # Fold each UNIQUE token once: re-folding every adjacent pair
        # re-does the same word millions of times (207k message rows on the
        # real DB -> 1.5M+ fold calls -> ~20s+ on a rebuild).
        folds: dict[str, str] = {}
        for row in query(f"SELECT text FROM {table} WHERE text IS NOT NULL"):
            toks = [t for t in _TOKEN_RE.split((row["text"] or "").lower()) if t]
            for a, b in zip(toks, toks[1:]):
                fa = folds.get(a)
                if fa is None:
                    fa = folds[a] = _phonetic_fold(a)
                fb = folds.get(b)
                if fb is None:
                    fb = folds[b] = _phonetic_fold(b)
                fk = fa + fb
                if len(fk) < 4:
                    continue
                counts[(fk, a + " " + b)] = counts.get((fk, a + " " + b), 0) + 1
                if len(counts) > _BIGRAM_EVICT_AT:
                    # Drop the most frequent entries: the rare tail is the
                    # ASR-error vocabulary, the frequent head is artifacts.
                    for k in sorted(counts, key=counts.get, reverse=True)[
                        : len(counts) // 4
                    ]:
                        del counts[k]
    merged: dict[str, list[tuple[str, int]]] = {}
    for (fk, pair), n in counts.items():
        merged.setdefault(fk, []).append((pair, n))
    for cands in merged.values():
        cands.sort(key=lambda kv: -kv[1])
    return merged or None


def _rebuild_bigrams(key: str, tables: list[str], loaded_at: float) -> None:
    """Background bigram rebuild — keeps the search request path free of
    the full-corpus scan. One in-flight rebuild per cache key."""
    try:
        merged = _build_bigrams(tables)
        row_counts = [_table_watermark(t) for t in tables]
        with _vocab_lock:
            _bigram_cache[key] = (loaded_at, merged, row_counts)
    except Exception:
        logger.warning("background bigram rebuild failed", exc_info=True)
    finally:
        with _vocab_lock:
            _bigram_rebuild_pending.discard(key)


def _token_expansions(
    token: str,
    vocabs: list[Optional[dict[int, list[tuple[str, int]]]]],
    bigrams: Optional[dict[str, list[tuple[str, int]]]],
    merged_freq: Optional[dict[str, int]] = None,
) -> list[tuple[str, int]]:
    """Exact + fuzzy candidates for one query token as (term, distance)
    pairs, best ~8 by (distance, frequency), plus folded-bigram phrases
    pair (distance 1 — recall-only, never rank-pattern material). Tokens shorter
    than 3 chars are never expanded. Dist>=1 candidates whose MERGED corpus
    frequency exceeds _SUPPRESS_DIST1_FREQ are dropped ('cara' 3106 is chat
    spam; the legit fuzzy tail peaks at 'chaco' 570); exact/fold-equal
    (dist 0) always survive. Short tokens (4-6 chars) get prefix
    expansions, raw or phonetically folded — 'kata' reaches 'catarina'
    via fold 'katarina' startswith 'kata'. Prefix matches of tokens
    ABSENT from the corpus sit at tier 0 (a partial word is the intended
    target); prefix matches of PRESENT tokens sit at tier 1 so a complete
    word never floods the top with longer forms ('vale' must not pull
    valendo/valeu into tier 0) — capped at _TOKEN_PREFIX_CAP. Falls back
    to the bare token (distance 0) when nothing matches.

    merged_freq (optional): the merged per-term corpus frequency, built
    ONCE per query by _expand_query — rebuilding it inside this function
    for every token is the dominant cold cost (2x 25k vocab terms per
    token). Tests call this helper with 3 args, so None falls back to
    building it here."""
    if len(token) < 3:
        return [(token, 0)]
    # Fuzzy noise gate: 3-char seeds and stopword seeds expand into words
    # the user never meant ('dai' -> dist-1 'dia', which then leaks into
    # the relevance floor's keep-set via the backfill below search()). The
    # seed itself still searches (distance 0); only its neighbourhood is
    # suppressed. Applies uniformly: tiers, span variants, keep-backfill,
    # and the ai corrector all share this one function.
    if len(token) < 4 or _strip_diacritics(token) in _STOPWORDS:
        return [(token, 0)]
    dbp = str(_db_path())
    with _vocab_lock:
        gen = (dbp, _vocab_generation.get(dbp, 0))
        hit = _token_cache.get(token)
        if hit is not None and hit[0] == gen:
            return hit[1]
    best: dict[str, tuple[int, int]] = {}  # term -> (dist, -freq)
    # Damerau budget on the raw spelling. The admission gate below keeps a raw
    # candidate only at <= 1, or at <= 2 with a shared 3-char prefix / consonant
    # skeleton - so a distance > 2 is never admitted and paying its DP is pure
    # waste. The old `len(token) // 4` (5 for a 20-char word) widened the length
    # window to +/-5 and produced 295 156 calls / 6.2 s inside one 40-token
    # sentence (measured 2026-11-11).
    raw_max = min(2, max(1, len(token) // 4))
    fold = _phonetic_fold(token)
    fold_max = max(1, len(fold) // 3)  # Damerau budget on the folded form
    # Merged corpus frequency per term (summed across the per-table vocabs).
    # A per-table check would miss real-DB noise: 'cara' alone has freq 755
    # in messages, 3106 once transcripts join in.
    if merged_freq is None:
        merged_freq = {}
        for vocab in vocabs:
            if not vocab:
                continue
            for bucket in vocab.values():
                for term, freq in bucket:
                    merged_freq[term] = merged_freq.get(term, 0) + freq
    # Only walk length buckets that can actually contribute, in the same
    # shape as the titles universe in _titles_fold_map: a raw candidate needs
    # |len(token)-len(term)| <= raw_max, and a fold-equal one needs
    # len(fold) <= len(term) because the fold never lengthens. A bucket below
    # both bounds cannot produce a hit. The upper bound stays at +2: a longer
    # raw term can fold down to the query's fold ('xauuu' -> 'xau').
    lo = min(max(1, len(token) - raw_max), len(fold))
    for vocab in vocabs:
        if not vocab:
            continue
        for n in range(lo, len(token) + 3):
            for term, freq in vocab.get(n, ()):
                # Chat-spam noise ("kk", "c++", emoji runs) skews the top-N
                # vocab; never offer it as an expansion candidate.
                if len(term) < 3 or not term.isalnum():
                    continue
                # Length-gate both distance calls before paying for the DP —
                # buckets past the raw budget are fold-only, and the folded
                # form is cached (lru on _phonetic_fold).
                d = None
                if len(term) <= len(token) + raw_max:
                    d = _damerau_levenshtein(token, term, raw_max)
                fd = None
                if d == 0:
                    fd = 0  # raw-exact: fold can't beat dist 0
                elif len(term) >= len(fold):
                    # A fold distance only matters at 0: `fd == 0` is the
                    # deliberate phonetic bridge the admission gate keeps, and
                    # every `fd > 0` candidate is dropped by that same gate (it
                    # needs fd == 0 or raw <= 2 - `dist` cannot rescue it).
                    # Fold EQUALITY needs equal lengths, so the DP is skipped for
                    # every other candidate. MEASURED 2026-11-11: the old
                    # `abs(len(fold) - len(fterm)) <= fold_max` window (fold_max
                    # grows with the token: 6 for a 20-char word) put 498 079
                    # Damerau calls inside one 40-token sentence, 15.8 s of it.
                    fterm = _phonetic_fold(term)
                    if len(fterm) == len(fold):
                        fd = 0 if fterm == fold else _damerau_levenshtein(fold, fterm, fold_max)
                if d is None and fd is None:
                    continue
                dist = min(d if d is not None else 99, fd if fd is not None else 99)
                # Tier-0 purity: fold equality is not word equality. The
                # final-vowel step of the fold collapses distinct words
                # ('chão' -> 'xau'); a fold-equal term whose raw spelling
                # is far is a recall bridge, not an exact match — tier 1,
                # unless the equality survives without the vowel step
                # (digraph/doubling variants: 'chau' ~ 'xau' via ch->x,
                # 'xauuu' ≡ 'xau'). 'katarina'/'catarina' (raw dist 1)
                # stays 0.
                if dist == 0 and (d is None or d > 1):
                    if _fold_core(token) != _fold_core(term):
                        dist = 1
                # R3: drop dist>=1 candidates that are chat-spam common in
                # the merged corpus ('cara' 3106, 'agora' 1184) — never the
                # intended fuzzy target; the legit tail peaks at 'chaco'
                # 570. Exact/fold-equal (dist 0) always survive.
                if dist >= 1 and merged_freq.get(term, 0) > _SUPPRESS_DIST1_FREQ:
                    continue
                # R4: admission gate — a fuzzy candidate must be near on the
                # RAW spelling, not just the phonetic fold. The fold
                # collapses distinct words ('caralho'->'karalu' is raw-3
                # from 'cavalo'/'carrasco', fold-1), so fold-only neighbors
                # flood the tier-1 OR pattern with unrelated terms. Survive
                # the gate: fold-EQUAL candidates (fd == 0 — the deliberate
                # phonetic bridges: 'yasuo'~'iaso', demoted from tier 0 by
                # the purity rule above); raw <= 1 (true typos/ASR
                # variants: 'estranheza'~'estranhesa'); raw <= 2 sharing a
                # 3-char prefix (partial-word stretches: 'caraio'->'cara',
                # 'estranheza'->'estranha'); and raw <= 2 with an equal
                # CONSONANT skeleton (vowel-mishearing bridges:
                # 'nautilus'~'nutilos' — 'caralho'/'cavalo' differ in
                # consonants and stay out). Everything else is fold-collapse
                # noise and is dropped.
                if dist >= 1 and not (
                    fd == 0
                    or (
                        d is not None
                        and (
                            d <= 1
                            or (
                                d <= 2
                                and (
                                    token[:3] == term[:3]
                                    or _consonant_skeleton(token) == _consonant_skeleton(term)
                                )
                            )
                        )
                    )
                ):
                    continue
                cur = best.get(term)
                if cur is None or (dist, -freq) < cur:
                    best[term] = (dist, -freq)
    # R2: prefix expansion for SHORT tokens below the spam-frequency gate.
    # An ABSENT token is likely a partial word or mishearing ('kata'
    # reaches 'catarina' via fold 'katarina' startswith 'kata') and its
    # prefix matches sit at tier 0. A PRESENT token is a complete word:
    # its prefix matches must never tie with the exact token at tier 0
    # ('vale' would pull valendo/valeu/valerá into every 'vale' search
    # via the 3-char fold 'val') — they are offered at tier 1 instead, so
    # exact forms rank first while the partial word stays reachable.
    # Tokens above the gate ('cara' 3106) are chat spam and emit nothing.
    if 4 <= len(token) <= 6 and merged_freq.get(token, 0) <= _PREFIX_GATE_FREQ:
        pref: dict[str, int] = {}
        for vocab in vocabs:
            if not vocab:
                continue
            for n in range(len(token) + 1, len(token) + 9):
                for term, freq in vocab.get(n, ()):
                    if len(term) < 3 or not term.isalnum():
                        continue
                    if term.startswith(token) or _phonetic_fold(term).startswith(fold):
                        pref[term] = pref.get(term, 0) + freq
        if pref:
            pd = 0 if merged_freq.get(token, 0) == 0 else 1
            for term, freq in sorted(pref.items(), key=lambda kv: -kv[1])[:_TOKEN_PREFIX_CAP]:  # impl-gate: allow-SILENT-TRUNCATION — a bound on how many prefix candidates are considered, not a report; the ranking below sees only these by design
                cur = best.get(term)
                if cur is None or (pd, -freq) < cur:
                    best[term] = (pd, -freq)  # upgrade an existing dist-1 entry
    ranked = sorted(best.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))
    out: list[tuple[str, int]] = [
        (term, dist) for term, (dist, _) in ranked[:_TOKEN_EXPAND_CAP]
    ]
    # The user's own token is always distance 0, even when the FTS vocab
    # lacks it (the corpus may only hold the misheard form) — otherwise the
    # tier pattern would drop the exact token and never match it.
    if not any(t == token for t, _ in out):
        out.insert(0, (token, 0))
    if bigrams:
        for pair, _freq in bigrams.get(fold, ()):
            if not any(t == pair for t, _ in out):
                out.append((pair, 1))
    with _vocab_lock:
        # Unbounded user input -> bounded cache; a clear is cheaper than LRU.
        if len(_token_cache) > 4096:
            _token_cache.clear()
        _token_cache[token] = (gen, out)
    return out


def _expand_query(q: str, tables: list[str]) -> list[tuple[str, int]]:
    """Flatten every query token's expansion into one deduped (term, dist)
    list (duplicates keep the smallest distance).

    Adjacent query tokens also look up the folded bigram index, so a
    multi-word mishearing ('e aço') resolves to the corpus pair with the
    same pronunciation ('yasuo')."""
    terms: dict[str, int] = {}
    vocabs = [v for v in (_load_vocab(t) for t in tables) if v is not None]
    if not vocabs:
        return []
    bigrams = _load_bigrams(tables)
    # One merged-frequency build per query, shared by every token expansion
    # (was rebuilt inside _token_expansions per token — the dominant cold
    # cost for multi-word queries).
    merged_freq: dict[str, int] = {}
    for vocab in vocabs:
        if not vocab:
            continue
        for bucket in vocab.values():
            for term, freq in bucket:
                merged_freq[term] = merged_freq.get(term, 0) + freq
    words = [w for w in q.split() if w]
    # Rarest first: a common token ('que', 'a') expands into noise that can only
    # cost a pass, a rare one is what the user meant. Ties keep their order.
    ranked = sorted(
        enumerate(words),
        key=lambda iw: (merged_freq.get(iw[1].casefold(), 0), iw[0]),
    )
    expandable = {i for i, _w in ranked[:_QUERY_TOKENS_EXPAND_CAP]}
    for i, w in enumerate(words):
        if i not in expandable:
            # Beyond the expansion budget: the literal spelling only (distance 0).
            if w.casefold() not in terms:
                terms[w.casefold()] = 0
            continue
        for t, d in _token_expansions(w, vocabs, bigrams, merged_freq):
            if d < terms.get(t, 99):
                terms[t] = d
    if bigrams:
        q_toks = words[:_QUERY_TOKENS_EXPAND_CAP]
        for a, b in zip(q_toks, q_toks[1:]):
            fk = _phonetic_fold(a) + _phonetic_fold(b)
            for pair, _freq in bigrams.get(fk, ()):
                if 1 < terms.get(pair, 99):
                    terms[pair] = 1
    return sorted(terms.items(), key=lambda kv: (kv[1], kv[0]))


def _fts_phrase(token: str) -> str:
    """Quote a term as an FTS5 phrase, escaping embedded quotes ('a"b' ->
    '"a""b"'). Every MATCH pattern in the pipeline goes through this — a raw
    quote in a pattern is a syntax error that used to raise OperationalError
    out of search() (a 500)."""
    return '"' + str(token).replace('"', '""') + '"'


def _fuzzy_pattern(
    q: str, tables: list[str], q_freq: Optional[dict[str, int]] = None
) -> Optional[dict[int, str]]:
    """Distance-tiered quoted-phrase MATCH patterns, {dist: OR-pattern}.

    Tier 0 holds the user's own tokens plus fold-equal matches
    ('katarina'->'catarina'); higher tiers hold distance-1/2 expansions.
    Callers run one MATCH pass per tier and merge — BM25's IDF inflates
    low-frequency terms, so a single OR pattern ranks rare noise above the
    intended matches; tiering keeps distance-0 rows ahead of everything.

    Partial-word prefix reach: a user token ABSENT from the merged corpus
    (freq 0) is a partial word or mishearing, so it additionally emits a
    native FTS5 prefix term ('"estranh"*') at tier 0 — the vocab-based
    Damerau bridge stops at 1-2 edits, leaving >= 7-char partial words
    unreachable in chat/transcript content (titles had their own substring
    pass). A PRESENT rare token (freq <= _PREFIX_GATE_FREQ) is a complete
    word: its prefix forms sit at tier 1 so they never tie with the exact
    token ('vale' must not pull valendo/valeu into tier 0). Tokens above
    the gate (chat-spam common) emit nothing.

    Returns None to fall back to the exact token pattern: no expandable
    token, vocab unavailable, or the expansion exceeding the term cap."""
    if not any(len(w) >= 3 for w in q.split()):
        return None
    try:
        terms = _expand_query(q, tables)
        if not terms or len(terms) > _MAX_EXPANDED_TERMS:
            return None
        # Ultra-common 1-2 char tokens ("da", "de", "é") are OR-pattern
        # noise: they match a large fraction of every archive. The phrase
        # and span passes keep them for adjacency — only the OR expansion
        # drops them, and only when longer terms exist (an all-short query
        # falls back to the exact pattern below).
        long_terms = [(t, d) for t, d in terms if len(t) > 2]
        if long_terms:
            terms = long_terms
        tiers: dict[int, list[str]] = {}
        for t, d in terms:
            tiers.setdefault(d, []).append(_fts_phrase(t))
        # Width cap per tier: an FTS5 MATCH ORs every term of the pattern and
        # walks each postings list, so a 50-term OR costs ~1.3 s per pass on the
        # real archive (measured 2026-11-11, 10 passes inside one 12 s search).
        # `terms` arrives sorted by (distance, frequency), so the tail is the
        # least likely expansion; keep the head, which is what the ranking used.
        # Tier 0 holds the user's OWN tokens (and fold-equal spellings): it is
        # never truncated, because dropping a typed word is a recall loss, not a
        # speed win. Only the fuzzy tiers are wide, and only they are capped.
        tiers = {
            d: (pats if d == 0 else pats[:_MAX_TIER_TERMS])
            for d, pats in tiers.items()
        }
        if q_freq is None:
            q_freq = {}
            for vocab in (_load_vocab(t) for t in tables):
                if not vocab:
                    continue
                for bucket in vocab.values():
                    for term, n in bucket:
                        q_freq[term] = q_freq.get(term, 0) + n
        for w in q.split():
            toks = re.findall(r"[^\W_]+", w.casefold())
            if len(toks) == 1 and 4 <= len(toks[0]) <= 40:
                freq = q_freq.get(toks[0], 0)
                if freq > _PREFIX_GATE_FREQ:
                    continue
                pref = _fts_phrase(w) + "*"
                tier = 0 if freq == 0 else 1
                if pref not in tiers.setdefault(tier, []):
                    tiers[tier].append(pref)
        return {d: " OR ".join(ts) for d, ts in sorted(tiers.items())}
    except sqlite3.Error:
        logger.warning("fuzzy expansion failed — falling back to exact pattern")
        return None


# --- helpers --------------------------------------------------------------

def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Module-level self-check: contract invariants must hold on import.
# Idempotent: scrub leftovers first so re-import (tests, reloads) never trips.
# FTS index entries cascade via the AFTER DELETE triggers on the content
# tables — scrub content rows only (external-content FTS owns no row data).
def _run_module_selfcheck() -> None:
    assert not _span_query_has_signal(
        ["esse", "titiltei"],
        {"esse": 1, "titiltei": 0},
        {"titiltei": ["titiltei"]},
    ), "unmatched typo must not trigger a full transcript scan"
    # Distance-contract asserts first (no DB): the transposition branch reads
    # b[j - 2]/prev2_row[j - 2], valid only for j > 1 — without the guard the
    # negative index wrapped around and fabricated too-low distances.
    assert _damerau_levenshtein("abc", "acb", 1) == 1, "adjacent transposition is one edit"
    assert _damerau_levenshtein("aaa", "a", 2) == 2, "j<2 wrap must not fake a cheaper path"
    assert _damerau_levenshtein("bbb", "b", 2) == 2, "j<2 wrap must not fake a cheaper path"
    assert _damerau_levenshtein("abbba", "bab", 2) is None, "wrap must not fake an in-budget path"
    # Rate-limit history must exist on EVERY archive (old or new) with the
    # full column set — the gates write to it from a network error handler,
    # so a missing column would surface as a swallowed exception and a table
    # nobody trusts. Read-only assert (no rows), so the check stays
    # idempotent across re-imports.
    _conn_selfcheck = get_conn()
    _sc_rl_cols = {
        r[1] for r in _conn_selfcheck.execute("PRAGMA table_info(rate_limit_events)")
    }
    assert {c for c, _ in _RL_EVENT_COLUMNS} <= _sc_rl_cols, (
        f"rate_limit_events missing columns: "
        f"{sorted({c for c, _ in _RL_EVENT_COLUMNS} - _sc_rl_cols)}"
    )
    assert _norm_rl_origin("USER") == "user" and _norm_rl_origin("nonsense") == "auto"
    assert _norm_rl_surface("live_status") == "live-status"
    _selfcheck_platform = "twitch"
    _selfcheck_video = "__archive_selfcheck__"
    with _lock:
        _sc_conn = get_conn()
        with _sc_conn:
            _sc_conn.execute("DELETE FROM messages WHERE video_id=?", (_selfcheck_video,))
            _sc_conn.execute("DELETE FROM transcripts WHERE video_id=?", (_selfcheck_video,))
            _sc_conn.execute("DELETE FROM video_aliases WHERE video_id=?", (_selfcheck_video,))
            _sc_conn.execute("DELETE FROM videos WHERE video_id=?", (_selfcheck_video,))
    insert_messages(
        _selfcheck_platform,
        _selfcheck_video,
        [{"offset_sec": 1.0, "username": "checker", "text": "arquivo local google teste"}],
    )
    # Prime the vocab caches synchronously: the request path never builds them
    # inline anymore (cold searches serve exact tokens and rebuild in the
    # background), so the fuzzy assert below would otherwise race the background
    # thread — which loses on a real 200k-row archive and crashes import.
    _load_vocab_uncached("messages", time.monotonic())
    _load_vocab_uncached("transcripts", time.monotonic())
    # Every content assert below is scoped to the self-check video: the contract
    # is "FTS finds MY row", not "my row ranks top-N corpus-wide". Unscoped
    # asserts flip randomly on large archives (500k+ rows push the row out of
    # the result window) and would crash the backend at import.
    _hits = search("local", video_id=_selfcheck_video)
    assert any(h["kind"] == "message" and h["video_id"] == _selfcheck_video for h in _hits), (
        "FTS5 search must find inserted chat rows"
    )
    _selfcheck_chat, _selfcheck_truncated = chat_window(_selfcheck_platform, _selfcheck_video, 1.0)
    assert len(_selfcheck_chat) == 1
    assert _selfcheck_truncated is False
    # Bounded panel slice: playhead-centered window + honest total row count.
    _sc_slice, _sc_total = chat_slice_for(_selfcheck_platform, _selfcheck_video, 0.5)
    assert _sc_total == 1
    assert [r["offset_sec"] for r in _sc_slice] == [1.0]
    _sc_slice_head, _sc_total_head = chat_slice_for(_selfcheck_platform, _selfcheck_video, None)
    assert _sc_total_head == 1
    assert [r["offset_sec"] for r in _sc_slice_head] == [1.0]
    # Playhead past the last row clamps to the tail instead of returning nothing.
    _sc_slice_tail, _sc_total_tail = chat_slice_for(_selfcheck_platform, _selfcheck_video, 999.0)
    assert _sc_total_tail == 1
    assert [r["offset_sec"] for r in _sc_slice_tail] == [1.0]
    assert count_messages(_selfcheck_platform, _selfcheck_video) == 1
    # The cached count (the panel's `total_rows`) must follow a write on ANOTHER
    # connection: this module's own insert goes through the write conn while the
    # read conn that memoized `1` above is a different one, which is exactly the
    # shape `PRAGMA data_version` exists to catch.
    assert count_messages(_selfcheck_platform, _selfcheck_video) == 1  # memoized
    insert_messages(
        _selfcheck_platform,
        _selfcheck_video,
        [{"offset_sec": 2.0, "username": "checker", "text": "arquivo local google teste 2"}],
    )
    assert count_messages(_selfcheck_platform, _selfcheck_video) == 2, (
        "a cached COUNT must never survive another connection's commit"
    )
    assert _count_rows_cached(_selfcheck_platform, _selfcheck_video) == 2
    assert chat_slice_for(_selfcheck_platform, _selfcheck_video, None)[1] == 2
    with _lock:
        _sc_conn = get_conn()
        with _sc_conn:
            _sc_conn.execute(
                "DELETE FROM messages WHERE video_id=? AND offset_sec=2.0",
                (_selfcheck_video,),
            )
    assert count_messages(_selfcheck_platform, _selfcheck_video) == 1
    insert_transcript(
        _selfcheck_platform,
        _selfcheck_video,
        [
            {"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": "transcrição de teste vale"},
            {"seg_idx": 1, "start_sec": 1.0, "end_sec": 2.0, "text": "da estranheza aconteceu"},
        ],
        lang="pt-br",
    )
    assert any(
        h["kind"] == "transcript" and h["video_id"] == _selfcheck_video
        for h in search("transcrição", video_id=_selfcheck_video)
    ), "FTS5 must find transcript segments (unicode61 tokenizer)"
    # Cross-segment phrase: tokens split across two adjacent segments must be
    # found with the exact-phrase boost (FTS5 phrases cannot span rows).
    _sc_span = next(
        (
            h
            for h in search("vale da estranheza", video_id=_selfcheck_video)
            if h["video_id"] == _selfcheck_video and h["kind"] == "transcript"
        ),
        None,
    )
    assert _sc_span is not None, "phrase split across adjacent segments must match"
    assert "vale da estranheza" in _sc_span["text"].casefold(), (
        "span hit text must join both segments"
    )
    # lang contract: message hits carry lang=None; 'pt-br' normalizes to 'pt';
    # the pt filter matches tagged AND untagged (whisper) rows.
    _sc_msg_hit = next(
        h for h in _hits
        if h["video_id"] == _selfcheck_video and h["kind"] == "message"
    )
    assert _sc_msg_hit["lang"] is None, "message hits must carry lang=None"
    assert query(
        "SELECT lang FROM transcripts WHERE platform=? AND video_id=?",
        (_selfcheck_platform, _selfcheck_video),
    )[0]["lang"] == "pt", "pt-br must normalize to pt in transcripts.lang"
    assert any(
        h["video_id"] == _selfcheck_video
        for h in search("transcrição", lang="pt", video_id=_selfcheck_video)
    ), "lang='pt' must match tagged and untagged transcript rows"
    # fuzzy expansion: a misspelled token still finds the row via the FTS5 vocab.
    assert any(
        h["video_id"] == _selfcheck_video
        for h in search("googl", video_id=_selfcheck_video)
    ), "fuzzy expansion must match 'google' from 'googl'"
    # phonetic fold: c/k, ç/ss, ph/f, y/i and final unstressed vowels collapse;
    # the ASR/typo pairs from the failure corpus must fold equal or within the
    # Damerau budget on the folded form.
    assert _phonetic_fold("katarina") == "katarina"
    assert _phonetic_fold("catarina") == "katarina", "hard c before a folds to k"
    assert _phonetic_fold("cata") == _phonetic_fold("kata") == "kata"
    assert _damerau_levenshtein(_phonetic_fold("katarina"), _phonetic_fold("catarina"), 1) == 0
    assert _phonetic_fold("ambessa") == _phonetic_fold("ambeça") == "ambesa"
    assert _phonetic_fold("seraphine") == _phonetic_fold("serafine") == "serafini"
    assert _phonetic_fold("yasuo") == "iasu" and _phonetic_fold("aço") == "asu"
    # FTS5 unicode61 strips diacritics before indexing: 'aço' arrives in the
    # vocab as 'aco'. The c-before-vowel rule must fold the stripped forms the
    # same way ('aco' -> 'asu', 'nasco' -> 'nasu').
    assert _phonetic_fold("aco") == "asu" and _phonetic_fold("nasco") == "nasu"
    assert _phonetic_fold("shen") == "shen" and _phonetic_fold("suen") == "suen"
    assert _damerau_levenshtein("shen", "suen", 1) == 1, "h/u substitution must fit the budget"
    # The sh digraph survives the fold at word start / after consonants, so the
    # champion 'shaco' does not collapse onto the common words 'caso'/'saco'
    # (dist >= 1, not 0); after a vowel the sh is a sibilant artifact ('nasho' ->
    # 'nashu' still bridges 'nasço').
    assert _phonetic_fold("shaco") == "shasu"
    assert _damerau_levenshtein(_phonetic_fold("shaco"), _phonetic_fold("caso"), 2) == 2, (
        "hard c keeps 'caso' ('kasu') two edits away from 'shaco' ('shasu')"
    )
    assert _phonetic_fold("nasho") == "nasu", "sibilant sh after a vowel still drops"
    assert _damerau_levenshtein("nasus", "nasu", 1) == 1, "nasho still bridges nasço/nasus"
    assert _damerau_levenshtein("asu", "sasu", 1) == 1, "prefix insertion must fit the budget"
    assert _damerau_levenshtein("aurora", "aunara", 2) == 2, "two edits must be detected"
    assert _damerau_levenshtein("abc", "acb", 1) == 1, "adjacent transposition is one edit"
    upsert_video({
        "platform": _selfcheck_platform,
        "video_id": _selfcheck_video,
        "channel": "selfcheck",
        "title": "selfcheck",
        "canonical_key": "selfcheck-key",
    })
    set_alias(_selfcheck_platform, _selfcheck_video, "selfcheck-key")
    assert any(
        g["canonical_key"] == "selfcheck-key" for g in dedupe_view()
    ), "dedupe view must surface aliased videos"
    # spam collapse: identical consecutive rows (0 < delta <= 60 s) collapse
    # into one row; a cross-flush continuation bumps the stored row; re-sending
    # the merged row is consumed without double-counting.
    _collapse_video = "__archive_spam_selfcheck__"
    with _lock:
        _sc_conn = get_conn()
        with _sc_conn:
            _sc_conn.execute("DELETE FROM messages WHERE video_id=?", (_collapse_video,))
    _n = insert_messages(_selfcheck_platform, _collapse_video, [
        {"offset_sec": 100.0 + i * 0.5, "username": "spammer", "text": "SPAM SPAM"}
        for i in range(50)
    ])
    assert _n == 50, "accepted count must include collapsed rows"
    _sc_rows = query(
        "SELECT spam_count FROM messages WHERE platform=? AND video_id=?",
        (_selfcheck_platform, _collapse_video),
    )
    assert len(_sc_rows) == 1 and _sc_rows[0]["spam_count"] == 50, (
        "50 identical rows must collapse to one stored row with spam_count=50"
    )
    _n = insert_messages(_selfcheck_platform, _collapse_video,
                         [{"offset_sec": 125.0, "username": "spammer", "text": "SPAM SPAM"}])
    assert _n == 1, "cross-flush continuation row must be accepted"
    _sc_rows = query(
        "SELECT spam_count FROM messages WHERE platform=? AND video_id=?",
        (_selfcheck_platform, _collapse_video),
    )
    assert len(_sc_rows) == 1 and _sc_rows[0]["spam_count"] == 51, (
        "cross-flush identical row must merge into the stored row (50 -> 51)"
    )
    _n = insert_messages(_selfcheck_platform, _collapse_video,
                         [{"offset_sec": 125.0, "username": "spammer", "text": "SPAM SPAM"}])
    _sc_rows = query(
        "SELECT spam_count FROM messages WHERE platform=? AND video_id=?",
        (_selfcheck_platform, _collapse_video),
    )
    assert _n == 1 and len(_sc_rows) == 1 and _sc_rows[0]["spam_count"] == 51, (
        "re-sending the merged row must not double-merge (idempotent)"
    )
    _n = insert_messages(_selfcheck_platform, _collapse_video,
                         [{"offset_sec": 126.0, "username": "spammer", "text": "different"}])
    _sc_rows = query(
        "SELECT spam_count FROM messages WHERE platform=? AND video_id=?",
        (_selfcheck_platform, _collapse_video),
    )
    assert _n == 1 and len(_sc_rows) == 2, "different text must not collapse"

    # Tie-break contract: the identical phrase in both content tables scores
    # 1.5 in each (phrase boost) -> full tie -> transcripts above messages.
    insert_transcript(
        _selfcheck_platform,
        _selfcheck_video,
        [{"seg_idx": 50, "start_sec": 40.0, "end_sec": 41.0,
          "text": "empate simultaneo conteudo", "words": []}],
        lang="pt",
    )
    insert_messages(
        _selfcheck_platform,
        _selfcheck_video,
        [{"offset_sec": 41.0, "username": "checker",
          "text": "empate simultaneo conteudo"}],
    )
    _tie_hits = search("empate simultaneo conteudo", video_id=_selfcheck_video)
    assert [_h["kind"] for _h in _tie_hits[:2]] == ["transcript", "message"], (  # impl-gate: allow-SILENT-TRUNCATION — an ordering assert on the leading two kinds of a ranked list, not a population cap
        "full ties must rank transcripts before messages"
    )

    # Literal-mode per-video cap: large limits lift 3 -> _LITERAL_PER_VIDEO_CAP
    # but stay BOUNDED (limit>=10000 used to lift the cap to 10**9).
    insert_messages(
        _selfcheck_platform,
        _selfcheck_video,
        [
            {"offset_sec": 200.0 + i * 0.5, "username": f"capper{i:02d}",
             "text": f"capmode sonda numero {i}"}
            for i in range(_LITERAL_PER_VIDEO_CAP + 5)
        ],
    )
    _cap_hits = search("capmode", video_id=_selfcheck_video, limit=10_000)
    assert (
        sum(1 for _h in _cap_hits if _h["kind"] == "message")
        == _LITERAL_PER_VIDEO_CAP
    ), "literal mode must keep the per-video cap bounded for huge limits"
    _cap_small = search("capmode", video_id=_selfcheck_video, limit=10)
    assert len(_cap_small) == _HITS_PER_VIDEO_CAP, (
        "small limits keep the tight per-video cap"
    )

    with _lock:
        _sc_conn = get_conn()
        with _sc_conn:
            _sc_conn.execute("DELETE FROM messages WHERE video_id=?", (_collapse_video,))


    # cleanup selfcheck rows
    with _lock:
        conn = get_conn()
        with conn:
            conn.execute("DELETE FROM messages WHERE video_id=?", (_selfcheck_video,))
            conn.execute("DELETE FROM transcripts WHERE video_id=?", (_selfcheck_video,))
            conn.execute("DELETE FROM video_aliases WHERE video_id=?", (_selfcheck_video,))
            conn.execute("DELETE FROM videos WHERE video_id=?", (_selfcheck_video,))




# The DB-backed suite above (vocab loads + inserts on the REAL archive) costs
# 25-40s, so it is opt-in: only an explicit VODRIP_ARCHIVE_SELFCHECK=1 runs it.
# The app boots with it off, and backend/tests/test_archive_selfcheck_optin.py is
# the one place that turns it on and asserts its verdict.
if os.environ.get("VODRIP_ARCHIVE_SELFCHECK", "0") == "1":
    _run_module_selfcheck()
