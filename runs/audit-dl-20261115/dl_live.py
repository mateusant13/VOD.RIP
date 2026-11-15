"""Audit helper: live capture -> record N seconds -> cancel -> probe."""
import json, os, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dl import post, get, probe, seek, OUT


def run_live(label, url, platform, seconds=15, channel="audit", title="audit"):
    print(f"\n=== {label} live capture for {seconds}s", flush=True)
    body = {"url": url, "platform": platform, "title": title, "channel": channel, "headers": {}}
    code, ttfb, resp = post("/api/download/live", body)
    print(f"  HTTP {code} TTFB {ttfb:.2f}s resp={json.dumps(resp)[:200]}", flush=True)
    res = {"label": label, "endpoint": "/api/download/live", "request": body,
           "http": code, "ttfb_s": round(ttfb, 3), "response": resp}
    if code != 200 or "download_id" not in resp:
        res["verdict"] = "FAIL"
        return res
    dl = resp["download_id"]
    t0 = time.time()
    sizes = []
    # let it record
    while time.time() - t0 < seconds:
        time.sleep(2)
        try:
            st = get_safe(f"/api/download/{dl}")
            p = st.get("output_file")
            sz = os.path.getsize(p) if p and os.path.exists(p) else 0
            sizes.append((round(time.time() - t0, 1), sz))
            print(f"  [{time.time()-t0:5.1f}s] {st.get('status')} {st.get('progress')}% "
                  f"file={sz/1e6:.2f}MB", flush=True)
        except Exception as e:
            print("  poll err", e, flush=True)
    path = (st.get("output_file") if 'st' in dir() else None)
    # cancel through the API — the app's own stop path
    try:
        cc, cttfb, cresp = post(f"/api/download/{dl}/cancel", {})
        print(f"  cancel HTTP {cc} {json.dumps(cresp)[:200]}", flush=True)
        res["cancel_http"] = cc
    except Exception as e:
        print("  cancel raised", e, flush=True)
    # wait for terminal
    for _ in range(60):
        st = get_safe(f"/api/download/{dl}")
        if st.get("status") in ("Completed", "Failed", "Cancelled", "Interrupted", "GONE"):
            break
        time.sleep(1)
    path = st.get("output_file") or path
    res.update({"status": st.get("status"), "error": st.get("error"),
                "wall_s": round(time.time() - t0, 1), "path": path})
    res["sizes"] = sizes
    res["probe"] = probe(path)
    res["seek"] = seek(path) if res["probe"].get("ffprobe_ok") else {"seek_ok": False}
    ok = res["probe"].get("ffprobe_ok") and res["seek"].get("seek_ok") and (res["probe"].get("bytes") or 0) > 100_000
    res["verdict"] = "PASS" if ok else "FAIL"
    print(f"  => {res['verdict']} status={res['status']} probe={json.dumps(res['probe'])[:300]}", flush=True)
    return res


def get_safe(path, timeout=60):
    try:
        return get(path, timeout)
    except Exception as e:
        return {"status": "GONE", "_err": repr(e)[:120]}


if __name__ == "__main__":
    spec = json.loads(sys.argv[1])
    r = run_live(spec["label"], spec["url"], spec["platform"],
                 spec.get("seconds", 15), spec.get("channel", "audit"), spec.get("title", "audit"))
    print("\nRESULT_JSON " + json.dumps(r))
