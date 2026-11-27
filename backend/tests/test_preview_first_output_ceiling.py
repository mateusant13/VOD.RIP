"""First-output ceiling for a pending preview resolve.

Owner requirement, verbatim: "e para de fazer timeout. e fail fast ou sucesso".
A resolve that produces NO event at all must not leave the click in a spinner, so
`create_session_pending` arms a timer BEFORE submitting the work and fails the
session with a named error when the ceiling expires (measured 2026-10-26: one VOD
rep of four sat 30 s while the others finished in 1.0-4.6 s).

Two arms, and they are each other's control:
  * silent resolve  -> the ceiling fires and the error NAMES the silence
  * healthy resolve -> the ceiling must NOT fire (a ceiling that fires on a
    working resolve would turn every cold preview into a false failure)
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(Path(tempfile.mkdtemp(prefix="vodrip-ceil-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(Path(tempfile.mkdtemp(prefix="vodrip-ceil-app-")))
os.environ["VODRIP_DATA_DIR"] = str(Path(tempfile.mkdtemp(prefix="vodrip-ceil-data-")))
os.environ["VODRIP_CACHE_DIR"] = str(Path(tempfile.mkdtemp(prefix="vodrip-ceil-cache-")))

from services.preview import session as pv  # noqa: E402

URL = "https://www.twitch.tv/videos/1234567890"


def test_silent_resolve_fails_with_a_named_error(monkeypatch):
    monkeypatch.setattr(pv, "_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC", 0.2)
    never = threading.Event()  # never set: the resolve is silent

    def _hang(shell, url, crop_start, crop_end, prefer_height):
        never.wait(30.0)

    monkeypatch.setattr(pv, "_resolve_pending_session", _hang)
    shell = pv.create_session_pending(URL, inline_wait_sec=0.0)
    assert getattr(shell, "resolving", False) is True  # it starts as "in progress"
    time.sleep(1.2)
    err = str(getattr(shell, "resolve_error", "") or "")
    assert err.startswith("PreviewNoOutput:"), err
    assert "200 ms" in err  # the error names the silence, not just "failed"
    assert getattr(shell, "resolving", False) is False  # no eternal spinner


def test_healthy_resolve_does_not_trip_the_ceiling(monkeypatch):
    monkeypatch.setattr(pv, "_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC", 0.2)

    def _ok(shell, url, crop_start, crop_end, prefer_height):
        return None

    monkeypatch.setattr(pv, "_resolve_pending_session", _ok)
    shell = pv.create_session_pending(URL, inline_wait_sec=0.5)
    time.sleep(0.6)  # well past the ceiling
    assert str(getattr(shell, "resolve_error", "") or "") == ""


def test_status_payload_declares_platform_and_gate(monkeypatch):
    """Every rep must be able to say `platform` and `yt_gate armed?` (ruling 6).

    An arm pinned to a YouTube row measures the gate, not the product, so the
    fact has to be readable from the surface the instrument already polls. This
    pins the two keys so they cannot be quietly dropped.
    """
    monkeypatch.setattr(pv, "_PREVIEW_RESOLVE_FIRST_OUTPUT_SEC", 0.2)

    def _ok(shell, url, crop_start, crop_end, prefer_height):
        return None

    monkeypatch.setattr(pv, "_resolve_pending_session", _ok)
    shell = pv.create_session_pending(URL, inline_wait_sec=0.5)
    st = pv.preview_session_mux_status(shell.session_id)
    assert "platform" in st, sorted(st)
    assert "yt_gate_armed" in st, sorted(st)
    assert isinstance(st["yt_gate_armed"], bool)
    assert isinstance(st["platform"], str)


def test_bounded_future_returns_before_the_work_does():
    """A `.result()` with no timeout is a wedge BY FORM.

    The old form (`mf.result()`, inside a `finally`, on a pool task that was an
    upstream CDN fetch) is exactly that: whatever it did at 06:20, it can sit
    until the box dies. This arm pins the property rather than a repro: the call
    returns while the future is STILL NOT DONE, which is the proof that the
    ceiling - not the work - ended the wait. Its own control is `fut.done()`.
    """
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    release = threading.Event()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(release.wait, 30.0)
        session = SimpleNamespace()
        t0 = time.monotonic()
        ok = pv._bounded_future(fut, "proxy_playlist", 0.2, session)
        elapsed = time.monotonic() - t0
        assert ok is False
        assert elapsed < 2.0, f"the ceiling did not bound the wait: {elapsed:.2f}s"
        assert fut.done() is False, "the work finished; the arm proved nothing"
        msg = str(getattr(session, "live_upstream_error", "") or "")
        assert msg.startswith("PreviewNoOutput:"), msg
        assert "stage=proxy_playlist" in msg, msg
    finally:
        release.set()
        pool.shutdown(wait=False)
