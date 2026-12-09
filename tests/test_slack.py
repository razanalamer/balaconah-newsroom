from datetime import date
from pathlib import Path

from newsroom.publishing.slack import SlackPublisher, SourceLink, render_briefing
from newsroom.schemas import Briefing, BriefingStory, Trends

GREETING = "صبحكم الله بالخير، أحوال الطقس اليوم في بلكونة تشير إلى أجواء مشمسة بالتعيينات."


def _story(market: str, title: str, refs: list[int]) -> BriefingStory:
    return BriefingStory(
        item_refs=refs,
        title_ar=title,
        summary_ar="جملة أولى. جملة ثانية.",
        why_it_matters_ar="تغيير في قيادة الوكالات",
        market=market,  # type: ignore[arg-type]
        suggested_section="appointments",
    )


def _briefing() -> Briefing:
    return Briefing(
        greeting_ar=GREETING,
        top_stories=[
            _story("global", "«كان ليونز» تعلن الفائزين", [1]),
            _story("ksa", "تعيين «طارق جاسر» مديرًا للتسويق في «هيونداي»", [0, 9]),
        ],
        trends=Trends(
            creative_ar="عودة الإعلانات الدرامية الطويلة",
            creative_examples=["«stc»", "«المراعي»"],
            platforms_ar=None,
            industry_ar="حركة تعيينات واسعة في الوكالات",
            idea_ar="ملف عن تنقل القيادات بين الوكالات",
        ),
        watch_list_ar=["شيء <مهم>"],
    )


def test_render_briefing_follows_approved_template() -> None:
    refs = {
        0: SourceLink("Hyundai appoints", "https://campaignme.com/a", "Campaign Middle East"),
        1: SourceLink("Cannes Lions", "https://lbbonline.com/b", "LBB Online"),
    }
    text, blocks, md = render_briefing(_briefing(), date(2026, 12, 2), refs, {"appointments": "تعيينات"})
    assert text == GREETING
    joined = str(blocks)
    assert "الأربعاء ٢ ديسمبر ٢٠٢٦" in joined
    # Saudi section before the international one, each numbered from ١
    assert joined.index("🇸🇦 *السعودية*") < joined.index("🌍 *عالميًا*")
    assert "*١. تعيين «طارق جاسر»" in joined and "*١. «كان ليونز»" in joined
    assert "لماذا يهمّنا: تغيير في قيادة الوكالات" in joined
    assert "القسم المقترح: تعيينات" in joined
    assert joined.count("القسم المقترح") == 1  # shown for Saudi stories only, as in the template
    assert "المصدر: <https://campaignme.com/a|Campaign Middle East>" in joined
    assert "📈 *تستحق انتباهكم*" in joined and "أمثلة: «stc»، «المراعي»" in joined
    assert "منصات ومحادثات" not in joined  # empty trend line is skipped
    assert "👀 *على الرادار من بعيد*" in joined and "&lt;مهم&gt;" in joined
    assert all(len(b.get("text", {}).get("text", "")) <= 3000 for b in blocks)
    assert "[Campaign Middle East](https://campaignme.com/a)" in md


def test_publisher_without_token_writes_outbox(tmp_path: Path) -> None:
    p = SlackPublisher(None, outbox=tmp_path)
    assert p.post("#newsroom-test", "hi", []) is None
    assert len(list(tmp_path.iterdir())) == 1


def test_every_briefing_line_starts_right_to_left() -> None:
    _, blocks, _ = render_briefing(_briefing(), date(2026, 12, 1), {}, {})
    for b in blocks:
        if b["type"] == "section":
            for line in b["text"]["text"].split("\n"):
                assert not line or line.startswith("‏"), line


def test_trend_tags_shown_only_when_given() -> None:
    b = _briefing()
    b.trends.creative_trend = 0
    tag = "🔥 صاعد بقوة · في ٦ مصادر خلال يومين"
    _, blocks, _ = render_briefing(b, date(2026, 12, 9), {}, {}, {0: tag})
    assert tag in str(blocks)
    _, blocks, _ = render_briefing(b, date(2026, 12, 9), {}, {})
    assert "صاعد بقوة" not in str(blocks)
