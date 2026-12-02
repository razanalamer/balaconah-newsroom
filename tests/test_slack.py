from datetime import date
from pathlib import Path

from newsroom.publishing.slack import SlackPublisher, SourceLink, render_briefing
from newsroom.schemas import Briefing, BriefingStory


def _briefing() -> Briefing:
    return Briefing(
        headline_ar="يوم التعيينات",
        at_a_glance_ar=["سطر ١", "سطر ٢", "سطر ٣"],
        top_stories=[
            BriefingStory(
                item_refs=[0, 9],
                title_ar="«ماكان» تعين رئيسًا تنفيذيًا",
                why_it_matters_ar="تغيير في قيادة الوكالات",
                market="gcc",
                suggested_format="appointment",
            )
        ],
        watch_list_ar=["شيء <مهم>"],
    )


def test_render_briefing() -> None:
    refs = {0: SourceLink("McCANN appoints", "https://campaignme.com/a")}
    text, blocks, md = render_briefing(_briefing(), date(2026, 12, 1), refs, {"appointment": "خبر تعيين"})
    assert text == "يوم التعيينات"
    joined = str(blocks)
    assert "<https://campaignme.com/a|McCANN appoints>" in joined
    assert "خبر تعيين" in joined
    assert "&lt;مهم&gt;" in joined
    assert all(len(b.get("text", {}).get("text", "")) <= 3000 for b in blocks)
    assert "[McCANN appoints](https://campaignme.com/a)" in md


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
