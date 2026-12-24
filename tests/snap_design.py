"""Stand-ins for the Snapchat design agent: canned judgements and a fast render, for offline tests."""

from __future__ import annotations

import io
from typing import Any

from PIL import Image

from newsroom.snapchat import designer as dz
from newsroom.snapchat.copydesk import SharperCopy

NO_FAULTS: dict[str, Any] = {
    "top_text": False, "cut_or_hidden": False, "bands": False, "immodest": False, "unnamed_person": False,
    "other_brand": False, "outlet_branding": False, "ai_generated": False, "unrelated": False,
    "poor_quality": False, "wrong_logo": False,
}  # fmt: skip


def review(fix: str = "none", x: float = 0.5, **faults: bool) -> dz.DesignReview:
    return dz.DesignReview(**(NO_FAULTS | faults), fix=fix, focus_x=x, reason="ok")  # type: ignore[arg-type]


def shown(user: list[dict[str, Any]]) -> int:
    """How many pictures Claude was shown."""
    return sum(1 for b in user if b["type"] == "image")


def same_words(kw: dict[str, Any]) -> SharperCopy:
    """A headline desk that likes the draft as it is."""
    _, headline, caption = str(kw["user"]).split("\n")[:3]
    return SharperCopy(
        news="x",
        options=[],
        headline=headline.removeprefix("headline: "),
        caption=caption.removeprefix("caption: "),
    )


def answer(kw: dict[str, Any], **faults: bool) -> Any:
    """What a satisfied art director says (or one who finds ``faults`` in every design); None for others."""
    model, user = kw["output_model"], kw["user"]
    if model is dz.PicturePlan:
        return dz.PicturePlan(kind="product", must_show="the product", picture_is_news=False, searches=[])
    if model is dz.Comparison:
        ns = range(1, shown(user) + 1)
        return dz.Comparison(
            looks=[dz.Look(n=n, usable=True) for n in ns], ranking=list(ns), best_is_good_enough=True
        )
    if model is dz.DesignReview:
        return review(fix="other_picture" if any(faults.values()) else "none", **faults)
    return None


def fake_render(photo: bytes, brief: dz.Brief, logo: bytes | None) -> bytes:
    page = Image.new("RGB", (1080, 1920), (237, 230, 216))
    page.paste(Image.open(io.BytesIO(photo)).convert("RGB"), (0, 0))
    out = io.BytesIO()
    page.save(out, format="PNG", compress_level=1)
    return out.getvalue()
