"""Always-on web service for the «تعديل» button in #balaconah-snapchat (decision A14).

Slack sends button clicks and window submissions here (Interactivity Request URL:
``https://<service>.onrender.com/slack/events``). Requests are verified with SLACK_SIGNING_SECRET.
Re-rendering takes a few seconds, longer than Slack's 3-second limit, so each handler answers at once
and does the work in a lazy listener (a background thread).
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from slack_bolt import Ack, App
from slack_sdk import WebClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from newsroom.config import get_env
from newsroom.db.models import SnapPostRow
from newsroom.db.session import session_scope
from newsroom.snapchat.photos import PhotoError
from newsroom.snapchat.slack import (
    DOWNLOAD_ACTION,
    EDIT_ACTION,
    EDIT_CALLBACK,
    PUBLISH_ACTION,
    PUBLISHED,
    REJECT_ACTION,
    REJECT_CALLBACK,
    REJECTED,
    UNDO_ACTION,
    DecisionRequest,
    apply_decision,
    apply_edit,
    edit_modal,
    parse_reject,
    parse_submission,
    permalink_from_blocks,
    reject_modal,
)
from newsroom.snapchat.stories import StoryError, due, load_stories
from newsroom.snapchat.story_slack import (
    APPROVE_ACTION,
    CHOICE_ACTION,
    NEW_IDEAS_ACTION,
    PICK_ACTION,
    PUBLISHED_ACTION,
    REJECTED_ACTION,
    RETRY_ACTION,
    approve_text,
    ask_new_ideas,
    chosen_ids,
    pick,
    report_given_up,
    retry,
)
from newsroom.snapchat.story_slack import UNDO_ACTION as STORY_UNDO_ACTION
from newsroom.snapchat.story_slack import decide as decide_story
from newsroom.snapchat.suggest import links_in

log = structlog.get_logger()


def suggestion_links(event: dict[str, Any], snap_channel: str | None) -> list[str]:
    """Links to turn into posts: only top-level messages by people in the Snapchat channel."""
    if event.get("subtype") or event.get("bot_id") or event.get("thread_ts"):
        return []
    if event.get("channel_type") not in (None, "group", "channel"):
        return []
    if snap_channel and snap_channel.startswith(("C", "G")) and event.get("channel") != snap_channel:
        return []
    return links_in(str(event.get("text") or ""))


def edit_reply(event: dict[str, Any], snap_channel: str | None) -> bool:
    """A person's reply inside a thread of the Snapchat channel: maybe a request to change that post."""
    # A reply with a picture attached arrives as subtype "file_share" (Razan's first try, 19 Dec 2026).
    if event.get("subtype") not in (None, "file_share") or event.get("bot_id") or not event.get("thread_ts"):
        return False
    # Pictures with no words are a request too (Razan, 22 Dec 2026: two pictures sent alone got no answer)
    pictures = any(str(f.get("mimetype", "")).startswith("image/") for f in event.get("files") or [])
    if event.get("thread_ts") == event.get("ts") or not (str(event.get("text") or "").strip() or pictures):
        return False
    if event.get("channel_type") not in (None, "group", "channel"):
        return False
    return not (snap_channel and snap_channel.startswith(("C", "G")) and event.get("channel") != snap_channel)


# Praise under a post gets a ❤ instead of 👀 and changes nothing (Razan, 19 Dec 2026: "give a heart
# reaction when complimented"). Short replies only, so "حلو بس كبّر الشعار" is still an edit request.
_PRAISE = re.compile(
    r"^\W*(حلو+|حلوه|حلوة|جميل+|رهيب+|روعه|روعة|ممتاز|ابدعت|أبدعت|مبدع|شطور+|شاطر|برافو|كفو+|تسلم|"
    r"يعطيك العافيه|يعطيك العافية|الله يعطيك العافيه|الله يعطيك العافية|عافيه|عافية|شكرا|شكرًا|"
    r"nice|great|love it|perfect|amazing|good job|well done|thanks|thank you|wow|bravo|"
    r"[❤️😍🔥👏💯🥰♥️💙👌]+)(\W|ي|ة|ه|ين|ك|جدا|جدًا|مره|مرة|ومبدع|يا بوت|خلاص)*$",
    re.IGNORECASE,
)


def is_praise(text: str) -> bool:
    words = text.strip()
    return 0 < len(words) <= 40 and bool(_PRAISE.match(words))


# One designing child process at a time: two at once (a suggestion and a rebrand pasted a minute apart,
# 21 Dec 2026) ran Render's 512 MB out of memory, the child was killed and the team got only 👀.
_ONE_AT_A_TIME = threading.Lock()
RETRY_MARK = "repeat"  # 🔁 the bot puts on a link or reply before re-running a lost job (see catch_up)
LOST = (
    "تعذّر عليّ إكمال هذا الطلب مرتين: يبدو أن الصورة أو المقطع في هذا الرابط أكبر من طاقة الخادم. "
    "أرسل رابطًا آخر للخبر نفسه، أو ارفع الصورة من «تعديل»."
)
REPLIED = "SLACK_REPLIED"  # printed by the child once it has answered in Slack (see newsroom.cli)
FALLBACK = (
    "تعذّر عليّ إكمال هذا الطلب (انقطع العمل قبل أن ينتهي). "
    "أعد إرسال الرابط أو الرد بعد دقيقة، وسأحاول من جديد."
)


_IN_FLIGHT: set[str] = set()  # ts of the Slack messages being handled right now (the watchdog skips them)


def run_child(
    cmd: list[str],
    client: WebClient | None,
    channel: str,
    thread_ts: str,
    event: str,
    ts: str = "",
    timeout: float = 600,
) -> None:
    """Run a ``newsroom snap …`` child process and make sure the team always gets an answer
    (Razan, 21 Dec 2026: "the bot gives us the eyes and does nothing")."""
    key = ts or thread_ts
    _IN_FLIGHT.add(key)
    try:
        _run_child(cmd, client, channel, thread_ts, event, timeout)
    finally:
        _IN_FLIGHT.discard(key)


def _run_child(
    cmd: list[str], client: WebClient | None, channel: str, thread_ts: str, event: str, timeout: float
) -> None:
    import subprocess

    for attempt in (1, 2):  # a child killed before answering (memory, restart) gets one more try
        with _ONE_AT_A_TIME:
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
                code, out, err = result.returncode, result.stdout or "", result.stderr or ""
            except subprocess.TimeoutExpired as exc:
                code, out, err = -1, str(exc.stdout or ""), "timeout"
        log.info(event, code=code, attempt=attempt, out=out[-300:], err=err[-500:])
        if REPLIED in out or code >= 0:
            break
    if REPLIED not in out and client is not None:
        log.warning("snap.child.silent", job=event, code=code)
        try:
            client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=FALLBACK)
        except Exception as exc:  # noqa: BLE001 - nothing more we can do
            log.warning("snap.child.fallback_failed", error=str(exc)[:200])


def run_revision(event: dict[str, Any], client: WebClient | None = None) -> None:
    """Run ``newsroom snap revise`` in a child process (it may re-design the post with Chromium)."""
    import sys

    cmd = [sys.executable, "-m", "newsroom.cli", "snap", "revise", "--channel", str(event["channel"])]
    cmd += ["--thread-ts", str(event["thread_ts"]), "--ts", str(event["ts"])]
    cmd += ["--user", str(event.get("user", "")), "--text", str(event.get("text") or "")[:1000]]
    for f in (event.get("files") or [])[:4]:
        if str(f.get("mimetype", "")).startswith("image/") and f.get("url_private_download"):
            cmd += ["--file", str(f["url_private_download"])]
    run_child(
        cmd, client, str(event["channel"]), str(event["thread_ts"]), "snap.revise.done", str(event["ts"])
    )


def run_suggestion(url: str, channel: str, ts: str, user: str, client: WebClient | None = None) -> None:
    """Run ``newsroom snap suggest`` in a child process, keeping Chromium out of the web service's memory."""
    import sys

    cmd = [sys.executable, "-m", "newsroom.cli", "snap", "suggest", "--url", url, "--channel", channel]
    cmd += ["--thread-ts", ts, "--user", user]
    run_child(cmd, client, channel, ts, "snap.suggest.done")


def unanswered_links(client: WebClient, channel: str, since: float) -> list[tuple[str, str, str]]:
    """Links pasted in the channel since ``since`` that never got an answer from the bot, as
    (url, ts, user). Render restarts the service when it runs out of memory, and the Slack event that was
    being handled is lost with it (21 Dec 2026: the lawyers' association rebrand got only 👀)."""
    resp = client.conversations_history(channel=channel, oldest=f"{since:.6f}", limit=50)
    out: list[tuple[str, str, str]] = []
    for m in resp.get("messages") or []:
        event = {**m, "channel": channel, "channel_type": "group"}
        links = suggestion_links(event, channel)
        if not links:
            continue
        if int(m.get("reply_count") or 0) > 0:
            replies = (
                client.conversations_replies(channel=channel, ts=m["ts"], limit=50).get("messages") or []
            )
            if any(r.get("bot_id") for r in replies if r.get("ts") != m["ts"]):
                continue
        out.append((links[0], str(m["ts"]), str(m.get("user", ""))))
    return sorted(out, key=lambda x: float(x[1]))


def _bot_reacted(message: dict[str, Any], bot_user: str, name: str) -> bool:
    return any(
        r.get("name") == name and bot_user in (r.get("users") or []) for r in message.get("reactions") or []
    )


def give_up_or_mark(
    client: WebClient, channel: str, message: dict[str, Any], bot_user: str, thread_ts: str
) -> bool:
    """A lost job is re-run once, marked 🔁 first. A message already marked 🔁 crashed the service twice
    (21 Dec 2026: an OpenAI link ran the 512 MB service out of memory, and each restart re-ran it, so the
    bot was down for an hour): answer it and never run it again. Returns True when it may be run."""
    ts = str(message.get("ts"))
    if bot_user and _bot_reacted(message, bot_user, RETRY_MARK):
        log.warning("snap.lost_twice", ts=ts)
        with contextlib.suppress(Exception):  # the answer matters, the reactions are a courtesy
            client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=LOST)
        with contextlib.suppress(Exception):
            client.reactions_remove(channel=channel, timestamp=ts, name="eyes")
        return False
    with contextlib.suppress(Exception):
        client.reactions_add(channel=channel, timestamp=ts, name=RETRY_MARK)
    return True


def catch_up(client: WebClient, channel: str, hours: float = 3.0, min_age: float = 0.0) -> None:
    """Design every recent suggestion that was left unanswered (on start-up, then by the watchdog)."""
    import time

    try:
        bot_user = str(client.auth_test().get("user_id") or "")
        history = client.conversations_history(channel=channel, oldest=f"{time.time() - hours * 3600:.6f}")
        by_ts = {str(m.get("ts")): m for m in history.get("messages") or []}
        todo = unanswered_links(client, channel, time.time() - hours * 3600)
    except Exception as exc:  # noqa: BLE001 - catching up is best effort
        log.warning("snap.catch_up.failed", error=str(exc)[:200])
        return
    todo = [t for t in todo if t[1] not in _IN_FLIGHT and time.time() - float(t[1]) >= min_age]
    log.info("snap.catch_up", found=len(todo))
    for url, ts, user in todo:
        if give_up_or_mark(client, channel, by_ts.get(ts, {"ts": ts}), bot_user, ts):
            run_suggestion(url, channel, ts, user, client)


def stuck_replies(
    client: WebClient, channel: str, bot_user: str, since: float, min_age: float
) -> list[dict[str, Any]]:
    """Replies newer than ``since`` that still carry the bot's 👀 and were never answered: the job behind
    them was lost. Returned as message events for ``run_revision``.

    A reply the bot already answered (any bot message after it in the thread), a compliment, or one
    already re-run once only loses its stale 👀: it is never re-run (21 Dec 2026, the watchdog re-ran
    Muath's «دور أنت» from the day before every 10 minutes and posted the same answer four times).
    """
    import time

    out: list[dict[str, Any]] = []
    history = client.conversations_history(channel=channel, oldest=f"{since:.6f}", limit=50)
    parents = list(history.get("messages") or [])
    # replies in an older post's thread move that thread's latest_reply into the window
    older = client.conversations_history(channel=channel, oldest=f"{since - 3 * 86400:.6f}", limit=100)
    seen = {str(m.get("ts")) for m in parents}
    for m in older.get("messages") or []:
        if str(m.get("ts")) not in seen and float(m.get("latest_reply") or 0) >= since:
            parents.append(m)
    for m in parents:
        if int(m.get("reply_count") or 0) == 0:
            continue
        replies = client.conversations_replies(channel=channel, ts=m["ts"], limit=200).get("messages") or []
        bot_times = [float(r["ts"]) for r in replies if r.get("bot_id") and r.get("ts") != m["ts"]]
        for r in replies:
            ts = str(r.get("ts"))
            if ts == m["ts"] or r.get("bot_id") or ts in _IN_FLIGHT:
                continue
            age = time.time() - float(ts)
            if float(ts) < since or age < min_age:
                continue
            eyes = [x for x in r.get("reactions") or [] if x.get("name") == "eyes"]
            if not (eyes and bot_user in (eyes[0].get("users") or [])):
                continue
            answered = any(t > float(ts) for t in bot_times)
            if answered or is_praise(str(r.get("text") or "")):
                log.info("snap.watchdog.stale_eyes", ts=ts, answered=answered)
                with contextlib.suppress(Exception):  # reactions are only a courtesy
                    client.reactions_remove(channel=channel, timestamp=ts, name="eyes")
                continue
            event = {**r, "channel": channel, "channel_type": "group", "thread_ts": m["ts"]}
            if edit_reply(event, channel) and give_up_or_mark(client, channel, r, bot_user, str(m["ts"])):
                out.append(event)
    return out


def overdue_slot(now: datetime, slots: Sequence[str]) -> str | None:
    """The send time that passed 60 to 180 minutes ago (Riyadh): its posts must be in Slack by now."""
    for slot in slots:
        hour, minute = map(int, slot.split(":"))
        late = now - now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if timedelta(minutes=60) <= late <= timedelta(minutes=180):
            return slot
    return None


def check_send(client: WebClient, channel: str) -> None:
    """A send whose job was killed outright cannot report it itself, so this always-on service does."""
    from newsroom.snapchat.design import load_settings
    from newsroom.snapchat.slack import post_send_alert

    now = datetime.now(ZoneInfo("Asia/Riyadh"))
    slot = overdue_slot(now, load_settings().schedule.send_times_riyadh)
    if slot is None:
        return
    with session_scope() as s:
        sent = s.scalar(
            select(SnapPostRow.id)
            .where(SnapPostRow.send_date == now.date(), SnapPostRow.slot == slot)
            .limit(1)
        )
    if sent is None:
        log.error("snap.watchdog.send_missing", slot=slot)
        post_send_alert(client, channel, slot)


def watchdog(client: WebClient, channel: str, every: float = 600.0, min_age: float = 480.0) -> None:
    """Every 10 minutes, answer what was left hanging: links with no reply and thread replies still
    showing 👀 (Razan, 21 Dec 2026: "I don't want to come to you with the same issue every time")."""
    import time

    try:
        bot_user = str(client.auth_test().get("user_id") or "")
    except Exception as exc:  # noqa: BLE001
        log.warning("snap.watchdog.auth_failed", error=str(exc)[:200])
        bot_user = ""
    while True:
        time.sleep(every)
        try:
            check_send(client, channel)
        except Exception as exc:  # noqa: BLE001 - best effort, try again next round
            log.warning("snap.watchdog.check_send_failed", error=str(exc)[:200])
        catch_up(client, channel, hours=3.0, min_age=min_age)
        if not bot_user:
            continue
        try:
            stuck = stuck_replies(client, channel, bot_user, time.time() - 3 * 3600, min_age)
        except Exception as exc:  # noqa: BLE001 - best effort, try again next round
            log.warning("snap.watchdog.failed", error=str(exc)[:200])
            continue
        if stuck:
            log.warning("snap.watchdog.stuck_replies", found=len(stuck))
        for event in stuck:
            run_revision(event, client)


# ── Brand stories (ADR A53): the web service is always on, so it also keeps their weekly schedule ──

STORY_TIMEOUT = 1500.0  # research, or nine designed Snaps, take longer than one post


def run_story_job(
    job: str,
    week: str = "",
    story: int | None = None,
    client: WebClient | None = None,
    channel: str = "",
    thread_ts: str = "",
) -> None:
    import sys

    cmd = [sys.executable, "-m", "newsroom.cli", "snap", "story", "--job", job]
    cmd += ["--week", week] if week else []
    cmd += ["--story", str(story)] if story else []
    key = f"story:{job}:{week or story}"
    run_child(cmd, client, channel, thread_ts, "snap.story.done", key, STORY_TIMEOUT)


def story_tick(client: WebClient, channel: str, now: datetime) -> None:
    """Run what the brand stories need now. Which jobs are due is worked out from the database each time, so a
    restart loses nothing; a job that failed for good is reported in the channel."""
    cfg = load_stories()
    with session_scope() as s:
        jobs = due(s, now, cfg)
        report_given_up(s, client, channel, now, cfg)
    for job in jobs:
        run_story_job(job.kind, str(job.week or ""), job.story_id)


def story_loop(client: WebClient, channel: str, every: float = 60.0) -> None:
    import time

    while True:
        try:
            story_tick(client, channel, datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - try again next minute
            log.warning("snap.stories.tick_failed", error=str(exc)[:200])
        time.sleep(every)


def build_app(
    token: str, signing_secret: str, verify_token: bool = True, snap_channel: str | None = None
) -> App:
    app = App(
        token=token,
        signing_secret=signing_secret,
        process_before_response=False,
        token_verification_enabled=verify_token,
    )

    @app.action(EDIT_ACTION)
    def open_editor(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        row_id = int(body["actions"][0]["value"])
        channel = str(body.get("channel", {}).get("id", ""))
        with session_scope() as s:
            row = s.get(SnapPostRow, row_id)
            if row is None:
                client.chat_postEphemeral(
                    channel=channel, user=body["user"]["id"], text="لم أجد هذا المنشور في قاعدة البيانات."
                )
                return
            view = edit_modal(row, channel)
        client.views_open(trigger_id=body["trigger_id"], view=view)

    @app.action(DOWNLOAD_ACTION)
    def download(ack: Ack) -> None:
        ack()  # a link button; Slack opens the image itself

    def check_submission(ack: Ack, body: dict[str, Any]) -> None:
        req = parse_submission(body["view"], body["user"]["id"])
        if req.errors:
            ack(response_action="errors", errors=req.errors)
        else:
            ack()  # closes the window; the new design replaces the image a few seconds later

    def redesign(body: dict[str, Any], client: WebClient) -> None:
        req = parse_submission(body["view"], body["user"]["id"])
        if req.errors:
            return
        try:
            with session_scope() as s:
                apply_edit(s, client, req)
        except PhotoError as exc:
            client.chat_postEphemeral(channel=req.channel, user=req.user, text=f"لم يُحفظ التعديل: {exc}")
        except Exception as exc:  # noqa: BLE001
            log.error("snap.edit_failed", row=req.row_id, error=str(exc))
            client.chat_postEphemeral(
                channel=req.channel,
                user=req.user,
                text="حدث خطأ أثناء إعادة التصميم. حاول مرة أخرى بعد قليل.",
            )

    app.view(EDIT_CALLBACK)(ack=check_submission, lazy=[redesign])

    # ── The team's decision: «✅ نُشر», «✖️ لن يُنشر» (short reason form), «تراجع» ──

    def decide(client: WebClient, req: DecisionRequest) -> None:
        try:
            with session_scope() as s:
                apply_decision(s, client, req, datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001
            log.error("snap.decision_failed", row=req.row_id, error=str(exc))
            client.chat_postEphemeral(
                channel=req.channel, user=req.user, text="لم يُحفظ القرار. حاول مرة أخرى."
            )

    def from_click(body: dict[str, Any], decision: str | None) -> DecisionRequest:
        return DecisionRequest(
            row_id=int(body["actions"][0]["value"]),
            channel=str(body.get("channel", {}).get("id", "")),
            user=str(body["user"]["id"]),
            decision=decision,
            permalink=permalink_from_blocks(body.get("message", {}).get("blocks") or []),
        )

    @app.action(PUBLISH_ACTION)
    def mark_published(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        decide(client, from_click(body, PUBLISHED))

    @app.action(UNDO_ACTION)
    def undo_decision(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        decide(client, from_click(body, None))

    @app.action(REJECT_ACTION)
    def ask_reason(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        req = from_click(body, None)
        with session_scope() as s:
            row = s.get(SnapPostRow, req.row_id)
            if row is None:
                client.chat_postEphemeral(channel=req.channel, user=req.user, text="لم أجد هذا المنشور.")
                return
            view = reject_modal(row, req.channel, req.permalink)
        client.views_open(trigger_id=body["trigger_id"], view=view)

    # ── Suggestions: a link pasted in the channel becomes a designed post in its thread (Razan, 19 Dec) ──

    @app.event("message")
    def on_message(event: dict[str, Any], client: WebClient) -> None:
        if edit_reply(event, snap_channel):
            if not event.get("files") and is_praise(str(event.get("text") or "")):
                try:
                    client.reactions_add(channel=event["channel"], timestamp=event["ts"], name="heart")
                except Exception as exc:  # noqa: BLE001 - the ❤ is only a courtesy
                    log.warning("snap.praise.no_reaction", error=str(exc)[:200])
                return
            try:
                client.reactions_add(channel=event["channel"], timestamp=event["ts"], name="eyes")
            except Exception as exc:  # noqa: BLE001 - the 👀 is only a courtesy
                log.warning("snap.revise.no_reaction", error=str(exc)[:200])
            run_revision(event, client)
            return
        links = suggestion_links(event, snap_channel)
        if not links:
            return
        try:
            client.reactions_add(channel=event["channel"], timestamp=event["ts"], name="eyes")
        except Exception as exc:  # noqa: BLE001 - the 👀 is only a courtesy
            log.warning("snap.suggest.no_reaction", error=str(exc)[:200])
        for url in links:
            run_suggestion(url, str(event["channel"]), str(event["ts"]), str(event.get("user", "")), client)

    # ── Brand stories: pick ideas, approve the text, record what was published (ADR A53) ──

    @app.action(CHOICE_ACTION)
    def ticked(ack: Ack) -> None:
        ack()  # the choice is read when «اعتماد اختيارات الأسبوع» is pressed

    def story_click(body: dict[str, Any], client: WebClient, act: Callable[[Session, str, str], Any]) -> bool:
        """Run one button's work; a refusal or an error is told only to whoever pressed it."""
        user = str(body["user"]["id"])
        try:
            with session_scope() as s:
                act(s, str(body["actions"][0]["value"]), user)
            return True
        except StoryError as exc:
            text = str(exc)
        except Exception as exc:  # noqa: BLE001
            log.error("snap.stories.click_failed", error=str(exc)[:300])
            text = "لم يحفظ الاختيار. حاولوا مرة أخرى."
        channel = str(body.get("channel", {}).get("id", ""))
        thread = str((body.get("message") or {}).get("thread_ts") or "") or None
        client.chat_postEphemeral(channel=channel, user=user, text=text, thread_ts=thread)
        return False

    @app.action(PICK_ACTION)
    def pick_ideas(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        now, cfg, ids = datetime.now(UTC), load_stories(), chosen_ids(body)
        story_click(body, client, lambda s, v, u: pick(s, client, cfg, date.fromisoformat(v), ids, u, now))

    @app.action(NEW_IDEAS_ACTION)
    def new_ideas(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        week = str(body["actions"][0]["value"])
        if not story_click(
            body, client, lambda s, v, _: ask_new_ideas(s, load_stories(), date.fromisoformat(v))
        ):
            return
        channel = str(body.get("channel", {}).get("id", ""))
        ts = str((body.get("message") or {}).get("ts") or "")
        client.chat_postMessage(
            channel=channel,
            thread_ts=ts,
            text="أبحث عن أفكار جديدة، وستظهر في الرسالة الأصلية خلال دقائق.",
        )
        run_story_job("refresh", week, client=client, channel=channel, thread_ts=ts)

    @app.action(APPROVE_ACTION)
    def approve(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        now, cfg = datetime.now(UTC), load_stories()
        story_click(body, client, lambda s, v, u: approve_text(s, client, cfg, int(v), u, now))

    @app.action(RETRY_ACTION)
    def retry_job(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        if story_click(body, client, lambda s, v, _: retry(s, v)):
            message, channel = body.get("message") or {}, str(body.get("channel", {}).get("id", ""))
            client.chat_update(
                channel=channel, ts=str(message.get("ts")), text="أحاول مرة أخرى الآن.", blocks=[]
            )

    def story_decision(action: str, decision: str | None) -> None:
        def on_click(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
            ack()
            now, cfg = datetime.now(UTC), load_stories()
            story_click(body, client, lambda s, v, u: decide_story(s, client, cfg, int(v), decision, u, now))

        app.action(action)(on_click)

    story_decision(PUBLISHED_ACTION, PUBLISHED)
    story_decision(REJECTED_ACTION, REJECTED)
    story_decision(STORY_UNDO_ACTION, None)

    @app.view(REJECT_CALLBACK)
    def save_rejection(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        ack()
        decide(client, parse_reject(body["view"], str(body["user"]["id"])))

    return app


def serve() -> None:
    env = get_env()
    if not env.slack_bot_token or not env.slack_signing_secret:
        raise SystemExit(
            "SLACK_BOT_TOKEN and SLACK_SIGNING_SECRET are required for the Snapchat web service."
        )
    app = build_app(env.slack_bot_token, env.slack_signing_secret, snap_channel=env.slack_snapchat_channel)
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server

    from slack_bolt.adapter.wsgi import SlackRequestHandler

    slack = SlackRequestHandler(app)

    def wsgi(environ: dict[str, Any], start_response: Any) -> Any:
        path = environ.get("PATH_INFO", "")
        if path.startswith("/preview/"):
            return preview(path, start_response)
        if path == "/slack/events":
            return slack(environ, start_response)
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"not found"]

    class Server(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    port = int(os.environ.get("PORT", "10000"))
    log.info("snap.server.start", port=port)
    channel = env.slack_snapchat_channel
    if channel and channel.startswith(("C", "G")):
        threading.Thread(target=catch_up, args=(app.client, channel), daemon=True).start()
        threading.Thread(target=watchdog, args=(app.client, channel), daemon=True).start()
        threading.Thread(target=story_loop, args=(app.client, channel), daemon=True).start()
    make_server("0.0.0.0", port, wsgi, server_class=Server).serve_forever()


# Dry-run batches (`newsroom snap run --dry-run`) go to outbox/snapchat/<date>-<slot>-agent-<random>/.
# Their PNGs can be opened at /preview/<that folder>/<file> so a batch can be approved before it is sent.
# The random part of the folder name is the only key, so a batch can't be found without the shell output.
PREVIEW_ROOT = Path(os.environ.get("SNAP_OUTBOX_DIR", "outbox/snapchat"))  # /app is read-only on Render
PREVIEW_PATH = re.compile(r"^/preview/(\d{8}-\d{2}-agent-[0-9a-f]{16})/([\w-]+\.(?:png|jpg))$")


def preview(path: str, start_response: Any) -> list[bytes]:
    m = PREVIEW_PATH.match(path)
    file = PREVIEW_ROOT / m.group(1) / m.group(2) if m else None
    if file is None or not file.is_file():
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"not found"]
    kind = "image/png" if file.suffix == ".png" else "image/jpeg"
    start_response("200 OK", [("Content-Type", kind), ("Cache-Control", "no-store")])
    return [file.read_bytes()]
