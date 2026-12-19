"""Anthropic client wrapper used by every agent.

One entry point, :meth:`LLM.parse`, which:

* picks the model / effort / max_tokens for the agent from config (never hard-coded);
* sends the stable system prompt with ``cache_control`` so it is prompt-cached;
* streams the response (large ``max_tokens``) and validates it into a Pydantic model
  through structured outputs;
* enables server-side refusal fallbacks;
* checks ``stop_reason`` before trusting the output;
* logs usage and cost to ``agent_calls``.

Tests replace this with a fake that implements the same ``parse`` signature.
"""

from __future__ import annotations

import time
import uuid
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


class LLMError(RuntimeError):
    """The model did not return a usable structured response."""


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
        settings = self.config.settings
        am = settings.agent_model(agent)
        system_blocks: list[dict[str, Any]] = [{"type": "text", "text": s} for s in system]
        if settings.anthropic.prompt_caching and system_blocks:
            system_blocks[-1]["cache_control"] = {"type": "ephemeral"}

        kwargs: dict[str, Any] = {
            "model": am.model,
            "max_tokens": am.max_tokens,
            "system": system_blocks,
            "messages": [{"role": "user", "content": user}],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": am.effort},
            "output_format": output_model,
        }
        if settings.refusal_fallbacks:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = settings.refusal_fallbacks

        started = time.monotonic()
        call = AgentCall(run_id=run_id, agent=agent, model=am.model)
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
        call.cost_usd = compute_cost(self.prices, message.model, usage)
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

        if message.stop_reason == "refusal":
            raise LLMError(f"{agent}: model refused ({message.stop_details})")
        if message.stop_reason == "max_tokens":
            raise LLMError(f"{agent}: output truncated at max_tokens={am.max_tokens}")
        parsed: T | None = message.parsed_output
        if parsed is None:
            raise LLMError(f"{agent}: no structured output (stop_reason={message.stop_reason})")
        return parsed
