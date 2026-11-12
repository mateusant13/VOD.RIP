"""An unreadable disk probe must SLOW the background fetch, never unbound it.

Measured 2026-11-09 during an owner-visible stutter: `background_fetch_pace()`
answered 29.5x (ASR 118x / 4) because `measure_disk_write_mb_s()` returned 0.0
and the disk term was simply skipped — while the function's own docstring says
an unreadable probe "can only make the pace slower, never remove the cap". The
transcriber tree then pulled 11.7 MB/s at 45 ms per disk op.
"""
from __future__ import annotations

from services import capacity_budget as cb


def test_unknown_disk_headroom_caps_the_pace(monkeypatch):
    monkeypatch.delenv("VODRIP_TRANSCRIBE_FETCH_READRATE", raising=False)
    monkeypatch.setattr(cb, "asr_rtfx", lambda: 118.0)
    monkeypatch.setattr(cb, "_disk_probe", None)
    monkeypatch.setattr(cb, "measure_disk_write_mb_s", lambda *a, **k: 0.0)
    pace = cb.background_fetch_pace()
    assert pace <= cb.UNKNOWN_DISK_PACE, (
        f"an unavailable disk probe left the fetch at {pace}x: the cap the docstring promises is gone"
    )
    assert pace >= cb.FLOOR_RTFX


def test_a_measured_slow_disk_still_binds(monkeypatch):
    monkeypatch.delenv("VODRIP_TRANSCRIBE_FETCH_READRATE", raising=False)
    monkeypatch.setattr(cb, "asr_rtfx", lambda: 118.0)
    monkeypatch.setattr(cb, "measure_disk_write_mb_s", lambda *a, **k: 20.0)
    pace = cb.background_fetch_pace()
    # 20 MB/s * 25% / 8.25 KB per audio-second = ~635x, so the ASR term decides:
    # the point of this arm is that the pace never exceeds the measured share.
    assert cb.FLOOR_RTFX <= pace <= cb.CEILING_RTFX
    allowed = (20.0 * 1024 * 1024 * cb.BACKGROUND_WRITE_SHARE) / cb.FLAC_BYTES_PER_AUDIO_SEC
    assert pace <= max(cb.FLOOR_RTFX, allowed)
