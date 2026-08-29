"""Mock providers.

These stand in for Twilio and OpenAI so the *real* relay, transcript, and
orchestration code can be exercised end to end without a phone call, an API
key, or a dollar of spend. Only the two network peers are faked; everything
between them is production code.

* :class:`FakeTwilioStreamPeer` emits Twilio-shaped Media Streams frames.
* :class:`FakeRealtimePeer` emits OpenAI-shaped realtime events, including a
  scripted conversation and an optional barge-in.
* :class:`MockCallPlacer` records dial attempts instead of making them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from src import audio, realtime as rt, safety
from src.channels import InMemoryChannel

log = logging.getLogger(__name__)

MOCK_STREAM_SID = "MZ00000000000000000000000000000000"
MOCK_CALL_SID = "CA00000000000000000000000000000000"


# --- Twilio side ------------------------------------------------------------


class FakeTwilioStreamPeer:
    """Generates the frames Twilio would send during a call.

    The frame shapes here are copied from Twilio's Media Streams protocol so a
    mismatch shows up in tests rather than on a live call.
    """

    def __init__(self, channel: InMemoryChannel, *, stream_sid: str = MOCK_STREAM_SID) -> None:
        self.channel = channel
        self.stream_sid = stream_sid
        self._timestamp_ms = 0
        self._chunk = 0

    def send_connected(self) -> None:
        self.channel.feed({"event": "connected", "protocol": "Call", "version": "1.0.0"})

    def send_start(self, *, encoding: str = audio.TWILIO_ENCODING, sample_rate: int = 8000, channels: int = 1) -> None:
        self.channel.feed(
            {
                "event": "start",
                "sequenceNumber": "1",
                "streamSid": self.stream_sid,
                "start": {
                    "streamSid": self.stream_sid,
                    "accountSid": "AC" + "0" * 32,
                    "callSid": MOCK_CALL_SID,
                    "tracks": ["inbound"],
                    "mediaFormat": {
                        "encoding": encoding,
                        "sampleRate": sample_rate,
                        "channels": channels,
                    },
                },
            }
        )

    def send_media(self, raw: bytes | None = None) -> None:
        """One 20 ms frame of callee audio."""
        raw = audio.silence() if raw is None else raw
        self._chunk += 1
        self._timestamp_ms += audio.FRAME_DURATION_MS
        self.channel.feed(
            {
                "event": "media",
                "sequenceNumber": str(self._chunk + 1),
                "streamSid": self.stream_sid,
                "media": {
                    "track": "inbound",
                    "chunk": str(self._chunk),
                    "timestamp": str(self._timestamp_ms),
                    "payload": audio.encode_payload(raw),
                },
            }
        )

    def send_media_frames(self, count: int) -> None:
        for _ in range(count):
            self.send_media()

    def send_malformed_media(self) -> None:
        """A media event whose payload is not decodable base64 audio."""
        self._chunk += 1
        self.channel.feed(
            {
                "event": "media",
                "streamSid": self.stream_sid,
                "media": {"track": "inbound", "chunk": str(self._chunk), "payload": "!!!not-base64!!!"},
            }
        )

    def send_mark_ack(self, name: str) -> None:
        self.channel.feed({"event": "mark", "streamSid": self.stream_sid, "mark": {"name": name}})

    def send_dtmf(self, digit: str) -> None:
        self.channel.feed({"event": "dtmf", "streamSid": self.stream_sid, "dtmf": {"digit": digit}})

    def send_unknown_event(self) -> None:
        self.channel.feed({"event": "somethingNew", "streamSid": self.stream_sid})

    def send_stop(self) -> None:
        self.channel.feed(
            {
                "event": "stop",
                "streamSid": self.stream_sid,
                "stop": {"accountSid": "AC" + "0" * 32, "callSid": MOCK_CALL_SID},
            }
        )

    def hang_up(self) -> None:
        """Simulate the carrier dropping the socket without a stop event."""
        self.channel.disconnect()

    @property
    def timestamp_ms(self) -> int:
        return self._timestamp_ms


# --- OpenAI side ------------------------------------------------------------


@dataclass
class ScriptedTurn:
    """One thing the fake model says, plus what it 'hears' first."""

    agent_says: str | None = None
    patient_says: str = ""
    audio_frames: int = 3


class FakeRealtimePeer:
    """Generates OpenAI Realtime **GA** events for a scripted conversation.

    Event names are pulled from ``src.realtime`` constants rather than written
    as literals, so the mock cannot drift into speaking a protocol the real API
    does not. ``emit_legacy_names=True`` replays the beta spellings instead, to
    prove the defensive aliases still work.
    """

    def __init__(self, channel: InMemoryChannel, *, emit_legacy_names: bool = False) -> None:
        self.channel = channel
        self._item = 0
        self._legacy = emit_legacy_names

    @property
    def audio_delta_event(self) -> str:
        return "response.audio.delta" if self._legacy else rt.AUDIO_DELTA_GA

    @property
    def transcript_delta_event(self) -> str:
        return "response.audio_transcript.delta" if self._legacy else rt.TRANSCRIPT_DELTA_GA

    @property
    def transcript_done_event(self) -> str:
        return "response.audio_transcript.done" if self._legacy else rt.TRANSCRIPT_DONE_GA

    def send_session_updated(self) -> None:
        self.channel.feed(
            {"type": rt.SESSION_UPDATED, "session": {"type": "realtime"}}
        )

    def send_error(self, message: str = "simulated failure", kind: str = "server_error") -> None:
        self.channel.feed({"type": rt.ERROR, "error": {"type": kind, "message": message}})

    def send_agent_transcript(self, text: str) -> None:
        """What the callee (the agent under test) said, per input transcription."""
        self.channel.feed(
            {
                "type": rt.INPUT_TRANSCRIPT_DONE,
                "transcript": text,
            }
        )

    def send_patient_turn(self, text: str, *, audio_frames: int = 3, item_id: str | None = None) -> str:
        """A full patient reply: audio deltas, transcript, then response.done."""
        self._item += 1
        item = item_id or f"item_{self._item:03d}"

        for _ in range(audio_frames):
            self.channel.feed(
                {
                    "type": self.audio_delta_event,
                    "item_id": item,
                    "delta": audio.encode_payload(audio.silence()),
                }
            )
        self.channel.feed({"type": self.transcript_delta_event, "item_id": item, "delta": text})
        self.channel.feed({"type": self.transcript_done_event, "item_id": item, "transcript": text})
        self.channel.feed({"type": rt.RESPONSE_DONE, "item_id": item})
        return item

    def begin_patient_audio(self, *, audio_frames: int = 3, item_id: str = "item_barge") -> str:
        """Start speaking WITHOUT finishing -- sets up a barge-in test."""
        for _ in range(audio_frames):
            self.channel.feed(
                {
                    "type": self.audio_delta_event,
                    "item_id": item_id,
                    "delta": audio.encode_payload(audio.silence()),
                }
            )
        return item_id

    def send_speech_started(self) -> None:
        """The callee began talking -- the barge-in trigger."""
        self.channel.feed({"type": rt.SPEECH_STARTED})

    def send_speech_stopped(self) -> None:
        self.channel.feed({"type": rt.SPEECH_STOPPED})

    def send_empty_audio_delta(self) -> None:
        self.channel.feed({"type": self.audio_delta_event, "item_id": "item_x", "delta": ""})

    def send_response_cancelled(self, item_id: str = "item_barge") -> None:
        """GA emits this when the server cancels its own reply on barge-in."""
        self.channel.feed({"type": rt.RESPONSE_CANCELLED, "item_id": item_id})

    def disconnect(self) -> None:
        self.channel.disconnect()


# --- Dialling ---------------------------------------------------------------


@dataclass
class MockCallPlacer:
    """Records dial attempts instead of placing them. Never touches the network.

    Still routes through ``src.safety.require_authorization``, so tests of the
    authorisation path exercise the same guard the real placer uses.
    """

    calls: list[tuple[str, str]] = field(default_factory=list)
    fail_with: Exception | None = None

    async def place_call(self, authorization: safety.CallAuthorization, twiml_url: str) -> str:
        destination = safety.require_authorization(authorization)
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append((destination, twiml_url))
        log.info("[MOCK] Would dial %s with TwiML at %s", destination, twiml_url)
        return f"CA_mock_{len(self.calls):032d}"[:34]

    @property
    def dialed(self) -> list[str]:
        return [destination for destination, _ in self.calls]


async def drain(delay: float = 0.05) -> None:
    """Let queued coroutines run. Used by tests to await relay progress."""
    await asyncio.sleep(delay)
