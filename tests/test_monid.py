"""Monid social scan: output parsing, cost control and failure isolation (no network)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import httpx

from newsroom.collectors.monid import (
    MonidCollector,
    build_monid_collector,
    extract_records,
    fill_since,
    reported_cost_usd,
    source_name,
    to_item,
)
from newsroom.config import SocialOpts, SocialProbe, WatchAccounts, WatchGroup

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
    # `cost` (dollars) is the charge; the deprecated reportedCost can be far lower (X searches, Dec 2026)
    run = {"cost": 0.038, "billing": {"reportedCost": {"value": 400, "unit": "MICRO_DOLLAR"}}}
    assert reported_cost_usd(run) == 0.038
    assert reported_cost_usd({"cost": {"value": 0.04, "currency": "USD"}}) == 0.04
    two = {
        "reportedCost": {"value": 400, "unit": "MICRO_DOLLAR"},
        "calculatedCost": {"value": 4, "unit": "CENT"},
    }
    assert reported_cost_usd({"billing": two}) == 0.04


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


def test_official_accounts_become_x_searches_first() -> None:
    handles = [f"acc{i}" for i in range(17)]
    opts = SocialOpts(
        enabled=True, probes=[TIKTOK], official_accounts=WatchAccounts(handles=["@scfpa_sa", *handles])
    )
    keys = [p.key for p in opts.probes]
    assert keys == ["official_1", "official_2", "trending_sa"]  # official first: never cut by the budget
    first = opts.probes[0]
    assert first.platform == "x" and first.min_engagement == 0
    term = first.input["body"]["searchTerms"][0]
    assert term.startswith("(from:scfpa_sa OR from:acc0") and term.endswith(") since:{since}")
    assert term.count("from:") == 15
    assert opts.probes[1].input["body"]["searchTerms"][0].count("from:") == 3


def test_since_placeholder_is_filled_with_the_run_date() -> None:
    raw = {"body": {"searchTerms": ["ملامح جديدة since:{since}"], "maxItems": 10}}
    assert fill_since(raw, SINCE) == {
        "body": {"searchTerms": ["ملامح جديدة since:2026-12-08"], "maxItems": 10}
    }
    assert fill_since(raw, None) is raw


def test_probe_engagement_floor_overrides_the_default() -> None:
    quiet = {
        "id": "2133193533263868094",
        "text": "ملامحٌ جديدة.. ورسالةٌ ثابتة",
        "author": {"userName": "scfpa_sa"},
        "createdAt": "Wed Dec 09 13:32:00 +0000 2026",
        "likeCount": 2,
        "retweetCount": 1,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completed([quiet]))

    official = X.model_copy(update={"key": "official_1", "min_engagement": 0})
    collector, sent = make_collector(handler, probes=[official, X], min_engagement=20)
    items = collector.collect(SINCE)
    assert [i.source_key for i in items] == ["social_x_official_1"]  # the default floor drops it for X


def test_watch_groups_follow_the_main_list_with_their_own_sizes() -> None:
    accounts = WatchAccounts(
        handles=["a1", "a2"],
        groups=[
            WatchGroup(name="busy", handles=["b1", "b2", "B3", "a1"], per_call=2, max_posts=50, max_items=20),
            WatchGroup(name="world", handles=["c1"]),
        ],
    )
    probes = accounts.probes()
    assert [p.key for p in probes] == ["official_1", "official_2", "official_3", "official_4"]
    terms = [p.input["body"]["searchTerms"][0] for p in probes]
    assert terms[0] == "(from:a1 OR from:a2) since:{since}"
    assert terms[1] == "(from:b1 OR from:b2) since:{since}"
    assert terms[2] == "(from:B3) since:{since}"  # a1 is already read in the main list
    assert probes[1].input["body"]["maxItems"] == 50 and probes[1].max_items == 20
    assert terms[3] == "(from:c1) since:{since}"
    assert not accounts.is_empty() and WatchAccounts(groups=[WatchGroup(name="x")]).is_empty()


def test_shipped_watch_list_has_no_duplicates_and_fits_the_budget() -> None:
    from newsroom.config import load_config

    config = load_config()
    probes = config.social.official_accounts.probes()
    handles = [
        h.lower() for p in probes for h in re.findall(r"from:(\w+)", p.input["body"]["searchTerms"][0])
    ]
    assert len(handles) == len(set(handles))
    assert len(probes) * config.social.max_usd_per_call <= config.social.max_usd_per_run


def test_probes_run_at_the_same_time_and_keep_their_order() -> None:
    """21 X searches one after another took the 18:00 Snapchat send past 15 minutes (21 Dec 2026)."""
    import threading

    barrier = threading.Barrier(3, timeout=5)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        barrier.wait()  # only passes if three calls are in flight together
        text = (
            body["input"]["body"]["searchTerms"][0] if "searchTerms" in body["input"].get("body", {}) else "t"
        )
        return httpx.Response(200, json=completed([{"id": text, "text": text, "likeCount": 99}]))

    probes = [X.model_copy(update={"key": f"p{i}"}) for i in range(3)]
    probes = [
        p.model_copy(update={"input": {"body": {"searchTerms": [f"q{i}"], "maxItems": 5}}})
        for i, p in enumerate(probes)
    ]
    collector, sent = make_collector(handler, probes=probes, workers=3)
    items = collector.collect(SINCE)
    assert len(sent) == 3
    assert [r.key for r in collector.reports] == ["p0", "p1", "p2"]
    assert [i.title or i.summary for i in items][:3] != []
