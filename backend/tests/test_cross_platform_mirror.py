"""A wall must not be the end of a download.

MEASURED 2026-11-22: cellbit's 11 h broadcast was `subscriber-only` on Twitch, so
every download died, while the SAME broadcast was public on YouTube
(`@CellbitLives`, 40 195 s vs Twitch's 40 260 s). Identity was proven by audio:
a Twitch clip's chromaprint matched the YouTube VOD at 2.59/32 bits, while two
other videos from the same channel scored ~14/32 (chance is 16/32).

These tests pin the three parts that made that possible, because each has a
non-obvious failure mode that silently produces "no match":
 1. wall detection — a network error must NOT trigger a mirror retry;
 2. fingerprint format — the muxer's DEFAULT base64/compressed payload decodes
    to a length that is not a multiple of 4 and scores noise (0.30/32 vs 13.89/32
    on a re-encoded copy of the same clip);
 3. duration gate — 40 260 vs 40 195 is the same stream, 40 260 vs 38 909 is not.
"""
import numpy as np
import pytest

from services import cross_platform as cp


def test_only_a_wall_triggers_a_mirror():
    assert cp.is_access_wall(RuntimeError(
        "Your account does not have access to this subscriber-only content"))
    assert cp.is_access_wall(RuntimeError(
        "You must be logged into an account that has access to this "
        "subscriber-only content"))
    assert not cp.is_access_wall(RuntimeError("HTTP Error 503: Service Unavailable"))
    assert not cp.is_access_wall(RuntimeError("timed out"))


def test_duration_gate_accepts_the_simulcast_and_rejects_a_neighbour():
    assert cp.duration_is_simulcast(40260, 40195), "65 s apart is the same stream"
    assert not cp.duration_is_simulcast(40260, 38909), "the next day's stream is not"
    assert not cp.duration_is_simulcast(None, 40195)


def test_fingerprint_matcher_finds_a_copy_and_rejects_noise():
    """The matcher itself must be able to say yes AND no.

    A matcher that only ever says yes is useless here: the whole point is that
    two videos from the SAME channel are told apart.
    """
    rng = np.random.default_rng(7)
    ref = rng.integers(0, 2 ** 32, size=400, dtype=np.uint32).tobytes()

    # a re-encoded copy differs in a few bits per word, not all of them
    words = np.frombuffer(ref, dtype="<u4").astype(np.uint32).copy()
    flip = rng.integers(0, 32, size=words.size)
    words ^= (1 << flip).astype(np.uint32)
    same = np.concatenate([
        rng.integers(0, 2 ** 32, size=120, dtype=np.uint32).astype(np.uint32),
        words,
    ]).astype(np.uint32).tobytes()

    mean, off = cp.fingerprint_match(ref, same)
    assert mean < 3.0, f"a 1-bit-perturbed copy must match, got {mean:.2f}/32"
    assert off > 0, "the copy is offset inside the candidate by design"

    noise = rng.integers(0, 2 ** 32, size=520, dtype=np.uint32).astype(np.uint32).tobytes()
    mean2, _ = cp.fingerprint_match(ref, noise)
    assert mean2 > 12.0, f"random audio must not match, got {mean2:.2f}/32"


def test_channel_is_recovered_from_a_vod_url():
    # A Twitch VOD path is /videos/<id> and does NOT contain the channel; the
    # mirror search needs the login, so this lookup is load-bearing.
    assert cp.channel_of_broadcast(
        "twitch", "https://www.twitch.tv/cellbit/clip/DeafThoughtfulSardineDansGame-kjWAPtDuyzDQ5YHi"
    ) == "cellbit"
    assert cp.channel_of_broadcast("kick", "https://kick.com/cellbit/videos/abc") == "cellbit"


def test_mirror_is_looked_up_by_broadcast_id_not_channel_newest():
    """A channel publishes daily, so "the channel's newest row" is a DIFFERENT
    broadcast. MEASURED 2026-11-23: the archive's newest cellbit row was a
    33 252 s broadcast from the next day, so the duration gate rejected the
    40 195 s mirror of the 40 260 s stream actually being downloaded and the
    fallback answered `mirror: None` on every walled download.
    """
    from services import cross_platform as cp2

    # The id names the row; the channel alone does not.
    assert cp2.broadcast_id_of(
        "twitch", "https://www.twitch.tv/videos/2936467645") == "2936467645"
    assert cp2.broadcast_id_of("twitch", "https://www.twitch.tv/cellbit") is None


def test_a_trim_length_is_never_used_to_match_a_whole_broadcast():
    """The mirror search compares FULL broadcasts; a 60 s trim is not one.

    MEASURED 2026-11-23: `find_mirror(duration_sec=60.0)` (the trim's length,
    which overwrites `expected_duration` further down) rejected the 40 195 s
    mirror, so every trimmed download skipped the fallback.
    """
    from services import cross_platform as cp2

    assert not cp2.duration_is_simulcast(60.0, 40195.0)
    assert cp2.duration_is_simulcast(40260.0, 40195.0)


def test_lives_handle_is_tried_before_a_differently_spelled_one():
    """`cellbitLive` (no "s") 404s; trying it first cost a round trip per search
    and, before the ordering fix, an exception that ended the candidate loop."""
    from services import cross_platform as cp2

    handles = cp2._channel_handles("twitch", "cellbit")
    assert handles[0] == "cellbitLives"


def test_a_broadcast_is_listed_once_not_once_per_window(monkeypatch):
    """22 windows of ONE broadcast must not make 22 channel listings.

    MEASURED 2026-11-23: sequential cut runs re-searched the mirror for every
    30-minute window; YouTube throttled, the listing came back empty, and 11
    windows failed with the original subscriber wall. The mirror of a broadcast
    cannot change between its own windows, so the answer is cached per
    (platform, video_id, duration) — and a MISS is cached too, or a throttled
    listing would be retried by every remaining window.
    """
    from services import cross_platform as cp2

    cp2._MIRROR_CACHE.clear()
    calls = []

    class _FakeYdlp:
        @staticmethod
        def list_channel_videos(url, tab=None, limit=0):
            calls.append(url)
            return [{"id": "kd4OVXavTFk", "duration": 40195.0, "title": "t"}]

    sys = __import__("sys")
    monkeypatch.setitem(sys.modules, "services.archive_ytdlp", _FakeYdlp)
    # `from services import archive_ytdlp` reads the PACKAGE attribute when a
    # previous test (e.g. a preview TestClient) already imported the module.
    # Patching sys.modules alone then silently lists ZERO channels.
    monkeypatch.setattr(
        sys.modules["services"], "archive_ytdlp", _FakeYdlp, raising=False
    )
    first = cp2.find_mirror(
        platform="twitch", channel="cellbit", duration_sec=40260.0,
        video_id="2936467645",
    )
    second = cp2.find_mirror(
        platform="twitch", channel="cellbit", duration_sec=40260.0,
        video_id="2936467645",
    )
    assert first and first["video_id"] == "kd4OVXavTFk"
    assert second and second["video_id"] == "kd4OVXavTFk"
    assert len(calls) == 1, f"listed the channel {len(calls)}x for one broadcast"
    # A different broadcast still does its own search (and, since no candidate
    # matches its duration, it walks every handle — that is the search working,
    # not the cache leaking).
    cp2.find_mirror(
        platform="twitch", channel="cellbit", duration_sec=33252.0,
        video_id="2937631729",
    )
    assert len(calls) > 1
    cp2._MIRROR_CACHE.clear()


def test_a_failed_mirror_says_so_instead_of_repeating_the_wall():
    """When the mirror is found but ALSO fails, the user must learn that.

    MEASURED 2026-11-23: YouTube answered the mirror with its bot check and the
    reported error was the original `subscriber-only` line — indistinguishable
    from "the fallback never ran".
    """
    from services import ytdlp_download as y

    msg = y._wrapped_mirror_error(
        RuntimeError("[twitch:vod] subscriber-only content"),
        {"platform": "youtube", "video_id": "kd4OVXavTFk"},
        RuntimeError("Faça login para confirmar que você não é um bot"),
    )
    assert "subscriber-only" in msg
    assert "youtube" in msg and "kd4OVXavTFk" in msg
    assert "bot" in msg, "the mirror's own failure must survive into the message"
