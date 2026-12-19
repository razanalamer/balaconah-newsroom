# Trend Analyst

## Mission
Turn a pile of items into a small set of stories and tell the newsroom which ones are gaining momentum and being talked about.

## Responsibilities
1. **Cluster (LLM).** Group the run's items into stories (same development, event, campaign or debate). Link each story to an existing story from the last 14 days when it is a continuation (`parent_story_id`).
2. **Measure (SQL, no LLM).** For each story compute: item count, distinct sources, social volume and engagement (X, extend), velocity = today's volume / mean daily volume of related keywords over the previous 7 days, number of markets.
3. **Label (code, no LLM).** Assign `emerging`, `hot`, `sustained`, `fading` or `one_off`, a `momentum_score` 0–100, and an Arabic rationale built from the numbers (e.g. «في ٦ مصادر خلال يومين»), following `config/scoring.yaml` `trend_rules`. Doing this in code keeps every label provable from the data (CLAUDE.md: velocity maths stays in Python).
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

    area: Literal["creative", "platforms", "industry", "other"]


# Labels are computed in code (agents/trend_analyst.py: label_for) and stored in trend_signals.
```

## Phase 2 notes
- Clustering is one Opus call per run (all of today's items + up to 150 recent story titles).
- Without social data (until Phase 3), momentum = distinct outlets and days, and velocity
  = today's items / mean daily items of the story's chain over the last 7 days.
- The briefing shows a tag under «تستحق انتباهكم» lines (`briefing.trend_tags` in settings),
  switched on after Razan approves the mock-up.

## Heuristics (defaults in `config/scoring.yaml`)
- `hot`: velocity ≥ 3 and ≥ 3 distinct sources, or social volume in the top decile for the window.
- `emerging`: first seen in the last 48 h, velocity ≥ 2, fewer than 3 sources.
- `sustained`: present on ≥ 3 of the last 5 runs.
- `fading`: velocity < 0.5 for a previously hot story.

## Guardrails
- Labels must be justified by numbers in the rationale; no "viral" without social metrics.
- A story needs at least one non-social source or ≥ 2 independent social accounts.

## Catching a topic in its first two days

Razan's rule (2026-12-09): a hot topic must be caught within its first 1–2 days. The labels already
work from day one: a new topic in 3+ sources is `hot` and one picked up twice is `emerging`, with no
history needed. The slow part is the sources, because news sites often write about a topic a day
after it spreads on social media. So the Reporter also reads a social media scan:

- `collectors/monid.py` calls Monid (monid.ai), one API key with pay-per-call access to TikTok,
  Instagram and X data. Each probe in `config/sources.yaml` (`social.probes`) is one call: TikTok's
  Saudi trending feed and marketing hashtags, Instagram popular posts for marketing topics, and X
  posts from Razan's watch accounts and Arabic marketing keywords.
- Posts become raw items under sources named تيك توك / إنستغرام / إكس, so a topic on TikTok,
  Instagram and X counts as three sources and is `hot` on its first day.
- Only the most engaged recent posts are kept (`max_items` per probe, `min_engagement`), so triage
  stays cheap. The Reporter treats posts as signals, never as confirmed news.
- Cost control in code: `maxCost` on every call, and no new call once `max_usd_per_run` ($1) is
  spent. The spend is added to the run's cost. A failed probe is skipped and listed in the collect
  stage's warnings; it never fails the run.
- The scan is off until `MONID_API_KEY` is set. Probe inputs follow each endpoint's schema from
  `monid inspect` (free); fix a probe in YAML if its warning says `VALIDATION_FAILED`.
- Official accounts (`social.official_accounts.handles`): every post from Saudi government bodies,
  giga-projects, banks and big brands is read each run, whatever its engagement, as X searches of
  15 handles (`(from:a OR from:b …) since:<date>`). These run first so the budget never cuts them.
  The Reporter scores a "new look" post («ملامح جديدة», «حلّة جديدة») as a rebrand even without the
  word «هوية»: the SCFPA identity (Dec 2026) was announced only that way, only on X.
- `{since}` in any probe input becomes the run's start date, so keyword searches sorted by Top
  return the top of the last day, not of all time.
- If the scan is off (no key) or every probe failed, a note goes under the briefing in Slack the
  same morning. In Dec 2026 the key was missing for a week and nobody could tell.
