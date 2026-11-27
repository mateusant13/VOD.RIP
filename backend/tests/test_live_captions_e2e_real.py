"""Real live-captioner e2e — local HLS over real HTTP, real ffmpeg decode,
real poll/trim/ingest/flush loop; ASR text stubbed (deterministic).

Verifies the realtime-transcript contract against a real network path:
  * steady state: captions flow from a live HLS stream (local server),
  * freeze/buffer: the playlist jumps forward by more than the backlog cap;
    the captioner drops the stale head (only the newest max_backlog_sec of
    audio is fetched and transcribed) and the next caption anchors at the
    live edge — the transcript never falls behind (the user's bug: after a
    freeze/buffer/loading the realtime transcript stayed delayed).

Stubbed (documented): ASR text (`_transcribe_window`) and the platform
master resolver (local URL instead of the Twitch usher). Real: HTTP fetch,
HLS master/media parsing, ffmpeg decode of real TS segments, the entire
captioner loop (backoff, seen-set, trim, ingest, flush, emit, queue).

Run directly (isolated process — recommended):
    python tests/test_live_captions_e2e_real.py
Under pytest (opt-in `real` marker — excluded by default addopts):
    python -m pytest tests/test_live_captions_e2e_real.py -m real -s
"""
from __future__ import annotations

import asyncio
import functools
import http.server
import os
import pathlib
import shutil
import subprocess as sp
from services.hidden_spawn import no_window_kwargs
import sys
import tempfile
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services import live_captions  # noqa: E402
from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe  # noqa: E402

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-livecap-e2e-"))

MASTER = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Audio",URI="media.m3u8"\n'
    "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
    "video.m3u8\n"
)


def _playlist(first: int, last: int) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
    for i in range(first, last + 1):
        lines += ["#EXTINF:1.0,", f"seg{i}.ts"]
    return "\n".join(lines) + "\n"


def _publish_playlist(path: pathlib.Path, text: str) -> None:
    """Atomic publish (temp + os.replace) — a mid-write reader would serve a
    truncated playlist and skew the seen-set/trim."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _make_segment(path: pathlib.Path) -> None:
    """One 1s AAC-in-TS segment from a 440 Hz sine (real audio for ffmpeg)."""
    sp.run(
        [
            _resolve_ffmpeg_exe(), "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "aac", "-b:a", "48k", "-f", "mpegts", str(path),
        ],
        check=True, capture_output=True, timeout=120,
     **no_window_kwargs(),)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep pytest output clean
        pass


async def _run() -> dict:
    """Drive the REAL captioner loop over real HLS over a real HTTP server.

    Returns the OBSERVED content (every emitted caption block, the playlist
    jump delta, the segment fetches actually made) so the pytest arm states
    its own claim. The ASR TEXT is stubbed by design (deterministic); the
    transport, the HLS parse, the ffmpeg decode of real TS segments and the
    whole poll/trim/ingest/flush loop are real.
    """
    # One REAL ffmpeg encode; the other 14 playlist segments are byte-identical
    # copies. Encoding 15 sines costs ~20 s EACH on this host (measured
    # 2026-11-24: ffmpeg -version 11.6 s, 1 s sine 20.0 s), which alone exceeds
    # the 180 s pytest wall clock. The decode path still runs real ffmpeg on
    # every fetched segment — only the fixture's redundant encodes go away.
    _make_segment(_TMP / "seg1.ts")
    for i in range(2, 16):
        shutil.copyfile(_TMP / "seg1.ts", _TMP / f"seg{i}.ts")
    (_TMP / "master.m3u8").write_text(MASTER, encoding="utf-8")
    _publish_playlist(_TMP / "media.m3u8", _playlist(1, 3))

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(_QuietHandler, directory=str(_TMP)),
    )
    base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    segment_fetches: list[str] = []
    real_fetch = live_captions._fetch

    def recording_fetch(url, headers):
        if url.rsplit(".", 1)[-1] == "ts":
            segment_fetches.append(url.rsplit("/", 1)[-1])
        return real_fetch(url, headers)

    blocks: list[dict] = []
    saved = {name: getattr(live_captions, name) for name in (
        "_fetch", "_warm_asr", "_warm_translate", "_resolve_evidence",
        "_maybe_translate", "_resolve_live_master", "_transcribe_window",
    )}
    try:
        live_captions._fetch = recording_fetch
        # e2e drives the LOOP, not the engine — never load the real model.
        live_captions._warm_asr = lambda: None
        # nor the real translator/SLID/archive-DB reads (own e2e exists)
        live_captions._warm_translate = lambda evidence, target=None: None
        live_captions._resolve_evidence = lambda platform, channel: None
        live_captions._maybe_translate = lambda captioner, text, audio, lang=None: (text, False)
        live_captions._resolve_live_master = lambda platform, channel: {
            "url": f"{base}/master.m3u8",
            "headers": {},
        }
        text_n = {"n": 0}

        def fake_transcribe(audio, duration):
            text_n["n"] += 1
            return f"text-{text_n['n']}", None
        live_captions._transcribe_window = fake_transcribe

        loop = asyncio.get_running_loop()
        captioner = live_captions.LiveCaptioner(
            "twitch", "e2e", loop, window_sec=1.5, poll_sec=0.05,
            max_backlog_sec=5.0,
        )
        captioner.acquire()
        queue = captioner.subscribe()
        try:
            async def next_event(timeout=20.0):
                ev, data = await asyncio.wait_for(queue.get(), timeout)
                assert ev == "caption", f"expected caption, got {ev}: {data}"
                return data

            # Steady state: seg1+seg2 fill the 1.5s window.
            b1 = await next_event()
            blocks.append(b1)
            assert b1["start"] == 0.0, b1
            assert b1["text"] == "text-1", b1

            # Freeze/buffer: the playlist jumps to 15 segments (the gap is
            # seg4..seg10, 7s > cap 5). The captioner must drop the stale
            # head and transcribe only the newest 5s (seg11..seg15).
            _publish_playlist(_TMP / "media.m3u8", _playlist(1, 15))

            b2 = await next_event()
            b3 = await next_event()
            blocks += [b2, b3]
            # Resynced to the live edge: the first post-stall window starts
            # at 10.0 (3s ingested + 7s dropped), NOT at the gap head (3.0).
            assert b2["start"] == 10.0, b2
            assert b3["start"] == 12.0, b3
            assert b2["text"] == "text-2" and b3["text"] == "text-3", (b2, b3)
        finally:
            captioner.release()
            captioner._cancel_idle_timer()
            captioner._stop_worker()
            th = captioner._thread
            if th is not None:
                th.join(timeout=3.0)
    finally:
        server.shutdown()
        server.server_close()
        # Restore every patched module global: this e2e rebinds the captioner's
        # fetch/ASR/translate hooks, and leaving them bound would poison any
        # later test in the same pytest process.
        for name, value in saved.items():
            setattr(live_captions, name, value)

    # The gap head (seg4..seg10) must never have been fetched/transcribed.
    fetched = sorted(segment_fetches)
    assert fetched == [
        "seg1.ts", "seg11.ts", "seg12.ts", "seg13.ts",
        "seg14.ts", "seg15.ts", "seg2.ts", "seg3.ts",
    ], fetched

    shutil.rmtree(_TMP, ignore_errors=True)
    print("live captions e2e OK — steady captions, stale backlog dropped, "
          "transcript resynced to live edge after the jump.")
    return {"blocks": blocks, "fetched": fetched}

# --- bundled known-answer probe (one run, all five contract claims) ----------

async def known_answer_probe() -> None:
    """Print every claim as an OBSERVED value in ONE in-process run.

    Scratch data dir (set in __main__ before app import); the real data dir
    is read ONLY by the final translation probe with both env vars cleared.
    """
    import time
    import numpy as np
    from httpx import ASGITransport, AsyncClient
    from app import app as fastapi_app
    from services import live_captions as lc

    def playlist(last: int) -> str:
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
        for i in range(1, last + 1):
            lines += ["#EXTINF:1.0,", f"seg{i}.ts"]
        return "\n".join(lines) + "\n"

    state = {"playlist": playlist(2), "asr": 0, "begins": 0}
    real_begin = lc._session_begin

    def fake_resolve(platform, channel):
        return {"url": "https://edge/master.m3u8", "headers": {}}

    def fake_fetch(url, headers):
        if url.endswith("master.m3u8"):
            return MASTER.encode()
        if url.endswith("media.m3u8"):
            return state["playlist"].encode()
        return b"fake-ts"

    def counting_begin():
        state["begins"] += 1
        real_begin()

    def counting_transcribe(audio, duration):
        state["asr"] += 1
        return f"word-{state['asr']}", None

    saved = {
        name: getattr(lc, name) for name in (
            "_resolve_live_master", "_fetch", "_decode_audio_bytes",
            "_warm_asr", "_warm_translate", "_resolve_evidence",
            "_maybe_translate", "_session_begin", "_transcribe_window",
            "CAPTION_IDLE_SEC",
        )
    }
    lc._resolve_live_master = fake_resolve
    lc._fetch = fake_fetch
    lc._decode_audio_bytes = lambda data: np.zeros(16000, dtype=np.float32)
    lc._warm_asr = lambda: None
    lc._warm_translate = lambda evidence, target_family=None: None
    lc._resolve_evidence = lambda platform, channel: None
    lc._maybe_translate = lambda captioner, text, audio, lang=None: (text, False)
    lc._session_begin = counting_begin
    lc._transcribe_window = counting_transcribe
    lc._clear_replay_for_tests()

    captioner = None
    queue = None
    try:
        loop = asyncio.get_running_loop()
        captioner = lc.LiveCaptioner(
            "twitch", "probe", loop, window_sec=1.5, poll_sec=0.02,
            max_backlog_sec=5.0,
        )
        captioner.acquire()
        queue = captioner.subscribe()
        ev, first = await asyncio.wait_for(queue.get(), 10.0)
        assert ev == "caption", (ev, first)
        print(f"[5/7] SSE block: start={first['start']} end={first['end']} "
              f"text={first['text']!r} words={first['words']} asr_calls={state['asr']}", flush=True)

        params = {"platform": "twitch", "channel": "probe",
                  "from": first["start"] - 1, "to": first["end"] + 1}
        asr_before = state["asr"]
        async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
            r1 = await client.get("/api/live/captions/blocks", params=params, timeout=10.0)
            r2 = await client.get("/api/live/captions/blocks", params=params, timeout=10.0)
        asr_after = state["asr"]
        body = r1.json()
        assert r1.status_code == r2.status_code == 200
        assert r1.json() == r2.json()
        assert body["available"] is True and len(body["blocks"]) == 1, body
        assert body["blocks"][0]["words"] == first["words"], body
        assert asr_before == asr_after, (asr_before, asr_after)
        print(f"[5] GET /api/live/captions/blocks status={r1.status_code} "
              f"blocks={len(body['blocks'])} words={body['blocks'][0]['words']} "
              f"asr_before={asr_before} asr_after={asr_after}", flush=True)

        state["playlist"] = playlist(15)  # 7s gap > 5s backlog cap
        ev, jump2 = await asyncio.wait_for(queue.get(), 10.0)
        ev, jump3 = await asyncio.wait_for(queue.get(), 10.0)
        assert jump2["start"] == 10.0 and jump3["start"] == 12.0, (jump2, jump3)
        print(f"[7] resync after 7s backlog jump (cap=5): "
              f"block2 start={jump2['start']} end={jump2['end']}, "
              f"block3 start={jump3['start']} end={jump3['end']}", flush=True)

        grace = lc.CAPTION_IDLE_SEC
        worker, asr_thread = captioner._thread, captioner._asr_thread
        t_unsub = time.monotonic()
        captioner.unsubscribe(queue)
        captioner.release()
        # Wait inside the grace: this proves the worker survives idle time,
        # not just an instant unsubscribe→resubscribe.
        await asyncio.sleep(1.0)
        assert worker.is_alive() and asr_thread.is_alive()
        captioner.acquire()
        queue = captioner.subscribe()
        resub_after = time.monotonic() - t_unsub
        assert captioner._thread is worker and captioner._asr_thread is asr_thread
        assert state["begins"] == 1 and worker.is_alive() and asr_thread.is_alive()
        print(f"[9] production idle grace={grace}s; resubscribe after "
              f"{resub_after:.3f}s (< grace): worker_id={id(worker)} "
              f"asr_thread_id={id(asr_thread)} identical=True cold_starts={state['begins']}", flush=True)

        captioner.unsubscribe(queue)
        captioner.release()
        assert worker.is_alive(), "last unsubscribe must NOT stop the worker"
        lc.CAPTION_IDLE_SEC = 0.5  # scaled grace proves the timer actually stops it
        captioner._cancel_idle_timer()
        captioner._arm_idle_timer()
        t0 = time.monotonic()
        for _ in range(60):
            if not worker.is_alive():
                break
            await asyncio.sleep(0.05)
        elapsed = time.monotonic() - t0
        assert not worker.is_alive(), "worker must stop after the idle grace"
        print(f"[9] after scaled 0.5s grace: worker_alive=False in {elapsed:.2f}s "
              f"(alive immediately after unsubscribe)", flush=True)
    finally:
        if captioner is not None:
            captioner._cancel_idle_timer()
            captioner._stop_worker()
            th = captioner._thread
            if th is not None:
                th.join(timeout=3.0)
        for name, value in saved.items():
            setattr(lc, name, value)
        lc._clear_replay_for_tests()

    # Read-only real-dir probe: NO VODRIP_DATA_DIR / VODRIP_ARCHIVE_DB in env.
    saved_env = {k: os.environ.pop(k, None) for k in ("VODRIP_DATA_DIR", "VODRIP_ARCHIVE_DB")}
    try:
        from pathlib import Path
        nllb = Path("H:/VOD.RIP-models/translate/nllb-200-distilled-600M-ct2-int8")
        files = ("model.bin", "config.json", "tokenizer.json")
        present = all((nllb / f).is_file() for f in files)
        available = lc.translation_available()
        from services.asr_runtime import runtime_available
        runtime = runtime_available()
        parakeet = lc._parakeet_model_dir_probe()
        async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
            resp = await client.get("/api/live/captions/available",
                                    params={"platform": "twitch", "channel": "probe"}, timeout=10.0)
        body = resp.json()
        assert present and available is True, (present, available)
        assert resp.status_code == 200 and body["translation_available"] is True, body
        if runtime and parakeet is not None:
            assert body["available"] is True, body
        print(f"[10] no VODRIP_DATA_DIR/VODRIP_ARCHIVE_DB set; NLLB dir={nllb} "
              f"files_present={present} translation_available={available}", flush=True)
        print(f"[10] GET /api/live/captions/available -> {body} "
              f"(runtime_available={runtime}, parakeet_dir={parakeet})", flush=True)
        # The shell's VODRIP_ASR_RUNTIME_DIR points at a removed test dir;
        # point at the real installed runtime (read-only) to exercise the
        # "speech runtime is present" branch of /available.
        saved_rt = os.environ.get("VODRIP_ASR_RUNTIME_DIR")
        os.environ["VODRIP_ASR_RUNTIME_DIR"] = "H:/VOD.RIP-models/asr-runtime"
        try:
            runtime_present = runtime_available()
            async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
                resp2 = await client.get("/api/live/captions/available",
                                         params={"platform": "twitch", "channel": "probe"}, timeout=10.0)
            body2 = resp2.json()
            assert runtime_present is True, runtime_present
            assert resp2.status_code == 200 and body2["available"] is True, body2
            assert body2["translation_available"] is True, body2
            print(f"[10] runtime present: GET /api/live/captions/available -> {body2}", flush=True)
        finally:
            if saved_rt is None:
                os.environ.pop("VODRIP_ASR_RUNTIME_DIR", None)
            else:
                os.environ["VODRIP_ASR_RUNTIME_DIR"] = saved_rt
    finally:
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v



if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if "--probe" in sys.argv:
        # In-process probe: scratch data dir, no daemons, no second stack.
        os.environ.setdefault("VODRIP_NO_DAEMONS", "1")
        os.environ.setdefault("VODRIP_PREVIEW_FAST_ONLY", "1")
        os.environ.setdefault("VODRIP_VOD_WARM_REFRESH", "0")
        os.environ.setdefault("VODRIP_EMBED_BACKFILL", "0")
        os.environ.setdefault("VODRIP_ARCHIVE_FIRST_PASS_DELAY", "86400")
        os.environ["VODRIP_DATA_DIR"] = str(
            pathlib.Path(tempfile.mkdtemp(prefix="vodrip-livecap-probe-"))
        )
        asyncio.run(known_answer_probe())
    else:
        asyncio.run(_run())


# --- pytest wrapper (opt-in `real` marker) -----------------------------------

def test_live_captions_e2e_real():
    """Captions from REAL HLS over real HTTP, decoded by real ffmpeg.

    The claim is on the produced caption blocks: text is non-empty, times are
    monotonic across the run, the post-stall blocks anchor at the live edge
    (not at the dropped gap head), and the stale-gap segments were never
    fetched. ASR text is the documented stub; everything else is real."""
    try:
        ffmpeg = _resolve_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001 - absent binary is the skip reason
        pytest.skip(  # skip-until: 2027-06-30 <owner: install ffmpeg on PATH>
            f"ffmpeg unavailable ({exc})"
        )
    assert ffmpeg, ffmpeg

    obs = asyncio.run(_run())
    blocks = obs["blocks"]
    assert len(blocks) == 3, blocks
    assert all(isinstance(b["text"], str) and b["text"].strip() for b in blocks), blocks
    starts = [b["start"] for b in blocks]
    assert starts == [0.0, 10.0, 12.0], starts
    assert starts == sorted(starts), f"caption times must be monotonic: {starts}"
    assert all(b["end"] > b["start"] >= 0.0 for b in blocks), blocks
    assert all(b["words"] for b in blocks), blocks

    # The stale head (seg4..seg10) was never fetched: the loop resynced to
    # the live edge instead of transcribing audio the player already passed.
    fetched = obs["fetched"]
    assert "seg4.ts" not in fetched and "seg10.ts" not in fetched, fetched
    assert fetched == [
        "seg1.ts", "seg11.ts", "seg12.ts", "seg13.ts",
        "seg14.ts", "seg15.ts", "seg2.ts", "seg3.ts",
    ], fetched


test_live_captions_e2e_real = pytest.mark.real(test_live_captions_e2e_real)
