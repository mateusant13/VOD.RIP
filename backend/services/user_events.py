"""What the USER did -- an append-only trail of the owner's own hands.

WHY THIS EXISTS (owner order, 2026-11-15, verbatim): *"you should develop a type
of logging that also logs what events happen that the USER did and caused by the
user. i just tried myself the app, and stuff broke or did not work. this is more
valuable then your isolated tests. you should know when its me testing as a real
user and when its YOU simulating a user."*

The API log answers "what did the server receive". It cannot answer the two
questions that actually decide a defect report:

  1. WHAT DID THE PERSON DO, in what order, and what did they see back?
     A click that produced no request at all is invisible in the API log --
     measured 2026-11-15: five live-tile clicks from a playwright tab produced
     ZERO media frames and the server log showed only three `/api/preview/live`
     POSTs with no follow-up, which does not say whether the click was ignored
     client-side or the frame never arrived.
  2. WAS IT THE OWNER OR A PROBE? A run of mine and a run of his produce
     identical request shapes. Without this column every later analysis mixes
     the two, and his report gets "refuted" by my automation.

So each event carries a `source`:

  owner     -- default. A browser the app did not spawn is the owner's.
  agent     -- a tab this repo's probes drive. Probes set
               `VODRIP_EVENT_SOURCE=agent` (the harness header below does it for
               you) so their noise never overwrites his session.
  unknown   -- nothing identified it.

STORAGE: JSONL, one event per line, under the resolved data dir
(`<data_dir>/user-events/YYYY-MM-DD.jsonl`). Append-only and rotated by DAY, so
a report can say "between 18:10 and 18:40 the owner opened 3 previews and 2 never
painted". No index, no schema migration: this is a trail, not a database.

COST: one `write()` per event on a background thread, bounded queue. A logging
call must never slow a click -- the whole point is to observe the click path.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

# The event vocabulary. Named constants rather than string literals at the call
# sites, so a typo is a NameError instead of a silently unqueryable row.
EV_CLICK = "click"
EV_PREVIEW_OPEN = "preview_open"
EV_PREVIEW_PAINTED = "preview_painted"
EV_PREVIEW_FAILED = "preview_failed"
EV_FILTER_CHANGE = "filter_change"
EV_SECTION_VIEW = "section_view"
EV_TAB_CHANGE = "tab_change"
EV_LIVE_ACTION = "live_action"
EV_ERROR_SEEN = "error_seen"

SOURCE_OWNER = "owner"
SOURCE_AGENT = "agent"
SOURCE_UNKNOWN = "unknown"

_QUEUE: "queue.Queue[Optional[dict]]" = queue.Queue(maxsize=4096)
_WRITER: Optional[threading.Thread] = None
_WRITER_LOCK = threading.Lock()
_DROPPED = 0


def _data_root() -> Path:
    """Where the trail lives: the same data dir the archive uses.

    Read lazily and never cached at import: `disk_hygiene.data_dir()` resolves
    the runtime disk, and a value frozen at import would point at the wrong
    volume after the owner moves the data root.
    """
    override = os.environ.get("VODRIP_EVENT_DIR", "").strip()
    if override:
        return Path(override)
    from services.disk_hygiene import data_dir  # lazy: keeps import light

    return Path(data_dir()) / "user-events"


def _today_file(root: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return root / f"{stamp}.jsonl"


def _writer_loop() -> None:
    """One thread, one append per event, day-rotated. Never raises."""
    while True:
        event = _QUEUE.get()
        if event is None:
            _QUEUE.task_done()
            return
        try:
            root = _data_root()
            root.mkdir(parents=True, exist_ok=True)
            line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            with open(_today_file(root), "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001 - a trail must never fail a request
            pass
        finally:
            _QUEUE.task_done()


def _ensure_writer() -> None:
    global _WRITER
    if _WRITER is not None and _WRITER.is_alive():
        return
    with _WRITER_LOCK:
        if _WRITER is not None and _WRITER.is_alive():
            return
        t = threading.Thread(target=_writer_loop, name="user-events", daemon=True)
        t.start()
        _WRITER = t


def source_from_request(user_agent: str = "", explicit: str = "") -> str:
    """Who caused this: the owner, an agent probe, or unknown.

    `explicit` wins (a probe may state it). Otherwise the UA decides: this
    repo's probes drive a real Chrome, so their UA is identical to the owner's --
    which is exactly why the probes must set `VODRIP_EVENT_SOURCE=agent` and why
    an unidentified UA is `unknown` rather than a guess at `owner`.

    `HeadlessChrome` and the Playwright default are called out because those are
    the two shapes the repo's own harnesses produce.
    """
    explicit = (explicit or "").strip().lower()
    if explicit in (SOURCE_OWNER, SOURCE_AGENT):
        return explicit
    ua = (user_agent or "").lower()
    if not ua:
        return SOURCE_UNKNOWN
    if "headless" in ua or "playwright" in ua:
        return SOURCE_AGENT
    return SOURCE_OWNER


def record(
    event: str,
    *,
    source: str = SOURCE_UNKNOWN,
    action: str = "",
    target: str = "",
    surface: str = "",
    ok: Optional[bool] = None,
    ms: Optional[float] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """Append one user-caused event. Never blocks, never raises.

    A FULL QUEUE DROPS AND COUNTS. Blocking here would put the logger on the
    click path, and a full queue means the disk writer is behind -- losing an
    observation is the lesser harm, and `dropped` in `/api/user-events/recent`
    makes the loss visible instead of silent.
    """
    global _DROPPED
    _ensure_writer()
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "epoch": time.time(),
        "event": event,
        "source": source or SOURCE_UNKNOWN,
        "action": action[:80],
        "target": target[:300],
        "surface": surface[:80],
        "ok": ok,
        "ms": round(ms, 1) if isinstance(ms, (int, float)) else None,
    }
    if detail:
        row["detail"] = {
            str(k)[:40]: (v if isinstance(v, (str, int, float, bool, list, dict, type(None))) else str(v))
            for k, v in list(detail.items())[:20]
        }
    try:
        _QUEUE.put_nowait(row)
    except queue.Full:
        _DROPPED += 1


def dropped_count() -> int:
    return _DROPPED


def read_events(limit: int = 200, source: str = "", day: str = "") -> List[dict]:
    """The most recent `limit` events, newest first. Reads today (or `day`) only.

    Reads the file FORWARD and keeps the tail: the file is append-only and a
    day's file can be large, so `readlines()` on it would cost memory in
    proportion to the session's length for a response that only needs the end.
    """
    root = _data_root()
    path = root / f"{day}.jsonl" if day else _today_file(root)
    if not path.exists():
        return []
    keep: List[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001 - a torn line is not a reason to fail
                    continue
                if source and row.get("source") != source:
                    continue
                keep.append(row)
                if len(keep) > limit * 2:
                    del keep[: len(keep) - limit]
    except Exception:  # noqa: BLE001
        return []
    return list(reversed(keep[-limit:]))


def summarize(events: Iterable[dict]) -> Dict[str, Any]:
    """Counts a report can quote: per source, per event, and the slowest win."""
    out: Dict[str, Any] = {"total": 0, "by_source": {}, "by_event": {}, "failures": 0, "slowest": None}
    for e in events:
        out["total"] += 1
        s = e.get("source") or SOURCE_UNKNOWN
        out["by_source"][s] = out["by_source"].get(s, 0) + 1
        ev = e.get("event") or "?"
        out["by_event"][ev] = out["by_event"].get(ev, 0) + 1
        if e.get("ok") is False:
            out["failures"] += 1
        ms = e.get("ms")
        if isinstance(ms, (int, float)):
            if out["slowest"] is None or ms > out["slowest"]["ms"]:
                out["slowest"] = {"ms": ms, "event": ev, "target": (e.get("target") or "")[:80]}
    return out
