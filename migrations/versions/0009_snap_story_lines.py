"""Five lines of brand stories, two of them a single Snap with the brand's logos (ADR A67).

Revision ID: 0009
Revises: 0008
Create Date: 2027-01-01
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE snap_stories DROP CONSTRAINT snap_stories_line_check")
    op.execute(
        "ALTER TABLE snap_stories ADD CONSTRAINT snap_stories_line_check "
        "CHECK (line IN ('how', 'number', 'turn', 'logo', 'journey'))"
    )
    op.execute("ALTER TABLE snap_stories ADD COLUMN failure text NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE snap_stories ADD COLUMN icons smallint NOT NULL DEFAULT 0")
    op.execute(
        """
        CREATE TABLE snap_story_logos (
          id          bigserial PRIMARY KEY,
          story_id    bigint NOT NULL REFERENCES snap_stories(id) ON DELETE CASCADE,
          position    smallint NOT NULL,
          year        text NOT NULL DEFAULT '',
          image       bytea NOT NULL,
          source_url  text
        )
        """
    )
    op.execute("CREATE INDEX snap_story_logos_story ON snap_story_logos (story_id)")


def downgrade() -> None:
    op.execute("DROP TABLE snap_story_logos")
    op.execute("ALTER TABLE snap_stories DROP COLUMN icons")
    op.execute("ALTER TABLE snap_stories DROP COLUMN failure")
    op.execute("DELETE FROM snap_stories WHERE line NOT IN ('how', 'tale')")
    op.execute("ALTER TABLE snap_stories DROP CONSTRAINT snap_stories_line_check")
    op.execute(
        "ALTER TABLE snap_stories ADD CONSTRAINT snap_stories_line_check CHECK (line IN ('how', 'tale'))"
    )
