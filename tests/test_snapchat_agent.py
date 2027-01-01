"""Snapchat story agent: candidate filtering, photo and logo finding, and one full offline run."""

from __future__ import annotations

import io
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from newsroom.config import load_config
from newsroom.schemas import RawItemIn
from newsroom.snapchat import agent as ag
from newsroom.snapchat.copydesk import SharperCopy
from newsroom.snapchat.designer import DesignReview
from newsroom.snapchat.photos import prepare_photo
from tests.snap_design import answer, same_words

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def jpeg(w: int, h: int) -> bytes:
    img = Image.blend(
        Image.effect_noise((w, h), 60).convert("RGB"), Image.new("RGB", (w, h), (200, 180, 160)), 0.5
    )
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def png_logo(color: tuple[int, int, int, int] = (0, 45, 161, 255)) -> bytes:
    img = Image.new("RGBA", (760, 360), (255, 255, 255, 0))
    img.paste(color, (80, 80, 680, 280))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def item(n: int, url: str, title: str, hours_ago: float = 1) -> RawItemIn:
    return RawItemIn(
        source_key=f"src{n}", url=url, title=title, published_at=NOW - timedelta(hours=hours_ago)
    )


def test_small_news_photos_are_upscaled_within_the_limit_only() -> None:
    photo, info = prepare_photo(jpeg(1200, 630), max_upscale=2.0)
    assert Image.open(io.BytesIO(photo)).size[1] >= 1150 and info.trimmed == (0, 0, 0, 0)
    for too_small in (jpeg(800, 450),):
        try:
            prepare_photo(too_small, max_upscale=2.0)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError("a 800×450 photo must be refused")


def test_candidates_skip_old_sent_and_duplicate_stories() -> None:
    items = [
        item(1, "https://a/1", "KFC launches Doom menu - Arab News"),
        item(2, "https://b/2", "KFC launches Doom menu - Gulf News"),  # same story, other outlet
        item(3, "https://a/3", "Old story", hours_ago=40),
        item(4, "https://a/4", "Already sent"),
        item(5, "https://a/5", "Fresh story"),
    ]
    cands = ag.pick_candidates(items, NOW - timedelta(hours=30), {"https://a/4"}, set(), 10)
    assert [c.item.url for c in cands] == ["https://a/1", "https://a/5"] or [c.item.url for c in cands] == [
        "https://a/5",
        "https://a/1",
    ]
    assert [c.ref for c in cands] == [1, 2]


def test_page_images_and_bigger_variants() -> None:
    html = (
        '<meta property="og:image" content="https://cdn.x/wp-content/uploads/2026/12/p-1200x675.jpg">'
        '<script type="application/ld+json">{"image": {"url": "https://cdn.x/big.jpg"}}</script>'
        '<img src="/inline.png" width="1600">'
    )
    urls = ag.page_images(html, "https://site.com/a/b")
    assert urls == ["https://cdn.x/wp-content/uploads/2026/12/p-1200x675.jpg", "https://cdn.x/big.jpg",
                    "https://site.com/inline.png"]  # fmt: skip
    assert ag.bigger_variants(urls[0])[0] == "https://cdn.x/wp-content/uploads/2026/12/p.jpg"
    assert ag.bigger_variants("https://pbs.twimg.com/media/A.jpg?name=small")[0].endswith("name=orig")
    drupal = "https://c.x/styles/1200x600/public/2026-12/a_0.png.webp?V=1"
    assert ag.bigger_variants(drupal)[0] == "https://c.x/2026-12/a_0.png?V=1"
    future = "https://cdn.mos.cms.futurecdn.net/7W8Vsv-1200-80.jpg"
    assert ag.bigger_variants(future) == ["https://cdn.mos.cms.futurecdn.net/7W8Vsv.jpg", future]
    assert "https://i.x/a.jpg?cbr=1&w=2000&q=95" in ag.bigger_variants("https://i.x/a.jpg?cbr=1&q=90&w=800")


def test_logo_library_matches_domain_or_name() -> None:
    lib = ag.LogoLibrary.load()
    assert lib.find("KFC", None) is not None
    assert lib.find(None, "https://www.riyadhair.com/") is not None
    assert lib.find("Unknown Co", "unknown.example") is None


def test_white_logos_are_refused() -> None:
    assert ag.usable_logo(png_logo(), "image/png", "x.png") is not None
    assert ag.usable_logo(png_logo((255, 255, 255, 255)), "image/png", "x.png") is None


class FakeLLM:
    def __init__(self, picks: list[ag.SnapPick], wrong_logo: bool = False, **faults: bool) -> None:
        self.picks, self.wrong_logo, self.faults = picks, wrong_logo, faults
        self.logo_checks: list[str] = []
        self.user: Any = ""
        self.reviews: list[str] = []
        self.drafts: list[str] = []
        self.sharper: SharperCopy | None = None

    def parse(self, **kw: Any) -> Any:
        if kw["output_model"] is ag.LogoCheck:
            self.logo_checks.append(kw["user"][1]["text"])
            return ag.LogoCheck(is_the_logo=not self.wrong_logo)
        if kw["agent"] == "snapchat_designer":
            if kw["output_model"] is DesignReview:
                self.reviews.append(kw["user"][-1]["text"])
            return answer(kw, **self.faults)
        assert kw["agent"] == "snapchat_editor" and "UAE" in kw["system"][0]
        if kw["output_model"] is SharperCopy:
            self.drafts.append(kw["user"])
            return self.sharper or same_words(kw)
        self.user = kw["user"]
        return ag.SnapSelection(picks=self.picks)


class FakeCollector:
    key = "fake"

    def __init__(self, items: list[RawItemIn]) -> None:
        self.items = items

    def collect(self, since: datetime) -> list[RawItemIn]:
        return self.items


class FakeScalars:
    def all(self) -> list[Any]:
        return []


class FakeSession:
    def scalars(self, _q: Any) -> FakeScalars:
        return FakeScalars()


def test_full_run_never_drops_a_story_for_its_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 21 Dec 2026: «لم أجد» is wrong; any related picture, else the logo on a card, else the name."""
    cards: list[str] = []

    def fake_name_card(name: str) -> bytes:
        cards.append(name)
        return jpeg(1080, 1150)

    monkeypatch.setattr(ag, "name_card", fake_name_card)
    pages = {
        "https://pub.com/kfc": '<meta property="og:image" content="https://img.pub.com/kfc.jpg">',
        "https://pub.com/tiny": '<meta property="og:image" content="https://img.pub.com/tiny.jpg">',
        "https://pub.com/newco": '<meta property="og:image" content="https://img.pub.com/newco.jpg">',
        "https://newco.sa": '<header><img class="site-logo" src="/logo.png"></header>',
    }
    images = {
        "https://img.pub.com/kfc.jpg": jpeg(1600, 1200),
        "https://img.pub.com/tiny.jpg": jpeg(400, 300),
        "https://img.pub.com/newco.jpg": jpeg(1200, 630),
        "https://newco.sa/logo.png": png_logo(),
    }

    def respond(req: httpx.Request) -> httpx.Response:
        url = str(req.url).rstrip("/")
        if url in pages:
            return httpx.Response(200, text=pages[url], headers={"content-type": "text/html"})
        if url in images:
            ctype = "image/png" if url.endswith(".png") else "image/jpeg"
            return httpx.Response(200, content=images[url], headers={"content-type": ctype})
        return httpx.Response(404)

    picks = [
        ag.SnapPick(ref=1, headline="«كنتاكي» تطلق قائمة جديدة", caption="وصف.", region="saudi", kind="fun",
                    single_company=True, company_name_en="KFC", company_domain="kfc.com.sa"),
        ag.SnapPick(ref=2, headline="صورة صغيرة", caption="وصف.", region="saudi", kind="business",
                    single_company=False),
        ag.SnapPick(ref=3, headline="شركة «نيوكو» تجمع تمويلًا", caption="وصف.", region="saudi",
                    kind="business", single_company=True, company_name_en="NewCo", company_domain="newco.sa"),
    ]  # fmt: skip
    items = [
        item(1, "https://pub.com/kfc", "KFC menu"),
        item(2, "https://pub.com/tiny", "Tiny photo story"),
        item(3, "https://pub.com/newco", "NewCo raises"),
    ]
    llm = FakeLLM(picks)
    deps = ag.AgentDeps(
        llm=llm,
        collectors=[FakeCollector(items)],
        http=httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True),
        library=ag.LogoLibrary.load(),
        now=lambda: NOW,
    )
    opts = ag.AgentOpts(posts_per_slot={"18:00": 5})
    out = ag.prepare_posts(FakeSession(), load_config(), opts, deps, "18:00", date(2026, 12, 19))  # type: ignore[arg-type]
    heads = ["«كنتاكي» تطلق قائمة جديدة", "صورة صغيرة", "شركة «نيوكو» تجمع تمويل"]  # A66
    assert [p.post.headline for p in out] == heads  # the tiny-photo story is kept, on a name card
    assert cards == ["صورة صغيرة"]
    assert [p.logo_found for p in out] == [True, False, True]  # KFC from the library, NewCo from its site
    assert out[2].post.source_urls == ["https://pub.com/newco"]
    assert "[1]" in llm.user and "evening" in llm.user
    assert len(llm.reviews) == 2  # each finished design with a real photo was looked at
    assert "«كنتاكي» تطلق قائمة جديدة" in llm.reviews[0]  # with the post's own copy
    assert [bool(p.post.note) for p in out] == [False, True, False]  # the name card asks for a picture
    assert len(llm.logo_checks) == 1 and "«NewCo»" in llm.logo_checks[0]

    # A logo found on the web that is another brand's is not used (SADAFCO showed Mövenpick, 21 Dec 2026).
    deps.llm = FakeLLM(picks, wrong_logo=True)
    out = ag.prepare_posts(FakeSession(), load_config(), opts, deps, "18:00", date(2026, 12, 19))  # type: ignore[arg-type]
    assert [p.logo_found for p in out] == [True, False, False]

    # A design that breaks a rule is never used. The story still goes out, with the company's logo big on the
    # template (no second logo in the corner) or its name, and a note asking the team for a picture.
    for fault in ("top_text", "unnamed_person", "immodest", "other_brand", "poor_quality", "cut_or_hidden"):
        deps.llm = FakeLLM(picks, **{fault: True})
        cards.clear()
        out = ag.prepare_posts(FakeSession(), load_config(), opts, deps, "18:00", date(2026, 12, 19))  # type: ignore[arg-type]
        assert [p.post.headline for p in out] == heads
        assert [p.photo_url for p in out] == ["logo-card", "name-card", "logo-card"]
        assert all(p.post.company_logo is None and "يحتاج صورة" in p.post.note for p in out)
        assert cards == ["صورة صغيرة"]


def test_opinion_columns_are_not_news() -> None:
    alwatan = '<script type="application/ld+json">{"@context":"https://schema.org","@type":"OpinionNewsArticle"}</script>'
    assert ag.is_opinion(alwatan, "https://www.alwatan.com.sa/article/x")
    assert ag.is_opinion("", "https://www.okaz.com.sa/opinion/na/2201")
    assert ag.is_opinion("", "https://www.alwatan.com.sa/%D8%B1%D8%A3%D9%8A/2")  # /رأي/
    assert ag.is_opinion('<meta property="article:section" content="مقالات">', "https://s.com/a/1")
    assert ag.is_opinion('<meta property="article:section" content="Opinion">', "https://s.com/a/1")
    news = (
        '<script type="application/ld+json">{"@type":"NewsArticle"}</script>'
        '<meta property="article:section" content="اقتصاد">'
    )
    assert not ag.is_opinion(news, "https://www.alwatan.com.sa/article/y")
    assert not ag.is_opinion("", "https://www.arabnews.com/node/123/business-economy")


def test_team_decisions_teach_the_editor() -> None:
    from newsroom.db.models import SnapPostRow

    def r(h: str, d: str, reason: str | None = None, note: str | None = None) -> SnapPostRow:
        return SnapPostRow(headline=h, decision=d, decision_reason=reason, decision_note=note)

    rows = [
        r("«نون» تطلق هوية جديدة", "published"),
        r("أسعار الذهب اليوم", "rejected", "off_scope", "لا نغطي الأسعار"),
        r("صورة سيئة لخبر جيد", "rejected", "design"),
    ]

    class Rows:
        def scalars(self, _q: Any) -> Any:
            return type("S", (), {"all": lambda _self: rows})()

    text = ag.team_decisions(Rows(), date(2026, 12, 19))  # type: ignore[arg-type]
    assert "PUBLISHED:\n- «نون» تطلق هوية جديدة" in text
    assert "- أسعار الذهب اليوم (not our kind of story; لا نغطي الأسعار)" in text
    assert "صورة سيئة" not in text  # a photo problem says nothing about the kind of story
    assert ag.team_decisions(FakeSession(), date(2026, 12, 19)) == ""  # type: ignore[arg-type]
    assert "TEAM DECISIONS" in ag.user_prompt([], 5, [], "06:00", text)


def test_bing_links_and_big_photos_are_handled() -> None:
    import io as _io

    from PIL import Image as _Image

    from newsroom.collectors.rss import bing_article_url
    from newsroom.snapchat.photos import prepare_photo as _prepare

    link = "https://www.bing.com/news/apiclick.aspx?ref=FexRss&url=https%3a%2f%2fexample.com%2fa%3fb%3d1&c=1"
    assert bing_article_url(link) == "https://example.com/a?b=1"
    assert bing_article_url("https://example.com/x") == "https://example.com/x"
    buf = _io.BytesIO()
    _Image.new("RGB", (6000, 4000), (120, 140, 160)).save(buf, format="JPEG")
    _, info = _prepare(buf.getvalue())
    assert info.height <= 2 * 1150 + 1 or info.width <= 2 * 1080 + 1


def test_preview_serves_only_dry_run_batches(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from newsroom.snapchat import server

    batch = tmp_path / "20261219-06-agent-0123456789abcdef"
    batch.mkdir()
    (batch / "01.png").write_bytes(b"png")
    monkeypatch.setattr(server, "PREVIEW_ROOT", tmp_path)
    statuses: list[str] = []
    ok = server.preview("/preview/20261219-06-agent-0123456789abcdef/01.png", lambda s, h: statuses.append(s))
    assert ok == [b"png"] and statuses[-1].startswith("200")
    for bad in ["/preview/20261219-06-agent-0123456789abcdef/../x.png", "/preview/x/01.png"]:
        assert server.preview(bad, lambda s, h: statuses.append(s)) == [b"not found"]


def test_infobox_logo_file() -> None:
    from newsroom.snapchat.agent import infobox_logo_file

    text = "{{Infobox company\n| logo = McDonald's Golden Arches.svg\n| logo_size = 200px\n}}"
    assert infobox_logo_file(text) == "McDonald's Golden Arches.svg"
    assert infobox_logo_file("| logo = [[File:Kith logo.png|200px]]") == "Kith logo.png"
    assert infobox_logo_file("| image = Photo.jpg") is None


def test_snap_run_dry_run_prepares_in_a_child_process(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import subprocess

    from typer.testing import CliRunner

    from newsroom import cli
    from newsroom.snapchat import design, server

    monkeypatch.setattr(server, "PREVIEW_ROOT", tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        out = Path(cmd[cmd.index("--out") + 1])
        (out / "src").mkdir(parents=True)
        (out / "src" / "01.jpg").write_bytes(b"x")
        (out / "posts.yaml").write_text(
            "- headline: «A»\n  caption: b\n  photo: src/01.jpg\n", encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(design, "render_post", lambda post, template, out: out)
    result = CliRunner().invoke(cli.app, ["snap", "run", "--slot", "06:00", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert calls and calls[0][3:5] == ["snap", "prepare"]
    assert "/preview/" in result.output and "01.png" in result.output


def test_python_m_newsroom_cli_knows_every_snap_command() -> None:
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-m", "newsroom.cli", "snap", "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "prepare" in out and "run" in out


def test_wide_black_band_is_trimmed() -> None:
    from PIL import Image as _Image

    from newsroom.snapchat.photos import dark_band_edges

    img = _Image.new("RGB", (2000, 2200), (190, 170, 150))
    img.paste((0, 0, 0), (0, 0, 490, 2200))  # a quarter of the width, like a phone video frame
    left, _, right, _ = dark_band_edges(img)
    assert 480 <= left <= 492 and right == 0


def test_a_rejected_logo_is_not_the_end_of_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """«McCann MENA», 24 Dec 2026: the post went out without a logo."""
    monkeypatch.setattr(ag, "site_logo", lambda _d, _h: b"client's logo")
    monkeypatch.setattr(ag, "wikipedia_titles", lambda _n, _h: [])
    monkeypatch.setattr(ag, "app_store_logo", lambda _n, _h: None)
    monkeypatch.setattr(ag, "commons_logo", lambda _n, _h: None)
    monkeypatch.setattr(ag, "wikidata_logo", lambda _n, _h: None)
    monkeypatch.setattr(ag, "wikipedia_logo", lambda n, _h: b"mccann" if n == "McCann" else None)
    got = ag.checked_logo(
        "McCann MENA", "mccann.com", ag.LogoLibrary(), httpx.Client(), lambda logo, _n: logo == b"mccann"
    )
    assert got == b"mccann"


def test_a_new_identity_headline_gets_the_new_identity_template() -> None:
    assert ag.is_rebrand_headline("«Google» تكشف عن هويتها الجديدة")
    assert not ag.is_rebrand_headline("كاميرا أفلام من «Supreme» و«Kodak» بسعر 6,998 دولار")


def test_a_collaboration_without_its_logos_asks_for_them() -> None:
    """«Supreme» x «Kodak» and «PSG» x «Nike», 24 Dec 2026, went out with no logos and no word about it."""
    base = dict(ref=1, headline="h", caption="c", region="global", kind="fun", single_company=False)
    two = [ag.CompanyRef(name_en="Supreme"), ag.CompanyRef(name_en="Kodak")]
    assert ag.names_a_brand(ag.SnapPick(**base, companies=two))  # type: ignore[arg-type]
    assert not ag.names_a_brand(ag.SnapPick(**base))  # type: ignore[arg-type]


def test_a_first_identity_is_not_a_rebrand() -> None:
    """«عام الماء 2027», 26 Dec 2026: the bot asked twice for an old logo that never existed."""
    from newsroom.snapchat import revise, suggest

    for model in (ag.SnapPick, suggest.SuggestionCopy):
        assert "no old logo" in str(model.model_fields["rebrand"].description)
    assert "never ask for one" in revise.REVISE_RULES
    assert not ag.is_rebrand_headline("الهوية المعتمدة لعام 2027 «عام الماء»")


def test_several_companies_get_a_row_of_logos(tmp_path: Path) -> None:
    from newsroom.snapchat.photos import logo_row_count

    lib = ag.LogoLibrary()
    for k in ("alahli", "alnassr"):
        (tmp_path / f"{k}.png").write_bytes(png_logo())
        lib.by_key[ag._logo_key(k)] = tmp_path / f"{k}.png"
    base = dict(ref=1, headline="h", caption="c", region="saudi", kind="fun", single_company=False)
    pick = ag.SnapPick(**base, companies=[ag.CompanyRef(name_en="alahli"), ag.CompanyRef(name_en="alnassr")])  # type: ignore[arg-type]
    row = ag.find_logo(pick, lib, httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    assert row is not None and logo_row_count(row) == 2
    assert Image.open(io.BytesIO(row)).size == (1040, 300)  # two 260×150 tiles at 2x (bigger, 22 Dec)
    # Nike x POP MART, 26 Dec 2026: one unknown partner must not take the main company's logo away.
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    nobody = ag.CompanyRef(name_en="POP MART")
    gap = pick.model_copy(update={"companies": [*pick.companies, nobody]})
    missing: list[str] = []
    row = ag.find_logo(gap, lib, http, None, missing)
    assert row is not None and logo_row_count(row) == 2
    assert missing == ["POP MART"] and "«POP MART»" in ag.logo_note(gap, row, missing)
    # Without the main company's own logo, a partner's alone would tell the wrong story.
    partner_only = pick.model_copy(update={"companies": [nobody, *pick.companies]})
    assert ag.find_logo(partner_only, lib, http) is None
    assert ag.logo_note(pick, row, []) == ""


def test_film_posts_find_and_show_the_poster() -> None:
    poster, still = jpeg(1000, 1400), jpeg(1600, 900)
    files = {"https://img/still.jpg": still, "https://img/poster.jpg": poster}

    def handler(req: httpx.Request) -> httpx.Response:
        body = files.get(str(req.url))
        return (
            httpx.Response(200, content=body, headers={"content-type": "image/jpeg"})
            if body
            else httpx.Response(404)
        )

    class PosterLLM:
        asked = 0

        def parse(
            self, *, agent: str, system: Any, user: Any, output_model: Any, session: Any, run_id: Any
        ) -> Any:
            assert output_model is ag.PosterCheck and "«العمدة»" in user[1]["text"]
            self.asked += 1
            return ag.PosterCheck(is_poster=True)

    llm = PosterLLM()
    http = httpx.Client(transport=httpx.MockTransport(handler))
    got = ag.find_poster(list(files), "العمدة", http, llm, FakeSession())  # type: ignore[arg-type]
    assert got is not None and got[1] == "https://img/poster.jpg"
    assert llm.asked == 1  # the landscape still is never a poster, so Claude isn't asked about it
    out = Image.open(io.BytesIO(ag.with_poster(got[0])))  # the poster alone, over a blur of itself
    assert out.size[0] >= 1000


def test_logo_search_falls_back_to_a_wikipedia_search_and_commons() -> None:
    """Razan, 21 Dec 2026: the bot missed Sami Electronics' logo, which is easy to find."""
    import io as _io

    import httpx as _httpx
    from PIL import Image as _Image

    buf = _io.BytesIO()
    _Image.new("RGB", (600, 300), (20, 40, 120)).save(buf, format="PNG")
    png = buf.getvalue()

    def respond(req: _httpx.Request) -> _httpx.Response:
        if req.url.host == "commons.wikimedia.org" and req.url.path == "/w/api.php":
            return _httpx.Response(
                200, json={"query": {"search": [{"title": "File:Sami Electronics logo.png"}]}}
            )
        if req.url.host == "commons.wikimedia.org":
            return _httpx.Response(200, content=png, headers={"content-type": "image/png"})
        if req.url.host == "en.wikipedia.org" and req.url.params.get("list") == "search":
            return _httpx.Response(200, json={"query": {"search": []}})
        return _httpx.Response(404)

    http = _httpx.Client(transport=_httpx.MockTransport(respond), follow_redirects=True)
    assert ag.logo_for("Sami Electronics", None, ag.LogoLibrary(), http) is not None


def test_page_images_reads_next_js_pictures_and_skips_the_site_icon() -> None:
    """balaconah.com identity pages: og:image is the site's favicon, the logos sit in /_next/image?url=."""
    from newsroom.snapchat.agent import page_images

    html = (
        '<meta property="og:image" content="/_next/static/media/favicon-1200.7b193a6e.png">'
        '<img src="/_next/image?url=%2F_next%2Fstatic%2Fmedia%2Fsearch-icon.svg&amp;w=96&amp;q=75">'
        '<img src="/_next/image?url=https%3A%2F%2Fimages.ctfassets.net%2Fx%2Fold%2Fimage.png&amp;w=640">'
        '<img src="/_next/image?url=https%3A%2F%2Fimages.ctfassets.net%2Fx%2Fnew%2Fimage.png&amp;w=640">'
        '<img src="https://images.ctfassets.net/x/old/image.png">'
    )
    assert page_images(html, "https://www.balaconah.com/news/identities/x") == [
        "https://images.ctfassets.net/x/old/image.png",
        "https://images.ctfassets.net/x/new/image.png",
    ]


def test_snapchat_reads_the_newsrooms_official_x_accounts_too() -> None:
    from newsroom.collectors.monid import MonidCollector
    from newsroom.config import load_config

    config = load_config()
    collectors = ag.build_snap_collectors(config, ag.load_agent_opts(), "key")
    monid = [c for c in collectors if isinstance(c, MonidCollector)]
    assert monid, "Monid runs when its key is set"
    keys = [p.key for p in monid[0].opts.probes]
    assert keys[0].startswith("official_") and "snap_watch" in keys


def test_the_headline_desk_reads_the_article_and_its_words_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 24 Dec 2026: headlines were written from the title alone and restated it."""
    words = "The lawmakers asked for more matches to be free to watch without a subscription. " * 4
    page = f"<html><body><article><h1>Letter to Netflix</h1><p>{words}</p></article></body></html>"
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=page)))
    monkeypatch.setattr(ag, "name_card", lambda _n: jpeg(1080, 1150))
    pick = ag.SnapPick(ref=1, headline="صفقة تصل إلى واشنطن", caption="وصف.", region="saudi", kind="business",
                       single_company=False)  # fmt: skip
    llm = FakeLLM([pick])
    llm.sharper = SharperCopy(news="x", options=[], headline="نواب يطالبون بمباريات مجانية", caption="السبب.")
    deps = ag.AgentDeps(
        llm=llm, collectors=[FakeCollector([item(1, "https://pub.com/a", "Letter")])], http=http,
        library=ag.LogoLibrary(), now=lambda: NOW,
    )  # fmt: skip
    posts = ag.prepare_posts(FakeSession(), load_config(), ag.AgentOpts(), deps, "18:00", date(2026, 12, 24))  # type: ignore[arg-type]
    assert [(p.post.headline, p.post.caption) for p in posts] == [("نواب يطالبون بمباريات مجانية", "السبب.")]
    assert "without a subscription" in llm.drafts[0]


def test_a_story_whose_own_photo_fails_gets_one_from_other_articles() -> None:
    """21 Dec 2026: 5 posts at 18:00 because every story whose first photo failed was dropped."""

    def respond(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "bing.com" in url:
            rss = "<rss><channel><item><News:Image>https://img.other.com/big.jpg</News:Image></item></channel></rss>"
            return httpx.Response(200, text=rss, headers={"content-type": "application/rss+xml"})
        if url.rstrip("/") == "https://pub.com/tiny":
            page = '<meta property="og:image" content="https://img.pub.com/tiny.jpg">'
            return httpx.Response(200, text=page, headers={"content-type": "text/html"})
        if url == "https://img.pub.com/tiny.jpg":
            return httpx.Response(200, content=jpeg(400, 300), headers={"content-type": "image/jpeg"})
        if url == "https://img.other.com/big.jpg":
            return httpx.Response(200, content=jpeg(1600, 1200), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    picks = [
        ag.SnapPick(ref=1, headline="مؤشر الفنادق يرتفع", caption="وصف.", region="saudi", kind="business",
                    single_company=False),
    ]  # fmt: skip
    deps = ag.AgentDeps(
        llm=FakeLLM(picks),
        collectors=[FakeCollector([item(1, "https://pub.com/tiny", "Hotel occupancy rises")])],
        http=httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True),
        library=ag.LogoLibrary.load(),
        now=lambda: NOW,
    )
    opts = ag.AgentOpts(posts_per_slot={"18:00": 5})
    out = ag.prepare_posts(FakeSession(), load_config(), opts, deps, "18:00", date(2026, 12, 21))  # type: ignore[arg-type]
    assert [p.photo_url for p in out] == ["https://img.other.com/big.jpg"]


def test_logo_card_keeps_the_logo_whole_and_readable() -> None:
    """The last-resort picture: the company's own logo, only scaled, below Snapchat's top band."""
    dark = Image.new("RGBA", (500, 200), (0, 0, 0, 0))  # a transparent PNG with a 4:1 wordmark
    dark.paste((20, 20, 20, 255), (50, 50, 450, 150))
    white = Image.new("RGBA", (500, 200), (0, 0, 0, 0))
    white.paste((255, 255, 255, 255), (50, 50, 450, 150))
    for logo, bg in ((dark, ag.CARD_LIGHT), (white, ag.CARD_DARK)):
        buf = io.BytesIO()
        logo.save(buf, "PNG")
        card = Image.open(io.BytesIO(ag.logo_card(buf.getvalue()))).convert("RGB")
        assert card.size == (1080, 1150)
        assert all(abs(a - b) < 6 for a, b in zip(card.getpixel((5, 5)), bg, strict=True))  # type: ignore[arg-type]
        box = Image.eval(card, lambda v: 255 if v < 128 else 0).getbbox() if bg == ag.CARD_LIGHT else None
        if box is not None:
            w, h = box[2] - box[0], box[3] - box[1]
            assert abs(w / h - 4.0) < 0.05  # uniform scale only: never stretched
            assert box[1] > 192  # nothing under Snapchat's top buttons


def test_the_logo_check_knows_which_story_the_name_comes_from() -> None:
    """«Shura Council», 22 Dec 2026: the emblem of a group in Iraq was found for the Saudi council."""
    asked: list[str] = []

    class LLM:
        def parse(self, **kw: Any) -> Any:
            asked.append(kw["user"][1]["text"])
            return ag.LogoCheck(is_the_logo=False)

    out = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(out, "PNG")
    story = "«مجلس الشورى» يدعو الجامعات"
    assert ag.logo_is(LLM(), None, out.getvalue(), "Shura Council", story=story) is False  # type: ignore[arg-type]
    assert story in asked[0] and "another country" in asked[0]


def test_a_busy_wikimedia_is_asked_again_after_the_wait() -> None:
    calls: list[str] = []

    def answer_(r: httpx.Request) -> httpx.Response:
        calls.append(str(r.url))
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "1"})
        return httpx.Response(200, json={"query": {"search": [{"title": "Jahez"}]}})

    http = httpx.Client(transport=httpx.MockTransport(answer_))
    assert ag.wikipedia_titles("Jahez", http) == ["Jahez"] and len(calls) == 2


def test_wikipedia_titles_are_read_in_one_request_and_redirects_followed() -> None:
    asked: list[httpx.Request] = []

    def reply(r: httpx.Request) -> httpx.Response:
        asked.append(r)
        if "FilePath" in str(r.url):
            assert "Miniso_logo.png" in str(r.url)
            return httpx.Response(200, content=png_logo(), headers={"content-type": "image/png"})
        page = {
            "title": "MINISO",
            "revisions": [{"slots": {"main": {"content": "| logo = Miniso logo.png"}}}],
        }
        query = {"redirects": [{"from": "Miniso", "to": "MINISO"}], "pages": [page]}
        return httpx.Response(200, json={"query": query})

    assert ag.wikipedia_logo("Miniso", httpx.Client(transport=httpx.MockTransport(reply))) is not None
    assert len(asked) == 2 and asked[0].url.params["titles"].startswith("Miniso|Miniso (company)")


def test_a_young_app_gets_its_icon_from_the_app_store() -> None:
    apps = [
        {"trackName": "Spicey Games", "artworkUrl512": "https://a/wrong.png"},
        {"trackName": "SPICE: Dine & earn", "artworkUrl512": "https://a/right.png"},
    ]

    def reply(r: httpx.Request) -> httpx.Response:
        if r.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": apps})
        assert r.url.path == "/right.png"
        return httpx.Response(200, content=png_logo(), headers={"content-type": "image/png"})

    assert ag.app_store_logo("SPICE", httpx.Client(transport=httpx.MockTransport(reply))) is not None


def test_the_whole_picture_comes_before_its_cropped_share_copy() -> None:
    """LeBron James's crown, 23 Dec 2026: the og:image was a 1200x630 crop."""
    html = '<meta property="og:image" content="https://c.x/a.jpg?w=1200&amp;h=630&amp;fit=crop">'
    assert ag.page_images(html, "https://site.com/")[0] == "https://c.x/a.jpg?w=1200"
    assert ag.uncropped("https://c.x/a.jpg?w=800&h=500&crop=1") == "https://c.x/a.jpg?w=800"
    assert ag.uncropped("https://c.x/a.jpg?w=800&fit=max") is None


@pytest.mark.parametrize("stand_in", [True, False])
def test_a_rebrand_without_its_logos_never_shows_a_typeset_logo(
    monkeypatch: pytest.MonkeyPatch, stand_in: bool
) -> None:
    """AGFUND, 23 Dec 2026: the name in Latin capitals looked like the new logo."""
    from types import SimpleNamespace

    from newsroom.snapchat.designer import NOTE_REBRAND, Brief, Designed

    named: list[str] = []
    monkeypatch.setattr(ag, "name_card", lambda name: named.append(name) or b"card")
    monkeypatch.setattr(ag, "frame_photo", lambda data: data)
    made = Designed(b"photo", "name-card" if stand_in else "https://x/event.jpg", None, "", 2)
    designer = SimpleNamespace(design=lambda brief: made)
    brief = Brief(
        headline="«أجفند» يكشف عن هويته الجديدة", caption="", own_urls=[], story="", company="AGFUND"
    )
    got = ag.design_rebrand(designer, brief, [], SimpleNamespace(http=None, llm=None), None)  # type: ignore[arg-type]
    assert got.note == NOTE_REBRAND and got.logo is None
    assert (got.photo, named) == ((b"card", ["«أجفند»"]) if stand_in else (b"photo", []))


def test_a_club_crest_is_found_whatever_its_file_is_called() -> None:
    """«Al Shabab FC», 27 Dec 2026: its crest is «Al Shabab FC (Riyadh).svg», with no "logo" in the name."""
    assert ag.infobox_logo_file("| image = Al Shabab FC (Riyadh).svg") == "Al Shabab FC (Riyadh).svg"
    assert (
        ag.infobox_logo_file("| logo = {{dark mode switch|[[File:YouTube 2024.svg|x]]") == "YouTube 2024.svg"
    )
    assert ag.infobox_logo_file("| logo = Omnicom_logo.webp") == "Omnicom_logo.webp"
    assert ag.infobox_logo_file("| logo = \n| image = Tower in Riyadh.jpg") is None


def test_wikidata_gives_the_current_logo() -> None:
    def reply(r: httpx.Request) -> httpx.Response:
        if "FilePath" in str(r.url):
            assert "New_logo.svg" in str(r.url) and "width=960" in str(r.url)
            return httpx.Response(200, content=png_logo(), headers={"content-type": "image/png"})
        if r.url.params["action"] == "wbsearchentities":
            return httpx.Response(200, json={"search": [{"id": "Q1"}]})
        claims = [
            {"rank": k, "mainsnak": {"datavalue": {"value": v}}}
            for k, v in (("preferred", "New logo.svg"), ("normal", "Old logo.svg"))
        ]
        return httpx.Response(200, json={"entities": {"Q1": {"claims": {"P154": claims}}}})

    http = httpx.Client(transport=httpx.MockTransport(reply))
    assert ag.wikidata_logo("Dar Al Arkan", http) is not None


def test_a_logo_drawn_in_the_page_is_read() -> None:
    page = '<header><a class="site-logo" href="/"><svg viewBox="0 0 9 3"><path d="M0 0h9v3z"/></svg></a>'
    assert len(ag.inline_logos(page)) == 1 and b"xmlns" in ag.inline_logos(page)[0]
    assert ag.inline_logos('<div class="logo"><svg><use href="#a"/></svg></div>') == []


def test_every_shipped_logo_opens_and_is_big_enough() -> None:
    from newsroom.snapchat.photos import prepare_logo

    files = {p for p in ag.LogoLibrary.load().by_key.values()}
    assert all(p.exists() for p in files)
    assert all(prepare_logo(p.read_bytes()) for p in files)


find_wasmenia = ag.wasmenia_logo  # the real one: conftest replaces it in every test


def _wasmenia(entries: list[dict[str, Any]]) -> httpx.Client:
    logo = Image.new("RGBA", (800, 300), (0, 80, 200, 255))
    buf = io.BytesIO()
    logo.save(buf, format="PNG")

    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/logos":
            return httpx.Response(200, json={"data": entries})
        assert req.url.path == "/uploads/current.png"  # an old or another company's file is never opened
        return httpx.Response(200, content=buf.getvalue(), headers={"content-type": "image/png"})

    return httpx.Client(transport=httpx.MockTransport(respond))


def test_wasmenia_gives_the_current_logo_of_exactly_that_company() -> None:
    entries = [
        {"title": "موبايلي", "engtitle": "Mobily", "type": "قديم", "logo": {"url": "/uploads/old.png"}},
        {"title": "موبايلي باي ", "engtitle": "Mobily pay ", "type": "", "logo": {"url": "/uploads/pay.png"}},
        {"title": "موبايلي", "engtitle": "Mobily", "type": "جديد", "logo": {"url": "/uploads/current.png"}},
    ]
    assert find_wasmenia("Mobily", _wasmenia(entries)) is not None
    assert find_wasmenia("موبايلي", _wasmenia(entries)) is not None
    assert find_wasmenia("Mobily", _wasmenia(entries[:2])) is None
    bank = [{"title": "مصرف الراجحي", "engtitle": "alrajhi bank", "logo": {"url": "/uploads/current.png"}}]
    assert find_wasmenia("Al Rajhi Bank", _wasmenia(bank)) is not None
    assert find_wasmenia("Sulaiman Al Rajhi Foundation", _wasmenia(bank)) is None


def test_wasmenia_is_searched_by_the_telling_word_of_a_ministry() -> None:
    """29 Dec 2026: it was asked for «Ministry», whose first page held other ministries only."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["filters[$or][0][title][$containsi]"])
        return httpx.Response(200, json={"data": []})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    for name in ("Ministry of Interior", "وزارة الداخلية", "Ministry of Sport"):
        find_wasmenia(name, http)
    assert asked == ["Interior", "داخلية", "Sport"]
    assert ag._company_key("Ministry of Sport") == ag._company_key("Ministry of Sports")
    assert ag._company_key("Cover Development and Care") == ag._company_key("cover development & care")


def test_the_editor_sees_which_account_posted_the_news() -> None:
    """@Mobily's own offer went out as «stc» news: its text never names the company (30 Dec 2026)."""
    from newsroom.schemas import RawItemIn

    url = "https://x.com/Mobily/status/2137902821269758110"
    item = RawItemIn(
        source_key="social_x_brands", url=url, title="باقات مفوتر شامل تقدرك", body="صار +iCloud"
    )
    assert "posted on X by @Mobily" in ag.user_prompt([ag.Candidate(1, item)], 5, [], "06:00")
    article = RawItemIn(source_key="sabq", url="https://sabq.org/a", title="خبر", body="نص")
    assert "posted on X" not in ag.user_prompt([ag.Candidate(1, article)], 5, [], "06:00")

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"tweet": {"author": {"name": "موبايلي", "screen_name": "Mobily"}}})

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        assert ag.tweet_author(url, http) == "موبايلي (@Mobily)"
        assert ag.tweet_author("https://sabq.org/a", http) == ""
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))) as http:
        assert ag.tweet_author(url, http) == "@Mobily"


def test_a_bare_name_is_looked_up_on_the_companys_own_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """PHD, Anomaly: the editor gives only the name, and the logo is on the company's site (1 Jan 2027)."""

    class Knows:
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is ag.CompanyLeads:
                return ag.CompanyLeads(domains=["acme.com"], names=["Acme Group"])
            return ag.LogoCheck(is_the_logo=True)

    asked: list[str | None] = []

    def found(name: str | None, domain: str | None, *_a: Any) -> Any:
        asked.append(domain)
        return iter([])

    buf = io.BytesIO()
    Image.new("RGB", (600, 200), (200, 30, 30)).save(buf, "PNG")
    monkeypatch.setattr(ag, "found_logos", found)
    monkeypatch.setattr(ag, "led_logos", lambda leads, *_a: iter([buf.getvalue()] if leads.names else []))
    pick = ag.SnapPick(
        ref=1, headline="h", caption="c", region="global", kind="business", single_company=False,
        company_name_en="Acme",
    )  # fmt: skip
    judge = ag.LogoJudge(Knows(), None, "h")  # type: ignore[arg-type]
    judge.complete(pick)
    assert pick.company_domain == "acme.com"
    assert ag.find_logo(pick, ag.LogoLibrary(), httpx.Client(), judge) == buf.getvalue()
    assert asked == ["acme.com"]
