"""RSS/Atom collector: curated publisher feeds and Google News RSS search queries."""

from __future__ import annotations

import calendar
import html
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

import feedparser
import httpx

from newsroom.collectors.base import http_client
from newsroom.schemas import RawItemIn

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def clean_text(value: str | None, limit: int = 4000) -> str | None:
    if not value:
        return None
    text = _WS.sub(" ", html.unescape(_TAG.sub(" ", value))).strip()
    # WordPress footer: "The post X appeared first on Y."
    text = re.sub(r"The post .{0,300} appeared first on .{0,100}\.?$", "", text).strip()
    return text[:limit] or None


def _entry_time(entry: Any) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        t = entry.get(attr)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz=UTC)
    return None


def parse_feed(content: bytes | str, source_key: str, language: str | None) -> list[RawItemIn]:
    feed = feedparser.parse(content)
    items: list[RawItemIn] = []
    for e in feed.entries:
        url = e.get("link")
        title = clean_text(e.get("title"), 500)
        if not url or not title:
            continue
        body = clean_text(e.get("summary") or e.get("description"))
        items.append(
            RawItemIn(
                source_key=source_key,
                external_id=e.get("id") or e.get("guid") or url,
                url=url,
                title=title,
                body=body,
                author=e.get("author"),
                published_at=_entry_time(e),
                language=language,
            )
        )
    return items


class RSSCollector:
    def __init__(self, key: str, url: str, language: str | None = None) -> None:
        self.key = key
        self.url = url
        self.language = language

    def fetch(self) -> bytes:
        with http_client() as client:
            resp = client.get(self.url)
            resp.raise_for_status()
            return resp.content

    def collect(self, since: datetime) -> list[RawItemIn]:
        items = parse_feed(self.fetch(), self.key, self.language)
        return [i for i in items if i.published_at is None or i.published_at >= since]


def google_news_url(query: str, language: str) -> str:
    if language == "ar":
        return f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ar&gl=SA&ceid=SA:ar"
    return f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"


def bing_news_url(query: str, language: str) -> str:
    market = "ar-SA" if language == "ar" else "en-US"
    return (
        f"https://www.bing.com/news/search?q={quote_plus(query)}&format=rss&mkt={market}&setlang={language}"
    )


def bing_article_url(url: str) -> str:
    """Bing News RSS links go through bing.com/news/apiclick.aspx?...&url=<article>; return the article."""
    parsed = urlparse(url)
    if parsed.netloc.endswith("bing.com"):
        target = parse_qs(parsed.query).get("url")
        if target and target[0].startswith("http"):
            return target[0]
    return url


class GoogleNewsCollector(RSSCollector):
    """One Google News RSS search per query. Unofficial endpoint: may change without notice."""

    def __init__(self, query: str, language: str) -> None:
        slug = re.sub(r"\W+", "_", query).strip("_").lower()[:40]
        super().__init__(f"gnews_{language}_{slug}", google_news_url(query, language), language)
        self.fallback_url = bing_news_url(query, language)

    def fetch(self) -> bytes:
        """Bing News RSS first, Google News when Bing fails.

        From Render, Google answers most searches with 503, and even when its feed loads, its article
        links can't be opened (they need a Google call that answers 429). Bing's links name the article.
        """
        try:
            with http_client() as client:
                resp = client.get(self.fallback_url)
                resp.raise_for_status()
                return resp.content
        except httpx.HTTPError:
            return super().fetch()

    def collect(self, since: datetime) -> list[RawItemIn]:
        return [i.model_copy(update={"url": bing_article_url(str(i.url))}) for i in super().collect(since)]
