"""The resume scan decodes the TAIL and reads the HEAD of every other part.

MEASURED DEFECT (2026-11-26, watcher stutter card ``dm-c1f0ad115fb615d4869b``):
the transcribe worker sat at 100.2 % of one core for 9.28 s in a 9.44 s window
running ``ffmpeg -i part-0001.flac -f null -``. That is
`_flac_seconds_probe` decoding a WHOLE part to the null muxer to learn its
length — a 476.9 MB part costs 11.45 s wall at 41.6 MB/s on this box (the
probe's own docstring) — and `_fetch_resume_offset` paid it once per part on
every resume attempt, on a live dir whose sidecar was written an hour after
the part was closed (``G:/Temp/vodrip-transcribe-twitch-2936298211``: part
written 19:26, ``part-0001.flac.secs`` written 20:13).

The fix rests on a predicate the part-set code proves (see the call site in
`_fetch_resume_offset`): every attempt writes exactly one NEW
``part-{_next_part_index}`` and refuses to open an existing name, and the
tail-only rule deletes a part that measures 0 together with everything after
it — so a part with a SUCCESSOR was closed by a muxer that exited 0, which is
the only state in which FLAC rewrites ``STREAMINFO total_samples``. A part
killed mid-write leaves that at 0, `_clean_part_seconds` finds no header and
decodes it. This file proves BOTH directions with the SPAWN COUNT, not by
reading the source:

(a) a 5-part set with valid headers and a truncated tail spawns exactly ONE
    decode, and the offset is still the sum of the audio actually on disk;
(b) a middle part with no usable header still spawns a decode for itself.

Both arms are RED on the unmodified `_fetch_resume_offset`, which spawned one
decode per part (5 in arm (a)).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TypedDict

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402
from services.hidden_spawn import run as hidden_run  # noqa: E402

FLAC_ARGS = ["-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac"]

#: Seconds of audio per clean part. 20 s keeps the whole arm under a second of
#: real encode while still being long enough that a truncation is measurable.
PART_SEC = 20.0


def _make_flac(path: Path, seconds: float) -> Path:
    hidden_run(
        [at._resolve_ffmpeg_exe(), "-y", "-v", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:sample_rate=16000", "-t", str(seconds),
         *FLAC_ARGS, str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def _cut_tail(src: Path, dst: Path, keep: float) -> Path:
    """The exact shape a killed ffmpeg leaves: real frames, no clean close."""
    data = src.read_bytes()
    dst.write_bytes(data[: int(len(data) * keep)])
    return dst


class _Spawns(TypedDict):
    decode: int
    header: int
    decoded_names: list[str]


def _count_decodes(monkeypatch) -> _Spawns:
    """Count the RESUME SCAN's ffmpeg work by argv, not by reading the source.

    A LENGTH DECODE is the probe's null muxer (``-f null -``); a HEADER read is
    ffprobe (``-show_entries``). They are different binaries, so counting the
    two separately is what tells "decoded every part" from "read every head".
    Timed-out retries would show up as extra decodes, which is the correct
    reading: the retry is the same cost.
    """
    seen: _Spawns = {"decode": 0, "header": 0, "decoded_names": []}
    real = at.hidden_spawn.run

    def counting(argv, *args, **kwargs):
        if isinstance(argv, list) and argv:
            exe = os.path.basename(str(argv[0])).lower()
            if "ffprobe" in exe:
                seen["header"] += 1
            elif "-f" in argv and "null" in argv:
                seen["decode"] += 1
                for token in argv:
                    name = os.path.basename(str(token))
                    if name.startswith("part-"):
                        seen["decoded_names"].append(name)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(at.hidden_spawn, "run", counting)
    return seen


def _part_set(outdir: Path, seconds: list, tail_keep: float = 1.0) -> list:
    """One ``part-NNNN`` per entry of *seconds*; the last may be truncated.

    The sidecar is deleted for every part so the arm measures the PROBE PATH,
    not a warm cache: a dir whose parts were never re-measured is exactly the
    live shape this fixes (part closed 19:26, sidecar written 20:13).
    """
    outdir.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, sec in enumerate(seconds, start=1):
        name = outdir / f"part-{i:04d}.flac"
        if tail_keep < 1.0 and i == len(seconds):
            _cut_tail(_make_flac(outdir / "_full.flac", sec), name, tail_keep)
        else:
            _make_flac(name, sec)
        at._flac_seconds_sidecar(name).unlink(missing_ok=True)
        parts.append(name)
    (outdir / "_full.flac").unlink(missing_ok=True)
    return parts


def test_only_the_last_part_is_decoded(tmp_path, monkeypatch):
    """(a) 4 header-valid parts + 1 truncated tail => exactly ONE decode.

    RED before the fix: every part went through `_flac_seconds_probe`, so this
    counted 5 decodes of 20 s each for a part set whose heads all answered.
    The offset must still be the audio ON DISK — the 3 clean parts plus what
    the truncated tail really holds — so the arm fails if the change bought
    its speed by trusting a header that over-reports.
    """
    outdir = tmp_path / "scratch"
    parts = _part_set(outdir, [PART_SEC] * 5, tail_keep=0.6)
    tail = parts[-1]

    # What the truncated tail actually holds, measured by the authority itself.
    real_seconds, answered = at._flac_seconds_probe(tail)
    assert answered and 0 < real_seconds < PART_SEC, (
        f"the truncated tail must hold less than a full part, decoded {real_seconds}s"
    )
    header = at._probe_duration_sec(str(tail))
    assert header is not None and header > real_seconds + 1.0, (
        "the fixture must keep the over-reporting shape: a tail truncated after "
        f"a clean close keeps the full header ({header}s) for {real_seconds:.1f}s "
        "of audio — that is why the LAST part may not be header-trusted"
    )
    at._flac_seconds_sidecar(tail).unlink(missing_ok=True)

    seen = _count_decodes(monkeypatch)
    offset, next_index = at._fetch_resume_offset(outdir)

    assert seen["decode"] == 1, (
        f"the resume scan spawned {seen['decode']} length decodes "
        f"({seen['decoded_names']}) for a 5-part set whose first 4 parts were "
        "closed cleanly: only the tail can be mid-write, so only the tail may "
        "be decoded"
    )
    assert seen["decoded_names"] == [tail.name], (
        f"the ONE decode must be the tail, not {seen['decoded_names']}"
    )
    assert seen["header"] >= len(parts) - 1, (
        "the other parts must be measured through the cheap header path "
        f"(saw {seen['header']} header reads for {len(parts)} parts)"
    )
    assert offset == pytest.approx(4 * PART_SEC + real_seconds, abs=0.1), (
        f"the offset must be the audio on disk ({4 * PART_SEC + real_seconds:.1f}s), "
        f"not the header sum ({5 * PART_SEC:.1f}s) — measured {offset:.1f}s"
    )
    assert next_index == 6, "the next attempt must write a NEW part, not overwrite"


def test_a_middle_part_without_a_header_still_decodes(tmp_path, monkeypatch):
    """(b) A middle part whose head answers nothing must NOT be trusted.

    Mutation-style: `_probe_duration_sec` is made to answer None for ONE
    middle part, which is the state a killed muxer leaves behind (measured:
    a killed part answers None at 0.5 / 3.4 / 31.2 MB on this box). The scan
    must fall through to a decode whose answer is in the offset — trusting
    "no header" as 0 would delete the tail, and skipping the part would
    under-report the prefix and re-pull audio already on disk.
    """
    outdir = tmp_path / "scratch"
    parts = _part_set(outdir, [PART_SEC] * 4)
    blind = parts[1]                      # a MIDDLE part, index 2
    assert 0 < 1 < len(parts) - 1, "the fixture must be a middle part"

    real_probe = at._probe_duration_sec

    def headless(path):
        if Path(path).name == blind.name:
            return None                   # the killed-muxer shape
        return real_probe(path)

    monkeypatch.setattr(at, "_probe_duration_sec", headless)
    seen = _count_decodes(monkeypatch)
    offset, next_index = at._fetch_resume_offset(outdir)

    assert blind.name in seen["decoded_names"], (
        "a part whose header answers nothing cannot be proven closed, so the "
        f"scan must decode it; decodes were {seen['decoded_names']}"
    )
    assert seen["decode"] == 2, (
        f"expected the blind middle part AND the tail to be decoded, saw "
        f"{seen['decode']} decode(s): {seen['decoded_names']}"
    )
    assert offset == pytest.approx(4 * PART_SEC, abs=0.1), (
        f"every part holds {PART_SEC}s and all of them are on disk; measured "
        f"{offset:.1f}s — a part dropped from the sum re-pulls audio that is here"
    )
    assert next_index == 5
    assert all(p.exists() for p in parts), (
        "nothing may be deleted: no part answered 0, so the tail is not empty"
    )
