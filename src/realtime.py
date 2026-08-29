"""Realtime AI transport: the OpenAI side of the relay.

Targets the **GA** Realtime interface (verified against OpenAI's current docs,
August 2026). The GA shape differs substantially from the beta one that most
tutorials still show:

============================  ==========================================
beta                          GA
============================  ==========================================
(no session.type)             ``session.type: "realtime"``
``input_audio_format``        ``session.audio.input.format``
``"g711_ulaw"`` (string)      ``{"type": "audio/pcmu"}`` (object)
``modalities``                ``output_modalities``
``input_audio_transcription`` ``session.audio.input.transcription``
``turn_detection`` at root    ``session.audio.input.turn_detection``
``voice`` at root             ``session.audio.output.voice``
``temperature``               (removed)
``response.audio.delta``      ``response.output_audio.delta``
``OpenAI-Beta: realtime=v1``  (must NOT be sent)
============================  ==========================================

This module owns that protocol and nothing else; the relay joins it to Twilio.
"""

from __future__ import annotations

import logging
from typing import Any

from src import audio
from src.channels import DuplexChannel
from src.errors import RealtimeError

log = logging.getLogger(__name__)

# --- Connection -------------------------------------------------------------

REALTIME_HOST = "wss://api.openai.com/v1/realtime"

#: Current GA model for low-latency voice agents. Overridable via
#: ``OPENAI_REALTIME_MODEL`` so a newer snapshot needs no code change.
DEFAULT_MODEL = "gpt-realtime-2.1"

#: Header the beta interface required. GA rejects the beta contract, so sending
#: this is a bug -- guarded by a test rather than left to memory.
OBSOLETE_BETA_HEADER = "OpenAI-Beta"


def realtime_url(model: str = DEFAULT_MODEL) -> str:
    """The GA WebSocket URL. The model is selected by query parameter."""
    return f"{REALTIME_HOST}?model={model}"


def build_connection_headers(api_key: str, *, safety_identifier: str | None = None) -> dict[str, str]:
    """Headers for the GA WebSocket handshake.

    Deliberately minimal: Authorization only. The GA interface does not use
    ``OpenAI-Beta: realtime=v1``, and sending it is how a beta-era tutorial
    silently breaks a GA session.
    """
    if not api_key:
        raise ValueError("an OpenAI API key is required to open a realtime session")

    headers = {"Authorization": f"Bearer {api_key}"}
    if safety_identifier:
        headers["OpenAI-Safety-Identifier"] = safety_identifier
    return headers


# --- Client events (us -> model) -------------------------------------------

SESSION_UPDATE = "session.update"
AUDIO_APPEND = "input_audio_buffer.append"
RESPONSE_CREATE = "response.create"
ITEM_TRUNCATE = "conversation.item.truncate"

# --- Server events (model -> us) -------------------------------------------

SESSION_UPDATED = "session.updated"
SPEECH_STARTED = "input_audio_buffer.speech_started"
SPEECH_STOPPED = "input_audio_buffer.speech_stopped"
RESPONSE_DONE = "response.done"
RESPONSE_CANCELLED = "response.cancelled"
INPUT_TRANSCRIPT_DONE = "conversation.item.input_audio_transcription.completed"
ERROR = "error"

#: GA canonical names first. The beta aliases are accepted defensively -- a
#: single extra string per set, which is cheaper than a mute caller if we hit an
#: endpoint still emitting the old names.
AUDIO_DELTA_GA = "response.output_audio.delta"
AUDIO_DELTA_EVENTS = frozenset({AUDIO_DELTA_GA, "response.audio.delta"})

AUDIO_DONE_GA = "response.output_audio.done"
AUDIO_DONE_EVENTS = frozenset({AUDIO_DONE_GA, "response.audio.done"})

TRANSCRIPT_DELTA_GA = "response.output_audio_transcript.delta"
OUTPUT_TRANSCRIPT_DELTA = frozenset({TRANSCRIPT_DELTA_GA, "response.audio_transcript.delta"})

TRANSCRIPT_DONE_GA = "response.output_audio_transcript.done"
OUTPUT_TRANSCRIPT_DONE = frozenset({TRANSCRIPT_DONE_GA, "response.audio_transcript.done"})

#: Transcription model for the *callee* audio we forward. ``whisper-1`` was the
#: beta default; GA offers the newer transcribe models.
DEFAULT_TRANSCRIPTION_MODEL = "gpt-4o-transcribe"


def build_session_config(
    instructions: str,
    voice: str = "alloy",
    *,
    silence_duration_ms: int = 520,
    vad_threshold: float = 0.55,
    prefix_padding_ms: int = 300,
    transcription_model: str = DEFAULT_TRANSCRIPTION_MODEL,
) -> dict[str, Any]:
    """The GA ``session.update`` payload configuring our simulated patient.

    The three VAD numbers are the turn-taking tuning knobs and the ones most
    worth adjusting between live calls:

    * ``silence_duration_ms`` -- how long the far end must pause before we treat
      its turn as finished. Too low and we interrupt constantly; too high and we
      leave dead air. 520 ms is a deliberate starting point for a phone line,
      where the callee is itself a voice agent with its own latency.
    * ``vad_threshold`` -- how loud counts as speech. Raised slightly above the
      default because PSTN lines carry constant low-level noise.
    * ``prefix_padding_ms`` -- audio retained before speech onset, so we do not
      clip the callee's first syllable.
    """
    return {
        "type": SESSION_UPDATE,
        "session": {
            "type": "realtime",
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    # Identical codec on both legs -> the relay never transcodes.
                    "format": audio.openai_audio_format(),
                    # Transcribes the *callee* (the agent under test).
                    "transcription": {"model": transcription_model},
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": vad_threshold,
                        "prefix_padding_ms": prefix_padding_ms,
                        "silence_duration_ms": silence_duration_ms,
                        "create_response": True,
                        # Let the server cancel its own response on barge-in; we
                        # still clear Twilio's buffer and truncate locally,
                        # because Twilio holds audio the server cannot see.
                        "interrupt_response": True,
                    },
                },
                "output": {
                    "format": audio.openai_audio_format(),
                    "voice": voice,
                },
            },
        },
    }


class RealtimeSession:
    """Speaks the GA OpenAI Realtime protocol over a :class:`DuplexChannel`."""

    def __init__(self, channel: DuplexChannel, *, name: str = "realtime") -> None:
        self._channel = channel
        self._name = name
        self.session_ready = False

    async def configure(self, instructions: str, voice: str, **vad: Any) -> None:
        config = build_session_config(instructions, voice, **vad)
        await self._channel.send_json(config)
        turn_detection = config["session"]["audio"]["input"]["turn_detection"]
        log.info(
            "Realtime session configured: voice=%s, codec=%s, silence=%dms",
            voice,
            audio.OPENAI_AUDIO_FORMAT_TYPE,
            turn_detection["silence_duration_ms"],
        )

    async def send_audio(self, payload_b64: str) -> None:
        """Append one frame of callee audio. Passed through unchanged."""
        await self._channel.send_json({"type": AUDIO_APPEND, "audio": payload_b64})

    async def request_response(self, nudge: str | None = None) -> None:
        """Ask the model to speak now.

        Used to make the patient open the call rather than waiting in silence.
        """
        payload: dict[str, Any] = {"type": RESPONSE_CREATE}
        if nudge:
            payload["response"] = {"instructions": nudge}
        await self._channel.send_json(payload)

    async def truncate(self, item_id: str, audio_end_ms: int) -> None:
        """Tell the model how much of its reply was actually heard.

        GA fields are unchanged from beta: ``item_id``, ``content_index``,
        ``audio_end_ms``. ``item_id`` must be the *assistant* message item --
        only assistant items can be truncated.

        Without this the model believes it finished speaking, and its memory of
        the conversation diverges from what the callee heard -- the usual cause
        of an AI referring back to something it never actually said aloud.
        """
        await self._channel.send_json(
            {
                "type": ITEM_TRUNCATE,
                "item_id": item_id,
                "content_index": 0,
                "audio_end_ms": max(0, int(audio_end_ms)),
            }
        )
        log.debug("Truncated item %s at %d ms", item_id, audio_end_ms)

    async def receive(self) -> dict[str, Any]:
        message = await self._channel.receive_json()
        if message.get("type") == ERROR:
            detail = message.get("error", {})
            raise RealtimeError(
                f"realtime API error: {detail.get('type')} - {detail.get('message')}"
            )
        if message.get("type") == SESSION_UPDATED:
            self.session_ready = True
        return message

    async def close(self) -> None:
        await self._channel.close()


# --- Event classification helpers -------------------------------------------


def is_audio_delta(event_type: str) -> bool:
    return event_type in AUDIO_DELTA_EVENTS


def is_output_transcript_delta(event_type: str) -> bool:
    return event_type in OUTPUT_TRANSCRIPT_DELTA


def is_output_transcript_done(event_type: str) -> bool:
    return event_type in OUTPUT_TRANSCRIPT_DONE


def is_response_finished(event_type: str) -> bool:
    """Either a clean finish or a server-side cancellation from barge-in."""
    return event_type in (RESPONSE_DONE, RESPONSE_CANCELLED)


def extract_audio(message: dict[str, Any]) -> str | None:
    """Pull the base64 audio out of a delta event, whichever spelling it used."""
    delta = message.get("delta")
    return delta if isinstance(delta, str) and delta else None
