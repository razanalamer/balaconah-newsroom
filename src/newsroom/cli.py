"""Command-line entry point.

newsroom run [--dry-run]        full pipeline (dry run posts to the Slack test channel)
newsroom sources check          fetch every configured feed once and report status
newsroom snap render ...        design one Snapchat news post as a 1080×1920 PNG
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import structlog
import typer

from newsroom.collectors.balaconah_site import ArchiveEntry, enrich_titles, fetch_archive
from newsroom.config import get_env, load_config
from newsroom.db.session import session_scope
from newsroom.llm import LLM
from newsroom.orchestration.editor_in_chief import EditorInChief, RunDeps, build_collectors
from newsroom.publishing.slack import SlackPublisher

RIYADH = ZoneInfo("Asia/Riyadh")

app = typer.Typer(no_args_is_help=True, add_completion=False)
sources_app = typer.Typer(no_args_is_help=True)
app.add_typer(sources_app, name="sources")
snap_app = typer.Typer(no_args_is_help=True)
app.add_typer(snap_app, name="snap")


def _configure_logging() -> None:
    level = getattr(logging, get_env().log_level.upper(), logging.INFO)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Post to the Slack test channel."),
    skip_archive: bool = typer.Option(False, help="Skip the Balaconah archive sync."),
) -> None:
    """Run the daily pipeline once."""
    _configure_logging()
    config = load_config(env=get_env())
    env = get_env()
    missing = [
        name
        for name, value in (
            ("ANTHROPIC_API_KEY", env.anthropic_api_key),
            ("SLACK_BOT_TOKEN", env.slack_bot_token),
        )
        if not value and (name == "ANTHROPIC_API_KEY" or env.newsroom_env == "prod")
    ]
    if missing:
        typer.echo(f"ERROR: missing environment variable(s): {', '.join(missing)}", err=True)
        raise typer.Exit(code=2)
    archive_url = next((s.url for s in config.sources if s.kind == "balaconah_site"), None)

    def archive() -> list[ArchiveEntry]:
        assert archive_url
        entries = fetch_archive(archive_url)
        enrich_titles(entries)
        return entries

    deps = RunDeps(
        llm=LLM(config),
        publisher=SlackPublisher(env.slack_bot_token),
        collectors=build_collectors(config, env.monid_api_key),
        archive_fetcher=None if (skip_archive or not archive_url) else archive,
    )
    with session_scope() as session:
        outcome = EditorInChief(session, config, deps).run(dry_run=dry_run)
    typer.echo(f"run {outcome.run_id}: {outcome.status}, cost ${outcome.cost_usd}")
    for st in outcome.stages:
        typer.echo(f"  {st.stage:<18} {st.status:<8} {st.counts}")
        for w in st.warnings[:5]:
            typer.echo(f"      ! {w}")
    if outcome.status == "failed":
        raise typer.Exit(code=1)


@sources_app.command("check")
def sources_check(hours: int = typer.Option(72, help="Count items newer than this.")) -> None:
    """Fetch every configured feed once and print how many recent items each returns."""
    config = load_config(env=get_env())
    since = datetime.now(UTC) - timedelta(hours=hours)
    bad = 0
    for c in build_collectors(config):
        try:
            n = len(c.collect(since))
            typer.echo(f"OK    {c.key:<45} {n} items")
        except Exception as exc:  # noqa: BLE001
            bad += 1
            typer.echo(f"FAIL  {c.key:<45} {type(exc).__name__}: {str(exc)[:100]}")
    raise typer.Exit(code=1 if bad else 0)


slack_app = typer.Typer(no_args_is_help=True)
app.add_typer(slack_app, name="slack")


@slack_app.command("check")
def slack_check(
    post: bool = typer.Option(False, "--post", help="Also post a test message to every channel."),
) -> None:
    """Check the Slack token and (with --post) that the bot can post to each configured channel."""
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    token = get_env().slack_bot_token
    if not token:
        typer.echo("FAIL  SLACK_BOT_TOKEN is not set")
        raise typer.Exit(code=1)
    client = WebClient(token=token)
    try:
        auth = client.auth_test()
        typer.echo(f"OK    token works: bot '{auth['user']}' in workspace '{auth['team']}'")
    except SlackApiError as exc:
        typer.echo(f"FAIL  token rejected by Slack: {exc.response.get('error')}")
        raise typer.Exit(code=1) from exc
    if not post:
        return
    s = load_config(env=get_env()).settings.slack
    bad = 0
    for channel in (s.briefing_channel, s.test_channel, s.ops_channel):
        try:
            client.chat_postMessage(
                channel=channel.lstrip("#"), text="Balaconah Newsroom: connection test ✅"
            )
            typer.echo(f"OK    posted to {channel}")
        except SlackApiError as exc:
            bad += 1
            err = exc.response.get("error")
            hint = {
                "not_in_channel": "invite the bot: /invite @Balaconah Newsroom",
                "channel_not_found": "check the channel name, or invite the bot if it is private",
                "missing_scope": "add the chat:write scope and reinstall the app",
            }.get(str(err), "")
            typer.echo(f"FAIL  {channel}: {err}  {hint}")
    raise typer.Exit(code=1 if bad else 0)


if __name__ == "__main__":
    app()


@snap_app.command("render")
def snap_render(
    headline: Annotated[str, typer.Option(help="Arabic headline, names inside «».")],
    photo: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="The story's photo.")],
    caption: Annotated[str, typer.Option(help="One or two lines under the headline.")] = "",
    source: Annotated[str, typer.Option(help="Source name, e.g. «وكالة بلومبرغ».")] = "",
    template: Annotated[
        str | None, typer.Option(help="Template name; default: all configured.")
    ] = None,
    out_dir: Annotated[Path, typer.Option(help="Where the PNGs go.")] = Path("outbox/snapchat"),
) -> None:
    """Design one Snapchat news post in Balaconah's templates (no Slack, no database)."""
    from newsroom.snapchat.design import SnapPost, load_settings, render_post

    post = SnapPost(
        headline=headline, caption=caption, source=source, photo=photo, published=datetime.now(RIYADH).date()
    )
    for name in [template] if template else load_settings().templates:
        typer.echo(render_post(post, name, out_dir / f"{name}.png"))
