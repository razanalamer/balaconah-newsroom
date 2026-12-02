"""Keep the Reporter's score and reason on every triaged raw item (kept or not).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE raw_items ADD COLUMN triage_relevance smallint, ADD COLUMN triage_reason text")


def downgrade() -> None:
    op.execute("ALTER TABLE raw_items DROP COLUMN triage_relevance, DROP COLUMN triage_reason")
