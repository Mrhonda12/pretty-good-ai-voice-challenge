"""The live path: realtime client, live placer wiring, preflight, and guards.

Nothing here opens a socket, dials a number, or spends money. Where a live
call would happen, the boundary is asserted rather than crossed.
"""

import asyncio
from dataclasses import replace

import pytest

from src import preflight, realtime as rt, safety, telephony
from src.channels import InMemoryChannel
from src.config import Config
from src.errors import RealtimeError
from src.mocks import FakeRealtimePeer
from src.preflight import PreflightFailed, derive_stream_url, validate_public_base_url
from src.realtime_client import await_session_ready, open_realtime_channel
from src.scenarios import SMOKE_TEST


@pytest.fixture
def live_env(monkeypatch):
    values = {
        "TWILIO_ACCOUNT_SID": "AC" + "1" * 32,
        "TWILIO_AUTH_TOKEN": "auth-token-material",
        "TWILIO_FROM_NUMBER": "+15551234567",
        "OPENAI_API_KEY": "sk-proj-keymaterial",
        "PUBLIC_BASE_URL": "https://a1b2c3.ngrok-free.app",
        "MAX_CALLS_PER_RUN": "1",
        "MAX_CALL_SECONDS": "210",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Config.load()


# --- PUBLIC_BASE_URL validation ---------------------------------------------

def test_https_url_is_accepted():
    assert validate_public_base_url("https://abc.ngrok-free.app") == "https://abc.ngrok-free.app"


def test_missing_public_base_url_is_rejected():
    with pytest.raises(PreflightFailed, match="not set"):
        validate_public_base_url("")


def test_http_public_base_url_is_rejected():
    """Twilio requires TLS for media streams."""
    with pytest.raises(PreflightFailed, match="HTTPS"):
        validate_public_base_url("http://abc.ngrok-free.app")


@pytest.mark.parametrize(
    "url",
    [
        "wss://abc.ngrok-free.app",
        "abc.ngrok-free.app",
        "ftp://abc.example",
    ],
)
def test_non_https_schemes_are_rejected(url):
    with pytest.raises(PreflightFailed):
        validate_public_base_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://mock.invalid",
        "https://public-base-url-not-set.invalid/media-stream",
        "https://your-tunnel-here.ngrok-free.app",
        "https://example.ngrok-free.app",
    ],
)
def test_placeholder_urls_are_rejected_for_live_use(url):
    """Fine for mock runs; fatal for a live call."""
    with pytest.raises(PreflightFailed):
        validate_public_base_url(url)


def test_url_with_a_path_is_rejected():
    with pytest.raises(PreflightFailed, match="bare origin"):
        validate_public_base_url("https://abc.ngrok-free.app/some/path")


# --- HTTPS -> WSS derivation -------------------------------------------------

def test_https_derives_a_wss_media_url():
    assert derive_stream_url("https://abc.ngrok-free.app") == (
        "wss://abc.ngrok-free.app/media-stream"
    )


def test_trailing_slash_is_tolerated_in_derivation():
    assert derive_stream_url("https://abc.ngrok-free.app/") == (
        "wss://abc.ngrok-free.app/media-stream"
    )


def test_stream_url_cannot_be_derived_from_an_invalid_base():
    with pytest.raises(PreflightFailed):
        derive_stream_url("http://abc.ngrok-free.app")


# --- preflight --------------------------------------------------------------

def test_preflight_passes_with_a_complete_configuration(live_env):
    budget = safety.CallBudget(max_calls=1, max_call_seconds=210)
    results = preflight.run_preflight("smoke", live_env, budget)

    failures = [r.name for r in results if not r.passed]
    assert failures == [], f"unexpected failures: {failures}"
    assert preflight.all_passed(results)


def test_preflight_does_not_consume_the_call_budget(live_env):
    """A validation pass is not a call."""
    budget = safety.CallBudget(max_calls=1, max_call_seconds=210)

    preflight.run_preflight("smoke", live_env, budget)
    preflight.run_preflight("smoke", live_env, budget)
    preflight.run_preflight("smoke", live_env, budget)

    assert budget.placed == 0
    assert budget.remaining == 1


def test_preflight_does_not_dial(live_env, monkeypatch):
    """Guard: no Twilio REST client may be constructed during validation."""
    import twilio.rest

    def explode(*args, **kwargs):
        raise AssertionError("preflight must not construct a Twilio client")

    monkeypatch.setattr(twilio.rest, "Client", explode)
    results = preflight.run_preflight("smoke", live_env, safety.CallBudget(1, 210))
    assert preflight.all_passed(results)


def test_preflight_fails_when_public_base_url_is_missing(live_env, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    config = Config.load(require_secrets=False)
    results = preflight.run_preflight("smoke", config, safety.CallBudget(1, 210))

    assert not preflight.all_passed(results)
    failed = {r.name for r in results if not r.passed}
    assert "public base url (https)" in failed
    assert "derived media url (wss)" in failed


def test_preflight_fails_on_http_public_base_url(live_env, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://abc.ngrok-free.app")
    config = Config.load(require_secrets=False)
    results = preflight.run_preflight("smoke", config, safety.CallBudget(1, 210))

    assert not preflight.all_passed(results)


@pytest.mark.parametrize(
    "key",
    ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "OPENAI_API_KEY"],
)
def test_preflight_fails_on_each_missing_credential(live_env, monkeypatch, key):
    monkeypatch.setenv(key, "")
    config = Config.load(require_secrets=False)
    results = preflight.run_preflight("smoke", config, safety.CallBudget(1, 210))

    assert not preflight.all_passed(results)


def test_preflight_rejects_a_non_e164_from_number(live_env, monkeypatch):
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "555-1234")
    config = Config.load(require_secrets=False)
    results = preflight.run_preflight("smoke", config, safety.CallBudget(1, 210))

    assert not preflight.all_passed(results)


def test_preflight_refuses_the_assessment_line_as_the_from_number(live_env, monkeypatch):
    """Calling ourselves from the number under test would be a confusing mess."""
    monkeypatch.setenv("TWILIO_FROM_NUMBER", safety.ASSESSMENT_NUMBER)
    config = Config.load(require_secrets=False)
    results = preflight.run_preflight("smoke", config, safety.CallBudget(1, 210))

    assert not preflight.all_passed(results)


def test_preflight_fails_when_the_budget_is_exhausted(live_env):
    budget = safety.CallBudget(max_calls=1, max_call_seconds=210)
    budget.reserve()

    results = preflight.run_preflight("smoke", live_env, budget)
    assert not preflight.all_passed(results)


def test_preflight_fails_on_an_unknown_scenario(live_env):
    results = preflight.run_preflight("no-such-scenario", live_env, safety.CallBudget(1, 210))
    assert not preflight.all_passed(results)


# --- live orchestrator wiring ------------------------------------------------

def test_live_orchestrator_uses_the_real_twilio_placer(live_env):
    from src.live_call import build_live_orchestrator

    orchestrator = build_live_orchestrator(live_env, safety.CallBudget(1, 210))

    assert isinstance(orchestrator.placer, telephony.TwilioCallPlacer)
    assert orchestrator.stream_url == "wss://a1b2c3.ngrok-free.app/media-stream"
    assert orchestrator.twiml_url == "https://a1b2c3.ngrok-free.app/twiml"


def test_live_orchestrator_refuses_to_build_without_a_public_url(live_env, monkeypatch):
    from src.live_call import build_live_orchestrator

    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    config = Config.load(require_secrets=False)

    with pytest.raises(PreflightFailed):
        build_live_orchestrator(config, safety.CallBudget(1, 210))


def test_live_orchestrator_still_authorizes_only_the_assessment_number(live_env):
    from src.live_call import build_live_orchestrator

    orchestrator = build_live_orchestrator(live_env, safety.CallBudget(1, 210))
    auth = orchestrator.authorize()

    assert auth.destination == safety.ASSESSMENT_NUMBER
    assert safety.is_valid_authorization(auth)


async def test_live_placer_rejects_a_forged_authorization(live_env):
    """The real placer must refuse to dial without src.safety's stamp."""
    placer = telephony.TwilioCallPlacer(
        live_env.twilio_account_sid, live_env.twilio_auth_token, live_env.twilio_from_number
    )
    forged = safety.CallAuthorization(destination=safety.ASSESSMENT_NUMBER)

    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(forged, "https://x.test/twiml")


@pytest.mark.parametrize("junk", [None, "+18054398008", 42, {"destination": "+18054398008"}])
async def test_live_placer_rejects_non_authorization_objects(live_env, junk):
    placer = telephony.TwilioCallPlacer(
        live_env.twilio_account_sid, live_env.twilio_auth_token, live_env.twilio_from_number
    )
    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(junk, "https://x.test/twiml")


async def test_live_placer_never_reaches_twilio_without_authorization(live_env, monkeypatch):
    """Prove the guard fires *before* any network client is constructed."""
    import twilio.rest

    monkeypatch.setattr(
        twilio.rest,
        "Client",
        lambda *a, **k: pytest.fail("Twilio client constructed despite bad authorization"),
    )
    placer = telephony.TwilioCallPlacer("AC" + "1" * 32, "token", "+15551234567")

    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(None, "https://x.test/twiml")


# --- destination immutability ------------------------------------------------

def test_destination_cannot_be_supplied_by_configuration(live_env, monkeypatch):
    """No env var may redirect the call, whatever it is named."""
    from dataclasses import fields

    for name in ("DESTINATION", "TO_NUMBER", "CALL_TO", "TWILIO_TO_NUMBER", "TARGET_NUMBER"):
        monkeypatch.setenv(name, "+15558675309")

    config = Config.load()
    field_names = {f.name for f in fields(config)}
    assert not any(
        token in name for name in field_names for token in ("destination", "to_number", "target")
    )

    from src.live_call import build_live_orchestrator

    orchestrator = build_live_orchestrator(config, safety.CallBudget(1, 210))
    assert orchestrator.authorize().destination == safety.ASSESSMENT_NUMBER


def test_orchestrator_authorize_takes_no_arguments():
    """There is no parameter through which a destination could be injected."""
    import inspect

    from src.orchestrator import CallOrchestrator

    signature = inspect.signature(CallOrchestrator.authorize)
    assert list(signature.parameters) == ["self"]


def test_live_modules_hold_no_copy_of_the_number():
    import inspect

    from src import live_call, preflight as pf, realtime_client, server

    for module in (live_call, pf, realtime_client, server):
        assert "8054398008" not in inspect.getsource(module), module.__name__


# --- realtime client ---------------------------------------------------------

def test_realtime_url_and_headers_are_built_from_the_protocol_module():
    """The live client must not duplicate protocol knowledge."""
    url = rt.realtime_url("gpt-realtime-2.1")
    headers = rt.build_connection_headers("sk-test")

    assert url == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1"
    assert headers == {"Authorization": "Bearer sk-test"}
    assert not any(k.lower() == "openai-beta" for k in headers)


async def test_open_realtime_channel_rejects_an_empty_key():
    with pytest.raises(ValueError):
        await open_realtime_channel("", "gpt-realtime-2.1")


async def test_open_realtime_channel_wraps_connection_failure(monkeypatch):
    """A dead endpoint must surface as RealtimeError, before a call is attached."""
    import websockets.asyncio.client

    async def boom(*args, **kwargs):
        raise OSError("name resolution failed")

    monkeypatch.setattr(websockets.asyncio.client, "connect", boom)

    with pytest.raises(RealtimeError, match="connection failed"):
        await open_realtime_channel("sk-test", "gpt-realtime-2.1")


async def test_open_realtime_channel_wraps_a_handshake_timeout(monkeypatch):
    import websockets.asyncio.client

    async def stall(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(websockets.asyncio.client, "connect", stall)

    with pytest.raises(RealtimeError, match="timed out"):
        await open_realtime_channel("sk-test", "gpt-realtime-2.1", connect_timeout=0.1)


async def test_connection_failure_message_never_contains_the_key(monkeypatch):
    import websockets.asyncio.client

    async def boom(*args, **kwargs):
        raise OSError("HTTP 401")

    monkeypatch.setattr(websockets.asyncio.client, "connect", boom)

    with pytest.raises(RealtimeError) as exc:
        await open_realtime_channel("sk-super-secret-value", "gpt-realtime-2.1")
    assert "sk-super-secret-value" not in str(exc.value)


# --- session handshake sequencing -------------------------------------------

async def test_session_update_is_sent_before_anything_else():
    channel = InMemoryChannel("realtime")
    session = rt.RealtimeSession(channel)

    await session.configure("be a patient", "alloy")

    assert channel.outbox[0]["type"] == "session.update"
    assert channel.outbox[0]["session"]["type"] == "realtime"


async def test_await_session_ready_returns_on_session_updated():
    channel = InMemoryChannel("realtime")
    peer = FakeRealtimePeer(channel)
    session = rt.RealtimeSession(channel)

    peer.send_session_updated()
    acknowledgement = await await_session_ready(session, timeout=1.0)

    assert acknowledgement["type"] == "session.updated"
    assert session.session_ready


async def test_await_session_ready_ignores_session_created_first():
    """session.created arrives before our update is applied; acting on it would
    stream audio into a session still using the wrong codec."""
    channel = InMemoryChannel("realtime")
    peer = FakeRealtimePeer(channel)
    session = rt.RealtimeSession(channel)

    channel.feed({"type": "session.created", "session": {}})
    peer.send_session_updated()

    acknowledgement = await await_session_ready(session, timeout=1.0)
    assert acknowledgement["type"] == "session.updated"


async def test_await_session_ready_times_out_if_never_acknowledged():
    channel = InMemoryChannel("realtime")
    session = rt.RealtimeSession(channel)

    with pytest.raises(RealtimeError, match="did not acknowledge"):
        await await_session_ready(session, timeout=0.2)


async def test_await_session_ready_surfaces_an_early_close():
    channel = InMemoryChannel("realtime")
    session = rt.RealtimeSession(channel)
    channel.disconnect()

    with pytest.raises(RealtimeError, match="closed before"):
        await await_session_ready(session, timeout=1.0)


async def test_await_session_ready_propagates_an_api_error():
    channel = InMemoryChannel("realtime")
    peer = FakeRealtimePeer(channel)
    session = rt.RealtimeSession(channel)

    peer.send_error("invalid_api_key", kind="invalid_request_error")
    with pytest.raises(RealtimeError, match="invalid_api_key"):
        await await_session_ready(session, timeout=1.0)


# --- media stream handler cleanup --------------------------------------------

class _FakeWebSocket:
    """Minimal stand-in for the Starlette WebSocket the server hands us."""

    def __init__(self) -> None:
        self.closed = False

    async def receive_text(self) -> str:
        raise RuntimeError("twilio disconnected")

    async def send_text(self, text: str) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


async def _raise_realtime_error(*args, **kwargs):
    raise RealtimeError("simulated: realtime unreachable")


async def test_stream_handler_closes_both_sides_when_realtime_fails(live_env, tmp_path):
    """If OpenAI is unreachable we must still hang up and write artifacts."""
    from src.live_call import LiveStreamHandler

    config = replace(live_env, calls_dir=tmp_path)   # Config is frozen
    handler = LiveStreamHandler(config, SMOKE_TEST, open_channel=_raise_realtime_error)

    websocket = _FakeWebSocket()
    await handler.handle_media_stream(websocket)

    assert websocket.closed
    assert handler.finished.is_set()
    result = handler.last_result
    assert result is not None
    assert result["status"] == "failed"
    assert result["termination_reason"] == "relay-never-started"
    assert (tmp_path / result["call_id"] / "metadata.json").exists()


async def test_stream_handler_creates_its_own_session(live_env, tmp_path):
    """The serving process must not depend on the dialling process handing it a
    session -- that coupling is what broke the first two live calls."""
    from src.live_call import LiveStreamHandler

    config = replace(live_env, calls_dir=tmp_path)   # Config is frozen
    handler = LiveStreamHandler(config, SMOKE_TEST, open_channel=_raise_realtime_error)

    await handler.handle_media_stream(_FakeWebSocket())

    assert handler.last_result is not None
    assert handler.last_result["call_id"].startswith("call-smoke-")
