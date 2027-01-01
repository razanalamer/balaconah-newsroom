"""Command-line entry point.

newsroom run [--dry-run]        full pipeline (dry run posts to the Slack test channel)
newsroom sources check          fetch every configured feed once and report status
newsroom snap render ...        design one Snapchat news post as a 1080×1920 PNG
newsroom snap send --posts F   check, design and send a batch of Snapchat posts to Slack
newsroom snap serve            web service for the «تعديل» button in Slack
newsroom snap prune            drop old photo bytes kept for «تعديل»
newsroom snap story --job J      one step of the brand stories: ideas, text, design (A53)
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import structlog
import typer

from newsroom.collectors.balaconah_site import ArchiveEntry, enrich_titles, fetch_archive
from newsroom.config import get_env, load_config
from newsroom.db.models import SnapStoryWeek
from newsroom.db.session import session_scope
from newsroom.llm import LLM
from newsroom.orchestration.editor_in_chief import EditorInChief, RunDeps, build_collectors
from newsroom.publishing.slack import SlackPublisher

RIYADH = ZoneInfo("Asia/Riyadh")
# Printed by `snap suggest` / `snap revise` once they have answered in Slack; the web service posts a
# fallback message when a child process ends without it (killed, timed out, crashed early).
REPLIED = "SLACK_REPLIED"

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


@snap_app.command("render")
def snap_render(
    headline: Annotated[str, typer.Option(help="Arabic headline, names inside «».")],
    photo: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="The story's photo.")],
    caption: Annotated[str, typer.Option(help="One or two lines under the headline.")] = "",
    source: Annotated[str, typer.Option(help="Source name, e.g. «وكالة بلومبرغ».")] = "",
    template: Annotated[str | None, typer.Option(help="Template name; default: all configured.")] = None,
    out_dir: Annotated[Path, typer.Option(help="Where the PNGs go.")] = Path("outbox/snapchat"),
) -> None:
    """Design one Snapchat news post in Balaconah's templates (no Slack, no database)."""
    from newsroom.snapchat.design import SnapPost, load_settings, render_post

    post = SnapPost(
        headline=headline, caption=caption, source=source, photo=photo, published=datetime.now(RIYADH).date()
    )
    for name in [template] if template else load_settings().templates:
        typer.echo(render_post(post, name, out_dir / f"{name}.png"))


def _load_bytes(ref: str, base: Path) -> bytes:
    """A post's photo or logo: a URL, or a file path relative to the posts file."""
    if ref.startswith(("http://", "https://")):
        import httpx

        from newsroom.snapchat.slack import fetch_bytes

        with httpx.Client(headers={"User-Agent": "BalaconahNewsroom/1.0"}) as http:
            return fetch_bytes(ref, http)
    path = Path(ref)
    return (path if path.is_absolute() else base / path).read_bytes()


@snap_app.command("send")
def snap_send(
    posts: Annotated[
        Path,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="YAML list of posts: headline, caption, photo, logo (path or URL), source, source_urls.",
        ),
    ],
    slot: Annotated[str, typer.Option(help="Send time in Riyadh, as in config/snapchat.yaml.")] = "06:00",
    dry_run: Annotated[
        bool, typer.Option(help="Check photos and design the PNGs into outbox/; send nothing.")
    ] = False,
) -> None:
    """Check, design and send a batch of Snapchat posts to #balaconah-snapchat."""
    import yaml

    from newsroom.snapchat.design import load_settings
    from newsroom.snapchat.photos import PhotoError, prepare_logo, prepare_photo
    from newsroom.snapchat.slack import OutgoingPost, resolve_channel, send_posts

    settings = load_settings()
    if slot not in settings.schedule.send_times_riyadh:
        raise typer.BadParameter(f"slot must be one of {settings.schedule.send_times_riyadh}")
    entries = yaml.safe_load(posts.read_text(encoding="utf-8")) or []
    outgoing = [
        OutgoingPost(
            headline=e["headline"],
            caption=e.get("caption", ""),
            photo=_load_bytes(e["photo"], posts.parent),
            company_logo=_load_bytes(e["logo"], posts.parent) if e.get("logo") else None,
            source=e.get("source", ""),
            source_urls=list(e.get("source_urls", [])),
            note=e.get("note", ""),
        )
        for e in entries
    ]
    today = datetime.now(RIYADH).date()
    if dry_run:
        from newsroom.snapchat.design import SnapPost, render_post

        out_dir = Path("outbox/snapchat") / f"{today:%Y%m%d}-{slot[:2]}"
        tmp = out_dir / "src"
        tmp.mkdir(parents=True, exist_ok=True)
        for n, p in enumerate(outgoing, start=1):
            try:
                photo, _ = prepare_photo(p.photo)
                logo = prepare_logo(p.company_logo) if p.company_logo else None
            except PhotoError as exc:
                typer.echo(f"post {n}: {exc}", err=True)
                raise typer.Exit(code=1) from exc
            (tmp / f"{n:02d}.jpg").write_bytes(photo)
            logo_path = None
            if logo:
                logo_path = tmp / f"{n:02d}-logo.png"
                logo_path.write_bytes(logo)
            post = SnapPost(
                headline=p.headline,
                caption=p.caption,
                published=today,
                photo=tmp / f"{n:02d}.jpg",
                company_logo=logo_path,
            )
            typer.echo(render_post(post, settings.templates[0], out_dir / f"{n:02d}.png"))
        return

    env = get_env()
    if not env.slack_bot_token:
        raise typer.BadParameter("SLACK_BOT_TOKEN is not set; use --dry-run to design without sending.")
    from slack_sdk import WebClient

    client = WebClient(token=env.slack_bot_token)
    channel = resolve_channel(env.slack_snapchat_channel)
    with session_scope() as s:
        rows = send_posts(s, client, channel, outgoing, today, slot)
    typer.echo(f"sent {len(rows)} posts to {channel}")


@snap_app.command("serve")
def snap_serve(
    migrate: Annotated[bool, typer.Option(help="Apply database migrations before starting.")] = True,
) -> None:
    """Run the web service that answers the «تعديل» button (always-on Render service)."""
    if migrate:
        from alembic import command
        from alembic.config import Config as AlembicConfig

        command.upgrade(AlembicConfig("alembic.ini"), "head")
    from newsroom.snapchat.server import serve

    serve()


@snap_app.command("prepare")
def snap_prepare(
    slot: Annotated[str, typer.Option(help="Send time in Riyadh, as in config/snapchat.yaml.")],
    out: Annotated[Path, typer.Option(help="Folder for posts.yaml and the checked photos and logos.")],
) -> None:
    """Find today's stories, write the posts, find photos and logos; save them as a posts.yaml batch."""
    import yaml

    from newsroom.snapchat.agent import default_deps, load_agent_opts, prepare_posts

    env = get_env()
    config = load_config(env=env)
    opts = load_agent_opts()
    deps = default_deps(config, opts, LLM(config), env.monid_api_key)
    today = datetime.now(RIYADH).date()
    with session_scope() as s:
        prepared = prepare_posts(s, config, opts, deps, slot, today)
    if not prepared:
        typer.echo("no posts were ready (no candidates, or no usable photos)", err=True)
        raise typer.Exit(code=1)
    (out / "src").mkdir(parents=True, exist_ok=True)
    batch: list[dict[str, object]] = []
    for n, p in enumerate(prepared, start=1):
        logo = "logo" if p.logo_found else "NO LOGO"
        typer.echo(f"{n:02d}. [{p.pick.region}/{p.pick.kind}/{logo}] {p.post.headline} | {p.post.caption}")
        typer.echo(f"    photo: {p.photo_url}")
        (out / "src" / f"{n:02d}.jpg").write_bytes(p.post.photo)
        entry: dict[str, object] = {
            "headline": p.post.headline,
            "caption": p.post.caption,
            "photo": f"src/{n:02d}.jpg",
            "source": p.post.source,
            "source_urls": list(p.post.source_urls),
        }
        if p.post.note:
            entry["note"] = p.post.note
        if p.post.company_logo:
            (out / "src" / f"{n:02d}-logo.png").write_bytes(p.post.company_logo)
            entry["logo"] = f"src/{n:02d}-logo.png"
        batch.append(entry)
    (out / "posts.yaml").write_text(
        yaml.safe_dump(batch, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


@snap_app.command("run")
def snap_run(
    slot: Annotated[str, typer.Option(help="Send time in Riyadh, as in config/snapchat.yaml.")] = "06:00",
    dry_run: Annotated[
        bool,
        typer.Option(help="Find and design the posts into a preview folder; send nothing."),
    ] = False,
) -> None:
    """Find today's stories and send them (run by the crons).

    Finding the stories and designing them run in two separate processes, so the memory used to collect
    hundreds of items is given back before Chromium starts: together they ran out of Render's 512 MB.
    """
    import secrets
    import subprocess
    import sys
    import tempfile

    from newsroom.snapchat.design import load_settings
    from newsroom.snapchat.server import PREVIEW_ROOT

    if slot not in load_settings().schedule.send_times_riyadh:
        raise typer.BadParameter(f"slot must be one of {load_settings().schedule.send_times_riyadh}")
    today = datetime.now(RIYADH).date()
    if dry_run:
        out = PREVIEW_ROOT / f"{today:%Y%m%d}-{slot[:2]}-agent-{secrets.token_hex(8)}"
    else:
        out = Path(tempfile.mkdtemp(prefix="snap-run-"))
    cmd = [sys.executable, "-m", "newsroom.cli", "snap", "prepare", "--slot", slot, "--out", str(out)]
    found = subprocess.run(cmd, check=False)
    if found.returncode != 0 and not dry_run:  # nothing has reached Slack yet, so a second try is safe
        typer.echo(f"prepare failed ({found.returncode}); trying once more", err=True)
        found = subprocess.run(cmd, check=False)
    if found.returncode != 0:
        if not dry_run:
            _alert_failed_send(slot)
        raise typer.Exit(code=found.returncode or 1)
    posts = out / "posts.yaml"
    if dry_run:
        _design_batch(posts, out)
        typer.echo(
            f"preview: /preview/{out.name}/01.png  send: newsroom snap send --posts {posts} --slot {slot}"
        )
        return
    try:
        snap_send(posts=posts, slot=slot, dry_run=False)
    except Exception:
        _alert_failed_send(slot)
        raise


def _alert_failed_send(slot: str) -> None:
    """Say in the channel that this send failed: on 29 Dec 2026 the team found out by themselves."""
    from slack_sdk import WebClient

    from newsroom.snapchat.slack import post_send_alert, resolve_channel

    env = get_env()
    if env.slack_bot_token:
        post_send_alert(
            WebClient(token=env.slack_bot_token), resolve_channel(env.slack_snapchat_channel), slot
        )


def _design_batch(posts: Path, out: Path) -> None:
    """Design every post of a posts.yaml batch into out/NN.png (the preview of a dry run)."""
    import yaml

    from newsroom.snapchat.design import SnapPost, load_settings, render_post

    template = load_settings().templates[0]
    today = datetime.now(RIYADH).date()
    for n, e in enumerate(yaml.safe_load(posts.read_text(encoding="utf-8")) or [], start=1):
        post = SnapPost(
            headline=e["headline"],
            caption=e.get("caption", ""),
            published=today,
            photo=posts.parent / e["photo"],
            company_logo=posts.parent / e["logo"] if e.get("logo") else None,
        )
        typer.echo(render_post(post, template, out / f"{n:02d}.png"))


@snap_app.command("prune")
def snap_prune() -> None:
    """Drop photo and logo bytes older than slack.photo_retention_days (the text is kept)."""
    from newsroom.snapchat.design import load_settings
    from newsroom.snapchat.slack import prune_photos
    from newsroom.snapchat.stories import load_stories
    from newsroom.snapchat.story_slack import prune_story_photos

    days = load_settings().slack.photo_retention_days
    with session_scope() as s:
        n = prune_photos(s, days, datetime.now(RIYADH))
    typer.echo(f"pruned photos from {n} posts older than {days} days")
    keep = load_stories().limits.photo_retention_days
    with session_scope() as s:
        n = prune_story_photos(s, keep, datetime.now(RIYADH).date())
    typer.echo(f"pruned {n} brand-story pictures published more than {keep} days ago")


# Last, so every command above is registered (`snap run` starts `python -m newsroom.cli snap prepare`).
@snap_app.command("suggest")
def snap_suggest(
    url: Annotated[str, typer.Option(help="The link a team member pasted in #balaconah-snapchat.")],
    channel: Annotated[str, typer.Option(help="Slack channel ID of that message.")],
    thread_ts: Annotated[str, typer.Option(help="Timestamp of that message; the post is its reply.")],
    user: Annotated[str, typer.Option(help="Slack user ID of whoever suggested it.")],
) -> None:
    """Turn a suggested link into a designed post, replying under the link (run by the web service)."""
    from slack_sdk import WebClient

    from newsroom.snapchat.agent import default_deps, load_agent_opts
    from newsroom.snapchat.photos import PhotoError
    from newsroom.snapchat.slack import send_suggestion
    from newsroom.snapchat.suggest import SuggestionError, prepare_suggestion

    env = get_env()
    if not env.slack_bot_token:
        raise typer.BadParameter("SLACK_BOT_TOKEN is not set.")
    client = WebClient(token=env.slack_bot_token)
    config = load_config(env=env)
    opts = load_agent_opts()
    deps = default_deps(config, opts, LLM(config), None)
    today = datetime.now(RIYADH).date()
    try:
        with session_scope() as s:
            ready = prepare_suggestion(s, config, opts, deps, url, today)
            send_suggestion(s, client, channel, thread_ts, ready.post, user, today)
        typer.echo(f"suggestion posted: {ready.post.headline}\n{REPLIED}")
    except (SuggestionError, PhotoError) as exc:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=f"لم أصمّم هذا الاقتراح: {exc}")
        typer.echo(REPLIED)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text="حدث خطأ أثناء تصميم هذا الاقتراح. حاول مرة أخرى بعد قليل.",
        )
        typer.echo(REPLIED)
        raise exc
    finally:  # the 👀 means "working on it": take it off once done, whatever happened
        with contextlib.suppress(Exception):
            client.reactions_remove(channel=channel, timestamp=thread_ts, name="eyes")


@snap_app.command("revise")
def snap_revise(
    channel: Annotated[str, typer.Option(help="Slack channel ID of the reply.")],
    thread_ts: Annotated[str, typer.Option(help="The thread the reply is in.")],
    ts: Annotated[str, typer.Option(help="Timestamp of the reply.")],
    user: Annotated[str, typer.Option(help="Slack user ID of whoever replied.")],
    text: Annotated[str, typer.Option(help="What the reply says.")],
    file: Annotated[list[str] | None, typer.Option(help="Images attached to the reply (Slack URLs).")] = None,
) -> None:
    """Change a post as a team member asked in its thread (run by the web service)."""
    from slack_sdk import WebClient

    from newsroom.snapchat.agent import default_deps, load_agent_opts
    from newsroom.snapchat.photos import PhotoError
    from newsroom.snapchat.revise import (
        RevisionError,
        linked_images,
        post_in_thread,
        refused_suggestion,
        revise_post,
        thread_history,
        thread_messages,
        thread_pictures,
        thread_ts_list,
    )
    from newsroom.snapchat.slack import EditRequest, apply_edit, fetch_slack_file, reply_with_design
    from newsroom.snapchat.stories import StoryError
    from newsroom.snapchat.story_slack import story_thread

    env = get_env()
    if not env.slack_bot_token:
        raise typer.BadParameter("SLACK_BOT_TOKEN is not set.")
    client = WebClient(token=env.slack_bot_token)

    def say(message: str) -> None:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=message)
        # an answered reply never keeps 👀: the watchdog would take it as lost and run it again
        with contextlib.suppress(Exception):  # reactions are only a courtesy
            client.reactions_remove(channel=channel, timestamp=ts, name="eyes")
        typer.echo(REPLIED)

    config = load_config(env=env)
    opts = load_agent_opts()
    deps = default_deps(config, opts, LLM(config), None)

    def answer_story(s: Any, thread: Any) -> None:
        """A reply under a brand story's ideas, text or design (ADR A53)."""
        from newsroom.snapchat.stories import load_stories
        from newsroom.snapchat.story_slack import handle_reply

        token = str(env.slack_bot_token)
        pictures = [fetch_slack_file(u, token, deps.http) for u in file or []]
        pictures += linked_images(text, deps.http)
        history = thread_history(thread_messages(client, channel, thread_ts), ts)
        now = datetime.now(UTC)
        action = handle_reply(
            s, client, deps.llm, deps.http, load_stories(), thread, text, user, history, pictures, say, now
        )
        if action == "praise":  # ❤ instead of 👀, as under a news post
            for call, name in ((client.reactions_remove, "eyes"), (client.reactions_add, "heart")):
                with contextlib.suppress(Exception):
                    call(channel=channel, timestamp=ts, name=name)
            typer.echo(REPLIED)
        typer.echo(f"story reply: {action}")

    def retry_suggestion(s: Any, link: str, suggested_by: str) -> None:
        from newsroom.snapchat.slack import send_suggestion
        from newsroom.snapchat.suggest import SuggestionError, prepare_suggestion

        today = datetime.now(RIYADH).date()
        try:
            ready = prepare_suggestion(s, config, opts, deps, link, today, remark=text)
        except (SuggestionError, PhotoError) as exc:
            say(f"لم أصمّم هذا الاقتراح: {exc}")
            raise typer.Exit(code=1) from exc
        send_suggestion(s, client, channel, thread_ts, ready.post, suggested_by, today)
        typer.echo(f"suggestion posted on retry: {ready.post.headline}\n{REPLIED}")

    try:
        with session_scope() as s:
            thread = story_thread(s, channel, thread_ts)
            if thread is not None:
                answer_story(s, thread)
                return
            messages = thread_messages(client, channel, thread_ts)
            row = post_in_thread(s, channel, thread_ts, thread_ts_list(messages))
            if row is None:
                # never leave 👀 without an answer (Razan, 20 Dec 2026: «للحين ما انحلت»)
                with contextlib.suppress(Exception):  # reactions are only a courtesy
                    client.reactions_remove(channel=channel, timestamp=ts, name="eyes")
                link = refused_suggestion(messages, thread_ts)
                if link is None:
                    say("لا يوجد منشور في هذا الثريد لأعدّله. أرسل رابط الخبر في القناة وسأصمّمه.")
                    typer.echo("no post in this thread")
                    return
                say("أبشر، أبحث عن صورة أخرى لهذا الخبر وأحاول مرة ثانية.")
                parent_user = next(
                    (str(m.get("user", "")) for m in messages if str(m.get("ts")) == thread_ts), user
                )
                retry_suggestion(s, link, parent_user)
                return
            attached = [fetch_slack_file(u, env.slack_bot_token, deps.http) for u in file or []]
            attached += linked_images(text, deps.http)
            token = str(env.slack_bot_token or "")
            earlier = thread_pictures(
                messages, thread_ts, ts, lambda u: fetch_slack_file(u, token, deps.http), deps.http
            )
            plan = revise_post(
                s,
                config,
                opts,
                deps,
                row,
                text,
                attached,
                thread_history(messages, ts),
                earlier,
            )
            if not plan.is_edit_request:
                # never leave 👀 without an answer (Razan, 20 Dec 2026: "it stopped responding to us")
                calls: list[tuple[Callable[..., Any], str]] = [(client.reactions_remove, "eyes")]
                if plan.is_praise:  # a compliment: ❤ instead of 👀 (Razan, 19 Dec 2026)
                    calls.append((client.reactions_add, "heart"))
                for call, name in calls:
                    try:
                        call(channel=channel, timestamp=ts, name=name)
                    except Exception:  # noqa: BLE001, S112 - reactions are only a courtesy
                        continue
                if plan.is_praise:
                    typer.echo(REPLIED)
                elif plan.reply.strip():
                    say(plan.reply.strip())
                else:  # never silent (Razan, 21 Dec 2026: "the bot gives us the eyes and does nothing")
                    say(
                        "وصلتني ملاحظتك 👍 إذا تبي تعديلًا، اكتبه بوضوح، مثل: «غيّر الصورة» أو «اختصر العنوان»."
                    )
                typer.echo("not an edit request")
                return
            req = EditRequest(
                row.id,
                channel,
                user,
                row.headline,
                row.caption,
                decision=row.decision,
                reason=row.decision_reason,
            )
            apply_edit(s, client, req)
            reply_with_design(
                client, row, channel, thread_ts, f"✅ {plan.reply}" if plan.done else plan.reply
            )
            with contextlib.suppress(Exception):
                client.reactions_remove(channel=channel, timestamp=ts, name="eyes")
        typer.echo(f"revised post {row.id}\n{REPLIED}")
    except typer.Exit:  # already answered in the thread (a refused retry): don't add an error message
        raise
    except StoryError as exc:
        say(str(exc))
    except (RevisionError, PhotoError) as exc:
        say(f"لم أعدّل المنشور: {exc}")
        raise typer.Exit(code=1) from exc
    except Exception:
        say("حدث خطأ أثناء تعديل المنشور. جرّب مرة أخرى بعد قليل، أو استخدم «تعديل».")
        raise


@snap_app.command("story")
def snap_story(
    job: Annotated[str, typer.Option(help="ideas, refresh, remind, text or design.")],
    week: Annotated[str, typer.Option(help="For ideas, refresh and remind: the Sunday, YYYY-MM-DD.")] = "",
    story: Annotated[int, typer.Option(help="For text and design: the story's id.")] = 0,
    force: Annotated[bool, typer.Option(help="Run it now, even when it is not due.")] = False,
) -> None:
    """Do one step of the brand stories (run by the web service, ADR A53)."""
    from datetime import date
    from typing import cast, get_args

    from slack_sdk import WebClient

    from newsroom.snapchat import story_slack as sl
    from newsroom.snapchat.agent import BROWSER_HEADERS
    from newsroom.snapchat.fetch import CappedClient
    from newsroom.snapchat.slack import resolve_channel
    from newsroom.snapchat.stories import Job, JobKind, StoryError, due, load_stories
    from newsroom.snapchat.story_cards import enough_logos
    from newsroom.snapchat.story_design import StoryDesigner

    env = get_env()
    if not env.slack_bot_token:
        raise typer.BadParameter("SLACK_BOT_TOKEN is not set.")
    client = WebClient(token=env.slack_bot_token)
    cfg = load_stories()
    llm = LLM(load_config(env=env))
    sunday = date.fromisoformat(week) if week else None

    if job == "refresh":  # asked for by a button, so it is answered in the thread whatever happens
        assert sunday is not None
        with session_scope() as s:
            row = s.get(SnapStoryWeek, sunday)
            channel, ts = (str(row.slack_channel), str(row.slack_ts)) if row else ("", "")
        try:
            with (
                CappedClient(timeout=25.0, follow_redirects=True, headers=BROWSER_HEADERS) as http,
                session_scope() as s,
            ):
                sl.refresh_ideas(s, client, llm, cfg, sunday, partial(enough_logos, cfg=cfg, http=http))
        except Exception as exc:
            known = (
                str(exc)
                if isinstance(exc, StoryError)
                else "تعذر البحث عن أفكار جديدة. اضغطوا الزر مرة أخرى."
            )
            client.chat_postMessage(channel=channel, thread_ts=ts, text=known)
            typer.echo(REPLIED)
            raise
        typer.echo(REPLIED)
        return

    if job not in get_args(JobKind):
        raise typer.BadParameter(f"job must be refresh or one of {get_args(JobKind)}")
    task = Job(cast(JobKind, job), week=sunday, story_id=story or None)
    now = datetime.now(UTC)
    if job == "remind":
        with session_scope() as s:
            if sunday is not None and (force or task in due(s, now, cfg)):
                sl.remind(s, client, sunday, now)
        return
    with session_scope() as s:
        if not sl.claim(s, task, now, cfg, force):
            typer.echo("not due, or already being done")
            return
    try:
        with session_scope() as s:
            if job == "ideas" and sunday is not None:
                to = resolve_channel(env.slack_snapchat_channel)
                with CappedClient(timeout=25.0, follow_redirects=True, headers=BROWSER_HEADERS) as http:
                    sl.send_ideas(s, client, llm, cfg, to, sunday, partial(enough_logos, cfg=cfg, http=http))
            elif job == "text":
                sl.send_text(s, client, llm, cfg, story, now)
            elif job == "design":
                with CappedClient(timeout=25.0, follow_redirects=True, headers=BROWSER_HEADERS) as http:
                    sl.send_design(s, client, StoryDesigner(llm, s, http, cfg), cfg, story, now)
    except Exception as exc:
        with session_scope() as s:
            sl.failed(s, task, datetime.now(UTC), cfg, final=str(exc) if isinstance(exc, StoryError) else "")
        raise
    typer.echo(f"story job done: {job}")


if __name__ == "__main__":
    app()
