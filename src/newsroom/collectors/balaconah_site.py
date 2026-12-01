"""Balaconah website archive sync via its public sitemap.

Used for the "already covered?" check and as voice examples. If Balaconah grants a read-only
Contentful delivery token, replace this with the Contentful API (cleaner metadata).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree

from newsroom.collectors.base import http_client

NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
# URL path prefix -> editorial_profile section key
SECTION_BY_PREFIX = {
    "news/identities": "identities",
    "appointment": "appointments",
    "articles": "articles",
    "opinion": "opinion",
    "coverage": "coverage",
    "news": "news",
    "ads": "ads_library",
    "live-reports": "live_reports",
}


@dataclass
class ArchiveEntry:
    url: str
    title: str
    section: str | None
    published_at: datetime | None


def section_for(url: str) -> str | None:
    path = urlparse(url).path.strip("/")
    for prefix, section in SECTION_BY_PREFIX.items():
        if path.startswith(prefix + "/"):
            return section
    return None


def title_from_url(url: str) -> str:
    slug = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
    return re.sub(r"[-_]+", " ", slug).strip()


def parse_sitemap(xml: bytes) -> tuple[list[str], list[ArchiveEntry]]:
    """Return (child sitemap URLs, page entries)."""
    root = ElementTree.fromstring(xml)
    children = [e.text.strip() for e in root.findall("sm:sitemap/sm:loc", NS) if e.text]
    entries: list[ArchiveEntry] = []
    for u in root.findall("sm:url", NS):
        loc = u.find("sm:loc", NS)
        if loc is None or not loc.text:
            continue
        url = loc.text.strip()
        section = section_for(url)
        if section is None:
            continue
        lastmod = u.find("sm:lastmod", NS)
        published = None
        if lastmod is not None and lastmod.text:
            try:
                published = datetime.fromisoformat(lastmod.text.strip().replace("Z", "+00:00"))
                if published.tzinfo is None:
                    published = published.replace(tzinfo=UTC)
            except ValueError:
                published = None
        entries.append(ArchiveEntry(url, title_from_url(url), section, published))
    return children, entries


def fetch_archive(base_url: str, max_sitemaps: int = 20) -> list[ArchiveEntry]:
    out: list[ArchiveEntry] = []
    queue = [base_url.rstrip("/") + "/sitemap.xml"]
    seen: set[str] = set()
    with http_client() as client:
        while queue and len(seen) < max_sitemaps:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            resp = client.get(url)
            resp.raise_for_status()
            children, entries = parse_sitemap(resp.content)
            queue.extend(children)
            out.extend(entries)
    return out


_OG_TITLE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', re.IGNORECASE)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def extract_title(page_html: str) -> str | None:
    m = _OG_TITLE.search(page_html) or _TITLE.search(page_html)
    if not m:
        return None
    title = re.sub(r"\s+", " ", m.group(1)).strip()
    return re.sub(r"\s*[|\-–]\s*بلكونة\s*$", "", title) or None


def enrich_titles(entries: list[ArchiveEntry], limit: int = 150) -> None:
    """Sitemap slugs are transliterated; fetch real Arabic titles for the newest entries."""
    newest = sorted(
        (e for e in entries if e.published_at),
        key=lambda e: e.published_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )[:limit]
    with http_client(timeout=10) as client:
        for e in newest:
            try:
                resp = client.get(e.url)
                if resp.status_code == 200:
                    e.title = extract_title(resp.text) or e.title
            except Exception:  # noqa: BLE001 - a missing title is not fatal
                continue
