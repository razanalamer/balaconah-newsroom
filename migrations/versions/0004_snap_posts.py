"""Snapchat posts sent to Slack, so «تعديل» can re-render and replace them.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE snap_posts (
          id              bigserial PRIMARY KEY,
          send_date       date NOT NULL,
          slot            text NOT NULL,
          position        smallint NOT NULL,
          total           smallint NOT NULL,
          headline        text NOT NULL,
          caption         text NOT NULL DEFAULT '',
          source          text NOT NULL DEFAULT '',
          source_urls     text[] NOT NULL DEFAULT '{}',
          template        text NOT NULL,
          photo           bytea,
          company_logo    bytea,
          slack_channel   text,
          slack_ts        text,
          slack_file_id   text,
          edited_by       text,
          created_at      timestamptz NOT NULL DEFAULT now(),
          updated_at      timestamptz NOT NULL DEFAULT now(),
          UNIQUE (send_date, slot, position)
        )
        """
    )
    op.execute("CREATE INDEX snap_posts_slack_ts ON snap_posts (slack_channel, slack_ts)")


def downgrade() -> None:
    op.execute("DROP TABLE snap_posts")
