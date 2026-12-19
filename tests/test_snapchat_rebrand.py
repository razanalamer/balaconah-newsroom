"""Razan's rebrand template (19 Dec 2026): old logo on top, new below, logos whole and never distorted."""

from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw

from newsroom.snapchat.photos import PHOTO_H, PHOTO_W, SNAP_SAFE_TOP
from newsroom.snapchat.rebrand import BG, RebrandError, RebrandLayout, from_images, split_logos


def picture(stacked: bool) -> bytes:
    """Old logo: a red mark with a word and four corner dots; new logo: a blue wide bar with small print."""
    img = Image.new("RGB", (1200, 1000), (250, 250, 250))
    d = ImageDraw.Draw(img)
    a = (100, 80, 560, 420) if not stacked else (300, 60, 900, 380)
    b = (650, 120, 1100, 300) if not stacked else (250, 560, 950, 760)
    d.rectangle(a, fill=(200, 20, 20))
    for x, y in ((a[0] - 30, a[1] - 30), (a[2] + 20, a[3] + 20)):  # dots well apart from the mark
        d.ellipse((x, y, x + 12, y + 12), fill=(20, 20, 20))
    d.rectangle(b, fill=(20, 40, 200))
    d.rectangle((b[0], b[3] + 30, b[0] + 120, b[3] + 42), fill=(20, 40, 200))  # small print under it
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


@pytest.mark.parametrize("stacked", [False, True])
def test_logos_are_cut_out_whole(stacked: bool) -> None:
    img = Image.open(io.BytesIO(picture(stacked))).convert("RGB")
    old, new = split_logos(img, "top" if stacked else "left")
    assert old.getpixel((old.width // 2, old.height // 2))[0] > 150  # red mark
    assert new.getpixel((new.width // 2, new.height // 4))[2] > 150  # blue bar
    # the dots and the small print came along (the whole logo, nothing cut)
    assert old.width > 470 and old.height > 350
    assert new.height > 200


def test_old_on_the_right_is_put_on_top() -> None:
    img = Image.open(io.BytesIO(picture(False))).convert("RGB")
    old, _ = split_logos(img, "right")
    assert old.getpixel((old.width // 2, old.height // 3))[2] > 150  # the blue one is "old" here


def test_template_layout_and_no_distortion() -> None:
    out = Image.open(
        io.BytesIO(
            from_images([picture(False)], RebrandLayout(layout="side_by_side", image=1, old_side="left"))
        )
    ).convert("RGB")
    assert abs(out.width / out.height - PHOTO_W / PHOTO_H) < 0.01
    top = out.crop((0, 0, out.width, round((SNAP_SAFE_TOP + 40) / PHOTO_H * out.height)))
    for (lo, hi), c in zip(top.getextrema(), BG, strict=True):  # nothing under Snapchat's buttons
        assert c - 3 <= lo <= hi <= c + 3
    col = [out.getpixel((out.width // 2, y)) for y in range(out.height)]
    red = [y for y, p in enumerate(col) if p[0] > 150 and p[2] < 100]
    blue = [y for y, p in enumerate(col) if p[2] > 150 and p[0] < 100]
    assert red and blue and max(red) < min(blue)
    # the red mark keeps its 460x340 proportions
    row = [out.getpixel((x, (min(red) + max(red)) // 2)) for x in range(out.width)]
    xs = [x for x, p in enumerate(row) if p[0] > 150 and p[2] < 100]
    assert abs((max(xs) - min(xs)) / (max(red) - min(red)) - 460 / 340) < 0.03


def test_no_clear_gap_means_no_post() -> None:
    img = Image.new("RGB", (800, 400), (255, 255, 255))
    ImageDraw.Draw(img).rectangle((50, 50, 750, 350), fill=(0, 0, 0))
    with pytest.raises(RebrandError):
        split_logos(img, "left")


def test_an_arrow_between_the_logos_is_left_out() -> None:
    img = Image.new("RGB", (1200, 675), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle((180, 280, 520, 600), fill=(170, 130, 60))  # old
    d.rectangle((585, 445, 625, 460), fill=(60, 60, 60))  # the arrow
    d.rectangle((670, 300, 1040, 600), fill=(30, 90, 40))  # new
    old, new = split_logos(img, "left")
    assert old.width < 400 and new.width < 420  # neither picked up the arrow
    assert old.getpixel((old.width - 3, old.height // 2)) == (255, 255, 255)  # a margin, not a cut
