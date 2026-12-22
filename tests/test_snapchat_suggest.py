"""Team suggestions: links pasted in #balaconah-snapchat become designed posts in their thread."""

from __future__ import annotations

import io
from datetime import date
from typing import Any

import httpx
import pytest
from PIL import Image

from newsroom.config import load_config
from newsroom.snapchat import agent as ag
from newsroom.snapchat import embeds
from newsroom.snapchat import suggest as sg
from newsroom.snapchat.server import suggestion_links

TWEET = "https://x.com/Turki_alalshikh/status/2133538947791790569"


def jpeg(w: int, h: int) -> bytes:
    img = Image.blend(
        Image.effect_noise((w, h), 60).convert("RGB"), Image.new("RGB", (w, h), (200, 180, 160)), 0.5
    )
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def test_links_in_slack_text() -> None:
    text = f"شوفوا هذا <{TWEET}|x.com/Turki> و <https://example.com/a?b=1&amp;c=2> <https://acme.slack.com/x>"
    assert sg.links_in(text) == [TWEET, "https://example.com/a?b=1&c=2"]
    assert sg.links_in("no links here") == []


def test_only_top_level_messages_by_people_in_the_channel_count() -> None:
    base = {"channel": "C1", "channel_type": "group", "ts": "1.0", "user": "U1", "text": f"<{TWEET}>"}
    assert suggestion_links(base, "C1") == [TWEET]
    assert suggestion_links(base | {"thread_ts": "0.5"}, "C1") == []
    assert suggestion_links(base | {"bot_id": "B1"}, "C1") == []
    assert suggestion_links(base | {"subtype": "message_changed"}, "C1") == []
    assert suggestion_links(base | {"channel": "C2"}, "C1") == []


class FakeLLM:
    def __init__(self, embed: bool) -> None:
        self.embed = embed
        self.user = ""

    def parse(
        self, *, agent: str, system: list[str], user: Any, output_model: Any, session: Any, run_id: Any
    ) -> Any:
        if output_model is ag.PhotoCheck:
            return ag.PhotoCheck(has_text=False, unnamed_person=False)
        assert agent == "snapchat_editor" and output_model is sg.SuggestionCopy
        self.user = user
        return sg.SuggestionCopy(
            headline="«تركي آل الشيخ» يشيد بالمخرج «محمد الملا»",
            caption="وصف قصير.",
            single_company=False,
            embed_tweet=self.embed,
        )


class FakeSession:
    def scalars(self, _q: Any) -> Any:
        return type("S", (), {"all": lambda _self: []})()


def deps(llm: FakeLLM) -> ag.AgentDeps:
    photo = jpeg(1600, 1200)

    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.fxtwitter.com":
            tweet = {"text": "فيه معلومه مهمه", "author": {"name": "TURKI", "screen_name": "Turki_alalshikh"},
                     "media": {"photos": [{"url": "https://pbs.twimg.com/media/A.jpg"}]}}  # fmt: skip
            return httpx.Response(200, json={"tweet": tweet})
        if req.url.host == "pbs.twimg.com":
            return httpx.Response(200, content=photo, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    return ag.AgentDeps(
        llm=llm,
        collectors=[],
        http=httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True),
        library=ag.LogoLibrary.load(),
    )


@pytest.mark.parametrize("embed", [False, True])
def test_a_tweet_becomes_a_post_and_gets_its_screenshot_only_when_it_is_the_news(
    embed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards: list[str] = []
    monkeypatch.setattr(embeds, "tweet_card", lambda url: cards.append(url) or b"card")
    monkeypatch.setattr(embeds, "overlay_card", lambda photo, card: b"photo+" + card)
    llm = FakeLLM(embed)
    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(llm), TWEET, date(2026, 12, 19)
    )  # type: ignore[arg-type]
    assert out.post.headline.startswith("«تركي آل الشيخ»") and out.post.source_urls == [TWEET]
    assert "TURKI" in out.post.source and "suggested this story (a TWEET)" in llm.user
    assert (out.post.photo == b"photo+card") is embed and cards == ([TWEET] if embed else [])


def test_a_link_already_sent_is_not_designed_again() -> None:
    from newsroom.db.models import SnapPostRow

    class Sent(FakeSession):
        def scalars(self, _q: Any) -> Any:
            row = SnapPostRow(headline="x", source_urls=[TWEET])
            return type("S", (), {"all": lambda _self: [row]})()

    with pytest.raises(sg.SuggestionError, match="سبق"):
        sg.prepare_suggestion(
            Sent(), load_config(), ag.AgentOpts(), deps(FakeLLM(False)), TWEET, date(2026, 12, 19)
        )  # type: ignore[arg-type]


def test_tweet_card_sits_low_on_the_photo_and_never_in_the_top_zone() -> None:
    photo = Image.new("RGB", (1725, 1150), (0, 0, 0))
    buf = io.BytesIO()
    photo.save(buf, format="JPEG")
    for card_h in (300, 2000):  # a short tweet, and a very long one that must be shrunk
        card = io.BytesIO()
        Image.new("RGB", (1000, card_h), (255, 255, 255)).save(card, format="PNG")
        out = Image.open(io.BytesIO(embeds.overlay_card(buf.getvalue(), card.getvalue()))).convert("L")
        column = [out.getpixel((862, y)) for y in range(out.height)]
        white = [y for y, v in enumerate(column) if v > 200]
        assert min(white) > 192 + 20 and max(white) < 1150 - 30


def test_a_book_story_uses_the_cover_even_when_the_photo_check_fails() -> None:
    """Razan, 20 Dec 2026: the «بنات الرياض» suggestion was refused; its tweet image is the book cover."""

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is ag.PhotoCheck:
                return ag.PhotoCheck(has_text=True, unnamed_person=False)  # the title is in the top band
            if kw["output_model"] is ag.PosterCheck:
                return ag.PosterCheck(is_poster=True)
            return sg.SuggestionCopy(
                headline="رواية «بنات الرياض» تتحول إلى مسلسل",
                caption="وصف قصير.",
                single_company=False,
                embed_tweet=True,
                title_work="بنات الرياض",
            )

    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(LLM(False)), TWEET, date(2026, 12, 20)
    )  # type: ignore[arg-type]
    assert out.photo_url == "https://pbs.twimg.com/media/A.jpg"
    assert Image.open(io.BytesIO(out.post.photo)).size[0] >= 1080


def test_other_articles_are_searched_when_the_link_has_no_usable_photo() -> None:
    photo = jpeg(1600, 1200)
    feed = (
        "<rss><channel><item><link>https://www.bing.com/news/apiclick.aspx?url=https%3A%2F%2Fnews.example"
        "%2Fa</link><News:Image>https://img.example/b.jpg</News:Image></item></channel></rss>"
    )

    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.bing.com":
            return httpx.Response(200, text=feed)
        if req.url.host == "news.example":
            return httpx.Response(200, text='<meta property="og:image" content="https://img.example/c.jpg">')
        if req.url.host == "img.example":
            return httpx.Response(200, content=photo, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(answer))
    assert sg.more_photo_urls("مسلسل بنات الرياض", http) == [
        "https://img.example/b.jpg",
        "https://img.example/c.jpg",
    ]


def test_the_links_own_photo_is_moved_down_before_any_searched_picture() -> None:
    """Razan, 20 Dec 2026: the Shawarmer tweet had its own billboard photo, but text in its top band made
    the bot use an unrelated searched picture. Now the tweet's photo is shown whole, below the top band."""

    class LLM(FakeLLM):
        checks = 0

        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is ag.PhotoCheck:
                LLM.checks += 1
                return ag.PhotoCheck(has_text=LLM.checks == 1, unnamed_person=False)
            return sg.SuggestionCopy(
                headline="«شاورمر» تطلق حملة اختبارات لغوية",
                caption="وصف قصير.",
                single_company=True,
                embed_tweet=False,
            )

    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(LLM(False)), TWEET, date(2026, 12, 20)
    )  # type: ignore[arg-type]
    assert out.photo_url.startswith("https://pbs.twimg.com/media/A.jpg")
    assert LLM.checks == 2  # the plain photo, then the lowered one; no search


def test_people_in_the_tweets_own_picture_are_not_a_reason_to_refuse_it() -> None:
    """Razan, 21 Dec 2026: the official Super Cup image (two players and the trophy) was refused 3 times."""

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is ag.PhotoCheck:
                return ag.PhotoCheck(has_text=False, unnamed_person=True)
            return sg.SuggestionCopy(
                headline="«النصر» و«الأهلي» في نهائي «السوبر السعودي»",
                caption="وصف قصير.",
                single_company=False,
                embed_tweet=False,
            )

    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(LLM(False)), TWEET, date(2026, 12, 21)
    )  # type: ignore[arg-type]
    assert out.photo_url.startswith("https://pbs.twimg.com/media/A.jpg")


def test_a_link_whose_news_cannot_be_read_is_explained_not_designed() -> None:
    """21 Dec 2026: a SAR tweet linking to an X article became «تنشر مقالًا جديدًا عبر حسابها في X»."""

    class Unclear(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            got = super().parse(**kw)
            return (
                got.model_copy(update={"news_unclear": True}) if isinstance(got, sg.SuggestionCopy) else got
            )

    with pytest.raises(sg.SuggestionError, match="لم أستطع معرفة الخبر"):
        sg.prepare_suggestion(
            FakeSession(), load_config(), ag.AgentOpts(), deps(Unclear(False)), TWEET, date(2026, 12, 21)
        )  # type: ignore[arg-type]


def test_a_named_person_is_searched_in_both_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 22 Dec 2026: asked for «صورة الرئيس التنفيذي للهيئة», the bot found nothing three times. News
    sites write «عبد اللطيف العبد اللطيف» as often as «عبداللطيف العبداللطيف», so both are searched, and
    Bing's small thumbnails are skipped."""
    asked: list[str] = []

    def fake_more(query: str, http: Any, skip: Any = (), **kw: Any) -> list[str]:
        asked.append(query)
        if "عبد اللطيف العبد اللطيف" in query:
            return ["http://www.bing.com/th?id=ONUT.x&pid=News", "https://alsaudi.example/ceo.webp"]
        return ["https://okaz.example/a.jpg"]

    monkeypatch.setattr(sg, "more_photo_urls", fake_more)
    got = sg.named_photo_urls("عبداللطيف العبداللطيف", httpx.Client())
    assert "عبد اللطيف العبد اللطيف" in asked
    assert got == ["https://okaz.example/a.jpg", "https://alsaudi.example/ceo.webp"]
