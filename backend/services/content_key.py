"""The ONE definition of "is this the same broadcast?" for the archive.

Every platform adapter and every chat sink needs the same key:
NFKD-strip diacritics -> lowercase -> collapse runs of [^0-9a-z] to '-' ->
trim -> '|' + UTC date (YYYY-MM-DD), title-only when no date is known,
'untitled' when the title has no alphanumerics left. `videos.canonical_key`,
`dedupe_decision` and the live watchdog all compare these strings, so two
adapters computing the key differently splits one broadcast into two archive
rows (or merges two).

It used to live in six places — `archive_kick`, `archive_twitch`,
`archive_ytdlp` (three helpers) and one per chat sink — each claiming to be an
"identical copy". Measured 2026-11-19 against the union implementation, they
were not:

| input | the copies | this module |
|---|---|---|
| `started_at` as epoch (`1750000000`) | kick/twitch drop the date entirely | `...|2025-06-15` |
| `started_at` as epoch **ms** | yt-dlp raises `OSError` | `...|2025-06-15` |
| `started_at` as `YYYYMMDD` | kick/twitch drop the date; only yt-dlp kept it | `...|2026-08-01` |
| naive `'2026-08-01 23:21:30'` | yt-dlp reads it as LOCAL time (`astimezone` on a naive value) | UTC, `...|2026-08-01` |
| `'...T22:30:00-03:00'` | kick/twitch take the written date (`08-01`) | the UTC date (`08-02`) |

None of those shapes is what the adapters send today (Twitch/Kick `created_at`
is ISO with `Z`/`+00:00`, yt-dlp's `upload_date` is `YYYYMMDD`), which is
exactly why the copies drifted unnoticed: the divergence is dormant until one
platform changes its field. All existing assert cases in the five callers pass
unchanged against this module.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

#: yt-dlp's `upload_date` shape: no separators.
_YMD_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def utc_date(started_at: Any) -> Optional[str]:
    """UTC YYYY-MM-DD from ISO (±offset, Z, naive=UTC), epoch s/ms, or YYYYMMDD."""
    if started_at is None or (isinstance(started_at, str) and not started_at.strip()):
        return None
    if isinstance(started_at, (int, float)):
        ts = float(started_at)
        if ts > 10_000_000_000:  # epoch ms
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    s = str(started_at).strip()
    m = _YMD_RE.match(s)
    if m:
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # A naive timestamp from a platform API is UTC, never the box's local
        # zone: `.astimezone()` on a naive value would read it as local and
        # shift the key by a day for every broadcast after 21:00 in UTC-3.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def norm_title(title: Optional[str]) -> str:
    """Diacritic-stripped lowercase slug; 'untitled' when nothing is left."""
    t = unicodedata.normalize("NFKD", title or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^0-9a-z]+", "-", t.lower()).strip("-")
    return t or "untitled"


def canonical_key(title: Optional[str], started_at: Any) -> str:
    """'<slug>|<UTC date>', or '<slug>' when no date is known."""
    day = utc_date(started_at)
    slug = norm_title(title)
    return f"{slug}|{day}" if day else slug


# Module self-check: the union of every caller's assert case, plus the shapes
# that used to diverge (see the table above).
def _selfcheck() -> None:
    assert canonical_key("Watchparty do Mundial!", "2026-08-01T22:30:00Z") == \
        "watchparty-do-mundial|2026-08-01"
    assert canonical_key("Último dia do Mundial!", "2026-08-01T22:30:00Z") == \
        "ultimo-dia-do-mundial|2026-08-01"
    assert canonical_key("ULTIMO DIA DO MUNDIAL!", "2026-08-01T22:30:00Z") == \
        "ultimo-dia-do-mundial|2026-08-01"
    assert canonical_key("  LOL CLASSICO  CHEGOU HJ !PIX ", "2026-07-30T23:21:30Z") == \
        "lol-classico-chegou-hj-pix|2026-07-30"
    assert canonical_key("  A--B!! C?  ", "2026-01-02T00:00:00+00:00") == "a-b-c|2026-01-02"
    assert canonical_key("A  B__C", 1750000000) == "a-b-c|2025-06-15"
    assert canonical_key("Stream!", 1750000000) == "stream|2025-06-15"
    assert canonical_key("Lofi hip hop radio", 1750000000) == "lofi-hip-hop-radio|2025-06-15"
    assert canonical_key("Title", 1750000000000) == "title|2025-06-15", "epoch ms must divide"
    assert canonical_key("Title", "20260801") == "title|2026-08-01", "yt-dlp upload_date shape"
    assert canonical_key("!!!", None) == "untitled"
    assert canonical_key("", "2026-08-01T00:00:00Z") == "untitled|2026-08-01"
    assert canonical_key("No Date Here", None) == "no-date-here"
    assert canonical_key("!!!", "2026-08-01") == "untitled|2026-08-01"
    assert canonical_key(None, "2026-08-01T00:00:00Z") == "untitled|2026-08-01"
    # Naive is UTC (never the box's local zone), and an offset is converted.
    assert canonical_key("Title", "2026-08-01 23:21:30") == "title|2026-08-01"
    assert canonical_key("Title", "2026-08-01T22:30:00-03:00") == "title|2026-08-02"
    assert canonical_key("Title", "2026-08-01T22:30:00+02:00") == "title|2026-08-01"
    assert utc_date("garbage") is None and utc_date(None) is None and utc_date("") is None


_selfcheck()
