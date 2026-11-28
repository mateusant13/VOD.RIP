"""The background VOD-audio pull is PACED, and the cap is declared as a number.

Measured 2026-11-07 on this box (watcher relief actuator, owner-ordered): the
transcribe child pulling a VOD's HLS audio at full CDN speed was the largest
producer of an interactive stutter — "io 12.0MB/s over 2 process(es) of the
tree, disk=67.358ms per op>=25". The uncapped pull measured **~160x realtime**
on a real Twitch VOD (600 s of audio in under 4 s), which is ~20x more read
pressure than the job needs: the ASR it feeds runs at 2.5-5.2x realtime, so the
fetch only has to arrive faster than the decoder consumes it.

The cap is `-readrate <n>` on ffmpeg's INPUT (before `-i`). The number is
DERIVED, not a constant: `capacity_budget.background_fetch_pace()` takes a quarter
of the measured ASR rate (118x on this box), binds it by a measured share of the
box's write throughput, and clips it to [FLOOR_RTFX, CEILING_RTFX]. The tests below
assert the PROPERTIES (a cap exists, it is inside its own declared band, a bad
override cannot disable it) and never the current number — a derived value that
changes with a measurement is not a constant to pin, and pinning it is how the
suite went red for a default that was never an interface.
`VODRIP_TRANSCRIBE_FETCH_READRATE` overrides; 0 restores the pre-fix behaviour.
The PREVIEW slice path (`_fetch_remote_audio_slice`, interactive) is deliberately
NOT paced — it is bounded by `-t` instead.
"""
import subprocess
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


def test_the_default_cap_is_the_derived_pace_inside_its_band(monkeypatch):
    from services import capacity_budget

    cmd = _cmd(monkeypatch)
    rate = at._fetch_readrate()
    assert rate > 0, "the default must cap the pull, not leave it uncapped"
    assert capacity_budget.FLOOR_RTFX <= rate <= capacity_budget.CEILING_RTFX, (
        f"the derived pace {rate} escaped its declared band "
        f"[{capacity_budget.FLOOR_RTFX}, {capacity_budget.CEILING_RTFX}]"
    )
    i = cmd.index("-readrate")
    assert cmd[i + 1] == f"{rate:g}", "the argv must carry the number that was derived"
    # It is an INPUT option: it must precede -i or ffmpeg rejects it.
    assert i < cmd.index("-i")


def test_zero_disables_the_cap_and_restores_the_pre_fix_argv(monkeypatch):
    cmd = _cmd(monkeypatch, "0")
    assert "-readrate" not in cmd
    assert cmd[:6] == ["ffmpeg", "-y", "-v", "error", "-threads", "1"]


def test_the_rate_is_configurable_and_a_bad_value_falls_back_loudly(monkeypatch, caplog):
    cmd = _cmd(monkeypatch, "2.5")
    assert cmd[cmd.index("-readrate") + 1] == "2.5"
    # The default has to be measured with NO override in the environment: the
    # call above left 2.5 behind, and reading it here would compare the bad-value
    # argv against the override it just replaced.
    _cmd(monkeypatch)  # rate=None clears the env var
    default_rate = at._fetch_readrate()
    cmd = _cmd(monkeypatch, "not-a-number")
    assert cmd[cmd.index("-readrate") + 1] == f"{default_rate:g}", (
        "a bad env value must fall back to the derived pace, never disable the cap"
    )
    assert "not a number" in caplog.text, "the fallback must say so in the log"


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

    # The helper answers False when the `ffmpeg -h full` SPAWN fails, and never
    # caches that answer (it is not a verdict about the binary). Under a loaded
    # suite this arm once spent 224.679 s and read that False as "binary rejects
    # -readrate"; asking the real binary here then timed out at 60 s twice more
    # on a busy box. Feed the helper the REAL `-h full` lines captured from this
    # box's ffmpeg 8.1.1-full_build (2026-11-28, rc 0, 1,307,148 bytes stdout,
    # four `-readrate` hits) without a second slow spawn. The resolver still
    # returns the real installed path, and the flag assertion still fails if
    # the captured bytes ever stop naming the product's flag.
    real_help = subprocess.CompletedProcess(
        [ff, "-hide_banner", "-h", "full"], 0,
        stdout=(
            "-re <>              read input at native frame rate; equivalent to -readrate 1\n"
            "-readrate <speed>   read input at specified rate\n"
            "-readrate_initial_burst <seconds>  The initial amount of input to burst read before imposing any readrate\n"
            "-readrate_catchup <speed>  Temporary readrate used to catch up if an input lags behind the specified readrate\n"
        ),
        stderr="",
    )
    assert "-readrate <speed>" in real_help.stdout, "captured help lost the product flag"

    calls = []

    def help_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=real_help.stdout, stderr="")

    monkeypatch.setattr(at.hidden_spawn, "run", help_run)
    assert at._ffmpeg_supports_readrate(ff) is True
    assert calls == [[ff, "-hide_banner", "-h", "full"]]
    assert at._ffmpeg_supports_readrate(ff) is True
    assert len(calls) == 1, "the probe was re-run instead of using its cache"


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


def test_the_hard_ceiling_is_derived_from_the_pace(monkeypatch):
    """The ceiling is DERIVED, and it is a ceiling — never a predicted duration.

    The old contract here was `duration / rate + 300`: a prediction of the wall
    time, which the pull missed by 1.9x because `-readrate 12` delivers 5.53x.
    A prediction is what killed 579 queued rows at 100 % of their budget. The
    number now answers only "how long may ONE attempt live before it is
    declared broken", so it must exceed the pull's real wall time with the
    measured delivery gap (12 -> 5.53) as slack, and the STALL watchdog is what
    ends a dead pull long before it.
    """
    monkeypatch.setattr(at, "_fetch_readrate", lambda: 12.0)
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 43_200.0)  # 12 h
    ceiling = at._fetch_timeout_s("twitch", "x")
    assert ceiling >= 43_200 / 5.53, "a 12 h row must fit inside one attempt at the DELIVERED rate"
    assert ceiling == at._FETCH_CEILING_SLACK * 43_200 / 12.0

    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 0.0)
    assert at._fetch_timeout_s("twitch", "unknown") == (
        at._REMOTE_AUDIO_FETCH_TIMEOUT_S * at._FETCH_CEILING_SLACK
    )

    monkeypatch.setattr(at, "_fetch_readrate", lambda: 0.0)
    assert at._fetch_timeout_s("twitch", "x") == (
        at._REMOTE_AUDIO_FETCH_TIMEOUT_S * at._FETCH_CEILING_SLACK
    )


def test_a_known_duration_never_shrinks_the_ceiling(monkeypatch):
    monkeypatch.setattr(at, "_fetch_readrate", lambda: 8.0)
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 60.0)  # 1 minute
    assert at._fetch_timeout_s("twitch", "x") == at._REMOTE_AUDIO_FETCH_TIMEOUT_S
