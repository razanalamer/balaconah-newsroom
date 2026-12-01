# Deploy

The whole system is one container image (`deploy/Dockerfile`) whose default command applies
database migrations and runs `newsroom run` once. A scheduler starts it every working day.

## Local

```bash
cp .env.example .env            # add ANTHROPIC_API_KEY (SLACK_BOT_TOKEN optional)
docker compose up -d db
docker compose run --rm newsroom sh -c "alembic upgrade head && newsroom run --dry-run"
```

Without `SLACK_BOT_TOKEN` the briefing is written to `outbox/` instead of Slack.

## Production

Pending decision D1 (Google Cloud if extend has a project, otherwise Render). Both need:

| Need | Value |
|---|---|
| Schedule | `0 6 * * 0-4` in `Asia/Riyadh` (Sunday–Thursday 06:00) |
| Command | default image CMD |
| Timeout | 90 minutes |
| Secrets | `ANTHROPIC_API_KEY`, `DATABASE_URL`, `SLACK_BOT_TOKEN` |
| Database | Managed PostgreSQL 16 with `pg_trgm`, daily backups |

The Slack app needs the `chat:write` scope and must be invited to `#balaconah_newsroom`,
`#newsroom-test` and `#newsroom-ops`.
