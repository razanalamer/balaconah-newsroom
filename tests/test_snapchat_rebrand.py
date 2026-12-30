"""Razan's rebrand template (19 Dec 2026): old logo on top, new below, logos whole and never distorted."""

from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw

from newsroom.snapchat.photos import PHOTO_H, PHOTO_W, SNAP_SAFE_TOP
from newsroom.snapchat.rebrand import (
    BG,
    RebrandError,
    RebrandLayout,
    from_images,
    split_logos,
    template,
    trim_panels,
)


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


def test_a_finished_rebrand_post_is_cut_down_to_its_two_logos() -> None:
    """Balaconah's own rebrand posts: a divider with a chevron between the logos and a beige headline box
    with text under them. Only the logos go to the template (21 Dec, the Saudi Bar Association post)."""
    img = Image.new("RGB", (1200, 1500), (243, 243, 243))
    d = ImageDraw.Draw(img)
    d.rectangle((300, 120, 900, 380), fill=(200, 20, 20))  # old
    d.line([(0, 480), (320, 480), (380, 530), (440, 480), (1200, 480)], fill=(225, 214, 198), width=10)
    d.rectangle((250, 620, 950, 820), fill=(20, 40, 200))  # new
    d.rectangle((0, 1000, 1200, 1500), fill=(238, 228, 215))  # headline box
    d.rectangle((700, 1100, 1100, 1180), fill=(230, 80, 40))  # label
    d.rectangle((200, 1250, 1100, 1320), fill=(30, 50, 120))  # headline text
    trimmed = trim_panels(img)
    assert trimmed.height == 1000
    old, new = split_logos(trimmed, "top")
    assert old.getpixel((old.width // 2, old.height // 2))[0] > 150
    assert new.getpixel((new.width // 2, new.height // 2))[2] > 150
    assert old.height < 330 and new.height < 260  # no divider, no headline box


def test_a_before_and_after_card_is_read_by_its_boxes() -> None:
    """AdssPlus, 28 Dec 2026: labels, an arrow, two grounds and a yellow footer round the two logos."""
    img = Image.new("RGB", (1000, 1250), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 440, 1000, 880), fill=(40, 60, 150))
    d.rectangle((0, 880, 1000, 1250), fill=(250, 230, 70))
    for y in (30, 480):
        d.rectangle((870, y, 970, y + 60), fill=(0, 0, 0))  # قبل / بعد
    d.ellipse((440, 380, 560, 500), fill=(250, 230, 70))
    d.rectangle((200, 100, 800, 340), fill=(200, 20, 20))  # old
    d.rectangle((150, 580, 850, 800), fill=(255, 255, 255))  # new
    out = io.BytesIO()
    img.save(out, format="PNG")
    # The old logo's box is read a little too small, and the new one's takes in a corner of the label.
    plan = RebrandLayout(
        layout="stacked", image=1, old_side="top", old_box=[21, 7, 79, 28], new_box=[13, 42, 89, 66]
    )
    made = Image.open(io.BytesIO(from_images([out.getvalue()], plan))).convert("RGB")
    colours = {c for _, c in made.getcolors(maxcolors=2**24) or []}
    assert not [c for c in colours if c[0] > 230 and c[1] > 200 and c[2] < 100]  # no yellow
    column = [made.getpixel((made.width // 2, y)) for y in range(made.height)]
    red = [y for y, c in enumerate(column) if c[0] > 150 > c[1]]
    assert red and max(red) < made.height // 2 + 150  # old on top


def test_a_dark_logo_ground_fills_its_whole_half() -> None:
    """Razan, 30 Dec 2026, «مفارش العييري»: no boxes and no white at the edges when the grounds are dark."""
    navy, blue = (45, 55, 110), (35, 65, 155)
    old = Image.new("RGB", (400, 250), navy)
    ImageDraw.Draw(old).rectangle((15, 15, 385, 235), fill=(255, 255, 255))
    new = Image.new("RGB", (800, 190), blue)
    ImageDraw.Draw(new).rectangle((30, 30, 770, 160), fill=(255, 255, 255))
    light = Image.new("RGB", (400, 250), (255, 255, 255))
    ImageDraw.Draw(light).rectangle((15, 15, 385, 235), fill=(200, 20, 20))

    def corners(a: Image.Image, b: Image.Image) -> list[tuple[int, int, int]]:
        made = Image.open(io.BytesIO(template(a, b))).convert("RGB")
        w, h = made.size
        return [made.getpixel(at) for at in ((3, 3), (w - 4, 3), (3, h - 4), (w - 4, h - 4))]  # type: ignore[misc]

    def near(c: tuple[int, int, int], want: tuple[int, int, int]) -> bool:
        return max(abs(x - y) for x, y in zip(c, want, strict=True)) <= 4

    both = corners(old, new)
    assert all(near(c, navy) for c in both[:2]) and all(near(c, blue) for c in both[2:])
    one = corners(light, new)  # only the logo that needs it brings its colour
    assert all(near(c, BG) for c in one[:2]) and all(near(c, blue) for c in one[2:])
