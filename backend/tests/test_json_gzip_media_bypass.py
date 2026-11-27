"""Gzip must shrink JSON and must never touch a byte-streaming response.

Measured 2026-10-30: `/api/settings` answered 3 237 077 bytes with no
`Content-Encoding` and held a socket for ~390 ms while the first live click was
racing for one. The middleware that fixes that is only safe if it stays off the
media paths — the first cut compressed `/api/previews/{ch}/media` and the
range came back with no `Content-Length` at all, which
`test_previews_status_shape_and_media_range` caught. These two arms pin the
contract so the boundary cannot move silently again.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app import _JsonGZipMiddleware  # noqa: E402

BIG = b'{"x":"' + b"a" * 4000 + b'"}'


async def _json(_request):
    return Response(BIG, media_type="application/json")


async def _text_playlist(_request):
    """A 200, text-typed, whole-body response on a byte-streaming path.

    Without this arm the whole `_BYPASS` tuple could be deleted and the suite
    would stay green: the media fixtures above are `206`, which the response
    gate already refuses on its own.
    """
    return Response(
        b"#EXTM3U\n" + b"#EXTINF:4.0,\nseg.ts\n" * 200,
        media_type="application/vnd.apple.mpegurl",
    )


async def _already_gzipped(_request):
    """A router that compressed its own body (preview.py does this for playlists)."""
    import gzip

    return Response(
        gzip.compress(BIG),
        media_type="application/json",
        headers={"Content-Encoding": "gzip"},
    )


async def _plain_text(_request):
    """`text/plain` is compressible by the head gate, so only `_BYPASS` saves it.

    A media route that answers text (a proxy error description, a playlist typed
    `text/plain`) is still a byte stream a player consumes positionally.
    """
    return Response(b"#EXTM3U\n" + b"#EXTINF:4.0,\nseg.ts\n" * 200, media_type="text/plain")


async def _media(_request):
    return Response(
        b"\x00" * 4000,
        media_type="video/mp2t",
        headers={"Content-Length": "4000", "Content-Range": "bytes 0-3999/4000"},
        status_code=206,
    )


@pytest.fixture()
def client() -> TestClient:
    inner = Starlette(
        routes=[
            Route("/api/settings", _json),
            Route("/api/previews/{channel}/media", _media),
            Route("/api/previews/{channel}/text", _plain_text),
            Route("/api/other/text", _plain_text),
            Route("/api/preview/hls/{sid}/master.m3u8", _text_playlist),
            Route("/api/preview/hls/{sid}/{name}", _media),
            Route("/api/other/media", _media),
            Route("/api/already-gzipped", _already_gzipped),
        ]
    )
    return TestClient(_JsonGZipMiddleware(inner, minimum_size=1024))


def test_json_is_compressed(client: TestClient) -> None:
    resp = client.get("/api/settings", headers={"Accept-Encoding": "gzip"}, timeout=10.0)

    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    # Compressed AND still readable: a body that fails to round-trip is worse
    # than an uncompressed one.
    assert resp.content == BIG


@pytest.mark.parametrize(
    "path",
    [
        "/api/previews/ch1/media",
        "/api/preview/hls/abc/resource",
        "/api/other/media",
    ],
)
def test_media_paths_are_never_compressed(client: TestClient, path: str) -> None:
    resp = client.get(path, headers={"Accept-Encoding": "gzip"}, timeout=10.0)

    assert resp.headers.get("content-encoding") is None, f"{path} was compressed"
    assert resp.headers["content-length"] == "4000"


def test_a_ranged_request_is_never_compressed(client: TestClient) -> None:
    """Range on a NON-media path too: `Content-Length` is what seek reads."""

    resp = client.get(
        "/api/settings",
        headers={"Accept-Encoding": "gzip", "Range": "bytes=0-9"},
     timeout=10.0)

    assert resp.headers.get("content-encoding") is None
    assert resp.headers.get("content-length") == str(len(BIG))


def test_a_text_playlist_on_a_streaming_path_is_left_alone(client: TestClient) -> None:
    """Deleting `_BYPASS` must redden here, not pass silently."""
    resp = client.get(
        "/api/preview/hls/abc/master.m3u8", headers={"Accept-Encoding": "gzip"}
    , timeout=10.0)

    assert resp.headers.get("content-encoding") is None
    assert resp.text.startswith("#EXTM3U")


def test_a_body_the_router_already_encoded_is_not_encoded_again(client: TestClient) -> None:
    """Two Content-Encoding passes would be unreadable; the head decides once."""
    resp = client.get("/api/already-gzipped", headers={"Accept-Encoding": "gzip"}, timeout=10.0)

    assert resp.headers.get("content-encoding") == "gzip"
    assert resp.content == BIG, "a second encoding pass would make the body unreadable"


def test_text_on_a_media_path_is_bypassed_while_text_elsewhere_is_compressed(
    client: TestClient,
) -> None:
    """The `_BYPASS` tuple must be load-bearing, not decoration.

    Emptying it has to redden this arm: both paths serve the same `text/plain`
    body, and only the path may decide.
    """
    media = client.get("/api/previews/ch1/text", headers={"Accept-Encoding": "gzip"}, timeout=10.0)
    other = client.get("/api/other/text", headers={"Accept-Encoding": "gzip"}, timeout=10.0)

    assert media.headers.get("content-encoding") is None
    assert other.headers.get("content-encoding") == "gzip"
    assert other.text == media.text
