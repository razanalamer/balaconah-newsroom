"""Source collectors. Each returns normalised RawItemIn records; no LLM calls."""

from newsroom.collectors.base import Collector, CollectResult, collect_all

__all__ = ["CollectResult", "Collector", "collect_all"]
