"""Brand stories in Slack (ADR A53, A68), as in the mock-ups Razan approved on 27 Dec 2026 and 1 Jan 2027.

Sunday: one message with two ideas for each of the five lines and a suggested mix; the team changes what it
wants and accepts, and gets one reminder if it does not. The last working day before a story is published its
text comes as a reply there, and nothing is designed until «اعتماد النص» is pressed. Then the design comes as
a new message: all Snaps in one picture, sources and photo owners, and the full-size Snaps in its replies. A
line of a single Snap skips the text step. A reply under any of these changes only what it names.

The words shown to the team are fixed here. ``stories`` decides and writes, ``story_design`` makes the
pictures.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import structlog
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from sqlalchemy import select
from sqlalchemy.orm import Session

from newsroom.db.models import SnapStory, SnapStorySnap, SnapStoryWeek
from newsroom.llm import LLMProtocol
from newsroom.snapchat import stories as st
from newsroom.snapchat import story_cards as sc
from newsroom.snapchat import story_design as sd
from newsroom.snapchat.photos import preview_jpeg
from newsroom.snapchat.slack import AR_WEEKDAYS, _domain, _esc, _rtl, _with_file_retry
from newsroom.snapchat.stories import Job, StoryConfig, StoryError

log = structlog.get_logger()

CHOICE_ACTION = "story_choice"
PICK_ACTION = "story_pick"
NEW_IDEAS_ACTION = "story_new_ideas"
APPROVE_ACTION = "story_approve"
PUBLISHED_ACTION = "story_published"
REJECTED_ACTION = "story_rejected"
UNDO_ACTION = "story_undo"
RETRY_ACTION = "story_retry"
IDEAS_BLOCK = "story_ideas"
OPTION_MAX = 75  # Slack's limit for a checkbox's title and description

HOW_TO_EDIT = "للتعديل: اكتبوا رقم السنابة والتعديل المطلوب في رد هنا."
HOW_TO_EDIT_CARD = "للتعديل: اكتبوا التعديل المطلوب في رد هنا."

Blocks = list[dict[str, Any]]


# ── Words and blocks (pure) ─────────────────────────────────────────────────────────────────────────


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": _rtl(text)}}


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": _rtl(text)[:3000]}]}


def _button(action: str, label: str, value: str, style: str | None = None) -> dict[str, Any]:
    b = {
        "type": "button",
        "action_id": action,
        "text": {"type": "plain_text", "text": label},
        "value": value,
    }
    return b | ({"style": style} if style else {})


def _cut(text: str) -> str:
    return text if len(text) <= OPTION_MAX else text[: OPTION_MAX - 1].rstrip() + "…"


def story_title(story: SnapStory, cfg: StoryConfig) -> str:
    return f"{cfg.line(story.line).name} · «{story.brand}»"


def day_phrase(day: date | None, today: date) -> str:
    """«النشر غدا الاثنين»."""
    if day is None or day < today:
        return "النشر في أقرب وقت"
    near = {0: "اليوم ", 1: "غدا "}.get((day - today).days, "يوم ")
    return f"النشر {near}{AR_WEEKDAYS[day.weekday()]}"


def snap_numbers(numbers: Sequence[int]) -> str:
    if len(numbers) == 1:
        return f"السنابة رقم {numbers[0]}"
    return "السنابات رقم " + " و".join(str(n) for n in numbers)


def count_snaps(n: int) -> str:
    if n == 1:
        return "سنابة واحدة"
    return f"{n} سنابات" if 3 <= n <= 10 else f"{n} سنابة"


def ideas_blocks(
    week: SnapStoryWeek, ideas: Sequence[SnapStory], cfg: StoryConfig, picked: Sequence[SnapStory] = ()
) -> tuple[str, Blocks]:
    title = "ماذا ننشر هذا الأسبوع؟"
    if picked:
        days = "\n".join(
            f"✓ {AR_WEEKDAYS[s.publish_date.weekday()]}: {_esc(story_title(s, cfg))}"
            for s in sorted(picked, key=lambda s: s.publish_date or date.max)
            if s.publish_date
        )
        by = f"\nاعتمدها <@{week.picked_by}>" if week.picked_by else ""
        return title, [
            _section(f"*{title}*"),
            _section(f"{days}{by}"),
            _context("يصل نص كل قصة في الردود قبل نشرها بيوم، ومحتوى السبت يصل يوم الخميس."),
        ]
    suggested = st.suggestion(ideas, week.week, cfg)
    saudi = sum(s.region == "local" for s in suggested)
    kinds = [(saudi, "سعودي"), (len(suggested) - saudi, "عالمي")]
    mix = " و".join(_brands(n, kind) for n, kind in kinds if n)
    blocks: Blocks = [_section(f"*{title}*\nاختاروا فكرة واحدة لكل يوم. المحدد الآن هو اقتراحنا: {mix}.")]
    by_hand = st.made_by_hand(week.week, cfg)
    for line in cfg.lines:
        mine = [s for s in ideas if s.line == line.key]
        name = f"*{AR_WEEKDAYS[st.WEEKDAYS.index(line.day)]}: {line.name}*"
        if line.key in by_hand:
            blocks.append(_section(f"{name}\n«{_esc(by_hand[line.key].brand)}» جاهزة من قبل."))
            continue
        if not mine:
            blocks.append(_section(f"{name}\nلم أجد فكرة بمصدر موثوق لهذا الأسبوع."))
            continue
        options = {
            s.id: {
                "text": {"type": "plain_text", "text": _cut(f"«{s.brand}»")},
                "description": {"type": "plain_text", "text": _cut(s.hook)},
                "value": str(s.id),
            }
            for s in mine
        }
        radio = {
            "type": "radio_buttons",
            "action_id": CHOICE_ACTION,
            "options": list(options.values()),
            "initial_option": next(options[s.id] for s in suggested if s.line == line.key),
        }
        # A new block id after «أفكار جديدة», or Slack would keep the old selection.
        block_id = f"{IDEAS_BLOCK}:{line.key}:{week.refreshes}"
        blocks += [_section(name), {"type": "actions", "block_id": block_id, "elements": [radio]}]
    buttons = [_button(PICK_ACTION, "اعتماد اختيارات الأسبوع", str(week.week), "primary")]
    if week.refreshes < cfg.limits.refreshes:
        buttons.append(_button(NEW_IDEAS_ACTION, "أفكار جديدة", str(week.week)))
    return title, [*blocks, {"type": "actions", "elements": buttons}]


def _brands(n: int, kind: str) -> str:
    """«3 براندات سعودية», «براند عالمي واحد»."""
    if n == 1:
        return f"براند {kind} واحد"
    return f"{n} براندات {kind}ة"


def text_blocks(story: SnapStory, cfg: StoryConfig, today: date) -> tuple[str, Blocks]:
    title = f"نص «{cfg.line(story.line).name}» · «{story.brand}» · {day_phrase(story.publish_date, today)}"
    lines = [f"*{s.position}.* " + "\n".join(_esc(p) for p in s.paragraphs) for s in story.snaps]
    blocks = [_section(f"*{_esc(title)}*\n{HOW_TO_EDIT}")]
    blocks += [_section("\n\n".join(lines[i : i + 4])) for i in range(0, len(lines), 4)]  # 3,000 a section
    if story.to_confirm:
        blocks.append(_section(f"⚠️ للتأكد قبل النشر: {_esc(story.to_confirm)}"))
    if story.source_urls:
        blocks.append(_context("المصادر: " + _links(story.source_urls)))
    if story.status == "text_sent":
        blocks.append(
            {
                "type": "actions",
                "elements": [_button(APPROVE_ACTION, "اعتماد النص", str(story.id), "primary")],
            }
        )
    elif story.approved_by:
        blocks.append(_section(f"✓ اعتمد النص <@{story.approved_by}>. يصل التصميم في رسالة جديدة."))
    return title, blocks


def _links(urls: Sequence[str]) -> str:
    by_site = {_domain(u): u for u in reversed(urls)}
    return " · ".join(f"<{u}|{_esc(site)}>" for site, u in reversed(list(by_site.items())[-8:]))


def design_blocks(story: SnapStory, cfg: StoryConfig, today: date, file_id: str) -> tuple[str, Blocks]:
    title = f"{story_title(story, cfg)} · {day_phrase(story.publish_date, today)}"
    ready = f"قصة من {count_snaps(len(story.snaps))} جاهزة للنشر. تجدون السنابات بالترتيب داخل الردود."
    if cfg.line(story.line).is_card:
        ready = "سنابة واحدة جاهزة للنشر، وتجدونها بالحجم الكامل داخل الردود."
    blocks: Blocks = [
        _section(f"*{_esc(title)}*\n{ready}"),
        {"type": "image", "slack_file": {"id": file_id}, "alt_text": title[:2000]},
    ]
    credits = list(dict.fromkeys(s.photo_credit for s in story.snaps if s.photo_credit))
    notes = ["المصادر: " + _links(story.source_urls)] if story.source_urls else []
    notes += ["الصور: " + _esc(" · ".join(credits))] if credits else []
    if notes:
        blocks.append(_context("\n".join(notes)))
    if story.to_confirm:
        blocks.append(_section(f"⚠️ للتأكد قبل النشر: {_esc(story.to_confirm)}"))
    if story.decision:
        said = "✓ نشرت" if story.decision == "published" else "✕ لن تنشر"
        by = f" · سجله <@{story.decided_by}>" if story.decided_by else ""
        blocks += [
            _section(said + by),
            {"type": "actions", "elements": [_button(UNDO_ACTION, "تراجع", str(story.id))]},
        ]
    else:
        buttons = [
            _button(PUBLISHED_ACTION, "✓ نشرت", str(story.id), "primary"),
            _button(REJECTED_ACTION, "✕ لن تنشر", str(story.id), "danger"),
        ]
        blocks.append({"type": "actions", "elements": buttons})
    return title, blocks


def chosen_ids(body: dict[str, Any]) -> list[int]:
    """What was selected, one idea per line, when «اعتماد اختيارات الأسبوع» was pressed."""
    values = (body.get("state") or {}).get("values") or {}
    picked = [
        (block.get(CHOICE_ACTION) or {}).get("selected_option")
        for block_id, block in values.items()
        if block_id.startswith(IDEAS_BLOCK)
    ]
    return [int(o["value"]) for o in picked if o]


# ── What the buttons do (fast, in the web service) ──────────────────────────────────────────────────


def _today(now: datetime) -> date:
    return now.astimezone(st.RIYADH).date()


def offered(session: Session, week: date) -> list[SnapStory]:
    return list(
        session.scalars(
            select(SnapStory)
            .where(SnapStory.week == week, SnapStory.offer_position.is_not(None))
            .order_by(SnapStory.offer_position)
        )
    )


def _update(client: WebClient, channel: str | None, ts: str | None, message: tuple[str, Blocks]) -> None:
    text, blocks = message
    client.chat_update(channel=str(channel), ts=str(ts), text=text, blocks=blocks)


def pick(
    session: Session,
    client: WebClient,
    cfg: StoryConfig,
    week: date,
    ids: Sequence[int],
    user: str,
    now: datetime,
) -> list[SnapStory]:
    """The team's choice for the week. A line it did not name keeps the suggested idea."""
    row = session.get(SnapStoryWeek, week, with_for_update=True)  # two people may press at once
    if row is None or row.slack_ts is None:
        raise StoryError("لم أجد أفكار هذا الأسبوع.")
    if row.picked_at is not None:
        raise StoryError("تم اعتماد اختيارات هذا الأسبوع من قبل.")
    ideas = offered(session, week)
    by_id = {s.id: s for s in ideas if s.status == "idea"}
    named = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
    if any(i not in by_id for i in ids):
        raise StoryError("تغيرت الأفكار في الرسالة. اختاروا من الأفكار الحالية.")
    if len({s.line for s in named}) != len(named):
        raise StoryError("اختاروا فكرة واحدة فقط لكل يوم.")
    by_line = {s.line: s for s in [*st.suggestion(ideas, week, cfg), *named]}
    chosen = [by_line[line.key] for line in cfg.lines if line.key in by_line]
    if not chosen:
        raise StoryError("لم أجد أفكار هذا الأسبوع.")
    days = st.publish_dates(week, _today(now), [s.line for s in chosen], cfg)
    for story, day in zip(chosen, days, strict=True):
        story.status, story.publish_date, story.slack_channel = "picked", day, row.slack_channel
    row.picked_at, row.picked_by = now, user
    session.flush()
    _update(client, row.slack_channel, row.slack_ts, ideas_blocks(row, ideas, cfg, chosen))
    log.info("snap.stories.picked", week=str(week), stories=[s.id for s in chosen])
    return chosen


def ask_new_ideas(session: Session, cfg: StoryConfig, week: date) -> SnapStoryWeek:
    """Count one press of «أفكار جديدة»; refused after the pick or too many presses."""
    row = session.get(SnapStoryWeek, week, with_for_update=True)
    if row is None or row.slack_ts is None:
        raise StoryError("لم أجد أفكار هذا الأسبوع.")
    if row.picked_at is not None:
        raise StoryError("تم اعتماد اختيارات هذا الأسبوع من قبل.")
    if row.refreshes >= cfg.limits.refreshes:
        raise StoryError("وصلنا إلى الحد الأسبوعي للأفكار الجديدة. اختاروا من الأفكار الحالية.")
    row.refreshes += 1
    session.flush()
    return row


def approve_text(
    session: Session, client: WebClient, cfg: StoryConfig, story_id: int, user: str, now: datetime
) -> SnapStory:
    story = session.get(SnapStory, story_id, with_for_update=True)
    if story is None or not story.snaps:
        raise StoryError("لم أجد نص هذه القصة.")
    if story.status != "text_sent":
        raise StoryError("تم اعتماد نص هذه القصة من قبل.")
    _next(story, "approved")
    story.approved_by, story.approved_at = user, now
    session.flush()
    _update(client, story.slack_channel, story.text_ts, text_blocks(story, cfg, _today(now)))
    log.info("snap.stories.approved", story=story.id)
    return story


def decide(
    session: Session,
    client: WebClient,
    cfg: StoryConfig,
    story_id: int,
    decision: str | None,
    user: str,
    now: datetime,
) -> SnapStory:
    """«نشرت», «لن تنشر», or None for «تراجع»."""
    story = session.get(SnapStory, story_id)
    if story is None or not story.design_ts or not story.overview_file_id:
        raise StoryError("لم أجد هذه القصة.")
    story.decision = decision
    story.decided_by, story.decided_at = (user, now) if decision else (None, None)
    session.flush()
    message = design_blocks(story, cfg, _today(now), story.overview_file_id)
    _update(client, story.slack_channel, story.design_ts, message)
    log.info("snap.stories.decision", story=story.id, decision=decision)
    return story


def _next(row: SnapStory, status: str) -> None:
    """Move a story to its next step, which starts with fresh tries."""
    row.status, row.attempts, row.tried_at, row.failure = status, 0, None, ""


def retry(session: Session, value: str) -> None:
    """«إعادة المحاولة» under a job that gave up. ``value`` is week:<date> or story:<id>."""
    kind, _, key = value.partition(":")
    row = (
        session.get(SnapStoryWeek, date.fromisoformat(key))
        if kind == "week"
        else session.get(SnapStory, int(key))
    )
    if row is not None:
        row.attempts, row.tried_at = 0, None


def report_given_up(
    session: Session, client: WebClient, channel: str, now: datetime, cfg: StoryConfig
) -> None:
    """Say it once when a job used up its tries: the bot is never silent."""
    for row in st.given_up(session, now, cfg):
        thread: str | None = None
        if isinstance(row, SnapStoryWeek):
            text, value = "تعذر علي تجهيز أفكار قصص هذا الأسبوع.", f"week:{row.week}"
        else:
            part = "تصميم " if row.status == "approved" else "نص "
            if cfg.line(row.line).is_card:
                part = ""
            text, value = f"تعذر علي تجهيز {part}{story_title(row, cfg)}. {row.failure}", f"story:{row.id}"
            week = session.get(SnapStoryWeek, row.week) if row.week else None
            thread = week.slack_ts if week else None
        blocks = [
            _section(_esc(text)),
            {"type": "actions", "elements": [_button(RETRY_ACTION, "إعادة المحاولة", value)]},
        ]
        client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks)
        row.attempts += 1
        session.flush()


# ── Jobs (slow, in a child process) ─────────────────────────────────────────────────────────────────


def claim(session: Session, job: Job, now: datetime, cfg: StoryConfig, force: bool = False) -> bool:
    """Take a job before working on it, so that no restart or second process does it twice."""
    if not force and job not in st.due(session, now, cfg):
        return False
    row: SnapStoryWeek | SnapStory | None
    if job.story_id is not None:
        row = session.get(SnapStory, job.story_id, with_for_update=True)
    else:
        assert job.week is not None
        row = session.get(SnapStoryWeek, job.week, with_for_update=True)
        if row is None:
            row = SnapStoryWeek(week=job.week, attempts=0, refreshes=0)
            session.add(row)
    if row is None:
        return False
    row.attempts, row.tried_at = row.attempts + 1, now
    session.commit()
    return True


def failed(session: Session, job: Job, now: datetime, cfg: StoryConfig, final: str = "") -> None:
    """``final`` is a reason that trying again cannot change; the team is told it. Let any other failed
    job run again in ten minutes."""
    row = (
        session.get(SnapStory, job.story_id)
        if job.story_id is not None
        else session.get(SnapStoryWeek, job.week)
    )
    if isinstance(row, SnapStory) and row.status not in ("picked", "approved"):
        return  # its message is out; only something after it failed
    if row is not None:
        row.tried_at = now - st.RETRY_AFTER + timedelta(minutes=0 if final else 10)
        row.attempts = cfg.limits.tries if final else row.attempts
        if isinstance(row, SnapStory):
            row.failure = final


def send_ideas(
    session: Session,
    client: WebClient,
    llm: LLMProtocol,
    cfg: StoryConfig,
    channel: str,
    week: date,
    usable: st.IdeaCheck,
) -> SnapStoryWeek:
    row = session.get(SnapStoryWeek, week)
    if row is None:
        raise StoryError("لم أجد أفكار هذا الأسبوع.")
    ideas = st.weekly_ideas(session, llm, cfg, week, usable=usable)
    text, blocks = ideas_blocks(row, ideas, cfg)
    resp = client.chat_postMessage(channel=channel, text=text, blocks=blocks)
    row.slack_channel, row.slack_ts = str(resp["channel"]), str(resp["ts"])
    row.attempts = 0  # tried_at stays: the reminder counts from it
    session.commit()
    return row


def refresh_ideas(
    session: Session,
    client: WebClient,
    llm: LLMProtocol,
    cfg: StoryConfig,
    week: date,
    usable: st.IdeaCheck,
) -> SnapStoryWeek:
    """Other ideas in the same message, after «أفكار جديدة»."""
    ideas = st.weekly_ideas(session, llm, cfg, week, fresh=True, usable=usable)
    row = session.get(SnapStoryWeek, week, with_for_update=True)
    if row is None or row.picked_at is not None:  # someone picked while the search ran
        raise StoryError("تم اعتماد اختيارات هذا الأسبوع من قبل.")
    _update(client, row.slack_channel, row.slack_ts, ideas_blocks(row, ideas, cfg))
    session.commit()
    return row


def remind(session: Session, client: WebClient, week: date, now: datetime) -> None:
    row = session.get(SnapStoryWeek, week, with_for_update=True)
    if row is None or row.picked_at is not None or row.reminded_at is not None:
        return
    row.reminded_at = now
    session.commit()  # before sending: a second reminder is worse than none
    client.chat_postMessage(
        channel=str(row.slack_channel),
        thread_ts=str(row.slack_ts),
        reply_broadcast=True,
        text=_rtl(
            "تذكير: لم تعتمد اختيارات هذا الأسبوع بعد. اعتمدوها من الرسالة الأصلية ليصل نص القصة الأولى."
        ),
    )


def send_text(
    session: Session, client: WebClient, llm: LLMProtocol, cfg: StoryConfig, story_id: int, now: datetime
) -> None:
    story = session.get(SnapStory, story_id)
    week = session.get(SnapStoryWeek, story.week) if story and story.week else None
    if story is None or week is None:
        raise StoryError("لم أجد هذه القصة.")
    if not story.snaps:
        st.store_text(story, st.write_story(session, llm, cfg, story))
        session.commit()  # the research is paid for: a Slack error must not repeat it
    _next(story, "text_sent")
    text, blocks = text_blocks(story, cfg, _today(now))
    resp = client.chat_postMessage(
        channel=str(week.slack_channel),
        thread_ts=str(week.slack_ts),
        text=text,
        blocks=blocks,
        unfurl_links=False,
        unfurl_media=False,
    )
    story.slack_channel, story.text_ts = str(resp["channel"]), str(resp["ts"])
    session.commit()


def send_design(
    session: Session,
    client: WebClient,
    designer: sd.StoryDesigner,
    cfg: StoryConfig,
    story_id: int,
    now: datetime,
) -> None:
    story = session.get(SnapStory, story_id)
    if story is None:
        raise StoryError("لم أجد هذه القصة.")
    if cfg.line(story.line).is_card:
        if not story.snaps:
            maker = sc.CardMaker(designer.llm, session, designer.http, cfg)
            maker.make(story, lambda s: designer.render(sd.views_of(s, cfg))[0])
    elif not story.snaps:
        raise StoryError("لم أجد نص هذه القصة.")
    else:
        designer.design(story)
    session.commit()  # as above: keep the pictures if Slack fails
    pngs = designer.render(sd.views_of(story, cfg))
    file_id = _upload_overview(client, story, pngs)
    text, blocks = design_blocks(story, cfg, _today(now), file_id)
    channel = str(story.slack_channel)
    resp = _with_file_retry(
        partial(
            client.chat_postMessage,
            channel=channel,
            text=text,
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
    )
    _next(story, "designed")
    story.design_ts, story.overview_file_id = str(resp["ts"]), file_id
    session.commit()  # the message is out: whatever happens next, it is never sent again
    card = cfg.line(story.line).is_card
    comment = f"السنابات بترتيب النشر، من 1 إلى {len(pngs)}\n{HOW_TO_EDIT}"
    if card:
        comment = f"السنابة بالحجم الكامل.\n{HOW_TO_EDIT_CARD}"
    try:
        _attach(client, story, dict(enumerate(pngs, start=1)), comment)
    except Exception as exc:  # noqa: BLE001 - once more, then tell the team
        log.warning("snap.stories.attach_failed", story=story.id, error=str(exc)[:200])
        _attach(client, story, dict(enumerate(pngs, start=1)), comment)
    weak = [s.position for s in story.snaps if s.needs_picture]
    if card and not story.logos:
        note = f"لم أجد شعار «{story.brand}». أرفقوه في رد هنا وسأضعه على السنابة."
        client.chat_postMessage(channel=channel, thread_ts=story.design_ts, text=_rtl(note))
    elif weak:
        note = (
            f"{snap_numbers(weak)}: تحتاج صورة أنسب. أرفقوا الصورة في رد هنا مع رقم السنابة وسأضعها مكانها."
        )
        client.chat_postMessage(channel=channel, thread_ts=story.design_ts, text=_rtl(note))


def _upload_overview(client: WebClient, story: SnapStory, pngs: Sequence[bytes]) -> str:
    with tempfile.TemporaryDirectory(prefix="snap-story-") as tmp:
        path = Path(tmp) / f"story-{story.id}.jpg"
        path.write_bytes(sd.overview(pngs))
        resp = client.files_upload_v2(file=str(path), filename=path.name, title=f"«{story.brand}»"[:250])
    return str(resp["file"]["id"])


def _attach(client: WebClient, story: SnapStory, pngs: dict[int, bytes], comment: str) -> None:
    """The full-size Snaps, in order, in one reply under the design."""
    with tempfile.TemporaryDirectory(prefix="snap-story-") as tmp:
        uploads = []
        for n, png in sorted(pngs.items()):
            path = Path(tmp) / f"story-{story.id}-{n:02d}.png"
            path.write_bytes(png)
            uploads.append({"file": str(path), "filename": path.name, "title": f"{n}"})
        client.files_upload_v2(
            file_uploads=uploads,
            channel=str(story.slack_channel),
            thread_ts=str(story.design_ts),
            initial_comment=_rtl(comment),
        )


# ── Replies in a story's threads ────────────────────────────────────────────────────────────────────


def story_thread(
    session: Session, channel: str, thread_ts: str
) -> tuple[SnapStoryWeek | None, list[SnapStory]] | None:
    """What a thread is about: a week's ideas and texts, or one design. None for any other thread."""
    week = session.scalar(
        select(SnapStoryWeek).where(
            SnapStoryWeek.slack_channel == channel, SnapStoryWeek.slack_ts == thread_ts
        )
    )
    if week is not None:
        written = [s for s in offered(session, week.week) if s.snaps]
        return week, sorted(written, key=lambda s: (s.publish_date or date.max, s.id))
    story = session.scalar(
        select(SnapStory).where(SnapStory.slack_channel == channel, SnapStory.design_ts == thread_ts)
    )
    return (None, [story]) if story is not None else None


def handle_reply(
    session: Session,
    client: WebClient,
    llm: LLMProtocol,
    http: httpx.Client,
    cfg: StoryConfig,
    thread: tuple[SnapStoryWeek | None, list[SnapStory]],
    request: str,
    user: str,
    history: Sequence[tuple[str, str]],
    pictures: Sequence[bytes],
    say: Callable[[str], None],
    now: datetime,
    render: sd.Render | None = None,
) -> str:
    """Do what a reply asks and answer it. Returns the action, so a compliment can get its ❤."""
    week, stories = thread
    ideas = offered(session, week.week) if week and week.picked_at is None else []
    blocks: list[dict[str, object]] = []
    for n, image in enumerate(pictures, start=1):
        blocks += [sd._text(f"The team's picture {n}:"), sd._image(preview_jpeg(image))]
    plan = st.understand_reply(session, llm, request, stories, ideas, history, blocks)
    log.info("snap.stories.reply", action=plan.action, story=plan.story, edits=[e.snap for e in plan.edits])
    if plan.action == "praise":
        return plan.action
    if plan.action == "pick" and week is not None:
        by_number = {s.offer_position: s.id for s in ideas}
        chosen = pick(session, client, cfg, week.week, [by_number.get(n, 0) for n in plan.picks], user, now)
        say("تم. " + " · ".join(f"«{s.brand}» ({day_phrase(s.publish_date, _today(now))})" for s in chosen))
        return plan.action
    if plan.action == "new_ideas" and week is not None:
        ask_new_ideas(session, cfg, week.week)
        refresh_ideas(session, client, llm, cfg, week.week, partial(sc.enough_logos, cfg=cfg, http=http))
        say("وضعت أفكار جديدة في الرسالة الأصلية.")
        return plan.action
    number = plan.story or (1 if len(stories) == 1 else 0)
    story = stories[number - 1] if 1 <= number <= len(stories) else None
    if plan.action == "approve" and story is not None:
        approve_text(session, client, cfg, story.id, user, now)
        say("تم اعتماد النص. يصل التصميم في رسالة جديدة.")
    elif plan.action == "edit" and story is not None and plan.edits:
        designer = sd.StoryDesigner(llm, session, http, cfg, render)
        say(edit_snaps(session, client, designer, cfg, story, plan.edits, pictures, now))
    else:
        say(plan.reply.strip() or "اكتبوا رقم السنابة والتعديل المطلوب، مثل: «السنابة 3: غيروا الصورة».")
    return plan.action


def edit_snaps(
    session: Session,
    client: WebClient,
    designer: sd.StoryDesigner,
    cfg: StoryConfig,
    story: SnapStory,
    edits: Sequence[st.SnapEdit],
    pictures: Sequence[bytes],
    now: datetime,
) -> str:
    """Change only the Snaps that were named; returns the answer for the team."""
    designed = story.status == "designed"
    by_number = {s.position: s for s in story.snaps}
    card = cfg.line(story.line).is_card
    if designed and not card and any(s.photo is None for s in story.snaps):
        raise StoryError("انتهت مدة حفظ صور هذه القصة، ولا يمكن تعديل تصميمها.")
    changed: list[int] = []
    notes: list[str] = []
    for edit in edits:
        snap = by_number.get(1 if card else edit.snap)
        if snap is None:
            notes.append(f"القصة من {count_snaps(len(by_number))}، ولا توجد سنابة رقم {edit.snap}.")
            continue
        if card:
            done, note = _edit_card(story, snap, edit, pictures, cfg)
        else:
            done, note = _edit_one(designer, story, snap, edit, pictures, designed)
        changed += [snap.position] if done and snap.position not in changed else []
        notes += [note] if note else []
    session.flush()
    if not changed:
        return "\n".join(notes) or "لم يتغير شيء. اكتبوا رقم السنابة والنص الجديد كما تريدونه."
    changed.sort()
    answer = "تم تعديل السنابة." if card else f"تم تعديل {snap_numbers(changed)}، والباقي كما هو."
    if designed:
        pngs = designer.render(sd.views_of(story, cfg))
        old, story.overview_file_id = story.overview_file_id, _upload_overview(client, story, pngs)
        session.commit()
        _attach(client, story, {n: pngs[n - 1] for n in changed}, answer)
        message = design_blocks(story, cfg, _today(now), story.overview_file_id)
        _with_file_retry(partial(_update, client, story.slack_channel, story.design_ts, message))
        if old:
            with contextlib.suppress(SlackApiError):  # the old picture is only clutter
                client.files_delete(file=old)
    else:
        _update(client, story.slack_channel, story.text_ts, text_blocks(story, cfg, _today(now)))
        words = "\n".join(f"*{n}.* " + "\n".join(by_number[n].paragraphs) for n in changed)
        answer += f"\n\n{words}"
    return "\n".join([answer, *notes])


def _edit_one(
    designer: sd.StoryDesigner,
    story: SnapStory,
    snap: SnapStorySnap,
    edit: st.SnapEdit,
    pictures: Sequence[bytes],
    designed: bool,
) -> tuple[bool, str]:
    """Apply one edit; returns whether the Snap changed, and what to tell the team when it could not."""
    done, note = False, ""
    words = st.clean_paragraphs(edit.paragraphs)
    if any("asterisks" in p for p in st.snap_problems(edit.snap, words, designer.cfg.limits)):
        words = [st.plain(p) for p in words]
    if words and words != list(snap.paragraphs):
        snap.paragraphs, done = words, True
    if edit.text_at != "keep" and edit.text_at != snap.text_at:
        snap.text_at, done = edit.text_at, True
    if edit.picture == "attached":
        image = pictures[edit.attached - 1] if 1 <= edit.attached <= len(pictures) else None
        if image is None:
            note = f"لم تصلني صورة للسنابة رقم {edit.snap}. أرفقوها في رد هنا مع رقم السنابة."
        elif designer.use_picture(story, snap, image):
            done = True
        else:
            note = f"صورة السنابة رقم {edit.snap} صغيرة على الشاشة الكاملة. أرسلوا نسخة أكبر منها."
    elif edit.picture == "other" and not designed:
        snap.picture, snap.searches = edit.wish or snap.picture, list(edit.searches) or list(snap.searches)
        snap.photo, done = None, True
        note = "أختار الصورة عند التصميم حسب طلبكم."
    elif edit.picture == "other":
        if designer.other_picture(story, snap, edit.wish, edit.searches):
            done = True
        else:
            note = (
                f"أبقيت صورة السنابة رقم {edit.snap}، لأن الصور الأخرى أضعف منها. أرفقوا صورة في رد هنا "
                "مع رقم السنابة وسأضعها مكانها."
            )
    return done, note


def _edit_card(
    story: SnapStory, snap: SnapStorySnap, edit: st.SnapEdit, pictures: Sequence[bytes], cfg: StoryConfig
) -> tuple[bool, str]:
    """As above for a line of one Snap: its pieces keep their number and order, and pictures are logos."""
    done, note = False, ""
    words = st.clean_paragraphs(edit.paragraphs)
    if words and words != list(snap.paragraphs):
        if len(words) == len(snap.paragraphs):
            snap.paragraphs, done = words, True
        else:
            note = "لم أفهم أي سطر تقصدون. اكتبوا السطر كما هو الآن ثم السطر الجديد."
    if edit.picture == "attached":
        image = pictures[edit.attached - 1] if 1 <= edit.attached <= len(pictures) else None
        if image is None:
            return done, "لم يصلني الشعار. أرفقوه في رد هنا."
        note = sc.set_logo(story, image, edit.year, cfg) or note
        done = done or not note
    elif edit.picture == "remove" or edit.new_year:
        note = (
            sc.change_logo(story, edit.year, "" if edit.picture == "remove" else edit.new_year, cfg) or note
        )
        done = done or not note
    elif edit.picture == "other":
        note = "أرفقوا الشعار الذي تريدونه في رد هنا وسأضعه على السنابة."
    return done, note


def prune_story_photos(session: Session, keep_days: int, today: date) -> int:
    """Drop the pictures of stories published more than ``keep_days`` ago; the text stays."""
    old = select(SnapStory.id).where(
        SnapStory.status == "designed", SnapStory.publish_date < today - timedelta(days=keep_days)
    )
    snaps = session.scalars(
        select(SnapStorySnap).where(SnapStorySnap.story_id.in_(old), SnapStorySnap.photo.is_not(None))
    ).all()
    for snap in snaps:
        snap.photo = None
    return len(snaps)
