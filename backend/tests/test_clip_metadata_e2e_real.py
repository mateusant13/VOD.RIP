"""Real-network e2e: a clip preview session must end up knowing its LENGTH.

Measured 2026-11-09 against this app: `POST /api/preview/session` answered
`duration_sec=0.0` for a real 37 s Twitch clip and for a real 7 s clip, while the
app's own `/api/channel/clips` row carried both durations — nothing on the preview
path ever asked the clip helpers, so the player's duration sync had nothing to hold.

The lookup is a network call (0.3-1 s), so it is NOT allowed on the create path (the
create is the click: measured 141-157 ms on this box). It fills the session in the
background and `GET /api/preview/session/{id}` — the route the client refetches once
the resolve lands — reports it from the next read on.

The first version of this fix wrote a `duration_sec` attribute on the session. Python
accepted it and the session held 37.0 s, while the response body still answered 0.0,
because the field the body reads is `vod_duration` (`session.py:3004`, `preview.py:360`).
That is why this arm asserts on the API body and not on an attribute.

Run directly (isolated process):
    python tests/test_clip_metadata_e2e_real.py
Under pytest (opt-in `real` marker — excluded by default addopts):
    python -m pytest tests/test_clip_metadata_e2e_real.py -m real -s
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

CLIP = "https://www.twitch.tv/gaules/clip/BigFaithfulHawkDoritosChip-b29zGLFkv4kYGiFG"
BUDGET_MS = 3000.0


def test_a_clip_session_learns_its_length_off_the_create_path() -> None:
    from fastapi.testclient import TestClient

    from app import app

    client = TestClient(app)
    started = time.monotonic()
    create = client.post("/api/preview/session", json={"url": CLIP, "crop_start": 0, "crop_end": 0}, timeout=10.0)
    create_ms = (time.monotonic() - started) * 1000.0
    assert create.status_code == 200, (create.status_code, create.text[:300])
    body = create.json()
    sid = body["session_id"]
    print(f"create {create_ms:.0f} ms  duration_sec={body.get('duration_sec')}")
    assert create_ms < BUDGET_MS, f"the create crossed the 3 s budget: {create_ms:.0f} ms"

    deadline = time.time() + 25.0
    seen = body
    while time.time() < deadline:
        snap = client.get(f"/api/preview/session/{sid}", timeout=10.0)
        assert snap.status_code == 200, (snap.status_code, snap.text[:200])
        seen = snap.json()
        if float(seen.get("duration_sec") or 0.0) > 0.5:
            break
        time.sleep(0.5)

    dur = float(seen.get("duration_sec") or 0.0)
    print(f"after fill: duration_sec={dur:.1f} s  kind={seen.get('kind')!r}")
    assert dur > 1.0, f"the clip length never landed (duration_sec={dur})"
    assert dur < 120.0, f"implausible clip length {dur}s"


if __name__ == "__main__":
    test_a_clip_session_learns_its_length_off_the_create_path()
    print("PASS")
