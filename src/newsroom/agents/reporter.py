"""Reporter: store collected items, deduplicate, and triage them into ``items``.

Collection itself is code (collectors/); this module owns persistence, dedupe and the LLM
triage step. Re-running triage for a run replaces that run's ``items``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import structlog
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from newsroom.collectors import monid
from newsroom.config import Config, SourceDef
from newsroom.db.models import Item, RawItem, Source
from newsroom.llm import LLMError, LLMProtocol
from newsroom.prompts import reporter_system
from newsroom.schemas import RawItemIn, StageResult, TriageBatch, TriageResult

log = structlog.get_logger()

TRIAGE_CHUNK = 25
BODY_CHARS = 1200


def sync_sources(session: Session, sources: Sequence[SourceDef]) -> dict[str, int]:
    """Upsert config sources into ``sources``; return key -> id."""
    for s in sources:
        stmt = insert(Source).values(
            key=s.key,
            name=s.name,
            kind=s.kind,
            market=s.market,
            language=s.language,
            credibility=s.credibility,
            config={"url": s.url, **s.config},
        )
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=[Source.key],
                set_={
                    "name": stmt.excluded.name,
                    "kind": stmt.excluded.kind,
                    "market": stmt.excluded.market,
                    "language": stmt.excluded.language,
                    "credibility": stmt.excluded.credibility,
                    "config": stmt.excluded.config,
                },
            )
        )
    session.flush()
    return {k: i for k, i in session.execute(select(Source.key, Source.id))}


def ensure_source(session: Session, key: str, name: str, language: str | None, kind: str = "rss") -> int:
    """Dynamic sources (e.g. one Google News query) are registered on first sight."""
    stmt = (
        insert(Source)
        .values(
            key=key,
            name=name,
            kind=kind,
            market="ksa" if kind == "social" else "global",
            language=language or "mixed",
            credibility=3,
            config={},
        )
        .on_conflict_do_nothing(index_elements=[Source.key])
    )
    session.execute(stmt)
    return int(session.execute(select(Source.id).where(Source.key == key)).scalar_one())


def store_raw_items(
    session: Session, run_id: uuid.UUID, items: Sequence[RawItemIn], source_ids: dict[str, int]
) -> list[int]:
    """Insert raw items; skip ones already stored for the same source. Returns new ids."""
    new_ids: list[int] = []
    for it in items:
        sid = source_ids.get(it.source_key)
        if sid is None:
            social = monid.source_name(it.source_key)
            sid = ensure_source(
                session,
                it.source_key,
                social or it.source_key,
                it.language,
                kind="social" if social else "rss",
            )
            source_ids[it.source_key] = sid
        stmt = (
            insert(RawItem)
            .values(
                source_id=sid,
                run_id=run_id,
                external_id=it.external_id,
                url=it.url,
                title=it.title,
                body=it.body,
                author=it.author,
                published_at=it.published_at,
                language=it.language,
                engagement=it.engagement,
            )
            .on_conflict_do_nothing(index_elements=[RawItem.source_id, RawItem.external_id])
            .returning(RawItem.id)
        )
        rid = session.execute(stmt).scalar_one_or_none()
        if rid is not None:
            new_ids.append(int(rid))
    session.flush()
    return new_ids


def dedupe(session: Session, raw_ids: Sequence[int], similarity: float, window_hours: int) -> list[int]:
    """Drop raw items whose URL or near-identical title was already seen.

    A raw item is a duplicate if an *earlier* raw item (lower id) has the same URL hash, or a
    title with trigram similarity >= ``similarity`` fetched within ``window_hours``.
    """
    if not raw_ids:
        return []
    rows = session.execute(
        text(
            """
            SELECT r.id FROM raw_items r
            WHERE r.id = ANY(:ids)
              AND NOT EXISTS (
                SELECT 1 FROM raw_items o
                WHERE o.id < r.id AND r.url IS NOT NULL AND o.url_hash = r.url_hash)
              AND NOT EXISTS (
                SELECT 1 FROM raw_items o
                WHERE o.id < r.id AND r.title IS NOT NULL AND similarity(o.title, r.title) >= :s
                  AND o.fetched_at > now() - make_interval(hours => :w))
            ORDER BY r.id
            """
        ),
        {"ids": list(raw_ids), "w": window_hours, "s": similarity},
    )
    return [int(r[0]) for r in rows]


@dataclass(frozen=True)
class SourceInfo:
    name: str
    credibility: int
    market: str


def _item_payload(ref: int, r: RawItem, src: SourceInfo | None) -> dict[str, object]:
    return {
        "ref": ref,
        "source": src.name if src else "",
        "source_trust": src.credibility if src else 3,
        "source_market": src.market if src else "global",
        "published_at": r.published_at.isoformat() if r.published_at else None,
        "title": r.title,
        "text": (r.body or "")[:BODY_CHARS],
        "url": r.url,
        **({"engagement": r.engagement} if r.engagement else {}),
    }


def _valid(result: TriageResult, sections: set[str]) -> TriageResult:
    if result.section not in sections:
        result.section = "news"
    result.relevance = max(0, min(100, result.relevance))
    return result


def triage(
    session: Session,
    llm: LLMProtocol,
    config: Config,
    run_id: uuid.UUID,
    raw_ids: Sequence[int],
    run_notes: str = "",
) -> StageResult:
    """Classify raw items with Claude and promote relevant ones to ``items``."""
    session.execute(delete(Item).where(Item.run_id == run_id))
    sections = set(config.section_keys)
    threshold = config.settings.thresholds.relevance_min
    system = reporter_system(config)
    sources = {
        i: SourceInfo(n, c, m)
        for i, n, c, m in session.execute(select(Source.id, Source.name, Source.credibility, Source.market))
    }

    raws = list(session.scalars(select(RawItem).where(RawItem.id.in_(raw_ids)).order_by(RawItem.id)))
    promoted = 0
    failed_chunks = 0
    warnings: list[str] = []
    for start in range(0, len(raws), TRIAGE_CHUNK):
        chunk = raws[start : start + TRIAGE_CHUNK]
        payload = [_item_payload(n, r, sources.get(r.source_id)) for n, r in enumerate(chunk)]
        user = (
            (f"Run notes from the Editor-in-Chief:\n{run_notes}\n\n" if run_notes else "")
            + f"Triage these {len(chunk)} items. Return one result per ref.\n\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        try:
            batch = llm.parse(
                agent="reporter_triage",
                system=system,
                user=user,
                output_model=TriageBatch,
                session=session,
                run_id=run_id,
            )
        except LLMError as exc:
            failed_chunks += 1
            warnings.append(f"triage chunk {start // TRIAGE_CHUNK} failed: {exc}")
            log.warning("reporter.chunk_failed", error=str(exc))
            continue
        by_ref = {r.ref: r for r in batch.results}
        missing = [n for n in range(len(chunk)) if n not in by_ref]
        if missing:
            warnings.append(f"triage chunk {start // TRIAGE_CHUNK}: {len(missing)} items missing")
        for n, raw in enumerate(chunk):
            res = by_ref.get(n)
            if res is None:
                continue
            res = _valid(res, sections)
            raw.triage_relevance, raw.triage_reason = res.relevance, res.reason
            if res.relevance < threshold:
                continue
            session.add(
                Item(
                    raw_item_id=raw.id,
                    run_id=run_id,
                    relevance=res.relevance,
                    market=res.market,
                    section=res.section,
                    item_type=res.item_type,
                    summary_ar=res.summary_ar,
                    summary_en=res.summary_en,
                    entities=[e.model_dump() for e in res.entities],
                    keywords=res.keywords,
                )
            )
            promoted += 1
    session.flush()
    chunks = (len(raws) + TRIAGE_CHUNK - 1) // TRIAGE_CHUNK
    status: Literal["ok", "partial", "failed"] = "ok"
    if failed_chunks:
        status = "failed" if failed_chunks == chunks else "partial"
    return StageResult(
        stage="reporter.triage",
        status=status,
        counts={"triaged": len(raws), "promoted": promoted, "failed_chunks": failed_chunks},
        warnings=warnings,
    )


@dataclass(frozen=True)
class NearMiss:
    title: str
    url: str | None
    relevance: int
    reason: str


def near_misses(session: Session, run_id: uuid.UUID, threshold: int, band: int, limit: int) -> list[NearMiss]:
    """Stories triaged just below the relevance threshold in this run, best first."""
    rows = session.execute(
        select(RawItem.title, RawItem.url, RawItem.triage_relevance, RawItem.triage_reason)
        .where(
            RawItem.run_id == run_id,
            RawItem.triage_relevance >= threshold - band,
            RawItem.triage_relevance < threshold,
        )
        .order_by(RawItem.triage_relevance.desc(), RawItem.id)
        .limit(limit)
    )
    return [NearMiss(t or "", u, int(rel or 0), why or "") for t, u, rel, why in rows]
