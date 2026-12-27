"""Brand stories on Snapchat: the weekly ideas, the stories and their Snaps (ADR A53).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-27
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE snap_story_weeks (
          week           date PRIMARY KEY,
          slack_channel  text,
          slack_ts       text,
          refreshes      smallint NOT NULL DEFAULT 0,
          picked_by      text,
          picked_at      timestamptz,
          reminded_at    timestamptz,
          attempts       smallint NOT NULL DEFAULT 0,
          tried_at       timestamptz,
          created_at     timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE snap_stories (
          id              bigserial PRIMARY KEY,
          line            text NOT NULL CHECK (line IN ('how', 'tale')),
          brand           text NOT NULL,
          brand_en        text NOT NULL DEFAULT '',
          region          text NOT NULL CHECK (region IN ('local', 'international')),
          hook            text NOT NULL,
          status          text NOT NULL DEFAULT 'idea' CHECK (status IN
                            ('idea', 'dropped', 'picked', 'text_sent', 'approved', 'designed')),
          week            date REFERENCES snap_story_weeks(week),
          offer_position  smallint,
          times_offered   smallint NOT NULL DEFAULT 0,
          publish_date    date,
          source_urls     text[] NOT NULL DEFAULT '{}',
          to_confirm      text NOT NULL DEFAULT '',
          slack_channel   text,
          text_ts         text,
          design_ts       text,
          overview_file_id text,
          approved_by     text,
          approved_at     timestamptz,
          decision        text CHECK (decision IN ('published', 'rejected')),
          decided_by      text,
          decided_at      timestamptz,
          attempts        smallint NOT NULL DEFAULT 0,
          tried_at        timestamptz,
          created_at      timestamptz NOT NULL DEFAULT now(),
          updated_at      timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX snap_stories_status ON snap_stories (status)")
    op.execute(
        """
        CREATE TABLE snap_story_snaps (
          story_id        bigint NOT NULL REFERENCES snap_stories(id) ON DELETE CASCADE,
          position        smallint NOT NULL,
          paragraphs      text[] NOT NULL,
          text_at         text NOT NULL DEFAULT 'bottom' CHECK (text_at IN ('top', 'bottom')),
          source_urls     text[] NOT NULL DEFAULT '{}',
          picture         text NOT NULL DEFAULT '',
          searches        text[] NOT NULL DEFAULT '{}',
          photo           bytea,
          photo_url       text,
          photo_credit    text NOT NULL DEFAULT '',
          needs_picture   boolean NOT NULL DEFAULT false,
          PRIMARY KEY (story_id, position)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE snap_story_snaps")
    op.execute("DROP TABLE snap_stories")
    op.execute("DROP TABLE snap_story_weeks")
