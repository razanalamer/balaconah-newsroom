"""Tweet screenshots placed over the story photo (Razan, 19 Dec 2026).

The card comes from X's official embed page and sits over the LOWER part of the photo, never at the top,
where Snapchat's own buttons would cover it. Used only when the tweet itself is the news (a statement,
quote or reaction); a tweet that merely shares a rebrand or a product gets the story photo alone.
"""

from __future__ import annotations

import io
import os
import re

from PIL import Image, ImageDraw, ImageFilter

from newsroom.snapchat.design import LEAN_CHROMIUM_ARGS
from newsroom.snapchat.photos import PHOTO_H, PHOTO_W, SNAP_SAFE_TOP

TWEET_ID = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/[^/]+/status/(\d+)")
CARD_W = 940  # px of the 1080px-wide photo area
CARD_BOTTOM = 160  # above the 130px brand-logo box at the bottom-left, which hid the tweet (21 Dec 2026)
CARD_RADIUS = 28

# Header and text of the embedded tweet: from the top of the card down to its photo (or to its date line).
_CLIP_JS = """() => {
  const a = document.querySelector('article'); const r = a.getBoundingClientRect();
  const img = [...a.querySelectorAll('img')].find(i => /\\/media\\//.test(i.src));
  const stop = img ? img.parentElement.parentElement : a.querySelector('time');
  const bottom = stop ? stop.getBoundingClientRect().top - 6 : r.bottom;
  return [r.left + 1, r.top + 1, r.width - 2, bottom - r.top - 1];
}"""


def tweet_card(url: str) -> bytes:
    """PNG of the tweet's header and text, rendered by X's official embed at 2x."""
    m = TWEET_ID.match(url)
    if not m:
        raise ValueError("not a tweet link")
    from playwright.sync_api import sync_playwright  # heavy import; only when a card is needed

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None, args=list(LEAN_CHROMIUM_ARGS)
        )
        try:
            page = browser.new_page(viewport={"width": 550, "height": 900}, device_scale_factor=2)
            page.goto(f"https://platform.twitter.com/embed/Tweet.html?id={m.group(1)}", timeout=60_000)
            page.wait_for_selector("article", timeout=45_000)
            page.wait_for_timeout(2_000)
            x, y, w, h = page.evaluate(_CLIP_JS)
            return page.screenshot(clip={"x": x, "y": y, "width": w, "height": h})
        finally:
            browser.close()


def overlay_card(photo: bytes, card_png: bytes) -> bytes:
    """Put the card, with rounded corners and a soft shadow, over the bottom of the visible photo area."""
    bg = Image.open(io.BytesIO(photo)).convert("RGB")
    scale = max(PHOTO_W / bg.width, PHOTO_H / bg.height)  # same "cover" fit as the template
    vis_h = PHOTO_H / scale
    top = (bg.height - vis_h) / 2
    card = Image.open(io.BytesIO(card_png)).convert("RGB")
    # Never let a long tweet climb into the top safe zone: shrink it to fit below 192px (+ a margin).
    max_h = PHOTO_H - CARD_BOTTOM - SNAP_SAFE_TOP - 40
    width = min(CARD_W, CARD_W * max_h / (card.height * CARD_W / card.width))
    cw = round(width / scale)
    card = card.resize((cw, round(card.height * cw / card.width)), Image.Resampling.LANCZOS)
    cx = (bg.width - cw) // 2
    cy = round(top + vis_h - CARD_BOTTOM / scale - card.height)
    radius = round(CARD_RADIUS / scale)
    mask = Image.new("L", card.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, card.width - 1, card.height - 1), radius, fill=255)
    shadow = Image.new("L", bg.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle(
        (cx, cy + round(8 / scale), cx + cw, cy + card.height + round(8 / scale)), radius, fill=110
    )
    bg.paste((0, 0, 0), (0, 0, bg.width, bg.height), shadow.filter(ImageFilter.GaussianBlur(18 / scale)))
    bg.paste(card, (cx, cy), mask)
    out = io.BytesIO()
    bg.save(out, format="JPEG", quality=95)
    return out.getvalue()
