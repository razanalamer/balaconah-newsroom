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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from html import unescape
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import httpx
import structlog
import yaml
from PIL import Image, ImageChops, ImageFilter, ImageStat
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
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
    logo_row,
    prepare_logo,
    prepare_photo,
    top_band,
    visible_photo,
)
from newsroom.snapchat.slack import OutgoingPost

log = structlog.get_logger()

PACKAGE_DIR = Path(__file__).resolve().parent
LOGO_DIR = PACKAGE_DIR / "assets" / "logos"
SNAPCHAT_YAML = CONFIG_DIR / "snapchat.yaml"
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,image/avif,image/webp,image/*,*/*;q=0.8",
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
    name_en: str = Field(description="Usual Latin-script name, as on its English Wikipedia page.")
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
    single_company: bool = Field(description="True when the story is about one company or brand.")
    company_name_en: str | None = Field(
        default=None, description="That company's usual Latin-script name (for its logo), or null."
    )
    company_domain: str | None = Field(
        default=None, description="That company's own website domain, e.g. kfc.com.sa, or null if unsure."
    )

    companies: list[CompanyRef] = Field(
        default_factory=list,
        description="When the story is about 2-4 named companies, brands or clubs (e.g. the clubs in a "
        "tournament, two brands in a collab): each of them, in the order the copy names them. Else empty.",
    )
    title_work: str | None = Field(
        default=None,
        description="When the story is about a film, series, play, show, album or game: its title as on "
        "its poster (any language). Its official poster then goes on the post. Else null.",
    )
    rebrand: bool = Field(
        default=False,
        description="True when the story is a brand/organisation unveiling a new visual identity or logo. "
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


class PhotoCheck(BaseModel):
    has_text: bool = Field(
        description="True if ANY text is visible in the top strip (image 1): words, letters, numbers, a "
        "logo wordmark, a caption, a sign, a screenshot or a watermark, in any language and of any size."
    )
    unnamed_person: bool = Field(
        description="True if the full photo (image 2) is mainly a portrait or close-up of one or a few "
        "people and the headline/caption does not name every one of those people. False for crowds, "
        "people in the background, products, places, logos, or when the copy names who is shown."
    )
    text_overlay: bool = Field(
        default=False,
        description="True if the full photo (image 2) has text ADDED on top of it anywhere: a headline, "
        "caption, banner, name tag, watermark, cut-off words from a video thumbnail or another outlet's "
        "branding. False for text that is naturally part of the scene (a logo on a product or a shirt).",
    )
    matches_wish: bool = Field(
        default=True,
        description="When the team asked for a particular photo (WISH below): True only if image 2 clearly "
        "shows it (e.g. the named person's face, not a logo or a crowd). True when there is no WISH.",
    )
    text_cut_off: bool = Field(
        default=False,
        description="True if any writing, logo, emblem, crest or sign in image 2 (a headline, slogan, "
        "shop or club sign, poster title, logo wordmark, caption, screenshot) is cut off by the picture's "
        "edge or partly hidden, so readers cannot see it whole. False when every piece of writing and "
        "every logo is fully visible, or there is none.",
    )
    about_story: bool = Field(
        default=True,
        description="True if image 2 is RELATED to the story: its company, brand, product, campaign, event, "
        "place or person, or the story's topic in general (Razan, 21 Dec 2026: any picture related to the "
        "subject is fine). False only for an unrelated picture or another brand's own ad or logo.",
    )
    immodest: bool = Field(default=False, description=IMMODEST_HELP)
    poor_quality: bool = Field(
        default=False,
        description="True if image 2 is not a picture Balaconah would be proud of: blurry, pixelated, "
        "visibly upscaled, heavily compressed, dull or amateurish, a screenshot of a web page, or mostly "
        "empty. False for a sharp, well-composed, attractive picture.",
    )
    other_brand: bool = Field(
        default=False,
        description="True if image 2 is dominated by the logo, product or ad of a brand the headline/caption "
        "does NOT name (e.g. a big Apple logo on a story about AppLovin and Criteo; a rival's phone beside "
        "the phone the story is about). False when every brand that stands out is named in the copy.",
    )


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
- headline: 8-10 words, about two lines, at most ~60 characters. Name the company or person. Names in «».
  Put «شركة» before a company name when the name alone reads as a common Arabic word (e.g. شركة «منزل»).
- caption: ONE sentence, 1-2 lines (~110 characters max), adding the key detail (number, date, place, who).
  Don't end a caption with a number followed by a period.
- Restate only what the source says. Never invent numbers, dates or quotes. No source or date in the copy.
- Write in Arabic, but keep well-known brand, company and IP names in ENGLISH when they are better known
  that way (e.g. «Dune», «Ashi Studio», «TBWA», «Avengers: Doomsday», «Squarespace»). Never transliterate
  them. Use the Arabic name only when the brand itself uses it in Saudi Arabia
  (e.g. «الهلال», «طيران الرياض»).
  Keep each English name inside «» and the rest of the line Arabic.

LOGOS AND POSTERS (Razan, 19 Dec 2026)
- A story about several companies, brands or clubs shows all their logos in a row: list them in companies.
- A story about a film, series, play, show, album or game shows its official poster: set title_work.
- A new identity / new logo story is a rebrand: set rebrand. Its headline is ALWAYS exactly
  «اسم الجهة» تكشف عن هويتها الجديدة (use يكشف for a masculine name, e.g. «المركز …» يكشف عن هويته الجديدة).

OUTPUT: a ranked list of picks, best first, each with the candidate's ref."""


def user_prompt(
    cands: Sequence[Candidate], count: int, recent: Sequence[str], slot: str, decisions: str = ""
) -> str:
    lines = []
    for c in cands:
        it = c.item
        when = it.published_at.strftime("%d %b %H:%M") if it.published_at else "?"
        body = (it.body or "")[:220].replace("\n", " ")
        lines.append(f"[{c.ref}] ({it.source_key}, {when}) {it.title} | {body}")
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
        full = urljoin(base, u.strip())
        if full.startswith("http") and full not in out and not _SITE_ICON.search(full):
            out.append(full)
    return out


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


def bigger_variants(url: str) -> list[str]:
    """The same image at a bigger size, where the CDN's URL pattern allows it; the original last."""
    out: list[str] = []
    path = urlparse(url).path
    if _WP_SIZE.search(path):
        out.append(url.replace(path, _WP_SIZE.sub("", path)))
    if "pbs.twimg.com/media" in url:
        out.append(re.sub(r"([?&])name=\w+", r"\1name=orig", url) if "name=" in url else url + "?name=orig")
    cleaned = re.sub(r"([?&])(w|width|h|height|resize|fit|quality|q)=[^&]*", r"\1", url).rstrip("?&")
    if cleaned != url:
        out.append(cleaned)
    out.append(url)
    return list(dict.fromkeys(out))


PHOTO_CHECK_PROMPT = (
    f"Image 1 is the top {SNAP_SAFE_TOP}px (plus a small margin) of a Snapchat news story's photo. "
    "Snapchat's own buttons cover it, so no text may appear there. Image 2 is the photo exactly as readers "
    "will see it (already cropped to the post's frame).\n"
    "The post's headline: {headline}\nThe post's caption: {caption}\n"
    "Answer: is any text visible in image 1? And is image 2 mainly a photo of a person (or a few people) "
    "whom the headline/caption does not name? Readers must always know who is in the photo; a "
    "columnist's or author's byline picture on a story that is not about them counts as unnamed. "
    "Also: is any text added on top of image 2 (banners, captions, watermarks, cut-off thumbnail words)? "
    "And is any writing, logo, emblem or sign in image 2 cut off by its edges or partly hidden? Balaconah "
    "never publishes a picture whose words or logos are not whole (Razan, 21 and 22 Dec 2026).\n"
    "And is image 2 poor (blurry, pixelated, upscaled, dull, amateurish, mostly empty)? Balaconah wants "
    "attractive, high-quality pictures (Razan, 22 Dec 2026).\n"
    "And is image 2 unsuitable for a conservative Saudi audience (revealing clothing, intimacy, alcohol, "
    "nightclubs, gambling)? Balaconah's readers are Saudi; such a picture is never published.\n"
    "And is image 2 dominated by another brand's logo, product or ad, one the copy does not name? Readers "
    "would take that brand for the story's subject (22 Dec 2026: an Apple ad on an AppLovin story, a "
    "Xiaomi phone on a HONOR story)."
)


def photo_rejected(
    llm: LLMProtocol,
    session: Session,
    photo: bytes,
    *,
    headline: str,
    caption: str,
    no_text_anywhere: bool = False,
    wish: str = "",
    story_only: bool = False,
    own_photo: bool = False,
) -> bool:
    """Ask Claude whether a photo breaks a post rule: text under Snapchat's top buttons (Razan, 19 Dec
    2026), or a person whom the copy does not name (always name people). With ``no_text_anywhere`` (the
    team asked for a picture without writing on it, 20 Dec 2026) any text added over the photo fails too.
    With ``story_only`` (photos found by searching) a picture unrelated to the story or its topic fails;
    any related picture passes (Razan, 21 Dec 2026: «عادي يحط أي صورة مرتبطة بالموضوع»). A picture unfit
    for a conservative Saudi audience always fails (Razan, 21 Dec 2026; ADR A39).
    With ``own_photo`` (the suggested tweet's own picture) people in it are not a reason to refuse: it is
    the story's official image (Razan, 21 Dec 2026, on the refused Super Cup poster)."""

    def b64(data: bytes) -> str:
        return base64.standard_b64encode(data).decode()

    try:
        check = llm.parse(
            agent="snapchat_photo_check",
            system=[
                "You check news photos for a Snapchat publisher. Answer only about the images you are given."
            ],
            user=[
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/jpeg", "data": b64(top_band(photo))},
                },
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": b64(visible_photo(photo)),
                    },
                },
                {
                    "type": "text",
                    "text": PHOTO_CHECK_PROMPT.format(headline=headline, caption=caption)
                    + (f"\nWISH (what the team asked this photo to show): {wish}" if wish else "")
                    + (
                        "\nThis photo comes from a web search: is it related to this story or its topic?"
                        if story_only
                        else ""
                    ),
                },
            ],
            output_model=PhotoCheck,
            session=session,
            run_id=None,
        )
    except LLMError as exc:  # unchecked photos are not published: treat as failing the check
        log.warning("snap.agent.photo_check_failed", error=str(exc)[:200])
        return True
    if check.has_text:
        log.info("snap.agent.text_on_top")
    if check.unnamed_person:
        log.info("snap.agent.unnamed_person", headline=headline[:80])
    if no_text_anywhere and check.text_overlay:
        log.info("snap.agent.text_overlay")
    if wish and not check.matches_wish:
        log.info("snap.agent.not_the_wished_photo", wish=wish[:80])
    if story_only and not check.about_story:
        log.info("snap.agent.unrelated_photo", headline=headline[:80])
    if check.text_cut_off:
        log.info("snap.agent.text_cut_off", headline=headline[:80])
    if check.immodest:
        log.info("snap.agent.immodest_photo", headline=headline[:80])
    if check.other_brand:
        log.info("snap.agent.other_brand_photo", headline=headline[:80])
    if check.poor_quality:
        log.info("snap.agent.poor_quality_photo", headline=headline[:80])
    return (
        check.has_text
        or check.immodest
        or check.other_brand
        or check.poor_quality
        or check.text_cut_off
        or (check.unnamed_person and not own_photo)
        or (no_text_anywhere and check.text_overlay)
        or (story_only and not check.about_story)
        or bool(wish and not check.matches_wish)
    )


def best_photo(
    urls: Sequence[str],
    http: httpx.Client,
    max_upscale: float,
    reject: Callable[[bytes], bool] | None = None,
) -> tuple[bytes, str] | None:
    """The first candidate (in order, bigger variants first) that passes the photo checks.

    ``reject`` (see ``photo_rejected``) turns down a photo with text under Snapchat's top buttons or an
    unnamed person; the next candidate photo is tried instead (Razan, 19 Dec 2026).
    """
    for u in urls[:12]:
        for v in bigger_variants(u):
            try:
                resp = http.get(v, headers=BROWSER_HEADERS)
                if resp.status_code != 200 or not resp.headers.get("content-type", "").startswith("image"):
                    continue
                photo, _ = prepare_photo(resp.content, max_upscale=max_upscale)
            except (httpx.HTTPError, PhotoError):
                continue
            if reject is not None and reject(photo):
                log.info("snap.agent.photo_rejected", url=v[:200])
                break  # same picture in another size would fail too; try the next one
            return photo, v
    return None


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
        for k in (domain, _registrable(domain), name):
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


def site_logo_urls(html: str, base: str) -> list[str]:
    """Logo candidates on a company homepage: JSON-LD logo, header <img> named logo, SVG favicon."""
    out: list[str] = []
    out += re.findall(r'"logo"\s*:\s*"(https?://[^"]+)"', html)
    out += re.findall(r'"logo"\s*:\s*\{[^{}]*"url"\s*:\s*"(https?://[^"]+)"', html)
    for tag in _IMG.findall(html)[:80]:
        a = _attrs(tag)
        blob = " ".join(a.get(k, "") for k in ("class", "id", "alt", "src")).lower()
        src = a.get("src") or a.get("data-src") or ""
        if "logo" in blob and src and not src.startswith("data:"):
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
        if "svg" in content_type or url.lower().split("?")[0].endswith(".svg"):
            # Many brand sites only have an SVG logo (Razan, 21 Dec 2026: the bot missed Sami Electronics'
            # logo). Suggestions, edits and the story run all work in a child process, one at a time, so
            # rasterising with the lean Chromium fits in Render's 512 MB.
            data = svg_to_png(data)
        logo = prepare_logo(data)
    except Exception:  # noqa: BLE001 - any bad candidate is just skipped
        return None
    from PIL import Image

    img = Image.open(io.BytesIO(logo)).convert("RGBA")
    white = Image.new("RGBA", img.size, (255, 255, 255, 255))
    gray = Image.alpha_composite(white, img).convert("L")
    darkest = gray.getextrema()[0]
    if (
        isinstance(darkest, int | float) and darkest > 225
    ):  # a white logo for dark headers would vanish in the white box
        return None
    return logo


_INFOBOX_LOGO = re.compile(
    r"\|\s*logo\s*=\s*(?:\[\[)?(?:File:|Image:)?\s*([^|\]\n{}]+?\.(?:svg|png|jpe?g|gif))", re.I
)
_INFOBOX_IMAGE = re.compile(
    r"\|\s*(?:image|crest)\s*=\s*(?:\[\[)?(?:File:|Image:)?\s*([^|\]\n{}]+?\.(?:svg|png|jpe?g|gif))", re.I
)
_CREST_NAME = re.compile(r"logo|crest|badge|emblem|شعار", re.I)
WIKI_HEADERS = {"User-Agent": "BalaconahNewsroom/1.0 (automated newsroom; logo lookup)"}


def infobox_logo_file(wikitext: str) -> str | None:
    """The file named in a Wikipedia infobox's ``logo =`` field, e.g. "McDonald's Golden Arches.svg"."""
    m = _INFOBOX_LOGO.search(wikitext)
    if m:
        return m.group(1).strip()
    # Sports clubs keep their crest in ``image =`` (e.g. "Nassr FC Logo.svg"); take it only when named so.
    m = _INFOBOX_IMAGE.search(wikitext)
    return m.group(1).strip() if m and _CREST_NAME.search(m.group(1)) else None


def wikipedia_logo(name: str, http: httpx.Client) -> bytes | None:
    """The company's logo from its English Wikipedia infobox, rendered to PNG by Wikimedia (800px wide).

    Most company sites block bots or hide the logo in CSS; Wikipedia's infobox is a steadier source.
    """
    for title in (name, f"{name} (company)", f"{name} (brand)"):
        try:
            resp = http.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "parse",
                    "page": title,
                    "prop": "wikitext",
                    "section": 0,
                    "format": "json",
                    "redirects": 1,
                },  # fmt: skip
                headers=WIKI_HEADERS,
            )
            if resp.status_code != 200:
                continue
            text = resp.json().get("parse", {}).get("wikitext", {}).get("*", "")
            file = infobox_logo_file(text)
            if not file:
                continue
            img = http.get(
                f"https://en.wikipedia.org/wiki/Special:FilePath/{quote(file.replace(' ', '_'))}",
                params={"width": 800},
                headers=WIKI_HEADERS,
                follow_redirects=True,
            )
            if img.status_code == 200 and (
                logo := usable_logo(img.content, img.headers.get("content-type", ""), str(img.url))
            ):
                return logo
        except (httpx.HTTPError, ValueError):
            continue
    return None


def logo_for(name: str | None, domain: str | None, library: LogoLibrary, http: httpx.Client) -> bytes | None:
    """One company's logo, searched hard (Razan, 21 Dec 2026: "it failed to find the logo of Sami
    Electronics although it was very easy to find"): the shipped library, the company's own website
    (SVG logos included), its Wikipedia infobox (also via a Wikipedia search when the name is not the
    page title), then Wikimedia Commons."""
    if (known := library.find(name, domain)) is not None:
        return known
    if domain and (site := site_logo(domain, http)) is not None:
        return site
    if name and (wiki := wikipedia_logo(name, http)) is not None:
        return wiki
    if name:
        for title in wikipedia_titles(name, http):
            if title.lower() != name.lower() and (wiki := wikipedia_logo(title, http)) is not None:
                return wiki
        if (commons := commons_logo(name, http)) is not None:
            return commons
    log.info("snap.agent.no_logo", name=name, domain=domain)
    return None


def site_logo(domain: str, http: httpx.Client) -> bytes | None:
    home = f"https://{domain.removeprefix('https://').removeprefix('http://').strip('/')}"
    try:
        page = http.get(home, headers=BROWSER_HEADERS)
        page.raise_for_status()
    except httpx.HTTPError:
        return None
    for u in site_logo_urls(page.text, str(page.url))[:8]:
        try:
            resp = http.get(u, headers=BROWSER_HEADERS)
            if resp.status_code == 200 and (
                logo := usable_logo(resp.content, resp.headers.get("content-type", ""), u)
            ):
                return logo
        except httpx.HTTPError:
            continue
    return None


def wikipedia_titles(name: str, http: httpx.Client) -> list[str]:
    """English Wikipedia page titles that a search for the company name finds."""
    try:
        resp = http.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": name, "srlimit": 3, "format": "json"},
            headers=WIKI_HEADERS,
        )
        hits = resp.json().get("query", {}).get("search", []) if resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return []
    return [str(h.get("title")) for h in hits if h.get("title")]


def commons_logo(name: str, http: httpx.Client) -> bytes | None:
    """A file named like "<company> logo" on Wikimedia Commons, rendered to PNG by Wikimedia."""
    try:
        resp = http.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": f"{name} logo",
                "srnamespace": 6,
                "srlimit": 5,
                "format": "json",
            },
            headers=WIKI_HEADERS,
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
            img = http.get(
                f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(title.removeprefix('File:'))}",
                params={"width": 800},
                headers=WIKI_HEADERS,
                follow_redirects=True,
            )
            if img.status_code == 200 and (
                logo := usable_logo(img.content, img.headers.get("content-type", ""), str(img.url))
            ):
                return logo
        except httpx.HTTPError:
            continue
    return None


class LogoCheck(BaseModel):
    is_the_logo: bool = Field(
        description="True only when the image is the logo (wordmark or symbol) of the named company itself: "
        "not another brand's logo, a product, a screenshot, a banner or a photo."
    )


def logo_is(llm: LLMProtocol, session: Session, logo: bytes, name: str) -> bool:
    """Ask Claude whether a found logo really is that company's (21 Dec 2026: the SADAFCO post showed
    a Mövenpick logo and a screenshot thumbnail found on the companies' websites)."""
    try:
        png = io.BytesIO()
        Image.open(io.BytesIO(logo)).convert("RGBA").save(png, "PNG")
        data = base64.standard_b64encode(png.getvalue()).decode()
        check = llm.parse(
            agent="snapchat_photo_check",
            system=["You check brand logos for a news publisher. Answer only about the image you are given."],
            user=[
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
                {"type": "text", "text": f"Is this image the logo of «{name}»?"},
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


def find_logo(
    pick: SnapPick,
    library: LogoLibrary,
    http: httpx.Client,
    is_logo: Callable[[bytes, str], bool] | None = None,
) -> bytes | None:
    """The single company's logo, or a row of every company's logo for a story about 2-4 of them
    (Razan, 19 Dec 2026). A row is only used when every logo was found: a row with a gap looks wrong.
    With ``is_logo``, every logo not from the shipped library is checked to be that company's."""

    def one(name: str | None, domain: str | None) -> bytes | None:
        if library.find(name, domain) is not None:  # the shipped library is checked by hand
            return library.find(name, domain)
        logo = logo_for(name, domain, library, http)
        if logo is not None and is_logo is not None and not is_logo(logo, name or domain or ""):
            return None
        return logo

    if len(pick.companies) >= 2:
        logos = [one(c.name_en, c.domain) for c in pick.companies[:4]]
        found = [lg for lg in logos if lg is not None]
        if len(found) == len(logos):
            try:
                return logo_row([prepare_logo(lg) for lg in found])
            except PhotoError:
                return None
        log.info("snap.agent.logo_row_incomplete", found=len(found), wanted=len(logos))
        return None
    if not pick.single_company:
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
            img = img.crop(
                (
                    max(0, box[0] - pad),
                    max(0, box[1] - pad),
                    min(img.width, box[2] + pad),
                    min(img.height, box[3] + pad),
                )
            )
            img.putalpha(_feathered(img.size, pad))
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


def last_resort_photo(
    *,
    name: str | None,
    domain: str | None,
    headline: str,
    http: httpx.Client,
    reject: Callable[..., bool],
    logo: bytes | None,
    max_upscale: float,
    skip: Sequence[str] = (),
) -> tuple[bytes, str, bool]:
    """A picture for a story whose own photos all failed. Returns (photo, source, logo_is_the_photo).
    Never fails: topic photos and the company's site first, then its logo on a card, then its name."""
    from newsroom.snapchat.suggest import more_photo_urls

    quoted = _QUOTED.findall(headline)
    topic = name or (quoted[0] if quoted else "") or headline
    urls = [u for u in more_photo_urls(topic, http, skip) + site_photo_urls(domain, http) if u not in skip]
    got = best_photo(urls, http, max_upscale, reject=partial(reject, story_only=True))
    if got is not None:
        log.info("snap.agent.topic_photo", topic=topic[:80], url=got[1][:200])
        return got[0], got[1], False
    if logo is not None:
        try:
            log.info("snap.agent.logo_card", topic=topic[:80])
            return logo_card(logo), "logo-card", True
        except OSError as exc:
            log.info("snap.agent.logo_card_failed", error=str(exc)[:200])
    log.info("snap.agent.name_card", topic=topic[:80])
    return name_card(topic), "name-card", False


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


def lowered_photo(
    urls: Sequence[str], http: httpx.Client, reject: Callable[[bytes], bool] | None = None
) -> tuple[bytes, str] | None:
    """The link's own picture shown whole, low, over a blur of itself, for when it was turned down only
    because of text in the top band. The story's own photos beat any searched picture (Razan, 20 Dec
    2026: «صار يحط صور مالها علاقة مع اننا حاطين له الخبر بصور»)."""
    for u in urls[:8]:
        for v in bigger_variants(u):
            try:
                resp = http.get(v, headers=BROWSER_HEADERS)
                if resp.status_code != 200 or not resp.headers.get("content-type", "").startswith("image"):
                    continue
                img = Image.open(io.BytesIO(resp.content))
                if min(img.size) < 400:
                    continue
                photo = with_poster(resp.content)
            except (httpx.HTTPError, OSError):
                continue
            if reject is not None and reject(photo):
                break
            return photo, v
    return None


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


def prepare_posts(
    session: Session, config: Config, opts: AgentOpts, deps: AgentDeps, slot: str, today: date
) -> list[Prepared]:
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
    snap_editorial = _snapchat_yaml().get("editorial") or {}
    selection = deps.llm.parse(
        agent="snapchat_editor",
        system=[system_prompt(config.editorial_profile, snap_editorial, opts.examples)],
        user=user_prompt(
            cands, round(count * opts.picks_factor), recent, slot, team_decisions(session, today)
        ),
        output_model=SnapSelection,
        session=session,
        run_id=None,
    )
    by_ref = {c.ref: c.item for c in cands}
    out: list[Prepared] = []
    for pick in selection.picks:
        if len(out) >= count:
            break
        item = by_ref.get(pick.ref)
        if item is None or not item.url:
            continue
        try:
            article = decode_google_news(item.url, deps.http)
        except Exception as exc:  # noqa: BLE001
            log.info("snap.agent.unresolved", ref=pick.ref, error=str(exc)[:200])
            continue
        photo_urls: list[str] = []
        try:
            photo_urls = tweet_photos(article, deps.http)
            if not photo_urls:
                page = deps.http.get(article, headers=BROWSER_HEADERS)
                page.raise_for_status()
                article = str(page.url)
                if is_opinion(page.text, article):
                    log.info("snap.agent.opinion_skipped", ref=pick.ref, url=article[:200])
                    continue
                photo_urls = page_images(page.text, article)
        except Exception as exc:  # noqa: BLE001
            log.info("snap.agent.page_failed", ref=pick.ref, error=str(exc)[:200])
            continue
        searched: list[str] | None = None

        def more_photos(
            pick: SnapPick = pick, item: RawItemIn = item, skip: list[str] = photo_urls
        ) -> list[str]:
            """Photos from other articles about the same story (Bing News), searched once and only when
            the link's own photos fail: a story is not dropped for its first photo (Razan, 21 Dec 2026:
            5 posts at 18:00 against a 15-a-day minimum)."""
            nonlocal searched
            if searched is None:
                from newsroom.snapchat.suggest import more_photo_urls

                searched = more_photo_urls(pick.title_work or item.title or pick.headline, deps.http, skip)
            return searched

        poster: tuple[bytes, str] | None = None
        if pick.title_work:
            poster = find_poster(photo_urls, pick.title_work, deps.http, deps.llm, session)
            if poster is None:
                poster = find_poster(more_photos(), pick.title_work, deps.http, deps.llm, session)
            if poster is None:  # a film/show post must show its real poster (Razan, 19 Dec 2026)
                log.info("snap.agent.no_poster", ref=pick.ref, title=pick.title_work)
                continue
        if pick.rebrand:  # Razan's rebrand template, with the source's own logos (19 Dec 2026)
            from newsroom.snapchat.rebrand import RebrandError, rebrand_photo

            try:
                rebrand = rebrand_photo(photo_urls, deps.http, deps.llm, session)
                photo, _ = prepare_photo(rebrand)
            except (RebrandError, PhotoError) as exc:
                log.info("snap.agent.no_rebrand_logos", ref=pick.ref, error=str(exc)[:200])
                continue
            out.append(
                Prepared(
                    post=OutgoingPost(
                        headline=pick.headline.strip(),
                        caption=pick.caption.strip(),
                        photo=photo,
                        company_logo=None,  # the logos are the photo
                        source=publisher(item),
                        source_urls=[article],
                    ),
                    pick=pick,
                    photo_url=photo_urls[0] if photo_urls else "",
                    logo_found=True,
                )
            )
            continue
        got = (
            None
            if poster
            else best_photo(
                photo_urls,
                deps.http,
                opts.max_photo_upscale,
                reject=partial(
                    photo_rejected, deps.llm, session, headline=pick.headline, caption=pick.caption
                ),
            )
        )
        if poster is None and got is None:  # the link's own photo, moved below the top band
            reject = partial(photo_rejected, deps.llm, session, headline=pick.headline, caption=pick.caption)
            got = lowered_photo(photo_urls, deps.http, reject=reject)
            if got is None:  # then photos of the same story from other articles
                got = best_photo(
                    more_photos(), deps.http, opts.max_photo_upscale, reject=partial(reject, story_only=True)
                )
            if got is not None:
                log.info("snap.agent.fallback_photo", ref=pick.ref, url=got[1][:200])
        logo = find_logo(pick, deps.library, deps.http, partial(logo_is, deps.llm, session))
        if poster is not None:
            photo, photo_url = with_poster(poster[0]), poster[1]
        elif got is None:  # never drop a story for its photo (Razan, 21 Dec 2026; ADR A39)
            photo, photo_url, logo_in_photo = last_resort_photo(
                name=pick.company_name_en or pick.title_work,
                domain=pick.company_domain,
                headline=pick.headline,
                http=deps.http,
                reject=partial(
                    photo_rejected, deps.llm, session, headline=pick.headline, caption=pick.caption
                ),
                logo=logo if pick.single_company else None,
                max_upscale=opts.max_photo_upscale,
                skip=photo_urls,
            )
            if logo_in_photo:
                logo = None  # the logo is the picture; no second copy in the corner box
        else:
            photo, photo_url = got
        out.append(
            Prepared(
                post=OutgoingPost(
                    headline=pick.headline.strip(),
                    caption=pick.caption.strip(),
                    photo=photo,
                    company_logo=logo,
                    source=publisher(item),
                    source_urls=[article],
                ),
                pick=pick,
                photo_url=photo_url,
                logo_found=logo is not None,
            )
        )
        log.info(
            "snap.agent.ready",
            n=len(out),
            headline=pick.headline,
            logo=logo is not None,
            region=pick.region,
            kind=pick.kind,
        )
    return out


def default_deps(config: Config, opts: AgentOpts, llm: LLMProtocol, monid_api_key: str | None) -> AgentDeps:
    return AgentDeps(
        llm=llm,
        collectors=build_snap_collectors(config, opts, monid_api_key),
        http=CappedClient(timeout=25.0, follow_redirects=True, headers=BROWSER_HEADERS),
        library=LogoLibrary.load(),
    )
