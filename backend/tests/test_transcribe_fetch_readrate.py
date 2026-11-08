"""The background VOD-audio pull is PACED, and the cap is declared as a number.

Measured 2026-11-07 on this box (watcher relief actuator, owner-ordered): the
transcribe child pulling a VOD's HLS audio at full CDN speed was the largest
producer of an interactive stutter — "io 12.0MB/s over 2 process(es) of the
tree, disk=67.358ms per op>=25". The uncapped pull measured **~160x realtime**
on a real Twitch VOD (600 s of audio in under 4 s), which is ~20x more read
pressure than the job needs: the ASR it feeds runs at 2.5-5.2x realtime, so the
fetch only has to arrive faster than the decoder consumes it.

The cap is `-readrate <n>` on ffmpeg's INPUT (before `-i`), default 8x realtime,
overridable with VODRIP_TRANSCRIBE_FETCH_READRATE; 0 restores the pre-fix
behaviour. The PREVIEW slice path (`_fetch_remote_audio_slice`, interactive) is
deliberately NOT paced — it is bounded by `-t` instead.
"""
from pathlib import Path

import pytest

from services import archive_transcribe as at


def _cmd(monkeypatch, rate=None):
    monkeypatch.setattr(at, "_ffmpeg_supports_readrate", lambda binary: True)
    if rate is None:
        monkeypatch.delenv(at._FETCH_READRATE_ENV, raising=False)
    else:
        monkeypatch.setenv(at._FETCH_READRATE_ENV, rate)
    return at._fetch_audio_cmd(
        "ffmpeg", "https://cdn/master.m3u8", {"Referer": "https://twitch.tv"},
        Path("audio.flac"),
    )


def test_the_default_cap_is_eight_times_realtime(monkeypatch):
    cmd = _cmd(monkeypatch)
    assert at._fetch_readrate() == 8.0
    i = cmd.index("-readrate")
    assert cmd[i + 1] == "8"
    # It is an INPUT option: it must precede -i or ffmpeg rejects it.
    assert i < cmd.index("-i")


def test_zero_disables_the_cap_and_restores_the_pre_fix_argv(monkeypatch):
    cmd = _cmd(monkeypatch, "0")
    assert "-readrate" not in cmd
    assert cmd[:6] == ["ffmpeg", "-y", "-v", "error", "-threads", "1"]


def test_the_rate_is_configurable_and_a_bad_value_falls_back_loudly(monkeypatch, caplog):
    cmd = _cmd(monkeypatch, "2.5")
    assert cmd[cmd.index("-readrate") + 1] == "2.5"
    cmd = _cmd(monkeypatch, "not-a-number")
    assert cmd[cmd.index("-readrate") + 1] == "8", "a bad env value must not disable the cap"


def test_a_negative_rate_reads_as_disabled(monkeypatch):
    monkeypatch.setenv(at._FETCH_READRATE_ENV, "-3")
    assert at._fetch_readrate() == 0.0


def test_an_ffmpeg_without_the_option_keeps_the_unpaced_argv(monkeypatch):
    """`-readrate` is a 4.x option: an older binary must still fetch, unpaced."""
    monkeypatch.setattr(at, "_ffmpeg_supports_readrate", lambda binary: False)
    cmd = at._fetch_audio_cmd("oldffmpeg", "https://cdn/master.m3u8", None, Path("audio.flac"))
    assert "-readrate" not in cmd


def test_the_support_probe_answers_for_the_real_binary(monkeypatch):
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe

    at._READRATE_SUPPORT.clear()
    ff = _resolve_ffmpeg_exe()
    assert ff, "this box must ship an ffmpeg"
    assert at._ffmpeg_supports_readrate(ff) is True, f"{ff} rejected -readrate"

    # Cached: a second call must NOT spawn the probe again (it is one `-h full`
    # per fetch otherwise, on a path that runs for every job).
    calls = []
    real_run = at.sp.run

    def counting_run(*a, **kw):
        calls.append(a)
        return real_run(*a, **kw)

    monkeypatch.setattr(at.sp, "run", counting_run)
    assert at._ffmpeg_supports_readrate(ff) is True
    assert calls == [], "the probe was re-run instead of using its cache"


def test_the_probe_says_no_for_a_missing_binary():
    at._READRATE_SUPPORT.clear()
    assert at._ffmpeg_supports_readrate("C:/definitely/not/ffmpeg.exe") is False


def test_the_preview_slice_argv_is_bounded_by_t_and_never_paced(monkeypatch, tmp_path):
    """The interactive path must keep its -t bound and must not be throttled."""
    captured = {}

    class _Done:
        returncode = 0
        stderr = b""

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        (tmp_path / "slice.wav").write_bytes(b"RIFF" + b"\0" * 64)
        return _Done()

    monkeypatch.setattr(at, "_resolve_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(at, "_resolve_remote_playback", lambda *a, **k: ("https://cdn/x.m3u8", {}))
    monkeypatch.setattr(at.hidden_spawn, "run", fake_run)

    at._fetch_remote_audio_slice("twitch", "1", "c", tmp_path / "slice.wav", 90.0)

    cmd = captured["cmd"]
    assert "-readrate" not in cmd, "a preview must not be slowed by the archive ceiling"
    assert cmd[cmd.index("-t") + 1] == "90.000"
    assert cmd.index("-t") < cmd.index("-i"), "-t must bound the INPUT read"


def test_the_wall_budget_scales_with_the_pace(monkeypatch):
    """A 30-min budget was written for 207x realtime; at 8x it must cover the VOD."""
    monkeypatch.setattr(at, "_fetch_readrate", lambda: 8.0)
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 43_200.0)  # 12 h
    assert at._fetch_timeout_s("twitch", "x") >= 43_200 / 8 + 300

    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 0.0)
    assert at._fetch_timeout_s("twitch", "unknown") == at._REMOTE_AUDIO_FETCH_TIMEOUT_S * 8

    monkeypatch.setattr(at, "_fetch_readrate", lambda: 0.0)
    assert at._fetch_timeout_s("twitch", "x") == at._REMOTE_AUDIO_FETCH_TIMEOUT_S


def test_a_known_duration_never_shrinks_the_budget(monkeypatch):
    monkeypatch.setattr(at, "_fetch_readrate", lambda: 8.0)
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 60.0)  # 1 minute
    assert at._fetch_timeout_s("twitch", "x") == at._REMOTE_AUDIO_FETCH_TIMEOUT_S
