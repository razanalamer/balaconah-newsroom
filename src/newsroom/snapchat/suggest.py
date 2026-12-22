"""Stories the team suggests by pasting a link in #balaconah-snapchat (Razan, 19 Dec 2026).

The web service hears the message, reacts 👀 and runs ``newsroom snap suggest`` in a child process (so
Chromium never shares the web service's 512 MB). That reads the link (a tweet through fxtwitter, or an
article page), asks Claude for the headline and caption in Balaconah's style, finds the real photo and the
company logo, adds a screenshot of the tweet only when the tweet itself is the news, and replies under the
link with the finished design. Suggested stories are kept as the strongest examples of wanted news.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from html import unescape
from typing import Any

import httpx
import structlog
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from newsroom.config import Config
from newsroom.snapchat import agent as ag
from newsroom.snapchat.photos import UPLOAD_UPSCALE
from newsroom.snapchat.slack import OutgoingPost

log = structlog.get_logger()

SLACK_LINK = re.compile(r"<(https?://[^>|\s]+)(?:\|[^>]*)?>")
MAX_LINKS = 3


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
    rebrand: bool = Field(
        default=False,
        description="True when the story is a brand/organisation unveiling a new visual identity or logo.",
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
    import trafilatura

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    body = trafilatura.extract(html) or ""
    return Source(
        str(page.url),
        unescape(title_m.group(1)).strip() if title_m else "",
        body[:3000],
        photo_urls=ag.page_images(html, str(page.url)),
    )


def suggestion_prompt(src: Source) -> str:
    kind = "a TWEET" if src.is_tweet else "an ARTICLE"
    return (
        f"Someone on Balaconah's team suggested this story ({kind}) for Snapchat. "
        "It is on-scope by definition: "
        "write the post for it following the HOW TO WRITE rules. Restate only what the source says.\n\n"
        f"URL: {src.url}\nTITLE: {src.title}\nTEXT:\n{src.text}"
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
    found: list[str] = []
    found += re.findall(r"<News:Image>([^<]+)</News:Image>", feed.text)
    links = [bing_article_url(unescape(u)) for u in re.findall(r"<link>([^<]+)</link>", feed.text)]
    for link in [u for u in links if "bing.com" not in httpx.URL(u).host][:articles]:
        try:
            page = http.get(link, headers=ag.BROWSER_HEADERS)
            if page.status_code == 200 and not ag.is_opinion(page.text, str(page.url)):
                found += ag.page_images(page.text, str(page.url))[: 1 if lead_only else None]
        except httpx.HTTPError:
            continue
    out: list[str] = []
    for u in found:
        u = unescape(u)
        if u.startswith("http") and u not in out and u not in skip:
            out.append(u)
    log.info("snap.suggest.more_photos", query=query[:80], found=len(out))
    return out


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
            if u and u not in out and not (httpx.URL(u).host.endswith("bing.com") and "/th" in u):
                out.append(u)
    log.info("snap.suggest.named_photos", query=query[:80], found=len(out))
    return out


def _padded(lists: list[list[str]]) -> list[list[str]]:
    """The lists made the same length (with empty strings), so they can be taken in turn."""
    n = max((len(x) for x in lists), default=0)
    return [x + [""] * (n - len(x)) for x in lists]


def find_photo(
    session: Session, opts: ag.AgentOpts, deps: ag.AgentDeps, src: Source, copy: SuggestionCopy
) -> tuple[bytes, str] | None:
    """The post's photo: the work's poster or book cover when the story is about one, else the best photo
    from the link, else from other articles about the same story. None when all of those fail (the caller
    then falls back to ``last_resort_photo``)."""
    reject = partial(ag.photo_rejected, deps.llm, session, headline=copy.headline, caption=copy.caption)
    extra: list[str] | None = None

    def more() -> list[str]:
        nonlocal extra
        if extra is None:
            extra = more_photo_urls(
                copy.search_query or copy.title_work or copy.headline, deps.http, src.photo_urls
            )
        return extra

    if copy.title_work:
        for urls in (src.photo_urls, more()):
            poster = ag.find_poster(urls, copy.title_work, deps.http, deps.llm, session, upright_only=False)
            if poster is not None:
                return ag.with_poster(poster[0]), poster[1]
    # The link's own photos come first and are always upscaled when small (Razan, 21 Dec 2026). A tweet's
    # own picture is the story's official image, so people in it are not a reason to refuse it.
    own = partial(reject, own_photo=src.is_tweet)
    got = ag.best_photo(src.photo_urls, deps.http, UPLOAD_UPSCALE, reject=own)
    if got is None:  # the link's own photo, moved below the top band, before any searched picture
        got = ag.lowered_photo(src.photo_urls, deps.http, reject=own)
    if got is None:
        searched = partial(reject, story_only=True)
        got = ag.best_photo(more(), deps.http, opts.max_photo_upscale, reject=searched)
    return got


@dataclass
class SuggestedPost:
    post: OutgoingPost
    copy: SuggestionCopy
    photo_url: str


def prepare_suggestion(
    session: Session, config: Config, opts: ag.AgentOpts, deps: ag.AgentDeps, url: str, today: date
) -> SuggestedPost:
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
    copy = deps.llm.parse(
        agent="snapchat_editor",
        system=[ag.system_prompt(config.editorial_profile, snap_editorial, opts.examples)],
        user=suggestion_prompt(src),
        output_model=SuggestionCopy,
        session=session,
        run_id=None,
    )
    if copy.news_unclear:  # 21 Dec 2026: «سار تنشر مقالًا جديدًا عبر حسابها في X» said nothing
        raise SuggestionError(
            "لم أستطع معرفة الخبر من هذا الرابط (غالبًا مقال على X لا يظهر نصه). "
            "اكتب الخبر في رد هنا بجملة، أو أرسل رابطه من موقع آخر."
        )
    if copy.rebrand:  # Razan's rebrand template with the source's own logos, never other photos
        from newsroom.snapchat.photos import PhotoError, prepare_photo
        from newsroom.snapchat.rebrand import RebrandError, rebrand_photo

        try:
            photo, _ = prepare_photo(rebrand_photo(src.photo_urls, deps.http, deps.llm, session))
        except (RebrandError, PhotoError) as exc:
            raise SuggestionError(
                f"هذا خبر هوية جديدة، و{exc} أرسل رابطًا فيه صورة الشعارين، أو أرفق صورتهما."
            ) from exc
        post = OutgoingPost(
            headline=copy.headline.strip(),
            caption=copy.caption.strip(),
            photo=photo,
            company_logo=None,
            source=src.author
            and f"حساب {src.author} على «X»"
            or ag._registrable(httpx.URL(src.url).host)
            or "",
            source_urls=[url],
        )
        return SuggestedPost(post, copy, src.photo_urls[0] if src.photo_urls else "")
    pick = ag.SnapPick(
        ref=0,
        headline=copy.headline,
        caption=copy.caption,
        region="saudi",
        kind="business",
        single_company=copy.single_company,
        company_name_en=copy.company_name_en,
        company_domain=copy.company_domain,
    )
    logo = ag.find_logo(pick, deps.library, deps.http, partial(ag.logo_is, deps.llm, session))
    got = find_photo(session, opts, deps, src, copy)
    if got is None:  # never «لم أجد»: any picture related to the topic, else the logo, else the name
        photo, photo_url, logo_in_photo = ag.last_resort_photo(
            name=copy.company_name_en or copy.title_work,
            domain=copy.company_domain,
            headline=copy.headline,
            http=deps.http,
            reject=partial(
                ag.photo_rejected, deps.llm, session, headline=copy.headline, caption=copy.caption
            ),
            logo=logo if copy.single_company else None,
            max_upscale=opts.max_photo_upscale,
            skip=src.photo_urls,
        )
        if logo_in_photo:
            logo = None
    else:
        photo, photo_url = got
    if src.is_tweet and copy.embed_tweet and not copy.title_work:
        from newsroom.snapchat.embeds import overlay_card, tweet_card

        try:
            photo = overlay_card(photo, tweet_card(url))
        except Exception as exc:  # noqa: BLE001 - the post still works with the photo alone
            log.warning("snap.suggest.no_tweet_card", error=str(exc)[:200])
    source = src.author and f"حساب {src.author} على «X»" or ag._registrable(httpx.URL(src.url).host) or ""
    post = OutgoingPost(
        headline=copy.headline.strip(),
        caption=copy.caption.strip(),
        photo=photo,
        company_logo=logo,
        source=source,
        source_urls=[url],
    )
    return SuggestedPost(post, copy, photo_url)
