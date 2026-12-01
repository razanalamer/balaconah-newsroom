"""Baseline schema (frozen copy of db/schema.sql at Phase 1).

Revision ID: 0001
Revises:
Create Date: 2026-12-01
"""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parents[1] / "sql" / "0001_baseline.sql"

TABLES = [
    "feedback",
    "agent_calls",
    "balaconah_archive",
    "briefings",
    "recommendations",
    "evaluations",
    "trend_signals",
    "story_items",
    "stories",
    "items",
    "raw_items",
    "sources",
    "runs",
]
TYPES = ["urgency", "verification", "trend_label", "market", "source_kind", "run_status"]


def upgrade() -> None:
    op.execute(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    for t in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    for t in TYPES:
        op.execute(f"DROP TYPE IF EXISTS {t}")
