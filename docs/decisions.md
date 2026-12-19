# Decision log

## Settled

| # | Decision | Rationale |
|---|---|---|
| A1 | Python 3.12 runtime | Requested; best ecosystem for feeds, NLP and the Anthropic SDK |
| A2 | Anthropic API (Messages API) for all agents, official `anthropic` SDK | Requested; structured outputs, caching, batches, web search |
| A3 | PostgreSQL as the single shared database and the only channel between agents | Requested; auditable, resumable, no extra queue to run |
| A4 | Slack as the only publishing surface | Requested |
| A5 | Code-controlled pipeline (EIC as Python orchestrator) rather than free-roaming autonomous agents | Fixed daily workflow; cheaper, predictable, testable |
| A6 | Deterministic work in code, judgement in Claude | Lower cost, fewer errors |
| A7 | Arabic-first output; Saudi market weighted highest | Balaconah's audience |
| A8 | Recommended cost package (~$250–280/mo): Opus 5.5 for all agents with batch triage, X API capped at 1,000 posts/day, managed cloud hosting, extend sector monitor if available. Approved by Razan 2026-12-01 | Resolves D2, D3; D1 narrowed to GCP or Render; D4 = free sources first |
| A9 | Briefing posts to the existing Slack channel `#balaconah-newsroom` (ops alerts and tests in separate channels). Approved 2026-12-01 | Razan's choice |
| A11 | Hosting on Render (Blueprint in `render.yaml`): weekday cron job + Postgres 16 in Frankfurt, ≈ $7/month. Chosen 2026-12-01 because extend's Google Cloud access is unknown | Simplest managed option; can move to GCP later with the same image |
| A12 | Social media scan (TikTok, Instagram, X) through Monid (monid.ai), pay per call, capped at $1 per run in code. Approved by Razan 2026-12-09 as a test on Monid's $1 free credit; funding it (≈ $5–20/month) needs a second OK once real costs are known | Razan wants hot topics caught within the first 1–2 days; social media moves before news sites |
| A10 | Code lives in a private GitHub repo `balaconah-newsroom` under Razan's account. Approved 2026-12-01 | Razan's choice |
| A13 | Snapchat news track: its own wider scope (all brand, influencer and business news; Saudi first, GCC second) and four 9:16 templates from the Balaconah design system in `templates/snapchat/`, rotated in order when publishing. Templates approved by Razan 2026-12-17 | Ready-to-publish visuals; rotation keeps the feed varied |
| A15 | Snapchat design revised by Razan 2026-12-17: only the blue template (`1-blue-band`) is used, replacing A13's four-template rotation; smaller headline (60px); no category tag/strip on the image; no source line on the image; photo always 1080×1150 (enlarged twice the same day); Balaconah logo 70px wide (below the design system 90px minimum) 120px from the bottom, slightly inside the cautious Snapchat margins, all at Razan's request | Cleaner, more consistent feed |
| A18 | Snapchat newsroom runs 7 days a week (not Sun–Thu like the main briefing), with a minimum of 15 posts a day; `schedule` in config/snapchat.yaml. Set by Razan 2026-12-17 | Snapchat audience is daily; volume target |
| A25 | Snapchat: NO text in the top 192px of any design, including text inside photos, screenshots and logos (Snapchat's top buttons cover it; Razan 2026-12-19). The template keeps all its own text and logos below it; the story agent crops each chosen photo to the strip that lands there and asks Claude (`snapchat_photo_check`, Opus 5.5, effort low, one small image per photo, ≈ $0.01 each) whether any text shows; if so it tries the story's next photo, and a story with no clean photo is skipped. Screenshot embeds (e.g. a tweet) go over the lower part of the real story photo, never at the top | Razan's standing rule |
| A24 | Snapchat story agent (ADR). A fifth, standalone job outside the briefing pipeline: `newsroom snap run --slot 06:00|18:00`, run by two Render crons (`balaconah-snapchat-morning` 03:00 UTC, `balaconah-snapchat-evening` 15:00 UTC, every day). Code collects candidates (Google News queries, brand/design/entertainment RSS, the main newsroom sources, Monid X probe of named accounts, capped $0.30/run), dedupes against the last 4 days of `snap_posts`, finds the real story photo (og/JSON-LD/tweet media, bigger variants, ≤2× upscale, min-size check) and the company logo (bundled library, then site icons/SVG). ONE Claude call (`snapchat_editor`, Opus 5.5, structured output) ranks picks and writes headline + caption. Well-known brand/IP names stay in English (Razan 2026-12-19) and render as isolated LTR runs. Est. ≈ $0.3–0.4/run, ≈ $20/month. Razan asked for automatic 6 AM/6 PM sends 2026-12-19 | One judgement call, all fetching in code; same Slack delivery as manual sends |
| A23 | Snapchat posts use Balaconah's brand fonts: Canela Arabic for headlines, Objektiv Mk1 for captions, committed in `src/newsroom/snapchat/assets/fonts/` (private repo). Balaconah has bought them and uses them on its website and social accounts; IBM Plex Sans Arabic stays as fallback. These are the only font files Balaconah has (from Razan and the Balaconah design system); they cover all Arabic letters, digits and punctuation used in posts | Razan 2026-12-18 |
| A22 | Snapchat Slack delivery built to the approved mock-up (Razan 2026-12-18): intro + one message per post (image, «تعديل», «تحميل الصورة»); «تعديل» re-renders in an always-on Render web service (A14) and replaces the image in place. Photos under 1080×1150 after trimming dark margins are refused; photo bytes kept 3 days (`snap_posts`, migration 0004). Intro adds «الصباح»/«المساء» for the two daily sends | Approved mock-up + A14, A21 |
| A21 | Snapchat newsroom sends to Slack twice a day, morning and 18:00 Riyadh, 7 days a week; the 15+ daily posts are split across both runs (`schedule.send_times_riyadh`; morning time 06:00 assumed until Razan confirms). Razan 2026-12-18 | Her request |
| A20 | Snapchat editorial scope: Saudi first, other GCC second, ALWAYS ignore UAE-centric news; every day mixes business/brand news with fun pop-culture/brand stories (`editorial` in config/snapchat.yaml). Razan 2026-12-18 | Her request |
| A19 | Snapchat brand-logo box back at the photo's bottom-left corner (260×130, flush left and with the photo's bottom edge), replacing A17's top-right box. Rest of A17 stands. Razan 2026-12-18 | Her request |
| A17 | Snapchat template: ONE template, `beige`, for all news (no rotation). Brand logo in a smaller white box (200×100) at the photo's top right, 192px from the top; no news-type label. Replaces A16 rotation. Confirmed by Razan 2026-12-17 | Simpler, consistent feed; logo out of the way of faces and text |
| A16 | Snapchat colours: posts rotate blue → white → beige (`1-blue-band`, `2-white`, `3-beige`), same layout; on white and beige the headline and Balaconah logo are blue. Chosen by Razan 2026-12-17 | Consistent layout, varied feed |
| A14 | Snapchat posts go to a new Slack channel `#balaconah-snapchat` as PNG + caption with an «تعديل» button (Slack form to change headline, caption, photo or template, then re-render). Needs an always-on Render web service for Slack interactivity, ≈ $7/month. Approved by Razan 2026-12-17 | Everything stays in Slack; edits without a designer |

## Open (need Razan's approval)

| # | Question | Recommendation | Alternatives |
|---|---|---|---|
| D2 | Model tier | Opus 5.5 for all agents with batch triage (≈ $95–130/mo); test Haiku 5.5 for triage in Phase 2 | Haiku 5.5 triage from day one (≈ $60–70/mo) |
| D3 | X API budget | Pay-per-use, capped at 1,000 posts/day (≈ $110/mo) | 500/day (≈ $55), none (rely on extend) |
| D4 | News search | Free sources first (RSS, Google News RSS, GDELT) + capped Claude web search; review a paid news API after Phase 2 | Paid news API from the start (≈ $100–400/mo) |
| D5 | extend social listening | Ask extend for a sector keyword monitor and a service API key | Skip; X API only |
| D6 | Working week and time | Sunday–Thursday, run 06:00, briefing by ~06:30 Riyadh | Monday–Friday; different time |
| D7 | Briefing language | Arabic, with English proper nouns and source titles as published | Bilingual; English |
