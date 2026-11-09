import json
import logging
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logging.basicConfig(level=logging.INFO)
logging.getLogger("services.preview.prog_head").setLevel(logging.INFO)
import services.preview.prog_head as ph
import services.preview.session as ps

# Videos that HAVE a progressive muxed tier (proven: they are the ones with a
# cached head today). Warmed at height 720, a key that is NOT cached yet, so the
# tier is at its cap and each warm is a fresh entry that must displace an old one.
IDS = sorted(
    p.name.split("_")[0]
    for p in Path(r"H:\VOD.RIP-data\kd_preview\prog_head").glob("*_360.bin")
)[:20]
assert len(IDS) == 20, IDS
H = 720
URLS = [f"https://www.youtube.com/watch?v={i}" for i in IDS]

REAL = Path(r"H:\VOD.RIP-data\kd_preview\prog_head")
tmp = Path(tempfile.mkdtemp(prefix="budget-")) / "prog_head"
tmp.mkdir(parents=True)
for p in REAL.glob("*"):
    shutil.copy2(p, tmp / p.name)
ph.preview_root = lambda: tmp.parent
OLD_CAP = 256 * 1024 * 1024
ph._PROG_HEAD_MAX_BYTES = OLD_CAP
deps = ps._prog_head_deps()

print("CAP_OLD_MB", round(OLD_CAP / 1e6, 1), "USAGE_BEFORE_MB", round(ph._dir_usage(tmp) / 1e6, 1))

# BEFORE: the old gate's arithmetic (usage + need > limit -> refuse, remember it).
est = 436_917  # the size from the reported refusal
for vid in IDS:
    if ph._dir_usage(tmp) + est > OLD_CAP:
        ph._note_budget_refusal(vid)
def _tier(vid, h):
    found = ph._prog_head_lookup(vid, h)
    if not found:
        return {"ready": False, "reason": "budget" if ph._budget_refused(vid) else ""}
    path, total, _meta = found
    import json as _j
    meta = _j.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    return {"ready": True, "bytes": path.stat().st_size,
            "seconds": meta.get("head_seconds"), "total": total}


before = [_tier(i, H) for i in IDS]
print("BEFORE ready_true", sum(1 for s in before if s["ready"]),
      "reason_budget", sum(1 for s in before if s.get("reason") == "budget"))

evictions = {"n": 0}


class _Count(logging.Handler):
    def emit(self, rec):
        msg = rec.getMessage()
        if "evicted" in msg and "LRU" in msg:
            import re as _re

            m = _re.search(r"evicted (\d+)", msg)
            if m:
                evictions["n"] += int(m.group(1))


ph.logger.addHandler(_Count())

# A refusal is advisory (300 s): a legit retry must be allowed to reconsider,
# so clear it for the AFTER pass, exactly like a client hover minutes later.
with ph._BUDGET_REFUSED_LOCK:
    ph._BUDGET_REFUSED.clear()
t0 = time.monotonic()
results = {}
with ThreadPoolExecutor(max_workers=2) as pool:
    futs = {pool.submit(ph._youtube_prog_head_warm, u, i, H, deps): i
            for u, i in zip(URLS, IDS)}
    for f in futs:
        results[futs[f]] = f.result()
print("WARM_OK", sum(1 for v in results.values() if v), "of", len(IDS))
after = [_tier(i, H) for i in IDS]
print("WARM_SECONDS", round(time.monotonic() - t0, 1))
print("AFTER ready_true", sum(1 for s in after if s["ready"]),
      "reason_budget", sum(1 for s in after if s.get("reason") == "budget"))
print("EVICTED", evictions["n"])
for i, (b, a) in enumerate(zip(before, after)):
    if i < 4:
        print("  ", IDS[i], "before", json.dumps(b), "after", json.dumps(a))
usage = ph._dir_usage(tmp)
print("USAGE_AFTER_MB", round(usage / 1e6, 1), "CAP_MB", round(OLD_CAP / 1e6, 1),
      "UNDER_CAP", usage <= OLD_CAP, "files", len(list(tmp.glob("*.bin"))))
sizes = sorted(p.stat().st_size for p in tmp.glob("*.bin"))
print("HEAD_BYTES min/median/max", sizes[0], sizes[len(sizes) // 2], sizes[-1])
