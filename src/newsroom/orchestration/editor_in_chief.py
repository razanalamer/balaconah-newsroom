"""Editor-in-Chief: opens the run, sequences stages, applies quality gates, writes the briefing.

Phase 1 runs: collect -> Reporter triage -> briefing -> publish. The Trend Analyst, Editor and
Content Strategist stages slot in between triage and briefing in Phase 2.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from newsroom.agents import reporter, trend_analyst
from newsroom.collectors import Collector, collect_all
from newsroom.collectors.balaconah_site import ArchiveEntry
from newsroom.collectors.monid import MonidCollector, build_monid_collector
from newsroom.collectors.rss import GoogleNewsCollector, RSSCollector
from newsroom.config import Config
from newsroom.db.models import (
    AgentCall,
    BalaconahArchive,
    Item,
    RawItem,
    Run,
    Source,
    Story,
    StoryItem,
    TrendSignal,
)
from newsroom.db.models import Briefing as BriefingRow
from newsroom.llm import LLMError, LLMProtocol
from newsroom.prompts import eic_briefing_system
from newsroom.publishing.slack import (
    SlackPublisher,
    SourceLink,
    render_briefing,
    render_near_misses,
    render_note,
)
from newsroom.schemas import Briefing, BriefingStory, StageResult

log = structlog.get_logger()

MAX_BRIEFING_ITEMS = 60
TREND_LABEL_AR = {
    "hot": "🔥 صاعد بقوة",
    "emerging": "🌱 بداية ترند",
    "sustained": "⏳ مستمر",
    "fading": "📉 يخفت",
}
DEFAULT_LOOKBACK = timedelta(hours=24)
MAX_LOOKBACK = timedelta(days=4)


def publisher_name(source_key: str, source_name: str, title: str | None) -> str:
    """Google News query results carry the real publisher at the end of the title ("… - Arab News")."""
    if source_key.startswith("gnews_") and title and " - " in title:
        return title.rsplit(" - ", 1)[1].strip()
    return source_name


def build_collectors(config: Config, monid_api_key: str | None = None) -> list[Collector]:
    out: list[Collector] = []
    social = build_monid_collector(monid_api_key, config.social)
    if social is not None:  # first, so its paid calls start while the free feeds load
        out.append(social)
    for s in config.sources:
        if s.kind == "rss" and s.url:
            out.append(RSSCollector(s.key, s.url, s.language))
    for q in config.news_queries_ar:
        out.append(GoogleNewsCollector(q, "ar"))
    for q in config.news_queries_en:
        out.append(GoogleNewsCollector(q, "en"))
    return out


@dataclass
class RunDeps:
    """Everything the orchestrator touches outside the database, injectable for tests."""

    llm: LLMProtocol
    publisher: SlackPublisher
    collectors: Sequence[Collector]
    archive_fetcher: Callable[[], list[ArchiveEntry]] | None = None
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


@dataclass
class RunOutcome:
    run_id: uuid.UUID
    status: str
    stages: list[StageResult]
    cost_usd: Decimal
    slack_ts: str | None


class EditorInChief:
    def __init__(self, session: Session, config: Config, deps: RunDeps) -> None:
        self.s = session
        self.config = config
        self.deps = deps
        self.tz = ZoneInfo(config.settings.timezone)
        self._trend_tags: dict[int, str] = {}

    # ── run lifecycle ──────────────────────────────────────────────────────
    def open_run(self, dry_run: bool) -> Run:
        now = self.deps.now()
        run_date: date = now.astimezone(self.tz).date()
        if not dry_run:
            existing = self.s.scalar(select(Run).where(Run.run_date == run_date, Run.is_dry_run.is_(False)))
            if existing is not None:
                log.info("eic.resume_run", run_id=str(existing.id), status=existing.status)
                return existing
        last_ok = self.s.scalar(
            select(func.max(Run.window_end)).where(
                Run.status.in_(["published", "partial"]), Run.is_dry_run.is_(False)
            )
        )
        start = last_ok or now - DEFAULT_LOOKBACK
        start = max(start, now - MAX_LOOKBACK)  # covers the weekend, caps a long outage
        run = Run(
            run_date=run_date,
            status="collecting",
            window_start=start,
            window_end=now,
            is_dry_run=dry_run,
            stage_log=[],
        )
        self.s.add(run)
        self.s.flush()
        log.info("eic.open_run", run_id=str(run.id), window_start=start.isoformat())
        return run

    def _log_stage(self, run: Run, result: StageResult) -> None:
        run.stage_log = [*run.stage_log, result.model_dump()]
        self.s.flush()

    def _run_cost(self, run_id: uuid.UUID) -> Decimal:
        total = self.s.scalar(
            select(func.coalesce(func.sum(AgentCall.cost_usd), 0)).where(AgentCall.run_id == run_id)
        )
        return Decimal(str(total))

    # ── stages ─────────────────────────────────────────────────────────────
    def sync_archive(self) -> StageResult:
        if self.deps.archive_fetcher is None:
            return StageResult(stage="archive", status="skipped")
        try:
            entries = self.deps.archive_fetcher()
        except Exception as exc:  # noqa: BLE001
            return StageResult(stage="archive", status="failed", warnings=[str(exc)[:300]])
        for e in entries:
            stmt = insert(BalaconahArchive).values(
                url=e.url, title=e.title, section=e.section, published_at=e.published_at
            )
            self.s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[BalaconahArchive.url],
                    set_={"title": stmt.excluded.title, "published_at": stmt.excluded.published_at},
                )
            )
        self.s.flush()
        return StageResult(stage="archive", status="ok", counts={"entries": len(entries)})

    def collect(self, run: Run) -> tuple[StageResult, list[int]]:
        source_ids = reporter.sync_sources(self.s, self.config.sources)
        result = collect_all(self.deps.collectors, since=run.window_start)
        cap = self.config.settings.limits.max_raw_items_per_run
        items = result.items[:cap]
        new_ids = reporter.store_raw_items(self.s, run.id, items, source_ids)
        th = self.config.settings.thresholds
        unique_ids = reporter.dedupe(self.s, new_ids, th.dedupe_title_similarity, th.dedupe_window_hours)
        now = self.deps.now()
        for key in result.per_source:
            self.s.query(Source).filter(Source.key == key).update(
                {"last_success_at": now, "last_error": None}
            )
        for key, err in result.errors.items():
            self.s.query(Source).filter(Source.key == key).update({"last_error": err})
        status: Literal["ok", "partial", "failed"] = "ok"
        if result.errors:
            status = "partial" if result.per_source else "failed"
        social_cost, social_warnings = 0.0, []
        for c in self.deps.collectors:
            if isinstance(c, MonidCollector):
                social_cost += c.spent_usd
                social_warnings += [f"social {r.key}: {r.error}" for r in c.reports if r.error]
        stage = StageResult(
            stage="collect",
            status=status,
            counts={
                "fetched": len(result.items),
                "new": len(new_ids),
                "unique": len(unique_ids),
                "sources_ok": len(result.per_source),
                "sources_failed": len(result.errors),
            },
            cost_usd=round(social_cost, 4),
            warnings=[f"{k}: {v}" for k, v in list(result.errors.items())[:10]] + social_warnings[:10],
        )
        return stage, unique_ids

    def write_briefing(self, run: Run) -> tuple[StageResult, Briefing | None, dict[int, SourceLink]]:
        rows = self.s.execute(
            select(Item, RawItem, Source.name, Source.key)
            .join(RawItem, Item.raw_item_id == RawItem.id)
            .join(Source, RawItem.source_id == Source.id)
            .where(Item.run_id == run.id)
            .order_by(Item.relevance.desc())
            .limit(MAX_BRIEFING_ITEMS)
        ).all()
        if not rows:
            return StageResult(stage="briefing", status="skipped", warnings=["no relevant items"]), None, {}
        refs: dict[int, SourceLink] = {}
        payload: list[dict[str, Any]] = []
        for n, (item, raw, src_name, src_key) in enumerate(rows):
            publisher = publisher_name(src_key, src_name, raw.title)
            refs[n] = SourceLink(title=raw.title or publisher, url=raw.url or "", source=publisher)
            payload.append(
                {
                    "ref": n,
                    "relevance": item.relevance,
                    "market": item.market,
                    "section": item.section,
                    "type": item.item_type,
                    "source": publisher,
                    "title": raw.title,
                    "summary_ar": item.summary_ar,
                    "entities": [e["name"] for e in item.entities],
                }
            )
        trends, self._trend_tags = self._trend_payload(
            run, {item.id: n for n, (item, *_r) in enumerate(rows)}
        )
        since = self.deps.now() - timedelta(days=30)
        archive = self.s.scalars(
            select(BalaconahArchive.title).where(BalaconahArchive.published_at >= since).limit(200)
        ).all()
        user = (
            f"Date: {run.run_date.isoformat()} (Riyadh)\n\n"
            f"Balaconah's titles from the last 30 days:\n{json.dumps(list(archive), ensure_ascii=False)}\n\n"
            f"Today's trends from the Trend Analyst ({len(trends)}):\n"
            f"{json.dumps(trends, ensure_ascii=False)}\n\n"
            f"Today's triaged items ({len(payload)}):\n{json.dumps(payload, ensure_ascii=False)}"
        )
        try:
            briefing = self.deps.llm.parse(
                agent="editor_in_chief",
                system=eic_briefing_system(self.config),
                user=user,
                output_model=Briefing,
                session=self.s,
                run_id=run.id,
            )
        except LLMError as exc:
            return StageResult(stage="briefing", status="failed", warnings=[str(exc)]), None, refs
        briefing = self.apply_quality_gates(briefing, refs)
        return (
            StageResult(stage="briefing", status="ok", counts={"stories": len(briefing.top_stories)}),
            briefing,
            refs,
        )

    def _trend_payload(
        self, run: Run, ref_of_item: dict[int, int]
    ) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """Stories with a real trend label, strongest first, and the tag shown for each in Slack."""
        rows = self.s.execute(
            select(
                Story.id, Story.title_ar, TrendSignal.label, TrendSignal.rationale, TrendSignal.momentum_score
            )
            .join(TrendSignal, TrendSignal.story_id == Story.id)
            .where(Story.run_id == run.id, TrendSignal.label != "one_off")
            .order_by(TrendSignal.momentum_score.desc(), Story.id)
            .limit(15)
        ).all()
        items = self.s.execute(
            select(StoryItem.story_id, StoryItem.item_id).where(StoryItem.story_id.in_([r[0] for r in rows]))
        ).all()
        refs_by_story: dict[int, list[int]] = {}
        for sid, iid in items:
            if iid in ref_of_item:
                refs_by_story.setdefault(sid, []).append(ref_of_item[iid])
        payload: list[dict[str, Any]] = []
        tags: dict[int, str] = {}
        for n, (sid, title, label, rationale, score) in enumerate(rows):
            payload.append(
                {
                    "ref": n,
                    "title_ar": title,
                    "label": label,
                    "evidence_ar": rationale,
                    "momentum": score,
                    "item_refs": sorted(refs_by_story.get(sid, [])),
                }
            )
            tags[n] = f"{TREND_LABEL_AR[label]} · {rationale}"
        return payload, tags

    def apply_quality_gates(self, briefing: Briefing, refs: dict[int, SourceLink]) -> Briefing:
        """Every story must cite a real collected item; Saudi stories come first.

        There is no editorial cap on story counts (Razan, 2026-12-02); ``top_stories`` is only a
        safety limit so the message stays within Slack's 50-block limit.
        """
        saudi: list[BriefingStory] = []
        other: list[BriefingStory] = []
        for story in briefing.top_stories:
            story.item_refs = [r for r in story.item_refs if r in refs and refs[r].url]
            if not story.item_refs:
                log.warning("eic.dropped_unsourced_story", title=story.title_ar)
                continue
            (saudi if story.market == "ksa" else other).append(story)
        briefing.top_stories = (saudi + other)[: max(self.config.settings.thresholds.top_stories, 1)]
        return briefing

    def publish(self, run: Run, briefing: Briefing, refs: dict[int, SourceLink]) -> StageResult:
        s = self.config.settings.slack
        channel = s.test_channel if run.is_dry_run else s.briefing_channel
        sections = {
            str(k): str(v.get("ar", k)) for k, v in self.config.editorial_profile.get("sections", {}).items()
        }
        tags = self._trend_tags if self.config.settings.briefing.trend_tags else {}
        text, blocks, md = render_briefing(briefing, run.run_date, refs, sections, tags)
        row = self.s.scalar(select(BriefingRow).where(BriefingRow.run_id == run.id))
        if row is None:
            row = BriefingRow(run_id=run.id, headline_ar="", body_markdown="", blocks=[])
            self.s.add(row)
        row.headline_ar, row.body_markdown, row.blocks, row.slack_channel = text, md, blocks, channel
        self.s.flush()
        try:
            ts = self.deps.publisher.post(channel, text, blocks)
        except Exception as exc:  # noqa: BLE001 - keep the briefing row; report and fail the run
            reason = getattr(getattr(exc, "response", None), "get", lambda _k: None)("error") or str(exc)
            log.error("eic.publish_failed", channel=channel, reason=reason)
            return StageResult(
                stage="publish", status="failed", warnings=[f"Slack post to {channel} failed: {reason}"]
            )
        row.slack_ts = ts
        row.published_at = self.deps.now()
        self.s.flush()
        warnings: list[str] = []
        near = self.post_near_misses(run, channel, ts)
        if near < 0:
            warnings.append("near-miss thread reply failed")
        problem = self.social_problem()
        if problem is not None:
            warnings.append("social scan not working")
            try:
                self.deps.publisher.post(channel, problem, [render_note(problem)], thread_ts=ts)
            except Exception as exc:  # noqa: BLE001 - optional extra; never fails the run
                log.warning("eic.social_alert_failed", error=str(exc))
        return StageResult(
            stage="publish",
            status="ok",
            counts={"blocks": len(blocks), "near_misses": max(near, 0)},
            warnings=warnings,
        )

    def social_problem(self) -> str | None:
        """An Arabic note for the team when the social scan is off or every probe failed, else None.

        Posted under the briefing so a silent gap (Dec 2026: the key was missing for a week and the
        SCFPA new identity, announced only on X, never reached the briefing) is seen the same day.
        """
        opts = self.config.social
        if not opts.enabled or not opts.probes:
            return None
        scans = [c for c in self.deps.collectors if isinstance(c, MonidCollector)]
        lead = "⚠️ تنبيه: رصد السوشال (تيك توك، إنستغرام، إكس) "
        tail = " لذلك موجز اليوم مبني على المواقع الإخبارية فقط، وقد تفوته أخبار نُشرت في إكس أولًا."
        if not scans:
            return lead + "متوقف لأن مفتاح «Monid» غير موجود في إعدادات «Render» (MONID_API_KEY)." + tail
        reports = [r for c in scans for r in c.reports]
        errors = [r.error for r in reports if r.error]
        wallet = next((e for e in errors if "wallet" in e.lower()), None)
        if wallet is not None:  # Dec 2026: the free credit ran out and every X search was refused
            return (
                "⚠️ تنبيه: رصيد محفظة «Monid» خلص، فتوقفت بعض عمليات رصد إكس والسوشال أو كلها،"
                " وقد تفوت الموجز أخبار نُشرت في إكس أولًا. الحل: شحن المحفظة من موقع «Monid»."
            )
        x_keys = {p.key for p in opts.probes if p.platform == "x"}
        x_reports = [r for r in reports if r.key in x_keys]
        if x_reports and not any(r.status == "ok" for r in x_reports):
            reason = f" أول خطأ: {x_reports[0].error[:120]}" if x_reports[0].error else ""
            return "⚠️ تنبيه: رصد إكس فشل اليوم بالكامل." + tail + reason
        if any(r.status == "ok" for r in reports):
            return None
        reason = f" أول خطأ: {errors[0][:120]}" if errors else ""
        return lead + "فشل اليوم بالكامل." + tail + reason

    def post_near_misses(self, run: Run, channel: str, thread_ts: str | None) -> int:
        """Reply under the briefing with stories just below the cut. Returns count, or -1 on error."""
        t = self.config.settings.thresholds
        misses = reporter.near_misses(self.s, run.id, t.relevance_min, t.near_miss_band, t.near_miss_max)
        if not misses:
            return 0
        text, blocks = render_near_misses(misses, t.relevance_min)
        try:
            self.deps.publisher.post(channel, text, blocks, thread_ts=thread_ts)
        except Exception as exc:  # noqa: BLE001 - optional extra; never fails the run
            log.warning("eic.near_miss_post_failed", error=str(exc))
            return -1
        return len(misses)

    # ── main entry point ───────────────────────────────────────────────────
    def run(self, dry_run: bool = False) -> RunOutcome:
        run = self.open_run(dry_run)
        if run.status == "published":
            return RunOutcome(run.id, "published", [], run.cost_usd, None)
        stages: list[StageResult] = []

        def record(result: StageResult) -> StageResult:
            stages.append(result)
            self._log_stage(run, result)
            return result

        record(self.sync_archive())

        collect_result, raw_ids = self.collect(run)
        record(collect_result)

        run.status = "triaging"
        triage_result = reporter.triage(self.s, self.deps.llm, self.config, run.id, raw_ids)
        record(triage_result)

        run.status = "analysing"
        record(trend_analyst.analyse(self.s, self.deps.llm, self.config, run))

        run.status = "assembling"
        briefing_result, briefing, refs = self.write_briefing(run)
        record(briefing_result)

        ceiling = Decimal(str(self.config.settings.limits.run_cost_ceiling_usd))
        # Claude calls (agent_calls) plus the social scan's Monid spend.
        run.cost_usd = self._run_cost(run.id) + Decimal(str(collect_result.cost_usd))
        slack_ts: str | None = None
        ops = self.config.settings.slack.ops_channel
        if briefing is None:
            run.status = "failed"
            self.deps.publisher.alert(
                ops,
                f"Newsroom run {run.run_date} produced no briefing: {'; '.join(briefing_result.warnings)}",
            )
        else:
            publish_result = record(self.publish(run, briefing, refs))
            slack_ts = self.s.scalar(select(BriefingRow.slack_ts).where(BriefingRow.run_id == run.id))
            degraded = any(r.status in ("partial", "failed") for r in stages)
            if publish_result.status == "failed":
                run.status = "failed"
            else:
                run.status = "partial" if degraded else "published"
            if degraded and publish_result.status != "failed":
                self.deps.publisher.alert(
                    ops,
                    f"Newsroom run {run.run_date} published with "
                    f"warnings: {[r.stage for r in stages if r.status != 'ok']}",
                )
        if run.cost_usd > ceiling:
            self.deps.publisher.alert(ops, f"Run {run.run_date} cost ${run.cost_usd} (ceiling ${ceiling})")
        run.finished_at = self.deps.now()
        self.s.flush()
        log.info("eic.run_finished", run_id=str(run.id), status=run.status, cost=str(run.cost_usd))
        return RunOutcome(run.id, run.status, stages, run.cost_usd, slack_ts)
