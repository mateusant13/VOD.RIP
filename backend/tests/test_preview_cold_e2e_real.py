"""Cold/warm VOD preview playback falsifier — real server, real bytes.

Owner order (2026-11-24): every VOD preview must be <3 s cold or instant warm.
This file measures the consumer path the browser uses, against the ALREADY
RUNNING server on :7905: POST /api/preview/session, then the media chain the
returned session kind actually consumes (progressive: playback_url MP4 bytes;
hls: master playlist -> first variant/media playlist -> segment), then the
identical chain again (warm). It asserts playable-sized bytes, not just status
codes, and fails with a named id + numbers when an arm misses the budget.
Each cold arm first verifies that the URL has no reusable preview head,
playlist or session on disk. No mocks, no backend edits.

Run: py -3 -m pytest backend/tests/test_preview_cold_e2e_real.py -q
"""
from __future__ import annotations

import os
import socket
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import pytest

BASE_URL = os.environ.get("VODRIP_PREVIEW_E2E_BASE", "http://127.0.0.1:7905")
COLD_BUDGET_MS = 3000
WARM_BUDGET_MS = 500
MP4_MIN_BYTES = 32 * 1024
HLS_CHILD_MIN_BYTES = 10_000
MP4_RANGE = {"Range": "bytes=0-262143"}
HLS_RANGE = {"Range": "bytes=0-65535"}
TS_MIN_BYTES = 4 * 1024
TS_PACKET_BYTES = 188
TS_CTYPES = {"video/mp2t", "video/mp4", "application/octet-stream"}
RESOLVE_POLL_TIMEOUT_SEC = 30.0
BAD_CTYPES = ("yt-ump", "sabr", "protobuf")

# The four owner-named YouTube ids plus three Kick and three Twitch VODs
# selected from H:\VOD.RIP-data\archive.db (videos, kind='vod').
VODS: tuple[tuple[str, str, str], ...] = (
    ("youtube", "ds4IjufUUOU", "https://www.youtube.com/watch?v=ds4IjufUUOU"),
    ("youtube", "X40Q4Ip-WNo", "https://www.youtube.com/watch?v=X40Q4Ip-WNo"),
    ("youtube", "ig9fSd_WB4k", "https://www.youtube.com/watch?v=ig9fSd_WB4k"),
    ("youtube", "sJw3QIPan2A", "https://www.youtube.com/watch?v=sJw3QIPan2A"),
    ("kick", "8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1",
     "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1"),
    ("kick", "31a4b9df-0250-47e4-ba8c-c5e76d176c5a",
     "https://kick.com/jb_sniper/videos/31a4b9df-0250-47e4-ba8c-c5e76d176c5a"),
    ("kick", "408901ab-f2d9-4755-9735-eabb07e5e992",
     "https://kick.com/jb_sniper/videos/408901ab-f2d9-4755-9735-eabb07e5e992"),
    ("twitch", "2918670556", "https://www.twitch.tv/videos/2918670556"),
    ("twitch", "2807090320", "https://www.twitch.tv/videos/2807090320"),
    ("twitch", "2795461987", "https://www.twitch.tv/videos/2795461987"),
)


def _server_up() -> bool:
    parts = urlsplit(BASE_URL)
    try:
        with socket.create_connection(
            (parts.hostname or "127.0.0.1", parts.port or 80), timeout=1.0
        ):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _server_up(),
    reason=f"live preview server offline at {BASE_URL}",
)

_RESULTS: list[dict] = []


@pytest.fixture(scope="module")
def client():
    with httpx.Client(
        base_url=BASE_URL,
        timeout=httpx.Timeout(45.0),
        follow_redirects=True,
    ) as c:
        yield c


def _row(platform: str, video_id: str) -> dict:
    return {
        "platform": platform,
        "id": video_id,
        "contract": "",
        "create_ms": 0,
        "poll_ms": 0,
        "first_ms": 0,
        "cold_ms": 0,
        "warm_ms": 0,
        "status": 0,
        "bytes": 0,
        "chain": 0,
        "kind": "",
        "ok": False,
        "reason": "",
    }


def _first_uri(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and (line.startswith("/") or "://" in line):
            return line
    return ""



def _hls_media_ok(resp: httpx.Response) -> bool:
    """Real HLS media, not an error page: >=10 KB, or a small but genuine
    TS/MP4 body with a video content-type and aligned sync/ftyp."""
    body = resp.content
    if body.startswith((b"<", b"{", b"#EXTM3U")):
        return False
    if len(body) >= HLS_CHILD_MIN_BYTES:
        return True
    if len(body) < TS_MIN_BYTES:
        return False
    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype not in TS_CTYPES:
        return False
    ts_sync = (
        len(body) % TS_PACKET_BYTES == 0
        and all(body[i : i + 1] == b"\x47" for i in range(0, len(body), TS_PACKET_BYTES))
    )
    return ts_sync or b"ftyp" in body[:64]

def _check_final(resp: httpx.Response, contract: str, reasons: list[str]) -> None:
    if resp.status_code not in (200, 206):
        reasons.append(f"media HTTP {resp.status_code}: {resp.text[:120]!r}")
        return
    body = resp.content
    if contract == "mp4":
        if "content-range" not in resp.headers:
            reasons.append("mp4 response has no content-range")
        if len(body) <= MP4_MIN_BYTES:
            reasons.append(f"mp4 only {len(body)} bytes")
        if b"ftyp" not in body[:32]:
            reasons.append(f"mp4 first bytes {body[:32]!r} have no ftyp")
        ctype = resp.headers.get("content-type", "").lower()
        if any(bad in ctype for bad in BAD_CTYPES):
            reasons.append(f"mp4 content-type {ctype!r} is a SABR/blob type")
    elif not _hls_media_ok(resp):
        reasons.append(
            f"hls media rejected: HTTP {resp.status_code}, {len(body)} B, "
            f"ctype {resp.headers.get('content-type', '')!r}, first {body[:16]!r}"
        )


def _fetch_cold(
    client: httpx.Client,
    contract: str,
    master_url: str,
    playback_url: str,
    reasons: list[str],
) -> tuple[httpx.Response, list[str]]:
    """Walk the media surface the session kind declares. Return the final
    response and the exact URL chain, reused verbatim by the warm arm."""
    if contract == "mp4":
        chain = [playback_url]
        final = client.get(playback_url, headers=MP4_RANGE, timeout=10.0)
        _check_final(final, contract, reasons)
        return final, chain

    start = master_url or playback_url
    if not start:
        reasons.append("hls session returned no master_url/playback_url")
        return client.get(BASE_URL, timeout=10.0), []
    master = client.get(start, headers=HLS_RANGE, timeout=10.0)
    if master.status_code not in (200, 206):
        reasons.append(f"hls master HTTP {master.status_code}: {master.text[:120]!r}")
        return master, [start]
    if not master.content.startswith(b"#EXTM3U"):
        reasons.append(f"hls master first bytes {master.content[:32]!r} have no #EXTM3U")
        return master, [start]
    chain = [str(master.url)]
    child_uri = _first_uri(master.text)
    if not child_uri:
        reasons.append("hls master has no absolute/leading-slash child URI")
        return master, chain
    child_url = urljoin(str(master.url), child_uri)
    child = client.get(child_url, headers=HLS_RANGE, timeout=10.0)
    chain.append(child_url)
    if child.content.startswith(b"#EXTM3U"):
        grand_uri = _first_uri(child.text)
        if not grand_uri:
            reasons.append("hls media playlist has no absolute/leading-slash segment URI")
            return child, chain
        segment_url = urljoin(str(child.url), grand_uri)
        final = client.get(segment_url, headers=HLS_RANGE, timeout=10.0)
        chain.append(segment_url)
    else:
        final = child
    _check_final(final, contract, reasons)
    return final, chain


def _fetch_warm(
    client: httpx.Client,
    contract: str,
    chain: list[str],
    reasons: list[str],
) -> httpx.Response | None:
    if not chain:
        reasons.append("no warm chain to replay")
        return None
    headers = MP4_RANGE if contract == "mp4" else HLS_RANGE
    responses = [client.get(url, headers=headers, timeout=10.0) for url in chain]
    final = responses[-1]
    if contract == "hls" and not responses[0].content.startswith(b"#EXTM3U"):
        reasons.append("warm hls master has no #EXTM3U")
    _check_final(final, contract, reasons)
    return final


def _measure(client: httpx.Client, platform: str, video_id: str, url: str) -> dict:
    row = _row(platform, video_id)
    reasons: list[str] = []
    try:
        status = client.get("/api/preview/warm/status", params={"url": url}, timeout=10.0)
        status.raise_for_status()
        cache = status.json()
        fields = ("ready", "playlist_cached", "session_available")
        if not all(isinstance(cache.get(field), bool) for field in fields):
            raise ValueError("warm/status lacks typed cache status")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        row["reason"] = f"CANNOT-MEASURE: cache status unavailable ({type(exc).__name__})"
        return row
    warm = [field for field in fields if cache[field]]
    if warm:
        row["reason"] = f"CANNOT-MEASURE: preview already warm ({', '.join(warm)})"
        return row
    t0 = time.monotonic()
    try:
        resp = client.post(
            "/api/preview/session",
            json={"platform": platform, "video_id": video_id, "url": url},
         timeout=10.0)
        row["create_ms"] = int((time.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            reasons.append(f"create HTTP {resp.status_code}: {resp.text[:160]!r}")
        else:
            body = resp.json()
            row["kind"] = str(body.get("kind", ""))
            row["contract"] = "hls" if row["kind"] == "hls" else "mp4"
            if body.get("resolve_error"):
                reasons.append(f"resolve_error: {str(body['resolve_error'])[:160]}")
            sid = str(body.get("session_id", ""))
            master_url = str(body.get("master_url", ""))
            playback_url = str(body.get("playback_url", ""))
            if body.get("resolving") and sid:
                # The browser polls here too: that wait is part of cold time.
                poll_start = time.monotonic()
                while time.monotonic() - poll_start < RESOLVE_POLL_TIMEOUT_SEC:
                    time.sleep(0.1)
                    polled = client.get(f"/api/preview/session/{sid}", timeout=10.0)
                    if polled.status_code != 200:
                        reasons.append(f"poll HTTP {polled.status_code}")
                        break
                    body = polled.json()
                    row["kind"] = str(body.get("kind") or row["kind"])
                    row["contract"] = "hls" if row["kind"] == "hls" else "mp4"
                    master_url = str(body.get("master_url", "")) or master_url
                    playback_url = str(body.get("playback_url", "")) or playback_url
                    if body.get("resolve_error"):
                        reasons.append(f"resolve_error: {str(body['resolve_error'])[:160]}")
                        break
                    if not body.get("resolving"):
                        break
                else:
                    reasons.append(f"session {sid} never finished resolving")
                row["poll_ms"] = int((time.monotonic() - poll_start) * 1000)

            t_first = time.monotonic()
            first, chain = _fetch_cold(
                client, row["contract"], master_url, playback_url, reasons
            )
            row["first_ms"] = int((time.monotonic() - t_first) * 1000)
            row["cold_ms"] = row["create_ms"] + row["poll_ms"] + row["first_ms"]
            row["status"] = first.status_code
            row["bytes"] = len(first.content)
            row["chain"] = len(chain)

            t_warm = time.monotonic()
            warm = _fetch_warm(client, row["contract"], chain, reasons)
            row["warm_ms"] = int((time.monotonic() - t_warm) * 1000)
            if warm is None:
                row["status"] = 0
                row["bytes"] = 0

        if row["cold_ms"] >= COLD_BUDGET_MS:
            reasons.append(f"cold {row['cold_ms']} ms >= {COLD_BUDGET_MS} ms")
        if row["warm_ms"] >= WARM_BUDGET_MS:
            reasons.append(f"warm {row['warm_ms']} ms >= {WARM_BUDGET_MS} ms")
    except Exception as exc:  # a broken arm is a measured FAIL, not an error
        reasons.append(f"{type(exc).__name__}: {str(exc)[:200]}")
        if not row["cold_ms"]:
            row["cold_ms"] = int((time.monotonic() - t0) * 1000)

    row["ok"] = not reasons
    row["reason"] = "; ".join(reasons)
    return row


def _print_row(row: dict) -> None:
    print(
        f"{row['platform']:<8} {row['id']:<37} {row['contract'] or '-':<4} "
        f"create={row['create_ms']:>5} ms  poll={row['poll_ms']:>5} ms  "
        f"first={row['first_ms']:>5} ms  cold={row['cold_ms']:>5} ms  "
        f"warm={row['warm_ms']:>5} ms  {row['status']:>3}  "
        f"{row['bytes']:>6} B  chain={row['chain']}  "
        f"{'PASS' if row['ok'] else 'FAIL'}"
        + (f"  {row['reason']}" if row["reason"] else "")
    )


class _ResultsPrinter:
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if not _RESULTS:
            return
        print("\n=== /preview_cold_e2e_real — cold/warm VOD table ===")
        print(
            f"cold budget <{COLD_BUDGET_MS} ms   warm budget <{WARM_BUDGET_MS} ms   "
            f"mp4: 200/206 + content-range + ftyp + >{MP4_MIN_BYTES} B   "
            f"hls: #EXTM3U master -> child -> media; media >= {HLS_CHILD_MIN_BYTES} B "
            f"OR (>= {TS_MIN_BYTES} B, video ctype, 188-byte TS sync / ftyp in first 64 B); "
            f"never <, {{, or #EXTM3U"
        )
        for row in _RESULTS:
            _print_row(row)
        for contract in ("mp4", "hls"):
            arms = [row for row in _RESULTS if row["contract"] == contract]
            if arms:
                passed = sum(1 for row in arms if row["ok"])
                print(f"VERDICT {contract}: {passed}/{len(arms)} arms pass")
        print(f"TOTAL: {sum(1 for row in _RESULTS if row['ok'])}/{len(_RESULTS)} arms pass")


@pytest.fixture(scope="session", autouse=True)
def _register_results_printer(request):
    request.config.pluginmanager.register(
        _ResultsPrinter(), name="preview_cold_e2e_real_printer"
    )


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "platform,video_id,url",
    VODS,
    ids=[f"{p}:{v}" for p, v, _ in VODS],
)
def test_vod_preview_cold_and_warm(client: httpx.Client, platform: str, video_id: str, url: str):
    row = _measure(client, platform, video_id, url)
    _RESULTS.append(row)
    _print_row(row)
    assert row["ok"], f"{platform}:{video_id} — {row['reason']}"

NEG_CONTROL_URL = "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1"


@pytest.mark.timeout(60)
def test_hls_rule_rejects_broken_segment_url(client: httpx.Client):
    """Negative control: truncate the last path chunk of a real segment URL.
    The rule must reject the response, or every green above is unfalsifiable."""
    session = client.post(
        "/api/preview/session",
        json={"platform": "kick", "video_id": NEG_CONTROL_URL.rsplit("/", 1)[-1],
              "url": NEG_CONTROL_URL},
     timeout=10.0).json()
    master = client.get(session["master_url"], headers=HLS_RANGE, timeout=10.0)
    assert master.content.startswith(b"#EXTM3U"), "negative control needs a real master"
    child_uri = _first_uri(master.text)
    assert child_uri, "negative control needs a real child URI"
    parts = urlsplit(urljoin(str(master.url), child_uri))
    head, _, tail = parts.path.rpartition("/")
    assert tail, f"no path chunk to truncate in {parts.path}"
    broken = urlunsplit(
        (parts.scheme, parts.netloc, head + "/" + tail[:-1], parts.query, parts.fragment)
    )
    resp = client.get(broken, headers=HLS_RANGE, timeout=10.0)
    reasons: list[str] = []
    _check_final(resp, "hls", reasons)

    row = _row("negative", "broken-hls-segment")
    row["contract"] = "hls-neg"
    row["status"] = resp.status_code
    row["bytes"] = len(resp.content)
    row["chain"] = 1
    row["ok"] = bool(reasons)
    row["reason"] = "; ".join(reasons) or "RULE ACCEPTED A BROKEN URL"
    _RESULTS.append(row)
    _print_row(row)
    assert reasons, f"broken URL {broken!r} was accepted by the hls media rule"
