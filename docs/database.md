# Database

One PostgreSQL 16 database shared by all agents. The DDL draft is [`db/schema.sql`](../db/schema.sql); this page explains it.

## Entity overview

```
runs ─┬─< raw_items >── sources
      │       │
      │       └── items (1:1, only relevant ones)
      │              │
      ├─< stories >─< story_items >─┘
      │       ├── trend_signals (1:1)
      │       ├── evaluations  (1:1)
      │       └─< recommendations ─< feedback
      ├── briefings (1:1)
      └─< agent_calls

balaconah_archive   (reference data, refreshed daily)
```

## Tables

| Table | Written by | Purpose |
|---|---|---|
| `runs` | EIC | One row per daily run. Status, collection window, coverage plan, per-stage log, total cost. One production run per Riyadh date. |
| `sources` | Config sync | Every monitored feed, API query, X account/keyword set, extend monitor. Credibility 1–5 feeds the Editor's sourcing score. Synced from `config/sources.yaml` at run start. |
| `raw_items` | Collectors | Everything fetched, normalised, append-only. Dedupe keys: `(source_id, external_id)`, `url_hash`, title trigram similarity. |
| `items` | Reporter | Only items that pass triage: relevance, market, Balaconah section, type, Arabic summary, entities. |
| `stories` / `story_items` | Trend Analyst | Clusters of items about the same development. `parent_story_id` links a story that continues from a previous day. |
| `trend_signals` | Trend Analyst | Numbers (volume, sources, social volume, engagement, velocity vs 7-day baseline) plus the label (emerging, hot, sustained, fading, one-off). |
| `evaluations` | Editor | Rubric score, per-criterion breakdown, verification level, risk flags, matching Balaconah piece if already covered, rank. |
| `recommendations` | Content Strategist | Concrete coverage ideas: format, channel, Arabic headline and angle, key points, sources, urgency, priority. |
| `briefings` | EIC | Final text and Slack Block Kit, plus Slack `ts` after posting. |
| `balaconah_archive` | Archive sync | Balaconah's recent pieces (website, plus own social posts where available). Used for "already covered?" and voice examples. |
| `agent_calls` | All agents | Model, tokens, cache hits, web searches, cost, latency, stop reason. Source of truth for cost tracking. |
| `feedback` | Slack handler (Phase 3) | Editors' reactions to recommendations, used to tune the rubric and prompts. |

## Key decisions

- **Postgres as the message bus.** No queue (Redis, Pub/Sub) is needed: stages run sequentially inside one job. Simpler to operate and fully auditable.
- **JSONB for flexible bits** (plan, criteria, entities, engagement) and typed columns for anything we filter or aggregate on.
- **Dedupe without embeddings in Phase 1:** exact URL hash, then `pg_trgm` title similarity > 0.6 within 72 h, then the Trend Analyst clusters semantically with Claude. `pgvector` + an embeddings provider is optional in Phase 3 if clustering quality or cost needs it.
- **Story continuity:** the Trend Analyst sees the last 14 days of story titles and links new clusters to existing ones, so "hot for 3 days" is measurable.

## Retention

| Data | Keep |
|---|---|
| `raw_items.payload` (raw API responses) | 90 days, then set to NULL |
| `raw_items` rows not promoted to `items` | 30 days |
| Everything else | Indefinitely (small: estimated < 2 GB/year) |

Backups: managed daily snapshots, 7-day point-in-time recovery.

## Sizing estimate

About 300–1,500 raw items and 80–250 relevant items per day, 20–40 stories, 8–15 recommendations. Well under 1 GB in the first year; the smallest managed Postgres tier is enough.
