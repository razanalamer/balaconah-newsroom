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
    priority_themes: list[str]  # max 5
    watchlist_entities: list[str]
    market_emphasis: dict[Market, Literal["normal", "high"]]
    target_recommendations: int  # 6–15
    notes_for_agents: str


class Briefing(BaseModel):  # template approved by Razan, 2026-12-02
    greeting_ar: str  # «صبحكم الله بالخير، أحوال الطقس اليوم في بلكونة تشير إلى…» + highlights
    top_stories: list[BriefingStory]  # no fixed number; Saudi first (~90%), then significant global
    trends: Trends  # «تستحق انتباهكم»: creative, platforms, industry, idea for Balaconah
    watch_list_ar: list[str]  # «على الرادار من بعيد»
```

## Briefing layout in Slack (approved template)
```
📰 موجز بلكونة اليومي
الأربعاء ٢ ديسمبر ٢٠٢٦
صبحكم الله بالخير، أحوال الطقس اليوم في بلكونة تشير إلى… [ملخص أهم الأخبار]

🇸🇦 السعودية
١. [عنوان يذكر الأسماء صراحةً]
[جملتان: ماذا حدث، ومن، ومتى]
لماذا يهمّنا: [جملة واحدة]
القسم المقترح: [أخبار / تعيينات / هويات / مكتبة الإعلانات]
المصدر: [اسم المصدر ← رابط]

🌍 عالميًا
١. [عنوان] / [جملتان] / لماذا يهمّنا: [أثره على السوق السعودي] / المصدر

📈 تستحق انتباهكم
🎨 إبداع وحملات: […] أمثلة: [علامة ١]، [علامة ٢]
📱 منصات ومحادثات: […]
💼 صناعة ووكالات: […]
💡 فكرة لبلكونة: [زاوية تغطية مقترحة]

👀 على الرادار من بعيد
• [بداية ترند، أو حدث مهم قادم بتاريخه، مثل إطلاق لعبة «GTA» (لا شائعات ولا معلومات مجهولة)]
```
- Every line starts with a right-to-left mark so mixed Arabic/Latin lines stay aligned.
- Sections with nothing to show are left out; empty trend lines are skipped.
- Thread reply: stories the Reporter scored just below the cut, with reasons.
- Changes to this layout need Razan's approval on a mock-up first.

## Guardrails
- Never invent facts or sources; only cite URLs present in the run's data.
- Never post outside the configured channels.
- Stop and alert ops if run cost exceeds `limits.run_cost_ceiling_usd`.
