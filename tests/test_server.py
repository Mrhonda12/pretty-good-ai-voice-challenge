"""FastAPI endpoints: TwiML delivery and the media-stream WebSocket."""

import json

from fastapi.testclient import TestClient

from src import audio
from src.server import AppState, create_app


def build_client() -> tuple[TestClient, AppState]:
    state = AppState(stream_url="wss://tunnel.test/media-stream")
    return TestClient(create_app(state)), state


# --- health -----------------------------------------------------------------

def test_health_reports_readiness():
    client, _ = build_client()
    body = client.get("/health").json()

    assert body["status"] == "ok"
    assert body["active_streams"] == 0
    assert body["stream_url"] == "wss://tunnel.test/media-stream"


# --- TwiML ------------------------------------------------------------------

def test_twiml_endpoint_returns_xml_connecting_the_stream():
    client, _ = build_client()
    response = client.post("/twiml")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/xml")
    assert "<Connect>" in response.text
    assert 'url="wss://tunnel.test/media-stream"' in response.text


def test_twiml_accepts_get_as_well_as_post():
    """Twilio POSTs by default, but a misconfigured number GETs. A 405 here
    would show up as a silent failed call, so we accept both."""
    client, _ = build_client()
    assert client.get("/twiml").status_code == 200
    assert client.post("/twiml").status_code == 200


def test_twiml_requests_are_counted():
    client, state = build_client()
    client.post("/twiml")
    client.post("/twiml")
    assert state.twiml_requests == 2


# --- media stream -----------------------------------------------------------

def build_drain_client() -> tuple[TestClient, AppState]:
    """Diagnostic drain must now be requested explicitly."""
    state = AppState(stream_url="wss://tunnel.test/media-stream", diagnostic_drain=True)
    return TestClient(create_app(state)), state


# --- operating modes --------------------------------------------------------

def test_mode_is_unconfigured_without_a_handler():
    _, state = build_client()
    assert state.mode == "unconfigured"


def test_mode_is_production_when_a_handler_is_wired():
    async def handler(websocket):
        await websocket.close()

    state = AppState(stream_handler=handler)
    assert state.mode == "production"


def test_mode_is_diagnostic_only_when_explicitly_requested():
    _, state = build_drain_client()
    assert state.mode == "diagnostic-drain"


def test_diagnostic_drain_is_not_reachable_by_omission():
    """The regression that cost two live calls: an unwired server silently
    drained real audio. It must now refuse instead."""
    client, state = build_client()  # no handler, no diagnostic flag

    with client.websocket_connect("/media-stream") as ws:
        ws.send_text(json.dumps({
            "event": "media",
            "streamSid": "MZ1",
            "media": {"payload": audio.encode_payload(audio.silence())},
        }))

    assert state.frames_seen == 0, "unwired server must not drain frames"
    assert state.events_seen == []
    assert state.active_streams == 0


def test_health_reports_the_mode_so_a_dialler_can_refuse():
    client, _ = build_client()
    body = client.get("/health").json()

    assert body["mode"] == "unconfigured"
    assert body["relay_wired"] is False


def test_health_reports_the_scenario_it_is_serving():
    """Without this a dialling process cannot tell one production server from
    another, which is how a stale process ran the wrong scenario on a real call."""
    async def handler(websocket):
        await websocket.close()

    client = TestClient(create_app(AppState(stream_handler=handler, scenario_id="appointment-new")))
    body = client.get("/health").json()

    assert body["scenario_id"] == "appointment-new"


def test_health_reports_a_build_identifier():
    client, _ = build_client()
    build = client.get("/health").json()["build_id"]

    assert isinstance(build, str) and build
    assert " " not in build


def test_build_identifier_is_read_without_a_subprocess():
    """It comes out of .git directly -- no shell, no PATH, no injection.

    Checked against the module namespace and the AST, not the source text: the
    docstring legitimately says "no subprocess" while explaining the choice.
    """
    import ast
    import inspect

    import src.server as server

    assert not hasattr(server, "subprocess"), "server imported subprocess"
    assert not hasattr(server, "os"), "server imported os"

    tree = ast.parse(inspect.getsource(server))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "subprocess" not in imported


def test_build_identifier_degrades_to_unknown_outside_a_checkout(monkeypatch, tmp_path):
    import src.server as server

    monkeypatch.setattr(server, "__file__", str(tmp_path / "src" / "server.py"))
    assert server.build_identifier() == "unknown"


def test_an_unconfigured_server_reports_no_scenario():
    _, state = build_client()
    assert state.scenario_id is None


def test_health_reports_production_when_wired():
    async def handler(websocket):
        await websocket.close()

    client = TestClient(create_app(AppState(stream_handler=handler)))
    body = client.get("/health").json()

    assert body["mode"] == "production"
    assert body["relay_wired"] is True


# --- explicit diagnostic drain ----------------------------------------------

def test_explicit_drain_accepts_a_connection_and_counts_frames():
    client, state = build_drain_client()

    with client.websocket_connect("/media-stream") as ws:
        ws.send_text(json.dumps({"event": "connected", "protocol": "Call"}))
        ws.send_text(
            json.dumps(
                {
                    "event": "media",
                    "streamSid": "MZ1",
                    "media": {"payload": audio.encode_payload(audio.silence())},
                }
            )
        )
        ws.send_text(json.dumps({"event": "stop", "streamSid": "MZ1"}))

    assert state.frames_seen == 1
    assert "connected" in state.events_seen
    assert "stop" in state.events_seen


def test_media_stream_survives_a_malformed_frame():
    client, state = build_drain_client()

    with client.websocket_connect("/media-stream") as ws:
        ws.send_text("this is not json")

    # The handler returned instead of raising; the stream count unwound.
    assert state.active_streams == 0


def test_media_stream_unwinds_the_active_count_on_disconnect():
    client, state = build_drain_client()

    with client.websocket_connect("/media-stream") as ws:
        ws.send_text(json.dumps({"event": "connected"}))
    assert state.active_streams == 0


def test_server_exposes_no_module_level_app():
    """`uvicorn src.server:app` served an unwired app and drained two live
    calls. The production entrypoint is src.asgi:app."""
    import src.server

    assert not hasattr(src.server, "app")


def test_custom_stream_handler_is_invoked():
    """Phase 2B swaps in the real relay here; this proves the seam works."""
    seen = []

    async def handler(websocket):
        seen.append("called")
        await websocket.close()

    state = AppState(stream_handler=handler)
    client = TestClient(create_app(state))

    with client.websocket_connect("/media-stream"):
        pass

    assert seen == ["called"]


def test_twiml_has_no_pause_before_connect_by_default():
    """A <Pause> before <Connect> runs before the stream exists, so the callee's
    opening words are lost. Default must be no pause."""
    client, _ = build_client()
    xml = client.post("/twiml").text

    assert "<Pause" not in xml
    assert xml.index("<Connect>") < xml.index("<Stream")


def test_twiml_does_not_set_track_on_a_bidirectional_stream():
    """Twilio only delivers inbound_track for <Connect><Stream>; setting track
    is meaningless and risks a rejected TwiML document."""
    client, _ = build_client()
    assert "track=" not in client.post("/twiml").text


# --- the real relay, reached through the HTTP/WebSocket surface --------------

def test_media_stream_endpoint_drives_the_real_media_relay():
    """End-to-end through FastAPI: Twilio frames arriving on /media-stream are
    handled by MediaRelay and forwarded to a (mock) realtime peer.

    This is the wiring that Phase 2B adds; everything but the two network peers
    is production code.
    """
    import asyncio

    from src.channels import InMemoryChannel, WebSocketChannel
    from src.mocks import FakeRealtimePeer
    from src.realtime import RealtimeSession
    from src.relay import MediaRelay
    from src.telephony import TwilioStream
    from src.transcript import TranscriptRecorder

    realtime_channel = InMemoryChannel("realtime")
    model = FakeRealtimePeer(realtime_channel)
    captured = {}

    async def handler(websocket):
        twilio_channel = WebSocketChannel(websocket, name="twilio")
        relay = MediaRelay(
            TwilioStream(twilio_channel),
            RealtimeSession(realtime_channel),
            TranscriptRecorder(),
            max_seconds=5,
            idle_timeout=2.0,
        )
        captured["relay"] = relay
        model.send_agent_transcript("Riverside Family Medicine, how can I help?")
        await relay.run()

    client = TestClient(create_app(AppState(stream_handler=handler)))

    with client.websocket_connect("/media-stream") as ws:
        ws.send_text(json.dumps({
            "event": "start",
            "streamSid": "MZ1",
            "start": {
                "streamSid": "MZ1",
                "callSid": "CA1",
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
            },
        }))
        payload = audio.encode_payload(audio.silence())
        for _ in range(3):
            ws.send_text(json.dumps({
                "event": "media",
                "streamSid": "MZ1",
                "media": {"track": "inbound", "timestamp": "20", "payload": payload},
            }))
        ws.send_text(json.dumps({"event": "stop", "streamSid": "MZ1"}))

    relay = captured["relay"]
    assert relay.frames_to_model == 3
    appends = [m for m in realtime_channel.outbox if m.get("type") == "input_audio_buffer.append"]
    assert len(appends) == 3
    assert any(t.speaker == "agent" for t in relay.transcript.turns)
