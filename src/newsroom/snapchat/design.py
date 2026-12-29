"""Fill the Snapchat news templates and render them to 1080×1920 PNG.

Deterministic code, no LLM: the Content Strategist (or an editor in Slack) supplies the words and the
photo; this module lays them out in the approved template (config/snapchat.yaml) and takes a screenshot with
headless Chromium. Templates rotate in a fixed order so two posts in a row never share a layout.
"""

from __future__ import annotations

import base64
import html
import mimetypes
import os
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from string import Template
from typing import Literal

import yaml
from PIL import Image
from pydantic import BaseModel, Field

from newsroom.config import CONFIG_DIR
from newsroom.snapchat.photos import PHOTO_W, ROW_CELL_H, ROW_CELL_W, is_big_logo, logo_row_count

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
ASSETS_DIR = PACKAGE_DIR / "assets"
WIDTH, HEIGHT = 1080, 1920

MONTHS_AR = (
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
)  # fmt: skip
HINDI_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
NAME_RE = re.compile(r"«[^«»]+»")


class FontFace(BaseModel):
    family: str
    files: dict[int, str]
    latin_files: dict[int, str] = Field(default_factory=dict)


class Schedule(BaseModel):
    days: list[str] = Field(default_factory=lambda: ["sun", "mon", "tue", "wed", "thu", "fri", "sat"])
    min_posts_per_day: int = Field(default=15, ge=1)
    send_times_riyadh: list[str] = Field(default_factory=lambda: ["06:00", "18:00"])


class Editorial(BaseModel):
    """What the Snapchat newsroom covers (Razan, 17-18 Dec 2026); read by the future Snapchat agent."""

    primary_region: str = "saudi"
    secondary_regions: list[str] = Field(default_factory=lambda: ["kuwait", "bahrain", "qatar", "oman"])
    excluded_regions: list[str] = Field(default_factory=lambda: ["uae"])
    mix: list[str] = Field(default_factory=lambda: ["business_and_brand", "fun_pop_culture_and_brand"])


class SlackDelivery(BaseModel):
    channel: str = "#balaconah-snapchat"
    photo_retention_days: int = Field(default=3, ge=1)


class SnapchatSettings(BaseModel):
    fonts: dict[str, list[FontFace]]
    templates: list[str]
    schedule: Schedule = Field(default_factory=Schedule)
    editorial: Editorial = Field(default_factory=Editorial)
    slack: SlackDelivery = Field(default_factory=SlackDelivery)
    strip: str = "أخبار"


# The only strips the Balaconah design system allows.
Strip = Literal["خبر تعيين", "خبر هوية", "شراكة جديدة", "أخبار"]


class SnapPost(BaseModel):
    """The words and photo of one Snapchat news post."""

    headline: str = Field(min_length=1)
    caption: str = ""
    source: str = ""  # e.g. «وكالة بلومبرغ»; kept for the Slack credit line, not printed on the image
    published: date
    photo: Path
    company_logo: Path | None = None  # logo of the company the story is about, shown on the photo
    strip: Strip | None = (
        None  # category for the Slack caption; not printed on the image (Razan, 17 Dec 2026)
    )


@lru_cache
def load_settings(path: Path = CONFIG_DIR / "snapchat.yaml") -> SnapchatSettings:
    return SnapchatSettings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def next_template(templates: list[str], last_used: str | None) -> str:
    """Rotate through the configured templates, continuing from the last one used."""
    if last_used not in templates:
        return templates[0]
    return templates[(templates.index(last_used) + 1) % len(templates)]


def format_date_ar(d: date) -> str:
    """Design-system date: Western numerals, month as a word, «م» suffix (17 ديسمبر 2026م)."""
    return f"{d.day} {MONTHS_AR[d.month - 1]} {d.year}م"


def clean_text(text: str) -> str:
    """Western numerals only (the design system never mixes in ٠–٩), single spaces."""
    return " ".join(text.translate(HINDI_DIGITS).split())


# Numbers with a percent sign or currency, e.g. 93% or 535.6, kept left-to-right so 93% never shows as %93.
PERCENT_RE = re.compile(r"\d[\d.,]*\s?%")


# Runs of Latin words (brand names kept in English, e.g. «Ashi Studio», «Avengers: Doomsday») are isolated
# left-to-right so their word order and punctuation never flip inside the Arabic line. Tags are skipped.
MAX_UNBROKEN_LATIN = 24
MAX_UNBROKEN_CAPTION = 32  # smaller type: «Spider-Man: Brand New Day» split over two lines (23 Dec 2026)
_ENTITY = r"&[a-z]+;|&#\d+;"
_LATIN = "A-Za-zÀ-ÖØ-öø-ɏ"  # with accents: «Clément Rogé» was split in two (29 Dec 2026)
_LATIN_TOKEN = rf"(?:[{_LATIN}0-9'’.:/\\-]|{_ENTITY})"
LATIN_RUN_RE = re.compile(
    rf"(<[^>]*>|{_ENTITY})"
    rf"|((?:(?<=«)[0-9]+ )?[{_LATIN}]{_LATIN_TOKEN}*(?: (?:&amp; )?[{_LATIN}0-9]{_LATIN_TOKEN}*)*)"
)


def _ltr_latin(escaped: str, unbroken: int) -> str:
    def sub(m: re.Match[str]) -> str:
        if m.group(1):
            return m.group(1)
        run = m.group(2)
        core = run.rstrip(".:,'’-")
        # A short name never breaks across lines: «Claude for Ads» and «GPT-Ada» split mid-name and their
        # «» landed on the wrong lines (21 Dec 2026). Long runs may still wrap so they can't overflow.
        keep = ' style="white-space:nowrap"' if len(core) <= unbroken else ""
        return f'<bdi dir="ltr"{keep}>{core}</bdi>{run[len(core) :]}'

    return LATIN_RUN_RE.sub(sub, escaped)


def ltr_numbers(escaped: str, unbroken: int = MAX_UNBROKEN_LATIN) -> str:
    escaped = PERCENT_RE.sub(lambda m: f'<bdi dir="ltr">{m.group(0)}</bdi>', escaped)
    return _ltr_latin(escaped, unbroken)


def headline_html(text: str) -> str:
    return ltr_numbers(html.escape(clean_text(text), quote=False))


def caption_html(text: str) -> str:
    """Escape the caption and set every «name» in semibold, as the news templates do."""
    escaped = html.escape(clean_text(text), quote=False)
    return ltr_numbers(NAME_RE.sub(lambda m: f"<b>{m.group(0)}</b>", escaped), MAX_UNBROKEN_CAPTION)


def data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _font_dirs() -> list[Path]:
    extra = os.environ.get("SNAPCHAT_FONTS_DIR")
    return ([Path(extra)] if extra else []) + [ASSETS_DIR / "fonts"]


def _find(name: str) -> Path | None:
    return next((d / name for d in _font_dirs() if (d / name).is_file()), None)


@dataclass(frozen=True)
class ResolvedFont:
    family: str
    css: str


def resolve_font(role: str, faces: list[FontFace]) -> ResolvedFont:
    """The first face whose files are all present, as @font-face rules with embedded data."""
    for face in faces:
        paths = {w: _find(f) for w, f in face.files.items()}
        latin = {w: _find(f) for w, f in face.latin_files.items()}
        if all(paths.values()) and all(latin.values()):
            alias = f"snap-{role}"
            rules = [
                f"@font-face{{font-family:'{alias}';font-weight:{w};src:url('{data_uri(p)}')}}"
                for w, p in paths.items()
                if p
            ] + [
                f"@font-face{{font-family:'{alias}';font-weight:{w};unicode-range:U+0000-00FF;"
                f"src:url('{data_uri(p)}')}}"
                for w, p in latin.items()
                if p
            ]
            return ResolvedFont(family=face.family, css="\n".join(rules))
    raise FileNotFoundError(f"No font files found for the {role!r} role; check config/snapchat.yaml")


def _is_square(logo: Path) -> bool:
    """A crest or symbol about as high as it is wide: it gets less margin, so that it is not tiny."""
    try:
        with Image.open(logo) as img:
            return img.width < 1.4 * img.height
    except OSError:
        return False


def build_html(post: SnapPost, template: str, settings: SnapchatSettings | None = None) -> str:
    settings = settings or load_settings()
    if template not in settings.templates:
        raise ValueError(f"Unknown template {template!r}; expected one of {settings.templates}")
    display = resolve_font("display", settings.fonts["display"])
    text = resolve_font("text", settings.fonts["text"])
    logo = "balaconah-logo-blue.png"  # blue logo on the beige template
    co_logo = ""
    if post.company_logo:
        n = logo_row_count(post.company_logo.read_bytes())
        big = is_big_logo(post.company_logo.read_bytes())
        if n > 1:  # a bigger row stays inside the picture: two or three logos can grow, four already fill it
            k = min(1.35, PHOTO_W / (n * ROW_CELL_W)) if big else 1.0
            size = f"width:{round(n * ROW_CELL_W * k)}px;height:{round(ROW_CELL_H * k)}px"
            attrs = f'class="co-logo row" style="{size}"'
        else:
            square = _is_square(post.company_logo)
            attrs = f'class="co-logo{" big" if big else ""}{" square" if square else ""}"'
        co_logo = f'<div {attrs}><img src="{data_uri(post.company_logo)}" alt=""></div>'

    page = Template((TEMPLATES_DIR / "page.html").read_text(encoding="utf-8"))
    return page.substitute(
        font_faces=display.css + "\n" + text.css,
        font_display="'snap-display', sans-serif",
        font_text="'snap-text', sans-serif",
        base_css=(TEMPLATES_DIR / "base.css").read_text(encoding="utf-8"),
        template_css=(TEMPLATES_DIR / f"{template}.css").read_text(encoding="utf-8"),
        photo=data_uri(post.photo),
        company_logo=co_logo,
        headline=headline_html(post.headline),
        caption=caption_html(post.caption),
        logo=data_uri(ASSETS_DIR / "logos" / logo),
    )


# Keeps one post's render well inside a 512 MB Render instance (the full launch set ran out of memory).
LEAN_CHROMIUM_ARGS = (
    "--single-process",
    "--no-zygote",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-extensions",
    "--disable-background-networking",
    "--js-flags=--max-old-space-size=128",
)


def render_png(page_html: str, out: Path) -> Path:
    """Screenshot the page at exactly 1080×1920 with headless Chromium."""
    from playwright.sync_api import sync_playwright  # heavy import; only when rendering

    executable = os.environ.get("CHROMIUM_EXECUTABLE") or None
    out.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=executable, args=list(LEAN_CHROMIUM_ARGS))
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
            page.set_content(page_html, wait_until="load")
            page.evaluate("document.fonts.ready")
            page.screenshot(path=str(out), full_page=False)
        finally:
            browser.close()
    return out


def render_post(post: SnapPost, template: str, out: Path) -> Path:
    return render_png(build_html(post, template), out)
