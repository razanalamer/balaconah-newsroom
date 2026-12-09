"""Add the 'social' source kind (TikTok, Instagram, X posts from the Monid social scan).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE source_kind ADD VALUE IF NOT EXISTS 'social'")


def downgrade() -> None:
    # Postgres cannot drop an enum value; existing 'social' rows keep it.
    pass
