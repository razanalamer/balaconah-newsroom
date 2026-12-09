"""Monid social scan: output parsing, cost control and failure isolation (no network)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx

from newsroom.collectors.monid import (
    MonidCollector,
    build_monid_collector,
    extract_records,
    reported_cost_usd,
    source_name,
    to_item,
)
from newsroom.config import SocialOpts, SocialProbe

SINCE = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
TIKTOK = SocialProbe(
    key="trending_sa", platform="tiktok", provider="litescrape", endpoint="/tiktok/trending-feed"
)
X = SocialProbe(key="keywords_ar", platform="x", provider="apify", endpoint="/apidojo/tweet-scraper")


def tiktok_video(i: int, likes: int, ts: int = 1797000000) -> dict[str, Any]:
    return {
        "id": f"7{i}",
        "desc": f"حملة «المراعي» الجديدة على تيك توك رقم {i}",
        "createTime": ts,
        "author": {"uniqueId": "almarai"},
        "stats": {"playCount": 50000, "diggCount": likes, "commentCount": 5, "shareCount": 2},
    }


def completed(output: Any, micro_dollars: int = 150) -> dict[str, Any]:
    return {
        "runId": "run_1",
        "status": "COMPLETED",
        "providerResponse": {"httpStatus": 200},
        "output": output,
        "billing": {"reportedCost": {"currency": "USD", "value": micro_dollars, "unit": "MICRO_DOLLAR"}},
    }


def make_collector(handler: Any, **opts: Any) -> tuple[MonidCollector, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/run":
            sent.append(json.loads(request.content))
        result: httpx.Response = handler(request)
        return result

    settings = {"enabled": True, "probes": [TIKTOK, X], **opts}
    collector = MonidCollector(
        api_key="test",
        opts=SocialOpts(**settings),
        client_factory=lambda: httpx.Client(
            base_url="https://api.monid.ai", transport=httpx.MockTransport(record)
        ),
        sleep=lambda _s: None,
    )
    return collector, sent


def test_extract_records_finds_nested_lists() -> None:
    assert extract_records({"data": {"itemList": [{"id": 1}, {"id": 2}]}}) == [{"id": 1}, {"id": 2}]
    assert extract_records([{"id": 1}]) == [{"id": 1}]
    assert extract_records({"status": "ok", "count": 0}) == []


def test_to_item_reads_tiktok_and_x_shapes() -> None:
    tk = to_item(tiktok_video(1, likes=900), TIKTOK)
    assert tk is not None
    assert tk.source_key == "social_tiktok_trending_sa"
    assert tk.url == "https://www.tiktok.com/@almarai/video/71"
    assert tk.engagement == {"views": 50000, "likes": 900, "comments": 5, "shares": 2}
    assert tk.published_at == datetime.fromtimestamp(1797000000, tz=UTC)

    tweet = {
        "id": "1866",
        "text": "هوية «stc» الجديدة",
        "url": "https://x.com/stc/status/1866",
        "author": {"userName": "stc"},
        "createdAt": "Wed Dec 09 05:00:00 +0000 2026",
        "likeCount": 40,
        "retweetCount": 12,
    }
    x = to_item(tweet, X)
    assert x is not None and x.author == "stc" and x.url == "https://x.com/stc/status/1866"
    assert x.published_at == datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
    assert to_item({"id": "1", "text": "  "}, X) is None


def test_source_name_is_arabic_platform() -> None:
    assert source_name("social_tiktok_trending_sa") == "تيك توك"
    assert source_name("social_x_keywords_ar") == "إكس"
    assert source_name("gnews_ar_x") is None


def test_reported_cost_units() -> None:
    assert reported_cost_usd(completed([], 150)) == 0.00015
    assert reported_cost_usd({"billing": {"reportedCost": {"value": 2, "unit": "CENT"}}}) == 0.02
    assert reported_cost_usd({}) == 0.0


def test_collect_keeps_most_engaged_recent_posts_and_tracks_cost() -> None:
    videos = [tiktok_video(i, likes=i * 10) for i in range(1, 30)]
    videos.append(tiktok_video(99, likes=5000, ts=1700000000))  # 2023: older than the window

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["provider"] == "litescrape":
            return httpx.Response(200, json=completed({"data": videos}))
        return httpx.Response(200, json=completed([], 0))

    collector, sent = make_collector(handler, min_engagement=50)
    items = collector.collect(SINCE)
    assert len(items) == 15  # probe max_items default
    assert items[0].engagement and items[0].engagement["likes"] == 290  # most engaged first, old post dropped
    assert all((i.engagement or {}).get("likes", 0) + 7 >= 50 for i in items)
    assert sent[0]["maxCost"] == 0.10 and sent[0]["tag"] == "balaconah-newsroom"
    assert round(collector.spent_usd, 5) == 0.00015
    assert [r.status for r in collector.reports] == ["ok", "ok"]


def test_async_run_is_polled() -> None:
    calls = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"runId": "run_9", "status": "RUNNING"})
        calls["get"] += 1
        if calls["get"] < 2:
            return httpx.Response(200, json={"runId": "run_9", "status": "RUNNING"})
        return httpx.Response(200, json=completed([tiktok_video(1, likes=100)]))

    collector, _ = make_collector(handler, probes=[TIKTOK])
    assert len(collector.collect(SINCE)) == 1
    assert calls["get"] == 2


def test_one_failing_probe_does_not_stop_the_others() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["provider"] == "litescrape":
            return httpx.Response(
                400, json={"code": 400, "errorCode": "VALIDATION_FAILED", "message": "region"}
            )
        return httpx.Response(200, json=completed([{"id": "1", "text": "حملة جديدة", "likeCount": 9}]))

    collector, _ = make_collector(handler)
    items = collector.collect(SINCE)
    assert len(items) == 1
    failed = [r for r in collector.reports if r.status == "failed"]
    assert len(failed) == 1 and failed[0].error and "VALIDATION_FAILED" in failed[0].error


def test_blocked_run_counts_as_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"runId": "r", "status": "BLOCKED", "reason": "wallet balance"})

    collector, _ = make_collector(handler, probes=[TIKTOK])
    try:
        collector.collect(SINCE)
    except RuntimeError as exc:
        assert "BLOCKED" in str(exc)
    else:
        raise AssertionError("expected every-probe-failed error")


def test_budget_stops_new_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completed([], micro_dollars=60_000))  # $0.06 per call

    probes = [TIKTOK.model_copy(update={"key": f"p{i}"}) for i in range(5)]
    collector, sent = make_collector(handler, probes=probes, max_usd_per_run=0.2, max_usd_per_call=0.1)
    collector.collect(SINCE)
    assert len(sent) == 2  # $0.12 spent; a third call could reach $0.22
    assert [r.status for r in collector.reports].count("skipped") == 3


def test_scan_is_off_without_key_or_when_disabled() -> None:
    opts = SocialOpts(enabled=True, probes=[TIKTOK])
    assert build_monid_collector(None, opts) is None
    assert build_monid_collector("k", SocialOpts(enabled=False, probes=[TIKTOK])) is None
    assert build_monid_collector("k", opts) is not None


def test_social_posts_are_stored_under_an_arabic_platform_source(session: Any) -> None:
    import uuid

    from sqlalchemy import select

    from newsroom.agents import reporter
    from newsroom.db.models import Run, Source

    run = Run(
        id=uuid.uuid4(),
        run_date=SINCE.date(),
        is_dry_run=True,
        status="collecting",
        window_start=SINCE,
        window_end=SINCE,
    )
    session.add(run)
    session.flush()
    item = to_item(tiktok_video(1, likes=100), TIKTOK)
    assert item is not None
    ids = reporter.store_raw_items(session, run.id, [item], {})
    assert len(ids) == 1
    src = session.scalar(select(Source).where(Source.key == "social_tiktok_trending_sa"))
    assert src is not None and src.name == "تيك توك" and src.kind == "social" and src.market == "ksa"
