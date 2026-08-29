"""Telephony transport: the Twilio side of the relay.

Three concerns live here and nowhere else:

* generating the TwiML that connects a call's audio to our WebSocket,
* speaking Twilio's Media Streams JSON protocol,
* placing the outbound call (behind a mockable protocol).

This module never decides *whether* a call is permitted -- it demands a
:class:`~src.safety.CallAuthorization` and lets ``src.safety`` be the judge.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol
from xml.sax.saxutils import escape

from src import audio, safety
from src.channels import DuplexChannel
from src.errors import ProtocolError

log = logging.getLogger(__name__)

# --- Twilio -> us -----------------------------------------------------------
EVENT_CONNECTED = "connected"
EVENT_START = "start"
EVENT_MEDIA = "media"
EVENT_STOP = "stop"
EVENT_MARK = "mark"
EVENT_DTMF = "dtmf"

# --- us -> Twilio -----------------------------------------------------------
OUT_MEDIA = "media"
OUT_MARK = "mark"
OUT_CLEAR = "clear"

KNOWN_INBOUND_EVENTS = frozenset(
    {EVENT_CONNECTED, EVENT_START, EVENT_MEDIA, EVENT_STOP, EVENT_MARK, EVENT_DTMF}
)


def build_stream_twiml(websocket_url: str, greeting_pause_seconds: int = 0) -> str:
    """TwiML that hands the call's audio to our WebSocket.

    ``<Connect><Stream>`` is bidirectional: Twilio streams the far end's audio to
    us and plays back whatever we send. (``<Start><Stream>`` is one-way and would
    give us a mute caller -- a classic first-call failure.)

    ``track`` is deliberately not set: for bidirectional streams Twilio only ever
    delivers the inbound track, so the attribute is meaningless here.

    ``greeting_pause_seconds`` defaults to 0 on purpose. A ``<Pause>`` before
    ``<Connect>`` holds the line *before the stream exists*, so the callee's
    opening words are never delivered to us -- we would lose the start of
    "thank you for calling ...", both from the transcript and from the model's
    context. Not talking over the greeting is handled by the opening nudge and
    by server VAD instead. The parameter remains only for deliberate tuning.
    """
    if not websocket_url.startswith(("ws://", "wss://")):
        raise ValueError(f"stream URL must be ws:// or wss://, got {websocket_url!r}")

    pause = (
        f'<Pause length="{int(greeting_pause_seconds)}"/>'
        if greeting_pause_seconds > 0
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f"{pause}"
        "<Connect>"
        f'<Stream url="{escape(websocket_url, {chr(34): "&quot;"})}"/>'
        "</Connect>"
        "</Response>"
    )


class TwilioStream:
    """Speaks Twilio's Media Streams protocol over a :class:`DuplexChannel`."""

    def __init__(self, channel: DuplexChannel) -> None:
        self._channel = channel
        self.stream_sid: str | None = None
        self.call_sid: str | None = None
        self.media_format: audio.AudioFormat | None = None
        #: Twilio's own clock for received audio, in ms. Drives barge-in maths.
        self.latest_timestamp_ms: int = 0

    # --- inbound ---

    async def receive(self) -> dict[str, Any]:
        return await self._channel.receive_json()

    def handle_start(self, message: dict[str, Any]) -> None:
        """Record stream identifiers and validate the negotiated codec."""
        start = message.get("start")
        if not isinstance(start, dict):
            raise ProtocolError(f"start event missing 'start' block: {message!r}")

        self.stream_sid = message.get("streamSid") or start.get("streamSid")
        self.call_sid = start.get("callSid")
        if not self.stream_sid:
            raise ProtocolError("start event carried no streamSid")

        self.media_format = audio.validate_stream_format(start.get("mediaFormat"))
        log.info(
            "Twilio stream started: streamSid=%s callSid=%s format=%s",
            self.stream_sid,
            self.call_sid,
            self.media_format.describe(),
        )

    def handle_media(self, message: dict[str, Any]) -> bytes:
        """Validate an inbound media frame and return its raw mu-law bytes."""
        media = message.get("media")
        if not isinstance(media, dict):
            raise ProtocolError(f"media event missing 'media' block: {message!r}")

        timestamp = media.get("timestamp")
        if timestamp is not None:
            try:
                self.latest_timestamp_ms = int(timestamp)
            except (TypeError, ValueError):
                log.debug("Ignoring unparseable media timestamp %r", timestamp)

        return audio.decode_payload(media.get("payload"))

    # --- outbound ---

    async def send_audio(self, payload_b64: str) -> None:
        """Forward model audio to the call. Payload is passed through unchanged."""
        if not self.stream_sid:
            raise ProtocolError("cannot send audio before the start event")
        await self._channel.send_json(
            {
                "event": OUT_MEDIA,
                "streamSid": self.stream_sid,
                "media": {"payload": payload_b64},
            }
        )

    async def send_mark(self, name: str) -> None:
        """Ask Twilio to tell us when playback reaches this point.

        Marks are how we learn what the callee has actually *heard*, as opposed
        to what we have merely queued. Essential for correct barge-in.
        """
        if not self.stream_sid:
            raise ProtocolError("cannot send mark before the start event")
        await self._channel.send_json(
            {"event": OUT_MARK, "streamSid": self.stream_sid, "mark": {"name": name}}
        )

    async def clear_playback(self) -> None:
        """Discard audio Twilio has buffered but not yet played (barge-in)."""
        if not self.stream_sid:
            return
        log.debug("Clearing Twilio playback buffer for %s", self.stream_sid)
        await self._channel.send_json({"event": OUT_CLEAR, "streamSid": self.stream_sid})

    async def close(self) -> None:
        await self._channel.close()


# --- Placing the call -------------------------------------------------------


class CallPlacer(Protocol):
    """Anything that can originate an outbound call."""

    async def place_call(
        self, authorization: safety.CallAuthorization, twiml_url: str
    ) -> str:
        """Return a provider-side call identifier."""
        ...


class TwilioCallPlacer:
    """Real outbound dialling via Twilio's REST API.

    Reached only through ``run.py --live-call --confirm-live-call``.
    ``src.mocks.MockCallPlacer`` stands in for it everywhere else.

    ``place_call`` demands a :class:`~src.safety.CallAuthorization` and validates
    it *before* constructing a Twilio client, so a bad authorisation cannot even
    open a connection, let alone dial. The destination comes from the
    authorisation, never from a parameter, config value, or request.
    """

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        *,
        max_call_seconds: int = 210,
        record: bool = True,
    ) -> None:
        if not account_sid or not auth_token:
            raise ValueError("Twilio credentials are required to place calls")
        self._account_sid = account_sid
        self._auth_token = auth_token
        self._from_number = from_number
        self._max_call_seconds = max_call_seconds
        self._record = record

    async def place_call(
        self, authorization: safety.CallAuthorization, twiml_url: str
    ) -> str:
        # Single authorisation point: this raises unless src.safety issued the token.
        destination = safety.require_authorization(authorization)

        from twilio.rest import Client  # imported lazily so tests need no SDK config

        client = Client(self._account_sid, self._auth_token)
        call = client.calls.create(
            to=destination,
            from_=self._from_number,
            url=twiml_url,
            method="POST",
            time_limit=self._max_call_seconds,
            record=self._record,
            recording_channels="dual",
        )
        log.info("Placed Twilio call %s to %s", call.sid, destination)
        return call.sid
