"""The team's decision on each Snapchat post (published or not), so the story finder can learn from it.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-19
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE snap_posts
          ADD COLUMN decision        text CHECK (decision IN ('published', 'rejected')),
          ADD COLUMN decision_reason text,
          ADD COLUMN decision_note   text,
          ADD COLUMN decided_by      text,
          ADD COLUMN decided_at      timestamptz
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE snap_posts
          DROP COLUMN decision, DROP COLUMN decision_reason, DROP COLUMN decision_note,
          DROP COLUMN decided_by, DROP COLUMN decided_at
        """
    )
