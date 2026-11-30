"""Contract proofs for cross-platform VOD twins.

The default path searches YouTube + Twitch + Kick and injects twins; only an
explicit single platform removes the others. A 2-of-3 list is refused, never
silently honoured. No network, no live DB, no false PASS.
"""
from __future__ import annotations

import importlib.util
import inspect
import os
import sys
from pathlib import Path

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import pytest  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))


def _module(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cli_exposes_only_platform_and_refuses_old_platform_flag():
    cli = _module("vw_cli_twins", "scripts/vodrip-research.py")
    parser = cli.build_parser()
    args = parser.parse_args(["search", "faca", "--only-platform", "twitch"])
    assert args.only_platform == "twitch"
    assert not hasattr(args, "platform")
    with pytest.raises(SystemExit):
        parser.parse_args(["search", "faca", "--platform", "twitch"])


def test_research_api_uses_explicit_only_platform_parameter():
    router = _module("vw_research_router_twins", "backend/routers/research.py")
    for name in ("search", "raw", "evaluate", "eval", "thread"):
        fn = getattr(router, name, None)
        if fn is None:
            continue
        params = inspect.signature(fn).parameters
        assert "only_platform" in params, name
        assert "platform" not in params, name


def test_gallery_rejects_partial_platform_list_and_labels_single_platform():
    gallery = _module("vw_gallery_router_twins", "backend/routers/gallery.py")
    request = gallery.StitchRequest(
        query="faca amaldiçoada", days=7, platforms=["twitch", "youtube"]
    )
    with pytest.raises(gallery.HTTPException) as refused:
        gallery.start_stitch(request)
    assert refused.value.status_code == 422

    # The accepted single-platform path records the explicit filter.
    single = gallery.StitchRequest(query="faca", days=7, platforms=["twitch"])
    calls: list = []
    original = gallery._write_job

    def capture(job_id, record):
        calls.append(record)

    gallery._write_job = capture
    gallery._job_record = lambda job_id: calls[-1] if calls else None
    submitted: list = []
    gallery._JOB_EXECUTOR.submit = lambda fn, *a, **k: submitted.append((fn, a))
    try:
        result = gallery.start_stitch(single)
    finally:
        gallery._write_job = original
    assert result["platforms"] == ["twitch"]
    assert result["only_platform"] == "twitch"
    assert calls and calls[-1]["only_platform"] == "twitch"


def test_gallery_thread_forwards_explicit_platform_to_research():
    gallery = _module("vw_gallery_router_twins_fwd", "backend/routers/gallery.py")
    seen: list = []

    def fake_thread(query, *, days=7, platform=None, platforms=None, date_from=""):
        seen.append({"query": query, "platform": platform, "platforms": platforms})
        return {"events": []}

    gallery._resolve = lambda *a, **k: fake_thread
    payload = {
        "query": "recibo", "days": 7, "platforms": ["youtube"],
        "stitch": False, "titles": False,
    }
    assert gallery._thread_events(payload) == []
    assert seen == [{
        "query": "recibo", "platform": "youtube", "platforms": ["youtube"]
    }]

    payload["platforms"] = ["youtube", "twitch", "kick"]
    seen.clear()
    gallery._thread_events(payload)
    assert seen[0]["platform"] is None
    assert seen[0]["platforms"] == ["youtube", "twitch", "kick"]


def test_stitch_skips_failed_vod_when_twin_media_succeeds(tmp_path):
    stitch = _module("vw_stitch_twins", "backend/services/stitch.py")
    from services import stitch as loaded

    events = [
        {
            "platform": "twitch", "video_id": "blocked", "start_sec": 100,
            "end_sec": 150, "wall_ts": "2026-11-30T01:02:03Z",
            "source": "chat", "snippet": "faca", "score": 1.0,
        },
        {
            "platform": "youtube", "video_id": "twin-1", "start_sec": 100,
            "end_sec": 150, "wall_ts": "2026-11-30T01:02:03Z",
            "source": "twin", "twin_of": "twitch/blocked",
            "snippet": "faca", "score": 1.0,
        },
    ]
    calls: list = []

    def resolver(event, window, output_path, quality):
        calls.append((event["platform"], event["video_id"]))
        if event["platform"] == "twitch":
            raise RuntimeError("subscriber-only")
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub-mp4")
        return str(path)

    def runner(cmd):
        out = Path(str(cmd[-1]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"stub-encoded")
        return 0

    receipt = loaded.stitch_events(
        events,
        out_root=tmp_path / "gallery",
        gallery_id="twins-g1",
        resolver=resolver,
        runner=runner,
        ffmpeg_exe="ffmpeg",
        codec="copy",
    )
    assert calls == [("twitch", "blocked"), ("youtube", "twin-1")]
    assert [s["video_id"] for s in receipt["segments"]] == ["twin-1"]
    assert receipt["stats"]["segments"] == 1
