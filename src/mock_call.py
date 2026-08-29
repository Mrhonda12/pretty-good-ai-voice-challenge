"""A scripted end-to-end call using mock peers.

This runs the *real* orchestrator, relay, transcript recorder, telephony
protocol handler, and realtime protocol handler. Only the two network peers are
fake. No socket is opened, no number is dialled, no API is billed.

Its job is to answer "does the pipeline work?" before Phase 2B answers "does it
sound good?".
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from src import safety
from src.channels import InMemoryChannel
from src.mocks import FakeRealtimePeer, FakeTwilioStreamPeer, MockCallPlacer
from src.models import Scenario
from src.orchestrator import CallOrchestrator, CallSession, summarize

log = logging.getLogger(__name__)

TICK = 0.02


def _ack_marks(
    twilio_channel: InMemoryChannel,
    peer: FakeTwilioStreamPeer,
    already_acked: set[str],
) -> None:
    """Acknowledge marks the relay has sent, as a real Twilio would on playback."""
    for message in twilio_channel.outbox:
        if message.get("event") != "mark":
            continue
        name = message.get("mark", {}).get("name")
        if name and name not in already_acked:
            already_acked.add(name)
            peer.send_mark_ack(name)


async def _drive_conversation(
    twilio_channel: InMemoryChannel,
    realtime_channel: InMemoryChannel,
    twilio: FakeTwilioStreamPeer,
    model: FakeRealtimePeer,
) -> None:
    """Feed a realistic event sequence, including one barge-in."""
    acked: set[str] = set()

    # 1. Twilio opens the stream.
    twilio.send_connected()
    twilio.send_start()
    await asyncio.sleep(TICK)

    # 2. The realtime session comes up.
    model.send_session_updated()
    await asyncio.sleep(TICK)

    # 3. The callee greets us; we carry its audio to the model.
    twilio.send_media_frames(5)
    await asyncio.sleep(TICK)
    model.send_agent_transcript(
        "Thank you for calling Riverside Family Medicine, this is Ava. How can I help you?"
    )
    await asyncio.sleep(TICK)

    # 4. Our patient replies in full.
    model.send_patient_turn("Hi, yeah, I wanted to check what time you close on Saturday.")
    await asyncio.sleep(TICK)
    _ack_marks(twilio_channel, twilio, acked)
    twilio.send_media_frames(5)
    await asyncio.sleep(TICK)

    # 5. The callee answers.
    model.send_agent_transcript("We're open Saturday from eight in the morning until noon.")
    await asyncio.sleep(TICK)

    # 6. BARGE-IN: our patient starts talking, the callee cuts in mid-reply.
    model.begin_patient_audio(audio_frames=4, item_id="item_interrupted")
    await asyncio.sleep(TICK)
    twilio.send_media_frames(4)  # advances Twilio's clock so elapsed_ms is real
    await asyncio.sleep(TICK)
    model.send_speech_started()
    await asyncio.sleep(TICK)

    # 7. Recovery: the callee finishes, our patient confirms and closes.
    model.send_agent_transcript("Sorry, I should add we close at noon sharp on Saturdays.")
    await asyncio.sleep(TICK)
    model.send_patient_turn("Got it, noon on Saturday. That's all I needed, thanks very much.")
    await asyncio.sleep(TICK)
    _ack_marks(twilio_channel, twilio, acked)

    # 8. Some protocol noise the relay must tolerate rather than die on.
    twilio.send_unknown_event()
    twilio.send_malformed_media()
    twilio.send_dtmf("1")
    await asyncio.sleep(TICK)

    # 9. Hang up.
    twilio.send_stop()
    await asyncio.sleep(TICK)


async def run_mock_call(scenario: Scenario, calls_dir: Path, *, voice: str = "alloy") -> dict[str, Any]:
    """Execute the full pipeline against mock peers and write real artifacts."""
    budget = safety.CallBudget(max_calls=1, max_call_seconds=scenario.max_seconds)
    placer = MockCallPlacer()

    orchestrator = CallOrchestrator(
        calls_dir=calls_dir,
        budget=budget,
        placer=placer,
        public_base_url="https://mock.invalid",
        realtime_model="mock-realtime",
        voice=voice,
    )

    # Same authorisation path a live call uses.
    authorization = orchestrator.authorize()
    call_sid = await orchestrator.place_call(authorization)
    log.info("Mock placer returned call sid %s (nothing was dialled)", call_sid)

    session = CallSession(scenario, calls_dir, prefix="mock")
    session.metadata.destination = authorization.destination
    session.metadata.twilio_call_sid = call_sid
    session.metadata.notes.append("MOCK RUN - no telephony or model API was contacted")

    twilio_channel = InMemoryChannel("twilio")
    realtime_channel = InMemoryChannel("realtime")
    twilio_peer = FakeTwilioStreamPeer(twilio_channel)
    model_peer = FakeRealtimePeer(realtime_channel)

    driver = asyncio.create_task(
        _drive_conversation(twilio_channel, realtime_channel, twilio_peer, model_peer)
    )
    relay = await orchestrator.run_relay(
        session, twilio_channel, realtime_channel, idle_timeout=5.0
    )
    await driver

    written = session.write_artifacts()
    result = summarize(relay, session)
    result["artifacts"] = {name: str(path) for name, path in written.items()}
    result["twiml"] = orchestrator.build_twiml()
    result["dialed"] = placer.dialed
    return result
