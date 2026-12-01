from datetime import UTC, datetime

from newsroom.collectors.balaconah_site import extract_title, parse_sitemap, section_for
from newsroom.collectors.base import collect_all
from newsroom.collectors.rss import RSSCollector, clean_text, google_news_url, parse_feed
from newsroom.schemas import RawItemIn

from .conftest import FIXTURES


def test_parse_feed_cleans_wordpress_footer() -> None:
    items = parse_feed((FIXTURES / "campaignme_feed.xml").read_bytes(), "campaign_me", "en")
    assert len(items) == 3
    first = items[0]
    assert first.title == "McCANN MENA appoints Tarek Ali Ahmad as CEO of McCANN UAE"
    assert first.external_id == "https://campaignme.com/?p=131434"
    assert first.published_at == datetime(2026, 11, 30, 12, 39, 52, tzinfo=UTC)
    assert first.body and "appeared first on" not in first.body
    assert "talabat‘s" in (items[1].body or "")


def test_rss_collector_filters_by_window() -> None:
    c = RSSCollector("campaign_me", "https://example.invalid/feed", "en")
    c.fetch = lambda: (FIXTURES / "campaignme_feed.xml").read_bytes()  # type: ignore[method-assign]
    items = c.collect(since=datetime(2026, 11, 29, tzinfo=UTC))
    assert len(items) == 2


def test_clean_text() -> None:
    assert clean_text("<p>a &amp; b</p>\n  c") == "a & b c"
    assert clean_text(None) is None


def test_google_news_url_arabic() -> None:
    url = google_news_url("حملة إعلانية", "ar")
    assert "hl=ar" in url and "gl=SA" in url and "%D8" in url


def test_sitemap() -> None:
    children, entries = parse_sitemap((FIXTURES / "sitemap.xml").read_bytes())
    assert children == []
    sections = {e.section for e in entries}
    assert sections == {"identities", "appointments", "opinion"}
    assert all(e.published_at and e.published_at.tzinfo for e in entries)
    assert section_for("https://www.balaconah.com/jobs/x") is None


def test_extract_title() -> None:
    html = '<head><meta property="og:title" content="هوية «ماكلارين» | بلكونة"></head>'
    assert extract_title(html) == "هوية «ماكلارين»"


def test_collect_all_isolates_failures() -> None:
    class Good:
        key = "good"

        def collect(self, since: datetime) -> list[RawItemIn]:
            return [RawItemIn(source_key="good", title="t", url="https://x")]

    class Bad:
        key = "bad"

        def collect(self, since: datetime) -> list[RawItemIn]:
            raise RuntimeError("boom")

    r = collect_all([Good(), Bad()], since=datetime.now(UTC))
    assert len(r.items) == 1 and "bad" in r.errors and r.per_source == {"good": 1}
