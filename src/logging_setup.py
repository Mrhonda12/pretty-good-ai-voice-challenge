"""Logging configuration.

Two things worth knowing:

1. Everything goes to ``logs/caller.log`` as well as the console, because the
   interesting failures in Phase 2+ happen inside a 90-second realtime audio
   stream and scrollback is not a debugging tool.
2. A :class:`SecretFilter` scrubs known credential values out of every record
   before it is emitted. Config redaction (``Config.__repr__``) protects against
   printing a config object; this protects against everything else -- a Twilio
   SDK exception echoing an auth header, a stray f-string, a traceback.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"

_CONSOLE_FORMAT = "%(asctime)s  %(levelname)-7s %(name)-18s %(message)s"
_FILE_FORMAT = "%(asctime)s  %(levelname)-7s %(name)-24s %(funcName)s:%(lineno)d  %(message)s"

# Env vars whose *values* must never appear in a log line.
_SECRET_ENV_VARS = (
    "TWILIO_AUTH_TOKEN",
    "TWILIO_ACCOUNT_SID",
    "OPENAI_API_KEY",
)


class SecretFilter(logging.Filter):
    """Replaces any known credential value with ``***REDACTED***``."""

    def __init__(self) -> None:
        super().__init__()
        # Only configured values captured by this filter are scrubbed here.
        # Never treat log filtering as permission to publish raw artifacts or
        # print environment variables while diagnosing authentication.
        self._secrets = [
            value
            for name in _SECRET_ENV_VARS
            if (value := os.getenv(name, "").strip()) and len(value) >= 8
        ]

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        # Render the message once, then scrub. Args are cleared so the
        # already-formatted text is what downstream handlers emit.
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return True
        scrubbed = message
        for secret in self._secrets:
            scrubbed = scrubbed.replace(secret, "***REDACTED***")
        if scrubbed != message:
            record.msg = scrubbed
            record.args = ()
        return True


def setup_logging(verbose: bool = False) -> Path:
    """Configure console + rotating file logging. Returns the log file path."""
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / "caller.log"

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    secret_filter = SecretFilter()

    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter(_CONSOLE_FORMAT, datefmt="%H:%M:%S"))
    console.addFilter(secret_filter)
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)  # file always gets full detail
    file_handler.setFormatter(logging.Formatter(_FILE_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    file_handler.addFilter(secret_filter)
    root.addHandler(file_handler)

    # Third-party libraries are chatty at DEBUG and drown out our own lines.
    for noisy in ("websockets", "urllib3", "httpx", "httpcore", "twilio", "openai"):
        logging.getLogger(noisy).setLevel(logging.INFO)

    return log_file


@contextmanager
def call_log(call_id: str):
    """Tee logs into ``logs/<call_id>.log`` for the duration of one call.

    Used in Phase 2+ so each call has a self-contained debugging record.
    """
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"{call_id}.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(_FILE_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    handler.addFilter(SecretFilter())

    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield path
    finally:
        root.removeHandler(handler)
        handler.close()
