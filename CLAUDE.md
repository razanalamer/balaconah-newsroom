# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

The Balaconah Agentic Newsroom: a Python pipeline that monitors the marketing and communications sector (Saudi Arabia first, then MENA, then global), finds trends, evaluates them, recommends coverage for Balaconah (بلكونة), and posts a daily briefing to Slack. Read `docs/architecture.md` before changing anything structural.

## Architecture rules (do not break without an ADR in docs/decisions.md)

- **One orchestrator, four agents.** Editor-in-Chief orchestrates; Reporter, Trend Analyst, Editor, Content Strategist are specialists. Do not add agents or let agents call each other. The Snapchat track has its own editor, design agent and story writer (A24, A42, A53), outside the briefing pipeline.
- **The database is the only channel between agents** (blackboard pattern). An agent reads rows for its `run_id`, writes rows back, and returns a small typed summary to the orchestrator.
- **Every agent output is a Pydantic model** validated through Anthropic structured outputs (`output_config.format` / `client.messages.parse`). Never parse free text.
- **Deterministic work stays in Python.** Fetching, deduplication, counting, velocity maths and Slack formatting are code, not LLM calls. Use Claude for judgement: relevance, clustering, evaluation, recommendations, writing.
- **Stages are idempotent.** Re-running a stage for the same `run_id` replaces its outputs. A failed run can resume from the failed stage.
- **Editorial reference.** Every agent prompt is built from `config/editorial_profile.yaml` (Balaconah's sections, audience, voice). Keep that file the single source of truth.
- **Slack is the only publishing surface.** The pipeline never posts to Balaconah's website or social accounts.

## Anthropic API conventions

- Use the official `anthropic` Python SDK only. No raw HTTP, no OpenAI-compatible shims.
- Model IDs live in `config/settings.yaml` per agent. Never hard-code a model string in code.
- Default model `claude-opus-5-5` with `thinking: {type: "adaptive"}` and an explicit `output_config.effort` per agent. A cheaper triage model is a config change, not a code change.
- Opus 5.5 rejects `thinking: {type: "disabled"}`, `budget_tokens`, forced `tool_choice` (`any`/`tool`) and assistant prefill. Use effort, `tool_choice: auto` + `strict: true`, or structured outputs.
- Include server-side refusal fallbacks (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`) and always check `stop_reason` before reading content.
- Stream any call with large `max_tokens` and use `.get_final_message()`.
- Put stable content first (editorial profile, rubric) and mark it with `cache_control`; volatile content (today's items) goes last.
- Bulk per-item triage goes through the Message Batches API (50% cheaper) when the run's time budget allows.
- Log `usage` (input, output, cache read/write tokens) for every call into `agent_calls`.

## Code conventions

- Python 3.12, type hints everywhere, `ruff` + `mypy --strict` clean.
- SQLAlchemy 2 typed ORM; schema changes only through Alembic migrations. `db/schema.sql` is documentation of the current schema and must be kept in sync.
- Times are stored in UTC (`timestamptz`); the briefing renders in `Asia/Riyadh`.
- Arabic text is first-class: store as-is (UTF-8), never transliterate; detect language per item.
- Secrets only from environment variables (see `.env.example`). Never log tokens or full API payloads containing them.
- Tests: `pytest`. Network calls and Anthropic calls are mocked in unit tests; a recorded-fixture integration test runs the full pipeline offline.

## Commands (from Phase 1)

```bash
uv sync                               # install
uv run ruff check . && uv run mypy src
uv run pytest
uv run alembic upgrade head
uv run newsroom run --dry-run         # whole pipeline, Slack test channel
uv run newsroom run --stage reporter --run-id <id>   # one stage
```

## Things that need a human decision

Adding a paid data source, changing the model tier, changing hosting, or posting to a new Slack channel needs Razan's approval. Record the outcome in `docs/decisions.md`.
