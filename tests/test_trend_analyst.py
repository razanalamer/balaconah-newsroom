from datetime import date, timedelta

from newsroom.agents.trend_analyst import Metrics, days_phrase, label_for, sources_phrase

RULES = {
    "hot": {"min_sources": 3, "min_velocity": 3.0},
    "fading": {"max_velocity": 0.5},
    "sustained": {"min_days_of_last_5": 3},
    "emerging": {"max_age_hours": 48, "min_items": 2},
}
TODAY = date(2026, 12, 9)


def _m(**kw: object) -> Metrics:
    base: dict[str, object] = {
        "today_items": 1,
        "window_items": 1,
        "window_sources": 1,
        "window_days": 1,
        "days_of_last_5": 1,
        "first_seen": TODAY,
        "velocity": None,
    }
    base.update(kw)
    return Metrics(**base)  # type: ignore[arg-type]


def test_arabic_phrases() -> None:
    assert sources_phrase(1) == "مصدر واحد"
    assert sources_phrase(2) == "مصدرين"
    assert sources_phrase(6) == "٦ مصادر"
    assert sources_phrase(12) == "١٢ مصدرًا"
    assert days_phrase(1) == "اليوم" and days_phrase(2) == "خلال يومين" and days_phrase(4) == "خلال ٤ أيام"


def test_new_story_in_many_outlets_is_hot() -> None:
    label, score, why = label_for(_m(today_items=6, window_items=6, window_sources=6), TODAY, RULES)
    assert label == "hot" and score == 85 and why == "في ٦ مصادر اليوم"


def test_hot_needs_velocity_when_story_has_history() -> None:
    m = _m(window_sources=4, window_days=3, days_of_last_5=3, velocity=1.0)
    assert label_for(m, TODAY, RULES)[0] == "sustained"
    m = _m(window_sources=5, window_days=2, days_of_last_5=2, velocity=4.0)
    assert label_for(m, TODAY, RULES) == ("hot", 80, "في ٥ مصادر خلال يومين")


def test_fading_and_sustained() -> None:
    assert label_for(_m(velocity=0.3, window_sources=2), TODAY, RULES)[0] == "fading"
    label, _, why = label_for(_m(velocity=1.0, window_sources=2, days_of_last_5=4), TODAY, RULES)
    assert label == "sustained" and why == "حاضر في ٤ من آخر ٥ أيام"


def test_emerging_and_one_off() -> None:
    label, _, why = label_for(_m(window_items=2, window_sources=2), TODAY, RULES)
    assert label == "emerging" and why == "ظهر لأول مرة اليوم في مصدرين"
    old = _m(window_items=2, window_sources=2, first_seen=TODAY - timedelta(days=5))
    assert label_for(old, TODAY, RULES)[0] == "one_off"
    assert label_for(_m(), TODAY, RULES)[0] == "one_off"  # one article is not a trend


def test_story_followed_across_days_is_sustained(session, config) -> None:  # type: ignore[no-untyped-def]
    """Day by day the same development links to yesterday's story; momentum uses the whole chain."""
    import uuid
    from datetime import UTC, datetime

    from newsroom.agents.trend_analyst import _insert_story, measure_and_label
    from newsroom.db.models import Item, RawItem, Run, Source, StoryItem, TrendSignal
    from newsroom.schemas import StoryCluster

    src = [
        Source(key=f"s{i}", name=f"S{i}", kind="rss", market="ksa", language="ar", credibility=3, config={})
        for i in range(3)
    ]
    session.add_all(src)
    session.flush()
    parent = None
    run = None
    for d, n_items in ((3, 1), (2, 1), (1, 1), (0, 1)):  # four consecutive days, one item each
        day = TODAY - timedelta(days=d)
        now = datetime(day.year, day.month, day.day, tzinfo=UTC)
        run = Run(id=uuid.uuid4(), run_date=day, window_start=now, window_end=now, status="published")
        session.add(run)
        session.flush()
        sid = _insert_story(
            session,
            run.id,
            StoryCluster(
                item_refs=[0],
                parent_ref=None,
                title_ar="«موسم الرياض»",
                synopsis_ar="-",
                markets=["ksa"],
                section="news",
                area="creative",
            ),
            parent,
        )
        for k in range(n_items):
            raw = RawItem(
                source_id=src[d % 3].id, run_id=run.id, external_id=f"{d}-{k}", title="t", url=f"u{d}{k}"
            )
            session.add(raw)
            session.flush()
            item = Item(
                raw_item_id=raw.id,
                run_id=run.id,
                relevance=80,
                market="ksa",
                section="news",
                item_type="event",
                summary_ar="-",
                entities=[],
                keywords=[],
            )
            session.add(item)
            session.flush()
            session.add(StoryItem(story_id=sid, item_id=item.id))
        session.flush()
        parent = sid
    assert run is not None and parent is not None
    labels = measure_and_label(session, config, run, [parent])
    # 3 sources over 4 days, but a steady pace (velocity 7/3 < 3): sustained, not hot
    assert labels[parent] == "sustained"
    sig = session.get(TrendSignal, parent)
    assert sig is not None and sig.source_count == 3 and sig.item_count == 4
    assert sig.rationale == "حاضر في ٤ من آخر ٥ أيام"
