"""Stories the team suggests by pasting a link in #balaconah-snapchat (Razan, 19 Dec 2026).

The web service hears the message, reacts 👀 and runs ``newsroom snap suggest`` in a child process (so
Chromium never shares the web service's 512 MB). That reads the link (a tweet through fxtwitter, or an
article page), asks Claude for the headline and caption in Balaconah's style, finds the real photo and the
company logo, adds a screenshot of the tweet only when the tweet itself is the news, and replies under the
link with the finished design. Suggested stories are kept as the strongest examples of wanted news.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from html import unescape
from itertools import zip_longest
from typing import Any

import httpx
import structlog
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from newsroom.config import Config, get_env
from newsroom.llm import LLMError, LLMProtocol
from newsroom.snapchat import agent as ag
from newsroom.snapchat.copydesk import sharpen
from newsroom.snapchat.designer import UPLOAD_UPSCALE, Brief, Designed, Designer
from newsroom.snapchat.slack import OutgoingPost

log = structlog.get_logger()

SLACK_LINK = re.compile(r"<(https?://[^>|\s]+)(?:\|[^>]*)?>")
MAX_LINKS = 3
MAX_ARTICLES = 10  # opened per photo search
WEB_SEARCHES = 3  # searches of the whole web, for a post whose first round found nothing
WEB_PAGES = 14  # pages opened from them
_NO_PICTURES = re.compile(  # they refuse the server, or their pictures may not be used
    r"(?:^|\.)(?:x|twitter|facebook|instagram|tiktok|linkedin|youtube|pinterest|threads|reddit|shutterstock"
    r"|gettyimages|alamy|istockphoto|dreamstime|depositphotos|freepik|adobe|wasmenia|brandsoftheworld)\.",
    re.I,
)
MAX_PER_ARTICLE = 4  # an article's first pictures; later ones belong to other stories


class SuggestionError(Exception):
    """Something the team should hear about, in Arabic, as a reply under their link."""


def links_in(text: str) -> list[str]:
    """Links in a Slack message (Slack wraps them as <url> or <url|label>), without Slack's own."""
    out = [unescape(u) for u in SLACK_LINK.findall(text or "")]
    return list(dict.fromkeys(u for u in out if "slack.com" not in u))[:MAX_LINKS]


class SuggestionCopy(BaseModel):
    headline: str = Field(description="Arabic headline, 8-10 words, at most about 60 characters.")
    caption: str = Field(description="One Arabic sentence with the key detail, at most about 110 characters.")
    single_company: bool = Field(description="True when the story is about one company or brand.")
    company_name_en: str | None = Field(default=None, description="That company's usual Latin name, or null.")
    company_domain: str | None = Field(default=None, description="That company's website domain, or null.")
    companies: list[ag.CompanyRef] = Field(
        default_factory=list,
        description="When the story is about 2-4 companies, authorities, brands or clubs: each of them, "
        "in the order the copy names them, so all their logos show. Else empty.",
    )
    rebrand: bool = Field(
        default=False,
        description="True when an existing brand or organisation REPLACES its visual identity or logo. "
        "False for the FIRST identity of something new (a national year such as «عام الماء 2027», an event, "
        "a new company): it has no old logo to show.",
    )
    title_work: str | None = Field(
        default=None,
        description="When the story is about a film, series, play, show, album, game or BOOK (incl. a "
        "series based on a novel): its title as on its poster or cover. Its poster/cover goes on the post.",
    )
    search_query: str = Field(
        default="",
        description="A short web news search (Arabic or English, as the story is best known) that finds "
        "other articles about this same story, to look for a better photo. E.g. «مسلسل بنات الرياض».",
    )
    news_unclear: bool = Field(
        default=False,
        description="True when the source does not say what the news actually is, e.g. a tweet that only "
        "links to an X article or a page you cannot see. Never write a post about the act of posting "
        "(«تنشر مقالًا جديدًا»); say the news is unclear instead.",
    )
    embed_tweet: bool = Field(
        description="Tweets only. True when the tweet ITSELF is the news: a person's statement, quote, "
        "praise, "
        "reaction or announcement in their own words. False when the tweet just shares news that the story "
        "photo tells better (a rebrand, a product, a campaign, an opening). Always false for articles."
    )


@dataclass
class Source:
    url: str
    title: str
    text: str
    author: str = ""
    is_tweet: bool = False
    photo_urls: list[str] = field(default_factory=list)


def read_source(url: str, http: httpx.Client) -> Source:
    m = ag._TWEET.match(url)
    if m:
        resp = http.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}")
        resp.raise_for_status()
        tw: dict[str, Any] = resp.json().get("tweet") or {}
        author = tw.get("author") or {}
        media = tw.get("media") or {}
        photos = [p["url"] for p in media.get("photos") or [] if p.get("url")]
        photos += [v["thumbnail_url"] for v in media.get("videos") or [] if v.get("thumbnail_url")]
        text = str(tw.get("text") or "")
        linked = [u for u in re.findall(r"https?://\S+", text) if "x.com" not in u and "twitter.com" not in u]
        for article in linked[:1]:  # a tweet sharing an article: its photo is usually the better one
            try:
                page = http.get(article, headers=ag.BROWSER_HEADERS)
                photos += ag.page_images(page.text, str(page.url))
            except httpx.HTTPError:
                pass
        name = f"{author.get('name', '')} (@{author.get('screen_name', m.group(1))})"
        return Source(url, f"Tweet by {name}", text, name, True, photos)
    page = http.get(url, headers=ag.BROWSER_HEADERS)
    page.raise_for_status()
    html = page.text
    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return Source(
        str(page.url),
        unescape(title_m.group(1)).strip() if title_m else "",
        ag.article_text(html),
        photo_urls=ag.page_images(html, str(page.url)),
    )


def suggestion_prompt(src: Source, remark: str = "") -> str:
    kind = "a TWEET" if src.is_tweet else "an ARTICLE"
    return (
        f"Someone on Balaconah's team suggested this story ({kind}) for Snapchat. "
        "It is on-scope by definition: "
        "write the post for it following the HOW TO WRITE rules. Restate only what the source says.\n\n"
        f"URL: {src.url}\nTITLE: {src.title}\nTEXT:\n{src.text}"
        + (
            f"\n\nThe first try was refused. THE TEAM'S REPLY ABOUT THIS STORY, which you follow: {remark}"
            if remark.strip()
            else ""
        )
    )


def more_photo_urls(
    query: str, http: httpx.Client, skip: Sequence[str] = (), articles: int = 4, lead_only: bool = False
) -> list[str]:
    """Photos from other articles about the same story (Bing News search), for when the suggested link
    has none we can use (Razan, 20 Dec 2026: "why can't it read the story and search for a photo?").
    ``lead_only`` keeps each article's own lead picture (og/twitter image) and skips the pictures of other
    stories in its sidebars, so more articles can be read for a named person."""
    from newsroom.collectors.rss import bing_article_url, bing_news_url

    if not query.strip():
        return []
    lang = "ar" if re.search(r"[\u0600-\u06FF]", query) else "en"
    try:
        feed = http.get(bing_news_url(query, lang), headers=ag.BROWSER_HEADERS)
        feed.raise_for_status()
    except httpx.HTTPError:
        return []
    thumbs = [unescape(u) for u in re.findall(r"<News:Image>([^<]+)</News:Image>", feed.text)]
    leads: list[str] = []  # each article's lead picture is about its story; later ones often are not
    others: list[str] = []
    links = [bing_article_url(unescape(u)) for u in re.findall(r"<link>([^<]+)</link>", feed.text)]
    # Many news sites refuse the server or show no picture (Yahoo, MSN, USA Today), so articles are opened
    # until ``articles`` of them gave a picture, not just the first few (Jay-Z, 22 Dec 2026).
    gave = 0
    for link in [u for u in links if "bing.com" not in httpx.URL(u).host][:MAX_ARTICLES]:
        if gave >= articles:
            break
        try:
            page = http.get(link, headers=ag.BROWSER_HEADERS)
            if page.status_code == 200 and not ag.is_opinion(page.text, str(page.url)):
                images = ag.page_images(page.text, str(page.url))[: 1 if lead_only else MAX_PER_ARTICLE]
                gave += bool(images)
                leads += images[:1]
                others += images[1:]
        except httpx.HTTPError:
            continue
    out: list[str] = []
    for u in [unescape(f) for f in leads + others] + [t for t in thumbs if not _bing_thumb(t)]:
        if u.startswith("http") and u not in out and u not in skip:
            out.append(u)
    log.info("snap.suggest.more_photos", query=query[:80], found=len(out))
    return out


_web_limited = False  # set for the rest of the process once a search shows it

WEB_SEARCH_ROLE = """You find pictures for a Saudi news brand's posts by searching the web. You never answer
from memory: you search, and the pages your searches return are opened by a program that takes
their pictures."""


def web_photo_urls(
    wanted: str, story: str, llm: LLMProtocol, session: Session, http: httpx.Client, skip: Sequence[str] = ()
) -> list[str]:
    """Photos from a search of the whole web, as a person would do it (Razan, 28 Dec 2026: "the bot is still
    too lazy to find pictures"). Bing News only knows today's articles and Commons mostly famous places, so a
    Riyadh cinema, a bank's cards or an esports team had no picture at all. The pages come from the search
    results themselves; each gives its own lead pictures."""
    global _web_limited
    if _web_limited:
        return []
    try:
        found = llm.research(
            agent="snapchat_search",
            system=[WEB_SEARCH_ROLE],
            user=f"STORY: {story}\nPICTURE WANTED: {wanted}\n\nMake different searches, in Arabic and in "
            "English, for pages that carry large, real photos of it: the company's own site and press room, "
            "earlier news about the same company, place or product, the venue, its architect or contractor. "
            "Not social networks, stock-photo shops or logo sites. When done, answer only: done.",
            session=session,
            run_id=None,
            max_searches=WEB_SEARCHES,
        )
    except LLMError as exc:
        log.warning("snap.suggest.web_search_failed", wanted=wanted[:80], error=str(exc)[:200])
        return []
    if len({ag._registrable(u) for u in found.urls}) < 2:
        # The Anthropic organisation's settings can limit web search to its own sites (found 28 Dec 2026):
        # nothing useful comes back, so the rest of this send does not pay for more.
        log.warning("snap.suggest.web_search_limited", urls=found.urls[:3])
        _web_limited = True
        return []
    pages = [u for u in found.urls if not _NO_PICTURES.search(httpx.URL(u).host)][:WEB_PAGES]

    def read(url: str) -> list[str]:
        try:
            page = http.get(url, headers=ag.BROWSER_HEADERS)
            if page.status_code != 200 or ag.is_opinion(page.text, str(page.url)):
                return []
            return ag.page_images(page.text, str(page.url))[:MAX_PER_ARTICLE]
        except (httpx.HTTPError, httpx.InvalidURL):
            return []

    with ThreadPoolExecutor(max_workers=4) as pool:
        lists = list(pool.map(read, pages))
    out = [u for group in zip_longest(*lists) for u in group if u and u not in skip]
    out = list(dict.fromkeys(out))
    log.info("snap.suggest.web_photos", wanted=wanted[:80], pages=len(pages), found=len(out))
    return out


def _bing_thumb(url: str) -> bool:
    """Bing's own copies are at most 700 px wide: never sharp enough, they only use up the tries."""
    return httpx.URL(url).host.endswith("bing.com") and "/th" in url


def commons_photo_urls(query: str, http: httpx.Client) -> list[str]:
    """Photos from Wikimedia Commons (free): places, buildings, well-known people and brands, usually large
    and without another outlet's logo."""
    if not query.strip():
        return []
    params: dict[str, str | int] = {
        **IMAGE_INFO, "generator": "search", "gsrnamespace": 6, "gsrlimit": 12,
        "gsrsearch": f"{query} filemime:image/jpeg filew:>{MIN_W - 1} fileh:>{MIN_H - 1}",
    }  # fmt: skip
    try:
        resp = ag.wiki_get(http, "https://commons.wikimedia.org/w/api.php", params)
        resp.raise_for_status()
        answer = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.info("snap.suggest.commons_failed", query=query[:80], error=str(exc)[:120])
        return openverse_photo_urls(query, http)
    if "error" not in answer:
        pages = sorted(_pages(answer), key=lambda p: p.get("index", 0))
        out = [u for p in pages if (u := _big_photo(p))]
        log.info("snap.suggest.commons_photos", query=query[:80], found=len(out))
        return out
    # The search answers 200 with «too busy» most of the time from a shared server, and asking again at once
    # only earns a 50-second ban. It was read as "no pictures" until 24 Dec 2026.
    log.info("snap.suggest.commons_busy", query=query[:80], error=str(answer["error"])[:120])
    return openverse_photo_urls(query, http)


MIN_W, MIN_H = 1000, 700  # smaller ones are not sharp enough for the frame
IMAGE_INFO: dict[str, str | int] = {
    "action": "query", "format": "json", "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 1920,
}  # fmt: skip


def _pages(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return list(((answer.get("query") or {}).get("pages") or {}).values())


def _big_photo(page: dict[str, Any]) -> str | None:
    info = (page.get("imageinfo") or [{}])[0]
    big = info.get("width", 0) >= MIN_W and info.get("height", 0) >= MIN_H
    return info.get("thumburl") or info["url"] if big and info.get("mime") == "image/jpeg" else None


def openverse_photo_urls(query: str, http: httpx.Client) -> list[str]:
    """Openverse searches Commons, Flickr and other free libraries, without a key for a few searches a day:
    kept for when Commons' own search is busy."""
    try:
        resp = http.get(
            "https://api.openverse.org/v1/images/",
            params={"q": query, "size": "large", "page_size": 12, "license_type": "commercial"},
            headers={**ag.WIKI_HEADERS, "Accept": "application/json"},
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.info("snap.suggest.openverse_failed", query=query[:80], error=str(exc)[:120])
        return []
    out = [
        _commons_thumb(r["url"], r["width"])
        for r in results
        if r.get("url") and (r.get("width") or 0) >= MIN_W and (r.get("height") or 0) >= MIN_H
    ]
    log.info("snap.suggest.openverse_photos", query=query[:80], found=len(out))
    return out


def pexels_photo_urls(query: str, http: httpx.Client) -> list[str]:
    """Sharp, free photos of ordinary things (a payment terminal, a laptop, a stadium) from Pexels. Its key is
    free too; without one in PEXELS_API_KEY nothing is searched."""
    key = get_env().pexels_api_key
    if not key or not query.strip():
        return []
    try:
        resp = http.get(
            "https://api.pexels.com/v1/search",
            params={"query": query, "per_page": 8, "size": "large"},
            headers={"Authorization": key},
        )
        resp.raise_for_status()
        photos = resp.json().get("photos") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.info("snap.suggest.pexels_failed", query=query[:80], error=str(exc)[:120])
        return []
    out = [str(p["src"]["large2x"]) for p in photos if (p.get("src") or {}).get("large2x")]
    log.info("snap.suggest.pexels_photos", query=query[:80], found=len(out))
    return out


_COMMONS_FILE = re.compile(
    r"(https://upload\.wikimedia\.org/wikipedia/commons)/(\w/\w\w/([^/?]+\.jpe?g))$", re.I
)


def _commons_thumb(url: str, width: int) -> str:
    """Commons originals can be 20 MB: ask for the 1920px copy."""
    m = _COMMONS_FILE.match(url)
    return f"{m.group(1)}/thumb/{m.group(2)}/1920px-{m.group(3)}" if m and width > 1920 else url


def wikipedia_photo_urls(name: str, http: httpx.Client, limit: int = 8) -> list[str]:
    """The photos in a thing's Wikipedia article: a company's products, an airport, a trophy. Large, free, and
    about the thing itself. It does not go through Commons' search, which is mostly too busy to answer."""
    if not name.strip():
        return []
    lang = "ar" if re.search(r"[\u0600-\u06FF]", name) else "en"
    api = f"https://{lang}.wikipedia.org/w/api.php"
    try:
        found = ag.wiki_get(http, api, {"action": "opensearch", "search": name, "limit": 1, "format": "json"})
        found.raise_for_status()
        titles = found.json()[1]
        if not titles:
            return []
        resp = ag.wiki_get(
            http,
            api,
            {**IMAGE_INFO, "titles": titles[0], "generator": "images", "gimlimit": 50, "redirects": 1},
        )
        resp.raise_for_status()
        pages = _pages(resp.json())
    except (httpx.HTTPError, ValueError, LookupError, AttributeError) as exc:
        log.info("snap.suggest.wikipedia_failed", name=name[:80], error=str(exc)[:120])
        return []
    words = [w for w in re.findall(r"\w+", name.lower()) if len(w) > 2]

    def rank(page: dict[str, Any]) -> tuple[int, int]:
        """Files named after the thing first, then the newest (a car maker's latest model)."""
        title = str(page.get("title", "")).lower()
        years = [int(y) for y in re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", title)]
        return -sum(w in title for w in words), -max(years, default=0)

    out = [u for p in sorted(pages, key=rank) if (u := _big_photo(p))][:limit]
    log.info("snap.suggest.wikipedia_photos", name=name[:80], article=titles[0], found=len(out))
    return out


SPA_MAX_AGE_DAYS = 730


def spa_photo_urls(query: str, http: httpx.Client, person: bool = False, limit: int = 4) -> list[str]:
    """Official photos from «واس» (the Saudi Press Agency, free; Razan chose free sources, 22 Dec 2026):
    good for officials, ministries and authorities. SPA's own search API barely covers recent years, so its
    stories are found through the Bing News feed we already use, limited to spa.gov.sa, and each story's
    own picture (og:image, 1600 px originals with a small SPA mark top-left) is read from its page.
    A story counts only when its title holds every word of a person's name, or every word of another query
    (all but one when it has 4 or more words). Stories older than about two years and logo graphics (PNG)
    are left out: no picture is better than an unrelated one, which only takes a place in the comparison."""
    from email.utils import parsedate_to_datetime

    from newsroom.collectors.rss import bing_article_url, bing_news_url

    words = [w for w in dict.fromkeys(re.findall(r"\w+", _spaced_names(query))) if len(w) > 1]
    if not words:
        return []
    need = len(words) if person or len(words) < 4 else len(words) - 1
    try:
        feed = http.get(bing_news_url(f"site:spa.gov.sa {query}", "ar"), headers=ag.BROWSER_HEADERS)
        feed.raise_for_status()
    except httpx.HTTPError as exc:
        log.info("snap.suggest.spa_failed", query=query[:80], error=str(exc)[:120])
        return []
    oldest = time.time() - SPA_MAX_AGE_DAYS * 86400
    stories: list[tuple[float, str]] = []
    for item in re.findall(r"<item>(.*?)</item>", feed.text, re.S):
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        link = re.search(r"<link>(.*?)</link>", item, re.S)
        when = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        if not (title and link and when):
            continue
        try:
            stamp = parsedate_to_datetime(when.group(1)).timestamp()
        except (TypeError, ValueError):
            continue
        url = bing_article_url(unescape(link.group(1)))
        title_words = set(re.findall(r"\w+", _spaced_names(unescape(title.group(1)))))
        if (
            stamp >= oldest
            and httpx.URL(url).host.endswith("spa.gov.sa")
            and sum(w in title_words for w in words) >= need
        ):
            stories.append((stamp, url))
    out: list[str] = []
    for _, url in sorted(stories, reverse=True):
        if len(out) >= limit:
            break
        try:
            page = http.get(url, headers=ag.BROWSER_HEADERS)
        except httpx.HTTPError:
            continue
        if page.status_code != 200:
            continue
        for image in ag.page_images(page.text, str(page.url))[:1]:
            if re.search(r"\.jpe?g$", image, re.I) and image not in out:
                out.append(image)
    log.info("snap.suggest.spa_photos", query=query[:80], stories=len(stories), found=len(out))
    return out


def _spaced_names(text: str) -> str:
    """«عبداللطيف العبداللطيف» and «عبد اللطيف العبد اللطيف» written the same way, for comparing titles."""
    return re.sub(
        r"(?<![\u0600-\u06FF])(ال)?عبد\s+(?=[\u0600-\u06FF])", lambda m: (m.group(1) or "") + "عبد", text
    )


def named_photo_urls(query: str, http: httpx.Client, skip: Sequence[str] = ()) -> list[str]:
    """Photos of what the team named, e.g. «صورة الرئيس التنفيذي للهيئة» -> «عبداللطيف العبداللطيف»
    (Razan, 22 Dec 2026: the bot answered «لم أجد» three times). Arabic names are written both joined and
    spaced («عبداللطيف» / «عبد اللطيف»), and news sites use either, so both spellings are searched. Bing's
    own small thumbnails are left out: they never reach 1080 px and only use up the tries."""
    spaced = re.sub(
        r"(?<![\u0600-\u06FF])(ال)?عبد(?=[\u0600-\u06FF]{2,})", lambda m: (m.group(1) or "") + "عبد ", query
    )
    joined = re.sub(
        r"(?<![\u0600-\u06FF])(ال)?عبد\s+(?=[\u0600-\u06FF])", lambda m: (m.group(1) or "") + "عبد", query
    )
    lists = [
        more_photo_urls(q, http, skip, articles=10, lead_only=True)
        for q in dict.fromkeys([query, spaced, joined])
        if q.strip()
    ]
    out: list[str] = []
    for group in zip(*_padded(lists), strict=True):
        for u in group:
            if u and u not in out and not _bing_thumb(u):
                out.append(u)
    log.info("snap.suggest.named_photos", query=query[:80], found=len(out))
    return out


def _padded(lists: list[list[str]]) -> list[list[str]]:
    """The lists made the same length (with empty strings), so they can be taken in turn."""
    n = max((len(x) for x in lists), default=0)
    return [x + [""] * (n - len(x)) for x in lists]


@dataclass
class SuggestedPost:
    post: OutgoingPost
    copy: SuggestionCopy
    photo_url: str


def prepare_suggestion(
    session: Session,
    config: Config,
    opts: ag.AgentOpts,
    deps: ag.AgentDeps,
    url: str,
    today: date,
    remark: str = "",
) -> SuggestedPost:
    """``remark`` is what the team replied under a refused suggestion: «مو خبر هوية» was not read, and
    the same refusal came back (23 Dec 2026)."""
    sent_urls, _, _ = ag.recently_sent(session, today, 30)
    if url in sent_urls:
        raise SuggestionError("سبق أن أرسلنا هذا الخبر خلال الأيام الماضية.")
    try:
        src = read_source(url, deps.http)
    except httpx.HTTPError as exc:
        raise SuggestionError("تعذّر فتح الرابط. تأكد أنه رابط عام لخبر أو تغريدة.") from exc
    if not (src.text or src.title):
        raise SuggestionError("لم أجد نصًا للخبر في هذا الرابط.")
    snap_editorial = ag._snapchat_yaml().get("editorial") or {}
    system = ag.system_prompt(config.editorial_profile, snap_editorial, opts.examples)
    copy = deps.llm.parse(
        agent="snapchat_editor",
        system=[system],
        user=suggestion_prompt(src, remark),
        output_model=SuggestionCopy,
        session=session,
        run_id=None,
    )
    if copy.news_unclear:  # 21 Dec 2026: «سار تنشر مقالًا جديدًا عبر حسابها في X» said nothing
        raise SuggestionError(
            "لم أستطع معرفة الخبر من هذا الرابط (غالبًا مقال على X لا يظهر نصه). "
            "اكتب الخبر في رد هنا بجملة، أو أرسل رابطه من موقع آخر."
        )
    if not (copy.rebrand or ag.is_rebrand_headline(copy.headline)):  # a rebrand's headline is fixed
        copy.headline, copy.caption = sharpen(
            deps.llm, session, system, copy.headline, copy.caption, f"{src.title}\n{src.text}", remark
        )
    source = src.author and f"حساب {src.author} على «X»" or ag._registrable(httpx.URL(src.url).host) or ""
    designer = Designer(deps.llm, session, deps.http, max_upscale=opts.max_photo_upscale)
    brief = Brief(
        headline=copy.headline.strip(),
        caption=copy.caption.strip(),
        own_urls=src.photo_urls,
        story=f"{src.title}\n{src.text}",
        company=copy.company_name_en,
        domain=copy.company_domain,
        title_work=copy.title_work,
        upright_posters=False,
        official=src.is_tweet,  # a tweet's own picture is the story's official image (Razan, 21 Dec 2026)
        own_upscale=UPLOAD_UPSCALE,
        search=copy.search_query,
    )
    # Razan's rebrand template with the source's own logos, never other photos.
    if copy.rebrand or ag.is_rebrand_headline(copy.headline):
        # Without both logos: a picture of the story and a note, like the daily posts, not a refusal.
        designed = ag.design_rebrand(designer, brief, src.photo_urls, deps, session)
    else:
        designed = design_story(designer, brief, session, deps, src, copy)
    post = OutgoingPost(
        headline=brief.headline,
        caption=brief.caption,
        photo=designed.photo,
        company_logo=designed.logo,
        source=source,
        source_urls=[url],
        note=designed.note,
    )
    return SuggestedPost(post, copy, designed.photo_url)


def design_story(
    designer: Designer, brief: Brief, session: Session, deps: ag.AgentDeps, src: Source, copy: SuggestionCopy
) -> Designed:
    """The design agent's picture for an ordinary suggestion: the work's poster or cover when the story is
    about one, else the best of the link's own pictures and the searched ones."""
    pick = ag.SnapPick(
        ref=0,
        headline=copy.headline,
        caption=copy.caption,
        region="saudi",
        kind="business",
        single_company=copy.single_company,
        companies=copy.companies,
        company_name_en=copy.company_name_en,
        company_domain=copy.company_domain,
    )
    check = ag.LogoJudge(deps.llm, session, pick.headline, pick.caption, src.url)
    check.complete(pick)
    brief.domain = pick.company_domain
    missing: list[str] = []
    brief.logo = ag.find_logo(pick, deps.library, deps.http, check, missing)
    if copy.title_work:
        poster = designer.design_poster(brief)
        if poster is not None:
            return poster
    if src.is_tweet and copy.embed_tweet and not copy.title_work:
        from newsroom.snapchat import embeds

        try:
            brief.tweet_card = embeds.tweet_card(src.url)
        except Exception as exc:  # noqa: BLE001 - the post still works with the photo alone
            log.warning("snap.suggest.no_tweet_card", error=str(exc)[:200])
    designed = designer.design(brief)
    if not designed.note:
        designed = replace(designed, note=ag.logo_note(pick, brief.logo, missing))
    return designed
