"""Production ASGI entrypoint:  uvicorn src.asgi:app

Exists so there is exactly one importable app object and it is always fully
wired. ``src.server`` deliberately exposes no module-level ``app``: the previous
``uvicorn src.server:app`` served an unwired application, which silently drained
two real calls.

Import fails loudly on incomplete configuration rather than starting a server
that would answer Twilio and discard the audio.
"""

from __future__ import annotations

import logging
import os

from src import scenarios
from src.config import Config
from src.live_call import build_production_app
from src.logging_setup import setup_logging

log = logging.getLogger(__name__)

#: Which scenario a call arriving at this server should run.
SCENARIO_ENV_VAR = "CALL_SCENARIO"

setup_logging()

_config = Config.load()
_scenario = scenarios.get(os.getenv(SCENARIO_ENV_VAR, "smoke"))

app, stream_handler = build_production_app(_config, _scenario)

log.info(
    "Production ASGI app ready: scenario=%s model=%s stream_url=%s",
    _scenario.id,
    _config.openai_realtime_model,
    _config.websocket_url,
)
