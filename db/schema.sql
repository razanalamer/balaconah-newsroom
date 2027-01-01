-- Balaconah Agentic Newsroom: draft schema (PostgreSQL 16)
-- Becomes the first Alembic migration in Phase 1. Keep in sync with docs/database.md.

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;          -- gen_random_uuid()
-- CREATE EXTENSION IF NOT EXISTS vector;         -- Phase 3, optional semantic dedupe

-- ── Enums ────────────────────────────────────────────────────────────────
CREATE TYPE run_status    AS ENUM ('planning','collecting','triaging','analysing','evaluating','recommending','assembling','published','partial','failed');
CREATE TYPE source_kind   AS ENUM ('rss','news_api','x','extend','web_page','balaconah_site','manual','social');
CREATE TYPE market        AS ENUM ('ksa','gcc','mena','global');
CREATE TYPE trend_label   AS ENUM ('emerging','hot','sustained','fading','one_off');
CREATE TYPE verification  AS ENUM ('verified','single_source','unverified','disputed');
CREATE TYPE urgency       AS ENUM ('today','this_week','evergreen');

-- ── Runs ─────────────────────────────────────────────────────────────────
CREATE TABLE runs (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_date        date NOT NULL,                       -- Riyadh calendar date
  status          run_status NOT NULL DEFAULT 'planning',
  window_start    timestamptz NOT NULL,
  window_end      timestamptz NOT NULL,
  plan            jsonb,                               -- EIC coverage plan
  stage_log       jsonb NOT NULL DEFAULT '[]',         -- [{stage, started_at, ended_at, status, counts, error}]
  cost_usd        numeric(10,4) NOT NULL DEFAULT 0,
  is_dry_run      boolean NOT NULL DEFAULT false,
  created_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz
);
CREATE UNIQUE INDEX runs_one_prod_per_day ON runs(run_date) WHERE NOT is_dry_run;

-- ── Sources ──────────────────────────────────────────────────────────────
CREATE TABLE sources (
  id              serial PRIMARY KEY,
  key             text UNIQUE NOT NULL,                -- e.g. 'campaign_me_rss'
  name            text NOT NULL,
  kind            source_kind NOT NULL,
  market          market NOT NULL,
  language        text NOT NULL,                       -- 'ar' | 'en' | 'mixed'
  config          jsonb NOT NULL DEFAULT '{}',         -- url, query, handles, brand id …
  credibility     smallint NOT NULL DEFAULT 3 CHECK (credibility BETWEEN 1 AND 5),
  is_active       boolean NOT NULL DEFAULT true,
  last_success_at timestamptz,
  last_error      text
);

-- ── Raw items (collector output, append-only) ────────────────────────────
CREATE TABLE raw_items (
  id              bigserial PRIMARY KEY,
  source_id       int NOT NULL REFERENCES sources(id),
  run_id          uuid NOT NULL REFERENCES runs(id),
  external_id     text,                                -- post id / guid
  url             text,
  url_hash        text GENERATED ALWAYS AS (md5(coalesce(url,''))) STORED,
  title           text,
  body            text,
  author          text,
  published_at    timestamptz,
  engagement      jsonb,                               -- likes, reposts, replies, views
  language        text,
  payload         jsonb,                               -- original response (purged after N days)
  triage_relevance smallint,                           -- Reporter score for every triaged item, kept or not
  triage_reason   text,                                -- Reporter's short reason (Arabic)
  fetched_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_id, external_id)
);
CREATE INDEX raw_items_url_hash ON raw_items(url_hash);
CREATE INDEX raw_items_title_trgm ON raw_items USING gin (title gin_trgm_ops);

-- ── Items (Reporter output: relevant, triaged) ───────────────────────────
CREATE TABLE items (
  id              bigserial PRIMARY KEY,
  raw_item_id     bigint UNIQUE NOT NULL REFERENCES raw_items(id),
  run_id          uuid NOT NULL REFERENCES runs(id),
  relevance       smallint NOT NULL CHECK (relevance BETWEEN 0 AND 100),
  market          market NOT NULL,
  section         text NOT NULL,                       -- key from editorial_profile.sections
  item_type       text NOT NULL,                       -- announcement, campaign, appointment, identity, report, opinion, social_conversation, event …
  summary_ar      text NOT NULL,
  summary_en      text,
  entities        jsonb NOT NULL DEFAULT '[]',         -- [{name, type: brand|agency|person|org|event}]
  keywords        text[] NOT NULL DEFAULT '{}',
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX items_run ON items(run_id);
CREATE INDEX items_created ON items(created_at);

-- ── Stories (Trend Analyst output: clusters of items) ────────────────────
CREATE TABLE stories (
  id              bigserial PRIMARY KEY,
  run_id          uuid NOT NULL REFERENCES runs(id),
  parent_story_id bigint REFERENCES stories(id),       -- links a continuing story across days
  title_ar        text NOT NULL,
  title_en        text,
  synopsis_ar     text NOT NULL,
  markets         market[] NOT NULL,
  section         text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE story_items (
  story_id        bigint REFERENCES stories(id) ON DELETE CASCADE,
  item_id         bigint REFERENCES items(id),
  PRIMARY KEY (story_id, item_id)
);

CREATE TABLE trend_signals (
  story_id        bigint PRIMARY KEY REFERENCES stories(id) ON DELETE CASCADE,
  label           trend_label NOT NULL,
  item_count      int NOT NULL,
  source_count    int NOT NULL,
  social_volume   int NOT NULL DEFAULT 0,
  engagement_sum  bigint NOT NULL DEFAULT 0,
  velocity        numeric(8,3),                        -- today's volume / 7-day daily mean
  momentum_score  smallint NOT NULL CHECK (momentum_score BETWEEN 0 AND 100),
  rationale       text NOT NULL
);

-- ── Evaluations (Editor output) ──────────────────────────────────────────
CREATE TABLE evaluations (
  story_id        bigint PRIMARY KEY REFERENCES stories(id) ON DELETE CASCADE,
  run_id          uuid NOT NULL REFERENCES runs(id),
  score           smallint NOT NULL CHECK (score BETWEEN 0 AND 100),
  criteria        jsonb NOT NULL,                      -- {impact: 0-5, audience_relevance: …, novelty: …, …}
  verification    verification NOT NULL,
  already_covered_url text,                            -- Balaconah piece if any
  risk_flags      text[] NOT NULL DEFAULT '{}',        -- legal, sensitive, rumour, paid_content …
  editor_note     text NOT NULL,
  rank            smallint
);

-- ── Recommendations (Content Strategist output) ──────────────────────────
CREATE TABLE recommendations (
  id              bigserial PRIMARY KEY,
  run_id          uuid NOT NULL REFERENCES runs(id),
  story_id        bigint NOT NULL REFERENCES stories(id),
  format          text NOT NULL,                       -- news_brief, article, opinion, live_report, appointment, identity, ads_library, x_thread, ig_carousel, tiktok, linkedin_post, newsletter_item
  channel         text NOT NULL,                       -- website, x, instagram, tiktok, linkedin, community:pov|moassasy|101
  headline_ar     text NOT NULL,
  angle_ar        text NOT NULL,
  key_points      jsonb NOT NULL DEFAULT '[]',
  sources         jsonb NOT NULL DEFAULT '[]',         -- [{title, url}]
  urgency         urgency NOT NULL,
  priority        smallint NOT NULL CHECK (priority BETWEEN 1 AND 5),
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- ── Briefings ────────────────────────────────────────────────────────────
CREATE TABLE briefings (
  id              bigserial PRIMARY KEY,
  run_id          uuid UNIQUE NOT NULL REFERENCES runs(id),
  headline_ar     text NOT NULL,
  body_markdown   text NOT NULL,
  blocks          jsonb NOT NULL,                      -- Slack Block Kit
  slack_channel   text,
  slack_ts        text,
  published_at    timestamptz
);

-- ── Snapchat posts sent to Slack (migration 0004) ────────────────────────
-- Kept so an editor can press «تعديل» in Slack and re-render the post. Photo and logo bytes are
-- cleared after a few days (`newsroom snap prune`); the text stays.
CREATE TABLE snap_posts (
  id              bigserial PRIMARY KEY,
  send_date       date NOT NULL,                       -- Riyadh date of the send
  slot            text NOT NULL,                       -- '06:00' or '18:00' Riyadh, or 'suggest'
  position        smallint NOT NULL,                   -- 1-based order within the send
  total           smallint NOT NULL,
  headline        text NOT NULL,
  caption         text NOT NULL DEFAULT '',
  source          text NOT NULL DEFAULT '',
  source_urls     text[] NOT NULL DEFAULT '{}',
  template        text NOT NULL,
  photo           bytea,                               -- prepared JPEG (dark margins trimmed)
  company_logo    bytea,                               -- trimmed PNG
  slack_channel   text,
  slack_ts        text,
  slack_file_id   text,
  edited_by       text,                                -- Slack user ID of the last editor
  decision        text CHECK (decision IN ('published', 'rejected')),  -- the team's call (0005)
  decision_reason text,                                -- off_scope | old | design | other
  decision_note   text,
  decided_by      text,                                -- Slack user ID
  decided_at      timestamptz,
  suggested_by    text,                                -- Slack user who pasted the link (slot 'suggest', 0006)
  first_headline  text,                                -- the post as first sent, saved before its first edit (0007)
  first_caption   text,
  first_photo     bytea,
  first_logo      bytea,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (send_date, slot, position)
);
CREATE INDEX snap_posts_slack_ts ON snap_posts (slack_channel, slack_ts);

-- ── Snapchat brand stories (migration 0008, ADR A53) ────────────────────
-- One row per week whose ideas were sent (or are being prepared: attempts/tried_at).
CREATE TABLE snap_story_weeks (
  week            date PRIMARY KEY,                    -- the Sunday, Riyadh
  slack_channel   text,
  slack_ts        text,                                -- the ideas message; story texts are its replies
  refreshes       smallint NOT NULL DEFAULT 0,         -- times «أفكار جديدة» was pressed
  picked_by       text,                                -- Slack user ID
  picked_at       timestamptz,
  reminded_at     timestamptz,                         -- at most one reminder
  attempts        smallint NOT NULL DEFAULT 0,
  tried_at        timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE snap_stories (
  id              bigserial PRIMARY KEY,
  line            text NOT NULL CHECK (line IN ('how', 'number', 'turn', 'logo', 'journey')),
  brand           text NOT NULL,                       -- as written on Snap 1
  brand_en        text NOT NULL DEFAULT '',
  region          text NOT NULL CHECK (region IN ('local', 'international')),
  hook            text NOT NULL,                       -- one Arabic line in the ideas message
  status          text NOT NULL DEFAULT 'idea' CHECK (status IN
                    ('idea', 'dropped', 'picked', 'text_sent', 'approved', 'designed')),
  week            date REFERENCES snap_story_weeks(week),  -- the last week it was offered
  offer_position  smallint,                            -- 1-based place in that week's message
  times_offered   smallint NOT NULL DEFAULT 0,
  publish_date    date,
  source_urls     text[] NOT NULL DEFAULT '{}',
  to_confirm      text NOT NULL DEFAULT '',            -- what the team should check before publishing
  slack_channel   text,
  text_ts         text,                                -- the text message, a reply to the ideas
  design_ts       text,                                -- the design message; its Snaps are its replies
  overview_file_id text,
  approved_by     text,                                -- who approved the text (Slack user ID)
  approved_at     timestamptz,
  decision        text CHECK (decision IN ('published', 'rejected')),
  decided_by      text,
  decided_at      timestamptz,
  attempts        smallint NOT NULL DEFAULT 0,         -- of the current step
  tried_at        timestamptz,
  failure         text NOT NULL DEFAULT '',            -- why the current step cannot be done, for the team
  icons           smallint NOT NULL DEFAULT 0,         -- «أرقام بلكونة»: times the mark is drawn, 0 = once
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX snap_stories_status ON snap_stories (status);

CREATE TABLE snap_story_snaps (
  story_id        bigint NOT NULL REFERENCES snap_stories(id) ON DELETE CASCADE,
  position        smallint NOT NULL,                   -- 1-based; what the team calls «رقم السنابة»
  paragraphs      text[] NOT NULL,                     -- *…* marks the orange words
  text_at         text NOT NULL DEFAULT 'bottom' CHECK (text_at IN ('top', 'bottom')),
  source_urls     text[] NOT NULL DEFAULT '{}',
  picture         text NOT NULL DEFAULT '',            -- what the ideal picture shows
  searches        text[] NOT NULL DEFAULT '{}',
  photo           bytea,                               -- cropped to 1080×1920; cleared after two weeks
  photo_url       text,
  photo_credit    text NOT NULL DEFAULT '',
  needs_picture   boolean NOT NULL DEFAULT false,      -- a stand-in was used, the team was told
  PRIMARY KEY (story_id, position)
);

-- Logos on the one-Snap lines: the brand's mark, or each year of «رحلة شعار».
CREATE TABLE snap_story_logos (
  id              bigserial PRIMARY KEY,
  story_id        bigint NOT NULL REFERENCES snap_stories(id) ON DELETE CASCADE,
  position        smallint NOT NULL,                   -- order on the Snap, oldest first
  year            text NOT NULL DEFAULT '',            -- «1977» or «اليوم»; empty for «أرقام بلكونة»
  image           bytea NOT NULL,
  source_url      text
);
CREATE INDEX snap_story_logos_story ON snap_story_logos (story_id);

-- ── Balaconah archive (for "already covered?" and voice examples) ────────
CREATE TABLE balaconah_archive (
  id              bigserial PRIMARY KEY,
  url             text UNIQUE NOT NULL,
  title           text NOT NULL,
  section         text,
  category        text,
  author          text,
  published_at    timestamptz,
  excerpt         text,
  channel         text NOT NULL DEFAULT 'website'      -- website, x, instagram, linkedin, tiktok
);
CREATE INDEX archive_title_trgm ON balaconah_archive USING gin (title gin_trgm_ops);

-- ── Agent calls (audit + cost) ───────────────────────────────────────────
CREATE TABLE agent_calls (
  id              bigserial PRIMARY KEY,
  run_id          uuid REFERENCES runs(id),
  agent           text NOT NULL,
  model           text NOT NULL,
  request_id      text,
  input_tokens    int, output_tokens int,
  cache_read_tokens int, cache_write_tokens int,
  web_searches    int NOT NULL DEFAULT 0,
  cost_usd        numeric(10,5),
  latency_ms      int,
  stop_reason     text,
  error           text,
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- ── Feedback (Phase 3: Slack reactions / buttons) ────────────────────────
CREATE TABLE feedback (
  id              bigserial PRIMARY KEY,
  recommendation_id bigint REFERENCES recommendations(id),
  story_id        bigint REFERENCES stories(id),
  slack_user      text,
  signal          text NOT NULL,                       -- useful, not_relevant, assigned, published, duplicate
  note            text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
