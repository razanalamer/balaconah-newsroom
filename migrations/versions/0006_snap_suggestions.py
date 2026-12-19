"""Who suggested a Snapchat post by pasting its link in #balaconah-snapchat.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-19
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE snap_posts ADD COLUMN suggested_by text")


def downgrade() -> None:
    op.execute("ALTER TABLE snap_posts DROP COLUMN suggested_by")
