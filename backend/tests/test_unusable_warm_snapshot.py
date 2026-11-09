"""A warm snapshot that cannot serve `master.m3u8` is refused, not registered.

MEASURED DEFECT (2026-11-09, gate run against the live API): 7 of 8 warm
YouTube rows measured `first_frame=none` in 20 s. The click answered
`POST /api/preview/session` 200 and the session resolved
(`extract_source=innertube_anonymous_360p`), but `kind=hls` with an empty
`entry_url` and no custom master, so every `master.m3u8` answered
`404 {"detail":"Preview session has no upstream master yet"}` and the popup
showed a black panel forever. The snapshot was fast and unplayable.

The predicate is the same one `hls.proxy_master` raises on, plus the
synthetic window-HLS master it can build.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services.preview.session import PreviewManager, UnusableWarmSnapshot  # noqa: E402
from services.preview.warm import _SESSION_SNAPSHOT, _put_session_snapshot  # noqa: E402

VID = "LSfGpKm0Fr4"
URL = f"https://www.youtube.com/watch?v={VID}"

SNAPSHOT = {
    "session_id": "deadbeefcafe0001",
    "cache_dir": str(pathlib.Path("tmp") / "unusable-snapshot-cache"),
    "master_url": "/api/preview/hls/deadbeefcafe0001/master.m3u8",
    "entry_url": "",
    "platform": "YouTube",
    "http_headers": {},
    "allowed_hosts": [],
    "kind": "hls",
    "custom_master": None,
    "variant_muxed": {},
    "variant_entries": [],
    "vod_duration": 613.0,
}


def _drop_snapshot() -> None:
    with pytest.MonkeyPatch.context():
        for key in [k for k in _SESSION_SNAPSHOT if k[0] == VID]:
            _SESSION_SNAPSHOT.pop(key, None)


def test_a_snapshot_with_no_upstream_master_is_refused_and_dropped() -> None:
    _drop_snapshot()
    _put_session_snapshot(VID, 360, dict(SNAPSHOT))
    try:
        with pytest.raises(UnusableWarmSnapshot):
            PreviewManager()._reuse_youtube_snapshot(
                URL, 0.0, 0.0, 360, dict(SNAPSHOT), anonymous=False
            )
        assert (VID, 360) not in _SESSION_SNAPSHOT, (
            "the refused snapshot must be dropped so the next warm rebuilds one "
            "that can serve a master"
        )
    finally:
        _drop_snapshot()


def test_a_snapshot_with_an_entry_host_is_still_reused() -> None:
    """Positive control: the guard must not refuse a servable snapshot."""
    _drop_snapshot()
    playable = dict(
        SNAPSHOT,
        session_id="deadbeefcafe0002",
        entry_url="https://manifest.googlevideo.com/api/manifest/hls_variant/x/index.m3u8",
    )
    session = PreviewManager()._reuse_youtube_snapshot(
        URL, 0.0, 0.0, 360, playable, anonymous=False
    )
    try:
        assert session.session_id == "deadbeefcafe0002"
        assert session.kind == "hls"
        assert "://" in session.entry_url
    finally:
        _drop_snapshot()
