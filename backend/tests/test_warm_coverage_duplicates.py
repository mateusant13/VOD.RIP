"""The warm-coverage gate must run, and must use the planner's own dedupe rule.

`scripts/measure-warm-coverage.py:duplicates()` imported `same_warm_stream` from
`services.preview.warm_refresher`. That function was deleted in cb5ec115 when
per-platform rows stopped being collapsed (`warm_refresher.py:72-90`: a warm is
keyed by `(platform, id)`, so a Kick row is NEVER the twin of its Twitch
simulcast), and the script kept importing it - so the coverage gate raised
ImportError on every run and could never report a number.

These arms pin both halves: the import resolves, and a row is a duplicate only
when it names the SAME (platform, id) - the same video saved twice - never a
cross-platform twin.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
for p in (str(BACKEND), str(REPO / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

SCRIPT = REPO / "scripts" / "measure-warm-coverage.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("measure_warm_coverage", SCRIPT)
    assert spec is not None and spec.loader is not None, SCRIPT
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(platform: str, vid: str, age_h: int) -> dict:
    if platform == "Twitch":
        url = f"https://www.twitch.tv/videos/{vid}"
    else:
        url = f"https://kick.com/channel/videos/{vid}"
    return {
        "url": url,
        "platform": platform,
        "title": f"row {vid}",
        "duration": 3600,
        "publishedAt": f"2026-11-{28 - age_h // 24:02d}T{23 - age_h % 24:02d}:00:00Z",
    }


def _settings(rows):
    return {"saved_channels": [{"name": "c1", "vodVideos": rows}]}


def test_the_gate_imports_and_runs():
    mod = _load_script()
    assert mod.duplicates(_settings([_row("Twitch", "100", 0)]), []) == {}


def test_a_copy_of_the_same_video_is_the_only_duplicate():
    mod = _load_script()
    rows = [_row("Twitch", str(100 + i), i) for i in range(8)]
    # The same video saved twice, spelled differently and ranked last: the plan
    # keeps `_row(107)`, so the copy is the cold row this gate must explain.
    copy = dict(_row("Twitch", "107", 8))
    copy["url"] = "https://m.twitch.tv/videos/107?t=0"
    rows.append(copy)
    out = mod.duplicates(_settings(rows), [copy["url"]])
    assert out == {copy["url"]: "https://www.twitch.tv/videos/107"}, out


def test_a_kick_row_is_never_the_twin_of_its_twitch_simulcast():
    mod = _load_script()
    twitch = [_row("Twitch", str(200 + i), i) for i in range(8)]
    # Same numeric ids on Kick: the old collapsed rule would have matched these
    # against the Twitch rows; the (platform, id) rule must not.
    kick = [_row("Kick", str(200 + i), i) for i in range(9)]
    cold_kick = kick[-1]["url"]
    out = mod.duplicates(_settings(twitch + kick), [cold_kick])
    assert out == {}, f"a Kick row must never map to a Twitch twin: {out}"
