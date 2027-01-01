"""SQLAlchemy ORM models mirroring db/schema.sql.

The schema itself is created by Alembic (migrations/); these models never call create_all in
production. Postgres enum types are declared with ``create_type=False`` for that reason.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TIMESTAMP


class Base(DeclarativeBase):
    pass


TZ = TIMESTAMP(timezone=True)

RunStatus = ENUM(
    "planning",
    "collecting",
    "triaging",
    "analysing",
    "evaluating",
    "recommending",
    "assembling",
    "published",
    "partial",
    "failed",
    name="run_status",
    create_type=False,
)
SourceKind = ENUM(
    "rss",
    "news_api",
    "x",
    "extend",
    "web_page",
    "balaconah_site",
    "manual",
    "social",
    name="source_kind",
    create_type=False,
)
MarketEnum = ENUM("ksa", "gcc", "mena", "global", name="market", create_type=False)
TrendLabelEnum = ENUM(
    "emerging", "hot", "sustained", "fading", "one_off", name="trend_label", create_type=False
)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(RunStatus, default="planning")
    window_start: Mapped[datetime] = mapped_column(TZ)
    window_end: Mapped[datetime] = mapped_column(TZ)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    stage_log: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal(0))
    is_dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TZ)


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(SourceKind)
    market: Mapped[str] = mapped_column(MarketEnum)
    language: Mapped[str] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    credibility: Mapped[int] = mapped_column(SmallInteger, default=3)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_success_at: Mapped[datetime | None] = mapped_column(TZ)
    last_error: Mapped[str | None] = mapped_column(Text)


class RawItem(Base):
    __tablename__ = "raw_items"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    external_id: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(TZ)
    engagement: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    language: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    triage_relevance: Mapped[int | None] = mapped_column(SmallInteger)
    triage_reason: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    raw_item_id: Mapped[int] = mapped_column(ForeignKey("raw_items.id"), unique=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    relevance: Mapped[int] = mapped_column(SmallInteger)
    market: Mapped[str] = mapped_column(MarketEnum)
    section: Mapped[str] = mapped_column(Text)
    item_type: Mapped[str] = mapped_column(Text)
    summary_ar: Mapped[str] = mapped_column(Text)
    summary_en: Mapped[str | None] = mapped_column(Text)
    entities: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    keywords: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class Story(Base):
    """A cluster of items about one development. Insert through ``agents.trend_analyst``
    (``markets`` is a Postgres enum array and is written with an explicit cast)."""

    __tablename__ = "stories"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    parent_story_id: Mapped[int | None] = mapped_column(ForeignKey("stories.id"))
    title_ar: Mapped[str] = mapped_column(Text)
    title_en: Mapped[str | None] = mapped_column(Text)
    synopsis_ar: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class StoryItem(Base):
    __tablename__ = "story_items"
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id"), primary_key=True)


class TrendSignal(Base):
    __tablename__ = "trend_signals"
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), primary_key=True)
    label: Mapped[str] = mapped_column(TrendLabelEnum)
    item_count: Mapped[int] = mapped_column(Integer)
    source_count: Mapped[int] = mapped_column(Integer)
    social_volume: Mapped[int] = mapped_column(Integer, default=0)
    engagement_sum: Mapped[int] = mapped_column(BigInteger, default=0)
    velocity: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    momentum_score: Mapped[int] = mapped_column(SmallInteger)
    rationale: Mapped[str] = mapped_column(Text)


class Briefing(Base):
    __tablename__ = "briefings"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), unique=True)
    headline_ar: Mapped[str] = mapped_column(Text)
    body_markdown: Mapped[str] = mapped_column(Text)
    blocks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(TZ)


class BalaconahArchive(Base):
    __tablename__ = "balaconah_archive"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    url: Mapped[str] = mapped_column(Text, unique=True)
    title: Mapped[str] = mapped_column(Text)
    section: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(TZ)
    excerpt: Mapped[str | None] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(Text, default="website")


class AgentCall(Base):
    __tablename__ = "agent_calls"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))
    agent: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer)
    web_searches: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 5))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class SnapPostRow(Base):
    """One Snapchat news post sent to Slack, kept so an editor can press «تعديل» and re-render it.

    Photo and logo bytes are kept only a few days (``newsroom snap prune``); the text stays.
    """

    __tablename__ = "snap_posts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    send_date: Mapped[date] = mapped_column(Date)  # Riyadh date of the send
    slot: Mapped[str] = mapped_column(Text)  # "06:00" or "18:00" (Riyadh), from config/snapchat.yaml
    position: Mapped[int] = mapped_column(SmallInteger)  # 1-based order within the send
    total: Mapped[int] = mapped_column(SmallInteger)
    headline: Mapped[str] = mapped_column(Text)
    caption: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(Text, default="")
    source_urls: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    template: Mapped[str] = mapped_column(Text)
    photo: Mapped[bytes | None] = mapped_column(LargeBinary)
    company_logo: Mapped[bytes | None] = mapped_column(LargeBinary)
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
    slack_file_id: Mapped[str | None] = mapped_column(Text)
    edited_by: Mapped[str | None] = mapped_column(Text)  # Slack user ID of the last editor
    # The team's call (Razan, 19 Dec 2026): 'published' or 'rejected'; the story finder learns from it.
    decision: Mapped[str | None] = mapped_column(Text)
    decision_reason: Mapped[str | None] = mapped_column(Text)  # off_scope | old | design | other
    decision_note: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(Text)  # Slack user ID
    decided_at: Mapped[datetime | None] = mapped_column(TZ)
    # Slack user ID of a team member who suggested the story by pasting its link (slot 'suggest').
    suggested_by: Mapped[str | None] = mapped_column(Text)
    # the post as first sent, saved before its first edit («رجع لي أول نسخة», 0007)
    first_headline: Mapped[str | None] = mapped_column(Text)
    first_caption: Mapped[str | None] = mapped_column(Text)
    first_photo: Mapped[bytes | None] = mapped_column(LargeBinary)
    first_logo: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())


class SnapStoryWeek(Base):
    """One week of brand stories: its ideas message and who picked (ADR A53)."""

    __tablename__ = "snap_story_weeks"
    week: Mapped[date] = mapped_column(Date, primary_key=True)  # the Sunday, Riyadh
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
    refreshes: Mapped[int] = mapped_column(SmallInteger, default=0)
    picked_by: Mapped[str | None] = mapped_column(Text)
    picked_at: Mapped[datetime | None] = mapped_column(TZ)
    reminded_at: Mapped[datetime | None] = mapped_column(TZ)
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    tried_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class SnapStory(Base):
    """A brand story, from an idea in Slack to the designed Snaps (ADR A53)."""

    __tablename__ = "snap_stories"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    line: Mapped[str] = mapped_column(Text, default="how")  # how | number | turn | logo | journey (A67)
    brand: Mapped[str] = mapped_column(Text)
    brand_en: Mapped[str] = mapped_column(Text, default="")
    region: Mapped[str] = mapped_column(Text)  # local | international
    hook: Mapped[str] = mapped_column(Text)
    # idea | dropped | picked | text_sent | approved | designed
    status: Mapped[str] = mapped_column(Text, default="idea")
    week: Mapped[date | None] = mapped_column(ForeignKey("snap_story_weeks.week"))
    offer_position: Mapped[int | None] = mapped_column(SmallInteger)
    times_offered: Mapped[int] = mapped_column(SmallInteger, default=0)
    publish_date: Mapped[date | None] = mapped_column(Date)
    source_urls: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    to_confirm: Mapped[str] = mapped_column(Text, default="")
    slack_channel: Mapped[str | None] = mapped_column(Text)
    text_ts: Mapped[str | None] = mapped_column(Text)
    design_ts: Mapped[str | None] = mapped_column(Text)
    overview_file_id: Mapped[str | None] = mapped_column(Text)
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(TZ)
    decision: Mapped[str | None] = mapped_column(Text)  # published | rejected
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(TZ)
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)  # of the current step
    tried_at: Mapped[datetime | None] = mapped_column(TZ)
    failure: Mapped[str] = mapped_column(Text, default="")  # why the current step cannot be done
    icons: Mapped[int] = mapped_column(SmallInteger, default=0)  # number: times the mark is drawn, 0 = once
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())
    snaps: Mapped[list[SnapStorySnap]] = relationship(
        order_by="SnapStorySnap.position", cascade="all, delete-orphan"
    )
    logos: Mapped[list[SnapStoryLogo]] = relationship(
        order_by="SnapStoryLogo.position", cascade="all, delete-orphan"
    )


class SnapStoryLogo(Base):
    """A logo on a one-Snap story: the brand's mark of «أرقام بلكونة», or one year of «رحلة شعار» (A67)."""

    __tablename__ = "snap_story_logos"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("snap_stories.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(SmallInteger)
    year: Mapped[str] = mapped_column(Text, default="")
    image: Mapped[bytes] = mapped_column(LargeBinary)
    source_url: Mapped[str | None] = mapped_column(Text)


class SnapStorySnap(Base):
    """One Snap of a brand story: its words, and its picture cropped to the full screen."""

    __tablename__ = "snap_story_snaps"
    story_id: Mapped[int] = mapped_column(ForeignKey("snap_stories.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    paragraphs: Mapped[list[str]] = mapped_column(ARRAY(Text))  # *…* marks the orange words
    text_at: Mapped[str] = mapped_column(Text, default="bottom")  # top | bottom
    source_urls: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    picture: Mapped[str] = mapped_column(Text, default="")
    searches: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    photo: Mapped[bytes | None] = mapped_column(LargeBinary)
    photo_url: Mapped[str | None] = mapped_column(Text)
    photo_credit: Mapped[str] = mapped_column(Text, default="")
    needs_picture: Mapped[bool] = mapped_column(Boolean, default=False)
