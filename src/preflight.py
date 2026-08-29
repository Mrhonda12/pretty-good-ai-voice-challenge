"""Live preflight: everything checkable without dialling.

A preflight pass is *not* a call. It must not reserve budget, must not open a
billable connection, and must not contact Twilio's call API. It answers one
question: if we dialled right now, which of the things we control would break?

Optional external checks live here too, but only ones that are free and
side-effect-free, and only when explicitly requested.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from src import realtime as rt
from src import safety
from src.config import Config

log = logging.getLogger(__name__)

E164 = re.compile(r"^\+[1-9]\d{7,14}$")

#: Hosts that mean "not configured". Fine for mock runs, fatal for a live call.
PLACEHOLDER_MARKERS = (
    ".invalid",
    "your-tunnel-here",
    "example.ngrok-free.app",
    "public-base-url-not-set",
)


class PreflightFailed(RuntimeError):
    """Raised when a live call must not be attempted."""


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    fatal: bool = True

    @property
    def marker(self) -> str:
        if self.passed:
            return "ok"
        return "FAIL" if self.fatal else "warn"


def validate_public_base_url(url: str) -> str:
    """Return the URL, or raise. Live mode demands a real HTTPS endpoint.

    Twilio fetches our TwiML over the public internet and opens a WSS media
    stream. A missing, HTTP, or placeholder URL produces a call that connects
    and then sits in silence -- an expensive way to learn about a typo.
    """
    if not url:
        raise PreflightFailed(
            "PUBLIC_BASE_URL is not set. Start a tunnel (e.g. `ngrok http 8080`) "
            "and put its HTTPS forwarding URL in .env."
        )
    if url.startswith("http://"):
        raise PreflightFailed(
            f"PUBLIC_BASE_URL must be HTTPS, got {url!r}. Twilio requires TLS for "
            "media streams."
        )
    if not url.startswith("https://"):
        raise PreflightFailed(f"PUBLIC_BASE_URL must start with https://, got {url!r}")

    host = url.split("://", 1)[-1]
    if not host or "/" in host.rstrip("/"):
        raise PreflightFailed(
            f"PUBLIC_BASE_URL must be a bare origin with no path, got {url!r}"
        )
    for marker in PLACEHOLDER_MARKERS:
        if marker in url:
            raise PreflightFailed(
                f"PUBLIC_BASE_URL still looks like a placeholder ({url!r}). "
                "That is fine for mock runs but cannot be used for a live call."
            )
    return url


def derive_stream_url(public_base_url: str) -> str:
    """HTTPS origin -> WSS media-stream URL. The only source of the stream URL."""
    validated = validate_public_base_url(public_base_url)
    return "wss://" + validated.split("://", 1)[-1].rstrip("/") + "/media-stream"


def _check(name: str, fn: Callable[[], str], *, fatal: bool = True) -> CheckResult:
    try:
        return CheckResult(name, True, fn(), fatal)
    except Exception as exc:
        return CheckResult(name, False, str(exc), fatal)


def run_preflight(
    scenario_id: str,
    config: Config,
    budget: safety.CallBudget,
) -> list[CheckResult]:
    """Every validation possible without dialling. Consumes no budget."""
    from src import scenarios

    results: list[CheckResult] = []

    def scenario_exists() -> str:
        scenario = scenarios.get(scenario_id)
        return f"{scenario.id} ({scenario.max_seconds}s ceiling)"

    def destination_authorized() -> str:
        auth = safety.authorize_call(safety.ASSESSMENT_NUMBER)
        if not safety.is_valid_authorization(auth):
            raise PreflightFailed("authorisation object failed its own validation")
        return auth.destination

    def budget_available() -> str:
        # Deliberately reads remaining rather than calling reserve().
        # A validation pass is not a call.
        if budget.remaining < 1:
            raise PreflightFailed(
                f"no calls left in this run's budget ({budget.placed}/{budget.max_calls} used)"
            )
        return f"{budget.remaining} of {budget.max_calls} call(s) available"

    def twilio_sid() -> str:
        sid = config.twilio_account_sid
        if not sid:
            raise PreflightFailed("TWILIO_ACCOUNT_SID is not set")
        if not sid.startswith("AC"):
            raise PreflightFailed("TWILIO_ACCOUNT_SID should start with 'AC'")
        return f"{sid[:6]}... ({len(sid)} chars)"

    def twilio_token() -> str:
        if not config.twilio_auth_token:
            raise PreflightFailed("TWILIO_AUTH_TOKEN is not set")
        return f"set ({len(config.twilio_auth_token)} chars)"

    def twilio_from() -> str:
        number = config.twilio_from_number
        if not number:
            raise PreflightFailed("TWILIO_FROM_NUMBER is not set")
        if not E164.match(number):
            raise PreflightFailed(
                f"TWILIO_FROM_NUMBER must be E.164 (e.g. +15551234567), got {number!r}"
            )
        if number == safety.ASSESSMENT_NUMBER:
            raise PreflightFailed("TWILIO_FROM_NUMBER must not be the assessment line")
        return number

    def openai_key() -> str:
        key = config.openai_api_key
        if not key:
            raise PreflightFailed("OPENAI_API_KEY is not set")
        if not key.startswith("sk-"):
            raise PreflightFailed("OPENAI_API_KEY should start with 'sk-'")
        return f"set ({len(key)} chars)"

    def realtime_model() -> str:
        model = config.openai_realtime_model
        if not model:
            raise PreflightFailed("OPENAI_REALTIME_MODEL is empty")
        return f"{model} -> {rt.realtime_url(model)}"

    def public_url() -> str:
        return validate_public_base_url(config.public_base_url)

    def media_url() -> str:
        url = derive_stream_url(config.public_base_url)
        if not url.startswith("wss://"):
            raise PreflightFailed(f"derived media URL is not WSS: {url}")
        return url

    def endpoints() -> str:
        # Derived from the validated URL, so an unset PUBLIC_BASE_URL fails here
        # too rather than printing a plausible-looking bare "/twiml".
        base = validate_public_base_url(config.public_base_url)
        return f"{base}/twiml (POST), {base}/health (GET)"

    def dependencies() -> str:
        import importlib

        missing = []
        for module in ("websockets", "fastapi", "uvicorn", "twilio", "pydantic"):
            try:
                importlib.import_module(module)
            except ImportError:
                missing.append(module)
        if missing:
            raise PreflightFailed("missing packages: " + ", ".join(missing))
        return "websockets, fastapi, uvicorn, twilio, pydantic"

    def no_beta_header() -> str:
        headers = rt.build_connection_headers(config.openai_api_key or "sk-placeholder")
        if any(k.lower() == "openai-beta" for k in headers):
            raise PreflightFailed("obsolete OpenAI-Beta header would be sent")
        return "Authorization only"

    for name, fn in (
        ("scenario exists", scenario_exists),
        ("destination authorized", destination_authorized),
        ("call budget available", budget_available),
        ("twilio account sid", twilio_sid),
        ("twilio auth token", twilio_token),
        ("twilio from number", twilio_from),
        ("openai api key", openai_key),
        ("realtime model", realtime_model),
        ("public base url (https)", public_url),
        ("derived media url (wss)", media_url),
        ("server endpoints", endpoints),
        ("dependencies installed", dependencies),
        ("no obsolete beta header", no_beta_header),
    ):
        results.append(_check(name, fn))

    return results


def all_passed(results: list[CheckResult]) -> bool:
    return all(r.passed for r in results if r.fatal)


# --- Optional external checks ----------------------------------------------
# Each is free and side-effect-free, and only runs when explicitly requested.


def check_twilio_credentials(config: Config) -> CheckResult:
    """Authenticate against Twilio by *reading* account metadata. Creates nothing."""

    def probe() -> str:
        if not (config.twilio_account_sid and config.twilio_auth_token):
            raise PreflightFailed("Twilio credentials are not configured")
        from twilio.rest import Client

        client = Client(config.twilio_account_sid, config.twilio_auth_token)
        account = client.api.accounts(config.twilio_account_sid).fetch()
        return f"authenticated: {account.friendly_name} (status={account.status})"

    return _check("twilio credentials (read-only)", probe)


def check_openai_credentials(config: Config) -> CheckResult:
    """Validate the key with a plain model list.

    Deliberately NOT a realtime handshake: listing models is free and generates
    no audio, whereas opening a realtime session may start a billable session.
    """

    def probe() -> str:
        if not config.openai_api_key:
            raise PreflightFailed("OPENAI_API_KEY is not configured")
        import httpx

        response = httpx.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {config.openai_api_key}"},
            timeout=15.0,
        )
        if response.status_code == 401:
            raise PreflightFailed("OpenAI rejected the key (401)")
        response.raise_for_status()
        count = len(response.json().get("data", []))
        return f"key accepted; {count} models visible"

    return _check("openai credentials (models list)", probe)


def check_public_url_reachable(config: Config) -> CheckResult:
    """Confirm our own /health is reachable from the public internet."""

    def probe() -> str:
        url = validate_public_base_url(config.public_base_url)
        import httpx

        response = httpx.get(f"{url}/health", timeout=15.0, follow_redirects=True)
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "ok":
            raise PreflightFailed(f"/health returned {body!r}")
        return f"{url}/health reachable; stream_url={body.get('stream_url')}"

    return _check("public url reachable", probe)
