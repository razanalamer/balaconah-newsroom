# External integrations and estimated costs

All figures are monthly estimates in USD for ~22 runs a month (one per working day), checked on 1 Dec 2026. Prices change; confirm on each provider's pricing page before committing. Items marked **Decision** need Razan's approval.

## 1. Summary

| Package | What you get | Est. monthly |
|---|---|---|
| **Lean** | Claude (Haiku 5.5 triage, Opus 5.5 elsewhere), free news sources, X capped at 500 posts/day, Render hosting | **≈ $130–150** |
| **Recommended** | Claude Opus 5.5 throughout (batch triage), free news sources + Claude web search, X capped at 1,000 posts/day, managed cloud hosting, extend sector monitor | **≈ $250–280** + extend internal cost |
| **Extended (Phase 3+, optional)** | Recommended + paid news API + full-text extraction service | **≈ $400–650** |

The biggest variable is social data (X), not the LLM.

## 2. Anthropic API (agents)

Prices: Claude Opus 5.5 $4 / $20 per million input / output tokens (cache reads $0.20); Claude Haiku 5.5 $0.10 / $0.50; Message Batches API 50% off; web search $10 per 1,000 searches.

Estimated tokens per run (≈ 400 new raw items, 30 stories, 12 recommendations):

| Agent | Input | Output (incl. thinking) | Opus 5.5 cost/run |
|---|---|---|---|
| EIC plan + assemble | 60K | 13K | $0.50 |
| Reporter triage | 240K | 100K | $3.00 (or $1.50 batched) |
| Trend Analyst | 80K | 15K | $0.62 |
| Editor (+ ~15 web searches) | 120K | 20K | $1.03 |
| Content Strategist | 50K | 20K | $0.60 |
| **Total** | | | **≈ $4.30/run batched → ≈ $95–130/month** |

Option: **Reporter triage on Claude Haiku 5.5** costs ≈ $0.07/run instead of $1.50, bringing Claude to ≈ $60–70/month. Trade-off: cheaper, but less reliable on Arabic nuance and on judging Balaconah-specific relevance. My recommendation is to start on Opus 5.5 everywhere, build a small labelled triage set in Phase 2, and switch triage to Haiku only if it matches Opus on that set. **Decision D2.**

Cost controls built in: prompt caching of the stable system prompt, batch triage, per-run cost ceiling (`limits.run_cost_ceiling_usd`), monthly budget alert, all usage logged in `agent_calls`.

## 3. Hosting (application + database + scheduler)

| Option | How | Est. monthly | Pros | Cons |
|---|---|---|---|---|
| **A. Google Cloud** | Cloud Run Job + Cloud Scheduler + Cloud SQL Postgres + Secret Manager | $15–40 | Production grade, timezone-aware cron, IAM, logs; extend appears to already use Google Cloud | Needs a GCP project and billing access; more setup |
| **B. Render** | Cron Job service + Render Postgres | $10–30 | Simplest; deploy from GitHub; managed backups | Smaller provider; fewer controls |
| C. AWS | ECS Fargate scheduled task + RDS + EventBridge | $25–45 | Production grade | Most setup work |
| D. GitHub Actions + Neon Postgres | Scheduled workflow + serverless Postgres | $0–20 | Cheapest | Cron can start late by up to an hour; not ideal for production |
| E. Anthropic Managed Agents | Anthropic hosts agent loop and schedule | tokens + session runtime + external Postgres | No scheduler to run | Beta; still needs a reachable Postgres; less control |

**Recommendation:** A (Google Cloud) if extend can give us a project; otherwise B (Render) to move fastest. **Decision D1.**

## 4. News and web sources

| Source | Cost | Notes | Status |
|---|---|---|---|
| Curated RSS feeds (Campaign ME, Communicate, Arab News, SPA, Argaam, Ad Age, Adweek, The Drum, PRWeek, Brand New …) | Free | Backbone of coverage; list in `config/sources.yaml` | Include |
| Balaconah website (sitemap / pages) | Free | Archive for "already covered?" and voice | Include |
| Balaconah Contentful CMS read-only token | Free | Cleaner, complete archive than scraping | Ask Balaconah's web team |
| Google News RSS search queries | Free | Broad Arabic + English coverage; unofficial, can change | Include, Phase 1 |
| GDELT DOC API | Free | Global, multilingual; noisy | Include, Phase 3 |
| Claude server-side web search | ≈ $3–7 | Editor verification only, capped | Include |
| Paid news API (e.g. NewsAPI.ai/Event Registry, Perigon, NewsData.io) | ≈ $100–400 | Better Arabic regional coverage and dedupe | **Decision D4**, revisit after Phase 2 |
| Full-text extraction service (e.g. Firecrawl) | ≈ $20–100 | Only if `trafilatura` extraction fails too often | Later, if needed |

## 5. Social media conversations

| Source | Cost | What it gives | Limitations |
|---|---|---|---|
| **X API (pay-per-use)** | $0.005 per post read, $0.01 per user read → 500/day ≈ $55, 1,000/day ≈ $110, 2,000/day ≈ $220 | Saudi public conversation on marketing hashtags, watch-list accounts, Balaconah's own posts | Hard cap via `max_posts_per_run`; search is recent-only. **Decision D3** |
| **extend social-listening platform** | Internal | Multi-platform listening (X, Instagram, TikTok, etc.), sentiment, top topics, hashtags, Saudi focus | Currently monitors brands, not the sector. Needs (1) a "marketing & comms sector" keyword monitor and (2) a service API key for unattended use; the Claude connector is tied to a person's sign-in and is not suitable for the scheduled job. **Decision D5** |
| Instagram Graph API (Balaconah's business account) | Free | Balaconah's own post performance; limited hashtag search (30 hashtags per 7 days) | Owned-account only; needs Meta app review |
| LinkedIn | n/a | No public API for searching others' posts | Use extend or manual tips |
| TikTok Research API | n/a | Restricted to academic researchers | Use extend |

**Recommendation:** X API capped at 1,000 posts/day for the public Saudi conversation, plus an extend sector monitor for Instagram/TikTok and sentiment. If extend can provide wide X coverage itself, we can lower or drop the X API budget.

## 6. Slack

| Item | Cost |
|---|---|
| Slack app "Balaconah Newsroom" with bot token (`chat:write`; later `reactions:read`, interactivity) | Free on any Slack plan |
| Channels: `#balaconah-newsroom` (audience, exists), `#newsroom-ops` (alerts), `#newsroom-test` | Free |

Needs a Slack workspace admin to install the app and invite it to `#balaconah-newsroom` (decision A9).

## 7. Engineering tools

GitHub private repository (free), container registry (included with host), Sentry error tracking free tier (optional).
