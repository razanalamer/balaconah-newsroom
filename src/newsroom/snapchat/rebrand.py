"""The rebrand ("new identity") photo: Razan's fixed template (19 Dec 2026, from her reference posts).

Light off-white background, the OLD logo centred in the upper half, a thin beige divider with a small
downward chevron, the NEW logo centred below. The post's beige text area follows, as on every post.

The logos are the source's own pixels (the tweet's or article's images). They are cut out whole and only
ever scaled UNIFORMLY: never stretched, squashed, recoloured, redrawn or regenerated (Razan: "we should
NEVER distort the logos"). When the two logos can't be cut out cleanly, nothing is made and the caller
says so, rather than publishing a cut or guessed logo.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Sequence
from typing import Literal

import httpx
import structlog
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from newsroom.snapchat.photos import PHOTO_H, PHOTO_W, SNAP_SAFE_TOP, preview_jpeg

log = structlog.get_logger()

BG = (244, 244, 243)  # the references' off-white
LINE = (236, 229, 216)  # their beige divider
SCALE = 2  # drawn at twice the photo area
MAX_UPSCALE = 3.0  # a small source logo is not blown up beyond this (it would look soft)


class RebrandError(Exception):
    """The old and new logos could not be cut out whole (told to the team in Arabic)."""


class RebrandLayout(BaseModel):
    layout: Literal["two_images", "side_by_side", "stacked", "none"] = Field(
        description="two_images = one image shows the old logo and another the new one. side_by_side / "
        "stacked = ONE image shows both logos next to each other / one above the other. none = the images "
        "don't show both the old and the new logo."
    )
    image: int = Field(
        description="two_images: the number of the image with the OLD logo. Otherwise: the number of the "
        "image that shows both logos. 1-based."
    )
    new_image: int = Field(
        default=0, description="two_images only: the number of the image with the NEW logo."
    )
    old_side: Literal["left", "right", "top", "bottom"] = Field(
        default="right", description="side_by_side / stacked: where the OLD logo is in that image."
    )
    old_box: list[float] = Field(
        default_factory=list,
        description="The box around the OLD logo in its image: [left, top, right, bottom], each in percent "
        "(0-100) of the image's width or height. The whole logo with its small print, a little loose; "
        "without labels (قبل/بعد, old/new), arrows, titles or another outlet's name.",
    )
    new_box: list[float] = Field(
        default_factory=list, description="The box around the NEW logo in its image, in the same way."
    )


LAYOUT_PROMPT = """These images come from a news story about a brand changing its visual identity (logo).
Say where the OLD logo and the NEW logo are. Look at labels such as قديم/جديد, السابق/الجديد, old/new,
arrows, or the order the story describes; in Arabic graphics the old logo is often on the RIGHT.
When two separate images each show one logo of the same brand (no labels), they are the old and the new logo
in the order the story shows them: image 1 the OLD, image 2 the NEW (layout two_images). Answer none only when
the images really don't show two different logos of the brand."""


def _open(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.draft("RGB", (2400, 2400))
    if "A" not in img.getbands() and "transparency" not in img.info:
        return img.convert("RGB")
    # A logo file on nothing: black pixels hide under the transparent ones, so it is laid on white, or on
    # black when the logo itself is white.
    rgba = img.convert("RGBA")
    solid = rgba.getchannel("A").point(lambda a: 255 if a > 128 else 0)
    white_logo = ImageStat.Stat(rgba.convert("L"), mask=solid).mean[0] > 225 if solid.getbbox() else False
    back = (20, 20, 20, 255) if white_logo else (255, 255, 255, 255)
    return Image.alpha_composite(Image.new("RGBA", rgba.size, back), rgba).convert("RGB")


def _edge_colour(img: Image.Image) -> tuple[int, int, int]:
    w, h = img.size
    px = img.load()
    assert px is not None
    edge: list[tuple[int, int, int]] = [px[x, y] for x in range(0, w, max(1, w // 40)) for y in (1, h - 2)]  # type: ignore[misc]
    edge += [px[x, y] for y in range(0, h, max(1, h // 40)) for x in (1, w - 2)]  # type: ignore[misc]
    r, g, b = (sorted(c[i] for c in edge)[len(edge) // 2] for i in range(3))
    return r, g, b


def _mask(img: Image.Image, bg: tuple[int, int, int]) -> Image.Image:
    diff = ImageChops.difference(img, Image.new("RGB", img.size, bg)).convert("L")
    return diff.point(lambda v: 255 if v > 36 else 0)


def _profile(mask: Image.Image, axis: Literal["x", "y"]) -> list[int]:
    """For each column (x) or row (y): how much content sits on it (0 = none)."""
    w, h = mask.size
    small = mask.resize((w, 1) if axis == "x" else (1, h), Image.Resampling.BOX)
    return list(small.tobytes())


def _runs(prof: list[int]) -> list[tuple[int, int]]:
    runs, start = [], None
    for i, v in enumerate([*prof, 0]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            runs.append((start, i))
            start = None
    return runs


def _split(prof: list[int]) -> int | None:
    """Where to cut between two logos: the empty gap that leaves the most content on its lighter side (an
    arrow between the logos makes two gaps; either works, the arrow is dropped later). None when no gap is
    wide enough or one side would hold almost nothing."""
    runs = _runs(prof)
    if len(runs) < 2:
        return None
    total = runs[-1][1] - runs[0][0]
    best: tuple[float, int] | None = None
    for i in range(len(runs) - 1):
        gap = runs[i + 1][0] - runs[i][1]
        if gap < 0.03 * total:
            continue
        cut = (runs[i][1] + runs[i + 1][0]) // 2
        left, right = sum(prof[:cut]), sum(prof[cut:])
        if min(left, right) < 0.2 * max(left, right):
            continue
        if best is None or min(left, right) > best[0]:
            best = (min(left, right), cut)
    return best[1] if best else None


def _drop_inner_bits(
    img: Image.Image, bg: tuple[int, int, int], axis: Literal["x", "y"], inner_end: bool
) -> Image.Image:
    """Remove a small separate piece on the side facing the other logo (an arrow or a "→" between them).
    Only a piece far from the logo and much lighter than it goes; dots and small print near a logo stay."""
    prof = _profile(_mask(img, bg), axis)
    runs = _runs(prof)
    if len(runs) < 2:
        return img
    extent = runs[-1][1] - runs[0][0]
    clusters: list[list[tuple[int, int]]] = [[runs[0]]]
    for r in runs[1:]:
        if r[0] - clusters[-1][-1][1] < 0.08 * extent:
            clusters[-1].append(r)
        else:
            clusters.append([r])
    mass = [sum(sum(prof[a:b]) for a, b in c) for c in clusters]
    mask = _mask(img, bg)
    across = img.width if axis == "y" else img.height

    def is_rule(c: list[tuple[int, int]]) -> bool:
        """A divider line (often with a small chevron) drawn across the source picture, not a logo."""
        a, b = c[0][0], c[-1][1]
        part = mask.crop((0, a, img.width, b) if axis == "y" else (a, 0, b, img.height)).getbbox()
        if not part:
            return False
        span = part[2] - part[0] if axis == "y" else part[3] - part[1]
        return span >= 0.85 * across and b - a <= 0.08 * len(prof)

    while len(clusters) > 1:
        i = -1 if inner_end else 0
        if mass[i] >= 0.15 * max(mass) and not is_rule(clusters[i]):
            break
        clusters.pop(i)
        mass.pop(i)
    lo, hi = clusters[0][0][0], clusters[-1][-1][1]
    out = img.copy()  # paint the dropped pieces over with the background, keeping the margins
    for a, b in ((0, lo), (hi, len(prof))):
        if b > a:
            out.paste(bg, (a, 0, b, img.height) if axis == "x" else (0, a, img.width, b))
    return out


def _row_colour(px: object, w: int, y: int, x0: int) -> tuple[int, int, int]:
    cols = [px[x, y] for x in range(x0, x0 + max(1, w // 50))]  # type: ignore[index]
    return tuple(sorted(c[i] for c in cols)[len(cols) // 2] for i in range(3))


def trim_panels(img: Image.Image) -> Image.Image:
    """Cut off a coloured band across the top or bottom of the source picture (an outlet's headline box
    under the logos, as in Balaconah's own rebrand posts), so its text never counts as part of a logo."""
    w, h = img.size
    px = img.load()
    bg = _edge_colour(img.crop((0, h // 4, w, 3 * h // 4)))

    def panel(y: int) -> bool:
        left, right = _row_colour(px, w, y, 1), _row_colour(px, w, y, w - 2 - max(1, w // 50))
        far = max(abs(a - b) for a, b in zip(left, bg, strict=True)) > 10
        return far and max(abs(a - b) for a, b in zip(left, right, strict=True)) <= 8

    top, bottom = 0, h
    while top < h // 2 and panel(top):
        top += 1
    while bottom > h // 2 and panel(bottom - 1):
        bottom -= 1
    top = top if top >= 0.08 * h else 0
    bottom = bottom if h - bottom >= 0.08 * h else h
    return img if (top, bottom) == (0, h) else img.crop((0, top, w, bottom))


def cut_logo(img: Image.Image, bg: tuple[int, int, int] | None = None) -> Image.Image:
    """The whole logo in a picture: every content pixel (mark, wordmark, small print, dots), with a margin."""
    bg = bg or _edge_colour(img)
    box = _mask(img, bg).getbbox()
    if not box:
        raise RebrandError("لم أجد شعارًا في الصورة.")
    pad = max(6, round(0.04 * max(box[2] - box[0], box[3] - box[1])))
    return img.crop(
        (
            max(0, box[0] - pad),
            max(0, box[1] - pad),
            min(img.width, box[2] + pad),
            min(img.height, box[3] + pad),
        )
    )


def split_logos(img: Image.Image, old_side: str) -> tuple[Image.Image, Image.Image]:
    """Cut a picture that shows both logos into (old, new), each whole."""
    bg = _edge_colour(img)
    mask = _mask(img, bg)
    box = mask.getbbox()
    if not box:
        raise RebrandError("لم أجد الشعارين في الصورة.")
    axis: Literal["x", "y"] = "x" if old_side in ("left", "right") else "y"
    cut = _split(_profile(mask, axis))
    if cut is None:
        raise RebrandError("لم أستطع فصل الشعار القديم عن الجديد في الصورة دون قصّ أحدهما.")
    if axis == "x":
        a, b = img.crop((0, 0, cut, img.height)), img.crop((cut, 0, img.width, img.height))
    else:
        a, b = img.crop((0, 0, img.width, cut)), img.crop((0, cut, img.width, img.height))
    a, b = _drop_inner_bits(a, bg, axis, True), _drop_inner_bits(b, bg, axis, False)
    first, second = cut_logo(a, bg), cut_logo(b, bg)
    return (first, second) if old_side in ("left", "top") else (second, first)


def _is_light(c: tuple[int, int, int]) -> bool:
    return min(c) >= 200


def _cutout(logo: Image.Image) -> Image.Image:
    """The logo ready to sit on the template: on a light source background, that background becomes
    transparent (only pixels close to it; the logo's own pixels are untouched); on a dark or coloured one,
    the logo keeps its own background as a tile, because a white logo would vanish on off-white."""
    bg = _edge_colour(logo)
    if not _is_light(bg):
        return logo.convert("RGBA")
    diff = ImageChops.difference(logo, Image.new("RGB", logo.size, bg)).convert("L")
    alpha = diff.point(lambda v: 0 if v <= 10 else 255 if v >= 40 else round((v - 10) * 255 / 30))
    out = logo.convert("RGBA")
    out.putalpha(alpha)
    return out


def _on_plain_ground(logo: Image.Image, bg: tuple[int, int, int]) -> bool:
    """True when the ground is one flat colour up to the edges, so that it can be extended unseen."""
    edges = Image.new("L", logo.size, 255)
    edges.paste(0, (2, 2, max(3, logo.width - 2), max(3, logo.height - 2)))
    return ImageChops.multiply(_mask(logo, bg), edges).getbbox() is None


def _tile(logo: Image.Image, size: tuple[int, int]) -> Image.Image:
    """A logo that needs its own coloured ground, centred with clear space on a tile of that colour. Both
    logos get tiles of one size: cut tight, each looked like a label (مفارش العييري, 30 Dec 2026)."""
    bg = _edge_colour(logo)
    tile = Image.new("RGB", size, bg)
    fit = min(size[0] * 0.8 / logo.width, size[1] * 0.7 / logo.height, MAX_UPSCALE * SCALE)
    inner = (max(1, round(logo.width * fit)), max(1, round(logo.height * fit)))
    scaled = logo.resize(inner, Image.Resampling.LANCZOS)
    if fit > 1.2:
        scaled = scaled.filter(ImageFilter.UnsharpMask(radius=1.2, percent=50, threshold=2))
    tile.paste(scaled, ((size[0] - inner[0]) // 2, (size[1] - inner[1]) // 2))
    return tile


def template(old: Image.Image, new: Image.Image) -> bytes:
    """Draw Razan's rebrand template at twice the photo area; returns JPEG."""
    cw, ch = PHOTO_W * SCALE, PHOTO_H * SCALE
    canvas = Image.new("RGB", (cw, ch), BG)
    top = (SNAP_SAFE_TOP + 60) * SCALE  # nothing under Snapchat's top buttons
    line_y = top + (ch - top) // 2
    slots = ((top, line_y - 40 * SCALE), (line_y + 60 * SCALE, ch - 40 * SCALE))
    tile_size = round(cw * 0.72), round(min(y1 - y0 for y0, y1 in slots) * 0.9)
    for logo, (y0, y1) in zip((old, new), slots, strict=True):
        ground = _edge_colour(logo)
        if not _is_light(ground) and _on_plain_ground(logo, ground):
            tile = _tile(logo, tile_size)
            canvas.paste(tile, ((cw - tile.width) // 2, y0 + (y1 - y0 - tile.height) // 2))
            continue
        cut = _cutout(logo)
        fit = min(cw * 0.72 / cut.width, (y1 - y0) * 0.9 / cut.height, MAX_UPSCALE * SCALE)
        size = (max(1, round(cut.width * fit)), max(1, round(cut.height * fit)))
        # Never distort: one factor for both sides (checked, not assumed).
        assert abs(size[0] / size[1] - cut.width / cut.height) < 0.02 * cut.width / cut.height + 2 / size[1]
        scaled = cut.resize(size, Image.Resampling.LANCZOS)
        if fit > 1.2:
            scaled = scaled.filter(ImageFilter.UnsharpMask(radius=1.2, percent=50, threshold=2))
        canvas.paste(scaled, ((cw - size[0]) // 2, y0 + (y1 - y0 - size[1]) // 2), scaled)
    draw = ImageDraw.Draw(canvas)
    t, x0, half, depth = 5 * SCALE, round(cw * 0.265), 54 * SCALE, 40 * SCALE
    draw.line(
        [(0, line_y), (x0, line_y), (x0 + half, line_y + depth), (x0 + 2 * half, line_y), (cw, line_y)],
        fill=LINE,
        width=t * 2,
        joint="curve",
    )
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=95)
    return out.getvalue()


def boxed_logo(img: Image.Image, box: Sequence[float]) -> Image.Image | None:
    """The logo inside a box given in percent, on the ground it stands on; None when the box is no use. The
    box is a reading by eye, so each side is moved to the nearest line that crosses nothing."""
    if len(box) != 4 or not (0 <= box[0] < box[2] <= 100 and 0 <= box[1] < box[3] <= 100):
        return None
    w, h = img.size
    x0, y0 = round(box[0] * w / 100), round(box[1] * h / 100)
    x1, y1 = round(box[2] * w / 100), round(box[3] * h / 100)
    if x1 - x0 < 40 or y1 - y0 < 20:
        return None
    mask = _mask(img, _edge_colour(img.crop((x0, y0, x1, y1))))
    # A label in a corner can only be left out from one direction, so both orders are tried.
    for order in ((1, 3, 0, 2), (0, 2, 1, 3)):
        clear = _clear_box(mask, [x0, y0, x1, y1], order)
        if clear is not None:
            part = img.crop(clear)
            return cut_logo(part, _edge_colour(part))
    return None  # what crosses the edge is not a logo on a plain ground


def _clear_box(mask: Image.Image, sides: list[int], order: Sequence[int]) -> tuple[int, int, int, int] | None:
    """The box with each side moved to the nearest line that crosses nothing."""
    w, h = mask.size

    def crossed(side: int, at: int) -> bool:
        a, b, c, d = sides
        line = (at, b, at + 2, d) if side in (0, 2) else (a, at, c, at + 2)
        return mask.crop(line).getbbox() is not None

    for side in (*order, *order):  # twice: moving one side changes what the others cross
        size, out = (w if side in (0, 2) else h), (-1 if side < 2 else 1)
        step = max(1, size // 300)
        # Outwards first (the box cut the logo), but only a little; else inwards (it took in a label's edge).
        tries = [out * step * n for n in range(0, 9)] + [-out * step * n for n in range(1, 16)]
        spot = next(
            (at for t in tries if 0 <= (at := sides[side] + t) <= size - 2 and not crossed(side, at)), None
        )
        if spot is None:
            return None
        sides[side] = spot
    if sides[2] - sides[0] < 40 or sides[3] - sides[1] < 20:
        return None
    return sides[0], sides[1], sides[2], sides[3]


def from_images(images: Sequence[bytes], plan: RebrandLayout) -> bytes:
    """Build the template from the source images and Claude's reading of where each logo is."""
    if plan.layout == "none":
        raise RebrandError("صور الخبر لا تُظهر الشعار القديم والجديد معًا.")
    try:
        whole = [_open(d) for d in images]
        pics = [trim_panels(img) for img in whole]
    except Exception as exc:  # noqa: BLE001
        raise RebrandError("تعذّر فتح صور الخبر.") from exc
    pick = plan.image - 1
    if not 0 <= pick < len(pics):
        raise RebrandError("لم أجد صورة الشعارات في الخبر.")
    # The boxes first: a «قبل / بعد» card has labels, an arrow, a colour for each half and the outlet's
    # footer, and cutting it down the middle gave half an arrow (AdssPlus, 28 Dec 2026).
    other = plan.new_image - 1 if plan.layout == "two_images" and plan.new_image else pick
    if 0 <= other < len(whole):
        boxed = boxed_logo(whole[pick], plan.old_box), boxed_logo(whole[other], plan.new_box)
        if boxed[0] is not None and boxed[1] is not None:
            return template(boxed[0], boxed[1])
    if plan.layout == "two_images":
        new_i = plan.new_image - 1 if 0 < plan.new_image <= len(pics) else (1 if pick == 0 else 0)
        if new_i == pick or new_i >= len(pics):
            raise RebrandError("لم أجد صورة الشعار الجديد في الخبر.")
        old, new = cut_logo(pics[pick]), cut_logo(pics[new_i])
    else:
        old, new = split_logos(pics[pick], plan.old_side)
    return template(old, new)


def _b64(data: bytes) -> str:
    return base64.standard_b64encode(preview_jpeg(data)).decode()


def rebrand_photo(
    urls: Sequence[str],
    http: httpx.Client,
    llm: object,
    session: Session | None,
    *,
    sent: Sequence[bytes] = (),
    story: str = "",
) -> bytes:
    """Download the story's images, ask Claude where the old and new logos are, and draw the template.
    ``sent``: pictures the team sent in the thread, which come first; ``story``: the post's words."""
    images: list[bytes] = list(sent)
    for u in list(dict.fromkeys(urls))[:4]:
        try:
            resp = http.get(u, headers={"User-Agent": "Mozilla/5.0"})
        except httpx.HTTPError:
            continue
        if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("image"):
            images.append(resp.content)
    if not images:
        raise RebrandError("لم أجد صور الشعارات في مصدر الخبر.")
    blocks: list[dict[str, object]] = []
    for n, data in enumerate(images, 1):
        blocks += [
            {"type": "text", "text": f"Image {n}:"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _b64(data)}},
        ]
    prompt = LAYOUT_PROMPT
    if story:
        prompt += f"\n\nTHE STORY: {story}\nOnly logos of the brand in this story count."
    if sent:
        prompt += (
            f"\nImages 1 to {len(sent)} were sent by the publisher's team, usually to give the logos: when "
            "they show them, use those rather than the story's own. The team may send the two in any order: "
            "tell the old from the new by the story's words. One logo may come from the team and the "
            "other from the story's images. A sample design about another brand is not a logo of this one."
        )
    plan = llm.parse(  # type: ignore[attr-defined]
        agent="snapchat_photo_check",
        system=["You read news images about brand identities. Answer only about the images you are given."],
        user=[*blocks, {"type": "text", "text": prompt}],
        output_model=RebrandLayout,
        session=session,
        run_id=None,
    )
    log.info("snap.rebrand.layout", layout=plan.layout, image=plan.image, old_side=plan.old_side)
    return from_images(images, plan)
