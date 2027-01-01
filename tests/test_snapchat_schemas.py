"""The API refuses an output schema with many optional fields, and mocked calls can't show it: a merged change
stopped every thread reply on 28 Dec 2026. Optional fields are counted here instead."""

from __future__ import annotations

from typing import Any

import pytest
from anthropic import transform_schema
from pydantic import BaseModel

from newsroom.snapchat import (
    agent,
    copydesk,
    designer,
    rebrand,
    revise,
    stories,
    story_cards,
    story_design,
    suggest,
)

MODULES = (agent, copydesk, designer, rebrand, revise, stories, story_cards, story_design, suggest)
MODELS = sorted(
    {
        m
        for module in MODULES
        for m in vars(module).values()
        if isinstance(m, type) and issubclass(m, BaseModel) and m.__module__ == module.__name__
    },
    key=lambda m: m.__name__,
)


def optional_fields(node: Any) -> int:
    if isinstance(node, dict):
        own = len(node["properties"]) - len(node.get("required", [])) if "properties" in node else 0
        return own + sum(optional_fields(v) for v in node.values())
    return sum(optional_fields(v) for v in node) if isinstance(node, list) else 0


@pytest.mark.parametrize("model", [m for m in MODELS if m.model_fields], ids=lambda m: m.__name__)
def test_the_api_accepts_the_schema(model: type[BaseModel]) -> None:
    if model.__name__.endswith(("Opts", "Config", "Limits")):
        pytest.skip("settings, never sent to the API")
    assert optional_fields(transform_schema(model.model_json_schema())) <= 10


def test_a_thread_edit_asks_for_every_field() -> None:
    assert optional_fields(transform_schema(revise.RevisionPlan.model_json_schema())) == 0


def test_a_story_edit_asks_for_every_field() -> None:
    assert optional_fields(transform_schema(stories.StoryReply.model_json_schema())) == 0
