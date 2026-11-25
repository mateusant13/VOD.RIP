"""MIRROR for bend_core/LAWS.bend LAW FAMILY 9 -- the warm-batch plan.

A law proves a statement over the MODEL; only a mirror binds that model to the
function production actually runs. This file runs the REAL route
(`routers.preview.preview_warm_batch`) over the same one-Bool grid the law
quantifies (`gated`), and asserts the same predicate the law states:

  a_frozen_platform_is_never_claimed_as_warmed
  an_open_platform_is_always_claimed
  a_warm_plan_claims_exactly_the_rows_it_did_not_skip

WATCHED RED (2026-11-09): with the gate branch removed from the route, the
frozen arm fails — `{"warmed": 2, "skipped": []}` for two URLs the gate would
have skipped inside the executor — which is the defect the family was written
for (`{"warmed": 3}` against three rows that never warmed).
"""

from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

YOUTUBE = "https://www.youtube.com/watch?v=cGohSg8mOfo"
YOUTUBE2 = "https://www.youtube.com/watch?v=bXmj5_duK_s"


def _accept(sink: list, url: str, *, source: str = "auto") -> str:
    """Stub for `kickoff_youtube_batch_warm`: record the row, answer "queued".

    The real function RETURNS its answer since 2026-11-10 (the vocabulary is
    `services/preview/warm.py::YOUTUBE_QUEUE_OUTCOME_COUNTER`), and the leg turns
    that answer into a counter. A stub returning None is now the "nobody knows
    what happened to this row" case and counts as `failed` — so these arms would
    otherwise pass vacuously.
    """
    sink.append(url)
    return "queued"


def _fresh_module():
    import importlib

    sys.modules.pop("routers.preview", None)
    return importlib.import_module("routers.preview")


def _drive(monkeypatch, gated: bool):
    """Run the real handler once with the gate in the given state."""
    mod = _fresh_module()
    scheduled: list[str] = []

    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360, **kw: _accept(scheduled, url, **kw),
    )
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: gated)
    monkeypatch.setattr("services.yt_gate.gate_remaining_sec", lambda: 1800.0)

    req = mod.PreviewBatchWarmRequest(urls=[YOUTUBE, YOUTUBE2], prefer_height=360)
    body = asyncio.run(mod.preview_warm_batch(req))
    # The mirror's reading of the model: `claims` is "the answer says warmed",
    # `skips` is "the answer names the rows it did not warm".
    return {
        "claims": int(body.get("warmed") or 0) > 0,
        "skips": bool(body.get("skipped")),
        "skipped": list(body.get("skipped") or []),
        "scheduled": scheduled,
        "body": body,
    }


def test_a_frozen_platform_is_never_claimed_as_warmed(monkeypatch):
    got = _drive(monkeypatch, gated=True)
    assert got["claims"] is False, got["body"]
    assert got["skipped"] == [YOUTUBE, YOUTUBE2], got["body"]
    assert got["scheduled"] == [], "a frozen platform must not reach the executor"


def test_an_open_platform_is_always_claimed(monkeypatch):
    got = _drive(monkeypatch, gated=False)
    assert got["claims"] is True, got["body"]
    assert got["skipped"] == [], got["body"]
    assert got["scheduled"] == [YOUTUBE, YOUTUBE2], "an open gate warms every row"


def test_a_warm_plan_claims_exactly_the_rows_it_did_not_skip(monkeypatch):
    for gated in (True, False):
        got = _drive(monkeypatch, gated=gated)
        assert got["claims"] is (not got["skips"]), got["body"]


# ---------------------------------------------------------------------------
# The FLEET YouTube leg (services.preview.warm_refresher): the same decision one
# layer down — a frozen platform queues nothing, an open one queues the newest 8
# per channel. Law: a_frozen_platform_never_starts_a_youtube_warm.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_real_archive(monkeypatch):
    """THE PLAN MUST READ THE FIXTURE, NOT THIS BOX'S ARCHIVE.

    `youtube_rendered_rows` prefers `_archive_youtube_rows()` (the real DB) and
    only falls back to the list it was handed. That makes a test which passes
    `saved_channels` GREEN on a box with no archive and RED on the owner's box,
    which carries ~30 channels: measured 2026-11-15, three tests of this file
    failed only because the real archive outranked their fixture (planned 0 rows
    against `_channels(10)`), and they failed identically with the production
    file stashed — so the defect was the test's isolation, not the code's
    behaviour. Patching the archive READ is what makes the fixture the input.
    """
    from services.preview import warm_refresher

    monkeypatch.setattr(warm_refresher, "_archive_youtube_rows", lambda: [])


def _channels(n_rows: int = 10):
    return [
        {
            "displayName": "chanA",
            "vodVideos": [
                {
                    "platform": "YouTube",
                    "url": f"https://www.youtube.com/watch?v=vid{n:02d}aaaaaaa",
                    "title": f"row {n}",
                    "created_at": f"2026-11-{1 + (n % 7):02d}T00:00:00Z",
                }
                for n in range(n_rows)
            ],
        }
    ]


def test_a_frozen_platform_never_starts_a_youtube_warm(monkeypatch):
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: True)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )

    rows = warm_refresher.plan_youtube_rows(_channels())
    counts = warm_refresher.warm_youtube_rows(rows)

    assert counts["gate_frozen"] == len(rows) > 0, counts
    assert counts["queued"] == 0 and queued == [], "a frozen platform must queue no extract"


def test_an_open_platform_queues_the_newest_eight_per_channel(monkeypatch):
    """The leg CAPTURES the newest 8 per channel — it does not queue them.

    CONTRACT CHANGE, and the reason this test moved (2026-11-12, §91): the leg
    used to hand every row to `kickoff_youtube_batch_warm` and report `queued`.
    Across 40 minutes and eight passes it reported `queued=29..35` on every pass
    while the head store gained no file at all — a queued row is work nobody
    owns. The leg now captures inside its own ceiling and counts `captured` only
    when the DISK reads back ready. This test asserted the retired `queued`
    contract, so it stayed red against a correct leg; it asserts the LIVE one.
    """
    from services.preview import warm_refresher

    captured: list[str] = []

    def _capture(url, prefer_height=360, force=False):
        captured.append(url)
        return "warmed"

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _capture
    )
    # The layout lands on disk: the post-capture read must answer ready, because
    # `captured` is defined as "the disk reads back ready afterwards".
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        # `age_sec` is part of the contract, not decoration: `captured` requires
        # a FRESHLY WRITTEN file (age < 300 s), so a mock that answers `ready`
        # alone counts zero captures.
        lambda url: {"ready": url in captured, "age_sec": 1.0 if url in captured else None},
    )
    monkeypatch.setattr(
        "services.preview.warm._warm_vid_dead", lambda key: False
    )
    monkeypatch.setattr(
        "services.preview.prog_head.head_mode", lambda url, h=360: "progressive"
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )

    rows = warm_refresher.plan_youtube_rows(_channels(10))
    assert len(rows) == warm_refresher.PLAN_PER_PLATFORM == 8, len(rows)
    counts = warm_refresher.warm_youtube_rows(rows)

    assert counts["captured"] == 8 and len(captured) == 8, counts


def test_a_head_already_on_disk_is_not_re_queued(monkeypatch):
    """A row is skipped only when BOTH lanes are warm: head bytes AND the
    session snapshot the click attaches to.

    The head alone used to be the whole test, and the two expire on different
    clocks (head 24 h, snapshot carries a googlevideo signature). Measured
    2026-11-09 on youtube LSfGpKm0Fr4: head `ready`, `warm_session_available`
    False -> the gate's table said ready while every click paid the 556-676 ms
    session POST. Skipping on the head left that row un-warmed forever.
    """
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": True}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: True
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    assert counts["already"] == 3 and counts["queued"] == 0, counts


def test_a_head_without_its_session_is_re_queued(monkeypatch):
    """The negative arm: same ready head, no session snapshot -> RE-QUEUED.

    Without this arm the test above would pass on the old head-only predicate
    and the fix would be unproven.
    """
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": True}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    # `queued` IS the honest counter for exactly this row: the head is on disk
    # and only the resolve is outstanding, so the leg queues the snapshot.
    assert counts["queued"] == 3 and counts["already"] == 0, counts
    assert len(queued) == 3, queued


def test_a_video_its_chain_already_failed_is_counted_dead_not_queued(monkeypatch):
    """A row the warm would dead-skip must not be reported as `queued`.

    MEASURED 2026-11-09: a 96-row YouTube plan reported `queued 20` on every
    pass while `already` stayed at 76. Those 20 were videos yt-dlp itself calls
    "This video is unavailable" (`extract fail reason=all_fallbacks_exhausted`
    in tmp/vodrip-devall-api.log, then `_warm_vid_dead` for 6 h), so
    `kickoff_youtube_batch_warm` returned without doing anything and the
    counter lied. planned = already + dead + queued has to hold.
    """
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": False}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )
    monkeypatch.setattr(
        "services.preview.warm._warm_vid_dead", lambda key: True
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    assert counts["dead"] == 3, counts
    assert counts["queued"] == 0, counts
    assert queued == [], "a dead row must not be handed to the warm"
    assert counts["planned"] == counts["already"] + counts["dead"] + counts["queued"]


def test_the_same_row_is_queued_when_its_dead_mark_expired(monkeypatch):
    """Negative control: with no dead mark the row is CAPTURED, so the arm above
    is proving the dead check and not an unconditional skip.

    `captured`, not `queued`: the leg owns the capture now (see
    `test_an_open_platform_queues_the_newest_eight_per_channel`). The arm still
    proves what it was written to prove — the row is not `dead` — which is the
    whole difference from the arm above.
    """
    from services.preview import warm_refresher

    captured: list[str] = []

    def _capture(url, prefer_height=360, force=False):
        captured.append(url)
        return "warmed"

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _capture
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": url in captured, "age_sec": 1.0 if url in captured else None},
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    monkeypatch.setattr(
        "services.preview.prog_head.head_mode", lambda url, h=360: "progressive"
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    assert counts["captured"] == 3 and counts["dead"] == 0, counts


def test_a_video_with_no_progressive_tier_is_a_class_not_a_queue(monkeypatch):
    """A row whose resolve found NO muxed variant can never be head-warmed.

    MEASURED 2026-11-09 (`gaveta`): `KpkSfVkmZ7Y` resolved 8 formats, none muxed,
    so the warm logged `no muxed tier` and wrote nothing — the leg then re-queued the
    row on every pass and `/warm/status` kept reporting `ready=False`, which the gate
    read as a cold click. The verdict is now on disk (6 h TTL) and the leg counts it
    as a class: planned = already + dead + no_progressive + queued.
    """
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": False}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    # THE SEAM IS `head_mode`, NOT THE RAW VERDICT (2026-11-10). The plan stopped
    # reading `no_progressive_tier` directly because that veto outlived a head on
    # disk: 9 of the 13 verdicts on this box were disproved by their own muxed
    # file (receipt §180), and a row holding a usable head could still be skipped
    # as a class. `head_mode` is the same decision with the head ranked above the
    # verdict, so the arm asserts the same behaviour through the production call.
    monkeypatch.setattr(
        "services.preview.prog_head.head_mode", lambda url, h=360: "no_progressive"
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    assert counts["no_progressive"] == 3, counts
    assert counts["queued"] == 0 and queued == [], "an unwarmable row must not be queued"
    assert counts["planned"] == (
        counts["already"] + counts["dead"] + counts["no_progressive"] + counts["queued"]
    )


def test_the_same_row_is_queued_when_the_tier_verdict_is_absent(monkeypatch):
    """Negative control for the arm above: with no recorded verdict the row is captured."""
    from services.preview import warm_refresher

    queued: list[str] = []
    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: _accept(queued, url),
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": False}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: False
    )
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    monkeypatch.setattr(
        "services.preview.prog_head.head_mode", lambda url, h=360: "unknown"
    )

    captured: list[str] = []

    def _capture(url, prefer_height=360, force=False):
        captured.append(url)
        return "warmed"

    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _capture
    )
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status",
        lambda url: {"ready": url in captured, "age_sec": 1.0 if url in captured else None},
    )

    counts = warm_refresher.warm_youtube_rows(warm_refresher.plan_youtube_rows(_channels(3)))
    # NO recorded verdict -> the row is WARMED (the leg captures), never vetoed.
    # The negative arm of `test_an_unwarmable_row_is_not_queued`: the only
    # difference is `head_mode`, so a green here and a green there pins the veto.
    assert counts["no_progressive"] == 0, counts
    assert counts["captured"] == 3, counts


def _many_channels(n_channels: int, n_rows: int = 8):
    """One channel per name, each with `n_rows` YouTube rows, newest first."""
    return [
        {
            "displayName": f"chan{i:02d}",
            "vodVideos": [
                {
                    "platform": "YouTube",
                    # distinct video ids so the plan cannot be read as duplicates
                    "url": f"https://www.youtube.com/watch?v=vid{i:02d}n{n:02d}aa",
                    "title": f"ch{i} row {n}",
                    "created_at": f"2026-11-{1 + (n % 7):02d}T00:00:00Z",
                }
                for n in range(n_rows)
            ],
        }
        for i in range(n_channels)
    ]


def test_a_capped_youtube_plan_never_starves_a_whole_channel():
    """The cap must cost every channel its LOWEST ranks, never one channel all of them.

    Measured 2026-11-09 on this box: 14 saved channels carried YouTube rows and
    14 x 8 = 112 exceeded YOUTUBE_LEG_MAX_PER_PASS (96). The planner walked
    channel-major, so the cap filled with the first thirteen channels and
    `adolfz` was never planned at all -- not "not warm yet", never planned, for
    as long as the saved-channel order stayed put. The invariant this pins is
    the one a viewer relies on: with the cap below full coverage, the NEWEST
    row of every channel still gets a warm.
    """
    from services.preview import warm_refresher

    channels = _many_channels(14)
    cap = warm_refresher.YOUTUBE_LEG_MAX_PER_PASS
    rows = warm_refresher.plan_youtube_rows(
        channels, limit_per_channel=8, max_rows=cap
    )

    assert len(rows) == cap, f"the plan must fill the cap, got {len(rows)}"
    planned_channels = {r["channel"] for r in rows}
    missing = {c["displayName"] for c in channels} - planned_channels
    assert not missing, (
        f"{len(missing)} channel(s) got no warm at all inside the {cap}-row cap: "
        f"{sorted(missing)}"
    )
    # Rank-major: the first pass over the list covers every channel exactly once,
    # so the tail of the cap is the SECOND rank of some channels, never the
    # absence of others.
    head = [r["channel"] for r in rows[: len(channels)]]
    assert len(set(head)) == len(channels), (
        f"the first {len(channels)} planned rows must be one per channel, got {head}"
    )


def test_the_leg_cap_covers_the_newest_eight_of_every_channel():
    """A cap below full coverage is a rank nobody ever warms.

    MEASURED 2026-11-10 on this box's own settings: 14 saved channels carry
    YouTube rows, so the contract (newest 8 per channel) needs 112 rows while
    `YOUTUBE_LEG_MAX_PER_PASS` was 96. The warm status read row by row showed
    exactly the shortfall — `nicklink` 1/8, `gaveta` 6/8 — and the planner
    reproduced it (planned 1/8, 6/8). The leg was not broken; it was 16 rows
    short of its own contract.
    """
    from services.preview import warm_refresher

    channels = _many_channels(14)
    cap = warm_refresher.youtube_leg_row_cap(channels)

    assert cap == 14 * warm_refresher.PLAN_PER_PLATFORM, cap
    rows = warm_refresher.plan_youtube_rows(channels, max_rows=cap)
    assert len(rows) == 14 * 8, f"every rank of every channel must be planned, got {len(rows)}"
    per_channel = {}
    for row in rows:
        per_channel[row["channel"]] = per_channel.get(row["channel"], 0) + 1
    short = {c: n for c, n in per_channel.items() if n != 8}
    assert not short, f"channels planned fewer than 8 rows: {short}"


def test_the_leg_cap_is_bounded_for_a_pathological_settings_file():
    """A pass must finish: 200 channels cannot mean 1 600 planned rows."""
    from services.preview import warm_refresher

    cap = warm_refresher.youtube_leg_row_cap(_many_channels(200))
    assert cap == warm_refresher.YOUTUBE_LEG_HARD_MAX_PER_PASS, cap


def test_channels_without_youtube_rows_do_not_grow_the_cap():
    from services.preview import warm_refresher

    channels = _many_channels(3) + [
        {"displayName": "twitch_only", "vodVideos": [{"platform": "Twitch", "url": "https://www.twitch.tv/videos/1"}]}
    ]
    assert warm_refresher.youtube_leg_row_cap(channels) == warm_refresher.YOUTUBE_LEG_MAX_PER_PASS
