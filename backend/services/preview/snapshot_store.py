"""Disk tier for the warm session-snapshot cache.

The warm builds a complete session shell — session id, cache dir, master/entry
URL, the whole variant ladder, headers, hosts, mux bounds — and stashes it in
``_SESSION_SNAPSHOT``. That dict is RAM only: after a restart (or a code
reload) the shell is gone even though the muxed head chunks are still sitting
in ``preview_root()/preflight``. So the first click of every process paid a
full resolve again — measured 1,639-2,402 ms cold through browser + Vite proxy
on 2026-10-20, all of it metadata, none of it media.

This module persists that shell as JSON next to the media, so the click after
a restart finds it exactly like a warm click does: ``_reuse_youtube_snapshot``
rebuilds the session and ``resolve_stream_info`` is never called.

Two invariants:

* **A stale shell must MISS, never serve.** The upstream URLs inside it carry
  expiring signatures (googlevideo ~6 h, platform HLS similar). The TTL is the
  same one the RAM cache uses, so the RAM and disk tiers can never disagree
  about freshness.
* **This module never raises into the click path.** Every operation is
  best-effort: a missing dir, a half-written file, a video id with a path
  separator, a read-only disk — all degrade to "cache miss".

Type fidelity matters: ``allowed_hosts`` is a ``set`` and ``variant_entries``
is a list of ``(height, url)`` tuples, and the session builder consumes both.
JSON turns them into list/list-of-list, so :func:`_decode` restores them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

from services.preview._state import preview_root

logger = logging.getLogger(__name__)

_SUBDIR = "snapshots"
# One index file per video, in a SUBDIR so `prune`'s top-level `*.json` glob
# (shells) can never mistake an index for a shell — and so `_dir().glob(...)`
# in the legacy scan stays a glob over shells only.
_INDEX_SUBDIR = "index"
# The same margin `signature_expired` applies: a URL that dies within 20 s must
# not be handed to a session that will use it a second later.
_SIGNATURE_MARGIN_SEC = 20.0
_MAX_FILES = 800  # ~8 per (platform, channel) on this box, with headroom
_SAFE_ID = re.compile(r"[^A-Za-z0-9_-]")
# `_MAX_FILES` was the policy and nothing enforced it: `prune` had no production
# caller at all (only its own tests), so the tier grew with every distinct video
# ever previewed and only shrank when an entry was read again after its TTL.
# Enforced from `save`, amortised: a glob every N successful writes, never on a
# single click.
_PRUNE_EVERY_SAVES = 32
_saves_since_prune = 0


def _dir() -> Path:
    return preview_root() / _SUBDIR


def _path(vid: str, height: int) -> Path:
    return _dir() / f"{_SAFE_ID.sub('_', vid)}_{int(height or 0)}.json"


def _safe(vid: str) -> str:
    return _SAFE_ID.sub("_", vid)


def _index_path(vid: str) -> Path:
    return _dir() / _INDEX_SUBDIR / f"{_safe(vid)}.json"


def _expires_at(snapshot: dict) -> float:
    """Earliest signature deadline in the shell, or 0.0 when unsigned."""
    urls = [snapshot.get("master_url"), snapshot.get("entry_url")]
    urls += [u for _h, u in (snapshot.get("variant_entries") or [])]
    deadline = 0.0
    for url in urls:
        if not url:
            continue
        for match in _EXPIRE_RE.finditer(str(url)):
            try:
                value = float(match.group(1))
            except (TypeError, ValueError):
                continue
            if value and (deadline == 0.0 or value < deadline):
                deadline = value
    return deadline


def _read_index(vid: str) -> Optional[dict]:
    """Return the parsed index, or None when absent/unreadable."""
    try:
        target = _index_path(vid)
        if not target.is_file():
            return None
        body = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(body, dict) or not isinstance(body.get("entries"), dict):
        return None
    return body


def _write_index(vid: str, entries: dict, *, drop_if_empty: bool = False) -> None:
    """Atomically write the index (tmp + os.replace). Best-effort like `save`."""
    try:
        target = _index_path(vid)
        if not entries and drop_if_empty:
            target.unlink(missing_ok=True)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        body = {"vid": vid, "entries": entries}
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body), encoding="utf-8")
        os.replace(tmp, target)
    except Exception:  # noqa: BLE001 — the index must never fail a preview
        logger.debug("snapshot_store: index write failed vid=%s", vid, exc_info=True)


def _build_index_from_shells(vid: str) -> dict:
    """Construct the index by scanning the top-level shells ONCE.

    Files written by the previous version have no index; the first
    `load_closest` after an upgrade pays one scandir and every later call is
    O(1). This is index construction, not a compatibility branch: the scan
    reads the shells it is indexing and nothing else.
    """
    entries: dict[str, dict] = {}
    try:
        shells = list(_dir().glob(f"{_safe(vid)}_*.json"))
    except Exception:  # noqa: BLE001
        return entries
    for path in shells:
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        snapshot = body.get("snapshot")
        if not isinstance(snapshot, dict):
            continue
        try:
            height = int(body.get("height") or 0)
            saved_at = float(body.get("saved_at") or 0)
        except (TypeError, ValueError):
            continue
        entries[str(height)] = {
            "saved_at": saved_at,
            "file": path.name,
            "expires_at": _expires_at(snapshot),
        }
    if entries:
        _write_index(vid, entries)
    return entries


def _encode(snapshot: dict) -> dict:
    """JSON-safe copy.

    ``explore_yt_info`` itself is dropped (it is the field most likely to hold
    something json cannot serialise), but the ONE fact the reuse path reads from
    it is kept as a plain string: ``live_status``. Dropping that too made every
    disk-tier snapshot of a BROADCAST rebuild as an ordinary VOD session —
    measured 2026-11-09 on `4t4AQ15yj1M` (@lofigirl live): the cold resolve
    answered ``is_live=true`` in 1 531 ms and the same video answered
    ``is_live=false`` from the disk tier in 32 ms, so the player kept its live
    knobs off and the live-edge prewarm refused the session.
    """
    payload = {k: v for k, v in snapshot.items() if k != "explore_yt_info"}
    # Prefer the extract's own answer, then the value a PREVIOUS encode already
    # persisted: `_get_session_snapshot` promotes a disk-loaded shell into RAM by
    # calling `_put_session_snapshot`, which saves it again — a re-encode that
    # only read `explore_yt_info` (absent on a disk shell) wrote `live_status=''`
    # over a good `is_live`, measured 2026-11-09 on `4t4AQ15yj1M_720.json`.
    payload["live_status"] = str(
        (snapshot.get("explore_yt_info") or {}).get("live_status")
        or snapshot.get("live_status")
        or ""
    )
    if "allowed_hosts" in payload:
        payload["allowed_hosts"] = sorted(str(h) for h in (payload["allowed_hosts"] or []))
    if "variant_entries" in payload:
        payload["variant_entries"] = [
            [int(h or 0), str(u or "")] for h, u in (payload["variant_entries"] or [])
        ]
    return payload


def _decode(payload: dict) -> dict:
    if "allowed_hosts" in payload:
        payload["allowed_hosts"] = set(payload["allowed_hosts"] or [])
    if "variant_entries" in payload:
        payload["variant_entries"] = [
            (int(pair[0] or 0), str(pair[1] or ""))
            for pair in (payload["variant_entries"] or [])
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
    payload.setdefault("mux_status", "pending")
    return payload


_EXPIRE_RE = re.compile(r"expire[=/](\d{9,})")


def signature_expired(snapshot: dict, margin_sec: float = 20.0) -> bool:
    """True when a SIGNED upstream URL in the shell is already dead.

    The TTL above is a guess about how long a signature lives; the signature
    itself carries the deadline, and on 2026-10-31 the guess was wrong in the
    expensive direction. Measured on the URL card (YouTube dQw4w9WgXcQ): the
    shell was reused at 15:07:44 carrying ``expire/1793491569`` (15:06:09), so
    the window-HLS mux spent two attempts on HTTP 403 — full tracebacks — and
    then fell back to progressive: 4 278 ms to canplay, on a shell whose whole
    purpose is to make that click instant.

    Reads the deadline the URL states instead of trusting a TTL: googlevideo
    signs ``expire/`` in the path (or ``expire=`` in the query) and the value is
    a unix second. ``margin_sec`` keeps a URL that is about to die from being
    handed to a session that will use it a second later.
    """
    urls = [snapshot.get("master_url"), snapshot.get("entry_url")]
    urls += [u for _h, u in (snapshot.get("variant_entries") or [])]
    now = time.time() + margin_sec
    for url in urls:
        if not url:
            continue
        for match in _EXPIRE_RE.finditer(str(url)):
            try:
                if float(match.group(1)) < now:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def save(vid: str, height: int, snapshot: dict) -> None:
    """Persist one shell. Atomic: a crash mid-write leaves the old file."""
    if not vid or not snapshot:
        return
    try:
        target = _path(vid, height)
        target.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        body = {"saved_at": now, "vid": vid, "height": int(height or 0),
                "snapshot": _encode(snapshot)}
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body), encoding="utf-8")
        os.replace(tmp, target)  # atomic on Windows and POSIX
    except Exception:  # noqa: BLE001 — a cache write must never fail a preview
        logger.debug("snapshot_store: save failed vid=%s h=%s", vid, height, exc_info=True)
    else:
        index = _read_index(vid)
        if index is None:
            # No index yet (files written by the previous version): build it
            # from the shells that already exist, this one included.
            _build_index_from_shells(vid)
        else:
            index["entries"][str(int(height or 0))] = {
                "saved_at": now,
                "file": target.name,
                "expires_at": _expires_at(snapshot),
            }
            _write_index(vid, index["entries"])
        _prune_amortised()


def load(vid: str, height: int, ttl_sec: float) -> Optional[dict]:
    """Disk tier for ``_get_session_snapshot``. Expired files are deleted."""
    if not vid:
        return None
    try:
        target = _path(vid, height)
        if not target.is_file():
            return None
        body = json.loads(target.read_text(encoding="utf-8"))
        if (time.time() - float(body.get("saved_at") or 0)) >= ttl_sec:
            target.unlink(missing_ok=True)
            return None
        snapshot = body.get("snapshot")
        return _decode(snapshot) if isinstance(snapshot, dict) else None
    except Exception:  # noqa: BLE001
        logger.debug("snapshot_store: load failed vid=%s h=%s", vid, height, exc_info=True)
        return None


def _serveable(entry: dict, now: float, ttl_sec: float) -> Optional[str]:
    """Why an index entry cannot be served, or None when it can."""
    try:
        saved_at = float(entry.get("saved_at") or 0)
        expires_at = float(entry.get("expires_at") or 0)
    except (TypeError, ValueError):
        return "unreadable"
    if (now - saved_at) >= ttl_sec:
        return "ttl"
    if expires_at and (now + _SIGNATURE_MARGIN_SEC) >= expires_at:
        return "signature"
    return None


def _ranked_entries(entries: dict, want: int) -> list[tuple[tuple[int, int], int, str, dict]]:
    """Score every index entry exactly like the brute-force scan did.

    TWO keys are enough, and the second one IS the tie-break: an equal
    distance can only be produced by one height below ``want`` and one above
    it, so ``stored <= want`` decides every tie toward the LOWER height.
    """
    ranked = []
    for key, entry in entries.items():
        if not isinstance(entry, dict) or not entry.get("file"):
            continue
        try:
            stored = int(key)
        except (TypeError, ValueError):
            continue
        score = (abs(stored - want), 0 if stored <= want else 1)
        ranked.append((score, stored, str(entry["file"]), entry))
    ranked.sort(key=lambda item: item[0])
    return ranked


def load_closest(vid: str, want_height: int, ttl_sec: float) -> Optional[tuple[int, dict]]:
    """Disk tier for ``_get_session_snapshot_closest``.

    Same scoring as the RAM version: smallest distance to ``want_height``,
    ties break toward the lower height (never upscale the first frame).

    A candidate this store cannot actually SERVE is skipped while scoring, not
    after the winner is chosen: the closer height dying (its googlevideo
    signature expired) must not hide the live shell one rung away - that turns
    an instant session into a full cold resolve.

    The lookup reads ONE index per video plus the winning shell, instead of
    parsing every ``{safeid}_*.json`` in the directory (up to ``_MAX_FILES``
    candidates, measured on the click path). Entries the index says can no
    longer be served are unlinked and dropped; a winner whose file vanished or
    goes corrupt is dropped and the next-best rung is tried once.
    """
    if not vid:
        return None
    index = _read_index(vid)
    if index is None:
        entries = _build_index_from_shells(vid)
    else:
        entries = index["entries"]
    if not entries:
        return None
    want = int(want_height or 0)
    now = time.time()
    dropped = False
    live: dict[str, dict] = {}
    for key, entry in entries.items():
        dead = _serveable(entry, now, ttl_sec) if isinstance(entry, dict) else "unreadable"
        if dead:
            dropped = True
            try:
                (_dir() / str(entry.get("file"))).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            continue
        live[key] = entry
    ranked = _ranked_entries(live, want)
    winner: Optional[tuple[int, dict]] = None
    for score, stored, name, entry in ranked:
        try:
            body = json.loads((_dir() / name).read_text(encoding="utf-8"))
            snapshot = body.get("snapshot")
            if (not isinstance(snapshot, dict)
                    or int(body.get("height") or 0) != stored):
                raise ValueError("height mismatch or non-dict snapshot")
        except Exception:  # noqa: BLE001
            # A closer height dying must not hide a live shell one rung away.
            dropped = True
            live.pop(str(stored), None)
            try:
                (_dir() / name).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            continue
        winner = (stored, _decode(snapshot))
        break
    if dropped:
        _write_index(vid, live, drop_if_empty=True)
    return winner


def delete(vid: str, height: Optional[int] = None) -> None:
    """Drop one height, or every height, for *vid*."""
    if not vid:
        return
    try:
        if height is not None:
            _path(vid, height).unlink(missing_ok=True)
            index = _read_index(vid)
            if index is not None:
                index["entries"].pop(str(int(height or 0)), None)
                _write_index(vid, index["entries"], drop_if_empty=True)
        else:
            for target in _dir().glob(f"{_safe(vid)}_*.json") if _dir().is_dir() else []:
                target.unlink(missing_ok=True)
            _index_path(vid).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.debug("snapshot_store: delete failed vid=%s", vid, exc_info=True)


def _prune_amortised() -> None:
    """Keep the tier bounded without paying for a glob on every click."""
    global _saves_since_prune
    _saves_since_prune += 1
    if _saves_since_prune % _PRUNE_EVERY_SAVES:
        return
    try:
        from services.preview._state import _SESSION_SNAPSHOT_TTL_SEC as ttl

        prune(set(), ttl)
    except Exception:  # noqa: BLE001 — housekeeping never fails a preview
        logger.debug("snapshot_store: amortised prune skipped", exc_info=True)


def prune(keep_vids: set[str], ttl_sec: float) -> int:
    """Delete shells for videos outside *keep_vids* plus every expired file.

    Called by :func:`_prune_amortised` (and available to a retention pass) so the
    disk tier follows the same "last N per (platform, channel)" rule as the media
    files. Returns the file count."""
    removed = 0
    keep = {_SAFE_ID.sub("_", v) for v in keep_vids}
    try:
        files = sorted(_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:  # noqa: BLE001
        return 0
    for index, path in enumerate(files):
        stem = path.name.rsplit("_", 1)[0]
        try:
            expired = (time.time() - path.stat().st_mtime) >= ttl_sec
        except OSError:
            expired = False
        if expired or index >= _MAX_FILES or (keep and stem not in keep):
            try:
                path.unlink()
                removed += 1
            except OSError:
                logger.debug("snapshot_store: swallowed in a best-effort path", exc_info=True)
    # A crashed save leaves `<name>.json.tmp` next to the shell: os.replace is
    # atomic, so a .tmp that survived its write is abandoned by definition. The
    # glob above is `*.json`, which never matched them — measured leftover shape
    # on this box, and the write happens on the click path, so they accumulate
    # exactly where the disk is hottest. One minute is far above a write.
    try:
        for path in _dir().glob("*.json.tmp"):
            try:
                if (time.time() - path.stat().st_mtime) >= 60:
                    path.unlink()
                    removed += 1
            except OSError:
                logger.debug("snapshot_store: swallowed in a best-effort path", exc_info=True)
    except Exception:  # noqa: BLE001
        logger.debug("snapshot_store: swallowed in a best-effort path", exc_info=True)
    # Index files follow their shells: an index whose shells were all removed
    # above is dead weight (and a stale index must MISS, never serve), so keep
    # only the entries whose shell file still exists.
    try:
        index_dir = _dir() / _INDEX_SUBDIR
        for path in index_dir.glob("*.json"):
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
                entries = body.get("entries") if isinstance(body, dict) else None
                if not isinstance(entries, dict):
                    entries = {}
                live = {}
                for key, entry in entries.items():
                    name = entry.get("file") if isinstance(entry, dict) else None
                    if name and (_dir() / str(name)).is_file():
                        live[key] = entry
                if live == entries:
                    continue
                if live:
                    tmp = path.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps({"vid": body.get("vid", ""), "entries": live}),
                                   encoding="utf-8")
                    os.replace(tmp, path)
                else:
                    path.unlink()
            except Exception:  # noqa: BLE001
                logger.debug("snapshot_store: swallowed in a best-effort path", exc_info=True)
    except Exception:  # noqa: BLE001
        logger.debug("snapshot_store: swallowed in a best-effort path", exc_info=True)
    return removed
