"""Pydantic models shared by agents.

These are the structured-output contracts sent to Claude (via ``messages.parse``) and the
typed hand-offs between stages. Keep them small and flat: every field costs output tokens.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Market = Literal["ksa", "gcc", "mena", "global"]
ItemType = Literal[
    "announcement",
    "campaign",
    "appointment",
    "identity",
    "report",
    "opinion",
    "social_conversation",
    "event",
    "regulation",
    "deal",
    "other",
]
EntityType = Literal["brand", "agency", "person", "org", "event", "platform"]


# ── Collector output (not an LLM schema) ────────────────────────────────────
class RawItemIn(BaseModel):
    source_key: str
    external_id: str | None = None
    url: str | None = None
    title: str | None = None
    body: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    language: str | None = None
    engagement: dict[str, int] | None = None


# ── Reporter ────────────────────────────────────────────────────────────────
class Entity(BaseModel):
    name: str
    type: EntityType


class TriageResult(BaseModel):
    ref: int = Field(description="The item's ref number exactly as given in the input.")
    relevance: int = Field(description="0-100 relevance to Balaconah's beat.")
    reason: str = Field(description="Why this score, in at most 15 Arabic words.")
    market: Market
    section: str = Field(description="One of the section keys from the editorial profile.")
    item_type: ItemType
    summary_ar: str = Field(description="Two-sentence Arabic summary that restates the source only.")
    summary_en: str | None = Field(
        default=None, description="Two-sentence English summary, only if the source is English."
    )
    entities: list[Entity]
    keywords: list[str]


class TriageBatch(BaseModel):
    results: list[TriageResult]


# ── Editor-in-Chief (Phase 1 minimal briefing) ──────────────────────────────
class BriefingStory(BaseModel):
    item_refs: list[int] = Field(description="Refs of the items this story is based on.")
    title_ar: str
    why_it_matters_ar: str = Field(description="One sentence on why Balaconah's readers care.")
    market: Market
    suggested_format: str = Field(description="One Balaconah format key from the profile.")


class Briefing(BaseModel):
    headline_ar: str
    at_a_glance_ar: list[str] = Field(description="Exactly three short lines summarising the day.")
    top_stories: list[BriefingStory]
    watch_list_ar: list[str] = Field(description="Developments to keep an eye on; may be empty.")


# ── Stage result returned to the orchestrator ───────────────────────────────
class StageResult(BaseModel):
    stage: str
    status: Literal["ok", "partial", "failed", "skipped"]
    counts: dict[str, int] = Field(default_factory=dict)
    cost_usd: float = 0.0
    warnings: list[str] = Field(default_factory=list)
