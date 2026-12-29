"""Changing a post by replying in its Slack thread (Razan, 19 Dec 2026)."""

from __future__ import annotations

import io
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from newsroom.config import load_config
from newsroom.db.models import SnapPostRow
from newsroom.snapchat import agent as ag
from newsroom.snapchat import designer as dz
from newsroom.snapchat import revise as rv
from newsroom.snapchat import suggest as sg
from newsroom.snapchat.copydesk import SharperCopy
from newsroom.snapchat.photos import PHOTO_H, PHOTO_W, SNAP_SAFE_TOP, before_after
from newsroom.snapchat.rebrand import BG, RebrandLayout
from newsroom.snapchat.server import edit_reply, is_praise
from tests.snap_design import answer, fake_render


def jpeg(w: int, h: int, colour: tuple[int, int, int] = (5, 10, 60)) -> bytes:
    img = Image.new("RGB", (w, h), colour)
    img.paste((250, 250, 250), (w // 10, h // 3, w - w // 10, 2 * h // 3))  # e.g. two logos across the width
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def test_only_peoples_replies_in_threads_of_the_channel_count() -> None:
    reply = {
        "channel": "C1",
        "channel_type": "group",
        "user": "U1",
        "ts": "2.0",
        "thread_ts": "1.0",
        "text": "عدل",
    }
    assert edit_reply(reply, "C1")
    assert not edit_reply(reply | {"thread_ts": None}, "C1")  # a top-level message is a suggestion
    assert not edit_reply(reply | {"bot_id": "B1"}, "C1")
    assert not edit_reply(reply | {"subtype": "message_changed"}, "C1")
    assert edit_reply(reply | {"subtype": "file_share"}, "C1")  # a reply with a picture attached
    assert not edit_reply(reply | {"channel": "C2"}, "C1")
    assert not edit_reply(reply | {"text": " "}, "C1")


class FakeLLM:
    def __init__(self, plan: rv.RevisionPlan) -> None:
        self.plan = plan
        self.user = ""

    def parse(
        self, *, agent: str, system: Any, user: Any, output_model: Any, session: Any, run_id: Any
    ) -> Any:
        if agent == "snapchat_designer":
            return answer({"output_model": output_model, "user": user})
        if output_model is SharperCopy:
            self.draft = user
            return SharperCopy(news="x", options=[], headline="عنوان أوضح", caption="وصف أوضح")
        assert agent == "snapchat_editor" and output_model is rv.RevisionPlan
        assert rv.REVISE_RULES in system
        self.user = user
        return self.plan


def deps(plan: rv.RevisionPlan) -> ag.AgentDeps:
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    return ag.AgentDeps(llm=FakeLLM(plan), collectors=[], http=http, library=ag.LogoLibrary())


def row() -> SnapPostRow:
    return SnapPostRow(
        id=7, send_date=date(2026, 12, 19), slot="suggest", position=1, total=1,
        headline="قديم", caption="نص",
        source_urls=["https://x.com/a/status/1"], template="beige", photo=jpeg(1200, 675),
    )  # fmt: skip


def test_chat_in_a_thread_changes_nothing() -> None:
    plan = rv.RevisionPlan(is_edit_request=False, headline="x", caption="y", photo="other", reply="")
    r = row()
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "حلو!")  # type: ignore[arg-type]
    assert (r.headline, r.caption) == ("قديم", "نص")


def test_new_words_are_saved() -> None:
    plan = rv.RevisionPlan(
        is_edit_request=True, headline="جديد", caption="نص جديد", photo="keep", reply="غيّرت العنوان"
    )
    r = row()
    photo = r.photo
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "غيّر العنوان")  # type: ignore[arg-type]
    assert (r.headline, r.caption, r.photo) == ("جديد", "نص جديد", photo)


def test_weak_wording_is_rewritten_from_the_story(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 24 Dec 2026: «صياغة الخبر مو واضحة» gave another unclear headline, written without the story."""
    read = SimpleNamespace(title="Lawmakers write to Netflix", text="They want free matches.")
    monkeypatch.setattr(sg, "read_source", lambda _url, _http: read)
    plan = rv.RevisionPlan(
        is_edit_request=True, headline="قديم", caption="نص", rewrite=True, photo="keep", reply="تم"
    )
    r, d = row(), deps(plan)
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "صياغة الخبر مو واضحة")  # type: ignore[arg-type]
    assert (r.headline, r.caption) == ("عنوان أوضح", "وصف أوضح")
    assert "They want free matches." in d.llm.draft and "صياغة الخبر مو واضحة" in d.llm.draft  # type: ignore[attr-defined]


def test_a_missing_logo_does_not_drop_the_rest_of_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Muath, 26 Dec 2026: «صياغة الخبر مو واضحة، واضف الشعارات» changed nothing because of the logos."""
    monkeypatch.setattr(sg, "read_source", lambda _url, _http: SimpleNamespace(title="t", text="x"))
    base = dict(is_edit_request=True, headline="قديم", caption="نص", photo="keep", reply="تم")
    logos = [rv.LogoWish(name="Unknown Reserve")]
    r = row()
    plan = rv.RevisionPlan(**base, rewrite=True, logos=logos)  # type: ignore[arg-type]
    out = rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "وضح الصياغة واضف الشعارات")  # type: ignore[arg-type]
    assert r.headline == "عنوان أوضح"
    assert not out.done and "Unknown Reserve" in out.reply
    only_logo = rv.RevisionPlan(**base, logos=logos)  # type: ignore[arg-type]
    with pytest.raises(rv.RevisionError):
        rv.revise_post(None, load_config(), ag.AgentOpts(), deps(only_logo), row(), "اضف الشعار")  # type: ignore[arg-type]


def side_by_side() -> bytes:
    """A rebrand picture: old logo on the left, new logo on the right, light background."""
    img = Image.new("RGB", (1200, 675), (240, 240, 235))
    img.paste((200, 20, 20), (100, 250, 500, 420))
    img.paste((20, 20, 200), (700, 280, 1100, 400))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def test_before_after_stacks_old_logo_above_new() -> None:
    out = Image.open(io.BytesIO(before_after(side_by_side()))).convert("RGB")
    assert abs(out.width / out.height - PHOTO_W / PHOTO_H) < 0.01
    top = out.crop((0, 0, out.width, round((SNAP_SAFE_TOP + 40) / PHOTO_H * out.height)))
    lo, hi = top.convert("L").getextrema()
    assert hi - lo < 12  # nothing under Snapchat's buttons
    red_rows = [
        y
        for y in range(out.height)
        if out.getpixel((out.width // 2, y))[0] > 150 > out.getpixel((out.width // 2, y))[2]
    ]
    blue_rows = [
        y
        for y in range(out.height)
        if out.getpixel((out.width // 2, y))[2] > 150 > out.getpixel((out.width // 2, y))[0]
    ]
    assert red_rows and blue_rows and max(red_rows) < min(blue_rows)  # old on top, new below


def test_rebrand_is_redrawn_from_the_source_logos_not_the_current_photo() -> None:
    plan = rv.RevisionPlan(
        is_edit_request=True, headline="قديم", caption="نص", photo="before_after", reply="تم"
    )
    source = side_by_side()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.fxtwitter.com":
            photos = [{"url": "https://pbs.twimg.com/media/x.jpg"}]
            return httpx.Response(200, json={"tweet": {"text": "هوية", "media": {"photos": photos}}})
        if req.url.host == "pbs.twimg.com":
            return httpx.Response(200, content=source, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is RebrandLayout:
                return RebrandLayout(layout="side_by_side", image=1, old_side="left")
            return super().parse(**kw)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    d = ag.AgentDeps(llm=LLM(plan), collectors=[], http=http, library=ag.LogoLibrary())
    r = row()
    r.company_logo = b"logo"
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "الشعارات ناقصة")  # type: ignore[arg-type]
    assert r.company_logo is None
    out = Image.open(io.BytesIO(r.photo or b"")).convert("RGB")
    assert out.getpixel((5, 5)) == pytest.approx(BG, abs=3)  # the template's background, not the source's


def test_attached_picture_becomes_the_photo() -> None:
    plan = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="attached", reply="تم")
    r = row()
    mine = jpeg(1600, 1700, (120, 30, 30))
    d = deps(plan)
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "استخدم هذي", attached=[mine])  # type: ignore[arg-type]
    img = Image.open(io.BytesIO(r.photo or b"")).convert("RGB")
    assert img.getpixel((5, img.height // 2))[0] > 90  # the attached picture's colour, not the old navy


def test_praise_gets_a_heart_not_an_edit() -> None:
    for t in ["حلو", "حلو مره", "يعطيك العافية", "شطور 😍", "Nice!", "❤️❤️", "كفو", "أبدعت", "شاطرين", "شاطرة"]:
        assert is_praise(t), t
    for t in ["حلو بس كبّر الشعار", "غيّر العنوان", "الشعارات ناقصة", "حلو، خل الصورة كاملة"]:
        assert not is_praise(t), t


def test_a_small_attached_picture_is_upscaled_not_refused() -> None:
    plan = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="attached", reply="تم")
    r = row()
    small = jpeg(500, 520, (120, 30, 30))  # needs ~2.2× to cover 1080×1150
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "هذي الصورة", attached=[small])  # type: ignore[arg-type]
    img = Image.open(io.BytesIO(r.photo or b""))
    assert img.width >= PHOTO_W and img.height >= PHOTO_H


def test_the_thread_so_far_is_given_with_the_reply() -> None:
    messages = [
        {"ts": "1.0", "bot_id": "B1", "text": "المنشور"},
        {"ts": "2.0", "user": "U1", "text": "الصورة تكون للشخص فقط بدون نصوص"},
        {"ts": "3.0", "bot_id": "B1", "text": "✅ غيّرت الصورة"},
        {"ts": "4.0", "user": "U1", "text": "ما تغير شي"},
    ]
    history = rv.thread_history(messages, "4.0")
    assert history[1] == ("team", "الصورة تكون للشخص فقط بدون نصوص") and len(history) == 3
    assert rv.thread_ts_list(messages) == ["1.0", "3.0"]
    plan = rv.RevisionPlan(is_edit_request=False, headline="قديم", caption="نص", photo="keep", reply="")
    d = deps(plan)
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, row(), "ما تغير شي", history=history)  # type: ignore[arg-type]
    assert "بدون نصوص" in d.llm.user and "EARLIER IN THE THREAD" in d.llm.user  # type: ignore[attr-defined]


def test_another_photo_is_never_a_copy_of_the_current_one() -> None:
    from newsroom.snapchat.photos import looks_same, prepare_photo

    current, _ = prepare_photo(jpeg(1600, 1700, (150, 90, 60)))
    copy_, _ = prepare_photo(jpeg(2000, 2125, (150, 90, 60)))  # same picture, bigger

    assert looks_same(current, copy_)
    img = Image.new("RGB", (1600, 1700), (230, 200, 120))
    img.paste((40, 40, 40), (0, 0, 800, 1700))  # a different picture: dark left half
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    assert not looks_same(current, buf.getvalue())


def test_asking_for_the_logo_adds_it_when_the_post_has_none() -> None:
    plan = rv.RevisionPlan(
        is_edit_request=True, headline="قديم", caption="نص", photo="keep", reply="تم",
        logo_company="Acme", logo_domain="acme.example",
    )  # fmt: skip
    d = deps(plan)
    d.library.find = lambda name, domain: b"LOGO" if name == "Acme" else None  # type: ignore[method-assign]
    r = row()
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "حط اللوقو")  # type: ignore[arg-type]
    assert r.company_logo == b"LOGO"


def test_two_clubs_logos_go_side_by_side_in_the_box() -> None:
    """The Super Cup post, 23 Dec 2026: «حط شعارات نادي النصر ونادي الأهلي» was refused six times."""
    from newsroom.snapchat.photos import logo_row_count

    logo = io.BytesIO()
    Image.new("RGBA", (300, 300), (200, 160, 20, 255)).save(logo, format="PNG")
    plan = rv.RevisionPlan(
        is_edit_request=True, headline="قديم", caption="نص", photo="keep", reply="تم",
        logos=[rv.LogoWish(name="Al Nassr FC"), rv.LogoWish(name="Al Ahli Saudi FC")],
        if_logo_missing="keep_box",
    )  # fmt: skip
    d = deps(plan)
    d.library.find = lambda name, domain: logo.getvalue()  # type: ignore[method-assign,assignment]
    r = row()
    r.company_logo = logo.getvalue()  # one club's logo is there already: the row replaces it
    photo = r.photo
    rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "اضف شعار الاهلي لشعار النصر")  # type: ignore[arg-type]
    assert logo_row_count(r.company_logo) == 2 and r.photo == photo

    d.library.find = lambda name, domain: logo.getvalue() if "Nassr" in name else None  # type: ignore[method-assign,assignment,operator]
    with pytest.raises(rv.RevisionError, match="Al Ahli Saudi FC"):  # never one club without the other
        rv.revise_post(None, load_config(), ag.AgentOpts(), d, row(), "حط الشعارين")  # type: ignore[arg-type]


def test_a_reply_under_a_refused_suggestion_retries_its_link() -> None:
    from newsroom.snapchat.revise import refused_suggestion

    link = "https://x.com/THEWOLFOFTASI/status/2133944375126130865"
    messages = [
        {"ts": "1.0", "user": "U1", "text": f"<{link}>"},
        {"ts": "2.0", "bot_id": "B1", "text": "لم أصمّم هذا الاقتراح: لم أجد صورة"},
        {"ts": "3.0", "user": "U1", "text": "دور أنت"},
    ]
    assert refused_suggestion(messages, "1.0") == link
    # a thread started by the bot (a normal post) is not a suggestion
    assert refused_suggestion([{"ts": "1.0", "bot_id": "B1", "text": link}], "1.0") is None
    # gives up after three refusals
    many = messages + [{"ts": f"{i}.5", "bot_id": "B1", "text": "لم أصمّم هذا الاقتراح"} for i in (4, 5)]
    assert refused_suggestion(many, "1.0") is None


def test_a_picture_attached_earlier_in_the_thread_is_used() -> None:
    """Muath, 22 Dec 2026: «خليها بالنص» after attaching a picture got «لم أجد صورة مرفقة»."""
    plan = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="attached", reply="تم")
    r = row()
    earlier = jpeg(1600, 1700, (120, 30, 30))
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "خليها بالنص", earlier=[earlier])  # type: ignore[arg-type]
    img = Image.open(io.BytesIO(r.photo or b"")).convert("RGB")
    assert img.getpixel((5, img.height // 2))[0] > 90


def png(w: int, h: int, colour: tuple[int, int, int], seed: int = 1) -> bytes:
    """A picture with something in it, so two of them look different."""
    img = Image.new("RGB", (w, h), colour)
    for i in range(6):
        x = (i * 37 * seed) % 80
        img.paste((255 - 40 * i, 30 * i, 20 * seed), (w * x // 100, h * i // 7, w * (x + 20) // 100, h))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


BARQ = "https://x.com/barq/status/2135427533780787483"


def x_http(photos: dict[str, bytes]) -> httpx.Client:
    """X answering through fxtwitter with these pictures."""

    def answer_x(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.fxtwitter.com":
            media = {"photos": [{"url": u} for u in photos]}
            return httpx.Response(200, json={"tweet": {"text": "خبر", "media": media}})
        body = photos.get(str(req.url).split("?")[0])
        return httpx.Response(200, content=body) if body else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(answer_x))


def test_the_pictures_of_an_x_post_linked_in_a_reply_are_used() -> None:
    """Razan, 22 Dec 2026: «استعمل الصورة الموجودة هنا» with a link got the company's name on a card."""
    one, two = png(1920, 1080, (9, 9, 90)), png(1920, 1080, (90, 9, 9), 2)
    http = x_http({"https://pbs.twimg.com/media/A.jpg": one, "https://pbs.twimg.com/media/B.jpg": two})
    assert rv.linked_images(f"<{BARQ}?s=46|{BARQ}?s=46>\nاستعمل الصورة الموجودة هنا", http) == [one, two]
    assert rv.linked_images("https://x.com/a/status/1", deps(PLAN).http) == []  # unreadable: no crash


PLAN = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="attached", reply="تم")


def test_the_teams_pictures_in_a_thread_are_found_in_order() -> None:
    def msg(ts: str, url: str, **more: Any) -> dict[str, Any]:
        return {"ts": ts, "files": [{"mimetype": "image/jpeg", "url_private_download": url}]} | more

    linked = png(800, 600, (1, 2, 3))
    http = x_http({"https://pbs.twimg.com/media/A.jpg": linked})
    messages = [
        {"ts": "1.0", "text": "https://x.com/story/status/9"},  # the story itself, not a picture sent
        msg("2.0", "a"),
        msg("3.0", "bot", bot_id="B1"),
        {"ts": "3.5", "text": f"<{BARQ}>"},
        msg("4.0", "b"),
        msg("6.0", "later"),
    ]
    got = rv.thread_pictures(messages, "1.0", "5.0", lambda u: u.encode(), http)
    assert got == [b"a", linked, b"b"]


def test_the_second_picture_means_the_second_picture() -> None:
    """Razan, 22 Dec 2026: «استخدم الصورة الثانية» got the first one again, three times."""
    first, second = png(900, 506, (9, 9, 90)), png(900, 506, (90, 9, 9), 2)
    assert rv.chosen_picture(2, [first, second], []) == second
    assert rv.chosen_picture(0, [first], [second]) == second
    assert rv.chosen_picture(0, [first, second], []) == second
    assert rv.chosen_picture(1, [], []) is None
    prompt = rv.revision_prompt(row(), "استخدم الثانية", earlier=[first], attached=[second])
    labels = [b["text"] for b in prompt if isinstance(b, dict) and b["type"] == "text"]
    assert "Picture 1 (sent earlier in the thread):" in labels
    assert "Picture 2 (came with this reply):" in labels


def test_the_biggest_copy_of_the_same_picture_is_used() -> None:
    """A phone copy of 900 pixels was used although the X post had the same picture at 1920."""
    big = png(1920, 1080, (9, 9, 90))
    out = io.BytesIO()
    Image.open(io.BytesIO(big)).resize((900, 506)).save(out, format="JPEG", quality=80)
    assert rv.chosen_picture(3, [big, png(900, 506, (90, 9, 9), 2)], [out.getvalue()]) == big


def revise(plan: rv.RevisionPlan, r: SnapPostRow, text: str, **more: Any) -> rv.RevisionPlan:
    return rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, text, **more)  # type: ignore[arg-type]


def test_a_wide_team_picture_fills_the_width_and_can_be_enlarged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 22 Dec 2026: «كبر الصورة شوي» got «ما أقدر أكبّر الصورة»."""
    wide = png(1920, 1080, (9, 90, 9))
    sizes: list[int] = []
    real = Image.Image.paste

    def spy(self: Image.Image, im: Any, *a: Any, **k: Any) -> None:
        if isinstance(im, Image.Image) and self.size == (PHOTO_W, PHOTO_H) and im.width == PHOTO_W:
            sizes.append(im.height)
        real(self, im, *a, **k)

    monkeypatch.setattr(Image.Image, "paste", spy)
    rv.team_picture(wide)
    rv.wide_picture(wide, True, rv.CLOSER)
    assert sizes == [608, 759]
    monkeypatch.undo()
    monkeypatch.setattr(dz, "render_design", fake_render)
    r = row()
    r.photo = jpeg(PHOTO_W, PHOTO_H)
    before = r.photo
    plan = revise(PLAN.model_copy(update={"photo": "keep", "enlarge": True}), r, "كبر الصورة شوي")
    assert plan.done and r.photo != before


def test_a_picture_is_never_traded_for_a_name_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 22 Dec 2026: asking for a better picture replaced the picture with the company's name, and the
    answer still said ✅."""
    card = dz.Designed(b"card", "name-card", None, dz.NOTE_NAME)
    monkeypatch.setattr(rv.Designer, "design", lambda self, brief: card)
    r = row()
    before = r.photo
    r.company_logo = b"logo"
    plan = revise(PLAN.model_copy(update={"photo": "other"}), r, "جودة الصورة ضعيفة")
    assert r.photo == before and r.company_logo == b"logo"
    assert not plan.done and plan.reply == rv.NOTE_KEPT_PICTURE


def test_a_logo_the_team_offered_stands_in_when_no_photo_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """«جب لي صورة ثانية يا شعار وزارة التجارة او سيارة سعودية» kept the old picture (28 Dec 2026); the photo
    libraries are also asked a second time when the first try brought nothing back."""
    card = dz.Designed(b"card", "logo-card", None, dz.NOTE_LOGO)
    tries: list[int] = []

    def design(_self: Any, _brief: Any) -> dz.Designed:
        tries.append(1)
        return card

    monkeypatch.setattr(rv.Designer, "design", design)
    monkeypatch.setattr(rv.ag, "checked_logo", lambda *_a: png(600, 300, (9, 90, 9)))
    r = row()
    before = r.photo
    wish = rv.LogoWish(name="Ministry of Commerce")
    plan = revise(PLAN.model_copy(update={"photo": "other_or_logos", "logos": [wish]}), r, "صورة أو شعار")
    assert len(tries) == 2
    assert plan.done and plan.reply == rv.NOTE_LOGO_INSTEAD and r.photo != before


def test_the_same_picture_again_is_never_called_a_change() -> None:
    r = row()
    mine = png(1920, 1080, (9, 90, 9))
    assert revise(PLAN.model_copy(), r, "استخدم هذي", attached=[mine]).done
    again = revise(PLAN.model_copy(), r, "استخدم هذي", attached=[mine])
    assert not again.done and again.reply == rv.NOTE_SAME_PICTURE


def test_pictures_sent_with_no_words_are_a_request() -> None:
    reply = {"channel": "C1", "ts": "2.0", "thread_ts": "1.0", "text": "", "subtype": "file_share"}
    assert edit_reply(reply | {"files": [{"mimetype": "image/jpeg"}]}, "C1")
    assert not edit_reply(reply | {"files": [{"mimetype": "application/pdf"}]}, "C1")


def test_going_back_to_the_first_version_restores_it() -> None:
    """Muath, 22 Dec 2026: «صارت غريبة رجع لي اول نسخة»."""
    r = row()
    r.company_logo = b"logo"
    first_photo, first_logo, first_headline = r.photo, r.company_logo, r.headline
    change = rv.RevisionPlan(
        is_edit_request=True, headline="جديد", caption="نص", photo="attached", drop_logo=True, reply="تم"
    )
    rv.revise_post(
        None,
        load_config(),
        ag.AgentOpts(),
        deps(change),
        r,
        "هذي",
        attached=[jpeg(1600, 1700, (120, 30, 30))],
    )  # type: ignore[arg-type]
    assert r.photo != first_photo and r.company_logo is None and r.headline == "جديد"
    back = rv.RevisionPlan(is_edit_request=True, headline="جديد", caption="نص", photo="first", reply="تم")
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(back), r, "رجع لي اول نسخة")  # type: ignore[arg-type]
    assert (r.photo, r.company_logo, r.headline) == (first_photo, first_logo, first_headline)


def test_no_first_version_is_said_plainly() -> None:
    plan = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="first", reply="تم")
    r = row()
    r.first_headline = "قديم"  # saved before, but without a photo
    with pytest.raises(rv.RevisionError):
        rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "رجع أول نسخة")  # type: ignore[arg-type]


def logos_on_white() -> bytes:
    img = Image.new("RGB", (1064, 496), (255, 255, 255))
    img.paste((30, 140, 60), (250, 120, 450, 380))  # e.g. KAU's logo
    img.paste((30, 140, 60), (600, 110, 840, 380))  # e.g. the Shura Council's logo
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def wide_photo() -> bytes:
    img = Image.new("RGB", (1066, 618), (60, 120, 200))
    for x in range(0, 1066, 40):
        img.paste((200 - x % 160, 40, x % 255), (x, 200, x + 20, 600))  # a busy scene, not a plain colour
    img.paste((200, 30, 40), (180, 210, 890, 310))  # a wide club sign across the middle
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def test_logos_on_a_plain_background_are_enlarged_not_padded() -> None:
    """Muath, 22 Dec 2026: «فيه فراغ ابيض كبير» on the Shura/KAU logos."""
    from newsroom.snapchat.photos import plain_background

    data = logos_on_white()
    assert plain_background(data)
    out = Image.open(io.BytesIO(rv.team_picture(data))).convert("RGB")
    assert out.size == (PHOTO_W, PHOTO_H)
    green = [x for x in range(PHOTO_W) if out.getpixel((x, 640))[1] > 120 and out.getpixel((x, 640))[0] < 90]
    assert max(green) - min(green) > 800  # the two logos now span most of the width (they spanned 590 px)
    top = out.crop((0, 0, PHOTO_W, SNAP_SAFE_TOP)).convert("L").getextrema()
    assert top[0] > 240  # nothing under Snapchat's buttons


def test_a_wide_team_photo_is_shown_whole_not_cropped_or_padded() -> None:
    """Razan, 22 Dec 2026: the Riyadh Club sign was cut, then padded with solid blue bands."""
    from newsroom.snapchat.photos import plain_background

    data = wide_photo()
    assert not plain_background(data)
    out = Image.open(io.BytesIO(rv.team_picture(data))).convert("RGB")
    assert out.size == (PHOTO_W, PHOTO_H)
    row_y = [
        y
        for y in range(PHOTO_H)
        if out.getpixel((PHOTO_W // 2, y))[0] > 170 and out.getpixel((PHOTO_W // 2, y))[2] < 90
    ]
    assert row_y  # the sign is there
    reds = [
        x
        for x in range(PHOTO_W)
        if out.getpixel((x, row_y[len(row_y) // 2]))[0] > 170
        and out.getpixel((x, row_y[len(row_y) // 2]))[2] < 90
    ]
    assert max(reds) - min(reds) > 600  # the whole sign, not a crop of its middle


def test_showing_a_wide_photo_whole_finds_another_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = rv.RevisionPlan(is_edit_request=True, headline="قديم", caption="نص", photo="whole", reply="تم")
    r = row()
    r.photo = wide_photo()
    other = jpeg(1200, 1300, (10, 200, 10))
    seen: list[str] = []

    def fake_other(session: Any, deps: Any, row: Any, plan: rv.RevisionPlan) -> bytes:
        seen.append(plan.photo_wish)
        return other

    monkeypatch.setattr(rv, "other_photo", fake_other)
    rv.revise_post(None, load_config(), ag.AgentOpts(), deps(plan), r, "ابيها كاملة")  # type: ignore[arg-type]
    assert r.photo == other and seen and "whole" in seen[0]


def test_a_logo_row_keeps_its_size_when_sent() -> None:
    """AppLovin and Criteo, 22 Dec 2026: re-saving the row lost its logo count and squeezed it."""
    from newsroom.snapchat.photos import logo_row, logo_row_count, prepare_logo

    logo = io.BytesIO()
    Image.new("RGBA", (400, 160), (200, 30, 30, 255)).save(logo, format="PNG")
    row_png = logo_row([logo.getvalue(), logo.getvalue()])
    assert logo_row_count(prepare_logo(row_png)) == 2


def test_hand_fixes_open_with_an_apology() -> None:
    from newsroom.snapchat import slack as sl

    assert sl.APOLOGY.startswith("نعتذر عن الخطأ")


UN_LOGO = "https://upload.wikimedia.org/wikipedia/commons/a/ad/UN_Arabic_Language_Day.svg"


def test_a_picture_link_in_a_reply_counts_as_an_attached_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Muath, 22 Dec 2026: he pasted a link to the UN logo and got «لم أجد صورة مرفقة»."""
    thumb = (
        "https://thumb.wikimedia.org/wikipedia/commons/thumb/a/ad/UN_Arabic_Language_Day.svg/"
        "250px-UN_Arabic_Language_Day.svg.png?utm_source=ar.wikipedia.org&amp;utm_campaign=parser"
    )
    assert rv.linked_image_urls(f"<{thumb}|{thumb}>") == [UN_LOGO]
    assert rv.linked_image_urls("<https://x.com/a/status/1> و https://a.sa/p.jpg?w=9") == [
        "https://a.sa/p.jpg?w=9"
    ]
    png = jpeg(300, 300, (10, 90, 200))
    monkeypatch.setattr(ag, "svg_to_png", lambda svg: png)

    def answer(req: httpx.Request) -> httpx.Response:
        if str(req.url) == UN_LOGO:
            return httpx.Response(200, headers={"content-type": "image/svg+xml"}, content=b"<svg/>")
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(answer))
    assert rv.linked_images(thumb, http) == [png]
    with pytest.raises(rv.RevisionError, match="رابط الصورة"):
        rv.linked_images("https://a.sa/p.jpg", http)


def logo_png(tile: tuple[int, ...] = (0, 0, 0, 255), mark: tuple[int, ...] = (255, 255, 255, 255)) -> bytes:
    img = Image.new("RGBA", (400, 400), tile)
    img.paste(mark, (60, 150, 340, 250))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


KEEP = dict(is_edit_request=True, headline="قديم", caption="نص", photo="keep", reply="تم")


def with_logos(plan: rv.RevisionPlan, r: SnapPostRow, known: dict[str, bytes]) -> rv.RevisionPlan:
    d = deps(plan)
    d.library.find = lambda name, domain: known.get(str(name))  # type: ignore[method-assign,assignment]
    return rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "x")  # type: ignore[arg-type]


def test_the_logo_box_can_be_made_bigger_and_stays_so() -> None:
    """Razan, 27 Dec 2026: «شعارهم صغير مرة» got "I can't change the size of the box"."""
    from newsroom.snapchat.photos import is_big_logo, logo_row_count, prepare_logo

    r = row()
    r.company_logo = prepare_logo(logo_png((20, 60, 200, 255)))
    out = with_logos(rv.RevisionPlan(**KEEP, logo_size="bigger"), r, {})  # type: ignore[arg-type]
    assert out.done and is_big_logo(r.company_logo) and is_big_logo(prepare_logo(r.company_logo))
    two = [rv.LogoWish(name="A"), rv.LogoWish(name="B")]
    known = {"A": logo_png(), "B": logo_png()}
    with_logos(rv.RevisionPlan(**KEEP, logos=two), r, known)  # type: ignore[arg-type]
    assert logo_row_count(r.company_logo) == 2 and is_big_logo(r.company_logo)
    with_logos(rv.RevisionPlan(**KEEP, logo_size="normal"), r, {})  # type: ignore[arg-type]
    assert logo_row_count(r.company_logo) == 2 and not is_big_logo(r.company_logo)


def test_a_logo_is_taken_off_its_black_square() -> None:
    """Razan, 27 Dec 2026: «لا تحط الشعار بخلفية» about the X logo."""
    from newsroom.snapchat.photos import is_badge

    r = row()
    r.company_logo = logo_png()
    assert is_badge(r.company_logo)
    out = with_logos(rv.RevisionPlan(**KEEP, plain_logo=True), r, {})  # type: ignore[arg-type]
    plain = Image.open(io.BytesIO(r.company_logo)).convert("RGBA")
    assert out.done and plain.width < 300 and plain.getpixel((plain.width // 2, 50)) == (0, 0, 0, 255)


def test_a_condition_on_a_missing_logo_is_followed() -> None:
    """Razan, 27 Dec 2026: «ابحث عنه وبتحصله واذا ما حصلته شيل شعار الهلال» was refused altogether."""
    two = [rv.LogoWish(name="Al Hilal"), rv.LogoWish(name="Unknown")]
    r = row()
    r.company_logo = logo_png()
    plan = rv.RevisionPlan(**KEEP, logos=two, if_logo_missing="drop_box")  # type: ignore[arg-type]
    assert with_logos(plan, r, {"Al Hilal": logo_png()}).done and r.company_logo is None
    plan = rv.RevisionPlan(**KEEP, logos=two)  # type: ignore[arg-type]
    out = with_logos(plan, r, {"Al Hilal": logo_png()})
    assert r.company_logo is not None and not out.done and "Unknown" in out.reply


def test_a_new_identity_without_its_logos_gets_a_real_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razan, 27 Dec 2026: «ابحث عن صورة، كيف حصلت خبر الهوية بدون صورة؟» was refused without a search."""
    from newsroom.snapchat.suggest import Source

    monkeypatch.setattr(sg, "read_source", lambda _u, _h: Source("t", "x", "u"))
    monkeypatch.setattr(sg, "more_photo_urls", lambda *_a, **_k: [])
    found = dz.Designed(jpeg(PHOTO_W, PHOTO_H, (9, 90, 9)), "https://web/1.jpg", None)
    monkeypatch.setattr(rv.Designer, "design", lambda self, brief: found)
    r = row()
    out = with_logos(rv.RevisionPlan(**(KEEP | {"photo": "before_after"})), r, {})  # type: ignore[arg-type]
    assert not out.done and r.photo == found.photo and out.reply == rv.NOTE_REBRAND_PICTURE


def one_logo(colour: tuple[int, ...]) -> bytes:
    """A logo file on a transparent background, whose hidden pixels are black."""
    img = Image.new("RGBA", (600, 400), (0, 0, 0, 0))
    img.paste(colour, (100, 100, 500, 300))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def test_the_two_logos_the_team_sends_make_the_new_identity_post() -> None:
    """Razan, 28 Dec 2026: «هذي الشعارات» with both logos attached got a photo and a ✅."""
    asked: list[str] = []

    class LLM(FakeLLM):
        def parse(self, **kw: Any) -> Any:
            if kw["output_model"] is RebrandLayout:
                asked.append(kw["user"][-1]["text"])
                return RebrandLayout(layout="two_images", image=2, new_image=1)
            return super().parse(**kw)

    plan = rv.RevisionPlan(**(KEEP | {"photo": "before_after"}))  # type: ignore[arg-type]
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404)))
    d = ag.AgentDeps(llm=LLM(plan), collectors=[], http=http, library=ag.LogoLibrary())
    r = row()
    new, old = one_logo((20, 20, 200, 255)), one_logo((200, 20, 20, 255))
    out = rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "هذي الشعارات", attached=[new, old])  # type: ignore[arg-type]
    assert out.done and r.company_logo is None and "Images 1 to 2" in asked[0]
    img = Image.open(io.BytesIO(r.photo or b"")).convert("RGB")
    column = [img.getpixel((img.width // 2, y)) for y in range(img.height)]
    red = [y for y, p in enumerate(column) if p[0] > 150 > p[2]]  # type: ignore[index]
    blue = [y for y, p in enumerate(column) if p[2] > 150 > p[0]]  # type: ignore[index]
    assert red and blue and max(red) < min(blue)  # old on top
    assert not [p for p in column if max(p) < 60]  # type: ignore[arg-type]  # no black tile


def test_logos_take_the_place_of_the_photo_and_a_sent_logo_is_used() -> None:
    """Razan, 28 Dec 2026: «حط شعارات الوكالات الثلاث بدل صورة الشخص»."""
    three = [rv.LogoWish(name="A"), rv.LogoWish(name="B"), rv.LogoWish(name="C")]
    r = row()
    known = {"A": logo_png(), "B": logo_png()}
    out = with_logos(rv.RevisionPlan(**(KEEP | {"photo": "logos"}), logos=three), r, known)  # type: ignore[arg-type]
    assert not out.done and "«C»" in out.reply and r.company_logo is None
    assert Image.open(io.BytesIO(r.photo or b"")).size == (PHOTO_W, PHOTO_H)
    three[2] = rv.LogoWish(name="C", picture=1)
    plan = rv.RevisionPlan(**(KEEP | {"photo": "logos"}), logos=three)  # type: ignore[arg-type]
    d = deps(plan)
    d.library.find = lambda name, domain: known.get(str(name))  # type: ignore[method-assign,assignment]
    mine = one_logo((20, 160, 20, 255))
    out = rv.revise_post(None, load_config(), ag.AgentOpts(), d, r, "هذا الشعار", attached=[mine])  # type: ignore[arg-type]
    assert out.done


def test_better_quality_is_never_claimed_over_a_small_file() -> None:
    """28 Dec 2026: «حسن جودة الصورة خلها اوضح» got a ✅ over the same small picture."""
    small = jpeg(700, 500, (120, 30, 30))
    out = revise(PLAN.model_copy(), row(), "حسن جودة الصورة خلها اوضح", attached=[small])
    assert not out.done and out.reply == rv.NOTE_SOFT_PICTURE
    assert revise(PLAN.model_copy(), row(), "استخدم هذي", attached=[small]).done  # nobody asked about it
