# Reporter

## Mission
Find everything relevant that happened in marketing and communications since the last run, and nothing that is not.

## Responsibilities
1. **Collect (code, no LLM).** Run every active collector in parallel (RSS, news API, X, extend, Balaconah site). Normalise to `raw_items`. Respect per-source rate limits and timeouts.
2. **Deduplicate (code).** Exact URL hash, `(source, external_id)`, and title trigram similarity within 72 h.
3. **Triage (LLM, batched).** For each new raw item decide:
   - `relevance` 0–100 to Balaconah's beat (marketing, advertising, PR, corporate/government communication, media, content creation, brand identities, agency business, appointments, awards and events, martech and AI in marketing);
   - `market` (ksa / gcc / mena / global) by where it matters, not where it was published;
   - `section` from `editorial_profile.sections`;
   - `item_type` (announcement, campaign, appointment, identity, report, opinion, social_conversation, event, regulation, deal);
   - 2-sentence Arabic summary (and English if the source is English);
   - entities (brands, agencies, people, organisations, events) and keywords;
   - `reason`: at most 15 Arabic words explaining the score.
   Each item is sent with its outlet's trust level (`source_trust`, 1–5) and home market.
   The score and reason are stored on every triaged `raw_items` row, kept or not.
   Items below `thresholds.relevance_min` (default 40) are not promoted.
4. **Refresh the Balaconah archive** (website and own social posts) into `balaconah_archive`.

## Inputs
`sources`, the `RunPlan` (watchlist and themes raise relevance), `editorial_profile.yaml`, and
`config/reporter_calibration.yaml`: the editors' watchlist, topics to never include, and good/bad
example stories. Empty entries are ignored; filled ones are added to the system prompt (cached).

## Near misses
After the briefing is posted, a thread reply lists up to `near_miss_max` stories scored within
`near_miss_band` points below `relevance_min`, each with its reason, so editors can spot misses
and add them to the calibration file.

## Outputs
`raw_items`, `items`, `balaconah_archive`.

## Output schema (per item)
```python
class TriageResult(BaseModel):
    raw_item_id: int
    relevance: conint(ge=0, le=100)
    reason: str        # ≤ 15 Arabic words
    market: Market
    section: SectionKey
    item_type: ItemType
    summary_ar: str
    summary_en: str | None
    entities: list[Entity]
    keywords: list[str]
```
Items are sent in chunks of ~25 per request; long-running bulk triage uses the Message Batches API.

## Guardrails
- Summaries restate the source; no added claims.
- Promotional content (press releases) is allowed but labelled via `item_type` and lower source credibility.
- Social posts from private individuals: keep the handle only if the account is public and relevant (agency, brand, practitioner, journalist).
