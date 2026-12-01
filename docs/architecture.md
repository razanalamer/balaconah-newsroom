# Architecture

## 1. Current state (inspection, 1 Dec 2026)

- **No code repository exists yet.** This project starts from zero; these documents are the first artefacts.
- **Balaconah's own presence (the editorial reference):**
  - Website `balaconah.com` (Arabic, Next.js front end, content served from Contentful CMS). Sections: مقالات (articles), أخبار (news), تعيينات (appointments), هويات (brand identities), مكتبة الإعلانات (ads library), تقارير حية (live reports: brands, communication leaders, Saudi League), الدليل (directory), وظائف (jobs), فعاليات/تقويم (events and calendar), مسرد (glossary).
  - Categories: التواصل المؤسسي (corporate/government communication), إعلانات وظواهر (ads and phenomena), جوائز وفعاليات (awards and events), الثقافة المهنية (work culture), أخبار وتقارير (news and reports).
  - Communities: POV (agency content writers), مؤسسي / Moassasy (corporate communication practitioners), 101 (students and juniors).
  - Social: X `@Balaconah_sa`, Instagram `@balaconah_sa` (~31.7K followers), LinkedIn `company/balaconah`, TikTok `@balaconah`. Tagline: «الصحافة المتخصصة في التسويق والتواصل، كما يجب أن تكون».
  - These are captured in `config/editorial_profile.yaml` and drive every agent.
- **Connected services available to the team today:** Slack (workspace connector), and extend's social-listening platform (currently monitors brand accounts such as Riyad Bank and Al-Dawaa; Balaconah or sector keywords are not monitored yet).

## 2. Design goals

1. Runs unattended in the cloud on working days, independent of anyone's laptop.
2. Cheap and boring to operate: one container image, one database, one scheduler.
3. Explainable output: every recommendation links back to its stories, items and sources.
4. Arabic-first, Saudi-first, with MENA and global context.
5. Easy to tune without code: sources, rubric, voice and model choice live in config.

## 3. Components

```
                ┌──────────────────────────── Cloud scheduler (Sun–Thu 06:00 Asia/Riyadh) ─┐
                │                                                                           │
                ▼                                                                           │
┌──────────────────────────────────────────── Newsroom job (container) ─────────────────────┴──┐
│                                                                                               │
│   Editor-in-Chief (orchestrator)                                                              │
│     plan ─► Reporter ─► Trend Analyst ─► Editor ─► Content Strategist ─► assemble ─► publish  │
│                 │             │              │               │               │          │     │
│   Collectors ◄──┘             │              │               │               │          │     │
│   (RSS, news API, X,          │              │               │               │          │     │
│    extend, Balaconah site)    │              │               │               │          │     │
│                               ▼              ▼               ▼               ▼          ▼     │
│                    ┌───────────────────────── PostgreSQL (shared) ──────────────────────────┐ │
│                    │ runs · sources · raw_items · items · stories · trend_signals ·         │ │
│                    │ evaluations · recommendations · briefings · agent_calls · feedback     │ │
│                    └────────────────────────────────────────────────────────────────────────┘ │
│                                                                                    Slack     │
└────────────────────────────────────────────────────────────────────────────── publisher ──────┘
                                                                                     │
                                                                Slack #balaconah-newsroom (+ #newsroom-ops alerts) 
                                                                                     │
                                                               reactions / buttons ──► feedback (Phase 3)
```

| Component | Responsibility | LLM? |
|---|---|---|
| Scheduler | Starts `newsroom run` on working days at a fixed Riyadh time | No |
| Editor-in-Chief | Run lifecycle, coverage plan, stage sequencing, quality gates, final briefing | Yes (plan + final edit) |
| Collectors | Pull from each source, normalise to `raw_items`, deduplicate | No |
| Reporter | Triage raw items: relevance, market, section, summary, entities | Yes (bulk, cheap) |
| Trend Analyst | Cluster items into stories, compute momentum, label trends and hot topics | Yes + SQL maths |
| Editor | Score stories against the rubric, check sourcing, flag risks | Yes |
| Content Strategist | Turn top stories into concrete Balaconah content recommendations | Yes |
| Slack publisher | Render Block Kit, post, store `ts`, handle retries | No |
| Ops alerts | Post failures and cost overruns to an ops channel | No |

## 4. Agent communication and data flow

**Pattern: orchestrated pipeline over a shared database (blackboard).** The Editor-in-Chief is plain Python control flow that calls each agent as a function. Agents never message each other. Each agent:

1. reads its inputs from Postgres, scoped by `run_id`;
2. calls Claude with a typed output schema;
3. validates the output (Pydantic) and writes rows;
4. returns a small `StageResult` (counts, cost, warnings) to the orchestrator.

This keeps every hand-off inspectable, lets a stage be re-run alone, and avoids long multi-agent conversations that are expensive and hard to debug.

### Run lifecycle

| # | Stage | Reads | Writes | Notes |
|---|---|---|---|---|
| 0 | **EIC: open run** | `runs` (yesterday), `editorial_profile`, `feedback` | `runs` (status `planning`), `run_plan` JSON | Plan sets emphasis: events this week, watchlist brands, quiet/busy markets |
| 1 | **Collect** | `sources` | `raw_items` | Parallel collectors; per-source timeout; window = since last successful run (covers weekends) |
| 2 | **Reporter: triage** | `raw_items` (new) | `items` | Drop irrelevant; classify market (KSA / GCC / MENA / Global), Balaconah section, language; 2-line Arabic summary; entities |
| 3 | **Trend Analyst** | `items` (run) + `items` (last 14 days) | `stories`, `story_items`, `trend_signals` | LLM clusters; SQL computes volume, velocity vs 7-day baseline, source diversity, social engagement |
| 4 | **Editor** | `stories` + items + Balaconah archive titles | `evaluations` | Rubric score 0–100, verification status, risk flags, "already covered by Balaconah?" |
| 5 | **Content Strategist** | top-N `evaluations` | `recommendations` | Format, angle, Arabic headline, section, channel, urgency, owner suggestion |
| 6 | **EIC: assemble + QA** | everything for the run | `briefings` | Quality gates (below); writes final Arabic briefing text and Block Kit JSON |
| 7 | **Publish** | `briefings` | `briefings.slack_ts`, `runs` (status `published`) | Posts to Slack; thread replies hold per-story detail |

### Quality gates (EIC, before publish)

- Every story in the briefing has at least one source URL; "hot" claims need two independent sources or are labelled unverified.
- No recommendation duplicates a Balaconah piece from the last 30 days unless it is explicitly a follow-up.
- Cost for the run is under the configured ceiling; otherwise publish what is complete and alert ops.
- If a stage fails, publish a reduced briefing ("collection partial") rather than nothing, and alert ops.

### Weekend and holiday handling

The Saudi working week is Sunday–Thursday (decision pending, see `decisions.md`). The Sunday run's collection window covers Thursday evening to Sunday morning. Public holidays are a config list; the scheduler skips them.

## 5. Agent execution model

- **Messages API with code-controlled orchestration** (not a free-roaming autonomous agent). The pipeline is fixed and known in advance, so the orchestrator is code and each agent is one or a few Claude calls with structured outputs. This is cheaper, more predictable and easier to test.
- Agents that need to look things up (Editor verifying a claim, Trend Analyst checking a term) get a small tool set: Anthropic's server-side `web_search` / `web_fetch`, plus our own `query_archive` and `get_item` tools. Tool use is bounded by `max_uses` per call.
- Prompts: system prompt = role spec (from `docs/agents/*.md`, condensed into `src/newsroom/prompts/`) + editorial profile + rubric, cached with `cache_control`. User message = the run's data.
- Every call is logged to `agent_calls` with model, tokens, cost, latency and stop reason.

**Alternative considered: Anthropic Managed Agents** (Anthropic hosts the agent loop, sandbox and cron-like scheduled deployments). Attractive because it removes hosting the scheduler, but it is beta, bills session runtime on top of tokens, and we would still need our own Postgres reachable from Anthropic's sandbox. Revisit in Phase 4 if an open-ended "investigate this story" agent is wanted.

## 6. Deployment

One Docker image, one command: `newsroom run`. Hosting options and costs are in `integrations-and-costs.md`. Whatever host is chosen, it must provide: a cron trigger in a fixed timezone, a managed Postgres with daily backups, a secret store, logs, and a run timeout of at least 60 minutes.

Environments: `dev` (local Docker Postgres, Slack test channel), `prod` (cloud). A `--dry-run` flag routes Slack output to the test channel.

## 7. Observability

- `runs` table holds status per stage, timings, item counts, total cost.
- Structured JSON logs (one line per stage and per agent call).
- Ops Slack channel receives: run failed, stage degraded, cost over ceiling, a source returning nothing for 3 days.
- Weekly cost and quality digest (Phase 3).

## 8. Security and compliance

- Secrets in the host's secret manager, injected as env vars.
- Only public content is collected. Social data comes through official APIs or the licensed extend platform; no scraping of logged-in pages.
- Personal data: store author handles and public post text only as needed for attribution; purge raw social payloads after 90 days (configurable).
- Slack bot scoped to `chat:write` (+ `reactions:read` in Phase 3), only in invited channels.
