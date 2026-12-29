"""Load and validate settings.yaml, sources.yaml, editorial_profile.yaml and scoring.yaml.

Secrets come from the environment (see .env.example); everything else from YAML in config/.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from newsroom.collectors.rss import google_news_url
from newsroom.schemas import Market

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"

Effort = Literal["low", "medium", "high", "xhigh", "max"]
AgentKey = Literal[
    "editor_in_chief",
    "reporter_triage",
    "trend_analyst",
    "editor",
    "content_strategist",
    "snapchat_editor",
    "snapchat_photo_check",
    "snapchat_designer",
    "snapchat_stories",
    "snapchat_search",
]


class Env(BaseSettings):
    """Secrets and environment-specific values."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    anthropic_api_key: str | None = None
    database_url: str = "postgresql+psycopg://newsroom:newsroom@localhost:5432/newsroom"
    slack_bot_token: str | None = None
    x_api_bearer_token: str | None = None
    monid_api_key: str | None = None  # social media scan (TikTok, Instagram, X) through monid.ai
    pexels_api_key: str | None = None  # free stock photos of ordinary things for the Snapchat posts
    newsroom_env: Literal["dev", "prod"] = "dev"
    newsroom_config: Path = CONFIG_DIR / "settings.yaml"
    log_level: str = "INFO"
    # Optional overrides for the Slack channels in settings.yaml. Accept a name ("#balaconah-newsroom")
    # or a channel ID ("C0123ABCD"); an ID keeps working if the channel is renamed.
    slack_briefing_channel: str | None = None
    slack_test_channel: str | None = None
    slack_ops_channel: str | None = None
    slack_snapchat_channel: str | None = None  # overrides slack.channel in config/snapchat.yaml
    slack_signing_secret: str | None = None  # verifies «تعديل» clicks sent to the Snapchat web service

    @field_validator("database_url")
    @classmethod
    def _use_psycopg_driver(cls, v: str) -> str:
        """Hosts (e.g. Render) hand out ``postgres://`` URLs; SQLAlchemy needs the driver name."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix) :]
        return v


class AgentModel(BaseModel):
    model: str
    effort: Effort = "medium"
    max_tokens: int = 16000


class Schedule(BaseModel):
    working_days: list[str]
    run_at: str
    holidays: list[str] = Field(default_factory=list)


class AnthropicOpts(BaseModel):
    use_batch_api_for_triage: bool = False
    prompt_caching: bool = True
    web_search_max_uses_per_call: int = 3
    web_search_usd_per_1000: float = 10.0


class Thresholds(BaseModel):
    relevance_min: int = 40
    top_stories: int = 30  # safety limit only (Slack allows 50 blocks per message)
    max_recommendations: int = 12
    dedupe_title_similarity: float = 0.6
    dedupe_window_hours: int = 72
    near_miss_band: int = 20
    near_miss_max: int = 8


class Limits(BaseModel):
    run_cost_ceiling_usd: float = 15
    monthly_budget_usd: float = 300
    max_raw_items_per_run: int = 2000
    run_timeout_minutes: int = 90


class SlackOpts(BaseModel):
    briefing_channel: str
    test_channel: str
    ops_channel: str
    thread_details: bool = True


class BriefingOpts(BaseModel):
    trend_tags: bool = False  # show the Trend Analyst's tag under «تستحق انتباهكم» lines (needs Razan's OK)


class Retention(BaseModel):
    raw_payload_days: int = 90
    unpromoted_raw_items_days: int = 30


class Settings(BaseModel):
    timezone: str = "Asia/Riyadh"
    briefing_language: Literal["ar", "en", "bilingual"] = "ar"
    schedule: Schedule
    models: dict[str, Any]
    anthropic: AnthropicOpts = AnthropicOpts()
    thresholds: Thresholds = Thresholds()
    limits: Limits = Limits()
    slack: SlackOpts
    retention: Retention = Retention()
    briefing: BriefingOpts = BriefingOpts()
    pricing: dict[str, dict[str, float]] = Field(default_factory=dict)

    def agent_model(self, agent: AgentKey) -> AgentModel:
        return AgentModel.model_validate(self.models[agent])

    @property
    def refusal_fallbacks(self) -> str | None:
        value = self.models.get("refusal_fallbacks")
        return str(value) if value else None


class SourceDef(BaseModel):
    key: str
    name: str
    kind: Literal["rss", "news_api", "x", "extend", "web_page", "balaconah_site", "manual", "social"]
    market: Market
    language: str = "en"
    credibility: int = 3
    url: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class SocialProbe(BaseModel):
    """One paid Monid endpoint call per run (see config/sources.yaml `social:`)."""

    key: str  # becomes the source key "social_<platform>_<key>"
    platform: Literal["tiktok", "instagram", "x", "youtube", "snapchat"]
    provider: str
    endpoint: str
    input: dict[str, Any] = Field(default_factory=dict)
    max_items: int = 15  # keep the most engaged posts only, so triage stays cheap
    language: str = "ar"
    min_engagement: int | None = None  # overrides SocialOpts.min_engagement for this probe


class WatchGroup(BaseModel):
    """A further set of official X accounts with its own search size.

    Busy news accounts post dozens of times a day, so they share a search with only a few others: in a
    15-account search they would fill the ``max_posts`` alone and hide the quieter accounts' posts.
    """

    name: str
    handles: list[str] = Field(default_factory=list)
    per_call: int = 15
    max_posts: int = 100
    max_items: int = 60


class WatchAccounts(BaseModel):
    """Official X accounts read in full every run, whatever their engagement.

    An official body or brand often announces a new identity only in its own post, without the word
    «هوية» (SCFPA, Dec 2026: «ملامحٌ جديدة.. ورسالةٌ ثابتة»), so a keyword search misses it. Handles are
    grouped into one X search per ``per_call`` accounts: ``(from:a OR from:b …) since:<date>``. ``handles``
    come first, then each of ``groups`` in order, so the run budget cuts the last groups first.
    """

    handles: list[str] = Field(default_factory=list)
    per_call: int = 15  # handles per search; X caps the length of a query
    max_posts: int = 100  # posts asked from the scraper per search (billed per post)
    max_items: int = 60  # posts kept per search
    groups: list[WatchGroup] = Field(default_factory=list)

    def all_groups(self) -> list[WatchGroup]:
        first = WatchGroup(
            name="main",
            handles=self.handles,
            per_call=self.per_call,
            max_posts=self.max_posts,
            max_items=self.max_items,
        )
        return [first, *self.groups]

    def is_empty(self) -> bool:
        return not any(h.strip() for g in self.all_groups() for h in g.handles)

    def probes(self) -> list[SocialProbe]:
        out: list[SocialProbe] = []
        seen: set[str] = set()
        for group in self.all_groups():
            handles: list[str] = []
            for raw in group.handles:
                h = raw.strip().lstrip("@")
                if h and h.lower() not in seen:
                    seen.add(h.lower())
                    handles.append(h)
            step = max(1, group.per_call)
            for i in range(0, len(handles), step):
                chunk = handles[i : i + step]
                query = "(" + " OR ".join(f"from:{h}" for h in chunk) + ") since:{since}"
                out.append(
                    SocialProbe(
                        key=f"official_{len(out) + 1}",
                        platform="x",
                        provider="apify",
                        endpoint="/apidojo/tweet-scraper",
                        input={
                            "body": {"searchTerms": [query], "sort": "Latest", "maxItems": group.max_posts}
                        },
                        max_items=group.max_items,
                        min_engagement=0,
                    )
                )
        return out


class SocialOpts(BaseModel):
    enabled: bool = False
    max_usd_per_run: float = 1.0  # hard stop: no new call once this is spent
    max_usd_per_call: float = 0.10  # sent to Monid as maxCost; a pricier call is refused unbilled
    workers: int = 6  # probes run at the same time (each X search waits up to 2 minutes on Monid)
    min_engagement: int = 0  # drop posts with fewer likes + comments + shares
    probes: list[SocialProbe] = Field(default_factory=list)
    official_accounts: WatchAccounts = WatchAccounts()

    @model_validator(mode="after")
    def _add_official_probes(self) -> SocialOpts:
        """Official accounts go first, so the run budget never cuts them."""
        keys = {p.key for p in self.probes}
        self.probes = [p for p in self.official_accounts.probes() if p.key not in keys] + self.probes
        return self


class Config(BaseModel):
    settings: Settings
    sources: list[SourceDef]
    news_queries_ar: list[str]
    news_queries_en: list[str]
    editorial_profile: dict[str, Any]
    scoring: dict[str, Any]
    calibration: dict[str, Any] = Field(default_factory=dict)
    social: SocialOpts = SocialOpts()

    @property
    def section_keys(self) -> list[str]:
        return list(self.editorial_profile["sections"].keys())


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


def _load_calibration(path: Path) -> dict[str, Any]:
    """Reporter calibration (watchlist, examples). Optional; empty entries are dropped."""
    if not path.exists():
        return {}
    pruned: dict[str, Any] = _prune(_load_yaml(path))
    return pruned


def _prune(value: Any) -> Any:
    if isinstance(value, dict):
        pruned = {k: _prune(v) for k, v in value.items()}
        return {k: v for k, v in pruned.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [x for x in (_prune(v) for v in value) if x not in (None, "", [], {})]
    return value


def _flatten_sources(raw: dict[str, Any]) -> list[SourceDef]:
    out: list[SourceDef] = []
    for entry in raw.get("balaconah", []):
        if entry["kind"] == "balaconah_site":
            out.append(
                SourceDef(
                    key=entry["key"],
                    name="Balaconah website",
                    kind="balaconah_site",
                    market="ksa",
                    language="ar",
                    credibility=5,
                    url=entry["url"],
                )
            )
    for market, entries in (raw.get("rss_news") or {}).items():
        mkt: Market = "gcc" if market == "gcc_mena" else market
        for e in entries:
            url = e.get("url")
            if e.get("site"):
                query = " ".join(x for x in (f"site:{e['site']}", e.get("topic"), "when:2d") if x)
                url = google_news_url(query, e.get("language", "en"))
            out.append(
                SourceDef(
                    key=e["key"],
                    name=e["name"],
                    kind="rss",
                    market=mkt,
                    language=e.get("language", "en"),
                    credibility=e.get("credibility", 3),
                    url=url,
                )
            )
    return out


def _apply_env_overrides(settings: Settings, env: Env | None) -> Settings:
    if env is None:
        return settings
    slack = settings.slack.model_copy(
        update={
            k: v
            for k, v in {
                "briefing_channel": env.slack_briefing_channel,
                "test_channel": env.slack_test_channel,
                "ops_channel": env.slack_ops_channel,
            }.items()
            if v
        }
    )
    return settings.model_copy(update={"slack": slack})


def load_config(
    settings_path: Path | None = None, config_dir: Path = CONFIG_DIR, env: Env | None = None
) -> Config:
    """Load all YAML config. Falls back to settings.example.yaml when settings.yaml is absent.

    Slack channel environment variables (``SLACK_BRIEFING_CHANNEL`` etc.) override settings.yaml
    when ``env`` is given.
    """
    if settings_path is None:
        settings_path = config_dir / "settings.yaml"
        if not settings_path.exists():
            settings_path = config_dir / "settings.example.yaml"
    sources_raw = _load_yaml(config_dir / "sources.yaml")
    news = sources_raw.get("news_search") or {}
    return Config(
        settings=_apply_env_overrides(Settings.model_validate(_load_yaml(settings_path)), env),
        sources=_flatten_sources(sources_raw),
        news_queries_ar=list(news.get("queries_ar", [])),
        news_queries_en=list(news.get("queries_en", [])),
        editorial_profile=_load_yaml(config_dir / "editorial_profile.yaml"),
        scoring=_load_yaml(config_dir / "scoring.yaml"),
        calibration=_load_calibration(config_dir / "reporter_calibration.yaml"),
        social=SocialOpts.model_validate(sources_raw.get("social") or {}),
    )


@lru_cache(maxsize=1)
def get_env() -> Env:
    return Env()
