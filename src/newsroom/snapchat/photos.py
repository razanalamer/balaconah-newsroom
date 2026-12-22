"""Photo checks for Snapchat posts: no low-quality images, no empty margins.

Razan's rules (17-18 Dec 2026): never publish a low-quality photo, and never leave black or blank bands
(letterboxing, dark stage backdrops) at the photo's edges. Deterministic Pillow code, no LLM.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image, ImageFilter, ImageOps, ImageStat

# The photo area of the template (design.py / base.css): the image is scaled to cover it.
PHOTO_W, PHOTO_H = 1080, 1150
# Snapchat's own buttons sit over the top 192px of the story: no text may appear there (Razan, 19 Dec 2026).
SNAP_SAFE_TOP = 192
MAX_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 60_000_000
# PNG/WebP/GIF can't be decoded at a reduced size like JPEG: a 30-megapixel PNG takes ~120 MB as RGBA and
# twice that while converting. An OpenAI page's giant PNG ran the 512 MB service out of memory, 21 Dec 2026.
MAX_PIXELS_UNREDUCED = 16_000_000
WORK_SIDE = 2 * PHOTO_H  # decode target for draft(); JPEG keeps at least this on the short side
# A picture the TEAM chose (uploaded in «تعديل» or attached to a thread reply) is enlarged up to 4× with
# LANCZOS + a light sharpen instead of being refused (Razan, 20 Dec 2026: "can't it fix the quality
# automatically?"). Pictures the agent finds on its own keep the stricter ``max_photo_upscale``.
UPLOAD_UPSCALE = 4.0


class PhotoError(ValueError):
    """The photo can't be used; the message is shown to the editor in Slack, in Arabic."""


@dataclass(frozen=True)
class PhotoInfo:
    width: int
    height: int
    trimmed: Box  # pixels removed from (left, top, right, bottom)


Box = tuple[int, int, int, int]


def _mean(img: Image.Image, box: Box) -> float:
    return float(ImageStat.Stat(img.crop(box)).mean[0])


def dark_band_edges(img: Image.Image, step: int = 2, max_fraction: float = 0.35) -> Box:
    """Pixels of dark margin on each edge (left, top, right, bottom).

    A margin is a dark strip (mean brightness under 40) that ends in a sharp jump to a bright picture,
    like the black stage above a signing photo or a letterbox bar. Dark backgrounds that fade gradually
    into the subject (a product shot on black, a dark graphic) are part of the picture and are kept.
    """
    gray = img.convert("L")
    w, h = gray.size

    def scan(limit: int, box_at: Callable[[int], Box]) -> int:
        n, total = 0, 0.0
        while n + step <= limit and (m := _mean(gray, box_at(n))) < 40:
            total += m
            n += step
        if n == 0:
            return 0
        band = total / (n // step)
        after = sum(_mean(gray, box_at(n + k)) for k in range(0, 8, step)) / (8 // step)
        return n if after - band >= 80 else 0

    max_x, max_y = int(w * max_fraction), int(h * max_fraction)
    left = scan(max_x, lambda n: (n, 0, n + step, h))
    right = scan(max_x, lambda n: (w - n - step, 0, w - n, h))
    top = scan(max_y, lambda n: (0, n, w, n + step))
    bottom = scan(max_y, lambda n: (0, h - n - step, w, h - n))
    return left, top, right, bottom


def prepare_photo(data: bytes, max_upscale: float = 1.0) -> tuple[bytes, PhotoInfo]:
    """Trim dark edge bands, then make sure the photo covers 1080×1150.

    By default the photo must cover the area without being enlarged. The story agent passes
    ``max_upscale`` (e.g. 2.0): a photo that needs at most that much enlarging is upscaled here with a
    high-quality filter and a light sharpen, rather than left for the browser to stretch. Anything smaller
    raises PhotoError: low-quality images are never published.
    """
    if len(data) > MAX_BYTES:
        raise PhotoError("حجم الصورة كبير جدًا (أكثر من 20 ميغابايت).")
    try:
        opened = Image.open(io.BytesIO(data))
        if opened.width * opened.height > MAX_PIXELS:
            raise PhotoError("أبعاد الصورة كبيرة جدًا.")
        if opened.format != "JPEG" and opened.width * opened.height > MAX_PIXELS_UNREDUCED:
            raise PhotoError("أبعاد الصورة كبيرة جدًا.")
        # Decode big JPEGs at a reduced size: Render's 512 MB instances ran out of memory on 6000px originals.
        opened.draft("RGB", (WORK_SIDE, WORK_SIDE))
        opened.load()
    except PhotoError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PhotoError("تعذّر فتح الصورة. تأكد أن الملف صورة JPG أو PNG.") from exc
    img: Image.Image = ImageOps.exif_transpose(opened).convert("RGB")
    opened.close()
    shrink = max(PHOTO_W * 2 / img.width, PHOTO_H * 2 / img.height)
    if shrink < 1.0:  # still at least twice the photo area, plenty for trimming margins and cropping
        img = img.resize((round(img.width * shrink), round(img.height * shrink)), Image.Resampling.LANCZOS)
    left, top, right, bottom = dark_band_edges(img)
    if any((left, top, right, bottom)):
        img = img.crop((left, top, img.width - right, img.height - bottom))
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    if 1.0 < scale <= max_upscale:
        size = (max(PHOTO_W, round(img.width * scale)), max(PHOTO_H, round(img.height * scale)))
        img = img.resize(size, Image.Resampling.LANCZOS).filter(
            ImageFilter.UnsharpMask(radius=1.2, percent=60, threshold=2)
        )
        scale = 1.0
    if scale > 1.0:
        raise PhotoError(
            f"دقة الصورة منخفضة ({img.width}×{img.height}). نحتاج صورة لا تقل عن {PHOTO_W}×{PHOTO_H} "
            "بعد قصّ الهوامش، حتى لا تظهر مشوّشة."
        )
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue(), PhotoInfo(img.width, img.height, (left, top, right, bottom))


def top_band(photo: bytes, height: int = SNAP_SAFE_TOP + 48) -> bytes:
    """The strip of a prepared photo that lands under Snapchat's top buttons, as a small JPEG.

    Mirrors the template's ``background-size: cover; background-position: center`` crop to 1080×1150, then
    keeps the top ``height`` px (the 192px safe zone plus a little room for letters that cross its edge).
    """
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    w, h = img.width * scale, img.height * scale
    left, top = (w - PHOTO_W) / 2 / scale, (h - PHOTO_H) / 2 / scale
    band = img.crop((round(left), round(top), round(left + PHOTO_W / scale), round(top + height / scale)))
    band = band.resize((PHOTO_W, height), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    band.save(out, format="JPEG", quality=85)
    return out.getvalue()


def fit_photo(data: bytes) -> bytes:
    """Show a whole picture (a graphic, a before/after of two logos) instead of cropping it to the photo
    area: pad it with its own edge colour to the area's shape, with the top band under Snapchat's buttons
    left plain (Razan, 19 Dec 2026: "the logos aren't clear"). Returns JPEG for ``prepare_photo``."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    colour = _edge_colour(img)
    aspect = PHOTO_W / PHOTO_H
    if w / h > aspect:  # wide: add room above and below
        cw, ch = w, round(w / aspect)
    else:
        cw, ch = round(h * aspect), h
    min_top = round((SNAP_SAFE_TOP + 40) / PHOTO_H * ch)
    top = max((ch - h) // 2, min(min_top, ch - h))
    canvas = Image.new("RGB", (cw, ch), colour)
    canvas.paste(img, ((cw - w) // 2, top))
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=95)
    return out.getvalue()


def plain_background(data: bytes, tolerance: int = 24, share: float = 0.9) -> bool:
    """True for a graphic on a plain background (logos side by side, a poster on white): most of its edge
    is one colour. Such a picture is shown whole by enlarging its content on that colour, not by padding
    it with bands (Razan, 22 Dec 2026)."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    colour = _edge_colour(img)
    w, h = img.size
    px = img.load()
    assert px is not None
    edge: list[tuple[int, int, int]] = [px[x, y] for x in range(0, w, max(1, w // 40)) for y in (0, h - 1)]  # type: ignore[misc]
    edge += [px[x, y] for y in range(0, h, max(1, h // 40)) for x in (0, w - 1)]  # type: ignore[misc]
    close = sum(1 for c in edge if max(abs(c[i] - colour[i]) for i in range(3)) <= tolerance)
    return close >= share * len(edge)


def bands_needed(data: bytes) -> float:
    """How much of the photo area ``fit_photo`` would fill with padding to show this picture whole."""
    with Image.open(io.BytesIO(data)) as img:
        w, h = img.size
    aspect = PHOTO_W / PHOTO_H
    return 1 - (w / h) / aspect if w / h < aspect else 1 - aspect / (w / h)


def _edge_colour(img: Image.Image) -> tuple[int, int, int]:
    w, h = img.size
    px = img.load()
    assert px is not None
    edge: list[tuple[int, int, int]] = [px[x, y] for x in range(0, w, max(1, w // 20)) for y in (0, h - 1)]  # type: ignore[misc]
    edge += [px[x, y] for y in range(0, h, max(1, h // 20)) for x in (0, w - 1)]  # type: ignore[misc]
    r, g, b = (sorted(c[i] for c in edge)[len(edge) // 2] for i in range(3))
    return r, g, b


def _main_block(img: Image.Image, bg: tuple[int, int, int]) -> Image.Image:
    """The biggest piece of content in a picture: its tallest run of rows that differ from the
    background (a logo, without the small "old"/"new" label under it)."""
    mask = _difference(img, bg).point(lambda v: 255 if v > 40 else 0)
    box = mask.getbbox()
    if not box:
        return img
    rows = [any(mask.getpixel((x, y)) for x in range(box[0], box[2], 4)) for y in range(img.height)]
    best, start = (0, 0), None
    for y, on in enumerate([*rows, False]):
        if on and start is None:
            start = y
        elif not on and start is not None:
            if y - start > best[1] - best[0]:
                best = (start, y)
            start = None
    top, bottom = best
    cols = mask.crop((0, top, img.width, bottom)).getbbox() or (0, 0, img.width, 0)
    return img.crop((cols[0], top, cols[2], bottom))


def _difference(img: Image.Image, bg: tuple[int, int, int]) -> Image.Image:
    from PIL import ImageChops

    return ImageChops.difference(img, Image.new("RGB", img.size, bg)).convert("L")


def before_after(data: bytes) -> bytes:
    """Razan's rebrand layout (19 Dec 2026, from her example): the old logo on top, the new one below,
    split by a thin line with a chevron, on the picture's own background, with the top band plain.
    Takes a side-by-side picture (old on the left, new on the right). Returns JPEG for ``prepare_photo``."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    bg = _edge_colour(img)
    old = _main_block(img.crop((0, 0, img.width // 2, img.height)), bg)
    new = _main_block(img.crop((img.width // 2, 0, img.width, img.height)), bg)
    cw, ch = PHOTO_W * 2, PHOTO_H * 2
    canvas = Image.new("RGB", (cw, ch), bg)
    top = (SNAP_SAFE_TOP + 80) * 2
    slot_h = (ch - top - 160) // 2 - 60
    line_y = top + slot_h + 60
    for logo, y0 in ((old, top), (new, line_y + 60)):
        scale = min(cw * 0.62 / logo.width, slot_h * 0.8 / logo.height)
        logo = logo.resize(
            (max(1, round(logo.width * scale)), max(1, round(logo.height * scale))), Image.Resampling.LANCZOS
        )
        canvas.paste(logo, ((cw - logo.width) // 2, y0 + (slot_h - logo.height) // 2))
    from PIL import ImageDraw

    lum = sum(bg) / 3
    shift = 60 if lum < 128 else -40
    line = (*(min(255, max(0, c + shift)) for c in bg),)
    draw = ImageDraw.Draw(canvas)
    mid, chev = cw // 2, 44
    draw.line(
        [(0, line_y), (mid - chev, line_y), (mid, line_y + chev), (mid + chev, line_y), (cw, line_y)],
        fill=line,
        width=10,
    )
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=95)
    return out.getvalue()


def visible_photo(photo: bytes, side: int = 768) -> bytes:
    """What readers will actually see of a prepared photo: the template's ``background-size: cover`` crop
    to 1080×1150, centred, as a small JPEG. Photo checks look at this, so words the crop cuts are caught."""
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    cw, ch = PHOTO_W / scale, PHOTO_H / scale
    left, top = (img.width - cw) / 2, (img.height - ch) / 2
    img = img.crop((round(left), round(top), round(left + cw), round(top + ch)))
    img.thumbnail((side, side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return out.getvalue()


def preview_jpeg(photo: bytes, side: int = 768) -> bytes:
    """A small JPEG of the whole photo, enough for Claude to see who or what it shows."""
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    img.thumbnail((side, side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return out.getvalue()


# A row of logos for a story about several companies or clubs (Razan, 19 Dec 2026): one white tile per
# logo, each the height of the single-logo tile, side by side from the photo's bottom-left corner.
# Tiles grew to 260x150 on 22 Dec 2026 (Razan: with more than one brand, both logos should be bigger).
ROW_CELL_W, ROW_CELL_H, ROW_SCALE = 260, 150, 2
LOGO_ROW_KEY = "balaconah-logo-row"


def logo_row(logos: list[bytes]) -> bytes:
    """Draw prepared logos (``prepare_logo``) side by side on white, first on the right, with thin dividers;
    returns PNG.

    The PNG carries how many logos it holds (text chunk ``balaconah-logo-row``), so the template can size
    its tile; the bytes are stored in the post's ``company_logo`` like a single logo.
    """
    from PIL import PngImagePlugin

    cw, ch = ROW_CELL_W * ROW_SCALE, ROW_CELL_H * ROW_SCALE
    pad_x, pad_y = 22 * ROW_SCALE, 18 * ROW_SCALE
    row = Image.new("RGB", (cw * len(logos), ch), (255, 255, 255))
    for i, data in enumerate(logos):
        img = Image.open(io.BytesIO(data)).convert("RGBA")
        img.thumbnail((cw - 2 * pad_x, ch - 2 * pad_y), Image.Resampling.LANCZOS)
        x = (len(logos) - 1 - i) * cw + (cw - img.width) // 2  # right to left, like the Arabic copy
        row.paste(img, (x, (ch - img.height) // 2), img)
        if i:
            row.paste((220, 220, 218), (i * cw - 1, 30 * ROW_SCALE, i * cw + 1, ch - 30 * ROW_SCALE))
    meta = PngImagePlugin.PngInfo()
    meta.add_text(LOGO_ROW_KEY, str(len(logos)))
    out = io.BytesIO()
    row.save(out, format="PNG", pnginfo=meta)
    return out.getvalue()


def logo_row_count(data: bytes) -> int:
    """How many logos a ``logo_row`` PNG holds; 0 for a single logo."""
    try:
        info = Image.open(io.BytesIO(data)).info
    except Exception:  # noqa: BLE001
        return 0
    value = str(info.get(LOGO_ROW_KEY, "0"))
    return int(value) if value.isdigit() else 0


def prepare_logo(data: bytes) -> bytes:
    """Trim the transparent or white margin around a logo so it fills its white box; returns PNG.

    A ``logo_row`` is returned as it is: re-saving it dropped the count of its logos, so the template drew
    two logos squeezed into one small box (AppLovin and Criteo, 22 Dec 2026)."""
    if logo_row_count(data) > 1:
        return data
    try:
        opened = Image.open(io.BytesIO(data))
        if opened.width * opened.height > MAX_PIXELS_UNREDUCED:
            raise PhotoError("الشعار كبير جدًا.")
        opened.load()
    except PhotoError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PhotoError("تعذّر فتح الشعار. استخدم ملف PNG أو JPG.") from exc
    img: Image.Image = opened.convert("RGBA")
    alpha_box = img.getchannel("A").getbbox()
    if alpha_box:
        img = img.crop(alpha_box)
    white = Image.new("RGBA", img.size, (255, 255, 255, 255))
    diff = ImageOps.invert(Image.alpha_composite(white, img).convert("L"))
    box = diff.point(lambda v: 255 if v > 12 else 0).getbbox()
    if box:
        img = img.crop(box)
    if max(img.size) < 200:
        raise PhotoError("الشعار صغير جدًا. نحتاج شعارًا بعرض 200 بكسل على الأقل.")
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def dhash(photo: bytes, size: int = 8) -> int:
    """A 64-bit difference hash: two versions of the same picture (other size, crop margin or JPEG
    quality) get hashes a few bits apart."""
    img = Image.open(io.BytesIO(photo)).convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
    px = img.tobytes()
    bits = 0
    for y in range(size):
        for x in range(size):
            bits = (bits << 1) | (px[y * (size + 1) + x] > px[y * (size + 1) + x + 1])
    return bits


def looks_same(a: bytes, b: bytes, max_bits: int = 10) -> bool:
    """True when ``a`` and ``b`` are the same picture (the team said «ما تغير شي» when the bot swapped a
    photo for another copy of it, 20 Dec 2026)."""
    try:
        return bin(dhash(a) ^ dhash(b)).count("1") <= max_bits
    except Exception:  # noqa: BLE001 - an unreadable image is not "the same"
        return False
