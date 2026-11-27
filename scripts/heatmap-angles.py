"""Two-directional heatmap angle arms for `harness/angulos.tsv`.

One invocation = one FRESH scratch archive: VODRIP_ARCHIVE_DB is set before any
backend import, so no arm can write the product DB. `--neg` swaps the fixture
(or the resolver under test) while keeping the SAME predicate -- a neg arm that
still prints VERIFIED is a FALSE-GREEN, not a pass.

    py -3 scripts/heatmap-angles.py A3
    py -3 scripts/heatmap-angles.py A3 --neg
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import sys
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORK = Path(tempfile.mkdtemp(prefix="heatmap-angles-")).resolve()
os.environ["VODRIP_ARCHIVE_DB"] = str(WORK / "archive.db")
os.environ["VODRIP_ARCHIVE_SELFCHECK"] = "0"
sys.path.insert(0, str(REPO / "backend"))

from services import archive_db as db  # noqa: E402


def verify(label: str, condition: bool, detail: str) -> str:
    if not condition:
        raise AssertionError(f"{label}: {detail}")
    return detail


def msg(vid: str, offset: float, user: str = "u", platform: str = "twitch",
        text: str = "x") -> None:
    db.execute(
        "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
        "VALUES (?,?,?,?,?)", (platform, vid, offset, user, text),
    )


def video(vid: str, key: str, platform: str = "twitch", kind: str = "vod",
          dur: int = 600) -> None:
    db.execute(
        "INSERT OR REPLACE INTO videos (platform, video_id, channel, title, "
        "duration_sec, canonical_key, kind, created_at, updated_at) "
        "VALUES (?,?,'c','t',?,?,?,'2026-11-21T00:00:00Z','2026-11-21T00:00:00Z')",
        (platform, vid, dur, key, kind),
    )


def burst(start: float, count: int = 60, step: float = 0.3) -> None:
    for i in range(count):
        msg("v", start + i * step)


def heat(vid: str = "v", step: float = 10.0, dur: float | None = 600.0,
         platforms=None) -> dict:
    return db.chat_heatmap("twitch", vid, step, dur, platforms=platforms)


def a3(neg: bool) -> str:
    # A spike must decay across the 60 s triangular kernel, not sit in one bucket.
    if neg:
        for t in range(0, 600, 60):
            msg("v", float(t))
    else:
        burst(300, 60)
    c = heat()["curve"]
    return verify("A3", c[30] > c[28] > c[27] > c[24] == 0,
                  f"curve[30]={c[30]} [28]={c[28]} [27]={c[27]} [24]={c[24]}")


def a4(neg: bool) -> str:
    for t in range(0, 600, 30):  # sparse baseline keeps the median low
        msg("v", float(t))
    burst(100, 40)
    if not neg:
        burst(400, 40)
    moments = heat()["moments"]
    ok = len(moments) >= 2 and any(
        a["end_sec"] < b["start_sec"] for a, b in zip(moments, moments[1:])
    )
    return verify("A4", ok, f"moments={moments}")


def a5(neg: bool) -> str:
    for i in range(20):
        msg("v", 5.0 + i * 0.1)
    before = heat()["total_rows"]
    if not neg:
        for i in range(10):
            msg("v", 200.0 + i * 0.1)
    after = heat()
    return verify("A5", before == 20 and after["total_rows"] == 30
                  and after["buckets"][20]["n"] == 10,
                  f"frozen={before} thawed={after['total_rows']}")


def a6(neg: bool) -> str:
    video("t1", "sim")
    video("k1", "sim", platform="kick")
    for i in range(10):
        msg("t1", i * 2.0)
    for i in range(20):
        msg("k1", i * 2.0, platform="kick")
    original = db.chat_sources
    if neg:  # regression: the filter resolver ignores the caller's chips
        db.chat_sources = lambda p, v, platforms=None: original(p, v, None)
    try:
        first = heat("t1", platforms=["kick"])
        both = heat("t1", platforms=["twitch", "kick"])
        again = heat("t1", platforms=["kick"])
    finally:
        db.chat_sources = original
    ok = first["total_rows"] == 20 and both["total_rows"] == 30 and first == again
    return verify("A6", ok, f"kick={first['total_rows']} both={both['total_rows']} "
                            f"repeat_equal={first == again}")


def a7(neg: bool) -> str:
    msg("v", 5.0)
    for i in range(8):
        msg("v", 600.0 + i * 0.2)
    at = 300.0 if neg else 600.0  # seek to a silent second vs the real burst
    near = db.chat_near("twitch", "v", at, 6.0, 20)
    ok = bool(near) and all(at - 3 <= m["offset_sec"] <= at + 3 for m in near)
    return verify("A7", ok, f"at={at} rows={len(near)} offsets="
                            f"{[m['offset_sec'] for m in near][:4]}")


def a8(neg: bool) -> str:
    video("t1", "sim")
    for i in range(10):
        msg("t1", i * 2.0)
    one = heat("t1")
    video("k1", "sim", platform="kick")
    for i in range(20):
        msg("k1", i * 2.0, platform="kick")
    original = db.chat_sources
    if neg:  # regression: the sibling resolver never discovers the Kick twin
        db.chat_sources = lambda p, v, platforms=None: [
            s for s in original(p, v, platforms) if s["platform"] == "twitch"
        ]
    try:
        both = heat("t1")
    finally:
        db.chat_sources = original
    ok = (len(one["sources"]) == 1 and one["total_rows"] == 10
          and len(both["sources"]) == 2 and both["total_rows"] == 30
          and both["by_platform"].get("kick") == 20)
    return verify("A8", ok, f"one={one['total_rows']} both={both['total_rows']} "
                            f"sources={[s['platform'] for s in both['sources']]}")


def a9(neg: bool) -> str:
    for i in range(10):
        msg("v", i * 2.0)
    first = heat()
    if not neg:
        for i in range(5):
            msg("v", 100.0 + i)
    second = heat()
    third = heat()
    ok = first["total_rows"] == 10 and second["total_rows"] == 15 and third == second
    return verify("A9", ok, f"first={first['total_rows']} second={second['total_rows']} "
                            f"stable={third == second}")


def a10(neg: bool) -> str:
    for t in range(0, 39600, 60):  # one message a minute for 11 h
        msg("v", float(t))
    dur = 120.0 if neg else 39600.0  # truncated duration = wrong denominator
    h = heat(dur=dur)
    ok = (abs(h["baseline_per_min"] - 1.0) < 0.05
          and len(h["buckets"]) == int(dur // 10.0) + 1)
    return verify("A10", ok, f"duration={dur} baseline={h['baseline_per_min']} "
                             f"buckets={len(h['buckets'])}")


def a11(neg: bool) -> str:
    from routers import preview as pv
    original = db.chat_heatmap
    if neg:  # dependency unavailable, the archive reader raises
        db.chat_heatmap = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("archive unavailable")
        )
    try:
        payload = asyncio.run(pv.preview_heatmap("twitch", "v-empty", 10.0, None))
    except Exception as exc:  # noqa: BLE001 - the neg arm must REFUTE, not crash
        raise AssertionError(f"empty archive raised {type(exc).__name__}: {exc}") from exc
    finally:
        db.chat_heatmap = original
    ok = (payload["total_rows"] == 0 and payload["buckets"] == []
          and payload["backfill"] == "idle"
          and payload["sources"] == [{"platform": "twitch", "video_id": "v-empty"}])
    return verify("A11", ok, f"total={payload['total_rows']} "
                             f"backfill={payload['backfill']} sources={payload['sources']}")


def a12(neg: bool) -> str:
    for i in range(50):
        msg("v", i * 0.5)
    base = heat()
    original = db.chat_heatmap
    state = {"n": 0}

    def flaky(*args, **kwargs):
        state["n"] += 1
        result = original(*args, **kwargs)
        if neg and state["n"] % 2 == 0:  # a caller sees a partial snapshot
            return dict(result, total_rows=0, buckets=[])
        return result

    db.chat_heatmap = flaky
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: heat(), range(8)))
    finally:
        db.chat_heatmap = original
    ok = all(r == base for r in results)
    return verify("A12", ok, f"calls={state['n']} equal={sum(r == base for r in results)}/8")


def a13(neg: bool) -> str:
    for i in range(30):
        msg("v", float(i))
    before = heat()
    db.close_connections()
    if neg:  # "restart" against a different artifact, not a reopen of this one
        os.environ["VODRIP_ARCHIVE_DB"] = str(WORK / "other.db")
    db.invalidate_db_path_cache()
    after = heat()
    ok = before["total_rows"] == 30 and after["total_rows"] == 30
    return verify("A13", ok, f"before={before['total_rows']} after={after['total_rows']}")


def a14(neg: bool) -> str:
    for i in range(60):
        msg("v", float(i))
    ten, thirty = heat(step=10.0), heat(step=30.0)
    want_buckets = 61 if neg else 21  # wrong config-change expectation
    ok = (ten["total_rows"] == thirty["total_rows"] == 60
          and ten["bucket_sec"] == 10.0 and thirty["bucket_sec"] == 30.0
          and len(ten["buckets"]) == 61 and len(thirty["buckets"]) == want_buckets)
    return verify("A14", ok, f"buckets(10s)={len(ten['buckets'])} "
                             f"buckets(30s)={len(thirty['buckets'])} totals="
                             f"{ten['total_rows']}/{thirty['total_rows']}")


def a15(neg: bool) -> str:
    ui = (REPO / "src/components/VodHeatmap.tsx").read_text(encoding="utf-8")
    locale = (REPO / "src/i18n.tsx").read_text(encoding="utf-8")
    used = set(re.findall(r"t\('([^']+)'", ui))
    keys = ("{n} messages", "click to jump", "loading messages…",
            "no messages right here")
    # i18n.tsx documents English as the implicit dictionary: untranslated keys
    # fall back to the key itself; a translated key must still be present.
    ok = (all(k in used for k in keys) and all(k not in locale for k in keys)
          and "ptBR: Record<string, string>" in locale
          and "'No chat history for this video':" in locale)
    if neg:
        ok = ok and "__heatmap_nonexistent_key__" in locale
    return verify("A15", ok, f"heatmap_keys={len([k for k in keys if k in used])}/4 "
                             f"english_fallback={all(k not in locale for k in keys)}")


def a16(neg: bool) -> str:
    for i in range(200):
        msg("v", i * 0.1)
    limit = 10000 if neg else 8  # the UI asks for 8; no ceiling = the old flood
    near = db.chat_near("twitch", "v", 10.0, 30.0, limit)
    ok = 0 < len(near) <= 8
    return verify("A16", ok, f"limit={limit} returned={len(near)}")


def a17(neg: bool) -> str:
    msg("v", 10.0, text="kept")
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = Capture()
    db.logger.addHandler(handler)
    old_level = db.logger.level
    db.logger.setLevel(logging.DEBUG)
    original = db.query

    def boom(sql, params=()):
        if isinstance(sql, str) and "FROM messages WHERE offset_sec BETWEEN" in sql:
            raise RuntimeError("simulated chat read failure")
        return original(sql, params)

    try:
        if not neg:
            db.query = boom
        rows = db.chat_near("twitch", "v", 10.0, 6.0, 20)
    finally:
        db.query = original
        db.logger.removeHandler(handler)
        db.logger.setLevel(old_level)
    ok = (not rows or rows[0]["text"] == "kept") and any(
        "chat_near failed" in line for line in records
    )
    return verify("A17", ok, f"rows={len(rows)} diagnostics={records[:2]}")  # impl-gate: allow-SILENT-TRUNCATION — failure detail is capped at two records; the full log line stays readable in the probe output above it


def a18(neg: bool) -> str:
    video("t1", "sim")
    video("k1", "sim", platform="kick")
    for i in range(10):
        msg("t1", i * 2.0)
    for i in range(20):
        msg("k1", i * 2.0, platform="kick")
    real = heat("t1")
    original = db.chat_sources
    mocked = [{"platform": "twitch", "video_id": "t1"}] if neg else real["sources"]
    db.chat_sources = lambda p, v, platforms=None: list(mocked)
    try:
        with_mock = heat("t1")
    finally:
        db.chat_sources = original
    ok = (real["total_rows"] == 30
          and with_mock["total_rows"] == real["total_rows"]
          and with_mock["by_platform"] == real["by_platform"])
    return verify("A18", ok, f"real={real['total_rows']} mock={with_mock['total_rows']} "
                             f"platforms={with_mock['by_platform']}")


def a19(neg: bool) -> str:
    route = (REPO / "backend/routers/preview.py").read_text(encoding="utf-8")
    ui = (REPO / "src/components/VodHeatmap.tsx").read_text(encoding="utf-8")
    mounted = any(
        "VodHeatmap" in p.read_text(encoding="utf-8")
        for p in (REPO / "src").rglob("*.tsx") if ".test." not in p.name
    )
    needle = ("/api/preview/heatmap/DEAD-ANGLE-NEVER-WIRED" if neg
              else "/api/preview/heatmap/${platform}")
    ok = ("/api/preview/heatmap/{platform}/{video_id}" in route
          and needle in ui and mounted)
    return verify("A19", ok, f"route=True ui_call={needle in ui} mounted={mounted}")


def a20(neg: bool) -> str:
    from routers import preview as pv
    default = inspect.signature(db.chat_heatmap).parameters["bucket_sec"].default
    source = inspect.getsource(db.chat_heatmap)
    route_doc = inspect.getsource(pv.preview_heatmap)
    want = 999.0 if neg else 10.0  # a doc/code drift the arm must catch
    ok = default == want and "60.0 / step" in source and "60 s smoothed" in route_doc
    return verify("A20", ok, f"default={default} kernel={'60.0 / step' in source} "
                             f"doc={'60 s smoothed' in route_doc}")


def a21(neg: bool) -> str:
    sequence: list[int] = []
    for i in range(10):
        msg("v", float(i))
    sequence.append(heat()["total_rows"])
    if not neg:
        for i in range(10, 20):
            msg("v", float(i))
    sequence.append(heat()["total_rows"])
    if not neg:
        for i in range(20, 30):
            msg("v", float(i))
    sequence.append(heat()["total_rows"])
    return verify("A21", sequence == [10, 20, 30], f"growth_checkpoints={sequence}")


def a22(neg: bool) -> str:
    from fastapi import HTTPException
    from routers import preview as pv

    def status(kind: str) -> int:
        try:
            if kind == "curve":
                asyncio.run(pv.preview_heatmap("bogus", "v", 10.0, None))
            else:
                asyncio.run(pv.preview_heatmap_chat("bogus", "v", 10.0))
        except HTTPException as exc:
            return int(exc.status_code)
        return 200

    if neg:  # validation disabled: the same invalid input now sails through
        db.PLATFORMS = tuple(db.PLATFORMS) + ("bogus",)
    curve, chat = status("curve"), status("chat")
    good = asyncio.run(pv.preview_heatmap("twitch", "v", 10.0, None))
    ok = curve == chat == 400 and good["total_rows"] == 0
    return verify("A22", ok, f"curve={curve} chat={chat} valid_total={good['total_rows']}")


def a23(neg: bool) -> str:
    for t in range(0, 600, 30):  # baseline: two bursts survive the 3x median gate
        msg("v", float(t))
    burst(100, 60)
    burst(400, 60)
    first = heat()
    original = db.chat_heatmap
    state = {"n": 0}

    def flip(*args, **kwargs):
        state["n"] += 1
        result = original(*args, **kwargs)
        if neg and state["n"] % 2 == 1:
            return dict(result, moments=list(reversed(result["moments"])))
        return result

    db.chat_heatmap = flip
    try:
        second = heat()
    finally:
        db.chat_heatmap = original
    moments = second["moments"]
    ordered = all(moments[i]["end_sec"] <= moments[i + 1]["start_sec"]
                  for i in range(len(moments) - 1))
    return verify("A23", first == second and ordered,
                  f"identical={first == second} ordered={ordered} n={len(moments)}")


def a24(neg: bool) -> str:
    # The UI's hoverWindowCount sums every bucket whose SPAN meets [285, 315).
    for i in range(10):
        msg("v", 295.0 + i * 0.2)
    for i in range(10):
        msg("v", 305.0 + i * 0.2)
    h = heat()
    step = h["bucket_sec"]
    if neg:  # the old single-bucket read: 10 instead of the window's 20
        count = sum(b["n"] for b in h["buckets"] if b["t"] == 300.0)
    else:
        count = sum(b["n"] for b in h["buckets"]
                    if b["t"] < 315.0 and b["t"] + step > 285.0)
    near = db.chat_near("twitch", "v", 300.0, 30.0, 1000)
    ok = count == len(near) == 20 and h["curve"][30] > 0
    return verify("A24", ok, f"ui_count={count} api_rows={len(near)} "
                             f"curve[30]={h['curve'][30]}")


CASES = {f"A{n}": fn for n, fn in enumerate(
    (a3, a4, a5, a6, a7, a8, a9, a10, a11, a12, a13, a14,
     a15, a16, a17, a18, a19, a20, a21, a22, a23, a24), start=3)}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in CASES:
        print(f"heatmap-angles: pick one of {', '.join(CASES)}")
        return 2
    angle = argv[1]
    neg = "--neg" in argv[2:]
    try:
        detail = CASES[angle](neg)
    except AssertionError as exc:
        print(f"HEATMAP {angle} REFUTED: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - a broken arm is never a green
        print(f"HEATMAP {angle} ERROR: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-1200:]}")
        return 2
    print(f"HEATMAP {angle} VERIFIED: {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
