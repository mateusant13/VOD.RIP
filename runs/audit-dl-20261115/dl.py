"""Audit helper: POST a download request, poll until terminal, report facts."""
import json, os, sys, time, subprocess, urllib.request

API = "http://127.0.0.1:7897"
OUT = os.path.dirname(os.path.abspath(__file__))


def post(path, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data,
                                 headers={"content-type": "application/json"}, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            return r.status, time.time() - t0, json.loads(raw or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, time.time() - t0, {"detail": e.read().decode()[:400]}


def get(path, timeout=60):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def poll(dl_id, limit=900):
    t0 = time.time()
    last = None
    while time.time() - t0 < limit:
        st = get(f"/api/download/{dl_id}")
        if st != last:
            print(f"  [{time.time()-t0:6.1f}s] {st.get('status')} {st.get('progress')}% "
                  f"err={st.get('error')}", flush=True)
            last = st
        if st.get("status") in ("Completed", "Failed", "Cancelled", "Interrupted"):
            return st, time.time() - t0
        time.sleep(2)
    return last, time.time() - t0


def probe(path):
    if not path or not os.path.exists(path):
        return {"exists": False}
    size = os.path.getsize(path)
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
            capture_output=True, timeout=120,
            creationflags=0x08000000)
        info = json.loads(out.stdout or b"{}")
        if out.returncode != 0:
            return {"exists": True, "bytes": size, "ffprobe_ok": False,
                    "err": out.stderr.decode()[:300]}
        streams = info.get("streams") or []
        v = next((s for s in streams if s.get("codec_type") == "video"), None)
        a = next((s for s in streams if s.get("codec_type") == "audio"), None)
        fmt = info.get("format") or {}
        return {
            "exists": True, "bytes": size, "ffprobe_ok": True,
            "container": fmt.get("format_name"),
            "duration": float(fmt.get("duration") or 0),
            "vcodec": (v or {}).get("codec_name"),
            "w": (v or {}).get("width"), "h": (v or {}).get("height"),
            "fps": (v or {}).get("r_frame_rate"),
            "acodec": (a or {}).get("codec_name"),
            "sample_rate": (a or {}).get("sample_rate"),
            "channels": (a or {}).get("channels"),
        }
    except Exception as e:
        return {"exists": True, "bytes": size, "ffprobe_ok": False, "err": repr(e)[:200]}


def seek(path, at=0.5):
    """Decode one frame at `at` (fraction of duration) — proves the mux is seekable."""
    p = probe(path)
    if not p.get("ffprobe_ok"):
        return {"seek_ok": False, "why": "ffprobe failed"}
    dur = p.get("duration") or 0
    ts = max(0.0, dur * at)
    try:
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{ts:.2f}", "-i", path, "-frames:v", "1",
             "-f", "image2", "-y", os.path.join(OUT, "_seek.png")],
            capture_output=True, timeout=180, creationflags=0x08000000)
        ok = out.returncode == 0 and os.path.exists(os.path.join(OUT, "_seek.png"))
        sz = os.path.getsize(os.path.join(OUT, "_seek.png")) if ok else 0
        return {"seek_ok": bool(ok and sz > 0), "ts": round(ts, 2), "png_bytes": sz,
                "err": out.stderr.decode()[:200] if not ok else ""}
    except Exception as e:
        return {"seek_ok": False, "why": repr(e)[:200]}


def run(label, endpoint, body, outpath, timeout=1200):
    print(f"\n=== {label} -> {endpoint}", flush=True)
    body = dict(body)
    body.setdefault("output_file", outpath)
    code, ttfb, resp = post(endpoint, body)
    print(f"  HTTP {code} TTFB {ttfb:.2f}s resp={json.dumps(resp)[:300]}", flush=True)
    result = {"label": label, "endpoint": endpoint, "request": body, "http": code,
              "ttfb_s": round(ttfb, 3), "response": resp}
    if code != 200 or "download_id" not in resp:
        result["verdict"] = "FAIL"
        return result
    st, wall = poll(resp["download_id"], timeout)
    result["status"] = st.get("status")
    result["error"] = st.get("error")
    result["wall_s"] = round(wall, 1)
    path = st.get("output_file") or outpath
    result["path"] = path
    result["probe"] = probe(path)
    result["seek"] = seek(path) if result["probe"].get("ffprobe_ok") else {"seek_ok": False}
    ok = (result["status"] == "Completed" and result["probe"].get("ffprobe_ok")
          and result["seek"].get("seek_ok"))
    result["verdict"] = "PASS" if ok else "FAIL"
    print(f"  => {result['verdict']} status={result['status']} wall={wall:.1f}s "
          f"probe={json.dumps(result['probe'])[:260]} seek={json.dumps(result['seek'])[:160]}",
          flush=True)
    return result


if __name__ == "__main__":
    spec = json.loads(sys.argv[1])
    res = run(spec["label"], spec["endpoint"], spec["body"], spec["out"],
              timeout=spec.get("timeout", 1200))
    print("\nRESULT_JSON " + json.dumps(res))
