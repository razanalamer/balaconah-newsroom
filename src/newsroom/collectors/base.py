"""Collector interface and the parallel runner."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import httpx
import structlog

from newsroom.schemas import RawItemIn

log = structlog.get_logger()

# Several publishers (Arab News, Ad Age, Marketing Week...) return 403 to non-browser user agents.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36 BalaconahNewsroom/0.1"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "ar,en;q=0.8",
}


def http_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=True, headers=HEADERS)


class Collector(Protocol):
    key: str

    def collect(self, since: datetime) -> list[RawItemIn]: ...


@dataclass
class CollectResult:
    items: list[RawItemIn] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    per_source: dict[str, int] = field(default_factory=dict)


def collect_all(collectors: Sequence[Collector], since: datetime, workers: int = 8) -> CollectResult:
    """Run collectors in parallel. One failing source never fails the run."""
    result = CollectResult()

    def _run(c: Collector) -> tuple[str, list[RawItemIn] | None, str | None]:
        try:
            return c.key, c.collect(since), None
        except Exception as exc:  # noqa: BLE001 - isolate every source
            return c.key, None, f"{type(exc).__name__}: {exc}"[:500]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for key, items, err in pool.map(_run, collectors):
            if err is not None:
                log.warning("collector.failed", source=key, error=err)
                result.errors[key] = err
                continue
            assert items is not None
            result.per_source[key] = len(items)
            result.items.extend(items)
    return result
