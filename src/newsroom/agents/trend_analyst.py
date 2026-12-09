"""Trend Analyst: cluster the run's items into stories, measure momentum, label trends.

Clustering (which items are the same development, and which earlier story it continues) is
the only LLM step. Counting, velocity and labels are deterministic code driven by
``config/scoring.yaml`` ``trend_rules``, and the rationale shown in the briefing is built from
those numbers, so a label can never claim more than the data says.
Re-running the stage for a run replaces that run's stories.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

import structlog
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from newsroom.config import Config
from newsroom.db.models import Item, RawItem, Run, Source, Story, StoryItem, TrendSignal
from newsroom.llm import LLMError, LLMProtocol
from newsroom.prompts import trend_analyst_system
from newsroom.schemas import ClusterBatch, StageResult, StoryCluster

log = structlog.get_logger()

HISTORY_DAYS = 14
AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
Label = Literal["emerging", "hot", "sustained", "fading", "one_off"]


# ── Arabic phrasing for the numbers ──────────────────────────────────────────
def _n(value: int) -> str:
    return str(value).translate(AR_DIGITS)


def sources_phrase(n: int) -> str:
    """Genitive form after «في»: مصدر واحد، مصدرين، ٣ مصادر، ١١ مصدرًا."""
    if n == 1:
        return "مصدر واحد"
    if n == 2:
        return "مصدرين"
    return f"{_n(n)} مصادر" if n <= 10 else f"{_n(n)} مصدرًا"


def days_phrase(n: int) -> str:
    if n <= 1:
        return "اليوم"
    if n == 2:
        return "خلال يومين"
    return f"خلال {_n(n)} أيام" if n <= 10 else f"خلال {_n(n)} يومًا"


# ── Measurement (pure) ───────────────────────────────────────────────────────
@dataclass(frozen=True)
class Metrics:
    today_items: int
    window_items: int  # today + history within the window
    window_sources: int
    window_days: int  # distinct run days with items, within the window
    days_of_last_5: int
    first_seen: date
    velocity: float | None  # today's items / mean daily items over the window; None without history


def label_for(m: Metrics, run_date: date, rules: dict[str, Any]) -> tuple[Label, int, str]:
    """Return (label, momentum_score 0-100, Arabic rationale) from the numbers alone."""
    hot, fading = rules.get("hot", {}), rules.get("fading", {})
    sustained, emerging = rules.get("sustained", {}), rules.get("emerging", {})
    spread = f"في {sources_phrase(m.window_sources)} {days_phrase(m.window_days)}"

    if m.window_sources >= hot.get("min_sources", 3) and (
        m.velocity is None or m.velocity >= hot.get("min_velocity", 3.0)
    ):
        return "hot", min(100, 70 + 5 * (m.window_sources - 3)), spread
    if m.velocity is not None and m.velocity < fading.get("max_velocity", 0.5):
        return "fading", 20, "يخفت مقارنة بالأيام الماضية"
    if m.days_of_last_5 >= sustained.get("min_days_of_last_5", 3):
        return (
            "sustained",
            min(85, 45 + 8 * m.days_of_last_5),
            f"حاضر في {_n(m.days_of_last_5)} من آخر ٥ أيام",
        )
    age_hours = (run_date - m.first_seen).days * 24
    if age_hours <= emerging.get("max_age_hours", 48) and m.window_items >= emerging.get("min_items", 2):
        when = "اليوم" if m.first_seen == run_date else "أمس" if age_hours <= 24 else "قبل يومين"
        return (
            "emerging",
            min(65, 35 + 10 * m.window_sources),
            f"ظهر لأول مرة {when} في {sources_phrase(m.window_sources)}",
        )
    return "one_off", 10, spread


# ── Clustering (LLM) ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RecentStory:
    id: int
    title_ar: str
    run_date: date


def _recent_stories(session: Session, run: Run) -> list[RecentStory]:
    since = run.run_date - timedelta(days=HISTORY_DAYS)
    rows = session.execute(
        select(Story.id, Story.title_ar, Run.run_date)
        .join(Run, Story.run_id == Run.id)
        .where(Run.run_date >= since, Run.run_date < run.run_date, Run.is_dry_run.is_(False))
        .order_by(Run.run_date.desc(), Story.id)
        .limit(150)
    )
    return [RecentStory(i, t, d) for i, t, d in rows]


def _valid_clusters(
    batch: ClusterBatch, n_items: int, n_recent: int, sections: set[str]
) -> list[StoryCluster]:
    """Drop unknown refs, give every item to at most one story, add singletons for the rest."""
    seen: set[int] = set()
    out: list[StoryCluster] = []
    for c in batch.stories:
        refs = [r for r in dict.fromkeys(c.item_refs) if 0 <= r < n_items and r not in seen]
        if not refs:
            continue
        seen.update(refs)
        parent = c.parent_ref if c.parent_ref is not None and 0 <= c.parent_ref < n_recent else None
        section = c.section if c.section in sections else "news"
        out.append(c.model_copy(update={"item_refs": refs, "parent_ref": parent, "section": section}))
    return out + [
        StoryCluster(
            item_refs=[r],
            parent_ref=None,
            title_ar="",
            synopsis_ar="",
            markets=[],
            section="news",
            area="other",
        )
        for r in range(n_items)
        if r not in seen
    ]


def _insert_story(session: Session, run_id: uuid.UUID, c: StoryCluster, parent_id: int | None) -> int:
    sid = session.execute(
        text(
            "INSERT INTO stories (run_id, parent_story_id, title_ar, synopsis_ar, markets, section) "
            "VALUES (:run, :parent, :title, :syn, CAST(:markets AS market[]), :section) RETURNING id"
        ),
        {
            "run": run_id,
            "parent": parent_id,
            "title": c.title_ar,
            "syn": c.synopsis_ar,
            "markets": list(dict.fromkeys(c.markets)),
            "section": c.section,
        },
    ).scalar_one()
    return int(sid)


# ── Stage ────────────────────────────────────────────────────────────────────
def analyse(session: Session, llm: LLMProtocol, config: Config, run: Run) -> StageResult:
    session.execute(delete(Story).where(Story.run_id == run.id))
    rows = session.execute(
        select(Item, RawItem.title, RawItem.source_id, Source.name)
        .join(RawItem, Item.raw_item_id == RawItem.id)
        .join(Source, RawItem.source_id == Source.id)
        .where(Item.run_id == run.id)
        .order_by(Item.relevance.desc(), Item.id)
    ).all()
    if not rows:
        return StageResult(stage="trend_analyst", status="skipped", warnings=["no items to cluster"])

    recent = _recent_stories(session, run)
    payload = [
        {
            "ref": n,
            "title": title,
            "summary_ar": item.summary_ar,
            "source": src_name,
            "market": item.market,
            "type": item.item_type,
            "entities": [e["name"] for e in item.entities],
        }
        for n, (item, title, _sid, src_name) in enumerate(rows)
    ]
    recent_payload = [
        {"ref": n, "title_ar": s.title_ar, "date": s.run_date.isoformat()} for n, s in enumerate(recent)
    ]
    user = (
        f"recent_stories (last {HISTORY_DAYS} days):\n{json.dumps(recent_payload, ensure_ascii=False)}\n\n"
        f"Today's items ({len(payload)}):\n{json.dumps(payload, ensure_ascii=False)}"
    )
    warnings: list[str] = []
    try:
        batch = llm.parse(
            agent="trend_analyst",
            system=trend_analyst_system(config),
            user=user,
            output_model=ClusterBatch,
            session=session,
            run_id=run.id,
        )
    except LLMError as exc:
        warnings.append(f"clustering failed, one story per item: {exc}")
        batch = ClusterBatch(stories=[])
    clusters = _valid_clusters(batch, len(rows), len(recent), set(config.section_keys))

    story_ids: list[int] = []
    for c in clusters:
        first_item = rows[c.item_refs[0]][0]
        if not c.title_ar:  # singleton fallback
            c = c.model_copy(
                update={
                    "title_ar": first_item.summary_ar.split(".")[0][:200],
                    "synopsis_ar": first_item.summary_ar,
                    "markets": [first_item.market],
                    "section": first_item.section,
                }
            )
        parent = recent[c.parent_ref].id if c.parent_ref is not None else None
        sid = _insert_story(session, run.id, c, parent)
        for r in c.item_refs:
            session.add(StoryItem(story_id=sid, item_id=rows[r][0].id))
        story_ids.append(sid)
    session.flush()

    labels = measure_and_label(session, config, run, story_ids)
    counts = {"stories": len(story_ids), "items": len(rows)}
    for lab in ("hot", "emerging", "sustained", "fading"):
        counts[lab] = sum(1 for v in labels.values() if v == lab)
    status: Literal["ok", "partial"] = "partial" if warnings else "ok"
    return StageResult(stage="trend_analyst", status=status, counts=counts, warnings=warnings)


def measure_and_label(session: Session, config: Config, run: Run, story_ids: list[int]) -> dict[int, str]:
    """Compute metrics per story (following its parent chain) and write ``trend_signals``."""
    rules = config.scoring.get("trend_rules", {})
    window = int(rules.get("window_days", 7))
    since = run.run_date - timedelta(days=HISTORY_DAYS + window)

    # every story in the history window: id -> (parent, run_date); items per story with source
    hist = session.execute(
        select(Story.id, Story.parent_story_id, Run.run_date)
        .join(Run, Story.run_id == Run.id)
        .where(Run.run_date >= since, Run.is_dry_run.is_(False) | (Run.id == run.id))
    ).all()
    parent_of = {sid: p for sid, p, _ in hist}
    date_of = {sid: d for sid, _, d in hist}
    item_rows = session.execute(
        select(StoryItem.story_id, RawItem.source_id)
        .join(Item, StoryItem.item_id == Item.id)
        .join(RawItem, Item.raw_item_id == RawItem.id)
        .where(StoryItem.story_id.in_(list(date_of)))
    ).all()
    items_of: dict[int, list[int]] = defaultdict(list)
    for sid, src in item_rows:
        items_of[sid].append(src)
    run_days = sorted({d for d in date_of.values() if d <= run.run_date}, reverse=True)[:5]

    labels: dict[int, str] = {}
    for sid in story_ids:
        chain = [sid]
        while (p := parent_of.get(chain[-1])) is not None and p not in chain and p in date_of:
            chain.append(p)
        in_window = [s for s in chain if (run.run_date - date_of[s]).days < window]
        today = items_of[sid]
        history = [src for s in in_window if s != sid for src in items_of[s]]
        days = {date_of[s] for s in in_window if items_of[s]}
        velocity = None
        if history:
            velocity = len(today) / (len(history) / window)
        m = Metrics(
            today_items=len(today),
            window_items=len(today) + len(history),
            window_sources=len(set(today) | set(history)),
            window_days=len(days),
            days_of_last_5=len(days & set(run_days)),
            first_seen=min(date_of[s] for s in chain),
            velocity=velocity,
        )
        label, score, rationale = label_for(m, run.run_date, rules)
        session.add(
            TrendSignal(
                story_id=sid,
                label=label,
                item_count=m.window_items,
                source_count=m.window_sources,
                velocity=Decimal(str(round(velocity, 3))) if velocity is not None else None,
                momentum_score=score,
                rationale=rationale,
            )
        )
        labels[sid] = label
    session.flush()
    return labels
