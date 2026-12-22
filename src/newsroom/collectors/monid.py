"""Social media scan through Monid (monid.ai): one API key, paid per call.

Each probe in ``config/sources.yaml`` (``social.probes``) is one endpoint call, for example the
TikTok trending feed or an Instagram search for «تسويق». The posts it returns become raw items like
any news item, so the Reporter triages them and the Trend Analyst can count a topic that is
spreading on social media on its first day, before news sites write about it.

Cost control is in code: every call carries ``maxCost`` (Monid refuses a pricier call without
charging), and no new call starts once ``max_usd_per_run`` is spent. Probes run one after another so
the running total is exact. A failed probe is logged and skipped; it never fails the run.

Provider outputs differ (TikTok, Instagram and X scrapers each name fields their own way), so
``extract_records`` finds the list of posts and ``to_item`` reads the usual field names.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from newsroom.config import SocialOpts, SocialProbe
from newsroom.schemas import RawItemIn

log = structlog.get_logger()

API_BASE = "https://api.monid.ai"
FINAL = {"COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"}
PLATFORM_AR = {
    "tiktok": "تيك توك",
    "instagram": "إنستغرام",
    "x": "إكس",
    "youtube": "يوتيوب",
    "snapchat": "سناب شات",
}
POST_URL = {
    "tiktok": "https://www.tiktok.com/@{author}/video/{id}",
    "instagram": "https://www.instagram.com/p/{id}/",
    "x": "https://x.com/{author}/status/{id}",
}


class MonidError(RuntimeError):
    pass


# ── Reading provider output ──────────────────────────────────────────────────
_LIST_KEYS = ("items", "data", "results", "posts", "videos", "tweets", "aweme_list", "itemList", "medias")


def extract_records(output: Any, depth: int = 0) -> list[dict[str, Any]]:
    """Find the list of post records inside a provider's output, wherever it is nested."""
    if depth > 4 or output is None:
        return []
    if isinstance(output, list):
        if output and all(isinstance(x, dict) for x in output):
            return list(output)
        return []
    if isinstance(output, dict):
        for k in _LIST_KEYS:
            found = extract_records(output.get(k), depth + 1)
            if found:
                return found
        for v in output.values():
            if isinstance(v, (dict, list)):
                found = extract_records(v, depth + 1)
                if found:
                    return found
    return []


def _get(rec: Mapping[str, Any], *paths: str) -> Any:
    """First non-empty value among dotted paths, e.g. ``author.uniqueId``."""
    for path in paths:
        cur: Any = rec
        for part in path.split("."):
            cur = cur.get(part) if isinstance(cur, Mapping) else None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return None


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _time(v: Any) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        ts = float(v)
        if ts > 1e12:  # milliseconds
            ts /= 1000
        return datetime.fromtimestamp(ts, tz=UTC)
    if isinstance(v, str):
        for fmt in (None, "%a %b %d %H:%M:%S %z %Y"):  # ISO 8601, then X's "Wed Dec 09 06:00:00 +0000 2026"
            try:
                dt = (
                    datetime.fromisoformat(v.replace("Z", "+00:00"))
                    if fmt is None
                    else datetime.strptime(v, fmt)
                )
            except ValueError:
                continue
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def engagement_of(rec: Mapping[str, Any]) -> dict[str, int]:
    pairs = {
        "views": (
            "stats.playCount",
            "playCount",
            "play_count",
            "viewCount",
            "view_count",
            "video_view_count",
        ),
        "likes": ("stats.diggCount", "diggCount", "likeCount", "like_count", "likes", "favorite_count"),
        "comments": ("stats.commentCount", "commentCount", "comment_count", "replyCount", "reply_count"),
        "shares": ("stats.shareCount", "shareCount", "share_count", "retweetCount", "retweet_count"),
    }
    out = {k: _int(_get(rec, *paths)) for k, paths in pairs.items()}
    return {k: v for k, v in out.items() if v}


def to_item(rec: Mapping[str, Any], probe: SocialProbe) -> RawItemIn | None:
    text = _get(rec, "desc", "text", "fullText", "full_text", "caption.text", "caption", "title", "content")
    if isinstance(text, dict):
        text = _get(text, "text")
    if not isinstance(text, str) or not text.strip():
        return None
    text = " ".join(text.split())
    author = _get(
        rec,
        "author.uniqueId",
        "author.userName",
        "author.username",
        "user.username",
        "owner.username",
        "username",
        "authorMeta.name",
        "author",
    )
    author = author if isinstance(author, str) else None
    post_id = _get(rec, "id", "aweme_id", "code", "shortcode", "id_str", "pk")
    url = _get(rec, "url", "webVideoUrl", "link", "permalink", "twitterUrl")
    if not isinstance(url, str) and post_id is not None and probe.platform in POST_URL:
        url = POST_URL[probe.platform].format(author=author or "i", id=post_id)
    title = text if len(text) <= 140 else text[:137].rsplit(" ", 1)[0] + "…"
    return RawItemIn(
        source_key=source_key(probe),
        external_id=str(post_id) if post_id is not None else (url if isinstance(url, str) else None),
        url=url if isinstance(url, str) else None,
        title=title,
        body=text[:4000],
        author=author,
        published_at=_time(
            _get(rec, "createTime", "create_time", "createdAt", "created_at", "taken_at", "timestamp")
        ),
        language=probe.language,
        engagement=engagement_of(rec) or None,
    )


def source_key(probe: SocialProbe) -> str:
    return f"social_{probe.platform}_{probe.key}"


def source_name(key: str) -> str | None:
    """Readable Arabic name for a social source key (shown as «المصدر» in the briefing)."""
    if not key.startswith("social_"):
        return None
    platform = key.split("_")[1]
    return PLATFORM_AR.get(platform, platform)


# ── Calling Monid ────────────────────────────────────────────────────────────
_UNITS = {"MICRO_DOLLAR": 1e-6, "CENT": 0.01, "DOLLAR": 1.0}


def _money(cost: Any) -> float:
    if not isinstance(cost, Mapping):
        return 0.0
    return float(cost.get("value") or 0) * _UNITS.get(str(cost.get("unit", "")), 0.0)


def reported_cost_usd(run: Mapping[str, Any]) -> float:
    """What Monid charges for a run, in dollars.

    Monid's ``cost`` (US dollars) is the charge. ``billing.reportedCost`` is deprecated and can be lower
    than the charge: for X searches it said $0.0004 while the wallet paid about $0.04 each, so the free
    credit ran out unnoticed (Dec 2026). Without ``cost``, take the largest billing figure.
    """
    cost = run.get("cost")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        return float(cost)
    if isinstance(cost, Mapping) and "unit" not in cost and cost.get("value") is not None:
        return float(cost["value"])
    billing = run.get("billing") or {}
    figures = [_money(billing.get(k)) for k in ("reportedCost", "calculatedCost", "actualCost")]
    return max(figures, default=0.0)


@dataclass
class ProbeReport:
    key: str
    status: str
    items: int = 0
    cost_usd: float = 0.0
    error: str | None = None


@dataclass
class MonidCollector:
    """Runs every configured probe once per run, within the run's dollar budget."""

    api_key: str
    opts: SocialOpts
    key: str = "monid_social"
    client_factory: Callable[[], httpx.Client] | None = None
    sleep: Callable[[float], None] = time.sleep
    poll_seconds: float = 3.0
    max_polls: int = 40
    spent_usd: float = 0.0
    reports: list[ProbeReport] = field(default_factory=list)

    def _client(self) -> httpx.Client:
        if self.client_factory is not None:
            return self.client_factory()
        return httpx.Client(
            base_url=API_BASE,
            timeout=90.0,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )

    def _run(
        self, client: httpx.Client, probe: SocialProbe, run_tag: str, since: datetime | None = None
    ) -> dict[str, Any]:
        body = {
            "provider": probe.provider,
            "endpoint": probe.endpoint,
            "input": fill_since(probe.input, since),
            "maxCost": self.opts.max_usd_per_call,
            "tag": "balaconah-newsroom",
        }
        # Same run + same request = same Monid run, so a resumed run is not charged twice. The body hash
        # gives a corrected probe a fresh key the same day.
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
        headers = {"Idempotency-Key": f"{run_tag}:{probe.key}:{digest}"}
        resp = client.post("/v1/run", json=body, headers=headers)
        if resp.status_code == 429:
            self.sleep(float(resp.headers.get("Retry-After", "5")))
            resp = client.post("/v1/run", json=body, headers=headers)
        data: dict[str, Any] = resp.json() if resp.content else {}
        if resp.status_code == 202:
            run_id = data["runId"]
            for _ in range(self.max_polls):
                self.sleep(self.poll_seconds)
                data = client.get(f"/v1/runs/{run_id}").json()
                if data.get("status") in FINAL:
                    break
            else:
                client.post(f"/v1/runs/{run_id}/stop")
                raise MonidError("still running after the polling limit; asked Monid to stop it")
        elif resp.status_code >= 400 and "status" not in data:
            raise MonidError(
                f"HTTP {resp.status_code} {data.get('errorCode', '')}: {data.get('message', '')}"[:300]
            )
        return data

    def _records(self, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        status = data.get("status")
        if status != "COMPLETED":
            raise MonidError(f"{status}: {data.get('reason') or ''}"[:300])
        http = (data.get("providerResponse") or {}).get("httpStatus")
        if http is not None and int(http) >= 400:
            raise MonidError(f"provider answered HTTP {http}")
        return extract_records(data.get("output"))

    def collect_probe(
        self, client: httpx.Client, probe: SocialProbe, since: datetime, run_tag: str
    ) -> list[RawItemIn]:
        kept, cost = self._probe(client, probe, since, run_tag)
        self.spent_usd += cost
        self.reports.append(ProbeReport(probe.key, "ok", len(kept), cost))
        return kept

    def _probe(
        self, client: httpx.Client, probe: SocialProbe, since: datetime, run_tag: str
    ) -> tuple[list[RawItemIn], float]:
        data = self._run(client, probe, run_tag, since)
        cost = reported_cost_usd(data)
        items = [it for rec in self._records(data) if (it := to_item(rec, probe)) is not None]
        items = [i for i in items if i.published_at is None or i.published_at >= since]
        floor = self.opts.min_engagement if probe.min_engagement is None else probe.min_engagement
        items = [i for i in items if _score(i) >= floor]
        items.sort(key=_score, reverse=True)
        return items[: probe.max_items], cost

    def collect(self, since: datetime) -> list[RawItemIn]:
        """Runs the probes ``opts.workers`` at a time: one after another, 21 X searches took the 18:00
        Snapchat send past 15 minutes (21 Dec 2026). Each started call reserves ``max_usd_per_call`` so
        calls in flight never take the run past its budget; results keep the probes' order."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        run_tag = f"newsroom-{since:%Y%m%d%H}"
        lock = threading.Lock()
        reserved = [0.0]
        results: dict[int, list[RawItemIn]] = {}
        reports: dict[int, ProbeReport] = {}

        def one(i: int, probe: SocialProbe, client: httpx.Client) -> None:
            with lock:
                if self.spent_usd + reserved[0] + self.opts.max_usd_per_call > self.opts.max_usd_per_run:
                    reports[i] = ProbeReport(probe.key, "skipped", error="run budget reached")
                    log.warning("social.budget_reached", spent_usd=round(self.spent_usd, 4), probe=probe.key)
                    return
                reserved[0] += self.opts.max_usd_per_call
            try:
                kept, cost = self._probe(client, probe, since, run_tag)
                with lock:
                    self.spent_usd += cost
                results[i] = kept
                reports[i] = ProbeReport(probe.key, "ok", len(kept), cost)
            except (MonidError, httpx.HTTPError, ValueError, KeyError) as exc:
                err = f"{type(exc).__name__}: {exc}"[:300]
                reports[i] = ProbeReport(probe.key, "failed", error=err)
                log.warning("social.probe_failed", probe=probe.key, endpoint=probe.endpoint, error=err)
            finally:
                with lock:
                    reserved[0] -= self.opts.max_usd_per_call

        with self._client() as client, ThreadPoolExecutor(max_workers=max(1, self.opts.workers)) as pool:
            for future in [pool.submit(one, i, p, client) for i, p in enumerate(self.opts.probes)]:
                future.result()
        out = [item for i in sorted(results) for item in results[i]]
        self.reports.extend(reports[i] for i in sorted(reports))
        log.info(
            "social.done",
            items=len(out),
            spent_usd=round(self.spent_usd, 4),
            probes={r.key: (r.status, r.items) for r in self.reports},
        )
        if self.opts.probes and not any(r.status == "ok" for r in self.reports):
            raise MonidError(
                "every social probe failed: " + "; ".join(f"{r.key}: {r.error}" for r in self.reports)
            )
        return out


def _score(item: RawItemIn) -> int:
    e = item.engagement or {}
    return e.get("likes", 0) + e.get("comments", 0) + e.get("shares", 0)


def fill_since(value: Any, since: datetime | None) -> Any:
    """Replace ``{since}`` in probe inputs with the run's start date (UTC), e.g. for X's ``since:``."""
    if since is None:
        return value
    if isinstance(value, str):
        return value.replace("{since}", since.astimezone(UTC).strftime("%Y-%m-%d"))
    if isinstance(value, list):
        return [fill_since(v, since) for v in value]
    if isinstance(value, dict):
        return {k: fill_since(v, since) for k, v in value.items()}
    return value


def build_monid_collector(api_key: str | None, opts: SocialOpts) -> MonidCollector | None:
    if not opts.enabled or not opts.probes:
        return None
    if not api_key:
        log.warning("social.no_api_key", hint="set MONID_API_KEY on the Render cron job")
        return None
    return MonidCollector(api_key=api_key, opts=opts)
