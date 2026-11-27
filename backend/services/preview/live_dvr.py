"""Temporary recording of a LIVE preview session — replay only, never an archive.

Owner order (2026-11-19): while he watches a live he wants to scrub back over what
WE showed him, separately from the platform's VOD of the same broadcast. So every
media segment this proxy serves for a live session is also written to a temp ring
on disk, and the session can replay that ring as an HLS VOD.

Three properties are deliberate and each answers a measured fact:

* **Temporary.** A ring, capped by bytes, under the OS temp dir, deleted with the
  session. Nothing here may grow without a ceiling: `LIVE_DVR_MAX_BYTES` is the
  declared entitlement for ONE session, and the oldest fragment goes first.
* **Aligned by wall clock.** The frontend already maps a media position to a wall
  instant through `#EXT-X-PROGRAM-DATE-TIME` anchors (`liveDelay()` in
  `src/livePlayerLevels.ts`), so the recorder reports its coverage in the same
  units (`start_wall`/`end_wall` epoch seconds) and never in a second timeline
  the UI would have to guess.
* **Never in the serve path's way.** Recording is best-effort: a failure logs and
  returns, and a segment that fails to write still plays.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# One session's ring. The OWNER'S WINDOW (2026-11-23) is the authority: "faça
# máximo de 10 minutos... na melhor qualidade... é temporário". Ten minutes is
# the retention, so a back-seek of seconds or minutes always lands in the ring.
LIVE_DVR_MAX_SEC = int(os.environ.get("VODRIP_LIVE_DVR_SEC", "600"))
# A byte ceiling stays as a safety net for an oversized ladder (a 1080p60 rung
# is ~6 Mbps: 10 min is ~450 MB, so the byte cap is raised to hold that and the
# TIME cap does the real work). 512 MB is the declared entitlement for ONE
# session, and the oldest fragment goes first.
LIVE_DVR_MAX_BYTES = int(os.environ.get("VODRIP_LIVE_DVR_MB", "512")) * 1024 * 1024
# A ring whose newest fragment is older than this is not being refreshed (the
# popup died, the session process was killed): delete it. Owner: "caso passe 3
# minutos, o arquivo exclui se nao for atualizado".
LIVE_DVR_STALE_SEC = float(os.environ.get("VODRIP_LIVE_DVR_STALE_SEC", "180"))
# Segment metadata kept per session: the playlist window is 15 fragments, so 400
# covers every live window comfortably while staying bounded.
_META_LIMIT = 400

# Stale-ring sweep cadence, so it never runs per fragment.
_last_sweep = [0.0]

_lock = threading.Lock()

_PDT_RE = re.compile(r"#EXT-X-PROGRAM-DATE-TIME:(.+)")
_DUR_RE = re.compile(r"#EXTINF:([\d.]+)")


def _parse_pdt(text: str) -> Optional[float]:
    """Epoch seconds for an `#EXT-X-PROGRAM-DATE-TIME` value, or None."""
    raw = text.strip()
    try:
        # Go/python both accept the ISO form Twitch and Kick emit.
        return _iso_to_epoch(raw)
    except Exception as _swallowed:  # noqa: BLE001 - a malformed stamp is simply unusable
        logger.debug("unusable live stamp %r: %s, raw", _swallowed)
        return None


def _iso_to_epoch(raw: str) -> float:
    from datetime import datetime, timezone

    clean = raw.replace("Z", "+00:00")
    # Trim sub-millisecond precision python<3.11 refuses.
    m = re.match(r"(.*\.\d{6})\d*(.*)", clean)
    if m:
        clean = m.group(1) + m.group(2)
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _state(session):
    """Lazily attach the recorder state to a preview session."""
    st = getattr(session, "_live_dvr", None)
    if st is None:
        st = {"meta": {}, "index": [], "bytes": 0, "dir": None, "next": 0}
        try:
            session._live_dvr = st
        except Exception as _swallowed:  # noqa: BLE001 - a frozen session simply cannot record
            logger.debug("frozen session cannot record: %s", _swallowed)
            return None
    return st


def remember_segments(session, playlist_text: str) -> None:
    """Map each fragment URL of a live playlist to its wall start + duration.

    Fed the UPSTREAM text, because the keys must be the CDN URLs that land in
    `proxy_segment`, not the rewritten `/resource?id=` paths the player sees.

    Twitch publishes ONE `#EXT-X-PROGRAM-DATE-TIME` at the window top (measured
    2026-11-19: 1 line, 15 fragments, 2 s each); Kick and our own rewrite stamp
    every fragment. Both shapes are handled by carrying the running clock forward
    by each `#EXTINF`, which is also what hls.js does with the same data.
    """
    st = _state(session)
    if st is None:
        return
    rmap = getattr(session, "resource_map", None) or {}
    running: Optional[float] = None
    dur: Optional[float] = None
    try:
        for line in playlist_text.splitlines():
            text = line.strip()
            if text.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                pdt = _parse_pdt(text.split(":", 1)[1])
                if pdt is not None:
                    running = pdt
                continue
            if text.startswith("#EXTINF:"):
                m = _DUR_RE.match(text)
                if m:
                    dur = float(m.group(1))
                continue
            if not text or text.startswith("#"):
                continue
            if running is not None and dur is not None:
                # The body we serve carries `/resource?id=<digest>` URIs; the
                # fragment arrives at `proxy_segment` as its CDN URL, so the id is
                # resolved back through the session's own map. A body already in
                # upstream form passes through untouched.
                key = text
                marker = "resource?id="
                at = text.find(marker)
                if at >= 0:
                    rid = text[at + len(marker):].split("&")[0]
                    key = rmap.get(rid) or ""
                if key:
                    st["meta"][key] = (running, dur)
                running += dur
            dur = None
        if len(st["meta"]) > _META_LIMIT:
            keep = list(st["meta"].items())[-_META_LIMIT:]
            st["meta"] = dict(keep)
    except Exception:  # noqa: BLE001 - metadata is an optimization, never a gate
        logger.debug("live_dvr: swallowed in a best-effort path", exc_info=True)


def _dir_for(session) -> Optional[Path]:
    st = _state(session)
    if st is None:
        return None
    if st["dir"] is None:
        sid = getattr(session, "session_id", "") or "anon"
        path = Path(tempfile.gettempdir()) / "vodrip-live-dvr" / sid
        path.mkdir(parents=True, exist_ok=True)
        st["dir"] = path
    return st["dir"]


def record(session, upstream_url: str, body: bytes) -> None:
    """Write one served live fragment into the session's temporary ring.

    `body` is what we served to the player, so the replay replays exactly what he
    saw. Fragments whose wall start we never learned are skipped: a replay with
    holes in time is worse than a shorter replay.
    """
    if not body or not getattr(session, "is_live", False):
        return
    st = _state(session)
    if st is None:
        return
    meta = st["meta"].get(upstream_url)
    if meta is None:
        return
    start_wall, dur = meta
    sweep_stale_rings()
    with _lock:
        if any(entry["start_wall"] == start_wall for entry in st["index"]):
            return
        directory = _dir_for(session)
        if directory is None:
            return
        # A monotonic counter, never len(index): the ring drops its oldest
        # entries, so a length-derived name would be reused and overwrite a
        # fragment the playlist still points at.
        idx = st["next"]
        st["next"] = idx + 1
        name = f"seg-{idx:05d}.ts"
        try:
            (directory / name).write_bytes(body)
        except OSError as exc:
            logger.debug("live_dvr: write failed for %s: %s", name, exc)
            return
        st["index"].append(
            {"name": name, "start_wall": start_wall, "dur": dur, "bytes": len(body)}
        )
        st["bytes"] += len(body)
        _trim(session, st, directory)


def _trim(session, st, directory: Path) -> None:
    """Drop the oldest fragments until the ring fits its BYTE ceiling and its
    TEN-MINUTE window — the owner's retention, which is the real bound."""
    newest_wall = st["index"][-1]["start_wall"] if st["index"] else 0.0
    while len(st["index"]) > 1 and (
        st["bytes"] > LIVE_DVR_MAX_BYTES
        or newest_wall - st["index"][0]["start_wall"] > LIVE_DVR_MAX_SEC
    ):
        oldest = st["index"].pop(0)
        st["bytes"] -= oldest["bytes"]
        try:
            (directory / oldest["name"]).unlink()
        except OSError:
            logger.debug("live_dvr: evicted segment could not be deleted", exc_info=True)


def sweep_stale_rings() -> int:
    """Delete session rings nothing has written to for `LIVE_DVR_STALE_SEC`.

    A ring is deleted with its session (`forget`), but a crashed popup or a
    killed backend leaves its directory behind; without this sweep those are
    the only part of this tier that would grow forever. Cheap: one scandir of a
    temp subtree, at most once a minute.
    """
    now = time.time()
    if now - _last_sweep[0] < 60.0:
        return 0
    _last_sweep[0] = now
    root = Path(tempfile.gettempdir()) / "vodrip-live-dvr"
    removed = 0
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            newest = 0.0
            try:
                for entry in os.scandir(child):
                    try:
                        newest = max(newest, entry.stat().st_mtime)
                    except OSError:
                        continue
            except OSError:
                continue
            if newest and now - newest <= LIVE_DVR_STALE_SEC:
                continue
            try:
                for entry in os.scandir(child):
                    Path(entry.path).unlink(missing_ok=True)
                child.rmdir()
                removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    if removed:
        logger.info("live_dvr: swept %d stale ring(s) from %s", removed, root)
    return removed


def stats(session) -> dict:
    """Diagnostics: how much metadata the recorder holds, and where it writes."""
    st = getattr(session, "_live_dvr", None)
    if not st:
        return {"meta": 0, "state": False, "attached": False}
    return {"meta": len(st["meta"]), "state": True, "dir": str(st.get("dir"))}


def coverage(session) -> dict:
    """What this session has recorded, in wall-clock epoch seconds."""
    st = getattr(session, "_live_dvr", None)
    if not st or not st["index"]:
        return {"start_wall": None, "end_wall": None, "segments": 0, "bytes": 0}
    first = st["index"][0]
    last = st["index"][-1]
    return {
        "start_wall": round(first["start_wall"], 3),
        "end_wall": round(last["start_wall"] + last["dur"], 3),
        "segments": len(st["index"]),
        "bytes": int(st["bytes"]),
    }


def build_playlist(session) -> Optional[str]:
    """A finished (ENDLIST) HLS media playlist over everything recorded."""
    st = getattr(session, "_live_dvr", None)
    if not st or not st["index"]:
        return None
    target = max(1, int(round(max(entry["dur"] for entry in st["index"]))))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target}",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-MEDIA-SEQUENCE:{0}",
    ]
    for entry in st["index"]:
        lines.append(f"#EXTINF:{entry['dur']:.3f},")
        lines.append(f"dvr/{entry['name']}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def open_segment(session, name: str) -> Optional[bytes]:
    """Bytes of a recorded fragment, or None when it is not in this ring."""
    st = getattr(session, "_live_dvr", None)
    if not st or "/" in name or "\\" in name:
        return None
    if not any(entry["name"] == name for entry in st["index"]):
        return None
    directory = st.get("dir")
    if directory is None:
        return None
    try:
        return (Path(directory) / name).read_bytes()
    except OSError:
        return None


def forget(session) -> None:
    """Delete the ring when the session ends."""
    st = getattr(session, "_live_dvr", None)
    if not st or st.get("dir") is None:
        return
    directory = Path(st["dir"])
    try:
        for entry in st["index"]:
            try:
                (directory / entry["name"]).unlink()
            except OSError:
                logger.debug("live_dvr: scratch segment could not be deleted", exc_info=True)
        directory.rmdir()
    except OSError:
        logger.debug("live_dvr: scratch directory could not be removed", exc_info=True)
    st["index"].clear()
    st["bytes"] = 0
    st["dir"] = None


def _selfcheck() -> None:
    """Two-arm self-check: the ring records, covers, replays, and caps itself."""
    import types

    sess = types.SimpleNamespace(is_live=True, session_id="selfcheck")
    playlist = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-11-19T03:00:00.000Z\n#EXTINF:2.000,\nsegA.ts\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-11-19T03:00:02.000Z\n#EXTINF:2.000,\nsegB.ts\n"
    )
    remember_segments(sess, playlist)
    record(sess, "segA.ts", b"A" * 10)
    record(sess, "segB.ts", b"B" * 10)
    cov = coverage(sess)
    assert cov["segments"] == 2 and cov["bytes"] == 20, cov
    assert abs(cov["end_wall"] - cov["start_wall"] - 4.0) < 1e-6, cov
    body = build_playlist(sess)
    assert body and body.count("#EXTINF") == 2 and body.rstrip().endswith("#EXT-X-ENDLIST")
    assert open_segment(sess, "seg-00000.ts") == b"A" * 10
    assert open_segment(sess, "../etc/passwd") is None
    record(sess, "segA.ts", b"A" * 10)  # same wall start: no duplicate
    assert coverage(sess)["segments"] == 2
    global LIVE_DVR_MAX_BYTES
    saved, LIVE_DVR_MAX_BYTES = LIVE_DVR_MAX_BYTES, 15
    try:
        remember_segments(
            sess,
            "#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-11-19T03:00:04.000Z\n#EXTINF:2.000,\nsegC.ts\n",
        )
        record(sess, "segC.ts", b"C" * 10)
        # 20 bytes of segments against a 15-byte ceiling: the ring keeps only the
        # NEWEST that fits, and drops in age order.
        assert coverage(sess)["segments"] == 1, coverage(sess)
        assert open_segment(sess, "seg-00002.ts") == b"C" * 10
    finally:
        LIVE_DVR_MAX_BYTES = saved
    # THE TEN-MINUTE WINDOW is the real retention: with a 4 s cap, a 2 s
    # fragment older than the window is dropped even though the bytes fit.
    global LIVE_DVR_MAX_SEC
    saved_sec, LIVE_DVR_MAX_SEC = LIVE_DVR_MAX_SEC, 4
    try:
        remember_segments(
            sess,
            "#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-11-19T03:00:06.000Z\n#EXTINF:2.000,\nsegD.ts\n",
        )
        record(sess, "segD.ts", b"D" * 10)
        remember_segments(
            sess,
            "#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-11-19T03:00:12.000Z\n#EXTINF:2.000,\nsegE.ts\n",
        )
        record(sess, "segE.ts", b"E" * 10)
        names = [e["name"] for e in sess._live_dvr["index"]]
        # 03:00:06 … 03:00:14: everything older than the 4 s window is gone.
        assert names and names[-1] == "seg-00004.ts", names
        assert "seg-00003.ts" not in names, names
    finally:
        LIVE_DVR_MAX_SEC = saved_sec
    forget(sess)
    assert coverage(sess)["segments"] == 0


if __name__ == "__main__":
    _selfcheck()
    print("live_dvr selfcheck ok")
