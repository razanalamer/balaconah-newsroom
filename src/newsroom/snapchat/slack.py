"""Send Snapchat posts to Slack and re-render them from the «تعديل» window.

Follows the Slack mock-up Razan approved on 18 Dec 2026: one intro message per send, then one message per
post with its number, headline, caption, the designed image, a source line, and the buttons «تعديل»,
«تحميل الصورة», «✅ نُشر» and «✖️ لن يُنشر» (the team's decision, 19 Dec 2026; the story agent learns from
it). «تعديل» opens a window with the headline, caption, a new photo, a new logo and the decision.

Block rendering is pure and unit-tested. Network work (Slack, photo downloads) goes through small
functions that take their clients as arguments, so tests can pass fakes.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from sqlalchemy.orm import Session

from newsroom.db.models import SnapPostRow
from newsroom.snapchat.copydesk import house_style
from newsroom.snapchat.design import SnapPost, build_html, load_settings, render_png
from newsroom.snapchat.fetch import CappedClient
from newsroom.snapchat.photos import UPLOAD_UPSCALE, PhotoError, prepare_logo, prepare_photo

log = structlog.get_logger()

EDIT_ACTION = "snap_edit"
DOWNLOAD_ACTION = "snap_download"
UPLOAD_FILETYPES = ("jpg", "jpeg", "png", "webp")
EDIT_CALLBACK = "snap_edit_submit"
# The team's decision on each post (Razan, 19 Dec 2026): one tap for «نُشر», a short form for «لن يُنشر».
PUBLISH_ACTION = "snap_published"
REJECT_ACTION = "snap_rejected"
UNDO_ACTION = "snap_undo_decision"
REJECT_CALLBACK = "snap_reject_submit"
PUBLISHED, REJECTED = "published", "rejected"
REASONS = {
    "off_scope": "الخبر خارج اهتمامنا",
    "old": "الخبر قديم أو منشور سابقًا",
    "design": "الصورة أو التصميم غير مناسب",
    "other": "سبب آخر",
}
MAX_NOTE = 300
RLM = "\u200f"  # keeps Arabic lines right-aligned in Slack even when they start with a number

AR_WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
AR_MONTHS = [
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]  # fmt: skip
SLOT_NAMES = {"06:00": "الصباح", "18:00": "المساء"}

# Copy limits for the edit window (Razan: headline about two lines, caption one sentence).
MAX_HEADLINE = 90
MAX_CAPTION = 160


def day_label(d: date) -> str:
    """«الجمعة 18 ديسمبر»: Western numerals, as in the design system and the approved mock-up."""
    return f"{AR_WEEKDAYS[d.weekday()]} {d.day} {AR_MONTHS[d.month - 1]}"


def slot_label(slot: str) -> str:
    return SLOT_NAMES.get(slot, slot)


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _rtl(text: str) -> str:
    return "\n".join(RLM + line if line else line for line in text.split("\n"))


def _domain(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host.removeprefix("www.") or url


def _count_posts(n: int) -> str:
    """«N منشورًا جاهزًا» in correct Arabic counting grammar for any N."""
    if n == 1:
        return "منشور واحد جاهز"
    if n == 2:
        return "منشوران جاهزان"
    if 3 <= n % 100 <= 10:
        return f"{n} منشورات جاهزة"
    return f"{n} منشورًا جاهزًا"


def render_intro(send_date: date, slot: str, total: int) -> tuple[str, list[dict[str, Any]]]:
    title = f"سناب بلكونة · {day_label(send_date)} · {slot_label(slot)}"
    body = f"{_count_posts(total)} للنشر، تصلكم بالترتيب في الرسائل التالية."
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": _rtl(f"*{_esc(title)}*\n{_esc(body)}")}}]
    return title, blocks


def render_post_blocks(
    row_id: int,
    position: int,
    total: int,
    headline: str,
    caption: str,
    source: str,
    source_urls: Sequence[str],
    file_id: str,
    permalink: str,
    edited_by: str | None = None,
    decision: str | None = None,
    decision_reason: str | None = None,
    decided_by: str | None = None,
    suggested_by: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    title = headline if suggested_by else f"{position} من {total} · {headline}"
    text = f"*{_esc(title)}*" + (f"\n{_esc(caption)}" if caption else "")
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": _rtl(text)}},
        {"type": "image", "slack_file": {"id": file_id}, "alt_text": headline[:2000]},
    ]
    credits = [f"<{u}|{_esc(_domain(u))}>" for u in source_urls[:3]] or ([_esc(source)] if source else [])
    context = []
    if credits:
        context.append("المصدر: " + " · ".join(credits))
    if suggested_by:
        context.append(f"اقتراح من <@{suggested_by}>")
    if edited_by:
        context.append(f"عُدّل بواسطة <@{edited_by}>")
    if context:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _rtl("\n".join(context))}]})
    if decision:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _rtl(decision_line(decision, decision_reason, decided_by)),
                },
            }
        )

    def button(action: str, label: str, style: str | None = None, **extra: str) -> dict[str, Any]:
        b: dict[str, Any] = {
            "type": "button",
            "action_id": action,
            "text": {"type": "plain_text", "text": label},
        }
        if style:
            b["style"] = style
        if "url" not in extra:
            b["value"] = str(row_id)
        return b | extra

    elements = [button(EDIT_ACTION, "تعديل"), button(DOWNLOAD_ACTION, "تحميل الصورة", url=permalink)]
    if decision:
        elements.append(button(UNDO_ACTION, "تراجع"))
    else:
        elements += [
            button(PUBLISH_ACTION, "✅ نُشر", "primary"),
            button(REJECT_ACTION, "✖️ لن يُنشر", "danger"),
        ]
    blocks.append({"type": "actions", "elements": elements})
    return title, blocks


def decision_line(decision: str, reason: str | None, user: str | None) -> str:
    """«✅ نُشر · سجّله @رزان» or «✖️ لن يُنشر (الخبر خارج اهتمامنا) · سجّله @رزان»."""
    if decision == PUBLISHED:
        text = "✅ نُشر"
    else:
        text = "✖️ لن يُنشر" + (f" ({REASONS[reason]})" if reason in REASONS else "")
    return text + (f" · سجّله <@{user}>" if user else "")


def permalink_from_blocks(blocks: Sequence[dict[str, Any]]) -> str:
    """The image link kept on the «تحميل الصورة» button, so a message can be redrawn without new uploads."""
    for block in blocks:
        for el in block.get("elements") or []:
            if isinstance(el, dict) and el.get("action_id") == DOWNLOAD_ACTION:
                return str(el.get("url") or "")
    return ""


def _reason_options() -> list[dict[str, Any]]:
    return [{"text": {"type": "plain_text", "text": t}, "value": k} for k, t in REASONS.items()]


def reject_modal(row: SnapPostRow, channel: str, permalink: str) -> dict[str, Any]:
    """The short «لماذا لن يُنشر؟» form (both fields optional; approved mock-up, 19 Dec 2026)."""
    return {
        "type": "modal",
        "callback_id": REJECT_CALLBACK,
        "private_metadata": json.dumps({"id": row.id, "channel": channel, "permalink": permalink}),
        "title": {"type": "plain_text", "text": "لماذا لن يُنشر؟"},
        "submit": {"type": "plain_text", "text": "حفظ"},
        "close": {"type": "plain_text", "text": "إلغاء"},
        "blocks": [
            {
                "type": "input",
                "block_id": "reason",
                "optional": True,
                "label": {"type": "plain_text", "text": "السبب (اختياري)"},
                "element": {"type": "radio_buttons", "action_id": "value", "options": _reason_options()},
            },
            {
                "type": "input",
                "block_id": "note",
                "optional": True,
                "label": {"type": "plain_text", "text": "ملاحظة (اختياري)"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "value",
                    "max_length": MAX_NOTE,
                    "placeholder": {"type": "plain_text", "text": "مثال: لا نغطي أخبار العقار"},
                },
            },
        ],
    }


@dataclass
class DecisionRequest:
    row_id: int
    channel: str
    user: str
    decision: str | None  # None clears it («تراجع»)
    reason: str | None = None
    note: str | None = None
    permalink: str = ""


def parse_reject(view: dict[str, Any], user: str) -> DecisionRequest:
    meta = json.loads(view["private_metadata"])
    values = view["state"]["values"]
    picked = (values.get("reason", {}).get("value", {}) or {}).get("selected_option") or {}
    note = str((values.get("note", {}).get("value", {}) or {}).get("value") or "").strip()
    return DecisionRequest(
        row_id=int(meta["id"]),
        channel=str(meta["channel"]),
        user=user,
        decision=REJECTED,
        reason=str(picked["value"]) if picked.get("value") in REASONS else None,
        note=note[:MAX_NOTE] or None,
        permalink=str(meta.get("permalink") or ""),
    )


def record_decision(row: SnapPostRow, req: DecisionRequest, now: datetime) -> None:
    row.decision = req.decision
    row.decision_reason = req.reason if req.decision == REJECTED else None
    row.decision_note = req.note if req.decision == REJECTED else None
    row.decided_by = req.user if req.decision else None
    row.decided_at = now if req.decision else None


def apply_decision(session: Session, client: WebClient, req: DecisionRequest, now: datetime) -> SnapPostRow:
    """Save the decision and redraw the post's message (same image, new status line and buttons)."""
    row = session.get(SnapPostRow, req.row_id)
    if row is None or not row.slack_ts or not row.slack_file_id:
        raise PhotoError("لم أجد هذا المنشور. ربما حُذف من قاعدة البيانات.")
    record_decision(row, req, now)
    session.flush()
    fallback, blocks = _post_blocks(row, row.slack_file_id, req.permalink)
    client.chat_update(
        channel=row.slack_channel or req.channel, ts=row.slack_ts, text=fallback, blocks=blocks
    )
    log.info("snap.decision", row=row.id, decision=req.decision, reason=req.reason, user=req.user)
    return row


def edit_modal(row: SnapPostRow, channel: str) -> dict[str, Any]:
    """The «تعديل» window, pre-filled with the post's current words (approved mock-up)."""

    def text_input(
        block_id: str, label: str, initial: str, hint: str, multiline: bool = False, optional: bool = False
    ) -> dict[str, Any]:
        element: dict[str, Any] = {"type": "plain_text_input", "action_id": "value", "multiline": multiline}
        if initial:
            element["initial_value"] = initial
        return {
            "type": "input",
            "block_id": block_id,
            "optional": optional,
            "label": {"type": "plain_text", "text": label},
            "hint": {"type": "plain_text", "text": hint},
            "element": element,
        }

    def file_input(block_id: str, label: str, hint: str) -> dict[str, Any]:
        return {
            "type": "input",
            "block_id": block_id,
            "optional": True,
            "label": {"type": "plain_text", "text": label},
            "hint": {"type": "plain_text", "text": hint},
            "element": {
                "type": "file_input",
                "action_id": "value",
                "filetypes": list(UPLOAD_FILETYPES),
                "max_files": 1,
            },
        }

    return {
        "type": "modal",
        "callback_id": EDIT_CALLBACK,
        "private_metadata": json.dumps({"id": row.id, "channel": channel}),
        "title": {"type": "plain_text", "text": f"تعديل المنشور {row.position}"[:24]},
        "submit": {"type": "plain_text", "text": "حفظ وإعادة التصميم"},
        "close": {"type": "plain_text", "text": "إلغاء"},
        "blocks": [
            text_input("headline", "العنوان", row.headline, "سطران كحد أقصى"),
            text_input("caption", "الوصف", row.caption, "جملة واحدة", multiline=True, optional=True),
            file_input("photo", "صورة جديدة (اختياري)", "ارفع صورة JPG أو PNG بدقة عالية"),
            file_input("logo", "شعار الشركة (اختياري)", "ارفع الشعار بصيغة PNG أو JPG"),
            radio_input("decision", "هل نُشر؟", DECISION_CHOICES, row.decision or "none"),
            radio_input("reason", "إن لم يُنشر، لماذا؟ (اختياري)", REASONS, row.decision_reason),
        ],
    }


DECISION_CHOICES = {"none": "لم نقرّر بعد", PUBLISHED: "✅ نُشر", REJECTED: "✖️ لن يُنشر"}


def radio_input(block_id: str, label: str, choices: dict[str, str], initial: str | None) -> dict[str, Any]:
    options = [{"text": {"type": "plain_text", "text": t}, "value": k} for k, t in choices.items()]
    element: dict[str, Any] = {"type": "radio_buttons", "action_id": "value", "options": options}
    if initial in choices:
        element["initial_option"] = next(o for o in options if o["value"] == initial)
    return {
        "type": "input",
        "block_id": block_id,
        "optional": True,
        "label": {"type": "plain_text", "text": label},
        "element": element,
    }


@dataclass
class EditRequest:
    row_id: int
    channel: str
    user: str
    headline: str
    caption: str
    photo_file: str | None = None  # url_private_download of a file uploaded in the window
    logo_file: str | None = None
    decision: str | None = None  # published | rejected | None (not decided)
    reason: str | None = None
    errors: dict[str, str] = field(default_factory=dict)


def parse_submission(view: dict[str, Any], user: str) -> EditRequest:
    """Read the window's fields; ``errors`` maps a block to an Arabic message shown under it."""
    meta = json.loads(view["private_metadata"])
    values = view["state"]["values"]

    def uploaded(block: str) -> str | None:
        files = (values.get(block, {}).get("value", {}) or {}).get("files") or []
        if not files:
            return None
        f = files[0]
        return str(f.get("url_private_download") or f.get("url_private") or "") or None

    def get(block: str) -> str:
        return str((values.get(block, {}).get("value", {}) or {}).get("value") or "").strip()

    def picked(block: str) -> str | None:
        option = (values.get(block, {}).get("value", {}) or {}).get("selected_option") or {}
        return str(option["value"]) if option.get("value") else None

    req = EditRequest(
        row_id=int(meta["id"]),
        channel=str(meta["channel"]),
        user=user,
        headline=" ".join(get("headline").split()),
        caption=" ".join(get("caption").split()),
        photo_file=uploaded("photo"),
        logo_file=uploaded("logo"),
        decision=d if (d := picked("decision")) in (PUBLISHED, REJECTED) else None,
        reason=r if (r := picked("reason")) in REASONS else None,
    )
    if not req.headline:
        req.errors["headline"] = "العنوان مطلوب."
    elif len(req.headline) > MAX_HEADLINE:
        req.errors["headline"] = f"العنوان طويل ({len(req.headline)} حرفًا). الحد {MAX_HEADLINE} حرفًا تقريبًا."
    if len(req.caption) > MAX_CAPTION:
        req.errors["caption"] = (
            f"الوصف طويل ({len(req.caption)} حرفًا). جملة واحدة لا تتجاوز {MAX_CAPTION} حرفًا."
        )
    return req


# ── Rendering and Slack calls ────────────────────────────────────────────────────────────────────────


def render_row_png(row: SnapPostRow, out: Path) -> Path:
    """Design the post from the row's words and stored photo/logo bytes."""
    if row.photo is None:
        raise PhotoError(
            "انتهت مدة حفظ الصورة الأصلية لهذا المنشور. ارفع صورة جديدة من «تعديل» لإعادة التصميم."
        )
    work = Path(tempfile.mkdtemp(prefix="snap-"))
    photo = work / "photo.jpg"
    photo.write_bytes(row.photo)
    logo = None
    if row.company_logo:
        logo = work / "logo.png"
        logo.write_bytes(row.company_logo)
    post = SnapPost(
        headline=row.headline,
        caption=row.caption,
        source=row.source,
        published=row.send_date,
        photo=photo,
        company_logo=logo,
    )
    return render_png(build_html(post, row.template), out)


def upload_png(client: WebClient, png: Path, title: str) -> tuple[str, str]:
    """Upload the designed image (not shared to a channel yet); returns (file ID, permalink)."""
    resp = client.files_upload_v2(file=str(png), filename=png.name, title=title[:250])
    info = resp["file"]
    return str(info["id"]), str(info.get("permalink") or info.get("url_private") or "")


def reply_with_design(client: WebClient, row: SnapPostRow, channel: str, thread_ts: str, text: str) -> None:
    """Post the re-designed image as a reply in the thread where it was asked for (Razan, 19 Dec 2026:
    "send the new post as a reply to my note"), besides updating the original message."""
    with tempfile.TemporaryDirectory(prefix="snap-reply-") as tmp:
        png = render_row_png(row, Path(tmp) / f"{row.send_date:%Y%m%d}-{row.slot[:2]}-{row.position:02d}.png")
        client.files_upload_v2(
            channel=channel,
            thread_ts=thread_ts,
            file=str(png),
            filename=png.name,
            title=row.headline[:250],
            initial_comment=house_style(text),
        )


# When a post is fixed by hand after Razan points out a mistake, the bot's reply in the post's thread opens
# with an apology (Razan, 22 Dec 2026: "when fixing the design after instructed in claude, the bot should
# apologize").
APOLOGIES = (
    "نعتذر عن الخطأ، جالسين نتعلم ونتطور مع الوقت، تفضلوا هذا التصميم المعدل.",
    "نعتذر عن الخطأ، وهذا التصميم بعد التعديل.",
    "آسفين على الخطأ، تفضلوا النسخة المعدلة.",
    "نعتذر، فاتتنا هذي، وهذا التصميم المعدل.",
)  # Razan, 22 Dec 2026: the apology doesn't have to be one fixed wording
APOLOGY = APOLOGIES[0]


def apologise_with_design(client: WebClient, row: SnapPostRow, thread_ts: str, note: str = "") -> None:
    """Post the corrected design under the post's thread, opening with the apology."""
    text = random.choice(APOLOGIES) + (f" {note.strip()}" if note.strip() else "")
    reply_with_design(client, row, row.slack_channel or "", thread_ts, text)


def _with_file_retry(call: Callable[[], Any], attempts: int = 6, wait: float = 2.0) -> Any:
    """Slack needs a moment to process a new upload before a message can show it."""
    for i in range(attempts):
        try:
            return call()
        except SlackApiError as exc:
            if (
                exc.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}
                or i == attempts - 1
            ):
                raise
            time.sleep(wait)
    return None


def _post_message(client: WebClient, channel: str, text: str, blocks: list[dict[str, Any]]) -> Any:
    return client.chat_postMessage(
        channel=channel, text=text, blocks=blocks, unfurl_links=False, unfurl_media=False
    )


def _post_blocks(row: SnapPostRow, file_id: str, permalink: str) -> tuple[str, list[dict[str, Any]]]:
    return render_post_blocks(
        row.id,
        row.position,
        row.total,
        row.headline,
        row.caption,
        row.source,
        row.source_urls,
        file_id,
        permalink,
        row.edited_by,
        row.decision,
        row.decision_reason,
        row.decided_by,
        row.suggested_by,
    )


@dataclass
class OutgoingPost:
    """One post to send: words plus raw photo and logo bytes (prepared and checked here)."""

    headline: str
    caption: str
    photo: bytes
    company_logo: bytes | None = None
    source: str = ""
    source_urls: list[str] = field(default_factory=list)
    note: str = ""  # what the post still needs from the team, said in its thread (design agent, A42)


def resolve_channel(override: str | None) -> str:
    return (override or load_settings().slack.channel).lstrip("#")


def post_note(client: WebClient, channel: str, thread_ts: str, note: str) -> None:
    """Tell the team, in the post's thread, what it still needs (e.g. a picture). The post is already out,
    so a note that fails to send never stops the batch."""
    try:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=house_style(note))
    except Exception as exc:  # noqa: BLE001
        log.warning("snap.note_failed", ts=thread_ts, error=str(exc)[:200])


def send_alert_text(slot: str) -> str:
    when = "الصباح" if slot < "12:00" else "المساء"
    return f"⚠️ نعتذر، تعطّل إرسال منشورات سناب لفترة {when} اليوم، ونحتاج مراجعة السبب."


def post_send_alert(client: WebClient, channel: str, slot: str) -> None:
    """Tell the channel once that today's send for ``slot`` failed. Never raises."""
    text = send_alert_text(slot)
    try:
        history = client.conversations_history(channel=channel, oldest=f"{time.time() - 6 * 3600:.6f}")
        if any(m.get("bot_id") and m.get("text") == text for m in history.get("messages") or []):
            return
    except Exception as exc:  # noqa: BLE001 - better twice than never
        log.warning("snap.alert.history_failed", error=str(exc)[:200])
    try:
        client.chat_postMessage(channel=channel, text=text)
    except Exception as exc:  # noqa: BLE001
        log.error("snap.alert.failed", slot=slot, error=str(exc)[:200])


def send_posts(
    session: Session,
    client: WebClient,
    channel: str,
    posts: Sequence[OutgoingPost],
    send_date: date,
    slot: str,
    template: str | None = None,
) -> list[SnapPostRow]:
    """Check every photo, design every post, then post the intro and one message per post.

    Photos are checked first, so a low-quality photo stops the send before anything reaches Slack.
    """
    template = template or load_settings().templates[0]
    prepared = []
    for n, p in enumerate(posts, start=1):
        try:
            photo, info = prepare_photo(p.photo)
            logo = prepare_logo(p.company_logo) if p.company_logo else None
        except PhotoError as exc:
            raise PhotoError(f"المنشور {n} («{p.headline[:40]}»): {exc}") from exc
        if any(info.trimmed):
            log.info("snap.photo_trimmed", position=n, trimmed=info.trimmed)
        prepared.append((p, photo, logo))

    total = len(prepared)
    rows: list[SnapPostRow] = []
    for n, (p, photo, logo) in enumerate(prepared, start=1):
        row = SnapPostRow(
            send_date=send_date,
            slot=slot,
            position=n,
            total=total,
            headline=p.headline,
            caption=p.caption,
            source=p.source,
            source_urls=list(p.source_urls),
            template=template,
            photo=photo,
            company_logo=logo,
            slack_channel=channel,
        )
        session.add(row)
        rows.append(row)
    session.flush()  # assigns IDs for the «تعديل» buttons

    with tempfile.TemporaryDirectory(prefix="snap-send-") as tmp:
        pngs = [
            render_row_png(r, Path(tmp) / f"{send_date:%Y%m%d}-{slot[:2]}-{r.position:02d}.png") for r in rows
        ]
        text, blocks = render_intro(send_date, slot, total)
        client.chat_postMessage(channel=channel, text=text, blocks=blocks, unfurl_links=False)
        for (p, _, _), row, png in zip(prepared, rows, pngs, strict=True):
            file_id, permalink = upload_png(client, png, row.headline)
            fallback, post_blocks = _post_blocks(row, file_id, permalink)
            resp = _with_file_retry(partial(_post_message, client, channel, fallback, post_blocks))
            row.slack_ts = str(resp["ts"])
            row.slack_channel = str(resp["channel"])
            row.slack_file_id = file_id
            session.flush()
            log.info("snap.posted", position=row.position, ts=row.slack_ts)
            if p.note:
                post_note(client, row.slack_channel, row.slack_ts, p.note)
    return rows


SUGGEST_SLOT = "suggest"


def send_suggestion(
    session: Session,
    client: WebClient,
    channel: str,
    thread_ts: str,
    post: OutgoingPost,
    user: str,
    send_date: date,
    template: str | None = None,
) -> SnapPostRow:
    """Design a team-suggested story and post it as a reply under the link (Razan, 19 Dec 2026)."""
    from sqlalchemy import func, select

    photo, _ = prepare_photo(post.photo)
    logo = prepare_logo(post.company_logo) if post.company_logo else None
    last = session.scalar(
        select(func.max(SnapPostRow.position)).where(
            SnapPostRow.send_date == send_date, SnapPostRow.slot == SUGGEST_SLOT
        )
    )
    n = int(last or 0) + 1
    row = SnapPostRow(
        send_date=send_date,
        slot=SUGGEST_SLOT,
        position=n,
        total=n,
        headline=post.headline,
        caption=post.caption,
        source=post.source,
        source_urls=list(post.source_urls),
        template=template or load_settings().templates[0],
        photo=photo,
        company_logo=logo,
        slack_channel=channel,
        suggested_by=user,
    )
    session.add(row)
    session.flush()
    with tempfile.TemporaryDirectory(prefix="snap-suggest-") as tmp:
        png = render_row_png(row, Path(tmp) / f"{send_date:%Y%m%d}-suggest-{n:02d}.png")
        file_id, permalink = upload_png(client, png, row.headline)
    fallback, blocks = _post_blocks(row, file_id, permalink)
    resp = _with_file_retry(
        partial(
            client.chat_postMessage,
            channel=channel,
            thread_ts=thread_ts,
            text=fallback,
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
    )
    row.slack_ts, row.slack_channel, row.slack_file_id = str(resp["ts"]), str(resp["channel"]), file_id
    session.flush()
    log.info("snap.suggestion_posted", row=row.id, user=user)
    if post.note:
        post_note(client, channel, thread_ts, post.note)
    return row


def fetch_bytes(url: str, http: httpx.Client) -> bytes:
    try:
        resp = http.get(url, follow_redirects=True, timeout=20.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise PhotoError("تعذّر تحميل الرابط. تأكد أنه رابط مباشر لملف صورة ومتاح للعامة.") from exc
    return resp.content


def fetch_slack_file(url: str, token: str, http: httpx.Client) -> bytes:
    """Download a file someone uploaded in the «تعديل» window (needs the files:read scope)."""
    try:
        resp = http.get(
            url, headers={"Authorization": f"Bearer {token}"}, follow_redirects=True, timeout=60.0
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise PhotoError("تعذّر تحميل الملف المرفوع من Slack. حاول رفعه مرة أخرى.") from exc
    if resp.headers.get("content-type", "").startswith("text/html"):
        # Slack answers a missing scope with its sign-in page, not an error code
        raise PhotoError("لا يملك التطبيق صلاحية قراءة الملفات المرفوعة (files:read).")
    return resp.content


def apply_edit(
    session: Session, client: WebClient, req: EditRequest, http: httpx.Client | None = None
) -> SnapPostRow:
    """Save the new words (and photo/logo), re-design the post and replace the image in its message."""
    row = session.get(SnapPostRow, req.row_id)
    if row is None or not row.slack_ts:
        raise PhotoError("لم أجد هذا المنشور. ربما حُذف من قاعدة البيانات.")
    if row.first_headline is None:  # keep the first version («رجع لي أول نسخة», 0007)
        row.first_headline, row.first_caption = row.headline, row.caption
        row.first_photo, row.first_logo = row.photo, row.company_logo
    own_http = http is None
    http = http or CappedClient(headers={"User-Agent": "BalaconahNewsroom/1.0"})
    try:
        token = str(getattr(client, "token", "") or "")
        if req.photo_file:
            row.photo, _ = prepare_photo(
                fetch_slack_file(req.photo_file, token, http), max_upscale=UPLOAD_UPSCALE
            )
        if req.logo_file:
            row.company_logo = prepare_logo(fetch_slack_file(req.logo_file, token, http))
    finally:
        if own_http:
            http.close()
    row.headline, row.caption, row.edited_by = req.headline, req.caption, req.user
    if (req.decision, req.reason if req.decision == REJECTED else None) != (
        row.decision,
        row.decision_reason,
    ):
        decision = DecisionRequest(req.row_id, req.channel, req.user, req.decision, req.reason)
        decision.note = row.decision_note if req.decision == REJECTED else None
        record_decision(row, decision, datetime.now(UTC))
    old_file = row.slack_file_id
    with tempfile.TemporaryDirectory(prefix="snap-edit-") as tmp:
        png = render_row_png(row, Path(tmp) / f"{row.send_date:%Y%m%d}-{row.slot[:2]}-{row.position:02d}.png")
        file_id, permalink = upload_png(client, png, row.headline)
    fallback, blocks = _post_blocks(row, file_id, permalink)
    channel, ts = row.slack_channel or req.channel, str(row.slack_ts)
    _with_file_retry(partial(client.chat_update, channel=channel, ts=ts, text=fallback, blocks=blocks))
    row.slack_file_id = file_id
    session.flush()
    if old_file:
        try:
            client.files_delete(file=old_file)
        except SlackApiError as exc:  # the old image is only clutter; never fail the edit for it
            log.warning("snap.old_file_not_deleted", error=exc.response.get("error"))
    log.info("snap.edited", row=row.id, user=req.user)
    return row


def prune_photos(session: Session, keep_days: int, now: datetime) -> int:
    """Drop photo/logo bytes older than ``keep_days``; returns how many posts were pruned."""
    from datetime import timedelta

    from sqlalchemy import update

    cutoff = (now - timedelta(days=keep_days)).date()
    result = session.execute(
        update(SnapPostRow)
        .where(SnapPostRow.send_date < cutoff, SnapPostRow.photo.is_not(None))
        .values(photo=None, company_logo=None)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
