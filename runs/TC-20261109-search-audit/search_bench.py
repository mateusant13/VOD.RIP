"""Search audit harness (temporary; deleted after the audit).

Two instruments, same 20-query set:

  --via local  imports backend/services/archive_db.py IN THIS PROCESS against
               the live archive and calls archive_db.search() directly. The
               result cache is cleared before each uncached pass, so the
               number is the real pass cost. This is the BEFORE/AFTER
               instrument for code changes.
  --via http   hits the running API (the user's real path, JSON included).

Usage:
  py -3 tmp/search_bench.py --via local --label before --out tmp/sb-before.json
  py -3 tmp/search_bench.py --via http  --label http   --out tmp/sb-http.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

API = "http://127.0.0.1:7897/api/archive/search"

# (id, query, filters) — 20 queries: titles, channel names, transcript
# fragments, a miss, an empty string, a very long string.
QUERIES: list[tuple[str, str, dict]] = [
    ("t1_title_domingao", "DOMINGÃO COM O HOMEM DO CAMPO", {"source": "video"}),
    ("t2_title_legends", "LEGENDS ALWAYS DIE", {"source": "video"}),
    ("t3_title_magik", "Rank 1 MAGIK rolling OAA", {"source": "video"}),
    ("t4_title_precisamos", "precisamos passar de ano", {"source": "video"}),
    ("c1_channel_jynxzi", "jynxzi", {}),
    ("c2_channel_caedrel", "caedrel", {}),
    ("c3_channel_mandiocaa", "Mandiocaa", {}),
    ("x1_ingenavel", "Ingenável, embrochável", {}),
    ("x2_titi_artur", "Titi Artur Lanches", {}),
    ("x3_entro_na_live", "entro na live e já me identifico", {}),
    ("x4_vale_estranheza", "vale da estranheza", {}),
    ("x5_tudo_isso_muda", "tudo isso muda quando", {}),
    ("x6_autistando", "autistando hard", {}),
    ("m1_miss", "zyzzxqvbnm", {}),
    ("e1_empty", "", {}),
    ("e2_long", "a" * 500, {}),
    ("h1_lubu", "lubu", {}),
    ("h2_lubu_jogando", "lubu jogando", {}),
    ("d1_cesar", "dai a cesar o que é de cesares", {}),
    ("d2_diacritics", "flexões póstuma gráficos", {}),
]

# Correctness anchors: query id -> (platform, video_id) that MUST be rank 1
# (exact/video-title queries) and that MUST appear at all (broad).
RANK1 = {
    "t1_title_domingao": ("youtube", "sVfLiVU8YD0"),
    "t2_title_legends": ("kick", "kick-live-sorrisolol-1794188653696"),
    "t3_title_magik": ("twitch", "2923631744"),
    "t4_title_precisamos": ("youtube", "I-7wAtgmTCc"),
}
MUST_FIND = {
    "x1_ingenavel": ("youtube", "7lc1GxEEvhM"),
    "x2_titi_artur": ("youtube", "7lc1GxEEvhM"),
    "x3_entro_na_live": ("youtube", "7lc1GxEEvhM"),
    "c1_channel_jynxzi": ("youtube", "jynxzi"),
}

MODES = ("exact", "broad", "semantic")


def _ms(fn):
    t0 = time.perf_counter()
    try:
        out = fn()
        err = None
    except Exception as exc:  # noqa: BLE001 - the harness records failures
        out, err = None, f"{type(exc).__name__}: {exc}"
    return (time.perf_counter() - t0) * 1000.0, out, err


def _local_search(q, filters, mode, limit=20):
    from services import archive_db

    box: list[str] = []
    return archive_db.search(
        q,
        platform=filters.get("platform"),
        channel=filters.get("channel"),
        source=filters.get("source", "both"),
        limit=limit,
        mode=mode,
        _channel_hint_out=box,
    )


def _http_search(q, filters, mode, limit=20):
    params = {"q": q, "mode": mode, "limit": limit, **filters}
    url = API + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=180) as r:
        body = json.loads(r.read().decode())
    if body.get("error"):
        raise RuntimeError(body["error"])
    return body["hits"]


def _shape(hits):
    return [
        {
            "kind": h.get("kind"),
            "platform": h.get("platform"),
            "video_id": h.get("video_id"),
            "channel": h.get("channel"),
            "offset": h.get("offset_sec"),
            "score": round(float(h.get("score") or 0), 4),
            "partial": h.get("partial"),
            "text": (h.get("text") or "")[:60],
        }
        for h in hits[:5]
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--via", choices=("local", "http"), default="local")
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", default="")
    ap.add_argument("--repeat", type=int, default=2)
    args = ap.parse_args()

    if args.via == "local":
        from services import archive_db

        archive_db._ensure_schema_ready()
    rows: list[dict] = []
    for qid, q, filters in QUERIES:
        for mode in MODES:
            times: list[float] = []
            hits = None
            err = None
            for i in range(max(1, args.repeat)):
                if args.via == "local":
                    # Uncached: the FIRST call of each repeat is what we time;
                    # drop the memo so repeat #2 is a genuine second pass.
                    with archive_db._search_cache_lock:
                        archive_db._search_cache.clear()
                    ms, hits, err = _ms(lambda: _local_search(q, filters, mode))
                else:
                    ms, body, err = _ms(lambda: _http_search(q, filters, mode))
                    hits = body
                times.append(ms)
            row = {
                "id": qid,
                "q": q if len(q) <= 60 else q[:57] + "...",
                "mode": mode,
                "filters": filters,
                "ms_first": round(times[0], 1),
                "ms_min": round(min(times), 1),
                "ms_max": round(max(times), 1),
                "ms_median": round(statistics.median(times), 1),
                "n_hits": len(hits) if hits is not None else None,
                "error": err,
                "top": _shape(hits) if hits else [],
            }
            rows.append(row)
            print(
                f"{qid:22s} {mode:8s} first={row['ms_first']:9.1f} "
                f"med={row['ms_median']:9.1f} hits={row['n_hits']} {err or ''}"
            )

    # ---- correctness -----------------------------------------------------
    verdicts: list[dict] = []
    for row in rows:
        qid = row["id"]
        found = {(t["platform"], t["video_id"]) for t in row["top"]}
        top1 = (row["top"][0]["platform"], row["top"][0]["video_id"]) if row["top"] else None
        want_rank1 = RANK1.get(qid)
        want_find = MUST_FIND.get(qid)
        if want_rank1:
            ok = top1 == want_rank1
            verdicts.append({"id": qid, "mode": row["mode"], "check": "rank1",
                             "want": want_rank1, "got": top1, "ok": ok})
        if want_find and row["mode"] != "exact":
            if qid.startswith("c"):
                ok = any((t["platform"], t["channel"]) == want_find for t in row["top"])
            else:
                ok = want_find in found
            verdicts.append({"id": qid, "mode": row["mode"], "check": "found",
                             "want": want_find, "got": top1, "ok": ok})

    # ---- per-mode percentiles -------------------------------------------
    summary = {}
    for mode in MODES:
        vals = [r["ms_first"] for r in rows if r["mode"] == mode and r["error"] is None]
        errs = [r for r in rows if r["mode"] == mode and r["error"]]
        if not vals:
            summary[mode] = {"n": 0, "errors": len(errs)}
            continue
        vals.sort()
        summary[mode] = {
            "n": len(vals),
            "errors": len(errs),
            "p50": round(statistics.median(vals), 1),
            "p95": round(vals[min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))], 1),
            "max": round(vals[-1], 1),
            "min": round(vals[0], 1),
            "over_200ms": sum(1 for v in vals if v > 200),
        }

    payload = {
        "label": args.label,
        "via": args.via,
        "repeat": args.repeat,
        "summary": summary,
        "verdicts": verdicts,
        "rows": rows,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    print("\n=== per-mode (uncached first pass) ===")
    print(json.dumps(summary, indent=1))
    print("=== correctness misses ===")
    for v in verdicts:
        if not v["ok"]:
            print("MISS", v)
    print("checked:", len(verdicts), "failed:", sum(1 for v in verdicts if not v["ok"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
