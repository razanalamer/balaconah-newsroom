"""Change a post by replying to it in Slack (Razan, 19 Dec 2026: "I asked for an edit and nothing happened").

A team member replies in a post's thread in #balaconah-snapchat, e.g. «عدل الصورة، الشعارات مو واضحة».
The web service reacts 👀 and runs ``newsroom snap revise`` in a child process. That finds the post the
thread belongs to, asks Claude what the reply asks for (new words, the whole picture instead of a crop, or
another photo from the source), re-designs the post in place like «تعديل», and answers in the thread.
"""

from __future__ import annotations

import contextlib
import html
import io
import re
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal

import httpx
import structlog
from PIL import Image, ImageFilter, ImageOps
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr
from sqlalchemy import select
from sqlalchemy.orm import Session

from newsroom.config import Config
from newsroom.db.models import SnapPostRow
from newsroom.snapchat import agent as ag
from newsroom.snapchat.copydesk import house_style, sharpen
from newsroom.snapchat.designer import CARD_MAX_H, CARD_MAX_W, NOTE_REBRAND, Brief, Designer
from newsroom.snapchat.photos import (
    PHOTO_H,
    PHOTO_W,
    SNAP_SAFE_TOP,
    PhotoError,
    big_logo,
    is_big_logo,
    is_soft,
    logo_row,
    logo_row_count,
    logos_card,
    looks_same,
    mark_framed,
    normal_logo,
    plain_background,
    prepare_logo,
    prepare_photo,
    without_tile,
)

log = structlog.get_logger()


def _all_required(schema: dict[str, Any]) -> None:
    """Ask Claude for every field. The API refuses a schema with many optional fields ("Schema is too
    complex"): with 15 of them every thread reply failed (28 Dec 2026). The defaults stay for the code."""
    schema["required"] = list(schema["properties"])


class LogoWish(BaseModel):
    model_config = ConfigDict(json_schema_extra=_all_required)

    name: str = Field(description="The company's or club's best-known English name, e.g. 'Al Nassr FC'.")
    domain: str = Field(default="", description="Its website domain, e.g. 'alnassr.sa'; empty if unsure.")
    picture: int = Field(
        default=0,
        description="The number of the team's picture that IS this logo (a logo file they sent); 0 = none.",
    )


class RevisionPlan(BaseModel):
    model_config = ConfigDict(json_schema_extra=_all_required)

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
    rewrite: bool = Field(
        default=False,
        description="True when the team says the WORDING is weak, unclear, boring or heavy without giving "
        "the words they want («الصياغة ضعيفة», «العنوان مو واضح», «خله جذاب»). The post is then rewritten "
        "from its source. False when they give the exact words.",
    )
    photo: Literal[
        "keep", "whole", "before_after", "attached", "first", "other", "logos", "other_or_logos"
    ] = Field(
        description="keep = same picture. whole = show the WHOLE current picture uncropped (e.g. logos or "
        "text cut off, 'not clear', 'show all of it'). before_after = a REBRAND (new identity) post: redraw "
        "it in the rebrand template from the source's own logo images, old logo on top, new below, divider "
        "with a chevron. Use it for ANY request about a rebrand post's logos (cut, unclear, wrong, layout). "
        "attached = use an image the team attached (in this reply, or earlier in the thread when they "
        "say so) AS the post's photo; never just because an image was attached earlier. first = go back to "
        "the post's FIRST version (e.g. «رجع أول نسخة», 'undo all'). other = use a different photo of the "
        "story (e.g. 'change the photo', 'wrong person', «ابحث»). logos = the logos named in ``logos`` "
        "take the place of the photo, big, with no logo box («حط شعارات الوكالات بدل الصورة»). "
        "other_or_logos = the team asks for another photo OR a logo, whichever is found («صورة ثانية أو "
        "شعار الوزارة»): as other, with that logo named in ``logos``."
    )
    picture: int = Field(
        default=0,
        description="For photo 'attached': the number of the team's picture to use, as labelled above "
        "(«الصورة الثانية» after a reply with two pictures = the second picture of THAT reply). 0 = none.",
    )
    enlarge: bool = Field(
        default=False,
        description="True when the team wants the picture shown BIGGER («كبر الصورة», 'zoom in'). When the "
        "post's current photo is one of the team's pictures, also set photo 'attached' and its number.",
    )
    no_text: bool = Field(
        default=False,
        description="True when the team wants the photo WITHOUT any writing on it (e.g. «بدون نصوص», "
        "«بدون كتابة», 'no text on the photo'), now or earlier in the thread.",
    )
    photo_wish: str = Field(
        default="",
        description="For photo 'other': what the new photo must show, in English (e.g. 'a portrait of "
        "Abdulhamid Al-Muhaidib alone', 'the product'); empty when the team said nothing about it.",
    )
    search_query: str = Field(
        default="",
        description="For photo 'other': a short web search for the picture to find (Arabic or English, as it "
        "is best known). When the team says what the picture must show, search for THAT by name (e.g. "
        "«صورة الرئيس التنفيذي للهيئة» -> «عبداللطيف العبداللطيف»), else for other articles about the story.",
    )
    logo_company: str = Field(
        default="",
        description="When the team asks to add the company's logo and the post has NO company logo box: the "
        "company's best-known English name (e.g. 'ACWA Power'). Fill it too when the photo becomes "
        "'attached' or 'other' and a post about ONE company has no logo box, unless the team asked to "
        "remove the logo or it is a rebrand post. Empty otherwise.",
    )
    logo_domain: str = Field(default="", description="That company's website domain, e.g. 'acwapower.com'.")
    logos: list[LogoWish] = Field(
        default_factory=list,
        description="When the team asks which logo(s) the logo box shows: EVERY logo it must show after the "
        "change, 1 to 4 (e.g. both clubs of a match). They replace what the box shows now, so when the team "
        "asks to ADD a logo, list the ones already in the box too. Empty when they said nothing about it.",
    )
    if_logo_missing: Literal["show_others", "drop_box", "keep_box"] = Field(
        default="show_others",
        description="What to do when one of ``logos`` can't be found. drop_box when the team said so (e.g. "
        "«ابحث عنه، وإذا ما حصلته شيل شعار الهلال» = without both logos, no logo at all). "
        "keep_box = change nothing: for the two sides of a match, where one club alone would look biased. "
        "show_others = everything else.",
    )
    logo_size: Literal["same", "bigger", "normal"] = Field(
        default="same",
        description="bigger when the team says the logo is small or asks to enlarge it («الشعار صغير», «كبر "
        "الشعار»); normal to undo that. When the logo is small INSIDE its box (an app icon, a mark in a "
        "circle), also name the same company in ``logos``, so that a cleaner version is looked for.",
    )
    plain_logo: bool = Field(
        default=False,
        description="True when the team wants the logo without its own background («بدون خلفية», 'not in a "
        "black square'). Also name the same company in ``logos``.",
    )
    drop_logo: bool = Field(
        default=False,
        description="True when the team asks to remove the company-logo box (e.g. the photo already shows "
        "the logo, 'no need to repeat the logo').",
    )
    reply: str = Field(
        description="One short Arabic sentence for the thread. For an edit: what you changed. Otherwise: "
        "a short answer to the team, "
        "or an empty string when nothing needs an answer (e.g. a plain 'ok')."
    )
    _done: bool = PrivateAttr(default=True)

    @property
    def done(self) -> bool:
        """False when the picture could not be changed as asked, so the answer gets no ✅."""
        return self._done

    def not_done(self, reply: str) -> None:
        self._done, self.reply = False, reply


REVISE_RULES = """You are revising ONE Snapchat post that Balaconah's team already has in Slack, following a
team member's reply in its thread. Do exactly what the reply asks and nothing else. Keep the HOW TO WRITE
rules for any new words: light formal Arabic, even though the team's replies are in dialect; words they
dictate for the post are used exactly as they gave them. If the reply is not a
request to change the post, set is_edit_request to false.
REBRAND (new identity) posts: the photo is always the rebrand template (photo before_after) made from the
source's own logos or from those the team sent in the thread, which are used by themselves; never "whole",
"other" or "attached" for them. Their headline is always «اسم الجهة» تكشف عن هويتها الجديدة
(يكشف عن هويته for a masculine name), and they have no company-logo box (drop_logo true).
Only an identity that REPLACES an older one is a rebrand. The first identity of something new (a national year
such as «عام الماء 2027», an event, a new company) has no old logo: never ask for one. When the team says its
picture is in the story, use photo "other" with photo_wish "the new logo or identity artwork, whole", and keep
the headline.
Never claim in reply a change you did not make, and never describe a new photo you have not seen (say
"another photo from the story", not who or what is in it). If the post has no company logo box and the team
asks for the logo, fill logo_company and logo_domain.
LOGOS: the logo box holds 1 to 4 logos side by side, at the bottom of the photo. «حط شعارات الناديين», «أضف
شعار الأهلي مع النصر», «بدّل الشعار»: list all the logos it must show in logos. Never answer that the box
takes one logo only, even if an earlier message in the thread said so; do it now. When the team sends a logo
as a picture, list it in logos with its picture number. When the logos must replace the photo («بدل الصورة»,
«بدل صورة الشخص»), or the team asks again for logos the box already shows, it is photo "logos".
THREAD HISTORY: earlier messages in the thread are given for context. If the team says the last change did
not work (e.g. «ما تغير شي», «نفس الصورة», «أرسل النسخة الجديدة»), that IS an edit request: redo what they
asked for earlier in the thread, more strongly (a "whole" that changed nothing becomes "other"; a
photo that still had text becomes "other" with no_text). Requests made earlier in the thread still apply
(e.g. «بدون نصوص» keeps no_text true).
«دور أنت» / «ابحث» / "find one yourself" means photo "other": you search the source, other articles and
the web; put what they describe in photo_wish (e.g. «صورة الرئيس التنفيذي» -> a portrait of the named CEO).
A reply that only asks to remove the small company-logo box («شيل الشعار الصغير») is photo "keep" with
drop_logo true; «خليها بالنص» / "leave it centred" keeps the current picture as it is (photo "keep").
«رجع لي أول نسخة» / "go back to the first version": photo "first", and headline and caption as the bot's
FIRST post in the thread.
PICTURES THE TEAM SENT are shown numbered, in the order they were sent, including those behind links they
pasted (an X post, an article). «استعمل الصورة الموجودة هنا» with a link, «هنا فيه صور», or a reply that
is only pictures: photo "attached" with the number of the picture that suits the story best.
«الصورة الثانية»: the second picture of the reply they mean. If they say the picture did not change,
compare the post's current photo with the numbered pictures and pick the one they asked for.
«ارفع جودتها»: the best copy is used by
itself, so it is still photo "attached". A complaint about quality alone («جودة الصورة ضعيفة») is "other".
«كبر الصورة»: enlarge true.
CONDITIONS: «ابحث عنه، وإذا ما حصلته سوّ كذا» is one request: fill in what to look for AND if_logo_missing.
You can: change the words, find any picture (also of an ordinary thing: «صورة لجهاز الدفع» is photo "other",
photo_wish "a card payment terminal", search_query "payment terminal"), show it bigger or whole, find, add,
swap, enlarge or remove logos, and take a logo off its background. Never answer that you cannot do one of
these, even if an earlier message in the thread did, and never send the team to do it themselves. A question
that implies a change IS an edit request: «أيش علاقة الصورة بالخبر؟» asks for a picture about the news (photo
"other"), «كيف خبر هوية بدون صورة؟» asks for the logos (photo "before_after").
When a reply asks for several things, do them all. Only something none of these options covers gets
is_edit_request false and a short honest answer in reply.
Your reply sentence is light formal Arabic («غيّرت الصورة وكبّرت الشعار»), never dialect."""


class RevisionError(Exception):
    """Told to the team in the thread, in Arabic."""


def revision_prompt(
    row: SnapPostRow,
    request: str,
    attached: Sequence[bytes] = (),
    history: Sequence[tuple[str, str]] = (),
    earlier: Sequence[bytes] = (),
) -> str | list[dict[str, Any]]:
    """The post, the thread so far, the reply, and the team's pictures, numbered so a reply like «الصورة
    الثانية» can name one: those sent earlier first, then those that came with this reply."""
    said_before = "".join(f"- {who}: {said}\n" for who, said in history[-12:])
    text = (
        (f"EARLIER IN THE THREAD (oldest first):\n{said_before}\n" if said_before else "")
        + f"CURRENT POST\nheadline: {row.headline}\ncaption: {row.caption}\n"
        f"company logo box: {'yes' if row.company_logo else 'no'}\n"
        f"source: {', '.join(row.source_urls or [])}\n\n"
        f"THE TEAM'S REPLY IN THE POST'S THREAD:\n{request.strip() or '(no words, only pictures)'}"
        + (f"\n\nThe reply came with {len(attached)} picture(s), shown above." if attached else "")
    )
    blocks: list[dict[str, Any]] = []
    if row.company_logo:  # so «أضف شعار الأهلي» keeps the logos already there
        with contextlib.suppress(Exception):
            blocks += [{"type": "text", "text": "The logo box now shows:"}, _image(row.company_logo)]
    if not attached and not earlier:
        return [*blocks, {"type": "text", "text": text}] if blocks else text
    if row.photo:
        blocks += [{"type": "text", "text": "The post's current photo:"}, _image(row.photo)]
    for n, picture in enumerate([*earlier, *attached], start=1):
        when = "sent earlier in the thread" if n <= len(earlier) else "came with this reply"
        blocks += [{"type": "text", "text": f"Picture {n} ({when}):"}, _image(picture)]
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
    history: Sequence[tuple[str, str]] = (),
    earlier: Sequence[bytes] = (),
) -> RevisionPlan:
    """Work out and apply the change to the row's words and photo (rendering and Slack come after)."""
    snap_editorial = ag._snapchat_yaml().get("editorial") or {}
    system = ag.system_prompt(config.editorial_profile, snap_editorial, opts.examples)
    plan = deps.llm.parse(
        agent="snapchat_editor",
        system=[system, REVISE_RULES],
        user=revision_prompt(row, request, attached, history, earlier),
        output_model=RevisionPlan,
        session=session,
        run_id=None,
    )
    if not plan.is_edit_request:
        return plan
    remember_first_version(row)
    before = row.photo
    if plan.rewrite:
        plan.headline, plan.caption = rewritten(session, deps, system, row, plan, request)
    more_asked = (
        plan.rewrite
        or plan.photo != "keep"
        or (plan.headline, plan.caption)
        != (
            row.headline,
            row.caption,
        )
    )
    had_logo = row.company_logo
    sent = [*earlier, *attached]
    or_logos = plan.photo == "other_or_logos"
    if or_logos:
        plan.photo = "other"
    if plan.photo == "logos":
        logos_as_photo(deps, session, row, plan, sent)
    elif plan.logos and not or_logos and plan.photo not in ("first", "before_after"):
        more_asked = more_asked or (had_logo is not None and (plan.logo_size != "same" or plan.plain_logo))
        try:
            row.company_logo = wished_logos(deps, session, plan, sent)
        except RevisionError as exc:  # «وضّح الصياغة وأضف الشعارات», 26 Dec 2026: the words were dropped too
            if not more_asked:
                raise
            plan.not_done(f"نفّذت بقية التعديل، لكن {exc}")
    elif plan.drop_logo:
        row.company_logo = None
    elif (
        plan.logo_company and row.company_logo is None and plan.photo != "first"
    ):  # before the design, so the review sees it
        check = ag.LogoJudge(deps.llm, session, plan.headline, plan.caption)
        row.company_logo = ag.checked_logo(
            plan.logo_company, plan.logo_domain or None, deps.library, deps.http, check
        )
        if row.company_logo is None and plan.photo == "keep":  # the logo is what they asked for
            no_logo = f"لم أجد نسخة موثوقة من شعار «{plan.logo_company}». أرسلوه في رد هنا وسأضيفه."
            if not more_asked:
                raise RevisionError(no_logo)
            plan.not_done(f"نفّذت بقية التعديل، لكن {no_logo}")
    restyle_logo(row, plan, had_logo)
    if plan.photo == "whole":
        if row.photo is None:
            raise RevisionError("انتهت مدة حفظ الصورة الأصلية لهذا المنشور. ارفع الصورة من «تعديل».")
        if plain_background(row.photo):  # logos or a graphic on a plain colour: enlarge it on that colour
            row.photo = mark_framed(ag.logo_card(row.photo, max_w=CARD_MAX_W, max_h=CARD_MAX_H))
        else:  # never pad a photo with bands (Razan, 22 Dec 2026): another crop, or another picture
            plan.photo_wish = (
                plan.photo_wish or "the story's subject shown whole, with no sign or logo cut off"
            )
            row.photo = other_photo(session, deps, row, plan)
    elif plan.photo == "before_after":
        try:
            row.photo = rebrand_from_source(session, deps, row, sent)
            row.company_logo = None
        except RevisionError as exc:
            log.info("snap.revise.no_rebrand_logos", post=row.id, error=str(exc)[:200])
            if attached:  # they sent the logos: any other picture is not what they asked for
                raise RevisionError(NOTE_SENT_LOGOS) from exc
            rebrand_picture(session, deps, row, plan)
    elif plan.photo == "attached":
        # a picture sent earlier in the thread counts too (Muath, 22 Dec 2026: «خليها بالنص» after an
        # attached picture got «لم أجد صورة مرفقة»)
        image = chosen_picture(plan.picture, earlier, attached)
        if image is None:
            raise RevisionError("لم أجد صورة مرفقة في الثريد. أرفق الصورة مع ردّك.")
        brief = Brief(headline=plan.headline, caption=plan.caption, logo=row.company_logo, official=True)
        boxed = row.company_logo is not None
        designer = Designer(deps.llm, session, deps.http)
        better = designer.sharper_copy(brief, image)  # «حسّن جودة الصورة»: the picture they sent, sharper
        image = better or image
        if better is None and _ABOUT_QUALITY.search(request) and is_soft(image):
            plan.not_done(NOTE_SOFT_PICTURE)
        row.photo = designer.place(
            brief,
            image,
            whole=mark_framed(team_picture(image, boxed)),
            closer=mark_framed(wide_picture(image, boxed, CLOSER)) if plan.enlarge else None,
        )
    elif plan.photo == "first":
        if row.first_photo is None:
            raise RevisionError("لم تُحفظ النسخة الأولى من هذا المنشور. ارفع الصورة التي تريدها من «تعديل».")
        row.photo, row.company_logo = row.first_photo, row.first_logo
        plan.headline, plan.caption = row.first_headline or plan.headline, row.first_caption or plan.caption
    elif plan.photo == "other":
        answer = plan.reply
        row.photo = other_photo(session, deps, row, plan)
        if not plan.done and or_logos and plan.logos:  # «أو شعار وزارة التجارة»: their own second choice
            plan._done, plan.reply = True, answer
            logos_as_photo(deps, session, row, plan, sent)
            if plan.done:
                plan.reply = NOTE_LOGO_INSTEAD
    elif plan.photo == "keep" and plan.enlarge and row.photo is not None:
        brief = Brief(headline=plan.headline, caption=plan.caption, logo=row.company_logo, official=True)
        closer = Designer(deps.llm, session, deps.http).closer(brief, row.photo, CLOSER)
        if closer is None:
            plan.not_done(NOTE_CANNOT_ENLARGE)
        row.photo = closer or row.photo
    if plan.done and plan.photo in ("attached", "other", "whole") and row.photo == before:
        plan.not_done(NOTE_SAME_PICTURE)  # never «✅ غيّرت الصورة» over the same picture (Razan, 22 Dec 2026)
    row.headline, row.caption = house_style(plan.headline.strip()), house_style(plan.caption.strip())
    return plan


def rewritten(
    session: Session, deps: ag.AgentDeps, system: str, row: SnapPostRow, plan: RevisionPlan, request: str
) -> tuple[str, str]:
    """New words written from the story itself. Until 24 Dec 2026 «صياغة الخبر مو واضحة» was answered without
    the article at hand, so the new headline was as flat as the old one."""
    from newsroom.snapchat.suggest import read_source

    story = f"{plan.headline}\n{plan.caption}"
    if row.source_urls:
        try:
            src = read_source(row.source_urls[0], deps.http)
            story = f"{src.title}\n{src.text}"
        except httpx.HTTPError as exc:
            log.info("snap.revise.source_unreadable", error=str(exc)[:200])
    return sharpen(deps.llm, session, system, row.headline, row.caption, story, request)


def restyle_logo(row: SnapPostRow, plan: RevisionPlan, before: bytes | None) -> None:
    """«كبّر الشعار» and «الشعار بدون خلفية», both refused on 27 Dec 2026."""
    if row.company_logo is None or plan.photo in ("first", "before_after"):
        return
    if plan.plain_logo and logo_row_count(row.company_logo) <= 1:
        plain = without_tile(row.company_logo)
        if plain is not None:
            row.company_logo = plain
        elif row.company_logo == before:
            plan.not_done(NOTE_NO_PLAIN_LOGO)
    was_big = before is not None and is_big_logo(before)
    if plan.logo_size == "bigger" or (was_big and plan.logo_size == "same"):
        row.company_logo = big_logo(row.company_logo)
    elif plan.logo_size == "normal" and is_big_logo(row.company_logo):
        row.company_logo = normal_logo(row.company_logo)


def named_logos(
    deps: ag.AgentDeps, session: Session, plan: RevisionPlan, sent: Sequence[bytes]
) -> tuple[list[bytes], list[str]]:
    """The logos the team named, and the names of those that can't be found. A logo file the team sent is
    used as it is: the bot asked for McCann's («أرسلوه في رد هنا وسأضيفه») with no way to use it."""
    check = ag.LogoJudge(deps.llm, session, plan.headline, plan.caption)
    found: list[bytes] = []
    missing: list[str] = []
    for wish in plan.logos[:4]:
        logo: bytes | None = None
        if 1 <= wish.picture <= len(sent):
            with contextlib.suppress(PhotoError):
                logo = prepare_logo(sent[wish.picture - 1])
        logo = logo or ag.checked_logo(wish.name, wish.domain or None, deps.library, deps.http, check)
        if logo is None:
            missing.append(f"«{wish.name}»")
        else:
            found.append(logo)
    return found, missing


def logos_as_photo(
    deps: ag.AgentDeps, session: Session, row: SnapPostRow, plan: RevisionPlan, sent: Sequence[bytes]
) -> None:
    """«حط شعارات الوكالات الثلاث بدل صورة الشخص» (28 Dec 2026) looked for another photo instead."""
    found, missing = named_logos(deps, session, plan, sent)
    note = f"لم أجد نسخة موثوقة من شعار {' و'.join(missing)}. أرسلوه في رد هنا وسأضيفه."
    if not found or (missing and plan.if_logo_missing == "keep_box"):
        raise RevisionError(note if missing else "ما الشعارات المطلوبة؟ اكتبوا أسماء الشركات في رد هنا.")
    try:
        card = logos_card([prepare_logo(lg) for lg in found])
    except PhotoError as exc:
        raise RevisionError(str(exc)) from exc
    row.photo, row.company_logo = mark_framed(card), None
    if missing:
        plan.not_done(f"وضعت الشعارات المتوفرة بدل الصورة، لكن {note}")


def wished_logos(
    deps: ag.AgentDeps, session: Session, plan: RevisionPlan, sent: Sequence[bytes] = ()
) -> bytes | None:
    """The logo box as the team asked for it: one logo, or a row of 2-4 (the Super Cup post, 23 Dec 2026: the
    bot answered six times that the box takes one logo only). When one can't be found, the others still go in
    and the reply names the missing one, or the box goes, if that is what the team asked for in that case."""
    found, missing = named_logos(deps, session, plan, sent)
    if missing:
        note = f"لم أجد نسخة موثوقة من شعار {' و'.join(missing)}. أرسلوه في رد هنا وسأضيفه."
        if plan.if_logo_missing == "drop_box":
            plan.reply = f"لم أجد نسخة موثوقة من شعار {' و'.join(missing)}، فحذفت مربع الشعارات كما طلبتم."
            return None
        if not found or plan.if_logo_missing == "keep_box":
            raise RevisionError(note)
        plan.not_done(f"أضفت الشعارات المتوفرة، لكن {note}")
    try:
        return found[0] if len(found) == 1 else logo_row([prepare_logo(lg) for lg in found])
    except PhotoError as exc:
        raise RevisionError(str(exc)) from exc


def rebrand_picture(session: Session, deps: ag.AgentDeps, row: SnapPostRow, plan: RevisionPlan) -> None:
    """A new identity whose two logos are nowhere to be found yet («كامكو إنفست», 27 Dec 2026: «ابحث عن صورة»
    was refused): a real picture of the story, with the company's logo, instead of its name on a card."""
    plan.photo = "other"
    plan.photo_wish = plan.photo_wish or "the company in the story: its building, branch, people or work"
    row.photo = other_photo(session, deps, row, plan)
    if plan.done:
        plan.not_done(NOTE_REBRAND_PICTURE)  # no ✅: they asked for the two logos


def rebrand_from_source(
    session: Session, deps: ag.AgentDeps, row: SnapPostRow, sent: Sequence[bytes] = ()
) -> bytes:
    """Redraw the rebrand template from the logos the team SENT in the thread and the SOURCE's images (never
    from the post's current photo, which is already our own design). Until 28 Dec 2026 the team's pictures
    were taken for layout examples: Razan sent both logos and got a photo."""
    from newsroom.snapchat.rebrand import RebrandError, rebrand_photo
    from newsroom.snapchat.suggest import more_photo_urls, read_source

    own: list[str] = []
    if row.source_urls:
        with contextlib.suppress(httpx.HTTPError):  # other articles may still show both logos
            own = read_source(row.source_urls[0], deps.http).photo_urls
    named = re.search(r"«([^»]+)»", row.headline)
    query = f"{named.group(1) if named else row.headline} الهوية الجديدة"
    photo = None
    story = f"{row.headline}. {row.caption}"
    for elsewhere in (False, True):  # the source first, then other articles about the same news
        urls = more_photo_urls(query, deps.http, own) if elsewhere else own
        if not urls and not (sent and not elsewhere):
            continue
        try:
            drawn = rebrand_photo(urls, deps.http, deps.llm, session, sent=sent, story=story)
            photo, _ = prepare_photo(drawn)
            break
        except (RebrandError, PhotoError, httpx.HTTPError) as exc:
            log.info("snap.revise.rebrand_try_failed", error=str(exc)[:200])
    if photo is None:
        raise RevisionError(NOTE_REBRAND)
    approved = Designer(deps.llm, session, deps.http).approve_rebrand(
        Brief(headline=row.headline, caption=row.caption), photo
    )
    if approved is None:
        raise RevisionError(NOTE_REBRAND)
    return approved


def other_photo(session: Session, deps: ag.AgentDeps, row: SnapPostRow, plan: RevisionPlan) -> bytes:
    """Another picture for the post, chosen by the design agent; for photo "whole", the same picture cropped
    differently is welcome too, as long as something changes."""
    from newsroom.snapchat.suggest import Source, read_source

    src = Source("", "", "")
    if row.source_urls:
        try:
            src = read_source(row.source_urls[0], deps.http)
        except httpx.HTTPError as exc:  # the web search still works without the source
            log.info("snap.revise.source_unreadable", error=str(exc)[:200])
    brief = Brief(
        headline=plan.headline.strip(),
        caption=plan.caption.strip(),
        own_urls=src.photo_urls,
        story=f"{src.title}\n{src.text}",
        logo=row.company_logo,
        official=src.is_tweet,
        wish=plan.photo_wish,
        search=plan.search_query,
        no_text=plan.no_text,
        avoid=row.photo if plan.photo == "other" else None,
        keep_out=row.photo,
    )
    designed = Designer(deps.llm, session, deps.http).design(brief)
    if designed.is_card and not designed.attempts:
        # Not one picture came back: the free libraries answer «too busy» for a moment (29 Dec 2026, the
        # Ministry of Commerce post: a car was found in one try and nothing in the next).
        time.sleep(LIBRARIES_REST)
        designed = Designer(deps.llm, session, deps.http).design(brief)
    if designed.is_card and row.photo is not None:
        # A real picture is never traded for a name or logo card (Razan, 22 Dec 2026: asking for a better
        # picture of the Barq story got the company's name on a plain card, three times)
        plan.not_done(NOTE_KEPT_PICTURE)
        return row.photo
    row.company_logo = designed.logo
    if designed.note:  # say plainly what is still missing, never that the picture was changed as asked
        plan.reply = designed.note
    return designed.photo


LIBRARIES_REST = 25.0  # seconds
CLOSER = 1.25  # how much bigger «كبر الصورة» shows a picture
LOGO_BOX_H = 150

NOTE_KEPT_PICTURE = (
    "أبقيت الصورة الحالية، لأن الصور الأخرى التي وجدتها أقل جودة منها. "
    "صفوا لي الصورة المطلوبة وسأبحث عنها، أو أرسلوا رابطها."
)
NOTE_LOGO_INSTEAD = "وضعت الشعار بدل الصورة كما اقترحتم. إذا أردتم صورة محددة، صفوها لي وسأبحث عنها."
NOTE_SAME_PICTURE = (
    "هذه الصورة نفسها الموجودة في المنشور، فلم يتغير شيء. حددوا لي الصورة المطلوبة أو أرسلوها في رد."
)
# 28 Dec 2026: «حسن جودة الصورة خلها اوضح» got a ✅ over the same small picture.
_ABOUT_QUALITY = re.compile(r"جود[ةه]|[أا]وضح|وضوح|دق[ةه] (?:ال)?صور|quality|sharp", re.I)
NOTE_SOFT_PICTURE = (
    "كبّرت صورتكم ووضّحتها قدر الإمكان، لكن الملف المرسل صغير ولم أجد نسخة أوضح منه. "
    "إذا كان لديكم الملف الأصلي فأرسلوه هنا، أو اكتبوا لي «ابحث عن صورة أخرى»."
)
NOTE_CANNOT_ENLARGE = "لم أكبّر الصورة، لأن تكبيرها يقص جزءًا مهمًا منها. أرسلوا نسخة أخرى وسأضيفها."
NOTE_NO_PLAIN_LOGO = "لم أستطع فصل الشعار عن خلفيته بشكل نظيف. أرسلوا نسخة بخلفية شفافة وسأضيفها."
NOTE_REBRAND_PICTURE = "لم أجد الشعارين القديم والجديد معًا في أي مصدر حتى الآن، فاخترت صورة للخبر."


NOTE_SENT_LOGOS = (
    "لم أستطع فصل الشعارين في الصور المرسلة بشكل واضح. أرسلوا كل شعار في صورة مستقلة بخلفية سادة وسأضيفهما."
)


def chosen_picture(number: int, earlier: Sequence[bytes], attached: Sequence[bytes]) -> bytes | None:
    """The team's picture with that number, else the reply's first, else the last one sent. When the team
    sent the same picture twice (a phone copy and the X post it came from), the biggest copy is used."""
    pictures = [*earlier, *attached]
    if not pictures:
        return None
    if 1 <= number <= len(pictures):
        picked = pictures[number - 1]
    else:
        picked = attached[0] if attached else earlier[-1]
    return max((p for p in pictures if p is picked or looks_same(p, picked, max_bits=4)), key=_pixels)


def _pixels(image: bytes) -> int:
    width, height = Image.open(io.BytesIO(image)).size
    return width * height


def wide_picture(image: bytes, logo_box: bool, zoom: float = 1.0) -> bytes:
    """A wide picture from edge to edge over a blur of itself, between Snapchat's top band and the logo box.
    ``zoom`` trims the sides to show it bigger."""
    img = Image.open(io.BytesIO(image)).convert("RGB")
    room = PHOTO_H - SNAP_SAFE_TOP - (LOGO_BOX_H if logo_box else 0)
    back = ImageOps.fit(img, (PHOTO_W // 4, PHOTO_H // 4)).filter(ImageFilter.GaussianBlur(10))
    page = back.resize((PHOTO_W, PHOTO_H), Image.Resampling.BICUBIC)
    height = min(round(PHOTO_W * img.height / img.width * zoom), room)
    page.paste(
        ImageOps.fit(img, (PHOTO_W, height), Image.Resampling.LANCZOS),
        (0, SNAP_SAFE_TOP + (room - height) // 2),
    )
    out = io.BytesIO()
    page.save(out, format="JPEG", quality=94)
    return out.getvalue()


def team_picture(image: bytes, logo_box: bool = False) -> bytes:
    """A picture the team attached, fitted without losing any of it (Razan, 22 Dec 2026: the Riyadh Club
    sign was cut when the wide photo filled the frame). Logos or a graphic on a plain colour are enlarged on
    that colour; a wide photo is shown whole from edge to edge over a blur of itself, never padded with
    solid bands; a tall one is shown whole, lower."""
    if plain_background(image):
        return ag.logo_card(image, max_w=CARD_MAX_W, max_h=CARD_MAX_H)
    width, height = Image.open(io.BytesIO(image)).size
    if PHOTO_W * height / width <= PHOTO_H - SNAP_SAFE_TOP - (LOGO_BOX_H if logo_box else 0):
        return wide_picture(image, logo_box)
    shown = Image.open(io.BytesIO(ag.with_poster(image))).convert("RGB")
    shown = ImageOps.fit(shown, (PHOTO_W, PHOTO_H), Image.Resampling.LANCZOS)  # the frame, as readers see it
    out = io.BytesIO()
    shown.save(out, format="JPEG", quality=93)
    return out.getvalue()


def remember_first_version(row: SnapPostRow) -> None:
    """Save the post as first sent, once, before anything changes it."""
    if row.first_headline is None:
        row.first_headline, row.first_caption = row.headline, row.caption
        row.first_photo, row.first_logo = row.photo, row.company_logo


MAX_THREAD_PICTURES = 6


def thread_pictures(
    messages: Sequence[dict[str, Any]],
    thread_ts: str,
    before_ts: str,
    fetch: Callable[[str], bytes],
    http: httpx.Client,
) -> list[bytes]:
    """The pictures the team sent in the thread before the reply being handled, oldest first: attached
    files and those behind links. The link that started the thread is the story's own source, not one."""
    found: list[bytes] = []
    for m in messages:
        ts = str(m.get("ts", 0))
        if m.get("bot_id") or float(ts) >= float(before_ts):
            continue
        for f in m.get("files") or []:
            url = str(f.get("url_private_download") or f.get("url_private") or "")
            if url and str(f.get("mimetype", "")).startswith("image/"):
                with contextlib.suppress(PhotoError):  # one that no longer opens is left out
                    found.append(fetch(url))
        if ts != thread_ts:
            with contextlib.suppress(RevisionError):
                found += linked_images(str(m.get("text") or ""), http)
    return found[-MAX_THREAD_PICTURES:]


_LINK = re.compile(r"https?://[^\s<>|]+")
_IMAGE_PATH = re.compile(r"\.(?:jpe?g|png|webp|svg)$", re.I)
_WIKI_THUMB = re.compile(r"^/(wikipedia/[^/]+)/thumb/(.+)/[^/]+$")


def linked_image_urls(text: str) -> list[str]:
    """Direct links to a picture in a reply; a small Wikimedia thumbnail becomes the original file."""
    urls: list[str] = []
    for link in _LINK.findall(html.unescape(text)):
        url = httpx.URL(link)
        if not _IMAGE_PATH.search(url.path):
            continue
        thumb = _WIKI_THUMB.match(url.path)
        if thumb and url.host.endswith(".wikimedia.org"):
            url = httpx.URL(f"https://upload.wikimedia.org/{thumb[1]}/{thumb[2]}")
        urls.append(str(url))
    return list(dict.fromkeys(urls))


def linked_images(text: str, http: httpx.Client) -> list[bytes]:
    """The pictures a reply links to, used like attached ones (Muath, 22 Dec 2026: a pasted link to the UN
    Arabic Language Day logo got «لم أجد صورة مرفقة»), directly or inside an X post or article (Razan, the
    same day: «استعمل الصورة الموجودة هنا»)."""
    images: list[bytes] = []
    direct = linked_image_urls(text)
    for url in direct[:2]:
        wiki = httpx.URL(url).host.endswith(".wikimedia.org")
        try:
            resp = ag.wiki_get(http, url, {}) if wiki else http.get(url, follow_redirects=True, timeout=30.0)
            resp.raise_for_status()
            svg = "svg" in resp.headers.get("content-type", "")
            image = ag.svg_to_png(resp.content) if svg else resp.content
            Image.open(io.BytesIO(image)).verify()
        except Exception as exc:
            raise RevisionError("تعذّر فتح رابط الصورة. نزّل الصورة وأرفقها في رد هنا.") from exc
        images.append(image)
    pages = [u for u in dict.fromkeys(_LINK.findall(html.unescape(text))) if not _is_picture(u)]
    for page in pages[:2]:
        images += page_pictures(page, http)
    return images


def _is_picture(link: str) -> bool:
    return bool(_IMAGE_PATH.search(httpx.URL(link).path))


def page_pictures(url: str, http: httpx.Client) -> list[bytes]:
    """The pictures of an X post (all) or an article (its first two), each in its biggest copy."""
    from newsroom.snapchat.suggest import read_source

    try:
        source = read_source(url, http)
    except Exception as exc:  # noqa: BLE001 - the reply is still handled without them
        log.info("snap.revise.link_unreadable", url=url[:200], error=str(exc)[:200])
        return []
    images: list[bytes] = []
    for photo in source.photo_urls[: 4 if source.is_tweet else 2]:
        for variant in ag.bigger_variants(photo):
            try:
                resp = http.get(variant, headers=ag.BROWSER_HEADERS)
                resp.raise_for_status()
                Image.open(io.BytesIO(resp.content)).verify()
            except Exception:  # noqa: BLE001, S112 - try the next copy
                continue
            images.append(resp.content)
            break
    return images


def thread_messages(client: Any, channel: str, thread_ts: str) -> list[dict[str, Any]]:
    resp = client.conversations_replies(channel=channel, ts=thread_ts, limit=100)
    return list(resp.get("messages") or [])


def thread_ts_list(messages: Sequence[dict[str, Any]]) -> list[str]:
    """The bot's messages in a thread (one of them may be the post itself)."""
    return [str(m["ts"]) for m in messages if m.get("bot_id")]


def thread_history(messages: Sequence[dict[str, Any]], before_ts: str) -> list[tuple[str, str]]:
    """What was said in the thread before the reply being handled, as (who, text), so a reply like
    «ما تغير شي» can be understood (Razan, 20 Dec 2026: the bot went silent on it)."""
    out: list[tuple[str, str]] = []
    for m in messages:
        if float(m.get("ts", 0)) >= float(before_ts):
            continue
        said = " ".join(str(m.get("text") or "").split())[:400]
        if not said:
            continue
        out.append(("Balaconah bot" if m.get("bot_id") else "team", said))
    return out


MAX_SUGGESTION_TRIES = 3


def refused_suggestion(messages: Sequence[dict[str, Any]], thread_ts: str) -> str | None:
    """The link to try again when someone replies under a suggestion the bot could not design.

    Muath's «دور أنت» and «الو؟» under the refused Salla suggestion got only 👀 (Razan, 20 Dec 2026:
    «للحين ما انحلت»): the thread had no post, so the reply was dropped. A reply there now means
    "try again". Gives up after MAX_SUGGESTION_TRIES refusals so the bot does not loop."""
    from newsroom.snapchat.suggest import links_in

    parent = next((m for m in messages if str(m.get("ts")) == thread_ts), None)
    if parent is None or parent.get("bot_id"):
        return None
    links = links_in(str(parent.get("text") or ""))
    if not links:
        return None
    refusals = sum(1 for m in messages if m.get("bot_id") and "لم أصمّم" in str(m.get("text") or ""))
    return links[0] if refusals < MAX_SUGGESTION_TRIES else None
