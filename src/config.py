"""Configuration loaded from the environment.

Secrets live in ``.env`` (gitignored) and are read into a frozen dataclass.
``Config`` deliberately overrides ``__repr__`` so that printing or logging it
can never leak a token -- see :func:`_redact`.

Note what is NOT here: the destination phone number.  That is hardcoded in
``src/safety.py`` so no environment variable can redirect a call.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, fields
from pathlib import Path

from dotenv import load_dotenv

from src import realtime

log = logging.getLogger(__name__)

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Env vars that must be present before we can place a live call.
REQUIRED_FOR_LIVE_CALLS = (
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_FROM_NUMBER",
    "OPENAI_API_KEY",
    "PUBLIC_BASE_URL",
)

_SECRET_HINTS = ("token", "key", "secret", "sid", "password")


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


def _redact(name: str, value: object) -> object:
    if not isinstance(value, str) or not value:
        return value
    if any(hint in name.lower() for hint in _SECRET_HINTS):
        return f"<set:{len(value)} chars>"
    return value


def missing_env_keys() -> list[str]:
    """Which live-call env vars are absent or still placeholder-ish."""
    missing = []
    for key in REQUIRED_FOR_LIVE_CALLS:
        value = os.getenv(key, "").strip()
        if not value or value.startswith(("your_", "AC" + "x" * 4, "sk-proj-xxx")):
            missing.append(key)
        elif "your-tunnel-here" in value:
            missing.append(key)
    return missing


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    twilio_account_sid: str
    twilio_auth_token: str
    twilio_from_number: str
    openai_api_key: str
    openai_realtime_model: str
    openai_voice: str
    public_base_url: str
    server_host: str
    server_port: int
    max_call_seconds: int
    max_calls_per_run: int
    calls_dir: Path

    @classmethod
    def load(cls, *, require_secrets: bool = True) -> "Config":
        """Build a Config from the environment.

        ``require_secrets=False`` is what ``--dry-run`` uses: it lets the whole
        pipeline be exercised offline with blank credentials.
        """
        if require_secrets:
            missing = missing_env_keys()
            if missing:
                raise ConfigError(
                    "Missing required environment variables: "
                    + ", ".join(missing)
                    + "\nCopy .env.example to .env and fill them in."
                )

        return cls(
            twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
            twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
            twilio_from_number=os.getenv("TWILIO_FROM_NUMBER", ""),
            openai_api_key=os.getenv("OPENAI_API_KEY", ""),
            openai_realtime_model=os.getenv("OPENAI_REALTIME_MODEL", realtime.DEFAULT_MODEL),
            openai_voice=os.getenv("OPENAI_VOICE", "alloy"),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").rstrip("/"),
            server_host=os.getenv("SERVER_HOST", "0.0.0.0"),
            server_port=_env_int("SERVER_PORT", 8080),
            max_call_seconds=_env_int("MAX_CALL_SECONDS", 210),
            max_calls_per_run=_env_int("MAX_CALLS_PER_RUN", 1),
            calls_dir=PROJECT_ROOT / "calls",
        )

    @property
    def websocket_url(self) -> str:
        """The wss:// URL Twilio will connect its media stream to."""
        # This derives a URL; it does not verify a tunnel. If a tunnel was
        # restarted, the new base URL must be loaded by both processes.
        return self.public_base_url.replace("https://", "wss://").replace(
            "http://", "ws://"
        ) + "/media-stream"

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        parts = ", ".join(
            f"{f.name}={_redact(f.name, getattr(self, f.name))!r}" for f in fields(self)
        )
        return f"Config({parts})"
