"""Regression tests for the drain defect.

Two real calls were answered, streamed thousands of frames, and produced
nothing: the server Twilio reached had ``stream_handler=None`` and silently fell
through to the diagnostic drain. These tests prove the production app now drives
the real relay end to end, through the actual FastAPI WebSocket route.

Only the two network peers are faked. The relay, transcript, orchestrator, and
both protocol handlers are production code.
"""

import json
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from src import audio, safety
from src.channels import InMemoryChannel
from src.config import Config
from src.live_call import LiveStreamHandler, build_production_app
from src.mocks import FakeRealtimePeer
from src.scenarios import SMOKE_TEST
from src.server import MODE_PRODUCTION


@pytest.fixture
def live_config(monkeypatch, tmp_path):
    for key, value in {
        "TWILIO_ACCOUNT_SID": "AC" + "1" * 32,
        "TWILIO_AUTH_TOKEN": "auth-token-material",
        "TWILIO_FROM_NUMBER": "+15551234567",
        "OPENAI_API_KEY": "sk-proj-keymaterial",
        "PUBLIC_BASE_URL": "https://a1b2c3.ngrok-free.app",
    }.items():
        monkeypatch.setenv(key, value)
    return replace(Config.load(), calls_dir=tmp_path)


class FakeOpenAI:
    """In-memory stand-in for the OpenAI realtime socket.

    Hands out a fresh channel per connection, as production does -- reusing one
    across calls would leave a second stream holding an already-closed socket.

    Channels are created eagerly so a test can queue model events before the
    handler has finished connecting; the channels are queues, so ordering holds.
    """

    def __init__(self, prepare: int = 2) -> None:
        self.channels = [InMemoryChannel("realtime") for _ in range(prepare)]
        self.peers = [FakeRealtimePeer(c) for c in self.channels]
        self._opened = 0

    async def open_channel(self, api_key, model, **kwargs):
        if self._opened >= len(self.channels):
            channel = InMemoryChannel("realtime")
            self.channels.append(channel)
            self.peers.append(FakeRealtimePeer(channel))
        index = self._opened
        self._opened += 1
        self.peers[index].send_session_updated()
        return self.channels[index]

    @property
    def channel(self) -> InMemoryChannel:
        return self.channels[max(0, self._opened - 1)]

    @property
    def peer(self) -> FakeRealtimePeer:
        return self.peers[max(0, self._opened - 1)]


@pytest.fixture
def fake_openai():
    return FakeOpenAI()


def wait_for_results(handler, count: int = 1, timeout: float = 5.0):
    """Block until the handler has finished ``count`` call(s).

    TestClient drives the handler on another thread, so the assertions must
    wait for it rather than assume it finished when the socket closed.
    """
    deadline = time.time() + timeout
    while len(handler.results) < count and time.time() < deadline:
        time.sleep(0.01)
    assert len(handler.results) >= count, (
        f"handler produced {len(handler.results)} result(s), expected {count}"
    )
    return handler.results[-1]


def twilio_start() -> str:
    return json.dumps({
        "event": "start",
        "streamSid": "MZtest",
        "start": {
            "streamSid": "MZtest",
            "callSid": "CAtest",
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
        },
    })


def twilio_media(timestamp: int = 20) -> str:
    return json.dumps({
        "event": "media",
        "streamSid": "MZtest",
        "media": {
            "track": "inbound",
            "timestamp": str(timestamp),
            "payload": audio.encode_payload(audio.silence()),
        },
    })


def twilio_stop() -> str:
    return json.dumps({"event": "stop", "streamSid": "MZtest"})


# --- the production app is wired --------------------------------------------

def test_production_app_reports_production_mode(live_config):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    body = TestClient(app).get("/health").json()

    assert body["mode"] == MODE_PRODUCTION
    assert body["relay_wired"] is True


def test_production_app_handler_is_the_live_stream_handler(live_config):
    _, handler = build_production_app(live_config, SMOKE_TEST)
    assert isinstance(handler, LiveStreamHandler)
    assert handler.scenario is SMOKE_TEST


# --- the defect itself -------------------------------------------------------

def test_media_stream_invokes_the_relay_not_the_drain(live_config, fake_openai):
    """THE regression test. Frames must reach the relay, not be counted and binned."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    client = TestClient(app)
    with client.websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        for _ in range(5):
            ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    state = app.state.caller
    assert state.frames_seen == 0, "the drain counter must stay untouched"
    assert result["frames_to_model"] == 5, "inbound audio never reached the relay"


def test_inbound_twilio_audio_reaches_the_openai_transport(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media())
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        wait_for_results(handler)

    appends = [m for m in fake_openai.channel.outbox if m.get("type") == "input_audio_buffer.append"]
    assert len(appends) == 2
    assert audio.decode_payload(appends[0]["audio"]) == audio.silence()


def test_the_session_is_configured_with_scenario_instructions(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_stop())
        wait_for_results(handler)

    updates = [m for m in fake_openai.channel.outbox if m.get("type") == "session.update"]
    assert len(updates) == 1

    session = updates[0]["session"]
    assert session["type"] == "realtime"
    assert session["audio"]["input"]["format"] == {"type": "audio/pcmu"}
    assert session["audio"]["output"]["format"] == {"type": "audio/pcmu"}
    assert SMOKE_TEST.persona.name in session["instructions"]
    assert SMOKE_TEST.goal in session["instructions"]


def test_openai_audio_is_emitted_back_to_twilio(live_config, fake_openai):
    """The other direction: model audio must land on the Twilio socket."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media())
        fake_openai.peer.send_patient_turn("Hi, what time do you close Saturday?", audio_frames=3)
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        # Frames the relay sent back arrive on this socket.
        outbound = []
        try:
            for _ in range(3):
                outbound.append(json.loads(ws.receive_text()))
        except Exception:
            pass
        result = wait_for_results(handler)

    assert result["frames_to_caller"] == 3
    media = [m for m in outbound if m.get("event") == "media"]
    assert media, "no media frames were sent back to Twilio"
    assert media[0]["streamSid"] == "MZtest"


# --- shutdown and artifacts --------------------------------------------------

def test_twilio_stop_shuts_down_cleanly(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    assert result["termination_reason"] == "twilio-stop"
    assert result["status"] == "completed"
    assert app.state.caller.active_streams == 0
    assert fake_openai.channel.closed, "the realtime socket must not be left open"


def test_a_real_call_produces_transcript_artifacts(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        fake_openai.peer.send_agent_transcript("Riverside Family Medicine, how can I help?")
        ws.send_text(twilio_media())
        fake_openai.peer.send_patient_turn("What time do you close on Saturday?")
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    call_dir = live_config.calls_dir / result["call_id"]

    assert (call_dir / "transcript.txt").exists()
    assert (call_dir / "metadata.json").exists()
    assert (call_dir / "events.json").exists()

    transcript = (call_dir / "transcript.txt").read_text(encoding="utf-8")
    assert "AGENT:" in transcript
    assert "PATIENT:" in transcript

    metadata = json.loads((call_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["destination"] == safety.ASSESSMENT_NUMBER
    assert metadata["turn_count"] >= 2
    assert any("termination: twilio-stop" in note for note in metadata["notes"])


def test_two_sequential_streams_each_get_their_own_session(live_config, fake_openai):
    """A serving process stays up across calls; sessions must not bleed."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    client = TestClient(app)
    for index in range(2):
        with client.websocket_connect("/media-stream") as ws:
            ws.send_text(twilio_start())
            ws.send_text(twilio_media())
            ws.send_text(twilio_stop())
            wait_for_results(handler, count=index + 1)

    assert len(handler.results) == 2
    assert handler.results[0]["call_id"] != handler.results[1]["call_id"]


async def test_artifacts_survive_the_task_being_cancelled(live_config, fake_openai):
    """Twilio dropping the socket cancels this task. The transcript must still
    be written: an await placed before the recording in the `finally` block
    would re-raise CancelledError and silently lose every disconnected call."""
    import asyncio

    handler = LiveStreamHandler(
        live_config, SMOKE_TEST, open_channel=fake_openai.open_channel
    )

    class HangingWebSocket:
        def __init__(self):
            self.closed = False

        async def receive_text(self):
            await asyncio.sleep(3600)  # never returns; the task gets cancelled

        async def send_text(self, text):
            pass

        async def close(self):
            self.closed = True

    task = asyncio.create_task(handler.handle_media_stream(HangingWebSocket()))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert handler.results, "cancellation lost the call record"
    result = handler.results[-1]
    call_dir = live_config.calls_dir / result["call_id"]
    assert (call_dir / "transcript.txt").exists()
    assert (call_dir / "metadata.json").exists()


async def test_a_channel_close_that_raises_does_not_lose_the_call(live_config, fake_openai):
    """Teardown failures must never mask the call result."""
    import asyncio

    handler = LiveStreamHandler(
        live_config, SMOKE_TEST, open_channel=fake_openai.open_channel
    )

    class ExplodingWebSocket:
        async def receive_text(self):
            raise RuntimeError("twilio vanished")

        async def send_text(self, text):
            pass

        async def close(self):
            raise OSError("socket already gone")

    await handler.handle_media_stream(ExplodingWebSocket())

    assert handler.results
    call_dir = live_config.calls_dir / handler.results[-1]["call_id"]
    assert (call_dir / "metadata.json").exists()


def test_the_call_is_recorded_before_any_socket_is_awaited():
    """Ordering contract, asserted structurally.

    Inside the cleanup block the recording must precede the awaits. If a future
    edit moves a socket close above `results.append`, a cancelled task -- which
    is what a Twilio disconnect produces -- would skip the recording entirely
    and the call's transcript would be lost.
    """
    import inspect

    source = inspect.getsource(LiveStreamHandler.handle_media_stream)
    cleanup = source.split("finally:", 1)[1]

    # Strip comments -- the block explains the hazard in prose, and the word
    # "await" appearing there is not an await expression.
    code_lines = [
        line for line in cleanup.splitlines() if not line.strip().startswith("#")
    ]

    record_at = next(
        i for i, line in enumerate(code_lines) if "self.results.append(result)" in line
    )
    close_at = next(
        i for i, line in enumerate(code_lines) if "await self._close_quietly" in line
    )

    assert record_at < close_at, (
        "the call must be recorded before any await in the cleanup block"
    )
    assert not any("await " in line for line in code_lines[:record_at]), (
        "no await may precede the recording in the cleanup block"
    )


# --- Twilio call SID capture --------------------------------------------------

def test_metadata_captures_the_call_sid_from_the_twilio_start_event(live_config, fake_openai):
    """The serving process did not place the call, so the `start` event is its
    only source for the SID. Without this, a real call wrote
    "twilio_call_sid": null while the ledger had the real value."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    metadata = json.loads(
        (live_config.calls_dir / result["call_id"] / "metadata.json").read_text(encoding="utf-8")
    )
    assert metadata["twilio_call_sid"] == "CAtest"


def test_call_sid_is_absent_rather_than_wrong_when_twilio_never_sends_start(
    live_config, fake_openai
):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    metadata = json.loads(
        (live_config.calls_dir / result["call_id"] / "metadata.json").read_text(encoding="utf-8")
    )
    assert metadata["twilio_call_sid"] is None


def test_metadata_carries_no_credentials(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    raw = (live_config.calls_dir / result["call_id"] / "metadata.json").read_text(encoding="utf-8")
    assert "sk-proj-keymaterial" not in raw
    assert "auth-token-material" not in raw
    assert live_config.twilio_account_sid not in raw


# --- artifact encoding ---------------------------------------------------------

def test_transcript_is_written_as_utf8_without_a_bom(live_config, fake_openai):
    """Call #3's transcript looked like mojibake in PowerShell 5.1, which
    defaults to ANSI. The file itself was, and must stay, valid UTF-8."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        fake_openai.peer.send_agent_transcript("Para espanol, oprima el dos — café naïve ’")
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    path = live_config.calls_dir / result["call_id"] / "transcript.txt"
    raw = path.read_bytes()

    assert not raw.startswith(b"\xef\xbb\xbf"), "a BOM would break other tools"
    decoded = raw.decode("utf-8")  # strict: raises if the artifact is malformed
    assert "—" in decoded and "é" in decoded and "’" in decoded


# --- recording -----------------------------------------------------------------

def read_wav_info(path):
    import wave

    with wave.open(str(path), "rb") as handle:
        return {
            "channels": handle.getnchannels(),
            "sampwidth": handle.getsampwidth(),
            "framerate": handle.getframerate(),
            "frames": handle.getnframes(),
        }


def test_a_real_call_writes_all_three_audio_files(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media(20))
        fake_openai.peer.send_patient_turn("Hi there", audio_frames=3)
        ws.send_text(twilio_media(40))
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    audio_dir = live_config.calls_dir / result["call_id"] / "audio"
    for name in ("agent.wav", "patient.wav", "combined.wav"):
        assert (audio_dir / name).exists(), f"{name} missing"

    assert read_wav_info(audio_dir / "combined.wav")["channels"] == 2
    assert read_wav_info(audio_dir / "agent.wav")["framerate"] == 8000
    assert read_wav_info(audio_dir / "agent.wav")["sampwidth"] == 2


def test_metadata_points_at_the_files_that_exist(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    call_dir = live_config.calls_dir / result["call_id"]
    metadata = json.loads((call_dir / "metadata.json").read_text(encoding="utf-8"))

    # recording_path is the challenge-facing artifact: the MP3 when the encoder
    # is available, otherwise the WAV master. Either way it must exist.
    from src.audio_export import available_backend

    expected = "audio/combined.mp3" if available_backend() else "audio/combined.wav"
    assert metadata["recording_path"] == expected

    assert metadata["recording_master_path"] == "audio/combined.wav"
    assert metadata["agent_recording_path"] == "audio/agent.wav"
    assert metadata["patient_recording_path"] == "audio/patient.wav"
    for key in (
        "recording_path",
        "recording_master_path",
        "agent_recording_path",
        "patient_recording_path",
    ):
        assert (call_dir / metadata[key]).exists(), f"{key} points at a missing file"


def test_recording_captures_both_directions_separately(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        for tick in range(5):
            ws.send_text(twilio_media(20 * (tick + 1)))
        fake_openai.peer.send_patient_turn("hello", audio_frames=4)
        ws.send_text(twilio_media(200))
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    recording = result["recording"]
    assert recording["written"] is True
    assert recording["agent_ms"] > 0
    assert recording["patient_ms"] > 0


def test_a_call_with_no_audio_still_writes_the_other_artifacts(live_config, fake_openai):
    """Zero-byte audio must not cost us the transcript or metadata."""
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_stop())
        result = wait_for_results(handler)

    call_dir = live_config.calls_dir / result["call_id"]
    assert (call_dir / "metadata.json").exists()
    assert (call_dir / "transcript.txt").exists()

    metadata = json.loads((call_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["recording_path"] is None
    assert result["recording"]["written"] is False


async def test_recordings_survive_an_openai_disconnect(live_config, fake_openai):
    """Driven in-loop rather than through TestClient: closing the realtime
    queue from another thread would not reliably wake the handler's loop, and
    that is a harness artifact, not product behaviour."""
    import asyncio

    from src.live_call import LiveStreamHandler

    handler = LiveStreamHandler(
        live_config, SMOKE_TEST, open_channel=fake_openai.open_channel
    )
    frames = [twilio_start(), twilio_media(20), twilio_media(40)]

    class ScriptedWebSocket:
        def __init__(self):
            self.closed = False
            self._index = 0

        async def receive_text(self):
            if self._index < len(frames):
                self._index += 1
                return frames[self._index - 1]
            await asyncio.sleep(3600)

        async def send_text(self, text):
            pass

        async def close(self):
            self.closed = True

    task = asyncio.create_task(handler.handle_media_stream(ScriptedWebSocket()))
    await asyncio.sleep(0.15)          # let the agent frames land
    fake_openai.channel.disconnect()   # OpenAI goes away, same loop
    await asyncio.wait_for(task, timeout=5)

    result = handler.results[-1]
    audio_dir = live_config.calls_dir / result["call_id"] / "audio"
    assert (audio_dir / "combined.wav").exists()
    assert result["termination_reason"] == "realtime-disconnected"
    assert result["recording"]["agent_ms"] > 0


async def test_recordings_survive_task_cancellation(live_config, fake_openai):
    """Same invariant as the transcript: record before the cleanup awaits."""
    import asyncio

    from src import audio as audio_mod
    from src.live_call import LiveStreamHandler

    handler = LiveStreamHandler(
        live_config, SMOKE_TEST, open_channel=fake_openai.open_channel
    )

    frames = [twilio_start(), twilio_media(20), twilio_media(40)]

    class DrippingWebSocket:
        def __init__(self):
            self.closed = False
            self._index = 0

        async def receive_text(self):
            if self._index < len(frames):
                self._index += 1
                return frames[self._index - 1]
            await asyncio.sleep(3600)  # then hang until cancelled

        async def send_text(self, text):
            pass

        async def close(self):
            self.closed = True

    task = asyncio.create_task(handler.handle_media_stream(DrippingWebSocket()))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert handler.results, "cancellation lost the call record"
    audio_dir = live_config.calls_dir / handler.results[-1]["call_id"] / "audio"
    assert (audio_dir / "agent.wav").exists(), "cancellation lost the recording"
    assert read_wav_info(audio_dir / "agent.wav")["frames"] > 0


def test_no_audio_bytes_or_credentials_leak_into_logs(live_config, fake_openai, caplog):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with caplog.at_level("DEBUG"):
        with TestClient(app).websocket_connect("/media-stream") as ws:
            ws.send_text(twilio_start())
            fake_openai.peer.send_patient_turn("hello", audio_frames=2)
            ws.send_text(twilio_media())
            ws.send_text(twilio_stop())
            wait_for_results(handler)

    text = caplog.text
    assert "sk-proj-keymaterial" not in text
    assert "auth-token-material" not in text
    assert audio.encode_payload(audio.silence()) not in text


def test_observability_reports_recording_fields(live_config, fake_openai, caplog):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with caplog.at_level("INFO"):
        with TestClient(app).websocket_connect("/media-stream") as ws:
            ws.send_text(twilio_start())
            ws.send_text(twilio_media())
            ws.send_text(twilio_stop())
            wait_for_results(handler)

    line = next(l for l in caplog.text.splitlines() if "OBSERVABILITY call_id=" in l)
    for field in ("recording_written=", "agent_audio_ms=", "patient_audio_ms=", "combined_audio_ms="):
        assert field in line, f"missing {field}"
    assert "recording_written=true" in line


# --- compressed export ---------------------------------------------------------

def run_one_call(app, handler, fake_openai):
    with TestClient(app).websocket_connect("/media-stream") as ws:
        ws.send_text(twilio_start())
        ws.send_text(twilio_media(20))
        fake_openai.peer.send_patient_turn("hello", audio_frames=3)
        ws.send_text(twilio_media(40))
        ws.send_text(twilio_stop())
        return wait_for_results(handler)


@pytest.mark.skipif(
    __import__("src.audio_export", fromlist=["x"]).available_backend() is None,
    reason="no MP3 encoder installed",
)
def test_a_call_produces_the_compressed_deliverable(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel
    result = run_one_call(app, handler, fake_openai)

    call_dir = live_config.calls_dir / result["call_id"]
    mp3 = call_dir / "audio" / "combined.mp3"

    assert mp3.exists() and mp3.stat().st_size > 0
    metadata = json.loads((call_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["recording_path"] == "audio/combined.mp3"
    assert metadata["recording_format"] == "mp3"
    assert metadata["recording_export_status"] == "completed"


def test_the_wav_masters_survive_a_failed_export(live_config, fake_openai, monkeypatch):
    """The whole point of deriving last: a broken encoder costs a convenience
    file, never the call, the masters, or the transcript."""
    from src import audio_export

    monkeypatch.setattr(
        audio_export, "_encode_lameenc",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("simulated encoder failure")),
    )
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: None)

    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel
    result = run_one_call(app, handler, fake_openai)

    call_dir = live_config.calls_dir / result["call_id"]

    assert result["status"] == "completed", "the call itself must still succeed"
    for name in ("agent.wav", "patient.wav", "combined.wav"):
        assert (call_dir / "audio" / name).exists(), f"{name} lost to an export failure"
    assert (call_dir / "transcript.txt").exists()
    assert (call_dir / "events.json").exists()
    assert not (call_dir / "audio" / "combined.mp3").exists()
    assert not (call_dir / "audio" / "combined.mp3.tmp").exists()


def test_metadata_falls_back_to_the_wav_when_export_fails(live_config, fake_openai, monkeypatch):
    from src import audio_export

    monkeypatch.setattr(audio_export, "_lameenc_available", lambda: False)
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: None)

    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel
    result = run_one_call(app, handler, fake_openai)

    call_dir = live_config.calls_dir / result["call_id"]
    metadata = json.loads((call_dir / "metadata.json").read_text(encoding="utf-8"))

    # recording_path always points at a file that exists.
    assert metadata["recording_path"] == "audio/combined.wav"
    assert metadata["recording_format"] == "wav"
    assert metadata["recording_export_status"] == "skipped"
    assert (call_dir / metadata["recording_path"]).exists()
    assert any("compressed export skipped" in note for note in metadata["notes"])


def test_no_credentials_appear_in_any_artifact(live_config, fake_openai):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel
    result = run_one_call(app, handler, fake_openai)

    call_dir = live_config.calls_dir / result["call_id"]
    for path in call_dir.rglob("*"):
        if not path.is_file():
            continue
        blob = path.read_bytes()
        assert b"sk-proj-keymaterial" not in blob, path
        assert b"auth-token-material" not in blob, path
        assert live_config.twilio_account_sid.encode() not in blob, path


# --- observability -----------------------------------------------------------

def test_observability_line_reports_the_required_fields(live_config, fake_openai, caplog):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with caplog.at_level("INFO"):
        with TestClient(app).websocket_connect("/media-stream") as ws:
            ws.send_text(twilio_start())
            fake_openai.peer.send_agent_transcript("hello")
            ws.send_text(twilio_media())
            ws.send_text(twilio_stop())
        wait_for_results(handler)

    text = caplog.text
    assert "openai_websocket_connected=true" in text
    observability = [line for line in text.splitlines() if "OBSERVABILITY call_id=" in line]
    assert observability, "no OBSERVABILITY summary line was emitted"

    line = observability[0]
    for field in (
        "stream_started=",
        "realtime_configured=",
        "inbound_frames=",
        "outbound_frames=",
        "transcript_turns=",
        "termination=",
    ):
        assert field in line, f"missing {field} in observability line"


def test_observability_never_logs_audio_or_secrets(live_config, fake_openai, caplog):
    app, handler = build_production_app(live_config, SMOKE_TEST)
    handler._open_channel = fake_openai.open_channel

    with caplog.at_level("DEBUG"):
        with TestClient(app).websocket_connect("/media-stream") as ws:
            ws.send_text(twilio_start())
            fake_openai.peer.send_patient_turn("hello there", audio_frames=2)
            ws.send_text(twilio_media())
            ws.send_text(twilio_stop())
        wait_for_results(handler)

    text = caplog.text
    assert "sk-proj-keymaterial" not in text
    assert "auth-token-material" not in text
    assert audio.encode_payload(audio.silence()) not in text


# --- serving identity -----------------------------------------------------------

def test_the_production_app_declares_its_scenario_on_health(live_config):
    """The dialling process compares this against --scenario before dialling."""
    app, _ = build_production_app(live_config, SMOKE_TEST)
    body = TestClient(app).get("/health").json()

    assert body["scenario_id"] == SMOKE_TEST.id
    assert body["mode"] == MODE_PRODUCTION
    assert body["relay_wired"] is True


def test_two_servers_for_different_scenarios_are_distinguishable(live_config):
    from src.scenarios import SUBMISSION_SCENARIOS

    other = SUBMISSION_SCENARIOS["appointment-new"]
    smoke_app, _ = build_production_app(live_config, SMOKE_TEST)
    other_app, _ = build_production_app(live_config, other)

    smoke_id = TestClient(smoke_app).get("/health").json()["scenario_id"]
    other_id = TestClient(other_app).get("/health").json()["scenario_id"]

    assert smoke_id == "smoke"
    assert other_id == "appointment-new"
    assert smoke_id != other_id


def test_readiness_against_a_live_production_app_matches_only_its_own_scenario(live_config):
    """End to end through the real app: the gate accepts the matching scenario
    and refuses a different one."""
    from src.readiness import FAIL, OK, check_local_health

    app, _ = build_production_app(live_config, SMOKE_TEST)
    client = TestClient(app)

    def fetch(url, timeout=None):
        return client.get("/health").json()

    stream_url = live_config.websocket_url
    assert check_local_health("0.0.0.0", 8080, stream_url, "smoke", fetch=fetch).severity == OK

    mismatch = check_local_health("0.0.0.0", 8080, stream_url, "appointment-new", fetch=fetch)
    assert mismatch.severity == FAIL
    assert "serving scenario is smoke" in mismatch.detail
