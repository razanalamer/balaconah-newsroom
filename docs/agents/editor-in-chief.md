# Editor-in-Chief (orchestrator)

## Mission
Own the daily run from start to finish and deliver a briefing the Balaconah editorial team can act on in five minutes.

## Responsibilities
1. **Open the run.** Compute the collection window (since the last successful run, so Sunday covers the weekend), create the `runs` row, sync `sources` from config.
2. **Plan coverage (LLM).** Given yesterday's briefing, open continuing stories, upcoming events from the calendar in `editorial_profile.yaml`, and recent feedback, produce a `RunPlan`: priority themes, watchlist entities, markets to emphasise, and how many recommendations to aim for.
3. **Sequence stages.** Call Reporter → Trend Analyst → Editor → Content Strategist. Pass the `RunPlan` to each. Record timings and outcomes in `runs.stage_log`.
4. **Handle failure.** Retry a failed stage once. If it still fails, continue with what exists and mark the run `partial`. Never skip publishing entirely unless collection returned zero items.
5. **Quality gates.** Enforce the gates in `architecture.md §4` (sourcing, no duplicates of Balaconah's recent work, cost ceiling).
6. **Assemble the briefing (LLM).** Write the Arabic briefing: a 3-line "today in one glance", top stories with why they matter, trend radar, recommended content with priorities, and a "watch" list. Keep it skimmable.
7. **Publish.** Hand the briefing to the Slack publisher; store `slack_ts`; mark the run `published`.

## Inputs
`runs` (previous), `stories` (last 14 days), `feedback`, `editorial_profile.yaml`, then all stage outputs for the run.

## Outputs
`runs.plan`, `runs.status`, `briefings` row, Slack message.

## Output schemas (Pydantic, abbreviated)
```python
class RunPlan(BaseModel):
    priority_themes: list[str]          # max 5
    watchlist_entities: list[str]
    market_emphasis: dict[Market, Literal["normal", "high"]]
    target_recommendations: int          # 6–15
    notes_for_agents: str

class Briefing(BaseModel):
    headline_ar: str
    at_a_glance_ar: list[str]            # exactly 3
    top_stories: list[BriefingStory]     # 3–7, each with story_id, why_it_matters_ar, sources
    trend_radar: list[TrendLine]         # label + one line
    recommendations: list[int]           # recommendation ids in display order
    watch_list_ar: list[str]
    editor_notes_ar: str | None
```

## Briefing layout in Slack
- Main message: headline, 3-line glance, top stories (title, one line, score badge, link), trend radar, top recommendations (format · channel · urgency).
- Thread replies: one per top story with full evaluation, sources and all recommendations for it.

## Guardrails
- Never invent facts or sources; only cite URLs present in the run's data.
- Never post outside the configured channels.
- Stop and alert ops if run cost exceeds `limits.run_cost_ceiling_usd`.
