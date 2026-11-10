#!/usr/bin/env python3
"""MIRROR for bend_core/LAWS.bend LAW FAMILY 10 -- a discovered platform must be reachable.

A law proves a statement over the MODEL; only a mirror binds that model to the
function production actually runs. This file runs the REAL
`services.preview.warm_refresher.refresh_channel_lists` over the same two-Bool
grid the laws quantify (`declared` x `discovered`) and asserts the same two
predicates the laws state:

  a_declared_slug_is_never_replaced
  the_recorded_slug_is_the_declared_or_the_discovered

The production fact each cell turns into:
  * `declared`    — the channel's `kickSlug` is non-empty before the refresh;
  * `discovered`  — the Kick list fetch answers rows for the fallback slug.

WATCHED RED (2026-11-10): with the slug write removed from the merge block of
`refresh_channel_lists`, the `declared=False, discovered=True` cell fails — the
channel keeps `kickSlug: ""` while 16 Kick rows are saved into `vodVideos`,
which is exactly the measured `xqc` defect (rows the panel renders by slug and
therefore never shows).
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("VODRIP_NO_DAEMONS", "1")

from services.preview import warm_refresher as WR  # noqa: E402

NOW = 1_800_000_000.0
DECLARED_SLUG = "mine"


def _kvid(n) -> str:
    """A Kick VOD id: `vod_identity` only accepts the uuid shape."""
    return f"{int(n):08x}-0000-4000-8000-{int(n):012x}"


def _row(vid, days_old=1):
    created = datetime.datetime.utcfromtimestamp(NOW - days_old * 86400).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return {
        "id": str(vid),
        "platform": "Kick",
        "title": f"stream {vid}",
        "duration": 3600,
        "created_at": created,
        "url": f"https://kick.com/chan?video={vid}",
        "content_kind": "vod",
    }


@pytest.fixture(autouse=True)
def _scratch_state(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_VOD_WARM_STATE", str(tmp_path / "state.json"))


def _run_cell(declared: bool, discovered: bool):
    """One grid cell through the REAL refresh; returns the persisted channel.

    `discovered` is expressed the way production sees it: the Kick fetch either
    answers rows for the fallback slug or answers nothing.
    """
    channels = [{
        "id": "c1",
        "displayName": "xqc",
        "kickSlug": DECLARED_SLUG if declared else "",
        "twitchSlug": "xqc",
        "vodVideos": [],
    }]
    written: list = []
    WR.refresh_channel_lists(
        channels,
        fetch=lambda platform, slug, limit: (
            [_row(_kvid(603))] if (platform == "Kick" and discovered) else None
        ),
        persist=lambda chans: written.append(json.loads(json.dumps(chans))),
        force=True,
        now=NOW + 1,
    )
    # A cell where nothing was discovered persists NOTHING (`records` is false,
    # so the refresh has no reason to write) — production then keeps the channel
    # exactly as it stands, which is the same statement the law makes. Reading
    # the input row is therefore the honest observation for that cell, not a
    # silent skip.
    if not written:
        return {c["id"]: c for c in channels}["c1"]
    assert len(written) == 1, f"more than one write for one channel: {written}"
    return {c["id"]: c for c in written[0]}["c1"]


def test_a_declared_slug_is_never_replaced():
    """`Bool.and(declared, not keeps_declared) == False` over the whole grid.

    REJECTS: a refresh that rewrites the owner's declared `kickSlug` from the
    cross-platform fallback.
    """
    rows = []
    for declared in (False, True):
        for discovered in (False, True):
            chan = _run_cell(declared, discovered)
            keeps_declared = chan.get("kickSlug") == DECLARED_SLUG
            rows.append((declared, discovered, chan.get("kickSlug")))
            assert not (declared and not keeps_declared), (
                f"declared slug replaced (declared={declared}, discovered={discovered}): "
                f"{chan.get('kickSlug')!r} != {DECLARED_SLUG!r} in {rows}"
            )


def test_the_recorded_slug_is_the_declared_or_the_discovered():
    """`records == or(declared, discovered)` over the whole grid (F-6b pin).

    REJECTS both halves: a discovered platform left unrecorded (dead rows) and a
    slug recorded for a platform nobody answered for.
    """
    for declared in (False, True):
        for discovered in (False, True):
            chan = _run_cell(declared, discovered)
            recorded = bool(str(chan.get("kickSlug") or "").strip())
            assert recorded == (declared or discovered), (
                f"declared={declared} discovered={discovered}: recorded={recorded} "
                f"(kickSlug={chan.get('kickSlug')!r})"
            )
