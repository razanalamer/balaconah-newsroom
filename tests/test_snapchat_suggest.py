"""Team suggestions: links pasted in #balaconah-snapchat become designed posts in their thread."""

from __future__ import annotations

import io
import time
from datetime import date
from typing import Any

import httpx
import pytest
from PIL import Image

from newsroom.config import load_config
from newsroom.snapchat import agent as ag
from newsroom.snapchat import designer as dz
from newsroom.snapchat import embeds
from newsroom.snapchat import suggest as sg
from newsroom.snapchat.copydesk import SharperCopy
from newsroom.snapchat.photos import logo_row_count
from newsroom.snapchat.rebrand import RebrandLayout
from newsroom.snapchat.server import suggestion_links
from tests.snap_design import answer, review, same_words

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
        if agent == "snapchat_designer":
            return answer({"output_model": output_model, "user": user})
        if output_model is SharperCopy:
            return same_words({"user": user})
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

    def respond(req: httpx.Request) -> httpx.Response:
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
        http=httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True),
        library=ag.LogoLibrary.load(),
    )


@pytest.mark.parametrize("embed", [False, True])
def test_a_tweet_becomes_a_post_and_gets_its_screenshot_only_when_it_is_the_news(
    embed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards: list[str] = []
    buf = io.BytesIO()
    Image.new("RGB", (900, 400), (255, 0, 0)).save(buf, format="PNG")
    monkeypatch.setattr(embeds, "tweet_card", lambda url: cards.append(url) or buf.getvalue())
    llm = FakeLLM(embed)
    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(llm), TWEET, date(2026, 12, 19)
    )  # type: ignore[arg-type]
    assert out.post.headline.startswith("«تركي آل الشيخ»") and out.post.source_urls == [TWEET]
    assert "TURKI" in out.post.source and "suggested this story (a TWEET)" in llm.user
    r, g, _ = Image.open(io.BytesIO(out.post.photo)).convert("RGB").getpixel((540, 800))  # type: ignore[misc]
    assert (r > 240 and g < 20) is embed and cards == ([TWEET] if embed else [])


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


def test_a_book_story_uses_the_cover() -> None:
    """Razan, 20 Dec 2026: the «بنات الرياض» suggestion was refused; its tweet image is the book cover."""

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["agent"] == "snapchat_designer":
                return answer(kw)
            if kw["output_model"] is SharperCopy:
                return same_words(kw)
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

    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.bing.com":
            return httpx.Response(200, text=feed)
        if req.url.host == "news.example":
            return httpx.Response(200, text='<meta property="og:image" content="https://img.example/c.jpg">')
        if req.url.host == "img.example":
            return httpx.Response(200, content=photo, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(respond))
    assert sg.more_photo_urls("مسلسل بنات الرياض", http) == [
        "https://img.example/c.jpg",
        "https://img.example/b.jpg",
    ]


def test_blocked_articles_do_not_use_up_the_photo_search() -> None:
    """22 Dec 2026, Jay-Z: the first articles (Yahoo, MSN) gave nothing, the photos were in later ones."""
    items = "".join(f"<item><link>https://news{n}.example/a</link></item>" for n in range(7))
    thumb = "<News:Image>http://www.bing.com/th?id=ONUT.x&amp;pid=News</News:Image>"

    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.bing.com":
            return httpx.Response(200, text=f"<rss>{items}{thumb}</rss>")
        if req.url.host == "news5.example":
            return httpx.Response(200, text='<meta property="og:image" content="https://img.example/5.jpg">')
        return httpx.Response(429)

    http = httpx.Client(transport=httpx.MockTransport(respond))
    assert sg.more_photo_urls("Jay-Z", http) == ["https://img.example/5.jpg"]


def test_commons_gives_only_large_photos() -> None:
    def page(n: int, w: int, mime: str = "image/jpeg") -> dict[str, Any]:
        info = {"width": w, "height": w, "mime": mime, "url": f"https://c/{n}", "thumburl": f"https://c/t{n}"}
        return {"index": n, "imageinfo": [info]}

    pages = {"a": page(2, 3000), "b": page(1, 2000), "c": page(3, 400), "d": page(4, 3000, "image/gif")}
    ok = httpx.MockTransport(lambda _r: httpx.Response(200, json={"query": {"pages": pages}}))
    assert sg.commons_photo_urls("جامعة", httpx.Client(transport=ok)) == ["https://c/t1", "https://c/t2"]
    busy = httpx.MockTransport(lambda _r: httpx.Response(429))
    assert sg.commons_photo_urls("جامعة", httpx.Client(transport=busy)) == []


def test_a_busy_commons_is_not_read_as_no_pictures() -> None:
    """24 Dec 2026: Commons answered 200 with «too busy» nearly every time, and the Netflix World Cup post
    went out as a logo card. Openverse is asked instead."""
    asked: list[str] = []
    full = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Trophy.jpg"

    def respond(req: httpx.Request) -> httpx.Response:
        asked.append(req.url.host)
        if req.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json={"error": {"code": "cirrussearch-too-busy-error"}})
        results = [
            {"url": full, "width": 5000, "height": 4000},
            {"url": "https://flickr.example/s.jpg", "width": 500, "height": 400},
        ]
        return httpx.Response(200, json={"results": results})

    got = sg.commons_photo_urls("FIFA World Cup Trophy", httpx.Client(transport=httpx.MockTransport(respond)))
    assert asked == ["commons.wikimedia.org", "api.openverse.org"]
    assert got == ["https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Trophy.jpg/1920px-Trophy.jpg"]


def test_a_things_wikipedia_article_gives_its_photos_newest_first() -> None:
    def page(title: str, w: int = 3000) -> dict[str, Any]:
        url = "https://w/" + title
        return {"title": title, "imageinfo": [{"width": w, "height": w, "mime": "image/jpeg", "url": url}]}

    pages = [
        page("Factory.jpg"),
        page("Chery Tiggo 2019.jpg"),
        page("Chery Tiggo 2025.jpg"),
        page("s.jpg", 90),
    ]

    def respond(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "en.wikipedia.org"
        if req.url.params["action"] == "opensearch":
            return httpx.Response(200, json=["Chery", ["Chery"], [""], [""]])
        return httpx.Response(200, json={"query": {"pages": dict(enumerate(pages))}})

    got = sg.wikipedia_photo_urls("Chery", httpx.Client(transport=httpx.MockTransport(respond)))
    assert got == [
        "https://w/Chery Tiggo 2025.jpg",
        "https://w/Chery Tiggo 2019.jpg",
        "https://w/Factory.jpg",
    ]


def test_the_teams_reply_reaches_a_retried_suggestion() -> None:
    """Razan, 23 Dec 2026: «مو خبر هوية» under a refused link, and the same refusal came back."""
    llm = FakeLLM(False)
    sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(llm), TWEET, date(2026, 12, 24), "مو خبر هوية"
    )  # type: ignore[arg-type]
    assert "مو خبر هوية" in llm.user


def test_a_rebrand_link_without_both_logos_is_designed_not_refused() -> None:
    class Rebrand(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is RebrandLayout:
                return RebrandLayout(layout="none", image=1)
            got = super().parse(**kw)
            return got.model_copy(update={"rebrand": True}) if isinstance(got, sg.SuggestionCopy) else got

    out = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(Rebrand(False)), TWEET, date(2026, 12, 24)
    )  # type: ignore[arg-type]
    assert out.post.photo and out.post.note == dz.NOTE_REBRAND


def test_people_in_the_tweets_own_picture_are_not_a_reason_to_refuse_it() -> None:
    """Razan, 21 Dec 2026: the official Super Cup image (two players and the trophy) was refused 3 times."""

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is dz.DesignReview:
                return review(unnamed_person=True)
            if kw["agent"] == "snapchat_designer":
                return answer(kw)
            if kw["output_model"] is SharperCopy:
                return same_words(kw)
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


def _spa(stories: list[tuple[str, int, str]]) -> httpx.Client:
    """A Bing News feed of SPA stories (title, age in days, picture) and each story's page."""
    from email.utils import formatdate

    items = "".join(
        f"<item><title>{title}</title>"
        f"<link>http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fwww.spa.gov.sa%2fN{n}</link>"
        f"<pubDate>{formatdate(time.time() - days * 86400, usegmt=True)}</pubDate></item>"
        for n, (title, days, _img) in enumerate(stories)
    )

    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.bing.com":
            assert "site:spa.gov.sa" in req.url.params["q"]
            return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")
        assert req.url.host == "www.spa.gov.sa"
        img = stories[int(req.url.path.lstrip("/N"))][2]
        return httpx.Response(
            200, html=f'<html><head><meta property="og:image" content="{img}"></head></html>'
        )

    return httpx.Client(transport=httpx.MockTransport(answer))


CDN = "https://portalcdn.spa.gov.sa/backend/original/"


def test_spa_photos_need_the_whole_name_and_a_recent_story() -> None:
    """Razan chose free sources (22 Dec 2026). The design agent got a different «العبداللطيف», unnamed groups
    and old visits from SPA: a person's whole name must be in the title, stories older than about two years
    and logo graphics (PNG) are left out, newest first."""
    stories = [
        ("عبدالناصر العبداللطيف أمينًا عامًا للمهندسين", 0, CDN + "a.jpeg"),
        ("د. عبد اللطيف العبد اللطيف يزور جدة", 900, CDN + "b.jpg"),
        ("رئيس هيئة تنظيم الإعلام د. عبد اللطيف العبد اللطيف", 30, CDN + "c.jpg"),
        ("العبداللطيف يلتقي عبداللطيف", 1, CDN + "logo.png"),
        ("عبداللطيف العبداللطيف يفتتح المؤتمر", 2, CDN + "d.jpg"),
    ]
    got = sg.spa_photo_urls("عبداللطيف العبداللطيف", _spa(stories), person=True)
    assert got == [CDN + "d.jpg", CDN + "c.jpg"]


def test_spa_photos_of_a_place_need_all_its_words() -> None:
    """«جامعة الملك عبدالعزيز» gave a taekwondo ceremony and a horse show (22 Dec 2026)."""
    stories = [
        ("بطولة الملك عبدالعزيز للتايكوندو", 0, CDN + "a.jpg"),
        ("جامعة الملك عبدالعزيز توقع اتفاقية مع مجلس الشورى", 3, CDN + "b.jpg"),
    ]
    assert sg.spa_photo_urls("جامعة الملك عبدالعزيز", _spa(stories)) == [CDN + "b.jpg"]


def test_a_link_about_two_companies_gets_both_logos(monkeypatch: pytest.MonkeyPatch) -> None:
    """«مطارات الرياض» and «العربية», 22 Dec 2026: the suggested post showed no logo at all (rule 27)."""
    asked: list[str | None] = []

    def logo_for(name: str | None, *_a: Any) -> bytes:
        asked.append(name)
        return jpeg(400, 200)

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is sg.SuggestionCopy:
                return sg.SuggestionCopy(
                    headline="«مطارات الرياض» توقف الحد الأدنى لأجرة لوحات «العربية»",
                    caption="وصف قصير.",
                    single_company=False,
                    companies=[ag.CompanyRef(name_en="Riyadh Airports"), ag.CompanyRef(name_en="Al Arabia")],
                    embed_tweet=False,
                )
            return super().parse(**kw)

    monkeypatch.setattr(ag, "found_logos", lambda *a: iter([logo_for(*a)]))
    monkeypatch.setattr(ag, "logo_is", lambda *_a, **_k: True)
    llm = LLM(embed=False)
    got = sg.prepare_suggestion(
        FakeSession(), load_config(), ag.AgentOpts(), deps(llm), TWEET, date(2026, 12, 22)
    )  # type: ignore[arg-type]
    assert asked == ["Riyadh Airports", "Al Arabia"]
    assert got.post.company_logo is not None and logo_row_count(got.post.company_logo) == 2
