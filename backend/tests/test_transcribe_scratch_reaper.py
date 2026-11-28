"""The pull-scratch reaper must not delete audio a later pass would resume.

WHY (SliceReview finding 2, verified 2026-11-12): `_reap_stale_transcribe_dirs`
ran on every child boot. Its unmarked branch read the DIRECTORY's mtime, which
never moves while a pull appends to one open part file, so a live 6.5 h-old pull
aged out from under itself; and a dead `.owner` pid skipped the age rule
entirely (`live = False` -> delete on the very next boot). A parked row's owner
is ALWAYS dead between passes, so every resumable pull in the queue was one
restart away from being thrown away - the exact audio the release path above
exists to preserve.

Both halves are pinned here: the age source is the newest FILE, and a dir that
holds audio is never deleted regardless of its owner or its age.
"""
import os
import tempfile
import time
from pathlib import Path

from services import archive_db
from services import archive_transcribe as at


def _dir(tmp_path: Path, name: str = "vodrip-transcribe-reaper-probe") -> Path:
    d = tmp_path / name
    d.mkdir()
    return d


def test_the_age_source_is_the_newest_file_not_the_directory(tmp_path):
    """A pull appending to ONE open part file never moves the dir's mtime."""
    d = _dir(tmp_path)
    part = d / "part-0001.flac"
    part.write_bytes(b"\x00" * 32)
    # The directory itself looks ancient (its mtime is when the last ENTRY was
    # created, which for a long pull is hours ago)...
    old = time.time() - 7 * 3600.0
    os.utime(d, (old, old))
    # ...but the part file it is still appending to is fresh.
    now = time.time()
    os.utime(part, (now, now))

    newest = at._scratch_newest_mtime(d)

    assert newest is not None
    assert abs(newest - now) < 5.0, (
        "the reaper must age a pull by its newest FILE; reading the directory "
        "mtime ages out a pull that is still downloading"
    )
    assert newest > d.stat().st_mtime + 3600.0, (
        "this fixture only discriminates if the dir mtime is far older"
    )


def test_a_dir_holding_audio_is_never_reaped(tmp_path):
    """The dead-owner path used to delete a resumable dir on the next boot."""
    d = _dir(tmp_path, "vodrip-transcribe-has-part")
    (d / "part-0003.flac").write_bytes(b"FLAC" * 8)
    assert at._has_audio_to_resume(d), "a resumable part prefix IS audio"

    fin = _dir(tmp_path, "vodrip-transcribe-finalized")
    (fin / "audio.flac").write_bytes(b"FLAC" * 8)
    assert at._has_audio_to_resume(fin), "the finalized audio.flac IS audio"


def test_an_empty_file_is_not_audio_to_resume(tmp_path):
    """A kill that got the header and no data must not keep a dir alive."""
    d = _dir(tmp_path, "vodrip-transcribe-empty")
    (d / "part-0001.flac").write_bytes(b"")
    assert not at._has_audio_to_resume(d), (
        "a zero-byte part is a killed pull, not reusable audio - keeping it "
        "would leak scratch dirs forever"
    )


def test_a_dead_owner_dir_with_audio_survives_the_reaper(tmp_path, monkeypatch):
    """End to end through the real reaper: a parked row's audio is not deleted.

    MEASURED loss this pins: 6.5 h of downloaded audio, owner pid long dead
    (a parked row between passes), deleted on the next child boot.

    The reaper globs the TOP LEVEL of `tempfile.gettempdir()`, so the arm must
    redirect that root — a nested `tmp_path` is invisible to it and the arm
    would pass without exercising the reaper at all.
    """
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    # The dir name IS the identity, and the queue row is what makes the audio
    # resumable rather than garbage: seed a QUEUED row for it.
    archive_db.enqueue_job(
        "transcribe-twitch-reaper-probe", "transcribe", "twitch", "reaper-probe"
    )
    d = _dir(tmp_path, "vodrip-transcribe-twitch-reaper-probe")
    part = d / "part-0001.flac"
    part.write_bytes(b"\x00" * 4096)
    (d / ".owner").write_text("999999", encoding="ascii")  # a dead pid
    now = time.time()
    os.utime(part, (now, now))
    old = time.time() - 7 * 3600.0
    os.utime(d, (old, old))

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert d.exists(), (
        "the reaper deleted the audio of a QUEUED row whose owner pid is dead - "
        "a parked row's owner is always dead between passes, and that audio is "
        "what lets the next pass continue"
    )


def test_audio_for_a_row_that_is_no_longer_pending_is_reclaimed(tmp_path, monkeypatch):
    """The other half, and the arm that keeps the exemption from leaking.

    600 s of audio for a job that is done (or was never queued) is dead bytes:
    an unconditional "audio is never reaped" rule leaks exactly this forever.
    """
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    d = _dir(tmp_path, "vodrip-transcribe-twitch-not-pending")
    part = d / "part-0001.flac"
    part.write_bytes(b"\x00" * 4096)
    (d / ".owner").write_text("999999", encoding="ascii")  # a dead pid
    old = time.time() - 7 * 3600.0
    os.utime(part, (old, old))
    os.utime(d, (old, old))

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert not d.exists(), (
        "audio for a row that is not queued or running is re-fetchable garbage; "
        "keeping it leaks every dead job's bytes"
    )


def test_a_video_id_with_an_illegal_character_still_matches_its_queued_row(
    tmp_path, monkeypatch
):
    """The scratch NAME is sanitized and the video_id is not — both sides must
    go through the same normaliser.

    `_fetch_scratch_path` re.sub's illegal characters to `_`, so a video_id
    containing one produces a directory whose name no longer equals
    `platform-video_id`. If the reaper's census were keyed on the RAW id, such a
    queued row would not match its own directory and the reaper would DELETE
    audio the next pass was going to resume from — the exact loss class this
    whole section exists to prevent. No id on this box needs it today (768 of
    768 round-trip unchanged), which is why it needs an arm rather than a
    measurement.
    """
    import tempfile as _tempfile

    from services import archive_db

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    vid = "a:b/c"  # every illegal char becomes `_`
    archive_db.enqueue_job("transcribe-twitch-odd-id", "transcribe", "twitch", vid)
    d = _dir(tmp_path, "vodrip-transcribe-twitch-a_b_c")
    part = d / "part-0001.flac"
    part.write_bytes(b"\x00" * 4096)
    (d / ".owner").write_text("999999", encoding="ascii")  # a dead pid
    old = time.time() - 7 * 3600.0
    os.utime(part, (old, old))
    os.utime(d, (old, old))

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert d.exists(), (
        "the reaper deleted the audio of a queued row whose id carries an "
        "illegal character - the census and the dir name must be normalised by "
        "the same function"
    )


def test_the_ytdlp_container_shapes_count_as_audio(tmp_path):
    """`download_bestaudio` writes a CONTAINER, not `.flac`.

    Review finding (verified 2026-11-12): `_has_audio_to_resume` knew only
    `.flac`/`.wav`/`.i16`, so the YouTube prefetch dir — which yt-dlp fills with
    `.m4a` / `.webm` / `.opus` / `.mp3` — was never audio-protected and a
    dead-owner one was reaped with its whole download. The arm that claimed to
    cover this wrote `part-0001.flac`, i.e. the one shape the predicate already
    knew, so it could not fail for the gap it appeared to guard.
    """
    for ext in (".m4a", ".webm", ".opus", ".mp3"):
        d = _dir(tmp_path, f"vodrip-transcribe-youtube-{ext.strip('.')}-probe")
        (d / f"audio{ext}").write_bytes(b"\x00" * 4096)
        assert at._has_audio_to_resume(d), f"{ext} is audio a later pass reuses"
        # and also the yt-dlp intermediate name shape
        d2 = _dir(tmp_path, f"vodrip-transcribe-youtube-{ext.strip('.')}-raw")
        (d2 / f"VIDEOID.f137{ext}").write_bytes(b"\x00" * 4096)
        assert at._has_audio_to_resume(d2), f"a yt-dlp {ext} part is audio"


def test_a_ytdlp_prefetch_dir_matches_its_queued_row_despite_the_random_tail(
    tmp_path, monkeypatch
):
    """`mkdtemp(prefix=f"vodrip-transcribe-youtube-{id}-")` adds a RANDOM tail.

    So the parsed video_id is `<id>-<rand>` and an EXACT census lookup never
    matches. Review finding (verified 2026-11-12): such a dir was reaped even
    though its row was queued. The arm builds the real `mkdtemp` name and the
    real container the prefetch writes.
    """
    import tempfile as _tempfile

    from services import archive_db

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    vid = "dQw4w9WgXcQ"
    archive_db.enqueue_job("transcribe-youtube-ytdlp-tail", "transcribe", "youtube", vid)
    d = Path(tempfile.mkdtemp(prefix=f"vodrip-transcribe-youtube-{vid}-", dir=str(tmp_path)))
    assert d.name != f"vodrip-transcribe-youtube-{vid}", "mkdtemp must add a tail"
    (d / "audio.m4a").write_bytes(b"\x00" * 4096)
    (d / ".owner").write_text("999999", encoding="ascii")  # a dead pid
    old = time.time() - 7 * 3600.0
    for f in d.iterdir():
        os.utime(f, (old, old))
    os.utime(d, (old, old))

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert d.exists(), (
        "the reaper deleted a queued YouTube row's prefetch container - the dir "
        "has a random tail, so the census must prefix-match, not exact-match"
    )


def test_the_prefix_match_does_not_swallow_a_longer_video_id(tmp_path, monkeypatch):
    """`youtube-abc` must not claim a pending `youtube-abcdef`'s protection."""
    import tempfile as _tempfile

    from services import archive_db

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    archive_db.enqueue_job("transcribe-youtube-longer", "transcribe", "youtube", "abcdef")
    d = _dir(tmp_path, "vodrip-transcribe-youtube-abc-tail1")
    (d / "audio.m4a").write_bytes(b"\x00" * 4096)
    (d / ".owner").write_text("999999", encoding="ascii")
    old = time.time() - 7 * 3600.0
    for f in d.iterdir():
        os.utime(f, (old, old))
    os.utime(d, (old, old))

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert not d.exists(), (
        "a dir for video 'abc' was kept alive by a queued row for 'abcdef' - the "
        "prefix match must require the dash delimiter"
    )


def test_a_second_sweep_within_the_ttl_stats_nothing(tmp_path, monkeypatch):
    """The cache is a counting-arm fact, not a sleep: call twice, stat once.

    MEASURED 2026-11-26: one `glob("vodrip-transcribe-*")` over this box's
    13 532-entry G:\\Temp root is 498 metadata I/O ops; the worker respawns
    the child on every pass, so a second sweep of the same root in the same
    minute is pure waste. The first call here MUST scan (otherwise the arm is
    vacuous) and the second MUST NOT glob or stat the scratch root at all.
    """
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    d = _dir(tmp_path, "vodrip-transcribe-ttl-probe")
    (d / ".owner").write_text("999999", encoding="ascii")  # dead owner
    part = d / "part-0001.flac"
    part.write_bytes(b"\x00" * 4096)
    old = time.time() - 7 * 3600.0
    os.utime(part, (old, old))

    real_stat, real_glob = Path.stat, Path.glob
    stats: list[str] = []
    globs: list[str] = []

    def counted_stat(self, *a, **k):
        if str(tmp_path) in str(self):
            stats.append(str(self))
        return real_stat(self, *a, **k)

    def counted_glob(self, *a, **k):
        if str(tmp_path) in str(self):
            globs.append(str(self))
        return real_glob(self, *a, **k)

    monkeypatch.setattr(Path, "stat", counted_stat)
    monkeypatch.setattr(Path, "glob", counted_glob)

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)
    assert globs and stats, "the first sweep must really scan — else this arm is vacuous"
    stats.clear()
    globs.clear()

    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert not globs and not stats, (
        "the second sweep re-listed/re-stat'ed the shared TEMP root inside the "
        "TTL — that is the measured 498-op metadata storm per job"
    )


def test_a_fresh_process_uses_the_marker_not_a_new_walk(tmp_path, monkeypatch):
    """The worker child is respawned per job: an in-memory TTL alone leaks ops."""
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)
    marker = tmp_path / (at._SCRATCH_SWEEP_MARKER + "vodrip-transcribe-")
    assert marker.exists(), "the cross-process TTL must be stamped"

    # Simulate the next process: wipe the in-memory TTL only.
    at._scratch_sweep_seen.clear()
    real_glob = Path.glob
    globs: list[str] = []

    def counted_glob(self, *a, **k):
        if str(tmp_path) in str(self):
            globs.append(str(self))
        return real_glob(self, *a, **k)

    monkeypatch.setattr(Path, "glob", counted_glob)
    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)
    assert not globs, "a respawned child re-listed the shared TEMP root"


def test_the_sweep_budget_reports_cannot_measure(tmp_path, monkeypatch, caplog):
    """A shared root with more dirs than the cap must log, never silently skip."""
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    at._scratch_sweep_seen.clear()
    monkeypatch.setattr(at, "_SCRATCH_SWEEP_MAX_DIRS", 2)
    for i in range(4):
        (tmp_path / f"vodrip-shards-budget-{i}").mkdir()
    marker = tmp_path / (at._SCRATCH_SWEEP_MARKER + "vodrip-shards-")
    if marker.exists():
        marker.unlink()
    with caplog.at_level("WARNING", logger="services.archive_transcribe"):
        at._reap_stale_shard_dirs()
    assert any(
        "CANNOT-MEASURE" in r.message and "of 4" in r.message
        for r in caplog.records
    ), "the bounded sweep must say what it could not examine"


def test_a_late_huge_file_is_not_charged_to_a_capped_dir(tmp_path, monkeypatch, caplog):
    """RED arm: uncapped `rglob("*")` charged a 100 MB late file to a tiny dir.

    MEASURED on this box: one uncapped rglob over 412,675 entries took
    44,192.9 ms; the reaper walks up to 256 candidate dirs per pass. The cap
    must bound the walk AND the freed-byte sum, and it must log the cut.
    """
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "gettempdir", lambda: str(tmp_path))
    at._scratch_sweep_seen.clear()
    d = _dir(tmp_path, "vodrip-transcribe-twitch-entry-cap")
    (d / ".owner").write_text("999999", encoding="ascii")  # dead owner
    # 4100 one-byte files precede the huge file in directory order.
    for i in range(4100):
        (d / f"a-{i:05d}.bin").write_bytes(b"x")
    late = d / "zz-late-huge.bin"
    with late.open("wb") as fh:
        fh.truncate(100 * 1024 * 1024)  # sparse: no 100 MB of real writes
    old = time.time() - 7 * 3600.0
    os.utime(late, (old, old))
    os.utime(d, (old, old))

    with caplog.at_level("INFO", logger="services.archive_transcribe"):
        at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)

    assert not d.exists(), "the arm is vacuous unless the reaper reaped this dir"
    reports = [
        r.getMessage() for r in caplog.records
        if "reaped orphan pull scratch" in r.getMessage()
    ]
    assert len(reports) == 1, reports
    freed_mb = float(reports[0].split("(")[1].split(" MB")[0])
    assert freed_mb < 1.0, (
        "the 100 MB file created after the 4096-entry cap was counted: "
        + reports[0]
    )
    assert any(
        "CANNOT-MEASURE" in r.getMessage() and "4096" in r.getMessage()
        for r in caplog.records
    ), "a truncated byte sum must be logged, never silent"


def test_an_in_cap_dir_still_sums_exactly(tmp_path):
    """The cap must not change byte accounting for an ordinary small dir."""
    d = _dir(tmp_path, "vodrip-transcribe-twitch-in-cap")
    sizes = (1, 7, 4096)
    for i, size in enumerate(sizes):
        (d / f"p-{i}.bin").write_bytes(b"x" * size)

    assert at._scratch_dir_bytes(d) == sum(sizes)
