"""The Snapchat design agent (ADR A42): plan the picture, compare candidates, review the finished design."""

from __future__ import annotations

import io
import random
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from PIL import Image, ImageFilter

from newsroom.llm import LLMError, Research
from newsroom.snapchat import agent as ag
from newsroom.snapchat import designer as dz
from newsroom.snapchat import suggest as sg
from newsroom.snapchat.photos import (
    PHOTO_H,
    PHOTO_W,
    SHARP,
    detail,
    frame_photo,
    is_framed,
    lower_photo,
    prepare_photo,
)  # fmt: skip
from tests.snap_design import answer, review, shown

REAL_WEB_PHOTOS = sg.web_photo_urls  # before the tests' stand-in
RED, GREEN, BLUE = (200, 30, 30), (30, 160, 60), (30, 60, 200)


def photo(colour: tuple[int, int, int], w: int = 1600, h: int = 1200, stripes: int = 7) -> bytes:
    """A distinct busy picture: each colour gets its own pattern, so no two count as the same picture."""
    img = Image.new("RGB", (w, h), colour)
    for i in range(0, w, w // stripes):
        img.paste((240, 240, 240), (i, (i * 3) % (h // 2), i + w // (stripes * 3), h - (i % (h // 3))))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


PICTURES = {
    "https://own/1.jpg": photo(RED, stripes=5),
    "https://own/2.jpg": photo(GREEN, stripes=9),
    "https://web/3.jpg": photo(BLUE, stripes=13),
    "https://own/small.jpg": photo(RED, 420, 420, stripes=4),
}


def http() -> httpx.Client:
    def respond(req: httpx.Request) -> httpx.Response:
        body = PICTURES.get(str(req.url))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body, headers={"content-type": "image/jpeg"})

    return httpx.Client(transport=httpx.MockTransport(respond))


class Director:
    """An art director whose answers each test sets; anything not set gets a satisfied answer."""

    def __init__(self, **on: Callable[[dict[str, Any]], Any]) -> None:
        self.on = on
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kw: Any) -> Any:
        self.calls.append(kw)
        name = kw["output_model"].__name__
        return self.on[name](kw) if name in self.on else answer(kw)

    def asked(self, model: type) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["output_model"] is model]


def designer(llm: Any) -> dz.Designer:
    return dz.Designer(llm, None, http())  # type: ignore[arg-type]


def brief(**kw: Any) -> dz.Brief:
    base: dict[str, Any] = {"headline": "«أكمي» تطلق منتجًا", "caption": "وصف."}
    return dz.Brief(**(base | kw))


def colour_at(data: bytes, x: int = 3, y: int = 3) -> tuple[int, ...]:
    return Image.open(io.BytesIO(data)).convert("RGB").getpixel((x, y))  # type: ignore[return-value]


@pytest.fixture(autouse=True)
def searches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Web searches answered offline: every search finds the one blue picture."""
    asked: list[str] = []

    def find(query: str, _http: Any, _skip: Any = ()) -> list[str]:
        asked.append(query)
        return ["https://web/3.jpg"]

    monkeypatch.setattr(sg, "more_photo_urls", find)
    monkeypatch.setattr(sg, "named_photo_urls", find)
    monkeypatch.setattr(sg, "commons_photo_urls", lambda _q, _h: [])
    monkeypatch.setattr(sg, "spa_photo_urls", lambda _q, _h, **_kw: [])
    monkeypatch.setattr(sg, "wikipedia_photo_urls", lambda _q, _h: [])
    return asked


@pytest.fixture(autouse=True)
def plain_name_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ag, "name_card", lambda _name: photo((90, 90, 90), PHOTO_W, PHOTO_H))


def test_the_approved_rules_are_all_in_the_prompt() -> None:
    design = dz.load_design()
    numbers = [n for rules in design.rules.values() for n in rules]
    assert numbers == list(range(1, 35))  # Razan approved 34 numbered rules on 22 Dec 2026
    prompt = dz.designer_prompt(design)
    assert all(rule in prompt for rules in design.rules.values() for rule in rules.values())
    assert design.limits.max_attempts == 3


def test_pictures_are_compared_together_and_the_best_wins_not_the_first(searches: list[str]) -> None:
    def second_is_best(kw: dict[str, Any]) -> dz.Comparison:
        assert shown(kw["user"]) == 2  # side by side, in one look
        return dz.Comparison(
            looks=[dz.Look(n=1, usable=True), dz.Look(n=2, usable=True)],
            ranking=[2, 1],
            best_is_good_enough=True,
        )

    llm = Director(Comparison=second_is_best)
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg", "https://own/2.jpg"]))
    assert out.photo_url == "https://own/2.jpg" and out.attempts == 1 and not out.note
    assert searches == []  # the link's own picture was good, so nothing is searched (rule 6)


def test_a_dull_own_picture_is_compared_with_searched_ones(searches: list[str]) -> None:
    def compare(kw: dict[str, Any]) -> dz.Comparison:
        n = shown(kw["user"])
        ns = list(range(n, 0, -1))
        return dz.Comparison(
            looks=[dz.Look(n=i, usable=True) for i in ns], ranking=ns, best_is_good_enough=n > 1
        )

    out = designer(Director(Comparison=compare)).design(
        brief(own_urls=["https://own/1.jpg"], company="Acme", search="Acme launch")
    )
    assert out.photo_url == "https://web/3.jpg"
    assert searches == ["Acme launch", "Acme"]  # the story, then the topic itself (rule 7)


def test_a_bad_crop_is_moved_and_reviewed_again() -> None:
    reviews = [
        review("move_crop", 0.9, cut_or_hidden=True),
        review("move_crop", 0.0, cut_or_hidden=True),
        review(),
    ]
    llm = Director(DesignReview=lambda _kw: reviews.pop(0))
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg"]))
    assert out.attempts == 3 and out.photo_url == "https://own/1.jpg"
    first, second, _ = (str(c["user"][-1]) for c in llm.asked(dz.DesignReview))
    assert "70% of the whole picture's width" in first and "focus_x=0.50" in first
    assert "focus_x=0.65" in second  # as far right as the crop goes
    assert out.photo == frame_photo(prepare_photo(PICTURES["https://own/1.jpg"], 2.0)[0], 0.0, 0.5)


def test_three_failures_give_the_logo_big_and_a_note() -> None:
    logo = io.BytesIO()
    Image.new("RGBA", (400, 200), (0, 45, 161, 255)).save(logo, format="PNG")
    llm = Director(DesignReview=lambda _kw: review("other_picture", immodest=True))
    out = designer(llm).design(
        brief(own_urls=["https://own/1.jpg", "https://own/2.jpg"], logo=logo.getvalue(), company="Acme")
    )
    assert len(llm.asked(dz.DesignReview)) == 3 == out.attempts
    assert out.photo_url == "logo-card" and out.logo is None  # the big logo is the picture (rule 26)
    assert "يحتاج صورة" in out.note and "لم أجد" not in out.note


def test_an_unreviewed_design_is_never_published() -> None:
    def down(_kw: dict[str, Any]) -> Any:
        raise LLMError("overloaded")

    out = designer(Director(DesignReview=down)).design(brief(own_urls=["https://own/1.jpg"], logo=None))
    assert out.photo_url == "name-card" and out.note


def test_only_the_wrong_logo_is_dropped_when_the_picture_is_right() -> None:
    llm = Director(DesignReview=lambda _kw: review("other_picture", wrong_logo=True))
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg"], logo=b"x"))
    assert out.photo_url == "https://own/1.jpg" and out.logo is None and "شعار" in out.note


@pytest.mark.parametrize("news", [True, False])
def test_the_blurred_copy_is_only_for_a_picture_that_is_the_news(news: bool) -> None:
    """Rule 21, in Razan's words: when the picture itself is the news and can't be replaced."""
    llm = Director(
        PicturePlan=lambda _kw: dz.PicturePlan(
            kind="campaign", must_show="", picture_is_news=news, searches=[]
        ),
        Comparison=lambda kw: dz.Comparison(
            looks=[dz.Look(n=n, usable=True, frame="whole") for n in range(1, shown(kw["user"]) + 1)],
            ranking=[1],
            best_is_good_enough=True,
        ),
    )
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg"]))
    assert (out.photo_url == "https://own/1.jpg") is news


def test_people_in_the_storys_official_picture_are_fine_but_not_in_a_found_one() -> None:
    faults = review(unnamed_person=True, unrelated=True)
    official = brief(official=True)
    assert dz.broken_rules(faults, official, own=True) == []
    assert dz.broken_rules(faults, official, own=False) == ["unnamed_person", "unrelated"]


def test_what_the_team_asked_for_is_checked_only_when_they_asked() -> None:
    faults = review(misses_wish=True, added_text=True)
    assert dz.broken_rules(faults, brief(), own=True) == []
    asked = brief(wish="a portrait of the CEO", no_text=True)
    assert dz.broken_rules(faults, asked, own=True) == ["misses_wish", "added_text"]


def test_a_person_the_team_asked_for_is_searched_by_name(searches: list[str]) -> None:
    llm = Director()
    designer(llm).design(brief(wish="a portrait of the CEO", search="عبداللطيف العبداللطيف"))
    assert searches[0] == "عبداللطيف العبداللطيف"
    assert "TEAM ASKED FOR: a portrait of the CEO" in llm.asked(dz.DesignReview)[0]["user"][-1]["text"]


def test_the_picture_being_replaced_never_comes_back() -> None:
    current = prepare_photo(PICTURES["https://own/1.jpg"], 2.0)[0]
    out = designer(Director()).design(brief(own_urls=["https://own/1.jpg"], avoid=current, keep_out=current))
    assert out.photo_url == "https://web/3.jpg"


def test_a_team_picture_is_always_used() -> None:
    mine, whole = PICTURES["https://own/2.jpg"], frame_photo(PICTURES["https://own/1.jpg"])
    good = designer(Director()).place(brief(), mine, whole=whole)
    assert is_framed(good) and good != whole
    cut = Director(DesignReview=lambda _kw: review("other_picture", cut_or_hidden=True))
    assert designer(cut).place(brief(), mine, whole=whole) == whole  # no crop keeps it: shown whole
    ugly = Director(DesignReview=lambda _kw: review("other_picture", poor_quality=True))
    assert designer(ugly).place(brief(), mine, whole=whole) != whole  # the team's choice, not refused


def test_what_was_reviewed_is_exactly_what_is_sent() -> None:
    """A dark edge in an approved crop must not be trimmed again on the way out (it also failed the batch)."""
    img = Image.open(io.BytesIO(photo(RED)))
    img.paste((0, 0, 0), (0, 0, 420, 1200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    framed = frame_photo(buf.getvalue(), 0.4)
    assert Image.open(io.BytesIO(framed)).size == (PHOTO_W, PHOTO_H)
    again, info = prepare_photo(framed)
    assert again == framed and not any(info.trimmed)


def test_crop_follows_the_focus_and_stays_inside() -> None:
    img = Image.new("RGB", (3000, 1150), RED)
    img.paste(BLUE, (2000, 0, 3000, 1150))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    assert colour_at(frame_photo(buf.getvalue(), 0.0))[0] > 150
    assert colour_at(frame_photo(buf.getvalue(), 1.5), 1000)[2] > 150  # out-of-range focus is clamped


def test_a_poster_that_fails_the_review_falls_back_with_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ag, "find_poster", lambda urls, *_a, **_k: (PICTURES[urls[0]], urls[0]))
    work = brief(title_work="العمدة", own_urls=["https://own/1.jpg"])
    ok = designer(Director()).design_poster(work)
    assert ok is not None and ok.photo_url == "https://own/1.jpg" and is_framed(ok.photo)
    bad = designer(Director(DesignReview=lambda _kw: review(immodest=True))).design_poster(work)
    assert bad is not None and bad.photo_url == "name-card" and bad.note
    monkeypatch.setattr(ag, "find_poster", lambda *_a, **_k: None)
    assert designer(Director()).design_poster(work) is None  # no poster at all: the caller decides


def test_logo_card_does_not_fade_a_logo_that_fills_its_file() -> None:
    buf = io.BytesIO()
    logo = Image.new("RGB", (300, 120), (255, 255, 255))
    logo.paste((200, 0, 0), (1, 1, 300, 120))
    logo.save(buf, format="PNG")
    card = Image.open(io.BytesIO(ag.logo_card(buf.getvalue()))).convert("RGB")
    red = card.convert("L").point(lambda v: 255 if v < 90 else 0).getbbox()
    assert red is not None
    # Solid red right up to both ends, at the logo's own proportions.
    assert abs((red[2] - red[0]) / (red[3] - red[1]) - 299 / 119) < 0.1


def test_a_subject_too_high_is_lowered_by_continuing_a_plain_background() -> None:
    """Jay-Z's cap letters sat under Snapchat's buttons with only dark wall above (22 Dec 2026)."""
    img = Image.new("RGB", (PHOTO_W, PHOTO_H), (24, 24, 26))
    img.paste((230, 230, 230), (300, 60, 800, 900))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    lower = lower_photo(buf.getvalue(), 200)
    assert lower is not None and is_framed(lower)
    assert colour_at(lower, 550, 150)[0] < 60 and colour_at(lower, 550, 300)[0] > 200
    assert colour_at(lower, 550, 199)[0] < 60  # no visible join
    busy = Image.new("RGB", (PHOTO_W, PHOTO_H), (20, 20, 20))
    for x in range(0, PHOTO_W, 240):
        busy.paste((240, 240, 240), (x, 0, x + 120, 700))
    buf = io.BytesIO()
    busy.save(buf, format="JPEG", quality=95)
    assert lower_photo(buf.getvalue(), 200) is None


def test_a_soft_background_is_continued_upwards_too() -> None:
    """A Jahez courier lost his place to a logo over the name on his cap (1 Jan 2027)."""
    img = Image.new("RGB", (PHOTO_W, PHOTO_H))
    for x in range(PHOTO_W):  # lights far out of focus: no plain edge, nothing sharp either
        img.paste((90 + 80 * (x // 135 % 2), 90, 60), (x, 0, x + 1, PHOTO_H))
    img = img.filter(ImageFilter.GaussianBlur(40))
    img.paste((230, 230, 230), (300, 60, 800, 900))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    lower = lower_photo(buf.getvalue(), 180)
    assert lower is not None
    assert colour_at(lower, 550, 170)[2] < 110 and colour_at(lower, 550, 300)[2] > 200


def test_the_lowered_picture_is_reviewed_again_before_it_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    done = frame_photo(photo((90, 90, 20)))
    monkeypatch.setattr(dz, "lower_photo", lambda _photo, by: done if by == 180 else None)
    answers = [review(top_text=True, fix="lower_subject", lower_by=180), review()]
    out = designer(Director(DesignReview=lambda _kw: answers.pop(0))).design(
        brief(own_urls=["https://own/1.jpg"])
    )
    assert out.photo == done and out.attempts == 2


def test_a_rejected_tweet_screenshot_is_not_the_last_resort() -> None:
    """GMedia, 22 Dec 2026: another outlet's tweet was rejected, then used anyway as the fallback."""

    def no_outlets(kw: dict[str, Any]) -> Any:
        return review(
            outlet_branding="screenshot of the tweet" in str(kw["user"]) or "rule 21)" in str(kw["user"])
        )

    card = photo(GREEN, 900, 500)
    out = designer(Director(DesignReview=no_outlets)).design(
        brief(own_urls=["https://own/1.jpg"], tweet_card=card)
    )
    assert out.photo_url == "https://own/1.jpg" and not out.note


def test_a_telling_file_name_is_shown_to_the_designer() -> None:
    url = "https://upload.wikimedia.org/a/1920px-Holy_Spirit_Calligraphy_in_the_church_of_Deir.jpg?x=1"
    assert "Holy Spirit Calligraphy in the church" in dz._file_name(url)
    assert dz._file_name("https://cdn.example.com/original/202607/M10460319.jpg") == ""
    assert dz._file_name("") == ""


def test_when_every_picture_is_rejected_the_topic_is_searched_another_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Netflix World Cup post, 24 Dec 2026: six pictures refused, one round, then a plain logo card."""
    scenes: list[str] = []

    def wikipedia(name: str, _http: Any) -> list[str]:
        scenes.append(name)
        return ["https://own/2.jpg"] if name == "FIFA World Cup Trophy" else []

    monkeypatch.setattr(sg, "wikipedia_photo_urls", wikipedia)

    def plan(kw: dict[str, Any]) -> dz.PicturePlan:
        again = "a king nobody named" in str(kw["user"])
        return dz.PicturePlan(
            kind="event", must_show="the cup", picture_is_news=False, searches=["Netflix"],
            scenes=["FIFA World Cup Trophy"] if again else [],
        )  # fmt: skip

    def compare(kw: dict[str, Any]) -> dz.Comparison:
        if "FIFA World Cup Trophy" in scenes:
            return answer(kw)  # type: ignore[no-any-return]
        looks = [dz.Look(n=1, usable=False, problem="a king nobody named")]
        return dz.Comparison(looks=looks, ranking=[], best_is_good_enough=False)

    llm = Director(PicturePlan=plan, Comparison=compare)
    out = designer(llm).design(brief(company="Netflix"))
    assert out.photo_url == "https://own/2.jpg" and not out.note
    assert len(llm.asked(dz.PicturePlan)) == 2


def test_a_correct_design_is_kept_when_no_better_picture_turns_up() -> None:
    llm = Director(DesignReview=lambda _kw: review("other_picture"))  # no rule broken, only a wish
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg"]))
    assert out.photo_url == "https://own/1.jpg" and not out.note


def test_a_small_enlarged_picture_sends_the_agent_looking_for_a_sharper_one(searches: list[str]) -> None:
    """Razan, 28 Dec 2026: «بعض الصور جودتها ضعيفة». Small files were enlarged and the size shown to the
    agent was the enlarged one."""
    PICTURES["https://own/soft.jpg"] = photo(RED, 1000, 700, stripes=6)
    llm = Director()
    out = designer(llm).design(brief(own_urls=["https://own/soft.jpg"], own_upscale=4.0))
    first = str(llm.asked(dz.Comparison)[0]["user"])
    assert "1000x700" not in first and "enlarged 1.6 times" in first
    assert searches and out.photo_url == "https://web/3.jpg"  # neither shows the news itself: the sharp one

    def subject(numbers: set[int]) -> Director:
        def compare(kw: dict[str, Any]) -> dz.Comparison:
            ns = list(range(1, shown(kw["user"]) + 1))
            looks = [dz.Look(n=n, usable=True, shows_subject=n in numbers) for n in ns]
            return dz.Comparison(looks=looks, ranking=ns, best_is_good_enough=True)

        return Director(Comparison=compare)

    soft = brief(own_urls=["https://own/soft.jpg"], own_upscale=4.0)
    assert designer(subject({1})).design(soft).photo_url == "https://own/soft.jpg"  # the product itself stays
    assert (
        designer(subject({1, 2})).design(soft).photo_url == "https://web/3.jpg"
    )  # both show it: the sharp one
    PICTURES["https://own/tiny.jpg"] = photo(RED, 500, 500, stripes=6)
    out = designer(Director()).design(brief(own_urls=["https://own/tiny.jpg"], own_upscale=4.0))
    assert out.photo_url == "https://web/3.jpg"  # a very soft one comes after every sharp one


def scene(seed: int, w: int = 1080, h: int = 1150, poor: float = 1.0) -> bytes:
    """Detail at every scale, like a photo; ``poor`` = its site enlarged it that many times."""
    rng = random.Random(seed)
    img = Image.new("L", (w, h), 128)
    for step in (400, 200, 100, 50, 25, 12, 6, 3, 1):  # half the strength at each finer scale
        cw, ch = w // step + 1, h // step + 1
        layer = Image.frombytes("L", (cw, ch), rng.randbytes(cw * ch)).resize(
            (w, h), Image.Resampling.BICUBIC
        )
        img = Image.blend(img, layer, 0.5 if step == 400 else 0.12)
    if poor > 1:
        img = img.resize((round(w / poor), round(h / poor)), Image.Resampling.LANCZOS).resize((w, h))
    out = io.BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=95)
    return out.getvalue()


def test_detail_sees_a_soft_picture_whatever_its_size_in_pixels() -> None:
    sharp, enlarged = detail(scene(1)), detail(scene(1, poor=1.6))
    assert sharp > SHARP > enlarged
    assert detail(photo((90, 90, 90), PHOTO_W, PHOTO_H, stripes=1)) >= 0  # and never fails on a graphic


def test_the_links_own_picture_is_taken_from_the_site_that_has_it_sharp(searches: list[str]) -> None:
    """29 Dec 2026: news sites give 600-pixel copies, and a bigger copy found elsewhere was thrown away as
    «the same picture»."""
    PICTURES["https://own/soft.jpg"], PICTURES["https://web/3.jpg"] = scene(2, poor=2.6), scene(2)
    try:
        out = designer(Director()).design(brief(own_urls=["https://own/soft.jpg"], own_upscale=4.0))
    finally:
        PICTURES["https://web/3.jpg"] = photo(BLUE, stripes=13)
    assert searches and out.photo_url == "https://web/3.jpg" and out.attempts == 1


def test_a_soft_picture_is_used_only_after_looking_for_a_sharper_one(searches: list[str]) -> None:
    PICTURES["https://own/soft.jpg"], PICTURES["https://web/3.jpg"] = scene(2, poor=1.6), scene(3, poor=2.6)
    try:
        out = designer(Director()).design(brief(own_urls=["https://own/soft.jpg"], own_upscale=4.0))
    finally:
        PICTURES["https://web/3.jpg"] = photo(BLUE, stripes=13)
    assert len(searches) >= 2 and out.photo_url == "https://own/soft.jpg" and not out.note


def test_a_dull_picture_makes_way_for_an_attractive_one(searches: list[str]) -> None:
    """29 Dec 2026, on a cardboard box at a film festival: «صورة خبر مهرجان أفق مثيرة للشفقة»."""

    def calls_dull(n_dull: set[bytes]) -> Director:
        def compare(kw: dict[str, Any]) -> dz.Comparison:
            ns = list(range(1, shown(kw["user"]) + 1))
            only_own = len(ns) == 1 and len(searches) == 0
            looks = [
                dz.Look(n=n, usable=True, shows_subject=n == 1, dull=n == 1 or bool(n_dull) or only_own)
                for n in ns
            ]
            return dz.Comparison(looks=looks, ranking=ns, best_is_good_enough=True)

        return Director(Comparison=compare)

    own = brief(own_urls=["https://own/1.jpg"])
    out = designer(calls_dull(set())).design(own)
    assert searches and out.photo_url == "https://web/3.jpg" and not out.note
    searches.clear()
    out = designer(calls_dull({b"all"})).design(own)  # nothing better anywhere: still a photo, not a card
    assert searches and out.photo_url == "https://own/1.jpg" and not out.note
    searches.clear()
    wish = brief(own_urls=["https://own/1.jpg"], wish="the box", search="box")
    assert designer(calls_dull({b"all"})).design(wish).photo_url == "https://own/1.jpg"


def test_a_sharper_copy_of_the_teams_picture_is_found(searches: list[str]) -> None:
    PICTURES["https://web/3.jpg"] = scene(4)
    try:
        d = designer(Director())
        assert d.sharper_copy(brief(), scene(4, poor=2.6)) == scene_bytes("https://web/3.jpg")
        assert d.sharper_copy(brief(), scene(5, poor=2.6)) is None  # another picture is never swapped in
    finally:
        PICTURES["https://web/3.jpg"] = photo(BLUE, stripes=13)


def scene_bytes(url: str) -> bytes:
    return PICTURES[url]


def test_the_review_sees_the_picture_at_its_real_size() -> None:
    llm = Director()
    designer(llm).design(brief(own_urls=["https://own/1.jpg"]))
    assert shown(llm.asked(dz.DesignReview)[0]["user"]) == 3


def test_a_picture_near_the_team_s_wish_beats_doing_nothing() -> None:
    llm = Director(DesignReview=lambda _kw: review("other_picture", misses_wish=True))
    out = designer(llm).design(brief(own_urls=["https://own/1.jpg"], wish="a payment terminal"))
    assert not out.is_card and out.note == dz.NOTE_NEAREST


def test_the_last_search_is_for_a_simple_thing() -> None:
    llm = Director(Comparison=lambda _kw: dz.Comparison(looks=[], ranking=[], best_is_good_enough=False))
    designer(llm).design(brief(own_urls=["https://own/1.jpg"]))
    plans = llm.asked(dz.PicturePlan)
    assert len(plans) == dz.MAX_ROUNDS and "one last, easy search" in str(plans[-1]["user"])


def test_the_name_card_never_shows_a_guessed_english_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """«سين سينما» was set as "Sin Cinema" (28 Dec 2026); the company is Scene Cinemas."""
    shown: list[str] = []
    card = photo((90, 90, 90), PHOTO_W, PHOTO_H)
    monkeypatch.setattr(ag, "name_card", lambda name: shown.append(name) or card)
    maker = designer(Director())
    maker.fallback(
        brief(headline="«سين سينما» تفتح قاعات «IMAX» في الرياض", company="Sin Cinema", logo=None), None, 3
    )
    maker.fallback(brief(headline="صفقة جديدة لـ «Netflix»", company="Netflix", logo=None), None, 3)
    assert shown == ["سين سينما", "Netflix"]


def test_the_whole_web_is_searched_before_giving_up_on_a_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    """«سين سينما» went out without a picture on 28 Dec 2026: nothing outside the day's news was searched."""
    asked: list[str] = []

    def web(wanted: str, *_a: Any) -> list[str]:
        asked.append(wanted)
        return ["https://web/3.jpg"]

    monkeypatch.setattr(sg, "more_photo_urls", lambda *_a: [])
    monkeypatch.setattr(sg, "web_photo_urls", web)
    out = designer(Director()).design(brief(own_urls=[]))
    assert out.photo_url == "https://web/3.jpg" and len(asked) == 1


def test_web_photos_come_from_the_pages_the_search_returned() -> None:
    class Searcher:
        def research(self, **_kw: Any) -> Research:
            return Research("done", ["https://x.com/a/status/1", "https://www.venue.sa/hall"])

    def respond(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "www.venue.sa"
        return httpx.Response(200, html='<meta property="og:image" content="https://venue.sa/hall.jpg">')

    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert REAL_WEB_PHOTOS("a cinema hall", "story", Searcher(), None, client) == [  # type: ignore[arg-type]
        "https://venue.sa/hall.jpg"
    ]


def test_the_last_search_mixes_in_the_free_photo_libraries(monkeypatch: pytest.MonkeyPatch) -> None:
    news = ["https://web/1.jpg", "https://web/2.jpg"]
    monkeypatch.setattr(sg, "more_photo_urls", lambda *_a: news)
    monkeypatch.setattr(sg, "commons_photo_urls", lambda q, _h: ["https://web/3.jpg"] * (q == "Hall"))
    plan = dz.PicturePlan(
        kind="place", must_show="", picture_is_news=False, searches=[], scenes=["Cinema", "Hall"]
    )
    urls = designer(Director()).search_urls(brief(), plan, last=True)
    assert urls == [news[0], "https://web/3.jpg", news[1]]


def test_member_agency_carries_its_network_logo(monkeypatch: pytest.MonkeyPatch) -> None:
    """29 Dec 2026: «Impact BBDO» was found in one try and not in the next; «FP7 McCann» never was."""
    for source in ("wikipedia_logo", "wikidata_logo", "commons_logo", "app_store_logo"):
        monkeypatch.setattr(ag, source, lambda *_a: None)
    monkeypatch.setattr(ag, "wikipedia_titles", lambda *_a: [])
    library = ag.LogoLibrary.load()
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404)))
    assert library.find("Impact BBDO", None) == library.find("BBDO", None)
    assert list(ag.found_logos("FP7 McCann", None, library, http)) == [library.find("McCann", None)]


def test_a_logo_is_never_shown_in_the_box_and_in_the_picture(searches: list[str]) -> None:
    """«يكرر الشعار في خانة الشركة وفي الصورة الرئيسية» (Razan, 1 Jan 2027)."""
    logo = photo((10, 10, 10), 600, 200)
    seen_twice = Director(DesignReview=lambda _kw: review(logo_twice=True))
    out = designer(seen_twice).design(brief(own_urls=["https://own/1.jpg"], logo=logo))
    assert out.logo is None and out.logo_in_photo and not out.note
    plain = designer(Director()).design(brief(own_urls=["https://own/1.jpg"], logo=logo))
    assert plain.logo == logo and not plain.logo_in_photo


def test_a_searched_logo_is_not_a_picture(searches: list[str]) -> None:
    def only_logos(kw: dict[str, Any]) -> dz.Comparison:
        looks = [dz.Look(n=n, usable=True, logo_only=True) for n in range(1, shown(kw["user"]) + 1)]
        return dz.Comparison(looks=looks, ranking=[look.n for look in looks], best_is_good_enough=True)

    logo = photo((10, 10, 10), 600, 200)
    out = designer(Director(Comparison=only_logos)).design(brief(logo=logo))
    assert out.photo_url == "logo-card" and out.logo is None


def test_the_companys_own_artwork_is_shown_whole_before_a_logo_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """stc's picture of its new app fitted no crop, and the post went out with the logo (31 Dec 2026)."""
    monkeypatch.setattr(sg, "more_photo_urls", lambda *_a, **_kw: [])

    def artwork(kw: dict[str, Any]) -> dz.Comparison:
        return dz.Comparison(
            looks=[dz.Look(n=1, usable=False, artwork=True, problem="23")],
            ranking=[],
            best_is_good_enough=False,
        )

    out = designer(Director(Comparison=artwork)).design(
        brief(own_urls=["https://own/1.jpg"], logo=photo((10, 10, 10), 600, 200))
    )
    assert out.photo_url == "https://own/1.jpg" and not out.note and out.logo is not None
