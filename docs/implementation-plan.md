# Implementation plan

Estimated durations assume one developer (Claude Code) with Razan reviewing at each phase gate. Each phase ends with a working, demonstrable system.

## Phase 0: Architecture and scaffolding (this phase)

- Inspect the project and Balaconah's presence ✓
- Stack, architecture, database, agents, data flow, integrations and costs ✓
- Project structure, CLAUDE.md, README, agent specs, config templates ✓
- **Gate:** Razan approves the architecture and the open decisions in `decisions.md`.

## Phase 1: Walking skeleton (≈ 1–2 weeks) — code complete, awaiting first live run

Goal: a real briefing of triaged news lands in a Slack test channel, run by hand.

1. Create the private GitHub repo; CI with ruff, mypy, pytest.
2. Docker image; local Postgres via docker-compose; Alembic migration from `db/schema.sql`.
3. Config loading (`settings.yaml`, `sources.yaml`, `editorial_profile.yaml`, `scoring.yaml`) with validation.
4. Anthropic client wrapper: model per agent from config, structured outputs, refusal fallback, streaming, caching, usage/cost logging to `agent_calls`.
5. Collectors: curated RSS, Google News RSS queries, Balaconah site archive.
6. Reporter: dedupe + triage.
7. Minimal Editor-in-Chief: open run → collect → triage → simple ranked briefing.
8. Slack publisher (Block Kit, thread details) to `#newsroom-test`.
9. Offline integration test with recorded fixtures.

**Gate:** Razan and the editorial team review three test briefings for relevance and tone.

## Phase 2: Full agent chain and go-live (≈ 2 weeks)

Goal: the complete pipeline runs automatically every working day in production.

1. Trend Analyst: clustering, story continuity, SQL momentum metrics, labels.
2. Editor: rubric scoring, verification with capped web search, archive check, risk flags, ranking.
3. Content Strategist: recommendations in Balaconah's formats and voice.
4. Editor-in-Chief: run plan, quality gates, partial-run handling, final Arabic briefing.
5. Deploy to the approved host; scheduler Sunday–Thursday (or as decided) at 06:00 Riyadh; secrets in the host's secret manager.
6. Ops alerts to `#newsroom-ops`; cost ceiling and monthly budget alert.
7. Build a 100-item labelled triage set from real runs (for the Haiku comparison in D2).

**Gate:** one week of production briefings in `#balaconah_newsroom` with the team's sign-off.

## Phase 3: Social signals and feedback loop (≈ 2 weeks)

1. X API collector (keywords, watch-list accounts, Balaconah's own posts) with daily cap.
2. extend sector-monitor collector (if approved and an API key is available).
3. Social metrics into trend velocity; "what Saudi marketing Twitter is talking about" section.
4. Slack feedback: buttons on each recommendation (useful, not relevant, assigned, published) stored in `feedback`; the EIC uses recent feedback in its run plan.
5. Weekly digest (Thursday): trends of the week, cost and quality summary.
6. Optional: GDELT and/or paid news API if coverage gaps appear.

## Phase 4: Tuning and extensions (ongoing)

- Evaluation set and prompt tuning against editor feedback; model/effort tuning per agent.
- Semantic dedupe with `pgvector` if needed.
- On-demand Slack commands, e.g. `/newsroom dig <topic>` for a quick research brief.
- Monthly trend report draft for Balaconah's "live reports".
- Revisit Anthropic Managed Agents for open-ended investigation tasks.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Arabic regional coverage gaps in free sources | Curated Saudi/GCC feeds, Google News Arabic queries, extend, editors' tips channel; paid API as fallback |
| Social data cost runs away | Hard caps per run, budget alerts, extend as alternative |
| Hallucinated facts or sources | Structured outputs; only URLs from collected items may be cited; verification labels; quality gates |
| Duplicate of what Balaconah already published | Daily archive sync and Editor archive check |
| Source feeds change or break | Per-source health tracking; ops alert after 3 empty days |
| Team ignores the briefing | Skimmable format, feedback buttons, iterate on layout in Phase 3 |
