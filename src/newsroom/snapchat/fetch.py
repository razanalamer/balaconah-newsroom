"""An HTTP client that can't run the 512 MB Render instance out of memory.

On 21 Dec 2026 one tweet link (OpenAI's Voyager post) crashed the service again and again: the article
it links to carries 3840px PNG/WebP stills, and each was downloaded whole and decoded to full size. This
client reads every response as a stream and stops at a byte cap (pages 3 MB, files 15 MB), and shrinks a
big image right after download, so code further on only ever sees a modest picture. Huge images that
can't be decoded cheaply (PNG, WebP, GIF beyond 16 MP) are skipped as if the download had failed.
"""

from __future__ import annotations

import io
from typing import Any

import httpx
from PIL import Image

PAGE_MAX_BYTES = 3 * 1024 * 1024
FILE_MAX_BYTES = 15 * 1024 * 1024
SHRINK_ABOVE_PIXELS = 8_000_000  # anything bigger is downscaled to about this many pixels on arrival
REFUSE_UNREDUCED_PIXELS = 16_000_000  # non-JPEG images can't be decoded at a reduced size: skip them
REFUSE_PIXELS = 60_000_000

# A last safety net for any Image.open elsewhere: Pillow refuses images over twice this many pixels.
Image.MAX_IMAGE_PIXELS = REFUSE_PIXELS // 2

_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/rss", "application/atom")


class TooLarge(httpx.RequestError):
    """The response was bigger than this client is willing to hold in memory."""


def _cap_for(content_type: str) -> int:
    return PAGE_MAX_BYTES if content_type.startswith(_TEXT_TYPES) else FILE_MAX_BYTES


def shrink_image(data: bytes, content_type: str) -> bytes:
    """Downscale a big raster image to about SHRINK_ABOVE_PIXELS; refuse one too big to decode safely.

    Small images, SVGs and anything Pillow can't read come back unchanged (later code decides what to do
    with them).
    """
    if "svg" in content_type:
        return data
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        fmt = img.format
    except Exception:  # noqa: BLE001 - not an image Pillow knows: leave it to the caller
        return data
    pixels = w * h
    if pixels > REFUSE_PIXELS or (fmt != "JPEG" and pixels > REFUSE_UNREDUCED_PIXELS):
        raise TooLarge(f"image too large to decode safely ({w}x{h} {fmt})")
    if pixels <= SHRINK_ABOVE_PIXELS:
        return data
    scale = (SHRINK_ABOVE_PIXELS / pixels) ** 0.5
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    try:
        if fmt == "JPEG":
            img.draft("RGB", size)  # decode at 1/2, 1/4 or 1/8 size: a fraction of the memory
        img.load()
        small = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") and fmt != "JPEG" else "RGB")
        small = small.resize(size, Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if small.mode == "RGBA":
            small.save(out, format="PNG")
        else:
            small.save(out, format="JPEG", quality=92)
        return out.getvalue()
    except Exception:  # noqa: BLE001 - a broken image is the caller's problem, unchanged
        return data
    finally:
        img.close()


class CappedClient(httpx.Client):
    """httpx.Client whose GET streams the body, stops at a size cap and shrinks big images."""

    def get(self, url: httpx.URL | str, **kwargs: Any) -> httpx.Response:
        with self.stream("GET", url, **kwargs) as resp:
            ctype = resp.headers.get("content-type", "").lower()
            cap = _cap_for(ctype)
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > cap:
                raise TooLarge(f"{url} is {declared} bytes (cap {cap})", request=resp.request)
            buf = bytearray()
            for chunk in resp.iter_bytes():
                buf.extend(chunk)
                if len(buf) > cap:
                    raise TooLarge(f"{url} is over {cap} bytes", request=resp.request)
            body = bytes(buf)
        if resp.status_code == 200 and ctype.startswith("image/"):
            body = shrink_image(body, ctype)
        headers = [
            (k, v)
            for k, v in resp.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length")
        ]
        return httpx.Response(
            resp.status_code, headers=headers, content=body, request=resp.request, extensions=resp.extensions
        )
