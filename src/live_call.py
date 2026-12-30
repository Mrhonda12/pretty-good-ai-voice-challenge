"""The live call path.

Two halves that used to be wrongly coupled:

* **Dialling** -- authorise, consult the persistent ledger, reserve budget, ask
  Twilio to place the call, then poll Twilio for the outcome.
* **Serving** -- whichever process owns the public tunnel accepts Twilio's media
  stream and runs the relay.

They are now independent. :class:`LiveStreamHandler` creates its own
:class:`CallSession` per incoming stream, so it does not need the dialling
process to hand it one. That was the defect behind the first two live calls:
the dialling process wired a handler onto a *second* server that Twilio never
reached, while the tunnel-facing server had no handler and drained the audio.

Nothing here re-implements relay behaviour -- it all funnels through
``CallOrchestrator.run_relay``, the same entry point the mock path uses.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from src import call_status, preflight, safety
from src.call_ledger import LiveCallLedger, default_ledger
from src.channels import WebSocketChannel
from src.config import Config
from src.errors import RealtimeError, VoiceCallerError
from src.logging_setup import call_log
from src.models import Scenario
from src.orchestrator import CallOrchestrator, CallSession, summarize
from src.realtime_client import open_realtime_channel
from src.telephony import TwilioCallPlacer

log = logging.getLogger(__name__)

#: Nudge that makes the patient open the call instead of waiting in silence.
#: The callee answers first in practice, so this only fires if it does not.
OPENING_NUDGE = (
    "The call has connected. Wait for the other person to greet you. "
    "If they say nothing within a couple of seconds, say a brief hello."
)


def build_live_orchestrator(config: Config, budget: safety.CallBudget) -> CallOrchestrator:
    """Assemble the orchestrator with the REAL Twilio placer.

    The stream URL is derived from ``PUBLIC_BASE_URL`` alone, via
    ``preflight.validate_public_base_url``, which fails closed on a missing,
    HTTP, or placeholder value.
    """
    preflight.validate_public_base_url(config.public_base_url)

    placer = TwilioCallPlacer(
        config.twilio_account_sid,
        config.twilio_auth_token,
        config.twilio_from_number,
        max_call_seconds=config.max_call_seconds,
        record=True,
    )
    return CallOrchestrator(
        calls_dir=config.calls_dir,
        budget=budget,
        placer=placer,
        public_base_url=config.public_base_url,
        realtime_model=config.openai_realtime_model,
        voice=config.openai_voice,
    )


def build_serving_orchestrator(config: Config) -> CallOrchestrator:
    """Orchestrator for the serving half only. It never dials, so it carries a
    placer that would refuse to, and a zero budget."""
    from src.mocks import MockCallPlacer

    return CallOrchestrator(
        calls_dir=config.calls_dir,
        budget=safety.CallBudget(max_calls=0, max_call_seconds=config.max_call_seconds),
        placer=MockCallPlacer(),
        public_base_url=config.public_base_url,
        realtime_model=config.openai_realtime_model,
        voice=config.openai_voice,
    )


class LiveStreamHandler:
    """Runs one real call per inbound Twilio media stream.

    Self-sufficient on purpose: it needs only config and a scenario, so the
    process that owns the public tunnel can serve a call regardless of which
    process dialled it.
    """

    def __init__(
        self,
        config: Config,
        scenario: Scenario,
        orchestrator: CallOrchestrator | None = None,
        *,
        open_channel=open_realtime_channel,
        idle_timeout: float = 30.0,
    ) -> None:
        self.config = config
        self.scenario = scenario
        self.orchestrator = orchestrator or build_serving_orchestrator(config)
        self._open_channel = open_channel
        self.idle_timeout = idle_timeout

        self.results: list[dict[str, Any]] = []
        self.finished = asyncio.Event()

    @property
    def last_result(self) -> dict[str, Any] | None:
        return self.results[-1] if self.results else None

    async def __call__(self, websocket: Any) -> None:
        await self.handle_media_stream(websocket)

    async def handle_media_stream(self, websocket: Any) -> None:
        """Accept Twilio's stream, open the realtime session, run the relay."""
        session = CallSession(self.scenario, self.config.calls_dir, prefix="call")
        session.metadata.destination = safety.ASSESSMENT_NUMBER
        session.metadata.from_number = self.config.twilio_from_number
        session.metadata.realtime_model = self.config.openai_realtime_model
        session.metadata.voice = self.config.openai_voice

        twilio_channel = WebSocketChannel(websocket, name="twilio")
        realtime_channel = None
        relay = None

        with call_log(session.call_id):
            log.info(
                "PRODUCTION RELAY starting for %s (scenario=%s, model=%s)",
                session.call_id, self.scenario.id, self.config.openai_realtime_model,
            )
            try:
                realtime_channel = await self._open_channel(
                    self.config.openai_api_key,
                    self.config.openai_realtime_model,
                )
                log.info("OBSERVABILITY openai_websocket_connected=true")

                relay = await self.orchestrator.run_relay(
                    session,
                    twilio_channel,
                    realtime_channel,
                    idle_timeout=self.idle_timeout,
                    opening_nudge=OPENING_NUDGE,
                )

            except RealtimeError as exc:
                # We could not reach the model. The phone call is live and will
                # hear silence, so end it rather than burn minutes.
                log.error("OBSERVABILITY openai_websocket_connected=false error=%s", exc)
                session.metadata.status = "failed"
                session.metadata.notes.append(f"realtime unavailable: {exc}")
            except VoiceCallerError as exc:
                log.error("Call failed: %s", exc)
                session.metadata.status = "failed"
                session.metadata.notes.append(str(exc))
            except asyncio.CancelledError:
                session.metadata.notes.append("cancelled")
                raise
            finally:
                # ORDER MATTERS, twice over.
                #
                # 1. No await may precede this block. If the task is being
                #    cancelled -- which is exactly what happens when Twilio
                #    drops the socket mid-call -- the first `await` inside a
                #    `finally` re-raises CancelledError and everything after it
                #    is skipped. Closing the sockets first would therefore lose
                #    the transcript of every call that ends by disconnect.
                # 2. Metadata must be complete before write_artifacts(), since
                #    notes added afterwards never reach metadata.json.
                # The server owns these local files; the separate dialling
                # process learns the provider's terminal status by polling.
                # Missing artifacts must be investigated on the serving side.
                result = self._collect(session, relay)
                written = session.write_artifacts()
                result["artifacts"] = {name: str(path) for name, path in written.items()}
                result["recording"] = session.recording
                self._log_observability(session, relay, result)
                self.results.append(result)
                self.finished.set()

                # Now the awaits. An orphaned realtime connection keeps billing;
                # an orphaned Twilio socket holds the line.
                await self._close_quietly(realtime_channel, twilio_channel)

    @staticmethod
    async def _close_quietly(*channels) -> None:
        """Close each channel, tolerating teardown errors.

        During cancellation these awaits raise; the call is already recorded by
        this point, and the outer cancellation still propagates.
        """
        for channel in channels:
            if channel is None:
                continue
            try:
                await channel.close()
            except BaseException:  # noqa: BLE001 - teardown must not mask the call result
                log.debug("Channel close raised during teardown.", exc_info=True)

    def _collect(self, session: CallSession, relay) -> dict[str, Any]:
        """Build the result and finish populating metadata, before it is written."""
        if relay is not None:
            result = summarize(relay, session)
            session.metadata.notes.append(f"termination: {relay.termination_reason}")
        else:
            result = {
                "call_id": session.call_id,
                "status": session.metadata.status,
                "duration_seconds": session.metadata.duration_seconds,
                "frames_to_model": 0,
                "frames_to_caller": 0,
                "interruptions": 0,
                "turns": session.transcript.turn_count,
                "termination_reason": "relay-never-started",
                "errors": list(session.metadata.notes),
            }
            session.metadata.notes.append("termination: relay-never-started")
        return result

    def _log_observability(self, session: CallSession, relay, result: dict[str, Any]) -> None:
        """Emit the block a future live test can be graded against.

        Deliberately no audio payloads and no credentials -- counts, ids, and
        the termination reason only.
        """
        recording = session.recording or {}
        log.info(
            "OBSERVABILITY call_id=%s stream_started=%s realtime_configured=%s "
            "inbound_frames=%d outbound_frames=%d transcript_turns=%d "
            "interruptions=%d termination=%s status=%s "
            "recording_written=%s agent_audio_ms=%s patient_audio_ms=%s "
            "combined_audio_ms=%s barge_in_dropped_ms=%s "
            "compressed_recording_written=%s recording_format=%s",
            session.call_id,
            relay.twilio.stream_sid is not None if relay else False,
            getattr(relay.realtime, "session_ready", False) if relay else False,
            result.get("frames_to_model", 0),
            result.get("frames_to_caller", 0),
            result.get("turns", 0),
            result.get("interruptions", 0),
            result.get("termination_reason", "unknown"),
            session.metadata.status,
            str(bool(recording.get("written"))).lower(),
            recording.get("agent_ms", 0),
            recording.get("patient_ms", 0),
            recording.get("combined_ms", 0),
            recording.get("truncated_ms", 0),
            str(bool(recording.get("compressed"))).lower(),
            session.metadata.recording_format or "none",
        )


def build_production_app(config: Config, scenario: Scenario):
    """A fully wired FastAPI app. This is the only app a live call may reach."""
    from src.server import AppState, create_app

    handler = LiveStreamHandler(config, scenario)
    state = AppState(
        stream_url=config.websocket_url,
        stream_handler=handler,
        # Declared so a dialling process can verify it matches before dialling.
        scenario_id=scenario.id,
    )
    app = create_app(state)
    app.state.stream_handler = handler
    return app, handler


class LiveCallRunner:
    """The dialling half: authorise, consult the ledger, dial, poll for outcome."""

    def __init__(
        self,
        scenario: Scenario,
        config: Config,
        orchestrator: CallOrchestrator,
        *,
        ledger: LiveCallLedger | None = None,
    ) -> None:
        self.scenario = scenario
        self.config = config
        self.orchestrator = orchestrator
        self.ledger = ledger or default_ledger()
        self.call_sid: str | None = None

    async def dial(self) -> str:
        """Authorise, record in the persistent ledger, reserve budget, dial.

        The ledger is consulted *before* anything irreversible happens, and the
        entry is written before the dial so a crash mid-dial still counts
        against the cooldown. Better to over-count a call than to under-count.
        """
        authorization = self.orchestrator.authorize()

        entry = self.ledger.reserve(
            authorization.destination,
            self.scenario.id,
            note="live-call",
        )

        call_sid = await self.orchestrator.place_call(authorization)
        self.call_sid = call_sid
        self.ledger.attach_call_sid(entry, call_sid)

        log.info("Dialled %s; Twilio call SID %s", authorization.destination, call_sid)
        return call_sid

    async def await_outcome(
        self,
        call_sid: str,
        *,
        fetch=None,
        interval: float = call_status.DEFAULT_POLL_INTERVAL,
        timeout: float | None = None,
    ) -> call_status.CallOutcome:
        """Poll Twilio until the call reaches a terminal status.

        Authoritative regardless of which process served the media stream --
        the flaw that made two completed calls look like timeouts.
        """
        fetcher = fetch or call_status.twilio_status_fetcher(
            self.config.twilio_account_sid, self.config.twilio_auth_token
        )
        ceiling = timeout if timeout is not None else self.scenario.max_seconds + 120

        return await call_status.poll_until_terminal(
            call_sid,
            fetcher,
            interval=interval,
            timeout=ceiling,
            on_status=lambda status: log.info("Twilio call status: %s", status),
        )
