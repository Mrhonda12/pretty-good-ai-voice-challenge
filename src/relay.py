"""The relay: bridges Twilio Media Streams and the OpenAI Realtime session.

Data flow, per call::

    callee audio -> Twilio -> [twilio_pump] -> realtime input_audio_buffer
    model audio  -> realtime -> [realtime_pump] -> Twilio media frames

Two coroutines run concurrently. Neither transcodes: both legs are 8 kHz mu-law,
so base64 payloads are forwarded verbatim (see ``src.audio``).

The interesting logic is barge-in. See :meth:`MediaRelay._handle_speech_started`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from src import audio
from src import realtime as rt
from src import telephony as tel
from src.errors import AudioFormatError, CallTimeout, ChannelClosed, ProtocolError, RealtimeError
from src.realtime import RealtimeSession
from src.telephony import TwilioStream
from src.transcript import TranscriptRecorder

log = logging.getLogger(__name__)


class MediaRelay:
    """Pumps audio in both directions for the lifetime of one call."""

    def __init__(
        self,
        twilio: TwilioStream,
        realtime: RealtimeSession,
        transcript: TranscriptRecorder,
        *,
        max_seconds: int = 180,
        idle_timeout: float = 30.0,
        recorder: Any = None,
    ) -> None:
        self.twilio = twilio
        # Observational only. Every recorder call is error-contained inside
        # the recorder itself, so audio capture cannot disturb the call.
        self.recorder = recorder
        self.realtime = realtime
        self.transcript = transcript
        self.max_seconds = max_seconds
        self.idle_timeout = idle_timeout

        # --- barge-in bookkeeping ---
        # Twilio timestamp at which the model's current reply began playing.
        self._response_start_ms: int | None = None
        # Realtime item id of the reply currently being played.
        self._active_item_id: str | None = None
        # Marks sent but not yet acknowledged == audio still queued at Twilio.
        self._pending_marks: list[str] = []
        self._mark_counter = 0

        self.stopped = asyncio.Event()
        #: Why the relay stopped. Reported in metadata so a live call that
        #: ends oddly can be diagnosed without re-reading the whole log.
        self.termination_reason: str = "not-started"
        self.interruptions = 0
        self.frames_to_model = 0
        self.frames_to_caller = 0
        self.errors: list[str] = []

    # --- lifecycle ----------------------------------------------------------

    async def run(self) -> None:
        """Run both pumps until the call ends, errors, or times out."""
        self.termination_reason = "running"
        # Each direction is independent: inbound media can keep arriving even
        # if the model leg stops. The first pump to finish ends both, and the
        # outer finally joins them so no background relay survives the call.
        tasks = [
            asyncio.create_task(self._twilio_pump(), name="twilio-pump"),
            asyncio.create_task(self._realtime_pump(), name="realtime-pump"),
        ]
        try:
            async with asyncio.timeout(self.max_seconds):
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exc = task.exception()
                    if exc and not isinstance(exc, ChannelClosed):
                        raise exc
        except TimeoutError as exc:
            # Expected outcome for a call that runs to its ceiling, not a crash.
            self.errors.append(f"call exceeded {self.max_seconds}s ceiling")
            self._finish("duration-ceiling")
            log.warning("Call hit its %ds duration ceiling; hanging up.", self.max_seconds)
            raise CallTimeout(f"call exceeded {self.max_seconds}s") from exc
        finally:
            self.stopped.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- Twilio -> model ----------------------------------------------------

    async def _twilio_pump(self) -> None:
        while not self.stopped.is_set():
            try:
                message = await asyncio.wait_for(self.twilio.receive(), timeout=self.idle_timeout)
            except asyncio.TimeoutError as exc:
                self.errors.append(f"no Twilio audio for {self.idle_timeout}s")
                self._finish("idle-timeout")
                raise CallTimeout(f"no audio from Twilio for {self.idle_timeout}s") from exc
            except ChannelClosed:
                log.info("Twilio disconnected; ending relay.")
                self._finish("twilio-disconnected")
                return

            event = message.get("event")
            if event not in tel.KNOWN_INBOUND_EVENTS:
                # Unknown but well-formed: log and continue rather than drop the call.
                log.debug("Ignoring unknown Twilio event %r", event)
                self.transcript.record_event("twilio", f"unknown:{event}")
                continue

            try:
                await self._dispatch_twilio(event, message)
            except ProtocolError as exc:
                # One bad frame must not kill an otherwise healthy call.
                self.errors.append(str(exc))
                log.warning("Discarding malformed Twilio frame: %s", exc)
            except AudioFormatError as exc:
                self.errors.append(str(exc))
                log.warning("Discarding unusable audio payload: %s", exc)

            if event == tel.EVENT_STOP:
                self._finish("twilio-stop")
                return

    async def _dispatch_twilio(self, event: str, message: dict[str, Any]) -> None:
        if event == tel.EVENT_START:
            self.twilio.handle_start(message)
            self.transcript.record_event("twilio", "start", self.twilio.stream_sid)

        elif event == tel.EVENT_MEDIA:
            raw = self.twilio.handle_media(message)
            self.frames_to_model += 1
            if self.recorder is not None:
                self.recorder.add_agent_frame(raw, self.twilio.latest_timestamp_ms)
            # Verbatim passthrough: re-encode the validated bytes, no conversion.
            await self.realtime.send_audio(audio.encode_payload(raw))

        elif event == tel.EVENT_MARK:
            if self._pending_marks:
                self._pending_marks.pop(0)

        elif event == tel.EVENT_STOP:
            log.info("Twilio sent stop; call is over.")
            self.transcript.record_event("twilio", "stop")

        elif event == tel.EVENT_DTMF:
            digit = (message.get("dtmf") or {}).get("digit")
            self.transcript.record_event("twilio", "dtmf", digit)

    # --- model -> Twilio ----------------------------------------------------

    async def _realtime_pump(self) -> None:
        while not self.stopped.is_set():
            try:
                message = await self.realtime.receive()
            except ChannelClosed:
                log.info("Realtime session disconnected; ending relay.")
                self._finish("realtime-disconnected")
                return
            except RealtimeError as exc:
                # A model-side error is fatal for this call: we would otherwise
                # sit in silence on a live phone line.
                self.errors.append(str(exc))
                log.error("Realtime API error: %s", exc)
                self._finish("realtime-error")
                raise

            await self._dispatch_realtime(message)

    async def _dispatch_realtime(self, message: dict[str, Any]) -> None:
        event_type = message.get("type", "")

        if rt.is_audio_delta(event_type):
            payload = rt.extract_audio(message)
            if not payload:
                return
            if self._response_start_ms is None:
                self._response_start_ms = self.twilio.latest_timestamp_ms
            item_id = message.get("item_id")
            if item_id:
                self._active_item_id = item_id

            await self.twilio.send_audio(payload)
            self.frames_to_caller += 1
            # Recorded after the send succeeds: audio the model produced but
            # we never delivered must not appear as delivered.
            if self.recorder is not None:
                self.recorder.add_patient_frame(
                    audio.decode_payload(payload), self._response_start_ms
                )
            await self._send_mark()

        elif event_type == rt.SPEECH_STARTED:
            await self._handle_speech_started()

        elif rt.is_output_transcript_delta(event_type):
            self.transcript.buffer_patient_text(message.get("delta", ""))

        elif rt.is_output_transcript_done(event_type):
            self.transcript.flush_patient_text()

        # Patient output deltas and callee input transcription are different
        # event families. A missing speaker's transcript is not by itself
        # proof that its audio track was empty.
        elif event_type == rt.INPUT_TRANSCRIPT_DONE:
            self.transcript.add_turn("agent", message.get("transcript", ""))

        elif rt.is_response_finished(event_type):
            # response.done (clean finish) or response.cancelled (the server
            # cancelled its own reply on barge-in). Either way the turn is over.
            self.transcript.flush_patient_text()
            self._response_start_ms = None
            self._active_item_id = None

        elif event_type == rt.SESSION_UPDATED:
            self.transcript.record_event("realtime", "session.updated")

    # --- barge-in -----------------------------------------------------------

    async def _handle_speech_started(self) -> None:
        """The callee started talking while our patient was still speaking.

        Three things must happen, in this order:

        1. Tell Twilio to discard audio it has buffered but not yet played,
           otherwise our patient keeps talking for seconds after being cut off.
        2. Tell the model how much of its reply was actually heard, so its
           memory matches reality rather than what it intended to say.
        3. Reset local state for the next turn.

        Step 2 needs a duration. Twilio's media timestamp is the only honest
        clock available -- it counts audio the call has genuinely carried -- so
        elapsed = latest Twilio timestamp - the timestamp when playback began.
        """
        if self._response_start_ms is None:
            return  # nothing of ours is playing; the callee simply started talking

        elapsed = max(0, self.twilio.latest_timestamp_ms - self._response_start_ms)
        self.interruptions += 1
        log.info("Barge-in detected %d ms into our reply; truncating.", elapsed)

        await self.twilio.clear_playback()
        if self._active_item_id:
            await self.realtime.truncate(self._active_item_id, elapsed)
        # Twilio discarded the buffered remainder, so it was never heard.
        if self.recorder is not None:
            self.recorder.truncate_patient(elapsed)

        self.transcript.flush_patient_text()
        self.transcript.record_event("relay", "barge_in", {"elapsed_ms": elapsed})
        self._response_start_ms = None
        self._active_item_id = None
        self._pending_marks.clear()

    def _finish(self, reason: str) -> None:
        """Record the first reason the call ended; later ones are consequences."""
        if self.termination_reason in ("not-started", "running"):
            self.termination_reason = reason

    async def _send_mark(self) -> None:
        self._mark_counter += 1
        name = f"chunk-{self._mark_counter}"
        self._pending_marks.append(name)
        await self.twilio.send_mark(name)

    # --- reporting ----------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        return {
            "frames_to_model": self.frames_to_model,
            "frames_to_caller": self.frames_to_caller,
            "interruptions": self.interruptions,
            "turns": self.transcript.turn_count,
            "termination_reason": self.termination_reason,
            "errors": list(self.errors),
        }
