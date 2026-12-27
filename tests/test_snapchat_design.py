from __future__ import annotations

import os
import shutil
from datetime import date
from pathlib import Path

import pytest

from newsroom.snapchat.design import (
    SnapPost,
    build_html,
    caption_html,
    clean_text,
    format_date_ar,
    load_settings,
    next_template,
    render_png,
)

LOGO = Path(__file__).resolve().parents[1] / "src/newsroom/snapchat/assets/logos/balaconah-logo-blue.png"


def _post(tmp_path: Path) -> SnapPost:
    photo = tmp_path / "photo.png"
    shutil.copy(LOGO, photo)
    return SnapPost(
        headline="«منزل» السعودية تجمع ٦١٫٤ مليون دولار",
        caption="مدعومة من «فاوندرز فند» <script>",
        source="«وكالة بلومبرغ»",
        published=date(2026, 12, 17),
        photo=photo,
    )


def test_rotation_follows_the_approved_order() -> None:
    assert load_settings().templates == ["beige"]  # decision A17
    names = ["a", "b", "c"]
    assert next_template(names, None) == names[0]
    assert [next_template(names, n) for n in names] == names[1:] + names[:1]
    assert next_template(names, "retired-template") == names[0]


def test_date_and_numerals_follow_the_design_system() -> None:
    assert format_date_ar(date(2026, 12, 17)) == "17 ديسمبر 2026م"
    assert clean_text("٦١  مليون") == "61 مليون"


def test_caption_bolds_names_and_escapes_html() -> None:
    out = caption_html("مدعومة من «فاوندرز فند» <script>")
    assert "<b>«فاوندرز فند»</b>" in out
    assert "<script>" not in out


@pytest.mark.parametrize("template", load_settings().templates)
def test_every_template_builds(tmp_path: Path, template: str) -> None:
    page = build_html(_post(tmp_path), template)
    assert "وكالة بلومبرغ" not in page  # no source line on the image (Razan, decision A15)
    assert "<script>" not in page
    assert "snap-display" in page and "snap-text" in page
    assert "$" not in page.split("<style>")[0]


def test_unknown_template_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_html(_post(tmp_path), "5-made-up")


@pytest.mark.skipif(
    not os.environ.get("CHROMIUM_EXECUTABLE") and not os.environ.get("SNAPCHAT_RENDER_TESTS"),
    reason="needs a Chromium for Playwright",
)
def test_render_is_exactly_1080_by_1920(tmp_path: Path) -> None:
    out = render_png(build_html(_post(tmp_path), "beige"), tmp_path / "post.png")
    header = out.read_bytes()[:24]
    width, height = int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")
    assert (width, height) == (1080, 1920)


def test_percentages_stay_left_to_right() -> None:
    from newsroom.snapchat.design import caption_html, headline_html

    assert '<bdi dir="ltr">93%</bdi>' in headline_html("دراسة: النسبة 93%")
    assert '<bdi dir="ltr">55%</bdi>' in caption_html("من 55% إلى «الرياض»")


def test_company_logo_and_strip(tmp_path: Path) -> None:
    photo = tmp_path / "p.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\n")
    post = SnapPost(
        headline="خبر", published=date(2026, 12, 17), photo=photo, company_logo=photo, strip="شراكة جديدة"
    )
    page = build_html(post, "beige")
    assert 'class="co-logo"' in page and "شراكة جديدة" not in page  # no tags on the image
    assert 'class="co-logo"' not in build_html(post.model_copy(update={"company_logo": None}), "beige")


def test_schedule_runs_all_week_with_daily_target() -> None:
    schedule = load_settings().schedule
    assert len(schedule.days) == 7  # Snapchat runs every day (decision A18)
    assert schedule.min_posts_per_day >= 15


def test_editorial_excludes_uae_and_mixes_fun_with_business() -> None:
    settings = load_settings()
    assert settings.editorial.primary_region == "saudi"
    assert "uae" in settings.editorial.excluded_regions
    assert "uae" not in settings.editorial.secondary_regions
    assert len(settings.editorial.mix) == 2


def test_english_names_stay_left_to_right() -> None:
    out = caption_html("تعاون «H&M» مع «Dune: Part Three» بنسبة 93% <script>.")
    assert '«<bdi dir="ltr" style="white-space:nowrap">H&amp;M</bdi>»' in out
    assert '<bdi dir="ltr" style="white-space:nowrap">Dune: Part Three</bdi>' in out
    assert '<bdi dir="ltr">93%</bdi>' in out
    assert "<script>" not in out


def test_logo_row_gets_a_wide_tile(tmp_path: Path) -> None:
    import io

    from PIL import Image

    from newsroom.snapchat.photos import logo_row

    buf = io.BytesIO()
    Image.new("RGBA", (400, 200), (0, 45, 161, 255)).save(buf, format="PNG")
    row = tmp_path / "row.png"
    row.write_bytes(logo_row([buf.getvalue()] * 3))
    photo = tmp_path / "p.png"
    Image.new("RGB", (1080, 1150)).save(photo)
    page = build_html(
        SnapPost(headline="خبر", published=date(2026, 12, 19), photo=photo, company_logo=row), "beige"
    )
    assert 'class="co-logo row" style="width:780px;height:150px"' in page


def test_short_latin_names_never_break_across_lines() -> None:
    """«Claude for Ads» and «GPT-Ada» split mid-name and their «» landed on the wrong lines (21 Dec 2026)."""
    from newsroom.snapchat.design import headline_html

    out = headline_html("«Fastlane» تطلق «Claude for Ads» و«GPT-Ada»")
    assert '<bdi dir="ltr" style="white-space:nowrap">Claude for Ads</bdi>' in out
    assert '<bdi dir="ltr" style="white-space:nowrap">GPT-Ada</bdi>' in out
    long_run = "A very long English campaign slogan here"
    assert f'<bdi dir="ltr">{long_run}</bdi>' in headline_html(f"حملة «{long_run}»")


def test_a_name_with_an_ampersand_between_spaces_keeps_its_order() -> None:
    """The 18:00 send of 22 Dec 2026 showed «Company & Bain»."""
    out = caption_html("استطلاع «Bain & Company» يكشف")
    assert '<bdi dir="ltr" style="white-space:nowrap">Bain &amp; Company</bdi>' in out


def test_a_name_that_starts_with_a_number_keeps_its_order() -> None:
    """«500 Global» was shown as «Global 500» (22 Dec 2026); a number outside the name stays out of it."""
    out = caption_html("بمشاركة «500 Global» و«Palm Ventures»")
    assert '«<bdi dir="ltr" style="white-space:nowrap">500 Global</bdi>»' in out
    assert '10 <b>«<bdi dir="ltr" style="white-space:nowrap">SPICE</bdi>»' in caption_html("10 «SPICE»")
