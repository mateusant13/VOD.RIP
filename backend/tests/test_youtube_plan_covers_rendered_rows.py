"""What the panel RENDERS is either warm or in the plan. Nothing else.

The contract is about rows a user can click, and the plan used to be built from
`settings.saved_channels[].vodVideos` while the panel renders the archive's
newest rows for the channel — two different sets with two different order keys.
MEASURED 2026-11-12 on this box (`scripts/preview-warm-cold-audit.py`, 30
channels x 8): 57 of 68 rendered YouTube rows were cold and 57 of 57 were
classified `not planned`; inside a single channel (necrosow) the 2 newest
rendered rows were warm and the 6 older ones had never been planned — a plan
that truncates to 8 rows of a DIFFERENT list cannot cover the 8 rows the panel
shows.

Two arms, both stated over a fixture where the numbers cannot hide:

  A. the archive holds 16 rows per channel and the plan walks 8: the rendered
     top-8 must be a SUBSET of the planned ids (before this fix the plan read
     the settings list and returned the other 8).
  B. a channel with no YouTube identity (no `youtubeSlug`, no YouTube rows in
     settings) can never be rendered, so its archive rows are NOT cold rows:
     they must come back as `not_warmable` with a named reason and must not be
     planned. Inventing a slug is not the fix.
"""

from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _vid(prefix: str, i: int) -> str:
    """An 11-character id: `_yt_id` (and YouTube itself) refuses anything else."""
    return f"{prefix}{i:02d}" + "x" * 8


def _archive_row(channel: str, vid: str, started_ms: float) -> dict:
    return {
        "channel": channel,
        "platform": "youtube",
        "vid": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": f"{channel} {vid}",
        "started_at": started_ms,
    }


def _archive(per_channel: int = 16) -> list:
    """Two renderable channels x 16 rows, newest first, plus one slug-less one."""
    base = 1_760_000_000_000.0
    rows = []
    for channel, prefix in (("cha", "a"), ("chb", "b"), ("noslug", "n")):
        for i in range(per_channel):
            rows.append(_archive_row(channel, _vid(prefix, i), base - i * 60_000.0))
    return rows


def _settings() -> list:
    """Settings carry the OLD 8 rows of each channel — a different list, same channel."""

    def chan(name: str, slug: str, vids) -> dict:
        return {
            "displayName": name,
            "youtubeSlug": slug,
            "vodVideos": [
                {
                    "platform": "YouTube",
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "title": vid,
                }
                for vid in vids
            ],
        }

    return [
        chan("cha", "cha", [_vid("a", i) for i in range(8, 16)]),
        chan("chb", "chb", [_vid("b", i) for i in range(8, 16)]),
        {"displayName": "noslug", "youtubeSlug": "", "vodVideos": []},
    ]


def _planned_and_rendered(monkeypatch, per_channel: int = 8):
    from services.preview import warm_refresher as W

    archive = _archive()
    monkeypatch.setattr(
        W, "_archive_youtube_rows", lambda: archive, raising=False
    )
    rendered = W.youtube_rendered_rows(_settings(), per_channel=per_channel)
    plan = W.plan_youtube_rows(
        _settings(), limit_per_channel=per_channel, max_rows=320
    )
    return rendered, plan


def test_every_rendered_row_is_planned(monkeypatch):
    """A. rendered top-8 per channel must be covered by the plan.

    The rendered set is stated HERE, from the fixture, so this arm fails on the
    INVARIANT (`rendered ⊆ planned`) against the old planner — the settings list
    it read returned exactly the other eight ids.
    """
    from services.preview import warm_refresher as W

    monkeypatch.setattr(
        W, "_archive_youtube_rows", lambda: _archive(), raising=False
    )
    rendered_ids = {_vid(c, i) for c in ("a", "b") for i in range(8)}
    plan = W.plan_youtube_rows(_settings(), limit_per_channel=8, max_rows=320)
    planned_ids = {r["vid"] for r in plan}

    assert rendered_ids <= planned_ids, (
        f"rendered_not_planned={sorted(rendered_ids - planned_ids)}"
    )


def test_a_channel_with_no_youtube_identity_is_not_warmable(monkeypatch):
    """B. no slug and no YouTube rows => its archive rows are not cold rows."""
    rendered, plan = _planned_and_rendered(monkeypatch)

    why = {row["vid"]: row["reason"] for row in rendered["not_warmable"]}
    assert why, "the slug-less channel's rows must be named, not dropped silently"
    assert set(why.values()) == {"no_youtube_identity"}, why
    assert {_vid("n", i) for i in range(16)} == set(why), why
    assert not ({_vid("n", i) for i in range(16)} & {r["vid"] for r in plan}), (
        "a row that can never be rendered must not spend a plan slot"
    )
