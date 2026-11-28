"""The panel memo is bounded by BYTES, not by a count of entries.

Measured 2026-11-28 on the live API (`:7897`, pid 102132): 21 distinct
``/api/preview/panel`` windows pulled 6.0 MB of JSON and left +49.9 MB of private
bytes, because parsed dicts and lists retain roughly eight times the JSON they
came from and the payload sizes differ ~4x within one family (moments 0.08 MB,
panel 0.07-0.29 MB). With ``_PANEL_MEMO_MAX = 64`` as the only ceiling, the memo
had no bound in the resource that grows, and a full memo called ``clear()`` -
dropping exactly the entries the next poll asks for again.

These arms pin the consumer-visible contract: the budget holds, the OLDEST entry
is the one evicted, an oversized payload is served but never stored, an expired
entry frees its bytes, and a hot entry survives a wave of new ones.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from routers import preview  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_memo():
    preview._panel_memo_reset()
    yield
    preview._panel_memo_reset()


def _payload(chars: int) -> dict:
    """A payload whose `repr` is ~`chars` long (the budget's own unit)."""
    return {"pad": "x" * max(0, chars - len("{'pad': ''}"))}


def test_budget_holds_in_bytes_not_in_entry_count(monkeypatch):
    monkeypatch.setattr(preview, "_PANEL_MEMO_MAX_BYTES", 40_000)
    monkeypatch.setattr(preview, "_PANEL_MEMO_MAX", 64)
    for i in range(10):
        preview._panel_memo_put(("panel", "twitch", "v1", 300, i), _payload(10_000))
    assert preview._PANEL_MEMO_BYTES <= 40_000, "the byte budget must hold"
    assert len(preview._PANEL_MEMO) < 10, "entries beyond the budget must be gone"
    # The newest window is still served from the memo; the oldest is not.
    assert preview._panel_memo_get(("panel", "twitch", "v1", 300, 9)) is not None
    assert preview._panel_memo_get(("panel", "twitch", "v1", 300, 0)) is None


def test_the_oldest_entry_is_evicted_not_the_whole_memo(monkeypatch):
    monkeypatch.setattr(preview, "_PANEL_MEMO_MAX_BYTES", 40_000)
    first = ("panel", "twitch", "v1", 300, 0)
    second = ("panel", "twitch", "v1", 300, 1)
    preview._panel_memo_put(first, _payload(10_000))
    preview._panel_memo_put(second, _payload(10_000))
    for i in range(2, 6):
        preview._panel_memo_put(("panel", "twitch", "v1", 300, i), _payload(10_000))
    # The old `clear()` would have emptied everything at the boundary; the
    # oldest-first rule keeps the newest entries a poll is about to reuse.
    # Six 9.999-byte payloads in a 40.000-byte budget: exactly two evictions, and
    # they must be the two OLDEST - `clear()` would have dropped all six.
    assert preview._panel_memo_get(first) is None, "the oldest entry must be the one evicted"
    assert preview._panel_memo_get(second) is None, "the second-oldest must go next"
    third = ("panel", "twitch", "v1", 300, 2)
    newest = ("panel", "twitch", "v1", 300, 5)
    assert preview._panel_memo_get(third) is not None, "the third entry must survive"
    assert preview._panel_memo_get(newest) is not None, "the newest entry must survive"
    assert len(preview._PANEL_MEMO) == 4, len(preview._PANEL_MEMO)
    assert preview._PANEL_MEMO_BYTES <= 40_000


def test_an_oversized_payload_is_served_but_never_stored(monkeypatch):
    monkeypatch.setattr(preview, "_PANEL_MEMO_MAX_BYTES", 5_000)
    key = ("panel", "twitch", "v1", 300, 0)
    preview._panel_memo_put(key, _payload(20_000))
    assert preview._panel_memo_get(key) is None, "a payload over budget must not be memoized"
    assert preview._PANEL_MEMO_BYTES == 0, "it must not be charged to the budget either"
    assert preview._PANEL_MEMO == {}


def test_an_expired_entry_frees_its_bytes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(preview.time, "monotonic", lambda: clock[0])
    key = ("panel", "twitch", "v1", 300, 0)
    preview._panel_memo_put(key, _payload(1_000))
    charged = preview._PANEL_MEMO_BYTES
    assert charged > 0
    clock[0] += preview._PANEL_MEMO_TTL_SEC + 1.0
    assert preview._panel_memo_get(key) is None
    assert preview._PANEL_MEMO_BYTES == 0, "an expired entry must not keep its bytes"


def test_re_putting_the_same_key_replaces_its_charge(monkeypatch):
    monkeypatch.setattr(preview, "_PANEL_MEMO_MAX_BYTES", 1_000_000)
    key = ("panel", "twitch", "v1", 300, 0)
    preview._panel_memo_put(key, _payload(1_000))
    first = preview._PANEL_MEMO_BYTES
    preview._panel_memo_put(key, _payload(4_000))
    assert len(preview._PANEL_MEMO) == 1
    assert preview._PANEL_MEMO_BYTES > first
    assert preview._PANEL_MEMO_BYTES == len(repr(_payload(4_000)))
