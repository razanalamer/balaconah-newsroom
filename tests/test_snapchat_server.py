"""The web service always answers in Slack, even when a child process dies (Razan, 21 Dec 2026)."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from newsroom.snapchat import server


class Client:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def chat_postMessage(self, **kw: Any) -> None:  # noqa: N802 - Slack SDK name
        self.posts.append(kw["text"])


def fake_run(results: list[tuple[int, str]]) -> Any:
    calls = iter(results)

    def run(*_a: Any, **_kw: Any) -> Any:
        code, out = next(calls)
        return subprocess.CompletedProcess([], code, stdout=out, stderr="")

    return run


def test_a_child_that_answered_needs_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", fake_run([(0, f"posted\n{server.REPLIED}")]))
    client = Client()
    server.run_child(["x"], client, "C1", "1.0", "snap.suggest.done")  # type: ignore[arg-type]
    assert client.posts == []


def test_a_killed_child_is_retried_then_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", fake_run([(-9, ""), (0, server.REPLIED)]))
    client = Client()
    server.run_child(["x"], client, "C1", "1.0", "snap.suggest.done")  # type: ignore[arg-type]
    assert client.posts == []


def test_a_child_that_never_answers_gets_a_fallback_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", fake_run([(-9, ""), (-9, "")]))
    client = Client()
    server.run_child(["x"], client, "C1", "1.0", "snap.suggest.done")  # type: ignore[arg-type]
    assert client.posts == [server.FALLBACK]


def test_links_left_unanswered_by_a_restart_are_found() -> None:
    class History(Client):
        def conversations_history(self, **_kw: Any) -> dict[str, Any]:
            return {
                "messages": [
                    {"ts": "3.0", "user": "U1", "text": "<https://x.com/a/status/3>"},  # never answered
                    {"ts": "2.0", "user": "U1", "text": "<https://x.com/a/status/2>", "reply_count": 1},
                    {"ts": "1.0", "bot_id": "B1", "text": "<https://x.com/a/status/1>"},  # the bot's own
                ]
            }

        def conversations_replies(self, **_kw: Any) -> dict[str, Any]:
            return {"messages": [{"ts": "2.0"}, {"ts": "2.5", "bot_id": "B1", "text": "post"}]}

    found = server.unanswered_links(History(), "C1", 0.0)  # type: ignore[arg-type]
    assert found == [("https://x.com/a/status/3", "3.0", "U1")]
