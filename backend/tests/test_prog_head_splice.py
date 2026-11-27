"""The cached head must splice into the upstream WITHOUT a stall at the seam.

Measured 2026-10-21 on VOD k3gYX1c0wKI through the app's own proxy: the 8.02 MB
leading moov came off disk at ~8 MB/s (0.25 MB at 265 ms, 8.00 MB at 1031 ms),
then the next byte took another 3.2 s — a fresh mid-file range open against
googlevideo, which the player had already been reading ahead into. That open used
to happen at the seam, in the reader's path. It now starts while the head is
still streaming.

These tests pin the splice contract: the exact byte stream the player receives,
the range the upstream is opened with, and that the open is already in flight
before the cached head has been drained.
"""
from __future__ import annotations

import json
import threading

import pytest

from services.preview import prog_head
from services.preview import session as preview_session

VID = "k3gYX1c0wKI"
HEAD = b"H" * (600 * 1024)  # above _PROG_HEAD_MIN_BYTES
TOTAL = 10_000_000


def _proxy(session, range_header):
    # `prog_head` may not import session; the seam is the injected deps bundle.
    return prog_head._try_prog_head_proxy(
        session, range_header, preview_session._prog_head_deps()
    )


class _FakeSession:
    platform = "YouTube"
    vod_url = "https://www.youtube.com/watch?v=" + VID
    prefer_height = 360
    entry_url = "https://cdn.example/360/videoplayback"
    variant_entries = [(360, "https://cdn.example/360/videoplayback")]


@pytest.fixture()
def head_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    head_dir = tmp_path / "prog_head"
    head_dir.mkdir(parents=True)
    bin_path = head_dir / f"{VID}_360.bin"
    bin_path.write_bytes(HEAD)
    (head_dir / f"{VID}_360.json").write_text(
        json.dumps({"total": TOTAL, "ts": 0, "index_end": len(HEAD)}), encoding="utf-8"
    )
    return bin_path


def _drain(gen) -> bytes:
    return b"".join(gen)


def test_the_player_receives_the_cached_head_then_the_upstream(
    head_on_disk, monkeypatch
):
    calls = []

    class _Resp:
        def close(self):
            pass

    def _open(session, url, range_header):
        calls.append(range_header)
        return _Resp()

    monkeypatch.setattr(preview_session, "_open_upstream_stream", _open)
    monkeypatch.setattr(
        "services.preview.hls._iter_upstream_bounded",
        lambda resp, deadline, label: iter([b"UPSTREAM"]),
    )

    generate, _ctype, headers, status, _cleanup = _proxy(_FakeSession(), "bytes=0-")
    body = _drain(generate())

    assert status == 206
    assert body == HEAD + b"UPSTREAM", "the seam must not drop or duplicate bytes"
    assert headers["Content-Length"] == str(TOTAL)
    assert calls == [f"bytes={len(HEAD)}-"], (
        "the splice must resume exactly where the cached head ends"
    )


def test_the_upstream_opens_while_the_head_is_still_streaming(
    head_on_disk, monkeypatch
):
    opened = threading.Event()

    class _Resp:
        def close(self):
            pass

    def _slow_open(session, url, range_header):
        opened.set()
        return _Resp()

    monkeypatch.setattr(preview_session, "_open_upstream_stream", _slow_open)
    monkeypatch.setattr(
        "services.preview.hls._iter_upstream_bounded",
        lambda resp, deadline, label: iter([b"UPSTREAM"]),
    )

    generate, *_ = _proxy(_FakeSession(), "bytes=0-")
    gen = generate()
    first = next(gen)  # first head chunk is out, splice thread already started

    assert opened.wait(2.0) is True, (
        "the upstream open must not wait for the head to drain - that wait is "
        "the 3.2 s freeze measured at the seam"
    )
    assert first + _drain(gen) == HEAD + b"UPSTREAM"


def test_a_failed_splice_surfaces_after_the_cached_head_is_delivered(
    head_on_disk, monkeypatch
):
    class _Boom(RuntimeError):
        pass

    def _boom(session, url, range_header):
        raise _Boom("cdn refused")

    monkeypatch.setattr(preview_session, "_open_upstream_stream", _boom)

    generate, *_ = _proxy(_FakeSession(), "bytes=0-")
    gen = generate()
    delivered = b""
    with pytest.raises(_Boom):
        max_iter = 10_000
        for _ in range(max_iter):
            delivered += next(gen)

    assert delivered == HEAD, (
        "the cached head is still the best answer available; the failure must "
        "only surface when the player asks for bytes past it"
    )


def test_a_missing_head_falls_back_to_the_plain_upstream_path(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)

    assert _proxy(_FakeSession(), None) is None


class _UnresolvedSession:
    """A YouTube session registered before its resolve landed.

    `create_session_pending` answers the click with a session id immediately and
    resolves on its own pool, so for the first second the session has no entry
    URL and no active tier. Measured 2026-11-09
    (`verify-warm-instant.mjs --phase`, youtube row2): `master.m3u8` answered 503
    "no upstream master yet", hls.js retried 1 004 ms later, and the head was on
    disk the whole time — the click's first frame landed at 8 398 ms.
    """

    platform = "YouTube"
    vod_url = "https://www.youtube.com/watch?v=" + VID
    prefer_height = 480  # the head was captured at the only muxed tier (360)
    entry_url = ""
    variant_entries: list = []
    kind = "hls"  # mirrors create_session_pending's shell
    custom_master = None
    master_url = ""
    is_live = False


def test_the_head_is_served_before_the_resolve_lands(head_on_disk, monkeypatch):
    generate, _ctype, _headers, status, _cleanup = _proxy(
        _UnresolvedSession(), f"bytes=0-{len(HEAD) - 1}"
    )
    body = _drain(generate())

    assert status == 206
    assert body == HEAD, "an unresolved session has no upstream to splice into"

