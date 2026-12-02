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
from newsroom.schemas import Briefing

log = structlog.get_logger()

MARKET_AR = {"ksa": "🇸🇦 السعودية", "gcc": "الخليج", "mena": "العالم العربي", "global": "🌍 عالمي"}
MAX_SECTION_CHARS = 2900  # Slack limit is 3000 per section text


@dataclass
class SourceLink:
    title: str
    url: str


# Right-to-left mark: keeps Arabic lines right-aligned even when they start with a digit or Latin word.
RLM = "\u200f"


def _rtl(text: str) -> str:
    return "\n".join(RLM + line if line else line for line in text.split("\n"))


def _section(text: str, rtl: bool = True) -> dict[str, Any]:
    body = _rtl(text) if rtl else text
    return {"type": "section", "text": {"type": "mrkdwn", "text": body[:MAX_SECTION_CHARS]}}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_briefing(
    briefing: Briefing,
    run_date: date,
    sources_by_ref: dict[int, SourceLink],
    format_names: dict[str, str] | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """Return (fallback text, Block Kit blocks, markdown body)."""
    format_names = format_names or {}
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": "📰 موجز بلكونة اليومي", "emoji": True}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": run_date.isoformat()}]},
        _section(f"*{_escape(briefing.headline_ar)}*"),
        _section("\n".join(f"• {_escape(line)}" for line in briefing.at_a_glance_ar)),
        {"type": "divider"},
        _section("*أبرز القصص*"),
    ]
    md = [f"# {briefing.headline_ar}", "", *[f"- {line}" for line in briefing.at_a_glance_ar], ""]
    for n, story in enumerate(briefing.top_stories, start=1):
        links = [sources_by_ref[r] for r in story.item_refs if r in sources_by_ref]
        link_txt = " · ".join(f"<{s.url}|{_escape(s.title[:60])}>" for s in links[:3])
        fmt = format_names.get(story.suggested_format, story.suggested_format)
        text = (
            f"*{n}. {_escape(story.title_ar)}*\n"
            f"{_escape(story.why_it_matters_ar)}\n"
            f"_{MARKET_AR.get(story.market, story.market)} · المقترح: {_escape(fmt)}_"
            + (f"\n{link_txt}" if link_txt else "")
        )
        blocks.append(_section(text))
        md += [
            f"## {n}. {story.title_ar}",
            story.why_it_matters_ar,
            *[f"- [{s.title}]({s.url})" for s in links],
            "",
        ]
    if briefing.watch_list_ar:
        blocks += [
            {"type": "divider"},
            _section("*تحت المتابعة*\n" + "\n".join(f"• {_escape(w)}" for w in briefing.watch_list_ar)),
        ]
        md += ["## تحت المتابعة", *[f"- {w}" for w in briefing.watch_list_ar], ""]
    blocks.append(
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "أُعدّ آليًا بواسطة غرفة أخبار بلكونة"}]}
    )
    return briefing.headline_ar, blocks, "\n".join(md)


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
