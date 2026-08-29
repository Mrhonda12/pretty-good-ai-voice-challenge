"""Call orchestration: lifecycle, artifacts, and wiring.

This is the layer that knows what a *call* is, as opposed to what a socket is.
It owns the call id, the output directory, metadata, and the sequence:

    authorise -> reserve budget -> place call -> relay audio -> write artifacts

Both the live path and the mock path funnel through :meth:`CallOrchestrator.run_relay`,
so a mock run exercises the same relay code a real call would.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src import safety, telephony
from src.channels import DuplexChannel
from src.errors import CallTimeout, VoiceCallerError
from src.models import CallMetadata, Scenario
from src.realtime import RealtimeSession
from src.recording import CallRecorder
from src.relay import MediaRelay
from src.telephony import CallPlacer, TwilioStream
from src.transcript import TranscriptRecorder

log = logging.getLogger(__name__)


class CallSession:
    """One call's identity, output directory, and metadata."""

    def __init__(self, scenario: Scenario, calls_dir: Path, *, prefix: str = "call") -> None:
        self.scenario = scenario
        # A second-resolution stamp collides when two calls land in the same
        # second -- the second call would overwrite the first's artifacts.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        suffix = uuid.uuid4().hex[:4]
        self.call_id = f"{prefix}-{scenario.id}-{stamp}-{suffix}"
        self.directory = calls_dir / self.call_id
        self.transcript = TranscriptRecorder()
        self.recorder = CallRecorder()
        self.recording: dict = {}
        self.metadata = CallMetadata(
            call_id=self.call_id,
            scenario_id=scenario.id,
            scenario_title=scenario.title,
            # Populated only after src.safety authorises; never assumed.
            destination="",
            status="planned",
        )

    def artifact(self, name: str) -> Path:
        return self.directory / name

    def write_artifacts(self, *, include_events: bool = True) -> dict[str, Path]:
        self.directory.mkdir(parents=True, exist_ok=True)
        written: dict[str, Path] = {}

        # Audio first: it is the largest artifact and the one most worth saving
        # from a call that ended badly. Failures inside the recorder are
        # contained there, so a bad frame cannot cost us the transcript.
        result = self.recorder.write(self.directory / "audio")
        self.recording = {
            "written": bool(result.written),
            "agent_ms": result.agent_ms,
            "patient_ms": result.patient_ms,
            "combined_ms": result.combined_ms,
            "truncated_ms": result.truncated_ms,
        }
        for name, path in result.written.items():
            written[f"audio_{name}"] = path
        if "combined" in result.written:
            # Points at the WAV for now. If compression succeeds below,
            # recording_path is upgraded to the MP3 and metadata is rewritten.
            self.metadata.recording_path = "audio/combined.wav"
            self.metadata.recording_master_path = "audio/combined.wav"
            self.metadata.recording_format = "wav"
        if "patient" in result.written:
            self.metadata.patient_recording_path = "audio/patient.wav"
        if "agent" in result.written:
            self.metadata.agent_recording_path = "audio/agent.wav"

        transcript_path = self.artifact("transcript.txt")
        self.transcript.write(transcript_path)
        written["transcript"] = transcript_path
        self.metadata.transcript_path = transcript_path.name

        if include_events:
            written["events"] = self.transcript.write_events(self.artifact("events.json"))

        self.metadata.turn_count = self.transcript.turn_count
        metadata_path = self.artifact("metadata.json")
        self._write_metadata(metadata_path)
        written["metadata"] = metadata_path

        # Compression happens LAST, after every other artifact is safely on
        # disk. A failure here costs us a convenience file, never the call.
        compressed = self._export_compressed(result)
        if compressed is not None:
            written["audio_compressed"] = compressed
        self._write_metadata(metadata_path)  # re-write with the export outcome

        return written

    def _write_metadata(self, path: Path) -> None:
        path.write_text(self.metadata.model_dump_json(indent=2), encoding="utf-8")

    def _export_compressed(self, recording_result) -> Path | None:
        """Derive audio/combined.mp3 from the finished WAV master."""
        from src import audio_export

        if "combined" not in recording_result.written:
            self.metadata.recording_export_status = audio_export.STATUS_SKIPPED
            self.recording["compressed"] = False
            return None

        source = recording_result.written["combined"]
        export = audio_export.export_mp3(source, source.with_suffix(".mp3"))

        self.metadata.recording_export_status = export.status
        self.recording["compressed"] = export.ok
        self.recording["compressed_backend"] = export.backend
        self.recording["compressed_bytes"] = export.size_bytes

        if export.ok and export.path is not None:
            self.metadata.recording_path = f"audio/{export.path.name}"
            self.metadata.recording_format = "mp3"
            return export.path

        # Failed or skipped: recording_path keeps pointing at the WAV, which
        # is a real, valid, listenable file.
        if export.detail:
            self.metadata.notes.append(f"compressed export {export.status}: {export.detail}")
        return None


class CallOrchestrator:
    """Drives one call from authorisation to written artifacts."""

    def __init__(
        self,
        *,
        calls_dir: Path,
        budget: safety.CallBudget,
        placer: CallPlacer,
        public_base_url: str = "",
        realtime_model: str = "",
        voice: str = "alloy",
    ) -> None:
        self.calls_dir = calls_dir
        self.budget = budget
        self.placer = placer
        self.public_base_url = public_base_url.rstrip("/")
        self.realtime_model = realtime_model
        self.voice = voice

    # --- authorisation ------------------------------------------------------

    def authorize(self) -> safety.CallAuthorization:
        """Obtain a dialling authorisation.

        Delegates entirely to ``src.safety``. There is no allowlist here, and
        no way for a caller to supply an alternative destination.
        """
        return safety.authorize_call(safety.ASSESSMENT_NUMBER)

    # --- URLs ---------------------------------------------------------------

    @property
    def twiml_url(self) -> str:
        return f"{self.public_base_url}/twiml"

    @property
    def stream_url(self) -> str:
        base = self.public_base_url
        scheme = "wss://" if base.startswith("https://") else "ws://"
        host = base.split("://", 1)[-1]
        return f"{scheme}{host}/media-stream"

    # --- the shared core ----------------------------------------------------

    async def run_relay(
        self,
        session: CallSession,
        twilio_channel: DuplexChannel,
        realtime_channel: DuplexChannel,
        *,
        idle_timeout: float = 30.0,
        opening_nudge: str | None = None,
    ) -> MediaRelay:
        """Configure the realtime session and pump audio until the call ends.

        Used by both the mock run and (in Phase 2B) the live call.
        """
        scenario = session.scenario
        twilio = TwilioStream(twilio_channel)
        realtime = RealtimeSession(realtime_channel)

        await realtime.configure(scenario.to_instructions(), self.voice)
        if opening_nudge:
            await realtime.request_response(opening_nudge)

        relay = MediaRelay(
            twilio,
            realtime,
            session.transcript,
            max_seconds=scenario.max_seconds,
            idle_timeout=idle_timeout,
            recorder=session.recorder,
        )

        session.metadata.status = "in-progress"
        session.metadata.started_at = datetime.now(timezone.utc)
        try:
            await relay.run()
            session.metadata.status = "completed"
        except CallTimeout as exc:
            # A call that runs to its ceiling still produced usable audio.
            log.warning("Call ended on timeout: %s", exc)
            session.metadata.status = "completed"
            session.metadata.notes.append(f"ended on timeout: {exc}")
        except VoiceCallerError as exc:
            log.error("Call failed: %s", exc)
            session.metadata.status = "failed"
            session.metadata.notes.append(str(exc))
        finally:
            session.metadata.ended_at = datetime.now(timezone.utc)
            if session.metadata.started_at:
                delta = session.metadata.ended_at - session.metadata.started_at
                session.metadata.duration_seconds = round(delta.total_seconds(), 2)
            # Twilio reports the call SID on the `start` event, and that is the
            # SERVING process's only source for it -- it did not place the call,
            # so it never sees the REST response. Without this, metadata.json
            # from a real call carried "twilio_call_sid": null while the ledger
            # (written by the dialling process) had the real SID.
            # Never overwrite a SID we were already given.
            if twilio.call_sid and not session.metadata.twilio_call_sid:
                session.metadata.twilio_call_sid = twilio.call_sid
                log.info("Captured Twilio call SID from the stream: %s", twilio.call_sid)

            session.metadata.turn_count = session.transcript.turn_count
            session.metadata.realtime_model = self.realtime_model
            session.metadata.voice = self.voice
            for problem in relay.errors:
                session.metadata.notes.append(problem)

        return relay

    # --- dialling -----------------------------------------------------------

    async def place_call(self, authorization: safety.CallAuthorization) -> str:
        """Reserve budget and ask the placer to dial. Never called in Phase 2A."""
        self.budget.reserve()
        return await self.placer.place_call(authorization, self.twiml_url)

    def build_twiml(self) -> str:
        return telephony.build_stream_twiml(self.stream_url)


def summarize(relay: MediaRelay, session: CallSession) -> dict[str, Any]:
    return {
        "call_id": session.call_id,
        "status": session.metadata.status,
        "duration_seconds": session.metadata.duration_seconds,
        **relay.stats(),
    }
