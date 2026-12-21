"""The memory-safe HTTP client: size caps, early stop and image shrinking (21 Dec 2026 OOM loop)."""

from __future__ import annotations

import io

import httpx
import pytest
from PIL import Image

from newsroom.snapchat.fetch import (
    FILE_MAX_BYTES,
    PAGE_MAX_BYTES,
    SHRINK_ABOVE_PIXELS,
    CappedClient,
    TooLarge,
)


def _png(w: int, h: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


def _jpeg(w: int, h: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (30, 30, 200)).save(out, "JPEG")
    return out.getvalue()


def _client(handler: httpx.MockTransport) -> CappedClient:
    return CappedClient(transport=handler)


def test_small_responses_pass_through_unchanged() -> None:
    page = b"<html><img src='a.jpg'></html>"
    c = _client(
        httpx.MockTransport(
            lambda r: httpx.Response(200, content=page, headers={"content-type": "text/html"})
        )
    )
    resp = c.get("https://example.com/story")
    assert resp.status_code == 200 and resp.content == page and resp.text.startswith("<html>")
    assert str(resp.url) == "https://example.com/story"


def test_a_declared_huge_file_is_refused_before_reading() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/png", "content-length": str(FILE_MAX_BYTES + 1)},
            content=b"x",
        )

    with pytest.raises(TooLarge):
        _client(httpx.MockTransport(handler)).get("https://example.com/huge.png")


def test_an_undeclared_huge_page_stops_at_the_cap() -> None:
    chunks_read = 0

    def body():  # type: ignore[no-untyped-def]
        nonlocal chunks_read
        for _ in range(100):
            chunks_read += 1
            yield b"a" * (256 * 1024)

    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=body())

    with pytest.raises(TooLarge):
        _client(httpx.MockTransport(handler)).get("https://example.com/endless")
    assert chunks_read <= PAGE_MAX_BYTES // (256 * 1024) + 2


def test_too_large_is_an_http_error_so_callers_just_skip_it() -> None:
    assert issubclass(TooLarge, httpx.HTTPError)


def test_a_big_jpeg_is_shrunk_on_arrival() -> None:
    big = _jpeg(4000, 3000)  # 12 MP
    c = _client(
        httpx.MockTransport(
            lambda r: httpx.Response(200, content=big, headers={"content-type": "image/jpeg"})
        )
    )
    img = Image.open(io.BytesIO(c.get("https://example.com/big.jpg").content))
    assert img.width * img.height <= SHRINK_ABOVE_PIXELS * 1.01
    assert abs(img.width / img.height - 4 / 3) < 0.01


def test_a_giant_png_is_skipped_not_decoded() -> None:
    giant = _png(5000, 3400)  # 17 MP PNG: decoding it whole would cost ~70 MB per copy
    c = _client(
        httpx.MockTransport(
            lambda r: httpx.Response(200, content=giant, headers={"content-type": "image/png"})
        )
    )
    with pytest.raises(TooLarge):
        c.get("https://example.com/still.png")


def test_a_medium_png_keeps_its_transparency_when_shrunk() -> None:
    out = io.BytesIO()
    Image.new("RGBA", (3500, 3000), (0, 0, 0, 0)).save(out, "PNG")
    c = _client(
        httpx.MockTransport(
            lambda r: httpx.Response(200, content=out.getvalue(), headers={"content-type": "image/png"})
        )
    )
    img = Image.open(io.BytesIO(c.get("https://example.com/logo.png").content))
    assert img.mode == "RGBA" and img.width * img.height <= SHRINK_ABOVE_PIXELS * 1.01
