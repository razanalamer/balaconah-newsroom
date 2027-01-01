"""Brand stories (ADR A53): the weekly schedule, the text rules, the design loop, Slack and the replies.
Claude, Slack, Chromium and the web are fakes; the database is real."""

from __future__ import annotations

import contextlib
import io
import json
import os
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw
from slack_bolt import BoltRequest
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier
from slack_sdk.web import SlackResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from newsroom.db.models import SnapStory, SnapStoryLogo, SnapStorySnap, SnapStoryWeek
from newsroom.llm import Research
from newsroom.snapchat import server
from newsroom.snapchat import stories as st
from newsroom.snapchat import story_cards as sc
from newsroom.snapchat import story_design as sd
from newsroom.snapchat import story_slack as sl
from newsroom.snapchat.stories import Job, StoryError

CFG = st.load_stories()
SUNDAY = date(2027, 1, 10)  # the first week of the five lines: 3 Saudi brands and 2 international
SITE = "https://brand.example/history"


def riyadh(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=st.RIYADH).astimezone(UTC)


def jpeg(seed: int, size: tuple[int, int] = (1600, 1920)) -> bytes:
    """Pictures that look different to ``looks_same``."""
    img = Image.new("RGB", size, (90 + seed * 7 % 60, 120, 150))
    draw = ImageDraw.Draw(img)
    for i in range(6):
        x = (seed * 311 + i * 397) % size[0]
        y = (seed * 173 + i * 541) % size[1]
        draw.rectangle((x, y, x + 380, y + 420), fill=((seed * 53 + i * 40) % 255, (i * 90) % 255, 210))
    out = io.BytesIO()
    img.save(out, format="JPEG")
    return out.getvalue()


def story_text(n: int = 6, **changes: Any) -> st.StoryText:
    snaps = [st.SnapText(paragraphs=["*«البيك»*", "بدأ من مستودع قديم"], source_urls=[SITE], picture="shop",
                         searches=["Albaik"])]  # fmt: skip
    snaps += [
        st.SnapText(
            paragraphs=[f"افتتح «شكور أبو غزالة» المطعم رقم {i} في جدة.", "وكان *أول مطعم* له."],
            source_urls=[SITE],
            picture="founder",
            searches=["Jeddah"],
        )
        for i in range(2, n + 1)
    ]
    return st.StoryText(snaps=snaps, **changes)


class FakeLLM:
    """Answers each output model from a queue (or one fixed answer) and records what it was asked."""

    def __init__(self, notes_urls: Sequence[str] = (SITE,), **answers: Any) -> None:
        self.answers = answers
        self.asked: list[tuple[str, Any]] = []
        self.researched = 0
        self.urls = list(notes_urls)

    def research(self, **kw: Any) -> Research:
        self.researched += 1
        return Research(notes="notes", urls=self.urls)

    def parse(self, **kw: Any) -> Any:
        name = kw["output_model"].__name__
        self.asked.append((name, kw["user"]))
        answer = self.answers[name]
        if isinstance(answer, list):
            answer = answer.pop(0)
        return answer(kw["user"]) if callable(answer) else answer.model_copy(deep=True)

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.asked if n == name)


class FakeSlack:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.n = 0

    def __getattr__(self, name: str) -> Callable[..., dict[str, Any]]:
        def call(**kw: Any) -> dict[str, Any]:
            if "file_uploads" in kw:  # the files are gone once the call returns
                kw["names"] = [f["filename"] for f in kw["file_uploads"]]
            self.calls.append((name, kw))
            self.n += 1
            return {"ts": f"100.{self.n}", "channel": kw.get("channel", "C1"), "file": {"id": f"F{self.n}"}}

        return call

    def of(self, name: str) -> list[dict[str, Any]]:
        return [kw for n, kw in self.calls if n == name]


@pytest.fixture()
def slack() -> Any:
    return FakeSlack()


def buttons(blocks: list[dict[str, Any]]) -> list[str]:
    found = [e for b in blocks if b["type"] == "actions" for e in b["elements"]]
    return [e["action_id"] for e in found if e["type"] == "button"]


def quick_render(views: Sequence[sd.SnapView]) -> list[bytes]:
    return [v.photo or sd.plain_backdrop() for v in views]  # a one-Snap line has no photo


LINES = [line.key for line in CFG.lines]


def add_ideas(session: Session, suffix: str = "") -> None:
    """A Saudi and an international idea for every line, so no search is needed."""
    for line in LINES:
        for region in ("local", "international"):
            session.add(st._story(idea(f"{line}-{region}{suffix}", region=region, line=line)))
    session.flush()


def sent_ideas(session: Session, slack: Any) -> SnapStoryWeek:
    bare = CFG.model_copy(update={"starter_ideas": []})
    add_ideas(session)
    now = riyadh(SUNDAY, 10, 1)
    assert sl.claim(session, Job("ideas", week=SUNDAY), now, CFG)
    return sl.send_ideas(session, slack, FakeLLM(), bare, "C1", SUNDAY, lambda _: True)


def picked(session: Session, slack: Any, at: datetime) -> dict[str, SnapStory]:
    """The week's suggestion, accepted as it is."""
    sent_ideas(session, slack)
    return {s.line: s for s in sl.pick(session, slack, CFG, SUNDAY, [], "U1", at)}


def written_story(session: Session, slack: Any, n: int = 6) -> SnapStory:
    """A story whose text is in Slack, waiting for approval."""
    now = riyadh(SUNDAY, 11)
    story = picked(session, slack, now)["how"]
    llm = FakeLLM(StoryText=story_text(n), FactCheck=st.FactCheck(problems=[]))
    sl.send_text(session, slack, llm, CFG, story.id, now)
    return story


# ── Schedule ────────────────────────────────────────────────────────────────────────────────────────


def test_config_ideas_fit_slack_and_the_copy_rules() -> None:
    assert LINES == ["how", "number", "turn", "logo", "journey"] and CFG.mix.saudi == [3, 2]
    for starter in CFG.starter_ideas:
        assert len(starter.hook) <= sl.OPTION_MAX
        assert not st.snap_problems(2, [starter.hook], CFG.limits)


def test_publish_dates_and_review_days() -> None:
    assert st.week_of(date(2027, 1, 13), CFG) == SUNDAY == st.week_of(SUNDAY, CFG)
    days = [SUNDAY + timedelta(days=n) for n in (1, 2, 3, 4, 6)]
    assert st.publish_dates(SUNDAY, SUNDAY, LINES, CFG) == days
    # picked late, on Tuesday: what is still possible keeps its day, the others take the free ones
    late = st.publish_dates(SUNDAY, date(2027, 1, 12), LINES, CFG)
    assert late[2:] == days[2:] and late[:2] == [date(2027, 1, 15), date(2027, 1, 17)]
    thursday = date(2027, 1, 14)
    assert st.review_day(days[0], CFG) == SUNDAY and st.review_day(days[4], CFG) == thursday


def test_ideas_go_out_once_on_sunday(session: Session, slack: Any) -> None:
    assert st.due(session, riyadh(SUNDAY, 9, 59), CFG) == []
    assert st.due(session, riyadh(SUNDAY + timedelta(days=1), 12), CFG) == []
    assert st.due(session, riyadh(SUNDAY, 10), CFG) == [Job("ideas", week=SUNDAY)]
    off = CFG.model_copy(update={"enabled": False})
    assert st.due(session, riyadh(SUNDAY, 10), off) == []

    now = riyadh(SUNDAY, 10)
    assert sl.claim(session, Job("ideas", week=SUNDAY), now, CFG)
    # taken: a second process, or a restart in the middle, does not send it again
    assert not sl.claim(session, Job("ideas", week=SUNDAY), now + timedelta(minutes=5), CFG)
    # killed without an answer: tried again later
    assert st.due(session, now + st.RETRY_AFTER, CFG) == [Job("ideas", week=SUNDAY)]
    sl.send_ideas(session, slack, FakeLLM(notes_urls=()), CFG, "C1", SUNDAY, lambda _: True)
    assert st.due(session, now + timedelta(hours=2), CFG) == []


def test_one_reminder_and_no_automatic_pick(session: Session, slack: Any) -> None:
    sent_ideas(session, slack)
    assert st.due(session, riyadh(SUNDAY, 16), CFG) == []
    five = riyadh(SUNDAY, 17)
    assert st.due(session, five, CFG) == [Job("remind", week=SUNDAY)]
    sl.remind(session, slack, SUNDAY, five)
    sl.remind(session, slack, SUNDAY, five)
    assert sum("تذكير" in kw["text"] for kw in slack.of("chat_postMessage")) == 1
    for hours in range(1, 80):
        assert st.due(session, five + timedelta(hours=hours), CFG) == []


def test_no_late_ideas_and_no_reminder_right_after_them(session: Session, slack: Any) -> None:
    assert st.due(session, riyadh(SUNDAY, 20), CFG) == []  # e.g. merged on a Sunday night
    late = riyadh(SUNDAY, 18)
    assert sl.claim(session, Job("ideas", week=SUNDAY), late, CFG)
    sl.send_ideas(session, slack, FakeLLM(notes_urls=()), CFG, "C1", SUNDAY, lambda _: True)
    assert st.due(session, late + timedelta(minutes=5), CFG) == []
    assert st.due(session, late + timedelta(hours=3), CFG) == [Job("remind", week=SUNDAY)]


def test_text_comes_the_day_before_and_design_after_approval(session: Session, slack: Any) -> None:
    now = riyadh(SUNDAY, 11)
    stories = picked(session, slack, now)
    first, week = stories["how"], session.get(SnapStoryWeek, SUNDAY)
    assert week is not None and first.publish_date == date(2027, 1, 11)
    assert st.due(session, now, CFG) == [Job("text", story_id=first.id)]

    llm = FakeLLM(StoryText=story_text(), FactCheck=st.FactCheck(problems=[]))
    sl.send_text(session, slack, llm, CFG, first.id, now)
    message = slack.of("chat_postMessage")[-1]
    assert message["thread_ts"] == week.slack_ts and buttons(message["blocks"]) == [sl.APPROVE_ACTION]
    assert "نص «كيف بدأت؟» · «how-local» · النشر غدا الاثنين" in message["text"]
    assert st.due(session, riyadh(SUNDAY, 23), CFG) == []  # nothing is designed before the approval

    sl.approve_text(session, slack, CFG, first.id, "U2", riyadh(SUNDAY, 12))
    assert st.due(session, riyadh(SUNDAY, 12), CFG) == [Job("design", story_id=first.id)]
    with pytest.raises(StoryError):
        sl.approve_text(session, slack, CFG, first.id, "U3", riyadh(SUNDAY, 12))
    first.status = "designed"
    # a one-Snap line has no text step, and Saturday's Snap comes on Thursday
    ids = {k: v.id for k, v in stories.items()}
    seen = {n: st.due(session, riyadh(SUNDAY + timedelta(days=n), 10), CFG) for n in range(5)}
    assert seen[0] == [] and seen[1] == [Job("design", story_id=ids["number"])]
    assert Job("text", story_id=ids["turn"]) in seen[2] and Job("text", story_id=ids["logo"]) in seen[3]
    journey = Job("design", story_id=ids["journey"])
    assert journey not in seen[3] and journey in seen[4]


def test_failing_job_is_reported_once_and_can_be_retried(session: Session, slack: Any) -> None:
    now, job = riyadh(SUNDAY, 10), Job("ideas", week=SUNDAY)
    for _ in range(CFG.limits.tries):
        assert sl.claim(session, job, now, CFG)
        sl.failed(session, job, now, CFG)
        now += timedelta(minutes=11)
    assert st.due(session, now, CFG) == []
    sl.report_given_up(session, slack, "C1", now, CFG)
    sl.report_given_up(session, slack, "C1", now, CFG)
    (told,) = slack.of("chat_postMessage")
    assert buttons(told["blocks"]) == [sl.RETRY_ACTION]
    sl.retry(session, f"week:{SUNDAY}")
    assert st.due(session, now, CFG) == [job]


# ── Ideas ───────────────────────────────────────────────────────────────────────────────────────────


def idea(
    brand: str, en: str = "", region: str = "local", urls: Sequence[str] = (SITE,), line: str = "how"
) -> st.Idea:
    return st.Idea(
        line=line,  # type: ignore[arg-type]
        brand=brand,
        brand_en=en,
        region=region,  # type: ignore[arg-type]
        hook="بداية",
        source_urls=list(urls),
    )


def week_row(session: Session, week: date) -> date:
    session.add(SnapStoryWeek(week=week))
    session.flush()
    return week


def test_every_line_gets_a_saudi_and_an_international_idea(session: Session, slack: Any) -> None:
    """Starter ideas first, one search for everything that is missing, and a journey only with its logos."""
    found = [
        idea(f"{line}-{region}-{n}", region=region, line=line)
        for line in LINES
        for region in ("local", "international")
        for n in range(2)
    ]
    llm = FakeLLM(IdeaList=st.IdeaList(ideas=found))
    offered = st.weekly_ideas(
        session, llm, CFG, week_row(session, SUNDAY), usable=lambda s: s.brand != "journey-local-0"
    )
    assert llm.researched == 1 and [s.offer_position for s in offered] == list(range(1, 11))
    for n, line in enumerate(LINES):
        pair = offered[2 * n : 2 * n + 2]
        assert {s.line for s in pair} == {line} and {s.region for s in pair} == {"local", "international"}
    names = [s.brand for s in offered]
    assert names[:2] == ["أرامكو", "IKEA"] and "Samsung" in names and "journey-local-1" in names
    ask = llm.asked[0][1]
    assert "LINE number «أرقام بلكونة»" in ask and "LINE how" not in ask and "Snapchat" in ask


def test_lines_without_a_sourced_idea_are_said_so_and_the_week_goes_on(session: Session, slack: Any) -> None:
    llm = FakeLLM(notes_urls=())  # the search is closed: only the starter ideas are left
    assert sl.claim(session, Job("ideas", week=SUNDAY), riyadh(SUNDAY, 10), CFG)
    sl.send_ideas(session, slack, llm, CFG, "C1", SUNDAY, lambda _: True)
    said = str(slack.of("chat_postMessage")[0]["blocks"])
    assert said.count("لم أجد فكرة بمصدر موثوق") == 3  # «الخطوط السعودية» rests and llm.asked == []
    chosen = sl.pick(session, slack, CFG, SUNDAY, [], "U1", riyadh(SUNDAY, 11))
    assert [s.line for s in chosen] == ["how", "turn"]


def test_no_ideas_message_before_the_first_week(session: Session) -> None:
    ten = datetime(2027, 1, 3, 7, 30, tzinfo=UTC)  # 10:30 in Riyadh
    assert st.due(session, ten, CFG) == []
    assert st.due(session, ten + timedelta(days=7), CFG) == [Job("ideas", week=date(2027, 1, 10))]


def test_lines_already_made_by_hand_get_no_ideas_that_week(session: Session, slack: Any) -> None:
    week = date(2027, 1, 3)
    row = session.get(SnapStoryWeek, week_row(session, week))
    found = [
        idea("Jarir", "Jarir", "local", line="number"),
        idea("Netflix", "Netflix", "international", line="number"),
        idea("Samsung", "Samsung", "international", line="turn"),
    ]
    llm = FakeLLM(IdeaList=st.IdeaList(ideas=found))
    offered = st.weekly_ideas(session, llm, CFG, week)
    assert {s.line for s in offered} == {"how", "number"} and len(offered) == 4
    assert "LINE turn" not in llm.asked[0][1] and "LINE journey" not in llm.asked[0][1]
    picked = st.suggestion(offered, week, CFG)  # «البيك» is this week's other Saudi brand
    assert sorted(s.region for s in picked) == ["international", "local"]
    assert row is not None
    text = json.dumps(sl.ideas_blocks(row, offered, CFG)[1], ensure_ascii=False)
    assert all(f"«{b}» جاهزة من قبل." in text for b in ("البيك", "Ferrari", "Shell"))
    assert "لم أجد فكرة" not in text and "براند سعودي واحد وبراند عالمي واحد" in text


def test_suggestion_mixes_saudi_and_international_and_repeats_no_brand(session: Session) -> None:
    add_ideas(session)
    ideas = list(session.scalars(select(SnapStory).order_by(SnapStory.id)))
    for week, saudi in ((SUNDAY, 3), (SUNDAY + timedelta(7), 2), (SUNDAY + timedelta(14), 3)):
        got = st.suggestion(ideas, week, CFG)
        assert [s.line for s in got] == LINES and sum(s.region == "local" for s in got) == saudi
    for s in ideas:
        if s.region == "local" and s.line in ("how", "turn"):
            s.brand = "البيك"
    names = [s.brand for s in st.suggestion(ideas, SUNDAY, CFG)]
    assert len(set(names)) == 5


def test_a_brand_rests_before_another_line_tells_it(session: Session) -> None:
    session.add(SnapStory(line="how", brand="Nike", region="international", hook="x", status="designed",
                          publish_date=SUNDAY - timedelta(days=20)))  # fmt: skip
    session.flush()
    resting = st._resting(session, CFG, SUNDAY)
    assert "nike" in resting and {"saudia", "google", "snapchat"} <= resting  # the last three by hand
    assert not st._resting(session, CFG, SUNDAY + timedelta(days=60))


def test_new_ideas_never_repeat_a_brand_in_its_line_or_invent_a_source(session: Session) -> None:
    session.add_all(st._story(i) for i in CFG.starter_ideas)
    session.flush()
    found = [
        idea("شركة البيك", "Al Baik"), idea("lego", ""), idea("السعودية", "SAUDIA"),
        idea("كودو", "Kudu", urls=["https://made.up/page"]), idea("جرير", "Jarir", urls=[SITE + "/?utm=1"]),
        idea("جرير", "Jarir", line="logo"),
    ]  # fmt: skip
    missing: Any = [(CFG.line("how"), "local")]
    got = st.find_ideas(session, FakeLLM(IdeaList=st.IdeaList(ideas=found)), CFG, missing)
    assert [(s.line, s.brand, s.source_urls) for s in got] == [
        ("how", "جرير", [SITE]),
        ("logo", "جرير", [SITE]),
    ]


def test_new_ideas_button_replaces_what_is_shown(session: Session, slack: Any) -> None:
    sent_ideas(session, slack)
    shown = {s.id for s in sl.offered(session, SUNDAY)}
    add_ideas(session, "-new")
    bare = CFG.model_copy(update={"starter_ideas": []})
    sl.ask_new_ideas(session, CFG, SUNDAY)
    sl.refresh_ideas(session, slack, FakeLLM(), bare, SUNDAY, lambda _: True)
    now_shown = sl.offered(session, SUNDAY)
    assert len(now_shown) == 10 and not shown & {s.id for s in now_shown}
    with pytest.raises(StoryError):  # an idea from the replaced list
        sl.pick(session, slack, CFG, SUNDAY, sorted(shown)[:1], "U1", riyadh(SUNDAY, 11))
    for _ in range(CFG.limits.refreshes - 1):
        sl.ask_new_ideas(session, CFG, SUNDAY)
    with pytest.raises(StoryError):
        sl.ask_new_ideas(session, CFG, SUNDAY)


def radios(blocks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found = [b for b in blocks if b.get("block_id", "").startswith(sl.IDEAS_BLOCK)]
    return {b["block_id"]: b["elements"][0] for b in found}


def test_the_week_is_accepted_once_with_the_changes_the_team_made(session: Session, slack: Any) -> None:
    week = sent_ideas(session, slack)
    blocks = slack.of("chat_postMessage")[0]["blocks"]
    choices = radios(blocks)
    assert len(choices) == 5 and buttons(blocks) == [sl.PICK_ACTION, sl.NEW_IDEAS_ACTION]
    assert "3 براندات سعودية و2 براندات عالمية" in str(blocks)
    for radio in choices.values():
        assert radio["initial_option"] in radio["options"] and len(radio["options"]) == 2
    state = {key: {sl.CHOICE_ACTION: {"selected_option": r["initial_option"]}} for key, r in choices.items()}
    changed = next(iter(choices))  # Monday's other idea
    state[changed][sl.CHOICE_ACTION]["selected_option"] = next(
        o for o in choices[changed]["options"] if o != choices[changed]["initial_option"]
    )
    ids = sl.chosen_ids({"state": {"values": state}})
    both = [int(o["value"]) for o in choices[changed]["options"]]
    now = riyadh(SUNDAY, 11)
    for wrong in (both, [999_999]):
        with pytest.raises(StoryError):
            sl.pick(session, slack, CFG, week.week, wrong, "U1", now)
    chosen = sl.pick(session, slack, CFG, week.week, ids, "U1", now)
    assert [s.id for s in chosen] == ids and [s.line for s in chosen] == LINES
    done = slack.of("chat_update")[-1]["blocks"]
    assert buttons(done) == [] and f"✓ الاثنين: كيف بدأت؟ · «{chosen[0].brand}»" in str(done)
    with pytest.raises(StoryError):
        sl.pick(session, slack, CFG, week.week, ids, "U2", now)


# ── The text ────────────────────────────────────────────────────────────────────────────────────────


def test_text_rules_checked_by_code() -> None:
    good = story_text()
    assert st.text_problems(good, CFG, CFG.line("how")) == []
    assert "needs 5 to 10" in st.text_problems(story_text(4), CFG, CFG.line("how"))[0]
    bad = story_text()
    bad.snaps[1].paragraphs = ["لم يكن مطعمًا، بل مستودعًا"]
    bad.snaps[2].paragraphs = ["و*كانت* البداية صعبة عشان المال"]
    bad.snaps[3].source_urls = []
    bad.snaps[4].paragraphs = ["كلمة " * 60]
    said = " ".join(st.text_problems(bad, CFG, CFG.line("how")))
    for part in ("بل", "cut a word", "dialect", "names no page", "characters"):
        assert part in said


def test_a_logo_story_says_so_from_its_first_snap() -> None:
    line, text = CFG.line("logo"), story_text()
    assert any("«شعار»" in p for p in st.text_problems(text, CFG, line))
    text.snaps[0].paragraphs[1] = "كيف انتقل شعار الحصان من طائرة حربية إلى سياراتها؟"
    assert st.text_problems(text, CFG, line) == []


def test_story_is_corrected_once_after_the_fact_check(session: Session) -> None:
    story = st._story(CFG.starter_ideas[0])
    draft = story_text()
    draft.snaps[2].source_urls = ["https://made.up"]
    draft.snaps[1].paragraphs = ["افتُتح في عام ١٩٧٤ | في جدة"]
    llm = FakeLLM(StoryText=[draft, draft], FactCheck=st.FactCheck(problems=["Snap 4: no date in the notes"]))
    text = st.write_story(session, llm, CFG, story)
    assert llm.count("StoryText") == 2 and llm.count("FactCheck") == 1
    assert "Snap 4: no date" in llm.asked[-1][1] and "Snap 3 names no page" in llm.asked[-1][1]
    assert text.snaps[1].paragraphs == ["افتتح في عام 1974 في جدة"]
    assert "3" in text.to_confirm  # still without a source: the team is told
    fine = FakeLLM(StoryText=story_text(), FactCheck=st.FactCheck(problems=[]))
    st.write_story(session, fine, CFG, story)
    assert fine.count("StoryText") == 1


def test_a_story_too_short_is_refused(session: Session) -> None:
    llm = FakeLLM(StoryText=story_text(3), FactCheck=st.FactCheck(problems=[]))
    with pytest.raises(StoryError):
        st.write_story(session, llm, CFG, st._story(CFG.starter_ideas[0]))


def test_a_story_is_never_written_without_sources(session: Session) -> None:
    story = st._story(CFG.starter_ideas[0])
    with pytest.raises(StoryError, match="مصدر"):  # the search found nothing: Claude is not asked to write
        st.write_story(session, FakeLLM(notes_urls=()), CFG, story)
    llm = FakeLLM(("https://extendad.com",), StoryText=story_text(), FactCheck=st.FactCheck(problems=[]))
    with pytest.raises(StoryError, match="مصدر"):
        st.write_story(session, llm, CFG, story)


# ── The template ────────────────────────────────────────────────────────────────────────────────────


def test_lines_are_even_and_keep_names_and_orange_phrases() -> None:
    text = "ركبها الملك «عبدالعزيز» *لأول مرة* في 30 سبتمبر 1945، وسافر بها من عفيف إلى الطائف."
    lines = sd.wrap_lines(text, 32)
    assert lines[1].startswith("*لأول مرة*") and all(len(x.replace("*", "")) <= 32 for x in lines)
    assert " ".join(lines) == text
    assert "«Saudi\u00a0Arabian\u00a0Airlines»" in "".join(
        sd.wrap_lines("اسمها «Saudi Arabian Airlines» قديمًا", 28)
    )
    long = sd.wrap_lines("*عبارة برتقالية طويلة جدًا لا يتسع لها سطر واحد أبدًا*", 24)
    assert len(long) > 1 and all(x.count("*") == 2 for x in long)
    assert sd.wrap_lines("سطر أول|سطر ثان", 32) == ["سطر أول", "سطر ثان"]


def test_html_escapes_text_and_tags_only_the_first_snap(session: Session) -> None:
    photo = sd.plain_backdrop()
    first = sd.snap_html(sd.SnapView(["*«A<b>»*", "x"], photo, "top", "كيف بدأت؟"))
    assert "<b>" not in first and 'class="tag"' in first and "font-size:92px" in first
    assert 'class="tag"' not in sd.snap_html(sd.SnapView(["نص"], photo))


def test_pictures_are_cropped_to_the_whole_screen() -> None:
    opened = sd.open_picture(jpeg(1, (3000, 2000)), 2.5)
    assert opened is not None
    with Image.open(io.BytesIO(sd.full_screen(opened[0], 0.0, 0.5))) as img:
        assert img.size == (1080, 1920)
    assert sd.open_picture(jpeg(1, (900, 600)), 2.5) is None  # too small
    assert sd.open_picture(b"not a picture", 2.5) is None


def test_overview_is_right_to_left_in_rows_of_five() -> None:
    pngs = [sd.full_screen(jpeg(i)) for i in range(6)]
    with Image.open(io.BytesIO(sd.overview(pngs))) as img:
        assert img.size == (5 * 560 + 20, 2 * 980 + 20)
        assert img.getpixel((50, 1500)) == (255, 255, 255)  # Snap 6 starts the second row on the right


def test_credit_names_the_photographer_and_licence() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.params["titles"] == "File:Old shop.jpg"
        meta = {
            "Artist": {"value": '<a href="x">Sara &amp; Ali</a>'},
            "LicenseShortName": {"value": "CC BY 4.0"},
        }
        return httpx.Response(200, json={"query": {"pages": {"1": {"imageinfo": [{"extmetadata": meta}]}}}})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    url = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Old%20shop.jpg/1920px-Old%20shop.jpg"
    assert sd.photo_credit(url, http) == "Sara & Ali (CC BY 4.0)"
    assert sd.photo_credit("https://www.saudipedia.com/x.jpg", http) == "saudipedia.com"


# ── The design loop ─────────────────────────────────────────────────────────────────────────────────


def designer(session: Session, llm: Any, pool: list[sd.Picture]) -> sd.StoryDesigner:
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    made = sd.StoryDesigner(llm, session, http, CFG, quick_render)
    made.gather = lambda story, snaps, *, sources: list(pool)  # type: ignore[method-assign]
    return made


def picture(n: int) -> sd.Picture:
    opened = sd.open_picture(jpeg(n), 2.5)
    assert opened is not None
    return sd.Picture(f"https://pics.example/{n}.jpg", *opened)


def choice(snap: int, pic: int, backups: Sequence[int] = ()) -> sd.SnapPicture:
    return sd.SnapPicture(snap=snap, picture=pic, text_at="bottom", backups=list(backups))


def look(snap: int, ok: bool = True, fix: Any = "none", **kw: Any) -> sd.SnapLook:
    return sd.SnapLook(snap=snap, approved=ok, fix=fix, problem="" if ok else "18: cut", **kw)


def test_design_fixes_refused_snaps_and_keeps_the_good_ones(session: Session, slack: Any) -> None:
    story = written_story(session, slack, 5)
    pool = [picture(n) for n in range(1, 7)]
    llm = FakeLLM(
        PictureChoice=sd.PictureChoice(choices=[choice(n, n, [6] if n == 2 else []) for n in range(1, 6)]),
        StoryReview=[
            sd.StoryReview(snaps=[look(1), look(2, False, "other_picture"), look(3, False, "move_text"),
                                  look(4, False, "move_crop", focus_x=0.1), look(5)]),
            sd.StoryReview(snaps=[look(2), look(3), look(4)]),
        ],
    )  # fmt: skip
    designer(session, llm, pool).design(story)
    snaps = {s.position: s for s in story.snaps}
    assert snaps[2].photo_url == pool[5].url and snaps[3].text_at == "top"
    assert snaps[4].photo == sd.full_screen(pool[3].image, 0.1, 0.5)
    assert not any(s.needs_picture for s in story.snaps)
    assert llm.count("PictureChoice") == 1 and llm.count("StoryReview") == 2
    designer(session, FakeLLM(), pool).design(story)  # run again after a Slack error: nothing is repeated


def test_a_snap_without_a_good_picture_borrows_one_and_is_reported(session: Session, slack: Any) -> None:
    story = written_story(session, slack, 5)
    choices = [choice(n, 0 if n == 3 else n) for n in range(1, 6)]
    llm = FakeLLM(
        PictureChoice=lambda _: sd.PictureChoice(choices=choices),
        StoryReview=lambda _: sd.StoryReview(snaps=[look(n) for n in range(1, 6)]),
    )
    sl.approve_text(session, slack, CFG, story.id, "U1", riyadh(SUNDAY, 12))
    made = designer(session, llm, [picture(n) for n in range(1, 6)])
    sl.send_design(session, slack, made, CFG, story.id, riyadh(SUNDAY, 13))
    snaps = {s.position: s for s in story.snaps}
    assert snaps[3].needs_picture and snaps[3].photo == snaps[2].photo
    assert "السنابة رقم 3: تحتاج صورة أنسب" in slack.of("chat_postMessage")[-1]["text"]


# ── The design message, decisions and replies ───────────────────────────────────────────────────────


def designed_story(session: Session, slack: Any) -> SnapStory:
    story = written_story(session, slack)
    for s in story.snaps:
        s.photo, s.photo_url, s.photo_credit = sd.full_screen(jpeg(s.position)), "u", "saudipedia.com"
    sl.approve_text(session, slack, CFG, story.id, "U1", riyadh(SUNDAY, 12))
    sl.send_design(session, slack, designer(session, FakeLLM(), []), CFG, story.id, riyadh(SUNDAY, 13))
    return story


def test_design_message_and_decisions(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    message = slack.of("chat_postMessage")[-1]
    said = str(message["blocks"])
    assert "thread_ts" not in message and "النشر غدا الاثنين" in message["text"]
    assert "قصة من 6 سنابات" in said and "الصور: saudipedia.com" in said and "brand.example" in said
    files = slack.of("files_upload_v2")[-1]
    assert files["thread_ts"] == story.design_ts
    assert files["names"] == [f"story-{story.id}-{n:02d}.png" for n in range(1, 7)]
    assert st.due(session, riyadh(SUNDAY, 13), CFG) == []

    now = riyadh(date(2027, 1, 11), 20)
    sl.decide(session, slack, CFG, story.id, "published", "U1", now)
    assert story.decision == "published" and buttons(slack.of("chat_update")[-1]["blocks"]) == [
        sl.UNDO_ACTION
    ]
    sl.decide(session, slack, CFG, story.id, None, "U1", now)
    assert story.decision is None and len(buttons(slack.of("chat_update")[-1]["blocks"])) == 2


def reply(
    session: Session, slack: Any, llm: Any, ts: str | None, text: str, pictures: Sequence[bytes] = ()
) -> list[str]:
    thread = sl.story_thread(session, "C1", str(ts))
    assert thread is not None
    said: list[str] = []
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    now = riyadh(SUNDAY, 14)
    sl.handle_reply(
        session, slack, llm, http, CFG, thread, text, "U1", [], pictures, said.append, now, quick_render
    )
    return said


def edit(snap: int, paragraphs: Sequence[str], **kw: Any) -> st.StoryReply:
    return st.StoryReply(action="edit", edits=[st.SnapEdit(snap=snap, paragraphs=list(paragraphs), **kw)])


def test_edit_changes_only_the_named_snap_of_the_design(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    before = {s.position: list(s.paragraphs) for s in story.snaps}
    old_overview = story.overview_file_id
    llm = FakeLLM(StoryReply=edit(2, ["افتتح المطعم في *جدة* عام ١٩٧٤."]))
    said = reply(session, slack, llm, story.design_ts, "سنابه رقم ٢ غيروا النص")
    after = {s.position: list(s.paragraphs) for s in story.snaps}
    assert after == before | {2: ["افتتح المطعم في *جدة* عام 1974."]}
    assert said == ["تم تعديل السنابة رقم 2، والباقي كما هو."]
    assert slack.of("files_upload_v2")[-1]["names"] == [f"story-{story.id}-02.png"]
    assert story.overview_file_id != old_overview and slack.of("files_delete")[-1] == {"file": old_overview}


def test_edit_the_text_before_the_design(session: Session, slack: Any) -> None:
    story = written_story(session, slack)
    week = session.get(SnapStoryWeek, SUNDAY)
    assert week is not None
    said = reply(session, slack, FakeLLM(StoryReply=edit(3, ["نص جديد"])), week.slack_ts, "سناب 3: نص جديد")
    assert said[0].startswith("تم تعديل السنابة رقم 3، والباقي كما هو.") and "*3.* نص جديد" in said[0]
    update = slack.of("chat_update")[-1]
    assert update["ts"] == story.text_ts and "نص جديد" in str(update["blocks"])
    assert slack.of("files_upload_v2") == []
    said = reply(session, slack, FakeLLM(StoryReply=edit(9, ["x"])), week.slack_ts, "سناب 9")
    assert "لا توجد سنابة رقم 9" in said[0]
    reply(session, slack, FakeLLM(StoryReply=st.StoryReply(action="approve")), week.slack_ts, "معتمد")
    assert story.status == "approved" and story.approved_by == "U1"


def test_unclear_reply_is_asked_about_and_changes_nothing(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    calls = len(slack.calls)
    ask = st.StoryReply(action="answer", reply="أي سنابة تقصدون؟ اكتبوا رقمها.")
    assert reply(session, slack, FakeLLM(StoryReply=ask), story.design_ts, "غيروا الصورة") == [ask.reply]
    assert reply(session, slack, FakeLLM(StoryReply=edit(2, story.snaps[1].paragraphs)), story.design_ts, "؟")
    assert len(slack.calls) == calls


def test_team_picture_goes_on_its_snap(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    words = story.snaps[3].paragraphs
    before = [s.photo for s in story.snaps]
    llm = FakeLLM(
        StoryReply=edit(4, words, picture="attached", attached=1),
        PictureChoice=sd.PictureChoice(choices=[choice(4, 1)]),
    )
    said = reply(session, slack, llm, story.design_ts, "حطوا هذي للسنابة الرابعة", [jpeg(40)])
    changed = [s.position for s, old in zip(story.snaps, before, strict=True) if s.photo != old]
    assert changed == [4] and "السنابة رقم 4" in said[0]


def test_other_picture_keeps_the_old_one_when_none_is_better(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    snap, old = story.snaps[1], story.snaps[1].photo
    llm = FakeLLM(PictureChoice=lambda _: sd.PictureChoice(choices=[choice(2, 0)]))
    assert not designer(session, llm, [picture(9)]).other_picture(story, snap, "the founder", ["Founder"])
    assert snap.photo == old and not snap.needs_picture
    good = FakeLLM(
        PictureChoice=sd.PictureChoice(choices=[choice(2, 1)]), StoryReview=sd.StoryReview(snaps=[look(2)])
    )
    assert designer(session, good, [picture(9)]).other_picture(story, snap, "the founder", ["Founder"])
    assert snap.photo != old and snap.photo_url == "https://pics.example/9.jpg"


def test_pick_by_reply(session: Session, slack: Any) -> None:
    week = sent_ideas(session, slack)
    other = next(
        s for s in sl.offered(session, SUNDAY)
        if s.line == "turn" and s not in st.suggestion(sl.offered(session, SUNDAY), SUNDAY, CFG)
    )  # fmt: skip
    llm = FakeLLM(StoryReply=st.StoryReply(action="pick", picks=[other.offer_position or 0]))
    said = reply(session, slack, llm, week.slack_ts, "الأربعاء الثاني والباقي مثل ما هو")
    got = session.scalars(select(SnapStory).where(SnapStory.status == "picked")).all()
    assert len(got) == 5 and other in got and f"«{other.brand}»" in said[0]


def test_other_threads_are_not_stories(session: Session, slack: Any) -> None:
    designed_story(session, slack)
    assert sl.story_thread(session, "C1", "999.9") is None


def test_old_pictures_are_dropped_and_edits_say_so(session: Session, slack: Any) -> None:
    story = designed_story(session, slack)
    assert sl.prune_story_photos(session, 14, date(2027, 1, 25)) == 0
    assert sl.prune_story_photos(session, 14, date(2027, 1, 26)) == 6
    with pytest.raises(StoryError):
        reply(session, slack, FakeLLM(StoryReply=edit(2, ["x"])), story.design_ts, "سناب 2")


# ── The web service: buttons and the minute-by-minute schedule ──────────────────────────────────────


@pytest.fixture()
def service(session: Session, slack: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Press a button through the real Slack app; returns the jobs it starts."""

    @contextlib.contextmanager
    def scope() -> Iterator[Session]:
        yield session

    def api_call(self: Any, method: str, **kw: Any) -> Any:
        if method == "auth.test":
            data = {"ok": True, "bot_id": "B1", "user_id": "UB", "team_id": "T1"}
            return SlackResponse(
                client=self, http_verb="POST", api_url="", req_args={}, data=data, headers={}, status_code=200
            )
        result: dict[str, Any] = getattr(slack, method.replace(".", "_"))(
            **(kw.get("json") or kw.get("params"))
        )
        return result

    jobs: list[list[str]] = []
    monkeypatch.setattr(server, "session_scope", scope)
    monkeypatch.setattr(WebClient, "api_call", api_call)
    monkeypatch.setattr(server, "run_child", lambda cmd, *a, **kw: jobs.append(cmd[4:]))
    app = server.build_app("xoxb-test", "secret", verify_token=False, snap_channel="C1")

    def press(action: str, value: str, state: Any = None, thread: str | None = None) -> None:
        body = {
            "type": "block_actions", "user": {"id": "U1"}, "team": {"id": "T1"}, "channel": {"id": "C1"},
            "message": {"ts": "100.1", "thread_ts": thread}, "state": state or {"values": {}},
            "actions": [{"type": "button", "action_id": action, "block_id": "b", "value": value}],
        }  # fmt: skip
        now = str(int(time.time()))
        raw = str(httpx.QueryParams({"payload": json.dumps(body)}))
        headers = {
            "content-type": ["application/x-www-form-urlencoded"],
            "x-slack-request-timestamp": [now],
            "x-slack-signature": [
                str(SignatureVerifier("secret").generate_signature(timestamp=now, body=raw))
            ],
        }
        assert app.dispatch(BoltRequest(body=raw, headers=headers)).status == 200
        app.listener_runner.listener_executor.shutdown(wait=True)
        app.listener_runner.listener_executor = ThreadPoolExecutor(1)

    return press, jobs


def test_buttons_run_the_whole_week(session: Session, slack: Any, service: Any) -> None:
    press, jobs = service
    week = sent_ideas(session, slack)
    ideas = sl.offered(session, SUNDAY)

    def state(*chosen: SnapStory) -> dict[str, Any]:
        picks = [{sl.CHOICE_ACTION: {"selected_option": {"value": str(s.id)}}} for s in chosen]
        return {"values": {f"{sl.IDEAS_BLOCK}:{n}": p for n, p in enumerate(picks)}}

    press(sl.PICK_ACTION, str(SUNDAY), state(ideas[0], ideas[1]))  # two ideas for one day
    assert slack.calls[-1][0] == "chat_postEphemeral" and slack.calls[-1][1]["user"] == "U1"
    press(sl.NEW_IDEAS_ACTION, str(SUNDAY))
    assert jobs == [["story", "--job", "refresh", "--week", str(SUNDAY)]] and week.refreshes == 1
    press(sl.PICK_ACTION, str(SUNDAY), state(*ideas[::2]))
    assert {s.status for s in ideas[::2]} == {"picked"} and ideas[0].slack_channel == "C1"

    story = ideas[0]
    llm = FakeLLM(StoryText=story_text(), FactCheck=st.FactCheck(problems=[]))
    sl.send_text(session, slack, llm, CFG, story.id, riyadh(SUNDAY, 12))
    press(sl.APPROVE_ACTION, str(story.id), thread=week.slack_ts)
    assert story.status == "approved" and story.approved_by == "U1"
    for s in story.snaps:
        s.photo = sd.full_screen(jpeg(s.position))
    sl.send_design(session, slack, designer(session, FakeLLM(), []), CFG, story.id, riyadh(SUNDAY, 13))
    press(sl.REJECTED_ACTION, str(story.id))
    assert story.decision == "rejected"
    press(sl.UNDO_ACTION, str(story.id))
    assert story.decision is None
    press(sl.PUBLISHED_ACTION, str(story.id))
    assert story.decision == "published" and story.decided_by == "U1"


def test_the_service_starts_what_is_due(session: Session, slack: Any, service: Any) -> None:
    _, jobs = service
    server.story_tick(slack, "C1", riyadh(SUNDAY, 9))
    assert jobs == []
    server.story_tick(slack, "C1", riyadh(SUNDAY, 10))
    assert jobs == [["story", "--job", "ideas", "--week", str(SUNDAY)]]


@pytest.mark.skipif(not os.environ.get("CHROMIUM_EXECUTABLE"), reason="needs Chromium")
def test_real_render_is_a_full_size_snap() -> None:
    views = [sd.SnapView(["*«البيك»*", "بدأ من مستودع قديم"], sd.full_screen(jpeg(1)), "top", "كيف بدأت؟")]
    (png,) = sd.render_story(views)
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == (1080, 1920)


def test_foreign_names_take_qaf_and_a_tractor_is_haratha() -> None:
    line = "كان «فيروتشيو لامبورغيني» *ميكانيكيًا*، قبل «غوغل»، ورد عليه غاضبًا"
    assert st.clean_paragraphs([line]) == [
        "كان «فيروتشيو لامبورقيني» *ميكانيكيا*، قبل «قوقل»، ورد عليه غاضبا"
    ]
    assert st.snap_problems(2, ["وصنع *الجرارات* الزراعية"], CFG.limits)
    assert not st.snap_problems(2, ["وصنع *الحراثات* الزراعية"], CFG.limits)


def test_no_tanween_or_shadda_in_a_story() -> None:
    line = "قلّده 400 مطعم، وكان *جديدًا* على الناس"
    assert st.clean_paragraphs([line], keep_tanween=True) == ["قلده 400 مطعم، وكان *جديدًا* على الناس"]
    assert any("جديدًا" in p for p in st.snap_problems(2, [line], CFG.limits))
    assert st.clean_paragraphs([line]) == ["قلده 400 مطعم، وكان *جديدا* على الناس"]
    assert not st.snap_problems(2, ["كان الدجاج المقلي *جديد* على الناس"], CFG.limits)
    assert not st.MARKS.search(st.unmarked("أُهديت للملك، وجرّبها أيضًا"))


# ── The one-Snap lines (A68) ────────────────────────────────────────────────────────────────────────


def logo_png(seed: int, colours: Sequence[str] = ("#00704a",)) -> bytes:
    img = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for i, colour in enumerate(colours):
        draw.ellipse((40 + 120 * i, 60, 260 + 120 * i, 540), fill=colour)
    draw.rectangle((40, 40, 120 + seed * 70, 200 + seed * 40), fill=colours[0])
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


WIKITEXT = """{{Infobox}} [[File:Wrong.png]]
==1971–1987==
{{ImageTOC|x}}
[[File:Shop 1971.svg|centre|200px]]
===Variant===
[[File:Variant.svg]]
==1987&ndash;1992==
{{LogoPage|img=Shop_1987.png}}
==Trivia==
[[File:Cup.png]]
==2011–present==
<gallery>
Shop 2011.svg|main
</gallery>"""


def test_logopedia_sections_give_each_logo_its_years() -> None:
    assert [(y[:4], f) for y, f in sc.timeline_files(WIKITEXT)] == [
        ("1971", "Shop 1971.svg"),
        ("1987", "Shop_1987.png"),
        ("2011", "Shop 2011.svg"),
    ]


def test_logopedia_list_of_logos_is_read_first() -> None:
    toc = "{{ImageTOC\n||1893-1898\n|Shop 1898.svg|1898–1903\n|Shop (2011).png|2011–present}}\n"
    assert sc.timeline_files(toc + WIKITEXT) == [
        ("1898–1903", "Shop 1898.svg"),
        ("2011–present", "Shop (2011).png"),
    ]
    assert sc._spread(range(30), 4) == [0, 10, 19, 29]


def wiki(files: int) -> httpx.Client:
    """Logopedia with one page of ``files`` logos; Commons has nothing."""

    def answer(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        if request.url.host == "static.example":
            n = int(request.url.path.strip("/").split(".")[0])
            return httpx.Response(200, content=logo_png(n), headers={"content-type": "image/png"})
        if "fandom" not in request.url.host:
            return httpx.Response(200, json={"query": {"categorymembers": []}})
        if q.get("list") == "search":
            return httpx.Response(200, json={"query": {"search": [{"title": "Shops"}, {"title": "Shop"}]}})
        if q.get("action") == "parse":
            assert q["page"] == "Shop"
            text = "".join(
                f"=={1950 + 10 * n}–{1960 + 10 * n}==\n[[File:Logo_{n}.png]]\n" for n in range(files)
            )
            return httpx.Response(200, json={"parse": {"wikitext": {"*": text}}})
        pages = {
            str(n): {"title": f"File:Logo {n}.png", "imageinfo": [{"url": f"https://static.example/{n}.png"}]}
            for n in range(files)
        }
        return httpx.Response(200, json={"query": {"pages": pages}})

    return httpx.Client(transport=httpx.MockTransport(answer))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc.ag, "WIKI_GAP_S", 0.0)


def card_story(session: Session, line: str) -> SnapStory:
    story = st._story(idea("المتجر", "Shop", line=line))
    story.status, story.slack_channel, story.publish_date = "picked", "C1", SUNDAY + timedelta(days=2)
    session.add(story)
    session.flush()
    return story


def test_a_journey_is_offered_only_when_its_logos_exist(session: Session) -> None:
    story = card_story(session, "journey")
    assert sc.enough_logos(story, CFG, wiki(4)) and not sc.enough_logos(story, CFG, wiki(3))
    story.line = "how"
    assert sc.enough_logos(story, CFG, wiki(0))


def journey_text(pictures: Sequence[int]) -> sc.JourneyText:
    picks = [sc.LogoPick(picture=n, year=str(1940 + 10 * n)) for n in pictures]
    picks[-1].year = sc.TODAY
    return sc.JourneyText(
        what="سلسلة متاجر",
        sentence="تغير الشعار *أربع مرات* وبقي لونه الأخضر.",
        logos=picks,
        source_urls=[SITE],
    )


def send_card(
    session: Session, slack: Any, llm: Any, story: SnapStory, http: httpx.Client
) -> list[sd.SnapView]:
    seen: list[sd.SnapView] = []

    def render(views: Sequence[sd.SnapView]) -> list[bytes]:
        seen.extend(views)
        return [jpeg(1, (1080, 1920)) for _ in views]

    made = sd.StoryDesigner(llm, session, http, CFG, render)
    sl.send_design(session, slack, made, CFG, story.id, riyadh(SUNDAY + timedelta(days=1), 10))
    return seen


def test_journey_is_reviewed_and_sent_as_one_snap(session: Session, slack: Any) -> None:
    story = card_story(session, "journey")
    llm = FakeLLM(
        JourneyText=[journey_text([4, 1, 2]), journey_text([1, 3, 2, 5]), journey_text([1, 2, 3, 5])],
        FactCheck=st.FactCheck(problems=[]),
        JourneyLook=[sc.JourneyLook(approved=False, problem="1960: cut"), sc.JourneyLook(approved=True)],
    )
    views = send_card(session, slack, llm, story, wiki(5))
    assert "4 to 6 different logos" in str(llm.asked) and "1960: cut" in str(llm.asked)
    assert [x.year for x in story.logos] == ["1950", "1960", "1970", "اليوم"] and story.status == "designed"
    page = views[-1].card(1.0) if views[-1].card else ""
    assert page.count('class="c"') == 4 and "رحلة شعار" in page and "سلسلة متاجر" in page
    message = slack.of("chat_postMessage")[-1]
    assert "سنابة واحدة جاهزة للنشر" in str(message["blocks"]) and "thread_ts" not in message
    assert slack.of("files_upload_v2")[-1]["names"] == [f"story-{story.id}-01.png"]


def test_a_journey_without_four_logos_is_refused_with_the_reason(session: Session, slack: Any) -> None:
    story = card_story(session, "journey")
    with pytest.raises(StoryError, match="4 شعارات") as error:
        send_card(session, slack, FakeLLM(), story, wiki(3))
    now = riyadh(SUNDAY, 12)
    sl.failed(session, Job("design", story_id=story.id), now, CFG, final=str(error.value))
    sl.report_given_up(session, slack, "C1", now, CFG)
    assert "4 شعارات" in slack.of("chat_postMessage")[-1]["text"]


def number_text(**changes: Any) -> sc.NumberText:
    return sc.NumberText(number="+50", unit="مرة في اليوم", sentence="يزور السعوديون «المتجر»", icons=50,
                         source="شركة «المتجر»، 2026", source_urls=[SITE]
                         ).model_copy(update=changes)  # fmt: skip


def test_number_needs_a_source_and_draws_the_mark(
    session: Session, slack: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sc.ag, "checked_logo", lambda *_: logo_png(1))
    story = card_story(session, "number")
    llm = FakeLLM(NumberText=[number_text(source_urls=["https://made.up"]), number_text()],
                  FactCheck=st.FactCheck(problems=[]))  # fmt: skip
    views = send_card(session, slack, llm, story, wiki(0))
    assert llm.count("NumberText") == 2 and story.source_urls == [SITE]
    page = views[-1].card(1.0) if views[-1].card else ""
    assert page.count('<div class="g">') == 1 and page.count("object-fit") >= 1 and page.count("<img") == 51
    unsourced = FakeLLM(NumberText=lambda _: number_text(source_urls=[]), FactCheck=st.FactCheck(problems=[]))
    with pytest.raises(StoryError, match="مصدر"):
        send_card(session, slack, unsourced, card_story(session, "number"), wiki(0))


def test_white_mark_is_only_for_logos_of_one_colour() -> None:
    white = sc.white_mark(logo_png(1))
    assert white is not None
    with Image.open(io.BytesIO(white)) as img:
        assert img.getpixel((150, 300)) == (255, 255, 255, 255)
    assert sc.white_mark(logo_png(1, ("#ff0000", "#00aa00", "#0000ff"))) is None


def test_edits_of_a_one_snap_story(session: Session, slack: Any) -> None:
    story = card_story(session, "journey")
    story.status, story.design_ts, story.overview_file_id = "designed", "500.1", "F0"
    words = ["«المتجر»", "سلسلة متاجر", "تغير الشعار كثيرا"]
    story.snaps = [SnapStorySnap(position=1, paragraphs=words, source_urls=[SITE], text_at="top")]
    years = ["1950", "1960", "1970", "1980", sc.TODAY]
    story.logos = [SnapStoryLogo(position=n, year=y, image=logo_png(n)) for n, y in enumerate(years, 1)]
    session.flush()

    def ask(text: str, pictures: Sequence[bytes] = (), **kw: Any) -> str:
        change = edit(1, kw.pop("paragraphs", words), **kw)
        return reply(session, slack, FakeLLM(StoryReply=change), "500.1", text, pictures)[0]

    assert ask("غيروا الجملة", paragraphs=[*words[:2], "نص أبسط"]) == "تم تعديل السنابة."
    words = list(story.snaps[0].paragraphs)
    assert words[2] == "نص أبسط"
    ask("احذفوا شعار 1960", picture="remove", year="1960")
    ask("السنة الصحيحة 1975", year="1970", new_year="1975")
    assert [x.year for x in story.logos] == ["1950", "1975", "1980", sc.TODAY]
    assert "4 شعارات على الأقل" in ask("احذفوا 1950", picture="remove", year="1950")
    ask("هذا شعار 1990", [logo_png(6)], picture="attached", attached=1, year="1990")
    assert [x.year for x in story.logos] == ["1950", "1975", "1980", "1990", sc.TODAY]
    assert [x.position for x in story.logos] == [1, 2, 3, 4, 5]


@pytest.mark.skipif(not os.environ.get("CHROMIUM_EXECUTABLE"), reason="needs Chromium")
def test_cards_are_drawn_inside_the_safe_area(session: Session) -> None:
    story = card_story(session, "journey")
    words = [
        "«المتجر العائلي الكبير»",
        "سلسلة متاجر سعودية",
        "تغير الشعار *أربع مرات*، وبقي لونه *الأخضر* حتى اليوم.",
    ]
    story.snaps = [SnapStorySnap(position=1, paragraphs=words, text_at="top")]
    story.logos = [SnapStoryLogo(position=n, year=str(1950 + n), image=logo_png(n)) for n in range(1, 7)]
    (png,) = sd.render_story(sd.views_of(story, CFG))
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == (1080, 1920)
        ground = (237, 230, 216)
        for y in (100, 1600, 1900):  # under Snapchat's own buttons there is nothing but the background
            assert img.convert("RGB").getpixel((540, y)) == ground
