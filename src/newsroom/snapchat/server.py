"""Always-on web service for the «تعديل» button in #balaconah-snapchat (decision A14).

Slack sends button clicks and window submissions here (Interactivity Request URL:
``https://<service>.onrender.com/slack/events``). Requests are verified with SLACK_SIGNING_SECRET.
Re-rendering takes a few seconds, longer than Slack's 3-second limit, so each handler answers at once
and does the work in a lazy listener (a background thread).
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from slack_bolt import Ack, App
from slack_sdk import WebClient

from newsroom.config import get_env
from newsroom.db.models import SnapPostRow
from newsroom.db.session import session_scope
from newsroom.snapchat.photos import PhotoError
from newsroom.snapchat.slack import (
    DOWNLOAD_ACTION,
    EDIT_ACTION,
    EDIT_CALLBACK,
    apply_edit,
    edit_modal,
    parse_submission,
)

log = structlog.get_logger()


def build_app(token: str, signing_secret: str, verify_token: bool = True) -> App:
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
    return app


def serve() -> None:
    env = get_env()
    if not env.slack_bot_token or not env.slack_signing_secret:
        raise SystemExit(
            "SLACK_BOT_TOKEN and SLACK_SIGNING_SECRET are required for the Snapchat web service."
        )
    app = build_app(env.slack_bot_token, env.slack_signing_secret)
    app.start(port=int(os.environ.get("PORT", "10000")), path="/slack/events")
