# Agent specifications

| Agent | Role | Default model | Effort | Runs |
|---|---|---|---|---|
| [Editor-in-Chief](editor-in-chief.md) | Orchestrator, planner, final editor, quality gate | `claude-opus-5-5` | high | Start and end of every run |
| [Reporter](reporter.md) | Collect and triage | `claude-opus-5-5` (or `claude-haiku-5-5` if approved) | low | Stage 1–2 |
| [Trend Analyst](trend-analyst.md) | Cluster, measure momentum, label trends | `claude-opus-5-5` | medium | Stage 3 |
| [Editor](editor.md) | Evaluate, verify, rank | `claude-opus-5-5` | high | Stage 4 |
| [Content Strategist](content-strategist.md) | Recommend coverage | `claude-opus-5-5` | high | Stage 5 |

## Shared contract

Every agent:

- receives `run_id` and reads its inputs from Postgres;
- has a system prompt made of: its role spec (this folder) + `config/editorial_profile.yaml` + (for Editor) `config/scoring.yaml`. This block is stable and prompt-cached;
- produces output validated against a Pydantic schema via Anthropic structured outputs;
- writes its rows and returns `StageResult {stage, status, counts, cost_usd, warnings[]}`;
- logs every Claude call to `agent_calls`;
- is idempotent: re-running deletes and rewrites its rows for that `run_id`.

Language: internal reasoning and field names in English; all editor-facing text (summaries, headlines, angles, briefing) in Arabic (Modern Standard, Balaconah's professional register), with English proper nouns kept as written.
