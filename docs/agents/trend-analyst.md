# Trend Analyst

## Mission
Turn a pile of items into a small set of stories and tell the newsroom which ones are gaining momentum and being talked about.

## Responsibilities
1. **Cluster (LLM).** Group the run's items into stories (same development, event, campaign or debate). Link each story to an existing story from the last 14 days when it is a continuation (`parent_story_id`).
2. **Measure (SQL, no LLM).** For each story compute: item count, distinct sources, social volume and engagement (X, extend), velocity = today's volume / mean daily volume of related keywords over the previous 7 days, number of markets.
3. **Label (LLM with numbers as input).** Assign `emerging`, `hot`, `sustained`, `fading` or `one_off`, a `momentum_score` 0–100, and a one-line rationale grounded in the numbers.
4. **Spot cross-market patterns.** Flag when a global trend is starting to appear in KSA/GCC (a strong Balaconah angle), or when a Saudi conversation is unusually large.

## Inputs
`items` (this run), `items` and `stories` (14-day window), social metrics from `raw_items.engagement`, `RunPlan`.

## Outputs
`stories`, `story_items`, `trend_signals`.

## Output schemas
```python
class StoryCluster(BaseModel):
    item_ids: list[int]
    parent_story_id: int | None
    title_ar: str
    title_en: str | None
    synopsis_ar: str
    markets: list[Market]
    section: SectionKey


class TrendLabel(BaseModel):
    story_ref: int
    label: Literal["emerging", "hot", "sustained", "fading", "one_off"]
    momentum_score: conint(ge=0, le=100)
    rationale: str
```

## Heuristics (defaults in `config/scoring.yaml`)
- `hot`: velocity ≥ 3 and ≥ 3 distinct sources, or social volume in the top decile for the window.
- `emerging`: first seen in the last 48 h, velocity ≥ 2, fewer than 3 sources.
- `sustained`: present on ≥ 3 of the last 5 runs.
- `fading`: velocity < 0.5 for a previously hot story.

## Guardrails
- Labels must be justified by numbers in the rationale; no "viral" without social metrics.
- A story needs at least one non-social source or ≥ 2 independent social accounts.
