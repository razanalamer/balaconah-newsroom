"""Snapchat story agent: finds the day's stories, writes the posts, finds photos and logos, sends to Slack.

Runs twice a day from Render cron jobs (06:00 and 18:00 Riyadh, decision A21) as
``newsroom snap run --slot 06:00``. One Claude call does the judgement (which stories, Arabic copy);
everything else is deterministic code (decision A24):

1. collect: the main newsroom's free feeds and Google News searches, plus the Snapchat track's own
   searches, feeds and X accounts (config/snapchat.yaml ``agent``);
2. drop anything already sent in the last few days;
3. Claude picks and writes a ranked list of posts (more than needed, so weak photos can be skipped);
4. for each pick, in rank order: resolve the article, take its biggest photo (upscaled at most
   ``max_photo_upscale`` with a high-quality filter, never lower), find the company's logo (logo library
   first, then the company website), until the slot's post count is reached;
5. send through the same Slack delivery as manual sends (intro + one message per post, «تعديل»).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from html import unescape
from itertools import chain, islice, zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
import structlog
import yaml
from PIL import Image, ImageChops, ImageFilter, ImageStat
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from newsroom.collectors.base import USER_AGENT, Collector, collect_all
from newsroom.collectors.monid import build_monid_collector
from newsroom.collectors.rss import GoogleNewsCollector, RSSCollector
from newsroom.config import CONFIG_DIR, Config, SocialOpts
from newsroom.db.models import SnapPostRow
from newsroom.llm import LLMError, LLMProtocol
from newsroom.schemas import RawItemIn
from newsroom.snapchat.design import LEAN_CHROMIUM_ARGS
from newsroom.snapchat.fetch import CappedClient
from newsroom.snapchat.photos import (
    PHOTO_H,
    PHOTO_W,
    SNAP_SAFE_TOP,
    PhotoError,
    frame_photo,
    is_badge,
    logo_row,
    prepare_logo,
    prepare_photo,
    without_tile,
)
from newsroom.snapchat.slack import OutgoingPost

if TYPE_CHECKING:  # the design agent imports this module; it is loaded only when a post is designed
    from newsroom.snapchat.designer import Brief, Designed, Designer

log = structlog.get_logger()

PACKAGE_DIR = Path(__file__).resolve().parent
LOGO_DIR = PACKAGE_DIR / "assets" / "logos"
SNAPCHAT_YAML = CONFIG_DIR / "snapchat.yaml"
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,image/webp,image/*,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.8",
}


# ── Config (config/snapchat.yaml `agent`) ───────────────────────────────────────────────────────────


class FeedDef(BaseModel):
    key: str
    url: str
    language: str = "en"


class AgentOpts(BaseModel):
    posts_per_slot: dict[str, int] = Field(default_factory=lambda: {"06:00": 9, "18:00": 9})
    picks_factor: float = 3.0  # Claude ranks this many times the post count; weak photos are skipped
    lookback_hours: int = 30
    dedupe_days: int = 4
    max_candidates: int = 350
    max_photo_upscale: float = 2.0
    use_newsroom_sources: bool = True  # also read the main briefing's feeds and searches
    queries_ar: list[str] = Field(default_factory=list)
    queries_en: list[str] = Field(default_factory=list)
    feeds: list[FeedDef] = Field(default_factory=list)
    social: SocialOpts = SocialOpts()
    examples: list[str] = Field(default_factory=list)  # stories Razan named as on-scope


def _snapchat_yaml(path: Path | None = None) -> dict[str, Any]:
    return yaml.safe_load((path or SNAPCHAT_YAML).read_text(encoding="utf-8")) or {}


def load_agent_opts(path: Path | None = None) -> AgentOpts:
    return AgentOpts.model_validate(_snapchat_yaml(path).get("agent") or {})


# ── Claude's output ─────────────────────────────────────────────────────────────────────────────────


class CompanyRef(BaseModel):
    name_en: str = Field(
        description="Usual Latin-script name, as on its English Wikipedia page. Never spell an Arabic name "
        "out in Latin letters yourself: when unsure of the official spelling, give the Arabic name."
    )
    domain: str | None = Field(default=None, description="Its own website domain, or null if unsure.")


class SnapPick(BaseModel):
    ref: int = Field(description="The candidate's ref number exactly as given.")
    headline: str = Field(description="Arabic headline, 8-10 words, at most about 60 characters.")
    caption: str = Field(
        description="One Arabic sentence that adds the key detail, at most about 110 characters."
    )
    region: Literal["saudi", "gcc", "global"]
    kind: Literal["business", "fun"] = Field(
        description="business = brand/business/marketing news; fun = pop culture through brands."
    )
    single_company: bool = Field(
        description="True when the story is about one company or brand, also when the news is that company's "
        "own survey, report or statement."
    )
    company_name_en: str | None = Field(
        default=None,
        description="That company's usual Latin-script name (for its logo), or null. Never spell an "
        "Arabic name out in Latin letters yourself: when unsure of the official spelling, give the Arabic "
        "name.",
    )
    company_domain: str | None = Field(
        default=None, description="That company's own website domain, e.g. kfc.com.sa, or null if unsure."
    )

    companies: list[CompanyRef] = Field(
        default_factory=list,
        description="When the story is about 2-4 named companies, brands or clubs (e.g. the clubs in a "
        "tournament, two brands in a collab): each of them, in the order the copy names them. Else empty. "
        "Leave out a venue, partner or investor that is only mentioned: then it is one company's story.",
    )
    title_work: str | None = Field(
        default=None,
        description="When the story is about a film, series, play, show, album or game: its title as on "
        "its poster (any language). Its official poster then goes on the post. Else null.",
    )
    rebrand: bool = Field(
        default=False,
        description="True when an existing brand or organisation REPLACES its visual identity or logo. "
        "False for the FIRST identity of something new (a national year such as «عام الماء 2027», an event, "
        "a new company): it has no old logo to show. "
        "The post then shows the old and new logos in the rebrand template.",
    )


class SnapSelection(BaseModel):
    picks: list[SnapPick] = Field(description="Best first. No two picks about the same story.")


# Balaconah publishes to a Saudi audience: every picture must suit a conservative Saudi viewer (Razan,
# 21 Dec 2026, after a Fastlane photo of a woman in shorts and an open shirt). ADR A39.
IMMODEST_HELP = (
    "True if the image is not suitable for a conservative Saudi audience: revealing or tight clothing "
    "(shorts, bare legs, midriff, shoulders or cleavage, swimwear, underwear), intimacy or kissing, "
    "alcohol or bars and nightclubs, gambling, or other content offensive to Muslim, Saudi viewers. "
    "False for modestly dressed people, products, places, logos and artwork."
)


class PosterCheck(BaseModel):
    is_poster: bool = Field(
        description="True only if the image is the official poster, key art or book cover of the named "
        "title (designed artwork with its title), not a still, a photo of people, or a news graphic."
    )
    immodest: bool = Field(default=False, description=IMMODEST_HELP)


# ── Candidates ──────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Candidate:
    ref: int
    item: RawItemIn


def build_snap_collectors(config: Config, opts: AgentOpts, monid_api_key: str | None) -> list[Collector]:
    out: list[Collector] = []
    social_opts = opts.social
    if opts.use_newsroom_sources and opts.social.official_accounts.is_empty():
        # The newsroom's official X accounts (config/sources.yaml) are read here too: rebrands and launches
        # often appear only there (Razan, 21 Dec 2026: Monid for Snapchat too).
        keys = {p.key for p in opts.social.probes}
        extra = [p for p in config.social.official_accounts.probes() if p.key not in keys]
        social_opts = opts.social.model_copy(update={"probes": extra + list(opts.social.probes)})
    social = build_monid_collector(monid_api_key, social_opts)
    if social is not None:
        out.append(social)
    for f in opts.feeds:
        out.append(RSSCollector(f"snap_{f.key}", f.url, f.language))
    queries_ar, queries_en = list(opts.queries_ar), list(opts.queries_en)
    if opts.use_newsroom_sources:
        for s in config.sources:
            if s.kind == "rss" and s.url:
                out.append(RSSCollector(s.key, s.url, s.language))
        queries_ar += [q for q in config.news_queries_ar if q not in queries_ar]
        queries_en += [q for q in config.news_queries_en if q not in queries_en]
    out += [GoogleNewsCollector(q, "ar") for q in queries_ar]
    out += [GoogleNewsCollector(q, "en") for q in queries_en]
    return out


def _norm_title(title: str) -> str:
    title = title.rsplit(" - ", 1)[0] if " - " in title else title
    return re.sub(r"\W+", " ", title).strip().lower()


def pick_candidates(
    items: Sequence[RawItemIn], since: datetime, sent_urls: set[str], sent_titles: set[str], limit: int
) -> list[Candidate]:
    """Recent, not yet sent, one per story title; newest first."""
    seen: set[str] = set()
    keep: list[RawItemIn] = []
    for it in sorted(items, key=lambda i: i.published_at or since, reverse=True):
        if not it.title or not it.url:
            continue
        if it.published_at is not None and it.published_at < since:
            continue
        key = _norm_title(it.title)
        if it.url in sent_urls or key in sent_titles or key in seen:
            continue
        seen.add(key)
        keep.append(it)
    return [Candidate(ref=n, item=it) for n, it in enumerate(keep[:limit], start=1)]


def recently_sent(session: Session, today: date, days: int) -> tuple[set[str], set[str], list[str]]:
    rows = session.scalars(
        select(SnapPostRow).where(SnapPostRow.send_date >= today - timedelta(days=days))
    ).all()
    urls = {u for r in rows for u in (r.source_urls or [])}
    titles = {_norm_title(r.headline) for r in rows}
    return urls, titles, [r.headline for r in rows]


def team_decisions(session: Session, today: date, days: int = 30, limit: int = 60) -> str:
    """The team's recent calls in #balaconah-snapchat, newest first, for the editor to learn from.

    Posts rejected only for their photo or design say nothing about the kind of story, so they are left out.
    """
    rows = session.scalars(
        select(SnapPostRow)
        .where(
            SnapPostRow.send_date >= today - timedelta(days=days),
            or_(SnapPostRow.decision.is_not(None), SnapPostRow.suggested_by.is_not(None)),
        )
        .order_by(SnapPostRow.created_at.desc())
        .limit(limit * 2)
    ).all()
    suggested = [r.headline for r in rows if r.suggested_by][:limit]
    published = [r.headline for r in rows if r.decision == "published" and not r.suggested_by][:limit]
    rejected = []
    for r in rows:
        if r.decision != "rejected" or r.decision_reason == "design":
            continue
        why = {"off_scope": "not our kind of story", "old": "old or already covered"}.get(
            r.decision_reason or "", ""
        )
        extra = "; ".join(x for x in (why, r.decision_note or "") if x)
        rejected.append(r.headline + (f" ({extra})" if extra else ""))
    if not published and not rejected and not suggested:
        return ""
    sug = "\n".join(f"- {h}" for h in suggested) or "- (none yet)"
    pub = "\n".join(f"- {h}" for h in published) or "- (none yet)"
    rej = "\n".join(f"- {h}" for h in rejected[:limit]) or "- (none yet)"
    return (
        f"TEAM DECISIONS, last {days} days (what Balaconah actually published, and what it chose not to):\n"
        f"SUGGESTED BY THE TEAM (the strongest examples of what they want):\n{sug}\n"
        f"PUBLISHED:\n{pub}\nNOT PUBLISHED:\n{rej}\n\n"
    )


# ── The one Claude call ─────────────────────────────────────────────────────────────────────────────


def system_prompt(
    editorial_profile: dict[str, Any], snap_editorial: dict[str, Any], examples: list[str]
) -> str:
    lens = json.dumps(editorial_profile.get("pop_culture_lens", {}), ensure_ascii=False)
    ex = "\n".join(f"- {e}" for e in examples)
    regions = ", ".join(snap_editorial.get("secondary_regions", []))
    return f"""You are the Snapchat editor of Balaconah (بلكونة), a Saudi media brand about marketing,
communication, brands and business. Twice a day you pick stories for Balaconah's Snapchat news posts
and write their Arabic copy.

WHAT TO PICK (Razan's rules)
- Catch ALL the long-tail news in Balaconah's areas: brands, campaigns, rebrands and new identities,
  launches, collaborations, appointments of marketing/communication/business leaders, deals and funding,
  agencies and awards, creators/influencers and personal brands, and pop culture seen through brands.
- Saudi Arabia first, then the other GCC countries ({regions}).
  Big or design-worthy global brand stories are welcome too (for example a well-known brand's rebrand).
- ALWAYS ignore UAE-centric news: anything set in or about the UAE (Dubai/Abu Dhabi openings, events,
  campaigns, airports, UAE brands' local news). A GCC-wide campaign that includes Saudi Arabia is fine.
- Balaconah's readers are Saudi: every story and picture must suit a conservative Saudi audience. Skip
  stories whose point is revealing fashion, alcohol, nightlife, gambling or intimacy (ADR A39).
- Every slot is a healthy MIX of business/brand stories and fun pop-culture-through-brands stories.
- Pop culture lens: {lens}
- Prefer stories with a real news photo (a product, a person, an event); skip opinion pieces, listicles,
  market-price tables, crime, politics, war, religion and anything sensitive.
- Photos: never a main picture whose writing (a headline, slogan, sign, poster title) is cut off or partly
  hidden; all text in the picture must be fully readable, or another picture is used (Razan, 21 Dec 2026).
- Never pick two items about the same story, and never repeat a story already sent (listed by the user).
- Learn the team's taste from TEAM DECISIONS when given: favour the kinds of stories they published and
  steer away from the kinds they chose not to publish (and from the reasons they gave).
- Examples Razan named as exactly the kind of story she wants:
{ex}

HOW TO WRITE (Arabic, Balaconah style)
- headline: ALWAYS clear, catchy and easy to read, in the SIMPLEST words (Razan, 22 and 24 Dec 2026). Never
  vague, boring or mechanical: whoever reads only the headline knows what happened, and it reads naturally,
  not like a translated title. Up to 8-10 words, at most ~60 characters; shorter is better. Lead
  with what makes a reader stop: the surprise, the big number, the first of its kind, what changes for people,
  where the company is heading. Leave the official details to the caption. Name the company or
  person. Names in «». Catchy never means exaggerated: every word must be true to the source, with no
  teasing that hides the news and no question marks or exclamation marks.
  Too heavy: مصرف سورية المركزي يمنح شركة «برق» السعودية ترخيصًا أوليًا
  Right: شركة «برق» السعودية في طريقها إلى سوريا
- TONE: ALWAYS light formal Arabic (فصحى خفيفة) in the headline and the caption, easy to read and understand
  (Razan, 25 Dec 2026). Never dialect and never an attempt to sound local, also when the source, a quote or an
  earlier post is in dialect: «لا يغني» not «ما يغني», «يمكنك» not «تقدر», «أصبح» not «صار», «لم يُعلن» not
  «ما انعلن», «يصل إلى الرياض» not «وصل الرياض». Words you put in someone's mouth follow the same rule.
- NEVER the "not X, but Y" style, and never the word «بل» (Razan, 27 Dec 2026, a standing rule): say directly
  what happened, without first denying something else. Not «لم تكتفِ بالرعاية، بل أطلقت منتجًا»; write
  «أطلقت منتج إلى جانب الرعاية».
- Light means simple: short everyday words that every Arab reader knows, and among correct wordings the
  simplest one. Never write tanween or shadda marks, and never the tanween form of a word (Razan, 1 Jan
  2027: they make the text feel forced): «جديد» not «جديدًا», «ترخيص أولي» not «ترخيصًا أوليًا», «كل يوم»
  not «يوميًا». Never "correct" the team's simpler wording into a formal one.
  Put «شركة» before a company name when the name alone reads as a common Arabic word (e.g. شركة «منزل»).
- caption: ONE sentence, 1-2 lines (~110 characters max), adding the key detail (number, date, place, who).
  Don't end a caption with a number followed by a period.
- Give every organisation and place its exact full name: «المتحف المصري الكبير» and «المتحف المصري» are two
  different museums. Read the headline once more for a second meaning («إنهاء عقد … مدى الحياة»).
- SPELLING: a foreign name or word written in Arabic takes «ق» for the hard "g", as Saudis say it (Razan,
  30 Dec 2026): «قوقل», «لامبورقيني», «هامبرقر», never «غوغل», «لامبورغيني», «هامبرغر». Words Arabic really
  says with «غ» stay («البرتغال»). Never a word with a bad slang meaning in Saudi Arabia: a tractor is
  «حراثة» (plural «حراثات»), never «جرار».
- WHO: name only a company the source itself names, or, when a brand or organisation posts about its own
  offer, the account that posted it («posted on X by @Mobily» is news of «موبايلي»). Never work out the
  company from a product or package name: competitors use the same ones. An outlet that reports on
  others is not the company. When you can't tell whose news it is, leave the story out.
- Restate only what the source says. Never invent numbers, dates or quotes. No source or date in the copy.
- Write in Arabic, but keep well-known brand, company and IP names in ENGLISH when they are better known
  that way (e.g. «Dune», «Ashi Studio», «TBWA», «Avengers: Doomsday», «Squarespace»). Never transliterate
  them. Use the Arabic name only when the brand itself uses it in Saudi Arabia
  (e.g. «الهلال», «طيران الرياض»).
  Keep each English name inside «» and the rest of the line Arabic.

LOGOS AND POSTERS (Razan, 19 Dec 2026)
- A story about several companies, brands or clubs shows all their logos in a row: list them in companies.
- A story about a film, series, play, show, album or game shows its official poster: set title_work.
- A new identity that replaces an earlier one is a rebrand: set rebrand. Its headline is ALWAYS exactly
  «اسم الجهة» تكشف عن هويتها الجديدة (use يكشف for a masculine name, e.g. «المركز …» يكشف عن هويته الجديدة).
- The first identity of something new has no old logo and is NOT a rebrand (a national year such as «عام الماء
  2027», an event, a new company): the picture is its own new logo or artwork, and the headline says what it
  is (e.g. الهوية المعتمدة لعام 2027 «عام الماء»).

OUTPUT: a ranked list of picks, best first, each with the candidate's ref."""


def user_prompt(
    cands: Sequence[Candidate], count: int, recent: Sequence[str], slot: str, decisions: str = ""
) -> str:
    lines = []
    for c in cands:
        it = c.item
        when = it.published_at.strftime("%d %b %H:%M") if it.published_at else "?"
        body = (it.body or "")[:220].replace("\n", " ")
        account = posting_account(it.url)
        by = f", posted on X by @{account}" if account else ""
        lines.append(f"[{c.ref}] ({it.source_key}, {when}{by}) {it.title} | {body}")
    sent = "\n".join(f"- {h}" for h in recent[-80:]) or "- (none)"
    label = "morning" if slot < "12:00" else "evening"
    return (
        f"This is the {label} send. Rank up to {count} picks (we will publish about half of them).\n\n"
        f"{decisions}"
        f"ALREADY SENT (don't repeat these stories):\n{sent}\n\n"
        f"CANDIDATES:\n" + "\n".join(lines)
    )


# ── Resolving links, photos and logos ───────────────────────────────────────────────────────────────

_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r'([\w:-]+)\s*=\s*("([^"]*)"|\'([^\']*)\')', re.S)
_IMG = re.compile(r"<img\b[^>]*>", re.I)
_LINK = re.compile(r"<link\b[^>]*>", re.I)


def _attrs(tag: str) -> dict[str, str]:
    return {
        m.group(1).lower(): unescape(m.group(3) if m.group(3) is not None else m.group(4) or "")
        for m in _ATTR.finditer(tag)
    }


def decode_google_news(url: str, http: httpx.Client) -> str:
    """Google News RSS links point at news.google.com; return the publisher's own article URL."""
    if "news.google.com" not in url:
        return url
    art_id = urlparse(url).path.rstrip("/").split("/")[-1]
    page = http.get(f"https://news.google.com/rss/articles/{art_id}", headers=BROWSER_HEADERS)
    page.raise_for_status()
    sig = re.search(r'data-n-a-sg="([^"]+)"', page.text)
    ts = re.search(r'data-n-a-ts="([^"]+)"', page.text)
    if not sig or not ts:
        raise ValueError("google news: no signature on the article page")
    inner = (
        '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
        f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{art_id}",{ts.group(1)},"{sig.group(1)}"]'
    )
    body = "f.req=" + quote(json.dumps([[["Fbv4je", inner]]]))
    resp = http.post(
        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
        content=body,
        headers={**BROWSER_HEADERS, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
    )
    resp.raise_for_status()
    chunk = json.loads(resp.text.split("\n\n")[1])[:-2]
    real = json.loads(chunk[0][2])[1]
    if not isinstance(real, str) or not real.startswith("http"):
        raise ValueError("google news: no URL in the answer")
    return real


_TWEET = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/([^/]+)/status/(\d+)")


def posting_account(url: str | None) -> str:
    """The X account behind a post. A brand's own post rarely names the brand: «باقات مفوتر شامل تقدرك» came
    from @Mobily and went out as «stc», because the editor never saw who had posted it (30 Dec 2026)."""
    m = _TWEET.match(url or "")
    return m.group(1) if m and m.group(1).lower() not in {"i", "web"} else ""


def tweet_author(url: str, http: httpx.Client) -> str:
    """«Name (@account)» of a tweet's author; the account alone when the name can't be read; "" elsewhere."""
    m = _TWEET.match(url)
    if not m:
        return ""
    account = posting_account(url)
    try:
        resp = http.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}")
        resp.raise_for_status()
        author = (resp.json().get("tweet") or {}).get("author") or {}
        account = str(author.get("screen_name") or account)
        name = str(author.get("name") or "").strip()
    except (httpx.HTTPError, ValueError):
        name = ""
    if not account:
        return name
    return f"{name} (@{account})" if name else f"@{account}"


def tweet_avatar(url: str, http: httpx.Client) -> bytes | None:
    """The profile picture of a tweet's author: on a brand's own account, its current logo."""
    m = _TWEET.match(url or "")
    if not m:
        return None
    try:
        resp = http.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}")
        author = (resp.json().get("tweet") or {}).get("author") or {} if resp.status_code == 200 else {}
        small = str(author.get("avatar_url") or "")
        if not small:
            return None
        img = http.get(re.sub(r"_(?:normal|bigger|200x200)(?=\.\w+$)", "_400x400", small))
        kind = img.headers.get("content-type", "")
        return usable_logo(img.content, kind, small) if img.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def tweet_photos(url: str, http: httpx.Client) -> list[str]:
    m = _TWEET.match(url)
    if not m:
        return []
    resp = http.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}")
    resp.raise_for_status()
    media = (resp.json().get("tweet") or {}).get("media") or {}
    out = [p["url"] for p in media.get("photos") or [] if p.get("url")]
    out += [v["thumbnail_url"] for v in media.get("videos") or [] if v.get("thumbnail_url")]
    return out


_OPINION_PATH = re.compile(
    r"/(?:opinions?|columns?|columnists?|op-?eds?|editorials?|blogs?|views|maqalat|articles?-opinion|kottab|رأي|الرأي|آراء|مقالات|كتاب)(?:/|$|-)",
    re.I,
)
_OPINION_SECTION = re.compile(
    r"^\s*(?:رأي|الرأي|آراء|مقالات|مقال|كتّاب|كتاب|أعمدة|opinion|columns?|op-?ed)\b", re.I
)


def is_opinion(html: str, url: str) -> bool:
    """True for opinion columns: they are not news, and their photo is usually the writer's byline
    picture (Razan asked "who's this guy?" about one, 19 Dec 2026)."""
    if _OPINION_PATH.search(unquote(urlparse(url).path)):
        return True
    if re.search(r'"@type"\s*:\s*(?:\[[^\]]*)?"(?:OpinionNewsArticle|Opinion)"', html):
        return True
    for tag in _META.findall(html):
        a = _attrs(tag)
        key = (a.get("property") or a.get("name") or "").lower()
        if key == "article:section" and _OPINION_SECTION.match(unescape(a.get("content", ""))):
            return True
    return False


def article_text(html: str, limit: int = 3000) -> str:
    """The article's own words, without menus and other stories."""
    import trafilatura

    return (trafilatura.extract(html) or "")[:limit]


def page_images(html: str, base: str) -> list[str]:
    """Candidate photo URLs from an article page: og/twitter images, JSON-LD, then large inline images."""
    found: list[str] = []
    for tag in _META.findall(html):
        a = _attrs(tag)
        if (a.get("property") or a.get("name") or "").lower() in {
            "og:image",
            "og:image:secure_url",
            "og:image:url",
            "twitter:image",
            "twitter:image:src",
        } and a.get("content"):
            found.append(a["content"])
    for m in re.finditer(r'"image"\s*:\s*(\{[^{}]*\}|\[[^\]]*\]|"[^"]+")', html):
        found += re.findall(r'https?://[^"\s]+\.(?:jpe?g|png|webp)[^"\s]*', m.group(1), re.I)
    for tag in _IMG.findall(html)[:60]:
        a = _attrs(tag)
        src = a.get("data-src") or a.get("src") or ""
        width = int(re.sub(r"\D", "", a.get("width", "")) or 0)
        inner = _next_image(src)  # Next.js sites (balaconah.com): the real picture is in ?url=
        if inner and not inner.startswith("/_next/static/"):
            found.append(inner)
        elif (
            src
            and not src.startswith("data:")
            and (width >= 800 or "wp-content/uploads" in src or _CONTENT_CDN.search(src))
        ):
            found.append(src)
    out: list[str] = []
    for u in found:
        full = urljoin(base, unescape(u.strip()))
        if full.startswith("http") and not _SITE_ICON.search(full):
            out += [v for v in (uncropped(full), full) if v and v not in out]
    return out


def uncropped(url: str) -> str | None:
    """The whole picture behind a link that asks the site for a cropped copy (?w=1200&h=630&fit=crop): the
    copy for sharing cut the crown off LeBron James's head (23 Dec 2026). None when it asks for no crop."""
    parts = urlparse(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if not any((k == "crop" and v not in ("", "0")) or (k == "fit" and v == "crop") for k, v in query):
        return None
    kept = [(k, v) for k, v in query if k not in ("crop", "fit", "h", "height")]
    return urlunparse(parts._replace(query=urlencode(kept)))


# Picture CDNs whose images are the article's own content, even without a width attribute.
_CONTENT_CDN = re.compile(r"//(images\.ctfassets\.net|cdn\.sanity\.io|images\.prismic\.io)/", re.I)
# The site's own icon or logo as og:image (balaconah.com shares favicon-1200.png): never the story.
_SITE_ICON = re.compile(r"favicon|apple-touch-icon|/_next/static/media/", re.I)


def _next_image(src: str) -> str | None:
    if "/_next/image" not in src:
        return None
    got = parse_qs(urlparse(unescape(src)).query).get("url")
    return got[0] if got else None


_WP_SIZE = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)$)", re.I)


_SIZE_KEYS = {"w", "width", "h", "height", "resize", "fit", "quality", "q"}
# Smaller copies whose original has a known address: Drupal, Future's sites, YouTube, Cloudflare.
_SMALL_COPY = [
    (re.compile(r"/styles/[^/]+/public/(.+?\.(?:jpe?g|png|webp))(?:\.webp)?(?=$|\?)", re.I), r"/\1"),
    (re.compile(r"(cdn\.mos\.cms\.futurecdn\.net/\w+)-\d+-\d+(?=\.\w+$)"), r"\1"),
    (re.compile(r"(i\.ytimg\.com/vi/[^/]+/)(?:hq|mq|sd)?default"), r"\1maxresdefault"),
    (re.compile(r"/cdn-cgi/image/[^/]+/"), "/"),
]


def bigger_variants(url: str) -> list[str]:
    """The same image at a bigger size, where the CDN's URL pattern allows it; the original last."""
    out: list[str] = []
    path = urlparse(url).path
    if _WP_SIZE.search(path):
        out.append(url.replace(path, _WP_SIZE.sub("", path)))
    if "pbs.twimg.com/media" in url:
        out.append(re.sub(r"([?&])name=\w+", r"\1name=orig", url) if "name=" in url else url + "?name=orig")
    for small, whole in _SMALL_COPY:
        if small.search(url):
            out.append(small.sub(whole, url))
    parts = urlparse(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if k not in _SIZE_KEYS]
    if len(kept) != len(query):
        out.append(urlunparse(parts._replace(query=urlencode(kept))))
        if any(k in ("w", "width") for k, _ in query):  # without a quality some CDNs answer with a poor copy
            out.append(urlunparse(parts._replace(query=urlencode([*kept, ("w", "2000"), ("q", "95")]))))
    out.append(url)
    return list(dict.fromkeys(out))


@dataclass
class LogoLibrary:
    """Known brand logos shipped with the code (assets/logos/index.yaml), matched by domain or name."""

    by_key: dict[str, Path] = field(default_factory=dict)

    @classmethod
    def load(cls, directory: Path = LOGO_DIR) -> LogoLibrary:
        index = directory / "index.yaml"
        lib = cls()
        if not index.exists():
            return lib
        for file, keys in (yaml.safe_load(index.read_text(encoding="utf-8")) or {}).items():
            for k in keys:
                lib.by_key[_logo_key(str(k))] = directory / file
        return lib

    def find(self, name: str | None, domain: str | None) -> bytes | None:
        # The name first: an event on its owner's site (fifa.com) is not the owner.
        for k in (name, domain, _registrable(domain)):
            if k and (p := self.by_key.get(_logo_key(k))) and p.exists():
                return p.read_bytes()
        return None


def _logo_key(s: str) -> str:
    return re.sub(r"[^a-z0-9\u0600-\u06ff]+", "", s.lower().removeprefix("www."))


def _registrable(domain: str | None) -> str | None:
    if not domain:
        return None
    host = urlparse(domain if "//" in domain else f"//{domain}").netloc or domain
    parts = host.lower().removeprefix("www.").split(".")
    return parts[0] if parts else None


# Other bodies' logos on a company's page: McCann's site gave «Gerety Awards» first (28 Dec 2026).
_OTHERS_LOGO = re.compile(r"award|client|partner|sponsor|certificat|payment|visa|app-?store|google-?play")


def site_logo_urls(html: str, base: str) -> list[str]:
    """Logo candidates on a company homepage: JSON-LD logo, header <img> named logo, SVG favicon."""
    out: list[str] = []
    html = html.replace("\\/", "/")  # most sites escape the slashes in their structured data
    out += re.findall(r'"logo"\s*:\s*"(https?://[^"]+)"', html)
    out += re.findall(r'"logo"\s*:\s*\{[^{}]*"url"\s*:\s*"(https?://[^"]+)"', html)
    # WordPress sites name the logo apart from the organisation (Cenomi Centers, 27 Dec 2026).
    out += re.findall(
        r'/schema/logo/image/"[^{}]*?"(?:contentUrl|url)"\s*:\s*"(https?://[^"]+\.\w{3,4})"', html
    )
    for tag in _IMG.findall(html)[:80]:
        a = _attrs(tag)
        # A picture loaded late has a blank in ``src`` and its address elsewhere.
        late = [a.get(k, "") for k in ("src", "data-src", "data-lazy-src", "data-original")]
        src = next((u for u in late if u and not u.startswith("data:")), "")
        blob = " ".join([*(a.get(k, "") for k in ("class", "id", "alt")), src]).lower()
        if "logo" in blob and src and not src.startswith("data:") and not _OTHERS_LOGO.search(blob):
            out.append(src)
    for tag in _LINK.findall(html):
        a = _attrs(tag)
        if "icon" in a.get("rel", "").lower() and a.get("href", "").lower().endswith(".svg"):
            out.append(a["href"])
    return list(dict.fromkeys(urljoin(base, u) for u in out))


def svg_to_png(svg: bytes, width: int = 900) -> bytes:
    """Rasterise an SVG logo with the same lean headless Chromium the designs use."""
    from playwright.sync_api import sync_playwright

    data = base64.b64encode(svg).decode()
    html = (
        '<html><body style="margin:0;background:transparent">'
        f'<img id="l" style="width:{width}px" src="data:image/svg+xml;base64,{data}"></body></html>'
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None, args=list(LEAN_CHROMIUM_ARGS)
        )
        try:
            page = browser.new_page(viewport={"width": width, "height": width})
            page.set_content(html, wait_until="load")
            return page.locator("#l").screenshot(omit_background=True)
        finally:
            browser.close()


def usable_logo(data: bytes, content_type: str, url: str) -> bytes | None:
    try:
        named_svg = url.lower().split("?")[0].endswith(".svg") and not content_type.startswith("image/")
        if "svg" in content_type or named_svg:
            # Many brand sites only have an SVG logo (Razan, 21 Dec 2026: the bot missed Sami Electronics'
            # logo). Suggestions, edits and the story run all work in a child process, one at a time, so
            # rasterising with the lean Chromium fits in Render's 512 MB.
            data = svg_to_png(data)
        logo = prepare_logo(data)
    except Exception:  # noqa: BLE001 - any bad candidate is just skipped
        return None
    from PIL import Image, ImageChops

    img = Image.open(io.BytesIO(logo)).convert("RGBA")
    white = Image.new("RGBA", img.size, (255, 255, 255, 255))
    gray = Image.alpha_composite(white, img).convert("L")
    darkest = gray.getextrema()[0]
    if (
        isinstance(darkest, int | float) and darkest > 225
    ):  # a white logo for dark headers would vanish in the white box
        return None
    alpha = img.getchannel("A")
    solid = alpha.point(lambda a: 255 if a > 200 else 0)
    light = gray.point(lambda v: 255 if v > 235 else 0)
    drawn = solid.histogram()[255]
    if drawn < 0.8 * img.width * img.height and drawn:  # transparent: white parts vanish in the white box
        lost = ImageChops.darker(solid, light).histogram()[255]
        if lost > 0.3 * drawn:  # Scene Cinemas' site has its name in white beside a green mark
            return None
    return logo


_INFOBOX_LOGO = re.compile(r"\|\s*logo\s*=[ \t]*([^\n]+)", re.I)
_INFOBOX_IMAGE = re.compile(r"\|\s*(?:image|crest)\s*=[ \t]*([^\n]+)", re.I)
# The first file named in a field, bare or inside a link or template: "[[File:X.svg|250px]]".
_FILE_NAME = re.compile(r"(?:(?:File|Image):\s*)?([^|\[\]\n{}=:<>]+?\.(?:svg|png|webp|jpe?g|gif))\b", re.I)
# A photo is never an SVG, so an SVG there is the crest whatever its name: «Al Shabab FC (Riyadh).svg» was
# passed over on 27 Dec 2026, and the team was told that the club's logo could not be found.
_CREST_NAME = re.compile(r"logo|crest|badge|emblem|شعار|\.svg$", re.I)
# Wikimedia serves previews in a few fixed widths and refuses (429) shared servers that ask for others.
LOGO_WIDTH = 960
WIKI_HEADERS = {"User-Agent": "BalaconahNewsroom/1.0 (automated newsroom; logo lookup)"}
WIKI_GAP_S = 0.5  # pause between two Wikimedia requests
WIKI_TRIES = 4
WIKI_WAIT_BUDGET_S = 360.0  # a whole run waits this long at most, so the send is never very late
_wiki_last = 0.0
_wiki_waited = 0.0


def wiki_get(http: httpx.Client, url: str, params: Mapping[str, str | int]) -> httpx.Response:
    """GET from Wikipedia or Commons at a polite pace. They answer 429 to quick bursts, and the 18:00 send
    of 22 Dec 2026 lost the Jahez, Miniso and SPICE logos to it: requests are spaced out, and a 429 is
    retried after the wait the server asks for."""
    global _wiki_last, _wiki_waited
    for attempt in range(WIKI_TRIES):
        time.sleep(max(0.0, _wiki_last + WIKI_GAP_S - time.monotonic()))
        resp = http.get(url, params=params, headers=WIKI_HEADERS, follow_redirects=True)
        _wiki_last = time.monotonic()
        if resp.status_code != 429:
            break
        asked = resp.headers.get("retry-after", "")
        # It often asks for one second and then refuses again: wait a little longer each time.
        wait = max(int(asked), 3 * (attempt + 1)) if asked.isdigit() else 5 * (attempt + 1)
        log.info("snap.agent.wiki_busy", wait=wait, attempt=attempt + 1)
        if (
            attempt == WIKI_TRIES - 1 or wait > 65 or _wiki_waited + wait > WIKI_WAIT_BUDGET_S
        ):  # limits are per minute
            break
        _wiki_waited += wait
        time.sleep(wait if WIKI_GAP_S else 0)
    return resp


def infobox_logo_file(wikitext: str) -> str | None:
    """The file named in a Wikipedia infobox's ``logo =`` field, e.g. "McDonald's Golden Arches.svg"."""
    for value in _INFOBOX_LOGO.findall(wikitext):
        if m := _FILE_NAME.search(value):
            return m.group(1).strip()
    # Sports clubs keep their crest in ``image =`` (e.g. "Nassr FC Logo.svg").
    for value in _INFOBOX_IMAGE.findall(wikitext):
        if (m := _FILE_NAME.search(value)) and _CREST_NAME.search(m.group(1)):
            return m.group(1).strip()
    return None


def wikipedia_logo(name: str | Sequence[str], http: httpx.Client) -> bytes | None:
    """The company's logo from its English Wikipedia infobox, rendered to PNG by Wikimedia.

    Most company sites block bots or hide the logo in CSS; Wikipedia's infobox is a steadier source. All the
    page titles worth trying (best first) are read in one request, to stay within Wikimedia's limits.
    """
    titles = [name, f"{name} (company)", f"{name} (brand)"] if isinstance(name, str) else list(name)
    if not titles:
        return None
    try:
        resp = wiki_get(
            http,
            "https://en.wikipedia.org/w/api.php",
            {
                "action": "query",
                "titles": "|".join(t.replace("|", " ") for t in titles),
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "rvsection": 0,
                "redirects": 1,
                "format": "json",
                "formatversion": 2,
            },
        )
        query = resp.json().get("query", {}) if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return None
    texts = {
        p["title"]: p["revisions"][0].get("slots", {}).get("main", {}).get("content", "")
        for p in query.get("pages", [])
        if p.get("revisions")
    }
    moved = {m["from"]: m["to"] for m in [*query.get("normalized", []), *query.get("redirects", [])]}
    for title in titles:
        for _ in range(2):  # normalised, then redirected
            title = moved.get(title, title)
        file = infobox_logo_file(texts.pop(title, ""))
        if not file:
            continue
        try:
            if (logo := wiki_file_logo("en.wikipedia.org", file, http)) is not None:
                return logo
        except httpx.HTTPError:
            continue
    return None


_REGION = re.compile(r"\s+(?:MENA|MEA|KSA|GCC|UAE|Middle East|Saudi Arabia|Saudi|Arabia)$", re.I)


def found_logos(
    name: str | None, domain: str | None, library: LogoLibrary, http: httpx.Client
) -> Iterator[bytes]:
    """Every logo found for one company, searched hard (Razan, 21 Dec 2026: "it failed to find the logo of
    Sami Electronics although it was very easy to find"): the shipped library, the company's own website
    (SVG logos included), its Wikipedia infobox (also via a Wikipedia search when the name is not the page
    title), Wikidata, Wikimedia Commons, then its app's icon in the App Store. A regional office
    («McCann MENA») is also looked up by the company's own name, whose logo it carries."""
    if (known := library.find(name, domain)) is not None:
        yield known
    names = [name, _REGION.sub("", name)] if name else []
    for n in dict.fromkeys(names):
        if (arab := wasmenia_logo(n, http)) is not None:
            yield arab
    # An app icon or a small round badge is only used when nothing better is found: in the logo box the mark
    # inside it is tiny (VML and X, 27 Dec 2026: «شعارهم صغير مرة»، «لا تحط الشعار بخلفية»).
    badges: list[bytes] = []
    if domain:
        for site in islice(site_logos(domain, http), 2):
            if is_badge(site):
                badges.append(site)
            else:
                yield site
    for n in dict.fromkeys(names):
        if n != name and (known := library.find(n, None)) is not None:
            yield known
        if (wiki := wikipedia_logo(n, http)) is not None:
            yield wiki
        others = [t for t in wikipedia_titles(n, http) if t.lower() != n.lower()]
        if (wiki := wikipedia_logo(others, http)) is not None:
            yield wiki
        if (wiki := wikidata_logo(n, http)) is not None:
            yield wiki
        if domain and n == name:
            for shown in rendered_logos(n, domain, http):
                if is_badge(shown):
                    badges.append(shown)
                else:
                    yield shown
        if (commons := commons_logo(n, http)) is not None:
            yield commons
    # A member agency carries its network's name and logo («Impact BBDO», «FP7 McCann»): 29 Dec 2026.
    words = (name or "").split()
    for w in dict.fromkeys([words[-1], words[0]] if len(words) > 1 else []):
        if len(w) > 3 and (network := library.find(w, None)) is not None:
            yield network
    yield from badges
    for n in dict.fromkeys(names):
        if (app := app_store_logo(n, http)) is not None:
            yield app


_CLUB = re.compile(r"\b(?:club|fc|sc|sfc)\b|(?<!\w)نادي(?!\w)", re.I)
WASMENIA = "https://strapi.wasmenia.com"
# Words that say what a company is, not which one: «Al Rajhi Bank» and «alrajhi bank» are the same.
_KIND_WORDS = re.compile(
    r"\b(?:bank|banking|company|co|corporation|corp|inc|ltd|llc|group|holding|club|fc|sc|sfc|ksa"
    r"|saudi arabia)\b"
    r"|(?<!\w)(?:شركة|مصرف|بنك|مجموعة|نادي|القابضة|السعودية)(?!\w)",
    re.I,
)


# Too common in names to search for: «Ministry» fills the first page with other ministries (29 Dec 2026).
_BODY_WORDS = re.compile(
    r"\b(?:ministry|authority|commission|council|national|general|royal|center|centre|development|saudi)\b"
    r"|(?<!\w)(?:وزارة|الوزارة|هيئة|الهيئة|مركز|المركز|مجلس|العامة|الوطني|الوطنية|الملكية)(?!\w)",
    re.I,
)


def _company_key(name: str) -> str:
    # «Ministry of Sport» and «Ministry of Sports» are the same, as are «and» and «&».
    name = re.sub(r"(?<=[a-z]{4})s\b|\b(?:and|of|the)\b", "", name.lower())
    key = _logo_key(_KIND_WORDS.sub(" ", name)) or _logo_key(name)
    return re.sub(r"^(?:al(?=\w{4})|ال(?=\w{3}))", "", re.sub("[أإآ]", "ا", key))


def wasmenia_logo(name: str, http: httpx.Client) -> bytes | None:
    """The company's current logo from wasmenia.com (Razan, 28 Dec 2026: "a wide library for almost all the
    logos it will need"): about 4,100 Saudi and Arab logos as vector files, each marked current or old. Only
    an exact name counts, and a logo marked old («قديم») is never used. The file is shown as it is."""
    words = re.findall(r"[^\W_]+", _KIND_WORDS.sub(" ", name)) or re.findall(r"[^\W_]+", name)
    if not words:
        return None
    telling = [w for w in words if not _BODY_WORDS.fullmatch(w)] or words
    term = re.sub(r"^(?:al(?=\w{4})|ال(?=\w{3}))", "", max(telling, key=len), flags=re.I)
    try:
        resp = http.get(
            f"{WASMENIA}/api/logos",
            params={
                "pagination[pageSize]": 50,
                "populate": "logo",
                "filters[$or][0][title][$containsi]": term,
                "filters[$or][1][engtitle][$containsi]": term,
            },
            headers=WIKI_HEADERS,
        )
        entries = resp.json().get("data") or [] if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return None
    wanted, club = _company_key(name), bool(_CLUB.search(name))  # Diriyah Company is not Al Diriyah Club
    same = [
        e
        for e in entries
        if e.get("type") != "قديم"
        and wanted in {_company_key(str(e.get(k) or "")) for k in ("title", "engtitle")}
        and (club or not _CLUB.search(f"{e.get('title')} {e.get('engtitle')}"))
    ]
    exact = _logo_key(name)

    def rank(e: dict[str, Any]) -> tuple[bool, bool, str]:
        whole = exact in {_logo_key(str(e.get(k) or "")) for k in ("title", "engtitle")}
        return whole, e.get("type") == "جديد", str(e.get("createdAt") or "")

    same.sort(key=rank, reverse=True)
    for e in same[:3]:
        file = e.get("logo") or {}
        url = urljoin(WASMENIA, str(file.get("url") or ""))
        try:
            got = http.get(url, headers=WIKI_HEADERS)
        except httpx.HTTPError:
            continue
        if got.status_code == 200 and (
            logo := usable_logo(got.content, got.headers.get("content-type", ""), url)
        ):
            log.info("snap.agent.wasmenia_logo", name=name, slug=e.get("slug"))
            return logo
    return None


def logo_for(name: str | None, domain: str | None, library: LogoLibrary, http: httpx.Client) -> bytes | None:
    """The first logo found for a company."""
    logo = next(found_logos(name, domain, library, http), None)
    if logo is None:
        log.info("snap.agent.no_logo", name=name, domain=domain)
    return logo


def inline_logos(html: str) -> list[bytes]:
    """Logos drawn inside the page itself (<svg> in the header's logo link): most new company sites have no
    logo file at all."""
    out: list[bytes] = []
    for m in re.finditer(r"<(?:a|div|span|h1|svg)\b[^>]*logo[^>]*>", html[:400_000], re.I):
        start = (
            m.start() if m.group(0).lower().startswith("<svg") else html.find("<svg", m.end(), m.end() + 600)
        )
        end = html.find("</svg>", start) if start >= 0 else -1
        if start < 0 or not 0 < end - start < 200_000:
            continue
        svg = html[start : end + 6]
        if "var(--" in svg or "<use" in svg:
            continue  # its colours or shapes are defined elsewhere in the page: it would come out wrong
        if "xmlns=" not in svg:
            svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
        if svg.encode() not in out:
            out.append(svg.encode())
    return out[:3]


def _home(domain: str) -> str:
    return f"https://{domain.removeprefix('https://').removeprefix('http://').strip('/')}"


def site_logo(domain: str, http: httpx.Client) -> bytes | None:
    return next(site_logos(domain, http), None)


def site_logos(domain: str, http: httpx.Client) -> Iterator[bytes]:
    """The logos on a company's homepage, likeliest first: the first one can be someone else's."""
    try:
        page = http.get(_home(domain), headers=BROWSER_HEADERS)
        page.raise_for_status()
    except httpx.HTTPError:
        return
    for u in site_logo_urls(page.text, str(page.url))[:8]:
        try:
            resp = http.get(u, headers=BROWSER_HEADERS)
            if resp.status_code == 200 and (
                logo := usable_logo(resp.content, resp.headers.get("content-type", ""), u)
            ):
                yield logo
        except httpx.HTTPError:
            continue
    for svg in inline_logos(page.text):
        if (logo := usable_logo(svg, "image/svg+xml", "")) is not None:
            yield logo


def site_icon(domain: str, http: httpx.Client) -> bytes | None:
    """The icon a site gives to phones (180 px): the company's mark when its page has no logo we can read."""
    try:
        page = http.get(_home(domain), headers=BROWSER_HEADERS)
        links = [_attrs(t) for t in _LINK.findall(page.text)] if page.status_code == 200 else []
        named = [a["href"] for a in links if "apple-touch-icon" in a.get("rel", "") and a.get("href")]
        for u in [*named[:2], "/apple-touch-icon.png"]:
            resp = http.get(urljoin(str(page.url), u), headers=BROWSER_HEADERS)
            kind = resp.headers.get("content-type", "")
            if resp.status_code == 200 and kind.startswith("image") and (
                logo := usable_logo(resp.content, kind, u)
            ):  # fmt: skip
                return logo
    except (httpx.HTTPError, httpx.InvalidURL):
        pass
    return None


# Runs in the page: its likely logos, best first. A drawing takes the colours the page gives it.
_FIND_LOGOS = """(brand) => {
  const home = new Set([location.origin, location.origin + '/', location.href]);
  const found = [];
  for (const el of document.querySelectorAll('img, svg')) {
    if (el.parentElement && el.parentElement.closest('svg')) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 24 || r.height < 12 || r.top > 900) continue;
    const link = el.closest('a');
    const text = [el, el.parentElement, link].filter(Boolean).map(e => [e.id, e.getAttribute('class'),
      e.getAttribute('alt'), e.getAttribute('aria-label'), e.getAttribute('title'), e.getAttribute('src')]
      .join(' ')).join(' ').toLowerCase();
    if (/award|client|partner|sponsor/.test(text)) continue;
    let score = 0;
    if (text.includes('logo')) score += 3;
    if (brand && text.replace(/[^a-z0-9]/g, '').includes(brand)) score += 2;
    if (link && home.has(link.href)) score += 3;
    if (el.closest('h1')) score += 2;
    if (el.closest('header, nav')) score += 1;
    if (r.width / r.height > 1.5) score += 1;
    if (el.tagName === 'svg' && r.width > 100 && r.width / r.height > 1.5) score += 2;  // a drawn name
    if (score < 3) continue;
    if (el.tagName === 'IMG') { found.push([score, 'url', el.currentSrc || el.src]); continue; }
    if (el.querySelector('use')) continue;
    // A name drawn in the text's own colour («currentColor») is white on a dark page and black on paper.
    for (const e of [el, ...el.querySelectorAll('*')]) {
      e.style.setProperty('transition', 'none', 'important');
      e.style.setProperty('color', '#000', 'important');
    }
    const copy = el.cloneNode(true);
    const from = [el, ...el.querySelectorAll('*')], to = [copy, ...copy.querySelectorAll('*')];
    from.forEach((e, i) => { const s = getComputedStyle(e);
      for (const k of ['fill', 'stroke', 'stroke-width', 'fill-rule'])
        to[i].style.setProperty(k, s.getPropertyValue(k));
      for (const k of ['opacity', 'transform', 'translate']) to[i].style.removeProperty(k); });  // animations
    if (!copy.getAttribute('viewBox')) copy.setAttribute('viewBox', `0 0 ${r.width} ${r.height}`);
    copy.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    found.push([score, 'svg', copy.outerHTML]);
  }
  return found.sort((a, b) => b[0] - a[0]).slice(0, 4).map(f => [f[1], f[2]]);
}"""


def rendered_logos(name: str, domain: str, http: httpx.Client) -> Iterator[bytes]:
    """The logo at the top of the company's homepage as a browser shows it: many new sites draw it with a
    script or colour it with CSS, so it is not in the page's source («McCann», 28 Dec 2026)."""
    from playwright.sync_api import Error, sync_playwright

    got: list[list[str]] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None, args=list(LEAN_CHROMIUM_ARGS)
            )
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route(
                    "**/*",
                    lambda r: r.abort() if r.request.resource_type in ("media", "font") else r.continue_(),
                )
                page.goto(_home(domain), wait_until="domcontentloaded", timeout=20_000)
                page.wait_for_timeout(2500)
                got = page.evaluate(_FIND_LOGOS, re.sub(r"[^a-z0-9]", "", name.lower()))
            finally:
                browser.close()
    except Error as exc:
        log.info("snap.agent.rendered_logo_failed", domain=domain, error=str(exc)[:120])
        return
    log.info("snap.agent.rendered_logos", domain=domain, found=len(got))
    for kind, value in got:
        if kind == "svg":
            logo = usable_logo(value.encode(), "image/svg+xml", "")
        elif value.startswith("https://"):
            try:
                resp = http.get(value, headers=BROWSER_HEADERS)
            except httpx.HTTPError:
                continue
            kind_of = resp.headers.get("content-type", "")
            logo = usable_logo(resp.content, kind_of, value) if resp.status_code == 200 else None
        else:
            continue
        if logo is not None:
            yield logo


def wikipedia_titles(name: str, http: httpx.Client) -> list[str]:
    """English Wikipedia page titles that a search for the company name finds."""
    try:
        resp = wiki_get(
            http,
            "https://en.wikipedia.org/w/api.php",
            {"action": "query", "list": "search", "srsearch": name, "srlimit": 3, "format": "json"},
        )
        hits = resp.json().get("query", {}).get("search", []) if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return []
    return [str(h.get("title")) for h in hits if h.get("title")]


def wikidata_logo(name: str, http: httpx.Client) -> bytes | None:
    """The logo recorded for the company on Wikidata, which knows many Saudi companies and clubs that have no
    English Wikipedia article. The name is searched in the language it is written in."""
    api = "https://www.wikidata.org/w/api.php"
    lang = "ar" if re.search(r"[\u0600-\u06FF]", name) else "en"
    try:
        resp = wiki_get(
            http, api,
            {"action": "wbsearchentities", "search": name, "language": lang, "limit": 10, "format": "json"},
        )  # fmt: skip
        ids = [str(h["id"]) for h in resp.json().get("search", [])] if resp.status_code == 200 else []
        if not ids:
            return None
        resp = wiki_get(
            http, api, {"action": "wbgetentities", "ids": "|".join(ids), "props": "claims", "format": "json"}
        )
        entities = resp.json().get("entities", {}) if resp.status_code == 200 else {}
        for i in ids:
            claims = entities.get(i, {}).get("claims", {}).get("P154", [])
            # The preferred one, else the last added: earlier ones are often the old logos.
            claims = [c for c in claims if c.get("rank") == "preferred"] or claims[-1:]
            file = claims[0].get("mainsnak", {}).get("datavalue", {}).get("value") if claims else None
            if file and (logo := wiki_file_logo("commons.wikimedia.org", str(file), http)) is not None:
                return logo
    except (httpx.HTTPError, ValueError, KeyError, AttributeError) as exc:
        log.info("snap.agent.wikidata_failed", name=name[:80], error=str(exc)[:120])
    return None


def wiki_file_logo(host: str, file: str, http: httpx.Client) -> bytes | None:
    """A logo file from Wikipedia or Commons. A PNG narrower than the width asked for is answered with its
    original, which shared servers are refused, so smaller previews are tried after it."""
    url = f"https://{host}/wiki/Special:FilePath/{quote(file.replace(' ', '_'))}"
    for width in (LOGO_WIDTH,) if file.lower().endswith(".svg") else (LOGO_WIDTH, 500, 250):
        img = wiki_get(http, url, {"width": width})
        if img.status_code == 200:
            return usable_logo(img.content, img.headers.get("content-type", ""), str(img.url))
        if img.status_code != 429:
            break
    return None


def app_store_logo(name: str, http: httpx.Client) -> bytes | None:
    """The icon of the company's own app, from Apple's free search in the Saudi store: young Saudi apps
    (Jahez, SPICE; 22 Dec 2026) are on neither Wikipedia nor Commons. The app's name must start with the
    company's; whether it really is that company's is checked like any other found logo."""
    try:
        resp = http.get(
            "https://itunes.apple.com/search",
            params={"term": name, "country": "sa", "entity": "software", "limit": 10},
        )
        apps = resp.json().get("results", []) if resp.status_code == 200 else []
        named = re.compile(rf"{re.escape(name)}\b", re.I)
        for app in apps:
            if not named.match(str(app.get("trackName", ""))) or not app.get("artworkUrl512"):
                continue
            img = http.get(str(app["artworkUrl512"]))
            if img.status_code == 200:
                return usable_logo(img.content, img.headers.get("content-type", ""), str(img.url))
    except (httpx.HTTPError, ValueError):
        pass
    return None


def commons_logo(name: str, http: httpx.Client) -> bytes | None:
    """A file named like "<company> logo" on Wikimedia Commons, rendered to PNG by Wikimedia."""
    try:
        resp = wiki_get(
            http,
            "https://commons.wikimedia.org/w/api.php",
            {
                "action": "query",
                "list": "search",
                "srsearch": f"{name} logo",
                "srnamespace": 6,
                "srlimit": 5,
                "format": "json",
            },
        )
        hits = resp.json().get("query", {}).get("search", []) if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return None
    words = [w for w in re.split(r"\W+", name.lower()) if len(w) > 2]
    for h in hits:
        title = str(h.get("title", ""))
        low = title.lower()
        if "logo" not in low or not all(w in low for w in words):
            continue
        try:
            if (
                logo := wiki_file_logo("commons.wikimedia.org", title.removeprefix("File:"), http)
            ) is not None:
                return logo
        except httpx.HTTPError:
            continue
    return None


class LogoCheck(BaseModel):
    is_the_logo: bool = Field(
        description="True only when the image is the logo (wordmark or symbol) of the named company itself: "
        "not another brand's logo, a product, a screenshot, a banner or a photo. Also false when a reader "
        "would not recognise it at a glance: a bare silhouette of a logo that has colours, or a part of it."
    )


def logo_is(llm: LLMProtocol, session: Session, logo: bytes, name: str, *, story: str = "") -> bool:
    """Ask Claude whether a found logo really is that company's (21 Dec 2026: the SADAFCO post showed
    a Mövenpick logo and a screenshot thumbnail found on the companies' websites). ``story`` is the
    headline: a bare name can belong to several bodies («Shura Council», 22 Dec 2026: a search found the
    emblem of an armed group in Iraq instead of the Saudi council's)."""
    about = (
        f" The name comes from a news story, Saudi Arabia first: «{story}». Say yes only for the "
        "logo of the body in that story, not of another one with a similar name or in another country. Any "
        "current version of it is right: Arabic or English, the symbol alone, with a tagline, in one colour, "
        "the parent brand's logo for its regional office, branch, park or service, or an agency "
        "network's logo for a member agency "
        "that has the network's name in its own (BBDO's for Impact BBDO)."
        if story
        else ""
    )
    try:
        png = io.BytesIO()
        Image.open(io.BytesIO(logo)).convert("RGBA").save(png, "PNG")
        data = base64.standard_b64encode(png.getvalue()).decode()
        check = llm.parse(
            agent="snapchat_photo_check",
            system=["You check brand logos for a news publisher. Answer only about the image you are given."],
            user=[
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
                {"type": "text", "text": f"Is this image the logo of «{name}»?{about}"},
            ],
            output_model=LogoCheck,
            session=session,
            run_id=None,
        )
    except Exception as exc:  # noqa: BLE001 - an unchecked logo is not used
        log.warning("snap.agent.logo_check_failed", error=str(exc)[:200])
        return False
    if not check.is_the_logo:
        log.info("snap.agent.wrong_logo", company=name[:80])
    return check.is_the_logo


class CompanyLeads(BaseModel):
    """Where to look a company up. The editor mostly gives a bare name, and the bot then had only that to
    search with: PHD's and Anomaly's logos are on their own sites, which it never opened (1 Jan 2027)."""

    domains: list[str] = Field(
        description="Up to 3 website domains that are, or most likely are, the company's own, best first, "
        "e.g. phdmedia.com. Its parent's or group's comes last. Empty when you have no idea."
    )
    names: list[str] = Field(
        description="Up to 4 other names it is known by, best first: its official English and Arabic names, "
        "the name of its Wikipedia article, its short name, and the parent brand whose logo it carries (Six "
        "Flags for Six Flags Qiddiya City). Real names only, never one spelled out by you."
    )


@dataclass
class LogoJudge:
    """Claude's two judgements about a story's logos: is this its logo, and where else could it be found."""

    llm: LLMProtocol
    session: Session
    story: str  # the headline
    caption: str = ""
    source: str = ""  # the link: a company's own tweet carries its current logo
    known: dict[str, CompanyLeads] = field(default_factory=dict)

    def __call__(self, logo: bytes, name: str) -> bool:
        return logo_is(self.llm, self.session, logo, name, story=self.story)

    def leads(self, name: str) -> CompanyLeads:
        if name not in self.known:
            try:
                self.known[name] = self.llm.parse(
                    agent="snapchat_photo_check",
                    system=["You help a Saudi news publisher find a company's logo and official pictures."],
                    user=[
                        {
                            "type": "text",
                            "text": f"STORY: {self.story}\n{self.caption}\nSOURCE: {self.source}\n\n"
                            f"Where can the logo of «{name}», the one in this story, be found?",
                        }
                    ],
                    output_model=CompanyLeads,
                    session=self.session,
                    run_id=None,
                )
            except Exception as exc:  # noqa: BLE001 - the plain search still works without them
                log.warning("snap.agent.leads_failed", name=name[:80], error=str(exc)[:200])
                self.known[name] = CompanyLeads(domains=[], names=[])
            log.info("snap.agent.leads", name=name[:80], **self.known[name].model_dump())
        return self.known[name]

    def complete(self, pick: SnapPick) -> None:
        """Give every company of the story its website when the editor left it out: its logo and its own
        pictures are both there."""
        if pick.company_name_en and not pick.company_domain:
            pick.company_domain = next(iter(self.leads(pick.company_name_en).domains), None)
        for c in pick.companies[:4]:
            c.domain = c.domain or next(iter(self.leads(c.name_en).domains), None)


def led_logos(
    leads: CompanyLeads, tried: str | None, library: LogoLibrary, http: httpx.Client
) -> Iterator[bytes]:
    """Logos under the company's other names and on its other likely websites."""
    names, badges = leads.names[:4], list[bytes]()
    for n in names:
        if (known := library.find(n, None)) is not None:
            yield known
        if (arab := wasmenia_logo(n, http)) is not None:
            yield arab
    for d in [d for d in leads.domains[:3] if d != tried]:
        for logo in chain(islice(site_logos(d, http), 2), rendered_logos(names[0] if names else "", d, http)):
            if is_badge(logo):
                badges.append(logo)
            else:
                yield logo
        badges += filter(None, [site_icon(d, http)])
    for n in names[:3]:
        for look_up in (wikipedia_logo, wikidata_logo):
            if (wiki := look_up(n, http)) is not None:
                yield wiki
    yield from badges


def off_tile(logo: bytes) -> bytes:
    """An app icon's or profile picture's mark without its coloured tile, which made it tiny in the logo box;
    the icon itself when the mark can't be taken off cleanly."""
    bare = without_tile(logo) if is_badge(logo) else None
    return (bare and usable_logo(bare, "image/png", "")) or logo


def hard_to_read(logo: bytes) -> bool:
    """A logo that ends up tiny in the logo box: an icon on a tile, or one long thin line (Lucid's site has
    its bear and full name in a strip 13 times as wide as it is high)."""
    try:
        with Image.open(io.BytesIO(logo)) as img:
            return img.width > 10 * img.height or is_badge(logo)
    except OSError:
        return False


MAX_LOGO_CHECKS = 8  # each costs one small Claude call


def checked_logo(
    name: str | None,
    domain: str | None,
    library: LogoLibrary,
    http: httpx.Client,
    is_logo: Callable[[bytes, str], bool] | None = None,
) -> bytes | None:
    """One company's logo; with ``is_logo``, one from outside the shipped library is checked to be its own."""
    if (known := library.find(name, domain)) is not None:  # the shipped library is checked by hand
        return known
    if is_logo is None:
        return logo_for(name, domain, library, http)
    # One wrong find is not the end: until 24 Dec 2026 a rejected logo from the company's site stopped the
    # search, though Wikipedia had the right one.
    wanted, seen, icon = name or domain or "", set[bytes](), None
    sources: list[Callable[[], Iterable[bytes]]] = [lambda: found_logos(name, domain, library, http)]
    if isinstance(is_logo, LogoJudge) and name:
        judge = is_logo
        sources.append(lambda: led_logos(judge.leads(name), domain, library, http))
        sources.append(lambda: filter(None, [tweet_avatar(judge.source, http)]))
    for source in sources:
        for logo in islice(source(), MAX_LOGO_CHECKS):
            if logo in seen or (icon is not None and hard_to_read(logo)):
                continue
            seen.add(logo)
            if not is_logo(logo, wanted):
                continue
            if not hard_to_read(logo):
                return logo
            icon = logo  # an app icon or profile picture: only when no proper logo turns up
    if icon is not None:
        return off_tile(icon)
    log.info("snap.agent.no_logo", name=name, domain=domain)
    return None


def find_logo(
    pick: SnapPick,
    library: LogoLibrary,
    http: httpx.Client,
    is_logo: Callable[[bytes, str], bool] | None = None,
    missing: list[str] | None = None,
) -> bytes | None:
    """The single company's logo, or a row of every company's logo for a story about 2-4 of them
    (Razan, 19 Dec 2026). When one of them can't be found the row holds the others, as long as the story's
    main company is there, and the missing names are added to ``missing`` so the team is asked for them:
    until 26 Dec 2026 one unknown partner took every logo away (Nike x POP MART went out with none).
    With ``is_logo``, every logo not from the shipped library is checked to be that company's."""

    def one(name: str | None, domain: str | None) -> bytes | None:
        return checked_logo(name, domain, library, http, is_logo)

    if len(pick.companies) >= 2:
        logos = [one(c.name_en, c.domain) for c in pick.companies[:4]]
        found = [lg for lg in logos if lg is not None]
        if missing is not None:
            missing += [c.name_en for c, lg in zip(pick.companies, logos, strict=False) if lg is None]
        if len(found) < len(logos):
            log.info("snap.agent.logo_row_incomplete", found=len(found), wanted=len(logos))
        if len(found) == 1 and logos[0] is not None:
            return logos[0]
        if logos[0] is not None:
            try:
                return logo_row([prepare_logo(lg) for lg in found])
            except PhotoError:
                return None
        return None
    if not (pick.single_company or pick.company_name_en):  # «Anomaly» was named, yet never looked up
        return None
    return one(pick.company_name_en, pick.company_domain)


POSTER_PROMPT = (
    "Is this image the official poster, key art or (for a book, or a series/film based on one) the book "
    "cover of «{title}»? And is it unsuitable for a conservative Saudi audience?"
)


def find_poster(
    urls: Sequence[str],
    title: str,
    http: httpx.Client,
    llm: LLMProtocol,
    session: Session,
    *,
    upright_only: bool = True,
) -> tuple[bytes, str] | None:
    """The story's official poster among its images (Razan, 19 Dec 2026: a post about a film, show or
    play must show its real poster). Returns (image bytes, URL) or None."""
    for u in urls[:6]:
        try:
            resp = http.get(u, headers=BROWSER_HEADERS)
            if resp.status_code != 200 or not resp.headers.get("content-type", "").startswith("image"):
                continue
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
        except (httpx.HTTPError, OSError):
            continue
        # posters are big and upright; a suggestion also accepts a wide crop of the cover (a tweet's card)
        if min(img.size) < (500 if upright_only else 400) or (upright_only and img.height < img.width * 0.9):
            continue
        img.thumbnail((768, 768))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        data = base64.standard_b64encode(buf.getvalue()).decode()
        try:
            check = llm.parse(
                agent="snapchat_photo_check",
                system=["You check images for a Snapchat news publisher. Answer only about the image given."],
                user=[
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
                    {"type": "text", "text": POSTER_PROMPT.format(title=title)},
                ],
                output_model=PosterCheck,
                session=session,
                run_id=None,
            )
        except LLMError as exc:
            log.warning("snap.agent.poster_check_failed", error=str(exc)[:200])
            return None
        if check.immodest:
            log.info("snap.agent.immodest_poster", title=title[:80])
            continue
        if check.is_poster:
            return resp.content, u
    return None


# ── Never «لم أجد» ──────────────────────────────────────────────────────────────────────────────────
# Razan, 21 Dec 2026: the bot kept answering «لم أجد صورة»; «عادي يحط أي صورة مرتبطة بالموضوع». When the
# story's own photos all fail, search the topic and the company's site, then design with the company's
# logo on a plain card, then with its name: a post always gets a picture. ADR A39.

CARD_LIGHT = (245, 241, 234)
CARD_DARK = (28, 28, 30)
_QUOTED = re.compile(r"«([^»]{2,40})»")


def logo_card(logo: bytes, max_w: int = 700, max_h: int = 380) -> bytes:
    """The company's own logo, whole and only scaled (never distorted), centred on a plain card below
    Snapchat's top band. A logo drawn in white gets a dark card; an opaque logo keeps its own background,
    trimmed to its content first. With a bigger ``max_w``/``max_h`` it shows any graphic on a plain
    background (two logos side by side) big and whole, instead of padding it with bands (22 Dec 2026)."""
    img = Image.open(io.BytesIO(logo)).convert("RGBA")
    alpha = img.getchannel("A")
    low = alpha.getextrema()[0]
    bg: tuple[int, int, int] = CARD_LIGHT
    if isinstance(low, int) and low < 250:  # transparent background: trim to the drawing
        box = alpha.getbbox()
        if box:
            img = img.crop(box)
            alpha = img.getchannel("A")
        solid = alpha.point(lambda a: 255 if a > 128 else 0)
        light = ImageStat.Stat(img.convert("L"), mask=solid).mean[0] > 225
        bg = CARD_DARK if light else CARD_LIGHT
    else:
        px = img.convert("RGB").getpixel((0, 0))
        if isinstance(px, tuple) and len(px) >= 3:
            bg = (int(px[0]), int(px[1]), int(px[2]))
        flat = Image.new("RGB", img.size, bg)
        # Only clear content counts (a faint background pattern does not), and the cut edges fade into
        # the card's colour so no hard rectangle shows (Shura/KAU logos, 22 Dec 2026).
        diff = ImageChops.difference(img.convert("RGB"), flat).convert("L")
        box = diff.point(lambda v: 255 if v > 60 else 0).getbbox()
        if box:
            pad = 24
            # A logo that touches its file's edge gets room first, so only background fades, never the
            # logo itself (KFC, 22 Dec 2026).
            roomy = Image.new("RGBA", (img.width + 2 * pad, img.height + 2 * pad), (*bg, 255))
            roomy.paste(img, (pad, pad))
            img = roomy.crop((box[0], box[1], box[2] + 2 * pad, box[3] + 2 * pad))
            img.putalpha(_feathered(img.size, pad // 2))
    scale = min(max_w / img.width, max_h / img.height, 4.0)
    img = img.resize(
        (max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.Resampling.LANCZOS
    )
    canvas = Image.new("RGB", (PHOTO_W, PHOTO_H), bg)
    free = PHOTO_H - SNAP_SAFE_TOP - 130  # below the top band, above the logo box's height
    canvas.paste(img, ((PHOTO_W - img.width) // 2, SNAP_SAFE_TOP + (free - img.height) // 2), img)
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=95)
    return out.getvalue()


def _feathered(size: tuple[int, int], edge: int) -> Image.Image:
    """An alpha mask that is opaque inside and fades to clear over ``edge`` px at every side."""
    w, h = size
    mask = Image.new("L", size, 0)
    inner = Image.new("L", (max(1, w - 2 * edge), max(1, h - 2 * edge)), 255)
    mask.paste(inner, (edge, edge))
    return mask.filter(ImageFilter.GaussianBlur(edge / 2))


def name_card(name: str) -> bytes:
    """The story's name (company, brand or title) set in Balaconah's headline font on a plain card: the
    very last resort, when there is no photo and no logo."""
    import html as html_mod
    import tempfile
    from pathlib import Path

    from newsroom.snapchat.design import _find, data_uri, render_png

    font = _find("CanelaArabic-Black.otf")
    face = f"@font-face{{font-family:n;src:url('{data_uri(font)}')}}" if font else ""
    size = 130 if len(name) <= 12 else 96 if len(name) <= 24 else 68
    r, g, b = CARD_LIGHT
    page = (
        f"<html><head><style>{face} body{{margin:0;background:rgb({r},{g},{b})}} #n{{position:absolute;"
        f"top:{SNAP_SAFE_TOP}px;left:90px;right:90px;height:{PHOTO_H - SNAP_SAFE_TOP - 130}px;display:flex;"
        "align-items:center;justify-content:center;text-align:center;font-family:n,sans-serif;"
        f"font-size:{size}px;line-height:1.3;color:#0d2c9e;direction:rtl}}</style></head>"
        f'<body><div id="n">{html_mod.escape(name)}</div></body></html>'
    )
    with tempfile.TemporaryDirectory() as tmp:
        shot = render_png(page, Path(tmp) / "card.png")
        img = Image.open(shot).convert("RGB").crop((0, 0, PHOTO_W, PHOTO_H))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def site_photo_urls(domain: str | None, http: httpx.Client) -> list[str]:
    """Photos from the company's own website (its og image and large page images)."""
    if not domain:
        return []
    try:
        page = http.get(
            f"https://{domain.strip().removeprefix('https://').strip('/')}", headers=BROWSER_HEADERS
        )
    except httpx.HTTPError:
        return []
    return page_images(page.text, str(page.url)) if page.status_code == 200 else []


# Runs in the page: its large pictures, and the links to pages that hold more of them.
_FIND_PHOTOS = """() => {
  const urls = [];
  for (const el of document.querySelectorAll('img')) {
    if ((el.naturalWidth || 0) >= 900 && (el.naturalHeight || 0) >= 500) urls.push(el.currentSrc || el.src);
  }
  for (const el of document.querySelectorAll('section, div, header, a, figure, li')) {
    if (el.clientWidth < 300 || el.clientHeight < 200) continue;
    const m = getComputedStyle(el).backgroundImage.match(/url\\(["']?(https?:[^"')]+)/);
    if (m) urls.push(m[1]);
  }
  const pages = [...document.querySelectorAll('a[href]')].filter(a => a.host === location.host
    && /media|press|news|galler|project|about|destination|product|أخبار|إعلام|مشاريع|منتجات/i
      .test(a.pathname + ' ' + a.textContent)).map(a => a.href.split('#')[0]);
  return [[...new Set(urls)], [...new Set(pages)].filter(u => u !== location.href)];
}"""


def company_photo_urls(domain: str | None, http: httpx.Client) -> list[str]:
    """Official photos from the company's own site, as a browser shows it: its homepage and two pages more
    (media centre, projects). Roshn has beautiful ones there, while the bot chose dark roofs from a news
    site; and many sites load theirs with a script, so the page's source has none (1 Jan 2027)."""
    if not domain:
        return []
    from playwright.sync_api import Error, sync_playwright

    shown: list[list[str]] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None, args=list(LEAN_CHROMIUM_ARGS)
            )
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route(
                    "**/*",
                    lambda r: r.abort() if r.request.resource_type in ("media", "font") else r.continue_(),
                )
                left = [_home(domain)]
                while left and len(shown) < 3:
                    page.goto(left.pop(0), wait_until="domcontentloaded", timeout=15_000)
                    page.wait_for_timeout(1500)
                    page.mouse.wheel(0, 2500)  # pictures further down load when they come into view
                    page.wait_for_timeout(1000)
                    urls, pages = page.evaluate(_FIND_PHOTOS)
                    shown.append([u for u in urls if u.startswith("http") and not _SITE_ICON.search(u)])
                    left = left or ([] if len(shown) > 1 else pages[:2])
            finally:
                browser.close()
    except Error as exc:
        log.info("snap.agent.site_photos_failed", domain=domain, error=str(exc)[:120])
    found = [u for group in zip_longest(*shown, site_photo_urls(domain, http)) for u in group if u]
    log.info("snap.agent.site_photos", domain=domain, found=len(found))
    return list(dict.fromkeys(found))


def with_poster(poster: bytes) -> bytes:
    """The official poster alone as the post's photo (Razan, 19 Dec 2026: never on top of another photo,
    where it hid a face). It is shown whole, low in the photo area, over a blurred copy of itself, so
    the top band under Snapchat's buttons stays free of readable text."""
    from newsroom.snapchat.embeds import overlay_card

    img = Image.open(io.BytesIO(poster)).convert("RGB")
    scale = max(PHOTO_W / img.width, PHOTO_H / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.Resampling.LANCZOS)
    img = img.filter(ImageFilter.GaussianBlur(40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return overlay_card(buf.getvalue(), poster)


# ── The run ─────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Prepared:
    post: OutgoingPost
    pick: SnapPick
    photo_url: str
    logo_found: bool


@dataclass
class AgentDeps:
    llm: LLMProtocol
    collectors: Sequence[Collector]
    http: httpx.Client
    library: LogoLibrary
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


def publisher(item: RawItemIn) -> str:
    if item.source_key.startswith("gnews_") and item.title and " - " in item.title:
        return item.title.rsplit(" - ", 1)[1].strip()
    return item.source_key


def is_rebrand_headline(headline: str) -> bool:
    """The fixed new-identity headline always gets the new-identity template (Google, 24 Dec 2026: the story
    was not marked as a rebrand, so the two logos went out as an ordinary picture)."""
    return "عن هويتها الجديدة" in headline or "عن هويته الجديدة" in headline


def names_a_brand(pick: SnapPick) -> bool:
    """A story about one company or a collaboration carries logos; when they are missing the team is told."""
    return bool(pick.company_name_en) or len(pick.companies) >= 2


def logo_note(pick: SnapPick, logo: bytes | None, missing: Sequence[str]) -> str:
    """What the team is told when a logo is missing (rule 26: always a logo): which one, by name."""
    from newsroom.snapchat.designer import NOTE_NO_LOGO

    if missing:
        names = " و".join(f"«{n}»" for n in missing)
        return f"ينقص المنشور شعار {names}. أرسلوه في رد هنا وسأضيفه."
    return NOTE_NO_LOGO if names_a_brand(pick) and logo is None else ""


def design_rebrand(
    designer: Designer, brief: Brief, photo_urls: Sequence[str], deps: AgentDeps, session: Session
) -> Designed:
    """The new-identity template. When the two logos can't be shown whole and clean, the story still goes out
    (missing a big rebrand is worse) with a picture of the story and a note asking the team for both logos:
    never a distorted logo (rule 31), and never the company's logo alone, which may be the old one. Without a
    picture, the name is written as in the headline: «AGFUND» typeset in Latin capitals looked like the new
    logo itself, which it was not (23 Dec 2026)."""
    from newsroom.snapchat.designer import NOTE_REBRAND, Designed
    from newsroom.snapchat.rebrand import RebrandError, rebrand_photo

    try:
        photo, _ = prepare_photo(rebrand_photo(photo_urls, deps.http, deps.llm, session))
        approved = designer.approve_rebrand(brief, photo)
    except (RebrandError, PhotoError) as exc:
        log.info("snap.agent.no_rebrand_logos", headline=brief.headline[:80], error=str(exc)[:200])
        approved = None
    if approved is not None:
        return Designed(approved, photo_urls[0] if photo_urls else "", None, "", 1)
    shown = designer.design(replace(brief, logo=None))
    photo = shown.photo
    if shown.photo_url == "name-card":
        named = re.search(r"«[^»]+»", brief.headline)
        photo = frame_photo(name_card(named.group(0) if named else brief.headline))
    return Designed(photo, shown.photo_url, None, NOTE_REBRAND, shown.attempts)


def _prepare_pick(
    session: Session,
    opts: AgentOpts,
    deps: AgentDeps,
    designer: Designer,
    system: str,
    pick: SnapPick,
    by_ref: dict[int, RawItemIn],
) -> Prepared | None:
    """One chosen story as a finished post, or None when it cannot be used."""
    from newsroom.snapchat.copydesk import house_style, sharpen
    from newsroom.snapchat.designer import Brief

    item = by_ref.get(pick.ref)
    if item is None or not item.url:
        return None
    try:
        article = decode_google_news(item.url, deps.http)
    except Exception as exc:  # noqa: BLE001
        log.info("snap.agent.unresolved", ref=pick.ref, error=str(exc)[:200])
        return None
    photo_urls: list[str] = []
    story = f"{item.title or ''}\n{item.body or ''}"
    try:
        photo_urls = tweet_photos(article, deps.http)
        if not photo_urls:
            page = deps.http.get(article, headers=BROWSER_HEADERS)
            page.raise_for_status()
            article = str(page.url)
            if is_opinion(page.text, article):
                log.info("snap.agent.opinion_skipped", ref=pick.ref, url=article[:200])
                return None
            photo_urls = page_images(page.text, article)
            story = f"{item.title or ''}\n{article_text(page.text) or item.body or ''}"
    except Exception as exc:  # noqa: BLE001
        log.info("snap.agent.page_failed", ref=pick.ref, error=str(exc)[:200])
        return None
    if author := tweet_author(article, deps.http):
        story = f"Posted on X by {author}:\n{story}"
    headline, caption = house_style(pick.headline.strip()), house_style(pick.caption.strip())
    rebrand = pick.rebrand or is_rebrand_headline(headline)
    if not rebrand:  # a rebrand's headline is fixed
        headline, caption = sharpen(deps.llm, session, system, headline, caption, story)
        rebrand = is_rebrand_headline(headline)
    brief = Brief(
        headline=headline,
        caption=caption,
        own_urls=photo_urls,
        story=story,
        company=pick.company_name_en,
        domain=pick.company_domain,
        title_work=pick.title_work,
        own_upscale=opts.max_photo_upscale,
    )
    designed: Designed | None
    if rebrand:  # Razan's rebrand template, with the source's own logos (19 Dec 2026)
        designed = design_rebrand(designer, brief, photo_urls, deps, session)
    else:
        check = LogoJudge(deps.llm, session, headline, caption, article)
        check.complete(pick)
        brief.domain = pick.company_domain
        missing: list[str] = []
        brief.logo = find_logo(pick, deps.library, deps.http, check, missing)
        if pick.title_work:
            designed = designer.design_poster(brief)
            if designed is None:  # a film/show post must show its real poster (Razan, 19 Dec 2026)
                log.info("snap.agent.no_poster", ref=pick.ref, title=pick.title_work)
                return None
        else:
            designed = designer.design(brief)
        if not designed.note:
            designed = replace(designed, note=logo_note(pick, brief.logo, missing))
    logo = designed.logo
    prepared = Prepared(
        post=OutgoingPost(
            headline=brief.headline,
            caption=brief.caption,
            photo=designed.photo,
            company_logo=logo,
            source=publisher(item),
            source_urls=[article],
            note=designed.note,
        ),
        pick=pick,
        photo_url=designed.photo_url,
        logo_found=logo is not None or designed.logo_in_photo or rebrand or designed.photo_url == "logo-card",
    )
    log.info(
        "snap.agent.ready",
        headline=pick.headline,
        logo=logo is not None,
        attempts=designed.attempts,
        needs_help=bool(designed.note),
        region=pick.region,
        kind=pick.kind,
    )
    return prepared


def prepare_posts(
    session: Session, config: Config, opts: AgentOpts, deps: AgentDeps, slot: str, today: date
) -> list[Prepared]:
    from newsroom.snapchat.designer import Designer

    count = opts.posts_per_slot.get(slot, 9)
    since = deps.now() - timedelta(hours=opts.lookback_hours)
    collected = collect_all(deps.collectors, since)
    log.info(
        "snap.agent.collected",
        items=len(collected.items),
        sources=len(collected.per_source),
        errors=len(collected.errors),
    )
    sent_urls, sent_titles, recent = recently_sent(session, today, opts.dedupe_days)
    cands = pick_candidates(collected.items, since, sent_urls, sent_titles, opts.max_candidates)
    if not cands:
        log.warning("snap.agent.no_candidates")
        return []
    system = system_prompt(config.editorial_profile, _snapchat_yaml().get("editorial") or {}, opts.examples)
    selection = deps.llm.parse(
        agent="snapchat_editor",
        system=[system],
        user=user_prompt(
            cands, round(count * opts.picks_factor), recent, slot, team_decisions(session, today)
        ),
        output_model=SnapSelection,
        session=session,
        run_id=None,
    )
    by_ref = {c.ref: c.item for c in cands}
    designer = Designer(deps.llm, session, deps.http, max_upscale=opts.max_photo_upscale)
    out: list[Prepared] = []
    for pick in selection.picks:
        if len(out) >= count:
            break
        try:
            prepared = _prepare_pick(session, opts, deps, designer, system, pick, by_ref)
        except SQLAlchemyError:  # the database, not the story: nothing after it would work
            raise
        except Exception:  # noqa: BLE001 - one story never costs the team the whole send (29 Dec 2026)
            log.exception("snap.agent.story_failed", ref=pick.ref, headline=pick.headline)
            continue
        if prepared is not None:
            out.append(prepared)
    return out


def default_deps(config: Config, opts: AgentOpts, llm: LLMProtocol, monid_api_key: str | None) -> AgentDeps:
    return AgentDeps(
        llm=llm,
        collectors=build_snap_collectors(config, opts, monid_api_key),
        http=CappedClient(timeout=25.0, follow_redirects=True, headers=BROWSER_HEADERS),
        library=LogoLibrary.load(),
    )
