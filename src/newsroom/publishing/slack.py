"""Slack publisher: Block Kit rendering, posting, thread details, ops alerts.

Rendering is pure (``render_briefing``) so it can be unit-tested. Posting needs
``SLACK_BOT_TOKEN``; without a token the briefing is written to a local file instead, which is
how ``--dry-run`` works on a laptop.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import structlog
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from newsroom.agents.reporter import NearMiss
from newsroom.schemas import Briefing, BriefingStory

log = structlog.get_logger()

MAX_SECTION_CHARS = 2900  # Slack limit is 3000 per section text


@dataclass
class SourceLink:
    title: str
    url: str
    source: str = ""  # publisher name shown as «المصدر»


AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
AR_WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
AR_MONTHS = [
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]  # fmt: skip


def arabic_date(d: date) -> str:
    """e.g. «الأربعاء ٢ ديسمبر ٢٠٢٦»."""
    return f"{AR_WEEKDAYS[d.weekday()]} {d.day} {AR_MONTHS[d.month - 1]} {d.year}".translate(AR_DIGITS)


# Right-to-left mark: keeps Arabic lines right-aligned even when they start with a digit or Latin word.
RLM = "\u200f"


def _rtl(text: str) -> str:
    return "\n".join(RLM + line if line else line for line in text.split("\n"))


def _section(text: str, rtl: bool = True) -> dict[str, Any]:
    body = _rtl(text) if rtl else text
    return {"type": "section", "text": {"type": "mrkdwn", "text": body[:MAX_SECTION_CHARS]}}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _story_text(n: int, story: BriefingStory, links: list[SourceLink], section_name: str | None) -> str:
    lines = [
        f"*{str(n).translate(AR_DIGITS)}. {_escape(story.title_ar)}*",
        _escape(story.summary_ar),
        f"لماذا يهمّنا: {_escape(story.why_it_matters_ar)}",
    ]
    if section_name:
        lines.append(f"القسم المقترح: {_escape(section_name)}")
    if links:
        src = "، ".join(f"<{s.url}|{_escape(s.source or s.title[:60])}>" for s in links[:3])
        lines.append(f"المصدر: {src}")
    return "\n".join(lines)


def render_briefing(
    briefing: Briefing,
    run_date: date,
    sources_by_ref: dict[int, SourceLink],
    section_names: dict[str, str] | None = None,
    trend_tags: dict[int, str] | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """Return (fallback text, Block Kit blocks, markdown body), following the approved template."""
    section_names = section_names or {}
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": "📰 موجز بلكونة اليومي", "emoji": True}},
        _section(arabic_date(run_date)),
    ]
    md = ["# 📰 موجز بلكونة اليومي", arabic_date(run_date), ""]

    saudi = [s for s in briefing.top_stories if s.market == "ksa"]
    world = [s for s in briefing.top_stories if s.market != "ksa"]
    for heading, stories, show_section in (("🇸🇦 *السعودية*", saudi, True), ("🌍 *عالميًا*", world, False)):
        if not stories:
            continue
        blocks += [{"type": "divider"}, _section(heading)]
        md += [f"## {heading.replace('*', '')}", ""]
        for n, story in enumerate(stories, start=1):
            links = [sources_by_ref[r] for r in story.item_refs if r in sources_by_ref]
            name = section_names.get(story.suggested_section) if show_section else None
            blocks.append(_section(_story_text(n, story, links, name)))
            md += [
                f"### {n}. {story.title_ar}",
                story.summary_ar,
                f"لماذا يهمّنا: {story.why_it_matters_ar}",
                *([f"القسم المقترح: {name}"] if name else []),
                *[f"- المصدر: [{s.source or s.title}]({s.url})" for s in links],
                "",
            ]

    t = briefing.trends
    tags = trend_tags or {}

    def tagged(line: str, ref: int | None) -> str:
        return f"{line}\n    {tags[ref]}" if ref is not None and ref in tags else line

    trend_lines: list[str] = []
    if t.creative_ar:
        examples = "، ".join(t.creative_examples)
        suffix = f" أمثلة: {examples}" if examples else ""
        trend_lines.append(tagged(f"🎨 *إبداع وحملات:* {t.creative_ar}{suffix}", t.creative_trend))
    if t.platforms_ar:
        trend_lines.append(tagged(f"📱 *منصات ومحادثات:* {t.platforms_ar}", t.platforms_trend))
    if t.industry_ar:
        trend_lines.append(tagged(f"💼 *صناعة ووكالات:* {t.industry_ar}", t.industry_trend))
    if t.idea_ar:
        trend_lines.append(f"💡 *فكرة لبلكونة:* {t.idea_ar}")
    if trend_lines:
        blocks += [{"type": "divider"}, _section("📈 *تستحق انتباهكم*\n" + _escape("\n".join(trend_lines)))]
        md += ["## 📈 تستحق انتباهكم", *[f"- {line.replace('*', '')}" for line in trend_lines], ""]

    if briefing.watch_list_ar:
        watch = "\n".join(f"• {_escape(w)}" for w in briefing.watch_list_ar)
        blocks += [{"type": "divider"}, _section("👀 *على الرادار من بعيد*\n" + watch)]
        md += ["## 👀 على الرادار من بعيد", *[f"- {w}" for w in briefing.watch_list_ar], ""]

    blocks.append(
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "أُعدّ آليًا بواسطة غرفة أخبار بلكونة"}]}
    )
    fallback = f"📰 موجز بلكونة اليومي، {arabic_date(run_date)}"
    return fallback, blocks, "\n".join(md)


def render_note(text: str) -> dict[str, Any]:
    """One right-to-left section, e.g. an ops note posted under the briefing."""
    return _section(_escape(text))


def render_near_misses(misses: list[NearMiss], threshold: int) -> tuple[str, list[dict[str, Any]]]:
    """Thread reply listing stories the Reporter scored just below the cut, with its reasons."""
    lines = [
        f"• <{m.url}|{_escape(m.title[:90])}>" if m.url else f"• {_escape(m.title[:90])}" for m in misses
    ]
    lines = [
        f"{line}\n    _{m.relevance}/100 · {_escape(m.reason)}_"
        for line, m in zip(lines, misses, strict=True)
    ]
    header = f"*قصص استُبعدت بفارق بسيط* (أقل من {threshold}/100). هل فات المراسل شيء مهم؟"
    text = "قصص استُبعدت بفارق بسيط"
    return text, [_section(header), _section("\n".join(lines))]


class SlackPublisher:
    def __init__(self, token: str | None, outbox: Path = Path("outbox")) -> None:
        self.client = WebClient(token=token) if token else None
        self.outbox = outbox

    def post(
        self, channel: str, text: str, blocks: list[dict[str, Any]], thread_ts: str | None = None
    ) -> str | None:
        """Post a message or thread reply; returns Slack ``ts``. Without a token, writes to ``outbox/``."""
        if self.client is None:
            self.outbox.mkdir(parents=True, exist_ok=True)
            path = self.outbox / f"{channel.strip('#')}-{len(list(self.outbox.iterdir())) + 1}.json"
            path.write_text(
                json.dumps(
                    {"channel": channel, "thread_ts": thread_ts, "text": text, "blocks": blocks},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            log.info("slack.outbox", path=str(path))
            return None
        try:
            resp = self.client.chat_postMessage(
                channel=channel.lstrip("#"),
                text=text,
                blocks=blocks,
                thread_ts=thread_ts,
                unfurl_links=False,
            )
        except SlackApiError as exc:
            log.error("slack.post_failed", channel=channel, error=exc.response.get("error"))
            raise
        return str(resp["ts"])

    def alert(self, channel: str, message: str) -> None:
        """Best-effort ops alert; never raises."""
        try:
            self.post(channel, message, [_section(f":rotating_light: {_escape(message)}", rtl=False)])
        except Exception as exc:  # noqa: BLE001
            log.error("slack.alert_failed", error=str(exc))
