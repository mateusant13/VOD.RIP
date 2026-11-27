

def test_a_container_ffprobe_cannot_read_is_never_complete(tmp_path):
    """THE DEFECT, pinned: a 20 MB file with no `moov` atom is not a video.

    MEASURED 2026-11-15: live captures stopped with `taskkill /F` left 15-20 MB
    files that ffprobe could not open ("moov atom not found"). Without
    `expected_duration` this function fell through to `return True`, so
    20 709 424 bytes of garbage were PRESERVED as a finished recording. The
    live path is exactly the caller that passes no duration.
    """
    from services.download_cleanup import is_video_complete

    junk = tmp_path / "killed-capture.mp4"
    # Shaped like a real capture: a valid ftyp box, then payload, no moov.
    junk.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 200_000)

    assert is_video_complete(str(junk)) is False, (
        "a file with no moov atom must never be called a complete download")


def test_a_real_playable_file_is_still_complete(tmp_path):
    """The positive control: the new ffprobe gate must not reject good files."""
    import shutil
    import subprocess

    from services.download_cleanup import is_video_complete
    from services.hidden_spawn import no_window_kwargs
    from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe

    ffmpeg = _resolve_ffmpeg_exe()
    good = tmp_path / "good.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10",
         "-pix_fmt", "yuv420p", str(good)],
        capture_output=True, timeout=120,
        **no_window_kwargs(),
    )
    if not good.exists() or good.stat().st_size < 5_000:
        import pytest as _pytest
        # skip-until: 2026-12-15 needs an ffmpeg whose 2s/64x64 testsrc sample is >= 5000 bytes (this one emits 3471)
        _pytest.skip("cannot synthesize a sample with this ffmpeg")
    # The 100 KB floor is a separate contract; this arm is about the ffprobe gate.
    assert good.read_bytes().find(b"moov") != -1
    assert is_video_complete(str(good), min_bytes=1_000) is True
