"""Snapchat delivery to Slack: message layout, the «تعديل» window, photo checks, send and edit flows.

Slack and the photo downloads are faked; rendering is replaced by a stub PNG so these tests need no browser.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

from newsroom.db.models import SnapPostRow
from newsroom.snapchat import slack as snap
from newsroom.snapchat.photos import PhotoError, dark_band_edges, prepare_logo, prepare_photo

RLM = "\u200f"
REAL_RENDER_ROW_PNG = snap.render_row_png  # kept before the stub_render fixture replaces it


def jpeg(w: int, h: int, top_band: int = 0, color: tuple[int, int, int] = (200, 180, 160)) -> bytes:
    img = Image.effect_noise((w, h), 60).convert("RGB")
    img = Image.blend(img, Image.new("RGB", (w, h), color), 0.5)
    if top_band:
        img.paste((8, 8, 8), (0, 0, w, top_band))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def png_logo(w: int = 600, h: int = 200, margin: int = 80) -> bytes:
    img = Image.new("RGBA", (w + 2 * margin, h + 2 * margin), (255, 255, 255, 0))
    img.paste((0, 45, 161, 255), (margin, margin, margin + w, margin + h))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


# ── Photos ───────────────────────────────────────────────────────────────────────────────────────────


def test_dark_margin_above_a_bright_photo_is_trimmed() -> None:
    data, info = prepare_photo(jpeg(1400, 1600, top_band=70))
    assert info.trimmed[1] >= 68 and info.trimmed[0] == info.trimmed[2] == info.trimmed[3] == 0
    assert Image.open(io.BytesIO(data)).height <= 1600 - 68


def test_dark_background_that_fades_into_the_subject_is_kept() -> None:
    w, h = 1200, 1300
    img = Image.linear_gradient("L").resize((w, h)).convert("RGB")  # black at the top, fading to white
    assert dark_band_edges(img) == (0, 0, 0, 0)


def test_low_resolution_photo_is_refused() -> None:
    with pytest.raises(PhotoError, match="دقة الصورة منخفضة"):
        prepare_photo(jpeg(800, 600))


def test_photo_that_is_only_big_enough_before_trimming_is_refused() -> None:
    with pytest.raises(PhotoError):
        prepare_photo(jpeg(1080, 1200, top_band=100))


def test_logo_margins_are_trimmed_and_tiny_logos_refused() -> None:
    logo = Image.open(io.BytesIO(prepare_logo(png_logo())))
    assert logo.size == (600, 200)
    with pytest.raises(PhotoError):
        prepare_logo(png_logo(100, 40))


def test_unreadable_photo_gives_an_arabic_message() -> None:
    with pytest.raises(PhotoError, match="تعذّر فتح الصورة"):
        prepare_photo(b"<html>not an image</html>")


# ── Message layout (approved mock-up) ────────────────────────────────────────────────────────────────


def test_intro_names_the_day_slot_and_count() -> None:
    text, blocks = snap.render_intro(date(2026, 12, 18), "06:00", 8)
    assert text == "سناب بلكونة · الجمعة 18 ديسمبر · الصباح"
    body = blocks[0]["text"]["text"]
    assert body.startswith(RLM) and "8 منشورات جاهزة للنشر" in body


@pytest.mark.parametrize(
    ("n", "phrase"),
    [
        (1, "منشور واحد جاهز"),
        (2, "منشوران جاهزان"),
        (10, "10 منشورات جاهزة"),
        (15, "15 منشورًا جاهزًا"),
        (103, "103 منشورات جاهزة"),
    ],
)
def test_intro_count_grammar(n: int, phrase: str) -> None:
    assert f"{phrase} للنشر" in snap.render_intro(date(2026, 12, 18), "18:00", n)[1][0]["text"]["text"]


def test_post_message_has_number_image_source_and_both_buttons() -> None:
    text, blocks = snap.render_post_blocks(
        42, 3, 15, "شركة «منزل» تجمع 61.4 مليون دولار", "جولة بقيادة «بيكو كابيتال».", "",
        ["https://www.bloomberg.com/news/x"], "F123", "https://slack.com/files/F123",
    )  # fmt: skip
    assert text.startswith("3 من 15 · شركة «منزل»")
    assert blocks[1] == {
        "type": "image",
        "slack_file": {"id": "F123"},
        "alt_text": "شركة «منزل» تجمع 61.4 مليون دولار",
    }
    assert "bloomberg.com" in blocks[2]["elements"][0]["text"]
    edit, download, published, rejected = blocks[3]["elements"]
    assert (edit["text"]["text"], edit["action_id"], edit["value"]) == ("تعديل", snap.EDIT_ACTION, "42")
    assert (download["text"]["text"], download["url"]) == ("تحميل الصورة", "https://slack.com/files/F123")
    assert (published["action_id"], published["value"], published["style"]) == (
        snap.PUBLISH_ACTION,
        "42",
        "primary",
    )
    assert (rejected["action_id"], rejected["style"]) == (snap.REJECT_ACTION, "danger")
    assert snap.permalink_from_blocks(blocks) == "https://slack.com/files/F123"


def test_a_decided_post_shows_who_decided_and_can_be_undone() -> None:
    _, blocks = snap.render_post_blocks(
        42, 1, 9, "عنوان", "", "", [], "F1", "https://slack/F1", None, snap.REJECTED, "off_scope", "U7"
    )
    assert "✖️ لن يُنشر (الخبر خارج اهتمامنا) · سجّله <@U7>" in blocks[-2]["text"]["text"]
    assert [e["action_id"] for e in blocks[-1]["elements"]] == [
        snap.EDIT_ACTION, snap.DOWNLOAD_ACTION, snap.UNDO_ACTION
    ]  # fmt: skip


def test_reject_form_and_decision_round_trip() -> None:
    session, slack = FakeSession(), FakeSlack()
    session.rows.append(row())
    view = snap.reject_modal(row(), "C1", "https://slack/FOLD")
    state = {
        "reason": {"value": {"selected_option": {"value": "old"}}},
        "note": {"value": {"value": "  نشرناه أمس "}},
    }
    req = snap.parse_reject({"private_metadata": view["private_metadata"], "state": {"values": state}}, "U3")
    assert (req.decision, req.reason, req.note, req.permalink) == (
        snap.REJECTED,
        "old",
        "نشرناه أمس",
        "https://slack/FOLD",
    )
    now = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)
    r = snap.apply_decision(session, slack, req, now)  # type: ignore[arg-type]
    assert (r.decision, r.decision_reason, r.decision_note, r.decided_by, r.decided_at) == (
        "rejected", "old", "نشرناه أمس", "U3", now
    )  # fmt: skip
    update = slack.calls[-1][1]
    assert update["ts"] == "111.1" and update["blocks"][1]["slack_file"]["id"] == "FOLD"
    undo = snap.DecisionRequest(
        row_id=7, channel="C1", user="U3", decision=None, permalink="https://slack/FOLD"
    )
    r = snap.apply_decision(session, slack, undo, now)  # type: ignore[arg-type]
    assert (r.decision, r.decision_reason, r.decided_by) == (None, None, None)
    assert slack.calls[-1][1]["blocks"][-1]["elements"][2]["action_id"] == snap.PUBLISH_ACTION


def test_edit_window_can_set_the_decision() -> None:
    view = snap.edit_modal(row(decision="published", decided_by="U1"), "C1")
    decision_block = next(b for b in view["blocks"] if b["block_id"] == "decision")
    assert decision_block["element"]["initial_option"]["value"] == "published"
    state = {
        "headline": {"value": {"value": "عنوان"}},
        "decision": {"value": {"selected_option": {"value": "rejected"}}},
        "reason": {"value": {"selected_option": {"value": "design"}}},
    }
    req = snap.parse_submission(
        {"private_metadata": view["private_metadata"], "state": {"values": state}}, "U2"
    )
    assert (req.decision, req.reason) == ("rejected", "design")
    state["decision"] = {"value": {"selected_option": {"value": "none"}}}
    req = snap.parse_submission(
        {"private_metadata": view["private_metadata"], "state": {"values": state}}, "U2"
    )
    assert req.decision is None


def test_slack_markup_in_headlines_is_escaped() -> None:
    _, blocks = snap.render_post_blocks(1, 1, 1, "A&B <!channel>", "", "", [], "F", "https://x")
    assert "<!channel>" not in blocks[0]["text"]["text"] and "&lt;!channel&gt;" in blocks[0]["text"]["text"]


def row(**kw: Any) -> SnapPostRow:
    defaults: dict[str, Any] = dict(
        id=7, send_date=date(2026, 12, 18), slot="18:00", position=2, total=8,
        headline="«كنتاكي» تطلق قائمة «دكتور دوم»", caption="برغر بخبز أسود.", source="", source_urls=[],
        template="beige", photo=jpeg(1200, 1300), company_logo=None, slack_channel="C1", slack_ts="111.1",
        slack_file_id="FOLD", edited_by=None,
    )  # fmt: skip
    defaults.update(kw)
    return SnapPostRow(**defaults)


def test_edit_window_is_prefilled_and_round_trips() -> None:
    view = snap.edit_modal(row(), "C1")
    assert view["title"]["text"] == "تعديل المنشور 2"
    assert view["submit"]["text"] == "حفظ وإعادة التصميم" and view["close"]["text"] == "إلغاء"
    assert view["blocks"][0]["element"]["initial_value"] == "«كنتاكي» تطلق قائمة «دكتور دوم»"
    state = {
        "headline": {"value": {"value": "  عنوان   جديد "}},
        "caption": {"value": {"value": "وصف قصير."}},
        "photo": {"value": {"type": "file_input", "files": [
            {"id": "F9", "url_private_download": "https://files.slack.com/files-pri/T/F9/download/p.jpg"}]}},
        "logo": {"value": {"type": "file_input", "files": []}},
    }  # fmt: skip
    req = snap.parse_submission(
        {"private_metadata": view["private_metadata"], "state": {"values": state}}, "U9"
    )
    assert (req.row_id, req.channel, req.user) == (7, "C1", "U9")
    assert view["blocks"][2]["element"]["type"] == "file_input"
    assert view["blocks"][2]["element"]["max_files"] == 1
    assert (req.headline, req.photo_file, req.logo_file, req.errors) == (
        "عنوان جديد",
        "https://files.slack.com/files-pri/T/F9/download/p.jpg",
        None,
        {},
    )


def test_edit_window_rejects_long_copy() -> None:
    state = {
        "headline": {"value": {"value": "كلمة " * 30}},
        "caption": {"value": {"value": "و" * 200}},
    }
    req = snap.parse_submission(
        {"private_metadata": json.dumps({"id": 1, "channel": "C"}), "state": {"values": state}}, "U"
    )
    assert set(req.errors) == {"headline", "caption"}


# ── Send and edit flows ──────────────────────────────────────────────────────────────────────────────


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[SnapPostRow] = []

    def add(self, r: SnapPostRow) -> None:
        self.rows.append(r)

    def flush(self) -> None:
        for n, r in enumerate(self.rows, start=1):
            r.id = r.id or n

    def get(self, _model: Any, key: int) -> SnapPostRow | None:
        return next((r for r in self.rows if r.id == key), None)

    def scalar(self, _q: Any) -> int | None:
        return max((r.position for r in self.rows if r.slot == snap.SUGGEST_SLOT), default=None)


class FakeSlack:
    def __init__(self, not_ready: int = 0) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.not_ready = not_ready
        self.n = 0

    def _resp(self, data: dict[str, Any]) -> SlackResponse:
        return SlackResponse(
            client=None, http_verb="POST", api_url="", req_args={}, data=data, headers={}, status_code=200
        )

    def files_upload_v2(self, **kw: Any) -> SlackResponse:
        self.n += 1
        self.calls.append(("upload", kw))
        return self._resp({"file": {"id": f"F{self.n}", "permalink": f"https://slack/F{self.n}"}})

    def chat_postMessage(self, **kw: Any) -> SlackResponse:  # noqa: N802
        if kw.get("blocks") and kw["blocks"][1:2] and "slack_file" in kw["blocks"][1] and self.not_ready:
            self.not_ready -= 1
            raise SlackApiError("not ready", self._resp({"ok": False, "error": "invalid_blocks"}))
        self.calls.append(("post", kw))
        return self._resp({"ts": f"{len(self.calls)}.0", "channel": "C1"})

    def chat_update(self, **kw: Any) -> SlackResponse:
        self.calls.append(("update", kw))
        return self._resp({"ok": True})

    def files_delete(self, **kw: Any) -> SlackResponse:
        self.calls.append(("delete", kw))
        return self._resp({"ok": True})


@pytest.fixture
def stub_render(monkeypatch: pytest.MonkeyPatch) -> list[SnapPostRow]:
    rendered: list[SnapPostRow] = []

    def fake(r: SnapPostRow, out: Path) -> Path:
        rendered.append(r)
        out.write_bytes(b"png")
        return out

    monkeypatch.setattr(snap, "render_row_png", fake)
    monkeypatch.setattr(snap.time, "sleep", lambda _s: None)
    return rendered


def test_send_posts_intro_then_one_message_per_post(stub_render: list[SnapPostRow]) -> None:
    session, slack = FakeSession(), FakeSlack(not_ready=1)
    posts = [
        snap.OutgoingPost(
            headline=f"عنوان {i}", caption="وصف.", photo=jpeg(1200, 1300), company_logo=png_logo()
        )
        for i in (1, 2)
    ]
    rows = snap.send_posts(session, slack, "C1", posts, date(2026, 12, 18), "06:00")  # type: ignore[arg-type]
    kinds = [k for k, _ in slack.calls]
    assert kinds == ["post", "upload", "post", "upload", "post"]
    assert "سناب بلكونة" in slack.calls[0][1]["text"]
    assert [r.slack_ts for r in rows] == ["3.0", "5.0"] and [r.slack_file_id for r in rows] == ["F1", "F2"]
    assert [(r.position, r.total, r.slot) for r in rows] == [(1, 2, "06:00"), (2, 2, "06:00")]
    assert slack.calls[2][1]["blocks"][-1]["elements"][0]["value"] == "1"


def test_a_low_quality_photo_stops_the_send_before_anything_reaches_slack(
    stub_render: list[SnapPostRow],
) -> None:
    session, slack = FakeSession(), FakeSlack()
    posts = [
        snap.OutgoingPost(headline="جيد", caption="", photo=jpeg(1200, 1300)),
        snap.OutgoingPost(headline="صورة صغيرة", caption="", photo=jpeg(640, 480)),
    ]
    with pytest.raises(PhotoError, match="المنشور 2"):
        snap.send_posts(session, slack, "C1", posts, date(2026, 12, 18), "06:00")  # type: ignore[arg-type]
    assert slack.calls == [] and session.rows == []


def test_edit_redesigns_and_replaces_the_image(stub_render: list[SnapPostRow]) -> None:
    session, slack = FakeSession(), FakeSlack()
    session.rows.append(row())
    new_photo = jpeg(1500, 1700, top_band=60)
    seen: list[str] = []

    def answer(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("authorization", ""))
        return httpx.Response(200, content=new_photo, headers={"content-type": "image/jpeg"})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    slack.token = "xoxb-test"  # type: ignore[attr-defined]
    req = snap.EditRequest(row_id=7, channel="C1", user="U9", headline="عنوان مُعدّل", caption="وصف.",
                           photo_file="https://files.slack.com/files-pri/T/F9/download/new.jpg")  # fmt: skip
    r = snap.apply_edit(session, slack, req, http)  # type: ignore[arg-type]
    assert (r.headline, r.edited_by, r.slack_file_id) == ("عنوان مُعدّل", "U9", "F1")
    assert (
        Image.open(io.BytesIO(r.photo or b"")).height <= 1700 - 58
    )  # dark margin trimmed from the new photo
    update = next(kw for k, kw in slack.calls if k == "update")
    assert update["ts"] == "111.1" and update["blocks"][1]["slack_file"]["id"] == "F1"
    assert "<@U9>" in update["blocks"][2]["elements"][0]["text"]
    assert ("delete", {"file": "FOLD"}) in slack.calls
    assert seen == ["Bearer xoxb-test"]  # the upload is fetched with the bot token


def test_edit_with_an_unreachable_photo_changes_nothing(stub_render: list[SnapPostRow]) -> None:
    session, slack = FakeSession(), FakeSlack()
    session.rows.append(row())
    http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
    req = snap.EditRequest(row_id=7, channel="C1", user="U9", headline="جديد", caption="",
                           photo_file="https://files.slack.com/files-pri/T/F9/download/x.jpg")  # fmt: skip
    with pytest.raises(PhotoError, match="تعذّر تحميل الملف المرفوع"):
        snap.apply_edit(session, slack, req, http)  # type: ignore[arg-type]
    assert session.rows[0].headline == "«كنتاكي» تطلق قائمة «دكتور دوم»" and slack.calls == []


def test_edit_without_files_read_scope_says_so(stub_render: list[SnapPostRow]) -> None:
    session, slack = FakeSession(), FakeSlack()
    session.rows.append(row())
    page = httpx.Response(200, content=b"<html>sign in</html>", headers={"content-type": "text/html"})
    http = httpx.Client(transport=httpx.MockTransport(lambda req: page))
    req = snap.EditRequest(row_id=7, channel="C1", user="U9", headline="جديد", caption="",
                           logo_file="https://files.slack.com/files-pri/T/F9/download/l.png")  # fmt: skip
    with pytest.raises(PhotoError, match="files:read"):
        snap.apply_edit(session, slack, req, http)  # type: ignore[arg-type]


def test_edit_after_the_photo_was_pruned_asks_for_a_new_photo() -> None:
    with pytest.raises(PhotoError, match="انتهت مدة حفظ الصورة"):
        REAL_RENDER_ROW_PNG(row(photo=None), Path("unused.png"))


def test_delivery_settings() -> None:
    from newsroom.snapchat.design import load_settings

    s = load_settings()
    assert s.schedule.send_times_riyadh == ["06:00", "18:00"]
    assert (s.slack.channel, s.slack.photo_retention_days) == ("#balaconah-snapchat", 3)


def test_prune_only_touches_old_photos() -> None:
    class Result:
        rowcount = 4

    class S:
        stmt: Any = None

        def execute(self, stmt: Any) -> Result:
            S.stmt = stmt
            return Result()

    n = snap.prune_photos(S(), 3, datetime(2026, 12, 18, 12, tzinfo=UTC))  # type: ignore[arg-type]
    assert n == 4
    compiled = S.stmt.compile()
    assert "snap_posts.send_date <" in str(compiled) and compiled.params["send_date_1"] == date(2026, 12, 15)


def test_web_service_rejects_bad_copy_in_the_window_without_closing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import hmac
    import time as _time
    from urllib.parse import urlencode

    from slack_bolt.request import BoltRequest
    from slack_sdk import WebClient

    from newsroom.snapchat.server import build_app

    fake_auth = FakeSlack()._resp({"ok": True, "user_id": "UBOT", "bot_id": "B1", "team_id": "T1"})
    monkeypatch.setattr(WebClient, "auth_test", lambda self, **kw: fake_auth)  # no network in tests
    secret = "test-secret"
    app = build_app("xoxb-test", secret, verify_token=False)
    payload = {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": "U9"},
        "api_app_id": "A1",
        "view": {
            "id": "V1",
            "type": "modal",
            "callback_id": snap.EDIT_CALLBACK,
            "private_metadata": json.dumps({"id": 7, "channel": "C1"}),
            "state": {"values": {"headline": {"value": {"value": ""}}}},
        },
    }
    body = urlencode({"payload": json.dumps(payload)})
    ts = str(int(_time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    headers = {
        "content-type": ["application/x-www-form-urlencoded"],
        "x-slack-request-timestamp": [ts],
        "x-slack-signature": [sig],
    }
    resp = app.dispatch(BoltRequest(body=body, headers=headers))
    assert resp.status == 200
    assert json.loads(resp.body) == {"response_action": "errors", "errors": {"headline": "العنوان مطلوب."}}

    forged = app.dispatch(BoltRequest(body=body, headers={**headers, "x-slack-signature": ["v0=bad"]}))
    assert forged.status == 401


def test_a_suggestion_is_posted_under_its_link(stub_render: list[SnapPostRow]) -> None:
    session, slack = FakeSession(), FakeSlack()
    post = snap.OutgoingPost(headline="«Squarespace» تكشف هويتها", caption="وصف.", photo=jpeg(1200, 1300),
                             source_urls=["https://x.com/a/status/1"])  # fmt: skip
    r = snap.send_suggestion(session, slack, "C1", "99.9", post, "U5", date(2026, 12, 19))  # type: ignore[arg-type]
    r2 = snap.send_suggestion(session, slack, "C1", "99.9", post, "U5", date(2026, 12, 19))  # type: ignore[arg-type]
    assert (r.slot, r.position, r.suggested_by, r2.position) == ("suggest", 1, "U5", 2)
    msg = next(kw for k, kw in slack.calls if k == "post")
    assert msg["thread_ts"] == "99.9" and msg["text"] == "«Squarespace» تكشف هويتها"  # no "1 من 1"
    assert "اقتراح من <@U5>" in msg["blocks"][2]["elements"][0]["text"]
