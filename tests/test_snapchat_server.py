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


def test_a_reply_still_showing_the_bots_eyes_is_picked_up_again() -> None:
    import time

    from newsroom.snapchat import server

    old = f"{time.time() - 3600:.6f}"
    fresh = f"{time.time() - 30:.6f}"

    class Client:
        def conversations_history(self, **kw: object) -> dict[str, object]:
            return {"messages": [{"ts": "1.0", "reply_count": 4, "user": "U1", "text": "x"}]}

        def conversations_replies(self, **kw: object) -> dict[str, object]:
            eyes = [{"name": "eyes", "users": ["UBOT"]}]
            return {
                "messages": [
                    {"ts": "1.0", "user": "U1", "text": "x"},
                    {"ts": "2.0", "bot_id": "B1", "text": "post"},
                    {"ts": old, "user": "U1", "text": "غيّر الصورة", "reactions": eyes},  # lost
                    {"ts": fresh, "user": "U1", "text": "اختصر العنوان", "reactions": eyes},  # still running
                    {
                        "ts": "3.0",
                        "user": "U1",
                        "text": "حلو",
                        "reactions": [{"name": "heart", "users": ["UBOT"]}],
                    },
                ]
            }

    got = server.stuck_replies(Client(), "C1", "UBOT", 0.0, 480.0)  # type: ignore[arg-type]
    assert [e["ts"] for e in got] == [old]
    assert got[0]["thread_ts"] == "1.0" and got[0]["channel"] == "C1"


def test_watchdog_never_reruns_an_answered_reply_a_compliment_or_a_reply_twice() -> None:
    """21 Dec 2026: Muath's «دور أنت» (answered the day before, 👀 left on) was re-run every 10 minutes."""
    import time

    from newsroom.snapchat import server

    now = time.time()
    answered, praise, lost = (f"{now - s:.6f}" for s in (3000, 2900, 2800))
    eyes = [{"name": "eyes", "users": ["UBOT"]}]
    removed: list[str] = []

    class Client:
        def conversations_history(self, **kw: object) -> dict[str, object]:
            return {"messages": [{"ts": "1.0", "reply_count": 5, "user": "U1", "text": "x"}]}

        def conversations_replies(self, **kw: object) -> dict[str, object]:
            return {
                "messages": [
                    {"ts": "1.0", "user": "U1", "text": "x"},
                    {"ts": answered, "user": "U1", "text": "دور أنت", "reactions": eyes},
                    {"ts": f"{now - 2950:.6f}", "bot_id": "B1", "text": "post"},  # answers it
                    {"ts": praise, "user": "U1", "text": "شاطر", "reactions": eyes},
                    {"ts": lost, "user": "U1", "text": "غيّر الصورة", "reactions": eyes},
                ]
            }

        def reactions_remove(self, **kw: object) -> None:
            removed.append(str(kw["timestamp"]))

    client = Client()
    got = server.stuck_replies(client, "C1", "UBOT", now - 3 * 3600, 480.0)  # type: ignore[arg-type]
    assert [e["ts"] for e in got] == [lost]
    assert removed == [answered, praise]  # stale 👀 cleared, nothing re-run
    again = server.stuck_replies(client, "C1", "UBOT", now - 3 * 3600, 480.0)  # type: ignore[arg-type]
    assert again == [] and removed[-1] == lost  # a reply is re-run at most once
    old = server.stuck_replies(client, "C1", "UBOT", now - 60, 0.0)  # type: ignore[arg-type]
    assert old == []  # only the last 3 hours are looked at
