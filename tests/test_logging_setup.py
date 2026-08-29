"""Tests for credential redaction in logs.

The threat this covers: a third-party SDK raises an exception containing an auth
header, or someone writes log.info(f"...{token}"). Config.__repr__ redaction
does not help in either case -- the logging filter does.
"""

import logging

from src.logging_setup import SecretFilter


def _record(msg, *args):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


def test_redacts_a_secret_appearing_in_a_message(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "super_secret_token_value")
    flt = SecretFilter()

    record = _record("Twilio rejected auth: super_secret_token_value")
    assert flt.filter(record)
    assert "super_secret_token_value" not in record.getMessage()
    assert "***REDACTED***" in record.getMessage()


def test_redacts_secret_supplied_via_lazy_args(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-abcdefghijklmnop")
    flt = SecretFilter()

    record = _record("using key %s", "sk-proj-abcdefghijklmnop")
    assert flt.filter(record)
    assert "sk-proj-abcdefghijklmnop" not in record.getMessage()


def test_leaves_ordinary_messages_untouched(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "super_secret_token_value")
    flt = SecretFilter()

    record = _record("Dialing +18054398008")
    assert flt.filter(record)
    assert record.getMessage() == "Dialing +18054398008"


def test_ignores_short_or_empty_values(monkeypatch):
    """A 3-char token would redact half the English language. Skip those."""
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "abc")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    flt = SecretFilter()

    record = _record("abc is a normal word here")
    assert flt.filter(record)
    assert record.getMessage() == "abc is a normal word here"
