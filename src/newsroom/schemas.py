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


# ── Trend Analyst ───────────────────────────────────────────────────────────
TrendArea = Literal["creative", "platforms", "industry", "other"]


class StoryCluster(BaseModel):
    item_refs: list[int] = Field(description="Refs of today's items about this one development.")
    parent_ref: int | None = Field(
        description="Ref of the earlier story this continues (from recent_stories), or null."
    )
    title_ar: str = Field(description="Short Arabic title naming the brand/agency/person in «».")
    synopsis_ar: str = Field(description="One Arabic sentence on what the story is.")
    markets: list[Market]
    section: str = Field(description="One section key from the editorial profile.")
    area: TrendArea = Field(
        description="creative = campaigns/ads/identities/pop culture marketing; platforms = "
        "platforms and public conversation; industry = agencies, appointments, deals, regulation."
    )


class ClusterBatch(BaseModel):
    stories: list[StoryCluster]


# ── Editor-in-Chief: daily briefing (template approved by Razan, 2026-12-02) ──
class BriefingStory(BaseModel):
    item_refs: list[int] = Field(description="Refs of the items this story is based on.")
    title_ar: str = Field(description="Headline that names the company/brand/agency/person in «».")
    summary_ar: str = Field(description="Two sentences: what happened, who, and when.")
    why_it_matters_ar: str = Field(description="One sentence on why Balaconah's readers care.")
    market: Market
    suggested_section: str = Field(description="One Balaconah section key from the profile.")


class Trends(BaseModel):
    """«تستحق انتباهكم»: three different areas. Leave a field null when the day has nothing real."""

    creative_ar: str | None = Field(description="Creative and campaigns: what stands out or repeats.")
    creative_trend: int | None = Field(
        default=None, description="Ref of the trend (from today's trends) behind it."
    )
    creative_examples: list[str] = Field(description="Brand names that illustrate it, in «».")
    platforms_ar: str | None = Field(description="Platforms and conversations: what people discuss.")
    platforms_trend: int | None = Field(
        default=None, description="Ref of the trend (from today's trends) behind it."
    )
    industry_ar: str | None = Field(description="Industry and agencies: moves, wins, appointments, deals.")
    industry_trend: int | None = Field(
        default=None, description="Ref of the trend (from today's trends) behind it."
    )
    idea_ar: str | None = Field(description="One coverage angle for Balaconah, in one line.")


class Briefing(BaseModel):
    greeting_ar: str = Field(
        description="Opener starting «صبحكم الله بالخير، أحوال الطقس اليوم في بلكونة تشير إلى» "
        "then a playful weather image of the day and a 2-3 sentence summary of the highlights."
    )
    top_stories: list[BriefingStory]
    trends: Trends
    watch_list_ar: list[str] = Field(
        description="Trends just starting, or important upcoming events with their date if known. "
        "Never rumours or unverified information. May be empty."
    )


# ── Stage result returned to the orchestrator ───────────────────────────────
class StageResult(BaseModel):
    stage: str
    status: Literal["ok", "partial", "failed", "skipped"]
    counts: dict[str, int] = Field(default_factory=dict)
    cost_usd: float = 0.0
    warnings: list[str] = Field(default_factory=list)
