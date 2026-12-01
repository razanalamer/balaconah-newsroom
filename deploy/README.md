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
