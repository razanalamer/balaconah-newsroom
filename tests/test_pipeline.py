"""Offline end-to-end run: fake collectors, fake LLM, real Postgres, Slack outbox."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel
from sqlalchemy.orm import Session

from newsroom.collectors.balaconah_site import ArchiveEntry
from newsroom.collectors.rss import parse_feed
from newsroom.config import Config
from newsroom.db.models import BalaconahArchive, Item, RawItem, Run, StoryItem, TrendSignal
from newsroom.db.models import Briefing as BriefingRow
from newsroom.orchestration.editor_in_chief import EditorInChief, RunDeps
from newsroom.publishing.slack import SlackPublisher, SourceLink
from newsroom.schemas import (
    Briefing,
    BriefingStory,
    ClusterBatch,
    Entity,
    RawItemIn,
    StoryCluster,
    Trends,
    TriageBatch,
    TriageResult,
)

from .conftest import FIXTURES

T = TypeVar("T", bound=BaseModel)
EMPTY_TRENDS = Trends(
    creative_ar=None, creative_examples=[], platforms_ar=None, industry_ar=None, idea_ar=None
)
NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 06:00 Riyadh


class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def parse(
        self,
        *,
        agent: str,
        system: list[str],
        user: str,
        output_model: type[T],
        session: Session,
        run_id: uuid.UUID | None,
    ) -> T:
        self.calls.append(agent)
        if output_model is TriageBatch:
            items = json.loads(user[user.rindex("\n\n") + 2 :])
            results = [
                TriageResult(
                    ref=i["ref"],
                    relevance=30 if "hotel" in i["title"] else 85,
                    reason="خبر فندقي" if "hotel" in i["title"] else "تعيين في وكالة",
                    market="gcc",
                    section="appointments",
                    item_type="appointment",
                    summary_ar="ملخص",
                    entities=[Entity(name="McCANN", type="agency")],
                    keywords=["appointment"],
                )
                for i in items
            ]
            return TriageBatch(results=results)  # type: ignore[return-value]
        if output_model is ClusterBatch:
            items = json.loads(user[user.rindex("\n\n") + 2 :].split("\n", 1)[1])
            refs = [i["ref"] for i in items]
            return ClusterBatch(  # type: ignore[return-value]
                stories=[
                    StoryCluster(
                        item_refs=refs[:2],
                        parent_ref=None,
                        title_ar="تعيينات «ماكان»",
                        synopsis_ar="-",
                        markets=["gcc"],
                        section="appointments",
                        area="industry",
                    )
                ]
            )
        assert output_model is Briefing
        assert "Today's trends from the Trend Analyst" in user
        assert "هوية «ماكلارين»" in user  # archive titles are passed to the EIC
        return Briefing(  # type: ignore[return-value]
            top_stories=[
                BriefingStory(
                    item_refs=[0, 1],
                    title_ar="قصة",
                    summary_ar="ملخص",
                    why_it_matters_ar="لأن",
                    market="gcc",
                    suggested_section="appointments",
                ),
                BriefingStory(
                    item_refs=[99],
                    title_ar="قصة بلا مصدر",
                    summary_ar="-",
                    why_it_matters_ar="-",
                    market="ksa",
                    suggested_section="news",
                ),
            ],
            trends=EMPTY_TRENDS,
            watch_list_ar=[],
        )


class FixtureCollector:
    key = "campaign_me"

    def collect(self, since: datetime) -> list[RawItemIn]:
        items = parse_feed((FIXTURES / "campaignme_feed.xml").read_bytes(), self.key, "en")
        dup = items[0].model_copy(update={"external_id": "dup-1", "url": "https://other.example/x"})
        return [*items, dup]  # near-identical title from a different URL


def _deps(llm: FakeLLM, outbox: Path) -> RunDeps:
    archive = [
        ArchiveEntry(
            "https://www.balaconah.com/news/identities/mclaren",
            "هوية «ماكلارين»",
            "identities",
            datetime(2026, 11, 28, tzinfo=UTC),
        )
    ]
    return RunDeps(
        llm=llm,
        publisher=SlackPublisher(None, outbox=outbox),
        collectors=[FixtureCollector()],
        archive_fetcher=lambda: archive,
        now=lambda: NOW,
    )


def test_full_run(session: Session, config: Config, tmp_path: Path) -> None:
    llm = FakeLLM()
    outcome = EditorInChief(session, config, _deps(llm, tmp_path)).run(dry_run=False)

    assert outcome.status == "published", outcome.stages
    stages = {s.stage: s for s in outcome.stages}
    # 4 fetched and stored; the near-duplicate title is dropped before triage
    assert stages["collect"].counts["fetched"] == 4
    assert stages["collect"].counts["unique"] == 3
    assert session.query(RawItem).count() == 4
    # the off-beat hotel story is triaged below the relevance threshold
    assert session.query(Item).count() == 2
    assert session.query(BalaconahArchive).count() == 1

    row = session.query(BriefingRow).one()
    assert row.slack_channel == "#balaconah-newsroom"
    assert "قصة بلا مصدر" not in row.body_markdown  # quality gate dropped the unsourced story
    assert "campaignme.com/mccann" in row.body_markdown
    # briefing + a thread reply listing the near miss (the hotel story at 30/100) with its reason,
    # + a thread note that the social scan is off (the config enables it, but there is no Monid key)
    posts = sorted(tmp_path.iterdir())
    assert len(posts) == 3
    reply = json.loads(posts[1].read_text(encoding="utf-8"))
    assert "خبر فندقي" in json.dumps(reply, ensure_ascii=False)
    note = json.loads(posts[2].read_text(encoding="utf-8"))
    assert "MONID_API_KEY" in note["text"]
    assert "social scan not working" in stages["publish"].warnings
    assert stages["publish"].counts["near_misses"] == 1
    scored = session.query(RawItem).filter(RawItem.triage_relevance.is_not(None)).count()
    assert scored == 3
    assert llm.calls == ["reporter_triage", "trend_analyst", "editor_in_chief"]
    # two related items -> one story (emerging: new, picked up twice); nothing left unclustered
    trend = stages["trend_analyst"]
    assert trend.status == "ok" and trend.counts["stories"] == 1 and trend.counts["emerging"] == 1
    signal = session.query(TrendSignal).one()
    assert signal.label == "emerging" and signal.rationale.startswith("ظهر لأول مرة اليوم")
    assert session.query(StoryItem).count() == 2

    # Same day again: the run is already published, nothing happens.
    again = EditorInChief(session, config, _deps(llm, tmp_path)).run(dry_run=False)
    assert again.run_id == outcome.run_id and again.status == "published"
    assert llm.calls == ["reporter_triage", "trend_analyst", "editor_in_chief"]
    assert session.query(Run).count() == 1


def test_dry_run_goes_to_test_channel(session: Session, config: Config, tmp_path: Path) -> None:
    outcome = EditorInChief(session, config, _deps(FakeLLM(), tmp_path)).run(dry_run=True)
    assert outcome.status == "published"
    assert session.query(BriefingRow).one().slack_channel == "#newsroom-test"


class FailingPublisher(SlackPublisher):
    def post(
        self, channel: str, text: str, blocks: list[dict[str, Any]], thread_ts: str | None = None
    ) -> str | None:
        raise RuntimeError("not_in_channel")

    def alert(self, channel: str, message: str) -> None:
        return None


def test_slack_failure_fails_run_but_keeps_briefing(session: Session, config: Config, tmp_path: Path) -> None:
    deps = _deps(FakeLLM(), tmp_path)
    deps.publisher = FailingPublisher(None)
    outcome = EditorInChief(session, config, deps).run(dry_run=False)
    assert outcome.status == "failed"
    publish = next(s for s in outcome.stages if s.stage == "publish")
    assert publish.status == "failed" and "not_in_channel" in publish.warnings[0]
    assert session.query(BriefingRow).one().slack_ts is None


def test_quality_gate_keeps_briefing_saudi_first(session: Session, config: Config, tmp_path: Path) -> None:
    eic = EditorInChief(session, config, _deps(FakeLLM(), tmp_path))
    refs = {0: SourceLink("t", "https://example.com/0")}

    def story(market: str, n: int) -> BriefingStory:
        return BriefingStory(
            item_refs=[0],
            title_ar=f"{market}{n}",
            summary_ar="-",
            why_it_matters_ar="-",
            market=market,  # type: ignore[arg-type]
            suggested_section="news",
        )

    stories = [story("global", n) for n in range(5)] + [story("ksa", n) for n in range(9)]
    unsourced = story("ksa", 99)
    unsourced.item_refs = [42]
    stories.append(unsourced)
    briefing = Briefing(top_stories=stories, trends=EMPTY_TRENDS, watch_list_ar=[])
    kept = eic.apply_quality_gates(briefing, refs).top_stories
    assert [s.market for s in kept] == ["ksa"] * 9 + ["global"] * 5  # Saudi first, no editorial cap


def test_publisher_name_from_google_news_title() -> None:
    from newsroom.orchestration.editor_in_chief import publisher_name

    assert publisher_name("gnews_ar_x", "gnews_ar_x", "تعيين مدير تسويق - صحيفة سبق") == "صحيفة سبق"
    assert publisher_name("campaign_me", "Campaign Middle East", "A - B") == "Campaign Middle East"


def test_social_note_only_when_scan_is_off_or_broken(config: Config, tmp_path: Path) -> None:
    from newsroom.collectors.monid import MonidCollector, ProbeReport

    deps = _deps(FakeLLM(), tmp_path)
    eic = EditorInChief(None, config, deps)  # type: ignore[arg-type]
    assert config.social.enabled and config.social.probes
    off = eic.social_problem()
    assert off is not None and "MONID_API_KEY" in off

    scan = MonidCollector(api_key="k", opts=config.social)
    deps.collectors = [scan, *deps.collectors]
    scan.reports = [ProbeReport("official_1", "failed", error="HTTP 500 server error")]
    broken = eic.social_problem()
    assert broken is not None and "فشل" in broken and "500" in broken

    scan.reports.append(ProbeReport("trending_sa", "ok", 3, 0.0002))
    x_key = next(p.key for p in config.social.probes if p.platform == "x")
    x_down = eic.social_problem()  # TikTok worked, but every X search failed: still worth a note
    assert x_down is not None and "إكس" in x_down
    scan.reports.append(ProbeReport(x_key, "ok", 5, 0.04))
    assert eic.social_problem() is None
    scan.reports.append(ProbeReport("official_9", "failed", error="BLOCKED: Not enough wallet balance"))
    empty = eic.social_problem()
    assert empty is not None and "رصيد" in empty

    disabled = config.model_copy(update={"social": config.social.model_copy(update={"enabled": False})})
    assert EditorInChief(None, disabled, _deps(FakeLLM(), tmp_path)).social_problem() is None  # type: ignore[arg-type]
