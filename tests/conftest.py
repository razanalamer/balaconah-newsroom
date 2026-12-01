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
                "TRUNCATE feedback, agent_calls, balaconah_archive, briefings, recommendations, "
                "evaluations, trend_signals, story_items, stories, items, raw_items, sources, runs "
                "RESTART IDENTITY CASCADE"
            )
        )
    with Session(engine, expire_on_commit=False) as s:
        yield s
        s.rollback()
    engine.dispose()
