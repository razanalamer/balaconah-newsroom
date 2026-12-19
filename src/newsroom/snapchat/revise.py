"""Change a post by replying to it in Slack (Razan, 19 Dec 2026: "I asked for an edit and nothing happened").

A team member replies in a post's thread in #balaconah-snapchat, e.g. «عدل الصورة، الشعارات مو واضحة».
The web service reacts 👀 and runs ``newsroom snap revise`` in a child process. That finds the post the
thread belongs to, asks Claude what the reply asks for (new words, the whole picture instead of a crop, or
another photo from the source), re-designs the post in place like «تعديل», and answers in the thread.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Any, Literal

import httpx
import structlog
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from newsroom.config import Config
from newsroom.db.models import SnapPostRow
from newsroom.snapchat import agent as ag
from newsroom.snapchat.photos import PhotoError, fit_photo, prepare_photo

log = structlog.get_logger()


class RevisionPlan(BaseModel):
    is_edit_request: bool = Field(
        description="True only if the reply asks to change this post (its words or its picture). False for "
        "thanks, comments, questions or chat."
    )
    is_praise: bool = Field(
        default=False,
        description="True when the reply is just a compliment or thanks (e.g. حلو، يعطيك العافية، nice).",
    )
    headline: str = Field(
        description="The headline after the change; the current one if not asked to change."
    )
    caption: str = Field(description="The caption after the change; the current one if not asked to change.")
    photo: Literal["keep", "whole", "before_after", "attached", "other"] = Field(
        description="keep = same picture. whole = show the WHOLE current picture uncropped (e.g. logos or "
        "text cut off, 'not clear', 'show all of it'). before_after = a REBRAND (new identity) post: redraw "
        "it in the rebrand template from the source's own logo images, old logo on top, new below, divider "
        "with a chevron. Use it for ANY request about a rebrand post's logos (cut, unclear, wrong, layout). "
        "attached = use the image the team attached AS the post's "
        "photo. other = use a different photo of the story (e.g. 'change the photo', 'wrong person')."
    )
    drop_logo: bool = Field(
        default=False,
        description="True when the team asks to remove the company-logo box (e.g. the photo already shows "
        "the logo, 'no need to repeat the logo').",
    )
    reply: str = Field(description="One short Arabic sentence telling the team what you changed.")


REVISE_RULES = """You are revising ONE Snapchat post that Balaconah's team already has in Slack, following a
team member's reply in its thread. Do exactly what the reply asks and nothing else. Keep the HOW TO WRITE
rules for any new words. If the reply is not a request to change the post, set is_edit_request to false.
REBRAND (new identity) posts: the photo is always the rebrand template (photo before_after) made from the
source's own logos; never "whole", "other" or "attached" for them (an image the team attaches to a rebrand
post is an EXAMPLE of the layout, not content). Their headline is always «اسم الجهة» تكشف عن هويتها الجديدة
(يكشف عن هويته for a masculine name), and they have no company-logo box (drop_logo true).
Never claim in reply a change you did not make."""


class RevisionError(Exception):
    """Told to the team in the thread, in Arabic."""


def revision_prompt(
    row: SnapPostRow, request: str, attached: Sequence[bytes] = ()
) -> str | list[dict[str, Any]]:
    """The post, the reply, and (as images, so Claude can see an example layout) what the reply attached."""
    text = (
        f"CURRENT POST\nheadline: {row.headline}\ncaption: {row.caption}\n"
        f"company logo box: {'yes' if row.company_logo else 'no'}\n"
        f"source: {', '.join(row.source_urls or [])}\n\n"
        f"THE TEAM'S REPLY IN THE POST'S THREAD:\n{request}"
        + (f"\n\nThe reply attached {len(attached)} image(s), shown above." if attached else "")
    )
    if not attached:
        return text
    blocks: list[dict[str, Any]] = []
    if row.photo:
        blocks += [{"type": "text", "text": "The post's current photo:"}, _image(row.photo)]
    blocks += [_image(a) for a in attached[:2]]
    return [*blocks, {"type": "text", "text": text}]


def _image(data: bytes) -> dict[str, Any]:
    import base64

    from newsroom.snapchat.photos import preview_jpeg

    b64 = base64.standard_b64encode(preview_jpeg(data)).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}


def post_in_thread(
    session: Session, channel: str, thread_ts: str, thread: Sequence[str]
) -> SnapPostRow | None:
    """The post a thread belongs to: the thread's own post, or the newest post the bot left inside it
    (a suggestion's post is a reply under the suggested link)."""
    ts = [thread_ts, *thread]
    rows = session.scalars(
        select(SnapPostRow)
        .where(SnapPostRow.slack_channel == channel, SnapPostRow.slack_ts.in_(ts))
        .order_by(SnapPostRow.slack_ts.desc())
    ).all()
    return rows[0] if rows else None


def revise_post(
    session: Session,
    config: Config,
    opts: ag.AgentOpts,
    deps: ag.AgentDeps,
    row: SnapPostRow,
    request: str,
    attached: Sequence[bytes] = (),
) -> RevisionPlan:
    """Work out and apply the change to the row's words and photo (rendering and Slack come after)."""
    snap_editorial = ag._snapchat_yaml().get("editorial") or {}
    plan = deps.llm.parse(
        agent="snapchat_editor",
        system=[ag.system_prompt(config.editorial_profile, snap_editorial, opts.examples), REVISE_RULES],
        user=revision_prompt(row, request, attached),
        output_model=RevisionPlan,
        session=session,
        run_id=None,
    )
    if not plan.is_edit_request:
        return plan
    if plan.photo == "whole":
        if row.photo is None:
            raise RevisionError("انتهت مدة حفظ الصورة الأصلية لهذا المنشور. ارفع الصورة من «تعديل».")
        row.photo, _ = prepare_photo(fit_photo(row.photo), max_upscale=opts.max_photo_upscale)
    elif plan.photo == "before_after":
        row.photo = rebrand_from_source(session, deps, row)
        plan.drop_logo = True
    elif plan.photo == "attached":
        if not attached:
            raise RevisionError("لم أجد صورة مرفقة في ردّك. أرفق الصورة مع الرد نفسه.")
        row.photo, _ = prepare_photo(attached[0], max_upscale=opts.max_photo_upscale)
    elif plan.photo == "other":
        row.photo = other_photo(session, deps, row, plan)
    if plan.drop_logo:
        row.company_logo = None
    row.headline, row.caption = plan.headline.strip(), plan.caption.strip()
    return plan


def rebrand_from_source(session: Session, deps: ag.AgentDeps, row: SnapPostRow) -> bytes:
    """Redraw the rebrand template from the SOURCE's images (never from the post's current photo, which is
    already our own design, and never from an attached example): the logos stay the source's own."""
    from newsroom.snapchat.rebrand import RebrandError, rebrand_photo
    from newsroom.snapchat.suggest import read_source

    if not row.source_urls:
        raise RevisionError("لا أعرف مصدر هذا الخبر لآخذ منه الشعارين. ارفع صورة الشعارين من «تعديل».")
    try:
        src = read_source(row.source_urls[0], deps.http)
        photo, _ = prepare_photo(rebrand_photo(src.photo_urls, deps.http, deps.llm, session))
    except httpx.HTTPError as exc:
        raise RevisionError("تعذّر فتح مصدر الخبر لآخذ منه الشعارين.") from exc
    except (RebrandError, PhotoError) as exc:
        raise RevisionError(f"{exc} أرسل صورة فيها الشعاران القديم والجديد كما هما من «تعديل».") from exc
    return photo


def other_photo(session: Session, deps: ag.AgentDeps, row: SnapPostRow, plan: RevisionPlan) -> bytes:
    from newsroom.snapchat.suggest import read_source

    if not row.source_urls:
        raise RevisionError("لا أعرف مصدر هذا الخبر لأبحث عن صورة أخرى. ارفع الصورة من «تعديل».")
    try:
        src = read_source(row.source_urls[0], deps.http)
    except httpx.HTTPError as exc:
        raise RevisionError("تعذّر فتح مصدر الخبر لأبحث عن صورة أخرى. ارفع الصورة من «تعديل».") from exc
    check = partial(ag.photo_rejected, deps.llm, session, headline=plan.headline, caption=plan.caption)
    current = row.photo

    def reject(photo: bytes) -> bool:
        return photo == current or check(photo)

    got = ag.best_photo(src.photo_urls, deps.http, 2.0, reject=reject)
    if got is None:
        raise RevisionError("لم أجد صورة أخرى مناسبة في مصدر الخبر. ارفع الصورة التي تريدها من «تعديل».")
    return got[0]


def thread_ts_list(client: Any, channel: str, thread_ts: str) -> list[str]:
    resp = client.conversations_replies(channel=channel, ts=thread_ts, limit=100)
    return [str(m["ts"]) for m in resp.get("messages") or [] if m.get("bot_id")]
