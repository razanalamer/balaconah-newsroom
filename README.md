# Balaconah Agentic Newsroom

An automated editorial intelligence system for **Balaconah (بلكونة)**, the Riyadh-based media brand covering marketing and communications in Saudi Arabia, MENA and globally.

Every working day it:

1. Monitors news, announcements and social conversation in the marketing and communications sector.
2. Collects and normalises relevant items into one shared PostgreSQL database.
3. Detects emerging trends and hot topics.
4. Scores each development for importance and relevance to Balaconah's audience.
5. Produces editorial and content recommendations in Balaconah's formats and voice.
6. Publishes a daily editorial briefing to Slack.

> **Status:** Phase 0 (architecture and scaffolding). No runtime code yet. See [docs/implementation-plan.md](docs/implementation-plan.md).

## How it works (one paragraph)

A scheduler starts one **run** per working day. The **Editor-in-Chief** orchestrator walks the run through four specialised agents in order: **Reporter** (collect and triage), **Trend Analyst** (cluster and detect momentum), **Editor** (evaluate and verify), **Content Strategist** (recommend coverage). Agents never talk to each other directly. Each one reads its inputs from the database and writes typed, validated outputs back to it. The Editor-in-Chief then assembles and quality-checks the briefing and posts it to Slack. Every stage is idempotent and resumable.

Full design: [docs/architecture.md](docs/architecture.md).

## Stack

| Concern | Choice |
|---|---|
| Runtime | Python 3.12 |
| LLM | Anthropic API (`anthropic` SDK), structured outputs with Pydantic |
| Database | PostgreSQL 16 (+ `pg_trgm`; `pgvector` optional in Phase 3) |
| ORM / migrations | SQLAlchemy 2 + Alembic, `psycopg` 3 |
| HTTP / feeds | `httpx`, `feedparser`, `trafilatura` (article text) |
| Slack | `slack_sdk` (Bot token, Block Kit) |
| Config | `pydantic-settings` + YAML files in `config/` |
| Packaging | `uv`, Docker image |
| Hosting | Containerised scheduled job (provider pending approval, see [docs/integrations-and-costs.md](docs/integrations-and-costs.md)) |

## Repository layout

```
CLAUDE.md                     Working rules for Claude Code in this repo
README.md
pyproject.toml
.env.example                  Secrets template (never commit .env)
config/
  settings.example.yaml       Runtime settings (models, schedule, limits)
  editorial_profile.yaml      Balaconah's sections, voice, audience: the reference for every agent
  sources.yaml                Monitored feeds, accounts, keywords
  scoring.yaml                Editor's scoring rubric and weights
db/schema.sql                 Draft DDL (becomes the first Alembic migration)
docs/
  architecture.md             Components, data flow, run lifecycle
  database.md                 Tables, relationships, retention
  agents/*.md                 One spec per agent
  integrations-and-costs.md   External services, trade-offs, monthly estimates
  implementation-plan.md      Phased delivery plan
  decisions.md                Architecture decision log (open and closed)
src/newsroom/                 Package skeleton (empty modules, Phase 1)
deploy/                       Dockerfile and scheduler config (Phase 1)
tests/
```

## Running locally (from Phase 1)

```bash
cp .env.example .env               # fill in keys
cp config/settings.example.yaml config/settings.yaml
uv sync
uv run alembic upgrade head
uv run newsroom run --dry-run      # full pipeline, posts to the test Slack channel
```
