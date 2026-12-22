import pytest

from techpulse import security
from techpulse.settings import GROUP_MAP, config_issues, describe, resolve
from techpulse.settings import store
from techpulse.settings.schema import Field, validate


@pytest.fixture
def env(monkeypatch):
    values: dict[str, str] = {}
    monkeypatch.setattr(store, "_environment", lambda: values)
    return values


@pytest.mark.parametrize("field,value,expected", [
    (Field("n", "n", "int", min=1, max=10), "5", 5),
    (Field("n", "n", "float", min=0, max=1), 0.5, 0.5),
    (Field("b", "b", "bool"), True, True),
    (Field("u", "u", "url"), " https://example.com/x ", "https://example.com/x"),
    (Field("public_base_url", "u", "url"), "https://pulse.example.com/", "https://pulse.example.com"),
    (Field("c", "c", "cron"), "0 */6 * * *", "0 */6 * * *"),
    (Field("t", "t", "timezone"), "Europe/Berlin", "Europe/Berlin"),
    (Field("l", "l", "list"), [" AI ", "ai", "\"Rust\"", ""], ["AI", "Rust"]),
    (Field("l", "l", "list"), "a, b,,c", ["a", "b", "c"]),
    (Field("r", "r", "text", pattern=r"^[\w.-]+/[\w.-]+$"), "me/data", "me/data"),
    (Field("u", "u", "url"), "", ""),
])
def test_valid_values(field, value, expected):
    assert validate(field, value) == expected


@pytest.mark.parametrize("field,value", [
    (Field("n", "n", "int", min=1, max=10), 0),
    (Field("n", "n", "int", min=1, max=10), 11),
    (Field("n", "n", "int"), 2.5),
    (Field("n", "n", "int"), True),
    (Field("n", "n", "float"), "abc"),
    (Field("b", "b", "bool"), "yes"),
    (Field("u", "u", "url"), "ftp://example.com"),
    (Field("u", "u", "url"), "example.com"),
    (Field("c", "c", "cron"), "every day"),
    (Field("c", "c", "cron"), "0 0 * * * *"),
    (Field("t", "t", "timezone"), "Mars/Olympus"),
    (Field("l", "l", "list"), ["x" * 101]),
    (Field("r", "r", "text", pattern=r"^[\w.-]+/[\w.-]+$"), "no-slash"),
])
def test_invalid_values(field, value):
    with pytest.raises(ValueError):
        validate(field, value)


def test_saved_value_beats_environment_which_beats_default(env):
    env["TOP_N_ARTICLES"] = "20"
    assert resolve({}).delivery.digest_size == 20
    assert resolve({"delivery": {"digest_size": 5}}).delivery.digest_size == 5
    env.clear()
    assert resolve({}).delivery.digest_size == 12


def test_invalid_environment_value_falls_back_to_default(env):
    env["TOP_N_ARTICLES"] = "lots"
    assert resolve({}).delivery.digest_size == 12


def test_legacy_environment_names_configure_providers(env):
    env.update({"GROQ_API_KEY": "gsk_test", "GROQ_MODEL": "m-small", "API_BASE_URL": "https://pulse.example.com/"})
    cfg = resolve({})
    assert cfg.llm_fallback.api_key == "gsk_test"
    assert cfg.llm_fallback.summary_model == "m-small"
    assert cfg.llm_primary.api_key == ""
    assert cfg.general.public_base_url == "https://pulse.example.com"


def test_secrets_are_decrypted_on_resolve_and_masked_on_describe(env):
    raw = {"delivery": {"slack_webhook_url": {"$enc": security.encrypt("https://hooks.slack.com/services/T/B/secret1234")}}}
    assert resolve(raw).delivery.slack_webhook_url.endswith("secret1234")
    group = next(g for g in describe(raw) if g["key"] == "delivery")
    field = next(f for f in group["fields"] if f["key"] == "slack_webhook_url")
    assert field["value"] is None and field["is_set"] and field["hint"] == "ends in 1234"
    assert "secret1234" not in str(describe(raw))


def test_every_secret_field_is_masked(env):
    for g in GROUP_MAP.values():
        for f in g.fields:
            if f.secret:
                assert f.type in ("text", "url")


def test_unknown_or_invalid_changes_are_rejected():
    with pytest.raises(store.SettingsError) as e:
        store.validate_changes("pipeline", {"batch_size": 0, "nope": 1})
    assert set(e.value.errors) == {"batch_size", "nope"}
    with pytest.raises(store.SettingsError):
        store.validate_changes("missing", {})


def test_none_means_reset():
    assert store.validate_changes("pipeline", {"batch_size": None}) == {"batch_size": None}


def test_config_issues(env):
    cfg = resolve({})
    levels = {i["area"]: i["level"] for i in config_issues(cfg, active_feeds=0)}
    assert levels["feeds"] == "error" and levels["ai"] == "error" and levels["delivery"] == "warning"
    env.update({"GROQ_API_KEY": "k", "DISCORD_WEBHOOK_URL": "https://webhooks.example/discord/1/x",
                "API_BASE_URL": "https://p.example.com"})
    raw = {"interests": {"allowed": ["AI"]}, "schedule": {"export_enabled": False}}
    assert config_issues(resolve(raw), active_feeds=3) == []
