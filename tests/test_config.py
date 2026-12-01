from newsroom.config import Config, load_config


def test_config_loads(config: Config) -> None:
    assert config.settings.timezone == "Asia/Riyadh"
    assert config.settings.slack.briefing_channel == "#balaconah-newsroom"
    am = config.settings.agent_model("reporter_triage")
    assert am.model.startswith("claude-")
    assert config.settings.refusal_fallbacks == "default"
    assert "news" in config.section_keys
    assert any(s.key == "campaign_me" and s.url for s in config.sources)
    assert any(s.kind == "balaconah_site" for s in config.sources)
    assert config.news_queries_ar


def test_every_model_has_a_price(config: Config) -> None:
    for key in ("editor_in_chief", "reporter_triage", "trend_analyst", "editor", "content_strategist"):
        assert config.settings.agent_model(key).model in config.settings.pricing  # type: ignore[arg-type]


def test_database_url_gets_psycopg_driver() -> None:
    from newsroom.config import Env

    assert Env(database_url="postgres://u:p@h/db").database_url == "postgresql+psycopg://u:p@h/db"
    assert Env(database_url="postgresql://u:p@h/db").database_url == "postgresql+psycopg://u:p@h/db"
    assert Env(database_url="postgresql+psycopg://x").database_url == "postgresql+psycopg://x"


def test_site_sources_use_google_news() -> None:
    config = load_config()
    by_key = {s.key: s for s in config.sources}
    assert by_key["arab_news"].url == "https://www.arabnews.com/rss.xml"
    drum = by_key["the_drum"].url or ""
    assert drum.startswith("https://news.google.com/rss/search?q=site%3Athedrum.com")
    assert "gcam" not in by_key
    assert all(s.url for s in config.sources)


def test_slack_channel_env_override() -> None:
    from newsroom.config import Env

    env = Env(slack_briefing_channel="C0123ABCD")
    s = load_config(env=env).settings.slack
    assert s.briefing_channel == "C0123ABCD"
    assert s.ops_channel == "#newsroom-ops"


def test_site_topic_and_new_sources() -> None:
    by_key = {s.key: s for s in load_config().sources}
    assert "site%3Agulfbusiness.com+marketing+when%3A2d" in (by_key["gulf_business"].url or "")
    assert by_key["campaign_me_ar"].language == "ar"
    assert by_key["adssplus"].market == "ksa"
    assert len({s.key for s in load_config().sources}) == len(load_config().sources)
