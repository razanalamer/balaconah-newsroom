"""29 Dec 2026: a picture a few pixels wide ended the 18:00 run, nothing was sent and nobody was told."""

from __future__ import annotations

import io
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from typer.testing import CliRunner

from newsroom.config import load_config
from newsroom.snapchat import agent as ag
from newsroom.snapchat import designer as dz
from newsroom.snapchat import server
from newsroom.snapchat import slack as sl
from newsroom.snapchat.photos import PhotoError, light_line_edges, prepare_photo


def picture(w: int, h: int, color: str = "white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, format="PNG")
    return out.getvalue()


@pytest.mark.parametrize("size", [(1, 1), (3, 900), (900, 3), (5, 5), (40, 40), (63, 2000)])
def test_a_sliver_is_refused_never_a_crash(size: tuple[int, int]) -> None:
    for color in ("white", "black", "gray"):
        with pytest.raises(PhotoError):
            prepare_photo(picture(*size, color), max_upscale=8.0)


def test_a_sliver_with_light_lines_is_not_trimmed() -> None:
    img = Image.new("RGB", (4, 900), "black")
    for x in (0, 3):
        img.paste("white", (x, 0, x + 1, 900))
    assert light_line_edges(img) == (0, 0, 0, 0)


def test_an_odd_picture_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def broken(*a: object, **k: object) -> None:
        raise ValueError("Coordinate 'right' is less than 'left'")

    monkeypatch.setattr(dz, "prepare_photo", broken)
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=picture(900, 900), headers={"content-type": "image/png"})
        )
    )
    designer = dz.Designer(None, None, http)  # type: ignore[arg-type]
    assert designer._fetch("https://x.com/a.png", own=False, upscale=2.0, small_ok=True) is None


def test_one_broken_story_does_not_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_snapchat_agent import NOW, FakeCollector, FakeLLM, FakeSession, item

    picks = [
        ag.SnapPick(ref=n, headline=f"خبر {n}", caption="و", region="saudi", kind="fun", single_company=False)
        for n in (1, 2, 3)
    ]

    def prepare(*a: Any) -> str:
        if a[5].ref == 2:
            raise ValueError("odd")
        return f"post {a[5].ref}"

    monkeypatch.setattr(ag, "_prepare_pick", prepare)
    deps = ag.AgentDeps(
        llm=FakeLLM(picks),
        collectors=[FakeCollector([item(n, f"https://pub.com/{n}", f"Story {n}") for n in (1, 2, 3)])],
        http=None,  # type: ignore[arg-type]
        library=ag.LogoLibrary.load(),
        now=lambda: NOW,
    )
    out = ag.prepare_posts(FakeSession(), load_config(), ag.AgentOpts(), deps, "18:00", date(2026, 12, 19))  # type: ignore[arg-type]
    assert out == ["post 1", "post 3"]


@pytest.mark.parametrize(("codes", "sent", "alerts"), [([1, 0], 1, 0), ([1, 1], 0, 1), ([0], 1, 0)])
def test_a_failed_run_is_tried_again_then_reported(
    monkeypatch: pytest.MonkeyPatch, codes: list[int], sent: int, alerts: int
) -> None:
    from newsroom import cli

    left = list(codes)
    seen: list[str] = []

    def fake_run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, left.pop(0))

    def fake_send(posts: Path, slot: str, dry_run: bool) -> None:
        seen.append("sent")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cli, "snap_send", fake_send)
    monkeypatch.setattr(cli, "_alert_failed_send", lambda slot: seen.append("alert"))
    result = CliRunner().invoke(cli.app, ["snap", "run", "--slot", "18:00"])
    assert not left
    assert (seen.count("sent"), seen.count("alert")) == (sent, alerts)
    assert (result.exit_code == 0) == bool(sent)


class Slack:
    def __init__(self) -> None:
        self.posts: list[dict[str, str]] = []

    def conversations_history(self, **_: object) -> dict[str, object]:
        return {"messages": self.posts}

    def chat_postMessage(self, *, channel: str, text: str) -> None:  # noqa: N802
        self.posts.append({"bot_id": "B1", "text": text})


def test_the_alert_is_posted_once() -> None:
    client = Slack()
    for _ in range(3):
        sl.post_send_alert(client, "C1", "18:00")  # type: ignore[arg-type]
    assert len(client.posts) == 1
    assert "المساء" in client.posts[0]["text"]


def test_overdue_slot() -> None:
    slots = ["06:00", "18:00"]
    assert server.overdue_slot(datetime(2026, 12, 29, 18, 30), slots) is None
    assert server.overdue_slot(datetime(2026, 12, 29, 19, 5), slots) == "18:00"
    assert server.overdue_slot(datetime(2026, 12, 29, 7, 5), slots) == "06:00"
    assert server.overdue_slot(datetime(2026, 12, 29, 21, 5), slots) is None


def test_an_accented_name_is_kept_in_one_piece() -> None:
    from newsroom.snapchat.design import ltr_numbers

    assert ">Clément Rogé</bdi>»" in ltr_numbers("المسوّق الفرنسي «Clément Rogé»")
