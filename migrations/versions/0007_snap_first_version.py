"""Keep a Snapchat post's first version so the team can ask for it back («رجع لي أول نسخة»).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-22
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

COLUMNS = {"first_headline": "text", "first_caption": "text", "first_photo": "bytea", "first_logo": "bytea"}


def upgrade() -> None:
    for name, kind in COLUMNS.items():
        op.execute(f"ALTER TABLE snap_posts ADD COLUMN {name} {kind}")


def downgrade() -> None:
    for name in COLUMNS:
        op.execute(f"ALTER TABLE snap_posts DROP COLUMN {name}")
