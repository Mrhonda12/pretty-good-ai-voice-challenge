"""Configuration: missing credentials, placeholder detection, secret redaction."""

import pytest

from src.config import Config, ConfigError, missing_env_keys

LIVE_KEYS = (
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_FROM_NUMBER",
    "OPENAI_API_KEY",
    "PUBLIC_BASE_URL",
)


@pytest.fixture
def filled_env(monkeypatch):
    values = {
        "TWILIO_ACCOUNT_SID": "AC" + "1" * 32,
        "TWILIO_AUTH_TOKEN": "a-real-looking-auth-token",
        "TWILIO_FROM_NUMBER": "+15551234567",
        "OPENAI_API_KEY": "sk-proj-realkeymaterial",
        "PUBLIC_BASE_URL": "https://abc123.ngrok-free.app",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


# --- missing credentials ----------------------------------------------------

@pytest.mark.parametrize("absent", LIVE_KEYS)
def test_each_missing_credential_is_reported(monkeypatch, filled_env, absent):
    monkeypatch.delenv(absent, raising=False)
    assert absent in missing_env_keys()


def test_all_missing_credentials_are_reported_at_once(monkeypatch):
    for key in LIVE_KEYS:
        monkeypatch.delenv(key, raising=False)
    assert set(missing_env_keys()) == set(LIVE_KEYS)


def test_loading_without_credentials_raises_a_clear_error(monkeypatch):
    for key in LIVE_KEYS:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ConfigError) as exc:
        Config.load()
    message = str(exc.value)
    assert "TWILIO_ACCOUNT_SID" in message
    assert ".env" in message


def test_missing_twilio_credentials_alone_block_a_live_call(monkeypatch, filled_env):
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)

    with pytest.raises(ConfigError, match="TWILIO"):
        Config.load()


def test_missing_openai_key_alone_blocks_a_live_call(monkeypatch, filled_env):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        Config.load()


def test_dry_run_path_loads_with_no_credentials_at_all(monkeypatch):
    for key in LIVE_KEYS:
        monkeypatch.delenv(key, raising=False)

    cfg = Config.load(require_secrets=False)
    assert cfg.openai_api_key == ""
    assert cfg.max_call_seconds > 0


# --- placeholders -----------------------------------------------------------

def test_unedited_placeholder_url_counts_as_missing(monkeypatch, filled_env):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://your-tunnel-here.ngrok-free.app")
    assert "PUBLIC_BASE_URL" in missing_env_keys()


def test_unedited_placeholder_token_counts_as_missing(monkeypatch, filled_env):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "your_twilio_auth_token")
    assert "TWILIO_AUTH_TOKEN" in missing_env_keys()


def test_whitespace_only_value_counts_as_missing(monkeypatch, filled_env):
    monkeypatch.setenv("OPENAI_API_KEY", "   ")
    assert "OPENAI_API_KEY" in missing_env_keys()


# --- derived values ---------------------------------------------------------

def test_websocket_url_is_derived_from_the_public_base_url(monkeypatch, filled_env):
    cfg = Config.load()
    assert cfg.websocket_url == "wss://abc123.ngrok-free.app/media-stream"


def test_trailing_slash_on_base_url_is_tolerated(monkeypatch, filled_env):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://abc123.ngrok-free.app/")
    assert Config.load().websocket_url == "wss://abc123.ngrok-free.app/media-stream"


def test_non_integer_limit_is_rejected_clearly(monkeypatch, filled_env):
    monkeypatch.setenv("MAX_CALL_SECONDS", "three minutes")
    with pytest.raises(ConfigError, match="MAX_CALL_SECONDS"):
        Config.load()


# --- model selection --------------------------------------------------------

def test_default_model_is_the_current_ga_model(monkeypatch, filled_env):
    monkeypatch.delenv("OPENAI_REALTIME_MODEL", raising=False)
    assert Config.load().openai_realtime_model == "gpt-realtime-2.1"


def test_model_stays_overridable_without_a_code_change(monkeypatch, filled_env):
    """A newer snapshot must be selectable from .env alone."""
    monkeypatch.setenv("OPENAI_REALTIME_MODEL", "gpt-realtime-9.9")
    assert Config.load().openai_realtime_model == "gpt-realtime-9.9"


def test_default_model_is_not_an_obsolete_snapshot(monkeypatch, filled_env):
    monkeypatch.delenv("OPENAI_REALTIME_MODEL", raising=False)
    model = Config.load().openai_realtime_model

    assert model not in {"gpt-4o-realtime-preview", "gpt-realtime"}


# --- secret handling --------------------------------------------------------

def test_repr_never_leaks_a_credential(monkeypatch, filled_env):
    text = repr(Config.load())

    assert "a-real-looking-auth-token" not in text
    assert "sk-proj-realkeymaterial" not in text
    assert "AC" + "1" * 32 not in text
    # Non-secret fields stay readable for debugging.
    assert "abc123.ngrok-free.app" in text


def test_no_ngrok_credential_is_part_of_configuration(monkeypatch, filled_env):
    """The app does not launch or manage ngrok, so it stores no ngrok secret."""
    from dataclasses import fields

    names = {f.name for f in fields(Config.load())}
    assert not any("ngrok" in name.lower() for name in names)
