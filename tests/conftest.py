"""Shared fixtures. Database tests need TEST_DATABASE_URL (a disposable Postgres database)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from newsroom.config import Config, load_config

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
TEST_DB = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def no_wikimedia_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("newsroom.snapchat.agent.WIKI_GAP_S", 0.0)


@pytest.fixture(scope="session")
def config() -> Config:
    return load_config(ROOT / "config" / "settings.example.yaml")


@pytest.fixture(scope="session")
def migrated_db() -> str:
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    env = {**os.environ, "DATABASE_URL": TEST_DB, "PYTHONPATH": str(ROOT / "src")}
    alembic = [sys.executable, "-m", "alembic"]
    subprocess.run([*alembic, "downgrade", "base"], cwd=ROOT, env=env, check=True)
    subprocess.run([*alembic, "upgrade", "head"], cwd=ROOT, env=env, check=True)
    return TEST_DB


@pytest.fixture()
def session(migrated_db: str) -> Iterator[Session]:
    engine = create_engine(migrated_db)
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE snap_story_logos, snap_story_snaps, snap_stories, snap_story_weeks, "
                "feedback, agent_calls, balaconah_archive, briefings, recommendations, "
                "evaluations, trend_signals, story_items, stories, items, raw_items, sources, runs "
                "RESTART IDENTITY CASCADE"
            )
        )
    with Session(engine, expire_on_commit=False) as s:
        yield s
        s.rollback()
    engine.dispose()


@pytest.fixture(autouse=True)
def fast_design_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """The design agent reviews a finished render; offline tests compose it with Pillow, not Chromium."""
    from newsroom.snapchat import designer
    from tests.snap_design import fake_render

    monkeypatch.setattr(designer, "render_design", fake_render)


@pytest.fixture(autouse=True)
def _no_web_picture_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The search of the whole web finds nothing unless a test says so (it needs Claude's web search)."""
    from newsroom.snapchat import suggest

    monkeypatch.setattr(suggest, "web_photo_urls", lambda *_a, **_kw: [])


@pytest.fixture(autouse=True)
def _no_wasmenia(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks the real logo library or opens a company's site in a browser."""
    from newsroom.snapchat import agent, revise

    monkeypatch.setattr(agent, "wasmenia_logo", lambda *_a: None)
    monkeypatch.setattr(agent, "rendered_logos", lambda *_a: iter(()))
    monkeypatch.setattr(revise, "LIBRARIES_REST", 0.0)
