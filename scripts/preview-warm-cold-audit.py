"""Why is a row the panel RENDERS still cold? Plan membership + disk state.

The contract is about rows a user can click, so this walks the newest
`--per-channel` rows of the `--channels` biggest channels in the archive and asks
the LIVE route for each one (`GET /api/preview/warm/status?url=`). Every cold row
is then classified — a percentage says nothing about which of these it is:

  a  IN PLAN, HEAD ON DISK   the capture happened and the store refuses to serve
                             it (past the serving TTL, meta incomplete, no
                             playlist) — a capture-path problem
  b  IN PLAN, NO HEAD        the planner named the row and nothing ever wrote a
                             head for it (dead/upstream/in-progress mark, or the
                             pass never reached it) — a scheduling problem
  c  NOT IN PLAN             the planner never saw the row (its channel is not in
                             `settings.saved_channels[].vodVideos`, or the row is
                             past retention / beyond rank) — an INPUT problem

Usage (hidden, caged — never a bare console):

    pythonw.exe scripts/hidden-py.py --cpu 20 scripts/preview-warm-cold-audit.py
    pythonw.exe scripts/hidden-py.py --cpu 20 scripts/preview-warm-cold-audit.py --channels 30 --per-channel 8 --json

Read-only: one route GET per row plus `build_plan()` / `plan_youtube_rows()` from
settings on disk. No capture, no resolve, no state write.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

DB = Path("H:/VOD.RIP-data/archive.db")


URL_FOR = {
    "twitch": "https://www.twitch.tv/videos/{}",
    "kick": "https://kick.com/video/{}",
    "youtube": "https://www.youtube.com/watch?v={}",
}


def _rows_from_db(db_path: Path, channels: int, per_channel: int):
    """Newest `per_channel` rows of the `channels` biggest RENDERABLE channels.

    `archive.db.videos` is the only table on this box that names a channel's
    videos (`platform, video_id, channel, title, started_at, ...`); it has no url
    column, so the url is built with the same forms the app uses
    (`warm_refresher.py:830`, and `vod_identity`'s kick/ twitch forms). Rows are
    ordered by `started_at` (the app's own "newest" key, `_started_ts`).
    """
    con = sqlite3.connect(db_path.as_posix(), timeout=10)
    table, chan, ts, idcol = "videos", "channel", "started_at", "video_id"
    cols = {r[1].lower() for r in con.execute(f"PRAGMA table_info({table})")}
    missing = {chan, ts, idcol, "platform"} - cols
    if missing:
        return [], f"{table} is missing {missing} (cols={sorted(cols)})"
    # ONLY RENDERABLE ROWS. `videos` also records LIVE sessions under the same
    # channel (`kind='live'`, id `twitch-live-<slug>-<ms>` / `kick-live-...`):
    # those have no VOD url and no head, so counting them invents cold rows that
    # no click can reach. The panel renders `vod`/`video`/`highlight`/`clip`.
    kinds = "('vod','video','highlight','clip')"
    top = con.execute(
        f"select {chan}, count(*) c from {table} "
        f"where platform in ('twitch','kick','youtube') and kind in {kinds} "
        f"group by {chan} order by c desc limit ?",
        (int(channels),),
    ).fetchall()
    out = []
    for name, _count in top:
        got = con.execute(
            f"select video_id, platform, {ts}, kind from {table} where {chan}=? "
            f"and platform in ('twitch','kick','youtube') and kind in {kinds} "
            f"order by coalesce({ts}, 0) desc limit ?",
            (name, int(per_channel)),
        ).fetchall()
        for vid, platform, when, kind in got:
            fmt = URL_FOR.get(str(platform).strip().lower())
            if not fmt or not vid:
                continue
            out.append(
                {
                    "channel": name,
                    "url": fmt.format(vid),
                    "platform": str(platform),
                    "vid": str(vid),
                    "kind": kind,
                    "ts": when,
                }
            )
    return out, f"table={table} date_col={ts} channels={len(top)}"


def _status(base: str, url: str) -> dict:
    target = base + "/api/preview/warm/status?url=" + urllib.parse.quote(url, safe="")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(target, timeout=30) as resp:
                return json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001 - a route miss is data, not a crash
            if attempt == 2:
                return {"ready": False, "seconds": 0.0, "error": str(exc)[:80]}
            time.sleep(1.0)
    return {}


def _plan_membership():
    """The app's own planner, run in this process against the same settings."""
    from services.preview import warm_refresher as W

    saved = W._settings_saved_channels()
    plan = W.build_plan(saved)
    vod_keys = {r["key"] for r in plan["rows"]}
    vod_deferred = {r["key"] for r in plan.get("deferred") or []}
    yt_rows = W.plan_youtube_rows(
        saved, max_rows=W.youtube_leg_row_cap(saved)
    )
    yt_ids = {r["vid"] for r in yt_rows}
    rendered_yt = W.youtube_rendered_rows(saved)
    rendered_yt_ids = {r["vid"] for r in rendered_yt["rows"]}
    yt_unwarmable = {
        r["vid"]: r.get("reason") or "no_youtube_identity"
        for r in rendered_yt["not_warmable"]
    }
    settings_channels = {
        str((c or {}).get("displayName") or (c or {}).get("id") or "").strip().lower()
        for c in saved
    }
    settings_yt_channels = {
        str((c or {}).get("displayName") or (c or {}).get("id") or "").strip().lower()
        for c in saved
        if any(
            str((r or {}).get("platform") or "").strip().lower() == "youtube"
            for r in ((c or {}).get("vodVideos") or [])
        )
    }
    return {
        "vod_keys": vod_keys,
        "vod_deferred": vod_deferred,
        "yt_ids": yt_ids,
        "rendered_yt_ids": rendered_yt_ids,
        "yt_unwarmable": yt_unwarmable,
        "yt_planned": len(yt_ids),
        "channels": settings_channels,
        "yt_channels": settings_yt_channels,
        "plan_rows": len(plan["rows"]),
        "plan_youtube_rows": len(yt_rows),
        "deferred_summary": plan["stats"].get("deferred_summary") or {},
    }


def _disk(platform: str, url: str, vid: str) -> dict:
    """What the head stores say, WITHOUT the route (head bytes + serving verdict)."""
    try:
        from services.preview import prog_head

        if platform.lower() == "youtube":
            st = prog_head.prog_head_status(url)
            return {
                "bytes": int(st.get("bytes") or 0),
                "ready": bool(st.get("ready")),
                "age_sec": st.get("age_sec"),
            }
        from services.preview import vod_head

        st = vod_head.head_status(platform, vid) if hasattr(vod_head, "head_status") else {}
        return {
            "bytes": int((st or {}).get("bytes") or 0),
            "ready": bool((st or {}).get("ready")),
            "age_sec": (st or {}).get("age_sec"),
        }
    except Exception as exc:  # noqa: BLE001 - a status read must not stop the walk
        return {"bytes": 0, "ready": False, "age_sec": None, "error": str(exc)[:80]}


def _marks():
    """The two persisted maps that answer "was it attempted?"."""
    from services.preview import warm_refresher as W

    try:
        state = W.load_state()
    except Exception:  # noqa: BLE001
        state = {}
    return {
        "dead": set(state.get("dead") or []),
        "in_progress": set((state.get("in_progress") or {})),
        "done": set(state.get("done") or []),
        "pass_rows": len(state.get("plan_id") or ""),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--channels", type=int, default=30)
    ap.add_argument("--per-channel", type=int, default=8)
    ap.add_argument("--top", type=int, default=8, help="ranks counted as the contract")
    ap.add_argument("--base", default="http://127.0.0.1:7897")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    rows, db_note = _rows_from_db(Path(args.db), args.channels, args.per_channel)
    if not rows:
        print(f"archive: {db_note}; no rows")
        return 2
    plan = _plan_membership()
    marks = _marks()

    from services.preview.vod_head import vod_identity
    from services.preview.warm_refresher import _yt_id

    out = []
    for row in rows:
        platform = row["platform"]
        plat = {"twitch": "Twitch", "kick": "Kick", "youtube": "YouTube"}.get(
            platform.lower(), platform
        )
        if plat == "YouTube":
            # `vod_identity` is Twitch/Kick ONLY (`vod_head.py:1388` asserts it is
            # None for a youtube url): asking it for a YouTube row answered "" and
            # made every YouTube row look unplanned. The leg's own id extractor is
            # `_yt_id`, the same one `plan_youtube_rows` keys on.
            vid = _yt_id(row["url"]) or ""
            key = vid
        else:
            ident = vod_identity(row["url"], plat)
            vid = ident[1] if ident else ""
            key = f"{ident[0].lower()}_{ident[1]}" if ident else ""
        st = _status(args.base, row["url"])
        warm = bool(st.get("ready")) and float(st.get("seconds") or 0) >= 5
        entry = {
            **row,
            "platform": plat,
            "vid": vid,
            "key": key,
            "route_ready": bool(st.get("ready")),
            "route_seconds": float(st.get("seconds") or 0),
            "session": bool(st.get("session_available")),
            "warm": warm,
            "head_mode": st.get("head_mode"),
            "head_source": st.get("head_source"),
        }
        if warm:
            entry["class"] = "warm"
        elif plat == "YouTube":
            in_plan = vid in plan["yt_ids"]
            disk = _disk(plat, row["url"], vid)
            chan = row["channel"].strip().lower()
            entry.update(
                in_plan=in_plan,
                head_bytes=disk["bytes"],
                head_age_sec=disk["age_sec"],
                channel_in_settings=chan in plan["channels"],
                channel_in_yt_settings=chan in plan["yt_channels"],
            )
            if in_plan and disk["bytes"] > 0:
                entry["class"] = "a: planned + head on disk"
            elif in_plan:
                entry["class"] = "b: planned, no head"
            elif vid in plan["yt_unwarmable"]:
                entry["class"] = (
                    "not_warmable: " + str(plan["yt_unwarmable"][vid])
                )
            else:
                entry["class"] = "c: not planned"
        else:
            in_plan = key in plan["vod_keys"]
            deferred = key in plan["vod_deferred"]
            disk = _disk(plat, row["url"], vid)
            entry.update(
                in_plan=in_plan,
                in_deferred=deferred,
                head_bytes=disk["bytes"],
                head_age_sec=disk["age_sec"],
                dead=key in marks["dead"],
                in_progress=key in marks["in_progress"],
            )
            if in_plan and disk["bytes"] > 0:
                entry["class"] = "a: planned + head on disk"
            elif in_plan:
                entry["class"] = "b: planned, no head"
            elif deferred:
                entry["class"] = "b2: planned then deferred (past retention)"
            else:
                entry["class"] = "c: not planned"
        out.append(entry)

    if args.json:
        print(json.dumps({"db": db_note, "plan": {
            k: v for k, v in plan.items()
            if k not in ("vod_keys", "vod_deferred", "yt_ids", "channels", "yt_channels")
        }, "rows": out}, indent=1, default=str))
        return 0

    print(f"archive: {db_note}")
    print(
        f"plan: rows={plan['plan_rows']} youtube_rows={plan['plan_youtube_rows']} "
        f"vod_deferred={len(plan['vod_deferred'])} {plan['deferred_summary']}"
    )
    for plat in ("Twitch", "Kick", "YouTube"):
        sub = [r for r in out if r["platform"] == plat]
        if not sub:
            continue
        cold = [r for r in sub if not r["warm"]]
        print(f"\n{plat}: n={len(sub)} warm={len(sub) - len(cold)} ({100.0 * (len(sub) - len(cold)) / len(sub):.0f}%)")
        if plat == "YouTube":
            # THE INVARIANT: every rendered row is either warm or in the plan.
            rendered = {r["vid"] for r in sub} & plan.get("rendered_yt_ids", set())
            planned = plan["yt_ids"]
            warm_yt = {r["vid"] for r in sub if r["warm"]}
            missing = rendered - planned - warm_yt
            print(
                f"   rendered={len(rendered)} planned={len(planned)} "
                f"rendered_not_planned={len(missing)}"
                + (f" {sorted(missing)[:8]}" if missing else "")
            )
        for label, count in sorted(Counter(r["class"] for r in cold).items()):
            print(f"   {label:42s} {count}")
        for r in cold:
            extra = []
            if "head_bytes" in r:
                extra.append(f"head={r['head_bytes']}B age={None if r['head_age_sec'] is None else round(float(r['head_age_sec']) / 3600.0, 1)}h")
            if r.get("dead"):
                extra.append("DEAD-MARKED")
            if r.get("in_progress"):
                extra.append("IN-PROGRESS-MARK")
            if "channel_in_settings" in r and not r["channel_in_settings"]:
                extra.append("channel NOT in settings")
            elif "channel_in_yt_settings" in r and not r["channel_in_yt_settings"]:
                extra.append("channel has no YouTube rows in settings")
            print(
                f"     {r['class'][:3]:3s} {r['vid']:12s} {r['channel'][:22]:22s} "
                f"ready={int(r['route_ready'])} s={r['route_seconds']:.0f} "
                f"mode={r['head_mode']} {' '.join(extra)}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
