from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from newsroom.config import Config
from newsroom.db.models import AgentCall
from newsroom.llm import FALLBACK_BETA, LLM, LLMError, compute_cost
from newsroom.schemas import Briefing, Trends


def _usage(i: int = 1000, o: int = 500, cr: int = 0, cw: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=i, output_tokens=o, cache_read_input_tokens=cr, cache_creation_input_tokens=cw
    )


def test_compute_cost(config: Config) -> None:
    cost = compute_cost(config.settings.pricing, "claude-opus-5-5", _usage(1_000_000, 100_000))
    assert cost == Decimal("6.0")  # $4 input + $2 output
    assert compute_cost({}, "unknown", _usage()) == Decimal("0.0")


class _Stream:
    def __init__(self, message: Any) -> None:
        self.message = message

    def __enter__(self) -> _Stream:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def get_final_message(self) -> Any:
        return self.message


class _FakeClient:
    def __init__(self, message: Any) -> None:
        self.kwargs: dict[str, Any] = {}
        outer = self

        class _Messages:
            def stream(self, **kw: Any) -> _Stream:
                outer.kwargs = kw
                return _Stream(message)

        self.beta = SimpleNamespace(messages=_Messages())


def _message(stop: str, parsed: Any) -> SimpleNamespace:
    return SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason=stop,
        stop_details=None,
        usage=_usage(),
        parsed_output=parsed,
        _request_id="req_1",
    )


BRIEF = Briefing(
    top_stories=[],
    trends=Trends(creative_ar=None, creative_examples=[], platforms_ar=None, industry_ar=None, idea_ar=None),
    watch_list_ar=[],
)


def test_parse_sends_config_and_logs_call(session: Session, config: Config) -> None:
    client = _FakeClient(_message("end_turn", BRIEF))
    llm = LLM(config, client=client)  # type: ignore[arg-type]
    out = llm.parse(
        agent="editor_in_chief",
        system=["role", "profile"],
        user="u",
        output_model=Briefing,
        session=session,
        run_id=None,
    )
    assert out == BRIEF
    kw = client.kwargs
    assert kw["model"] == config.settings.agent_model("editor_in_chief").model
    assert kw["thinking"] == {"type": "adaptive"}
    assert kw["output_config"]["effort"] == "high"
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["system"][-1]["cache_control"] == {"type": "ephemeral"}
    call = session.query(AgentCall).one()
    assert call.agent == "editor_in_chief" and call.cost_usd and call.cost_usd > 0


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_parse_rejects_unusable_stop(session: Session, config: Config, stop: str) -> None:
    llm = LLM(config, client=_FakeClient(_message(stop, BRIEF)))  # type: ignore[arg-type]
    with pytest.raises(LLMError):
        llm.parse(
            agent="editor_in_chief",
            system=["r"],
            user="u",
            output_model=Briefing,
            session=session,
            run_id=None,
        )
    assert session.query(AgentCall).one().stop_reason == stop


def test_research_resumes_a_paused_search_and_counts_it(session: Session, config: Config) -> None:
    def result(url: str) -> SimpleNamespace:
        return SimpleNamespace(type="web_search_tool_result", content=[SimpleNamespace(url=url)])

    def message(stop: str, blocks: list[Any], searches: int) -> SimpleNamespace:
        usage = _usage()
        usage.server_tool_use = SimpleNamespace(web_search_requests=searches, web_fetch_requests=0)
        return SimpleNamespace(
            model="claude-opus-5-5", stop_reason=stop, stop_details=None, usage=usage, content=blocks
        )

    failed = SimpleNamespace(type="web_search_tool_result", content=SimpleNamespace(error_code="unavailable"))
    page = SimpleNamespace(type="web_fetch_tool_result", content=SimpleNamespace(url="https://b.example"))
    answers = [
        message("pause_turn", [result("https://a.example"), failed], 2),
        message("end_turn", [page, SimpleNamespace(type="text", text="the notes")], 1),
    ]
    sent: list[dict[str, Any]] = []

    def stream(**kw: Any) -> _Stream:
        sent.append({**kw, "messages": list(kw["messages"])})
        return _Stream(answers[len(sent) - 1])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    got = LLM(config, client=client).research(  # type: ignore[arg-type]
        agent="snapchat_stories", system=["r"], user="u", session=session, run_id=None, max_searches=5
    )
    assert got.notes == "the notes" and got.urls == ["https://a.example", "https://b.example"]
    assert [len(kw["messages"]) for kw in sent] == [1, 2]
    assert [kw["tools"][0]["max_uses"] for kw in sent] == [5, 3]
    calls = session.query(AgentCall).order_by(AgentCall.id).all()
    assert [c.web_searches for c in calls] == [2, 1]
    assert calls[0].cost_usd == compute_cost(config.settings.pricing, "claude-opus-5-5", _usage()) + Decimal(
        "0.02"
    )
