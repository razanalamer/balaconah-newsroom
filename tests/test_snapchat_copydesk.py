"""The tone of Snapchat copy (ADR A48; Razan, 25 Dec 2026: "always light formal arabic")."""

from __future__ import annotations

from typing import Any

import pytest

from newsroom.snapchat import copydesk
from newsroom.snapchat.copydesk import (
    SharperCopy,
    bad_slang_words,
    dialect_words,
    not_but_words,
    saudi_spelling,
    sharpen,
)


class Desk:
    def __init__(self, *answers: tuple[str, str]) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    def parse(self, **kw: Any) -> SharperCopy:
        self.asked.append(kw["user"])
        headline, caption = self.answers.pop(0)
        return SharperCopy(news="x", options=[], headline=headline, caption=caption)


def run(desk: Desk) -> tuple[str, str]:
    return sharpen(desk, None, "rules", "مسودة", "وصف المسودة", "القصة")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        "رئيس «McCann MENA»: الذكاء الاصطناعي ما يغني عن الوكالات",
        "تقدر تطلبه الآن من تطبيق المصرف، وتدفع فيه مشترياتك بدل البطاقة",
        "تطبيق بنكك في السفر صار يحتاج شريحة سعودية",
        "وموعد طرحه ما انعلن رسميًا",
        "أكثر من 15 خدمة من «الهيئة العامة للغذاء والدواء» صارت في التطبيق",
    ],
)
def test_the_dialect_that_was_posted_is_recognised(text: str) -> None:
    assert dialect_words(text)


@pytest.mark.parametrize(
    "text",
    [
        "«مصرف الراجحي» يحوّل بطاقة مدى إلى خاتم",
        "شركة «برق» السعودية في طريقها إلى سوريا",
        "صفقة تقدر قيمتها بـ375 مليون ريال",
        "كل ما يحدث في «بوليفارد وورلد»",
        "برنامج «وش السالفة» يعود بموسم جديد",
        "ترخيص أولي لشركة «برق» في سوريا",
    ],
)
def test_simple_formal_arabic_and_names_pass(text: str) -> None:
    assert dialect_words(text) == []


def test_dialect_copy_is_written_once_more() -> None:
    desk = Desk(
        ("الذكاء الاصطناعي ما يغني عن الوكالات", "وصف"), ("الذكاء الاصطناعي لا يغني عن الوكالات", "وصف")
    )
    assert run(desk)[0] == "الذكاء الاصطناعي لا يغني عن الوكالات"
    assert len(desk.asked) == 2 and "ما يغني" in desk.asked[1]


def test_formal_copy_is_not_asked_for_twice() -> None:
    desk = Desk(("«مصرف الراجحي» يحوّل بطاقة مدى إلى خاتم", "يمكنك طلبه الآن من تطبيق المصرف"))
    run(desk)
    assert len(desk.asked) == 1


def test_the_good_examples_in_the_prompt_are_free_of_dialect() -> None:
    good = [
        line
        for line in copydesk.HEADLINE_DESK.splitlines()
        if line.strip().startswith("Better:") or line.startswith("- «")
    ]
    assert len(good) >= 8
    assert [w for line in good for w in dialect_words(line)] == []


def test_the_not_but_style_is_written_once_more() -> None:
    """Razan, 27 Dec 2026: «ابتعد عن استخدام اسلوب النفي "بل" تمامًا»."""
    desk = Desk(
        ("«Nike» تطلق حذاء جديد", "الشركة لم تكتفِ بالرعاية، بل صممت الحذاء"),
        ("«Nike» تطلق حذاء جديد", "صممته الشركة إلى جانب رعايتها للفريق"),
    )
    assert run(desk)[1] == "صممته الشركة إلى جانب رعايتها للفريق"
    assert len(desk.asked) == 2 and "بل" in desk.asked[1]


def test_only_the_word_itself_counts() -> None:
    assert not_but_words("ليس مجرد متجر وإنما تجربة كاملة") == ["وإنما"]
    assert not_but_words("شركة «بل» توقّع مع قبل وبلد وإبل، والذكاء الاصطناعي لا يغني عن الوكالات") == []


def test_the_hard_g_is_written_with_qaf() -> None:
    """Razan, 30 Dec 2026, from Balaconah's editorial guide: «لامبورقيني» and «قوقل», as they are said."""
    assert saudi_spelling("«غوغل» ولامبورغيني تطلقان الهامبرغر") == "«قوقل» ولامبورقيني تطلقان الهامبرقر"
    assert saudi_spelling("شراكة مع غوتشي وبجوجل") == "شراكة مع قوتشي وبقوقل"
    for same in ("البرتغال تغلق باب التسجيل لغير الأعضاء", "«برغرايززر» في «جاهز»", "«Google» في الرياض"):
        assert saudi_spelling(same) == same


def test_a_tractor_is_never_called_jarrar() -> None:
    assert bad_slang_words("بدأت بصنع الجرارات وجرّار واحد") == ["الجرارات", "وجرار"]
    assert bad_slang_words("بدأت بصنع الحراثات، وتجري السباقات") == []
