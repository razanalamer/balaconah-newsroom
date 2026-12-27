"""Anthropic client wrapper used by every agent.

Two entry points: :meth:`LLM.parse` for every judgement, and :meth:`LLM.research` for the notes a brand
story is written from (web search, ADR A53). Both:

* pick the model / effort / max_tokens for the agent from config (never hard-coded);
* send the stable system prompt with ``cache_control`` so it is prompt-cached;
* stream the response (large ``max_tokens``); ``parse`` validates it into a Pydantic model
  through structured outputs;
* enable server-side refusal fallbacks;
* check ``stop_reason`` before trusting the output;
* log usage and cost to ``agent_calls``.

Tests replace this with a fake that implements the same signatures.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol, TypeVar

import anthropic
import structlog
from pydantic import BaseModel
from sqlalchemy.orm import Session

from newsroom.config import AgentKey, Config, get_env
from newsroom.db.models import AgentCall

log = structlog.get_logger()

T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_RESUMES = 6  # a long search pauses; it is sent back at most this often
PAGE_TOKENS = 6000  # read from one opened page


class LLMError(RuntimeError):
    """The model did not return a usable structured response."""


@dataclass(frozen=True)
class Research:
    """Notes written from a web search, and every page the search really returned or opened."""

    notes: str
    urls: list[str]


class LLMProtocol(Protocol):
    def parse(
        self,
        *,
        agent: AgentKey,
        system: list[str],
        user: str | list[dict[str, Any]],
        output_model: type[T],
        session: Session,
        run_id: uuid.UUID | None,
    ) -> T: ...

    def research(
        self,
        *,
        agent: AgentKey,
        system: list[str],
        user: str,
        session: Session,
        run_id: uuid.UUID | None,
        max_searches: int,
        max_fetches: int = 0,
    ) -> Research: ...


def _price(prices: dict[str, Any], model: str) -> dict[str, float]:
    p = prices.get(model)
    if p is None:
        log.warning("llm.no_price_for_model", model=model)
        return {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0}
    return {k: float(v) for k, v in p.items()}


def compute_cost(prices: dict[str, Any], model: str, usage: Any) -> Decimal:
    """Cost in USD from a usage object. Prices are per million tokens."""
    p = _price(prices, model)
    total = (
        (getattr(usage, "input_tokens", 0) or 0) * p["input"]
        + (getattr(usage, "output_tokens", 0) or 0) * p["output"]
        + (getattr(usage, "cache_read_input_tokens", 0) or 0) * p["cache_read"]
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * p["cache_write"]
    ) / 1_000_000
    return Decimal(str(round(total, 5)))


def _web_uses(usage: Any) -> tuple[int, int]:
    """Web searches and page reads in one response."""
    used = getattr(usage, "server_tool_use", None)
    return (
        int(getattr(used, "web_search_requests", 0) or 0),
        int(getattr(used, "web_fetch_requests", 0) or 0),
    )


def _found_urls(content: Any) -> list[str]:
    """The pages a response's web searches returned and its page reads opened (errors have none)."""
    out: list[str] = []
    for block in content:
        if block.type == "web_search_tool_result" and isinstance(block.content, list):
            out += [r.url for r in block.content]
        elif block.type == "web_fetch_tool_result" and getattr(block.content, "url", None):
            out.append(block.content.url)
    return out


class LLM:
    def __init__(self, config: Config, client: anthropic.Anthropic | None = None) -> None:
        self.config = config
        self.client = client or anthropic.Anthropic(api_key=get_env().anthropic_api_key)
        self.prices: dict[str, Any] = config.settings.pricing

    def parse(
        self,
        *,
        agent: AgentKey,
        system: list[str],
        user: str | list[dict[str, Any]],
        output_model: type[T],
        session: Session,
        run_id: uuid.UUID | None,
    ) -> T:
        am = self.config.settings.agent_model(agent)
        kwargs = self._request(agent, system, [{"role": "user", "content": user}])
        kwargs["output_format"] = output_model
        message = self._send(agent, kwargs, session, run_id)
        if message.stop_reason == "refusal":
            raise LLMError(f"{agent}: model refused ({message.stop_details})")
        if message.stop_reason == "max_tokens":
            raise LLMError(f"{agent}: output truncated at max_tokens={am.max_tokens}")
        parsed: T | None = message.parsed_output
        if parsed is None:
            raise LLMError(f"{agent}: no structured output (stop_reason={message.stop_reason})")
        return parsed

    def research(
        self,
        *,
        agent: AgentKey,
        system: list[str],
        user: str,
        session: Session,
        run_id: uuid.UUID | None,
        max_searches: int,
        max_fetches: int = 0,
    ) -> Research:
        """Search the web and write notes. The notes are free text for the next Claude call only; code never
        parses them. ``urls`` come from the search results themselves, so a made-up source can be caught."""
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        searches, fetches = max_searches, max_fetches
        notes: list[str] = []
        urls: list[str] = []
        for _ in range(MAX_RESUMES + 1):
            kwargs = self._request(agent, system, messages)
            # Called directly, not from code Claude writes, so every result is visible here.
            kwargs["tools"] = [
                {
                    "type": "web_search_20260318",
                    "name": "web_search",
                    "max_uses": max(searches, 1),
                    "allowed_callers": ["direct"],
                }
            ]
            if max_fetches:
                kwargs["tools"].append(
                    {
                        "type": "web_fetch_20260318",
                        "name": "web_fetch",
                        "max_uses": max(fetches, 1),
                        "max_content_tokens": PAGE_TOKENS,
                        "allowed_callers": ["direct"],
                    }
                )
            message = self._send(agent, kwargs, session, run_id)
            notes += [b.text for b in message.content if b.type == "text"]
            urls += _found_urls(message.content)
            if message.stop_reason != "pause_turn":
                break
            used_searches, used_fetches = _web_uses(message.usage)
            searches, fetches = searches - used_searches, fetches - used_fetches
            messages.append({"role": "assistant", "content": message.content})
        if message.stop_reason != "end_turn":
            raise LLMError(f"{agent}: research did not finish (stop_reason={message.stop_reason})")
        return Research(notes="".join(notes).strip(), urls=list(dict.fromkeys(urls)))

    def _request(self, agent: AgentKey, system: list[str], messages: list[dict[str, Any]]) -> dict[str, Any]:
        settings = self.config.settings
        am = settings.agent_model(agent)
        system_blocks: list[dict[str, Any]] = [{"type": "text", "text": s} for s in system]
        if settings.anthropic.prompt_caching and system_blocks:
            system_blocks[-1]["cache_control"] = {"type": "ephemeral"}
        kwargs: dict[str, Any] = {
            "model": am.model,
            "max_tokens": am.max_tokens,
            "system": system_blocks,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": am.effort},
        }
        if settings.refusal_fallbacks:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = settings.refusal_fallbacks
        return kwargs

    def _send(
        self, agent: AgentKey, kwargs: dict[str, Any], session: Session, run_id: uuid.UUID | None
    ) -> Any:
        """Stream one request and log its usage and cost to ``agent_calls``."""
        started = time.monotonic()
        call = AgentCall(run_id=run_id, agent=agent, model=kwargs["model"])
        try:
            with self.client.beta.messages.stream(**kwargs) as stream:
                message = stream.get_final_message()
        except anthropic.APIError as exc:
            call.error = f"{type(exc).__name__}: {exc}"[:2000]
            call.latency_ms = int((time.monotonic() - started) * 1000)
            session.add(call)
            session.flush()
            raise LLMError(call.error) from exc

        call.latency_ms = int((time.monotonic() - started) * 1000)
        call.request_id = getattr(message, "_request_id", None)
        call.model = message.model
        call.stop_reason = message.stop_reason
        usage = message.usage
        call.input_tokens = usage.input_tokens
        call.output_tokens = usage.output_tokens
        call.cache_read_tokens = usage.cache_read_input_tokens
        call.cache_write_tokens = usage.cache_creation_input_tokens
        call.web_searches, _ = _web_uses(usage)
        per_search = self.config.settings.anthropic.web_search_usd_per_1000 / 1000
        call.cost_usd = compute_cost(self.prices, message.model, usage) + Decimal(
            str(round(call.web_searches * per_search, 5))
        )
        session.add(call)
        session.flush()
        log.info(
            "llm.call",
            agent=agent,
            model=message.model,
            stop=message.stop_reason,
            in_tok=usage.input_tokens,
            out_tok=usage.output_tokens,
            cache_read=usage.cache_read_input_tokens,
            cost=str(call.cost_usd),
        )
        return message
