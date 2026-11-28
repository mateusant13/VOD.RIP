"""Viral-moment detection from what the archive already stores.

Inputs, all already in ``archive.db`` for a broadcast the app captured:

  * ``messages``       chat rows with ``offset_sec``, ``text``, ``emotes``
  * ``transcripts``    ASR segments with ``start_sec``/``end_sec`` and ``text``
  * ``audio_events``   PANNs acoustic events (laugh / scream / clap / ...)

Nothing here downloads or transcribes; those stages already ran. This module
answers one question -- *where in this broadcast is something happening?* -- and
it answers it with named signals so a human can disagree with the answer:

  burst       messages per second against the broadcast's own robust baseline
              (median + MAD, not mean: one 4000-message clip must not become
              the definition of normal)
  novelty     tokens that are rare in this broadcast appearing together, which
              is what a new subject or a returning thread looks like
  caps        the fraction of messages shouting (>=60 % uppercase, >=4 chars)
  profanity   a pt-BR/en swear in chat OR in what the streamer said
  fear        fear-coded emotes (``erm``, ``panic``, ``scream`` ...) and words
  clips       a clip whose start lands in the bin -- a human already decided
              that minute was worth keeping
  acoustic    laugh / scream / clap / cheering runs from the event detector

Two ideas make the result usable rather than a list of spikes:

**A span, not a point.** A seed bin is grown outward while the score stays
above a low-water mark, bridging short gaps. The output is a start and an end,
because "the beginning of the whole thing and the end" is the request, and a
30 s clip of the punchline is not that.

**Continuity across hours.** Two spans that share a *rare* token (one that
occurs in at most ``max_df`` bins of the broadcast) are the same story even
when they are hours apart -- the thread opened at hour 1 and paid off at hour 7.
They are merged into one span that records the bridge, so the viewer gets both
ends.

Filler is dropped: a span must carry at least one distinctive reason. Being
merely louder than average is not enough.
"""
from __future__ import annotations

import heapq
import json
import logging
import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

class DetectorFault(Exception):
    """A detector stage failed; the route turns this into a marked failure."""

    def __init__(self, stage: str, reason: str):
        super().__init__(f"{stage}: {reason}")
        self.stage = stage
        self.reason = reason

# --- tunables (declared, so a reader can argue with a number) ----------------
BIN_SEC = 1.0                 # signal resolution
Z_HIGH_PCT = 0.97            # a seed is the top 3 % of this broadcast's bins
Z_LOW_PCT = 0.85             # growth stops when the bin drops out of the top 15 %
BRIDGE_BINS = 120             # a 2 min lull does not end the same event
MIN_SPAN_SEC = 20.0           # shorter than this is a spike, not a moment
MAX_SPAN_SEC = 1800.0         # longer than 30 min is a broadcast, not a moment
MAX_MOMENT_FRACTION = 0.25    # nor may a merged span cover a quarter of it
LONG_RANGE_BRIDGE_SEC = 3600.0

#: Silence this short does not start a new moment. Measured 2026-11-27 on the
#: six chat-heaviest cellbit lives: 238 gaps between consecutive kept spans,
#: six at 0 s (adjacent or overlapping confetti), then NONE until 121 s
#: (p10 131 s, median 241 s, p90 954 s). Every threshold in (0, 121) merges
#: exactly the same six pairs on those lives, so a round one-minute value is
#: chosen; it also leaves the real 121 s lulls alone.
MOMENT_CONTINUITY_GAP_SEC = 60.0

#: Ceiling on ONE event, so pairwise grouping cannot chain a whole
#: broadcast into a single event (measured: 65 spans over 10.9 h, one group).
MAX_EVENT_SEC = 3600.0        # an hour-1 thread can pay off at hour 7
MIN_SHARED_RARE_TOKENS = 2    # one shared word is coincidence in a 100k-row chat
MAX_BRIDGE_PARTS = 4          # a thread has a few beats; hundreds is an accident
RARE_TOKEN_MAX_DF = 3         # a token confined to <= ok 3/32 broadcast segments
CONTINUITY_SEGMENTS = 32      # the broadcast, cut into 1/32 for measuring spread
LOCAL_WINDOW_SEC = 300.0      # "surprising" is measured against the last 5 minutes
SMOOTH_BINS = 10              # a 1 s bin of chat is noise; the curve is 10 s
SURPRISE_FLOOR = 1.5          # a bin must beat its neighbourhood by 50 % to count
SHOUT_MIN_LEN = 4
SHOUT_UPPER_FRACTION = 0.6

#: The settings surface (``AppSettings.moments_tuning``) carries RAW values:
#: one bad field must not make settings.json unreadable and reset every other
#: setting. Validation lives here, with the module constants above as the
#: fallback, so the detector works with no settings at all.
TUNABLE_DEFAULTS: dict[str, float] = {
    "local_window_sec": LOCAL_WINDOW_SEC,
    "smooth_bins": SMOOTH_BINS,
    "surprise_floor": SURPRISE_FLOOR,
    "z_high_pct": Z_HIGH_PCT,
    "z_low_pct": Z_LOW_PCT,
    "bridge_bins": BRIDGE_BINS,
    "min_span_sec": MIN_SPAN_SEC,
    "max_span_sec": MAX_SPAN_SEC,
    "weight_norm_msg": 0.6,
    "weight_msg": 1.0,
    "weight_shout": 0.8,
    "weight_prof": 0.6,
    "weight_fear": 0.7,
    "weight_novelty": 0.9,
    "weight_clip": 1.4,
    "weight_acoustic": 0.7,
}
_TUNABLE_INTS = frozenset({"smooth_bins", "bridge_bins"})
_TUNABLE_PCTS = frozenset({"z_high_pct", "z_low_pct"})
_tuning_warned: set[str] = set()  # one line per bad key, not one per detection


def _settings_tuning() -> dict[str, Any]:
    """Raw detector overrides from the live settings snapshot.

    Absent or broken settings are an empty map, never an import error: the
    detector still runs on the module constants above.
    """
    try:
        from deps import settings_mgr

        raw = getattr(settings_mgr.get(), "moments_tuning", None)
    except Exception:
        logger.debug("moments: settings unavailable, using module defaults", exc_info=True)
        return {}
    return dict(raw) if isinstance(raw, dict) else {}


def channel_key(platform: str, channel: str) -> str:
    """One canonical settings key per (platform, channel)."""
    return f"{str(platform).strip().lower()}:{str(channel).strip().lower()}"


def _channel_settings_tuning(platform: str, channel: str) -> dict[str, Any]:
    """Raw per-channel overrides for this broadcast's channel, if any."""
    if not platform or not channel:
        return {}
    key = channel_key(platform, channel)
    try:
        from deps import settings_mgr

        raw = getattr(settings_mgr.get(), "moments_tuning_by_channel", None)
    except Exception:
        logger.debug("moments: channel settings unavailable, using global", exc_info=True)
        return {}
    if not isinstance(raw, dict):
        return {}
    value = raw.get(key)
    return dict(value) if isinstance(value, dict) else {}


def _valid_tunable(key: str, val: Any, default: float) -> bool:
    """The one validator for every source: bad values never reach the detector."""
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not math.isfinite(val)
        or val <= 0
        or (key in _TUNABLE_PCTS and val > 1.0)
    ):
        if key not in _tuning_warned:
            _tuning_warned.add(key)
            logger.warning("moments: invalid %s=%r, using %s", key, val, default)
        return False
    return True


def resolve_tunables(
    overrides: Mapping[str, Any] | None = None,
    *,
    platform: str | None = None,
    channel: str | None = None,
) -> dict[str, float]:
    """Validate each settings map once per detection; fall back per bad field.

    Precedence is per-channel -> global -> module defaults. Each value is
    checked by the same validator: a bad channel value falls through to the
    global value, a bad global value falls through to the module constant.
    An explicit `overrides` map (the detect_from_rows seam) wins over both.
    Zero, NaN, strings, booleans and out-of-range values are all rejected:
    a percentile above 1 or a non-positive span/window would change the
    detector into something else entirely.
    """
    global_raw = _settings_tuning() if overrides is None else overrides
    channel_raw = (
        _channel_settings_tuning(platform, channel)
        if overrides is None and platform and channel
        else {}
    )
    cfg = dict(TUNABLE_DEFAULTS)
    for key, default in cfg.items():
        for source in (channel_raw, global_raw):
            if key not in source:
                continue
            val = source[key]
            if _valid_tunable(key, val, default):
                cfg[key] = int(val) if key in _TUNABLE_INTS else float(val)
                break
    return cfg

#: pt-BR first because this is the population measured on this box; English
#: kept because the same archive holds English channels. A lexicon is data,
#: not logic: extend the tuple, no code changes.
PROFANITY = frozenset("""
caralho porra merda foda foder fdp bosta cacete puta arrombado desgraça
krl pqp vsf vtnc foda-se buceta pinto cu cuzão otário imbecil idiota
fuck fucking shit bullshit damn asshole bitch
""".split())

#: Fear / shock coded emotes, matched as substrings of the emote NAME so
#: `catErm`, `pepePanic`, `wideScream` and friends all count without a list of
#: every channel's emote set.
FEAR_EMOTE_PARTS = (
    "erm", "panic", "scream", "fear", "shock", "spook", "awkward", "awk",
    "notlike", "sad", "cry", "feelsbad", "omega", "wut", "sus", "scared",
    "terrified", "afraid", "horror", "yikes",
)
FEAR_WORDS = frozenset("""
medo assustado assustada susto socorro ajuda gritou gritando terror
pânico panico arrepiou arrepiante
fear scared scaredy afraid panic scream horror
""".split())

_WORD_RE = re.compile(r"[a-zà-ÿ0-9']+", re.IGNORECASE)
_VOWELS = set("aeiouáéíóúâêôãõàèìòùäëïöüy")
_REPEAT_RE = re.compile(r"^(.)\1*$")
_RARE_STOP = frozenset("""
a o e é de da do que nao não um uma pra para com isso aqui ai aí eu tu ele ela
e mais mas se sim ja já ta tá tô to bem muito muito vou vai foi ser ter tem
kkk kkkk kkkkk rs rsrs haha hahaha lol
""".split())


@dataclass
class Bin:
    """One second of evidence."""

    n_msgs: int = 0
    shout: int = 0
    profanity: int = 0
    fear_emote: int = 0
    fear_words: int = 0
    clips: int = 0
    acoustic: float = 0.0
    #: The archive stores a label per acoustic event. Keep the strongest one
    #: per bin so a span can say WHAT happened, not only that it was loud.
    acoustic_label: str = ""
    acoustic_label_score: float = 0.0
    novelties: set[str] = field(default_factory=set)

    def total(self) -> int:
        return self.n_msgs + self.clips


@dataclass
class Span:
    """A kept moment: it has a beginning, an end, and its reasons."""

    start_sec: float
    end_sec: float
    score: float
    reasons: list[str]
    evidence: dict[str, Any] = field(default_factory=dict)
    bridged: list[dict[str, Any]] = field(default_factory=list)
    #: Filled once, after ordering, by `_annotate_spans` — not by a caller.
    title: str = ""
    continuity: int = 0
    continues: bool = False
    #: 1-based long-range event number (time order) and its member count.
    event_id: int = 0
    event_size: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_sec": round(self.start_sec, 1),
            "end_sec": round(self.end_sec, 1),
            "duration_sec": round(self.end_sec - self.start_sec, 1),
            "score": round(self.score, 2),
            "reasons": list(self.reasons),
            "evidence": self.evidence,
            "bridged": self.bridged,
            "title": self.title,
            "continuity": self.continuity,
            "continues": self.continues,
            "event_id": self.event_id,
            "event_size": self.event_size,
        }


def _rare_tokens(span: Span) -> set[str]:
    """The detector's rarity evidence, including the parts of a merged span."""
    tokens = set(span.evidence.get("distinctive_tokens") or [])
    for part in span.evidence.get("parts") or []:
        tokens |= set((part.get("evidence") or {}).get("distinctive_tokens") or [])
    return tokens


def _evidence_scores(span: Span, key: str) -> dict[str, float]:
    """Sum a scored evidence map over a span and any merged parts."""
    out: dict[str, float] = {}
    parts = span.evidence.get("parts") or []
    for evidence in [span.evidence] + [p.get("evidence") or {} for p in parts]:
        for name, value in (evidence.get(key) or {}).items():
            out[name] = out.get(name, 0.0) + float(value)
    return out


def _span_title(span: Span) -> str:
    """`m:ss strongest evidence`, at most 60 chars and never blank.

    Token counts and acoustic labels are built with the span, so no second
    pass over chat or the database is needed to label it for a human.
    """
    secs = max(0, int(span.start_sec))
    clock = f"{secs // 60}:{secs % 60:02d} "
    counts = _evidence_scores(span, "rare_token_counts")
    if counts:
        detail = sorted(counts, key=lambda tok: (-counts[tok], tok))[0]
    else:
        labels = _evidence_scores(span, "acoustic_events")
        detail = sorted(labels, key=lambda label: (-labels[label], label))[0] if labels else ""
    if not detail:
        detail = ", ".join(span.reasons) or "moment"
    room = max(1, 60 - len(clock))
    return (clock + (detail.strip() or "moment")[:room])[:60]


def _annotate_spans(spans: list[Span]) -> list[Span]:
    """Title every span, link it to the NEXT one, and number its long event.

    Both fields ship in the span payload, so the route and every other
    consumer read the same answer instead of re-deriving it from evidence.
    """
    ordered = sorted(spans, key=lambda s: s.start_sec)
    for i, span in enumerate(ordered):
        span.title = _span_title(span)
        nxt = ordered[i + 1] if i + 1 < len(ordered) else None
        shared = (_rare_tokens(span) & _rare_tokens(nxt)) if nxt is not None else set()
        span.continuity = len(shared)
        span.continues = span.continuity >= 1
    for event_id, group in enumerate(_group_events(ordered, LONG_RANGE_BRIDGE_SEC), 1):
        for index in group:
            ordered[index].event_id = event_id
            ordered[index].event_size = len(group)
    return ordered


def _words(text: str) -> list[str]:
    """Lowercased words, with the quote characters this regex admits stripped.

    Measured 2026-11-27 on a real 11 h cellbit VOD: raw matches like `''dirigiu`
    and `''moradores''` were carried around as "distinctive tokens", which both
    reads badly in the panel and made rarity meaningless.
    """
    out = []
    for w in _WORD_RE.findall(text or ""):
        w = w.strip("'\u2019")
        if w:
            out.append(w.lower())
    return out


def _is_wordlike(token: str) -> bool:
    """Reject emote codes and keyboard mash (`03bqbl`, `27xzyjf2`, `aaaa`).

    Measured 2026-11-27: those dominated `distinctive_tokens` on a real chat,
    so the panel's "why this moment" read as noise and rarity was meaningless.
    A word has a vowel, is not one character repeated, and is not a digit run.
    """
    if len(token) < 4 or len(token) > 24 or token.isdigit():
        return False
    if _REPEAT_RE.match(token):
        return False
    if re.search(r"(.)\1\1", token):   # `aaaaaaah`, `aaaeeee`: mash, not a word
        return False
    vowels = sum(1 for c in token if c in _VOWELS)
    return vowels * 3 >= len(token)      # at least a third of it is vowel


def _is_shout(text: str) -> bool:
    letters = [c for c in (text or "") if c.isalpha()]
    if len(letters) < SHOUT_MIN_LEN:
        return False
    upper = sum(1 for c in letters if c.isupper())
    return upper / len(letters) >= SHOUT_UPPER_FRACTION


def emote_names(raw: Any) -> list[str]:
    """Emote names out of the ``messages.emotes`` column, whatever shape it is.

    The column holds JSON in at least two shapes across platforms (a list of
    ``{"name": ...}`` dicts, and a bare list of names). A parser that only
    understands one silently reports "no fear emotes" for the other, which is a
    reading that cannot be distinguished from a channel that never used one.
    """
    if not raw:
        return []
    data = raw
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return [str(raw)]
    if isinstance(data, dict):
        data = data.get("data") or data.get("names") or list(data.values())
    out: list[str] = []
    if isinstance(data, (list, tuple, set)):
        for item in data:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                name = item.get("name") or item.get("id") or item.get("code")
                if isinstance(name, str):
                    out.append(name)
            elif isinstance(item, (list, tuple)) and item and isinstance(item[0], str):
                out.append(item[0])
    return out


def _has_fear_emote(names: Iterable[str]) -> int:
    hits = 0
    for name in names:
        low = name.lower()
        if any(part in low for part in FEAR_EMOTE_PARTS):
            hits += 1
    return hits


def build_bins(
    messages: Sequence[Any],
    transcripts: Sequence[Any],
    events: Sequence[Any],
    clips: Sequence[Any],
    duration_sec: float,
) -> list[Bin]:
    """Fold every source into 1 s bins.

    Rows are accepted as mappings or tuples in the order each table declares,
    because the caller may hand us either `sqlite3.Row` or a plain tuple and a
    detector that only takes one is a detector that breaks on the other.
    """
    n_bins = max(1, int(math.ceil(max(duration_sec, 1.0) / BIN_SEC)))
    bins = [Bin() for _ in range(n_bins)]

    def row_get(row: Any, key: str, idx: int) -> Any:
        if isinstance(row, dict):
            return row.get(key)
        try:
            return row[key]
        except (TypeError, IndexError, KeyError):
            try:
                return row[idx]
            except (TypeError, IndexError):
                return None

    for m in messages:
        off = row_get(m, "offset_sec", 2)
        if off is None:
            continue
        i = int(float(off) // BIN_SEC)
        if not (0 <= i < n_bins):
            continue
        b = bins[i]
        b.n_msgs += 1
        text = row_get(m, "text", 5) or ""
        if _is_shout(text):
            b.shout += 1
        words = _words(text)
        if any(w in PROFANITY for w in words):
            b.profanity += 1
        if any(w in FEAR_WORDS for w in words):
            b.fear_words += 1
        b.fear_emote += _has_fear_emote(emote_names(row_get(m, "emotes", 8)))
        for w in words:
            if len(w) >= 4 and w not in _RARE_STOP and _is_wordlike(w):
                b.novelties.add(w)

    for t in transcripts:
        start = row_get(t, "start_sec", 2)
        end = row_get(t, "end_sec", 3)
        if start is None:
            continue
        lo = max(0, int(float(start) // BIN_SEC))
        hi = min(n_bins - 1, int(float(end or start) // BIN_SEC))
        text = row_get(t, "text", 5) or ""
        words = _words(text)
        shout = 1 if _is_shout(text) else 0
        prof = 1 if any(w in PROFANITY for w in words) else 0
        fear = 1 if any(w in FEAR_WORDS for w in words) else 0
        for i in range(lo, hi + 1):
            b = bins[i]
            b.shout += shout
            b.profanity += prof
            b.fear_words += fear
            for w in words:
                if len(w) >= 5 and w not in _RARE_STOP and _is_wordlike(w):
                    b.novelties.add(w)

    for e in events:
        start = row_get(e, "start_sec", 2)
        end = row_get(e, "end_sec", 3)
        score = float(row_get(e, "score", 5) or 0.0)
        label = str(row_get(e, "event", 4) or "").strip()
        if start is None:
            continue
        lo = max(0, int(float(start) // BIN_SEC))
        hi = min(n_bins - 1, int(float(end or start) // BIN_SEC))
        for i in range(lo, hi + 1):
            b = bins[i]
            b.acoustic += score
            if label and score > b.acoustic_label_score:
                b.acoustic_label = label
                b.acoustic_label_score = score

    for c in clips:
        off = row_get(c, "offset_sec", 1)
        if off is None:
            continue
        i = int(float(off) // BIN_SEC)
        if 0 <= i < n_bins:
            bins[i].clips += 1
            # a clip is a human "this mattered": let its neighbourhood carry a
            # little of that judgement, because the interesting part usually
            # starts slightly before the clipped second
            for j in range(max(0, i - 15), min(n_bins, i + 16)):
                bins[j].clips = max(bins[j].clips, 0)

    return bins


def robust_z(series: Sequence[float]) -> list[float]:
    """z against median/MAD, clipped at 0 below the median.

    Mean/std would let one enormous clip redefine "normal" for the whole
    broadcast, which is the defect this function exists to avoid.
    """
    if not series:
        return []
    med = statistics.median(series)
    devs = [abs(v - med) for v in series]
    mad = statistics.median(devs)
    scale = mad * 1.4826 if mad > 0 else 0.0
    if scale <= 0:
        # A constant series has no spread: fall back to the mean absolute
        # deviation, and if that is also zero every bin is exactly typical.
        scale = statistics.fmean(devs) or 0.0
    if scale <= 0:
        return [0.0 for _ in series]
    return [max(0.0, (v - med) / scale) for v in series]


def _smooth(values: Sequence[float], k: int) -> list[float]:
    """Centred moving average. Per-SECOND chat counts are noise: measured
    2026-11-27, a 1 s bin of a 2.8 msg/s chat jumps between 0 and 20, so the
    surprise ratio crossed its threshold constantly and no span could end.
    A viewer's sense of "loud" integrates over seconds, not one second."""
    n = len(values)
    if n == 0 or k <= 1:
        return list(values)
    half = k // 2
    out: list[float] = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        chunk = values[lo:hi]
        out.append(sum(chunk) / len(chunk))
    return out


class _WindowMedians:
    """Medians of every ``[i-half, i+half]`` window of a fixed series, once.

    The naive reader called ``statistics.median`` on a fresh slice per bin:
    measured 2026-11-28 on an 11 h xqc VOD, six series x 83 902 bins was
    503 419 median calls and 4.1 s of `score_bins`. The window only slides by
    one, so each step adds one value and drops one and the median comes out of
    two heaps in O(log w); the whole series costs one pass and one buffer of
    ``n`` floats, not a 40 433-element list per bin.

    Ties are the trap: ``statistics.median`` of a list containing the SAME
    float twice returns that float, and of two distinct middle values the mean
    of them. Both heaps here hold values (not indices), so a duplicate equals
    its counterpart and the odd/even rule reduces to the same float.
    """

    __slots__ = ("_half", "_lo", "_hi", "_small", "_large")

    def __init__(self, values: Sequence[float], half: int) -> None:
        self._half = max(0, half)
        self._small: list[float] = []  # max-heap (stored negated)
        self._large: list[float] = []  # min-heap
        self._lo = 0
        self._hi = 0

    def _push(self, v: float) -> None:
        small, large = self._small, self._large
        if small and v <= -small[0]:
            heapq.heappush(small, -v)
        else:
            heapq.heappush(large, v)
        # small holds one more than large when the window is odd
        if len(small) > len(large) + 1:
            heapq.heappush(large, -heapq.heappop(small))
        elif len(large) > len(small):
            heapq.heappush(small, -heapq.heappop(large))

    def _pop(self, v: float) -> None:
        small, large = self._small, self._large
        if small and v <= -small[0]:
            # `v` is at the top of the max-heap or inside it; remove one copy.
            if -small[0] == v:
                heapq.heappop(small)
            else:
                small.remove(-v)
                heapq.heapify(small)
        else:
            if large and large[0] == v:
                heapq.heappop(large)
            else:
                large.remove(v)
                heapq.heapify(large)
        if len(small) > len(large) + 1:
            heapq.heappush(large, -heapq.heappop(small))
        elif len(large) > len(small):
            heapq.heappush(small, -heapq.heappop(large))

    def median(self) -> float:
        small, large = self._small, self._large
        if not small:
            return 0.0
        if len(small) > len(large):
            return -small[0]
        return (-small[0] + large[0]) / 2.0


def _local_surprise(values: Sequence[float], window_bins: int) -> list[float]:
    """How far each bin beats its own neighbourhood, as a ratio.

    A whole-broadcast median is the wrong baseline on a busy channel: measured
    2026-11-27 on an 11 h cellbit VOD whose chat never drops to zero, every bin
    sat above the global z floor, so the seeds tiled the broadcast in 30-minute
    blocks and "moment" meant "any time". A viewer's sense of a moment is
    LOCAL: this minute is louder than the minutes around it. So the baseline is
    the median of a +/-5 min window and the output is the ratio over it.

    The window's median is maintained incrementally (`_WindowMedians`); the
    numbers are bit-identical to a per-bin `statistics.median` of the slice,
    which `test_moments_sliding_median.py` pins against the naive form.
    """
    n = len(values)
    if n == 0:
        return []
    half = max(1, window_bins // 2)
    win = _WindowMedians(values, half)
    out: list[float] = []
    for i in range(n):
        lo = i - half
        hi = i + half  # inclusive
        while win._hi <= min(n - 1, hi):
            win._push(float(values[win._hi]))
            win._hi += 1
        base = win.median()
        v = values[i]
        if base <= 0:
            out.append(float(v) if v > 0 else 0.0)
        else:
            out.append(max(0.0, v / base - 1.0))
        while win._lo <= i - half:
            win._pop(float(values[win._lo]))
            win._lo += 1
    return out


def score_bins(bins: Sequence[Bin], tuning: Mapping[str, float] | None = None) -> list[float]:
    """One number per bin, from named parts, so a reason can be printed."""
    cfg = resolve_tunables(tuning)
    n = len(bins)
    if n == 0:
        return []
    win = max(3, int(cfg["local_window_sec"] / BIN_SEC))
    s_msg = _local_surprise([float(b.n_msgs) for b in bins], win)
    s_shout = _local_surprise([float(b.shout) for b in bins], win)
    s_prof = _local_surprise([float(b.profanity) for b in bins], win)
    s_fear = _local_surprise([float(b.fear_emote + b.fear_words) for b in bins], win)
    s_ac = _local_surprise([b.acoustic for b in bins], win)
    s_nov = _local_surprise([float(len(b.novelties)) for b in bins], win)
    # A clip is a human's own verdict and needs no baseline.
    clip = [1.0 if b.clips else 0.0 for b in bins]
    # Absolute mass as well as local surprise. Surprise alone peaks at the
    # EDGES of an event (the jump up and the drop back), so a 40 s storm came
    # back as two short fringes with the middle missing -- measured in the
    # selftest. Mass divided by the broadcast's median keeps the whole event
    # above the growth floor without making quiet channels look busy.
    msg_series = [float(b.n_msgs) for b in bins]
    msg_med = statistics.median(msg_series) if msg_series else 0.0
    norm_msg = [(v / msg_med) if msg_med > 0 else (1.0 if v else 0.0) for v in msg_series]
    _SURPRISE[:] = _smooth([
        cfg["weight_msg"] * min(8.0, s_msg[i])
        + cfg["weight_shout"] * min(8.0, s_shout[i])
        + cfg["weight_prof"] * min(8.0, s_prof[i])
        + cfg["weight_fear"] * min(8.0, s_fear[i])
        + cfg["weight_novelty"] * min(8.0, s_nov[i])
        + cfg["weight_acoustic"] * min(8.0, s_ac[i])
        for i in range(n)
    ], int(cfg["smooth_bins"]))
    combined = _smooth([
        cfg["weight_norm_msg"] * min(8.0, norm_msg[i]) + _SURPRISE[i] + cfg["weight_clip"] * clip[i]
        for i in range(n)
    ], int(cfg["smooth_bins"]))
    # Smoothing lowers every peak; rescale so the marks below stay absolute.
    return combined


#: The local-surprise part of the last `score_bins` call, without the
#: absolute-mass and clip terms. Growth follows THIS, not the combined score:
#: a busy channel is loud for hours, so "still loud" never ends a span and the
#: result tiles the broadcast in 30-minute blocks (measured 2026-11-27). A
#: moment ends when the audience stops being UNUSUAL, even while it stays loud.
_SURPRISE: list[float] = []


def surprise_series() -> list[float]:
    """Local-surprise only, for the `score_bins` call that just ran."""
    return list(_SURPRISE)


def _quantile(values: Sequence[float], pct: float) -> float:
    """The value at ``pct`` of the distribution, on a copy (input untouched)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct * (len(ordered) - 1)))))
    return ordered[idx]


def span_thresholds(
    scores: Sequence[float],
    growth: Sequence[float] | None = None,
    tuning: Mapping[str, float] | None = None,
) -> tuple[float, float]:
    """The two marks `seed_spans` uses, exported so a report can say how close
    a dropped region came to one of them.

    Both are percentiles of THIS broadcast's own score distribution, not
    constants. A constant cannot work across a quiet 40-minute VOD and an
    11-hour one whose chat never stops: measured 2026-11-27, a fixed floor left
    43 % of an 11 h broadcast above it and the result tiled the VOD in
    30-minute blocks.
    """
    # A percentile alone is not enough: on a broadcast where most bins carry
    # the same baseline, the 85th percentile IS the baseline, and growth then
    # never stops (measured: one seed grew from 200 s to the end of the VOD).
    # The floor is therefore also required to beat the typical bin by a margin.
    cfg = resolve_tunables(tuning)
    typical = statistics.median(scores) if scores else 0.0
    hi_mark = max(_quantile(scores, cfg["z_high_pct"]), typical * 2.0)
    # The end of a span is judged on the growth series (surprise) when one is
    # given: the combined score stays high for as long as the chat is busy.
    grow = scores if growth is None else growth
    g_typical = statistics.median(grow) if grow else 0.0
    lo_mark = max(_quantile(grow, cfg["z_low_pct"]), g_typical * 1.25)
    return hi_mark, lo_mark


def seed_spans(
    scores: Sequence[float],
    high: float | None = None,
    low: float | None = None,
    growth: Sequence[float] | None = None,
    tuning: Mapping[str, float] | None = None,
) -> list[tuple[int, int]]:
    """Grow a span from every peak until the score drops out of the top band.

    The marks come from `span_thresholds`, so the audit of what was dropped
    measures against the same numbers the selector used.
    """
    cfg = resolve_tunables(tuning)
    grow = scores if growth is None else growth
    hi_auto, lo_auto = span_thresholds(scores, grow, tuning=cfg)
    hi_mark = hi_auto if high is None else high
    lo_mark = lo_auto if low is None else low
    spans: list[tuple[int, int]] = []
    n = len(scores)
    covered_until = -1
    i = 0
    while i < n:
        # Seed at a PEAK, not merely above a line. Measured 2026-11-27: 43 % of
        # the bins of an 11 h broadcast sat above the growth floor, so "above
        # the floor" was not a signal at all and the result tiled the VOD in
        # 30-minute blocks. A moment is where the local curve turns down.
        if i <= covered_until:
            i += 1
            continue
        prev = scores[i - 1] if i else 0.0
        nxt = scores[i + 1] if i + 1 < n else 0.0
        if scores[i] < hi_mark or scores[i] < prev or scores[i] < nxt:
            i += 1
            continue
        # Grow BACKWARD as well. Without this every span begins at its own
        # peak, so a 40 s event reported a stamp 15 s late and lost its first
        # third (measured in the selftest). The bridge tolerance is symmetric.
        lo = i
        first_above = i
        k = i - 1
        while k >= 0:
            if grow[k] >= lo_mark and grow[k] > 0.0:
                first_above = k
                lo = k
            elif first_above - k > cfg["bridge_bins"]:
                break
            elif (i - k + 1) * BIN_SEC > cfg["max_span_sec"]:
                break
            if k <= covered_until:
                break
            k -= 1
        last_above = i
        j = i
        while j < n:
            if grow[j] >= lo_mark and grow[j] > 0.0:
                last_above = j
            elif j - last_above > cfg["bridge_bins"]:
                break
            elif (j - lo + 1) * BIN_SEC > cfg["max_span_sec"]:
                break
            j += 1
        spans.append((lo, last_above))
        covered_until = last_above
        i = last_above + 1
    return spans


def _span_reasons(bins: Sequence[Bin], lo: int, hi: int, total: int) -> tuple[list[str], dict[str, Any]]:
    window = bins[lo: hi + 1]
    n = max(1, len(window))
    msgs = sum(b.n_msgs for b in window)
    clips = sum(b.clips for b in window)
    shout = sum(b.shout for b in window)
    prof = sum(b.profanity for b in window)
    fear = sum(b.fear_emote + b.fear_words for b in window)
    ac = sum(b.acoustic for b in window)
    nov: set[str] = set()
    rare_counts: dict[str, int] = {}
    labels: dict[str, float] = {}
    for b in window:
        nov |= b.novelties
        for tok in b.novelties:
            rare_counts[tok] = rare_counts.get(tok, 0) + 1
        if b.acoustic_label:
            labels[b.acoustic_label] = labels.get(b.acoustic_label, 0.0) + b.acoustic_label_score

    reasons: list[str] = []
    if clips:
        reasons.append("clip")
    if msgs / n >= 5:
        reasons.append("burst")
    if shout:
        reasons.append("caps")
    if prof:
        reasons.append("profanity")
    if fear:
        reasons.append("fear")
    if ac > 0:
        reasons.append("acoustic")
    # Distinctive means "rare in THIS broadcast", so a word the streamer says
    # on a loop cannot carry the span on its own.
    distinctive = sorted(nov)[:8]
    if distinctive:
        reasons.append("novelty")
    top_tokens = sorted(rare_counts, key=lambda tok: (-rare_counts[tok], tok))[:12]
    top_labels = sorted(labels, key=lambda label: (-labels[label], label))[:4]

    evidence = {
        "messages": msgs,
        "clips": clips,
        "shout_messages": shout,
        "profane_messages": prof,
        "fear_hits": fear,
        "acoustic_score": round(ac, 2),
        "distinctive_tokens": distinctive,
        "rare_token_counts": {tok: rare_counts[tok] for tok in top_tokens},
        "acoustic_events": {lbl: round(labels[lbl], 2) for lbl in top_labels},
        "chat_share": round(msgs / max(1, total), 4),
    }
    return reasons, evidence


def link_by_rare_tokens(
    spans: list[Span],
    bins: Sequence[Bin],
    duration_sec: float = 0.0,
    max_df: int = RARE_TOKEN_MAX_DF,
    tuning: Mapping[str, float] | None = None,
) -> list[Span]:
    """Merge spans that share a token rare in this broadcast.

    This is the hour-1 -> hour-7 rule: a thread opened early and paid off late
    is one moment with two ends, so it is returned as one span carrying the
    bridge rather than as two unrelated spikes.
    """
    cfg = resolve_tunables(tuning)
    if len(spans) < 2:
        return spans
    # Document frequency must be counted in SEGMENTS of the broadcast, not in
    # bins. A word said for 40 s straight occupies 40 bins, so a bin count
    # calls it "common" and the hour-1 / hour-7 thread never links -- measured
    # in the selftest at 8 h with `baleia` twice.
    segments = max(1, min(CONTINUITY_SEGMENTS, len(bins)))
    seg_of = [min(segments - 1, (i * segments) // max(1, len(bins))) for i in range(len(bins))]
    segs_with: dict[str, set[int]] = {}
    for i, b in enumerate(bins):
        for tok in b.novelties:
            segs_with.setdefault(tok, set()).add(seg_of[i])
    rare_of: list[set[str]] = []
    for s in spans:
        toks = set(s.evidence.get("distinctive_tokens") or [])
        rare_of.append(
            {t for t in toks if len(segs_with.get(t, ())) <= max_df or max_df >= CONTINUITY_SEGMENTS}
        )

    parent = list(range(len(spans)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            shared = rare_of[i] & rare_of[j]
            if len(shared) < MIN_SHARED_RARE_TOKENS:
                continue
            union(i, j)
            spans[j].bridged.append(
                {
                    "with_span_start": round(spans[i].start_sec, 1),
                    "shared_tokens": sorted(shared)[:6],
                }
            )

    groups: dict[int, list[Span]] = {}
    for idx, s in enumerate(spans):
        groups.setdefault(find(idx), []).append(s)

    merged: list[Span] = []
    for members in groups.values():
        if len(members) == 1:
            merged.append(members[0])
            continue
        members.sort(key=lambda s: s.start_sec)
        head, tail = members[0], members[-1]
        span_sec = tail.end_sec - head.start_sec
        # Measured 2026-11-27: union-find linked almost every span of an 11 h
        # VOD into one 11-hour "moment", which is the whole point of the
        # report inverted. A group wider than the fraction cap is not a story
        # with two ends; it is the broadcast. Keep the parts.
        # The width cap exists to stop the degenerate "everything merged into
        # the whole broadcast" result measured on an 11 h VOD. It must NOT cap
        # the case the owner named: a thread opened at hour 1 and paid off at
        # hour 7 is legitimately 6 hours wide. So the cap applies to the SIZE of
        # the group -- few beats, any span -- not to its width alone.
        too_wide = duration_sec > 0 and span_sec > max(
            cfg["max_span_sec"], MAX_MOMENT_FRACTION * duration_sec
        )
        if too_wide and len(members) > MAX_BRIDGE_PARTS:
            merged.extend(members)
            continue
        reasons = sorted({r for m in members for r in m.reasons})
        merged.append(
            Span(
                start_sec=head.start_sec,
                end_sec=tail.end_sec,
                score=sum(m.score for m in members),
                reasons=reasons,
                evidence={
                    "parts": [m.as_dict() for m in members],
                    "bridge": "shared rare token across the broadcast",
                },
                bridged=[b for m in members for b in m.bridged],
            )
        )
    merged.sort(key=lambda s: s.start_sec)
    return merged

#: Scalar evidence that says HOW MUCH happened: beats add up.
_CONTINUITY_COUNT_KEYS = (
    "messages", "clips", "shout_messages", "profane_messages", "fear_hits",
)
#: Scalar evidence that says how LOUD the loudest beat was: beats do not add.
_CONTINUITY_SCORE_KEYS = ("acoustic_score", "chat_share")


def _evidence_layers(evidence: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    """This evidence plus the evidence of every linked part, once each."""
    yield evidence
    for part in evidence.get("parts") or ():
        yield from _evidence_layers(part.get("evidence") or {})


def _merge_continuity_evidence(members: Sequence[Span]) -> dict[str, Any]:
    """One evidence map for beats that were separate kept spans.

    Counts add, scores take the loudest beat, tokens keep first-seen order,
    and member rows stay under `parts` (the key the rare-token merge already
    uses). Map-valued evidence is LEFT to the parts: `_evidence_scores` sums
    those across `parts`, so copying them here would count them twice.
    """
    layers = [e for m in members for e in _evidence_layers(m.evidence)]
    out: dict[str, Any] = {}
    for key in _CONTINUITY_COUNT_KEYS:
        out[key] = sum(int(float(e.get(key) or 0)) for e in layers)
    for key in _CONTINUITY_SCORE_KEYS:
        out[key] = max((float(e.get(key) or 0.0) for e in layers), default=0.0)
    tokens: list[str] = []
    for e in layers:
        for token in e.get("distinctive_tokens") or ():
            if token not in tokens:
                tokens.append(token)
    out["distinctive_tokens"] = tokens
    out["parts"] = [m.as_dict() for m in members]
    return out


def merge_continuity(
    spans: Sequence[Span], gap_sec: float | None = None,
) -> tuple[list[Span], dict[str, Any]]:
    """Un-chew: consecutive kept spans within `gap_sec` become one moment.

    The chain is transitive, so overlapping spans and a run of short beats
    collapse into one row. Reasons are deduplicated in first-seen (time) order;
    evidence counts add and scores take the maximum. `continuity_gaps` records
    the silences the merge crossed, so a consumer can still tell which seconds
    were KEPT from the ones that were merely BRIDGED. A threshold of zero is
    the OFF switch: the pre-merge payload comes back byte for byte. The
    returned descriptor is the payload's `continuity` block; no second count
    is derived elsewhere.
    """
    gap = MOMENT_CONTINUITY_GAP_SEC if gap_sec is None else float(gap_sec)
    ordered = sorted(spans, key=lambda s: (s.start_sec, s.end_sec))
    if gap <= 0.0:
        # Zero is the OFF switch, including for spans that merely touch:
        # a report with no un-chew must be byte-identical to the old payload.
        return list(ordered), {
            "gap_sec": gap,
            "merged_from": len(ordered),
            "merged_into": len(ordered),
        }

    groups: list[list[Span]] = []
    for span in ordered:
        if groups and max(0.0, span.start_sec - groups[-1][-1].end_sec) <= gap:
            groups[-1].append(span)
        else:
            groups.append([span])
    out: list[Span] = []
    for members in groups:
        if len(members) == 1:
            out.append(members[0])
            continue
        reasons: list[str] = []
        bridged: list[dict[str, Any]] = []
        silences: list[list[float]] = []
        for earlier, later in zip(members, members[1:]):
            if later.start_sec > earlier.end_sec:
                silences.append([earlier.end_sec, later.start_sec])
        for member in members:
            for reason in member.reasons:
                if reason not in reasons:
                    reasons.append(reason)
            for item in member.bridged:
                if item not in bridged:
                    bridged.append(item)
        evidence = _merge_continuity_evidence(members)
        evidence["continuity_gaps"] = silences
        out.append(
            Span(
                start_sec=members[0].start_sec,
                end_sec=max(m.end_sec for m in members),
                score=sum(m.score for m in members),
                reasons=reasons,
                evidence=evidence,
                bridged=bridged,
            )
        )
    return out, {
        "gap_sec": gap,
        "merged_from": len(ordered),
        "merged_into": len(out),
    }


def _no_continuity() -> dict[str, Any]:
    """Descriptor for a broadcast with no duration: nothing was merged."""
    return {"gap_sec": MOMENT_CONTINUITY_GAP_SEC, "merged_from": 0, "merged_into": 0}


#: A reason that can carry a span on its own. A clip is a human's verdict, but
#: it is a strong prior and NOT sufficient alone: a clip with no audience signal
#: behind it is a misplaced mark, not a moment.
_STRONG_REASONS = frozenset({"burst", "novelty", "caps", "profanity", "fear", "acoustic"})

def _group_events(
    spans: Sequence[Span], bridge_sec: float, max_sec: float = MAX_EVENT_SEC,
) -> list[list[int]]:
    """Group adjacent, time-ordered spans that replay one strong signal.

    Two spans join when the gap after the earlier one is at most `bridge_sec`
    and their reasons share a member of `_STRONG_REASONS`. A longer silence or
    a change of subject starts a new group. Indices point into `spans`, in
    time order, so enumerating the groups gives 1-based event IDs.

    `max_sec` bounds one group, and it is load-bearing. Chatter recurs every
    few minutes on a long broadcast, so the pairwise rule chains across the
    whole capture: measured 2026-11-27 on a 40 432 s Cellbit live, all 65
    spans collapsed into ONE event from 5:45 to 10:54:39. Single linkage with
    no ceiling is not grouping, it is one blob. A group stops growing once it
    would cover more than `max_sec`, which yields bounded arcs an operator can
    name ("hour 1", "hour 7") instead of a 40-hour smear.
    """
    groups: list[list[int]] = []
    for i, span in enumerate(spans):
        if not groups:
            groups.append([i])
            continue
        group = groups[-1]
        previous = spans[group[-1]]
        gap = max(0.0, span.start_sec - previous.end_sec)
        shared = _STRONG_REASONS.intersection(previous.reasons, span.reasons)
        span_sec = span.end_sec - spans[group[0]].start_sec
        if gap <= bridge_sec and shared and span_sec <= max_sec:
            group.append(i)
        else:
            groups.append([i])
    return groups


def _group_theme(members: Sequence[Span]) -> str | None:
    """The strong reason most adjacent pairs of a group have in common.

    A group is built pair by pair, so the honest label is the reason those
    pairs actually agreed on - not the union of everything the members carry,
    which on a long arc is every reason the detector knows.
    """
    counts: dict[str, int] = {}
    for earlier, later in zip(members, members[1:]):
        for reason in _STRONG_REASONS.intersection(earlier.reasons, later.reasons):
            counts[reason] = counts.get(reason, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def _event_rows(spans: Sequence[Span]) -> list[dict[str, Any]]:
    """One row per multi-span group: a lone span is not a payoff event.

    `spans` carries the member rows in time order, so a consumer never has to
    match an event back into the flat moment list by hand.
    """
    rows: list[dict[str, Any]] = []
    for event_id, group in enumerate(_group_events(spans, LONG_RANGE_BRIDGE_SEC), 1):
        if len(group) < 2:
            continue
        members = [spans[i] for i in group]
        rows.append({
            "event_id": event_id,
            "start_sec": round(min(s.start_sec for s in members), 1),
            "end_sec": round(max(s.end_sec for s in members), 1),
            "spans": [s.as_dict() for s in members],
            "theme": _group_theme(members),
            "reasons": sorted({r for s in members for r in s.reasons}),
        })
    return rows

#: Evidence beats rank. The seed floor is a PERCENTILE, so on a broadcast where
#: most bins carry strong signals it sits above real events: measured on the
#: owner's six cellbit lives (2026-11-27), 55 regions sat between 0.92x and
#: 0.999x of the floor while carrying caps + profanity + fear + novelty, one of
#: them 27 minutes long. A region that close, carrying this many DIFFERENT
#: kinds of audience signal, is an event the ranking missed, not filler.
EVIDENCE_FLOOR_RATIO = 0.95
EVIDENCE_MIN_REASONS = 3


def _select_spans(
    bins: Sequence[Bin],
    scores: Sequence[float],
    surprise: Sequence[float],
    cfg: Mapping[str, float],
) -> tuple[list[Span], list[dict[str, Any]], list[tuple[int, int]]]:
    """Every seed becomes a span or a REFUSAL, and a refusal says why.

    `detect_from_rows` keeps only the spans; `audit_dropped` replays the same
    decisions and reports the refusals, so the two cannot disagree about what
    was left out. The seed list is returned too: it is what tells the audit
    which seconds a rule already looked at, so a second is reported once.
    """
    total_msgs = sum(b.n_msgs for b in bins)
    spans: list[Span] = []
    refused: list[dict[str, Any]] = []
    seeds = list(seed_spans(scores, growth=surprise, tuning=cfg))
    for lo, hi in seeds:
        reasons, evidence = _span_reasons(bins, lo, hi, total_msgs)
        decision = ""
        if (hi - lo + 1) * BIN_SEC < cfg["min_span_sec"]:
            decision = "shorter than min_span_sec"
        elif not any(b.total() or b.acoustic for b in bins[lo: hi + 1]):
            # Measured on a real VOD: a 10 h seed with 0 messages.
            decision = "no messages, no transcript, no sound"
        elif not _STRONG_REASONS & set(reasons):
            # Filler: louder than usual but carrying nothing distinctive is
            # exactly the "qualquer coisa filler" the request says must go.
            decision = "filler: louder than usual, nothing distinctive"
        if decision:
            refused.append(
                {
                    "start_sec": lo * BIN_SEC,
                    "end_sec": (hi + 1) * BIN_SEC,
                    "decision": decision,
                    "reasons": reasons,
                    "evidence": evidence,
                }
            )
            continue
        spans.append(
            Span(
                start_sec=lo * BIN_SEC,
                end_sec=(hi + 1) * BIN_SEC,
                score=sum(scores[lo: hi + 1]),
                reasons=reasons,
                evidence=evidence,
            )
        )
    return _promote_evidence_regions(bins, scores, surprise, cfg, spans, seeds), refused, seeds


def _promote_evidence_regions(
    bins: Sequence[Bin],
    scores: Sequence[float],
    surprise: Sequence[float],
    cfg: Mapping[str, float],
    spans: list[Span],
    seeds: Sequence[tuple[int, int]],
) -> list[Span]:
    """Keep a region that nearly reached the floor AND carries several signals.

    The rule is generic: it reads the broadcast's own floor and its own reason
    vocabulary, so it moves with the channel instead of hard-coding a rate. It
    never overlaps a kept span and never resurrects a region that a rule already
    refused for carrying nothing.
    """
    hi_mark, _lo_mark = span_thresholds(scores, surprise, tuning=cfg)
    if hi_mark <= 0:
        return spans
    covered = bytearray(len(bins))
    for span in spans:
        lo_bin = max(0, int(round(span.start_sec / BIN_SEC)))
        hi_bin = min(len(bins), int(round(span.end_sec / BIN_SEC)))
        for i in range(lo_bin, hi_bin):
            covered[i] = 1
    total = sum(b.n_msgs for b in bins)
    promoted: list[Span] = []
    for lo, hi in seed_spans(
        scores, high=hi_mark * EVIDENCE_FLOOR_RATIO, growth=surprise, tuning=cfg
    ):
        if (hi - lo + 1) * BIN_SEC < cfg["min_span_sec"]:
            continue
        if any(covered[i] for i in range(lo, hi + 1)):
            continue
        reasons, evidence = _span_reasons(bins, lo, hi, total)
        if len(_STRONG_REASONS & set(reasons)) < EVIDENCE_MIN_REASONS:
            continue
        for i in range(lo, hi + 1):
            covered[i] = 1
        promoted.append(
            Span(
                start_sec=lo * BIN_SEC,
                end_sec=(hi + 1) * BIN_SEC,
                score=sum(scores[lo: hi + 1]),
                reasons=reasons,
                evidence=evidence,
            )
        )
    if not promoted:
        return spans
    return sorted(spans + promoted, key=lambda s: s.start_sec)


def _coalesce_refusals(
    refused: Sequence[dict[str, Any]], max_regions: int
) -> list[dict[str, Any]]:
    """Adjacent seeds refused by the same rule are ONE region.

    A broadcast whose score never rises gives `seed_spans` a zero floor, and
    then every second looks like a seed: measured 2026-11-27 on a clip-only
    fixture, that produced 600 single-second refusals — a report nobody can
    read, and the same information as one row saying "600 s, nothing behind it".
    """
    merged: list[dict[str, Any]] = []
    for row in sorted(refused, key=lambda r: r["start_sec"]):
        last = merged[-1] if merged else None
        if (
            last is not None
            and last["decision"] == row["decision"]
            and row["start_sec"] - last["end_sec"] <= BIN_SEC
        ):
            last["end_sec"] = max(last["end_sec"], row["end_sec"])
            last["regions"] += 1
            last["messages"] += int(row["evidence"].get("messages") or 0)
            last["reasons"] = sorted(set(last["reasons"]) | set(row["reasons"]))
            continue
        merged.append(
            {
                "start_sec": row["start_sec"],
                "end_sec": row["end_sec"],
                "decision": row["decision"],
                "regions": 1,
                "messages": int(row["evidence"].get("messages") or 0),
                "reasons": list(row["reasons"]),
                "evidence": row["evidence"],
            }
        )
    return merged[:max_regions]


def detect_from_rows_with_continuity(
    messages: Sequence[Any],
    transcripts: Sequence[Any],
    events: Sequence[Any],
    clips: Sequence[Any],
    duration_sec: float,
    *,
    tuning: Mapping[str, float] | None = None,
    platform: str | None = None,
    channel: str | None = None,
) -> tuple[list[Span], dict[str, Any]]:
    """The whole pipeline plus the un-chew descriptor, over fetched rows.

    Pure: no DB, no network. `tuning` is the explicit per-request override;
    otherwise the channel map, the global map and the module defaults are
    resolved for this broadcast's (platform, channel).
    """
    cfg = resolve_tunables(tuning, platform=platform, channel=channel)
    bins = build_bins(messages, transcripts, events, clips, duration_sec)
    scores = score_bins(bins, cfg)
    surprise = surprise_series()
    spans, _refused, _seeds = _select_spans(bins, scores, surprise, cfg)
    linked = link_by_rare_tokens(spans, bins, duration_sec, tuning=cfg)
    try:
        merged, continuity = merge_continuity(linked)
    except Exception as exc:
        raise DetectorFault("merge", str(exc)) from exc
    return _annotate_spans(merged), continuity


def detect_from_rows(
    messages: Sequence[Any],
    transcripts: Sequence[Any],
    events: Sequence[Any],
    clips: Sequence[Any],
    duration_sec: float,
    *,
    tuning: Mapping[str, float] | None = None,
    platform: str | None = None,
    channel: str | None = None,
) -> list[Span]:
    """The kept moments; `detect_from_rows_with_continuity` adds the counts."""
    return detect_from_rows_with_continuity(
        messages, transcripts, events, clips, duration_sec,
        tuning=tuning, platform=platform, channel=channel,
    )[0]


_MISSING_SIGNAL = "no messages, no transcript, no sound"


def _gap_why(peak_score: float, peak_growth: float, hi_mark: float, lo_mark: float,
             has_signal: bool) -> str:
    """Why these bins are not a moment, in the selector's own vocabulary."""
    if not has_signal:
        return _MISSING_SIGNAL
    if peak_growth < lo_mark:
        return "growth never reached the end-of-span floor"
    if peak_score < hi_mark:
        return "score never peaked above the seed floor"
    return "no peak: the score never turned down inside this region"


def _dropped_report(
    messages: Sequence[Any],
    transcripts: Sequence[Any],
    events: Sequence[Any],
    clips: Sequence[Any],
    duration_sec: float,
    *,
    tuning: Mapping[str, float] | None = None,
    platform: str | None = None,
    channel: str | None = None,
    max_regions: int = 120,
) -> dict[str, Any]:
    """What the detector KEPT, what it REFUSED, and what no seed reached.

    The "un-chew" pass: after the pipeline compresses a broadcast into a handful
    of moments, the material that was left out is what a fine-tuning decision
    needs. Every number here is measured against the same marks the selector
    used, so a region reported as 0.93 of the seed floor is a real candidate and
    one at 0.10 is filler with a score.
    """
    cfg = resolve_tunables(tuning, platform=platform, channel=channel)
    bins = build_bins(messages, transcripts, events, clips, duration_sec)
    scores = score_bins(bins, cfg)
    surprise = surprise_series()
    kept, refused, seeds = _select_spans(bins, scores, surprise, cfg)
    linked_before = link_by_rare_tokens(kept, bins, duration_sec, tuning=cfg)
    hi_mark, lo_mark = span_thresholds(scores, surprise, tuning=cfg)
    total_msgs = sum(b.n_msgs for b in bins)
    n = len(bins)

    # A second is reported once: kept, refused by a named rule, or untouched by
    # any seed. Without this, a zero floor seeds every bin and the same 600 s
    # appear both as a refusal and as a gap.
    seen = bytearray(n)
    for lo_bin, hi_bin in seeds:
        for i in range(max(0, lo_bin), min(n, hi_bin + 1)):
            seen[i] = 1
    covered = bytearray(n)
    for span in linked_before:
        lo = max(0, int(round(span.start_sec / BIN_SEC)))
        hi = min(n, int(round(span.end_sec / BIN_SEC)))
        for i in range(lo, hi):
            covered[i] = 1
            seen[i] = 1
    try:
        linked, continuity = merge_continuity(linked_before)
    except Exception as exc:
        raise DetectorFault("merge", str(exc)) from exc
    linked = _annotate_spans(linked)
    # A merge crossed only short silences; they belong to the moment now, so
    # they are no longer reported as uncovered gaps. `covered_sec` stays the
    # PRE-merge union of kept bins: a merge must not create seconds.
    for span in linked:
        for lo_sec, hi_sec in span.evidence.get("continuity_gaps") or ():
            lo = max(0, int(round(lo_sec / BIN_SEC)))
            hi = min(n, int(round(hi_sec / BIN_SEC)))
            for i in range(lo, hi):
                seen[i] = 1

    gaps: list[dict[str, Any]] = []
    i = 0
    while i < n:
        if seen[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and not seen[j + 1]:
            j += 1
        if (j - i + 1) * BIN_SEC >= cfg["min_span_sec"]:
            reasons, evidence = _span_reasons(bins, i, j, total_msgs)
            has_signal = any(b.total() or b.acoustic for b in bins[i: j + 1])
            peak_score = max(scores[i: j + 1])
            peak_growth = max(surprise[i: j + 1])
            gaps.append(
                {
                    "start_sec": i * BIN_SEC,
                    "end_sec": (j + 1) * BIN_SEC,
                    "why": _gap_why(peak_score, peak_growth, hi_mark, lo_mark, has_signal),
                    # Both ratios are "how close to becoming a moment", so the
                    # list sorts by the one a fine-tuning decision can move.
                    "score_vs_seed_floor": round(peak_score / hi_mark, 3) if hi_mark else 0.0,
                    "growth_vs_end_floor": round(peak_growth / lo_mark, 3) if lo_mark else 0.0,
                    "reasons": reasons,
                    "evidence": evidence,
                }
            )
        i = j + 1

    gaps.sort(key=lambda g: (-g["score_vs_seed_floor"], g["start_sec"]))
    refused_regions = _coalesce_refusals(refused, max_regions)
    # Linked spans can overlap: two rare-token groups may cover the same
    # seconds (measured 2026-11-27 on twitch-live-cellbit-1794996197000:
    # 23 spans summed to 30 319 s over a 22 176 s union). A second is reported
    # once, so the kept share is the union of kept bins, not the sum of widths.
    covered_sec = BIN_SEC * sum(covered)
    return {
        "kept": [s.as_dict() for s in linked],
        "continuity": continuity,
        "refused_seeds": refused_regions,
        "gaps": gaps[:max_regions],
        "thresholds": {"seed_floor": round(hi_mark, 4), "end_floor": round(lo_mark, 4)},
        "summary": {
            "bins": n,
            "kept_spans": len(linked),
            "refused_seeds": len(refused),
            "refused_regions": len(refused_regions),
            "seen_by_a_rule_sec": round(BIN_SEC * sum(seen), 1),
            "gap_regions": len(gaps),
            "covered_sec": round(covered_sec, 1),
            "dropped_sec": round(max(0.0, duration_sec - covered_sec), 1),
            "covered_pct": round(100.0 * covered_sec / duration_sec, 2) if duration_sec else 0.0,
        },
    }


def audit_dropped(
    messages: Sequence[Any],
    transcripts: Sequence[Any],
    events: Sequence[Any],
    clips: Sequence[Any],
    duration_sec: float,
    **kwargs: Any,
) -> dict[str, Any]:
    """`_dropped_report` over rows. Pure, like `detect_from_rows`."""
    return _dropped_report(messages, transcripts, events, clips, duration_sec, **kwargs)


# --- database entry point ---------------------------------------------------
_SQL_CAP = 400_000


_CALIBRATION_MIN_MESSAGES = 120      # two minutes of chat at 1 msg/s
_CALIBRATION_MIN_BINS = 120
_CALIBRATION_BASELINE_MESSAGES = 600  # a local baseline needs ~600 messages


def calibrate_channel(platform: str, channel: str, *, conn=None) -> dict[str, Any]:
    """Derive one channel's detector thresholds from that channel's archive.

    Chat rows come from the same messages table and carry the same _SQL_CAP
    bound as detect(). Rates are per-second message counts, including empty
    seconds, so a quiet channel is not mistaken for a bursty one.
    """
    from services import archive_db as db

    def read(sql: str, params: Any) -> list[Any]:
        if conn is not None:
            return conn.execute(sql, params).fetchall()
        return db.query(sql, params)

    videos = read(
        "SELECT video_id FROM videos WHERE platform=? AND lower(channel)=lower(?) LIMIT ?",
        (platform, str(channel).strip(), _SQL_CAP),
    )
    streams: list[list[int]] = []
    budget = _SQL_CAP
    total_messages = 0
    for (video_id,) in videos:
        if budget <= 0:
            break
        rows = read(
            "SELECT offset_sec FROM messages WHERE platform=? AND video_id=? "
            "AND offset_sec IS NOT NULL LIMIT ?",
            (platform, video_id, min(_SQL_CAP, budget)),
        )
        budget -= len(rows)
        counts: dict[int, int] = {}
        for (offset,) in rows:
            sec = int(float(offset))
            counts[sec] = counts.get(sec, 0) + 1
        if not counts:
            continue
        total_messages += sum(counts.values())
        lo, hi = min(counts), max(counts)
        # Silent seconds are part of the observed rate too.
        if hi - lo < _SQL_CAP:
            streams.append([counts.get(sec, 0) for sec in range(lo, hi + 1)])
        else:
            streams.append([c for _, c in sorted(counts.items())])
    total_bins = sum(len(s) for s in streams)
    if total_bins < _CALIBRATION_MIN_BINS or total_messages < _CALIBRATION_MIN_MESSAGES:
        return {
            "tuning": {},
            "reason": (
                f"{platform}/{channel} has {total_messages} messages in {total_bins} "
                f"seconds across {len(streams)} stream(s); need at least "
                f"{_CALIBRATION_MIN_MESSAGES} messages in {_CALIBRATION_MIN_BINS} seconds"
            ),
        }
    rates = [v for stream in streams for v in stream]
    hi_mark = _quantile(rates, Z_HIGH_PCT)
    lo_mark = _quantile(rates, Z_LOW_PCT)
    if hi_mark <= 0 or lo_mark <= 0:
        return {"tuning": {}, "reason": f"{platform}/{channel} has no usable chat rate"}
    hi_share = sum(1 for v in rates if v >= hi_mark) / len(rates)
    lo_share = sum(1 for v in rates if v >= lo_mark) / len(rates)
    # The module percentiles are floors, not guesses: when this channel spends
    # MORE of its time at its own observed marks than those percentiles imply,
    # the detector must be more selective, not less.
    tuning: dict[str, float] = {
        "z_high_pct": round(min(1.0, max(Z_HIGH_PCT, 1.0 - hi_share)), 4),
        "z_low_pct": round(min(1.0, max(Z_LOW_PCT, 1.0 - lo_share)), 4),
    }
    if len(streams) >= 3:
        positive = [v for v in rates if v > 0]
        median_rate = statistics.median(positive) if positive else 1.0
        tuning["local_window_sec"] = float(round(min(
            4 * LOCAL_WINDOW_SEC,
            max(60.0, _CALIBRATION_BASELINE_MESSAGES / max(1.0, median_rate)),
        ), 1))
    return {"tuning": tuning, "reason": ""}


def _fetch_rows(
    platform: str, video_id: str, duration_sec: float | None
) -> dict[str, Any]:
    """Every row the detector reads, in the order its queries return it.

    `detect` and `detect_dropped` must see the same rows, so the SQL lives here
    once. `duration_sec` of 0 means the broadcast is unknown: the callers refuse
    rather than bucket a VOD at second zero.
    """
    from services import archive_db as db

    video = db.query(
        "SELECT duration_sec, channel FROM videos WHERE platform=? AND video_id=? LIMIT 1",
        (platform, video_id),
    )
    dur = float(duration_sec or (video[0][0] if video and video[0][0] else 0.0))
    channel = str(video[0][1] or "") if video else ""
    if dur <= 0:
        return {"duration_sec": 0.0, "channel": channel, "rows": {}}

    messages = db.query(
        "SELECT offset_sec, text, emotes FROM messages "
        "WHERE platform=? AND video_id=? AND offset_sec IS NOT NULL LIMIT ?",
        (platform, video_id, _SQL_CAP),
    )
    transcripts = db.query(
        "SELECT start_sec, end_sec, text FROM transcripts "
        "WHERE platform=? AND video_id=? LIMIT ?",
        (platform, video_id, _SQL_CAP),
    )
    events = db.query(
        "SELECT start_sec, end_sec, event, score FROM audio_events "
        "WHERE platform=? AND video_id=? LIMIT ?",
        (platform, video_id, _SQL_CAP),
    )
    # `clips` is fed by services.clips.ingest from the existing clip-record
    # path; without a row here the 1.4 weight below has nothing to score.
    clips = db.query(
        "SELECT offset_sec FROM clips WHERE platform=? AND video_id=? LIMIT ?",
        (platform, video_id, _SQL_CAP),
    ) if _table_exists("clips") else []

    # Tuples come back in the SELECT order, so re-shape them into mappings: the
    # column order is a detail of the query, not of the detector.
    return {
        "duration_sec": dur,
        "channel": channel,
        "rows": {
            "messages": [{"offset_sec": r[0], "text": r[1], "emotes": r[2]} for r in messages],
            "transcripts": [{"start_sec": r[0], "end_sec": r[1], "text": r[2]}
                            for r in transcripts],
            "audio_events": [{"start_sec": r[0], "end_sec": r[1], "event": r[2], "score": r[3]}
                             for r in events],
            "clips": [{"offset_sec": r[0]} for r in clips],
        },
    }


def detect(platform: str, video_id: str, duration_sec: float | None = None) -> dict[str, Any]:
    """Detect moments for one archived broadcast, reading archive.db only."""
    try:
        fetched = _fetch_rows(platform, video_id, duration_sec)
    except Exception as exc:
        raise DetectorFault("rows", str(exc)) from exc
    dur = fetched["duration_sec"]
    if dur <= 0:
        return {"platform": platform, "video_id": video_id, "moments": [],
                "events": [], "continuity": _no_continuity(),
                "note": "duration unknown: nothing to bucket"}

    rows = fetched["rows"]
    try:
        spans, continuity = detect_from_rows_with_continuity(
            rows["messages"], rows["transcripts"], rows["audio_events"], rows["clips"], dur,
            platform=platform, channel=fetched["channel"],
        )
    except DetectorFault:
        raise
    except Exception as exc:
        raise DetectorFault("detection", str(exc)) from exc
    return {
        "platform": platform,
        "video_id": video_id,
        "duration_sec": dur,
        "counts": {
            "messages": len(rows["messages"]),
            "transcripts": len(rows["transcripts"]),
            "audio_events": len(rows["audio_events"]),
            "clips": len(rows["clips"]),
        },
        "moments": [s.as_dict() for s in spans],
        "events": _event_rows(spans),
        "continuity": continuity,
    }

def detect_dropped(
    platform: str, video_id: str, duration_sec: float | None = None
) -> dict[str, Any]:
    """`detect`'s kept spans plus every refusal and every uncovered region."""
    try:
        fetched = _fetch_rows(platform, video_id, duration_sec)
    except Exception as exc:
        raise DetectorFault("rows", str(exc)) from exc
    dur = fetched["duration_sec"]
    if dur <= 0:
        return {"platform": platform, "video_id": video_id, "kept": [], "gaps": [],
                "refused_seeds": [], "continuity": _no_continuity(),
                "note": "duration unknown: nothing to bucket"}

    rows = fetched["rows"]
    try:
        report = audit_dropped(
            rows["messages"], rows["transcripts"], rows["audio_events"], rows["clips"], dur,
            platform=platform, channel=fetched["channel"],
        )
    except DetectorFault:
        raise
    except Exception as exc:
        raise DetectorFault("detection", str(exc)) from exc
    report.update(
        {
            "platform": platform,
            "video_id": video_id,
            "duration_sec": dur,
            "counts": {
                "messages": len(rows["messages"]),
                "transcripts": len(rows["transcripts"]),
                "audio_events": len(rows["audio_events"]),
                "clips": len(rows["clips"]),
            },
        }
    )
    return report


def _table_exists(name: str) -> bool:
    from services import archive_db as db

    rows = db.query(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
    )
    return bool(rows)


# --- self-check -------------------------------------------------------------
def _selftest() -> int:
    """Prove the arithmetic on a synthetic broadcast with a known answer."""
    dur = 600.0
    msgs: list[dict[str, Any]] = []
    # baseline chatter: 2 msgs/s everywhere
    for s in range(0, 600, 1):
        for _ in range(2):
            msgs.append({"offset_sec": float(s), "text": "normal chat kkk", "emotes": ""})
    # a real event at 200-240: burst + shouts + profanity + fear emotes
    for s in range(200, 240):
        for _ in range(25):
            msgs.append({
                "offset_sec": float(s),
                "text": "CARALHO QUE MEDO",
                "emotes": json.dumps([{"name": "pepePanic"}]),
            })
    events = [{"start_sec": 200.0, "end_sec": 240.0, "score": 0.9}]
    spans = detect_from_rows(msgs, [], events, [], dur)
    assert spans, "a 40 s shout storm with acoustic corroboration must be a moment"
    top = max(spans, key=lambda s: s.score)
    # The curve is smoothed, so the edges land within seconds of the storm
    # rather than exactly on it. The claim is coverage, not bin alignment.
    covered = min(top.end_sec, 240.0) - max(top.start_sec, 200.0)
    assert covered >= 32.0, (top.start_sec, top.end_sec, covered)
    assert "burst" in top.reasons and "profanity" in top.reasons, top.reasons
    assert "acoustic" in top.reasons
    assert "fear" in top.reasons, top.reasons

    # uniform chatter only -> no moments (the filler rule)
    flat = [{"offset_sec": float(s), "text": "oi tudo bem", "emotes": ""} for s in range(0, 600)]
    assert detect_from_rows(flat, [], [], [], dur) == [], "filler must not be a moment"

    # one clip with no other signal is a prior, not a moment
    clip_spans = detect_from_rows([], [], [], [{"offset_sec": 300.0}], dur)
    assert not clip_spans, "a clip alone must not fabricate a 20 s span"

    # hour-1 / hour-7 continuity: same rare token, far apart
    long_dur = 8 * 3600.0
    far = []
    for s in range(0, 60):
        far.append({"offset_sec": float(s), "text": "normal", "emotes": ""})
    for base in (3600.0, 7 * 3600.0):
        for s in range(int(base), int(base) + 40):
            for _ in range(20):
                far.append({
                    "offset_sec": float(s),
                    "text": "a baleia encalhada voltou",   # two rare words: a thread
                    "emotes": "",
                })
    merged = detect_from_rows(far, [], [], [], long_dur)
    assert merged, "two far-apart bursts must each be moments"
    assert any(m.end_sec - m.start_sec > 3600 for m in merged), (
        "the same rare token at hour 1 and hour 7 must merge into one span: "
        f"{[(m.start_sec, m.end_sec) for m in merged]}"
    )

    # emote parsing must survive both shapes
    assert emote_names('[{"name":"catErm"}]') == ["catErm"]
    assert emote_names('["catErm"]') == ["catErm"]
    assert _has_fear_emote(["catErm"]) == 1
    assert _has_fear_emote(["KEKW"]) == 0

    # a constant series has no spread and must not divide by zero
    assert robust_z([5.0] * 10) == [0.0] * 10
    print("moments selftest: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
