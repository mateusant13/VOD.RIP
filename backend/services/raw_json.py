"""Pre-serialized JSON responses for the archive-wide views.

WHY (measured 2026-11-28 on this box, real app process, TestClient, same data):
returning a `dict` from a FastAPI handler runs `jsonable_encoder` first — a
full recursive re-walk of every node, item by item, allocating a parallel
structure — and then the JSON renderer dumps THAT. For a body whose nodes are
already plain dicts/lists/strs the walk produces an identical structure, so it
is pure cost, and it is the dominant cost of the three biggest read routes:

    /api/archive/dedupe            396.1 -> 186.3 ms p50  (8 115 groups, 3.3 MB)
    /api/archive/video-index       ~1 064 ms of which ~840 ms was this walk*
    /api/settings/saved-channels   123.6 -> 27.2 ms of serialization (2.6 MB)

`*` video-index now aggregates in SQLite instead (90 ms), so it never reaches
this helper — it is listed to show the same defect's size there.

The bytes are identical, so the client contract does not move; the only
behaviour difference is that a non-JSON-serializable value raises here rather
than inside Starlette. A Route whose data is a Pydantic model or contains
Path/datetime objects must NOT use this — it depends on the encoder.

Kept out of ``utils.py`` on purpose: that module is FastAPI-free by its own
docstring.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.responses import Response


def raw_json(payload: Any, *, indent: int | None = None) -> Response:
    """A `Response` carrying `payload` already serialized.

    Compact separators match Starlette's own JSONResponse output, so a caller
    switching to this helper keeps a byte-for-byte identical body.
    """
    return Response(
        content=json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), indent=indent
        ),
        media_type="application/json",
    )
