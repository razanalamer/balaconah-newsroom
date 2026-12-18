# Deploy

The whole system is one container image (`deploy/Dockerfile`). Its default command applies
database migrations and runs `newsroom run` once. A scheduler starts it every working day.

## Production: Render (decision A11)

`render.yaml` at the repo root is a Render Blueprint that creates:

| Resource | Plan | Est. cost |
|---|---|---|
| Cron job `balaconah-newsroom`, Docker, Frankfurt | `0.5c-512mb`, billed per second while running | ≈ $0.10–0.50/month |
| Postgres 16 `balaconah-newsroom-db`, Frankfurt | `basic-256mb` + storage | ≈ $6–7/month |
| Render workspace | Hobby | $0 |

| Web service `balaconah-snapchat` (the «تعديل» button), Docker, Frankfurt | `starter`, always on | ≈ $7/month |
| Cron job `balaconah-snapchat-prune`, daily 03:30 Riyadh | `0.5c-512mb`, per second | ≈ $0.05/month |

Schedule: `0 3 * * 0-4` (UTC) = Sunday–Thursday 06:00 Riyadh.

### One-time setup

1. Create a Render account at <https://dashboard.render.com/register> (sign in with GitHub) and add a payment card (needed for the paid Postgres).
2. Dashboard → **New** → **Blueprint** → connect GitHub → choose `razanalamer/balaconah-newsroom` → branch `main`.
3. Render shows the two resources and asks for the secret values:
   - `ANTHROPIC_API_KEY` from <https://console.anthropic.com/settings/keys>
   - `SLACK_BOT_TOKEN` (`xoxb-…`) from the Slack app below
4. Click **Apply**. Render builds the image and creates the database.
5. Test without waiting for 06:00: open the cron job → **Trigger Run**. Logs show each stage and the cost.

### Slack app (one time, needs a Slack workspace admin)

1. <https://api.slack.com/apps> → **Create New App** → From scratch → name "Balaconah Newsroom" → your workspace.
2. **OAuth & Permissions** → Bot Token Scopes → add `chat:write`.
3. **Install to Workspace** → copy the **Bot User OAuth Token** (`xoxb-…`).
4. In Slack, invite the bot to the channels: `/invite @Balaconah Newsroom` in `#balaconah-newsroom`, `#newsroom-test` and `#newsroom-ops` (create the last two first).
5. Optional: to point the pipeline at a different channel without a code change, set `SLACK_BRIEFING_CHANNEL` (or `SLACK_TEST_CHANNEL`, `SLACK_OPS_CHANNEL`) in the cron job's **Environment** in Render. Use the channel name or its ID (in Slack, click the channel name; the ID is at the bottom of the window, e.g. `C0123ABCD`).

### Snapchat newsroom in Slack (#balaconah-snapchat)

Posts arrive in the approved layout: an intro message, then one message per post with the designed image and
two buttons, «تعديل» and «تحميل الصورة». «تعديل» opens a window (headline, caption, new photo link, new logo
link); on save the post is re-designed and its image replaced in the same message.

1. Slack app → **OAuth & Permissions** → Bot Token Scopes → add `files:write` and `files:read` (next to `chat:write`; `files:read` lets «تعديل» read uploaded photos) →
   **Reinstall to Workspace**. The token stays the same.
2. Slack app → **Basic Information** → copy the **Signing Secret** → Render → `balaconah-snapchat` →
   **Environment** → `SLACK_SIGNING_SECRET`.
3. Slack app → **Interactivity & Shortcuts** → turn **On** → Request URL
   `https://balaconah-snapchat.onrender.com/slack/events` (the service's own URL, shown at the top of its page
   in Render) → **Save Changes**.
4. In `#balaconah-snapchat` (a private channel): `/invite @Balaconah Newsroom`.
5. Test: `newsroom snap send --posts posts.yaml --slot 06:00 --dry-run` designs the PNGs into `outbox/`
   without sending; drop `--dry-run` to send. A photo smaller than 1080×1150 (after dark margins are trimmed)
   stops the whole send before anything reaches Slack.

### Day-to-day

- A dry run (posts to `#newsroom-test`): cron job → **Shell** → `newsroom run --dry-run`, or change the job's command temporarily.
- Check feeds: `newsroom sources check`.
- Check Slack: `newsroom slack check --post` posts a test message to each channel and explains any error (e.g. `not_in_channel`).
- Every run's stages, counts and cost are in the `runs` table and the job logs; failures and cost overruns are posted to `#newsroom-ops`.

## Local

```bash
cp .env.example .env            # add ANTHROPIC_API_KEY (SLACK_BOT_TOKEN optional)
docker compose up -d db
docker compose run --rm newsroom sh -c "alembic upgrade head && newsroom run --dry-run"
```

Without `SLACK_BOT_TOKEN` the briefing is written to `outbox/` instead of Slack.
