"""Photo checks for Snapchat posts: no low-quality images, no empty margins.

Razan's rules (17-18 Dec 2026): never publish a low-quality photo, and never leave black or blank bands
(letterboxing, dark stage backdrops) at the photo's edges. Deterministic Pillow code, no LLM.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat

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


MIN_SIDE = 64  # px: anything thinner is a tracking pixel, a spacer or a line, never a photo


def light_line_edges(img: Image.Image) -> tuple[int, int, int, int]:
    """Pixels to trim at each edge (left, top, right, bottom) for a thin white line left by a site's bad crop
    (Apple post, 28 Dec 2026). A picture that is itself light at the edge (sky, studio) is left alone."""
    gray = img.convert("L")
    w, h = gray.size
    if min(w, h) < MIN_SIDE:  # nothing to trim on an icon, and the trims could cross each other
        return 0, 0, 0, 0

    def scan(side: int, box_at: Callable[[int], tuple[int, int, int, int]]) -> int:
        limit = max(3, round(side * 0.012))
        for n in range(limit + 1):
            stat = ImageStat.Stat(gray.crop(box_at(n)))
            if stat.mean[0] < 215 or stat.stddev[0] > 18:
                break
        else:
            return 0
        if n == 0:
            return 0
        # one or two rows are half line, half picture: they go too
        after = _mean(gray, box_at(n + 3))
        return n + 2 if after < 150 else 0

    return (
        scan(w, lambda n: (n, 0, n + 1, h)),
        scan(h, lambda n: (0, n, w, n + 1)),
        scan(w, lambda n: (w - n - 1, 0, w - n, h)),
        scan(h, lambda n: (0, h - n - 1, w, h - n)),
    )


def enlarge(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Enlarge and bring the edges back: the blur grows with the enlargement, so the sharpening does too
    (Razan, 29 Dec 2026: "the bot should upscale the images a bit when needed"). No detail is invented."""
    times = max(size[0] / img.width, size[1] / img.height)
    big = img.resize(size, Image.Resampling.LANCZOS)
    return big.filter(ImageFilter.UnsharpMask(radius=max(1.2, 0.9 * times), percent=130, threshold=2))


def crisper(photo: bytes) -> bytes:
    """A framed photo that is big enough but soft (its site enlarged or squeezed it), with firmer edges."""
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    out = io.BytesIO()
    img.filter(ImageFilter.UnsharpMask(radius=1.6, percent=100, threshold=2)).save(
        out, format="JPEG", quality=95, subsampling=0, comment=FRAMED
    )
    return out.getvalue()


def prepare_photo(data: bytes, max_upscale: float = 1.0, *, sharpen: bool = True) -> tuple[bytes, PhotoInfo]:
    """Trim dark edge bands, then make sure the photo covers 1080×1150.

    By default the photo must cover the area without being enlarged. The story agent passes
    ``max_upscale`` (e.g. 2.0): a photo that needs at most that much enlarging is upscaled here with a
    high-quality filter and a light sharpen, rather than left for the browser to stretch. Anything smaller
    raises PhotoError: low-quality images are never published.
    """
    if len(data) > MAX_BYTES:
        raise PhotoError("حجم الصورة كبير جدًا (أكثر من 20 ميغابايت).")
    if is_framed(data):
        return data, PhotoInfo(PHOTO_W, PHOTO_H, (0, 0, 0, 0))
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
    if min(opened.size) < MIN_SIDE:  # a tracking pixel or a line (29 Dec 2026: one stopped a whole send)
        raise PhotoError(f"دقة الصورة منخفضة ({opened.width}×{opened.height}).")
    img: Image.Image = ImageOps.exif_transpose(opened).convert("RGB")
    opened.close()
    shrink = max(PHOTO_W * 2 / img.width, PHOTO_H * 2 / img.height)
    if shrink < 1.0:  # still at least twice the photo area, plenty for trimming margins and cropping
        img = img.resize((round(img.width * shrink), round(img.height * shrink)), Image.Resampling.LANCZOS)
    left, top, right, bottom = dark_band_edges(img)
    if not any((left, top, right, bottom)):
        left, top, right, bottom = light_line_edges(img)
    if any((left, top, right, bottom)):
        img = img.crop((left, top, img.width - right, img.height - bottom))
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    if 1.0 < scale <= max_upscale:
        size = (max(PHOTO_W, round(img.width * scale)), max(PHOTO_H, round(img.height * scale)))
        img = enlarge(img, size) if sharpen else img.resize(size, Image.Resampling.LANCZOS)
        scale = 1.0
    if scale > 1.0:
        raise PhotoError(
            f"دقة الصورة منخفضة ({img.width}×{img.height}). نحتاج صورة لا تقل عن {PHOTO_W}×{PHOTO_H} "
            "بعد قصّ الهوامش، حتى لا تظهر مشوّشة."
        )
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95, subsampling=0)
    return out.getvalue(), PhotoInfo(img.width, img.height, (left, top, right, bottom))


# A photo already cropped to the photo area by the design agent carries this JPEG comment. What it reviewed is
# what is published: no later step may trim, crop or resize it again (ADR A42).
FRAMED = b"balaconah-framed"


def frame_photo(photo: bytes, focus_x: float = 0.5, focus_y: float = 0.5) -> bytes:
    """Crop a photo to exactly the photo area around a focus point (0-1 across and down), marked as final."""
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    cw, ch = min(img.width, round(PHOTO_W / scale)), min(img.height, round(PHOTO_H / scale))
    left = round(min(max(focus_x * img.width - cw / 2, 0), img.width - cw))
    top = round(min(max(focus_y * img.height - ch / 2, 0), img.height - ch))
    img = img.crop((left, top, left + cw, top + ch)).resize((PHOTO_W, PHOTO_H), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95, subsampling=0, comment=FRAMED)
    return out.getvalue()


MIRROR_MAX = 200


def _clean_top(img: Image.Image) -> int:
    """How many rows at the top of a photo hold nothing in focus: the soft background above its subject."""
    top = img.crop((0, 0, PHOTO_W, MIRROR_MAX)).convert("L").filter(ImageFilter.GaussianBlur(1))
    edges = top.filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v > 14 else 0)
    share = edges.crop((4, 0, PHOTO_W - 4, MIRROR_MAX)).resize((1, MIRROR_MAX), Image.Resampling.BOX)
    return next((y for y in range(2, MIRROR_MAX - 2) if int(share.getpixel((0, y))) > 1), MIRROR_MAX)  # type: ignore[arg-type]


def _mirrored_up(img: Image.Image, by: int) -> bytes | None:
    clean = _clean_top(img)
    if clean < 16:  # something in focus touches the edge and would be seen twice
        return None
    strip = img.crop((0, 0, PHOTO_W, min(clean, by))).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    flipped = strip.resize((PHOTO_W, by), Image.Resampling.BICUBIC)
    blurred = flipped.filter(ImageFilter.GaussianBlur(28))
    fade = Image.linear_gradient("L").resize(
        (PHOTO_W, by)
    )  # the join is the photo itself, the top is blurred
    out = Image.new("RGB", img.size)
    out.paste(Image.composite(flipped, blurred, fade), (0, 0))
    out.paste(img.crop((0, 0, PHOTO_W, PHOTO_H - by)), (0, by))
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=95, subsampling=0, comment=FRAMED)
    return buf.getvalue()


def lower_photo(photo: bytes, by: int, max_change: int = 26) -> bytes | None:
    """A framed photo with its subject moved down: the background at its top edge is continued upwards, so
    writing on the subject clears Snapchat's buttons. A plain edge (sky, wall, studio) is stretched; a soft,
    out-of-focus one is mirrored and blurred more the higher it goes, up to MIRROR_MAX pixels (a Jahez courier
    lost his place to a logo over the name on his cap, 1 Jan 2027). None when the join would show."""
    by = min(max(by, 0), 400)
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    if by == 0 or img.size != (PHOTO_W, PHOTO_H):
        return None
    edge = img.crop((0, 0, PHOTO_W, 8))
    row = edge.resize((36, 1), Image.Resampling.BOX)
    steps = ImageChops.difference(row.crop((1, 0, 36, 1)), row.crop((0, 0, 35, 1)))
    grain = max(ImageStat.Stat(edge.convert("L").resize((270, 2), Image.Resampling.BOX)).stddev)
    if max(hi for _, hi in steps.getextrema()) > max_change or grain > 40:  # type: ignore[misc]
        return _mirrored_up(img, min(by, MIRROR_MAX))
    out = Image.new("RGB", img.size)
    out.paste(row.resize((PHOTO_W, by), Image.Resampling.BICUBIC), (0, 0))
    out.paste(img.crop((0, 0, PHOTO_W, PHOTO_H - by)), (0, by))
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=95, subsampling=0, comment=FRAMED)
    return buf.getvalue()


def mark_framed(photo: bytes) -> bytes:
    """Mark a photo that is already exactly the photo area (e.g. after a tweet card was laid over it)."""
    return photo if is_framed(photo) else frame_photo(photo)


def is_framed(data: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return img.info.get("comment") == FRAMED and img.size == (PHOTO_W, PHOTO_H)
    except Exception:  # noqa: BLE001 - not a readable image
        return False


def enlargement(data: bytes) -> float:
    """How much a downloaded picture must be enlarged to fill the photo area; 1.0 when it is big enough."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            return max(1.0, PHOTO_W / img.width, PHOTO_H / img.height)
    except Exception:  # noqa: BLE001
        return 1.0


SHARP = 0.38  # ``detail`` of a sharp picture; the same picture enlarged 1.5 times measures about 0.29
BLURRY = 0.27  # and enlarged about twice, whoever enlarged it


def detail(data: bytes) -> float:
    """How much fine detail a picture really has once it fills the photo area, whatever its size in pixels:
    a site can enlarge a small photo itself, or compress a big one until it is soft (29 Dec 2026). It is the
    share of its texture that is lost at two thirds of the size: about 0.4 to 0.65 for a sharp photo, also one
    with a blurred background."""
    img = Image.open(io.BytesIO(frame_photo(prepare_photo(data, max_upscale=8.0, sharpen=False)[0]))).convert(
        "L"
    )

    def lost(times: float) -> float:
        small = img.resize((round(img.width / times), round(img.height / times)), Image.Resampling.LANCZOS)
        back = small.resize(img.size, Image.Resampling.BICUBIC)
        return ImageStat.Stat(ImageChops.difference(img, back)).rms[0]

    texture = lost(3.0)
    return lost(1.5) / texture if texture > 0.5 else 1.0  # a plain graphic has nothing to be soft


def is_soft(data: bytes) -> bool:
    try:
        return enlargement(data) > 1.5 or detail(data) < SHARP
    except PhotoError:
        return True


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


def logos_card(logos: list[bytes]) -> bytes:
    """Prepared logos in place of the photo: big, one under the other on white, below Snapchat's top band.
    Each is only scaled, never distorted, and all get the same room."""
    top, bottom, gap = SNAP_SAFE_TOP + 40, PHOTO_H - 60, 50
    room = (bottom - top - gap * (len(logos) - 1)) // len(logos)
    card = Image.new("RGB", (PHOTO_W, PHOTO_H), (255, 255, 255))
    for i, data in enumerate(logos):
        img = Image.open(io.BytesIO(data)).convert("RGBA")
        scale = min(640 / img.width, min(room, 260) / img.height, 3.0)
        size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
        img = img.resize(size, Image.Resampling.LANCZOS)
        y = top + i * (room + gap) + (room - img.height) // 2
        card.paste(img, ((PHOTO_W - img.width) // 2, y), img)
    out = io.BytesIO()
    card.save(out, format="JPEG", quality=95)
    return out.getvalue()


def logo_row_count(data: bytes) -> int:
    """How many logos a ``logo_row`` PNG holds; 0 for a single logo."""
    try:
        info = Image.open(io.BytesIO(data)).info
    except Exception:  # noqa: BLE001
        return 0
    value = str(info.get(LOGO_ROW_KEY, "0"))
    return int(value) if value.isdigit() else 0


LOGO_SIZE_KEY = "balaconah-logo-size"


def big_logo(data: bytes) -> bytes:
    """The same logo (or row of logos) marked to be shown in a bigger box, for «كبّر الشعار» (27 Dec 2026)."""
    from PIL import PngImagePlugin

    img = Image.open(io.BytesIO(prepare_logo(data)))
    meta = PngImagePlugin.PngInfo()
    if (count := logo_row_count(data)) > 1:
        meta.add_text(LOGO_ROW_KEY, str(count))
    meta.add_text(LOGO_SIZE_KEY, "big")
    out = io.BytesIO()
    img.save(out, format="PNG", pnginfo=meta)
    return out.getvalue()


def normal_logo(data: bytes) -> bytes:
    """The same logo without the mark of ``big_logo``."""
    from PIL import PngImagePlugin

    img = Image.open(io.BytesIO(data))
    meta = PngImagePlugin.PngInfo()
    if (count := logo_row_count(data)) > 1:
        meta.add_text(LOGO_ROW_KEY, str(count))
    img.info.clear()
    out = io.BytesIO()
    img.save(out, format="PNG", pnginfo=meta)
    return out.getvalue()


def is_big_logo(data: bytes) -> bool:
    try:
        return str(Image.open(io.BytesIO(data)).info.get(LOGO_SIZE_KEY, "")) == "big"
    except Exception:  # noqa: BLE001
        return False


def _tile_colour(img: Image.Image) -> tuple[int, int, int] | None:
    """The colour behind a logo that comes on its own coloured tile (an app icon); None for one on white or on
    nothing. The middle of all four sides must have that colour."""
    w, h = img.size
    spots = [(w // 2, 1), (w // 2, h - 2), (1, h // 2), (w - 2, h // 2)]
    seen = [img.getpixel((min(max(x, 0), w - 1), min(max(y, 0), h - 1))) for x, y in spots]
    first = seen[0]
    if not isinstance(first, tuple):
        return None
    for p in seen:
        if not isinstance(p, tuple) or p[3] < 250 or max(abs(p[i] - first[i]) for i in range(3)) > 24:
            return None
    return None if min(first[:3]) > 240 else (int(first[0]), int(first[1]), int(first[2]))


def is_badge(logo: bytes) -> bool:
    """True for an app icon or a small mark inside a circle or square: about square, with the shape's own
    colour in the middle of all four sides."""
    try:
        img = Image.open(io.BytesIO(logo)).convert("RGBA")
    except Exception:  # noqa: BLE001
        return False
    return 0.9 < img.width / img.height < 1.1 and _tile_colour(img) is not None


def without_tile(logo: bytes) -> bytes | None:
    """A logo taken off its coloured tile, for «الشعار بدون خلفية» (27 Dec 2026). A white mark on a one-colour
    tile is drawn in the tile's colour, as brands themselves do on white paper: the black X, not a white one
    that would vanish in the white box. None when the tile and the mark can't be told apart cleanly."""
    if logo_row_count(logo) > 1:
        return None
    img = Image.open(io.BytesIO(logo)).convert("RGBA")
    tile = _tile_colour(img)
    w, h = img.size
    corner = img.getpixel((round(w * 0.1), round(h * 0.1)))
    if tile is None or not isinstance(corner, tuple) or corner[3] < 250:
        return None  # a round crest or badge: its ring is part of the logo
    diff = ImageChops.difference(img.convert("RGB"), Image.new("RGB", img.size, tile))
    r, g, b = diff.split()
    far = ImageChops.lighter(ImageChops.lighter(r, g), b)  # how unlike the tile each pixel is
    # Only what lies inside the tile: with a rounded tile the empty corners are not part of the mark.
    far = ImageChops.multiply(far, img.getchannel("A").filter(ImageFilter.MinFilter(3)))
    mark = far.point(lambda v: 255 if v > 96 else 0)
    share = ImageStat.Stat(mark).mean[0] / 255
    if not 0.01 < share < 0.8:
        return None
    colour = ImageStat.Stat(img.convert("RGB"), mask=mark).mean
    if min(colour) > 225:  # a white mark
        shape = far.point(lambda v: min(255, round(v * 255 / max(1, 255 - min(tile)))))
        out_img = Image.new("RGBA", img.size, (*tile, 0))
        out_img.putalpha(shape)
    else:
        out_img = img.copy()
        out_img.putalpha(far.point(lambda v: min(255, v * 3)))
    out = io.BytesIO()
    out_img.save(out, format="PNG")
    try:
        return prepare_logo(out.getvalue())
    except PhotoError:
        return None


def prepare_logo(data: bytes) -> bytes:
    """Trim the transparent or white margin around a logo so it fills its white box; returns PNG.

    A ``logo_row`` is returned as it is: re-saving it dropped the count of its logos, so the template drew
    two logos squeezed into one small box (AppLovin and Criteo, 22 Dec 2026)."""
    if logo_row_count(data) > 1 or is_big_logo(data):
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
